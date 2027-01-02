"""BTC shadow mode: READ-ONLY paper trading of Strategy A, under the owner's permission for it only.

Shadow has its own authorization kind and its own permit type, and neither can send an order:
  * `ShadowPermit` is not an `engine.WritePermit`. The order engine and the Kalshi client accept a WritePermit and
    nothing else, and "shadow" is not a mode the engine knows (`engine.MODE_ENVS`).
  * A shadow run holds an exchange client only through `ReadOnlyApi`, which passes reads on and refuses the rest.
  * What a shadow run records is paper: the rule's decisions, the frozen one-second simulation and a capped paper
    pilot on an in-process mock exchange (`modes/pilot_run.MarketRun` with no actual engine).

Arming shadow needs, all at once: the owner's permission for visible paper (`permissions.py`), an artifact the owner
approved for paper trading, verified parity for the wrapper as it is on disk now, every input the rule reads reported
ready, and the exact phrase of a fresh preview. A calendar date enables nothing. There is no fallback input and no
substitute model.

The OBSERVE phase is a smaller authorization of the same kind, for the time before every input is ready. It needs a
permission too (visible paper: what it reports of each market can be read), the owner's approval of the artifact for
infrastructure development and verified parity,
but not ready inputs: finding out whether they are is what it is for. A run armed for it receives the permitted
sources, fills the spot record and counts what each market's inputs looked like. It records no decision, no paper
order and no profit or loss (`modes/series.py`), and the model stays unarmed. It never opens the options source.

A BLIND observation (`modes/blind.py`) is an observe run under the permission of that name: what the rule answers and how
each market ended are sealed to a public key the owner was shown in the preview, and only the health of the feeds can be read.
"""
from __future__ import annotations

import hashlib
import json
import os
import uuid
from dataclasses import asdict, dataclass

from .. import fivepm, guards, permissions
from .. import ledger as L
from ..engine import PermitError
from ..strategy import approval_scope, approved_pin
from ..strategy_a import sources

KIND = "shadow"
SERIES = "KXBTC15M"
LADDER_SERIES = "KXBTCD"
USE = "paper-trading"
PHASES = {"paper": USE, "observe": "infrastructure-development"}       # phase -> what the owner's approval must cover
OBSERVE_SOURCES = ("kalshi", "kalshi_rest", "kalshi_hourly", "kalshi_hourly_candles", "coinbase", "kraken", "bitstamp", "coinbase_candles")
ARM_WITHIN_MS = 300_000
MAX_WINDOW_MS = 31 * 24 * 3_600_000
READS = frozenset({"get_market", "get_order", "find_order_by_client_id", "resting_orders", "get_fills", "get_position",
                   "get_balance", "get_settlement", "account_identity", "ping_market", "get_limits", "ws_headers", "markets_text",
                   "candles_text"})

# Every input the rule reads (strategy_a/sources.py) and the history it needs before its first eligible second.
INPUTS = {
    **{name: (spec["carries"], spec["status"]) for name, spec in sources.SOURCES.items() if name != "deribit" and spec.get("rule_input", True)},
    "options": (sources.SOURCES["deribit"]["carries"],
                sources.SOURCES["deribit"]["rights"] + ". The rule is not allowed to fall back silently to its realized-variance value"),
    "warmup": ("one-minute spot history before the first eligible second",
               "BLOCKED: the frozen clock reads 63 days back (seven days of means, each day's seasonal term from the 56 before "
               "it; exactly, the 63 whole days before today and one minute more) and has no value before the last seven are "
               "whole. The history is obtained under a permission only (the live record, and `kt backfill` under its own "
               "authorization); a new start is never assumed to be warm, and 7-29 December 2026 can never be read, so that "
               "history is first unbroken on 4 March 2027. The pilot asks for all of it (the owner's instruction of "
               "21 December 2026)"),
}


class ShadowBlocked(guards.IsolationError):
    pass


