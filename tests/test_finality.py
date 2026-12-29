"""The one rule for when an order's outcome is final (`kalshi_trading/finality.py`), by itself: no exchange, no ledger.
How each process applies it, through its own reads and its own ledger, is in test_fill_reconciliation.py (the engine),
test_stage_b_recovery.py and test_pilot_recovery.py (the owner's two recoveries), their two random files, and
test_sender_e2e.py (separate processes)."""
import random
from decimal import Decimal as D
from types import SimpleNamespace

import pytest

from kalshi_trading import finality as F
from kalshi_trading import ledger as L
from kalshi_trading.fees import PRECISION, FeeSchedule, OrderFeeTracker

ONE, ZERO, RATE = D("1"), D("0"), D("0.07")
ANSWER, STATEMENT = L.ANSWER, L.STATEMENT
NOTHING, FILLS, FILLS_AND_FEES = frozenset(), frozenset({F.FILLS}), frozenset({F.FILLS, F.FEES})      # what a settlement proves
NO_FEE = "a fill of it shows no fee, and nothing shows that it owes none: the fee may not be on record yet"


def fill(count, fee="0.01", price="0.50"):
    return SimpleNamespace(count=D(count), price=D(price), fee=D(fee))


def why(filled, *, count=ONE, fee="0.01", **kw):
    return F.open_because(count, [fill(filled, fee)] if D(filled) else [], **dict(dict(told=None, fee_rate=RATE), **kw))


# ------------------------------------------------------------------------------------------------ an order that is listed
def test_a_whole_fill_is_final_with_or_without_its_own_answer():
    assert why("1") == why("1", told=ONE) == why("1", told=ONE, said=STATEMENT) == ""
    assert why("2.50", count=D("2.50")) == ""                                  # a fractional order, whole


@pytest.mark.parametrize("filled", ["0", "0.40", "0.99"])
def test_less_than_a_whole_fill_needs_the_same_count_from_its_own_answer_or_a_settlement_without_room(filled):
    assert f"show {filled} of 1 filled" in why(filled) and "this proves nothing yet" in why(filled)
    assert why(filled, told=D(filled)) == why(filled, told=D(filled), said=STATEMENT) == why(filled, settled=FILLS) == ""


@pytest.mark.parametrize("told", ["0.40", "1"])
def test_records_that_show_less_than_the_answer_are_behind_even_beside_a_settlement(told):
    for settled in (NOTHING, FILLS_AND_FEES):
        assert "they are behind it" in why("0", told=D(told), settled=settled)
    assert "they are behind it" in why("0.39", told=D(told))


@pytest.mark.parametrize("said", [ANSWER, STATEMENT])
def test_records_that_show_more_than_the_answer_contradict_it_a_whole_fill_too(said):
    for filled, told in (("0.41", "0.40"), ("1", "0"), ("1", "0.99")):
        with pytest.raises(F.Contradiction, match=f"reported {told} filled, and the exchange's records show {filled}"):
            why(filled, told=D(told), said=said)
        with pytest.raises(F.Contradiction):
            why(filled, told=D(told), said=said, settled=FILLS_AND_FEES)


def test_an_order_that_shows_no_fee_waits_for_it_where_the_rule_expects_one():
    """Whatever the market's settlement shows: its fee can be behind as well. (Until this version a settlement that showed no
    more of a fee than the fills closed the order without it.)"""
    for rate in (RATE, None):                                                  # None: no rule known, and every fill must show one
        for settled in (NOTHING, FILLS, FILLS_AND_FEES):
            assert why("1", fee=ZERO, settled=settled, fee_rate=rate) == why("0.4", fee=ZERO, told=D("0.4"), settled=settled, fee_rate=rate) == NO_FEE
        assert why("1", fee_rate=rate) == ""
    assert why("1", fee=ZERO, fee_rate=ZERO) == why("0.4", fee=ZERO, fee_rate=ZERO, settled=FILLS) == ""       # a market whose rule expects none
    assert why("0", fee=ZERO, told=ZERO) == ""                                 # nothing filled: nothing to pay


