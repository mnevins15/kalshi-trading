"""Exchange fee model for execution: expected fees and, separately, risk reservations.

Three different numbers, never mixed:

  expected fee   what the exchange should actually charge for a fill, following
                 the documented mechanics (model fee -> ceil to $0.000001 ->
                 rounding fee to the account's balance precision -> per-order
                 accumulator and rebates). Used for economic edge checks.
  reservation    a conservative upper bound on fees for an order of a given
                 size and limit, however it fragments into fills. Used only to
                 reserve budget. Never used to judge profitability.
  actual fee     `fee_cost` on exchange fill records, reconciled afterwards.

The frozen research fee methodology is a fourth thing: it belongs to the
reference replay and lives with the strategy adapter, not here.

Fee rules are versioned and explicit. A market with no applicable rule, a
rule that disagrees with what the exchange reports, or (in production) a rule
the owner has not marked verified, cannot be traded. Nothing is assumed
about any series, KXBTC15M included.
"""
from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import date
from decimal import ROUND_CEILING, Decimal

from .money import CENT, ZERO, ceil_to, dec, floor_to

HALF = Decimal("0.5")
SIX_DP = Decimal("0.000001")
MIN_FILL = Decimal("0.01")                       # smallest contract increment
PRECISION = {"direct": Decimal("0.0001"), "non_direct": Decimal("0.01")}
SUPPORTED_FEE_TYPES = ("quadratic", "quadratic_with_maker_fees", "quadratic_with_combo_maker_fees")


class FeeScheduleMissing(Exception):
    pass


class OrderFeeTracker:
    """Documented per-order fee mechanics for a buyer, fill by fill."""

    def __init__(self, precision: Decimal):
        self.precision = precision
        self.accumulator = ZERO

    def fill(self, count: Decimal, price: Decimal, model_fee: Decimal) -> dict:
        revenue = -(count * price)                                   # negative for buyers
        trade_fee = ceil_to(model_fee, SIX_DP)
        aligned_change = floor_to(revenue - trade_fee, self.precision)
        rounding_fee = (revenue - trade_fee) - aligned_change
        self.accumulator += rounding_fee
        # Rebate whole precision units of accumulated rounding, never making this fill's net fee negative.
        rebate = floor_to(min(self.accumulator, trade_fee + rounding_fee), self.precision)
        self.accumulator -= rebate
        return dict(trade_fee=trade_fee, rounding_fee=rounding_fee, rebate=rebate,
                    net_fee=trade_fee + rounding_fee - rebate, balance_change=aligned_change + rebate)


@dataclass(frozen=True)
class FeeSchedule:
    """One fee rule. (Named FeeSchedule for config/back-compat; a FeeBook is the versioned set.)"""
    series: str                      # series ticker prefix, or an event ticker when scope == 'event'
    taker_rate: Decimal              # published base rate
    source: str
    as_of: str                       # date the owner read the source
    rounding_slack: Decimal = CENT   # extra reservation-only allowance
    multiplier: Decimal = Decimal("1")
    scope: str = "series"            # 'series' | 'event' (event rules override series rules)
    fee_type: str = "quadratic"
    effective_from: str = "0000-00-00"
    effective_to: str = "9999-99-99"
    verified: bool = False           # owner confirmed against the official schedule for this exact series/event
    fractional_fills: bool = True    # assume fills can fragment to 0.01 contracts unless verified whole-contract only
    precision: Decimal = PRECISION["direct"]

    def model_fee(self, count: Decimal, price: Decimal) -> Decimal:
        if self.fee_type not in SUPPORTED_FEE_TYPES:
            raise FeeScheduleMissing(f"fee model {self.fee_type!r} is not implemented")
        return self.taker_rate * self.multiplier * count * price * (1 - price)

    def tracker(self) -> OrderFeeTracker:
        return OrderFeeTracker(self.precision)

    def expected(self, count: Decimal, price: Decimal) -> Decimal:
        """Expected actual taker fee if the whole quantity fills at once at `price`."""
        return self.tracker().fill(count, price, self.model_fee(count, price))["net_fee"]

    def worst_case(self, count: Decimal, paid_limit: Decimal) -> Decimal:
        """Analytic bound on total fees over every way the order can fill at or better than the limit.

        P(1-P) peaks at 0.5 and fills can be better than the limit -> evaluate at min(limit, 0.5).
        Per fill, the trade fee is rounded up by < $0.000001 and the rounding fee is < one precision unit.
        Rebates are capped by each fill's own fee, so on many tiny fills rounding may never be rebated:
        the bound therefore assumes every possible fill keeps a full precision unit of rounding.
        The number of fills is at most count/0.01 on fractional markets, or count on whole-contract ones.
        """
        if count <= ZERO or not (ZERO < paid_limit < 1):
            raise ValueError("bad fee inputs")
        p = min(paid_limit, HALF)
        unit = MIN_FILL if self.fractional_fills else Decimal("1")
        max_fills = (count / unit).to_integral_value(rounding=ROUND_CEILING)
        return self.model_fee(count, p) + (SIX_DP + self.precision) * max_fills

    def ceiling(self, count: Decimal, paid_limit: Decimal) -> Decimal:
        """Fee RESERVATION: worst case rounded up to a cent, plus slack. Not an estimate of cost."""
        return ceil_to(self.worst_case(count, paid_limit), CENT) + self.rounding_slack


