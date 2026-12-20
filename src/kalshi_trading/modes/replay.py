"""Replay mode (the default): offline, synthetic or approved development fixtures only.

Pipeline: timestamped events -> per-second decision -> risk -> mock exchange
-> fills, positions, fees -> settlement -> reconciliation + measurement.

Availability is decided by `recv_ts` only. An hourly update whose source
timestamp is old but which arrives late must not influence any decision made
before it arrived (the look-ahead correction).
"""
from __future__ import annotations

import json
import os
import uuid
from decimal import Decimal

from .. import guards, measure, reconcile
from ..engine import Engine, WritePermit
from ..exchange import MockExchange
from ..fees import FeeBook, FeeSchedule
from ..ledger import Ledger
from ..money import ONE, ZERO, dec
from ..strategy import load_strategy
from .pilot_core import PilotSession

REGISTERED_DELAY_MS = 1000     # replay-only arrival delay; live uses measured latency
SECOND = 1000


class SimClock:
    def __init__(self, t=0):
        self.t = t

    def __call__(self):
        return self.t


def load_fixture(path: str) -> dict:
    with open(path) as fh:
        fx = json.load(fh, parse_float=lambda s: (_ for _ in ()).throw(ValueError(f"float literal {s} in fixture")))
    validate_fixture(fx)
    return fx


def validate_fixture(fx: dict):
    if "SYNTHETIC" not in fx.get("label", "") and not fx.get("approved_development_fixture"):
        raise guards.IsolationError("replay accepts only fixtures labeled SYNTHETIC or approved development fixtures")
    m = fx["market"]
    guards.assert_ticker_allowed(m["ticker"])
    for ts in (m["open_ts"], m["close_ts"]):
        guards.assert_ts_allowed(ts, "market")
    for ev in fx["events"]:
        guards.assert_ts_allowed(ev["recv_ts"])
        guards.assert_ts_allowed(ev["source_ts"])
    if "SYNTHETIC" in fx.get("label", "") and guards.is_crypto_ticker(m["ticker"]):
        raise guards.IsolationError("synthetic fixtures must not use crypto-looking tickers")


def decisions_for(fx: dict, strategy_name="synthetic", artifacts_dir="artifacts") -> list:
    """Pure decision pass: one decision per second using only events received by that second."""
    m = fx["market"]
    strat = load_strategy(strategy_name, m, artifacts_dir)
    events = sorted(fx["events"], key=lambda e: (e["recv_ts"], e["seq"]))
    out, i = [], 0
    for t in range(m["open_ts"], m["close_ts"], SECOND):
        while i < len(events) and events[i]["recv_ts"] <= t:
            strat.on_event(events[i])
            i += 1
        out.append(strat.decide(t))
    return out


def book_at(events: list, t: int) -> dict | None:
    """Latest 15m book received at or before t."""
    last = None
    for e in events:
        if e["recv_ts"] > t:
            break
        if e["source"] == "book":
            last = e
    return last


def simulate_fill(d, book: dict | None, fee_fn) -> dict:
    """Reference-style one-second arrival fill: IOC against the book at arrival, uncapped, no book impact."""
    base = dict(side=d.side, count=str(d.count), limit=str(d.limit), decision_ts=d.ts, filled="0", avg_price=None, fee="0")
    if book is None:
        return dict(base, status="missed")
    ask, size = dec(book[f"{d.side}_ask"]), dec(book[f"{d.side}_size"])
    take = min(size, d.count) if ask <= d.limit else ZERO
    if take == ZERO:
        return dict(base, status="missed")
    return dict(base, status="filled" if take == d.count else "partial", filled=str(take), avg_price=str(ask),
                fee=str(fee_fn(take, ask)))


def _run_pilot_ledger(fx, decisions, events, db_path, run_id, caps, delay_ms, fee_rate, model_pin, fee_rule=None):
    m = fx["market"]
    clock = SimClock(m["open_ts"])
    ledger = Ledger(db_path, writer=True, clock=clock)
    ex = MockExchange(cash=Decimal("100"), fee_rate=fee_rate, clock=clock, precision=Decimal("0.0001"))  # direct member
    ex.add_market(m["ticker"], close_ts=m["close_ts"])
    ledger.set_meta("baseline_cash", ex.get_balance())
    series = m["ticker"].split("-")[0]
    fees = FeeBook([fee_rule or FeeSchedule(series, fee_rate, "synthetic mock schedule", "n/a")])
    scopes = {f"pilot:{run_id}": caps["pilot_total"], f"market:{m['ticker']}": caps["per_market"]}
    engine = Engine(ledger=ledger, api=ex, mode="replay", account="mock-account", fees=fees, scopes=scopes,
                    permit=WritePermit("mock", "mock-account", "replay", frozenset([m["ticker"]])),
                    stop_file=os.path.join(os.path.dirname(db_path), "STOP"), run_id=run_id,
                    model_pin=model_pin)
    pilot = PilotSession(engine, m["ticker"], expiry_ts=m["close_ts"])
    for d in decisions:
        if d.skip is not None:
            continue
        clock.t = d.ts + delay_ms
        b = book_at(events, clock.t)
        if b:
            ex.set_book(m["ticker"], [(dec(b["yes_ask"]), dec(b["yes_size"]))], [(dec(b["no_ask"]), dec(b["no_size"]))])
        pilot.on_decision(d)
    clock.t = m["close_ts"]
    ex.settle(m["ticker"], m["result"])
    reconcile.sync_settlements(ledger, ex, [m["ticker"]])
    return ledger, ex


