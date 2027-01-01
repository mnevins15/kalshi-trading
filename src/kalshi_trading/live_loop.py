"""Event-processing loop shared by shadow (read-only) and the pilot.

One decision per whole second, using only events received by that second,
exactly like replay. The loop itself never sends an order: it hands each
decision and the current feed health to a sink (a recorder in shadow, a
PilotSession in the pilot). It refuses to start on a BTC market unless the
permissions its caller names are in force, and a real (imported, approved)
strategy and verified parity are in place.
"""
from __future__ import annotations

from . import guards, permissions
from .engine import Health
from .feeds import Synchronizer

SECOND = 1000


class LoopBlocked(Exception):
    pass


class LiveLoop:
    def __init__(self, *, strategy, sync: Synchronizer, ticker: str, sink, control_ledger=None,
                 parity_verified: bool = False, record=None, permits=()):
        guards.assert_ticker_allowed(ticker)
        if guards.is_crypto_ticker(ticker):
            permissions.require(control_ledger, permits)                 # raises NotReleased while the gate is closed
            if not getattr(strategy, "IS_REAL", False):
                raise LoopBlocked("a BTC market needs the imported, approved Strategy A; the synthetic adapter is refused")
            if not parity_verified:
                raise LoopBlocked("reference parity is not verified for the pinned model")
        self.strategy, self.sync, self.ticker, self.sink = strategy, sync, ticker, sink
        self.record = record if record is not None else []
        self.last_second: int | None = None

    def pump(self):
        """Deliver normalized, continuity-checked events to the strategy in receive order."""
        for ev in self.sync.drain():
            guards.assert_ts_allowed(ev["recv_ts"])
            self.strategy.on_event(ev)

    def tick(self, now: int):
        """Call at least once per second; emits at most one decision per whole second."""
        second = now - now % SECOND
        if self.last_second is not None and second <= self.last_second:
            return None
        self.pump()
        self.last_second = second
        health: Health = self.sync.status(now)
        d = self.strategy.decide(second)
        self.record.append((d, health))
        if d.skip is None:
            self.sink(d, health)
        return d