@pytest.mark.parametrize("price,waits", [("0.15", True), ("0.12", False)])
def test_a_small_fill_may_show_no_fee_only_where_the_fee_of_the_others_covers_it(price, waits):
    """One contract, filled as 0.99 and 0.01, whose second fill shows no fee. By the documented rounding it costs $0.0001 at
    0.15, so that its fee is still missing. At 0.12 the first fill has paid for it: that is all there is to come. The limit
    says nothing about it, and nor does its share of the order. (Until this version its share of the fee at the limit decided:
    the first closed, and the second waited wherever it was filled below a limit of 0.17.)"""
    tracker, price = OrderFeeTracker(F.FEE_UNIT), D(price)
    first, second = (tracker.fill(D(n), price, RATE * D(n) * price * (1 - price))["net_fee"] for n in ("0.99", "0.01"))
    assert (second > ZERO) is waits
    shown = [fill("0.99", first, price), fill("0.01", ZERO, price)]
    for settled in (NOTHING, FILLS_AND_FEES):
        for told, fills in ((None, shown), (ONE, shown), (ONE, shown[::-1])):
            assert F.open_because(ONE, fills, told=told, fee_rate=RATE, settled=settled) == (NO_FEE if waits else "")


def test_what_several_others_were_rounded_up_may_leave_a_fill_of_more_than_one_unit_without_a_fee():
    """The third of these four fills costs $0.000116 by the rule, and by the documented rounding it shows no fee. It is less
    than a unit for each fill of the order, and the others' fees cover it: the order is complete."""
    tracker, fills = OrderFeeTracker(F.FEE_UNIT), []
    for n, price in (("0.10", "0.0668"), ("0.03", "0.9912"), ("0.01", "0.2100"), ("0.86", "0.6628")):
        due = RATE * D(n) * D(price) * (1 - D(price))
        fills.append(fill(n, tracker.fill(D(n), D(price), due)["net_fee"], price))
    assert [bool(f.fee) for f in fills] == [True, True, False, True] and RATE * D("0.01") * D("0.21") * D("0.79") > F.FEE_UNIT
    assert F.open_because(ONE, fills, told=ONE, fee_rate=RATE) == ""


@pytest.mark.parametrize("fills", [
    [("0.10", "0.50", "0")] * 10,                                              # one contract with a limit of 0.99, and no fee on record yet
    [("1", "0.95", "0")] * 4,
    [("0.04", "0.50", "0")] * 25,
    [("0.96", "0.50", "0.0168"), ("0.04", "0.50", "0")]])                      # the last one's $0.0007 is late, however small its share is
def test_fees_that_are_late_are_seen_however_small_the_fills_and_whatever_the_limit_was(fills):
    """What an independent review found: judged by its share of the fee at the limit, each of these was too small to be waited
    for, and the order closed without what it had cost."""
    fills = [fill(n, fee, price) for n, price, fee in fills]
    assert F.open_because(sum(f.count for f in fills), fills, told=None, fee_rate=RATE) == NO_FEE


def test_a_fee_that_is_missing_is_seen_even_where_the_others_were_rounded_up_to_cover_it():
    """0.40 at 0.10 and 0.60 at 0.11: the first fill's fee, if it were rounded up to a whole cent, would cover both. The second
    is no small fill, and a direct member's rebate never leaves such a one without a fee. A rebate of whole cents could: so
    the settlement may still say that this was all."""
    fills = [fill("0.40", "0.01", "0.10"), fill("0.60", ZERO, "0.11")]
    assert sum(f.fee for f in fills) > sum(RATE * f.count * f.price * (1 - f.price) for f in fills)
    assert F.open_because(ONE, fills, told=ONE, fee_rate=RATE) == F.open_because(ONE, fills, told=ONE, fee_rate=RATE, settled=FILLS) == NO_FEE
    assert F.open_because(ONE, fills, told=ONE, fee_rate=RATE, settled=FILLS_AND_FEES) == ""
    assert F.open_because(ONE, [fills[0], fill("0.60", "0.0042", "0.11")], told=ONE, fee_rate=RATE) == ""


