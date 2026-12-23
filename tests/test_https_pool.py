"""The pilot's persistent HTTPS connections (`https_pool.py`), against a local server on 127.0.0.1 that misbehaves on
purpose. The plain-HTTP tests run everywhere; the TLS ones need `cryptography` to make a throw-away certificate
authority (tests/required/signing.txt). Nothing leaves this machine: the pool itself refuses any other address while
the process is offline, and conftest forbids every other connection."""
import json
import threading
import time
from decimal import Decimal as D

import pytest

from kalshi_trading import https_pool as hp
from kalshi_trading import kalshi_client as kc
from kalshi_trading.engine import PermitError
from kalshi_trading.exchange import AmbiguousSubmit, NotSent, OfflineError
from local_venue import HOST, LocalServer, allow_loopback, client_context, tls_material


def ok(method, path, headers, body, conn_no):
    return 200, json.dumps({"path": path, "ts": headers.get("KALSHI-ACCESS-TIMESTAMP")}).encode(), {}


@pytest.fixture
def server(monkeypatch):
    allow_loopback(monkeypatch)
    s = LocalServer(ok)
    yield s
    s.close()


def pool(s, **kw):
    return hp.PooledTransport(HOST, role=kw.pop("role", "data"), plain=True, connect_to=("127.0.0.1", s.port), **kw)


def get(p, path="/trade-api/v2/markets/X", headers=None):
    return p("GET", HOST, path, headers if headers is not None else {"KALSHI-ACCESS-TIMESTAMP": "1"}, None)


# ------------------------------------------------------------------------------------------- reads
def test_sequential_reads_reuse_one_connection(server):
    p = pool(server)
    for _ in range(6):
        assert get(p)[0] == 200
    assert server.connections == 1 and len(server.requests) == 6
    assert p.counts["opened"] == 1 and p.counts["reused"] == 5 and [r["reused"] for r in p.stats] == [False] + [True] * 5


def test_the_pools_connections_send_without_nagle_and_six_kept_reads_take_milliseconds_not_forty_each(server):
    """http.client sets TCP_NODELAY on each connection it opens; the pool keeps that. Six reads on one kept connection
    to a loopback server that also sets it take a few milliseconds in all (MEASURED on this machine, loopback only;
    this is no network round trip): without TCP_NODELAY on either end, every other read waited about 40 ms for a
    delayed ACK, which is what the stand-in did before it set TCP_NODELAY itself."""
    import socket
    p = pool(server)
    assert get(p)[0] == 200
    (c,) = list(p._idle)
    assert c.http.sock.getsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY) != 0
    t0 = time.monotonic()
    for _ in range(6):
        assert get(p)[0] == 200
    assert (time.monotonic() - t0) < 0.2 and server.connections == 1


def test_every_request_is_signed_when_its_connection_is_ready_never_reused_headers(server):
    p, signed = pool(server), []

    def sign():
        signed.append(time.monotonic())
        return {"KALSHI-ACCESS-TIMESTAMP": str(len(signed))}
    for _ in range(3):
        get(p, headers=sign)
    assert [r[3]["KALSHI-ACCESS-TIMESTAMP"] for r in server.requests] == ["1", "2", "3"]   # a new signature each time


def test_a_connection_the_far_side_closed_while_idle_is_seen_and_replaced(server):
    server.close_after_answer = 1                 # closes after each answer WITHOUT saying `Connection: close`
    p = pool(server)
    for _ in range(3):
        assert get(p)[0] == 200
        time.sleep(0.05)                          # the close reaches us before the next request: the pool sees it
    assert server.connections == 3 and p.counts["read_retried"] == 0 and p.counts["retired"] >= 2


def test_a_read_on_a_reused_connection_closed_before_it_answered_is_made_once_more_on_a_new_one(server):
    p = pool(server)
    get(p)
    drop = {"n": 1}

    def handle(method, path, headers, body, conn_no):
        if conn_no == 1 and drop["n"]:
            drop["n"] -= 1
            return None                           # closes the connection instead of answering
        return ok(method, path, headers, body, conn_no)
    server.handle = handle
    signed = []
    status, _ = get(p, headers=lambda: signed.append(1) or {"KALSHI-ACCESS-TIMESTAMP": str(len(signed))})
    assert status == 200 and p.counts["read_retried"] == 1 and server.connections == 2 and len(signed) == 2   # signed anew


