"""An order that was SENT and whose outcome the ledger does not know yet (acknowledged or uncertain, not reconciled) has
no figure in the measurement. It may have filled, so it is never scored as a zero, never counted as a missed win or an
avoided loss, and while one stands the actual P&L, the execution drag and the live gap are not stated, in total and for
its market and day. The same order, once its outcome is proven, is measured like any other."""
from decimal import Decimal as D

import pytest

from kalshi_trading import ledger as L, measure

from conftest import Clock

K1, K2, K3 = ("M", 1_000, "yes"), ("M", 2_000, "no"), ("M", 3_000, "yes")


def filled(side, price, fee="0.01"):
    return dict(status="filled", side=side, filled="1", avg_price=price, fee=fee)


def three(actual_k1):
    frozen = {K1: filled("yes", "0.40"), K2: filled("no", "0.30"), K3: filled("yes", "0.50")}
    pilot = {K1: filled("yes", "0.40"), K2: filled("no", "0.30"), K3: dict(status="blocked", side="yes", filled="0", reason="cap")}
    actual = {K1: actual_k1, K2: dict(filled("no", "0.31"), decision_ts=2_000, send_ts=2_030, ack_ts=2_090), K3: pilot[K3]}
    return measure.compare(frozen, pilot, actual, {"M": "yes"})


UNRESOLVED = dict(status="unresolved", side="yes", filled="0", avg_price=None, fee=None, decision_ts=1_000, send_ts=1_040, ack_ts=1_100)


def test_an_order_sent_with_an_unknown_outcome_is_no_zero_no_miss_and_leaves_the_drag_unstated():
    m = three(UNRESOLVED)
    row = m["rows"][0]
    assert (row["actual_status"], row["actual_pnl"], row["execution_drag"]) == ("unresolved", None, None)
    assert m["missed_wins"] == dict(n=0, dollars=D(0)) and m["avoided_losses"] == dict(n=0, dollars=D(0))   # it may have filled
    assert m["actual_orders_with_an_unknown_outcome"] == 1 and m["actual"]["opportunities_with_an_unknown_outcome"] == 1
    assert m["execution_drag_total"] is None                                  # not a number while an order is unresolved
    # the part that IS known is stated beside it: the NO order, filled a cent worse than the paper pilot's
    assert m["execution_drag_on_the_orders_with_a_known_outcome"] == D("0.01")
    for bucket in (m["by_market"]["M"], m["by_day"]["1970-01-01"]):
        assert bucket["shadow_vs_live_gap"] is None and bucket["actual_orders_with_an_unknown_outcome"] == 1
        assert bucket["actual"] is None and bucket["actual_on_the_orders_with_a_known_outcome"] == D("-0.32")
    a = m["actual"]                                                           # no total: what the NO order alone made is given under its name
    assert (a["net_pnl"], a["contracts"], a["pnl_per_contract"], a["pnl_per_opportunity"]) == (None, None, None, None)
    assert (a["net_pnl_of_the_orders_with_a_known_outcome"], a["contracts_known"], a["opportunities"]) == (D("-0.32"), 1, 3)
    text = measure.render(m)
    assert "orders SENT whose outcome is not known yet: 1" in text and "execution drag (pilot - actual): NOT STATED" in text
    assert "actual: pnl=NOT STATED (1 order(s) without a known outcome) opps=3; on the others: pnl=-0.32 contracts=1" in text
    assert text.count("actual=NOT STATED") == 2 and text.count("shadow_vs_live_gap=NOT STATED") == 2


@pytest.mark.parametrize("settled,pnl,missed", [
    (dict(filled("yes", "0.41"), decision_ts=1_000, send_ts=1_040, ack_ts=1_100), D("0.58"), 0),          # it had filled
    (dict(status="missed", side="yes", filled="0", avg_price=None, fee="0", decision_ts=1_000, send_ts=1_040, ack_ts=1_100), D(0), 1),
])
def test_once_reconciled_the_same_order_is_measured_like_any_other(settled, pnl, missed):
    m = three(settled)
    assert m["actual_orders_with_an_unknown_outcome"] == 0 and m["rows"][0]["actual_pnl"] == pnl
    assert m["execution_drag_total"] == m["pilot"]["net_pnl"] - m["actual"]["net_pnl"] == m["execution_drag_on_the_orders_with_a_known_outcome"]
    assert m["missed_wins"]["n"] == missed and m["by_market"]["M"]["shadow_vs_live_gap"] == m["execution_drag_total"]


def test_only_the_market_and_day_of_the_unresolved_order_lose_their_gap():
    other = ("N", 90_000_000, "yes")                                          # another market, the next day
    frozen = {K1: filled("yes", "0.40"), other: filled("yes", "0.40")}
    actual = {K1: UNRESOLVED, other: dict(filled("yes", "0.42"), decision_ts=90_000_000, send_ts=90_000_040, ack_ts=90_000_100)}
    m = measure.compare(frozen, dict(frozen), actual, {"M": "yes", "N": "yes"})
    assert m["by_market"]["M"]["shadow_vs_live_gap"] is None and m["by_market"]["N"]["shadow_vs_live_gap"] == D("0.02")
    assert m["by_market"]["M"]["actual"] is None and m["by_market"]["N"]["actual"] == D("0.57") and m["actual"]["net_pnl"] is None
    assert m["by_day"]["1970-01-01"]["shadow_vs_live_gap"] is None and m["by_day"]["1970-01-02"]["shadow_vs_live_gap"] == D("0.02")
    assert m["execution_drag_total"] is None and m["execution_drag_on_the_orders_with_a_known_outcome"] == D("0.02")


@pytest.mark.parametrize("status", [L.RESERVED, L.SENT, L.ACKED, L.UNKNOWN])
def test_every_status_of_the_ledger_that_is_not_final_is_measured_as_unresolved(tmp_path, status):
    led = L.Ledger(str(tmp_path / "t.db"), writer=True, clock=Clock())
    led.ensure_budget("s", D("5"))
    led.reserve(dict(intent_id="i1", run_id="r", ticker="M", side="yes", book_side="bid", count="1", economic_limit="0.55",
                     wire_price="0.55", client_order_id="c1", reserved="0.59", expected_fee="0.02", fee_ceiling="0.04", decision_ts=1_000),
                ["s"])
    led.update_intent("i1", status=status)
    o = measure.engine_opportunities(led)[("M", 1_000, "yes")]
    assert o["status"] == "unresolved" and measure.opp_pnl(o, "yes") is None and measure.opp_pnl(o, None) is None
    led.close()
