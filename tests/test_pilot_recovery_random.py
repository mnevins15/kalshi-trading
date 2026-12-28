"""`kt pilot recover` against random pilots (offline, the strict stand-in exchange, a fixed seed).

An independent review found an accounting fault in the recovery that its hand-written tests had missed: a contract that
filled and lost could end as a zero fill with a P&L of $0. Here the stand-in's own fills judge every answer. Up to five
orders on both sides, some with their answer lost or without a count, records that lag in every way the stand-in knows,
any time from the last order to ten hours later, settled yes, no or not yet, with either shape of the settlement's
counts. The rules:

  1  no order is offered as final, or called final, at another figure than its true one while anything that was read
     says otherwise (`_nothing_says_so` decides that on its own, from the records, not with the recovery's code);
  2  a net P&L, whenever one is stated, is the true one; there is no exception;
  3  once every record is visible, one apply makes every order the exchange knows final at its true figures, also where
     an earlier run had to believe a zero because nothing could tell it otherwise.
"""
import random
from decimal import Decimal as D

from kalshi_trading import engine, ledger as L, reconcile
from kalshi_trading.modes import pilot_recovery as pr
from test_pilot_recovery import BTC, CLOSE, MINUTE, apply, decide, gone, inspect, ledger, started

LAGS = (None, None, {"order_404": True}, {"fills_hidden": True}, {"order_404": True, "fills_hidden": True},
        {"order_stale": True, "fills_hidden": True})
PILOTS = 400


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


def _nothing_says_so(w, p) -> bool:
    """Could anyone tell from what was read that a fill is missing?"""
    rec, listed, net = p.records, {}, D(0)
    for f in rec.fills.values():
        listed[f.order_id] = listed.get(f.order_id, D(0)) + f.count
        net += f.count if f.side == "yes" else -f.count
    if rec.settlement is not None or rec.position != net or any(o.filled != listed.get(k, D(0)) for k, o in rec.orders.items()):
        return False
    led, shown = ledger(w), {o.client_order_id: o for o in rec.orders.values()}
    for r in led.intents():
        o, told = shown.get(r["client_order_id"]), led.acknowledged_fill(r["intent_id"])
        if told and (o is None or o.filled < told):
            return False
        if o is not None and o.filled < o.count and w.clock.t - r["send_ts"] < 10 * MINUTE:
            return False
    return not (rec.position == 0 and 0 <= w.clock.t - CLOSE < 60 * MINUTE)      # settled away, or never held?


def _pilot(tmp_path, rnd):
    def book(*prices):
        return [(D(p), D(rnd.choice(("0.30", "0.60", "1", "1.40", "5")))) for p in prices] if rnd.random() < 0.85 else []
    w = started(tmp_path, asks=book("0.50", "0.52"), bids=book("0.48", "0.46"))
    w.k.consume_depth = True
    for _ in range(rnd.randint(1, 5)):
        w.k.lag_new_orders = dict(rnd.choice(LAGS) or {}) or None
        w.k.answer_fill, w.k.lose_ack_after_create = rnd.random() < 0.5, rnd.random() < 0.35
        decide(w, side=rnd.choice(("yes", "no")))
        if w.led.halted() or w.led.unresolved():
            break
    return gone(w, minutes=rnd.choice((0, 5, 11, 14, 20, 60, 90, 600)))


def test_random_pilots_are_never_settled_against_what_the_exchange_really_did(tmp_path, monkeypatch):
    monkeypatch.setattr(engine.time, "sleep", lambda s: None)                    # the engine's pause between its closing reads
    rnd, seen = random.Random(20261228), dict(final=0, open=0, pnl=0, believed=0, whole=0)
    for n in range(PILOTS):
        w = _pilot(tmp_path / str(n), rnd)
        w.k.settlement_counts = rnd.choice(("gross", "net"))
        result = rnd.choice((None, "yes", "no")) if w.clock.t >= CLOSE else None
        if result:
            w.k.settled[BTC] = result
        orders = {o["client_order_id"]: o["order_id"] for o in w.k.orders}
        p = inspect(w)
        text = f"pilot {n}\n{pr.render(p)}"
        missing = {f["fill_id"] for f in w.k.fills} - set(p.records.fills)
        excused = bool(missing) and _nothing_says_so(w, p)
        for i in p.items:
            end = i.after if i.after and i.after["status"] in L.TERMINAL else i.row if i.verdict == pr.AGREES else None
            if end is None or (i.verdict == pr.AGREES and p.code is None and pr.exit_code(p)):     # its own record agrees; the report stays open
                seen["open"] += 1
                continue
            true = _true(w, orders[i.row["client_order_id"]]) if i.row["client_order_id"] in orders else (D(0), D(0))
            right = (D(end["filled_count"]), D(end["actual_fee"])) == true
            assert right or excused, text
            seen["final" if right else "believed"] += 1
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
        assert not (p.code or p.conflicts or p.incomplete), text
        led = ledger(w)
        for r in led.intents():
            if r["client_order_id"] in orders:
                assert r["status"] in L.TERMINAL and (D(r["filled_count"]), D(r["actual_fee"])) == _true(w, orders[r["client_order_id"]]), text
        if result and w.k.fills and not led.unresolved():
            seen["whole"] += 1
            assert reconcile.ticker_economics(led, BTC)["net_pnl"] == _true_pnl(w, result), text
        led.close()
    assert min(seen.values()) > 5, seen                                          # the seed reaches every case the rules are about
