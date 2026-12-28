"""`kt prodcheck recover` against random Stage B orders (offline, the strict stand-in exchange, a fixed seed).

The hand-written tests of the recovery had missed that a fill the engine stored while the order was still open was counted
twice against the position, so that a real partial fill could never be settled. Here the stand-in's own fills judge every
result, as in test_pilot_recovery_random.py: one order of one to three contracts, filled whole, in part or not at all, its
answer lost, without a count or whole, and records that lag in every way the stand-in knows and change between the runs
of the recovery, live or archived, before or after the settlement. The rules:

  1  the record is never final at another figure than the true one while anything that was read says otherwise. What is
     left is the documented limit: the order's own record, the list of fills and the position all miss the fill, no
     settlement is listed and the order's answer gave no count (`_nothing_says_so`);
  2  an order that stays open keeps its whole reservation;
  3  once every record is visible and ten minutes have passed, one recovery makes it final at the true figures;
  4  a proof stands for a real fill only, the record stays halted for the owner's review, and no second order is made."""
import random
from decimal import Decimal as D
from types import SimpleNamespace

from kalshi_trading import engine, ledger as L
from kalshi_trading.modes import stage_b_recovery as rec
from test_execution_binding import World

LAGS = (None, {"order_stale": True, "fills_hidden": True}, {"fills_hidden": True}, {"fills_hidden": 1}, {"fills_hidden": 2}, {"order_stale": True},
        {"order_stale": 2}, {"order_stale": 1, "fills_hidden": 1}, {"order_404": True}, {"order_404": True, "fills_hidden": True})
MINUTE, ATTEMPTS = 60_000, 250


def _true(w) -> tuple:
    return tuple(sum((x(f) for f in w.k.fills), D(0)) for x in (
        lambda f: D(f["count_fp"]), lambda f: D(f["count_fp"]) * D(f["yes_price_dollars"]), lambda f: D(f["fee_cost"])))


def _booked(r) -> tuple:
    return D(r["filled_count"]), D(r["actual_cost"]), D(r["actual_fee"])


def _attempt(tmp_path, rnd):
    """Stage A, a preview and the one order, as the operator makes them."""
    w = World(tmp_path)
    prices = ("0.10", "0.11", "0.12")[:rnd.randint(1, 3)] if rnd.random() < 0.85 else ()
    w.k.asks[w.T] = [(D(p), D(rnd.choice(("0.30", "0.40", "0.60", "1", "2", "5")))) for p in prices]
    w.k.partial_status, w.k.page = rnd.choice(("executed", "canceled")), rnd.choice((0, 0, 1))
    assert w.stage_a()["passed"]
    p = w.preview(count=rnd.choice(("1", "2", "3")))
    w.k.lag_new_orders = dict(rnd.choice(LAGS) or {}) or None
    w.k.answer_fill, w.k.lose_ack_after_create = rnd.choice((None, None, False)), rnd.random() < 0.5
    w.execute(p)
    return w


def _nothing_says_so(w, lag, told) -> bool:
    return bool(lag.get("order_stale") and lag.get("fills_hidden")) and not (w.k.settled or w.k.archived or told)


def test_random_stage_b_orders_are_never_settled_against_what_the_exchange_really_did(tmp_path, monkeypatch):
    monkeypatch.setattr(engine, "time", SimpleNamespace(sleep=lambda s: None))    # the engine's pause between its closing reads
    rnd = random.Random(20261228)
    seen = dict(by_the_engine=0, whole=0, partial=0, nothing=0, waited=0, proofs=0, stored_while_open=0, believed=0)
    for n in range(ATTEMPTS):
        w = _attempt(tmp_path / str(n), rnd)
        [row], true = w.led.intents(), _true(w)
        [order] = w.k.orders
        lag, told, final = dict(w.k.lag_new_orders or {}), w.led.acknowledged_fill(row["intent_id"]), row["status"] in L.TERMINAL
        where = f"attempt {n}, lag {lag}, answer {told}, true {true}"
        if final:                                                                # settled by the engine's own reads, right after the order
            seen["by_the_engine"] += 1
        seen["stored_while_open"] += bool(w.led.fills()) and not final
        for _ in range(rnd.randint(1, 4)):
            if final:
                break
            w.clock.t += rnd.choice((0, 1, 6, 11, 30)) * MINUTE
            if rnd.random() < 0.3 and not w.k.settled:
                w.k.settled[w.T] = rnd.choice(("yes", "no"))
            if rnd.random() < 0.2:
                w.k.archived[order["order_id"]] = rnd.choice(("archive", "both"))
            if rnd.random() < 0.5:                                               # another reading: more of it is visible, or less
                w.k.lag[order["order_id"]] = dict(rnd.choice(LAGS) or {})
            lag = dict(w.k.lag.get(order["order_id"], {}))
            out = rec.recover(w.api.data, w.led)
            [r], where = w.led.intents(), f"attempt {n}, lag {lag}, answer {told}, true {true}, settled {w.k.settled}: {out}"
            final = r["status"] in L.TERMINAL
            if not final:
                seen["waited"] += 1
                assert D(r["charged"]) == D(r["reserved"]), where
        [r] = w.led.intents()
        if final and _booked(r) != true:
            assert r["status"] == L.ZERO_FILL and _nothing_says_so(w, lag, told), where
            seen["believed"] += 1
            w.led.close()
            continue
        w.k.caught_up()
        w.clock.t += 11 * MINUTE
        out = rec.recover(w.api.data, w.led)
        [r] = w.led.intents()
        assert r["status"] in L.TERMINAL and _booked(r) == true and D(r["charged"]) == true[1] + true[2], f"attempt {n}, true {true}: {out}"
        seen["nothing" if not true[0] else "whole" if true[0] == D(r["count"]) else "partial"] += 1
        proof = rec.proof(w.led)
        seen["proofs"] += bool(proof)
        assert (D(proof["position"]) == true[0] > 0) if proof else (not true[0] or w.k.settled or row["status"] in L.TERMINAL), f"attempt {n}: {out}"
        assert w.led.halted() or row["status"] in L.TERMINAL, f"attempt {n}"
        assert [m for _k, m, *_ in w.k.log].count("POST") == 1
        w.led.close()
    assert min(seen.values()) > 5, seen                                          # the seed reaches every case the rules are about
