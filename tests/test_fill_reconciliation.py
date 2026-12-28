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
    No zero fill is concluded, the reservation is held, the ledger halts and nothing further is sent. The engine never
    reads such an order again: the owner's recovery does (test_pilot_recovery.py);
  - the order's own answer never ESTABLISHES a fill, and what it reported is never thrown away either; without it nothing
    less than a whole fill is final;
  - a lost acknowledgment: one submission, never resent, and nothing settled in this process, whatever is listed;
  - nothing is sent or charged twice: the ledger's charges equal what left the venue's balance."""
import json
from decimal import Decimal as D

import pytest

from kalshi_trading import finality as F, ledger as L, measure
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
    assert w.session.engine.check_account(BTC) == "" and w.session.engine.unsettled() == [] and not w.led.halted()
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
    assert charged(w) == spent_at_the_venue(w) and w.session.engine.unsettled() == [] and not w.led.halted()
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
def test_reads_behind_the_order_are_never_final_and_the_engine_settles_nothing_later(tmp_path, how, side):
    """The order filled. Each of the three reads after its answer is behind it. The order stays unresolved: not a zero
    fill, its whole reservation held, no fill stored, the ledger halted, the pilot stopped and nothing further sent. The
    engine does not come back to it, also not once the records have caught up; the owner's recovery settles it then."""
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
    w.k.caught_up()                                                                     # the records are whole now
    was = dict(row(w))
    assert w.session.engine.unsettled() == [r["intent_id"]] and dict(row(w)) == was      # listed as open: nothing asked, nothing changed
    assert len(w.k.log) == n and len(posts(w)) == 1 and not w.led.fills() and w.led.halted()


@pytest.mark.parametrize("asks", [10, D("0.40"), 0])
@pytest.mark.parametrize("behind", [True, False])
def test_without_the_answers_count_only_a_whole_fill_is_final(tmp_path, asks, behind):
    """An answer that reports no count leaves nothing to hold the records against: ended with nothing filled may be
    true, or an earlier state of an order that filled. The two read the same, so neither is settled here. (Until this
    version the engine closed both as zero fills and released the reservation.) A whole fill needs no answer."""
    w = armed(tmp_path, asks=[(D("0.50"), D(asks))] if asks else ())
    w.k.answer_fill = False                                                             # the answer reports no filled count
    w.k.lag_new_orders = {"order_stale": True, "fills_hidden": True} if behind else None
    out = decide(w)
    r = row(w)
    assert w.led.acknowledged_fill(r["intent_id"]) is None
    if asks == 10 and not behind:
        assert out.status == L.FILLED and D(r["charged"]) == D("0.52") == spent_at_the_venue(w) and not w.led.halted()
        return
    assert out.status == L.ACKED and D(r["charged"]) == D(r["reserved"]) and not w.led.fills() and "not reconciled" in w.led.halted()
    notes = journal(w, "order_not_final_yet")
    assert len(notes) == 3 and all(x["acknowledged"] is None and "its own answer to the order is not on record" in x["why"] for x in notes)
    assert decide(w).reason == "pilot_stopped:fault" and len(posts(w)) == 1


def test_a_fee_the_fills_do_not_show_yet_keeps_the_order_open(tmp_path):
    """The answer and the records agree on the count, and the fill shows no fee although the rule expects one."""
    w = armed(tmp_path, asks=[(D("0.50"), D("10"))])
    w.k.view = lambda path, rows: [dict(r, fee_cost="0.0000") for r in rows] if path.endswith("/fills") else rows
    out = decide(w)
    r = row(w)
    assert out.status == L.ACKED and D(r["charged"]) == D(r["reserved"]) and w.led.halted()
    assert "the fee may not be on record yet" in journal(w, "order_not_final_yet")[-1]["why"]


def test_a_fill_the_answer_reported_and_the_records_never_show_is_never_final_by_itself(tmp_path):
    """The answer never establishes a fill, and it is never thrown away: the order is neither FILLED nor a zero fill.
    It stays unresolved with its reservation held, for the owner to settle with the exchange's own records."""
    w = armed(tmp_path)                                                                 # nothing on offer: nothing fills
    w.k.answer_fill = "1.00"                                                            # and yet the answer says one did
    out = decide(w)
    r = row(w)
    assert out.status == L.ACKED and D(r["charged"]) == D(r["reserved"]) and w.led.halted()
    assert w.session.engine.unsettled() == [r["intent_id"]] and row(w)["status"] == L.ACKED and not w.led.fills()
    notes = journal(w, "records_behind_the_acknowledgment")
    assert notes and all((x["acknowledged"], x["recorded"], x["order_status"]) == ("1.00", "0", "canceled") for x in notes)
    assert len(posts(w)) == 1 and spent_at_the_venue(w) == 0


