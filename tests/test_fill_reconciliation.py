"""From the order to the ledger, on both sides: the real clients, signatures, order engine and pilot session against the
strict stand-in for Kalshi (strict_kalshi.py; the rig is test_pilot_keys.World). Only the exchange is simulated; no
credential is real and nothing leaves the process. The same paths across real process boundaries, through the isolated
sender, are in test_sender_e2e.py.

What is shown:
  - a NO buy is ONE `ask` at the complemented YES price, reconciled at the NO price it paid, with the venue's own fee;
  - a permitted partial fill of an IOC (the rest cancelled): exact cost, the venue's fee, the average price, the unused
    part of the reservation released, and no order sent to "complete" it. Both statuses the exchange may report for it
    (the documentation does not say which) settle the same way;
  - reads that are BEHIND the order (served by another host since 24 December 2026): the order is never final on them.
    No zero fill is concluded, the reservation is held, the ledger halts, nothing further is sent, and a later read-only
    reconciliation records the fill once the records show it;
  - the order's own answer never ESTABLISHES a fill, and what it reported is never thrown away either;
  - a lost acknowledgment: one submission, never resent, found read-only by its client order id;
  - nothing is sent or charged twice: the ledger's charges equal what left the venue's balance."""
import json
from decimal import Decimal as D

import pytest

from kalshi_trading import ledger as L, measure
from kalshi_trading.engine import acknowledged_fill
from kalshi_trading.modes import pilot
from kalshi_trading.strategy import Decision

from test_pilot_keys import BTC, World, ready

POST = ("POST", "/portfolio/events/orders")
START = D("25.0000")                                   # the stand-in account's balance


@pytest.fixture(autouse=True)
def _lookback_lifted(monkeypatch):
    """As in test_pilot_keys: these made-up worlds open seconds before their market (the look-backs are tested on their
    own in test_lookback.py)."""
    from kalshi_trading.strategy_a import lookback
    monkeypatch.setattr(lookback, "REQUIRED", {})


def armed(tmp_path, *, asks=(), bids=()) -> World:
    w = ready(tmp_path)
    w.k.asks[BTC], w.k.bids[BTC] = list(asks), list(bids)
    w.arm()
    return w


def decide(w, side="yes", limit="0.55", fair="0.70", count="1"):
    w.clock.t += 1000                                  # the next second: one order a second at most
    return w.session.on_decision(Decision(w.clock.t, BTC, {}, None, side=side, count=D(count), limit=D(limit), fair_value=D(fair)))


def posts(w) -> list[dict]:
    return [body for _kid, m, p, _q, body, _s in w.k.log if (m, p) == POST]


def row(w, i=0):
    return dict(w.led.intents()[i])


def spent_at_the_venue(w) -> D:
    return START - w.k.balances[("user-A", 0)]


def charged(w) -> D:
    return sum((D(r["charged"]) for r in w.led.intents()), D(0))


def journal(w, kind):
    return [json.loads(b) for (b,) in w.led.db.execute("SELECT body FROM journal WHERE kind=? ORDER BY id", (kind,))]