def _flag(value, name: str) -> bool:
    """A yes-or-no setting of the fee schedule: the boolean itself. A quoted "false" or a 1 is an error, not a yes."""
    if not isinstance(value, bool):
        raise ValueError(f"fee schedule: {name} must be true or false, written without quotes; it is {value!r}")
    return value


class FeeBook:
    """A versioned fee schedule: rules + the account's membership type."""

    def __init__(self, schedules: list[FeeSchedule], *, version: str = "unversioned", membership: str = "direct",
                 membership_confirmed: bool = False):
        if membership not in PRECISION:
            raise ValueError(f"membership must be one of {sorted(PRECISION)}")
        self.version, self.membership, self.membership_confirmed = version, membership, membership_confirmed
        self.precision = PRECISION[membership]
        self._rules = list(schedules)

    @staticmethod
    def from_config(rows, meta: dict | None = None) -> "FeeBook":
        meta = meta or {}
        out = []
        for r in rows or []:
            rate, mult = dec(r["taker_rate"]), dec(r.get("multiplier", "1"))
            scope = "event" if r.get("event") else "series"
            key = r.get("event") or r.get("series")
            if not key or not (ZERO <= rate < 1) or mult < ZERO or not r.get("source") or not r.get("as_of"):
                raise ValueError(f"invalid fee rule: {r!r}")
            try:                                 # the day the owner read the source: a template's placeholder is not one
                date.fromisoformat(str(r["as_of"]))
            except ValueError:
                raise ValueError(f"invalid fee rule: as_of must be the date the source was read, YYYY-MM-DD: {r!r}") from None
            out.append(FeeSchedule(key, rate, r["source"], str(r["as_of"]), dec(r.get("rounding_slack", "0.01")), mult,
                                   scope, r.get("fee_type", "quadratic"), str(r.get("effective_from", "0000-00-00")),
                                   str(r.get("effective_to", "9999-99-99")), _flag(r.get("verified", False), "verified"),
                                   _flag(r.get("fractional_fills", True), "fractional_fills")))
        return FeeBook(out, version=str(meta.get("version", "unversioned")), membership=meta.get("membership", "direct"),
                       membership_confirmed=_flag(meta.get("membership_confirmed", False), "membership_confirmed"))

    def for_ticker(self, ticker: str, event_ticker: str | None = None, on_date: str | None = None) -> FeeSchedule:
        """Most specific rule in force on `on_date` (YYYY-MM-DD): event beats series, longest prefix, latest start."""
        best = None
        for r in self._rules:
            if on_date is not None and not (r.effective_from <= on_date <= r.effective_to):
                continue
            if r.scope == "event":
                hit = event_ticker == r.series or ticker.startswith(r.series + "-")
            else:
                hit = ticker == r.series or ticker.startswith(r.series + "-")
            if hit:
                rank = (r.scope == "event", len(r.series), r.effective_from)
                if best is None or rank > best[0]:
                    best = (rank, r)
        if best is None:
            raise FeeScheduleMissing(f"no fee rule in schedule {self.version!r} for {ticker}"
                                     + (f" on {on_date}" if on_date else ""))
        return replace(best[1], precision=self.precision)

    def rule_for_market(self, market, *, env: str, on_date: str | None = None) -> FeeSchedule:
        """Rule for a live market, cross-checked against what the exchange reports and gated for production."""
        if market.fee_type and market.fee_type not in SUPPORTED_FEE_TYPES:
            raise FeeScheduleMissing(f"exchange reports fee model {market.fee_type!r}, which is not implemented")
        rule = self.for_ticker(market.ticker, on_date=on_date)
        if market.fee_multiplier not in ("", None):
            try:
                reported = dec(str(market.fee_multiplier))
            except Exception as e:  # noqa: BLE001
                raise FeeScheduleMissing(f"unreadable exchange fee multiplier {market.fee_multiplier!r}") from e
            if reported != rule.multiplier:
                raise FeeScheduleMissing(f"exchange reports fee multiplier {reported} but schedule {self.version!r} "
                                         f"has {rule.multiplier} for {rule.series}")
        if env == "prod":
            if not rule.verified:
                raise FeeScheduleMissing(f"fee rule for {rule.series} is not marked verified by the owner")
            if not self.membership_confirmed:
                raise FeeScheduleMissing("account membership type (direct / non-direct) is not confirmed")
        return rule
