"""The comparison of the paper exchange with the frozen one-second simulation ON THE SAME ORDERS (`pilot_run.same_orders`,
`pilot_run.same_fees`): what is compared, what is left out and why. Hand-made ledgers; no model, no exchange.

An order is in both ledgers when the rule decided it and the paper pilot sent it (same market, decision second and
side). Fill and price are compared first; the fee only where fill and price agree, because the two fees are different
conventions (research's direct-member fee in the frozen ledger, the account's own schedule in the paper exchange) and a
fee difference is not a difference of book, clock or cap."""
from kalshi_trading.modes import pilot_run as pr

T = "KXBTC15M-27JAN041900-00"


def frozen(filled="1", price="0.30", fee="0.0147", status="ok"):
    return dict(status="filled" if float(filled) else "missed", side="yes", count="1", limit="0.31", filled=filled,
                avg_price=price if float(filled) else None, fee=fee, frozen_status=status)


def paper(filled="1", price="0.30", fee="0.0147", status=None):
    return dict(status=status or ("filled" if float(filled) == 1 else "partial" if float(filled) else "missed"), side="yes", count="1", limit="0.31",
                filled=filled, avg_price=price if float(filled) else None, fee=fee if float(filled) else None)


def key(s):
    return (T, 1_800_000_000_000 + 1000 * s, "yes")


def test_the_same_order_filled_alike_at_the_same_price_and_fee_is_identical_in_both_comparisons():
    f, p = {key(1): frozen(), key(2): frozen()}, {key(1): paper(), key(2): paper()}
    assert pr.same_orders(f, p) == {"orders_given_to_both": 2, "identical_fill_and_price": 2, "first_difference": None,
                                    "orders_the_frozen_code_could_not_read": 0}
    assert pr.same_fees(f, p) == {"orders_filled_alike": 2, "identical_fee": 2, "first_difference": None, "frozen_fees": "0.0294", "paper_fees": "0.0294"}


def test_orders_only_one_ledger_holds_are_not_compared():
    """The frozen simulation is uncapped; the paper pilot stops at its cap. What the cap kept back is the cap effect's
    business (`measure.cap_effect`), never a difference between the two on the same order."""
    f = {key(s): frozen() for s in range(1, 6)}
    p = {key(1): paper(), key(2): paper(), key(9): paper()}                # 9: not in the frozen ledger at all
    assert pr.same_orders(f, p)["orders_given_to_both"] == 2 and pr.same_fees(f, p)["orders_filled_alike"] == 2


def test_a_fee_convention_shows_as_a_fee_difference_and_never_as_a_fill_difference():
    """Same fill, same price; the account's fee is rounded up to the cent where research's is to the micro-dollar."""
    f = {key(1): frozen(fee="0.0147"), key(2): frozen(price="0.33", fee="0.015477")}
    p = {key(1): paper(fee="0.02"), key(2): paper(price="0.33", fee="0.02")}
    assert pr.same_orders(f, p)["identical_fill_and_price"] == 2 and pr.same_orders(f, p)["first_difference"] is None
    fees = pr.same_fees(f, p)
    assert (fees["orders_filled_alike"], fees["identical_fee"]) == (2, 0)
    assert fees["first_difference"] == {"ticker": T, "decision_ts": key(1)[1], "side": "yes", "frozen": "0.0147", "paper": "0.02"}
    assert (fees["frozen_fees"], fees["paper_fees"]) == ("0.030177", "0.04")


def test_a_fill_or_price_difference_is_reported_once_and_keeps_the_order_out_of_the_fee_comparison():
    f = {key(1): frozen(filled="1", price="0.30"), key(2): frozen(filled="1", price="0.30"), key(3): frozen()}
    p = {key(1): paper(filled="0.40", price="0.30", fee="0.0059"), key(2): paper(filled="1", price="0.31", fee="0.0150"), key(3): paper()}
    same = pr.same_orders(f, p)
    assert (same["orders_given_to_both"], same["identical_fill_and_price"]) == (3, 1)
    assert same["first_difference"] == {"ticker": T, "decision_ts": key(1)[1], "side": "yes", "frozen": ("1", "0.30"), "paper": ("0.40", "0.30")}
    assert pr.same_fees(f, p) == {"orders_filled_alike": 1, "identical_fee": 1, "first_difference": None, "frozen_fees": "0.0147", "paper_fees": "0.0147"}


def test_an_order_the_frozen_code_could_not_read_is_counted_apart_and_compared_in_neither():
    f = {key(1): frozen(filled="0", status="unavailable"), key(2): frozen()}
    p = {key(1): paper(), key(2): paper()}
    same = pr.same_orders(f, p)
    assert (same["orders_given_to_both"], same["orders_the_frozen_code_could_not_read"], same["identical_fill_and_price"]) == (1, 1, 1)
    assert pr.same_fees(f, p)["orders_filled_alike"] == 1


def test_a_zero_fill_in_both_is_identical_and_has_no_fee_to_compare():
    f, p = {key(1): frozen(filled="0")}, {key(1): paper(filled="0")}
    assert pr.same_orders(f, p)["identical_fill_and_price"] == 1
    assert pr.same_fees(f, p) == {"orders_filled_alike": 0, "identical_fee": 0, "first_difference": None, "frozen_fees": "0", "paper_fees": "0"}


def test_a_paper_order_that_was_blocked_or_is_unresolved_is_not_one_given_to_both():
    f = {key(1): frozen(), key(2): frozen()}
    p = {key(1): paper(status="blocked"), key(2): paper(status="unresolved")}
    assert pr.same_orders(f, p)["orders_given_to_both"] == 0 and pr.same_fees(f, p)["orders_filled_alike"] == 0
