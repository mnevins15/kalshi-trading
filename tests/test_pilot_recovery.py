"""`kt pilot recover` (modes/pilot_recovery.py): the pilot's uncertain orders settled from the exchange's records, by a new
process, read-only there. The real client, signatures, order engine and ledger against the strict stand-in for Kalshi
(strict_kalshi.py; the rig is test_pilot_keys.World). Only the exchange is simulated; no credential is real and nothing
leaves the process. The same command across real process boundaries, after the real isolated sender, is in
test_sender_e2e.py, and through the installed wrapper under systemd in tests/systemd/stage_b_operator.sh (crash).

What is shown:
  - the inspection writes nothing anywhere and signs GETs with the data key alone, of the account's own records alone;
  - an apply is a separate step that needs the plan's code and a name, works with the STOP switch set and the ledger
    halted, changes exactly what the inspection showed, once, and keeps every value it replaced;
  - full and partial fills on both sides, found late, by client id or order id, live or archived, one page or many,
    settle at the venue's own cost, fee and quantity; repeating it counts nothing twice;
  - an order is never final on an empty page, a stale or missing record, a failed or limited read, or anything that
    contradicts anything else, however long ago it was sent: it keeps its reservation, and the market's P&L is not stated;
  - less than a whole fill is final only with the order's own answer, Kalshi's written statement about it, or a
    settlement that leaves no room for another fill;
  - an interruption leaves all of it or none of it; two recoveries never both write; a running sender is never disturbed;
  - it has no way to send, change or cancel an order, clear a halt, remove a STOP switch, arm, or touch Stage B."""
import datetime as dt
import fcntl
import json
import os
import signal
import sqlite3
from decimal import Decimal as D

import pytest

from kalshi_trading import cli, finality, kalshi_client as kc, ledger as L, measure, pilot_record, reconcile, resolution
from kalshi_trading.engine import PermitError
from kalshi_trading.exchange import OrderRequest
from kalshi_trading.modes import pilot, pilot_keys, pilot_live, pilot_recovery as pr

from test_fill_reconciliation import BEHIND, POST, armed, decide, in_pieces, no_fees, posts, spent_at_the_venue
from test_pilot_keys import BTC, CLOSE, DATA, DATA2, EXEC, EXEC2

RUN = "pilot-test0001"
MINUTE = 60_000
READS = ["/portfolio/orders", "/historical/orders", "/portfolio/fills", "/historical/fills", "/portfolio/settlements"]


@pytest.fixture(autouse=True)
def _lookback_lifted(monkeypatch):
    """As in test_pilot_keys: these made-up worlds open seconds before their market."""
    from kalshi_trading.strategy_a import lookback
    monkeypatch.setattr(lookback, "REQUIRED", {})


def started(tmp_path, **levels):
    """An armed pilot, with what `pilot.preview` and `pilot.arm` leave in its ledger: the run's own preview (the two keys
    and the account it proved), used, and the armed run. The pilot's record beside the ledger is `World.arm`'s."""
    w = armed(tmp_path, **levels)
    w.state_dir = w.state
    preview = dict(run_id=RUN, ticker=BTC, end_ts=CLOSE, rehearsal=False, key_binding=pilot_keys.shown(w.records(until_ms=CLOSE)))
    args = dict(run_id=RUN, kind=pilot.KIND, preview_hash="made-up", account=w.api.account, env="prod")
    w.led.create_authorization(**args, expires_ts=w.clock() + 5 * MINUTE, preview=preview)
    w.led.consume_authorization(**args)
    w.led.set_meta("pilot_armed", json.dumps(dict(run_id=RUN, ticker=BTC, armed_ts=w.clock(), end_ts=CLOSE, rehearsal=False)))
    return w


def gone(w, minutes=15):
    """The pilot's process is over (its ledger closed, the sender's lock file left behind), the STOP switch is set and
    `minutes` have passed. Whatever reads now is a new process with its own client and its own connection."""
    w.led.close()
    for name in ("STOP", "sender.lock"):
        open(os.path.join(w.state, name), "a").close()
    w.clock.t += minutes * MINUTE
    w.k.lose_ack_after_create = False
    return w


def client(w, data=DATA):
    """The command's own client. The key's id is all it names; `w.client` needs an execution key beside it."""
    return kc.RecoveryClient(w.client(data=data).data)


def inspect(w, **kw):
    return pr.inspect(lambda: client(w, **kw), w.state, clock=w.clock)


def apply(w, plan, by="The Owner", **kw):
    return pr.apply(lambda: client(w, **kw), w.state, plan=plan.code if isinstance(plan, pr.Plan) else plan, by=by, clock=w.clock)[1]


