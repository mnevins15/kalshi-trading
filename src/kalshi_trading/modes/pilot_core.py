"""Capped pilot session logic, shared by the simulated pilot ledger and the live micro-pilot.

One market, at most one contract per qualifying second, immutable budgets,
stop at the first cap / expiry / fault / close. No auto-roll, no resizing to
spend the budget, no exits. Every blocked signal is recorded.
"""
from __future__ import annotations

from ..engine import Engine, Health, Outcome, Signal
from ..money import ONE
from ..strategy import Decision


class PilotSession:
    def __init__(self, engine: Engine, ticker: str, *, expiry_ts: int, required_margin=None):
        self.engine, self.ticker, self.expiry_ts, self.required_margin = engine, ticker, expiry_ts, required_margin
        self.ledger = engine.ledger

    @property
    def stopped(self) -> str | None:
        return self.ledger.get_meta("pilot_stopped")

    def stop(self, reason: str):
        if not self.stopped:
            self.ledger.set_meta("pilot_stopped", reason)   # durable: survives restarts, never auto-cleared

    def _block(self, d: Decision, reason: str) -> Outcome:
        self.ledger.block(run_id=self.engine.run_id, ticker=d.ticker, side=d.side, decision_ts=d.ts, reason=reason)
        return Outcome("BLOCKED", reason=reason)

    def on_decision(self, d: Decision, health: Health | None = None) -> Outcome | None:
        if d.skip is not None:
            return None
        if self.stopped:
            return self._block(d, f"pilot_stopped:{self.stopped}")
        if d.ticker != self.ticker:
            return self._block(d, "other_market")
        if self.ledger.now() >= self.expiry_ts:
            self.stop("expiry")
            return self._block(d, "pilot_stopped:expiry")
        second = d.ts // 1000
        if self.ledger.get_meta("pilot_last_second") == str(second):
            return self._block(d, "one_order_per_second")
        self.ledger.set_meta("pilot_last_second", second)
        count = min(d.count, ONE)   # never more than one contract; never sized up
        out = self.engine.submit(Signal(d.ticker, d.side, count, d.limit, d.ts, d.fair_value, self.required_margin), health)
        if out.status == "BLOCKED" and out.reason.startswith("cap"):
            self.stop("cap")
        elif self.ledger.halted():
            self.stop("fault")
        return out
