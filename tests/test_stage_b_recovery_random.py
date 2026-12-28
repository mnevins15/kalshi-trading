"""`kt prodcheck recover` against random Stage B orders (offline, the strict stand-in exchange, a fixed seed).

The hand-written tests of the recovery had missed that a fill the engine stored while the order was still open was counted
twice against the position, so that a real partial fill could never be settled. Here the stand-in's own fills judge every
result, as in test_pilot_recovery_random.py: one order of one to three contracts, filled whole, in part or not at all, its
answer lost, without a count or whole, and records that lag in every way the stand-in knows (its last fill without its fee
is one) and change between the runs of the recovery, and between what the owner read and what the apply reads, live or
archived, before or after the settlement. The order's own fee total is up to $0.0001 away from its fills' fees, as
rounding may leave it. Half of the orders fill in many small pieces and pay by the documented fee mechanics of a direct
member, so that some pieces rightly cost nothing. The rules, without any exception:

  1  the record is never final at another figure than the true one, by the engine or by the recovery;
  2  an order that stays open keeps its whole reservation, and an apply that is refused changes nothing;
  3  once every record is visible, one recovery makes it final at the true figures, except where nothing proves them: its
     own answer is lost, less than all of it filled, and no settlement shows what was held. That one stays open until
     Kalshi's written statement of the true count;
  4  a proof stands for a real fill only, never for a partial one on a statement; the record stays halted for the owner's
     review, and no second order is made."""
import datetime as dt
import random
from decimal import Decimal as D
from types import SimpleNamespace

from kalshi_trading import engine, finality as F, ledger as L, resolution, stage_b_record as sbr
from kalshi_trading.modes import stage_b_recovery as rec
from test_execution_binding import World

LAGS = (None, {"order_stale": True, "fills_hidden": True}, {"fills_hidden": True}, {"fills_hidden": 1}, {"fills_hidden": 2}, {"order_stale": True},
        {"order_stale": 2}, {"order_stale": 1, "fills_hidden": 1}, {"order_404": True}, {"order_404": True, "fills_hidden": True},
        {"first_fill_only": True}, {"first_fill_only": 1}, {"fee_late": True}, {"fee_late": True, "total_late": True})
MINUTE, ATTEMPTS = 60_000, 300


def _true(w) -> tuple:
    return tuple(sum((x(f) for f in w.k.fills), D(0)) for x in (
        lambda f: D(f["count_fp"]), lambda f: D(f["count_fp"]) * D(f["yes_price_dollars"]), lambda f: D(f["fee_cost"])))


def _booked(r) -> tuple:
    return D(r["filled_count"]), D(r["actual_cost"]), D(r["actual_fee"])


def _attempt(tmp_path, rnd):
    """Stage A, a preview and the one order, as the operator makes them."""
    w = World(tmp_path)
    small = rnd.random() < 0.5
    prices = (("0.05", "0.07", "0.08", "0.10", "0.11", "0.12") if small else ("0.10", "0.11", "0.12")[:rnd.randint(1, 3)]) if rnd.random() < 0.85 else ()
    counts = ("0.01", "0.02", "0.05", "0.40", "0.99", "2") if small else ("0.30", "0.40", "0.60", "1", "2", "5")
    w.k.asks[w.T], w.k.fee_unit = [(D(p), D(rnd.choice(counts))) for p in prices], F.FEE_UNIT if small else None
    w.k.partial_status, w.k.page = rnd.choice(("executed", "canceled")), rnd.choice((0, 0, 1))
    w.k.total_off = D(rnd.choice((0, rnd.randint(-99, 99)))) / 1_000_000
    assert w.stage_a()["passed"]
    p = w.preview(count=rnd.choice(("1", "2", "3")))
    w.k.lag_new_orders = dict(rnd.choice(LAGS) or {}) or None
    w.k.answer_fill, w.k.lose_ack_after_create = rnd.choice((None, None, False)), rnd.random() < 0.5
    w.execute(p)
    return w


def _recover(w, between=lambda: None) -> tuple[str, bool]:
    """The owner's two steps; `between` them the exchange's records may change. (what it said, whether it was refused)"""
    look = rec.inspect(w.api.data, w.led)
    if look.code is None:
        return look.note, False
    between()
    before = sbr.digest(w.led)
    try:
        rec.apply(w.api.data, w.led, plan=look.code, by="The Owner")
    except rec.Refused as e:
        assert sbr.digest(w.led) == before
        return str(e), True
    return look.note, False


