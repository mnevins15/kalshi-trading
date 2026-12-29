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

import time
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta, timezone
from decimal import ROUND_CEILING, Decimal
from zoneinfo import ZoneInfo

from .money import CENT, ZERO, ceil_to, dec, floor_to

HALF = Decimal("0.5")
SIX_DP = Decimal("0.000001")
MIN_FILL = Decimal("0.01")                       # smallest contract increment
PRECISION = {"direct": Decimal("0.0001"), "non_direct": Decimal("0.01")}
SUPPORTED_FEE_TYPES = ("quadratic", "quadratic_with_maker_fees", "quadratic_with_combo_maker_fees")
FEE_TYPES = SUPPORTED_FEE_TYPES + ("flat",)  # the documented FeeType values (Get Series, the fee change records)
NEW_YORK = ZoneInfo("America/New_York")      # the schedule's dates are calendar days; which zone they are read in is not stated
_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)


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

    @property
    def rate(self) -> Decimal:
        """The published rate with its multiplier: a fill's fee, before any rounding, is rate x count x price x (1 - price)."""
        return self.taker_rate * self.multiplier

    def model_fee(self, count: Decimal, price: Decimal) -> Decimal:
        if self.fee_type not in SUPPORTED_FEE_TYPES:
            raise FeeScheduleMissing(f"fee model {self.fee_type!r} is not implemented")
        return self.rate * count * price * (1 - price)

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


