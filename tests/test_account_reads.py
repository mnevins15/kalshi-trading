"""What the account already holds is read strictly: an answer that cannot be read is never "nothing" (Prompt 30, N9).

The build before this one (84cf7f3) read the account's position and its resting orders leniently: an HTTP 404 was an
empty answer, a 200 answer without its list was an empty list, a page of orders without its cursor was the last page,
and the position was one page only. Stage B then went on as if the account held nothing in the market: a review showed
terms, a preview stored an approval and an execute SENT the one order. And after a fill, a position that answered 404
read as zero: a "position mismatch" that was none, and a halted record. `LENIENT_BEFORE` names the cases it took for
"nothing" (12 of the 36 below); the others it refused already, by an error of one kind or another.

Now each of those is "could not be read", and Stage B refuses on it before an approval is stored or used, before the
witness line, the order's record and its reservation: the one attempt is not spent. Every other protection is as it
was: the engine's own last look at the account (after the approval is used) blocks and halts, as it always did when
that read failed, and an order once on record is never sent again.

First the client's reads one by one, on scripted answers. Then the real CLI on the migrated layout, the real Stage A
and Stage B code and the real clients, signed by made-up keys, against the strict stand-in for Kalshi
(strict_kalshi.py), which answers one list as a test wrote it (`StrictKalshi.raw`). Offline: no credential is real and
no request leaves the process."""
import gc
import json
import signal
import sqlite3
from decimal import Decimal as D

import pytest

from kalshi_trading import kalshi_client as kc, ledger as L, stage_b_record as sbr
from kalshi_trading.exchange import ExchangeError, RateLimited
from kalshi_trading.modes import prodcheck
from test_prodcheck_review import SECRET, Host

POSITIONS, ORDERS = "/portfolio/positions", "/portfolio/orders"
KEY = {POSITIONS: "market_positions", ORDERS: "orders"}
UNREADABLE = "could not be read from the exchange"
UNUSED = "the one attempt is not used"


# ------------------------------------------------------------------------------------------------- the answers
def answers(status, payload):
    data = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
    return lambda query: (status, data)


def endless(key):
    return lambda query: (200, json.dumps({key: [], "cursor": str(int(query.get("cursor") or 0) + 1)}).encode())


def unreadable(route, ticker="T"):
    """name -> an answer to this list that says nothing about what the account holds."""
    key = KEY[route]
    cases = {
        "404": answers(404, {"error": {"code": "not_found"}}),
        "500": answers(500, {"error": {"code": "internal_server_error"}}),
        "503": answers(503, b"upstream connect error"),
        "429": answers(429, {"error": {"code": "too_many_requests"}}),
        "not JSON": answers(200, b"<html>502 Bad Gateway</html>"),
        "an empty body": answers(200, b""),
        "a list where an object is documented": answers(200, []),
        "null": answers(200, None),
        "an object without its list": answers(200, {"cursor": ""}),
        "a list that is no list": answers(200, {key: {}, "cursor": ""}),
        "a cursor that is no text": answers(200, {key: [], "cursor": 7}),
        "the same cursor again and again": answers(200, {key: [], "cursor": "again"}),
        "a new cursor without end": endless(key),
        "a row that is no record": answers(200, {key: ["x"], "cursor": ""}),
    }
    if route == POSITIONS:
        cases.update({
            "the market's row without its count": answers(200, {key: [{"ticker": ticker}], "cursor": ""}),
            "a count that is no number": answers(200, {key: [{"ticker": ticker, "position_fp": "many"}], "cursor": ""}),
            "two rows of the market": answers(200, {key: [{"ticker": ticker, "position_fp": "0.00"}] * 2, "cursor": ""}),
            "a row without its market": answers(200, {key: [{"position_fp": "0.00"}], "cursor": ""}),
        })
    else:
        order = {"order_id": "ord-x", "ticker": ticker, "status": "resting", "initial_count_fp": "1.00", "fill_count_fp": "0.00"}
        cases.update({
            "a page without its cursor": answers(200, {key: []}),      # required on orders; optional on positions (see below)
            "an order without its id": answers(200, {key: [{k: v for k, v in order.items() if k != "order_id"}], "cursor": ""}),
            "an order whose count is no number": answers(200, {key: [dict(order, fill_count_fp="some")], "cursor": ""}),
            "an order of another market": answers(200, {key: [dict(order, ticker="KXOTHER-27JAN01-T1")], "cursor": ""}),
        })
    return cases


# What 84cf7f3 took for "the account holds nothing here" and went on with (the defect): measured, by running these very
# cases against an untouched checkout of it (12 of the 36: its review showed terms, its preview stored an approval and its
# execute sent the order in each). Everything else in `unreadable` it refused already, as an error of one kind or
# another (an HTTP status, a JSON error, a missing field). It read one page of positions whatever the cursor said.
LENIENT_BEFORE = {POSITIONS: {"404", "an object without its list", "a list that is no list",
                              "a cursor that is no text", "the same cursor again and again", "a new cursor without end",
                              "two rows of the market", "a row without its market"},
                  ORDERS: {"404", "an object without its list", "a list that is no list", "a page without its cursor"}}
CASES = [(route, name) for route in (POSITIONS, ORDERS) for name in unreadable(route)]


@pytest.mark.parametrize("cursor, more", [(dict(cursor="next"), (True, True)), (dict(cursor=""), (False, False)), ({}, (True, False)), (dict(cursor=None), (False, False))],
                         ids=["another page", "the last page", "no cursor", "a cursor that is null"])
def test_each_page_is_handed_over_with_whether_the_list_goes_on_after_it(cursor, more):
    """A page of orders without the cursor that is required there is no last page, so nobody can say what would have come."""
    for path, key, goes_on in ((ORDERS, "orders", more[0]), ("/portfolio/settlements", "settlements", more[1])):
        seen, (api, _) = [], client({path: answers(200, {key: [], **cursor})})
        api.keep_rows(lambda path, query, rows, more: seen.append((path, rows, more)))
        try:
            api._page(path, {}, key)
        except ExchangeError:
            pass                                                     # what it is handed is the same whether the client can use it or not
        assert seen == [(path, [], goes_on)], (path, cursor)