@pytest.mark.parametrize("raw,want", [
    ({"fill_count": "1.00"}, D(1)), ({"fill_count": "0.40"}, D("0.40")), ({"fill_count": "0.00"}, D(0)), ({"fill_count": 1}, D(1)),
    ({"fill_count_fp": "0.40"}, D("0.40")), ({"fill_count": None, "fill_count_fp": "1.00"}, D(1)), ({"fill_count": "1", "fill_count_fp": "1.00"}, D(1)),
    ({"fill_count": "2.00"}, None), ({"fill_count": "-0.01"}, None), ({"fill_count": "NaN"}, None), ({"fill_count": "Infinity"}, None),
    ({"fill_count": "one"}, None), ({"fill_count": True}, None), ({"fill_count": 1.0}, None), ({"fill_count": ["1"]}, None),
    ({"fill_count": "0.00", "fill_count_fp": "1.00"}, None), ({}, None),
])
def test_the_answers_count_is_used_only_when_it_is_a_count_this_order_could_have(raw, want):
    assert acknowledged_fill(dict(raw, remaining_count="0.00"), D(1)) == want


@pytest.mark.parametrize("remaining,used", [
    ({"remaining_count": "0.00"}, True), ({"remaining_count": 0}, True), ({"remaining_count_fp": "0.00"}, True),
    ({"remaining_count": "0", "remaining_count_fp": "0.00"}, True), ({"remaining_count": "1.00"}, False), ({"remaining_count": "0.01"}, False),
    ({"remaining_count": "0.00", "remaining_count_fp": "1.00"}, False), ({"remaining_count": "-1"}, False), ({"remaining_count": "none"}, False),
    ({"remaining_count": None}, False), ({"remaining_count": False}, False), ({}, False),
])
def test_the_answers_count_is_used_only_when_the_answer_says_that_nothing_remains(remaining, used):
    """Documented for an immediate-or-cancel order: `remaining_count` "reflects the final state after unfilled contracts
    are canceled". An answer with contracts still remaining, or without that count, does not say how the order ended."""
    for filled in ("0.00", "0.40", "1.00"):
        assert acknowledged_fill({"fill_count": filled, **remaining}, D(1)) == (D(filled) if used else None)
    assert acknowledged_fill(None, D(1)) is None and acknowledged_fill("1.00", D(1)) is None


def test_an_answer_whose_count_cannot_be_this_orders_is_not_used(tmp_path):
    w = armed(tmp_path)                                                                 # nothing on offer
    w.k.answer_fill = "100"                                                             # not a count of a one-contract order
    out = decide(w)                                                                     # as no answer at all: not final
    assert out.status == L.ACKED and w.led.acknowledged_fill(row(w)["intent_id"]) is None and w.led.halted()


@pytest.mark.parametrize("remaining", ["1.00", None])
def test_an_answer_of_zero_with_contracts_still_remaining_never_closes_the_order(tmp_path, remaining):
    """The answer says 0 filled, but not that the order ended so, and every list read after it is behind a real fill.
    (Until this version only its `fill_count` was read: this closed as a zero fill, and its money was released.)"""
    w = armed(tmp_path, asks=[(D("0.50"), D("10"))])
    w.k.answer_fill, w.k.answer_remaining = "0.00", remaining
    w.k.lag_new_orders = {"order_stale": True, "fills_hidden": True}
    out = decide(w)
    r = row(w)
    assert spent_at_the_venue(w) == D("0.52")                                           # it did fill
    assert out.status == L.ACKED and "not reconciled" in out.reason and D(r["charged"]) == D(r["reserved"]) and w.led.halted()
    assert w.led.acknowledged_fill(r["intent_id"]) is None and not w.led.fills()
    given = {"intent_id": r["intent_id"], "fill_count": "0.00", "fill_count_fp": "0.00"}
    assert journal(w, "answer_without_a_usable_count") == [
        given if remaining is None else dict(given, remaining_count="1.00", remaining_count_fp="1.00")]      # kept as given, to ask Kalshi about
    assert decide(w).reason == "pilot_stopped:fault" and len(posts(w)) == 1