class GateUnread(RuntimeError):
    """Whether the permission of a run still stands could not be read (`permissions.CannotTell`). The run stopped there, as it
    does at a closed gate. But nobody ended the permission, so this is a fault of the process and not the end of the run."""


@dataclass(frozen=True)
class ShadowPermit:
    """Permission to observe and to paper-trade. It carries nothing an order needs and nothing accepts it for one."""
    run_id: str
    env: str
    account: str
    series: str
    start_ts: int
    end_ts: int
    model_pin: str
    resume_after_restart: bool = False
    phase: str = "paper"
    five_pm_policy: str | None = None    # the 5 pm policy the owner was shown (`fivepm.POLICY`); a run refuses any other, or none
    evaluator: bool = False              # the preview showed the pilot's read-only evaluator on this run (`modes/evaluator.py`)
    blind: bool = False                  # a blind observation (`modes/blind.py`): what it records is sealed
    seal_key: str | None = None          # and the public key it is sealed to, as the preview showed it

    CAN_SEND_ORDERS = False

    def require_live(self, now_ms: int, ticker: str | None = None) -> None:
        if not self.start_ts <= now_ms < self.end_ts:
            raise ShadowBlocked("the shadow authorization's window is over")
        if ticker is not None and not ticker.startswith(self.series + "-"):
            raise ShadowBlocked(f"the shadow authorization covers {self.series} markets only")
        if ticker is not None:
            guards.assert_ticker_allowed(ticker)


class ReadOnlyApi:
    """All a shadow run may hold of an exchange client: its reads. Nothing here writes, binds a permit or opens the
    write gate; asking for anything else is refused."""

    def __init__(self, api):
        self.env, self.account = api.env, getattr(api, "account", None)
        for name in READS:
            fn = getattr(api, name, None)
            if fn is not None:
                object.__setattr__(self, name, fn)

    def __getattr__(self, name):
        raise PermitError(f"shadow is read-only: {name!r} is not available")


def parity_blocker(artifacts_dir: str, pin: dict | None) -> str | None:
    """Why parity does not count for the pinned artifact and the wrapper as it is on disk now; None when it does."""
    from ..strategy_a import client
    par = client.parity_record(artifacts_dir)
    if par is None or pin is None or par.get("outer_sha256") != pin.get("outer_sha256") or not par.get("btc_parity_verified"):
        return "parity: replay equivalence with the reference is not verified for the pinned model"
    if par.get("wrapper_sha256") != client.wrapper_sha256():
        return "parity: the wrapper changed since parity was verified; run `kt parity` again"
    return None


def permits_for(phase: str, *, evaluator: bool = False, blind: bool = False) -> tuple:
    """The permissions a shadow run of this phase needs (`permissions.for_data`), and its pilot's evaluator with it; those
    of a blind observation are its own."""
    if phase not in PHASES:
        raise ShadowBlocked(f"unknown phase {phase!r}")
    if blind and (phase != "observe" or evaluator):
        raise ShadowBlocked("only an observe run can be blind: paper trading and the pilot's evaluator show what the rule decides")
    return permissions.for_data((phase,) + (("pilot",) if evaluator else ()), blind=blind)