def as_84cf7f3_read(route, answer) -> str:
    """What the older client made of one answer, by its own rules, written out here from its source (84cf7f3
    `kalshi_client.py`, `_get`, `get_position`, `_orders`): "nothing", "something" or "error"."""
    status, data = answer({})
    if status == 404:
        d = {}
    elif status != 200:
        return "error"
    else:
        try:
            d = json.loads(data)
        except ValueError:
            return "error"
    try:
        rows = d.get(KEY[route]) or []
        if route == POSITIONS:                                # one page; the first row of the market, whatever else there is
            return next(("nothing" if D(str(p["position_fp"])) == 0 else "something" for p in rows if p.get("ticker") == "T"), "nothing")
        for _ in range(50):
            for o in rows:
                _ = o["order_id"], o["ticker"], o["status"], D(str(o["initial_count_fp"])), D(str(o["fill_count_fp"]))
            if rows:
                return "something"
            if not d.get("cursor"):
                return "nothing"
            status, data = answer({"cursor": d["cursor"]})
            d = json.loads(data)
            rows = d.get(KEY[route]) or []
        return "error"
    except (KeyError, TypeError, AttributeError, ArithmeticError):
        return "error"


@pytest.mark.parametrize("route", [POSITIONS, ORDERS])
def test_the_cases_the_older_build_took_for_nothing_are_the_ones_named(route):
    """`LENIENT_BEFORE` against the older client's own rules, case by case: what is listed there is exactly what it read
    as an account that holds nothing (and then went on), no more and no less."""
    assert {name for name, answer in unreadable(route).items() if as_84cf7f3_read(route, answer) == "nothing"} == LENIENT_BEFORE[route]


# ------------------------------------------------------------------------------------------------- the client's reads
class Script:
    """A transport that answers each path as written: path -> (status, payload) or a function of the query."""

    def __init__(self, routes):
        self.routes, self.asked = routes, []

    def __call__(self, method, host, path, headers, body):
        import urllib.parse
        url = urllib.parse.urlsplit(path)
        route, query = url.path.removeprefix(kc.API_PREFIX), dict(urllib.parse.parse_qsl(url.query))
        self.asked.append((method, route, query))
        hit = self.routes[route]
        status, payload = hit(query) if callable(hit) else hit
        return status, payload if isinstance(payload, bytes) else json.dumps(payload).encode()


def client(routes):
    t = Script(routes)
    return kc.KalshiClient("prod", "prod-key-0123456789ab-sub0", "key-id", lambda message: "sig", transport=t), t


@pytest.mark.parametrize("route,name", CASES)
def test_the_client_never_reads_such_an_answer_as_nothing(route, name):
    c, _t = client({route: unreadable(route)[name]})
    read = (lambda: c.get_position("T")) if route == POSITIONS else (lambda: c.resting_orders("T"))
    with pytest.raises(ExchangeError) as e:
        read()
    assert isinstance(e.value, RateLimited) == (name == "429")               # a rate limit stays what it is to its callers


def test_the_position_is_zero_only_where_the_whole_list_holds_no_row_of_the_market():
    c, t = client({POSITIONS: (200, {"market_positions": [], "cursor": ""})})
    assert c.get_position("T") == D(0)
    assert t.asked == [("GET", POSITIONS, {"ticker": "T", "subaccount": "0", "limit": "200"})]
    c, _t = client({POSITIONS: (200, {"market_positions": [{"ticker": "T", "position_fp": "-2.00"}], "cursor": ""})})
    assert c.get_position("T") == D("-2.00")

    def paged(query):                    # the market's row is on the second page: the older build read one page, and zero
        if not query.get("cursor"):
            return 200, {"market_positions": [{"ticker": "KXOTHER-27JAN01-T1", "position_fp": "1.00"}], "cursor": "p2"}
        return 200, {"market_positions": [{"ticker": "T", "position_fp": "3.00"}], "cursor": ""}
    c, t = client({POSITIONS: paged})
    assert c.get_position("T") == D("3.00") and [q.get("cursor") for _m, _r, q in t.asked] == [None, "p2"]


def test_a_page_may_leave_its_cursor_out_only_where_the_documentation_makes_it_optional():
    """Get Positions and Get Settlements document `cursor` as optional ("An empty value of this field indicates there is no
    next page"): a page without it is the last one, and is read. Get Orders and Get Fills require it on every page: there
    a page without it is not that page. The error names the fields the answer held, and nothing of their content."""
    c, t = client({POSITIONS: (200, {"market_positions": [{"ticker": "T", "position_fp": "1.00"}], "event_positions": []})})
    assert c.get_position("T") == D("1.00") and len(t.asked) == 1
    c, _t = client({POSITIONS: (200, {"market_positions": [], "event_positions": []})})
    assert c.get_position("T") == D(0)
    c, _t = client({SETTLEMENTS: (200, {"settlements": []})})
    assert c.get_settlement("T") is None
    c, _t = client({ORDERS: (200, {"orders": [], "secret_thing": "S3CRET-VALUE"})})
    with pytest.raises(ExchangeError, match=r"the page holds no orders list or no cursor \(it holds: orders, secret_thing\)") as e:
        c.resting_orders("T")
    assert "S3CRET" not in str(e.value)
    c, _t = client({FILLS: (200, {"fills": []})})
    with pytest.raises(ExchangeError, match="no fills list or no cursor"):
        c.get_fills(order_id="o1")
    c, _t = client({POSITIONS: (200, {"event_positions": []})})               # the list itself is never optional
    with pytest.raises(ExchangeError, match=r"no market_positions list or no cursor \(it holds: event_positions\)"):
        c.get_position("T")


