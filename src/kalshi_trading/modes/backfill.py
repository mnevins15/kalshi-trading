"""Historical spot minutes for the variance clock: a SEPARATE mode with its own permission and its own authorization.

The frozen clock reads 63 days back: seven days of means, and for each of those days a seasonal profile made from the
56 days before it. Exactly, that is the 63 whole UTC days before today and one minute more (`strategy_a/store.py`
says why), and a strategy process is handed 64. A shadow or pilot process fills its record from the
stream and, within what its own authorization allows, from the venue's candle history. This mode is the one place the
owner authorizes the HISTORY itself: one-minute BTC-USD candles from Coinbase Exchange's public candle history, asked
afresh of the venue by this engine. Nothing of research's collector, its recordings or its files is read, and the
frozen loaders are not touched: the candles go into this engine's own record (`<state>/spot-minutes.db`), from which a
strategy process is started.

What it can do: ask ONE public host for the candles of the minutes its authorization names, and write them to that
record. It holds no key of any venue, reads nothing of Kalshi, runs no strategy code and cannot send an order.

Gates, every one of them at the preview, at arming and at the start of a run, and the first four again before EVERY
request (`live.candle_fetch`) and every few seconds while a run waits between two requests (`drive`):

  * the owner's permission for history is in force (`permissions.require`; a date enables nothing), and no minute asked
    for lies in one of its closed intervals;
  * KT_OFFLINE is not set, and the mode is enabled in configuration: `[backfill] enabled = true`, the TOML boolean and
    nothing else, read from the file again at every look, so that switching it off ends a run;
  * the authorization is open, AND IS THE ONE THIS RUN WAS STARTED UNDER: armed with the exact phrase of a fresh
    preview (single use), not ended, not past its closing time, its number of requests not used up, and the STOP
    switch not set. A run whose authorization was ended does not go on under one armed after it;
  * no minute of the protected window is asked for or stored, whatever was authorized (`store.outside_window`,
    `store.read_answer`, `store.put`);
  * the owner stated, in the preview that was approved, on what basis this use of the venue's market data is permitted.
    The engine cannot verify that statement; it records it with the authorization.

Under the Coinbase warm-up exception (`modes/warmup.py`: proposed, NOT ADOPTED in this build, so refused here today),
`--warmup-exception` makes a preview for exactly the minutes of the protected window that the approved forward start
needs, kept in the exception's own record, and nothing else: no other range can be named, and every gate above
applies, with one more at every request: the exception is still in force and is the one the run was armed under.

What a run does with what comes back (`store.read_answer`, `Fill`):

  missing minutes     a minute the venue does not return is noted and asked for once more, a minute or more later,
                      together with the two minutes on each side of it. Not returned twice, it counts as a minute the
                      venue has no candle for (an empty row to the rule, as the handoff says it must be), but only when
                      that second answer HELD A CANDLE: an answer with nothing in it confirms nothing, whatever it was
                      asked. One request that failed does not make a minute absent; three answers in a row with nothing
                      in them end the run (a history does not look like that, a misread request does); and a day with
                      more than `store.ABSENT_DAY_MOST` such minutes is not counted as on hand by anyone.
  revised candles     with `check_days`, the newest days are asked for a second time. A candle that differs from the
                      copy kept is a revision by the venue: both copies are kept (`revisions`), the later one is handed
                      to later processes.
  time alignment      a candle is stamped with the first second of its minute, in UTC, and a stamp that is not a whole
                      minute is left out and counted, never rounded. Only minutes that ended an hour or more before
                      the preview are asked for; the present belongs to the live record.
  duplicates          one row a minute. An equal second copy is counted and dropped; two different copies of a minute
                      in one answer are both left out and the minute is asked for again.
  the rolling window  nothing here computes the seasonal term: the frozen code does, on the days handed to it. This
                      mode's part is that the days are whole, begin on UTC midnights and are the venue's own;
                      `kt backfill demo` shows on made-up minutes that the frozen clock then gives the same values as
                      on a complete history, day after day.
"""
from __future__ import annotations

import hashlib
import json
import os
import time
import uuid
from dataclasses import asdict, dataclass
from datetime import datetime, timezone

from .. import guards, permissions
from .. import ledger as L
from ..exchange import ExchangeError, RateLimited
from ..strategy_a import live, sources, store
from . import warmup

KIND = "backfill"
ENV = "coinbase-exchange-public"            # where it reads: one public host. No account, no key, nothing signed
ACCOUNT = "none"
SOURCE = "coinbase_candles"
PERMITS = ("history",)                     # the owner's permission it stands on (`permissions.USES`)
ARM_WITHIN_MS = 300_000
OPEN_HOURS, MAX_OPEN_HOURS = 24, 72
SETTLED_S = 3_600                           # only minutes that ended this long before the preview are asked for
PACE_MS, MIN_PACE_MS = 2_000, 500           # between two requests: the pace of the live record's own poller
RETRY_AFTER_S = 60                          # a minute not returned is asked for once more, this long after at the earliest,
RETRY_MARGIN_MIN = 2                        # with this many minutes on each side where the range allows: the second answer then holds
#                                             candles next to the hole, or it confirms nothing
EMPTY_ANSWERS_MOST = 3                      # answers in a row without one usable candle of the minutes asked (second requests aside):
#                                             the run stops and says so
MAX_FAILURES = 5                            # requests that failed in a row: the run stops and says so
WAIT_SLICE_S = 5                            # a run that waits looks at its gates this often
REQUESTS = "backfill_requests:"             # + run id: the requests an authorization has sent, counted before each one leaves
TIMEOUT_S = 10.0
DAY_S = store.DAY_S


class BackfillBlocked(guards.IsolationError):
    pass


@dataclass(frozen=True)
class BackfillPermit:
    """Permission to ask one public host for candles of [first_s, end_s). Nothing accepts it for an order."""
    run_id: str
    first_s: int
    end_s: int
    start_ts: int
    end_ts: int
    pace_ms: int
    max_requests: int
    check_days: int = 0
    lift_run_id: str = ""               # under the warm-up exception: the approval the run was armed under, and its digest
    lift_hash: str = ""

    CAN_SEND_ORDERS = False


class Around(store.Held):
    """What a backfill may ask for and keep in the ordinary record: nothing of the protected window, and nothing of the `closed`
    intervals on record (`permissions.Pass.closed`). It steps around both."""

    def __init__(self, closed=()):
        self.closed = tuple(closed)

    def holds(self, t: int) -> bool:
        return bool(self.parts(t, t + 60))

    def parts(self, a: int, b: int) -> list[tuple[int, int]]:
        return store.without_closed(super().parts(a, b), self.closed)


def _utc(s: int) -> str:
    return datetime.fromtimestamp(s, timezone.utc).strftime("%Y-%m-%d %H:%M UTC")


