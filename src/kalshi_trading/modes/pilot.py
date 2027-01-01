"""BTC micro-pilot: gates, preview, arm and recovery. Trading logic lives in pilot_core.PilotSession; the run of one
market from raw messages to the order engine lives in pilot_run.

Defaults that cannot be changed from the command line in this build:
one market, one contract per qualifying second, $5 gross (including fees,
both sides) for the market AND $5 for the whole initial pilot. Multi-market
runs are not enabled. The run and each reservation are also written to the
pilot's own record beside its ledger (`pilot_record.py`, P2): a ledger deleted
or restored alone is not a fresh budget.

A REHEARSAL is the same preview -> phrase -> arm -> run path on the in-process mock exchange with a synthetic,
non-crypto ticker. It needs none of the BTC gates and can never arm a real exchange.

The real pilot's market must be one the exchange lists and has NOT YET OPENED ("one owner-approved future market"):
the rule acts only on a market it has seen from its open, so a pilot armed inside a market could do nothing but
record blocked signals. The run itself (sources, strategy process, order engine, reports) is `modes/pilot_live.py`.
"""
from __future__ import annotations

import hashlib
import json
import uuid
from decimal import Decimal
from typing import NamedTuple

from .. import fees as fee_rules
from .. import fivepm, guards, order_answers, permissions, pilot_record, safety, shards
from .. import ledger as L
from ..engine import Engine, WritePermit
from ..exchange import ExchangeError
from ..fees import FeeScheduleMissing
from ..importer import REAL_MONEY
from ..money import ZERO
from ..strategy import approval_scope, approved_pin
from . import shadow
from .pilot_core import PilotSession

PER_MARKET_CAP = Decimal("5.00")
PILOT_TOTAL_CAP = Decimal("5.00")
# The strategy's own minimum modeled edge (E-021 policy 1, `margin`), enforced after EXPECTED actual fees.
# The strategy process reports its value at start; a run is refused if the two differ.
REQUIRED_MARGIN = Decimal("0.02")
KIND = "pilot"
SERIES = "KXBTC15M"
ARM_WITHIN_MS = 300_000
MARKET_LIFE_MS = 900_000      # a KXBTC15M market opens 15 minutes before its close
# The arm must begin at least this long before the market opens (PROVISIONAL, 22 December 2026). The arm's own proof
# asks the balance; the market's first order asks it again, and Kalshi allows one balance request a second, taken as
# shared by both keys (`pilot_keys.BALANCE_SPACING_MS`); the arm's other requests (`request_budget.ARM`) and the
# sources' openings follow.
# Refused before any request; a later arm is never armed (the market would open with its first signals blocked).
ARM_LEAD_MIN_MS = 2_000
# The arming process looks at the market's exchange shard (does it take orders, is the money there) BEFORE its hand-over,
# and waits the balance request's second out there (`modes/sender.py`): a third one inside the arm would take a second
# of the lead above. That look counts for the arm this long and no longer; the hand-over after it is allowed 30 s
# (`sender.HANDOVER_WITHIN_S`).
FUNDED_WITHIN_MS = 60_000


PERMITS = shadow.permits_for("paper", evaluator=True)     # the owner's permissions the pilot needs: the pilot's own, beside visible paper


class PilotBlocked(Exception):
    pass


def standing(control_ledger, now_ms: int, end_ms: int) -> permissions.Pass:
    """The pass the pilot stands on, in force now and until `end_ms` (the market's close), with no closed interval between;
    `PilotBlocked` otherwise. Files only. While the pilot is armed it is asked again and again (`Pass.ended`, `modes/sender.py`)."""
    try:
        opened = permissions.require(control_ledger, PERMITS)
    except guards.NotReleased as e:
        raise PilotBlocked(f"pilot blocked:\n  - release: {e}") from e
    why = opened.gap(now_ms, int(end_ms))
    if why is not None:
        raise PilotBlocked(f"pilot blocked:\n  - release: {why}")
    return opened


