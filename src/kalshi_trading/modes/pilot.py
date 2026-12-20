"""BTC micro-pilot: gates, preview, arm and recovery. Trading logic lives in pilot_core.PilotSession; the run of one
market from raw messages to the order engine lives in pilot_run.

Defaults that cannot be changed from the command line in this build:
one market, one contract per qualifying second, $5 gross (including fees,
both sides) for the market AND $5 for the whole initial pilot. Multi-market
runs are not enabled.

A REHEARSAL is the same preview -> phrase -> arm -> run path on the in-process mock exchange with a synthetic,
non-crypto ticker. It needs none of the BTC gates and can never arm a real exchange.
"""
from __future__ import annotations

import hashlib
import json
import uuid
from decimal import Decimal

from .. import guards
from .. import ledger as L
from ..engine import Engine, WritePermit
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


class PilotBlocked(Exception):
    pass


def gates(control_ledger, artifacts_dir: str, *, feed_status=None, account_reconciled=False,
          stage_b_passed=False) -> list[str]:
    """Every unmet precondition. Empty list is necessary but not sufficient: the owner arm is separate."""
    blockers = list(shadow.readiness(control_ledger, artifacts_dir, feed_status)["blockers"])
    if approved_pin(artifacts_dir) is not None and REAL_MONEY not in approval_scope(artifacts_dir):
        blockers.append("model: approved for infrastructure development, offline replay and paper trading only; "
                        "real-money trading of Strategy A is not approved")
    if control_ledger is None or control_ledger.get_meta("shadow_healthy") != "1":
        blockers.append("shadow: no record of healthy shadow operation")
    if control_ledger is None or control_ledger.get_meta("safety_tests_passed") != "1":
        blockers.append("safety: no record of a passing safety-test run for this build")
    if not account_reconciled:
        blockers.append("account: not reconciled")
    if not stage_b_passed:
        blockers.append("stage B: no reconciled real-money production execution test on record")
    return blockers


def _hash(p: dict) -> str:
    return hashlib.sha256(json.dumps(p, sort_keys=True).encode()).hexdigest()


def phrase(run_id: str, preview_hash: str) -> str:
    return f"ARM {run_id} {preview_hash[:16]}"


def _check_market(api, pilot_ledger: L.Ledger, ticker: str):
    if pilot_ledger.intents() or pilot_ledger.get_meta("pilot_stopped") or pilot_ledger.get_meta("pilot_armed"):
        raise PilotBlocked("this pilot ledger has already been used; budgets never reset")
    m = api.get_market(ticker)
    if m.status != "active" or m.close_ts is None or m.close_ts <= pilot_ledger.now():
        raise PilotBlocked("market is not an open, future market")
    if api.get_position(ticker) != ZERO or api.resting_orders(ticker):
        raise PilotBlocked("starting position must be flat with no resting orders")
    return m


def preview(api, control_ledger, pilot_ledger: L.Ledger, artifacts_dir: str, *, ticker: str, account: str,
            end_ts: int, market_count: int = 1, feed_status=None, account_reconciled=False,
            stage_b_passed=False, rehearsal: bool = False, model_pin=None) -> dict:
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
    if not rehearsal:
        blockers = gates(control_ledger, artifacts_dir, feed_status=feed_status, account_reconciled=account_reconciled,
                         stage_b_passed=stage_b_passed)
        if blockers:
            raise PilotBlocked("pilot blocked:\n  - " + "\n  - ".join(blockers))
    m = _check_market(api, pilot_ledger, ticker)
    run_id = ("rehearsal-" if rehearsal else "pilot-") + uuid.uuid4().hex[:16]
    p = dict(run_id=run_id, env=api.env, account=account, ticker=ticker, market_count=1, rehearsal=bool(rehearsal),
             max_contracts_per_second="1", per_market_cap=str(PER_MARKET_CAP), pilot_total_cap=str(PILOT_TOTAL_CAP),
             caps_basis="cumulative gross purchases including fees, both sides; never replenished",
             stop_conditions="first cap, expiry, fault (a restart included) or market close", auto_roll=False,
             required_margin_after_expected_fees=str(REQUIRED_MARGIN), sizing="fixed: 1 contract (Kelly disabled)",
             end_ts=min(end_ts, m.close_ts), model_pin=model_pin or approved_pin(artifacts_dir),
             expires_ts=pilot_ledger.now() + ARM_WITHIN_MS)
    h = _hash(p)
    pilot_ledger.create_authorization(run_id=run_id, kind=KIND, preview_hash=h, account=account, env=api.env,
                                      expires_ts=p["expires_ts"], preview=p)
    return dict(p, preview_hash=h, approval_phrase=phrase(run_id, h))