@pytest.mark.parametrize("status,said", [(503, "ExchangeError"), (429, "RateLimited"), ("transport", "")])
@pytest.mark.parametrize("which", ["/portfolio/orders/", "/portfolio/fills"])
def test_a_read_that_fails_after_the_answer_leaves_the_order_open_and_halted_and_asks_nothing_more(tmp_path, which, status, said):
    """The exchange took the order, and the first look at its records fails. It ends as an outcome, with what is known:
    acknowledged, not reconciled, its whole reservation held, everything halted. (Until this version the error itself came
    out here: no receipt was printed, and the ledger was not halted.)"""
    w = armed(tmp_path, asks=[(D("0.50"), D("10"))])
    real, asked = w.k._handle, []

    def handle(kid, method, route, *rest):
        if method == "GET" and which in route:
            asked.append(route)
            if status == "transport":
                raise ConnectionResetError("made up")
            return status, {"error": {"code": "made_up"}}
        return real(kid, method, route, *rest)
    w.k._handle = handle
    out = decide(w)
    r = row(w)
    assert out.status == r["status"] == L.ACKED and "acknowledged, and its records could not be read" in out.reason and said in out.reason
    assert D(r["charged"]) == D(r["reserved"]) and not w.led.fills() and w.led.acknowledged_fill(r["intent_id"]) == 1
    assert w.led.halted().startswith("rate_limited: " if status == 429 else "intent ") and w.session.stopped == "fault" and len(asked) == 1
    n = len(w.k.log)
    assert decide(w).reason == "pilot_stopped:fault" and len(w.k.log) == n and len(posts(w)) == 1


@pytest.mark.parametrize("lag,off,say", [
    ({"fee_late": True}, "0", "a fill of it shows no fee"), ({"fee_late": True, "total_late": True}, "0", "a fill of it shows no fee"),
    (None, "0.0100", "reports fees of 0.0400, its fills 0.0300: a fee may not be on record yet")])
def test_a_fee_of_one_of_two_fills_that_is_not_on_record_yet_keeps_the_order_open(tmp_path, lag, off, say):
    """Two fills make up the whole order, and one of them shows no fee yet, whether the exchange's record of the order says
    so or is behind by as much; or both show one, and the order's record shows more. (Until this version an order whose
    record was behind as well closed, and was charged one fee too little.)"""
    w = armed(tmp_path, asks=[(D("0.50"), D("0.40")), (D("0.52"), D("0.60"))])
    w.k.lag_new_orders, w.k.total_off = lag, D(off)
    out = decide(w)
    r = row(w)
    assert out.status == L.ACKED and D(r["charged"]) == D(r["reserved"]) and w.led.halted() and not w.led.fills()
    assert say in journal(w, "order_not_final_yet")[-1]["why"] and len(posts(w)) == 1


def in_pieces(tmp_path, pieces, make=armed, price="0.50"):
    """A direct member's fees, by the documented mechanics, for one contract that fills at one price in these `pieces`."""
    w = make(tmp_path, asks=[(D(price), D(n)) for n in pieces])
    w.k.fee_unit = F.FEE_UNIT
    return w


def no_fees(w):
    """Every record leaves the fees out, until the test puts the stand-in's own answers back."""
    public = type(w.k)._public.__get__(w.k)
    w.k._public = lambda o: dict(public(o), taker_fees_dollars="0.0000")
    w.k.view = lambda path, rows: [dict(r, **({"fee_cost": "0.0000"} if path.endswith("/fills") else {"taker_fees_dollars": "0.0000"})) for r in rows]


@pytest.mark.parametrize("pieces,late", [(["0.04"] * 25, no_fees), (["1"], no_fees),
                                         (["0.96", "0.04"], lambda w: setattr(w.k, "lag_new_orders", {"fee_late": True, "total_late": True}))])
