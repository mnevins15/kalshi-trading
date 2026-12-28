"""`kt pilot recover` against random pilots (offline, the strict stand-in exchange, a fixed seed).

An independent review found an accounting fault in the recovery that its hand-written tests had missed: a contract that
filled and lost could end as a zero fill with a P&L of $0. Here the stand-in's own fills judge every answer. Up to five
orders on both sides, some with their answer lost or without a count, records that lag in every way the stand-in knows
(two of them: only an order's first fill shows, in every list alike; its last fill shows no fee), any time from the last
order to ten hours later, settled yes, no or not yet, with either shape of the settlement's counts and of its fee, and
each order's own fee total up to $0.0001 away from its fills' fees, as rounding may leave it. Half of the pilots fill in
many small pieces and pay by the documented fee mechanics of a direct member, so that some pieces rightly cost nothing.
The rules, without any exception:

  1  no order is offered as final, or called final, at another figure than its true one, by the engine or by the
     recovery, whatever the records show;
  2  a net P&L, whenever one is stated, is the true one;
  3  once every record is visible, one apply makes every order final at its true figures, except where nothing proves
     them: its own answer is lost, less than all of it filled, and the market has not settled, or orders of both sides
     are in that state. That one keeps its whole reservation, no P&L is stated, and Kalshi's written statement of the
     true count ends it.
"""
import random
from decimal import Decimal as D

from kalshi_trading import engine, finality as F, ledger as L, reconcile
from kalshi_trading.modes import pilot_recovery as pr
from test_pilot_recovery import BTC, CLOSE, MINUTE, apply, decide, gone, inspect, ledger, says, started

LAGS = (None, None, {"order_404": True}, {"fills_hidden": True}, {"order_404": True, "fills_hidden": True},
        {"order_stale": True, "fills_hidden": True}, {"first_fill_only": True})
LATE_FEES = (None, None, None, {"fee_late": True}, {"fee_late": True, "total_late": True})
PILOTS = 550


def _side(f):
    return f.get("outcome_side") or f["side"]


def _true(w, order_id) -> tuple:
    mine = [f for f in w.k.fills if f["order_id"] == order_id]
    return sum((D(f["count_fp"]) for f in mine), D(0)), sum((D(f["fee_cost"]) for f in mine), D(0))


def _true_pnl(w, result):
    held = {s: sum((D(f["count_fp"]) for f in w.k.fills if _side(f) == s), D(0)) for s in ("yes", "no")}
    paired = min(held.values())
    paid = sum((D(f["count_fp"]) * D(f[f"{_side(f)}_price_dollars"]) + D(f["fee_cost"]) for f in w.k.fills), D(0))
    return paired + held[result] - paired - paid


def _pilot(tmp_path, rnd):
    small = rnd.random() < 0.5
    counts = ("0.01", "0.02", "0.05", "0.40", "0.99") if small else ("0.30", "0.60", "1", "1.40", "5")

    def book(*prices):
        return [(D(p), D(rnd.choice(counts))) for p in prices] if rnd.random() < 0.85 else []
    asks, bids = (("0.10", "0.11", "0.12", "0.13", "0.15", "0.50"), ("0.90", "0.89", "0.88", "0.87", "0.85", "0.50")) if small else (
        ("0.50", "0.52"), ("0.48", "0.46"))
    w = started(tmp_path, asks=book(*asks), bids=book(*bids))
    w.k.consume_depth, w.k.total_off = True, D(rnd.choice((0, rnd.randint(-99, 99)))) / 1_000_000
    w.k.fee_unit = F.FEE_UNIT if small else None
    late_fees = rnd.random() < 0.35                                                 # a pilot whose records lack only a fee
    for _ in range(rnd.randint(1, 5)):
        w.k.lag_new_orders = dict(rnd.choice(LATE_FEES if late_fees else LAGS) or {}) or None
        w.k.answer_fill, w.k.lose_ack_after_create = (None, False) if late_fees else (rnd.choice((None, None, False)), rnd.random() < 0.35)
        decide(w, side=rnd.choice(("yes", "no")))
        if w.led.halted() or w.led.unresolved():
            break
    return gone(w, minutes=rnd.choice((0, 5, 11, 14, 20, 60, 90, 600)))


