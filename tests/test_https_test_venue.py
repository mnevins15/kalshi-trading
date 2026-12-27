"""`https_transport` towards the offline tests' local stand-in of the exchange (round 15R, for
tests/systemd/stage_b_operator.sh): only offline, only on this machine, the certificate checked for the exchange's own
host name. Anywhere but offline the setting is refused and nothing is written. FULL TLS on 127.0.0.1 here (a
throw-away authority made by the test); no request leaves the machine.

TWO HOSTS (Kalshi, 24 December 2026): a GET is for the read host and the order for the trading host. The tests below
show the two as distinct destinations at the TLS layer (the name each handshake asked for and each certificate
check), and that a request for the wrong one of the two opens no connection at all."""
import pytest
from local_venue import HOST, READ_HOST, LocalServer, allow_loopback, tls_material

from kalshi_trading import kalshi_client as kc
from kalshi_trading.exchange import NotSent, OfflineError

PATH = "/trade-api/v2/exchange/status"


@pytest.fixture
def venue(tmp_path, monkeypatch):
    pytest.importorskip("cryptography")
    allow_loopback(monkeypatch)
    seen = []

    def handle(method, path, headers, body, conn_no):
        seen.append((method, path, {k.lower(): v for k, v in headers.items()}.get("host")))
        return 200, b'{"exchange_active": true}', {}
    servers = []

    def serve(**tls_kw):
        s = LocalServer(handle, tls=tls_material(str(tmp_path / f"tls{len(servers)}"), **tls_kw))
        servers.append(s)
        return s
    yield serve, seen, monkeypatch
    for s in servers:
        s.close()


def point(monkeypatch, server, ca=True):
    monkeypatch.setenv("KT_TEST_VENUE", f"127.0.0.1:{server.port}")
    if ca:
        monkeypatch.setenv("KT_TEST_VENUE_CA", server.tls["ca"])


def test_offline_it_reaches_the_stand_in_with_the_exchanges_name_checked(venue):
    serve, seen, mp = venue
    s = serve()
    point(mp, s)
    assert kc.https_transport("GET", kc.READ_HOSTS["prod"], PATH, {}, None) == (200, b'{"exchange_active": true}')
    assert seen == [("GET", PATH, kc.READ_HOSTS["prod"])]


def test_a_read_and_the_order_are_distinct_destinations_each_with_its_own_name_checked(venue):
    """One listener stands in for both hosts (its certificate names both). The read's connection asked for the READ
    host's name in its handshake and in its `Host` header, the order's for the TRADING host's: two connections, two
    names, and neither request named the other host."""
    serve, seen, mp = venue
    s = serve()
    point(mp, s)
    assert (kc.READ_HOSTS["prod"], kc.HOSTS["prod"]) == (READ_HOST, HOST) and READ_HOST != HOST
    kc.https_transport("GET", READ_HOST, PATH, {}, None)
    kc.https_transport("POST", HOST, kc.ORDERS_PATH, {}, b"{}")
    assert [(m, p, h, sni) for _c, m, p, h, sni in s.asked] == [("GET", PATH, READ_HOST, READ_HOST), ("POST", kc.ORDERS_PATH, HOST, HOST)]
    assert s.connections == 2 and len({c for c, *_ in s.asked}) == 2


@pytest.mark.parametrize("method, host, error, says", [
    ("GET", "external-api.kalshi.com", kc.PermitError, "the trading host takes the order alone"),
    ("GET", "external-api.demo.kalshi.co", kc.PermitError, "the trading host takes the order alone"),
    ("POST", "external-api-read.kalshi.com", NotSent, "never written to external-api-read.kalshi.com"),
    ("POST", "external-api-read.demo.kalshi.co", NotSent, "never written to external-api-read.demo.kalshi.co")],
    ids=["read-to-prod-trading", "read-to-demo-trading", "order-to-prod-read", "order-to-demo-read"])
def test_a_read_for_a_trading_host_and_an_order_for_a_read_host_open_no_connection(venue, method, host, error, says):
    serve, seen, mp = venue
    s = serve(names=(HOST, READ_HOST, "external-api.demo.kalshi.co", "external-api-read.demo.kalshi.co"))
    point(mp, s)
    with pytest.raises(error, match=says) as e:
        kc.https_transport(method, host, kc.ORDERS_PATH if method == "POST" else PATH, {}, b"{}" if method == "POST" else None)
    assert seen == [] and s.connections == 0
    if method == "POST":
        assert e.value.halt and "nothing was written" in str(e.value)


def test_a_stand_in_whose_certificate_names_the_trading_host_alone_does_not_pass_for_the_read_host(venue):
    serve, seen, mp = venue
    s = serve(names=(HOST,))
    point(mp, s)
    with pytest.raises(OSError, match="CERTIFICATE_VERIFY_FAILED|certificate verify failed|Hostname mismatch"):
        kc.https_transport("GET", READ_HOST, PATH, {}, None)
    assert seen == []
    kc.https_transport("POST", HOST, kc.ORDERS_PATH, {}, b"{}")          # the name it does hold still passes
    assert [(m, h) for m, _p, h in seen] == [("POST", HOST)]


