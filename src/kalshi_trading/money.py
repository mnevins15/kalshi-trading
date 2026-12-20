"""Exact money, quantity and price handling. No floats anywhere.

Prices are dollars per contract in (0, 1). The exchange book is quoted from
the YES perspective:

  * buying YES with an economic limit L  -> BID at yes_price <= L
  * buying NO  with an economic limit L  -> ASK at yes_price >= 1 - L

`to_wire` performs that conversion onto the market's tick grid and refuses
any result that would let us pay more than the economic limit.
"""
from __future__ import annotations

from dataclasses import dataclass
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal

ZERO = Decimal("0")
ONE = Decimal("1")
CENT = Decimal("0.01")
PRICE_Q = Decimal("0.0001")


class MoneyError(ValueError):
    pass


def dec(x) -> Decimal:
    """Strict Decimal constructor: floats and non-finite values are rejected."""
    if isinstance(x, bool) or isinstance(x, float):
        raise MoneyError(f"float/bool not allowed for money or quantity: {x!r}")
    if isinstance(x, Decimal):
        d = x
    elif isinstance(x, (int, str)):
        try:
            d = Decimal(x)
        except Exception as e:  # noqa: BLE001
            raise MoneyError(f"not a decimal: {x!r}") from e
    else:
        raise MoneyError(f"unsupported numeric type: {type(x).__name__}")
    if not d.is_finite():
        raise MoneyError(f"non-finite value: {x!r}")
    return d


def ceil_to(x: Decimal, unit: Decimal) -> Decimal:
    return (x / unit).to_integral_value(rounding=ROUND_CEILING) * unit


def floor_to(x: Decimal, unit: Decimal) -> Decimal:
    return (x / unit).to_integral_value(rounding=ROUND_FLOOR) * unit


def fmt_price(p: Decimal) -> str:
    """Wire format: fixed 4 decimals, e.g. '0.1500'. Refuses to round."""
    q = p.quantize(PRICE_Q)
    if q != p:
        raise MoneyError(f"price {p} has more than 4 decimals")
    return f"{q:.4f}"


def fmt_count(c: Decimal) -> str:
    q = c.quantize(CENT)
    if q != c:
        raise MoneyError(f"count {c} has more than 2 decimals")
    return f"{q:.2f}"


@dataclass(frozen=True)
class TickRange:
    start: Decimal
    end: Decimal
    step: Decimal


@dataclass(frozen=True)
class TickTable:
    """Market-specific valid YES prices: union of [start, end] ranges by step."""

    ranges: tuple[TickRange, ...]

    @staticmethod
    def linear_cent() -> "TickTable":
        return TickTable((TickRange(Decimal("0.01"), Decimal("0.99"), Decimal("0.01")),))

    @staticmethod
    def from_rows(rows) -> "TickTable":
        out = []
        for r in rows:
            s, e, st = dec(r["start"]), dec(r["end"]), dec(r["step"])
            # Exchange ranges may span 0.00..1.00; 0 and 1 themselves are never tradable (see to_wire).
            if not (ZERO <= s <= e <= ONE) or st <= ZERO or (e - s) % st != ZERO:
                raise MoneyError(f"invalid tick range {r!r}")
            out.append(TickRange(s, e, st))
        if not out:
            raise MoneyError("empty tick table")
        return TickTable(tuple(out))

    def is_on_tick(self, p: Decimal) -> bool:
        return any(r.start <= p <= r.end and (p - r.start) % r.step == ZERO for r in self.ranges)

    def floor(self, p: Decimal) -> Decimal | None:
        """Largest valid price <= p, or None."""
        best = None
        for r in self.ranges:
            if p >= r.start:
                c = r.start + floor_to(min(p, r.end) - r.start, r.step)
                best = c if best is None or c > best else best
        return best

    def ceil(self, p: Decimal) -> Decimal | None:
        """Smallest valid price >= p, or None."""
        best = None
        for r in self.ranges:
            if p <= r.end:
                c = r.start + ceil_to(max(p, r.start) - r.start, r.step)
                best = c if best is None or c < best else best
        return best


@dataclass(frozen=True)
class WirePrice:
    side: str            # 'yes' | 'no'  (what we are buying)
    book_side: str       # 'bid' | 'ask' (YES-perspective book side)
    yes_price: Decimal   # price sent on the wire
    paid_limit: Decimal  # worst price we can pay per contract for our side
    economic_limit: Decimal

    @property
    def wire(self) -> str:
        return fmt_price(self.yes_price)


def to_wire(side: str, economic_limit, ticks: TickTable) -> WirePrice:
    """Convert a buy of `side` capped at `economic_limit` into a YES-perspective order.

    Off-tick limits are moved only in the direction that makes the order
    *less* aggressive. Any conversion that could pay more than the limit raises.
    """
    limit = dec(economic_limit)
    if not (ZERO < limit < ONE):
        raise MoneyError(f"economic limit must be in (0,1): {limit}")
    if side == "yes":
        yp = ticks.floor(limit)
        if yp is None:
            raise MoneyError(f"no valid tick at or below YES limit {limit}")
        book_side, paid = "bid", yp
    elif side == "no":
        yp = ticks.ceil(ONE - limit)
        if yp is None:
            raise MoneyError(f"no valid tick at or above {ONE - limit} for NO limit {limit}")
        book_side, paid = "ask", ONE - yp
    else:
        raise MoneyError(f"side must be 'yes' or 'no': {side!r}")
    # Post-conditions: on tick, strictly inside (0,1), never worse than the limit.
    if not ticks.is_on_tick(yp) or not (ZERO < yp < ONE):
        raise MoneyError(f"wire price {yp} is not a valid tick")
    if paid > limit or paid <= ZERO:
        raise MoneyError(f"conversion would worsen economic limit: pay {paid} > {limit}")
    return WirePrice(side, book_side, yp, paid, limit)