def books(w) -> dict:
    """Every row of every table of the pilot's ledger."""
    db = sqlite3.connect(f"file:{w.state}/pilot.db?mode=ro", uri=True)
    try:
        return {n: db.execute(f"SELECT * FROM {n}").fetchall() for (n,) in db.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
    finally:
        db.close()


def beside(w) -> dict:
    """Every other file of the folder, whole: Stage B's record and its witness, the STOP switch, the pilot's own record."""
    return {f: open(os.path.join(w.state, f), "rb").read() for f in sorted(os.listdir(w.state)) if not f.startswith("pilot.db") and os.path.isfile(os.path.join(w.state, f))}


def ledger(w):
    return L.Ledger(os.path.join(w.state, "pilot.db"), readonly=True, clock=w.clock)


def broken_disk(*_a, **_k):
    raise sqlite3.OperationalError("disk I/O error")


def one(w) -> dict:
    [r] = ledger(w).intents()
    return dict(r)


def figures(r) -> tuple:
    return r["status"], D(r["filled_count"]), D(r["actual_cost"]), D(r["actual_fee"]), D(r["charged"])


def level(side, price="0.50", count="10") -> dict:
    return {"asks" if side == "yes" else "bids": [(D(price), D(count))]}


def lost_ack(tmp_path, side="yes", count="10"):
    """One order whose answer never arrived; the process died before it could read anything back."""
    w = started(tmp_path, **level(side, count=count))
    w.k.lose_ack_after_create = True
    assert decide(w, side=side).status == L.UNKNOWN
    return gone(w)


def says(w, intent_id, filled, *, record=True, **change):
    """The owner puts Kalshi's written statement about one order on record: shown first, then recorded with the code
    that was shown. It settles nothing by itself."""
    writer = L.Ledger(os.path.join(w.state, "pilot.db"), writer=True, clock=w.clock)
    try:
        writer.db.execute("INSERT INTO meta(k,v) VALUES('binding',?) ON CONFLICT(k) DO NOTHING", (f"prod|{w.api.account}",))
        order = writer.intent(intent_id)["client_order_id"]
        given = dict(filled=filled, answered_at=dt.datetime.fromtimestamp(w.clock.t / 1000 - 60, dt.timezone.utc).isoformat(), account=w.api.account,
                     statement=f"Kalshi support, made-up ticket 4711, on order {order}: {filled} contracts of it were filled.") | change
        p = resolution.propose(writer, w.api, intent_id, **given)
        return resolution.record(writer, w.api, intent_id, plan=p["plan"], by="The Owner", **given) if record else p
    finally:
        writer.close()


@pytest.fixture()
def as_before(monkeypatch):
    """`with as_before():` decides as the versions up to dd6af04 did, which closed an order on its records alone. Ledgers
    they left are still read here."""
    from contextlib import contextmanager

    @contextmanager
    def older():
        with monkeypatch.context() as m:
            m.setattr(finality, "open_because", lambda *a, **k: "")
            yield
    return older


# ------------------------------------------------------------------------------------------------ the inspection
def test_the_inspection_writes_nothing_and_signs_only_reads_of_the_accounts_own_records_with_the_data_key(tmp_path):
    w = lost_ack(tmp_path)
    before, others, n, m = books(w), beside(w), len(w.k.log), len(w.k.routes)
    p = inspect(w)
    assert (books(w), beside(w)) == (before, others)
    asked = w.signed(n)
    assert [path for _who, _m, path, _q in asked] == READS + ["/portfolio/positions"] and {who for who, *_ in asked} == {"data"}
    assert {meth for _w, meth, *_ in asked} == {"GET"} and {host for _m, host, _p in w.k.routes[m:]} == {kc.READ_HOSTS["prod"]} and not w.k.misrouted
    assert all(q["ticker"] == BTC and q["subaccount"] == "0" for *_x, q in asked)
    assert pr.exit_code(p) == 3 and p.code and p.requests == 6
    text = pr.render(p)
    assert "nothing was changed" in text and f"--apply --plan {p.code} --by" in text
    assert "status UNKNOWN -> FILLED" in text and "filled 0 -> 1" in text and "average price - -> 0.5" in text and "charged 0.59 -> 0.52" in text
    assert "0.07 of the reservation released" in text and "1 fill(s) added" in text and "NOT STATED: 1 order(s) unresolved" in text
    for secret in (DATA, EXEC, "user-A", RUN, w.api.account):
        assert secret not in text                                          # no key, account, identity or run id on the screen


def test_the_client_has_no_write_and_can_ask_for_nothing_else(tmp_path):
    w = lost_ack(tmp_path)
    c = client(w)
    assert not [a for a in dir(c) if any(x in a for x in ("create", "cancel", "amend", "permit", "gate", "order_group"))]
    n = len(w.k.log)
    inner = c._data                                                        # and the client it wraps is restricted too
    with pytest.raises(PermitError, match="it has no order"):
        inner.create_order(OrderRequest(BTC, "bid", D("0.50"), D(1), "x"))
    with pytest.raises(PermitError, match="opens no write gate"):
        inner.open_write_gate({}, 0)
    with pytest.raises(PermitError, match="no permit"):
        inner.bind_permit(object())
    for method, path in (("POST", kc.ORDERS_PATH), ("GET", kc.API_PREFIX + "/markets/" + BTC), ("GET", kc.BALANCE_PATH),
                         ("GET", kc.API_PREFIX + "/portfolio/orders/ord-1"), ("GET", kc.API_PREFIX + "/historical/cutoff"), ("DELETE", kc.ORDERS_PATH)):
        with pytest.raises(PermitError):
            inner._call(method, path)
    assert len(w.k.log) == n                                               # each refused before it was signed
    with pytest.raises(PermitError, match="data key only"):
        kc.RecoveryClient(w.api.execution)


# ------------------------------------------------------------------------------------------------ settling, once
@pytest.mark.parametrize("side", ["yes", "no"])
@pytest.mark.parametrize("count,status", [("10", L.FILLED), ("0.40", L.PARTIAL)])
def test_a_lost_acknowledgment_is_settled_by_the_separate_apply_exactly_once(tmp_path, side, count, status):
    """A whole fill from the records alone; a partial one once the market's settlement leaves no room for more of it."""
    w = lost_ack(tmp_path, side, count)
    if status == L.PARTIAL:
        assert (pr.exit_code(inspect(w)), inspect(w).code) == (3, None)
        w.k.settled[BTC] = side
    r0, others, halt, sent = one(w), beside(w), ledger(w).halted(), len(posts(w))
    p = inspect(w)
    done = apply(w, p)
    r = one(w)
    q = D(1) if status == L.FILLED else D("0.40")
    fee = D("0.02") if status == L.FILLED else D("0.01")
    assert figures(r) == (status, q, q * D("0.50"), fee, q * D("0.50") + fee) and D(r["charged"]) == spent_at_the_venue(w)
    assert D(r["actual_cost"]) / D(r["filled_count"]) == D("0.50") and r["order_id"] == w.k.orders[-1]["order_id"]
    led = ledger(w)
    assert led.charged(f"market:{BTC}") == led.charged(f"pilot:{RUN}") == D(r["charged"])        # both budgets: the real cost, once
    [f] = led.fills()
    assert (f["side"], D(f["count"]), D(f["price"]), D(f["fee"]), f["intent_id"]) == (side, q, D("0.50"), fee, r["intent_id"])
    assert pr.exit_code(done) == 0 and done.code is None and "every order is final" in pr.render(done, applied=p.code)
    # nothing else moved: the halt, the STOP switch, the pilot's record, Stage B's record, and no order was sent
    assert led.halted() == halt and beside(w) == others and len(posts(w)) == sent
    # what it replaced is kept whole, with who, when and why
    [j] = [json.loads(b) for (b,) in led.db.execute("SELECT body FROM journal WHERE kind='pilot_recover'")]
    [c] = j["changes"]
    assert c["before"] == json.loads(json.dumps(r0)) and c["after"]["status"] == status and j["by"] == "The Owner" and j["plan"] == p.code
    assert c["order"]["order_id"] == r["order_id"] and "user-A" not in json.dumps(j) and j["halt_kept"] == halt
    o = measure.engine_opportunities(led)[(BTC, r["decision_ts"], side)]
    assert (o["status"], D(o["avg_price"]), D(o["fee"])) == ("filled" if q == 1 else "partial", D("0.50"), fee)
    # again: nothing to apply, nothing written, nothing counted twice
    was = books(w)
    again = inspect(w)
    assert (pr.exit_code(again), again.code) == (0, None) and "There is nothing to apply" in pr.render(again)
    for code in (p.code, "0" * 12):
        with pytest.raises(pr.Refused, match="finds nothing to apply"):
            apply(w, code)
    assert books(w) == was and beside(w) == others


def test_an_apply_needs_the_plans_own_code_and_a_name_and_a_record_that_has_not_moved_since(tmp_path):
    w = lost_ack(tmp_path)
    was, p = books(w), inspect(w)
    for code, by, why in (("0" * 12, "The Owner", "another plan"), (p.code, "  ", "needs your name")):
        with pytest.raises(pr.Refused, match=why):
            apply(w, code, by)
    w.k.settled[BTC] = "yes"                                               # the market settled after the owner read the plan
    with pytest.raises(pr.Refused, match="another plan"):
        apply(w, p)
    assert books(w) == was
    p2 = inspect(w)
    assert p2.code != p.code and p2.settlement["payout"] == "1.0000"
    apply(w, p2)
    assert one(w)["status"] == L.FILLED and [(s["result"], D(s["payout"])) for s in ledger(w).settlements()] == [("yes", D(1))]


@pytest.mark.parametrize("side", ["yes", "no"])
@pytest.mark.parametrize("how", list(BEHIND))
def test_a_fill_published_only_after_the_process_ended_is_settled_once_the_records_show_it(tmp_path, how, side):
    """The order was acknowledged with one contract filled, and every read since is behind that. While it is, nothing is
    concluded, for hours if need be; a later run settles it."""
    w = started(tmp_path, **level(side))
    w.k.lag_new_orders = dict(BEHIND[how])
    assert decide(w, side=side).status == L.ACKED
    gone(w)
    was = books(w)
    for _ in range(3):
        p = inspect(w)
        assert (pr.exit_code(p), p.code) == (3, None) and "STILL OPEN" in pr.render(p) and "NOT STATED" in pr.render(p)
        with pytest.raises(pr.Refused, match="finds nothing to apply"):
            apply(w, "0" * 12)
        w.clock.t += 60 * MINUTE
    assert books(w) == was and D(one(w)["charged"]) == D(one(w)["reserved"])
    w.k.caught_up()
    apply(w, inspect(w))
    assert figures(one(w)) == (L.FILLED, D(1), D("0.50"), D("0.02"), D("0.52")) and spent_at_the_venue(w) == D("0.52")


def test_an_answer_that_reported_a_fill_the_records_never_show_is_never_a_zero_fill(tmp_path):
    w = started(tmp_path)                                                  # nothing on offer, and the answer says one was filled
    w.k.answer_fill = "1.00"
    assert decide(w).status == L.ACKED
    gone(w, minutes=24 * 60)
    p = inspect(w)
    assert (pr.exit_code(p), p.code) == (3, None) and "its own answer reported 1.00 filled, and the exchange's records show 0" in pr.render(p)
    assert D(one(w)["charged"]) == D(one(w)["reserved"])


# ------------------------------------------------------------------------------------------------ less than a whole fill
@pytest.mark.parametrize("tier", ["live", "archive"])
@pytest.mark.parametrize("what", ["unfilled", "partial", "filled, and every record behind it"])
def test_less_than_a_whole_fill_without_its_own_answer_stays_open_however_long(tmp_path, what, tier):
    """The answer was lost, and the exchange's records call the order ended with less than all of it filled, at 1 minute
    and at 60 days, live or archived, with a position that agrees. In the last case they are simply behind a real fill,
    and nothing in them says so. All three read alike, so all three stay open: UNKNOWN, the whole reservation held, no
    P&L. When a fill shows up at last, it is booked."""
    w = started(tmp_path, **({} if what == "unfilled" else level("yes", count="0.40" if what == "partial" else "10")))
    w.k.lose_ack_after_create = True
    if what.startswith("filled"):
        w.k.lag_new_orders = dict(STALE)
    assert decide(w).status == L.UNKNOWN
    gone(w, minutes=1)
    if tier == "archive":
        w.k.archived = {o["order_id"]: tier for o in w.k.orders if o["ticker"] == BTC}
    was = books(w)
    for minutes in (0, 10, 60, 24 * 60, 60 * 24 * 60):
        w.clock.t += minutes * MINUTE
        p = inspect(w)
        text = pr.render(p)
        assert (pr.exit_code(p), p.code, p.items[0].verdict) == (3, None, pr.HELD), text
        assert "its own answer to the order is not on record" in text and "this proves nothing yet" in text and "net P&L NOT STATED" in text
        with pytest.raises(pr.Refused, match="finds nothing to apply"):
            apply(w, "0" * 12)
    assert books(w) == was and D(one(w)["charged"]) == D(one(w)["reserved"])
    if what.startswith("filled"):
        assert spent_at_the_venue(w) == D("0.52")                          # it had filled all along
        w.k.caught_up()
        apply(w, inspect(w))
        assert figures(one(w)) == (L.FILLED, D(1), D("0.50"), D("0.02"), D("0.52")) and pr.exit_code(inspect(w)) == 0


def test_empty_lists_and_a_flat_position_prove_nothing_at_any_age(tmp_path):
    w = lost_ack(tmp_path)                                                 # filled; its record says so, and the fills page is empty
    w.k.view = lambda path, rows: [] if path.endswith("/fills") else rows
    p = inspect(w)
    assert (pr.exit_code(p), p.code) == (3, None) and "published so far add up to 0 of 1.00" in pr.render(p)
    w.k.view = lambda path, rows: []                                       # every list empty, for good, and the position too
    w.clock.t += 30 * 24 * 60 * MINUTE
    p = inspect(w)
    assert (pr.exit_code(p), p.code, p.items[0].verdict) == (3, None, pr.HELD) and "does not prove it was never delivered" in pr.render(p)
    assert D(one(w)["charged"]) == D(one(w)["reserved"]) and one(w)["status"] == L.UNKNOWN


def test_with_its_own_answer_a_zero_or_partial_fill_is_final_as_soon_as_the_records_agree(tmp_path):
    """The answer reported the count; the records were behind when the process ended, and agree now. No waiting time: the
    count was known all along, and its two sources give the same."""
    for i, (count, status) in enumerate(((None, L.ZERO_FILL), ("0.40", L.PARTIAL), ("10", L.FILLED))):
        w = started(tmp_path / str(i), **({} if count is None else level("yes", count=count)))
        w.k.lag_new_orders = {"order_404": True, "fills_hidden": True}
        assert decide(w).status == L.ACKED
        gone(w, minutes=1)
        assert inspect(w).code is None
        w.k.caught_up()
        apply(w, inspect(w))
        assert one(w)["status"] == status and D(one(w)["charged"]) == spent_at_the_venue(w) and pr.exit_code(inspect(w)) == 0


def test_a_fill_whose_fee_is_not_on_record_yet_waits_for_it(tmp_path):
    """Nor does the market's settlement end the wait by showing none: it can be behind as well. (Until this version it did:
    the order was closed with a fee of 0, and the P&L stated too high by the real one.)"""
    w = lost_ack(tmp_path)

    def shown(fee, settlement=None):
        w.k.view = lambda path, rows: ([dict(r, fee_cost=settlement) for r in rows] if settlement and path.endswith("/settlements") else
                                       edit(fill={"fee_cost": fee}, order={"taker_fees_dollars": fee})(path, rows))
        return inspect(w)
    was = books(w)
    for settled, p in ((False, shown("0.0000")), (True, None), (True, "0.0000")):
        if settled:
            w.k.settled[BTC] = "yes"
            p = shown("0.0000", p)
        assert (pr.exit_code(p), p.code) == (3, None) and "the fee may not be on record yet" in pr.render(p) and books(w) == was
        assert p.market["before"]["net_pnl"] is None and p.market["after"]["net_pnl"] is None
    p = shown("0.0175", "0.0175")                                          # it is listed, before its rounding here
    assert "status UNKNOWN -> FILLED" in pr.render(p)
    w.k.view = None
    assert inspect(w).code != p.code                                       # and after it by the time of the apply: another plan
    with pytest.raises(pr.Refused, match="another plan"):
        apply(w, p)
    apply(w, inspect(w))
    assert figures(one(w)) == (L.FILLED, D(1), D("0.50"), D("0.02"), D("0.52"))


# ------------------------------------------------------------------------------------------------ Kalshi's written statement
def test_kalshis_statement_stands_in_for_the_lost_answer_and_the_recovery_still_judges(tmp_path):
    """Recorded, it changes no order. The recovery then closes the order only where the records give the same."""
    w = unfilled(tmp_path)
    i = one(w)["intent_id"]
    was, shown = books(w), says(w, i, "0", record=False)
    assert {k: v for k, v in books(w).items() if k != "meta"} == {k: v for k, v in was.items() if k != "meta"} and shown["statement"]["filled"] == "0"
    says(w, i, "0")
    assert one(w)["status"] == L.UNKNOWN and D(one(w)["charged"]) == D(one(w)["reserved"])
    p = inspect(w)
    assert "status UNKNOWN -> ZERO_FILL" in pr.render(p)
    apply(w, p)
    assert figures(one(w)) == (L.ZERO_FILL, D(0), D(0), D(0), D(0)) and pr.exit_code(inspect(w)) == 0
    with pytest.raises(resolution.ResolutionRefused, match="intent is ZERO_FILL"):
        says(w, i, "0")

    w = stale_zero(tmp_path / "behind")                                    # the statement says it filled, and the lists do not show it
    says(w, one(w)["intent_id"], "1")
    p = inspect(w)
    assert (pr.exit_code(p), p.code) == (3, None) and "Kalshi's written statement reported 1 filled, and the exchange's records show 0" in pr.render(p)
    w.k.caught_up()
    apply(w, inspect(w))
    assert figures(one(w)) == (L.FILLED, D(1), D("0.50"), D("0.02"), D("0.52"))


def test_a_wrong_statement_never_outvotes_what_the_records_show(tmp_path):
    w = stale_zero(tmp_path)
    i = one(w)["intent_id"]
    says(w, i, "0")                                                        # wrong, and nothing at hand could tell when it was recorded
    w.k.caught_up()
    p = inspect(w)
    assert (pr.exit_code(p), p.code) == (1, None) and "Kalshi's written statement reported 0 filled, and the exchange's records show 1.00" in pr.render(p)
    with pytest.raises(resolution.ResolutionRefused, match="show 1.00 of this order filled, more than the 0 of the statement"):
        says(w, i, "0", statement=f"Kalshi support again, on order {one(w)['client_order_id']}: nothing of it was filled.")
    says(w, i, "1")                                                        # corrected; the journal keeps the one it replaces
    apply(w, inspect(w))
    assert figures(one(w))[:2] == (L.FILLED, D(1))
    kept = [json.loads(b) for (b,) in ledger(w).db.execute("SELECT body FROM journal WHERE kind='stated_fill' ORDER BY id")]
    assert [(k["statement"]["filled"], (k["replaces"] or {}).get("filled")) for k in kept] == [("0", None), ("1", "0")]


@pytest.mark.parametrize("change,why", [
    (dict(filled="1.5"), "from 0 to 1"), (dict(filled="-1"), "from 0 to 1"), (dict(filled="0.005"), "in hundredths"), (dict(filled="none"), "--filled"),
    (dict(filled="NaN"), "--filled"), (dict(answered_at="2027-01-05T14:30:00"), "with its time zone"), (dict(answered_at="yesterday"), "with its time zone"),
    (dict(answered_at="2026-12-30T00:00:00+00:00"), "after the order was sent"), (dict(answered_at="2027-03-01T00:00:00+00:00"), "not from the future"),
    (dict(statement="Kalshi support, ticket 4711: that order was never filled at all, not even in part."), "naming the order"),
    (dict(statement="kt-"), "at least 40 characters"), (dict(account="another"), "is not the environment/account"),
])
def test_a_statement_that_is_not_about_this_order_or_not_from_after_it_is_refused(tmp_path, change, why):
    w = unfilled(tmp_path)
    was = {k: v for k, v in books(w).items() if k != "meta"}
    with pytest.raises(resolution.ResolutionRefused, match=why):
        says(w, one(w)["intent_id"], **(dict(filled="0") | change))
    assert {k: v for k, v in books(w).items() if k != "meta"} == was and ledger(w).statement(one(w)["intent_id"]) is None


def test_a_statement_is_recorded_only_as_it_was_shown_and_under_a_name(tmp_path):
    w = unfilled(tmp_path)
    i, writer = one(w)["intent_id"], L.Ledger(os.path.join(w.state, "pilot.db"), writer=True, clock=w.clock)
    writer.db.execute("INSERT INTO meta(k,v) VALUES('binding',?) ON CONFLICT(k) DO NOTHING", (f"prod|{w.api.account}",))
    given = dict(filled="0", answered_at=dt.datetime.fromtimestamp(w.clock.t / 1000 - 1, dt.timezone.utc).isoformat(), account=w.api.account,
                 statement=f"Kalshi support, made-up ticket 4711: nothing of {one(w)['client_order_id']} was filled.")
    plan = resolution.propose(writer, w.api, i, **given)["plan"]
    for code, by, change, why in ((plan, " ", {}, "under your name"), ("0" * 12, "The Owner", {}, "nothing was recorded"),
                                  (plan, "The Owner", dict(filled="1"), "nothing was recorded")):
        with pytest.raises(resolution.ResolutionRefused, match=why):
            resolution.record(writer, w.api, i, plan=code, by=by, **dict(given, **change))
    assert writer.statement(i) is None
    resolution.record(writer, w.api, i, plan=plan, by="The Owner", **given)
    with pytest.raises(resolution.ResolutionRefused, match="on record already"):
        resolution.record(writer, w.api, i, plan=plan, by="The Owner", **given)
    writer.close()


def test_a_wrong_zero_fill_of_an_earlier_version_is_corrected_from_the_records_and_what_it_said_is_kept(tmp_path, as_before):
    """Up to dd6af04 an answer without a count, and reads that show the order ended and empty, were closed as a zero fill
    although it had filled. The recovery compares closed orders too: while the records are behind it says that the zero
    is not proven, and once they show the fill it adds exactly that."""
    w = started(tmp_path, **level("yes"))
    w.k.answer_fill, w.k.lag_new_orders = False, {"order_stale": True, "fills_hidden": True}
    with as_before():
        assert decide(w).status == L.ZERO_FILL
    gone(w, minutes=11)
    p = inspect(w)
    assert (pr.exit_code(p), p.code) == (3, None) and "which the ledger closed as ZERO_FILL: the exchange's records show 0 of 1" in pr.render(p)
    w.k.caught_up()
    p = inspect(w)
    text = pr.render(p)
    assert p.items[0].verdict == pr.CORRECT and "the ledger closed it as ZERO_FILL" in text and "charged 0 -> 0.52" in text
    assert "reservation released" not in text
    apply(w, p)
    assert figures(one(w)) == (L.FILLED, D(1), D("0.50"), D("0.02"), D("0.52")) and ledger(w).charged(f"pilot:{RUN}") == D("0.52")
    [j] = [json.loads(b) for (b,) in ledger(w).db.execute("SELECT body FROM journal WHERE kind='pilot_recover'")]
    assert j["changes"][0]["before"]["status"] == L.ZERO_FILL and j["changes"][0]["what"] == "correct"
    assert pr.exit_code(inspect(w)) == 0


# ------------------------------------------------------------------------------------------------ an order nobody can find
def never_arrived(tmp_path, status=L.UNKNOWN):
    """One filled order, then one whose request was lost before it reached the exchange."""
    w = started(tmp_path, **level("yes"))
    assert decide(w).status == L.FILLED
    w.k.faults[("*", "POST", "/portfolio/events/orders")] = TimeoutError("lost on the way out")
    assert decide(w).status == L.UNKNOWN
    lost = dict(w.led.intents()[1])
    if status != L.UNKNOWN:                                                # the process died there instead of reading its failure
        w.led.db.execute("UPDATE intents SET status=? WHERE intent_id=?", (status, lost["intent_id"]))
        if status == L.RESERVED:
            w.led.db.execute("UPDATE intents SET send_ts=NULL WHERE intent_id=?", (lost["intent_id"],))
    return gone(w), lost["intent_id"]


def unknown_beside_a_settlement(tmp_path):
    """As `never_arrived`, and the exchange once gave an id for the lost order: it did arrive, so not even the market's
    settlement proves what became of it while no list shows it."""
    w, lost = never_arrived(tmp_path)
    db = sqlite3.connect(os.path.join(w.state, "pilot.db"))
    db.execute("UPDATE intents SET order_id='ord-seen-once' WHERE intent_id=?", (lost,))
    db.commit()
    db.close()
    w.k.settled[BTC] = "yes"
    return w, lost


def test_an_unknown_outcome_never_becomes_a_figure_and_ends_with_kalshis_own_statement(tmp_path):
    """Not found is not "not delivered". The market settles, everything else is recorded, and the P&L is still not
    stated: not zero, and not the sum of the orders that are known."""
    w, lost = unknown_beside_a_settlement(tmp_path)
    p = inspect(w)                                                         # the settlement agrees with every fill the exchange lists
    assert [i.verdict for i in p.items] == [pr.AGREES, pr.HELD] and "do not show it" in pr.render(p)
    assert not p.changes and p.settlement and p.market["after"]["settled"] and p.market["after"]["net_pnl"] is None
    apply(w, p)
    led = ledger(w)
    assert led.intent(lost)["status"] == L.UNKNOWN and D(led.intent(lost)["charged"]) == D(led.intent(lost)["reserved"])
    e = reconcile.ticker_economics(led, BTC)
    assert (e["settled"], e["settlement_payout"], e["unresolved_orders"], e["net_pnl"]) == (True, D(1), 1, None)
    assert "net_pnl=NOT STATED (1 order(s) unresolved)" in reconcile.render(reconcile.build_report(led))
    m = measure.engine_opportunities(led)[(BTC, led.intent(lost)["decision_ts"], "yes")]
    assert m["status"] == "unresolved" and measure.opp_pnl(m, "yes") is None and measure.opp_pnl(m, "no") is None
    rep = pilot_live.report(w.state)["pilot_ledger"]
    assert rep["market"]["net_pnl"] is None and rep["unresolved"] == 1 and rep["recoveries"][0]["settlement_recorded"] is True
    assert "net P&L NOT STATED: 1 order(s) unresolved" in pr.render(inspect(w)) and "an unknown outcome is never a zero" in pr.render(inspect(w))
    assert pr.exit_code(inspect(w)) == 3 and inspect(w).code is None
    # Kalshi's own statement about that order, recorded by the owner; the recovery closes it, and only now is there a figure
    says(w, lost, "0")
    p = inspect(w)
    assert [i.verdict for i in p.items] == [pr.AGREES, pr.SETTLE] and "UNKNOWN -> RESOLVED_ABSENT" in pr.render(p)
    apply(w, p)
    p = inspect(w)
    assert pr.exit_code(p) == 0 and p.market["before"]["net_pnl"] == D(1) - D("0.52") and "net P&L $0.48" in pr.render(p)


@pytest.mark.parametrize("counts", ["gross", "net"])
def test_an_order_no_list_shows_ends_with_a_settlement_that_leaves_no_room_for_it(tmp_path, counts):
    """It stays open while the market does, however long. Then the settlement counts, pays and charges exactly what the
    one listed fill makes: nothing of the lost order can have filled. With one contract more in it, it stays open."""
    w, lost = never_arrived(tmp_path)
    w.k.settlement_counts = counts
    for minutes in (0, 24 * 60):
        w.clock.t += minutes * MINUTE
        p = inspect(w)
        assert (pr.exit_code(p), p.code) == (3, None) and [i.verdict for i in p.items] == [pr.AGREES, pr.HELD]
    w.k.settled[BTC] = "yes"
    for change in ({"yes_count_fp": "2.00"}, {"revenue_dollars": "2.0000"}, {"fee_cost": "0.0400"}):
        w.k.view = lambda path, rows, change=change: [dict(r, **change) for r in rows] if path.endswith("/settlements") else rows
        p = inspect(w)
        assert pr.exit_code(p) in (1, 3) and p.code is None and p.items[1].verdict == pr.HELD, pr.render(p)
    w.k.view = None
    p = inspect(w)
    assert "UNKNOWN -> RESOLVED_ABSENT" in pr.render(p) and "nothing of it can have filled" in pr.render(p)
    apply(w, p)
    p = inspect(w)
    assert ledger(w).intent(lost)["status"] == L.RESOLVED_ABSENT and pr.exit_code(p) == 0 and "net P&L $0.48" in pr.render(p)


def test_a_documented_refusal_whose_status_was_ambiguous_ends_as_rejected_unless_the_lists_show_the_order(tmp_path):
    """A 409 is not taken as a refusal when it arrives: the order stays UNKNOWN and the ledger halts. Its documented code
    is kept, and with every list read to its end and no such order in them, the recovery offers to close it."""
    for i, listed in enumerate((False, True)):
        w = started(tmp_path / str(i), **level("yes"))
        w.k.faults[("*", "POST", "/portfolio/events/orders")] = (409, "market_inactive")
        assert decide(w).status == L.UNKNOWN and w.led.refusal(one(w)["intent_id"]) == "market_inactive" and w.led.halted()
        gone(w)
        w.k.faults.clear()
        if listed:
            w.k._order("user-A", 0, BTC, one(w)["client_order_id"], "canceled", D(1), D(0))
        p = inspect(w)
        text = pr.render(p)
        if listed:
            assert p.code is None and pr.exit_code(p) in (1, 3) and one(w)["status"] == L.UNKNOWN, text
            continue
        assert "status UNKNOWN -> REJECTED" in text and "market_inactive" in text, text
        apply(w, p)
        assert figures(one(w)) == (L.REJECTED, D(0), D(0), D(0), D(0)) and pr.exit_code(inspect(w)) == 0
    w = started(tmp_path / "other", **level("yes"))                        # any other 409 says nothing of the kind
    w.k.faults[("*", "POST", "/portfolio/events/orders")] = (409, "order_already_exists")
    assert decide(w).status == L.UNKNOWN and not w.led.refusal(one(w)["intent_id"])
    gone(w)
    w.k.faults.clear()
    assert inspect(w).code is None


def test_an_order_the_process_died_sending_is_marked_unknown_and_keeps_its_reservation(tmp_path):
    w, lost = never_arrived(tmp_path, L.SENT)
    p = inspect(w)
    text = pr.render(p)
    assert p.items[1].verdict == pr.MARK and "status SENT -> UNKNOWN" in text and "nothing released" in text and "stay unresolved after that" in text
    after = apply(w, p)
    r = ledger(w).intent(lost)
    assert r["status"] == L.UNKNOWN and D(r["charged"]) == D(r["reserved"]) and r["terminal_ts"] is None and pr.exit_code(after) == 3
    said = pr.render(after, applied=p.code)                                # the result of an apply never says that nothing was changed
    assert "STILL OPEN (exit 3)" in said and "nothing was changed" not in said and "What the records prove was applied" in said
    assert inspect(w).code is None                                         # nothing more to do about it here


def test_what_the_orders_own_answer_said_is_shown_and_never_set_aside(tmp_path):
    """Its answer reported a fill, the process died before that was stored as acknowledged, and no list shows the order.
    It stays open with that figure beside it, and no written statement is taken in its place."""
    w = started(tmp_path, **level("yes"))
    w.k.lag_new_orders = {"order_404": True, "fills_hidden": True}
    assert decide(w).status == L.ACKED
    w.led.db.execute("UPDATE intents SET status=?, order_id=NULL, ack_ts=NULL", (L.SENT,))
    gone(w)
    p = inspect(w)
    assert p.items[0].verdict == pr.MARK and "Its own answer reported 1.00 filled" in pr.render(p)
    apply(w, p)
    p = inspect(w)
    assert (pr.exit_code(p), p.code) == (3, None) and "Its own answer reported 1.00 filled" in pr.render(p) and "known so far: filled 0" in pr.render(p)
    with pytest.raises(resolution.ResolutionRefused, match="its own answer|own answer to this order is on record \\(1.00 filled\\)"):
        says(w, one(w)["intent_id"], "0")                                  # no statement stands above it
    assert D(one(w)["charged"]) == D(one(w)["reserved"])
    db = sqlite3.connect(os.path.join(w.state, "pilot.db"))
    db.execute("UPDATE intents SET status=?, charged='0'", (L.RESOLVED_ABSENT,))                # a ledger that says so all the same is no agreement
    db.commit()
    db.close()
    p = inspect(w)
    assert (pr.exit_code(p), p.code) == (1, None) and "RESOLVED_ABSENT although its own answer reported 1.00 filled" in pr.render(p)


def test_an_order_the_exchange_has_shown_once_is_never_absent(tmp_path):
    """Its answer was lost, an earlier version found it by its client id and stored its order id, and now the lists show
    neither the order nor its fill, and the position reads 0. It arrived, so nothing calls it absent."""
    w = lost_ack(tmp_path)
    oid = w.k.orders[-1]["order_id"]
    w.k.lag[oid] = {"order_404": True, "fills_hidden": True}

    def rewrite(**fields):
        db = sqlite3.connect(os.path.join(w.state, "pilot.db"))
        db.execute(f"UPDATE intents SET {','.join(k + '=?' for k in fields)}", tuple(fields.values()))
        db.commit()
        db.close()
    rewrite(order_id=oid)
    w.clock.t += 24 * 60 * MINUTE
    p = inspect(w)
    assert (pr.exit_code(p), p.code) == (3, None) and D(one(w)["charged"]) == D(one(w)["reserved"])
    rewrite(status=L.RESOLVED_ABSENT, charged="0")                         # a ledger that says so all the same is no agreement
    p = inspect(w)
    assert (pr.exit_code(p), p.code) == (1, None) and "RESOLVED_ABSENT although it holds the exchange's id for it" in pr.render(p)
    rewrite(status=L.UNKNOWN, charged=one(w)["reserved"])
    w.k.caught_up()                                                        # the lists have it again: the recovery settles it
    apply(w, inspect(w))
    assert figures(one(w)) == (L.FILLED, D(1), D("0.50"), D("0.02"), D("0.52"))


@pytest.mark.parametrize("shows, why", [
    ("the archive's order", "show 1.00 of this order filled, more than the 0 of the statement"),
    ("the archive's fill alone", "lists a fill of an order that its order lists do not show"),
    ("the settlement alone", "lists this market's settlement and not one fill"),
    ("a settlement with one contract more", "counts 2 YES and 0 NO")])
def test_a_statement_that_nothing_filled_closes_nothing_while_any_record_shows_a_fill(tmp_path, shows, why):
    """Kalshi keeps an ended order in its live list for about two weeks, and a settled market's position reads 0: weeks
    later the live lists alone would call an order absent that filled, and its loss would vanish from the P&L."""
    more = shows == "a settlement with one contract more"
    w = started(tmp_path, **level("yes"))
    if more:
        assert decide(w).status == L.FILLED                                # one order the ledger knows, whole
    w.k.lose_ack_after_create = True
    assert decide(w).status == L.UNKNOWN                                   # it filled; nothing came back
    [lost] = [r["intent_id"] for r in w.led.unresolved()]
    gone(w, minutes=30 * 24 * 60)
    w.k.settled[BTC] = "no"                                                # the contract lost: it paid nothing
    unseen = w.k.orders[-1]["order_id"]
    if shows.startswith("the archive"):
        w.k.archived[unseen] = "archive"
        hidden = {"/portfolio/settlements"} | ({"/historical/orders"} if shows.endswith("alone") else set())     # settlements have no archive
        w.k.view = lambda path, rows: [] if path in hidden else rows
    else:
        w.k.lag[unseen] = {"order_404": True, "fills_hidden": True}
    if shows == "the archive's order":
        with pytest.raises(resolution.ResolutionRefused, match=why):
            says(w, lost, "0")
    else:
        says(w, lost, "0")
        p = inspect(w)
        assert p.code is None and pr.exit_code(p) in (1, 3) and why in pr.render(p), pr.render(p)
    r = ledger(w).intent(lost)
    assert r["status"] == L.UNKNOWN and D(r["charged"]) == D(r["reserved"]) and {m for _k, m, *_ in w.k.log if m != "GET"} == {"POST"}


def test_a_plans_code_covers_every_order_of_the_ledger_not_only_those_it_changes(tmp_path):
    """Between the inspection and the apply something else changed about an order the plan leaves alone: what the owner
    read is no longer what an apply would leave."""
    w, lost = unknown_beside_a_settlement(tmp_path)
    p = inspect(w)
    assert p.settlement and not p.changes and "1 order(s) stay unresolved after that" in pr.render(p)
    writer = L.Ledger(os.path.join(w.state, "pilot.db"), writer=True, clock=w.clock)
    writer.update_intent(lost, status=L.ACKED)
    writer.close()
    with pytest.raises(pr.Refused, match="another plan than the one you named"):
        apply(w, p)
    assert not ledger(w).settlements()
    apply(w, inspect(w))
    assert ledger(w).settlements() and pr.exit_code(inspect(w)) == 3


def test_an_order_reserved_and_never_marked_sent_is_closed_as_unsent(tmp_path):
    """The SENT mark is stored before the one write: without it nothing was written. Still asked of the exchange first."""
    w, lost = never_arrived(tmp_path, L.RESERVED)
    p = inspect(w)
    assert p.items[1].verdict == pr.SETTLE and "never marked sent" in pr.render(p)
    apply(w, p)
    r = ledger(w).intent(lost)
    assert (r["status"], D(r["charged"]), r["order_id"]) == (L.UNSENT, D(0), None)
    w.k.view = lambda path, rows: []                                       # and an empty answer now cannot reopen or change it


# ------------------------------------------------------------------------------------------------ pages, tiers, both sides
def many(tmp_path, page=0):
    """Four orders on both sides: filled and partial ones, and the last one whole with its acknowledgment lost."""
    w = started(tmp_path, asks=[(D("0.50"), D("1.40"))], bids=[(D("0.48"), D("2.00"))])
    w.k.consume_depth = True
    for i, side in enumerate(("yes", "no", "yes")):
        assert decide(w, side=side).status == (L.PARTIAL if i == 2 else L.FILLED)
    w.k.lose_ack_after_create = True
    assert decide(w, side="no").status == L.UNKNOWN
    w.k.page = page
    return gone(w)


@pytest.mark.parametrize("page", [0, 1, 2, 3])
def test_every_page_is_read_and_a_record_listed_twice_counts_once(tmp_path, page):
    w = many(tmp_path, page)
    if page == 2:                                                          # each page begins with the last record of the one before
        w.k.view = lambda path, rows: [x for r in rows for x in (r, dict(r))] if path.endswith(("/orders", "/fills")) else rows
    n = len(w.k.log)
    apply(w, inspect(w))
    led = ledger(w)
    assert [r["status"] for r in led.intents()] == [L.FILLED, L.FILLED, L.PARTIAL, L.FILLED]
    assert sum((D(r["charged"]) for r in led.intents()), D(0)) == spent_at_the_venue(w)
    assert len(led.fills()) == len({f["fill_id"] for f in led.fills()}) == len(w.k.fills) == 4
    e = reconcile.ticker_economics(led, BTC)
    assert (e["open_yes"], e["open_no"], e["netting_payout"]) == (D(0), D("0.60"), D("1.40"))
    if page == 1:
        assert sum(1 for _k, _m, path, *_ in w.k.log[n:] if path == "/portfolio/orders") == 8     # four pages, twice (inspected, then applied)


@pytest.mark.parametrize("tier", ["archive", "both"])
def test_records_that_moved_to_the_archive_settle_the_same(tmp_path, tier):
    w = many(tmp_path)
    w.k.archived = {o["order_id"]: tier for o in w.k.orders if o["ticker"] == BTC}
    apply(w, inspect(w))
    assert pr.exit_code(inspect(w)) == 0 and sum((D(r["charged"]) for r in ledger(w).intents()), D(0)) == spent_at_the_venue(w)


@pytest.mark.parametrize("result,payout", [("yes", "0.60"), ("no", "0")])
def test_the_settlement_is_recorded_with_the_orders_and_the_market_is_worth_what_the_venue_paid(tmp_path, result, payout):
    w = started(tmp_path, asks=[(D("0.50"), D("10"))], bids=[(D("0.48"), D("0.40"))])
    assert decide(w, side="yes").status == L.FILLED
    w.k.lose_ack_after_create = True
    assert decide(w, side="no").status == L.UNKNOWN                        # 0.40 of a NO filled: it nets with the YES
    gone(w)
    w.k.settled[BTC] = result
    p = inspect(w)
    done = apply(w, p)
    [s] = ledger(w).settlements()
    assert (s["result"], D(s["payout"])) == (result, D(payout)) and pr.exit_code(done) == 0
    e = done.market["before"]
    assert e["net_pnl"] == D("0.40") + D(payout) - spent_at_the_venue(w) and e["settlement_payout"] == e["expected_settlement_payout"]
    assert pr._n(e["net_pnl"]) in pr.render(done, applied=p.code)


# ------------------------------------------------------------------------------------------------ what the market itself says
STALE = {"order_stale": True, "fills_hidden": True}        # every read shows the order cancelled with nothing filled, and lists no fill of it


def stale_zero(tmp_path, side="yes"):
    """An order that filled; its answer was lost, and every later read shows it cancelled with nothing filled."""
    w = started(tmp_path, **level(side))
    w.k.lose_ack_after_create, w.k.lag_new_orders = True, dict(STALE)
    assert decide(w, side=side).status == L.UNKNOWN
    return gone(w)


def unfilled(tmp_path):
    """An order that really found nothing at its price; its answer was lost."""
    w = started(tmp_path)
    w.k.lose_ack_after_create = True
    assert decide(w).status == L.UNKNOWN
    return gone(w, minutes=11)


@pytest.mark.parametrize("counts", ["gross", "net"])
@pytest.mark.parametrize("result", ["yes", "no"])
@pytest.mark.parametrize("side", ["yes", "no"])
def test_a_fill_the_records_hide_is_never_a_zero_fill_once_the_market_settled(tmp_path, side, result, counts):
    """The order's own record says cancelled, nothing filled, and no fill is listed. A contract that lost pays nothing, as
    a zero fill would, so the payout alone cannot tell. The settlement can: it is only listed for a market something was
    held in, and it counts what."""
    w = stale_zero(tmp_path, side)
    w.k.settled[BTC], w.k.settlement_counts = result, counts
    was = books(w)
    for _ in range(3):
        p = inspect(w)
        text = pr.render(p)
        assert (pr.exit_code(p), p.code) == (3, None) and "lists this market's settlement and not one fill" in text, text
        assert "net P&L NOT STATED" in text and "net P&L $" not in text
        with pytest.raises(pr.Refused, match="finds nothing to apply"):
            apply(w, "0" * 12)
        w.clock.t += 12 * 60 * MINUTE
    assert books(w) == was and D(one(w)["charged"]) == D(one(w)["reserved"])
    w.k.caught_up()
    apply(w, inspect(w))
    assert figures(one(w))[:2] == (L.FILLED, D(1))
    assert reconcile.ticker_economics(ledger(w), BTC)["net_pnl"] == D(side == result) - spent_at_the_venue(w)


@pytest.mark.parametrize("hidden,counts,code,why", [
    (["yes"], "gross", 1, "counts 2 YES and 0 NO"), (["yes"], "net", 1, "counts 2 YES and 0 NO"),
    (["yes", "no"], "gross", 1, "counts 2 YES and 1 NO"), (["yes", "no"], "net", 3, "reports fees of 0.06, and its own fills only 0.02")])
def test_what_was_held_and_paid_at_settlement_must_be_what_the_fills_make(tmp_path, hidden, counts, code, why, as_before):
    """One order settled as filled, and one or two more that filled and that an earlier version closed as zero fills. The
    market settled against all of them: no payout shows what is missing. A pair of opposing contracts may not even show
    in the counts; its fees do."""
    w = started(tmp_path, asks=[(D("0.50"), D(10))], bids=[(D("0.48"), D(10))])
    assert decide(w).status == L.FILLED
    w.k.answer_fill, w.k.lag_new_orders = False, dict(STALE)
    with as_before():
        for side in hidden:
            assert decide(w, side=side).status == L.ZERO_FILL
    gone(w)
    w.k.settled[BTC], w.k.settlement_counts = "no", counts
    was = books(w)
    p = inspect(w)
    text = pr.render(p)
    assert (pr.exit_code(p), p.code, p.settlement) == (code, None, None) and why in text, text
    assert "net P&L NOT STATED" in text and "net P&L $" not in text
    assert books(w) == was
    w.k.caught_up()
    apply(w, inspect(w))
    assert [r["status"] for r in ledger(w).intents()] == [L.FILLED] * (1 + len(hidden)) and pr.exit_code(inspect(w)) == 0


@pytest.mark.parametrize("change", [{"yes_count_fp": None}, {"no_count_fp": None}, {"fee_cost": None}, {"revenue_dollars": None}, {"no_count_fp": "soon"}])
def test_a_settlement_without_what_the_check_needs_settles_nothing(tmp_path, change):
    w = lost_ack(tmp_path)
    w.k.settled[BTC] = "yes"
    w.k.view = lambda path, rows: [dict(r, **change) for r in rows] if path.endswith("/settlements") else rows
    p = inspect(w)
    assert (pr.exit_code(p), p.code, p.settlement) == (3, None, None) and "NOT READ WHOLE" in pr.render(p), pr.render(p)
    w.k.view = None
    assert inspect(w).settlement


def test_a_settlement_that_reports_less_in_fees_than_its_fills_is_shown_and_holds_nothing_up(tmp_path):
    """Kalshi rounds the fee of each fill, and its documentation calls the settlement's figure the sum of the trade fees.
    Less than the fills' own fees hides no fill. Each fill's fee is what is booked."""
    w = lost_ack(tmp_path)
    w.k.settled[BTC] = "yes"
    w.k.view = lambda path, rows: [dict(r, fee_cost="0.0175") for r in rows] if path.endswith("/settlements") else rows
    p = inspect(w)
    assert p.code and "the settlement reports fees of 0.0175; its own fills add up to 0.02" in pr.render(p)
    apply(w, p)
    assert reconcile.ticker_economics(ledger(w), BTC)["net_pnl"] == D(1) - D("0.52")


def test_the_markets_close_changes_nothing_for_an_order_without_its_answer(tmp_path):
    """A settled market's position reads zero, as an unfilled order's does. Before the close, at it, an hour and a month
    after it without a settlement: the zero stays unproven. A whole fill cannot become more: it waits for nothing."""
    w, w2 = unfilled(tmp_path), lost_ack(tmp_path / "whole")
    assert w.clock.t < CLOSE
    for minutes in (-1, 0, 1, 59, 60, 30 * 24 * 60):
        w.clock.t = w2.clock.t = CLOSE + minutes * MINUTE
        p = inspect(w)
        assert (pr.exit_code(p), p.code) == (3, None) and "this proves nothing yet" in pr.render(p), pr.render(p)
        assert "status UNKNOWN -> FILLED" in pr.render(inspect(w2))


def test_an_order_called_executed_with_nothing_filled_is_not_final_unless_its_own_answer_said_so(tmp_path):
    """The documentation's word for a fully filled order, on a record that says nothing filled: one of the two is behind."""
    executed = edit(order={"status": "executed"})
    w = unfilled(tmp_path)
    w.k.view = executed
    p = inspect(w)
    assert (pr.exit_code(p), p.code) == (3, None) and "executed and shows nothing filled" in pr.render(p)
    w.k.view = None
    assert inspect(w).code is None and "this proves nothing yet" in pr.render(inspect(w))      # canceled, nothing filled: no better
    w2 = started(tmp_path / "answered")                                    # its answer arrived and said nothing filled; the reads were behind
    w2.k.lag_new_orders = {"order_404": True}
    assert decide(w2).status == L.ACKED
    gone(w2, minutes=11)
    w2.k.caught_up()
    w2.k.view = executed
    assert "status ACKED -> ZERO_FILL" in pr.render(inspect(w2))


def test_no_pnl_is_stated_while_the_exchange_disagrees_about_an_order_the_ledger_closed(tmp_path, as_before):
    w = started(tmp_path, **level("yes"))
    assert decide(w).status == L.FILLED
    gone(w)
    w.k.settled[BTC] = "yes"
    apply(w, inspect(w))
    assert "net P&L $0.48" in pr.render(inspect(w))
    for view, why in ((edit(fill={"fee_cost": "0.0100"}, order={"taker_fees_dollars": "0.0100"}), "contradict"),
                      (lambda path, rows: [] if path.endswith("/orders") else rows, "not whole")):
        w.k.view = view
        p = inspect(w)
        text = pr.render(p)
        assert pr.exit_code(p) in (1, 3) and p.market["before"]["net_pnl"] is None and "net P&L NOT STATED" in text and why in text, text
        assert "net P&L $" not in text and "known so far" in text

    w2 = started(tmp_path / "wrong", **level("yes"))                       # closed as a zero fill, and the exchange now shows the fill
    w2.k.answer_fill, w2.k.lag_new_orders = False, dict(STALE)
    with as_before():
        assert decide(w2).status == L.ZERO_FILL
    gone(w2)
    w2.k.caught_up()
    w2.k.settled[BTC] = "no"
    p = inspect(w2)
    assert p.market["before"]["net_pnl"] is None and p.market["after"]["net_pnl"] == -D("0.52")
    assert [line.split("net P&L ")[1] for line in pr.render(p).splitlines() if "net P&L " in line and "ledger" in line] == [
        "NOT STATED: the exchange disagrees about an order the ledger closed"]
    apply(w2, p)
    assert "net P&L $-0.52" in pr.render(inspect(w2))


# ------------------------------------------------------------------------------------------------ contradictions
def edit(order=None, fill=None):
    def view(path, rows):
        for r in rows:
            change = order if path.endswith("/orders") else fill if path.endswith("/fills") else None
            if change:
                r.update(change)
        return rows
    return view


@pytest.mark.parametrize("change,why", [
    (dict(order={"yes_price_dollars": "0.5400"}), "YES price"), (dict(order={"outcome_side": "no", "side": "no"}), "outcome_side"),
    (dict(order={"book_side": "ask"}), "book_side"), (dict(order={"initial_count_fp": "2.00"}), "size"), (dict(order={"type": "market"}), "type"),
    (dict(order={"subaccount_number": 3}), "subaccount 3"), (dict(order={"user_id": "someone-else"}), "user id|account identity"),
    (dict(order={"taker_fees_dollars": "0.0100"}), "reports fees"), (dict(order={"taker_fill_cost_dollars": "0.4900"}), "fill cost"),
    (dict(order={"fill_count_fp": "0.50"}), "more than its filled count"), (dict(order={"ticker": "KXBTC15M-27JAN051530-15"}), "another one"),
    (dict(fill={"yes_price_dollars": "0.5600"}), "beyond the economic limit"), (dict(fill={"outcome_side": "no"}), "does not match"),
    (dict(fill={"ticker": "KXBTC15M-27JAN051530-15"}), "another one"),
])
def test_a_record_that_does_not_match_the_order_blocks_every_change(tmp_path, change, why):
    w = lost_ack(tmp_path)
    w.k.view = edit(**change)
    was = books(w)
    p = inspect(w)
    text = pr.render(p)
    assert (pr.exit_code(p), p.code) == (1, None), text
    assert pytest.importorskip("re").search(why, text), text
    assert "NOT AGREED (exit 1)" in text and "Nothing can be applied" in text
    with pytest.raises(pr.Refused, match="finds nothing to apply"):
        apply(w, "0" * 12)
    assert books(w) == was                                                 # not even a halt is written by this command
    w.k.view = None
    assert inspect(w).code                                                 # and once the records agree again, it settles


def test_two_orders_with_one_client_id_or_an_order_id_that_changed_hands_settle_nothing(tmp_path):
    w = lost_ack(tmp_path)
    w.k.view = lambda path, rows: rows + [dict(rows[0], order_id="ord-other")] if path == "/portfolio/orders" and rows else rows
    p = inspect(w)
    assert pr.exit_code(p) == 1 and p.code is None and "2 orders of the exchange carry the client id" in pr.render(p)
    w2 = started(tmp_path / "second", **level("yes"))
    w2.k.lag_new_orders = {"order_404": True}
    decide(w2)
    gone(w2)
    w2.k.caught_up()
    w2.k.view = edit(order={"client_order_id": "kt-someone-else"})
    p = inspect(w2)
    assert pr.exit_code(p) == 1 and p.code is None and "another client id" in pr.render(p)


def test_a_list_that_reads_two_ways_or_two_tiers_that_disagree_settle_nothing(tmp_path):
    w = lost_ack(tmp_path)
    w.k.view = lambda path, rows: rows + [dict(rows[0], fee_cost="0.0100")] if path == "/portfolio/fills" and rows else rows
    p = inspect(w)
    assert (pr.exit_code(p), p.code) == (3, None) and "the list changed while it was read" in pr.render(p)
    w.k.archived = {w.k.orders[-1]["order_id"]: "both"}
    w.k.view = lambda path, rows: [dict(r, status="canceled") for r in rows] if path == "/historical/orders" else rows
    p = inspect(w)
    assert (pr.exit_code(p), p.code) == (1, None) and "differs between the live list and the archive" in pr.render(p)


def test_what_only_one_tiers_copy_of_an_order_says_is_compared_all_the_same(tmp_path):
    """The live copy leaves its fees out; the archived one has them, and they are not what the fills add up to."""
    w = lost_ack(tmp_path)
    w.k.archived = {w.k.orders[-1]["order_id"]: "both"}
    w.k.view = lambda path, rows: [dict(r, taker_fees_dollars=None if path == "/portfolio/orders" else "0.0100") for r in rows] if path.endswith("/orders") else rows
    p = inspect(w)
    assert (pr.exit_code(p), p.code) == (1, None) and "reports fees of 0.0100, its fills 0.0200" in pr.render(p), pr.render(p)


def test_an_order_whose_record_shows_more_fees_than_its_fills_waits_for_the_missing_fee(tmp_path):
    """The fills are the whole order, and one fee is not on record yet: behind, not a contradiction, and nothing settles."""
    w = lost_ack(tmp_path)
    w.k.view = edit(order={"taker_fees_dollars": "0.0300"})
    was, p = books(w), inspect(w)
    assert (pr.exit_code(p), p.code) == (3, None) and "reports fees of 0.0300, its fills 0.0200: a fee is not on record yet" in pr.render(p)
    assert books(w) == was
    w.k.view = None
    assert inspect(w).code


@pytest.mark.parametrize("settlement", ["0.008925", "0.0090"])
@pytest.mark.parametrize("order,fill", [("0.008925", "0.0090"), ("0.0090", "0.008925")])
def test_a_fee_shown_before_its_rounding_in_one_record_and_after_it_in_the_other_is_one_fee(tmp_path, order, fill, settlement):
    """One contract at 0.15: 0.008925 before its rounding to a direct member's $0.0001, 0.0090 after it. It settles, whichever
    of the records shows which, and the budget is charged the larger. So may the market's settlement show either; the P&L is
    figured with the fee the fill shows. (Until this version a settlement above the fills' own fees was taken as a sign that
    a fill was missing, and the P&L was never stated.)"""
    w = started(tmp_path, **level("yes", price="0.15"))
    w.k.lose_ack_after_create = True
    assert decide(w).status == L.UNKNOWN
    gone(w)
    w.k.view = edit(order={"taker_fees_dollars": order}, fill={"fee_cost": fill})
    apply(w, inspect(w))
    assert figures(one(w)) == (L.FILLED, D(1), D("0.15"), D(fill), D("0.1590")) and pr.exit_code(inspect(w)) == 0
    w.k.settled[BTC], shown = "yes", w.k.view
    w.k.view = lambda path, rows: [dict(r, fee_cost=settlement) for r in rows] if path.endswith("/settlements") else shown(path, rows)
    apply(w, inspect(w))
    assert pr.exit_code(inspect(w)) == 0 and reconcile.ticker_economics(ledger(w), BTC)["net_pnl"] == D(1) - D("0.15") - D(fill)


@pytest.mark.parametrize("fee,code", [("0.0036", 0), ("0.00366", 0), ("0.00367", 3), ("0.007", 3)])
def test_a_partial_fill_ends_with_a_settlement_whose_fee_only_rounding_sets_apart(tmp_path, fee, code):
    """0.40 of one contract at 0.15 and its answer lost: a fee of 0.00357, and 0.0036 once it is rounded. The settlement proves
    the count where its own fee is above the fill's by less than a unit. By more, a fill may be missing, and nothing settles."""
    w = started(tmp_path, **level("yes", price="0.15", count="0.40"))
    w.k.consume_depth = w.k.lose_ack_after_create = True
    assert decide(w).status == L.UNKNOWN
    gone(w)
    w.k.settled[BTC] = "yes"
    w.k.view = lambda path, rows: [dict(r, **({"fee_cost": fee} if path.endswith("/settlements") else {"fee_cost": "0.00357"} if path.endswith("/fills") else
                                              {"taker_fees_dollars": "0.00357"} if path.endswith("/orders") else {})) for r in rows]
    was, p = books(w), inspect(w)
    assert (bool(p.code), pr.exit_code(p)) == (not code, 3), pr.render(p)
    if code:
        assert f"the market's settlement reports fees of {fee}, and its own fills only 0.00357" in pr.render(p) and books(w) == was
        return
    apply(w, p)
    assert figures(one(w)) == (L.PARTIAL, D("0.40"), D("0.06"), D("0.00357"), D("0.06357")) and pr.exit_code(inspect(w)) == 0
    assert reconcile.ticker_economics(ledger(w), BTC)["net_pnl"] == D("0.40") - D("0.06357")


@pytest.mark.parametrize("order,code", [("0.0300", 3), ("0.0100", 1)])
def test_a_fee_total_that_rounding_does_not_explain_is_not_settled_by_the_markets_settlement(tmp_path, order, code):
    """Neither figure is chosen, before the market settled or after it: a settlement of exactly this fill, with no more fees
    than it shows, says nothing about the order's own total. The order keeps its reservation and no P&L is stated, until
    the two agree."""
    w = lost_ack(tmp_path)
    w.k.view = edit(order={"taker_fees_dollars": order})
    was = books(w)
    for settled in (False, True):
        if settled:
            w.k.settled[BTC] = "yes"
        p = inspect(w)
        assert (pr.exit_code(p), p.code) == (code, None) and f"reports fees of {order}, its fills 0.0200" in pr.render(p) and books(w) == was
        assert p.market["before"]["net_pnl"] is None and p.market["after"]["net_pnl"] is None
    w.k.view = None
    apply(w, inspect(w))
    assert figures(one(w)) == (L.FILLED, D(1), D("0.50"), D("0.02"), D("0.52")) and pr.exit_code(inspect(w)) == 0
    assert reconcile.ticker_economics(ledger(w), BTC)["net_pnl"] == D(1) - D("0.52")


@pytest.mark.parametrize("lag", [{"fee_late": True}, {"fee_late": True, "total_late": True}])
@pytest.mark.parametrize("counts,fees", [("gross", "position"), ("net", "position"), ("gross", "all")])
def test_a_fee_that_is_missing_beside_contracts_of_both_sides_is_never_taken_as_none(tmp_path, counts, fees, lag):
    """Two contracts of YES and one of NO, whose fill shows no fee yet. The market settles, and its settlement reports the
    fees of what was left after netting (or of every fill: its documentation leaves both open). That does not show the
    missing fee to be none: the order stays open and no P&L is stated until the fee is on record. (Until this version the
    P&L was stated $0.02 too high here.)"""
    w = started(tmp_path, asks=[(D("0.50"), D("10"))], bids=[(D("0.48"), D("10"))])
    assert decide(w).status == decide(w).status == L.FILLED
    w.k.lag_new_orders = lag
    assert decide(w, side="no").status == L.ACKED
    gone(w)
    w.k.settled[BTC], w.k.settlement_counts, w.k.settlement_fees = "yes", counts, fees
    was, p = books(w), inspect(w)
    assert (pr.exit_code(p), p.code) == (3, None) and "fee" in pr.render(p) and p.market["after"]["net_pnl"] is None and books(w) == was
    w.k.caught_up()
    apply(w, inspect(w))
    [_, _, no] = ledger(w).intents()
    assert figures(no) == (L.FILLED, D(1), D("0.52"), D("0.02"), D("0.54")) and pr.exit_code(inspect(w)) == 0
    assert reconcile.ticker_economics(ledger(w), BTC)["net_pnl"] == D(2) - D("0.50") * 2 - D("0.52") - D("0.06")


@pytest.mark.parametrize("price,orders,counted", [("0.50", 2, 1), ("0.05", 47, 47)])
def test_a_fee_that_the_markets_settlement_lacks_or_hides_is_waited_for(tmp_path, price, orders, counted):
    """Orders of one contract, all of one side. The last one's fee is not on record yet, nor in its own total. The settlement
    shows no more than the fills do: at 0.50 it is behind by the same fee, and at 0.05 it is complete, but forty-six fees
    rounded up make more than forty-seven before their rounding. It says nothing about the missing one. (Until this version
    it closed the order without it, and the P&L was stated too high.)"""
    w = started(tmp_path, asks=[(D(price), D(100))])
    w.k.fee_unit = finality.FEE_UNIT
    assert {decide(w, limit=price).status for _ in range(orders - 1)} == {L.FILLED}
    w.k.lag_new_orders = {"fee_late": True, "total_late": True}
    assert decide(w, limit=price).status == L.ACKED
    gone(w)
    w.k.settled[BTC] = "yes"
    fee = D("0.07") * D(price) * (1 - D(price)) * counted
    w.k.view = lambda path, rows: [dict(r, fee_cost=str(fee)) for r in rows] if path.endswith("/settlements") else rows
    was, p = books(w), inspect(w)
    listed = sum(D(w.k._listed_fill(f)["fee_cost"]) for f in w.k.fills)
    assert fee <= listed and (pr.exit_code(p), p.code) == (3, None) and "a fill of it shows no fee" in pr.render(p), pr.render(p)
    assert p.market["after"]["net_pnl"] is None and books(w) == was
    w.k.caught_up()
    w.k.view = None
    apply(w, inspect(w))
    paid = sum(D(f["fee_cost"]) for f in w.k.fills)
    assert paid > listed and pr.exit_code(inspect(w)) == 0
    assert reconcile.ticker_economics(ledger(w), BTC)["net_pnl"] == orders * (1 - D(price)) - paid


def test_a_least_fee_that_the_rule_does_not_miss_may_show_later_and_is_no_contradiction(tmp_path):
    """0.01 at 0.04 and 0.99 at 0.23: fees of 0.0001 and 0.0123, and the rule makes 0.0123 of the two. Without the first the
    order looks complete, and closes. It shows later: what was booked stands, a unit of a fee below what was paid. (Until this
    version the recovery called that a contradiction, for good.)"""
    w = started(tmp_path, asks=[(D("0.04"), D("0.01")), (D("0.23"), D("0.99"))])
    w.k.fee_unit, w.k.lose_ack_after_create = finality.FEE_UNIT, True
    assert decide(w, limit="0.23").status == L.UNKNOWN
    gone(w)
    w.k.view = lambda path, rows: [dict(r, taker_fees_dollars="0.0123") if path.endswith("/orders") else
                                   dict(r, fee_cost="0.0000") if path.endswith("/fills") and D(r["yes_price_dollars"]) == D("0.04") else r for r in rows]
    apply(w, inspect(w))
    was, cost = one(w), D("0.0004") + D("0.2277")
    assert figures(was) == (L.FILLED, D(1), cost, D("0.0123"), cost + D("0.0123")) and pr.exit_code(inspect(w)) == 0
    w.k.view = None
    p = inspect(w)
    assert (pr.exit_code(p), p.code, [i.verdict for i in p.items]) == (0, None, [pr.AGREES]) and sum(D(f["fee_cost"]) for f in w.k.fills) == D("0.0124")
    w.k.settled[BTC] = "yes"
    apply(w, inspect(w))
    assert one(w) == was and pr.exit_code(inspect(w)) == 0 and reconcile.ticker_economics(ledger(w), BTC)["net_pnl"] == 1 - cost - D("0.0123")
    w.k.view = lambda path, rows: [dict(r, fee_cost="0.0002") if path.endswith("/fills") and D(r["yes_price_dollars"]) == D("0.04") else r for r in rows]
    p = inspect(w)                                                         # a unit for each of its fills: no rounding explains it
    assert (pr.exit_code(p), p.code) == (1, None) and "differs from the exchange's" in pr.render(p)


@pytest.mark.parametrize("first,later", [("0.0090", "0.008925"), ("0.008925", "0.0090")])
def test_an_order_total_that_shows_the_other_rounding_later_changes_nothing(tmp_path, first, later):
    """The order's own record shows its fee before the rounding when the engine reads it and after it later, or the other
    way round. The record agrees both times: what was charged stands, and nothing is offered. (Until this version that
    was a difference to apply, and an apply could lower the charge.)"""
    w = started(tmp_path, **level("yes", price="0.15"))
    say = {"total": first}
    w.k.fee_step = D("0.0001")
    public = w.k._public
    w.k._public = lambda o: dict(public(o), taker_fees_dollars=say["total"])
    w.k.view = lambda path, rows: [dict(r, fee_cost="0.008925") for r in rows] if path.endswith(("/fills", "/settlements")) else rows
    assert decide(w).status == L.FILLED
    gone(w)
    was, say["total"] = one(w), later
    assert figures(was) == (L.FILLED, D(1), D("0.15"), D("0.008925"), D("0.15") + D(first))
    p = inspect(w)
    assert (pr.exit_code(p), p.code, [i.verdict for i in p.items]) == (0, None, [pr.AGREES])
    w.k.settled[BTC] = "yes"
    apply(w, inspect(w))
    assert one(w) == was and pr.exit_code(inspect(w)) == 0
    assert reconcile.ticker_economics(ledger(w), BTC)["net_pnl"] == D(1) - D("0.15") - D("0.008925")


@pytest.mark.parametrize("cost,charged", [("0.49995", "0.51995"), ("0.50", "0.5199"), ("0.50", "0.5201")])
def test_a_charge_stands_only_beside_the_cost_and_the_fee_it_was_made_of(tmp_path, cost, charged):
    """A made-up fault in the ledger: a cost $0.00005 too low, or a charge that is a whole unit off. The apply puts it right."""
    w = started(tmp_path, **level("yes"))
    assert decide(w).status == L.FILLED
    with w.led.tx() as db:
        db.execute("UPDATE intents SET actual_cost=?, charged=?", (cost, charged))
    gone(w)
    apply(w, inspect(w))
    assert figures(one(w)) == (L.FILLED, D(1), D("0.50"), D("0.02"), D("0.52")) and pr.exit_code(inspect(w)) == 0


@pytest.mark.parametrize("rate_on_record", [True, False])
def test_the_recovery_waits_for_the_fees_of_small_fills_too_and_not_for_one_that_a_rebate_took(tmp_path, rate_on_record):
    """Two answers that never arrived. One contract with a limit of 0.97 filled at 0.50 in 25 pieces, and no record shows a
    fee yet: it stays open until they do. One with a limit of 0.20 filled at 0.12 as 0.99 and 0.01, whose second piece
    rightly shows none: it settles. The same for a ledger that an older build wrote, without the fee rule's rate."""
    def run(name, pieces, price, limit, fair):
        w = in_pieces(tmp_path / name, pieces, started, price)
        w.k.lose_ack_after_create = True
        assert decide(w, limit=limit, fair=fair).status == L.UNKNOWN
        if not rate_on_record:
            with w.led.tx() as db:
                assert db.execute("DELETE FROM meta WHERE k LIKE ?", (L.FEE_RATE + "%",)).rowcount == 1
        return gone(w)
    w = run("late", ["0.04"] * 25, "0.50", "0.97", "0.999")
    no_fees(w)
    was, p = books(w), inspect(w)
    assert (pr.exit_code(p), p.code) == (3, None) and "a fill of it shows no fee" in pr.render(p) and books(w) == was
    del w.k._public
    w.k.view = None
    apply(w, inspect(w))
    assert figures(one(w)) == (L.FILLED, D(1), D("0.50"), D("0.0175"), D("0.5175")) and pr.exit_code(inspect(w)) == 0
    w = run("free", ["0.99", "0.01"], "0.12", "0.20", "0.70")
    apply(w, inspect(w))
    assert figures(one(w)) == (L.FILLED, D(1), D("0.12"), D("0.0074"), D("0.1274")) and pr.exit_code(inspect(w)) == 0


@pytest.mark.parametrize("listed", [True, False])
def test_the_final_report_names_the_open_order_of_an_engine_that_lost_its_storage(tmp_path, listed):
    """The disk failed for a moment, between the exchange's answer and its being stored: the engine is dead, and lists
    nothing any more. The report reads the ledger itself; where that fails too, the open orders are "not known", never
    "none". (Until this version the report of such a pilot said that nothing was open.)"""
    w = started(tmp_path, **level("yes"))
    real, w.led.note_acknowledged_fill = w.led.note_acknowledged_fill, broken_disk
    with pytest.raises(Exception, match="disk I/O error"):
        decide(w)
    w.led.note_acknowledged_fill = real
    held = one(w)
    assert w.session.engine.dead and held["status"] == L.SENT and D(held["charged"]) == D(held["reserved"]) and w.k.fills
    real = w.led.unresolved
    if not listed:
        failing = iter((broken_disk,))                                       # the first look at them fails; the report's own reads do not
        w.led.unresolved = lambda *a: next(failing, real)(*a)
    out = pilot_live._close(w.state, w.led, w.api, dict(why="fault: storage", session=w.session, result=None, rep=None), RUN, BTC, {})
    assert out["unresolved"] == ([held["intent_id"]] if listed else None) and out["halted"] and out["reconciled"] is False
    assert (f"order(s) without a final outcome: {[held['intent_id']]}" if listed else "could not be listed") in " ".join([out["halted"], *out["notes"]])
    assert one(w) == held


def test_an_order_whose_sender_was_killed_before_an_answer_was_stored_ends_with_kalshis_statement(tmp_path):
    """SENT, no answer on record, and the exchange lists it ended with 0.40 of 1 filled. (Until this version Kalshi's
    statement was refused for an order that is still SENT, and it could never end.)"""
    w = started(tmp_path, **level("yes", count="0.40"))
    w.k.consume_depth = w.k.lose_ack_after_create = True
    assert decide(w).status == L.UNKNOWN
    w.led.update_intent(one(w)["intent_id"], status=L.SENT)
    gone(w, minutes=24 * 60)
    p = inspect(w)
    assert (pr.exit_code(p), p.code) == (3, None) and "this proves nothing yet" in pr.render(p)
    says(w, one(w)["intent_id"], "0.40")
    assert one(w)["status"] == L.SENT and D(one(w)["charged"]) == D(one(w)["reserved"])
    apply(w, inspect(w))
    assert one(w)["status"] == L.PARTIAL and D(one(w)["filled_count"]) == D("0.40") and pr.exit_code(inspect(w)) == 0


@pytest.mark.parametrize("what", ["removed", "changed"])
def test_a_fill_the_ledger_holds_and_the_exchange_does_not_is_never_written_over(tmp_path, what):
    w = started(tmp_path, **level("yes"))
    assert decide(w).status == L.FILLED
    gone(w)
    w.k.view = (lambda path, rows: [] if path.endswith("/fills") else rows) if what == "removed" else edit(fill={"fee_cost": "0.0100"}, order={"taker_fees_dollars": "0.0100"})
    was = books(w)
    p = inspect(w)
    assert (pr.exit_code(p), p.code) == (1, None) and ("does not show" if what == "removed" else "differs from the exchange's") in pr.render(p)
    assert books(w) == was


def test_the_market_must_add_up_and_activity_outside_the_pilot_is_only_reported(tmp_path):
    w = lost_ack(tmp_path)
    for position, code in (("2.00", 1), ("-1.00", 1), (None, 3)):           # more than the fills, the other side, and none at all
        w.k.view = lambda path, rows, position=position: ([] if position is None else [dict(r, position_fp=position) for r in rows]) if path.endswith("/positions") else rows
        p = inspect(w)
        assert (pr.exit_code(p), p.code) == (code, None), pr.render(p)
    assert "the market may be settling" in pr.render(p)
    w.k.view = None
    w.k.settled[BTC] = "yes"
    w.k.view = lambda path, rows: [dict(r, revenue_dollars="2.0000") for r in rows] if path.endswith("/settlements") else rows
    p = inspect(w)
    assert (pr.exit_code(p), p.code) == (1, None) and "paid 2.0000; the exchange's own fills make 1.00" in pr.render(p)
    w.k.view, w.k.settled = None, {}
    w.k._order("user-A", 0, BTC, "someone-elses", "canceled", D(1), D(0))   # another program's order in the pilot's market
    p = inspect(w)
    assert (pr.exit_code(p), p.code) == (1, None) and "are not this pilot's" in pr.render(p)


# ------------------------------------------------------------------------------------------------ reads that fail
@pytest.mark.parametrize("fault", [429, 500, 503, 404, 403, TimeoutError("no answer"), ConnectionResetError("reset")])
@pytest.mark.parametrize("path", READS + ["/portfolio/positions"])
def test_a_read_that_fails_concludes_nothing_and_is_not_repeated(tmp_path, path, fault):
    w = lost_ack(tmp_path)
    was = books(w)
    w.k.faults[(DATA, "GET", path)] = fault
    n = len(w.k.log)
    p = inspect(w)
    asked = [r[2] for r in w.k.log[n:]]
    assert (pr.exit_code(p), p.code) == (3, None) and "NOT READ WHOLE" in pr.render(p) and "Not compared" in pr.render(p)
    assert asked.count(path) == 1 and asked[-1] == path                    # one try, and nothing is asked after it
    assert books(w) == was


@pytest.mark.parametrize("change", [{"fill_count_fp": None}, {"status": None}, {"client_order_id": None}, {"yes_price_dollars": "soon"}])
def test_a_record_without_what_the_check_needs_is_not_guessed(tmp_path, change):
    w = lost_ack(tmp_path)
    w.k.view = edit(order=change)
    p = inspect(w)
    assert (pr.exit_code(p), p.code) == (3, None) and "NOT READ WHOLE" in pr.render(p)


@pytest.mark.parametrize("row", ["x", None, 7, {"position_fp": "0.00", "market_result": "yes"}, {"ticker": None}], ids=["text", "null", "number", "no market", "null market"])
@pytest.mark.parametrize("path", ["/portfolio/settlements", "/portfolio/positions"])
def test_a_settlement_or_a_position_that_cannot_be_read_could_be_this_markets_and_concludes_nothing(tmp_path, path, row):
    w = lost_ack(tmp_path)
    was = books(w)
    w.k.view = lambda p, rows: [*rows, row] if p.endswith(path) else rows
    p = inspect(w)
    assert (pr.exit_code(p), p.code) == (3, None) and "NOT READ WHOLE" in pr.render(p), pr.render(p)
    assert f"a row of the exchange's list of {path.rsplit('/', 1)[1]} cannot be read" in pr.render(p) and books(w) == was
    w.k.view = lambda p, rows: [*rows, {"ticker": "KXOTHER-27JAN01-T1", "position_fp": "5.00"}] if p.endswith(path) else rows
    assert inspect(w).code is not None                                     # another market's row is not this market's business


def test_an_order_still_shown_resting_or_a_settlement_that_is_not_yes_or_no_waits(tmp_path):
    w = lost_ack(tmp_path)
    w.k.view = edit(order={"status": "resting"})
    p = inspect(w)
    assert (pr.exit_code(p), p.code) == (3, None) and "an immediate-or-cancel order does not stay so" in pr.render(p)
    w.k.settled[BTC] = "yes"
    w.k.view = lambda path, rows: [dict(r, market_result="void") for r in rows] if path.endswith("/settlements") else rows
    p = inspect(w)
    assert (pr.exit_code(p), p.code) == (3, None) and "only a yes or no settlement" in pr.render(p)


# ------------------------------------------------------------------------------------------------ whose account
def test_the_data_key_must_be_shown_to_read_the_runs_account_before_any_order_is_read(tmp_path):
    w = lost_ack(tmp_path)
    was = books(w)
    w.signers[DATA2] = w.k.add_key(DATA2, user="user-B", name="kt-data", scopes=("read",))        # another login's data key
    n = len(w.k.log)
    with pytest.raises(pr.Refused, match="it may read another account. No order was read"):
        inspect(w, data=DATA2)
    assert [r[2] for r in w.k.log[n:]] == ["/api_keys"]
    w.k.delete_key(DATA2)
    w.signers[DATA2] = w.k.add_key(DATA2, name="kt-data", scopes=("read",))                       # the same login's new data key
    p = inspect(w, data=DATA2)
    assert p.code and p.account == "a new data key, whose own key list shows the run's execution key"
    w.k.faults[(DATA2, "GET", "/api_keys")] = 403
    with pytest.raises(pr.Refused, match="its key list could not be read"):
        inspect(w, data=DATA2)
    w.k.faults.clear()
    w.k.delete_key(EXEC)                                                   # the run's execution key is gone from the list: not provable
    w.signers[EXEC2] = w.k.add_key(EXEC2, name="kt-execution", scopes=("read", "write::trade"), lock=0)
    with pytest.raises(pr.Refused, match="does not show the run's execution key"):
        inspect(w, data=DATA2)
    assert inspect(w).code                                                 # the run's own data key still is
    assert books(w) == was


def test_another_identity_on_the_order_is_a_contradiction_even_when_none_was_pinned(tmp_path):
    w = lost_ack(tmp_path)
    db = sqlite3.connect(os.path.join(w.state, "pilot.db"))
    db.execute("DELETE FROM meta WHERE k='exchange_user_id'")
    db.commit()
    db.close()
    assert inspect(w).code
    w.k.view = edit(order={"user_id": "user-B"})
    p = inspect(w)
    assert (pr.exit_code(p), p.code) == (1, None) and "is not the one the run's preview proved" in pr.render(p) and "user-B" not in pr.render(p)


# ------------------------------------------------------------------------------------------------ the files
def test_without_a_run_or_its_preview_or_its_ledger_it_refuses_before_any_key_is_loaded(tmp_path):
    def never():
        raise AssertionError("the client was asked for")
    state = tmp_path / "empty"
    state.mkdir()
    with pytest.raises(pr.Refused, match="there is no pilot ledger"):
        pr.inspect(never, str(state))
    assert os.listdir(state) == []                                         # an empty ledger is never made
    L.Ledger(str(state / "pilot.db"), writer=True).close()
    with pytest.raises(pr.Refused, match="there is nothing to recover"):
        pr.inspect(never, str(state))
    w = lost_ack(tmp_path)
    kept = open(os.path.join(w.state, "pilot.db"), "rb").read()
    for sql, why in (("DELETE FROM authorizations", "its account cannot be proven"),
                     ("UPDATE meta SET v=json_set(v,'$.rehearsal',json('true')) WHERE k='pilot_armed'", "a rehearsal's ledger"),
                     ("UPDATE meta SET v=json_set(v,'$.ticker','KXBTC15M-26DEC121515-00') WHERE k='pilot_armed'", "protected window")):
        db = sqlite3.connect(os.path.join(w.state, "pilot.db"))
        db.execute(sql)
        db.commit()
        db.close()
        with pytest.raises(Exception, match=why):
            pr.inspect(never, w.state, clock=w.clock)
        open(os.path.join(w.state, "pilot.db"), "wb").write(kept)
    os.remove(os.path.join(w.state, "pilot.db"))
    for side_file in ("pilot.db-wal", "pilot.db-shm"):
        if os.path.exists(os.path.join(w.state, side_file)):
            os.remove(os.path.join(w.state, side_file))
    with pytest.raises(pr.Refused, match=r"shows a run with 1 order\(s\): the ledger was removed"):
        pr.inspect(never, w.state, clock=w.clock)
    assert not os.path.exists(os.path.join(w.state, "pilot.db"))


def test_a_ledger_that_disagrees_with_the_pilots_own_record_is_only_reported(tmp_path):
    w = lost_ack(tmp_path)
    path = pilot_record.path_for(os.path.join(w.state, "pilot.db"))
    kept = open(path, "rb").read()
    lines = kept.splitlines(keepends=True)
    extra = json.dumps(dict(json.loads(lines[1]), intent_id="gone", client_order_id="kt-gone")).encode() + b"\n"
    for content, why in ((lines[0], "never saw reserved"), (kept + extra, "that this ledger does not hold"), (kept + b"{}\n", "never writes"),
                         (b"", "does not show this ledger's run"), (kept.replace(RUN.encode(), b"pilot-other"), "does not show this ledger's run")):
        open(path, "wb").write(content)
        p = inspect(w)
        assert (pr.exit_code(p), p.code) == (1, None) and why in pr.render(p), pr.render(p)
    open(path, "wb").write(kept)
    assert inspect(w).code


# ------------------------------------------------------------------------------------------------ interruption, two at once
def child(fn) -> int:
    """`fn` in a forked process; its exit status (negative: the signal that ended it)."""
    pid = os.fork()
    if pid == 0:
        code = 99
        try:
            code = fn()
        finally:
            os._exit(code)
    return os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1])


