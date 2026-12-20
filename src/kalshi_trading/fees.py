"""Exchange fee *ceilings* for pre-trade reservation.

This module only produces a conservative upper bound used to reserve budget
before an order is sent. Actual fees always come from exchange fill records
(`fee_cost`) during reconciliation. The reference model's fee assumptions are
a separate thing and live with the strategy adapter, never here.

A missing schedule is an error: live submission is blocked when the fee
ceiling is unknown.
"""
from __future__ import annotations

from dataclasses import dataclass
from decimal import ROUND_CEILING, Decimal

from .money import CENT, ZERO, ceil_to, dec

HALF = Decimal("0.5")


class FeeScheduleMissing(Exception):
    pass


@dataclass(frozen=True)
class FeeSchedule:
    series: str             # ticker prefix this schedule applies to
    taker_rate: Decimal     # fee = rate * C * P * (1 - P), before rounding
    source: str             # where the owner read the rate
    as_of: str              # date the owner re-checked it
    rounding_slack: Decimal = CENT   # extra allowance for exchange rounding

    def ceiling(self, count: Decimal, paid_limit: Decimal) -> Decimal:
        """Upper bound on total fees for buying `count` at up to `paid_limit`.

        P*(1-P) peaks at 0.5 and fills can be better than the limit, so the
        worst case is at min(limit, 0.5). Every whole contract is assumed to
        fill separately and round up to a cent, plus a slack for rounding.
        """
        if count <= ZERO or not (ZERO < paid_limit < 1):
            raise ValueError("bad fee inputs")
        p = min(paid_limit, HALF)
        per_contract = ceil_to(self.taker_rate * p * (1 - p), CENT)
        whole = count.to_integral_value(rounding=ROUND_CEILING)
        return per_contract * whole + self.rounding_slack


class FeeBook:
    def __init__(self, schedules: list[FeeSchedule]):
        self._s = sorted(schedules, key=lambda s: -len(s.series))

    @staticmethod
    def from_config(rows) -> "FeeBook":
        out = []
        for r in rows or []:
            rate = dec(r["taker_rate"])
            if not (ZERO <= rate < 1) or not r.get("source") or not r.get("as_of"):
                raise ValueError(f"invalid fee schedule row: {r!r}")
            out.append(FeeSchedule(r["series"], rate, r["source"], str(r["as_of"]),
                                   dec(r.get("rounding_slack", "0.01"))))
        return FeeBook(out)

    def for_ticker(self, ticker: str) -> FeeSchedule:
        for s in self._s:
            if ticker == s.series or ticker.startswith(s.series + "-"):
                return s
        raise FeeScheduleMissing(f"no fee schedule configured for {ticker}")
