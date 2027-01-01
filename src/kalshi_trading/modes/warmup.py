"""The Coinbase warm-up exception: PROPOSED BY THE OWNER ON 22 DECEMBER 2026, NOT ADOPTED, DISABLED BY DEFAULT.

The owner's date policy keeps every minute of the protected window [2026-12-07T00:00Z, 2026-12-30T00:00Z) out of this
engine: nothing stamped inside it is asked for, stored or read (`guards`, `strategy_a/store.py`). Under that policy the
frozen variance clock's history of 63 whole UTC days and the minute before them is first complete on 2027-03-04
(`docs/OPS_HANDOFF_COMPARISON.md`, section 6). That stays so while this exception is not adopted.

The proposed exception, and the only one: fresh Coinbase Exchange BTC-USD one-minute candles, asked of the venue's
public candle history by this engine after the official read, to initialize ONE forward start of Strategy A.

Everything it takes, before a single minute of the window can be asked for (`docs/WARMUP_EXCEPTION.md`):

  1. `ADOPTED` below is True. It is False in this build: the owner's policy is in force, and nothing here lifts
     anything, whatever is on record. Adopting the exception is a reviewed change of that one line;
  2. the owner's permission for history in force (`permissions.require`). It says nothing of the evaluation: item 3 does;
  3. the owner's statement that the official evaluation is complete and archived, and where;
  4. the owner's statement of the scope of the data permission: that it covers these dates and this use;
  5. the owner's approval of the exception for ONE forward start: a preview that shows the exact interval and its
     count, then its exact phrase within five minutes, once (`preview`, `approve`). The forward start must lie ahead.
     The approval holds on the boot of this machine it was made on, and only there: a reboot, or a server restored
     from a snapshot, ends it for good (`boot_id`). On that boot it holds only while this boot's runtime record
     (`RUN_DIR`, in memory, outside every ledger, in no snapshot or backup) shows it approved and not revoked: a ledger
     copied or restored onto the running machine never brings an approval back. Unused, it lapses 15 minutes after its
     forward start: a strategy process must have started under it by then (`LAPSE_UNUSED_S`, `record_use`);
  6. the existing, separate candle-backfill authorization (`modes/backfill.py`, `kt backfill preview --warmup-exception`),
     with its own preview, phrase, budget of requests, configuration switch and gates at every request.

A date alone does nothing. The warm-up is one input of many: nothing here makes the options input, the hourly ladder,
the release, parity, the shadow record or any other gate of the pilot ready.

What it is limited to:

  * THE INTERVAL of one forward start F, computed, never named: the 63 complete UTC days before F's own day and the
    minute before them, and the completed minutes of F's day up to F (`interval`). Only the part of it that lies
    inside the window is held under the exception; the rest is fetched under the existing policy, as today.
  * A RECORD OF ITS OWN (`STORE`), bound to that one approval, that refuses any other minute and any origin but the
    venue's history (`store.Held`, `Lift`). The engine's ordinary record never holds a minute of the window.
  * READ ONLY BY a strategy process started at or after F (`for_process`, `series.reload_minutes`) and by the
    pilot's history gate at or after F (`backfill.history_evidence`). Never by a replay, never before F, never after
    the exception is revoked or the build no longer adopts it.

What it can never be used for:

  * other dates: a minute outside the interval is refused by the record, the reader and the request;
  * another product, venue or source: BTC-USD of Coinbase Exchange's public one-minute candle history, through
    `live.candle_fetch`, only; no file is ever read into the record, research's recordings included;
  * export: no command lists its minutes; reports show counts and dates only;
  * retrospective evaluation: the forward start must lie ahead at preview and at approval, and the minutes are handed
    only to a process started at or after it;
  * feeding back: the frozen code and its loaders are unchanged, and nothing goes to research or the registered test.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone

from .. import guards, permissions
from .. import ledger as L
from ..strategy_a import sources, store

ADOPTED = False          # THE OWNER'S DATE POLICY IS IN FORCE. Adopting the exception is a reviewed change of this line.

KIND = "warmup_exception"
PERMITS = ("history",)                           # the owner's permission it would stand on (`permissions.USES`)
ENV, ACCOUNT = "coinbase-exchange-public", "none"
PRODUCT, VENUE, GRANULARITY_S, SOURCE = "BTC-USD", "Coinbase Exchange", 60, "coinbase_candles"
STORE = "warmup-exception.db"            # the one file that can hold a minute of the protected window
META, REVOKED = "warmup_exception", "warmup_exception_revoked:"
USED = "warmup_exception_used:"          # + run id: the first strategy process handed its minutes, when and on which boot
BOUND = "warmup_exception_record"        # in the record's own notes: the approval it was made under
ARM_WITHIN_MS = 300_000                  # the approval within five minutes of its preview: PROVISIONAL (owner, 22 December 2026)
LEAD_MOST_S = 7 * 86_400                 # a forward start at most a week after the approval: PROVISIONAL (owner, 22 December 2026)
LAPSE_UNUSED_S = 900                     # unused, an approval lapses 15 minutes after its forward start (owner, 22 December 2026)
BOOT_ID_PATH = guards.BOOT_ID_PATH
RUN_DIR = "/run/kt-warmup"   # THIS BOOT'S RUNTIME RECORD: /run is memory, emptied at every boot and in no snapshot or file backup.
                             # Not created by any install yet: adopting the exception adds it (user kt, mode 0700); until then no
                             # approval can be made, and none is in force (docs/WARMUP_EXCEPTION.md, "Same-boot rollback")
STATED_LEAST = 20
DAY_S = store.DAY_S
WINDOW_FIRST_S = guards.PROTECTED_START_MS // 1000                       # 2026-12-07T00:00Z
WINDOW_END_S = guards.PROTECTED_END_MS // 1000                           # 2026-12-30T00:00Z
FIRST_FORWARD_S = guards.EARLIEST_ACK_MS // 1000                         # the day of the official read
NOT_NEEDED_FROM_S = (WINDOW_END_S // DAY_S + 1 + store.CLOCK_DAYS) * DAY_S   # 2027-03-04: the policy alone gives the whole history


class WarmupBlocked(guards.IsolationError):
    pass


def _utc(s: int) -> str:
    return datetime.fromtimestamp(int(s), timezone.utc).strftime("%Y-%m-%dT%H:%MZ")


def _utc_s(s: int) -> str:
    return datetime.fromtimestamp(int(s), timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def boot_id() -> str | None:
    """This boot of this machine (`guards.boot_id`). None when it cannot be read: then no approval is made, and none is in
    force."""
    return guards.boot_id(BOOT_ID_PATH)


def _hash(d: dict) -> str:
    return hashlib.sha256(json.dumps(d, sort_keys=True).encode()).hexdigest()


def _run_name(run_id: str, what: str) -> str:
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,80}", str(run_id)):
        raise WarmupBlocked("an approval's run id is not one this build makes")
    return os.path.join(RUN_DIR, f"{what}-{run_id}")


def _runtime_ok() -> bool:
    """This boot's runtime record can be read and written: a directory of its own, not a link."""
    try:
        st = os.lstat(RUN_DIR)
    except OSError:
        return False
    return stat.S_ISDIR(st.st_mode) and os.access(RUN_DIR, os.R_OK | os.W_OK | os.X_OK)