@pytest.mark.parametrize("at", ["fills", "intents", "settlements", "journal", "check"])
def test_a_process_killed_anywhere_inside_the_apply_leaves_the_ledger_as_it_was(tmp_path, at, monkeypatch):
    w = lost_ack(tmp_path)
    w.k.settled[BTC] = "yes"
    was, p = books(w), inspect(w)

    def killed():
        os.kill(os.getpid(), signal.SIGKILL)
    if at == "journal":
        monkeypatch.setattr(L.Ledger, "journal", lambda self, kind, body: killed())
    elif at == "check":
        real = pr._plan
        calls = []
        monkeypatch.setattr(pr, "_plan", lambda *a: (calls.append(1), killed() if len(calls) > 1 else None, real(*a))[2])
    else:                                                                  # the moment that table has been written
        real_ledger = L.Ledger.__init__

        def watched(self, *a, **k):
            real_ledger(self, *a, **k)
            self.db.set_trace_callback(lambda sql: killed() if at in ("settlements", "intents") and sql.startswith(("INSERT INTO settlements", "UPDATE intents")[at == "intents"])
                                       else (killed() if at == "fills" and sql.startswith("UPDATE intents") else None))
        monkeypatch.setattr(L.Ledger, "__init__", watched)
    assert child(lambda: (apply(w, p), 0)[1]) == -signal.SIGKILL
    monkeypatch.undo()
    assert books(w) == was                                                 # all of it undone, the fills included
    apply(w, inspect(w))                                                   # and a later run settles it, once
    assert figures(one(w)) == (L.FILLED, D(1), D("0.50"), D("0.02"), D("0.52")) and len(ledger(w).fills()) == 1
    assert child(lambda: (os.kill(os.getpid(), signal.SIGKILL), 0)[1]) == -signal.SIGKILL and pr.exit_code(inspect(w)) == 0