def _terms(r: "FeeSchedule") -> tuple:
    """What two rules must share to be one rule: everything but where and when the owner read it."""
    return (r.taker_rate, r.multiplier, r.fee_type, r.effective_to, r.verified, r.fractional_fills, r.rounding_slack)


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
        """Most specific rule in force on `on_date` (YYYY-MM-DD): event beats series, longest prefix, latest start.
        Two equally specific rules that disagree are refused: the schedule then says two things."""
        best, ties = None, []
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
                    best, ties = (rank, r), []
                elif rank == best[0] and _terms(r) != _terms(best[1]):
                    ties.append(r)
        if best is None:
            raise FeeScheduleMissing(f"no fee rule in schedule {self.version!r} for {ticker}"
                                     + (f" on {on_date}" if on_date else ""))
        if ties:
            raise FeeScheduleMissing(f"conflicting fee rules in schedule {self.version!r} for {ticker}: {len(ties) + 1} rules for "
                                     f"{best[1].series} from {best[1].effective_from} with different terms")
        return replace(best[1], precision=self.precision)

    def in_force(self, ticker: str, now_ms: int) -> FeeSchedule:
        """The rule in force at the instant `now_ms`. The schedule's dates are calendar days and the zone they are read
        in is not stated, so the instant is read as its UTC day and as its New York day: when the two days choose
        different rules (a scheduled change between them), or one of them has none, which rule the exchange applies
        at that instant is not known here, and the rule is refused."""
        t = int(now_ms) / 1000
        days = sorted({datetime.fromtimestamp(t, timezone.utc).date().isoformat(), datetime.fromtimestamp(t, NEW_YORK).date().isoformat()})
        try:
            rules = [self.for_ticker(ticker, on_date=d) for d in days]
        except FeeScheduleMissing as e:
            if len(days) == 1:
                raise
            raise FeeScheduleMissing(f"{e} (this instant is {days[0]} in New York and {days[1]} in UTC: a scheduled change between "
                                     "them leaves the rule in force unknown)") from None
        if len(rules) == 2 and (rules[0].series, rules[0].effective_from, _terms(rules[0])) != (rules[1].series, rules[1].effective_from, _terms(rules[1])):
            raise FeeScheduleMissing(f"a scheduled fee change for {ticker} falls between {days[0]} (New York) and {days[1]} (UTC): which "
                                     "rule the exchange applies at this instant is not known here")
        return rules[-1]

    def rule_for_market(self, market, *, env: str, on_date: str | None = None, now_ms: int | None = None,
                        strict: bool = False) -> FeeSchedule:
        """Rule for a live market, cross-checked against what the exchange reports and gated for production.

        The rule is the one IN FORCE: on `on_date`, or at the instant `now_ms` (`in_force`), so that a scheduled change
        applies by its dates; in production the instant defaults to now. The rule and the membership must be the
        owner's verified ones in production. `strict` is the BTC pilot's (its previews, its arm and its engine), in
        production: the exchange's terms for the market are its event's override when Get Event shows one, else its
        series' (`exchange_terms`; half an override is refused), both figures must be shown, since nothing to check the
        rule against is missing evidence, the rule must name the fee type they show, a series rule must name the
        series the exchange puts the market in, and no fee waiver may be in force (Get Market's only fee field: how a
        waiver applies to a fill is not documented, so nothing is guessed). Stage B's check is as it was: the
        series' figures only."""
        strict = strict and env == "prod"                                        # the BTC pilot in production only
        ftype, fmult, where = exchange_terms(market) if strict else (market.fee_type, market.fee_multiplier, "series")
        said = "" if where == "series" else " (its event's override)"
        if ftype and ftype not in SUPPORTED_FEE_TYPES:
            raise FeeScheduleMissing(f"exchange reports fee model {ftype!r}{said}, which is not implemented")
        if strict and (not ftype or fmult in ("", None)):
            raise FeeScheduleMissing(f"the exchange does not report the fee type and multiplier of {market.ticker}'s series: "
                                     "nothing to check the rule against")
        if env == "prod" and on_date is None and now_ms is None:
            now_ms = int(time.time() * 1000)
        if strict and getattr(market, "fee_waiver_expiration", None) is not None:
            until = iso_ms(market.fee_waiver_expiration)
            if until is None or now_ms is None or until > now_ms:
                raise FeeScheduleMissing(f"the exchange shows a fee waiver for {market.ticker} until {market.fee_waiver_expiration!r}: how a "
                                         "waiver applies to a fill is not documented, so the pilot does not trade while one may be in force")
        rule = self.for_ticker(market.ticker, on_date=on_date) if on_date is not None or now_ms is None else self.in_force(market.ticker, now_ms)
        if strict and rule.scope == "series" and market.series and rule.series != market.series:
            raise FeeScheduleMissing(f"the fee rule names series {rule.series}, but the exchange puts {market.ticker} in series {market.series}")
        if strict and rule.fee_type != ftype:
            raise FeeScheduleMissing(f"the fee rule for {rule.series} names fee type {rule.fee_type!r}, but the exchange shows {ftype!r}{said} "
                                     f"for {market.ticker}")
        if fmult not in ("", None):
            try:
                reported = dec(str(fmult))
            except Exception as e:  # noqa: BLE001
                raise FeeScheduleMissing(f"unreadable exchange fee multiplier {fmult!r}{said}") from e
            if reported != rule.multiplier:
                raise FeeScheduleMissing(f"exchange reports fee multiplier {reported}{said} but schedule {self.version!r} "
                                         f"has {rule.multiplier} for {rule.series}")
        if env == "prod":
            if not rule.verified:
                raise FeeScheduleMissing(f"fee rule for {rule.series} is not marked verified by the owner")
            if not self.membership_confirmed:
                raise FeeScheduleMissing("account membership type (direct / non-direct) is not confirmed")
            if self.membership != "direct":
                raise FeeScheduleMissing("no order is placed for a non-direct member: its fees are rounded to whole cents, and this program "
                                         "could not tell that from a fee that is not on record yet (`finality.fee_missing`)")
        return rule