def _hash(p: dict) -> str:
    return hashlib.sha256(json.dumps(p, sort_keys=True).encode()).hexdigest()


def phrase(run_id: str, preview_hash: str) -> str:
    return f"BACKFILL {run_id} {preview_hash[:16]}"


def _minutes(ranges) -> int:
    return sum((b - a) // 60 for a, b in ranges)


def _requests(ranges) -> int:
    return sum(-(-((b - a) // 60) // store.Backfill.CHUNK) for a, b in ranges)


# ----------------------------------------------------------------------------------- what would be asked
def plan(store_path: str, now_s: int, *, days: int = store.LOAD_DAYS, from_s: int | None = None, until_s: int | None = None,
         check_days: int = 0, lift: "warmup.Lift | None" = None, closed=()) -> dict:
    """What a backfill authorized now would ask for. Arithmetic on dates and a read of this engine's own record: no
    network, and nothing of the protected window or of a `closed` interval on record (`permissions.closed_spans`): their
    minutes are not counted as missing, because they are never asked for. Usable without a permission, when it shows what
    is not on hand and why it cannot yet be asked for.

    With `lift` (the warm-up exception in force): the minutes it holds and nothing else, from ITS record (`store_path`
    is then that record); no range can be named."""
    if lift is not None:
        return _plan_lifted(store_path, now_s, lift, check_days=check_days, named=(days != store.LOAD_DAYS, from_s, until_s))
    if not 1 <= int(days) <= store.LOAD_DAYS:
        raise BackfillBlocked(f"days must be 1 to {store.LOAD_DAYS}: a strategy process is handed {store.LOAD_DAYS} whole days and reads no minute before them")
    if not 0 <= int(check_days) <= int(days):
        raise BackfillBlocked("the days asked for a second time must be among the days asked for")
    today = now_s // DAY_S * DAY_S
    earliest, latest = today - store.LOAD_DAYS * DAY_S, (now_s - SETTLED_S) // 60 * 60
    first = today - int(days) * DAY_S if from_s is None else int(from_s)
    end = latest if until_s is None else int(until_s)
    if first % 60 or end % 60:
        raise BackfillBlocked("the range must begin and end on whole minutes")
    if first < earliest:
        raise BackfillBlocked(f"nothing before {_utc(earliest)} is asked for: a strategy process is never handed an earlier minute")
    if end > latest:
        raise BackfillBlocked(f"only minutes that ended {SETTLED_S} s ago or more are asked for (until {_utc(latest)}): the present belongs to the live record")
    if first >= end:
        raise BackfillBlocked("the range is empty")
    held, unsealed = Around(closed), _minutes(store.outside_window(first, end))
    ranges = held.parts(first, end)
    if os.path.exists(store_path):
        st = store.MinuteStore(store_path, readonly=True)
        try:
            missing = [g for a, b in st.missing(first, end) for g in held.parts(a, b)]
            again = [g for a, b in st.unconfirmed_absent(first, end, store.NEVER) for g in held.parts(a, b)]
            history = st.history(now_s)
        finally:
            st.close()
    else:
        missing, again = list(ranges), []
        history = dict(days_the_clock_reads=store.CLOCK_DAYS, days_on_hand=0, complete=False, note="no record yet")
    check_from = max(first, end - int(check_days) * DAY_S)
    checks = held.parts(check_from, end) if check_days else []
    requests = _requests(missing) + _requests(again) + _requests(checks)
    return dict(first_minute_s=first, end_minute_s=end, first_minute=_utc(first), end_of_the_last_minute=_utc(end),
                ranges_asked=[[a, b] for a, b in ranges], minutes_in_the_ranges=_minutes(ranges),
                minutes_of_the_protected_window_stepped_around=(end - first) // 60 - unsealed,
                minutes_of_closed_intervals_stepped_around=unsealed - _minutes(ranges),
                minutes_missing_from_the_record=_minutes(missing), minutes_to_ask_once_more=_minutes(again),
                minutes_to_ask_a_second_time_for_revisions=_minutes(checks), requests_expected=requests,
                the_history_now=history)


def _plan_lifted(store_path: str, now_s: int, lift: "warmup.Lift", *, check_days: int, named) -> dict:
    if named[0] or named[1] is not None or named[2] is not None:
        raise BackfillBlocked("under the warm-up exception no range is named: it is the one its forward start needs (kt warmup plan)")
    first, end = lift.first_s, lift.end_s
    latest = (now_s - SETTLED_S) // 60 * 60
    if end > latest:
        raise BackfillBlocked(f"only minutes that ended {SETTLED_S} s ago or more are asked for (until {_utc(latest)})")
    days = -(-(end - first) // DAY_S)
    if not 0 <= int(check_days) <= days:
        raise BackfillBlocked(f"the days asked for a second time must be among the {days} days the exception holds")
    ranges = lift.parts(first, end)
    if os.path.exists(store_path):
        st = warmup.open_record(store_path, lift, readonly=True)
        try:
            missing = [g for a, b in st.missing(first, end) for g in lift.parts(a, b)]
            again = [g for a, b in st.unconfirmed_absent(first, end, store.NEVER) for g in lift.parts(a, b)]
        finally:
            st.close()
    else:
        missing, again = list(ranges), []
    checks = lift.parts(max(first, end - int(check_days) * DAY_S), end) if check_days else []
    requests = _requests(missing) + _requests(again) + _requests(checks)
    return dict(first_minute_s=first, end_minute_s=end, first_minute=_utc(first), end_of_the_last_minute=_utc(end),
                ranges_asked=[[a, b] for a, b in ranges], minutes_in_the_ranges=_minutes(ranges), minutes_of_the_protected_window_stepped_around=0,
                minutes_of_closed_intervals_stepped_around=0,
                minutes_held_under_the_warm_up_exception=_minutes(ranges), warm_up_exception=lift.run_id,
                forward_start=_utc(lift.forward_start_s), minutes_missing_from_the_record=_minutes(missing), minutes_to_ask_once_more=_minutes(again),
                minutes_to_ask_a_second_time_for_revisions=_minutes(checks), requests_expected=requests,
                the_history_now="see kt warmup status: the exception's minutes count only from its forward start")


def _lift_in_force(control_ledger, permit: "BackfillPermit", *, now_ms: int | None = None) -> "warmup.Lift":
    """The warm-up exception a run was armed under, still in force; refused otherwise. `now_ms` is the caller's clock
    (the control ledger's by default). A run hands its own ledger's, so that one clock judges the whole run: the two
    are the same clock on a server, and only a test's made-up clock tells them apart."""
    lift = warmup.current(control_ledger, now_ms=now_ms)
    if lift is None:
        raise BackfillBlocked(f"the warm-up exception is not in force ({warmup.why_not(control_ledger, now_ms=now_ms)})")
    if (lift.run_id, lift.record_hash) != (permit.lift_run_id, permit.lift_hash):
        raise BackfillBlocked("the warm-up exception in force is not the one this authorization was made under")
    return lift


# ----------------------------------------------------------------------------------- the authorization
def _require(control_ledger, enabled: bool, now_ms: int) -> permissions.Pass:
    if enabled is not True:                                      # the boolean itself: no other value switches anything on
        raise BackfillBlocked("the candle backfill is disabled in configuration ([backfill] enabled = false)")
    if guards.offline():
        raise BackfillBlocked("KT_OFFLINE=1: no data request is made")
    opened = permissions.require(control_ledger, PERMITS)        # raises NotReleased while the gate is closed
    guards.require_grants(control_ledger, guards.SOURCE_SUBJECTS[SOURCE], ("history",))   # the owner's grant of the candles for history use
    guards.assert_ts_allowed(now_ms, "a candle backfill")
    return opened


def _reaches(opened: permissions.Pass, now_ms: int, end_ms: int) -> None:
    """The permission reaches over the whole time the authorization would be open; refused otherwise."""
    why = opened.gap(now_ms, int(end_ms))
    if why is not None:
        raise BackfillBlocked(f"{why}: choose a shorter time for it to be open (--open-hours)")


def preview(control_ledger, led: L.Ledger, store_path: str, *, enabled: bool, permission: str, days: int = store.LOAD_DAYS,
            from_s: int | None = None, until_s: int | None = None, check_days: int = 0, pace_ms: int = PACE_MS,
            open_hours: int = OPEN_HOURS, warmup_exception: bool = False) -> dict:
    """What the owner is asked to authorize. Asks nothing of any host; creates an unused authorization that expires in
    five minutes. `permission` is the owner's own statement of why this use of the venue's data is permitted. With
    `warmup_exception`, for the minutes the exception in force holds, in its own record (`store_path` is ignored)."""
    now = led.now()
    opened = _require(control_ledger, enabled, now)
    lift = None
    if warmup_exception:
        lift = warmup.current(control_ledger)
        if lift is None:
            raise BackfillBlocked(f"no warm-up exception is in force ({warmup.why_not(control_ledger)})")
        store_path = os.path.join(os.path.dirname(store_path), warmup.STORE)
    said = " ".join(str(permission or "").split())
    if len(said) < 20:
        raise BackfillBlocked("state the basis on which this use of the venue's market data is permitted (--permission \"...\"): "
                              "which terms or which written answer, and when it was read. The engine cannot verify it and records it")
    if not MIN_PACE_MS <= int(pace_ms) <= 60_000:
        raise BackfillBlocked(f"the pace must be {MIN_PACE_MS} to 60000 ms between requests")
    if not 1 <= int(open_hours) <= MAX_OPEN_HOURS:
        raise BackfillBlocked(f"an authorization stays open 1 to {MAX_OPEN_HOURS} hours")
    if active(led) is not None:
        raise BackfillBlocked("a backfill is already authorized on this ledger; end it with `kt disarm` first")
    pl = plan(store_path, now // 1000, days=days, from_s=from_s, until_s=until_s, check_days=check_days, lift=lift, closed=opened.closed)
    if not pl["ranges_asked"]:
        raise BackfillBlocked("every minute of that range lies inside the protected window or a closed interval on record: nothing can be asked")
    if any(opened.touches_closed(a, b) for a, b in pl["ranges_asked"]):      # only the exception's: any other range is asked for around them
        raise BackfillBlocked("the minutes that the exception's forward start needs touch a closed interval on record: nothing can be asked")
    _reaches(opened, now, now + int(open_hours) * 3_600_000)
    spec = sources.SOURCES[SOURCE]
    run_id = "backfill-" + uuid.uuid4().hex[:16]
    max_requests = 2 * pl["requests_expected"] + 20
    under = {} if lift is None else dict(
        warm_up_exception=dict(run_id=lift.run_id, record_hash=lift.record_hash, forward_start=pl["forward_start"],
                               minutes=pl["minutes_held_under_the_warm_up_exception"], held_in=warmup.STORE,
                               note="minutes of the protected window, held under the owner's warm-up exception and only for it"))
    p = dict(run_id=run_id, kind=KIND, env=ENV, account=ACCOUNT, can_send_orders=False, **under,
             what_it_does="asks one public host for one-minute BTC-USD candles of the minutes listed and writes them to this engine's "
                          + ("spot-minute record" if lift is None else f"record of the warm-up exception ({warmup.STORE})")
                          + ", from which the variance clock of a later shadow or pilot process is started",
             what_it_cannot_do="open any other source, read Kalshi, run the strategy, send an order, or ask for or store a minute of the "
                               "protected window (7 to 29 December 2026), whatever range was named" if lift is None else
                               "open any other source, read Kalshi, run the strategy, send an order, or ask for or store any minute but those "
                               "listed (the protected window's minutes that the approved forward start needs), or put one in the ordinary record",
             host=spec["host"], path=spec["path"], credentials="none: the endpoint is public and nothing is signed",
             independent_of_research="asked afresh of the venue by this engine; nothing of the research collector or its recordings is read",
             first_minute_s=pl["first_minute_s"], end_minute_s=pl["end_minute_s"], first_minute=pl["first_minute"],
             end_of_the_last_minute=pl["end_of_the_last_minute"], ranges_asked=pl["ranges_asked"],
             minutes_of_the_protected_window_stepped_around=pl["minutes_of_the_protected_window_stepped_around"],
             minutes_of_closed_intervals_stepped_around=pl["minutes_of_closed_intervals_stepped_around"],
             minutes_missing_from_the_record=pl["minutes_missing_from_the_record"], check_days=int(check_days),
             minutes_to_ask_a_second_time_for_revisions=pl["minutes_to_ask_a_second_time_for_revisions"],
             requests_expected=pl["requests_expected"], requests_at_most=max_requests, pace_ms=int(pace_ms),
             minutes_a_request=store.Backfill.CHUNK, about_this_long_s=pl["requests_expected"] * int(pace_ms) // 1000,
             data_permission_stated_by_the_owner=said,
             data_permission_note="the owner's statement; this engine has not verified it and does not judge it",
             opened_by=opened.words(), opened_ts=opened.ts, the_history_now=pl["the_history_now"],
             open_until_ts=now + int(open_hours) * 3_600_000, expires_ts=now + ARM_WITHIN_MS)
    h = _hash(p)
    led.create_authorization(run_id=run_id, kind=KIND, preview_hash=h, account=ACCOUNT, env=ENV, expires_ts=p["expires_ts"], preview=p)
    return dict(p, preview_hash=h, approval_phrase=phrase(run_id, h))


def arm(control_ledger, led: L.Ledger, *, enabled: bool, run_id: str, approval: str) -> BackfillPermit:
    """Consume the single-use authorization. Nothing is asked of any host here either.

    In this order, so that no failure leaves something half done: every check that can refuse; then the record, in
    the control ledger, of the intervals this authorization lets the engine hold (one row for each range asked, so
    that no row spans the protected window); then, in ONE transaction of this ledger, the use of the authorization,
    the permit and its count of requests. A `kt disarm` at any moment therefore either finds the authorization unused
    and revokes it, or finds the armed run and ends it."""
    row = led.db.execute("SELECT * FROM authorizations WHERE run_id=?", (run_id,)).fetchone()
    if row is None or row["kind"] != KIND:
        raise BackfillBlocked("unknown backfill run id")
    stored = json.loads(row["preview"])
    if approval.strip() != phrase(run_id, row["preview_hash"]) or _hash(stored) != row["preview_hash"]:
        raise BackfillBlocked("approval does not match this exact preview")
    now = led.now()
    opened = _require(control_ledger, enabled, now)
    _reaches(opened, now, stored["open_until_ts"])
    if any(opened.touches_closed(a, b) for a, b in stored["ranges_asked"]):
        raise BackfillBlocked("the range approved touches a closed interval of the permission now in force: preview again")
    already = "a backfill is already authorized on this ledger; end it with `kt disarm` first"
    if active(led) is not None:
        raise BackfillBlocked(already)
    which = dict(run_id=run_id, kind=KIND, preview_hash=row["preview_hash"], account=ACCOUNT, env=ENV)
    try:
        led.authorization_usable(**which)                      # used, revoked or expired: refused before anything is written anywhere
    except L.AuthorizationError as e:
        raise BackfillBlocked(str(e)) from e
    under = stored.get("warm_up_exception")
    permit = BackfillPermit(run_id, stored["first_minute_s"], stored["end_minute_s"], now, stored["open_until_ts"], stored["pace_ms"],
                            stored["requests_at_most"], stored["check_days"], **({} if under is None else
                                                                                 dict(lift_run_id=under["run_id"], lift_hash=under["record_hash"])))
    if under is not None:
        _lift_in_force(control_ledger, permit)                  # still in force, and still the one the preview was made under
    for a, b in stored["ranges_asked"]:
        control_ledger.record_exposure(a * 1000, b * 1000, "BTC-USD spot minutes (Coinbase Exchange)" + (
                                           "" if under is None else f", under the warm-up exception {under['run_id']}"),
                                       f"one-minute spot candles of this interval, authorized to be fetched for the variance clock's history "
                                       f"(run {run_id}): counted as held by the trading engine from this moment; no Kalshi market was read for it")

    def armed(db):
        if active(led) is not None:                            # two previews armed side by side: the second cannot replace the first,
            raise BackfillBlocked(already)                     # nor start its count of requests anew
        for k, v in (("backfill_run", json.dumps(asdict(permit), sort_keys=True)), (REQUESTS + run_id, "0")):
            db.execute("INSERT INTO meta(k,v) VALUES(?,?) ON CONFLICT(k) DO UPDATE SET v=excluded.v", (k, v))
        led.journal("backfill_armed", {"run_id": run_id, "first_s": permit.first_s, "end_s": permit.end_s, "open_until_ts": permit.end_ts,
                                       "data_permission_stated_by_the_owner": stored["data_permission_stated_by_the_owner"]})
    try:
        led.consume_authorization(**which, then=armed)
    except L.AuthorizationError as e:
        raise BackfillBlocked(str(e)) from e
    return permit


def active(led: L.Ledger) -> BackfillPermit | None:
    """The backfill this ledger holds, if it was armed, not ended and its authorization is still open."""
    raw = led.get_meta("backfill_run")
    if not raw:
        return None
    permit = BackfillPermit(**json.loads(raw))
    if led.get_meta("backfill_ended:" + permit.run_id):
        return None
    return permit if led.now() < permit.end_ts else None


def end(led: L.Ledger, why: str, *, run_id: str | None = None) -> str | None:
    """End the backfill this ledger holds, whatever any clock says: the run id, or None when there is none or it had
    ended. An authorization whose time is over is ended like an open one, so that nothing depends on a clock. With
    `run_id`, only if that is the run the ledger holds: a process never ends an authorization other than the one it
    was started under."""
    raw = led.get_meta("backfill_run")
    if not raw:
        return None
    held = json.loads(raw)["run_id"]
    if run_id is not None and held != run_id:
        return None
    if led.get_meta("backfill_ended:" + held):
        return None
    led.set_meta("backfill_ended:" + held, why)
    led.journal("backfill_ended", {"run_id": held, "why": why})
    return held


# ----------------------------------------------------------------------------------- what to ask next
class Fill:
    """One request at a time, the newest minutes first (the seven-day window is whole before the profiles' days are).

      1. fill    minutes of the range with neither a candle nor a note;
      2. again   minutes not returned once: asked for once more, `RETRY_AFTER_S` or more after the first time, with
                 `RETRY_MARGIN_MIN` minutes on each side where the range allows;
      3. stream  minutes whose candle a stream built and the history has not been asked about: the venue's own takes
                 its place;
      4. check   with `check_days`: the newest days once again, whatever is kept, to find candles the venue revised.

    What an answer may change:

      * A minute counts as one the venue has no candle for after two requests that did not return it, `RETRY_AFTER_S`
        or more apart, and only when the second answer held at least one usable candle of the minutes it was asked
        for. An answer with nothing in it confirms nothing: after such a second request the minutes stay "not
        returned, asked once" and are given up for this run (`unconfirmed`); after such a check of minutes a stream
        built, those stay as built and unchecked (`unchecked`). The first request for a minute notes it as not
        returned whatever else the answer held: that is what happened, and it decides nothing.
      * `empty_in_a_row` counts answers without a usable candle to requests other than second ones; `drive` ends the
        run at `EMPTY_ANSWERS_MOST`.
      * A minute whose row cannot be used twice in a row is left as missing for this run (`left`).

    A run that gave minutes up is not complete, and says which and why (`left_out`)."""

    def __init__(self, st: store.MinuteStore, permit: BackfillPermit, held: store.Held = store.OUTSIDE):
        self.st, self.first, self.end = st, permit.first_s, permit.end_s
        self.held = held                                    # which minutes may be asked for and kept: by default none of the window
        self.want: tuple[int, int] | None = None
        self.kind = ""
        self.hole: tuple[int, int] | None = None            # of a second request: the minutes not returned, inside the wider range asked
        self.unusable: dict[int, int] = {}                  # minute -> answers in a row that spoke of it and could not be used
        self.left: set[int] = set()                         # given up for this run: their rows could not be used, twice
        self.unconfirmed: set[int] = set()                  # given up for this run: asked a second time, and that answer held no candle
        self.unchecked: set[int] = set()                    # given up for this run: built by a stream, and the check held no candle
        self.empty_in_a_row = 0
        self.check_from = max(self.first, self.end - permit.check_days * DAY_S) if permit.check_days else self.end
        self.checked_down_to = self.end                     # the second pass works backwards from the range's end
        self.wait_until_s: int | None = None                # nothing to ask before this second (a minute waits to be asked again)
        self.counts = dict.fromkeys(("requests_answered", "minutes_stored", "minutes_noted_as_not_returned", "minutes_the_venue_has_no_candle_for",
                                     "stream_minutes_replaced_or_confirmed", "stream_minutes_kept_as_built", "candles_asked_a_second_time",
                                     "candles_confirmed", "candles_the_venue_revised", "kept_candles_the_history_no_longer_returns",
                                     "minutes_left_because_their_rows_could_not_be_used", "answers_that_held_no_candle",
                                     "minutes_asked_twice_and_not_confirmed_as_absent", "stream_minutes_the_history_gave_no_answer_about",
                                     *store.ANSWER_COUNTS), 0)

    def _skip(self, t: int) -> bool:
        return t in self.left or t in self.unconfirmed or t in self.unchecked

    def _newest(self, runs, most: int = store.Backfill.CHUNK) -> tuple[int, int] | None:
        """The newest request of at most `most` minutes inside `runs`, without the minutes given up."""
        for a, b in reversed(runs):
            while a < b:
                lo = max(a, b - most * 60)
                keep = [t for t in range(lo, b, 60) if not self._skip(t)]
                if keep:
                    last = keep[-1]
                    first = last
                    while first - 60 >= lo and not self._skip(first - 60):
                        first -= 60
                    return first, last + 60
                b = lo
        return None

    def _widened(self, a: int, b: int) -> tuple[int, int]:
        """[a, b) with up to `RETRY_MARGIN_MIN` minutes on each side: inside the authorized range, outside the
        protected window, and never over a minute given up for this run."""
        lo, hi = next(((x, y) for x, y in self.held.parts(self.first, self.end) if x <= a and b <= y), (a, b))
        for _ in range(RETRY_MARGIN_MIN):
            if a - 60 >= lo and not self._skip(a - 60):
                a -= 60
            if b + 60 <= hi and not self._skip(b):
                b += 60
        return a, b

    def plan(self, now_s: int) -> None:
        if self.want is not None:
            return
        self.wait_until_s, self.hole = None, None
        gaps = [g for a, b in self.st.missing(self.first, self.end) for g in self.held.parts(a, b)]
        ask = self._newest(gaps)
        if ask is not None:
            self.want, self.kind = ask, "fill"
            return
        due = [g for a, b in self.st.unconfirmed_absent(self.first, self.end, now_s - RETRY_AFTER_S + 1) for g in self.held.parts(a, b)]
        ask = self._newest(due, store.Backfill.CHUNK - 2 * RETRY_MARGIN_MIN)
        if ask is not None:
            self.hole, self.want, self.kind = ask, self._widened(*ask), "again"
            return
        ask = self._newest([g for a, b in self.st.unchecked(self.first, self.end) for g in self.held.parts(a, b)])
        if ask is not None:
            self.want, self.kind = ask, "stream"
            return
        while self.checked_down_to > self.check_from:
            b = self.checked_down_to
            a = max(self.check_from, b - store.Backfill.CHUNK * 60)
            self.checked_down_to = a
            parts = self.held.parts(a, b)
            if parts:
                self.want, self.kind = parts[-1], "check"
                if len(parts) > 1:                                      # a chunk across the window or a closed interval: its older parts are asked next
                    self.checked_down_to = parts[-2][1]
                return
        waiting = [asked for t, asked in self.st.asked_once(self.first, self.end) if not self._skip(t) and self.held.holds(t)]
        if waiting:                                                     # asked once, not yet due: wait, then ask once more
            self.wait_until_s = min(waiting) + RETRY_AFTER_S

    def request(self) -> tuple[int, int] | None:
        return self.want

    def on_answer(self, raw: str, now_s: int) -> dict:
        """Returns what this answer did (for the journal). Raises ValueError when the answer cannot be read at all or is
        not the answer to what was asked: nothing is stored and the same request stays outstanding."""
        a, b, rows, counts, unusable = store.read_answer(raw, self.held)
        if self.want != (a, b):
            raise ValueError("not the answer to what was asked")
        kind, did = self.kind, {"asked": [a, b], "kind": self.kind, "rows": len(rows)}
        for k, v in counts.items():
            self.counts[k] += v
        self.counts["requests_answered"] += 1
        got = {r[0] for r in rows}
        for t in unusable:
            self.unusable[t] = self.unusable.get(t, 0) + 1
            if self.unusable[t] >= 2 and t not in self.left:
                self.left.add(t)
                self.counts["minutes_left_because_their_rows_could_not_be_used"] += 1
        for t in got:
            self.unusable.pop(t, None)
        silent = [t for t in range(a, b, 60) if t not in got and t not in unusable]
        did.update(stored=0, not_returned=len(silent), unusable=len(unusable))
        if not rows:
            self.counts["answers_that_held_no_candle"] += 1
            did["held_no_candle"] = True
            if kind != "again":
                self.empty_in_a_row += 1
            if kind != "fill":                                          # it confirms nothing, and nothing in the record changes
                if kind == "again":
                    hole = [t for t in range(*self.hole, 60) if t not in unusable]
                    self.unconfirmed.update(hole)
                    self.counts["minutes_asked_twice_and_not_confirmed_as_absent"] += len(hole)
                elif kind == "stream":
                    self.unchecked.update(silent)
                    self.counts["stream_minutes_the_history_gave_no_answer_about"] += len(silent)
                self.want = None
                return did
        else:
            self.empty_in_a_row = 0
        notes_before = self.st.notes()
        if kind == "check":
            res = self.st.revise(rows, now_s)
            new = res["new"]
            self.counts["candles_asked_a_second_time"] += len(rows) - len(new) - res["took_the_streams_place"]
            self.counts["candles_confirmed"] += res["confirmed"]
            self.counts["candles_the_venue_revised"] += len(res["revised"])
            did.update(confirmed=res["confirmed"], revised=len(res["revised"]))
        else:
            new = self.st.put(rows, "rest", now_s)
        kept_before = self.st.sources_of(silent)
        kept, gone = self.st.not_in_the_history(silent, now_s, min_gap_s=RETRY_AFTER_S)    # a second look seconds after the first is not a second request
        confirmed_gone = self.st.db.execute("SELECT COUNT(*) FROM absent WHERE tries = ? AND asked_s = ? AND t >= ? AND t < ?",
                                            (store.ABSENT_CONFIRMED, now_s, a, b)).fetchone()[0]
        notes_after = self.st.notes()
        self.counts["minutes_stored"] += len(new)
        self.counts["minutes_noted_as_not_returned"] += gone
        self.counts["minutes_the_venue_has_no_candle_for"] += confirmed_gone
        self.counts["stream_minutes_kept_as_built"] += kept
        self.counts["stream_minutes_replaced_or_confirmed"] += (int(notes_after.get("stream_minutes_checked_against_the_history", 0))
                                                                - int(notes_before.get("stream_minutes_checked_against_the_history", 0)))
        self.counts["kept_candles_the_history_no_longer_returns"] += sum(1 for v in kept_before.values() if v == "rest")
        did["stored"] = len(new)
        self.want = None
        return did

    def left_out(self) -> str:
        """Why a run with nothing more to ask is not complete: what it gave up, in words. Empty when it gave up nothing."""
        parts = []
        if self.left:
            parts.append(f"{len(self.left)} minute(s) whose rows could not be used are still missing")
        if self.unconfirmed:
            parts.append(f"{len(self.unconfirmed)} minute(s) were not returned twice, the second time by an answer that held no candle at all: "
                         "they are not counted as minutes the venue has no candle for")
        if self.unchecked:
            parts.append(f"{len(self.unchecked)} minute(s) a stream built were asked of the history, which answered with nothing: kept as built, unchecked")
        return "; ".join(parts)

    def done(self) -> bool:
        return self.want is None and self.wait_until_s is None


# ----------------------------------------------------------------------------------- the run
def _wait(seconds: float, sleep, gates) -> None:
    """Wait, looking at the gates every few seconds (`gates` raises when one is closed): a run that waits ends with
    its authorization, the STOP switch or the configuration, not minutes after them."""
    left = float(seconds)
    while left > 0:
        if gates is not None:
            gates()
        step = min(left, WAIT_SLICE_S)
        sleep(step)
        left -= step


def drive(job: Fill, fetch, *, now_s, sleep, pace_ms: int, closes_s: int, note=None, on_request=None, gates=None) -> tuple[str, str]:
    """Ask until nothing is left to ask: (how it ended, why).

      complete       nothing is left to ask, and nothing was given up;
      incomplete     nothing more can be asked by this run, and it gave minutes up (`Fill.left_out` says which);
      stopped        the authorization closes before a second request can be made, or `EMPTY_ANSWERS_MOST` answers in
                     a row held no candle;
      refused        a gate closed: permission, authorization, STOP, configuration, the window, KT_OFFLINE;
      rate limited   the venue said so;
      failed         `MAX_FAILURES` requests failed in a row.

    `fetch()` returns the answer to `job.request()` or raises. `pace_ms` passes between two requests, more after one
    that failed; every wait looks at `gates` (`_wait`). Nothing here knows where the answers come from: `run` hands it
    the guarded request, the demonstration a made-up venue."""
    failures, pause = 0, 0.0
    try:
        while True:
            now = now_s()
            job.plan(now)
            if job.request() is None:
                if job.wait_until_s is None:
                    why = job.left_out()
                    return ("incomplete", why) if why else ("complete", "")
                if job.wait_until_s >= closes_s:
                    return "stopped", "the authorization closes before the minutes not returned can be asked for once more"
                if job.wait_until_s <= now:                              # `plan` asks what is due: reaching this is a fault, and a fault never spins
                    return "stopped", ("minutes are noted as waiting to be asked once more, yet none is due and none is asked: "
                                       "nothing more is done on a record this run does not understand")
                waited = job.wait_until_s - now
                _wait(waited, sleep, gates)
                pause = max(0.0, pause - waited)
                continue
            if pause:
                _wait(pause, sleep, gates)
            try:
                did = job.on_answer(fetch(), now_s())
            except guards.IsolationError:                                # a gate closed: permission, authorization, STOP, the window
                raise
            except RateLimited as e:
                return "rate limited", str(e)
            except (ExchangeError, OSError, ValueError) as e:
                failures += 1
                if note is not None:
                    note("backfill_request_failed", {"asked": list(job.request()), "why": f"{type(e).__name__}: {e}"[:200]})
                if failures >= MAX_FAILURES:
                    return "failed", f"{failures} requests failed in a row; the last: {type(e).__name__}: {e}"[:300]
                pause = pace_ms / 1000 * 2 ** failures
                continue
            failures, pause = 0, pace_ms / 1000
            if note is not None:
                note("backfill_request", did)
            if on_request is not None:
                on_request(did)
            if job.empty_in_a_row >= EMPTY_ANSWERS_MOST:
                return "stopped", (f"{EMPTY_ANSWERS_MOST} answers in a row held no candle of the minutes asked. The venue's history does not look "
                                   "like that; a request it reads differently does. No minute was counted as absent on their strength. "
                                   "Compare the request with the venue's documentation before another run")
    except guards.IsolationError as e:
        return "refused", f"{type(e).__name__}: {e}"


def run(*, state_dir: str, enabled, stop_file: str | None = None, get=live.https_get, clock=None, sleep=time.sleep,
        timeout: float = TIMEOUT_S, on_request=None) -> dict:
    """Fetch what the armed authorization names, until nothing is left to ask, the authorization closes, the STOP
    switch is set or the venue refuses. One process at a time (the ledger's writer lock). `enabled` is the
    configuration's switch, or a function that reads it afresh: `kt backfill run` hands the second, so that switching
    the mode off in the file ends a run at its next look at the gates. `get`, `clock` and `sleep` exist so that a
    test can stand a made-up venue and a made-up clock in their places."""
    def switch() -> bool:
        try:
            return (enabled() if callable(enabled) else enabled) is True
        except Exception as e:  # noqa: BLE001 - a configuration that cannot be read switches nothing on
            raise BackfillBlocked(f"the configuration could not be read ({type(e).__name__}): the candle backfill counts as disabled") from e

    control_path = os.path.join(state_dir, "control.db")
    led = L.Ledger(os.path.join(state_dir, "backfill.db"), writer=True, **({"clock": clock} if clock else {}))
    st = None
    try:
        permit = active(led)
        if permit is None:
            raise BackfillBlocked("no backfill authorization is armed and open (kt backfill preview, then arm)")
        control = L.Ledger(control_path, readonly=True)
        try:
            opened = _require(control, switch(), led.now())
            lift = _lift_in_force(control, permit, now_ms=led.now()) if permit.lift_run_id else None
        finally:
            control.close()
        if lift is None:
            st = store.MinuteStore(os.path.join(state_dir, "spot-minutes.db"))
        else:
            st = warmup.open_record(os.path.join(state_dir, warmup.STORE), lift)
        job = Fill(st, permit, lift or Around(opened.closed))            # an interval named since the preview is stepped around as well
        key = REQUESTS + permit.run_id
        sent = {"n": int(led.get_meta(key) or 0)}
        host = sources.SOURCES[SOURCE]["host"]

        def mine() -> bool:
            held = active(led)
            return held is not None and held.run_id == permit.run_id

        def check():
            if not switch():
                raise BackfillBlocked("the candle backfill is disabled in configuration")
            if stop_file and os.path.exists(stop_file):
                raise BackfillBlocked("the STOP switch is set")
            if not mine():                                               # ended, over, or another one armed since: this run is not that one
                raise BackfillBlocked("the backfill authorization is closed")
            if sent["n"] >= permit.max_requests:
                raise BackfillBlocked(f"the authorization's {permit.max_requests} requests are used up")
            guards.grants_hold(control_path, guards.SOURCE_SUBJECTS[SOURCE], ("history",), PERMITS)   # withdrawn or closed: the next is not sent
            if lift is not None:                                         # revoked, or no longer adopted: the next request is not sent
                c = L.Ledger(control_path, readonly=True)
                try:
                    _lift_in_force(c, permit, now_ms=led.now())
                finally:
                    c.close()

        def counted(h, path, t):
            if h != host:
                raise BackfillBlocked(f"not the authorized host: {h}")
            sent["n"] += 1
            led.set_meta(key, str(sent["n"]))                            # counted before it leaves: a crash never gives requests back
            return get(h, path, t)

        fetch = live.candle_fetch(control_path, job.request, earliest_s=permit.first_s, get=counted, check=check, timeout=timeout, held=lift,
                                  permits=PERMITS)
        try:
            ended, why = drive(job, fetch, now_s=lambda: led.now() // 1000, sleep=sleep, pace_ms=permit.pace_ms, closes_s=permit.end_ts // 1000,
                               note=lambda kind, body: led.journal(kind, dict(body, run_id=permit.run_id, n=sent["n"])), on_request=on_request,
                               gates=lambda: live.gates_open(control_path, check, PERMITS))
        except Exception as e:  # noqa: BLE001 - the record or the ledger failed under the run: said in the report, never a silent exit
            ended, why = "failed", f"an error that is not a failed request stopped the run ({type(e).__name__}: {e})"[:300]
        if ended in ("complete", "incomplete"):                          # nothing more can be asked under it: nothing stays armed
            end(led, ended, run_id=permit.run_id)
        now_s = led.now() // 1000
        try:
            record, revisions = st.coverage(now_s), len(st.revisions(permit.first_s, permit.end_s))
        except Exception as e:  # noqa: BLE001 - a record that cannot be read is said to be so
            record, revisions = {"could_not_be_read": f"{type(e).__name__}: {e}"[:200]}, None
        report = dict(run_id=permit.run_id, ended=ended, why=why, requests_sent=sent["n"], requests_at_most=permit.max_requests,
                      warm_up_exception=permit.lift_run_id or None,
                      authorization_still_open=mine(), counts=job.counts, minutes_left_for_this_run=sorted(job.left)[:20],
                      minutes_not_confirmed_as_absent=sorted(job.unconfirmed)[:20], stream_minutes_left_unchecked=sorted(job.unchecked)[:20],
                      record=record, revisions_on_record=revisions, at_s=now_s, can_send_orders=False)
        led.journal("backfill_run_ended", {k: report[k] for k in ("run_id", "ended", "why", "requests_sent", "counts")})
        folder = os.path.join(state_dir, "backfill")
        os.makedirs(folder, exist_ok=True)
        tmp = os.path.join(folder, permit.run_id + ".json.tmp")
        with open(tmp, "w") as fh:
            json.dump(report, fh, indent=1, sort_keys=True)
        os.replace(tmp, tmp[:-4])
        return report
    finally:
        if st is not None:
            st.close()
        led.close()


# ----------------------------------------------------------------------------------- reading it back, files only
def history_evidence(state_dir: str, now_s: int) -> dict:
    """What the pilot's history gate reads: the history the frozen clock reads today, in this engine's own record,
    files only. `blockers` is empty only when all of it is on hand (`store.MinuteStore.history`) and no minute of the
    seven days the frozen clock's longest mean reads is one the venue has no candle for: the history's tolerance for
    such minutes accounts for them, and the frozen rule gives that mean no value while one is in it.

    The record of the warm-up exception (`modes/warmup.py`) is read only while the exception is in force and only at or
    after its forward start (`warmup.for_process`); otherwise this is the owner's policy, unchanged."""
    path = os.path.join(state_dir, "spot-minutes.db")
    if not os.path.exists(path):
        return dict(blockers=["no spot-minute record exists (spot-minutes.db is not there)"], history=None)
    lifted = None
    try:
        lifted = warmup.for_process(state_dir, now_s)
        st = store.MinuteStore(path, readonly=True)
        try:
            h = st.history(now_s, lifted=lifted)
            week = st.absent_in_the_longest_window(now_s, lifted=lifted)
        finally:
            st.close()
    except Exception as e:  # noqa: BLE001 - a record that cannot be read is not a history
        return dict(blockers=[f"the spot-minute record could not be read ({type(e).__name__}: {e})"[:300]], history=None)
    finally:
        if lifted is not None:
            lifted.close()
    why = []
    if not h["complete"]:
        parts = [f"{h['days_on_hand']} of the {h['days_the_clock_reads']} whole days the frozen clock reads are on hand ({h['first_day']} to {h['last_day']})"]
        if h["days_inside_the_protected_window"]:
            parts.append(f"{h['days_inside_the_protected_window']} of them lie inside the protected window, which is never read")
        if h["the_minute_before_the_first_day"] not in ("on hand", "the venue has no candle for it"):
            parts.append(f"the minute before the first of them is {h['the_minute_before_the_first_day']}")
        if h["days_inside_the_protected_window"] or h["the_minute_before_the_first_day"] == "inside the protected window":
            parts.append(f"the history is first unbroken on {h['complete_possible_from']}")
        if h["days_with_minutes_missing"]:
            parts.append(f"{h['days_with_minutes_missing']} day(s) lack {h['minutes_missing']} minute(s) (kt backfill)")
        if h["days_with_more_minutes_without_a_candle_than_accepted"]:
            parts.append(f"{h['days_with_more_minutes_without_a_candle_than_accepted']} day(s) hold more minutes without a candle than the "
                         f"{h['minutes_without_a_candle_accepted_in_a_day']} a day that are accepted without a look")
        why.append("; ".join(parts))
    if week:
        why.append(f"{len(week)} minute(s) of the seven days the frozen clock's longest mean reads have no candle at the venue (the newest "
                   f"{_utc(week[-1])}): that mean has no value until {_utc(week[-1] + (store.WEEK_MIN + 2) * 60)}, and nothing fills them")
    return dict(blockers=why, history=h)


def status(state_dir: str, now_s: int) -> dict:
    """The authorization, the last run and the record, from files only."""
    out: dict = {"can_send_orders": False, "authorization": None, "last_run": None}
    path = os.path.join(state_dir, "backfill.db")
    if os.path.exists(path) and L.is_ledger(path):
        led = L.Ledger(path, readonly=True)
        try:
            raw = led.get_meta("backfill_run")
            if raw:
                permit = json.loads(raw)
                ended = led.get_meta("backfill_ended:" + permit["run_id"])
                out["authorization"] = dict(run_id=permit["run_id"], first_minute=_utc(permit["first_s"]), end_of_the_last_minute=_utc(permit["end_s"]),
                                            open=ended is None and now_s * 1000 < permit["end_ts"], ended=ended,
                                            closes=_utc(permit["end_ts"] // 1000), requests_sent=int(led.get_meta(REQUESTS + permit["run_id"]) or 0),
                                            requests_at_most=permit["max_requests"])
                rep = os.path.join(state_dir, "backfill", permit["run_id"] + ".json")
                if os.path.exists(rep):
                    with open(rep) as fh:
                        last = json.load(fh)
                    out["last_run"] = {k: last.get(k) for k in ("run_id", "ended", "why", "requests_sent", "counts", "minutes_left_for_this_run",
                                                                "minutes_not_confirmed_as_absent", "stream_minutes_left_unchecked", "at_s")}
        finally:
            led.close()
    ev = history_evidence(state_dir, now_s)
    out["the_history"], out["what_the_pilots_history_gate_says"] = ev["history"], ev["blockers"] or "complete"
    spot = os.path.join(state_dir, "spot-minutes.db")
    if os.path.exists(spot):
        st = store.MinuteStore(spot, readonly=True)
        lifted = None
        try:
            try:
                lifted = warmup.for_process(state_dir, now_s)
            except warmup.WarmupBlocked as e:                            # reported, never read: the pilot's gate says so too
                out["warm_up_exception_record_refused"] = str(e)
            out["record"] = {k: v for k, v in st.coverage(now_s, lifted=lifted).items() if k != "the_history"}
            out["revisions_on_record"] = len(st.revisions())
        finally:
            st.close()
            if lifted is not None:
                lifted.close()
    w = warmup.status(state_dir, now_s)
    out["warm_up_exception"] = {k: w[k] for k in ("adopted_in_this_build", "in_force", "why_not")}
    return out


def render(s: dict) -> str:
    lines = ["SPOT-MINUTE HISTORY (this engine's own record; the backfill can never send an order)"]
    a = s.get("authorization")
    if a is None:
        lines.append("  authorization: none on record")
    else:
        state = "OPEN until " + a["closes"] if a["open"] else f"closed ({a['ended'] or 'its time is over'})"
        lines.append(f"  authorization {a['run_id']}: {state}; {a['first_minute']} to {a['end_of_the_last_minute']}; "
                     f"requests {a['requests_sent']} of at most {a['requests_at_most']}")
    r = s.get("last_run")
    if r:
        c = r["counts"]
        lines.append(f"  last run: {r['ended']}{' (' + r['why'] + ')' if r.get('why') else ''}; requests {r['requests_sent']}; minutes stored {c['minutes_stored']}; "
                     f"the venue has no candle for {c['minutes_the_venue_has_no_candle_for']}; revised by the venue {c['candles_the_venue_revised']} "
                     f"of {c['candles_asked_a_second_time']} asked a second time")
        left_out = {k: c[k] for k in store.ANSWER_COUNTS if c.get(k)}
        if left_out:
            lines.append("  rows left out of answers: " + ", ".join(f"{k.replace('_', ' ')} {v}" for k, v in left_out.items()))
        if r.get("minutes_left_for_this_run"):
            lines.append(f"  minutes whose rows could not be used (still missing): {c['minutes_left_because_their_rows_could_not_be_used']}")
        if c.get("answers_that_held_no_candle"):
            lines.append(f"  answers that held no candle at all: {c['answers_that_held_no_candle']} (they confirm nothing); minutes asked twice and NOT counted "
                         f"as absent: {c.get('minutes_asked_twice_and_not_confirmed_as_absent', 0)}; stream-built minutes left unchecked: "
                         f"{c.get('stream_minutes_the_history_gave_no_answer_about', 0)}")
    h = s.get("the_history")
    if h is None:
        lines.append("  the history: no record")
    else:
        lines.append(f"  the {h['days_the_clock_reads']} days the frozen clock reads today ({h['first_day']} to {h['last_day']}): {h['days_on_hand']} on hand "
                     f"({h['days_with_every_minute']} with every minute, {h['days_whole_but_for_minutes_the_venue_does_not_have']} whole but for "
                     f"{h['minutes_the_venue_has_no_candle_for']} minute(s) the venue has no candle for); "
                     f"{h['days_with_minutes_missing']} with {h['minutes_missing']} minute(s) missing; "
                     f"{h['days_inside_the_protected_window']} inside the protected window (never read)")
        if h["minutes_not_returned_and_asked_only_once"]:
            lines.append(f"  not returned and asked only once so far: {h['minutes_not_returned_and_asked_only_once']} minute(s)")
        if h.get("days_with_more_minutes_without_a_candle_than_accepted"):
            lines.append(f"  NOT on hand although every minute was answered for: {h['days_with_more_minutes_without_a_candle_than_accepted']} day(s) with more than "
                         f"{h['minutes_without_a_candle_accepted_in_a_day']} minutes without a candle. Look at them before anything else")
        lines.append(f"  the minute before the first of them (its first return): {h['the_minute_before_the_first_day']}")
        lines.append("  COMPLETE: the whole history the frozen clock reads is on hand" if h["complete"] else
                     f"  NOT COMPLETE. It can first be complete on {h['complete_possible_from']}" + (f" ({h['note']})" if h.get("note") else ""))
    rec = s.get("record")
    if rec:
        lines.append(f"  seven-day window whole now: {'yes' if rec['seven_day_window_whole'] else 'no'} ({rec['minutes_in_the_last_seven_days']} of {rec['of']} minutes); "
                     f"minutes missing in the days handed to a process: {rec['minutes_still_missing']}; candles the venue revised: {rec['candles_the_venue_revised']}")
    gate = s.get("what_the_pilots_history_gate_says")
    lines.append("  the pilot's history gate: " + ("met" if gate == "complete" else "NOT met: " + "; ".join(gate)))
    w = s.get("warm_up_exception")
    if w is not None:
        lines.append("  the Coinbase warm-up exception: " + ("IN FORCE (kt warmup status)" if w["in_force"] else f"not in force ({w['why_not']})"))
    return "\n".join(lines)