def readiness(control_ledger, artifacts_dir: str, feed_status: dict | None = None, *, phase: str = "paper", permits: tuple | None = None) -> dict:
    """List every blocker. `feed_status` maps an input's name to (ok, detail) from a check of the real source. For
    the observe phase an input that is not ready is listed but does not block: observing is how it is checked. The paper
    process may be let in before its spot minutes are complete (`pilot_live.entry_inputs`): the warm-up's answer then has
    a third item, shown here as `the_process_waits_for`. `permits` are the permissions the caller needs; by default the
    phase's own (`permits_for`)."""
    permits = permits_for(phase) if permits is None else permits     # (an unknown phase is refused there)
    blockers, unread = [], {}
    try:
        permissions.require(control_ledger, permits)
    except guards.NotReleased as e:
        blockers.append(f"release: {e}")
        unread = {UNREAD: True} if isinstance(e, permissions.CannotTell) else {}
    pin = approved_pin(artifacts_dir)
    scope = approval_scope(artifacts_dir)
    if pin is None:
        blockers.append("model: Strategy A artifact not imported and approved")
    elif PHASES[phase] not in scope:
        blockers.append(f"model: the owner's approval does not cover {PHASES[phase].replace('-', ' ')} (it covers: {', '.join(scope) or 'nothing'})")
    why = parity_blocker(artifacts_dir, pin)
    if why:
        blockers.append(why)
    inputs = []
    for name, (carries, default) in INPUTS.items():
        ok, detail, *wait = (feed_status or {}).get(name, (False, default))
        inputs.append(dict(input=name, carries=carries, ready=bool(ok), detail=detail, **({"the_process_waits_for": wait[0]} if wait else {})))
        if not ok and phase == "paper":
            blockers.append(f"input {name}: {detail}")
    return dict(ready=not blockers, blockers=blockers, inputs=inputs, model_pin=pin, approval_scope=list(scope), can_send_orders=False, phase=phase, **unread)


def waits_for(feed_status: dict | None) -> dict | None:
    """What a paper process let in on this status has to wait for before it begins a market; None: nothing."""
    wait = (feed_status or {}).get("warmup", (False, ""))[2:]
    return dict(wait[0]) if wait else None


def require_ready(control_ledger, artifacts_dir: str, feed_status: dict | None = None, *, phase: str = "paper", permits: tuple | None = None) -> dict:
    """`readiness`, or `ShadowBlocked` with every blocker; `permissions.CannotTell` when the only one is that whether the
    permissions stand cannot be read at this moment, which says nothing of them."""
    r = readiness(control_ledger, artifacts_dir, feed_status, phase=phase, permits=permits)
    if not r["ready"]:
        kind = permissions.CannotTell if r.get(UNREAD) and len(r["blockers"]) == 1 else ShadowBlocked
        raise kind(f"shadow mode blocked ({phase} phase):\n  - " + "\n  - ".join(r["blockers"]))
    return r


def _reaches(control_ledger, permits: tuple, now_ms: int, end_ms: int) -> permissions.Pass:
    """The pass the run would stand on, in force now and over the whole window asked for; `ShadowBlocked` otherwise."""
    opened = permissions.require(control_ledger, permits)
    why = opened.gap(now_ms, int(end_ms))
    if why is not None:
        raise ShadowBlocked(f"release: {why}: choose a window inside it")
    return opened


def stands(control_ledger, shadow_ledger: L.Ledger, permit: ShadowPermit) -> permissions.Pass:
    """The permissions this run goes on under, asked at every start of it. They are the ones it was armed or last started under:
    one that was revoked and given again is another, and ends a run that is not going at that moment as it ends one that is
    (`permissions.Pass.follows`). A restart of the machine ended them all, and then the ones given since take their place. A run
    that was armed without this record (`STANDS_ON`) is over."""
    opened = permissions.require(control_ledger, permits_for(permit.phase, evaluator=permit.evaluator, blind=permit.blind))
    last = json.loads(shadow_ledger.get_meta(STANDS_ON) or "{}")
    if last.get("run_id") != permit.run_id:
        why = "nothing on record says which permission it was armed under"
    elif last["boot"] == guards.boot_id() and last["given"] != _given(opened):
        why = "a permission it stood on was revoked, and given again: that is another one"
    elif permissions.taken_back(control_ledger) & {permit_id for _use, permit_id, _digest in last["given"]}:
        why = "a permission it stood on was revoked before this machine last started"        # which does not undo that
    else:
        return opened
    end(shadow_ledger, f"start ({why})")
    raise ShadowBlocked(f"{why}. This run is over: preview again")


def stands_on(shadow_ledger: L.Ledger, run_id: str, opened: permissions.Pass) -> None:
    """Put on record which permissions the run stands on from now on (`stands`)."""
    shadow_ledger.set_meta(STANDS_ON, json.dumps(dict(run_id=run_id, boot=guards.boot_id(), given=_given(opened))))