def test_a_null_cursor_is_the_documented_empty_value_and_the_end_on_every_list():
    """"An empty value of this field indicates there is no next page". Kept on purpose (`KalshiClient._page` says why): the
    field is there, and refusing it could leave the records of an order that was sent unread."""
    c, t = client({POSITIONS: (200, {"market_positions": [], "cursor": None}), SETTLEMENTS: (200, {"settlements": [], "cursor": None}),
                   ORDERS: (200, {"orders": [], "cursor": None}), FILLS: (200, {"fills": [FILL], "cursor": None}),
                   "/historical/fills": (200, {"fills": [], "cursor": None}), "/historical/orders": (200, {"orders": [], "cursor": None})})
    assert c.get_position("T") == D(0) and c.get_settlement("T") is None and c.resting_orders("T") == [] and c.account_identity() is None
    fills, more = c.get_fills(order_id="o1")
    assert len(fills) == 1 and more is None
    assert c.order_records("T", historical=True) == [] and c.fill_records(ticker="T", historical=True) == []
    assert len(t.asked) == 7                                                 # one page each


def test_resting_orders_are_read_to_the_end_of_the_list():
    order = {"order_id": "ord-1", "ticker": "T", "status": "resting", "initial_count_fp": "1.00", "fill_count_fp": "0.00"}

    def paged(query):
        if not query.get("cursor"):
            return 200, {"orders": [], "cursor": "p2"}
        return 200, {"orders": [order], "cursor": ""}
    c, t = client({ORDERS: paged})
    assert [o.order_id for o in c.resting_orders("T")] == ["ord-1"]
    assert [q.get("cursor") for _m, _r, q in t.asked] == [None, "p2"] and all(q["status"] == "resting" for _m, _r, q in t.asked)
    c, _t = client({ORDERS: (200, {"orders": [], "cursor": ""})})
    assert c.resting_orders("T") == []


BALANCE, FILLS, SETTLEMENTS = "/portfolio/balance", "/portfolio/fills", "/portfolio/settlements"
FILL = {"fill_id": "f1", "order_id": "o1", "ticker": "T", "outcome_side": "yes", "count_fp": "1.00", "yes_price_dollars": "0.1000",
        "no_price_dollars": "0.9000", "fee_cost": "0.0063"}


@pytest.mark.parametrize("name,route,answer,read", [
    ("a balance that answers 404", BALANCE, (404, {"error": {"code": "not_found"}}), lambda c: c.get_balance()),
    ("a balance without its amount", BALANCE, (200, {}), lambda c: c.get_balance()),
    ("a balance that is no number", BALANCE, (200, {"balance_dollars": "plenty"}), lambda c: c.get_balance()),
    ("a balance that is not JSON", BALANCE, (200, b"oops"), lambda c: c.get_balance()),
    ("fills that answer 404", FILLS, (404, {"error": {"code": "not_found"}}), lambda c: c.get_fills(order_id="o1")),
    ("fills without their list", FILLS, (200, {"cursor": ""}), lambda c: c.get_fills(order_id="o1")),
    ("fills without a cursor", FILLS, (200, {"fills": []}), lambda c: c.get_fills(order_id="o1")),
    ("a fill without its count", FILLS, (200, {"fills": [{k: v for k, v in FILL.items() if k != "count_fp"}], "cursor": ""}),
     lambda c: c.get_fills(order_id="o1")),
    ("a fill on neither side", FILLS, (200, {"fills": [dict(FILL, outcome_side="maybe")], "cursor": ""}), lambda c: c.get_fills(order_id="o1")),
    ("a fill without its fee", FILLS, (200, {"fills": [{k: v for k, v in FILL.items() if k != "fee_cost"}], "cursor": ""}),
     lambda c: c.get_fills(order_id="o1")),
    ("settlements that answer 404", SETTLEMENTS, (404, {"error": {"code": "not_found"}}), lambda c: c.get_settlement("T")),
    ("settlements without their list", SETTLEMENTS, (200, {"cursor": ""}), lambda c: c.get_settlement("T")),
    ("two settlements of the market", SETTLEMENTS, (200, {"settlements": [{"ticker": "T", "market_result": "yes", "revenue_dollars": "1.0000"}] * 2,
                                                            "cursor": ""}), lambda c: c.get_settlement("T")),
    ("a settlement that is no record", SETTLEMENTS, (200, {"settlements": ["x"], "cursor": ""}), lambda c: c.get_settlement("T")),
    ("a settlement without its market", SETTLEMENTS, (200, {"settlements": [{"market_result": "yes", "revenue_dollars": "1.0000"}], "cursor": ""}),
     lambda c: c.get_settlement("T")),
    ("a settlement without its payout", SETTLEMENTS, (200, {"settlements": [{"ticker": "T", "market_result": "yes"}], "cursor": ""}),
     lambda c: c.get_settlement("T")),
    ("orders that answer 404, asked who the account is", ORDERS, (404, {"error": {"code": "not_found"}}), lambda c: c.account_identity()),
    ("an order list without a cursor, asked who the account is", ORDERS, (200, {"orders": []}), lambda c: c.account_identity()),
    ("one order's answer without its order", ORDERS + "/o1", (200, {}), lambda c: c.get_order("o1")),
    ("one order's answer that is no order", ORDERS + "/o1", (200, {"order": {"order_id": "o1"}}), lambda c: c.get_order("o1")),
])
def test_the_accounts_other_reads_are_as_strict(name, route, answer, read):
    c, _t = client({route: answer})
    with pytest.raises(ExchangeError):
        read(c)


def test_what_a_404_still_means_where_the_documentation_gives_it_a_meaning():
    """One order by its id: "can briefly return 404 not_found or its previous state" (docs/KALSHI_API_NOTES.md). Its None
    is "this read does not show it", which no caller takes for "it does not exist" (`Engine._settle` waits; the
    recoveries keep the order open)."""
    c, _t = client({ORDERS + "/o1": (404, {"error": {"code": "not_found"}})})
    assert c.get_order("o1") is None
    c, _t = client({ORDERS: (200, {"orders": [], "cursor": ""})})
    assert c.account_identity() is None                                     # a readable, empty list: the account has no order yet
    c, _t = client({ORDERS: (200, {"orders": [{"order_id": "o1"}], "cursor": "more"})})
    assert c.account_identity() is None                                     # an order that names no user: nothing is pinned or claimed
    c, _t = client({SETTLEMENTS: (200, {"settlements": [], "cursor": ""})})
    assert c.get_settlement("T") is None                                    # a readable, empty list: not settled yet
    c, _t = client({FILLS: (200, {"fills": [FILL], "cursor": ""})})
    fills, more = c.get_fills(order_id="o1")
    assert more is None and [(f.count, f.price, f.fee) for f in fills] == [(D("1.00"), D("0.1000"), D("0.0063"))]