# ------------------------------------------------------------------------------------------------ both sides, filled
def test_a_no_buy_is_one_ask_at_the_complemented_yes_price_and_is_reconciled_at_the_no_price(tmp_path):
    w = armed(tmp_path, bids=[(D("0.48"), D("10"))])           # a YES bid of 0.48: NO is offered at 0.52
    out = decide(w, side="no", limit="0.55")
    assert out.status == L.FILLED, out
    [body] = posts(w)                                          # one order, and it is an ask at 1 - 0.55
    assert (body["side"], D(body["price"]), D(body["count"]), body["time_in_force"]) == ("ask", D("0.45"), D(1), "immediate_or_cancel")
    assert "post_only" not in body and "expiration_ts" not in body
    r = row(w)
    assert (r["side"], r["book_side"], D(r["wire_price"]), D(r["economic_limit"])) == ("no", "ask", D("0.45"), D("0.55"))
    [f] = [dict(x) for x in w.led.fills()]
    assert (f["side"], D(f["count"]), D(f["price"]), D(f["fee"])) == ("no", D(1), D("0.52"), D("0.02"))   # the NO price paid, the venue's fee
    assert (D(r["filled_count"]), D(r["actual_cost"]), D(r["actual_fee"]), D(r["charged"])) == (D(1), D("0.52"), D("0.02"), D("0.54"))
    assert D(r["charged"]) <= D(r["reserved"]) and D(f["price"]) <= D(r["economic_limit"])
    assert w.session.engine.expected_position(BTC) == D(-1) == w.api.get_position(BTC)      # NO held: a negative YES position
    assert w.session.engine.check_account(BTC) == "" and w.session.engine.reconcile() == [] and not w.led.halted()
    assert charged(w) == spent_at_the_venue(w) == D("0.54")
    o = measure.engine_opportunities(w.led)[(BTC, r["decision_ts"], "no")]
    assert (o["status"], o["side"], D(o["avg_price"]), D(o["fee"])) == ("filled", "no", D("0.52"), D("0.02"))
    assert measure.opp_pnl(o, "no") == D("0.46") and measure.opp_pnl(o, "yes") == D("-0.54")   # held to settlement


def test_a_no_buy_whose_limit_is_under_the_offer_is_a_zero_fill_and_releases_everything(tmp_path):
    w = armed(tmp_path, bids=[(D("0.40"), D("10"))])           # NO is offered at 0.60: above the limit of 0.55
    out = decide(w, side="no", limit="0.55")
    r = row(w)
    assert out.status == L.ZERO_FILL and D(r["charged"]) == 0 and len(posts(w)) == 1 and not w.led.fills()
    assert spent_at_the_venue(w) == 0 and w.api.get_position(BTC) == 0 and not w.led.halted()
    assert w.led.acknowledged_fill(r["intent_id"]) == 0        # the answer said nothing was filled, and the records agree


def test_opposing_fills_net_on_the_exchange_and_both_are_charged_in_full(tmp_path):
    """A YES buy and then a NO buy in one market: the exchange nets the position, the ledger nets nothing. Every dollar
    that bought either side stays charged to the caps."""
    w = armed(tmp_path, asks=[(D("0.50"), D("10"))], bids=[(D("0.48"), D("10"))])
    first, second = decide(w, side="yes"), decide(w, side="no")
    assert (first.status, second.status) == (L.FILLED, L.FILLED)
    assert [b["side"] for b in posts(w)] == ["bid", "ask"]
    assert w.session.engine.expected_position(BTC) == 0 == w.api.get_position(BTC)
    assert charged(w) == D("0.50") + D("0.02") + D("0.52") + D("0.02") == spent_at_the_venue(w)
    for scope in (f"market:{BTC}",):
        assert w.led.charged(scope) == D("1.06")               # netting gives nothing back to the budget
    assert w.session.engine.check_account(BTC) == "" and not w.led.halted()


# ------------------------------------------------------------------------------------------------ a partial fill
@pytest.mark.parametrize("partial_status", ["executed", "canceled"])
@pytest.mark.parametrize("side", ["yes", "no"])
def test_a_partial_fill_is_settled_at_its_exact_cost_and_fee_and_the_rest_is_released(tmp_path, side, partial_status):
    """0.40 of one contract is there at the price; the rest of the IOC is cancelled. Whether the exchange then calls the
    order `executed` or `canceled` is not documented: both settle the same way, from the order's filled count and its
    fills."""
    level = [(D("0.50"), D("0.40"))]
    w = armed(tmp_path, asks=level if side == "yes" else (), bids=level if side == "no" else ())
    w.k.partial_status = partial_status
    out = decide(w, side=side)
    assert out.status == L.PARTIAL, out
    r = row(w)
    assert (D(r["filled_count"]), D(r["actual_cost"]), D(r["actual_fee"])) == (D("0.40"), D("0.20"), D("0.01"))
    assert D(r["charged"]) == D("0.21") < D(r["reserved"])                     # what was not used of the reservation is released
    assert w.led.charged(f"market:{BTC}") == D("0.21")
    assert len(posts(w)) == 1                                                  # nothing is sent to "complete" it
    o = measure.engine_opportunities(w.led)[(BTC, r["decision_ts"], side)]
    assert (o["status"], D(o["filled"]), D(o["avg_price"])) == ("partial", D("0.40"), D("0.50"))
    held = D("0.40") if side == "yes" else D("-0.40")
    assert w.session.engine.expected_position(BTC) == held == w.api.get_position(BTC)
    assert charged(w) == spent_at_the_venue(w) and w.session.engine.reconcile() == [] and not w.led.halted()
    assert w.led.acknowledged_fill(r["intent_id"]) == D("0.40")