def test_an_apply_that_would_not_leave_the_ledger_in_agreement_undoes_itself(tmp_path, monkeypatch):
    w = lost_ack(tmp_path)
    was, p = books(w), inspect(w)
    real = pr._plan
    calls = []

    def later(*a):
        q = real(*a)
        calls.append(q)
        if len(calls) == 2:
            q.incomplete.append("made up: the second look does not agree")
        return q
    monkeypatch.setattr(pr, "_plan", later)
    with pytest.raises(L.LedgerError, match="would not agree"):
        apply(w, p)
    assert books(w) == was


def test_two_recoveries_at_once_apply_it_once(tmp_path):
    w = lost_ack(tmp_path)
    p = inspect(w)
    r, wr = os.pipe()

    def racer():
        os.read(r, 1)                                                      # both start on the same byte pair
        try:
            apply(w, p)
            return 0
        except (pr.Refused, L.SingleWriterError):
            return 2
    pids = []
    for _ in range(4):
        pid = os.fork()
        if pid == 0:
            code = 99
            try:
                code = racer()
            finally:
                os._exit(code)
        pids.append(pid)
    os.write(wr, b"....")
    codes = sorted(os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1]) for pid in pids)
    os.close(r)
    os.close(wr)
    assert codes == [0, 2, 2, 2]
    led = ledger(w)
    assert len(led.fills()) == 1 and figures(one(w)) == (L.FILLED, D(1), D("0.50"), D("0.02"), D("0.52"))
    assert led.db.execute("SELECT COUNT(*) FROM journal WHERE kind='pilot_recover'").fetchone()[0] == 1


