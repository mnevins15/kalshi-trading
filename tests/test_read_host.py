"""Kalshi's two REST hosts (official change of 24 December 2026, docs: getting_started/api_environments):

    every GET, private reads and recovery included  ->  the READ host     external-api-read.kalshi.com
    the order (the engine's one write, a POST)      ->  the TRADING host  external-api.kalshi.com
    the WebSocket connections                       ->  their own host    external-api-ws.kalshi.com (unchanged)

Only the hostname changes. The method, the full signed path, the key that signs and the TLS checks stay as they were:
the signature covers timestamp + method + path, never the hostname or the query. A request for one host is never sent
to the other: a read that is refused, rate limited or failed on the read host is NOT repeated on the trading host, and
the order has nowhere to go but the trading host. Kalshi's trading hosts still answer GETs "during the transition";
the strict stand-in here (strict_kalshi.py) does not, so that the engine is shown never to rely on it.

Everything here is offline: made-up keys, the strict stand-in or a recording transport, no request leaves the process
(the two tests that open sockets reach listeners on 127.0.0.1 made by the test itself, under TLS with a throw-away
authority). No BTC market is asked for anything: the market is the stand-in's unrelated one."""
import json
from decimal import Decimal as D

import pytest

import test_execution_binding as teb
from conftest import Clock
from local_venue import HOST, READ_HOST, LocalServer, allow_loopback, host_of, tls_material, tls_material_from
from strict_kalshi import PREFIX, StrictKalshi
from kalshi_trading import kalshi_client as kc, keyscope, ledger as L
from kalshi_trading.engine import PermitError
from kalshi_trading.exchange import ExchangeError, NotSent, OrderRequest, RateLimited
from kalshi_trading.modes import prodcheck, stage_b_recovery as rec
from kalshi_trading.strategy_a import sources

WS_HOST = "external-api-ws.kalshi.com"


def hosts(k, since=0):
    """(method, host) of every request the stand-in saw from `since`."""
    return [(m, h) for m, h, _p in k.routes[since:]]


def only_reads_at_the_read_host(k, since=0):
    got = hosts(k, since)
    return bool(got) and set(got) == {("GET", READ_HOST)} and k.misrouted == []


# ------------------------------------------------------------------------------------------- the table
def test_one_host_per_method_and_environment_and_nothing_else():
    assert kc.READ_HOSTS == {"prod": "external-api-read.kalshi.com", "demo": "external-api-read.demo.kalshi.co"}
    assert kc.HOSTS == {"prod": "external-api.kalshi.com", "demo": "external-api.demo.kalshi.co"}
    assert (kc.host_for("prod", "GET"), kc.host_for("prod", "POST")) == (READ_HOST, HOST)
    assert (kc.host_for("demo", "GET"), kc.host_for("demo", "POST")) == ("external-api-read.demo.kalshi.co", "external-api.demo.kalshi.co")
    for method in ("PUT", "DELETE", "PATCH", "HEAD", "get", ""):
        with pytest.raises(PermitError):
            kc.host_for("prod", method)
    with pytest.raises(PermitError):
        kc.host_for("elsewhere", "GET")
    # the four names are four different hosts, and the WebSocket's is a fifth: no table maps one onto another
    assert len({*kc.HOSTS.values(), *kc.READ_HOSTS.values(), WS_HOST}) == 5
    # what the documentation of the machine's allowed hosts is built from says the same
    assert sources.KALSHI_READ_HOST == READ_HOST and sources.KALSHI_TRADING_HOST == HOST and sources.KALSHI_WS_HOST == WS_HOST
    assert sources.SOURCES["kalshi_rest"]["host"] == READ_HOST and sources.SOURCES["kalshi_hourly_candles"]["host"] == READ_HOST
    assert sources.SOURCES["kalshi"]["host"] == WS_HOST and sources.SOURCES["kalshi_hourly"]["host"] == WS_HOST
    assert {READ_HOST, HOST, WS_HOST} <= set(sources.STAGE_C_HOSTS)