def test_the_documented_rounding_and_its_rebates_never_leave_an_order_waiting_and_a_missing_fee_does():
    """The documented mechanics (`fees.OrderFeeTracker`) for a direct member, on made-up orders in up to thirty fills, at
    whole-cent and sub-cent prices: whole records never wait, whichever fee they show, before the rounding or after it.
    One missing fee makes them wait, unless what is left still makes what the rule makes of all the fills. Then no more is
    missing than the rounding had added: $0.0001 in all at whole-cent prices, less than that for each fill at the others."""
    rnd, free, caught, covered = random.Random(29), 0, 0, 0
    for _ in range(4000):
        rate, tracker, rows, cents = RATE * rnd.choice((1, 1, 1, D("0.5"), 2)), OrderFeeTracker(PRECISION["direct"]), [], rnd.random() < 0.5
        for _ in range(rnd.choice((1, 2, 3, 6, 30))):
            count = D(rnd.choice((rnd.randint(1, 4), rnd.randint(1, 100)))) / 100
            price = D(rnd.randint(1, 99) * 10 if cents else rnd.randint(1, 999)) / 1000
            rows.append((count, price, tracker.fill(count, price, rate * count * price * (1 - price))))
        count, due = sum(n for n, _, _ in rows), sum(rate * n * p * (1 - p) for n, p, _ in rows)
        for which in ("net_fee", "trade_fee"):
            fills = [fill(n, f[which], p) for n, p, f in rows]
            free += any(not f.fee for f in fills)
            assert F.open_because(count, fills, told=count, fee_rate=rate) == ""
            gone, fee = (lambda f: (f, f.fee))(rnd.choice([f for f in fills if f.fee]))
            gone.fee = ZERO
            if F.open_because(count, fills, told=count, fee_rate=rate) == NO_FEE:
                caught += 1
            else:
                covered += 1
                assert sum(f.fee for f in fills) >= due and fee <= (F.FEE_UNIT if cents else F.FEE_UNIT * len(fills))
    assert free > 400 and caught > 7000 and covered < caught / 50, (free, caught, covered)


def old_row(count, limit, rate):
    """A reservation as a build that did not store the rate left it: the fee of the whole order at its limit, rounded up."""
    rule = FeeSchedule("KX", rate, "made up", "2026-01-01")
    return dict(intent_id="i", count=str(count), max_cost=str(count * limit), expected_fee=str(rule.expected(count, limit)))


def test_the_rate_comes_from_the_reservation_and_of_an_older_one_it_is_never_too_high(tmp_path):
    """Too high, it would keep a complete order waiting for good, for a fee that it does not owe. (Until this version it was
    the highest that the stored fee can come from, and did: 0.99 at 0.12 and 0.01 at 0.13 at 75 of the 87 limits.)"""
    led, rnd, free = L.Ledger(str(tmp_path / "l.db"), writer=True), random.Random(30), 0
    for _ in range(1500):
        count, limit, rate = D(rnd.randint(1, 5)), D(rnd.randint(1, 99)) / 100, rnd.choice((RATE, D("0.035"), D("0.0175")))
        row, tracker, fills, left = old_row(count, limit, rate), OrderFeeTracker(F.FEE_UNIT), [], count
        assert rate - D("0.0001011") / (count * limit * (1 - limit)) < led.fee_rate(row) <= rate
        while left:                                                            # at its limit, and below it
            n, price = min(left, D(rnd.choice((1, 2, 40, 99))) / 100), D(rnd.randint(1, int(limit * 100))) / 100
            fills.append(fill(n, tracker.fill(n, price, rate * n * price * (1 - price))["net_fee"], price))
            left -= n
        free += any(not f.fee for f in fills)
        assert F.open_because(count, fills, told=count, fee_rate=led.fee_rate(row)) == ""
        for f in fills:
            f.fee = ZERO                                                       # and with none on record yet it waits for them
        assert F.open_because(count, fills, told=count, fee_rate=led.fee_rate(row)) == NO_FEE
    book = [fill("0.99", "0.0074", "0.12"), fill("0.01", ZERO, "0.13")]
    assert free > 100 and not any(F.open_because(ONE, book, told=ONE, fee_rate=led.fee_rate(old_row(ONE, D(c) / 100, RATE))) for c in range(13, 100))
    assert led.fee_rate(old_row(ONE, D("0.15"), ZERO)) == ZERO and led.fee_rate(dict(row, expected_fee=None)) is None
    led.set_meta(L.FEE_RATE + "i", RATE)
    assert led.fee_rate(row) == RATE
    led.close()


@pytest.mark.parametrize("total,fees,one_fee", [
    ("0.0090", ["0.0090"], True), (None, ["0.0090"], True), ("0", [], True),
    ("0.008925", ["0.0090"], True), ("0.0090", ["0.008925"], True),            # one contract at 0.15: before its rounding, and after it
    ("0.0089", ["0.0090"], False), ("0.0091", ["0.0090"], False),              # a whole unit apart: no rounding of one fill
    ("0.0089", ["0.0045", "0.0045"], True), ("0.0088", ["0.0045", "0.0045"], False),       # two fills: less than two units
    ("0.0100", ["0.0090"], False), ("0", ["0.0090"], False), ("0.0090", [], False),
    ("0.007393", ["0.0074", "0"], True), ("0.0076", ["0.0074", "0"], False)])  # a fill that a rebate left without a fee, as well
