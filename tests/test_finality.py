"""The one rule for when an order's outcome is final (`kalshi_trading/finality.py`), by itself: no exchange, no ledger.
How each process applies it, through its own reads and its own ledger, is in test_fill_reconciliation.py (the engine),
test_stage_b_recovery.py and test_pilot_recovery.py (the owner's two recoveries), their two random files, and
test_sender_e2e.py (separate processes)."""
import random
from decimal import Decimal as D

import pytest

from kalshi_trading import finality as F
from kalshi_trading import ledger as L
from kalshi_trading.fees import OrderFeeTracker

ONE, ZERO = D("1"), D("0")
ANSWER, STATEMENT = L.ANSWER, L.STATEMENT


def why(filled, *, count=ONE, fee=None, **kw):
    fee = (D("0.01") if D(filled) else ZERO) if fee is None else fee
    return F.open_because(count, D(filled), fee, **dict(dict(told=None, fee_expected=D("0.01")), **kw))


# ------------------------------------------------------------------------------------------------ an order that is listed
def test_a_whole_fill_is_final_with_or_without_its_own_answer():
    assert why("1") == why("1", told=ONE) == why("1", told=ONE, said=STATEMENT) == ""
    assert why("2.50", count=D("2.50")) == ""                                  # a fractional order, whole


@pytest.mark.parametrize("filled", ["0", "0.40", "0.99"])
def test_less_than_a_whole_fill_needs_the_same_count_from_its_own_answer_or_a_settlement_without_room(filled):
    assert f"show {filled} of 1 filled" in why(filled) and "this proves nothing yet" in why(filled)
    assert why(filled, told=D(filled)) == why(filled, told=D(filled), said=STATEMENT) == why(filled, settled=True) == ""


@pytest.mark.parametrize("told", ["0.40", "1"])
def test_records_that_show_less_than_the_answer_are_behind_even_beside_a_settlement(told):
    for settled in (False, True):
        assert "they are behind it" in why("0", told=D(told), settled=settled)
    assert "they are behind it" in why("0.39", told=D(told))


@pytest.mark.parametrize("said", [ANSWER, STATEMENT])
def test_records_that_show_more_than_the_answer_contradict_it_a_whole_fill_too(said):
    for filled, told in (("0.41", "0.40"), ("1", "0"), ("1", "0.99")):
        with pytest.raises(F.Contradiction, match=f"reported {told} filled, and the exchange's records show {filled}"):
            why(filled, told=D(told), said=said)
        with pytest.raises(F.Contradiction):
            why(filled, told=D(told), said=said, settled=True)


def test_a_fee_that_is_missing_where_the_rule_expects_one_waits_and_a_free_fill_does_not():
    assert "the fee may not be on record yet" in why("1", fee=ZERO) and "the fee may not be on record yet" in why("0.4", fee=ZERO, told=D("0.4"))
    assert why("1", fee=ZERO, settled=True) == ""                              # the settlement's fee, no more than the fills', says that this is all
    assert why("1", fee=ZERO, fee_expected=ZERO) == ""                         # a market whose rule expects none
    assert why("0", fee=ZERO, told=ZERO) == ""                                 # nothing filled: nothing to pay


@pytest.mark.parametrize("total,fees,one_fee", [
    ("0.0090", ["0.0090"], True), (None, ["0.0090"], True), ("0", [], True),
    ("0.008925", ["0.0090"], True), ("0.0090", ["0.008925"], True),            # one contract at 0.15: before its rounding, and after it
    ("0.0089", ["0.0090"], False), ("0.0091", ["0.0090"], False),              # a whole unit apart: no rounding of one fill
    ("0.0089", ["0.0045", "0.0045"], True), ("0.0088", ["0.0045", "0.0045"], False),       # two fills: less than two units
    ("0.0100", ["0.0090"], False), ("0", ["0.0090"], False), ("0.0090", [], False),
    ("0.00901", ["0.0090", "0"], False), ("0.0090", ["0.0090", "0"], True)])               # a fill that shows no fee may be one still missing
def test_an_orders_fee_and_its_fills_fees_are_one_fee_only_where_rounding_explains_the_difference(total, fees, one_fee):
    apart = F.fees_apart(None if total is None else D(total), [D(f) for f in fees])
    assert (apart == "") is one_fee and (one_fee or apart == f"reports fees of {total}, its fills {sum(map(D, fees), ZERO)}")


def test_the_documented_rounding_never_reads_as_two_fees_and_a_missing_fee_always_does():
    """The documented mechanics (`fees.OrderFeeTracker`) on made-up orders in up to six fills, at a direct member's unit:
    whichever of the two records shows the fees before rounding and rebates, and whichever after, they are one fee. With
    any one fee missing they are not, whichever way the rest is shown."""
    rnd, both, missing = random.Random(28), 0, 0
    for _ in range(3000):
        rule, tracker, before, after = D("0.07"), OrderFeeTracker(F.FEE_UNIT), [], []
        for _ in range(rnd.randint(1, 6)):
            count, price = D(rnd.randint(1, 100)) / 100, D(rnd.randint(1, 99)) / 100
            f = tracker.fill(count, price, rule * count * price * (1 - price))
            before.append(f["trade_fee"])
            after.append(f["net_fee"])
        shapes = [(sum(before), after), (sum(after), before), (sum(before), before), (sum(after), after)]
        if all(after):                                                          # a rebate can leave a fill without a fee: that one waits
            both += 1
            assert [F.fees_apart(total, fees) for total, fees in shapes] == [""] * 4
        i = rnd.randrange(len(before))
        for total, fees in shapes:
            if fees[i]:
                missing += 1
                assert F.fees_apart(total, fees[:i] + [ZERO] + fees[i + 1:])
    assert both > 2500 and missing > 10000