# ------------------------------------------------------------------------------------------- every read, and the order
class Recorder:
    """A transport that answers 200 with a page that suits every read, and keeps (method, host, path, signed message)."""

    takes_handoff = True

    def __init__(self):
        self.calls: list[tuple] = []
        self.answer = None

    def __call__(self, method, host, path, headers, body, handoff=None):
        self.calls.append((method, host, path, headers["KALSHI-ACCESS-SIGNATURE"]))
        if self.answer is not None:
            if isinstance(self.answer, BaseException):
                raise self.answer
            return self.answer
        if method == "POST":
            return 201, json.dumps({"order_id": "O1", "fill_count_fp": "0.00", "remaining_count_fp": "0.00"}).encode()
        market = {"ticker": "KXHIGHNY-27JAN01-T50", "event_ticker": "KXHIGHNY-27JAN01", "status": "active", "close_time": "2031-01-01T00:00:00Z",
                  "price_ranges": [{"start": "0.0000", "end": "1.0000", "step": "0.0100"}]}
        order = {"order_id": "O1", "client_order_id": "kt-x", "ticker": market["ticker"], "status": "executed", "initial_count_fp": "1.00",
                 "fill_count_fp": "1.00", "user_id": "user-A"}
        page = {"orders": [order], "fills": [], "market_positions": [], "settlements": [], "api_keys": [], "cursor": "", "balance": 2500,
                "balance_dollars": "25.0000", "market": market, "event": {"event_ticker": "KXHIGHNY-27JAN01", "series_ticker": "KXHIGHNY"},
                "series": {"ticker": "KXHIGHNY", "fee_type": "quadratic", "fee_multiplier": 1}, "order": order, "markets": [],
                "series_fee_change_arr": [], "event_fee_changes": [], "orders_updated_ts": "2026-12-13T00:00:00Z",
                "trades_created_ts": "2026-11-22T00:00:00Z", "usage_tier": "basic"}
        return 200, json.dumps(page).encode()


def client(tr, clock, *, role="data", env="prod"):
    signed = []

    def sign(message: bytes) -> str:
        signed.append(message.decode())
        return message.decode()                    # the "signature" is the signed message itself: the test reads what was signed
    c = kc.KalshiClient(env, f"{env}-key-x-sub0", "kid-" + role, sign, transport=tr, clock=lambda: clock.t / 1000, key_role=role,
                        data_key_id="kid-data" if role == "execution" else None)
    return c, signed


READS = [   # (what, the call, the path it must ask)
    ("balance", lambda c, T: c.get_balance(), "/portfolio/balance"),
    ("position", lambda c, T: c.get_position(T), "/portfolio/positions"),
    ("resting orders", lambda c, T: c.resting_orders(T), "/portfolio/orders"),
    ("resting orders, account-wide", lambda c, T: c.resting_orders(T, account_wide=True), "/portfolio/orders"),
    ("order by id", lambda c, T: c.get_order("O1"), "/portfolio/orders/O1"),
    ("order by client id", lambda c, T: c.find_order_by_client_id(T, "kt-x"), "/portfolio/orders"),
    ("fills", lambda c, T: c.get_fills(ticker=T), "/portfolio/fills"),
    ("settlement", lambda c, T: c.get_settlement(T), "/portfolio/settlements"),
    ("identity", lambda c, T: c.account_identity(), "/portfolio/orders"),
    ("key list", lambda c, T: c.list_api_keys(), "/api_keys"),
    ("account limits", lambda c, T: c.get_limits(), "/account/limits"),
    ("market terms", lambda c, T: c.get_market(T), "/markets/KXHIGHNY-27JAN01-T50"),
    ("market ping", lambda c, T: c.ping_market(T), "/markets/KXHIGHNY-27JAN01-T50"),
    ("fee changes", lambda c, T: c.fee_changes("KXHIGHNY", "KXHIGHNY-27JAN01"), "/series/fee_changes"),
    ("archive cutoff", lambda c, T: c.historical_cutoff(), "/historical/cutoff"),
    ("orders, live list", lambda c, T: c.order_records(T), "/portfolio/orders"),
    ("orders, archive", lambda c, T: c.order_records(T, historical=True), "/historical/orders"),
    ("fills, live list", lambda c, T: c.fill_records(ticker=T, order_id="O1"), "/portfolio/fills"),
    ("fills, archive", lambda c, T: c.fill_records(ticker=T, historical=True), "/historical/fills"),
    ("market listing", lambda c, T: c.markets_text({"series_ticker": "KXHIGHNY"}), "/markets"),
]


