from decimal import Decimal as D

import pytest

from kalshi_trading.fees import FeeBook, FeeSchedule, FeeScheduleMissing
from kalshi_trading.money import MoneyError, TickTable, dec, fmt_count, fmt_price, to_wire

CENT = TickTable.linear_cent()


def test_yes_buy_at_15c_is_bid_at_0_1500():
    w = to_wire("yes", D("0.15"), CENT)
    assert (w.book_side, w.wire, w.paid_limit) == ("bid", "0.1500", D("0.15"))


def test_no_buy_at_15c_is_ask_at_0_8500():
    w = to_wire("no", D("0.15"), CENT)
    assert (w.book_side, w.wire, w.paid_limit) == ("ask", "0.8500", D("0.15"))


@pytest.mark.parametrize("limit", ["0.01", "0.02", "0.50", "0.98", "0.99"])
def test_tick_boundaries_and_complement(limit):
    y, n = to_wire("yes", D(limit), CENT), to_wire("no", D(limit), CENT)
    assert y.yes_price == D(limit) and n.yes_price == 1 - D(limit)
    assert y.yes_price + n.yes_price == 1


@pytest.mark.parametrize("side,limit,wire,paid", [
    ("yes", "0.155", "0.1500", "0.15"),      # off-tick YES limit rounds DOWN
    ("no", "0.155", "0.8500", "0.15"),       # off-tick NO limit: ask rounds UP, NO cost rounds down
    ("yes", "0.9999", "0.9900", "0.99"),
    ("no", "0.0199", "0.9900", "0.01"),
])
def test_off_tick_never_worsens_limit(side, limit, wire, paid):
    w = to_wire(side, D(limit), CENT)
    assert w.wire == wire and w.paid_limit == D(paid) and w.paid_limit <= D(limit)


@pytest.mark.parametrize("side,limit", [("yes", "0.009"), ("no", "0.009"), ("yes", "0"), ("yes", "1"), ("no", "1.2"),
                                        ("maybe", "0.5")])
def test_unrepresentable_limits_rejected(side, limit):
    with pytest.raises(MoneyError):
        to_wire(side, D(limit), CENT)


def test_market_specific_tapered_ticks():
    t = TickTable.from_rows([dict(start="0.001", end="0.099", step="0.001"), dict(start="0.10", end="0.90", step="0.01"),
                             dict(start="0.901", end="0.999", step="0.001")])
    assert to_wire("yes", D("0.0557"), t).wire == "0.0550"
    assert to_wire("yes", D("0.557"), t).wire == "0.5500"
    w = to_wire("no", D("0.0557"), t)           # 1-0.0557=0.9443 -> ceil to 0.945
    assert w.wire == "0.9450" and w.paid_limit == D("0.055")
    w = to_wire("no", D("0.557"), t)            # 0.443 -> ceil 0.45 -> pay 0.55
    assert w.wire == "0.4500" and w.paid_limit == D("0.55")
    assert not t.is_on_tick(D("0.105"))
    for side in ("yes", "no"):
        for i in range(1, 1000):
            lim = D(i) / 1000
            w = to_wire(side, lim, t)
            assert w.paid_limit <= lim and t.is_on_tick(w.yes_price)


def test_bad_tick_rows_rejected():
    with pytest.raises(MoneyError):
        TickTable.from_rows([dict(start="0.01", end="0.995", step="0.01")])
    with pytest.raises(MoneyError):
        TickTable.from_rows([])


def test_floats_rejected_everywhere():
    for bad in (0.15, True, float("nan"), "NaN", "abc", None):
        with pytest.raises(MoneyError):
            dec(bad)
    with pytest.raises(MoneyError):
        fmt_price(D("0.15001"))
    with pytest.raises(MoneyError):
        fmt_count(D("0.001"))
    assert fmt_count(D("0.5")) == "0.50"


def test_fee_ceiling_bounds_actual_fee_formula():
    s = FeeSchedule("SYNTH", D("0.07"), "t", "n/a")
    from kalshi_trading.money import CENT as C, ceil_to
    for count in (D("1"), D("0.5"), D("3"), D("7")):
        for cents in range(1, 100):
            limit = D(cents) / 100
            bound = s.ceiling(count, limit)
            # worst case: every fill at any price at or better than the limit, each rounded up separately
            for pc in range(1, cents + 1):
                p = D(pc) / 100
                assert ceil_to(D("0.07") * count * p * (1 - p), C) <= bound


def test_missing_fee_schedule_raises():
    book = FeeBook([FeeSchedule("KXFOO", D("0.07"), "t", "n/a")])
    assert book.for_ticker("KXFOO-26JAN01-X").series == "KXFOO"
    for t in ("KXFOOBAR-1", "OTHER-1"):
        with pytest.raises(FeeScheduleMissing):
            book.for_ticker(t)
    with pytest.raises(ValueError):
        FeeBook.from_config([dict(series="X", taker_rate="0.07")])     # no source / as_of