def test_the_read_host_can_be_given_a_listener_of_its_own_and_each_request_arrives_only_at_its_host(tmp_path, monkeypatch):
    """`KT_TEST_VENUE_READ`: two listeners, one per host, each holding a certificate for ITS name alone. Reads arrive
    at the read host's and nowhere else, the order at the trading host's and nowhere else."""
    pytest.importorskip("cryptography")
    allow_loopback(monkeypatch)
    ca = tls_material(str(tmp_path / "both"))                       # one authority for both listeners' certificates
    got = {"read": [], "trade": []}
    from local_venue import tls_material_from
    read = LocalServer(lambda m, p, h, b, c: (got["read"].append((m, p)), (200, b"{}", {}))[1],
                       tls=tls_material_from(ca, str(tmp_path / "r"), names=(READ_HOST,)))
    trade = LocalServer(lambda m, p, h, b, c: (got["trade"].append((m, p)), (201, b"{}", {}))[1],
                        tls=tls_material_from(ca, str(tmp_path / "t"), names=(HOST,)))
    try:
        monkeypatch.setenv("KT_TEST_VENUE", f"127.0.0.1:{trade.port}")
        monkeypatch.setenv("KT_TEST_VENUE_READ", f"127.0.0.1:{read.port}")
        monkeypatch.setenv("KT_TEST_VENUE_CA", ca["ca"])
        assert kc.https_transport("GET", READ_HOST, PATH, {}, None)[0] == 200
        assert kc.https_transport("POST", HOST, kc.ORDERS_PATH, {}, b"{}")[0] == 201
        assert got == {"read": [("GET", PATH)], "trade": [("POST", kc.ORDERS_PATH)]}
        assert (read.connections, trade.connections) == (1, 1)
    finally:
        read.close()
        trade.close()


@pytest.mark.parametrize("tls_kw", [dict(names=("some-other-host.example",)), dict(other_authority=True)],
                         ids=["a certificate for another name", "a certificate of an authority nobody trusts"])
def test_a_certificate_that_does_not_prove_the_exchanges_name_is_refused(venue, tls_kw):
    serve, seen, mp = venue
    s = serve(**tls_kw)
    point(mp, s)
    with pytest.raises(OSError, match="CERTIFICATE_VERIFY_FAILED|certificate verify failed|Hostname mismatch"):
        kc.https_transport("GET", kc.READ_HOSTS["prod"], PATH, {}, None)
    with pytest.raises(OSError, match="CERTIFICATE_VERIFY_FAILED|certificate verify failed|Hostname mismatch"):
        kc.https_transport("POST", kc.HOSTS["prod"], kc.ORDERS_PATH, {}, b"{}")
    assert seen == []


def test_offline_without_a_stand_in_it_still_refuses_every_connection(monkeypatch):
    monkeypatch.delenv("KT_TEST_VENUE", raising=False)
    with pytest.raises(OfflineError, match="network disabled"):
        kc.https_transport("GET", kc.READ_HOSTS["prod"], PATH, {}, None)
    with pytest.raises(OfflineError, match="network disabled"):
        kc.https_transport("POST", kc.HOSTS["prod"], kc.ORDERS_PATH, {}, b"{}")


# Below, no connection is allowed at all (conftest's no_network): a transport that tried one would fail the test with
# that fixture's AssertionError, not with the refusal expected.
@pytest.mark.parametrize("setting, ca, why", [("127.0.0.1:4443", False, "KT_TEST_VENUE_CA"), ("10.0.0.7:443", True, "on this machine"),
                                              ("127.0.0.1:not-a-port", True, "host:port")])
def test_a_stand_in_setting_that_is_incomplete_or_not_local_writes_nothing(tmp_path, monkeypatch, setting, ca, why):
    monkeypatch.setenv("KT_TEST_VENUE", setting)
    if ca:
        monkeypatch.setenv("KT_TEST_VENUE_CA", str(tmp_path / "ca.pem"))
    with pytest.raises(NotSent, match=why) as e:
        kc.https_transport("POST", kc.HOSTS["prod"], "/trade-api/v2/portfolio/events/orders", {}, b"{}")
    assert e.value.halt and "nothing was written" in str(e.value)


def test_anywhere_but_offline_the_stand_in_setting_is_refused_before_any_connection(tmp_path, monkeypatch):
    monkeypatch.setenv("KT_TEST_VENUE", "127.0.0.1:4443")
    monkeypatch.setenv("KT_TEST_VENUE_CA", str(tmp_path / "ca.pem"))
    monkeypatch.setenv("KT_OFFLINE", "0")
    with pytest.raises(NotSent, match="offline tests' local stand-in of the exchange only") as e:
        kc.https_transport("POST", kc.HOSTS["prod"], "/trade-api/v2/portfolio/events/orders", {}, b"{}")
    assert e.value.halt