@pytest.mark.parametrize("what, call, path", READS, ids=[r[0] for r in READS])
def test_every_read_goes_to_the_read_host_signed_as_before(what, call, path):
    tr, clock = Recorder(), Clock()
    c, signed = client(tr, clock)
    call(c, "KXHIGHNY-27JAN01-T50")
    assert tr.calls and {(m, h) for m, h, _p, _s in tr.calls} == {("GET", READ_HOST)}, what
    assert tr.calls[0][2].split("?")[0] == PREFIX + path
    for _m, _h, asked, message in tr.calls:
        # the signature covers timestamp + method + path: no hostname, no query (so it is the same on either host)
        assert message == f"{clock.t}GET{asked.split('?')[0]}" and "kalshi" not in message and "?" not in message
    assert len(signed) == len(tr.calls)


def test_the_order_goes_to_the_trading_host_and_the_execution_keys_own_read_to_the_read_host():
    tr, clock = Recorder(), Clock()
    c, signed = client(tr, clock, role="execution")
    c.get_balance()                                              # the execution key's one read: its own balance
    c._permit = type("P", (), {"check": lambda self, *a, **k: None})()
    c._write_gate = {"ok": True}
    c.create_order(OrderRequest("KXHIGHNY-27JAN01-T50", "bid", D("0.15"), D("1"), "kt-x"))
    assert [(m, h, p.split("?")[0]) for m, h, p, _s in tr.calls] == [("GET", READ_HOST, PREFIX + "/portfolio/balance"),
                                                                     ("POST", HOST, kc.ORDERS_PATH)]
    assert signed == [f"{clock.t}GET{PREFIX}/portfolio/balance", f"{clock.t}POST{kc.ORDERS_PATH}"]


def test_demo_has_its_own_pair_and_never_a_production_name():
    tr, clock = Recorder(), Clock()
    c, _ = client(tr, clock, env="demo")
    c.get_balance()
    assert [(m, h) for m, h, _p, _s in tr.calls] == [("GET", "external-api-read.demo.kalshi.co")]


def test_the_websocket_handshake_is_signed_for_its_own_path_and_names_no_rest_host():
    tr, clock = Recorder(), Clock()
    c, signed = client(tr, clock)
    h = c.ws_headers()
    assert signed == [f"{clock.t}GET{kc.WS_PATH}"] and tr.calls == [] and set(h) == {"KALSHI-ACCESS-KEY", "KALSHI-ACCESS-TIMESTAMP",
                                                                                   "KALSHI-ACCESS-SIGNATURE"}
    assert sources.SOURCES["kalshi"]["host"] == WS_HOST and sources.SOURCES["kalshi"]["path"] == kc.WS_PATH


# ------------------------------------------------------------------------------------------- no fallback, no retry
@pytest.mark.parametrize("answer, error", [
    ((429, b"{}"), RateLimited), ((500, b"{}"), ExchangeError), ((503, b""), ExchangeError), ((403, b"{}"), ExchangeError),
    ((421, b"{}"), ExchangeError),
    ((301, b""), ExchangeError), ((307, b""), ExchangeError), ((308, b""), ExchangeError),      # a redirect is an error, never followed
    (TimeoutError("slow"), ExchangeError), (ConnectionResetError("reset"), ExchangeError), (OSError("down"), ExchangeError)],
    ids=["429", "500", "503", "403", "421", "301", "307", "308", "timeout", "reset", "unreachable"])
def test_a_read_that_fails_on_the_read_host_is_made_once_and_never_on_the_trading_host(answer, error):
    tr, clock = Recorder(), Clock()
    c, _ = client(tr, clock)
    tr.answer = answer
    for call in (c.get_balance, lambda: c.get_position("KXHIGHNY-27JAN01-T50"), lambda: c.order_records("KXHIGHNY-27JAN01-T50"),
                 lambda: c.fill_records(ticker="KXHIGHNY-27JAN01-T50", historical=True), c.historical_cutoff, c.list_api_keys):
        n = len(tr.calls)
        with pytest.raises(error):
            call()
        assert [(m, h) for m, h, _p, _s in tr.calls[n:]] == [("GET", READ_HOST)]     # one attempt, at the read host, and no other