def _runtime_write(run_id: str, what: str, text: str) -> None:
    """One marker of this boot's runtime record, written once (never replaced): raises OSError when it cannot be."""
    fd = os.open(_run_name(run_id, what), os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        os.write(fd, text.encode())
        os.fsync(fd)
    finally:
        os.close(fd)


def runtime_marks(run_id: str) -> tuple[str | None, bool] | None:
    """What this boot's runtime record says of one approval: (the record digest it was approved with, or None;
    revoked on this boot). None when the record cannot be read: then no approval is in force."""
    if not _runtime_ok():
        return None
    try:
        with open(_run_name(run_id, "approved")) as fh:
            approved = fh.read().strip() or None
    except FileNotFoundError:
        approved = None
    except OSError:
        return None
    return approved, os.path.lexists(_run_name(run_id, "revoked"))


def phrase(run_id: str, preview_hash: str) -> str:
    return f"WARMUP EXCEPTION {run_id} {preview_hash[:16]}"


# ----------------------------------------------------------------------------------- the interval, arithmetic only
def interval(forward_start_s: int) -> dict:
    """What one forward start needs, and which part of it only the exception could give. Arithmetic on dates: no
    record, no network, usable while the exception is not adopted.

      first minute    (F's UTC day - 63 days) - 1 minute: the minute before the 63 complete days gives the oldest
                      its first return (`store.py`);
      end             F rounded down to its minute: every minute that has COMPLETED by F, and none after;
      expected        (end - first) / 60 minutes = 1 + 63 x 1440 + the minutes of F's day before F.

    The part inside the window is held under the exception; the part before the window and the part after it are
    fetched under the existing policy (`kt backfill`, and the live run's own warm-up for the newest minutes)."""
    f = int(forward_start_s)
    if f < FIRST_FORWARD_S:
        raise WarmupBlocked(f"a forward start before {_utc(FIRST_FORWARD_S)}: the exception is for a start after the official read")
    if f >= NOT_NEEDED_FROM_S:
        raise WarmupBlocked(f"from {_utc(NOT_NEEDED_FROM_S)} the owner's policy alone gives the whole history: the exception is not needed and is not used")
    day = f // DAY_S * DAY_S
    first, end = day - store.CLOCK_DAYS * DAY_S - 60, f // 60 * 60
    lifted = (max(first, WINDOW_FIRST_S), WINDOW_END_S)                  # never empty before NOT_NEEDED_FROM_S
    before = [(first, WINDOW_FIRST_S)] if first < WINDOW_FIRST_S else []
    after = [(WINDOW_END_S, end)] if WINDOW_END_S < end else []
    mins = lambda rs: sum((b - a) // 60 for a, b in rs)                  # noqa: E731
    n = (end - first) // 60
    assert n == mins(before) + mins([lifted]) + mins(after) == 1 + store.CLOCK_DAYS * 1440 + (end - day) // 60
    return dict(forward_start_s=f, forward_start=datetime.fromtimestamp(f, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                first_minute_s=first, end_s=end, first_minute=_utc(first), last_minute=_utc(end - 60), minutes_expected=n,
                made_of=dict(the_minute_before_the_63_days=1, complete_utc_days=store.CLOCK_DAYS, minutes_of_those_days=store.CLOCK_DAYS * 1440,
                             completed_minutes_of_the_forward_starts_own_day=(end - day) // 60),
                held_under_the_exception=dict(first_minute=_utc(lifted[0]), last_minute=_utc(lifted[1] - 60), range_s=list(lifted),
                                              minutes=mins([lifted]), requests_expected=-(-mins([lifted]) // store.Backfill.CHUNK)),
                fetched_under_the_existing_policy=dict(ranges=[dict(first_minute=_utc(a), last_minute=_utc(b - 60), range_s=[a, b], minutes=(b - a) // 60)
                                                               for a, b in before + after], minutes=mins(before) + mins(after)),
                product=PRODUCT, venue=VENUE, granularity_s=GRANULARITY_S, without_the_exception_complete_from=_utc(NOT_NEEDED_FROM_S))


# ----------------------------------------------------------------------------------- what the exception permits
@dataclass(frozen=True)
class Lift(store.Held):
    """The exception in force for one approved forward start: it holds the minutes of [first_s, end_s), all of them
    inside the protected window, and nothing else. A `store.Held`, so that the record, the reader of answers and the
    request (`live.candle_fetch`) apply it the same way."""
    run_id: str
    forward_start_s: int
    first_s: int
    end_s: int
    interval_first_s: int
    interval_end_s: int
    record_hash: str

    name = "the approved warm-up exception"

    def holds(self, t: int) -> bool:
        t = int(t)
        return t % 60 == 0 and self.first_s <= t < self.end_s and store.protected_minute(t)

    def parts(self, a: int, b: int) -> list[tuple[int, int]]:
        lo, hi = max(int(a), self.first_s), min(int(b), self.end_s)
        return [(lo, hi)] if lo < hi else []

    def refusal(self, t: int) -> str:
        return f"a spot minute at {t} is not one the warm-up exception {self.run_id} holds: not stored"


def _adopted() -> None:
    if ADOPTED is not True:
        raise WarmupBlocked("the warm-up exception is not adopted in this build (modes/warmup.py: ADOPTED = False): "
                            "the owner's date policy is in force, and nothing of the protected window is asked for or held")


def _stated(text, what: str) -> str:
    said = " ".join(str(text or "").split())
    if len(said) < STATED_LEAST:
        raise WarmupBlocked(f"state {what} in your own words (at least {STATED_LEAST} characters). The engine cannot verify it and records it")
    return said


def on_record(control) -> dict | None:
    """The approval on record, as written, whatever its state: for status and for refusals."""
    raw = control.get_meta(META) if control is not None else None
    return json.loads(raw) if raw else None


def use_on_record(control, run_id) -> dict | None:
    """The start that used the approval `run_id` (`record_use`), or None."""
    raw = control.get_meta(USED + str(run_id)) if control is not None else None
    return json.loads(raw) if raw else None


def why_not(control, *, now_ms: int | None = None) -> str:
    """Why no exception is in force, in words; empty when one is. `now_ms` is the caller's clock (the ledger's by
    default)."""
    if ADOPTED is not True:
        return "not adopted in this build: the owner's date policy is in force"
    try:
        permissions.require(control, PERMITS)
    except guards.NotReleased:
        return "no permission for history is in force"
    return _why_not_the_approval(control, now_ms)


def _why_not_the_approval(control, now_ms: int | None = None) -> str:
    """The same of the approval on record alone, whatever is permitted. A restart of the machine ends both the permission
    and the approval, and the approval's own end is then written into the ledger (`revoke_ended`)."""
    rec = on_record(control)
    if rec is None:
        return "no approval is on record"
    if control.get_meta(REVOKED + str(rec.get("run_id"))):
        return f"the approval {rec.get('run_id')} was revoked"
    body = {k: v for k, v in rec.items() if k != "record_hash"}
    if rec.get("record_hash") != _hash(body):
        return "the approval on record does not match its own digest: it is not used"
    if (rec.get("product"), rec.get("venue"), rec.get("granularity_s"), rec.get("source")) != (PRODUCT, VENUE, GRANULARITY_S, SOURCE):
        return "the approval on record names another product, venue or source: it is not used"
    try:
        want = interval(int(rec["forward_start_s"]))
    except (WarmupBlocked, KeyError, TypeError, ValueError):
        return "the approval on record names no valid forward start: it is not used"
    if [rec.get("first_s"), rec.get("end_s")] != want["held_under_the_exception"]["range_s"] or \
            [rec.get("interval_first_s"), rec.get("interval_end_s")] != [want["first_minute_s"], want["end_s"]]:
        return "the interval on record is not the one its forward start needs: it is not used"
    if not rec.get("boot_id") or rec.get("boot_id") != boot_id():
        return (f"the approval {rec.get('run_id')} was made on another boot of this machine (a reboot, or a server restored from a "
                "snapshot): it is never in force again, whatever its record says; approve afresh")
    try:
        marks = runtime_marks(rec["run_id"])
    except WarmupBlocked as e:
        return f"the approval on record names {e}: it is not used"
    if marks is None:
        return f"this boot's runtime record ({RUN_DIR}) cannot be read: no approval is in force"
    if marks[1]:
        return (f"the approval {rec['run_id']} was revoked on this boot (this boot's runtime record says so, whatever a ledger holds): "
                "it is never in force again; approve afresh")
    if marks[0] != rec["record_hash"]:
        return (f"the approval {rec['run_id']} is not in this boot's runtime record: a ledger copied or restored onto this machine never "
                "brings an approval back; approve afresh")
    used = use_on_record(control, rec["run_id"])
    now = control.now() if now_ms is None else int(now_ms)
    lapse = int(rec["forward_start_s"]) + LAPSE_UNUSED_S
    if (used is None or used.get("boot_id") != rec["boot_id"]) and now >= lapse * 1000:
        return (f"the approval {rec.get('run_id')} lapsed unused at {_utc_s(lapse)}: no strategy process started under it within "
                f"{LAPSE_UNUSED_S // 60} minutes of its forward start")
    return ""


def current(control, *, now_ms: int | None = None) -> Lift | None:
    """The exception in force, or None: then every record, reader and request behaves exactly as the owner's policy
    says. In force means: adopted in this build, the permission for history in force, an approval on record that matches its digest
    and the interval its forward start needs, for BTC-USD of Coinbase Exchange's one-minute history, not revoked,
    made on this boot of this machine, and either used by a strategy process or not yet 15 minutes past its forward
    start."""
    if why_not(control, now_ms=now_ms):
        return None
    rec = on_record(control)
    return Lift(rec["run_id"], int(rec["forward_start_s"]), int(rec["first_s"]), int(rec["end_s"]), int(rec["interval_first_s"]),
                int(rec["interval_end_s"]), rec["record_hash"])


# ----------------------------------------------------------------------------------- the owner's approval
def preview(control, *, forward_start_s: int, evaluation_archived: str, permission_scope: str) -> dict:
    """What the owner is asked to approve. Asks nothing of any host and holds nothing; creates an unused authorization
    in the control ledger that expires in five minutes."""
    _adopted()
    opened = permissions.require(control, PERMITS)
    now = control.now()
    guards.assert_ts_allowed(now, "a warm-up exception")
    archived = _stated(evaluation_archived, "that the official evaluation is complete and archived, and where (--evaluation-archived)")
    scope = _stated(permission_scope, "the scope of the venue's data permission, and that it covers these dates and this use (--permission-scope)")
    f = int(forward_start_s)
    if f * 1000 < now:
        raise WarmupBlocked("the forward start has passed: the exception initializes a run that has not begun, never a look back")
    if f * 1000 > now + LEAD_MOST_S * 1000:
        raise WarmupBlocked(f"a forward start at most {LEAD_MOST_S // 86_400} days ahead: approve the exception close to the start it is for")
    if f * 1000 < opened.ts:
        raise WarmupBlocked("a forward start before the permission for history began")
    held = on_record(control)
    if held is not None and not control.get_meta(REVOKED + str(held.get("run_id"))):
        raise WarmupBlocked("a warm-up exception is already approved: revoke it first (kt warmup revoke)")
    if boot_id() is None:
        raise WarmupBlocked(f"this machine's boot cannot be identified ({BOOT_ID_PATH}): an approval holds only on the boot it is made "
                            "on, so none can be made here")
    iv = interval(f)
    spec = sources.SOURCES[SOURCE]
    run_id = "warmup-" + uuid.uuid4().hex[:16]
    p = dict(run_id=run_id, kind=KIND, adopted_in_this_build=True, product=PRODUCT, venue=VENUE, granularity_s=GRANULARITY_S, source=SOURCE,
             host=spec["host"], path=spec["path"], interval=iv, evaluation_archived_stated_by_the_owner=archived,
             data_permission_scope_stated_by_the_owner=scope, statements_note="the owner's statements; this engine has not verified them",
             opened_by=opened.words(), opened_ts=opened.ts, can_send_orders=False,
             what_it_permits=f"holding the {iv['held_under_the_exception']['minutes']} one-minute candles of {iv['held_under_the_exception']['first_minute']} "
                             f"to {iv['held_under_the_exception']['last_minute']} (inside the protected window), asked afresh of the venue under a "
                             f"separate backfill authorization, in a record of their own, read only by a strategy process started at or after "
                             f"{iv['forward_start']} and by the pilot's history gate from then",
             lapses_unused_at=_utc_s(f + LAPSE_UNUSED_S),
             holds_on=("this boot of this machine only: a reboot, or a server restored from a snapshot, ends it for good, whatever "
                       "the restored disk holds"),
             what_it_does_not=("ask for anything by itself; permit any other minute, product, venue or source; import any file; export the minutes; "
                               "evaluate the strategy over any past period; make the options input, the ladder, parity, the shadow record or "
                               "any other gate ready; change the frozen code, research's records or the registered test"),
             expires_ts=now + ARM_WITHIN_MS)
    h = _hash(p)
    control.create_authorization(run_id=run_id, kind=KIND, preview_hash=h, account=ACCOUNT, env=ENV, expires_ts=p["expires_ts"], preview=p)
    return dict(p, preview_hash=h, approval_phrase=phrase(run_id, h))


def approve(control, *, run_id: str, approval: str) -> Lift:
    """Consume the single-use preview and put the approval on record, in one transaction. Nothing is asked of any host."""
    row = control.db.execute("SELECT * FROM authorizations WHERE run_id=?", (run_id,)).fetchone()
    if row is None or row["kind"] != KIND:
        raise WarmupBlocked("unknown warm-up exception preview")
    stored = json.loads(row["preview"])
    if approval.strip() != phrase(run_id, row["preview_hash"]) or _hash(stored) != row["preview_hash"]:
        raise WarmupBlocked("approval does not match this exact preview")
    _adopted()
    permissions.require(control, PERMITS)
    now = control.now()
    iv = stored["interval"]
    if iv["forward_start_s"] * 1000 < now:
        raise WarmupBlocked("the forward start has passed: the exception initializes a run that has not begun, never a look back")
    held = on_record(control)
    if held is not None and not control.get_meta(REVOKED + str(held.get("run_id"))):
        raise WarmupBlocked("a warm-up exception is already approved: revoke it first (kt warmup revoke)")
    boot = boot_id()
    if boot is None:
        raise WarmupBlocked(f"this machine's boot cannot be identified ({BOOT_ID_PATH}): an approval holds only on the boot it is made "
                            "on, so none is made")
    if not _runtime_ok():
        raise WarmupBlocked(f"this boot's runtime record ({RUN_DIR}) cannot be written: an approval holds only while it is there, so "
                            "none is made")
    rec = dict(run_id=run_id, product=PRODUCT, venue=VENUE, granularity_s=GRANULARITY_S, source=SOURCE, forward_start_s=iv["forward_start_s"],
               interval_first_s=iv["first_minute_s"], interval_end_s=iv["end_s"], first_s=iv["held_under_the_exception"]["range_s"][0],
               end_s=iv["held_under_the_exception"]["range_s"][1], minutes_expected=iv["minutes_expected"],
               minutes_held_under_the_exception=iv["held_under_the_exception"]["minutes"], preview_hash=row["preview_hash"],
               evaluation_archived_stated_by_the_owner=stored["evaluation_archived_stated_by_the_owner"],
               data_permission_scope_stated_by_the_owner=stored["data_permission_scope_stated_by_the_owner"], approved_ts=now,
               boot_id=boot, lapses_unused_s=iv["forward_start_s"] + LAPSE_UNUSED_S)
    rec["record_hash"] = _hash(rec)

    def put(db):
        db.execute("INSERT INTO meta(k,v) VALUES(?,?) ON CONFLICT(k) DO UPDATE SET v=excluded.v", (META, json.dumps(rec, sort_keys=True)))
        control.journal("warmup_exception_approved", {k: rec[k] for k in ("run_id", "forward_start_s", "first_s", "end_s", "minutes_expected", "record_hash")})
    try:
        control.consume_authorization(run_id=run_id, kind=KIND, preview_hash=row["preview_hash"], account=ACCOUNT, env=ENV, then=put)
    except L.AuthorizationError as e:
        raise WarmupBlocked(str(e)) from e
    try:                                                                 # after the record: a crash between them leaves it not in force
        _runtime_write(run_id, "approved", rec["record_hash"])
    except OSError as e:
        raise WarmupBlocked(f"the approval was recorded but this boot's runtime record could not be written ({e.__class__.__name__}): "
                            "it is not in force; revoke it and approve afresh") from e
    lift = current(control)
    if lift is None or lift.run_id != run_id:                            # never: the record above is what `current` reads
        raise WarmupBlocked(f"the approval was recorded but is not in force: {why_not(control)}")
    return lift


def revoke(control, why: str) -> str | None:
    """End the approval on record, whatever its state: its run id, or None when there is none or it was revoked. Its
    record of minutes stays on disk, read by nothing, until the owner removes it (`STORE`)."""
    rec = on_record(control)
    if rec is None:
        return None
    try:                                                                 # first in this boot's runtime record: no ledger copied back undoes it
        _runtime_write(str(rec.get("run_id")), "revoked", json.dumps({"why": str(why)[:300], "ts": control.now()}))
    except (OSError, WarmupBlocked):                                     # already there, or no runtime record: the ledger still says so
        pass
    if control.get_meta(REVOKED + str(rec.get("run_id"))):
        return None
    control.set_meta(REVOKED + str(rec["run_id"]), json.dumps({"why": str(why)[:300], "ts": control.now()}))
    control.journal("warmup_exception_revoked", {"run_id": rec["run_id"], "why": str(why)[:300]})
    return rec["run_id"]


def revoke_unless_adopted(control, why: str) -> str | None:
    """At every disarm and every restart (`kt disarm`, `kt recover`): a build that does not adopt the exception revokes
    an approval still on record, for good. Its minutes were not read by that build anyway (`current`); revoked, they
    are not read by a later build that adopts the exception again either: that one needs a new preview and approval.
    Returns the run id revoked, or None. A build that adopts the exception leaves its approval as it is."""
    if ADOPTED is True:
        return None
    return revoke(control, f"{why}: the build at this {why} does not adopt the warm-up exception")


def revoke_ended(control, why: str) -> tuple[str, str] | None:
    """At every disarm and every restart, in a build that adopts the exception: an approval that can never be in force
    again (made on another boot, or lapsed unused) is revoked for good, so that the ledger says so and no later clock
    or record can make it look otherwise. Returns (run id, reason), or None."""
    if ADOPTED is not True:
        return None
    rec = on_record(control)
    if rec is None or control.get_meta(REVOKED + str(rec.get("run_id"))):
        return None
    why_now = _why_not_the_approval(control)
    if any(w in why_now for w in ("another boot", "lapsed unused", "runtime record")):
        revoke(control, f"{why}: {why_now}")
        return rec["run_id"], why_now
    return None


def record_use(control, lift: Lift, now_s: int) -> dict:
    """Put on record, BEFORE any minute of the exception is handed, that a strategy process started at `now_s` uses
    `lift`; from then on it does not lapse unused. Written once: a later start under it (a restart of the forward run)
    finds it there. Raises WarmupBlocked when the approval is not in force by then (it lapsed a moment ago, say)."""
    with control.tx() as db:
        why = why_not(control, now_ms=int(now_s) * 1000)
        if why or current(control, now_ms=int(now_s) * 1000) != lift:
            raise WarmupBlocked(f"the warm-up exception is not in force at this start: {why or 'another approval is on record'}")
        had = use_on_record(control, lift.run_id)
        if had is not None:
            return had
        if int(now_s) < lift.forward_start_s:
            raise WarmupBlocked("a process started before the forward start does not use the exception")
        use = dict(run_id=lift.run_id, process_start_s=int(now_s), boot_id=boot_id())
        db.execute("INSERT INTO meta(k,v) VALUES(?,?)", (USED + lift.run_id, json.dumps(use, sort_keys=True)))
        control.journal("warmup_exception_used", {"run_id": lift.run_id, "process_start_s": int(now_s)})
        return use


# ----------------------------------------------------------------------------------- its record
def open_record(path: str, lift: Lift, *, readonly: bool = False) -> store.MinuteStore:
    """The exception's own record of minutes, bound to ONE approval: made under another (an earlier forward start, a
    revoked approval), it is refused, never reused or widened. It holds what `lift` holds and nothing else."""
    if os.path.basename(path) != STORE:
        raise WarmupBlocked(f"the warm-up exception's minutes are kept in {STORE} only")
    if readonly and not os.path.exists(path):
        raise WarmupBlocked("no record of the warm-up exception's minutes exists yet")
    st = store.MinuteStore(path, readonly=readonly, held=lift)
    try:
        bound = dict(st.db.execute("SELECT key, value FROM notes WHERE key = ?", (BOUND,))).get(BOUND)
        if bound is None and not readonly:
            with st._writing():
                st.db.execute("INSERT INTO notes VALUES (?, ?)", (BOUND, json.dumps({"run_id": lift.run_id, "record_hash": lift.record_hash})))
            bound = json.dumps({"run_id": lift.run_id, "record_hash": lift.record_hash})
        if bound is None or json.loads(bound) != {"run_id": lift.run_id, "record_hash": lift.record_hash}:
            raise WarmupBlocked(f"{STORE} was made under another approval of the exception: it is not reused. Move it aside "
                                "(it is read by nothing while its approval is not in force), then approve afresh")
        stray = st.db.execute("SELECT COUNT(*) FROM minutes WHERE t < ? OR t >= ?", (lift.first_s, lift.end_s)).fetchone()[0]
        if stray:
            raise WarmupBlocked(f"{STORE} holds {stray} minute(s) outside the approved interval: it is not read")
    except BaseException:
        st.close()
        raise
    return st


def for_process(state_dir: str, now_s: int, *, control_path: str | None = None, starting: bool = False) -> store.MinuteStore | None:
    """The exception's record, read-only, for a strategy process started at `now_s` (`starting`) or the pilot's
    history gate at `now_s`: only while the exception is in force and only AT OR AFTER its forward start. None
    otherwise, and the caller then reads exactly what the owner's policy gives it. A starting process puts its use on
    record first (`record_use`); if that cannot be written, it raises and nothing is handed."""
    if ADOPTED is not True:
        return None
    control_path = control_path or os.path.join(state_dir, "control.db")
    if not os.path.exists(control_path):
        return None
    path = os.path.join(state_dir, STORE)
    control = L.Ledger(control_path, readonly=not starting)
    try:
        lift = current(control, now_ms=int(now_s) * 1000)
        if lift is None or int(now_s) < lift.forward_start_s or not os.path.exists(path):
            return None
        if starting:
            try:
                record_use(control, lift, now_s)
            except WarmupBlocked:                                        # not in force by now: the owner's policy, as for anyone
                return None
    finally:
        control.close()
    return open_record(path, lift, readonly=True)


def needed_from(now_s: int) -> int:
    """The oldest minute a strategy process started at `now_s` reads: the minute before the 63 whole UTC days before
    its own day. The same arithmetic as `interval`, for the ACTUAL start, which may be later than the approved one."""
    return (int(now_s) // DAY_S - store.CLOCK_DAYS) * DAY_S - 60


def hand_over_rows(main: store.MinuteStore, lifted: store.MinuteStore | None, from_s: int, to_s: int, now_s: int) -> list[list]:
    """The minutes a strategy process started at `now_s` is handed: the ordinary record's, and, under the exception in
    force, its record's minutes of the window, in time order. Before the forward start the exception's minutes are
    refused: they initialize a forward run, never a look back. Of the exception's minutes only those THIS start needs
    are handed: from the minute before its own 63 days (`needed_from`). A start later than the approved one, on a later
    UTC day, needs fewer of them, and the older ones it holds stay where they are."""
    rows = main.load(from_s, to_s)
    if lifted is None:
        return rows
    lift = lifted.held
    if not isinstance(lift, Lift) or int(now_s) < lift.forward_start_s:
        raise WarmupBlocked("the warm-up exception's minutes are handed only to a strategy process started at or after its forward start")
    extra = [r for r in lifted.load(max(int(from_s), needed_from(now_s)), to_s) if lift.holds(r[0])]
    if {r[0] for r in rows} & {r[0] for r in extra}:
        raise WarmupBlocked("a minute is in both records: neither is handed over")    # never: the two hold disjoint minutes
    return sorted(rows + extra, key=lambda r: r[0])


# ----------------------------------------------------------------------------------- what is on record, files only
def status(state_dir: str, now_s: int) -> dict:
    """The exception's state, its interval and, at its forward start, how much of the history the two records hold.
    Counts and dates only: no price."""
    out: dict = dict(adopted_in_this_build=ADOPTED is True, in_force=False, why_not=None, approval=None, at_the_forward_start=None,
                     not_decided_by_the_warm_up=["the owner's permissions", "the options input", "the hourly ladder", "parity",
                                                 "the shadow record and its healthy markets", "Stage B", "the pilot's own approval and arm"],
                     can_send_orders=False)
    control_path = os.path.join(state_dir, "control.db")
    if not os.path.exists(control_path) or not L.is_ledger(control_path):
        out["why_not"] = "no control ledger"
        return out
    control = L.Ledger(control_path, readonly=True)
    try:
        rec, why, lift = on_record(control), why_not(control, now_ms=int(now_s) * 1000), current(control, now_ms=int(now_s) * 1000)
        used = use_on_record(control, rec["run_id"]) if rec is not None else None
    finally:
        control.close()
    out["why_not"] = why or None
    out["in_force"] = lift is not None
    if rec is not None:
        out["approval"] = {k: rec.get(k) for k in ("run_id", "forward_start_s", "interval_first_s", "interval_end_s", "first_s", "end_s",
                                                   "minutes_expected", "minutes_held_under_the_exception", "approved_ts")}
        out["approval"]["forward_start"] = _utc(rec["forward_start_s"]) if "forward_start_s" in rec else None
        out["approval"]["lapses_unused_at"] = _utc_s(rec["lapses_unused_s"]) if "lapses_unused_s" in rec else None
        out["approval"]["made_on_this_boot"] = bool(rec.get("boot_id")) and rec.get("boot_id") == boot_id()
        try:
            marks = runtime_marks(rec["run_id"])
        except WarmupBlocked:
            marks = None
        out["approval"]["in_this_boot_s_runtime_record"] = (None if marks is None else
                                                            "revoked" if marks[1] else "approved" if marks[0] == rec.get("record_hash") else "absent")
        out["approval"]["used_by_a_process_started_at"] = _utc_s(used["process_start_s"]) if used else None
    path = os.path.join(state_dir, STORE)
    out["record_on_disk"] = os.path.exists(path)
    if lift is not None and os.path.exists(path):
        main_path = os.path.join(state_dir, "spot-minutes.db")
        try:
            lifted = open_record(path, lift, readonly=True)
        except WarmupBlocked as e:                                       # reported, never read
            out["record_refused"] = str(e)
            return out
        main = store.MinuteStore(main_path, readonly=True) if os.path.exists(main_path) else None
        try:
            held = lifted.db.execute("SELECT COUNT(*) FROM minutes").fetchone()[0]
            gone = lifted.db.execute("SELECT COUNT(*) FROM absent WHERE tries >= ?", (store.ABSENT_CONFIRMED,)).fetchone()[0]
            out["record"] = dict(minutes_held=held, minutes_the_venue_has_no_candle_for=gone,
                                 minutes_missing=sum((b - a) // 60 for a, b in lifted.missing(lift.first_s, lift.end_s)),
                                 of=(lift.end_s - lift.first_s) // 60)
            if main is not None:
                h = main.history(lift.forward_start_s, lifted=lifted)
                out["at_the_forward_start"] = {k: h[k] for k in ("first_day", "last_day", "days_on_hand", "days_the_clock_reads",
                                                                 "days_held_under_the_warm_up_exception", "the_minute_before_the_first_day",
                                                                 "days_with_minutes_missing", "minutes_missing", "complete")}
        finally:
            lifted.close()
            if main is not None:
                main.close()
    return out


def render(s: dict) -> str:
    lines = ["THE COINBASE WARM-UP EXCEPTION (proposed 22 December 2026; it can never send an order)"]
    lines.append("  adopted in this build: " + ("YES" if s["adopted_in_this_build"] else "NO: the owner's date policy is in force"))
    lines.append("  in force: " + ("YES" if s["in_force"] else f"no ({s['why_not']})"))
    a = s.get("approval")
    if a:
        lines.append(f"  approval {a['run_id']}: forward start {a['forward_start']}; {a['minutes_expected']} minutes in all, "
                     f"{a['minutes_held_under_the_exception']} of them inside the protected window")
        used = a.get("used_by_a_process_started_at")
        lines.append(f"  used: {'by a process started at ' + used if used else 'not yet; unused, it lapses at ' + str(a.get('lapses_unused_at'))}; "
                     f"made on this boot: {'yes' if a.get('made_on_this_boot') else 'NO (a reboot or a restored snapshot ends it)'}")
        rt = a.get("in_this_boot_s_runtime_record")
        lines.append("  this boot's runtime record: " + {"approved": "approved", "revoked": "REVOKED on this boot",
                                                        "absent": "NOT THERE (a ledger copied or restored onto this machine brings nothing back)"}
                     .get(rt, f"cannot be read ({RUN_DIR})"))
    if s.get("record_refused"):
        lines.append(f"  its record is REFUSED and read by nothing: {s['record_refused']}")
    r = s.get("record")
    if r:
        lines.append(f"  its record: {r['minutes_held']} of {r['of']} minutes held, {r['minutes_the_venue_has_no_candle_for']} the venue has no candle for, "
                     f"{r['minutes_missing']} missing")
    h = s.get("at_the_forward_start")
    if h:
        lines.append(f"  at the forward start, the 63 days {h['first_day']} to {h['last_day']}: {h['days_on_hand']} on hand "
                     f"({h['days_held_under_the_warm_up_exception']} of them under the exception); the minute before them: "
                     f"{h['the_minute_before_the_first_day']}; " + ("COMPLETE" if h["complete"] else f"NOT complete ({h['minutes_missing']} minute(s) missing)"))
    lines.append("  NOT decided by the warm-up: " + "; ".join(s["not_decided_by_the_warm_up"]))
    return "\n".join(lines)