def gates(control_ledger, artifacts_dir: str, *, feed_status=None, account_reconciled=False,
          stage_b_passed=False, shadow_blockers: list | None = None, history_blockers: list | None = None) -> list[str]:
    """Every unmet precondition. Empty list is necessary but not sufficient: the owner arm is separate.

    `feed_status` and `shadow_blockers` are what the paper-phase shadow run's own record shows
    (`pilot_live.shadow_evidence`): with no such record every input keeps its blocker and shadow has no record of
    healthy operation. The safety gate reads the record `kt safety-check` leaves for the code as it is on disk.
    `history_blockers` is what the spot-minute record shows of the 63 whole days the frozen clock reads, and of the
    one minute before them (`backfill.history_evidence`): the owner's instruction of 21 December 2026 is the full
    63 days, so anything less blocks, and with no record at all the gate is not met. A PRELIMINARY ENGINEERING
    SETTING, not part of Strategy A: the frozen clock itself gives a value from seven days on."""
    blockers = list(shadow.readiness(control_ledger, artifacts_dir, feed_status, permits=PERMITS)["blockers"])
    if approved_pin(artifacts_dir) is not None and REAL_MONEY not in approval_scope(artifacts_dir):
        blockers.append("model: approved for infrastructure development, offline replay and paper trading only; "
                        "real-money trading of Strategy A is not approved")
    if shadow_blockers is None:
        blockers.append("shadow: no record of healthy shadow operation")
    blockers += [f"shadow: {why}" for why in shadow_blockers or ()]
    if history_blockers is None:
        blockers.append("spot history: no record of the 63 days of one-minute history the frozen clock reads")
    blockers += [f"spot history: {why}" for why in history_blockers or ()]
    why = safety.blocker(control_ledger)
    if why:
        blockers.append(why)
    if not account_reconciled:
        blockers.append("account: not reconciled")
    if not stage_b_passed:
        blockers.append("stage B: no reconciled real-money production execution test on record")
    return blockers


class Funded(NamedTuple):
    """One exchange shard, seen at `at_ms` to take orders and to hold the `need` (`funded`)."""
    shard: int
    need: Decimal
    at_ms: int


def funded(api, shard, now_ms: int, need: Decimal = PILOT_TOTAL_CAP) -> Funded:
    """The exchange takes orders on the market's own shard, and the account's available balance there covers the pilot's
    WHOLE cap, fees included; or `PilotBlocked`. Two requests, the data key's (`shards.py`: why the shard, and why
    nothing is guessed). The whole cap, not one order's cost: a pilot that could run out of its market's money half way
    would end in refusals by the exchange. Asked at the preview, and by the arming process again before it arms; never at a
    decision, so a pause that begins later is met as it always was: the order is refused, the pilot ends."""
    try:
        if type(shard) is not int:
            raise shards.NotReady("this preview names no exchange shard for its market: run a new preview")
        shards.ready(api, shard, need, "the pilot's whole cap")
    except shards.NotReady as e:
        raise PilotBlocked(f"exchange shard: {e}. Nothing was armed, reserved or sent") from e
    return Funded(shard, need, int(now_ms))


def _shard_of(m) -> int:
    try:
        return shards.of(m)
    except shards.NotReady as e:
        raise PilotBlocked(f"exchange shard: {e}. Nothing was armed, reserved or sent") from e


def _hash(p: dict) -> str:
    return hashlib.sha256(json.dumps(p, sort_keys=True).encode()).hexdigest()


def phrase(run_id: str, preview_hash: str) -> str:
    return f"ARM {run_id} {preview_hash[:16]}"


NOT_YET_OPEN = "initialized"            # the exchange's word for a market that is listed and has not opened
FIVE_PM_REFUSAL = ("5 pm policy (S1): this market closes at 21:15, 21:30, 21:45 or 22:00 UTC on a date of the registered block, so the "
                   "rule would read a protected event; it is excluded whole: no decision, no order, nothing in its place")