def test_a_404_on_the_read_host_is_what_it_was_and_asks_no_other_host():
    tr, clock = Recorder(), Clock()
    c, _ = client(tr, clock)
    tr.answer = (404, b"{}")
    assert c.get_order("O-new") is None                        # "a new order can briefly 404": not found is no proof of anything
    with pytest.raises(ExchangeError):
        c.order_records("KXHIGHNY-27JAN01-T50")                # a list that answers 404 is an error, never an empty list
    assert [(m, h) for m, h, _p, _s in tr.calls] == [("GET", READ_HOST)] * 2


def test_a_client_whose_host_table_was_altered_sends_nothing():
    tr, clock = Recorder(), Clock()
    for attr, wrong in (("read_host", HOST), ("read_host", "external-api-read.demo.kalshi.co"), ("host", READ_HOST),
                        ("host", "external-api.demo.kalshi.co"), ("read_host", "example.com")):
        c, _ = client(tr, clock, role="execution")
        c._permit = type("P", (), {"check": lambda self, *a, **k: None})()
        c._write_gate = {"ok": True}
        setattr(c, attr, wrong)
        with pytest.raises(PermitError, match="allowlist"):
            c.get_balance()
        with pytest.raises(PermitError, match="allowlist"):
            c.create_order(OrderRequest("KXHIGHNY-27JAN01-T50", "bid", D("0.15"), D("1"), "kt-x"))
    assert tr.calls == []


# ------------------------------------------------------------------------------------------- the strict stand-in
def test_the_stand_in_serves_reads_at_the_read_host_alone_and_the_order_at_the_trading_host_alone():
    clock = Clock()
    k = StrictKalshi(clock)
    sign = k.add_key("kid", name="kt-exec", scopes=("read", "write::trade"), lock=0)

    def ask(method, host, route, body=None):
        ts = str(clock())
        h = {"KALSHI-ACCESS-KEY": "kid", "KALSHI-ACCESS-TIMESTAMP": ts, "KALSHI-ACCESS-SIGNATURE": sign((ts + method + PREFIX + route).encode())}
        return k(method, host, PREFIX + route, h, body)
    assert ask("GET", READ_HOST, "/portfolio/balance")[0] == 200
    assert ask("GET", HOST, "/portfolio/balance")[0] == 421                       # a read at the trading host: refused here
    order = json.dumps({"ticker": k.ticker, "side": "bid", "price": "0.1500", "count": "1.00", "time_in_force": "immediate_or_cancel",
                        "self_trade_prevention_type": "taker_at_cross", "client_order_id": "kt-1"}).encode()
    assert ask("POST", READ_HOST, "/portfolio/events/orders", order)[0] == 421    # the order at the read host: refused, and not made
    assert k.orders == [] and k.misrouted == [("GET", HOST, "/portfolio/balance"), ("POST", READ_HOST, "/portfolio/events/orders")]
    assert ask("POST", HOST, "/portfolio/events/orders", order)[0] == 201 and len(k.orders) == 1
    k.misrouted.clear()                                                           # this test misrouted on purpose


def test_the_rehearsal_allowance_for_an_older_builds_reads_is_off_unless_switched_on_and_never_covers_a_write():
    """The upgrade rehearsals run OLDER builds, whose reads name the trading host (which Kalshi still answers during its
    transition). The stand-in answers such a read only while a rehearsal has switched the allowance on, counts it apart
    from `routes`' ordinary reads, and goes on refusing an order at the read host. Off again: 421 as before."""
    clock = Clock()
    k = StrictKalshi(clock)
    sign = k.add_key("kid", name="kt-exec", scopes=("read", "write::trade"), lock=0)

    def ask(method, host, route, body=None):
        ts = str(clock())
        h = {"KALSHI-ACCESS-KEY": "kid", "KALSHI-ACCESS-TIMESTAMP": ts, "KALSHI-ACCESS-SIGNATURE": sign((ts + method + PREFIX + route).encode())}
        return k(method, host, PREFIX + route, h, body)
    order = json.dumps({"ticker": k.ticker, "side": "bid", "price": "0.1500", "count": "1.00", "time_in_force": "immediate_or_cancel",
                        "self_trade_prevention_type": "taker_at_cross", "client_order_id": "kt-1"}).encode()
    assert k.transition_reads is False                                            # the default: strict
    assert ask("GET", HOST, "/portfolio/balance")[0] == 421 and k.reads_at_the_trading_host == []
    k.misrouted.clear()
    k.transition_reads = True                                                     # an older build is being rehearsed
    assert ask("GET", HOST, "/portfolio/balance")[0] == 200
    assert ask("GET", READ_HOST, "/portfolio/balance")[0] == 200                  # the read host serves reads as ever
    assert k.reads_at_the_trading_host == [("GET", HOST, "/portfolio/balance")] and k.misrouted == []
    assert ask("POST", READ_HOST, "/portfolio/events/orders", order)[0] == 421 and k.orders == []      # never a write
    assert k.misrouted == [("POST", READ_HOST, "/portfolio/events/orders")]
    k.misrouted.clear()
    k.transition_reads = False                                                    # the commit under test is judged strictly
    assert ask("GET", HOST, "/portfolio/balance")[0] == 421
    assert k.misrouted == [("GET", HOST, "/portfolio/balance")] and len(k.reads_at_the_trading_host) == 1
    k.misrouted.clear()                                                           # this test misrouted on purpose