# ------------------------------------------------------------------------------------------------- Stage B, as its owner runs it
@pytest.fixture
def host(tmp_path, monkeypatch):
    return Host(tmp_path, monkeypatch)


def broken(host, route, hook, *, from_read=1):
    """The market's own reads of this list answer as `hook` says, from the `from_read`-th on (the account's identity
    read, which names no market, is never touched)."""
    seen = {"n": 0}

    def answer(query):
        if not query.get("ticker"):
            return None
        if route == ORDERS and query.get("status") != "resting":
            return None
        if route == ORDERS and "subaccount" not in query:     # the account-wide half of one look counts with its first half
            return hook(query) if seen["n"] >= from_read else None
        seen["n"] += 1 if not query.get("cursor") else 0
        return hook(query) if seen["n"] >= from_read else None
    host.k.raw[("GET", route)] = answer


def mended(host):
    host.k.raw.clear()


def record(host) -> dict:
    """What Stage B's record and the files beside it hold of an attempt."""
    gc.collect()
    led = L.Ledger(str(host.new_db), readonly=True)
    try:
        return dict(intents=[r["status"] for r in led.intents()], halted=led.halted(), armed=len(led.armed()),
                    approvals=led.db.execute("SELECT COUNT(*) FROM authorizations").fetchone()[0],
                    charged=led.charged(prodcheck.SCOPE), witness=len(sbr.witness_entries(str(host.new_dir))),
                    blocks=[b["reason"] for b in led.blocked()])
    finally:
        led.close()


NOTHING = dict(intents=[], halted=None, armed=0, approvals=0, charged=D(0), witness=0, blocks=[])


def writes(host, since=0):
    return [x for x in host.k.log[since:] if x[1] != "GET"]


def armed_host(host):
    """Switched on as the owner does it, both STOP switches removed: ready for a preview."""
    host.switch(True)
    host.on()
    host.stops(False)


@pytest.mark.parametrize("route,name", CASES)
def test_a_review_refuses_and_stores_nothing(host, route, name):
    broken(host, route, unreadable(route, host.T)[name])
    before, n = host.state(), len(host.k.log)
    rc, out, err = host.review()
    assert rc == 2 and out.startswith("REVIEW ONLY: REFUSED"), out + err
    assert UNREADABLE in out and UNUSED in out and not SECRET.search(out + err)
    assert host.state() == before and not writes(host, n)


@pytest.mark.parametrize("route,name", CASES)
def test_a_preview_refuses_and_stores_no_approval(host, route, name):
    armed_host(host)
    broken(host, route, unreadable(route, host.T)[name])
    n = len(host.k.log)
    rc, text = host.preview_now()
    assert rc == 2 and UNREADABLE in text and UNUSED in text, text
    assert record(host) == NOTHING and not writes(host, n) and not host.term.shown


@pytest.mark.parametrize("route,name", CASES)
def test_an_execute_refuses_before_its_approval_is_used_and_before_anything_is_on_record(host, route, name):
    armed_host(host)
    rc, p = host.preview_now("0.15")
    assert rc == 0, p
    broken(host, route, unreadable(route, host.T)[name])
    n = len(host.k.log)
    rc, out, err = host.execute("kt-exec", p["approval_phrase"])
    assert rc == 2 and UNREADABLE in err and UNUSED in err, out + err      # 2: nothing was put on record, nothing was sent
    assert "CheckRefused" in err and not SECRET.search(out + err)
    # No order, no witness line, no reservation, no halt; the approval was not used (it expires as it would have).
    assert record(host) == dict(NOTHING, armed=1, approvals=1) and not writes(host, n)
    # The one attempt is still there to make: the account reads again, and the order is sent once.
    mended(host)
    rc, out, err = host.execute("kt-exec", p["approval_phrase"])
    assert rc == 0, out + err
    assert record(host) == dict(intents=[L.FILLED], halted=None, armed=0, approvals=1, charged=record(host)["charged"],
                                witness=1, blocks=[])
    assert [x[2] for x in writes(host, n)] == ["/portfolio/events/orders"]


def test_a_position_on_a_later_page_of_the_list_is_seen(host):
    """The market's row is on the second page. The older build read the first page only, and zero."""
    def paged(query):
        if not query.get("cursor"):
            return 200, json.dumps({"market_positions": [{"ticker": "KXOTHER-27JAN01-T1", "position_fp": "1.00"}], "cursor": "p2"}).encode()
        return 200, json.dumps({"market_positions": [{"ticker": host.T, "position_fp": "3.00"}], "cursor": ""}).encode()
    broken(host, POSITIONS, paged)
    before = host.state()
    rc, out, err = host.review()
    assert rc == 2 and "already holds a position in this market" in out, out + err
    armed_host(host)
    rc, text = host.preview_now()
    assert rc == 2 and "already holds a position in this market" in text
    assert record(host) == NOTHING and not writes(host) and host.state()["rows"]["intents"] == before["rows"]["intents"]


# ------------------------------------------------------------------------------------------------- the engine's own last look
@pytest.mark.parametrize("route,name", [(POSITIONS, "404"), (ORDERS, "404"), (ORDERS, "a page without its cursor"),
                                        (POSITIONS, "an object without its list"), (POSITIONS, "500"), (ORDERS, "429")])