def refuse_excluded_name(ticker: str) -> None:
    """Before anything is asked about a market: refused when the time in its name, read as New York time or as UTC,
    may be an excluded close (the exchange's close time is checked again once it is read)."""
    if fivepm.DEFAULT.market_named_excluded(ticker):
        raise PilotBlocked(FIVE_PM_REFUSAL)


def fee_terms(fees, api, m, now_ms: int) -> dict:
    """The fee evidence of one market, at the pilot's preview and its arm (never at a decision; the engine checks the
    terms it reads before each order itself): the owner's verified rule must match the terms the exchange shows for
    it now, strictly (`FeeBook.rule_for_market`: the event's override when shown, else the series'; no fee waiver in
    force), and in production no fee change may be scheduled for its series or its event before its close (Get Series
    Fee Changes and Get Event Fee Changes, read with the data key: `fees.scheduled_changes`). Raises `PilotBlocked`."""
    try:
        rule = fees.rule_for_market(m, env=api.env, now_ms=now_ms, strict=True)
    except FeeScheduleMissing as e:
        raise PilotBlocked(f"fee rule: {e}") from e
    if api.env != "prod":
        return dict(rule=rule.series, scheduled_changes="not read: this is not production")
    ftype, fmult, where = fee_rules.exchange_terms(m)
    try:
        changes = api.fee_changes(m.series, m.event)
    except ExchangeError as e:
        raise PilotBlocked(f"fee changes: the scheduled fee changes could not be read ({e}); nothing is armed without them") from e
    refused, later = fee_rules.scheduled_changes(changes, series=m.series, event=m.event, now_ms=now_ms, close_ms=m.close_ts)
    if refused:
        raise PilotBlocked(("fee changes: " + "; ".join(refused))[:900])
    return dict(rule=rule.series, terms=dict(fee_type=ftype, fee_multiplier=fmult, source=where), fee_waiver="none shown",
                scheduled_changes=dict(before_close="none", after_close=[dict(g, scheduled_ms=int(g["scheduled_ms"])) for g in later]))