# ------------------------------------------------------------------------------------------- Stage A, Stage B, recovery
def test_stage_a_the_preview_the_one_order_and_its_reconciliation_each_at_its_own_host(tmp_path):
    """The real Stage A and Stage B code and the real clients on the strict stand-in. Stage A (both keys), the
    preview and every look before the order are reads at the read host; the one order is the only request the
    trading host ever sees; the reconciliation after it (order, fills, position) is back at the read host."""
    w = teb.World(tmp_path)
    w.k.website_order("KXOTHER-27JAN01-T1", status="executed")
    assert w.stage_a()["passed"]
    assert only_reads_at_the_read_host(w.k)
    assert {p for _m, _h, p in w.k.routes} >= {"/api_keys", "/portfolio/balance", "/account/limits", "/portfolio/positions", "/portfolio/orders",
                                               "/portfolio/fills", f"/markets/{w.T}", "/series/KXHIGHNY"}
    n = len(w.k.routes)
    p = w.preview()
    assert only_reads_at_the_read_host(w.k, n)
    n = len(w.k.routes)
    out = w.execute(p)
    assert out["status"] == L.FILLED and out["fill_confirmed"] and out["position_reconciled"] is True
    got = hosts(w.k, n)
    assert got.count(("POST", HOST)) == 1 and set(got) == {("GET", READ_HOST), ("POST", HOST)} and w.k.misrouted == []
    at = got.index(("POST", HOST))
    assert [p for _m, _h, p in w.k.routes[n:]][at] == "/portfolio/events/orders"
    after = w.k.routes[n + at + 1:]                                # the reconciliation: the order, its fills, the position
    assert [(m, h) for m, h, _p in after] == [("GET", READ_HOST)] * 3
    assert [p.rsplit("/", 1)[0] if p.startswith("/portfolio/orders/") else p for _m, _h, p in after] == [
        "/portfolio/orders", "/portfolio/fills", "/portfolio/positions"]
    # which key asked what is as it was: the execution key signed its balance read (read host) and the order (trading host)
    assert w.by_exec() == [("GET", "/portfolio/balance")] * 3 + [("POST", "/portfolio/events/orders")]


def test_the_proof_recheck_the_follow_up_and_the_fee_reads_are_reads_at_the_read_host(tmp_path):
    w = teb.World(tmp_path)
    assert w.stage_a()["passed"]
    out = w.execute(w.preview())
    assert out["fill_confirmed"]
    n = len(w.k.routes)
    v = rec.recheck(w.api.data, w.led, by="test")                  # the BTC pilot's check of Stage B's proof (preview, arm)
    assert v["verdict"] == "valid"
    asked = [p for _m, _h, p in w.k.routes[n:]]
    assert asked == ["/portfolio/orders", "/historical/orders", "/portfolio/fills", "/historical/fills", "/portfolio/settlements",
                     "/portfolio/positions"] and only_reads_at_the_read_host(w.k, n)       # live and archive, both at the read host
    n = len(w.k.routes)
    prodcheck.follow_up(w.api.data, w.led, out["order_id"])        # `kt prodcheck status`: the settlement, read-only
    assert "/portfolio/settlements" in [p for _m, _h, p in w.k.routes[n:]] and only_reads_at_the_read_host(w.k, n)
    n = len(w.k.routes)
    w.api.fee_changes("KXHIGHNY", "KXHIGHNY-27JAN01")
    assert [p for _m, _h, p in w.k.routes[n:]] == ["/series/fee_changes", "/events/fee_changes"] and only_reads_at_the_read_host(w.k, n)
    n = len(w.k.routes)
    assert set(w.api.historical_cutoff()) == {"orders_updated_ts", "trades_created_ts", "market_settled_ts", "market_positions_last_updated_ts"}
    assert only_reads_at_the_read_host(w.k, n)
    assert [m for m, _h, _p in w.k.routes].count("POST") == 1      # one write in all, ever