def test_a_fill_in_two_parts_at_two_prices_has_the_exact_cost_and_average_and_a_fee_at_the_balance_precision(tmp_path):
    w = armed(tmp_path, asks=[(D("0.50"), D("0.40")), (D("0.52"), D("0.30"))])
    w.k.fee_step = D("0.0001")                                                 # a direct member's balance precision
    out = decide(w, side="yes", limit="0.55")
    r = row(w)
    assert out.status == L.PARTIAL and len(w.led.fills()) == 2 and len(posts(w)) == 1
    cost = D("0.40") * D("0.50") + D("0.30") * D("0.52")
    fee = D("0.0070") + D("0.0053")                                            # 0.07*0.4*0.25 = 0.007; 0.07*0.3*0.2496 = 0.0052416, up
    assert (D(r["filled_count"]), D(r["actual_cost"]), D(r["actual_fee"])) == (D("0.70"), cost, fee)
    assert D(r["charged"]) == cost + fee == spent_at_the_venue(w)
    o = measure.engine_opportunities(w.led)[(BTC, r["decision_ts"], "yes")]
    assert D(o["avg_price"]) == cost / D("0.70") and D(o["avg_price"]) <= D(r["economic_limit"])


def test_a_level_is_taken_once_when_the_venue_keeps_its_depth(tmp_path):
    """With the venue keeping its depth, two orders cannot both take the same 0.60 of a contract: the second gets what
    is left. (The other tests leave the level whole for every order.)"""
    w = armed(tmp_path, asks=[(D("0.50"), D("1.60"))])
    w.k.consume_depth = True
    a, b, c = decide(w), decide(w), decide(w)
    assert (a.status, b.status, c.status) == (L.FILLED, L.PARTIAL, L.ZERO_FILL)
    assert [D(r["filled_count"]) for r in w.led.intents()] == [D(1), D("0.60"), D(0)]
    assert charged(w) == spent_at_the_venue(w) and w.api.get_position(BTC) == D("1.60")


# ------------------------------------------------------------------------------------------------ reads behind the order
BEHIND = {"the order answers 404": {"order_404": True},
          "the order shows, its fills are not listed": {"fills_hidden": True},
          "the order shows without its fill, and no fill is listed": {"order_stale": True, "fills_hidden": True}}


@pytest.mark.parametrize("side", ["yes", "no"])
@pytest.mark.parametrize("how", list(BEHIND))
def test_reads_behind_the_order_are_never_final_and_the_fill_is_recorded_once_they_catch_up(tmp_path, how, side):
    """The order filled. Each of the three reads after its answer is behind it. The order stays unresolved: not a zero
    fill, its whole reservation held, the ledger halted, the pilot stopped and nothing further sent. The later
    reconciliation is read-only, by the data key, and records the fill once the records show it."""
    level = [(D("0.50"), D("10"))]
    w = armed(tmp_path, asks=level if side == "yes" else (), bids=level if side == "no" else ())
    w.k.lag_new_orders = dict(BEHIND[how])
    out = decide(w, side=side)
    r = row(w)
    assert out.status == L.ACKED and r["status"] == L.ACKED and r["order_id"], out        # never ZERO_FILL
    assert D(r["charged"]) == D(r["reserved"])                                          # nothing released
    assert "acknowledged but not reconciled" in w.led.halted() and w.session.stopped == "fault"
    assert measure.engine_opportunities(w.led)[(BTC, r["decision_ts"], side)]["status"] == "unresolved"
    n = len(w.k.log)
    again = decide(w, side=side)
    assert again.reason == "pilot_stopped:fault" and len(w.k.log) == n                  # nothing sent, nothing even asked
    assert w.session.engine.reconcile() == [r["intent_id"]]                             # still behind: still unresolved
    assert row(w)["status"] == L.ACKED and D(row(w)["charged"]) == D(r["reserved"])
    w.k.caught_up()
    n = len(w.k.log)
    assert w.session.engine.reconcile() == []
    r = row(w)
    assert (r["status"], D(r["filled_count"]), D(r["actual_cost"]), D(r["actual_fee"])) == (L.FILLED, D(1), D("0.50"), D("0.02"))
    assert D(r["charged"]) == D("0.52") == spent_at_the_venue(w)
    assert {who for who, *_ in w.signed(n)} == {"data"} and len(posts(w)) == 1          # read-only, and one order in all
    assert w.led.halted()                                                               # the halt stays: clearing it is the owner's