def test_an_order_filled_far_below_its_limit_waits_for_the_fees_of_its_smallest_fills(tmp_path, pieces, late):
    """One contract with a limit of 0.97, filled at 0.50 for a fee of $0.0175. No record shows any of it yet, or the last
    piece's $0.0007 is missing. (Until this version a piece was measured by its share of the fee at the limit: each of these
    was too small to be waited for, and the order closed without it.)"""
    w = in_pieces(tmp_path, pieces)
    late(w)
    out = decide(w, limit="0.97", fair="0.999")
    r = row(w)
    assert out.status == L.ACKED and D(r["charged"]) == D(r["reserved"]) and w.led.halted() and not w.led.fills() and len(posts(w)) == 1
    assert "a fill of it shows no fee" in journal(w, "order_not_final_yet")[-1]["why"]


@pytest.mark.parametrize("total", [None, "0.007393"])
def test_a_small_fill_that_a_rebate_leaves_without_a_fee_does_not_keep_its_order_open(tmp_path, total):
    """One contract with a limit of 0.20, filled at 0.12 as 0.99 and 0.01. The first is charged 0.0074, rounded up, and that
    covers the $0.000074 of the second, which shows no fee for good; the order's own total may show both before the rounding.
    (Until this version it waited for good, and with that total it was called a contradiction.)"""
    w = in_pieces(tmp_path, ["0.99", "0.01"], price="0.12")
    public = w.k._public
    w.k._public = lambda o: dict(public(o), **({"taker_fees_dollars": total} if total else {}))
    assert decide(w, limit="0.20").status == L.FILLED and not w.led.halted() and not w.led.unresolved()
    r = row(w)
    assert [D(f["fee"]) for f in w.led.fills()] == [D("0.0074"), D(0)] and D(r["charged"]) == D("0.1274") == spent_at_the_venue(w)
    assert w.led.fee_rate(r) == D("0.07") == D(w.led.get_meta(L.FEE_RATE + r["intent_id"]))       # stored with its reservation


@pytest.mark.parametrize("side", ["yes", "no"])
@pytest.mark.parametrize("order,fill", [("0.008925", "0.0090"), ("0.0090", "0.008925"), ("0.0090", "0.0090"), (None, "0.0090")])
def test_a_fee_shown_before_its_rounding_in_one_record_and_after_it_in_the_other_closes_the_order(tmp_path, order, fill, side):
    """One contract at 0.15 costs a fee of 0.008925, and 0.0090 once it is rounded to a direct member's $0.0001. Kalshi does
    not say which of the two the order's record shows, nor which its fill. The fill keeps the fee it shows, and the
    budget is charged the larger. (Until this version a normal fill of such a price stayed open for good.)"""
    w = armed(tmp_path, asks=[(D("0.15"), D("10"))], bids=[(D("0.85"), D("10"))])
    public = w.k._public
    w.k._public = lambda o: dict(public(o), taker_fees_dollars=order)
    w.k.view = lambda path, rows: [dict(r, fee_cost=fill) for r in rows] if path.endswith("/fills") else rows
    assert decide(w, side=side).status == L.FILLED and not w.led.halted() and not w.led.unresolved()
    r = row(w)
    assert (D(r["actual_cost"]), D(r["actual_fee"]), D(r["charged"])) == (D("0.15"), D(fill), D("0.1590"))
    assert [D(f["fee"]) for f in w.led.fills()] == [D(fill)] and len(posts(w)) == 1


# ------------------------------------------------------------------------------------------------ a lost acknowledgment
@pytest.mark.parametrize("side", ["yes", "no"])
@pytest.mark.parametrize("count", ["0.40", "10"])
def test_after_a_lost_acknowledgment_nothing_is_resent_and_nothing_is_settled_here(tmp_path, side, count):
    level = [(D("0.50"), D(count))]
    w = armed(tmp_path, asks=level if side == "yes" else (), bids=level if side == "no" else ())
    w.k.lose_ack_after_create = True
    out = decide(w, side=side)
    r = row(w)
    assert out.status == L.UNKNOWN and r["order_id"] is None and "ambiguous submit" in w.led.halted()
    assert D(r["charged"]) == D(r["reserved"]) and w.led.acknowledged_fill(r["intent_id"]) is None
    w.k.lose_ack_after_create = False
    n = len(w.k.log)
    assert decide(w, side=side).reason == "pilot_stopped:fault" and len(w.k.log) == n     # never resent, not even with the same id
    assert w.session.engine.unsettled() == [r["intent_id"]] and len(w.k.log) == n         # and never read again by this engine
    assert row(w) == r and not w.led.fills() and len(posts(w)) == 1
    assert spent_at_the_venue(w) > 0                                                      # what the account paid is the recovery's to find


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