def test_a_read_on_a_new_connection_that_is_closed_unanswered_is_not_repeated(server):
    server.handle = lambda *a: None
    p = pool(server)
    with pytest.raises(OSError):
        get(p)
    assert len(server.requests) == 1 and p.counts["read_retried"] == 0


def test_limits_retire_connections_by_requests_age_and_idleness(server):
    t = {"now": 0.0}
    p = pool(server, max_requests=2, max_age_s=100, max_idle_s=10, mono=lambda: t["now"])
    for _ in range(4):
        get(p)
    assert p.counts["opened"] == 2                # two requests a connection
    t["now"] += 11
    get(p)
    assert p.counts["opened"] == 3                # idle too long
    q = pool(server, max_age_s=100, max_idle_s=1000, mono=lambda: t["now"])
    get(q)
    t["now"] += 50
    get(q)
    assert q.counts["opened"] == 1
    t["now"] += 51
    get(q)
    assert q.counts["opened"] == 2                # too old


def test_concurrent_reads_use_at_most_the_pools_connections_and_wait_within_their_timeout(server):
    server.delay_s = 0.2
    p = pool(server, max_connections=2)
    out = []
    threads = [threading.Thread(target=lambda: out.append(get(p)[0])) for _ in range(4)]
    for th in threads:
        th.start()
    for th in threads:
        th.join()
    assert out == [200] * 4 and server.connections == 2
    q = pool(server, max_connections=1, timeout=0.05)
    server.delay_s = 0.3
    th = threading.Thread(target=lambda: q("GET", HOST, "/trade-api/v2/slow", {}, None, 2.0))   # its own, longer timeout
    th.start()
    time.sleep(0.05)
    with pytest.raises(TimeoutError):
        get(q)                                    # the only connection is busy past this read's timeout
    th.join()


def test_any_status_comes_back_as_it_came_a_429_and_a_redirect_included(server):
    server.handle = lambda m, path, h, b, n: (429, b'{"error":{"code":"too_many_requests"}}', {}) if "rate" in path else (302, b"", {"Location": "https://elsewhere/"})
    p = pool(server)
    assert get(p, "/trade-api/v2/rate")[0] == 429
    assert get(p, "/trade-api/v2/moved")[0] == 302 and len(server.requests) == 2   # never followed


# ------------------------------------------------------------------------------------------- orders
def post(p, handoff, headers=None, body=b"{}"):
    return p("POST", HOST, kc.ORDERS_PATH, headers if headers is not None else {}, body, handoff=handoff)


def test_an_order_is_signed_after_its_connection_then_checked_then_written(server):
    p, order = pool(server, role="execution"), []

    def sign():
        order.append("sign")
        return {"KALSHI-ACCESS-TIMESTAMP": "9"}
    assert post(p, lambda: order.append("check"), headers=sign)[0] == 200
    assert order == ["sign", "check"] and server.requests[0][1] == "POST" and p.stats[-1]["connect_ms"] > 0


def test_an_order_refused_at_its_check_writes_nothing_and_leaves_the_connection_clean(server):
    p = pool(server, role="execution")
    post(p, lambda: None)

    def refuse():
        from kalshi_trading.modes import handoff
        raise handoff.Refused("late", "too late (made up)")
    with pytest.raises(NotSent) as e:
        post(p, refuse)
    assert e.value.halt is False and [r[1] for r in server.requests] == ["POST"]
    post(p, lambda: None)
    assert server.connections == 1               # the clean connection carried the next order


def test_an_order_is_never_repeated_even_when_its_connection_was_closed_unanswered(server):
    p = pool(server, role="execution")
    post(p, lambda: None)
    server.handle = lambda *a: None
    with pytest.raises(OSError):
        post(p, lambda: None)
    assert [r[1] for r in server.requests] == ["POST", "POST"] and p.counts["read_retried"] == 0


