"""KXBTC15M fees on FIXTURES (Prompt 23, section 3): what the engine refuses before any authorization, and how the
expected fee, the reservation and the frozen assumption stay apart. Every rate, multiplier, date and override here is
INVENTED for the test: nothing was read from the schedule or the exchange, and no rule is marked verified by anyone.
The plan the owner follows is docs/RUNBOOK.md, "KXBTC15M fees: the read-only verification plan"."""
import pathlib
from datetime import datetime, timezone
from decimal import Decimal as D

import pytest

from kalshi_trading.exchange import MarketInfo
from kalshi_trading.fees import FeeBook, FeeSchedule, FeeScheduleMissing
from kalshi_trading.money import TickTable

ROOT = pathlib.Path(__file__).resolve().parents[1]
MKT = "KXBTC15M-27FEB011215-15"                                              # an invented market ticker of the series


def ms(*a) -> int:
    return int(datetime(*a, tzinfo=timezone.utc).timestamp() * 1000)


NOW = ms(2027, 1, 20, 15)                                                     # an invented instant, midday in New York


def market(ticker=MKT, series="KXBTC15M", fee_type="quadratic", mult="1"):
    return MarketInfo(ticker, "active", "Crypto", series, "an invented market", TickTable.linear_cent(), None, None, fee_type, mult)


def rule(series="KXBTC15M", rate="0.07", **kw):
    return dict(series=series, taker_rate=rate, source="a fixture, not the schedule", as_of="2027-01-01", **kw)


def book(*rows, membership_confirmed=True):
    return FeeBook.from_config(list(rows), {"version": "fixture", "membership": "direct", "membership_confirmed": membership_confirmed})


# ------------------------------------------------------------------------------------------ nothing is inherited
def test_a_verified_kxfed_rule_never_stands_in_for_kxbtc15m():
    b = book(rule("KXFED", verified=True))
    for env in ("prod", "mock"):
        with pytest.raises(FeeScheduleMissing, match="no fee rule"):
            b.rule_for_market(market(), env=env, now_ms=NOW, strict=True)
    assert b.rule_for_market(market("KXFED-27JUN-T6.00", series="KXFED"), env="prod", now_ms=NOW, strict=True).series == "KXFED"


def test_no_shipped_configuration_holds_a_kxbtc15m_rule_and_none_is_marked_verified():
    for p in [ROOT / "config" / "example.toml", *sorted((ROOT / "deploy").rglob("*.toml"))]:
        text = p.read_text()
        rows = [ln for ln in text.splitlines() if ln.strip().startswith(("series", "event")) and "KXBTC15M" in ln]
        assert rows == [], p
        assert not any(ln.strip().startswith("verified = true") for ln in text.splitlines()), p


# ------------------------------------------------------------------------------------------ missing evidence blocks
def test_production_needs_the_owner_s_verified_rule_the_confirmed_membership_and_the_exchange_s_own_figures():
    with pytest.raises(FeeScheduleMissing, match="not marked verified"):
        book(rule()).rule_for_market(market(), env="prod", now_ms=NOW, strict=True)
    with pytest.raises(FeeScheduleMissing, match="membership"):
        book(rule(verified=True), membership_confirmed=False).rule_for_market(market(), env="prod", now_ms=NOW, strict=True)
    for ft, mult in (("", "1"), ("quadratic", ""), ("", "")):
        with pytest.raises(FeeScheduleMissing, match="does not report the fee type and multiplier"):
            book(rule(verified=True)).rule_for_market(market(fee_type=ft, mult=mult), env="prod", now_ms=NOW, strict=True)
    with pytest.raises(FeeScheduleMissing, match="multiplier 2 but schedule"):
        book(rule(verified=True)).rule_for_market(market(mult="2"), env="prod", now_ms=NOW, strict=True)
    with pytest.raises(FeeScheduleMissing, match="not implemented"):
        book(rule(verified=True)).rule_for_market(market(fee_type="flat"), env="prod", now_ms=NOW, strict=True)
    with pytest.raises(FeeScheduleMissing, match="exchange puts"):
        book(rule(verified=True)).rule_for_market(market(series="KXBTC"), env="prod", now_ms=NOW, strict=True)
    got = book(rule(verified=True)).rule_for_market(market(), env="prod", now_ms=NOW, strict=True)
    assert (got.series, got.taker_rate, got.multiplier, got.verified) == ("KXBTC15M", D("0.07"), D("1"), True)


def test_two_equally_specific_rules_that_disagree_are_refused_and_identical_copies_are_one_rule():
    with pytest.raises(FeeScheduleMissing, match="conflicting fee rules"):
        book(rule(verified=True), rule(rate="0.035", verified=True)).rule_for_market(market(), env="prod", now_ms=NOW, strict=True)
    with pytest.raises(FeeScheduleMissing, match="conflicting fee rules"):            # one verified, one not: two statements
        book(rule(verified=True), rule()).for_ticker(MKT)
    assert book(rule(verified=True), rule(verified=True)).rule_for_market(market(), env="prod", now_ms=NOW, strict=True).taker_rate == D("0.07")