def _check_market(api, pilot_ledger: L.Ledger, ticker: str, *, not_yet_open: bool = False, fees=None):
    if pilot_ledger.intents() or pilot_ledger.get_meta("pilot_stopped") or pilot_ledger.get_meta("pilot_armed"):
        raise PilotBlocked("this pilot ledger has already been used; budgets never reset")
    used = pilot_record.blockers(pilot_ledger)               # the pilot's own record beside it (P2): a ledger deleted or restored
    if used:                                                 # alone from an earlier copy is not a fresh budget. Files only
        raise PilotBlocked("; ".join(used))
    m = api.get_market(ticker)
    if m.close_ts is None or m.close_ts <= pilot_ledger.now():
        raise PilotBlocked("market is not an open, future market")
    if fivepm.market_excluded(m.close_ts // 1000):
        raise PilotBlocked(FIVE_PM_REFUSAL)
    if not_yet_open and m.status != NOT_YET_OPEN:
        raise PilotBlocked(f"the market must be listed and not yet open (the exchange says {m.status!r}): the rule acts only on a "
                           "market seen from its open, so the pilot is armed before it")
    if not not_yet_open and m.status != "active":
        raise PilotBlocked("market is not an open, future market")
    evidence = None if fees is None else fee_terms(fees, api, m, pilot_ledger.now())
    try:                                                     # read strictly: what cannot be read is not "flat" (`KalshiClient.get_position`)
        held, resting = api.get_position(ticker), api.resting_orders(ticker)
    except ExchangeError as e:
        raise PilotBlocked("starting position: what the account holds or has resting in this market could not be read "
                           f"({type(e).__name__}: {e}); that is not the same as flat, and nothing is armed without it") from e
    if held != ZERO or resting:
        raise PilotBlocked("starting position must be flat with no resting orders")
    return m if fees is None else (m, evidence)


def preview(api, control_ledger, pilot_ledger: L.Ledger, artifacts_dir: str, *, ticker: str, account: str,
            end_ts: int, market_count: int = 1, feed_status=None, account_reconciled=False,
            stage_b_passed=False, rehearsal: bool = False, model_pin=None, shadow_blockers: list | None = None,
            history_blockers: list | None = None, extra: dict | None = None, fees=None) -> dict:
    """`fees` (the owner's fee book), when given, adds the market's fee evidence (`fee_terms`) to the checks and to
    the preview: the production paths give it."""
    if market_count != 1:
        raise PilotBlocked("multi-market pilots are not enabled in this build")
    if rehearsal:
        if api.env != "mock":
            raise PilotBlocked("a rehearsal runs on the in-process mock exchange only")
        if guards.is_crypto_ticker(ticker):
            raise PilotBlocked("a rehearsal uses a synthetic, non-crypto ticker")
    elif not ticker.startswith(SERIES + "-"):
        raise PilotBlocked(f"the pilot only trades one owner-approved future {SERIES} market")
    guards.assert_ticker_allowed(ticker)                       # protected-window markets are refused forever
    refuse_excluded_name(ticker)                               # the 5 pm policy, before anything is asked about the market
    if not rehearsal:
        blockers = gates(control_ledger, artifacts_dir, feed_status=feed_status, account_reconciled=account_reconciled,
                         stage_b_passed=stage_b_passed, shadow_blockers=shadow_blockers, history_blockers=history_blockers)
        if blockers:
            raise PilotBlocked("pilot blocked:\n  - " + "\n  - ".join(blockers))
    got = _check_market(api, pilot_ledger, ticker, not_yet_open=not rehearsal, fees=fees)
    m, evidence = got if fees is not None else (got, None)
    if not rehearsal:
        standing(control_ledger, pilot_ledger.now(), min(end_ts, m.close_ts))
    money = funded(api, _shard_of(m), pilot_ledger.now())       # last of all: its second request is a balance request
    run_id = ("rehearsal-" if rehearsal else "pilot-") + uuid.uuid4().hex[:16]
    p = dict(extra or {}, **({} if evidence is None else {"fee_evidence": evidence}), run_id=run_id, env=api.env, account=account, ticker=ticker, market_count=1, rehearsal=bool(rehearsal),
             max_contracts_per_second="1", per_market_cap=str(PER_MARKET_CAP), pilot_total_cap=str(PILOT_TOTAL_CAP),
             exchange_shard=money.shard, that_shard_now=f"takes orders, and the money there covers the whole cap of ${money.need}; read again before the arm",
             caps_basis="cumulative gross purchases including fees, both sides; never replenished",
             stop_conditions="first cap, expiry, fault (a restart included) or market close", auto_roll=False,
             required_margin_after_expected_fees=str(REQUIRED_MARGIN), sizing="fixed: 1 contract (Kelly disabled)",
             end_ts=min(end_ts, m.close_ts), model_pin=model_pin or approved_pin(artifacts_dir),
             five_pm_exclusion=dict(fivepm.statement(), this_market="not excluded: its close was checked against the policy"),
             expires_ts=pilot_ledger.now() + ARM_WITHIN_MS)
    h = _hash(p)
    pilot_ledger.create_authorization(run_id=run_id, kind=KIND, preview_hash=h, account=account, env=api.env,
                                      expires_ts=p["expires_ts"], preview=p)
    return dict(p, preview_hash=h, approval_phrase=phrase(run_id, h))


def arm(api, control_ledger, pilot_ledger: L.Ledger, artifacts_dir: str, *, run_id: str, approval: str, account: str,
        feed_status=None, account_reconciled=False, stage_b_passed=False, shadow_blockers: list | None = None,
        history_blockers: list | None = None, fees=None, money: Funded | None = None) -> tuple[WritePermit, dict]:
    """Consume the single-use authorization for exactly the previewed market. Every gate is checked again, the
    market's fee evidence too when `fees` is given (read afresh: the preview's is never relied on). `money`: what this
    process has just read of the market's exchange shard (`funded`); without it, it is read here. Returns the write
    permit and the stored preview; the permit dies with the process (a restart never re-arms)."""
    row = pilot_ledger.db.execute("SELECT * FROM authorizations WHERE run_id=?", (run_id,)).fetchone()
    if row is None or row["kind"] != KIND:
        raise PilotBlocked("unknown pilot run id")
    stored = json.loads(row["preview"])
    if approval.strip() != phrase(run_id, row["preview_hash"]) or _hash(stored) != row["preview_hash"]:
        raise PilotBlocked("approval does not match this exact preview")
    if (stored.get("five_pm_exclusion") or {}).get("policy") != fivepm.POLICY:
        raise PilotBlocked(f"this preview did not show the 5 pm policy now in force ({fivepm.POLICY}): preview again")
    refuse_excluded_name(stored["ticker"])
    if stored["rehearsal"]:
        if api.env != "mock" or guards.is_crypto_ticker(stored["ticker"]):
            raise PilotBlocked("a rehearsal authorization can never arm a real exchange or a crypto market")
    else:
        blockers = gates(control_ledger, artifacts_dir, feed_status=feed_status, account_reconciled=account_reconciled,
                         stage_b_passed=stage_b_passed, shadow_blockers=shadow_blockers, history_blockers=history_blockers)
        if blockers:
            raise PilotBlocked("pilot blocked:\n  - " + "\n  - ".join(blockers))
        standing(control_ledger, pilot_ledger.now(), stored["end_ts"])
    guards.assert_ticker_allowed(stored["ticker"])
    got = _check_market(api, pilot_ledger, stored["ticker"], not_yet_open=not stored["rehearsal"], fees=fees)
    _still_funded(api, _shard_of(got[0] if fees is not None else got), stored, money, pilot_ledger.now())
    try:
        pilot_ledger.consume_authorization(run_id=run_id, kind=KIND, preview_hash=row["preview_hash"], account=account,
                                           env=api.env)
    except L.AuthorizationError as e:
        raise PilotBlocked(str(e)) from e
    now = pilot_ledger.now()
    pilot_ledger.set_meta("pilot_armed", json.dumps(dict(run_id=run_id, ticker=stored["ticker"], armed_ts=now,
                                                         end_ts=stored["end_ts"], rehearsal=stored["rehearsal"])))
    try:                                                     # the run on its own record, before any permit exists
        pilot_record.armed(pilot_ledger, run_id=run_id, ticker=stored["ticker"], account=account, env=api.env, preview_hash=row["preview_hash"],
                           caps={"pilot": PILOT_TOTAL_CAP, "market": PER_MARKET_CAP}, ts=now, rehearsal=stored["rehearsal"])
    except Exception as e:  # noqa: BLE001 - no record, no permit: the run is spent and stopped, nothing can be sent
        pilot_ledger.set_meta("pilot_stopped", f"the pilot's record could not be written ({type(e).__name__})")
        raise PilotBlocked(f"armed nothing: the pilot's record could not be written ({type(e).__name__}: {e}); this run is stopped") from e
    if not stored["rehearsal"]:
        record_exposure(control_ledger, now, stored["end_ts"], stored["ticker"])
    return WritePermit(api.env, account, "pilot", frozenset([stored["ticker"]]), authorization_run_id=run_id), stored


def _still_funded(api, shard: int, stored: dict, money: Funded | None, now_ms: int) -> None:
    """At the arm: the market trades on the shard the owner's preview named, and the money there was seen to cover the
    whole cap by this process, moments ago. `PilotBlocked` otherwise."""
    if type(stored.get("exchange_shard")) is not int or stored["exchange_shard"] != shard:
        raise PilotBlocked(f"exchange shard: this preview shows shard {stored.get('exchange_shard', 'none')} for its market, and the exchange "
                           f"now shows {shard}: preview again. Nothing was armed, reserved or sent")
    money = money or funded(api, shard, now_ms)
    if money.shard != shard or money.need < PILOT_TOTAL_CAP or not 0 <= now_ms - money.at_ms <= FUNDED_WITHIN_MS:
        raise PilotBlocked("exchange shard: it was looked at for another shard or amount, or too long ago, to arm on. Nothing "
                           "was armed, reserved or sent; run a new preview")


def session(api, pilot_ledger: L.Ledger, fees, permit: WritePermit, stored: dict, *, stop_file: str, model_pin: str,
            required_margin: Decimal, expected_user_id: str | None = None, pre_send=None) -> PilotSession:
    """The capped session for an armed run: immutable budgets for the market and for the whole pilot. `pre_send`: the
    key guard the live pilot gives its engine (`pilot_keys.Guard`); `expected_user_id`: the account's identity pinned
    by the data key, which every order read must show."""
    if required_margin != REQUIRED_MARGIN:
        raise PilotBlocked(f"the strategy reports a minimum edge of {required_margin}, not {REQUIRED_MARGIN}; refusing to guess")
    run_id, ticker = stored["run_id"], stored["ticker"]
    scopes = {f"pilot:{run_id}": PILOT_TOTAL_CAP, f"market:{ticker}": PER_MARKET_CAP}
    # What the exchange answers to each order is kept as it came, beside this ledger and for its owner alone
    # (`order_answers`): evidence only, written after the answer has arrived; it never changes an order's course.
    order_answers.keep_beside(pilot_ledger, api, mode="pilot")
    engine = Engine(ledger=pilot_ledger, api=api, mode="pilot", account=stored["account"], fees=fees, scopes=scopes, permit=permit,
                    stop_file=stop_file, run_id=run_id, model_pin=model_pin, expected_user_id=expected_user_id, pre_send=pre_send,
                    before_reserve=lambda intent: pilot_record.reserve(pilot_ledger, intent, scopes, run_id=run_id, ticker=ticker))
    return PilotSession(engine, ticker, expiry_ts=stored["end_ts"], required_margin=required_margin)


def recover(api, pilot_ledger: L.Ledger, fees, *, account: str, stop_file: str) -> dict:
    """After a restart nothing is armed. Outstanding authorizations are revoked; a pilot that had been armed is
    stopped for good (a restart is a fault, and budgets never reset); an order the dead process left without a final
    outcome stays so, with its whole reservation (`kt pilot recover` shows what the exchange's records prove). The
    permit used here covers no market, so the engine it returns cannot send an order."""
    armed = json.loads(pilot_ledger.get_meta("pilot_armed") or "null")
    if armed and not pilot_ledger.get_meta("pilot_stopped"):
        pilot_ledger.set_meta("pilot_stopped", "restart")
    revoked = pilot_ledger.revoke_authorizations()
    engine = Engine(ledger=pilot_ledger, api=api, mode="pilot", account=account, fees=fees, scopes={},
                    permit=WritePermit(api.env, account, "pilot", frozenset()), stop_file=stop_file,
                    run_id=armed["run_id"] if armed else "recovery", model_pin="recovery (read-only)")
    unresolved = engine.unsettled()
    record = pilot_record.summary(pilot_ledger)
    pilot_ledger.journal("recovery", {"revoked": revoked, "unresolved": unresolved, "record_lost": record.get("lost")})
    return dict(engine=engine, armed=armed, pilot_stopped=pilot_ledger.get_meta("pilot_stopped"), revoked=revoked,
                unresolved=unresolved, halted=pilot_ledger.halted(), record=record)


def record_exposure(control_ledger, start_ts: int, end_ts: int, ticker: str):
    """The pilot interval is permanently marked as exposed for future research."""
    control_ledger.record_exposure(start_ts, end_ts, ticker,
                                   "live pilot interval: exposed; exclude from any future untouched test window")