def test_an_order_reuses_only_a_recently_used_connection_and_opens_a_new_one_before_its_check(server):
    t = {"now": 0.0}
    p = pool(server, role="execution", post_reuse_idle_s=5, max_idle_s=30, mono=lambda: t["now"])
    get(p, "/trade-api/v2/portfolio/balance")
    t["now"] += 1
    post(p, lambda: None)
    assert server.connections == 1               # within five seconds: reused
    t["now"] += 6
    opened_before_check = []
    post(p, lambda: opened_before_check.append(p.counts["opened"]))
    assert p.counts["opened"] == 2 and opened_before_check == [2]   # a new one, opened before the check
    t["now"] += 6
    get(p, "/trade-api/v2/portfolio/balance")     # a read may still use what an order may not
    assert server.connections == 2


def test_after_the_last_check_nothing_opens_a_connection(server):
    p = pool(server, role="execution")
    opened = []
    real = p._open

    def tracked(timeout):
        c, took = real(timeout)
        opened.append(c)
        return c, took
    p._open = tracked

    def check_then_lose_the_socket():
        opened[-1].http.sock.close()              # gone after the check: http.client would open a new one by itself
        opened[-1].http.sock = None
    with pytest.raises(NotSent, match="closed after the last check"):
        post(p, check_then_lose_the_socket)
    assert server.requests == [] and p.counts["opened"] == 1 and opened[-1].http.auto_open == 0


def test_an_order_never_waits_for_a_busy_pool(server):
    server.delay_s = 0.3
    p = pool(server, role="execution", max_connections=1)
    th = threading.Thread(target=lambda: get(p, "/trade-api/v2/portfolio/balance"))
    th.start()
    time.sleep(0.05)
    with pytest.raises(NotSent, match="never waits"):
        post(p, lambda: None)
    th.join()
    assert [r[1] for r in server.requests] == ["GET"]


def test_an_order_without_its_last_check_is_refused():
    p = hp.PooledTransport(HOST, role="execution", plain=True, connect_to=("127.0.0.1", 9))
    with pytest.raises(NotSent, match="only with its last check"):
        p("POST", HOST, kc.ORDERS_PATH, {}, b"{}")


def test_a_connection_that_cannot_be_opened_leaves_the_order_unsent(monkeypatch):
    allow_loopback(monkeypatch)
    p = hp.PooledTransport(HOST, role="execution", plain=True, connect_to=("127.0.0.1", 9))   # nothing listens there
    with pytest.raises(NotSent, match="could not be opened") as e:
        post(p, lambda: None)
    assert e.value.halt is True


# ------------------------------------------------------------------------------------------- isolation
def test_one_pool_serves_one_host_and_roles_never_share_connections(server):
    data, ex = pool(server, role="data"), pool(server, role="execution")
    get(data)
    post(ex, lambda: None)
    get(data)
    assert server.connections == 2 and {r[0] for r in server.requests if r[1] == "POST"} != {r[0] for r in server.requests if r[1] == "GET"}
    with pytest.raises(PermitError, match="serves"):
        data("GET", "external-api.demo.kalshi.co", "/x", {}, None)


def test_offline_the_pool_reaches_this_machine_only_and_online_it_takes_no_test_settings(monkeypatch):
    with pytest.raises(OfflineError):
        hp.PooledTransport(HOST, role="data")("GET", HOST, "/trade-api/v2/x", {}, None)
    with pytest.raises(PermitError, match="this machine"):
        hp.PooledTransport(HOST, role="data", plain=True, connect_to=("10.0.0.1", 443))
    monkeypatch.delenv("KT_OFFLINE")
    for kw in ({"plain": True, "connect_to": ("127.0.0.1", 1)}, {"connect_to": ("127.0.0.1", 1)}, {"context": hp.ssl.create_default_context()}):
        with pytest.raises(PermitError, match="offline tests"):
            hp.PooledTransport(HOST, role="data", **kw)
    p = hp.PooledTransport(HOST, role="data")
    assert p.context.verify_mode == hp.ssl.CERT_REQUIRED and p.context.check_hostname and p.connect_to is None