def arm(api, control_ledger, pilot_ledger: L.Ledger, artifacts_dir: str, *, run_id: str, approval: str, account: str,
        feed_status=None, account_reconciled=False, stage_b_passed=False) -> tuple[WritePermit, dict]:
    """Consume the single-use authorization for exactly the previewed market. Every gate is checked again. Returns
    the write permit and the stored preview; the permit dies with the process (a restart never re-arms)."""
    row = pilot_ledger.db.execute("SELECT * FROM authorizations WHERE run_id=?", (run_id,)).fetchone()
    if row is None or row["kind"] != KIND:
        raise PilotBlocked("unknown pilot run id")
    stored = json.loads(row["preview"])
    if approval.strip() != phrase(run_id, row["preview_hash"]) or _hash(stored) != row["preview_hash"]:
        raise PilotBlocked("approval does not match this exact preview")
    if stored["rehearsal"]:
        if api.env != "mock" or guards.is_crypto_ticker(stored["ticker"]):
            raise PilotBlocked("a rehearsal authorization can never arm a real exchange or a crypto market")
    else:
        blockers = gates(control_ledger, artifacts_dir, feed_status=feed_status, account_reconciled=account_reconciled,
                         stage_b_passed=stage_b_passed)
        if blockers:
            raise PilotBlocked("pilot blocked:\n  - " + "\n  - ".join(blockers))
    guards.assert_ticker_allowed(stored["ticker"])
    _check_market(api, pilot_ledger, stored["ticker"])
    try:
        pilot_ledger.consume_authorization(run_id=run_id, kind=KIND, preview_hash=row["preview_hash"], account=account,
                                           env=api.env)
    except L.AuthorizationError as e:
        raise PilotBlocked(str(e)) from e
    now = pilot_ledger.now()
    pilot_ledger.set_meta("pilot_armed", json.dumps(dict(run_id=run_id, ticker=stored["ticker"], armed_ts=now,
                                                         end_ts=stored["end_ts"], rehearsal=stored["rehearsal"])))
    if not stored["rehearsal"]:
        record_exposure(control_ledger, now, stored["end_ts"], stored["ticker"])
    return WritePermit(api.env, account, "pilot", frozenset([stored["ticker"]]), authorization_run_id=run_id), stored


def session(api, pilot_ledger: L.Ledger, fees, permit: WritePermit, stored: dict, *, stop_file: str, model_pin: str,
            required_margin: Decimal, expected_user_id: str | None = None) -> PilotSession:
    """The capped session for an armed run: immutable budgets for the market and for the whole pilot."""
    if required_margin != REQUIRED_MARGIN:
        raise PilotBlocked(f"the strategy reports a minimum edge of {required_margin}, not {REQUIRED_MARGIN}; refusing to guess")
    run_id, ticker = stored["run_id"], stored["ticker"]
    engine = Engine(ledger=pilot_ledger, api=api, mode="pilot", account=stored["account"], fees=fees,
                    scopes={f"pilot:{run_id}": PILOT_TOTAL_CAP, f"market:{ticker}": PER_MARKET_CAP}, permit=permit,
                    stop_file=stop_file, run_id=run_id, model_pin=model_pin, expected_user_id=expected_user_id)
    return PilotSession(engine, ticker, expiry_ts=stored["end_ts"], required_margin=required_margin)


def recover(api, pilot_ledger: L.Ledger, fees, *, account: str, stop_file: str) -> dict:
    """After a restart nothing is armed. Outstanding authorizations are revoked; a pilot that had been armed is
    stopped for good (a restart is a fault, and budgets never reset); what the dead process left is reconciled
    READ-ONLY. The permit used here covers no market, so the engine it returns cannot send an order."""
    armed = json.loads(pilot_ledger.get_meta("pilot_armed") or "null")
    if armed and not pilot_ledger.get_meta("pilot_stopped"):
        pilot_ledger.set_meta("pilot_stopped", "restart")
    revoked = pilot_ledger.revoke_authorizations()
    engine = Engine(ledger=pilot_ledger, api=api, mode="pilot", account=account, fees=fees, scopes={},
                    permit=WritePermit(api.env, account, "pilot", frozenset()), stop_file=stop_file,
                    run_id=armed["run_id"] if armed else "recovery", model_pin="recovery (read-only)")
    unresolved = engine.reconcile()
    pilot_ledger.journal("recovery", {"revoked": revoked, "unresolved": unresolved})
    return dict(engine=engine, armed=armed, pilot_stopped=pilot_ledger.get_meta("pilot_stopped"), revoked=revoked,
                unresolved=unresolved, halted=pilot_ledger.halted())


def record_exposure(control_ledger, start_ts: int, end_ts: int, ticker: str):
    """The pilot interval is permanently marked as exposed for future research."""
    control_ledger.record_exposure(start_ts, end_ts, ticker,
                                   "live pilot interval: exposed; exclude from any future untouched test window")
