"""Position-sizing interface. SYNTHETIC-ONLY for everything except one fixed contract.

Sizers answer one question: how many contracts may this signal buy, given the
aggregate settlement exposure the account already carries (existing inventory
plus pending orders)? They never change a strategy's side, limit or gates.

Live configurations may only use `FixedContracts(1)`. Every Kelly variant and
fixed-dollar sizing is refused by `sizer_for(..., live=True)`; nothing in this
module has been fitted, tuned or evaluated on market data.
"""
from __future__ import annotations

from dataclasses import dataclass
from decimal import ROUND_FLOOR, Decimal

from .money import ONE, ZERO, dec


class SizingDisabled(Exception):
    pass


@dataclass(frozen=True)
class Exposure:
    """Aggregate settlement exposure for one market, in dollars that can still be lost."""
    inventory_cost: Decimal = ZERO      # cost basis (incl. fees) of open contracts
    pending_reserved: Decimal = ZERO    # reservations of orders not yet terminal

    @property
    def at_risk(self) -> Decimal:
        return self.inventory_cost + self.pending_reserved


@dataclass(frozen=True)
class SizeRequest:
    p_win: Decimal            # model probability that the side being bought pays out
    cost: Decimal             # all-in cost per contract (limit price + expected fee)
    bankroll: Decimal         # capital the sizer may reason about
    exposure: Exposure = Exposure()
    confidence: Decimal = ONE  # 0..1, used only by the confidence-adjusted sizer


def _floor(x: Decimal) -> Decimal:
    return max(x, ZERO).to_integral_value(rounding=ROUND_FLOOR)


def kelly_fraction(p_win: Decimal, cost: Decimal) -> Decimal:
    """Full-Kelly bankroll fraction for a contract costing `cost` that pays $1 with probability p."""
    if not (ZERO < cost < ONE) or not (ZERO <= p_win <= ONE):
        raise ValueError("kelly inputs out of range")
    return max((p_win - cost) / (ONE - cost), ZERO)


class FixedContracts:
    name, live_allowed = "fixed_contracts", True

    def __init__(self, contracts=ONE):
        self.contracts = dec(contracts)

    def size(self, r: SizeRequest) -> Decimal:
        return self.contracts


class FixedDollar:
    """Hold at most `dollars` of settlement exposure in the market, counting what is already there."""
    name, live_allowed = "fixed_dollar", False

    def __init__(self, dollars):
        self.dollars = dec(dollars)

    def size(self, r: SizeRequest) -> Decimal:
        return _floor((self.dollars - r.exposure.at_risk) / r.cost)


class FractionalKelly:
    """Target exposure = fraction * full-Kelly * bankroll, net of existing inventory and pending orders."""
    live_allowed = False

    def __init__(self, fraction, name=None):
        self.fraction = dec(fraction)
        if not (ZERO < self.fraction <= ONE):
            raise ValueError("kelly fraction must be in (0, 1]")
        self.name = name or f"kelly_{self.fraction}"

    def _p(self, r: SizeRequest) -> Decimal:
        return r.p_win

    def size(self, r: SizeRequest) -> Decimal:
        target = self.fraction * kelly_fraction(self._p(r), r.cost) * r.bankroll
        return _floor((target - r.exposure.at_risk) / r.cost)


class ConfidenceAdjustedKelly(FractionalKelly):
    """Shrinks the modeled probability toward the break-even price by (1 - confidence) before sizing."""

    def __init__(self, fraction, name="confidence_adjusted_kelly"):
        super().__init__(fraction, name)

    def _p(self, r: SizeRequest) -> Decimal:
        if not (ZERO <= r.confidence <= ONE):
            raise ValueError("confidence must be in [0, 1]")
        return r.cost + r.confidence * (r.p_win - r.cost)


REGISTRY = {
    "fixed_contracts": lambda cfg: FixedContracts(cfg.get("contracts", "1")),
    "fixed_dollar": lambda cfg: FixedDollar(cfg["dollars"]),
    "eighth_kelly": lambda cfg: FractionalKelly("0.125", "eighth_kelly"),
    "quarter_kelly": lambda cfg: FractionalKelly("0.25", "quarter_kelly"),
    "half_kelly": lambda cfg: FractionalKelly("0.5", "half_kelly"),
    "confidence_adjusted_kelly": lambda cfg: ConfidenceAdjustedKelly(cfg.get("fraction", "0.25")),
}


def sizer_for(cfg: dict | None, *, live: bool):
    """Build a sizer. In any live configuration only one fixed contract is permitted."""
    cfg = cfg or {"method": "fixed_contracts", "contracts": "1"}
    method = cfg.get("method", "fixed_contracts")
    if method not in REGISTRY:
        raise SizingDisabled(f"unknown sizing method {method!r}")
    s = REGISTRY[method](cfg)
    if live and not (s.live_allowed and isinstance(s, FixedContracts) and s.contracts == ONE):
        raise SizingDisabled(f"sizing method {method!r} is disabled in live configurations; only one fixed contract is allowed")
    return s
