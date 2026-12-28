"""Demo mode: demo host and mock funds only.

`run_scenarios` exercises order-lifecycle cases on the in-process MockExchange
and labels every one SIMULATED. `demo_order` sends one IOC to the real demo
host (when demo-only credentials are configured). While the frozen test is
sealed, only unrelated (non-crypto) demo tickers are allowed.
"""
from __future__ import annotations

import os
import uuid
from decimal import Decimal

from .. import guards, reconcile
from .. import ledger as L
from ..engine import Engine, Signal, WritePermit
from ..exchange import MockExchange
from ..fees import FeeBook, FeeSchedule
from ..money import dec

D = Decimal
TICKER = "SYNTHDEMO-TEST-1"


def _setup(state_dir, name, exchange=None):
    ex = exchange or MockExchange(cash=D("50"))
    if TICKER not in ex.markets:
        ex.add_market(TICKER)
    ledger = L.Ledger(os.path.join(state_dir, f"demo-sim-{name}.db"), writer=True)
    fees = FeeBook([FeeSchedule("SYNTHDEMO", D("0.07"), "mock", "n/a")])
    eng = Engine(ledger=ledger, api=ex, mode="demo", account="mock-account", fees=fees, scopes={"demo-sim": D("5")},
                 permit=WritePermit("mock", "mock-account", "demo", frozenset([TICKER])),
                 stop_file=os.path.join(state_dir, "STOP"), run_id=f"demo-{name}", model_pin="synthetic decisions")
    return ex, ledger, eng


def run_scenarios(state_dir: str) -> list[dict]:
    os.makedirs(state_dir, exist_ok=True)
    tag = uuid.uuid4().hex[:8]
    sig = lambda side="yes", limit="0.40", n="1": Signal(TICKER, side, D(n), D(limit), 0)  # noqa: E731
    results = []

    def case(name, fn):
        ex, ledger, eng = _setup(state_dir, f"{tag}-{name}")
        try:
            ok, detail = fn(ex, ledger, eng)
        except Exception as e:  # noqa: BLE001
            ok, detail = False, f"{type(e).__name__}: {e}"
        finally:
            ledger.close()
        results.append(dict(scenario=name, label="SIMULATED (mock exchange, not the Kalshi demo host)", passed=ok, detail=detail))

    def accept(ex, ledger, eng):
        ex.set_book(TICKER, yes_asks=[(D("0.35"), D("5"))])
        o = eng.submit(sig())
        return o.status == L.FILLED, o.status

    def reject(ex, ledger, eng):
        ex.inject.append("reject")
        o = eng.submit(sig())
        return o.status == L.REJECTED and ledger.charged("demo-sim") == 0, o.status

    def zero(ex, ledger, eng):
        ex.set_book(TICKER, yes_asks=[(D("0.60"), D("5"))])
        o = eng.submit(sig())
        return o.status == L.ZERO_FILL and ledger.charged("demo-sim") == 0, o.status

    def partial(ex, ledger, eng):
        ex.set_book(TICKER, yes_asks=[(D("0.35"), D("5"))])
        ex.inject.append("partial")
        o = eng.submit(sig())
        return o.status == L.PARTIAL and ledger.intent(o.intent_id)["filled_count"] == "0.5", o.status

    def disconnect(ex, ledger, eng):
        ex.set_book(TICKER, yes_asks=[(D("0.35"), D("5"))])
        ex.inject.append("lost_ack")
        o = eng.submit(sig())
        blocked = eng.submit(sig())
        return (o.status == L.UNKNOWN and blocked.status == "BLOCKED" and ex.create_calls == 1), \
            f"{o.status}; next order {blocked.status}; writes sent={ex.create_calls}"

    def restart(ex, ledger, eng):
        ex.set_book(TICKER, yes_asks=[(D("0.35"), D("5"))])
        ex.inject.append("lost_ack")
        eng.submit(sig())
        path = ledger.path
        ledger.close()
        l2 = L.Ledger(path, writer=True)
        e2 = Engine(ledger=l2, api=ex, mode="demo", account="mock-account", fees=eng.fees, scopes={"demo-sim": D("5")},
                    permit=eng.permit, stop_file=eng.stop_file, run_id="demo-restart", model_pin="synthetic decisions")
        left, row = e2.unsettled(), l2.intents()[0]
        l2.close()
        return (left == [row["intent_id"]] and row["status"] == L.UNKNOWN and row["charged"] == row["reserved"] and ex.create_calls == 1), \
            f"still {row['status']}, its whole reservation held; writes sent={ex.create_calls}"

    def settlement(ex, ledger, eng):
        ledger.set_meta("baseline_cash", ex.get_balance())
        ex.set_book(TICKER, yes_asks=[(D("0.35"), D("5"))])
        eng.submit(sig())
        ex.settle(TICKER, "yes")
        reconcile.sync_settlements(ledger, ex, [TICKER])
        rep = reconcile.build_report(ledger, ex)
        return rep["reconciled"], f"net_pnl={rep['markets'][0]['net_pnl']}"

    for name, fn in (("ioc_accept_fill", accept), ("ioc_reject", reject), ("ioc_zero_fill", zero),
                     ("ioc_partial_fill", partial), ("disconnect_lost_ack", disconnect),
                     ("restart_recovery", restart), ("settlement", settlement)):
        case(name, fn)
    return results


def demo_order(api, ledger: L.Ledger, fees: FeeBook, *, ticker, side, count, limit, account, stop_file,
               cap=Decimal("5")) -> dict:
    """One IOC on the Kalshi demo host with mock funds, from an owner-supplied (synthetic) decision."""
    if api.env != "demo":
        raise guards.IsolationError("demo mode only talks to the demo host")
    if guards.is_crypto_ticker(ticker):
        raise guards.IsolationError("crypto tickers are not allowed in demo mode while the frozen test is sealed")
    m = api.get_market(ticker)
    guards.assert_unrelated_market(m.ticker, series=m.series, category=m.category, title=m.title)
    permit = WritePermit("demo", account, "demo", frozenset([ticker]), max_orders=1)
    api.bind_permit(permit)
    eng = Engine(ledger=ledger, api=api, mode="demo", account=account, fees=fees, scopes={"demo-total": cap},
                 permit=permit, stop_file=stop_file, run_id="demo-" + uuid.uuid4().hex[:12],
                 model_pin="owner-supplied synthetic decision")
    out = eng.submit(Signal(ticker, side, dec(count), dec(limit), ledger.now()))
    return dict(status=out.status, reason=out.reason, intent_id=out.intent_id, label="KALSHI DEMO (mock funds)")