def _given(opened: permissions.Pass) -> list:
    return [list(g) for g in opened.given]


def left_out(spot_record: str, from_s: int, now_s: int, closed=()) -> dict | None:
    """The minutes of the rule's last seven days that are on no record and that a run which may ask from `from_s` on will never ask
    for (`permissions.Pass.first_s`: none from before its permission began); None when there are none. Files only.

    One such minute leaves the rule without a value until seven days and two minutes after it began. What asks for earlier minutes
    is `kt backfill`, before the run is started: a running process does not read what is fetched meanwhile. Nothing ever asks for
    those of the protected window, which the last seven days reach until 6 January 2027, nor for those of the `closed` intervals
    on record (`permissions.Pass.closed`): each are counted apart."""
    from ..strategy_a import store
    first, end = (now_s // 60 - store.WEEK_MIN - 1) * 60, -(-int(from_s) // 60) * 60
    if os.path.exists(spot_record):
        st = store.MinuteStore(spot_record, readonly=True)
        try:
            runs = st.missing(first, end)
        finally:
            st.close()
    else:
        runs = [(first, end)] if first < end else []
    if not runs:
        return None
    last, edge = runs[-1][1] - 60, guards.PROTECTED_END_MS // 1000
    count = lambda spans: sum((b - a) // 60 for a, b in spans)   # noqa: E731
    later = [(max(a, edge), b) for a, b in runs if b > edge]     # what does not lie in the protected window
    minutes, sealed, shut = count(runs), count(runs) - count(later), count(later) - count(store.without_closed(later, closed))
    places = (["the protected window"] if sealed else []) + (["a closed interval"] if shut else [])
    return dict(minutes=minutes, first=permissions._utc(runs[0][0] * 1000), last=permissions._utc(last * 1000),
                **({"of_those_in_the_protected_window": sealed} if sealed else {}), **({"of_those_in_a_closed_interval": shut} if shut else {}),
                the_rule_has_no_value_before=permissions._utc((last + store.WEEK_MIN * 60 + 120) * 1000),
                note="on no record, and nothing ever asks for them: they lie in " + " or in ".join(places) if sealed + shut == minutes else
                     "on no record, and this run never asks for them: `kt backfill` does, before the run is started"
                     + (", except for those of " + " and of ".join(places) + ", which nothing ever asks for" if places else ""))


def _hash(p: dict) -> str:
    return hashlib.sha256(json.dumps(p, sort_keys=True).encode()).hexdigest()


def phrase(run_id: str, preview_hash: str) -> str:
    return f"SHADOW {run_id} {preview_hash[:16]}"


EVALUATOR_NOTE = ("a second, independent strategy process on the same received inputs, for the BTC micro-pilot: it holds no key, "
                  "no ledger of money and no write permit; until a separately previewed, approved and armed pilot sender (another OS "
                  "user, the only process with the execution key) connects to it, it only observes. Its strategy process is started for "
                  "real-money use and so refuses to start unless the model is approved for real money. It writes the evidence the "
                  "sender's own gates read. The market it is handed is closed to this run's paper pilot for good")


WAITING_NOTE = ("the process may start before the newest spot minutes are on record (the last one at most an hour old). It then WAITS: it "
                "receives every source, asks the spot venue for the minutes since then, and begins no market, so nothing is decided, "
                "paper-traded, reported or counted, and nothing can be handed to a pilot. The wait ends when every gate of this preview is "
                "met again with every minute there; a market already open at that moment is left out. The run ends by itself if any gate "
                "but the missing minutes fails meanwhile, and at the latest when the eighth observed market closed an hour ago")


def preview(control_ledger, shadow_ledger: L.Ledger, artifacts_dir: str, *, env: str, account: str, end_ts: int,
            feed_status: dict | None = None, resume_after_restart: bool = False, phase: str = "paper", history_from_s: int | None = None,
            evaluator: bool = False, blind: bool = False, seal_key: str | None = None, spot_record: str | None = None) -> dict:
    """What the owner is asked to authorize. Read-only; creates an unused authorization that expires in five minutes.
    `history_from_s` is where the spot record's candle history may begin (observe phase): never inside the protected
    window, and by default not before the moment the owner's permission began; with the path of the `spot_record`, the minutes
    nobody will then ask for are named (`left_out`). `blind` asks for a blind observation, sealed to `seal_key`, the public key
    of the configuration."""
    permits = permits_for(phase, evaluator=evaluator and phase == "paper", blind=blind)
    if blind:
        from . import blind as blinded                           # (imported here: it imports this module)
        blinded.usable(seal_key)
    r = require_ready(control_ledger, artifacts_dir, feed_status, phase=phase, permits=permits)
    now = shadow_ledger.now()
    if not now < end_ts <= now + MAX_WINDOW_MS:
        raise ShadowBlocked("the shadow window must end in the future and within 31 days")
    opened = _reaches(control_ledger, permits, now, end_ts)
    for ts in (now, end_ts):
        guards.assert_ts_allowed(ts, "shadow window")
    if active(shadow_ledger) is not None:
        raise ShadowBlocked("a shadow run is already authorized on this ledger; end it with `kt disarm` first")
    run_id = "shadow-" + uuid.uuid4().hex[:16]
    pin = r["model_pin"]
    p = dict(run_id=run_id, kind=KIND, env=env, account=account, series=SERIES, can_send_orders=False, phase=phase,
             what_it_does="reads the listed inputs, runs the pinned rule every second and records paper results: the frozen "
                          "one-second simulation and a capped paper pilot on an in-process mock exchange",
             what_it_cannot_do="send, amend or cancel any order; it holds no write permit and the order engine refuses a shadow permit",
             inputs=sorted(INPUTS), model_pin=f"{pin['version']} outer={pin['outer_sha256'][:16]}", approval_scope=r["approval_scope"],
             window_end_ts=int(end_ts), resume_after_restart=bool(resume_after_restart),
             exposure="the observed interval is recorded as exposed for future research; shadow results never feed a registered test",
             five_pm_exclusion=fivepm.scope(now // 1000, int(end_ts) // 1000),
             expires_ts=now + ARM_WITHIN_MS)
    if phase == "paper":
        p["how_it_starts"] = WAITING_NOTE
        if waits_for(feed_status):
            p["spot_minutes_missing_now"] = waits_for(feed_status)
    if evaluator:
        if phase != "paper":
            raise ShadowBlocked("the pilot's evaluator runs in a paper-phase shadow run only")
        p["pilot_evaluator"] = dict(configured=True, can_send_orders=False, holds_a_key=False, what=EVALUATOR_NOTE)
    if phase == "observe":
        from . import series as _series                          # (imported here: series imports this module)
        opts = _series.options_enabled()                         # False in this build: the options input is never opened
        begins = opened.first_s(now)
        first = begins if history_from_s is None else int(history_from_s)
        if first < begins and not opened.released:
            raise ShadowBlocked("the candle history of a run begins no earlier than its permission: earlier minutes are asked for by `kt "
                                "backfill` alone, under the permission for history")
        guards.assert_ts_allowed(first * 1000, "the first minute of the candle history")
        p.update(what_it_does="OBSERVATION ONLY: connects to the sources listed, fills the spot-minute record and counts what each market's "
                              "inputs looked like. The model stays unarmed: no decision, paper order or profit and loss is recorded",
                 sources_it_connects_to=list(OBSERVE_SOURCES) + (["deribit"] if opts else []), ladder_series=LADDER_SERIES,
                 kalshi_channels=[*sources.KALSHI_MARKET_CHANNELS, *sources.KALSHI_INDEX_COMMAND["channels"]],
                 open_question="the index channel (BRTI, through Kalshi's own API) is among the channels read: whether an automated reader may "
                               "use it has not been asked of Kalshi. And this run reads Kalshi's API for a period in which no order is placed, "
                               "under an agreement that limits API use to a member's own trading. Both are in the drafted message "
                               "(docs/KALSHI_SUPPORT_QUESTION.md, questions 1 and 8), which has not been sent. Arming this authorization is "
                               "the owner's decision to read for observation all the same",
                 sources_it_never_opens=[] if opts else ["deribit (options): rights unresolved"],
                 inputs_not_ready={i["input"]: i["detail"] for i in r["inputs"] if not i["ready"]},
                 candle_history_from_s=first,
                 candle_history_note="minutes before this second are never asked of the venue; minutes of the protected window are never "
                                     "asked or stored whatever this says")
        lacks = None if spot_record is None else left_out(spot_record, first, now // 1000, opened.closed)
        if lacks is not None:
            p["spot_minutes_nobody_asks_for"] = lacks
    if blind:
        p.update(what_it_does="BLIND OBSERVATION ONLY: connects to the sources listed, fills the spot-minute record and runs the pinned rule "
                              "every second on what it receives. What the rule answers and how each market ended is sealed as it is recorded: "
                              "this machine cannot read it back. No decision is acted on, and no paper order is made",
                 sources_it_connects_to=[s for s in p["sources_it_connects_to"] if s != "kalshi_hourly_candles"],
                 exposure="the interval is recorded here as exposed, as every observed interval is; what it may be used for is Research's to say",
                 blind=blinded.statement(seal_key))
    h = _hash(p)
    shadow_ledger.create_authorization(run_id=run_id, kind=KIND, preview_hash=h, account=account, env=env,
                                       expires_ts=p["expires_ts"], preview=p)
    return dict(p, preview_hash=h, approval_phrase=phrase(run_id, h))


def arm(control_ledger, shadow_ledger: L.Ledger, artifacts_dir: str, *, run_id: str, approval: str, env: str, account: str,
        feed_status: dict | None = None, seal_key: str | None = None) -> ShadowPermit:
    """Consume the single-use shadow authorization. Every gate is checked again; nothing here can lead to an order. `seal_key`
    is the configuration's: a blind observation is armed with the key its preview showed, or not at all."""
    row = shadow_ledger.db.execute("SELECT * FROM authorizations WHERE run_id=?", (run_id,)).fetchone()
    if row is None or row["kind"] != KIND:
        raise ShadowBlocked("unknown shadow run id")
    stored = json.loads(row["preview"])
    if approval.strip() != phrase(run_id, row["preview_hash"]) or _hash(stored) != row["preview_hash"]:
        raise ShadowBlocked("approval does not match this exact preview")
    if (stored.get("five_pm_exclusion") or {}).get("policy") != fivepm.POLICY:
        raise ShadowBlocked(f"this preview did not show the 5 pm policy now in force ({fivepm.POLICY}): preview again")
    phase, evaluator = stored.get("phase", "paper"), bool((stored.get("pilot_evaluator") or {}).get("configured"))
    sealed_to = (stored.get("blind") or {}).get("sealed_to")
    permits = permits_for(phase, evaluator=evaluator, blind=sealed_to is not None)
    if sealed_to is not None:
        from . import blind as blinded
        if blinded.usable(seal_key) != sealed_to:
            raise ShadowBlocked("the configuration names another sealing key than this preview showed: preview again")
    require_ready(control_ledger, artifacts_dir, feed_status, phase=phase, permits=permits)
    opened = _reaches(control_ledger, permits, shadow_ledger.now(), stored["window_end_ts"])
    try:
        shadow_ledger.consume_authorization(run_id=run_id, kind=KIND, preview_hash=row["preview_hash"], account=account, env=env)
    except L.AuthorizationError as e:
        raise ShadowBlocked(str(e)) from e
    now = shadow_ledger.now()
    permit = ShadowPermit(run_id, env, account, stored["series"], now, stored["window_end_ts"], stored["model_pin"],
                          stored["resume_after_restart"], phase, stored["five_pm_exclusion"]["policy"], evaluator, sealed_to is not None, sealed_to)
    previous, ended = shadow_ledger.get_meta("shadow_run"), shadow_ledger.get_meta("shadow_ended")
    # The markers of the run this ledger held before belong to that run (RUN_MARKERS): the new one starts without
    # them, or a ledger whose run was ended (`kt disarm`, a restart it could not survive) could never hold another,
    # and the new run's first process would count as a restart of the old one. Nothing old comes back: the new permit
    # is the one consumed just now from a fresh preview (an ending revokes every outstanding authorization), it
    # replaces the old record in the same transaction, and a process of the old run ends at its next look at the
    # record (it shows another run id).
    # The two fields of a blind observation are written for one only: any other run stays readable by the build before this.
    record = {k: v for k, v in asdict(permit).items() if permit.blind or k not in ("blind", "seal_key")}
    shadow_ledger.set_meta_dropping("shadow_run", json.dumps(record, sort_keys=True), RUN_MARKERS)
    stands_on(shadow_ledger, run_id, opened)                     # beside the record, never in it: a build before this one still reads that
    if stored.get("candle_history_from_s") is not None:
        shadow_ledger.set_meta("candle_history_from_s", int(stored["candle_history_from_s"]))
    shadow_ledger.journal("shadow_armed", {"run_id": run_id, "end_ts": permit.end_ts, "phase": permit.phase,
                                           "previous_run": json.loads(previous)["run_id"] if previous else None, "previous_ended": ended})
    control_ledger.record_exposure(now, permit.end_ts, SERIES, f"shadow interval ({permit.phase} phase{', blind' if permit.blind else ''}): observed "
                                   "read-only; exposed; " + ("what it may be used for is Research's to say" if permit.blind else
                                                             "exclude from any future untouched test window"))
    return permit


STANDS_ON = "shadow_stands_on"
UNREAD = "the_permissions_could_not_be_read"                 # in `readiness`, when that is why the gate is shut
RUN_MARKERS = ("shadow_ended", "shadow_started", STANDS_ON)   # written for one run (`end`; a process's first start; `stands_on`): dropped when the next is armed


def active(shadow_ledger: L.Ledger) -> ShadowPermit | None:
    """The shadow run this ledger holds, if it was armed, not ended and its window is still open."""
    raw = shadow_ledger.get_meta("shadow_run")
    if not raw or shadow_ledger.get_meta("shadow_ended"):
        return None
    permit = ShadowPermit(**json.loads(raw))
    return permit if shadow_ledger.now() < permit.end_ts else None


def end(shadow_ledger: L.Ledger, why: str) -> bool:
    """End a shadow run for good (disarm, or a restart it was not allowed to survive). True when one was ended."""
    if not shadow_ledger.get_meta("shadow_run") or shadow_ledger.get_meta("shadow_ended"):
        return False
    shadow_ledger.set_meta("shadow_ended", why)
    shadow_ledger.journal("shadow_ended", {"why": why})
    return True


def resume(control_ledger, shadow_ledger: L.Ledger, artifacts_dir: str, feed_status: dict | None = None) -> ShadowPermit:
    """After a restart: the same run, only if the owner's authorization said it may resume, and only with every gate
    still met. Otherwise the run is over and shadow needs a new preview and phrase."""
    permit = active(shadow_ledger)
    if permit is None:
        raise ShadowBlocked("no shadow run is authorized on this ledger")
    if not permit.resume_after_restart:
        end(shadow_ledger, "restart (the authorization did not allow resuming)")
        raise ShadowBlocked("the shadow authorization did not allow resuming after a restart; it is ended")
    if permit.five_pm_policy != fivepm.POLICY:
        end(shadow_ledger, "restart (the authorization predates the 5 pm policy now in force)")
        raise ShadowBlocked(f"the shadow authorization was not previewed with the 5 pm policy now in force ({fivepm.POLICY}); it is ended")
    require_ready(control_ledger, artifacts_dir, feed_status, phase=permit.phase,
                  permits=permits_for(permit.phase, evaluator=permit.evaluator, blind=permit.blind))
    return permit