def _says(w, filled) -> None:
    [r] = w.led.intents()
    given = dict(filled=str(filled), answered_at=dt.datetime.fromtimestamp(w.clock.t / 1000, dt.timezone.utc).isoformat(), account=w.api.account,
                 statement=f"Kalshi support, made-up ticket 4711, on order {r['client_order_id']}: {filled} contracts of it were filled.")
    plan = resolution.propose(w.led, w.api, r["intent_id"], **given)["plan"]
    resolution.record(w.led, w.api, r["intent_id"], plan=plan, by="The Owner", **given)


def test_random_stage_b_orders_are_never_settled_against_what_the_exchange_really_did(tmp_path, monkeypatch):
    monkeypatch.setattr(engine, "time", SimpleNamespace(sleep=lambda s: None))    # the engine's pause between its closing reads
    rnd = random.Random(20261228)
    seen = dict(by_the_engine=0, whole=0, partial=0, nothing=0, waited=0, proofs=0, refused=0, unproven=0, by_settlement=0,
                fee_late=0, fee_late_in_small_pieces=0, free_piece=0)
    for n in range(ATTEMPTS):
        w = _attempt(tmp_path / str(n), rnd)
        [row], true = w.led.intents(), _true(w)
        [order] = w.k.orders
        told, final = w.led.acknowledged_fill(row["intent_id"]), row["status"] in L.TERMINAL
        where = f"attempt {n}, lag {w.k.lag_new_orders}, answer {told}, true {true}"
        assert not w.led.fills() or final, where                                 # fills are stored with the final outcome, and not before
        late = any(w.k._listed_fill(f)["fee_cost"] != f["fee_cost"] for f in w.k.fills)
        for what, is_so in (("fee_late", late), ("fee_late_in_small_pieces", late and w.k.fee_unit), ("free_piece", any(not D(f["fee_cost"]) for f in w.k.fills))):
            seen[what] += bool(is_so)
        if final:                                                                # settled by the engine's own reads, right after the order
            seen["by_the_engine"] += 1
            assert _booked(row) == true, where

        def another_reading():                                                   # more of the order is visible, or less
            w.k.lag[order["order_id"]] = dict(rnd.choice(LAGS) or {})
        for _ in range(rnd.randint(1, 4)):
            if final:
                break
            w.clock.t += rnd.choice((0, 1, 6, 11, 30, 60 * 24 * 40)) * MINUTE
            if rnd.random() < 0.3 and not w.k.settled:
                w.k.settled[w.T] = rnd.choice(("yes", "no"))
            if rnd.random() < 0.2:
                w.k.archived[order["order_id"]] = rnd.choice(("archive", "both"))
            if rnd.random() < 0.5:
                another_reading()
            lag = dict(w.k.lag.get(order["order_id"], {}))
            out, refused = _recover(w, another_reading if rnd.random() < 0.3 else lambda: None)
            [r], where = w.led.intents(), f"attempt {n}, lag {lag}, answer {told}, true {true}, settled {w.k.settled}: {out}"
            seen["refused"] += refused
            final = r["status"] in L.TERMINAL
            if final:
                assert _booked(r) == true, where
            else:
                seen["waited"] += 1
                assert D(r["charged"]) == D(r["reserved"]) and not w.led.fills() and rec.proof(w.led) is None, where
        w.k.caught_up()
        w.clock.t += 11 * MINUTE
        out, _ = _recover(w)
        [r] = w.led.intents()
        loose = told is None and true[0] < D(r["count"])
        if loose and not (w.k.settled and true[0]):
            seen["unproven"] += 1
            assert r["status"] not in L.TERMINAL and D(r["charged"]) == D(r["reserved"]) and "this proves nothing yet" in out, f"attempt {n}: {out}"
            _says(w, true[0])
            out, _ = _recover(w)
            [r] = w.led.intents()
            assert rec.proof(w.led) is None, f"attempt {n}: {out}"
        elif loose:
            seen["by_settlement"] += 1
        charged = true[1] + true[2] + (max(w.k.total_off, 0) if true[0] else 0)      # the larger of the two fee figures
        assert r["status"] in L.TERMINAL and _booked(r) == true and D(r["charged"]) == charged, f"attempt {n}, true {true}: {out}"
        seen["nothing" if not true[0] else "whole" if true[0] == D(r["count"]) else "partial"] += 1
        proof = rec.proof(w.led)
        seen["proofs"] += bool(proof)
        assert (D(proof["position"]) == true[0] > 0) if proof else (not true[0] or w.k.settled or loose or row["status"] in L.TERMINAL), f"attempt {n}: {out}"
        assert w.led.halted() or row["status"] in L.TERMINAL, f"attempt {n}"
        assert [m for _k, m, *_ in w.k.log].count("POST") == 1
        w.led.close()
    assert min(seen.values()) > 5, seen                                          # the seed reaches every case the rules are about
