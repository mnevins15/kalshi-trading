"""`https_transport` towards the offline tests' local stand-in of the exchange (round 15R, for
tests/systemd/stage_b_operator.sh): only offline, only on this machine, the certificate checked for the exchange's own
host name. Anywhere but offline the setting is refused and nothing is written. FULL TLS on 127.0.0.1 here (a
throw-away authority made by the test); no request leaves the machine."""
import pytest
from local_venue import LocalServer, allow_loopback, tls_material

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
    assert kc.https_transport("GET", kc.HOSTS["prod"], PATH, {}, None) == (200, b'{"exchange_active": true}')
    assert seen == [("GET", PATH, kc.HOSTS["prod"])]


@pytest.mark.parametrize("tls_kw", [dict(names=("some-other-host.example",)), dict(other_authority=True)],
                         ids=["a certificate for another name", "a certificate of an authority nobody trusts"])
def test_a_certificate_that_does_not_prove_the_exchanges_name_is_refused(venue, tls_kw):
    serve, seen, mp = venue
    s = serve(**tls_kw)
    point(mp, s)
    with pytest.raises(OSError, match="CERTIFICATE_VERIFY_FAILED|certificate verify failed|Hostname mismatch"):
        kc.https_transport("GET", kc.HOSTS["prod"], PATH, {}, None)
    assert seen == []


def test_offline_without_a_stand_in_it_still_refuses_every_connection(monkeypatch):
    monkeypatch.delenv("KT_TEST_VENUE", raising=False)
    with pytest.raises(OfflineError, match="network disabled"):
        kc.https_transport("GET", kc.HOSTS["prod"], PATH, {}, None)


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