# ------------------------------------------------------------------------------------------ dates and overrides
def test_a_scheduled_change_applies_by_its_dates_and_an_instant_between_its_new_york_and_utc_days_is_refused():
    b = book(rule(verified=True, effective_to="2027-01-31"), rule(rate="0.035", multiplier="1", verified=True, effective_from="2027-02-01"))
    assert b.rule_for_market(market(), env="prod", now_ms=ms(2027, 1, 31, 15)).taker_rate == D("0.07")
    assert b.rule_for_market(market(), env="prod", now_ms=ms(2027, 2, 1, 15)).taker_rate == D("0.035")
    # 1 February 02:00 UTC is 31 January 21:00 in New York: the two days choose different rules
    with pytest.raises(FeeScheduleMissing, match="falls between 2027-01-31 \\(New York\\) and 2027-02-01 \\(UTC\\)"):
        b.rule_for_market(market(), env="prod", now_ms=ms(2027, 2, 1, 2))
    # a rule that only starts on the UTC day: nothing is in force on the New York day, so it is refused too
    with pytest.raises(FeeScheduleMissing, match="no fee rule .* on 2027-01-31 .*New York"):
        book(rule(verified=True, effective_from="2027-02-01")).rule_for_market(market(), env="prod", now_ms=ms(2027, 2, 1, 2))
    # the old behaviour, a date not applied, chose the later rule whatever the day: production now always applies one
    assert b.for_ticker(MKT).taker_rate == D("0.035")
    with pytest.raises(FeeScheduleMissing, match="falls between"):
        b.rule_for_market(market(), env="prod", now_ms=ms(2027, 2, 1, 4, 59))
    assert b.rule_for_market(market(), env="prod", now_ms=ms(2027, 2, 1, 5)).taker_rate == D("0.035")   # 00:00 in New York


def test_an_event_override_applies_to_its_own_markets_only():
    ev = "KXBTC15M-27FEB011215"
    b = book(rule(verified=True), dict(event=ev, taker_rate="0.0", source="a fixture", as_of="2027-01-01", verified=True))
    assert b.rule_for_market(market(), env="prod", now_ms=NOW, strict=True).taker_rate == D("0")
    assert b.rule_for_market(market("KXBTC15M-27FEB011230-30"), env="prod", now_ms=NOW, strict=True).taker_rate == D("0.07")


# ------------------------------------------------------------------------------------------ rounding, fragments, reservation
def test_the_expected_fee_and_the_reservation_stay_apart_and_the_reservation_bounds_every_fragmentation():
    r = book(rule(verified=True)).rule_for_market(market(), env="prod", now_ms=NOW, strict=True)
    one = D("1")
    assert r.expected(one, D("0.05")) == D("0.0034") and r.ceiling(one, D("0.05")) == D("0.03")   # the owner's KXFED figures, same rule
    for cents in (1, 5, 15, 50, 85, 99):
        limit = D(cents) / 100
        bound = r.ceiling(one, limit)
        # one contract as 100 fills of 0.01, each at the limit or at any better price, through the per-order mechanics
        for price in sorted({limit, max(D("0.01"), limit - D("0.02")), D("0.01")}):
            t = r.tracker()
            total = sum(t.fill(D("0.01"), price, r.model_fee(D("0.01"), price))["net_fee"] for _ in range(100))
            assert total <= bound, (cents, price, total, bound)
        whole = r.expected(one, limit)
        assert whole <= bound and bound - whole >= D("0.01")                                    # the reservation is never the estimate


def test_the_frozen_assumption_stays_with_the_reference_and_the_margin_reads_the_expected_fee_only():
    from kalshi_trading import engine
    src = (ROOT / "src" / "kalshi_trading" / "engine.py").read_text()
    body = src.split("expected_fee = rule.expected(count, wire.paid_limit)", 1)[1].split("drift = self._account_drift", 1)[0]
    assert "edge = sig.fair_value - wire.paid_limit - expected_fee / count" in body and "fee_ceiling" not in body.split("edge =", 1)[1]
    assert 'now_ms=self.ledger.now(), strict=self.mode == "pilot"' in src and engine.FeeScheduleMissing is FeeScheduleMissing


def test_stage_b_s_check_is_unchanged_without_the_pilot_s_strict_evidence():
    """Stage B (an unrelated market) keeps its reviewed check: a missing exchange figure is shown, not refused there."""
    b = book(rule("KXFED", verified=True))
    got = b.rule_for_market(market("KXFED-27JUN-T6.00", series="KXFED", fee_type="", mult=""), env="prod", now_ms=NOW)
    assert got.series == "KXFED"
    with pytest.raises(FeeScheduleMissing, match="does not report"):
        b.rule_for_market(market("KXFED-27JUN-T6.00", series="KXFED", fee_type="", mult=""), env="prod", now_ms=NOW, strict=True)