def test_an_order_whose_answer_is_lost_is_recovered_by_reads_at_the_read_host_and_never_written_again(tmp_path):
    w = teb.World(tmp_path)
    assert w.stage_a()["passed"]
    p = w.preview(count="2")
    w.k.lose_ack_after_create = True
    out = w.execute(p)
    assert out["status"] == L.UNKNOWN and w.led.halted()
    w.k.lose_ack_after_create = False
    n = len(w.k.routes)
    look = rec.inspect(w.api.data, w.led)                          # `kt prodcheck recover`: the data key, reads only, and no change
    assert only_reads_at_the_read_host(w.k, n) and w.led.intents()[0]["status"] == L.UNKNOWN, look.note
    m = len(w.k.routes)
    rec.apply(w.api.data, w.led, plan=look.code, by="The Owner")   # ... `--apply`: read again, the same way
    assert only_reads_at_the_read_host(w.k, m) and [p for _m, _h, p in w.k.routes[m:]] == [p for _m, _h, p in w.k.routes[n:m]]
    assert {"/historical/cutoff", "/portfolio/orders", "/historical/orders", "/portfolio/fills", "/historical/fills"} <= {
        p for _m, _h, p in w.k.routes[n:]}
    assert w.led.intents()[0]["status"] == L.FILLED and D(w.led.intents()[0]["filled_count"]) == D("2")
    assert [(m, h) for m, h, _p in w.k.routes].count(("POST", HOST)) == 1 and w.k.misrouted == []


def test_a_read_host_that_fails_blocks_the_preview_and_the_trading_host_is_not_asked_instead(tmp_path):
    w = teb.World(tmp_path)
    assert w.stage_a()["passed"]
    for fault in (429, 503, TimeoutError("slow")):
        w.k.faults[("*", "GET", "/portfolio/balance")] = fault
        n = len(w.k.routes)
        with pytest.raises(Exception) as e:                      # noqa: B017, PT011 - whichever refusal the look gives: it must not pass
            w.preview()
        assert not isinstance(e.value, AssertionError)
        assert set(hosts(w.k, n)) == {("GET", READ_HOST)} and w.k.misrouted == []
    assert w.led.intents() == [] and [m for m, _h, _p in w.k.routes].count("POST") == 0


# ------------------------------------------------------------------------------------------- two listeners, under TLS
@pytest.fixture
def two_hosts(tmp_path, monkeypatch):
    """The strict stand-in behind TWO local TLS listeners, one per host, each holding a certificate for its own name
    alone (`KT_TEST_VENUE` the trading host's, `KT_TEST_VENUE_READ` the read host's). The real one-attempt transport
    (`https_transport`, Stage A's and Stage B's) reaches them; whatever arrives at a listener is handed to the
    stand-in under the name of the host the REQUEST named, and the listener's own name is kept beside it."""
    pytest.importorskip("cryptography")
    allow_loopback(monkeypatch)
    clock = Clock()
    k = StrictKalshi(clock)
    arrived = {READ_HOST: [], HOST: []}

    def listener(name):
        def serve(method, path, headers, body, conn_no):
            arrived[name].append((method, path.split("?")[0].removeprefix(PREFIX), host_of(headers)))
            status, data = k(method, host_of(headers), path, {a.upper(): b for a, b in headers.items()}, body or None)
            return status, data, {}
        return serve
    ca = tls_material(str(tmp_path / "ca"))
    read = LocalServer(listener(READ_HOST), tls=tls_material_from(ca, str(tmp_path / "read"), names=(READ_HOST,)))
    trade = LocalServer(listener(HOST), tls=tls_material_from(ca, str(tmp_path / "trade"), names=(HOST,)))
    monkeypatch.setenv("KT_TEST_VENUE", f"127.0.0.1:{trade.port}")
    monkeypatch.setenv("KT_TEST_VENUE_READ", f"127.0.0.1:{read.port}")
    monkeypatch.setenv("KT_TEST_VENUE_CA", ca["ca"])
    yield k, clock, arrived, read, trade
    read.close()
    trade.close()