def test_a_running_sender_is_never_disturbed_and_never_starts_during_a_recovery(tmp_path):
    w = lost_ack(tmp_path)
    p, was, n = inspect(w), books(w), len(w.k.log)
    with open(os.path.join(w.state, "sender.lock"), "a+") as fh:           # as `sender.run` holds it
        fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        for act in (lambda: inspect(w), lambda: apply(w, p)):
            with pytest.raises(pr.Refused, match="is running in this folder"):
                act()
    assert len(w.k.log) == n and books(w) == was                           # not one request was made of the account it is using
    held = []

    def connect():                                                         # the moment the exchange is read
        with open(os.path.join(w.state, "sender.lock"), "a+") as fh:
            try:
                fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                held.append(True)
        return client(w)
    pr.inspect(connect, w.state, clock=w.clock)
    assert held == [True]
    writer = L.Ledger(os.path.join(w.state, "pilot.db"), writer=True, clock=w.clock)              # another kt command on the ledger
    with pytest.raises(L.SingleWriterError):
        apply(w, p)
    writer.close()
    assert books(w) == was


# ------------------------------------------------------------------------------------------------ what it never does
def test_nothing_is_unhalted_rearmed_or_reset_and_the_pilot_stays_over(tmp_path):
    w = lost_ack(tmp_path)
    halt = ledger(w).halted()
    apply(w, inspect(w))
    led = ledger(w)
    assert led.halted() == halt and os.path.exists(w.stop) and not led.armed()
    a = led.db.execute("SELECT consumed_ts, revoked_ts FROM authorizations").fetchall()
    assert len(a) == 1 and a[0]["consumed_ts"]
    writer = L.Ledger(os.path.join(w.state, "pilot.db"), writer=True, clock=w.clock)
    writer.clear_halt("The Owner")                                         # the owner's own separate step: allowed now that nothing is open
    with pytest.raises(pilot.PilotBlocked, match="already been used"):
        pilot._check_market(w.api, writer, BTC)
    writer.close()
    p = pilot_record.blockers(ledger(w))
    assert p and "Budgets never reset" in p[0]
    before = len(posts(w))
    inspect(w)
    assert len(posts(w)) == before == 1 and [(m, p) for _k, m, p, *_ in w.k.log if m != "GET"] == [POST]