def run_replay(fx: dict, state_dir: str, *, strategy_name="synthetic", caps=None, simulate_actual=False,
               artifacts_dir="artifacts", fee_rule=None) -> dict:
    validate_fixture(fx)
    caps = caps or {"pilot_total": Decimal("5"), "per_market": Decimal("5")}
    os.makedirs(state_dir, exist_ok=True)
    m = fx["market"]
    run_id = "replay-" + uuid.uuid4().hex[:12]
    events = sorted(fx["events"], key=lambda e: (e["recv_ts"], e["seq"]))
    strat = load_strategy(strategy_name, m, artifacts_dir)
    decisions = decisions_for(fx, strategy_name, artifacts_dir)
    fee_rate = Decimal("0.07")

    # Ledger 1: frozen uncapped one-second simulation.
    frozen = {}
    for d in decisions:
        if d.skip is None:
            frozen[(m["ticker"], d.ts, d.side)] = simulate_fill(d, book_at(events, d.ts + REGISTERED_DELAY_MS), strat.reference_fee)
    # Ledger 2: simulated pilot through the real engine with live caps and safety rules.
    ledger, ex = _run_pilot_ledger(fx, decisions, events, os.path.join(state_dir, f"{run_id}.db"), run_id, caps,
                                   REGISTERED_DELAY_MS, fee_rate, strat.MODEL_PIN, fee_rule)
    for d in decisions:
        ledger.put_opportunity("decision", run_id, m["ticker"], d.ts, d.side or "", None, d.as_dict())
    for k, o in frozen.items():
        ledger.put_opportunity("frozen_sim", run_id, k[0], k[1], k[2], None, o)
    pilot = measure.engine_opportunities(ledger)
    for k, o in pilot.items():
        ledger.put_opportunity("sim_pilot", run_id, k[0], k[1], k[2], o.get("intent_id"), o)
    # Ledger 3 stand-in (offline only): same engine, one extra second of latency. Clearly not real execution.
    actual = None
    if simulate_actual:
        l3, _ = _run_pilot_ledger(fx, decisions, events, os.path.join(state_dir, f"{run_id}-simactual.db"),
                                  run_id, caps, 2 * REGISTERED_DELAY_MS, fee_rate, strat.MODEL_PIN)
        actual = measure.engine_opportunities(l3)
        l3.close()
    rep = reconcile.build_report(ledger, ex)
    meas = measure.compare(frozen, pilot, actual, {m["ticker"]: m["result"]},
                           actual_label="SIMULATED actual (mock exchange, +1s latency) -- not real execution")
    out = dict(run_id=run_id, label=fx["label"], model_pin=strat.MODEL_PIN, ledger_path=ledger.path,
               decisions=[d.as_dict() for d in decisions],
               n_decisions=len(decisions), n_signals=sum(1 for d in decisions if d.skip is None),
               frozen=frozen, reconciliation=rep, measurement=meas, pilot_stopped=ledger.get_meta("pilot_stopped"))
    ledger.close()
    return out


# ---- parity -------------------------------------------------------------------------------
EXACT_FIELDS = ("ts", "ticker", "gates", "skip", "side", "count", "limit")


def compare_decisions(actual: list[dict], expected: list[dict], tolerances: dict | None = None) -> dict:
    """Exact match on gates, skips, side, quantity, economic limit and decision time; features within tolerance.

    Returns the earliest divergent event. Aggregate P&L is deliberately not an input.
    """
    tolerances = tolerances or {}
    for i, (a, e) in enumerate(zip(actual, expected)):
        for f in EXACT_FIELDS:
            av, ev = a.get(f), e.get(f)
            if f in ("count", "limit") and av is not None and ev is not None:
                av, ev = dec(av), dec(ev)
            if av != ev:
                return dict(match=False, index=i, ts=e.get("ts"), field=f, actual=a.get(f), expected=e.get(f))
        for name, ev in (e.get("features") or {}).items():
            av = (a.get("features") or {}).get(name)
            tol = dec(tolerances.get(name, "0"))
            if av is None or abs(dec(av) - dec(ev)) > tol:
                return dict(match=False, index=i, ts=e.get("ts"), field=f"feature:{name}", actual=av, expected=ev,
                            tolerance=str(tol))
    if len(actual) != len(expected):
        i = min(len(actual), len(expected))
        return dict(match=False, index=i, ts=None, field="length", actual=len(actual), expected=len(expected))
    return dict(match=True, compared=len(expected))


def compare_fills(actual: dict, expected: dict) -> dict:
    """Separate check of the one-second simulated arrival/fill logic. Keys: 'ticker|ts|side'."""
    for k in sorted(set(actual) | set(expected), key=lambda s: (int(s.split("|")[1]), s)):
        a, e = actual.get(k), expected.get(k)
        if a is None or e is None:
            return dict(match=False, key=k, field="presence", actual=a is not None, expected=e is not None)
        for f in ("status", "filled", "avg_price", "fee"):
            av, ev = a.get(f), e.get(f)
            same = (dec(av) == dec(ev)) if f != "status" and av is not None and ev is not None else av == ev
            if not same:
                return dict(match=False, key=k, field=f, actual=av, expected=ev)
    return dict(match=True, compared=len(expected))


def parity_gate(strategy_is_real: bool, decision_cmp: dict, fill_cmp: dict, reference_complete: bool) -> dict:
    """BTC use is blocked on any mismatch, incomplete reference artifacts, or a non-reference strategy."""
    reasons = []
    if not strategy_is_real:
        reasons.append("strategy under test is the synthetic adapter, not the imported reference")
    if not reference_complete:
        reasons.append("reference artifacts incomplete")
    if not decision_cmp.get("match"):
        reasons.append(f"decision mismatch at earliest divergent event: {decision_cmp}")
    if not fill_cmp.get("match"):
        reasons.append(f"simulated fill mismatch: {fill_cmp}")
    return dict(btc_parity_verified=not reasons, blockers=reasons)