def test_through_real_tls_the_read_listener_sees_only_reads_and_the_trading_listener_only_the_order(two_hosts):
    k, clock, arrived, read, trade = two_hosts
    sign = k.add_key("kid", name="kt-exec", scopes=("read", "write::trade"), lock=0)
    k.asks[k.ticker] = [(D("0.10"), D("5"))]
    c = kc.KalshiClient("prod", "prod-key-x-sub0", "kid", sign, clock=lambda: clock.t / 1000, key_role="execution", data_key_id="kid-data")
    assert c._transport is kc.https_transport                     # the real one-attempt transport, pointed at the listeners
    assert c.get_balance() == D("25.0000")
    c._permit = type("P", (), {"check": lambda self, *a, **kw: None})()
    c._write_gate = {"ok": True}
    ack = c.create_order(OrderRequest(k.ticker, "bid", D("0.15"), D("1"), "kt-tls-1"))
    assert ack.order_id == "ord-1"
    assert c.get_balance() < D("25.0000")
    assert arrived == {READ_HOST: [("GET", "/portfolio/balance", READ_HOST)] * 2, HOST: [("POST", "/portfolio/events/orders", HOST)]}
    assert k.misrouted == [] and [(m, h) for m, h, _p in k.routes] == [("GET", READ_HOST), ("POST", HOST), ("GET", READ_HOST)]
    # the handshakes asked for each listener's own name, and each connection carried one request (no reuse, one attempt)
    assert [sni for *_x, sni in read.asked] == [READ_HOST] * 2 and [sni for *_x, sni in trade.asked] == [HOST]
    assert (read.connections, trade.connections) == (2, 1)


def test_through_real_tls_the_pilots_pools_keep_one_connection_per_host_and_the_data_key_cannot_reach_the_trading_listener(two_hosts):
    k, clock, arrived, read, trade = two_hosts
    sign_d = k.add_key("kid-data", name="kt-data", scopes=("read",))
    sign_x = k.add_key("kid", name="kt-exec", scopes=("read", "write::trade"), lock=0)
    k.asks[k.ticker] = [(D("0.10"), D("5"))]
    data = kc.KalshiClient("prod", "prod-key-d-sub0", "kid-data", sign_d, clock=lambda: clock.t / 1000,
                           transport=kc.pooled_transport("prod", keyscope.DATA))
    ex = kc.KalshiClient("prod", "prod-key-x-sub0", "kid", sign_x, clock=lambda: clock.t / 1000, key_role="execution", data_key_id="kid-data",
                         transport=kc.pooled_transport("prod", keyscope.EXECUTION))
    try:
        for _ in range(3):
            assert data.get_position(k.ticker) == D("0")
        assert ex.get_balance() == D("25.0000")
        ex._permit = type("P", (), {"check": lambda self, *a, **kw: None})()
        ex._write_gate = {"ok": True}
        assert ex.create_order(OrderRequest(k.ticker, "bid", D("0.15"), D("1"), "kt-tls-2"), handoff=lambda: None).order_id == "ord-1"
        assert data.get_position(k.ticker) == D("1")
        assert k.misrouted == [] and {h for m, h, _p in k.routes if m == "GET"} == {READ_HOST} and [h for m, h, _p in k.routes if m == "POST"] == [HOST]
        assert {m for m, _p, _h in arrived[READ_HOST]} == {"GET"} and arrived[HOST] == [("POST", "/portfolio/events/orders", HOST)]
        # the data key's four reads shared one connection; the execution key's read had its own; the order opened the
        # trading host's only connection (the read did not warm it)
        assert (read.connections, trade.connections) == (2, 1)
        assert data._transport.hosts == (READ_HOST,) and ex._transport.hosts == (READ_HOST, HOST)
        assert ex._transport.counts_by_host[HOST] == dict(ex._transport.counts_by_host[HOST], opened=1, reused=0, requests=1)
        # the data key has no pool for the trading host: an order "from" it is refused before anything is opened or signed
        with pytest.raises(NotSent, match="no connection pool"):
            data._transport("POST", HOST, kc.ORDERS_PATH, {}, b"{}", handoff=lambda: None)
        assert trade.connections == 1 and len(k.orders) == 1
    finally:
        data._transport.close()
        ex._transport.close()