def test_the_command_refuses_what_it_was_not_given_before_a_key_is_loaded(tmp_path, capsys, monkeypatch):
    def cfg(reads, pilot=""):
        path = tmp_path / "c.toml"
        path.write_text(f'state_dir = "{tmp_path}"\n[production]\nread_enabled = {reads}\n{pilot}')
        return ["--config", str(path), "pilot", "recover"]
    monkeypatch.setattr(kc, "connect_recovery", lambda *a, **k: pytest.fail("a client was asked for"))
    assert cli.main(cfg("false")) == 2 and "production reads are disabled" in capsys.readouterr().out
    for words in (["--apply"], ["--apply", "--plan", "c"], ["--apply", "--by", "me"], ["--plan", "c"], ["--by", "me", "--plan", "c"]):
        assert cli.main(cfg("true") + words) == 2 and "all three are given" in capsys.readouterr().out
    assert cli.main(cfg("true")) == 2 and "there is nothing to recover" in capsys.readouterr().out
    isolated = cfg("true", f'[pilot]\nsender_state_dir = "{tmp_path}"\n')
    assert cli.main(isolated) == 2 and "there is nothing to recover" in capsys.readouterr().out        # this user owns the sender's folder
    monkeypatch.setattr(cli, "_sender_side", lambda cfg: False)                                        # another user's
    assert cli.main(isolated) == 2 and "sudo kt-exec-run pilot recover" in capsys.readouterr().out