def test_the_client_signs_late_on_a_pool_and_counts_its_requests(server):
    signed_at = []
    t = {"now": 1_900_000_000.0}

    def clock():
        return t["now"]

    def sign(msg):
        signed_at.append(msg.decode()[:13])
        return "c2ln"
    c = kc.KalshiClient("prod", "acct", "k-data", sign, transport=pool(server), clock=clock)
    tr = c._transport
    real_open = tr._open

    def slow_open(timeout):
        t["now"] += 2.0                           # a slow connection: two seconds pass before it is ready
        return real_open(timeout)
    tr._open = slow_open
    c._get("/markets/KXHIGHNY-27JAN05-B40")
    assert signed_at == [str(int((1_900_000_000.0 + 2.0) * 1000))]   # the timestamp is the moment the connection was ready
    assert c.requests_made == 1 and server.requests[0][3]["KALSHI-ACCESS-TIMESTAMP"] == signed_at[0]


def test_the_execution_client_on_a_pool_turns_a_failure_after_the_first_byte_into_an_ambiguous_submit(server):
    c = kc.KalshiClient("prod", "acct", "k-exec", lambda m: "c2ln", key_role="execution", data_key_id="k-data", transport=pool(server, role="execution"))
    c._permit = type("P", (), {"check": lambda self, *a, **k: None})()
    c._write_gate = {"ok": True}
    server.handle = lambda *a: None
    req = kc.OrderRequest("KXHIGHNY-27JAN05-B40", "bid", D("0.40"), D("1"), "kt-x")
    with pytest.raises(AmbiguousSubmit):
        c.create_order(req, handoff=lambda: None)
    assert len(server.requests) == 1 and c.requests_made == 1


# ------------------------------------------------------------------------------------------- TLS (needs cryptography)
@pytest.fixture
def tls(tmp_path):
    pytest.importorskip("cryptography", reason="cryptography makes the throw-away certificate authority")
    return tls_material(str(tmp_path / "tls"))


def tls_pool(server, ca, **kw):
    return hp.PooledTransport(HOST, role=kw.pop("role", "data"), context=client_context(ca), connect_to=("127.0.0.1", server.port), **kw)


def test_tls_reads_reuse_one_verified_connection(tls, monkeypatch):
    allow_loopback(monkeypatch)
    s = LocalServer(ok, tls=tls)
    try:
        p = tls_pool(s, tls["ca"])
        for _ in range(5):
            assert get(p)[0] == 200
        assert s.connections == 1 and p.counts["reused"] == 4
        assert post(p, lambda: None)[0] == 200 and s.connections == 1
    finally:
        s.close()


def test_tls_refuses_a_certificate_for_another_name_or_from_an_untrusted_authority(tls, tmp_path, monkeypatch):
    allow_loopback(monkeypatch)
    wrong_name = tls_material(str(tmp_path / "other"), names=("elsewhere.example",))
    untrusted = tls_material(str(tmp_path / "untrusted"), other_authority=True)
    for material, ca in ((wrong_name, wrong_name["ca"]), (untrusted, untrusted["ca"])):
        s = LocalServer(ok, tls=material)
        try:
            p = tls_pool(s, ca)
            with pytest.raises(hp.ssl.SSLCertVerificationError):
                get(p)
            with pytest.raises(NotSent, match="could not be opened"):
                post(tls_pool(s, ca, role="execution"), lambda: None)
            assert s.requests == []
        finally:
            s.close()


def test_tls_a_connection_closed_by_the_far_side_while_idle_is_seen_before_an_order(tls, monkeypatch):
    allow_loopback(monkeypatch)
    s = LocalServer(ok, tls=tls)
    s.close_after_answer = 1
    try:
        p = tls_pool(s, tls["ca"], role="execution")
        get(p, "/trade-api/v2/portfolio/balance")
        time.sleep(0.05)
        assert post(p, lambda: None)[0] == 200 and s.connections == 2   # the closed one was retired, a new one opened
    finally:
        s.close()