# ------------------------------------------------------------------------------------------------ the exchange's terms
def iso_ms(v) -> int | None:
    """A documented date-time (`type: string, format: date-time`) as epoch milliseconds, exactly; None when it is not
    one, a date-time without its zone included."""
    if not isinstance(v, str) or not v.strip():
        return None
    try:
        t = datetime.fromisoformat(v.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if t.tzinfo is None:
        return None
    return (t - _EPOCH) // timedelta(milliseconds=1)


def exchange_terms(market) -> tuple[str, str, str]:
    """The fee type and multiplier the exchange shows for `market`'s fills, and where they come from: its event's
    override when Get Event shows one ("When present, takes precedence over the series-level fee for this event's
    markets"), else its series' (Get Series). Get Market carries neither, and none is read from it. Half an override,
    one of the documented pair without the other, is refused: which terms apply is then not known. An override that
    is omitted, or null on both fields, is none (the documented "cleared" state)."""
    t, m = market.fee_type_override, market.fee_multiplier_override
    if t in (None, "") and m is None:
        return market.fee_type, market.fee_multiplier, "series"
    if t in (None, "") or m in (None, ""):
        raise FeeScheduleMissing(f"the exchange shows half of an event fee override for {market.ticker} (type {t!r}, multiplier {m!r}): "
                                 "the two are documented as a pair, so the terms in force are not known")
    return str(t), str(m), "event override"


def _number(v) -> Decimal | None:
    """A documented `number (double)` as parsed (`parse_float=Decimal`): an int or a Decimal, never a bool or text."""
    if isinstance(v, bool) or not isinstance(v, (int, Decimal)):
        return None
    d = Decimal(v)
    return d if d.is_finite() else None


def scheduled_changes(changes: dict, *, series: str, event: str, now_ms: int, close_ms: int | None) -> tuple[list[str], list[dict]]:
    """What the scheduled fee changes the exchange lists (`KalshiClient.fee_changes`: Get Series Fee Changes and Get
    Event Fee Changes) mean for one market of `series` and `event` that closes at `close_ms`, judged at `now_ms`, the
    BTC pilot's preview or its arm. Returns (reasons to refuse, the changes shown after the close).

      refused  a change that takes effect at or before the close, inclusive (the market's terms would change while it
               can be traded, and the pilot never trades across a change), a change whose time has come although it is
               listed as not yet in effect (which terms apply now is then not known), a row that cannot be read or that
               names another series or event, an event change with half of its pair, two rows that disagree (one id
               listed twice with different terms, or two changes of one scope at one time), and a market whose close is
               not known
      shown    every other change: after the close, so with no bearing on this market

    A change of the event to null on both fields clears its override (documented) and is a change like any other."""
    refused: list[str] = []
    if close_ms is None:
        return ["the market's close is not known, so no scheduled fee change can be placed before or after it"], []
    rows: dict[tuple, dict] = {}
    for scope, key in (("series", "series"), ("event", "event")):
        raw = (changes or {}).get(key)
        if not isinstance(raw, list):
            refused.append(f"the {scope} fee changes were not read")
            continue
        for r in raw:
            if not isinstance(r, dict) or not isinstance(r.get("id"), str) or not r["id"]:
                refused.append(f"a {scope} fee change cannot be read (no id)")
                continue
            ts = iso_ms(r.get("scheduled_ts"))
            if ts is None:
                refused.append(f"the {scope} fee change {r['id']} has no readable scheduled_ts")
                continue
            if r.get("series_ticker") != series or (scope == "event" and r.get("event_ticker") != event):
                refused.append(f"the {scope} fee change {r['id']} names another {'series' if r.get('series_ticker') != series else 'event'}")
                continue
            if scope == "series":
                ftype, mult = r.get("fee_type"), _number(r.get("fee_multiplier"))
                if ftype not in FEE_TYPES or mult is None:
                    refused.append(f"the series fee change {r['id']} has no documented fee type and multiplier")
                    continue
            else:
                ftype, raw_mult = r.get("fee_type_override"), r.get("fee_multiplier_override")
                mult = None if raw_mult is None else _number(raw_mult)
                if (ftype is None) != (raw_mult is None) or (ftype is not None and (ftype not in FEE_TYPES or mult is None)):
                    refused.append(f"the event fee change {r['id']} has half of its pair, or values not documented")
                    continue
            got = dict(scope=scope, id=r["id"], scheduled_ms=ts, fee_type=ftype, fee_multiplier=None if mult is None else str(mult),
                       clears_override=scope == "event" and ftype is None)
            terms = (ts, ftype, mult)
            seen = rows.get((scope, r["id"]))
            if seen is not None and seen["_terms"] != terms:
                refused.append(f"the {scope} fee change {r['id']} is listed twice with different terms")
            rows[(scope, r["id"])] = dict(got, _terms=terms)
    by_time: dict[tuple, set] = {}
    for (scope, _id), g in rows.items():
        by_time.setdefault((scope, g["scheduled_ms"]), set()).add(g["_terms"][1:])
    refused += [f"two {scope} fee changes are listed for the same time with different terms" for (scope, _t), t in sorted(by_time.items()) if len(t) > 1]
    later = []
    for g in sorted(rows.values(), key=lambda g: (g["scheduled_ms"], g["scope"], g["id"])):
        g = {k: v for k, v in g.items() if k != "_terms"}
        if g["scheduled_ms"] <= now_ms:
            refused.append(f"the {g['scope']} fee change {g['id']} is listed as not yet in effect, but its time has come: which terms apply now is not known")
        elif g["scheduled_ms"] <= close_ms:
            refused.append(f"a {g['scope']} fee change ({g['id']}) is scheduled before this market closes: its terms would change while it can be traded")
        else:
            later.append(g)
    return refused, later

