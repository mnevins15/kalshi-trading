"""BTC micro-pilot gate, preview and arm. Trading logic lives in pilot_core.PilotSession.

Defaults that cannot be changed from the command line in this build:
one market, one contract per qualifying second, $5 gross (including fees,
both sides) for the market AND $5 for the whole initial pilot. Multi-market
runs are not enabled.
"""
from __future__ import annotations

import hashlib
import json
import uuid
from decimal import Decimal

from .. import guards
from .. import ledger as L
from ..money import ZERO
from . import shadow

PER_MARKET_CAP = Decimal("5.00")
PILOT_TOTAL_CAP = Decimal("5.00")
# Owner decision: the live pilot enforces the strategy's minimum modeled edge after EXPECTED actual fees.
# The 2-cent figure is as stated by the owner; confirm it against STRATEGY.md when the model is imported.
REQUIRED_MARGIN = Decimal("0.02")
KIND = "pilot"
SERIES = "KXBTC15M"


class PilotBlocked(Exception):
    pass


def gates(control_ledger, artifacts_dir: str, *, feed_status=None, account_reconciled=False,
          stage_b_passed=False) -> list[str]:
    """Every unmet precondition. Empty list is necessary but not sufficient: the owner arm is separate."""
    blockers = list(shadow.readiness(control_ledger, artifacts_dir, feed_status)["blockers"])
    if control_ledger is None or control_ledger.get_meta("shadow_healthy") != "1":
        blockers.append("shadow: no record of healthy shadow operation")
    if control_ledger is None or control_ledger.get_meta("safety_tests_passed") != "1":
        blockers.append("safety: no record of a passing safety-test run for this build")
    if not account_reconciled:
        blockers.append("account: not reconciled")
    if not stage_b_passed:
        blockers.append("stage B: no reconciled real-money production execution test on record")
    return blockers


def preview(api, control_ledger, pilot_ledger: L.Ledger, artifacts_dir: str, *, ticker: str, account: str,
            end_ts: int, market_count: int = 1, feed_status=None, account_reconciled=False,
            stage_b_passed=False) -> dict:
    if market_count != 1:
        raise PilotBlocked("multi-market pilots are not enabled in this build")
    if not ticker.startswith(SERIES + "-"):
        raise PilotBlocked(f"the pilot only trades one owner-approved future {SERIES} market")
    guards.assert_ticker_allowed(ticker)                       # protected-window markets are refused forever
    blockers = gates(control_ledger, artifacts_dir, feed_status=feed_status, account_reconciled=account_reconciled,
                     stage_b_passed=stage_b_passed)
    if blockers:
        raise PilotBlocked("pilot blocked:\n  - " + "\n  - ".join(blockers))
    if pilot_ledger.intents() or pilot_ledger.get_meta("pilot_stopped"):
        raise PilotBlocked("this pilot ledger has already been used; budgets never reset")
    m = api.get_market(ticker)
    if m.status != "active" or m.close_ts is None or m.close_ts <= pilot_ledger.now():
        raise PilotBlocked("market is not an open, future market")
    if api.get_position(ticker) != ZERO or api.resting_orders(ticker):
        raise PilotBlocked("starting position must be flat with no resting orders")
    run_id = "pilot-" + uuid.uuid4().hex[:16]
    p = dict(run_id=run_id, env=api.env, account=account, ticker=ticker, market_count=1,
             max_contracts_per_second="1", per_market_cap=str(PER_MARKET_CAP), pilot_total_cap=str(PILOT_TOTAL_CAP),
             caps_basis="cumulative gross purchases including fees, both sides; never replenished",
             stop_conditions="first cap, expiry, fault or market close", auto_roll=False,
             required_margin_after_expected_fees=str(REQUIRED_MARGIN), sizing="fixed: 1 contract (Kelly disabled)",
             end_ts=min(end_ts, m.close_ts), model_pin=shadow.approved_pin(artifacts_dir),
             expires_ts=pilot_ledger.now() + 300_000)
    h = hashlib.sha256(json.dumps(p, sort_keys=True).encode()).hexdigest()
    pilot_ledger.create_authorization(run_id=run_id, kind=KIND, preview_hash=h, account=account, env=api.env,
                                      expires_ts=p["expires_ts"], preview=p)
    return dict(p, preview_hash=h, approval_phrase=f"ARM {run_id} {h[:16]}")


def record_exposure(control_ledger, start_ts: int, end_ts: int, ticker: str):
    """The pilot interval is permanently marked as exposed for future research."""
    control_ledger.record_exposure(start_ts, end_ts, ticker,
                                   "live pilot interval: exposed; exclude from any future untouched test window")