def test_the_engines_last_look_blocks_and_halts_with_nothing_on_record_and_the_attempt_is_still_unused(host, route, name):
    """The account reads at the preview and at the execute's own look, and not at the engine's, a moment later and after
    the approval was used. As ever when that read fails: the order is blocked and the record halts (for the owner to
    look at; `clear-halt` is theirs alone). What is new: a 404 or a page that is not the documented one is such a
    failure. Nothing is on record, so the one attempt is not spent."""
    armed_host(host)
    rc, p = host.preview_now("0.15")
    assert rc == 0, p
    broken(host, route, unreadable(route, host.T)[name], from_read=2)       # the execute's own look is the first read
    n = len(host.k.log)
    rc, out, err = host.execute("kt-exec", p["approval_phrase"])
    assert rc == 1 and "No order was sent" in out and "STAGE B'S RECORD IS HALTED" in out, out + err
    now = record(host)
    assert now["halted"].startswith("external_activity_or_drift: cannot read account state") and now["blocks"] == ["external_activity_or_drift"]
    assert (now["intents"], now["witness"], now["charged"], now["armed"]) == ([], 0, D(0), 0) and not writes(host, n)
    # Halted: nothing goes on until the owner has looked and cleared it. Then the one attempt is made, once.
    mended(host)
    rc, text = host.preview_now()
    assert rc == 2 and "halted" in text.lower()
    rc, out, err = host.run("kt-exec", "clear-halt", "--db", str(host.new_db), "--by", "The Owner")
    assert rc == 0, out + err
    rc, p = host.preview_now("0.15")
    assert rc == 0, p
    rc, out, err = host.execute("kt-exec", p["approval_phrase"])
    assert rc == 0, out + err
    assert record(host)["intents"] == [L.FILLED] and [x[2] for x in writes(host, n)] == ["/portfolio/events/orders"]


# ------------------------------------------------------------------------------------------------- after the order
@pytest.mark.parametrize("name", ["404", "500", "an object without its list", "not JSON"])
def test_a_position_that_cannot_be_read_after_a_fill_is_no_mismatch_and_halts_nothing(host, name):
    """The order filled and its fills add up. The position, which Stage B's proof compares with them, cannot be read.
    The older build read a 404 there as a position of zero: "position mismatch", a halted record and a proof refused
    for a reason that was none. Now it is what it is: not read, not proven yet, and provable later, read-only."""
    armed_host(host)
    rc, p = host.preview_now("0.15")
    assert rc == 0, p
    broken(host, POSITIONS, unreadable(POSITIONS, host.T)[name], from_read=3)       # execute's look, the engine's, then the proof's
    n = len(host.k.log)
    rc, out, err = host.execute("kt-exec", p["approval_phrase"])
    assert rc == 3 and "STAGE B IS NOT PROVEN" in out and "could not read position" in out, out + err
    now = record(host)
    assert now["intents"] == [L.FILLED] and now["halted"] is None and now["witness"] == 1
    assert [x[2] for x in writes(host, n)] == ["/portfolio/events/orders"]
    assert "position mismatch" not in out and sbr_proof(host) is None
    # Later, read-only, once the position reads: `recover` plans the proof from the same fills, and the owner's apply
    # stores it. Nothing is sent again, and nothing else in the record changes.
    mended(host)
    host.stops(True)
    rc, out, err = host.run("kt-exec", "prodcheck", "recover")
    assert "Traceback" not in out + err, out + err
    r = json.loads(out[out.index("{"):out.rindex("}") + 1])
    assert r["plan"] and f"--apply --plan {r['plan']}" in out and sbr_proof(host) is None, out
    rc, out, err = host.run("kt-exec", "prodcheck", "recover", "--apply", "--plan", r["plan"], "--by", "The Owner")
    assert rc == 0, out + err
    proof = sbr_proof(host)
    assert proof and proof["proven"] is True and D(proof["position"]) == D(proof["filled"]) == D(1)
    now = record(host)
    assert now["intents"] == [L.FILLED] and now["halted"] is None and now["witness"] == 1
    assert [x[2] for x in writes(host, n)] == ["/portfolio/events/orders"]


def positions(*counts):
    """A position list's answer holding the market's row with each of `counts` in turn, the last one from then on
    ("0": no row of the market, which is how the exchange lists nothing held)."""
    left = list(counts)

    def hook(query):
        c = left.pop(0) if len(left) > 1 else left[0]
        if c is None:
            return None                                                     # as the exchange really stands
        if isinstance(c, tuple):
            return c                                                        # an answer as it is: (status, bytes)
        rows = [] if c == "0" else [{"ticker": query["ticker"], "position_fp": c}]
        return 200, json.dumps({"market_positions": rows, "event_positions": [], "cursor": ""}).encode()
    return hook


def proof_reads(host, since):
    """How often the position was asked after the order was sent."""
    log = host.k.log[since:]
    sent = next(i for i, x in enumerate(log) if x[1] == "POST")
    return sum(1 for x in log[sent + 1:] if x[1] == "GET" and x[2] == POSITIONS)


# ---- whose account this is: read while the approval is still unused (and again as the engine starts)
IDENTITY_UNREADABLE = [
    ("404", (404, b'{"error": {"code": "not_found"}}')),
    ("a page without its cursor", (200, b'{"orders": []}')),
    ("a first order that is no record", (200, b'{"orders": ["x"], "cursor": ""}')),
    ("503", (503, b"upstream")),
    ("429", (429, b'{"error": {"code": "too_many_requests"}}'))]


def identity_answers(host, answer, *, from_read=1):
    """The account's identity read (its newest order, no market named) answers so, from the `from_read`-th on."""
    seen = {"n": 0}

    def hook(query):
        if query.get("ticker") or query.get("limit") != "1":
            return None
        seen["n"] += 1
        return answer if seen["n"] >= from_read else None
    host.k.raw[("GET", ORDERS)] = hook
    return seen