# ------------------------------------------------------------------------------------------- the market's settlement as proof
def says(yes="0", no="0", result="yes", payout="0", fee="0"):
    return dict(yes=D(yes), no=D(no), result=result, payout=D(payout), fee=D(fee))


YES = [("yes", D("0.40"))]


def test_a_settlement_proves_only_exactly_the_listed_fills():
    good = says(yes="0.40", payout="0.40", fee="0.01")
    assert F.settlement_proves(good, YES, D("0.01"), ["yes"]) is True
    assert F.settlement_proves(dict(good, fee=D("0")), YES, D("0.01"), ["yes"]) is True       # a rebate later: less than the fills' fees
    lost = says(yes="0.40", result="no", payout="0", fee="0.01")
    assert F.settlement_proves(lost, YES, D("0.01"), ["yes"]) is True                         # it lost, and its count still proves it
    for wrong in (dict(yes=D("1")), dict(yes=D("0.41")), dict(no=D("0.10")), dict(payout=D("1")), dict(payout=D("0")), dict(fee=D("0.02")),
                  dict(result="void"), dict(result=None)):
        assert F.settlement_proves(dict(good, **wrong), YES, D("0.01"), ["yes"]) is False, wrong


def test_no_settlement_or_no_listed_fill_proves_nothing():
    assert F.settlement_proves(None, YES, ZERO, []) is False
    # nothing held, nothing paid, no fee: exactly what a market looks like whose one fill is in no list yet
    assert F.settlement_proves(says(), [], ZERO, ["yes"]) is False


def test_two_unanswered_orders_on_opposite_sides_prove_nothing_because_two_missing_fills_could_cancel_out():
    net = says(yes="0.40", payout="0.40")                                       # what is left once opposing contracts have netted
    assert F.settlement_proves(net, YES, ZERO, ["yes", "yes"]) is True
    assert F.settlement_proves(net, YES, ZERO, ["yes", "no"]) is False
    hidden = YES + [("yes", ONE), ("no", ONE)]                                  # why: with these two missing fills it would read the same
    assert net["yes"] == F.held(hidden)[1][0] and net["no"] == F.held(hidden)[1][1] and net["payout"] == F.payout(hidden, "yes")


def test_a_settlement_may_count_what_was_bought_or_what_was_left_after_netting():
    pairs = [("yes", D("3")), ("no", ONE)]
    for yes, no in (("3", "1"), ("2", "0")):
        assert F.settlement_proves(says(yes=yes, no=no, payout="2"), pairs, ZERO, ["yes"]) is True
    assert F.settlement_proves(says(yes="3", no="0", payout="2"), pairs, ZERO, ["yes"]) is False


# ------------------------------------------------------------------------------------------- an order that no list shows
def gone(status=L.UNKNOWN, **kw):
    return F.unlisted(status, **dict(dict(never_sent=False, order_id=None, told=None, said="", refused=None, settled=False), **kw))


def test_an_order_no_list_shows_is_not_taken_as_never_delivered():
    for status in (L.SENT, L.UNKNOWN):
        final, text = gone(status)
        assert final == "" and "does not prove it was never delivered or never filled" in text and "whole reservation held" in text
    final, text = gone(L.ACKED, order_id="O-1", told=ONE, said=ANSWER)
    assert final == "" and "reported 1 filled" in text


@pytest.mark.parametrize("told", [None, ZERO, ONE])
def test_its_own_answer_with_an_id_keeps_it_open_whatever_the_lists_leave_out(told):
    assert gone(L.ACKED, order_id="O-1", told=told, said=ANSWER)[0] == ""         # accepted: it exists, so the lists are behind
    assert gone(L.UNKNOWN, order_id="O-1", settled=True)[0] == ""                 # shown once: the settlement of others proves nothing about it


def test_what_does_close_an_order_no_list_shows():
    assert gone(L.RESERVED, never_sent=True)[0] == L.UNSENT
    assert gone(refused="trading_is_paused")[0] == L.REJECTED
    assert gone(told=ZERO, said=STATEMENT)[0] == L.RESOLVED_ABSENT                # Kalshi's written statement, and only a zero
    assert gone(told=ZERO, said=STATEMENT, order_id="O-1")[0] == L.RESOLVED_ABSENT   # about an order it once showed, too
    assert gone(told=D("0.4"), said=STATEMENT)[0] == ""
    assert gone(settled=True)[0] == L.RESOLVED_ABSENT                             # beside other fills that the settlement matches exactly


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