def test_an_orders_fee_and_its_fills_fees_are_one_fee_only_where_rounding_explains_the_difference(total, fees, one_fee):
    apart = F.fees_apart(None if total is None else D(total), [D(f) for f in fees])
    assert (apart == "") is one_fee and (one_fee or apart == f"reports fees of {total}, its fills {sum(map(D, fees), ZERO)}")


def test_the_documented_rounding_never_reads_as_two_fees():
    """The documented mechanics on made-up orders in up to six fills, at a direct member's unit: whichever of the two records
    shows the fees before rounding and rebates, and whichever after, they are one fee."""
    rnd = random.Random(28)
    for _ in range(3000):
        tracker, before, after = OrderFeeTracker(F.FEE_UNIT), [], []
        for _ in range(rnd.randint(1, 6)):
            count, price = D(rnd.randint(1, 100)) / 100, D(rnd.randint(1, 99)) / 100
            f = tracker.fill(count, price, RATE * count * price * (1 - price))
            before.append(f["trade_fee"])
            after.append(f["net_fee"])
        shapes = [(sum(before), after), (sum(after), before), (sum(before), before), (sum(after), after)]
        assert [F.fees_apart(total, fees) for total, fees in shapes] == [""] * 4


# ------------------------------------------------------------------------------------------- the market's settlement as proof
def says(yes="0", no="0", result="yes", payout="0", fee="0"):
    return dict(yes=D(yes), no=D(no), result=result, payout=D(payout), fee=D(fee))


YES, PAID = [("yes", D("0.40"))], D("0.01")


def test_a_settlement_proves_only_exactly_the_listed_fills():
    good = says(yes="0.40", payout="0.40", fee="0.01")
    assert F.settlement_proves(good, YES, PAID, ["yes"]) == FILLS_AND_FEES
    assert F.settlement_proves(dict(good, fee=D("0")), YES, PAID, ["yes"]) == FILLS_AND_FEES           # less than the fills' fees: a rebate later, or behind
    lost = says(yes="0.40", result="no", payout="0", fee="0.01")
    assert F.settlement_proves(lost, YES, PAID, ["yes"]) == FILLS_AND_FEES                             # it lost, and its count still proves it
    for wrong in (dict(yes=D("1")), dict(yes=D("0.41")), dict(no=D("0.10")), dict(payout=D("1")), dict(payout=D("0")), dict(fee=D("0.02")),
                  dict(result="void"), dict(result=None)):
        assert F.settlement_proves(dict(good, **wrong), YES, PAID, ["yes"]) == NOTHING, wrong


@pytest.mark.parametrize("fee,fees,fills,proves", [
    ("0.0090", "0.008925", 1, FILLS), ("0.008925", "0.0090", 1, FILLS_AND_FEES),       # one fee, before its rounding and after it
    ("0.0091", "0.0090", 1, NOTHING), ("0.0091", "0.0090", 2, FILLS), ("0.0092", "0.0090", 2, NOTHING),         # a unit for each fill: no rounding
    ("0", "0", 1, FILLS_AND_FEES), ("0.0090", "0", 1, NOTHING)])               # no fee in either; one that only the settlement shows
def test_a_settlements_fee_may_differ_from_its_fills_fees_by_their_rounding_and_no_more(fee, fees, fills, proves):
    """(Until this version a settlement that shows the fee after its rounding, of fills that show it before, proved nothing:
    a complete order without an answer of its own stayed open, and the market's P&L was never stated.)"""
    pairs = [("yes", D("0.40"))] + [("yes", ONE)] * (fills - 1)
    n = str(sum(n for _, n in pairs))
    assert F.settlement_proves(says(yes=n, payout=n, fee=fee), pairs, D(fees), ["yes"]) == proves


def test_no_settlement_or_no_listed_fill_proves_nothing():
    assert F.settlement_proves(None, YES, ZERO, []) == NOTHING
    # nothing held, nothing paid, no fee: exactly what a market looks like whose one fill is in no list yet
    assert F.settlement_proves(says(), [], ZERO, ["yes"]) == NOTHING


def test_two_unanswered_orders_on_opposite_sides_prove_nothing_because_two_missing_fills_could_cancel_out():
    net = says(yes="0.40", payout="0.40")                                       # what is left once opposing contracts have netted
    assert F.settlement_proves(net, YES, ZERO, ["yes", "yes"]) == FILLS_AND_FEES
    assert F.settlement_proves(net, YES, ZERO, ["yes", "no"]) == NOTHING
    hidden = YES + [("yes", ONE), ("no", ONE)]                                  # why: with these two missing fills it would read the same
    assert net["yes"] == F.held(hidden)[1][0] and net["no"] == F.held(hidden)[1][1] and net["payout"] == F.payout(hidden, "yes")