@pytest.mark.parametrize("name,answer", IDENTITY_UNREADABLE, ids=[n for n, _a in IDENTITY_UNREADABLE])
def test_an_identity_that_cannot_be_read_refuses_the_execute_and_leaves_its_approval_unused(host, name, answer):
    armed_host(host)
    rc, p = host.preview_now("0.15")
    assert rc == 0, p
    identity_answers(host, answer)
    n = len(host.k.log)
    rc, out, err = host.execute("kt-exec", p["approval_phrase"])
    assert rc == 2 and "whose account this is could not be read" in err and UNUSED in err, out + err
    assert "The approval you typed was not used." in out and "used up" not in out + err
    assert not writes(host, n) and record(host) == dict(NOTHING, armed=1, approvals=1)
    host.k.raw.clear()                                            # readable again: the same approval is good, once
    rc, out, err = host.execute("kt-exec", p["approval_phrase"])
    assert rc == 0, out + err
    assert [x[1] for x in writes(host, n)] == ["POST"] and record(host)["intents"] == ["FILLED"]


def test_an_identity_that_cannot_be_read_as_the_engine_starts_says_that_the_approval_is_used_up(host):
    """Readable before the approval was used, and not a moment later: nothing is on record, the attempt is unused, and
    the command says that this approval is gone."""
    armed_host(host)
    rc, p = host.preview_now("0.15")
    assert rc == 0, p
    seen = identity_answers(host, (503, b"upstream"), from_read=2)
    n = len(host.k.log)
    rc, out, err = host.execute("kt-exec", p["approval_phrase"])
    assert rc == 2 and seen["n"] == 2 and "HTTP 503" in err, out + err
    assert "The approval you typed is used up" in out and "was not used" not in out
    assert not writes(host, n) and record(host) == dict(NOTHING, approvals=1)
    host.k.raw.clear()
    rc, out, err = host.execute("kt-exec", p["approval_phrase"])
    assert rc == 2 and not writes(host, n) and record(host) == dict(NOTHING, approvals=1)     # never good again
    rc, p = host.preview_now("0.15")                              # a new preview is, and the one attempt is still there
    assert rc == 0, p


class CutShort:
    """A ledger's own connection, on which the next write that names `of` ends as `how` says, after its last statement: by a
    signal, or by a COMMIT that fails. Either way the connection takes the write back, as sqlite3 does it (that `Ledger.tx`
    leaves no other way for a signal is shown with real ones, in test_engine_safety). Everything else goes through."""

    def __init__(self, db, of, how):
        self._db, self._of, self._how, self._seen, self.cut = db, of, how, False, 0

    def execute(self, sql, *a):
        self._seen = self._seen or self._of in sql
        return self._db.execute(sql, *a)

    def __enter__(self):
        self._db.__enter__()
        return self

    def __exit__(self, *exc):
        if not self._seen or self.cut:
            return self._db.__exit__(*exc)
        self.cut += 1
        try:
            if self._how == "a COMMIT that fails":
                raise sqlite3.OperationalError("database or disk is full")
            signal.raise_signal(signal.SIGINT)          # the command's own handler takes it from here
        except BaseException as e:
            self._db.__exit__(type(e), e, e.__traceback__)
            raise

    def __getattr__(self, name):
        return getattr(self._db, name)


def cut_short(monkeypatch, of, how):
    """Every ledger opened from here on for writing has such a connection. The list holds them."""
    made, real = [], L.Ledger.__init__

    def opened(self, *a, **k):
        real(self, *a, **k)
        if not k.get("readonly"):
            self.db = CutShort(self.db, of, how)
            made.append(self.db)
    monkeypatch.setattr(L.Ledger, "__init__", opened)
    return made


@pytest.mark.parametrize("how", ["Ctrl-C", "a COMMIT that fails"])
def test_an_approval_whose_use_was_cut_short_at_its_commit_is_said_to_be_unused_as_the_record_has_it(host, how):
    """The approval is marked used in one write, and that write's COMMIT never happened: the record still holds the
    approval open, and the same phrase is good until it expires. The command said "used up: nothing can be sent with it
    any more", read on its own connection, where the write still showed (found by the second independent review)."""
    armed_host(host)
    rc, p = host.preview_now("0.15")
    assert rc == 0, p
    n = len(host.k.log)
    with pytest.MonkeyPatch.context() as broken:
        made = cut_short(broken, "SET consumed_ts", how)
        rc, out, err = host.execute("kt-exec", p["approval_phrase"])
    assert sum(db.cut for db in made) == 1 and rc == 2 and not writes(host, n), out + err
    assert "The approval you typed was not used." in out and "used up" not in out + err, out + err
    assert ("Stopped (SIGINT)" in out) is (how == "Ctrl-C") and ("disk is full" in err) is (how != "Ctrl-C")
    assert record(host) == dict(NOTHING, armed=1, approvals=1)    # and that is what the record holds
    rc, out, err = host.execute("kt-exec", p["approval_phrase"])
    assert rc == 0, out + err                                     # the words were true: it was still good, for one order
    assert [x[1] for x in writes(host, n)] == ["POST"] and record(host)["intents"] == ["FILLED"]


@pytest.mark.parametrize("how", ["Ctrl-C", "a COMMIT that fails"])
def test_a_reservation_cut_short_at_its_commit_is_not_said_to_be_on_record(host, how):
    """The same a moment later, at the write that puts the order on record: the attempt's line is in the witness file by
    then, so the one attempt is spent, the command says so, and it does not say that an order is on record. What the command
    writes after it, its own disarming, is stored: a write left open here would have refused it."""
    armed_host(host)
    rc, p = host.preview_now("0.15")
    assert rc == 0, p
    n = len(host.k.log)
    with pytest.MonkeyPatch.context() as broken:
        made = cut_short(broken, "INSERT INTO intents", how)
        rc, out, err = host.execute("kt-exec", p["approval_phrase"])
    assert sum(db.cut for db in made) == 1 and rc == 2 and not writes(host, n), out + err
    assert ("Stopped (SIGINT) before any order was put on record: no order was sent." in out if how == "Ctrl-C" else "disk is full" in err), out + err
    assert "The approval you typed is used up" in out and "The one attempt is spent all the same" in out, out + err
    assert "STOPPED AFTER ITS ORDER WAS PUT ON RECORD" not in out
    assert record(host) == dict(NOTHING, approvals=1, witness=1)