def test_without_the_answers_count_a_read_behind_the_fill_would_have_been_a_final_zero_fill(tmp_path):
    """The reason the answer's count is kept. The order filled; the reads show it terminal with nothing filled and list
    no fill. An answer that reports no count leaves nothing to hold against them: the order is settled as a zero fill
    and its reservation is released, which is wrong. With the count the answer does report (the test above), it is not.
    What then catches this case is the position: once the reads show the fill, the next order is refused and the ledger
    halts. This is the limit of the guarantee, and it is live-only: how far the read host can be behind is not
    documented."""
    w = armed(tmp_path, asks=[(D("0.50"), D("10"))])
    w.k.answer_fill = False                                                             # the answer reports no filled count
    w.k.lag_new_orders = {"order_stale": True, "fills_hidden": True}
    out = decide(w)
    r = row(w)
    assert w.led.acknowledged_fill(r["intent_id"]) is None
    assert out.status == L.ZERO_FILL and D(r["charged"]) == 0 and not w.led.halted()    # wrong, and nothing local can tell
    assert spent_at_the_venue(w) == D("0.52")                                           # the account did pay
    w.k.lag_new_orders = None
    w.k.caught_up()
    n = len(posts(w))
    nxt = decide(w)
    assert nxt.status == "BLOCKED" and nxt.reason.startswith("external_activity_or_drift: position on") and len(posts(w)) == n
    assert "position" in w.led.halted() and w.session.stopped == "fault"


def test_a_fill_the_answer_reported_and_the_records_never_show_is_never_final_by_itself(tmp_path):
    """The answer never establishes a fill, and it is never thrown away: the order is neither FILLED nor a zero fill.
    It stays unresolved with its reservation held, for the owner to settle with the exchange's own records."""
    w = armed(tmp_path)                                                                 # nothing on offer: nothing fills
    w.k.answer_fill = "1.00"                                                            # and yet the answer says one did
    out = decide(w)
    r = row(w)
    assert out.status == L.ACKED and D(r["charged"]) == D(r["reserved"]) and w.led.halted()
    assert w.session.engine.reconcile() == [r["intent_id"]] and row(w)["status"] == L.ACKED and not w.led.fills()
    notes = journal(w, "records_behind_the_acknowledgment")
    assert notes and all((x["acknowledged"], x["recorded"], x["order_status"]) == ("1.00", "0", "canceled") for x in notes)
    assert len(posts(w)) == 1 and spent_at_the_venue(w) == 0


@pytest.mark.parametrize("raw,want", [
    ({"fill_count": "1.00"}, D(1)), ({"fill_count": "0.40"}, D("0.40")), ({"fill_count": "0.00"}, D(0)), ({"fill_count": 1}, D(1)),
    ({"fill_count_fp": "0.40"}, D("0.40")), ({"fill_count": None, "fill_count_fp": "1.00"}, D(1)),
    ({"fill_count": "2.00"}, None), ({"fill_count": "-0.01"}, None), ({"fill_count": "NaN"}, None), ({"fill_count": "Infinity"}, None),
    ({"fill_count": "one"}, None), ({"fill_count": True}, None), ({"fill_count": 1.0}, None), ({"fill_count": ["1"]}, None),
    ({}, None), (None, None), ("1.00", None),
])
def test_the_answers_count_is_used_only_when_it_is_a_count_this_order_could_have(raw, want):
    assert acknowledged_fill(raw, D(1)) == want


