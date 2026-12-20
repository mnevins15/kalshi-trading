"""Strategy interface, the SYNTHETIC test adapter, and the (disabled) Strategy A loader.

The synthetic adapter is a made-up three-input toy rule used only to exercise
the pipeline end to end. It is NOT Strategy A, shares no parameters with it,
and can never unlock a BTC mode.
"""
from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from decimal import Decimal

from .money import CENT, ONE, ZERO, ceil_to, dec, floor_to

SYNTHETIC_PIN = "SYNTHETIC-TEST-ADAPTER (not Strategy A)"


class ModelNotAvailable(Exception):
    pass


@dataclass(frozen=True)
class Decision:
    ts: int
    ticker: str
    gates: dict
    skip: str | None            # reason when no order is wanted
    side: str | None = None
    count: Decimal | None = None
    limit: Decimal | None = None          # economic limit for `side`
    fair_value: Decimal | None = None     # for `side`
    features: dict = field(default_factory=dict)

    def as_dict(self) -> dict:
        s = lambda v: None if v is None else str(v)  # noqa: E731
        return dict(ts=self.ts, ticker=self.ticker, gates=self.gates, skip=self.skip, side=self.side,
                    count=s(self.count), limit=s(self.limit), fair_value=s(self.fair_value),
                    features={k: str(v) for k, v in self.features.items()})


class SyntheticTestAdapter:
    """Toy rule over three synthetic inputs: spot trades, an hourly probability, a 15m book."""

    NAME = "synthetic"
    MODEL_PIN = SYNTHETIC_PIN
    IS_REAL = False
    FRESH_MS = {"spot": 5_000, "hourly": 120_000, "book": 3_000}
    EDGE, MARGIN, SCALE, CUTOFF_MS = Decimal("0.05"), Decimal("0.03"), Decimal("200"), 30_000

    def __init__(self, market: dict):
        self.ticker = market["ticker"]
        self.strike = dec(market["strike"])
        self.close_ts = market["close_ts"]
        self.last: dict[str, dict] = {}

    def on_event(self, ev: dict):
        """Events are delivered in receive order; only recv_ts decides availability."""
        self.last[ev["source"]] = ev

    def decide(self, ts: int) -> Decision:
        gates = {f"fresh_{s}": s in self.last and ts - self.last[s]["recv_ts"] <= ms for s, ms in self.FRESH_MS.items()}
        gates["in_window"] = ts < self.close_ts - self.CUTOFF_MS
        if not all(gates.values()):
            return Decision(ts, self.ticker, gates, "gate:" + ",".join(k for k, v in gates.items() if not v))
        spot = dec(self.last["spot"]["price"])
        spot_p = min(max(Decimal("0.5") + (spot - self.strike) / self.SCALE, CENT), ONE - CENT)
        value = (dec(self.last["hourly"]["prob"]) + spot_p) / 2
        book = self.last["book"]
        feats = {"spot_p": spot_p, "value_yes": value}
        for side, v, ask in (("yes", value, dec(book["yes_ask"])), ("no", ONE - value, dec(book["no_ask"]))):
            if v - ask >= self.EDGE:
                limit = floor_to(v - self.MARGIN, CENT)
                return Decision(ts, self.ticker, gates, None, side, ONE, limit, v, feats)
        return Decision(ts, self.ticker, gates, "no_edge", features=feats)

    @staticmethod
    def reference_fee(count: Decimal, price: Decimal) -> Decimal:
        """Synthetic stand-in for the reference fee assumption (kept apart from exchange fee ceilings)."""
        return ceil_to(Decimal("0.07") * count * price * (ONE - price), CENT)


def approved_pin(artifacts_dir: str) -> dict | None:
    """The approved Strategy A model pin, if the owner has imported and approved one."""
    p = os.path.join(artifacts_dir, "APPROVED_MODEL.json")
    if not os.path.exists(p):
        return None
    with open(p) as fh:
        return json.load(fh)


def approval_scope(artifacts_dir: str) -> tuple:
    """What the owner's approval of the pinned artifact covers. A pin that names no scope covers nothing. Real-money
    trading is only ever in scope through the separate REAL_MONEY_APPROVAL.json for the same digest."""
    from .importer import REAL_MONEY
    pin = approved_pin(artifacts_dir)
    if pin is None:
        return ()
    scope = [s for s in (pin.get("scope") or []) if s != REAL_MONEY]
    p = os.path.join(artifacts_dir, "REAL_MONEY_APPROVAL.json")
    if os.path.exists(p):
        with open(p) as fh:
            rm = json.load(fh)
        if rm.get("outer_sha256") == pin.get("outer_sha256") and REAL_MONEY in (rm.get("scope") or []):
            scope.append(REAL_MONEY)
    return tuple(scope)


def require_scope(artifacts_dir: str, use: str) -> dict:
    """The pin, or ModelNotAvailable when the artifact is not approved for `use`."""
    pin = approved_pin(artifacts_dir)
    if pin is None:
        raise ModelNotAvailable("Strategy A is not approved. Run `kt import-model`, review `kt model-summary`, then `kt approve-model`. "
                                "No parameters are guessed and no substitute model is used.")
    scope = approval_scope(artifacts_dir)
    if use not in scope:
        raise ModelNotAvailable(f"the owner's approval of this artifact does not cover {use!r} (it covers: {', '.join(scope) or 'nothing'})")
    return pin


def load_strategy(name: str, market: dict, artifacts_dir: str = "artifacts", *, use: str = "offline-replay"):
    if name == "synthetic":
        return SyntheticTestAdapter(market)
    if name == "strategy-a":
        # Refuses unless the artifact is imported, owner-approved FOR THIS USE and parity-verified, and every file still matches.
        from .strategy_a.client import StrategyA
        return StrategyA(market, artifacts_dir, use=use)
    raise ModelNotAvailable(f"unknown strategy {name!r}")