def test_another_accounts_identity_still_halts_the_record_at_the_engines_start(host):
    armed_host(host)
    rc, p = host.preview_now("0.15")
    assert rc == 0, p
    identity_answers(host, (200, json.dumps({"orders": [dict(user_id="somebody-else")], "cursor": ""}).encode()))
    n = len(host.k.log)
    led = L.Ledger(str(host.new_db), readonly=True)
    pinned = led.get_meta("exchange_user_id")
    led.close()
    if pinned is None:                                            # this rig's account has no order yet: pin one first, as a Stage A would
        led = L.Ledger(str(host.new_db), writer=True)
        led.set_meta("exchange_user_id", "this-account")
        led.close()
    rc, out, err = host.execute("kt-exec", p["approval_phrase"])
    now = record(host)
    assert rc == 2 and "identity does not match" in err and not writes(host, n)
    assert "identity does not match" in (now["halted"] or "") and now["intents"] == [] and now["witness"] == 0
    assert "The approval you typed is used up" in out


@pytest.fixture
def waits(monkeypatch):
    from kalshi_trading.modes import stage_b_recovery
    out = []
    monkeypatch.setattr(stage_b_recovery, "_sleep", out.append)
    return out


@pytest.mark.parametrize("actual,want,is_behind", [
    ("0", "1", True), ("0.50", "1", True), ("0.99", "1", True), ("1", "1", False), ("1.01", "1", False), ("2", "1", False),
    ("-0.01", "1", False), ("-1", "1", False),
    ("0", "-1", True), ("-0.50", "-1", True), ("-1", "-1", False), ("-2", "-1", False), ("0.01", "-1", False), ("1", "-1", False),
    ("0", "3", True), ("2", "3", True), ("3", "3", False), ("4", "3", False),
    ("0", "0", False), ("1", "0", False), ("-1", "0", False)])
def test_what_counts_as_a_position_list_that_is_behind_the_fills(actual, want, is_behind):
    """Only fewer contracts of the fills' own side, down to none, is a list that has not caught up. The fills' own count
    is the proof; more than it, or anything on the other side, is a mismatch at the first read."""
    from kalshi_trading.modes import stage_b_recovery
    assert stage_b_recovery.behind(D(actual), D(want)) is is_behind


def test_a_position_list_behind_the_fill_for_a_moment_is_read_again_and_the_proof_is_made(host, waits):
    """Kalshi documents that its lists can be behind a write for a moment ("There is typically a short delay before
    exchange events are reflected in the API endpoints", no bound stated). Here the position list shows nothing at the
    proof's first two reads and the filled contract at its third: the proof is made from that third read, which equals
    the fills, and nothing halts. What was read, and that it was read again, is in the record's journal."""
    from kalshi_trading.modes import stage_b_recovery
    armed_host(host)
    rc, p = host.preview_now("0.15")
    assert rc == 0, p
    broken(host, POSITIONS, positions("0", "0", None), from_read=3)         # the terms' read and the engine's are as ever
    n = len(host.k.log)
    rc, out, err = host.execute("kt-exec", p["approval_phrase"])
    assert rc == 0 and "HALTED" not in out, out + err
    now = record(host)
    proof = sbr_proof(host)
    assert now["intents"] == [L.FILLED] and now["halted"] is None
    assert proof and proof["proven"] is True and D(proof["position"]) == D(proof["filled"]) == D(1)
    assert proof_reads(host, n) == 3 and waits == [stage_b_recovery.POSITION_WAIT_S] * 2
    led = L.Ledger(str(host.new_db), readonly=True)
    try:
        kept = [json.loads(r["body"]) for r in led.db.execute("SELECT body FROM journal WHERE kind=?", (stage_b_recovery.POSITION_READS_KIND,))]
    finally:
        led.close()
    assert len(kept) == 1 and [D(x) for x in kept[0]["read"]] == [D(0), D(0), D(1)] and D(kept[0]["want"]) == D(1)
    assert [x[2] for x in writes(host, n)] == ["/portfolio/events/orders"]  # one order, nothing sent again


# A NO contract is held as a negative position. (side, count, [(YES price, size) the order can take], filled, position,
# what a list that is behind shows first)
KINDS_OF_FILL = {
    "YES, part of the order": ("yes", "3", [(D("0.10"), D("2"))], "2.00", "2", ("0", "1.00")),
    "NO, the whole order": ("no", "1", [(D("0.90"), D("5"))], "1.00", "-1", ("0", "0")),
    "NO, part of the order": ("no", "3", [(D("0.90"), D("1")), (D("0.87"), D("1.50"))], "2.50", "-2.50", ("0", "-1.00")),
}


@pytest.mark.parametrize("name", KINDS_OF_FILL)
def test_a_list_behind_the_fill_is_read_again_for_a_no_order_and_a_partly_filled_one_too(host, waits, name):
    """The same as above, end to end, for the other three kinds of fill: the proof is made from the read that equals the
    fills (a NO order's is negative), and what the order did not buy is not waited for."""
    from kalshi_trading.modes import stage_b_recovery
    side, count, book, filled, position, first = KINDS_OF_FILL[name]
    armed_host(host)
    (host.k.asks if side == "yes" else host.k.bids)[host.T] = book
    host.k.partial_status = "canceled"                                      # the rest of an IOC order is cancelled
    rc, p = host.preview_now("0.15", side=side, count=count)
    assert rc == 0, p
    broken(host, POSITIONS, positions(*first, None), from_read=3)
    n = len(host.k.log)
    rc, out, err = host.execute("kt-exec", p["approval_phrase"])
    assert rc == 0 and "HALTED" not in out, out + err
    now, proof = record(host), sbr_proof(host)
    assert now["halted"] is None and len(now["intents"]) == 1 and now["intents"] != [L.UNKNOWN]
    assert proof["proven"] is True and D(proof["position"]) == D(position) and D(proof["filled"]) == D(filled) == abs(D(position))
    assert proof_reads(host, n) == 3 and waits == [stage_b_recovery.POSITION_WAIT_S] * 2
    assert [x[2] for x in writes(host, n)] == ["/portfolio/events/orders"]