def test_an_answer_whose_count_cannot_be_this_orders_is_not_used(tmp_path):
    w = armed(tmp_path)                                                                 # nothing on offer
    w.k.answer_fill = "100"                                                             # not a count of a one-contract order
    out = decide(w)
    assert out.status == L.ZERO_FILL and w.led.acknowledged_fill(row(w)["intent_id"]) is None and not w.led.halted()


# ------------------------------------------------------------------------------------------------ a lost acknowledgment
@pytest.mark.parametrize("side", ["yes", "no"])
def test_a_lost_acknowledgment_of_a_partial_fill_is_never_resent_and_is_found_by_its_client_id(tmp_path, side):
    level = [(D("0.50"), D("0.40"))]
    w = armed(tmp_path, asks=level if side == "yes" else (), bids=level if side == "no" else ())
    w.k.lose_ack_after_create = True
    out = decide(w, side=side)
    r = row(w)
    assert out.status == L.UNKNOWN and r["order_id"] is None and "ambiguous submit" in w.led.halted()
    assert D(r["charged"]) == D(r["reserved"]) and w.led.acknowledged_fill(r["intent_id"]) is None
    w.k.lose_ack_after_create = False
    n = len(w.k.log)
    assert decide(w, side=side).reason == "pilot_stopped:fault" and len(w.k.log) == n     # never resent, not even with the same id
    [oid] = [o["order_id"] for o in w.k.orders if o["client_order_id"] == r["client_order_id"]]
    w.k.lag[oid] = {"order_404": 1}                                                      # the search does not list it yet
    assert w.session.engine.reconcile() == [r["intent_id"]]
    assert row(w)["status"] == L.UNKNOWN and D(row(w)["charged"]) == D(r["reserved"])    # not finding it is never "unsent"
    assert w.session.engine.reconcile() == []                                           # listed now
    r = row(w)
    assert (r["status"], r["order_id"], D(r["filled_count"]), D(r["actual_cost"]), D(r["actual_fee"])) == (L.PARTIAL, oid, D("0.40"), D("0.20"), D("0.01"))
    assert D(r["charged"]) == D("0.21") == spent_at_the_venue(w) and len(posts(w)) == 1
    assert {who for who, *_ in w.signed(n)} == {"data"}


# ------------------------------------------------------------------------------------------------ the caps, both sides
def test_the_cap_counts_cost_and_fees_of_both_sides_and_is_never_passed(tmp_path):
    """One contract a second, alternating sides, until the $5 cap refuses the next: every order's reservation (its limit
    plus the fee ceiling) fits under the cap before it is sent, and what was paid on both sides is what is charged."""
    w = armed(tmp_path, asks=[(D("0.50"), D("100"))], bids=[(D("0.48"), D("100"))])
    outs = []
    for i in range(12):
        outs.append(decide(w, side="yes" if i % 2 == 0 else "no"))
        if outs[-1].status == "BLOCKED":
            break
    assert outs[-1].status == "BLOCKED" and outs[-1].reason.startswith("cap: cap exceeded") and w.session.stopped == "cap"
    sent = [o for o in outs if o.status == L.FILLED]
    assert len(sent) == len(posts(w)) == len(w.led.intents()) and len(sent) >= 2
    assert charged(w) == spent_at_the_venue(w) <= pilot.PILOT_TOTAL_CAP == D("5.00")
    assert charged(w) + D(row(w)["reserved"]) > D("5.00")                               # the next one's reservation would not have fitted
    assert len({f["fill_id"] for f in w.led.fills()}) == len(w.led.fills()) == len(sent)
    assert decide(w).reason == "pilot_stopped:cap" and len(posts(w)) == len(sent)       # stopped for good: no rearm