def test_a_settlement_may_count_what_was_bought_or_what_was_left_after_netting():
    pairs = [("yes", D("3")), ("no", ONE)]
    for yes, no in (("3", "1"), ("2", "0")):
        assert F.settlement_proves(says(yes=yes, no=no, payout="2"), pairs, D("0.08"), ["yes"]) == FILLS
    assert F.settlement_proves(says(yes="3", no="0", payout="2"), pairs, D("0.08"), ["yes"]) == NOTHING


def test_a_settlement_of_contracts_of_both_sides_proves_the_fills_and_never_that_no_fee_is_missing():
    """Its fee is documented as the fees "paid on the settled position". What the netted contracts paid may not be in it, so
    it does not show that a missing fee is none. Of one side only, all of it was held as the market settled: its fee is
    every fill's."""
    both, one = [("yes", D("3")), ("no", ONE)], [("yes", D("2")), ("yes", ONE)]
    for fee, listed, proves in (("0", "0", FILLS), ("0.04", "0.06", FILLS), ("0.06", "0.06", FILLS), ("0.08", "0.06", NOTHING)):
        assert F.settlement_proves(says(yes="3", no="1", payout="2", fee=fee), both, D(listed), []) == proves
    for fee, proves in (("0.04", FILLS_AND_FEES), ("0.06", NOTHING)):
        assert F.settlement_proves(says(yes="3", payout="3", fee=fee), one, D("0.04"), []) == proves


# ------------------------------------------------------------------------------------------- an order that no list shows
def gone(status=L.UNKNOWN, **kw):
    return F.unlisted(status, **dict(dict(never_sent=False, order_id=None, told=None, said="", refused=None, settled=NOTHING), **kw))


def test_an_order_no_list_shows_is_not_taken_as_never_delivered():
    for status in (L.SENT, L.UNKNOWN):
        final, text = gone(status)
        assert final == "" and "does not prove it was never delivered or never filled" in text and "whole reservation held" in text
    final, text = gone(L.ACKED, order_id="O-1", told=ONE, said=ANSWER)
    assert final == "" and "reported 1 filled" in text


@pytest.mark.parametrize("told", [None, ZERO, ONE])
def test_its_own_answer_with_an_id_keeps_it_open_whatever_the_lists_leave_out(told):
    assert gone(L.ACKED, order_id="O-1", told=told, said=ANSWER)[0] == ""         # accepted: it exists, so the lists are behind
    assert gone(L.UNKNOWN, order_id="O-1", settled=FILLS_AND_FEES)[0] == ""                 # shown once: the settlement of others proves nothing about it


def test_what_does_close_an_order_no_list_shows():
    assert gone(L.RESERVED, never_sent=True)[0] == L.UNSENT
    assert gone(refused="trading_is_paused")[0] == L.REJECTED
    assert gone(told=ZERO, said=STATEMENT)[0] == L.RESOLVED_ABSENT                # Kalshi's written statement, and only a zero
    assert gone(told=ZERO, said=STATEMENT, order_id="O-1")[0] == L.RESOLVED_ABSENT   # about an order it once showed, too
    assert gone(told=D("0.4"), said=STATEMENT)[0] == ""
    assert gone(settled=FILLS)[0] == L.RESOLVED_ABSENT                             # beside other fills that the settlement matches exactly


def test_a_refusal_does_not_outvote_an_answer_or_an_id():
    assert gone(refused="trading_is_paused", told=ONE, said=STATEMENT)[0] == ""
    assert gone(refused="trading_is_paused", order_id="O-1")[0] == ""


def test_an_order_closed_although_the_exchange_had_shown_or_answered_it_is_a_contradiction():
    for status in (L.UNSENT, L.REJECTED, L.RESOLVED_ABSENT):
        for kw in (dict(told=ONE, said=ANSWER), dict(order_id="O-1")):
            with pytest.raises(F.Contradiction, match=f"closed it as {status} although"):
                gone(status, **kw)
    assert gone(L.UNSENT) == (L.UNSENT, "") and gone(L.REJECTED) == (L.REJECTED, "")
    # closed earlier because the lists did not show it: said, and never called proven
    final, text = gone(L.RESOLVED_ABSENT)
    assert final == "" and "does not prove that nothing of it filled" in text


def test_only_the_three_documented_codes_are_a_refusal():
    assert F.REFUSALS == {"market_inactive", "trading_is_paused", "exchange_is_paused"}