def test_random_pilots_are_never_settled_against_what_the_exchange_really_did(tmp_path, monkeypatch):
    monkeypatch.setattr(engine.time, "sleep", lambda s: None)                    # the engine's pause between its closing reads
    rnd = random.Random(20261228)
    seen = dict(final=0, open=0, pnl=0, whole=0, unproven=0, by_settlement=0, answered=0, held_by_its_answer=0, first_fill_only=0,
                fee_late=0, fee_late_beside_a_settlement_of_both_sides=0, fee_late_in_small_pieces=0, free_piece=0)
    for n in range(PILOTS):
        w = _pilot(tmp_path / str(n), rnd)
        w.k.settlement_counts, w.k.settlement_fees = rnd.choice(("gross", "net")), rnd.choice(("all", "position"))
        result = rnd.choice((None, "yes", "no")) if w.clock.t >= CLOSE else None
        if result:
            w.k.settled[BTC] = result
        orders = {o["client_order_id"]: o["order_id"] for o in w.k.orders}
        p = inspect(w)
        text = f"pilot {n}\n{pr.render(p)}"

        def true(r):
            return _true(w, orders[r["client_order_id"]]) if r["client_order_id"] in orders else (D(0), D(0))
        for r in ledger(w).intents():
            assert r["status"] not in L.TERMINAL or (D(r["filled_count"]), D(r["actual_fee"])) == true(r), text        # what the engine closed
            told = ledger(w).acknowledged_fill(r["intent_id"])
            seen["answered"] += told is not None
            seen["held_by_its_answer"] += told is not None and r["status"] not in L.TERMINAL
            seen["first_fill_only"] += (w.k.lag.get(orders.get(r["client_order_id"])) or {}).get("first_fill_only") is True and true(r)[0] == D(r["count"])
        late = sum(1 for f in w.k.fills if w.k._listed_fill(f)["fee_cost"] != f["fee_cost"])
        seen["fee_late"] += bool(late)
        seen["fee_late_in_small_pieces"] += bool(late and w.k.fee_unit)
        seen["free_piece"] += any(not D(f["fee_cost"]) for f in w.k.fills)
        seen["fee_late_beside_a_settlement_of_both_sides"] += bool(late and result and len({_side(f) for f in w.k.fills}) == 2)
        for i in p.items:
            end = i.after if i.after and i.after["status"] in L.TERMINAL else i.row if i.verdict == pr.AGREES else None
            if end is None:
                seen["open"] += 1
                continue
            assert (D(end["filled_count"]), D(end["actual_fee"])) == true(i.row), text
            seen["final"] += 1
        for m in p.market.values():
            if m["net_pnl"] is not None:
                seen["pnl"] += 1
                assert m["net_pnl"] == _true_pnl(w, result), text
        if p.code and rnd.random() < 0.5:
            apply(w, p)
        w.k.caught_up()
        w.k.lag_new_orders = None
        w.clock.t = max(w.clock.t, CLOSE + 61 * MINUTE)
        if result is None and rnd.random() < 0.7:
            result = w.k.settled[BTC] = rnd.choice(("yes", "no"))
        p = inspect(w)
        if p.code:
            apply(w, p)
            p = inspect(w)
        text = f"pilot {n}, every record visible\n{pr.render(p)}"
        led = ledger(w)
        loose = [r for r in led.intents() if led.acknowledged_fill(r["intent_id"]) is None and true(r)[0] < D(r["count"])]
        proven = bool(result and w.k.fills) and len({r["side"] for r in loose}) == 1
        assert not (p.code or p.conflicts or p.incomplete), text
        assert {r["intent_id"] for r in led.unresolved()} == (set() if proven else {r["intent_id"] for r in loose}), text
        seen["by_settlement"] += proven
        if led.unresolved():
            seen["unproven"] += 1
            assert all(D(r["charged"]) == D(r["reserved"]) for r in led.unresolved()) and p.market["before"]["net_pnl"] is None, text
            assert reconcile.ticker_economics(led, BTC)["net_pnl"] is None, text
            for r in led.unresolved():
                says(w, r["intent_id"], str(true(r)[0]))
            apply(w, inspect(w))
            text = f"pilot {n}, with Kalshi's statement\n{pr.render(inspect(w))}"
            led.close()
            led = ledger(w)
        for r in led.intents():
            assert r["status"] in L.TERMINAL and (D(r["filled_count"]), D(r["actual_fee"])) == true(r), text
        if result and w.k.fills:
            seen["whole"] += 1
            assert reconcile.ticker_economics(led, BTC)["net_pnl"] == _true_pnl(w, result), text
        led.close()
    assert min(seen.values()) > 5, seen                                          # the seed reaches every case the rules are about