@pytest.mark.parametrize("shown,why", [("1.00", "the other side"), ("-2.00", "more than the fills make")])
def test_a_no_orders_position_on_the_other_side_or_beyond_the_fills_halts_at_the_first_read(host, waits, shown, why):
    armed_host(host)
    host.k.bids[host.T] = [(D("0.90"), D("5"))]
    rc, p = host.preview_now("0.15", side="no")
    assert rc == 0, p
    broken(host, POSITIONS, positions(shown), from_read=3)
    n = len(host.k.log)
    rc, out, err = host.execute("kt-exec", p["approval_phrase"])
    now = record(host)
    assert rc == 1 and "STAGE B'S RECORD IS HALTED" in out, out + err
    assert f"is {shown} and the reconciled fills make -1.00" in now["halted"]
    assert sbr_proof(host) is None and proof_reads(host, n) == 1 and waits == []


@pytest.mark.parametrize("shown,why", [("2.00", "more than the fills make"), ("-1.00", "the other side"), ("1.50", "more, by a fraction")])
def test_a_position_that_is_not_merely_behind_halts_at_the_first_read(host, waits, shown, why):
    """A list that is catching up can only show less of what was bought. More than the fills, or the other side, is
    something else in this market: it halts at once, as it always did, without a second read."""
    armed_host(host)
    rc, p = host.preview_now("0.15")
    assert rc == 0, p
    broken(host, POSITIONS, positions(shown), from_read=3)
    n = len(host.k.log)
    rc, out, err = host.execute("kt-exec", p["approval_phrase"])
    assert rc == 1 and "STAGE B'S RECORD IS HALTED" in out, out + err
    now = record(host)
    assert now["intents"] == [L.FILLED] and "the position on" in now["halted"] and "read" not in now["halted"].split("fills make")[1]
    assert sbr_proof(host) is None and proof_reads(host, n) == 1 and waits == []


def test_a_position_behind_and_then_past_the_fills_halts_and_is_never_a_proof(host, waits):
    armed_host(host)
    rc, p = host.preview_now("0.15")
    assert rc == 0, p
    broken(host, POSITIONS, positions("0", "2.00"), from_read=3)
    n = len(host.k.log)
    rc, out, err = host.execute("kt-exec", p["approval_phrase"])
    assert rc == 1 and "STAGE B'S RECORD IS HALTED" in out, out + err
    now = record(host)
    assert "is 2.00 and the reconciled fills make 1.00 (read 2 times" in now["halted"] and "behind" not in now["halted"]
    assert sbr_proof(host) is None and proof_reads(host, n) == 2 and len(waits) == 1


@pytest.mark.parametrize("answer", [(404, b'{"error": {"code": "not_found"}}'), (503, b"upstream"), (200, b'{"cursor": ""}')])
def test_a_position_behind_and_then_unreadable_is_not_proven_and_not_halted(host, waits, answer):
    """The re-read is the same strict read: an answer that cannot be read is neither a zero nor a mismatch. The order
    stands as filled, nothing is halted, and the proof waits for the owner's `recover` (exit 3: not proven yet)."""
    armed_host(host)
    rc, p = host.preview_now("0.15")
    assert rc == 0, p
    broken(host, POSITIONS, positions("0", answer), from_read=3)
    n = len(host.k.log)
    rc, out, err = host.execute("kt-exec", p["approval_phrase"])
    assert rc == 3 and "HALTED" not in out, out + err
    now = record(host)
    assert now["intents"] == [L.FILLED] and now["halted"] is None and sbr_proof(host) is None
    assert proof_reads(host, n) == 2 and len(waits) == 1
    assert [x[2] for x in writes(host, n)] == ["/portfolio/events/orders"]


def test_a_position_list_that_stays_behind_the_fill_halts_as_before_and_the_proof_is_made_after_the_owners_review(host, waits):
    """If the position list still shows nothing after the proof's last read (four reads, a second apart), the proof
    step halts the record, as it always did for a mismatch (a halt is the owner's to clear). The attempt is not lost:
    once the list has caught up, `recover` plans the proof and the owner's apply stores it. Nothing is sent twice."""
    from kalshi_trading.modes import stage_b_recovery
    armed_host(host)
    rc, p = host.preview_now("0.15")
    assert rc == 0, p
    broken(host, POSITIONS, positions("0"), from_read=3)                    # behind at every read of the proof
    n = len(host.k.log)
    rc, out, err = host.execute("kt-exec", p["approval_phrase"])
    assert rc == 1 and "STAGE B'S RECORD IS HALTED" in out, out + err
    now = record(host)
    assert now["intents"] == [L.FILLED] and "the position on" in now["halted"] and sbr_proof(host) is None
    assert "read 4 times, 1 s apart, and still behind the fills" in now["halted"]
    assert proof_reads(host, n) == stage_b_recovery.POSITION_READS == 4 and waits == [1.0, 1.0, 1.0]
    mended(host)                                                            # the list has caught up
    host.stops(True)
    rc, out, err = host.run("kt-exec", "prodcheck", "recover")
    r = json.loads(out[out.index("{"):out.rindex("}") + 1])
    assert r["plan"] and "The record is halted" in out, out + err
    rc, out, err = host.run("kt-exec", "prodcheck", "recover", "--apply", "--plan", r["plan"], "--by", "The Owner")
    assert rc == 0, out + err
    assert sbr_proof(host)["proven"] is True and record(host)["halted"]     # proven; the halt stays until the owner clears it
    rc, out, err = host.run("kt-exec", "clear-halt", "--db", str(host.new_db), "--by", "The Owner")
    assert rc == 0 and record(host)["halted"] is None, out + err
    assert [x[2] for x in writes(host, n)] == ["/portfolio/events/orders"]


def sbr_proof(host):
    from kalshi_trading.modes import stage_b_recovery
    gc.collect()
    led = L.Ledger(str(host.new_db), readonly=True)
    try:
        return stage_b_recovery.proof(led)
    finally:
        led.close()
