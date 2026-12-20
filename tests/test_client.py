import json
from decimal import Decimal as D

import pytest

from kalshi_trading import kalshi_client as kc
from kalshi_trading.engine import PermitError, WritePermit
from kalshi_trading.exchange import AmbiguousSubmit, OrderRequest, RateLimited, Rejected
from kalshi_trading.money import TickTable, to_wire

T = "KXWEATHER-TEST-1"


class Transport:
    def __init__(self, responses):
        self.responses, self.calls = list(responses), []

    def __call__(self, method, host, path, headers, body):
        self.calls.append((method, host, path, headers, body))
        r = self.responses.pop(0)
        if isinstance(r, Exception):
            raise r
        return r


def client(env, responses, permit=True, auth=None):
    tr = Transport(responses)
    c = kc.KalshiClient(env, "acct", "key-id", lambda m: "sig", transport=tr, clock=lambda: 1.0)
    if permit:
        mode = "demo" if env == "demo" else "prodcheck"
        c.bind_permit(WritePermit(env, "acct", mode, frozenset([T]), max_orders=1, authorization_run_id=auth))
    return c, tr


def req(side="yes", limit="0.15"):
    w = to_wire(side, D(limit), TickTable.linear_cent())
    return OrderRequest(T, w.book_side, w.yes_price, D("1"), "kt-abc")


def test_order_body_is_yes_perspective_ioc_without_post_only_or_expiration():
    yes, no = kc.order_body(req("yes")), kc.order_body(req("no"))
    assert (yes["side"], yes["price"]) == ("bid", "0.1500")
    assert (no["side"], no["price"]) == ("ask", "0.8500")
    for b in (yes, no):
        assert b["time_in_force"] == "immediate_or_cancel" and b["self_trade_prevention_type"] == "taker_at_cross"
        assert b["count"] == "1.00" and b["client_order_id"] == "kt-abc"
        assert not any("post_only" in k or "expiration" in k for k in b)


def test_writes_refused_until_wire_schema_is_verified():
    c, tr = client("demo", [])
    assert kc.WIRE_SCHEMA_VERIFIED is False
    with pytest.raises(PermitError):
        c.create_order(req())
    assert tr.calls == []


def test_write_without_permit_or_with_wrong_scope_never_reaches_transport(monkeypatch):
    monkeypatch.setattr(kc, "WIRE_SCHEMA_VERIFIED", True)
    c, tr = client("demo", [], permit=False)
    with pytest.raises(PermitError):
        c.create_order(req())
    c, tr2 = client("demo", [])
    with pytest.raises(PermitError):
        c.create_order(OrderRequest("KXOTHER-1", "bid", D("0.15"), D("1"), "kt-x"))
    assert tr.calls == [] and tr2.calls == []


def test_production_client_rejects_permit_without_owner_authorization():
    with pytest.raises(PermitError):
        client("prod", [])                       # bind_permit fails: no consumed authorization
    with pytest.raises(PermitError):
        c = kc.KalshiClient("prod", "acct", "k", lambda m: "s", transport=Transport([]))
        c.bind_permit(WritePermit("demo", "acct", "demo", frozenset([T])))     # demo permit on prod client
    with pytest.raises(PermitError):
        c = kc.KalshiClient("prod", "acct", "k", lambda m: "s", transport=Transport([]))
        c.bind_permit(WritePermit("prod", "acct", "replay", frozenset([T]), authorization_run_id="r"))


def test_host_allowlist_and_single_write_path(monkeypatch):
    monkeypatch.setattr(kc, "WIRE_SCHEMA_VERIFIED", True)
    c, tr = client("demo", [(201, json.dumps({"order": {"order_id": "O1"}}).encode())])
    ack = c.create_order(req())
    method, host, path, headers, body = tr.calls[0]
    assert (method, host, path) == ("POST", "demo-api.kalshi.co", "/trade-api/v2/portfolio/events/orders")
    assert ack.order_id == "O1" and json.loads(body)["price"] == "0.1500"
    assert "KALSHI-ACCESS-SIGNATURE" in headers
    for method, path in (("DELETE", kc.ORDERS_PATH), ("POST", "/trade-api/v2/portfolio/orders/batched"),
                         ("PUT", kc.ORDERS_PATH), ("GET", "/other")):
        with pytest.raises(PermitError):
            c._call(method, path)
    c.host = "api.elections.kalshi.com"          # a demo client pointed at the production host
    with pytest.raises(PermitError):
        c._call("GET", "/trade-api/v2/portfolio/balance")
    assert len(tr.calls) == 1
    assert not hasattr(c, "cancel_order")


@pytest.mark.parametrize("response,exc", [
    (TimeoutError("t"), AmbiguousSubmit), (ConnectionResetError("r"), AmbiguousSubmit),
    ((500, b""), AmbiguousSubmit), ((503, b""), AmbiguousSubmit), ((409, b""), AmbiguousSubmit),
    ((201, b"not json"), AmbiguousSubmit), ((400, b"{}"), Rejected), ((403, b"{}"), Rejected),
    ((429, b"{}"), RateLimited)])
def test_write_is_attempted_exactly_once_whatever_happens(monkeypatch, response, exc):
    monkeypatch.setattr(kc, "WIRE_SCHEMA_VERIFIED", True)
    c, tr = client("demo", [response, (201, b'{"order":{"order_id":"SHOULD-NOT-BE-REACHED"}}')])
    with pytest.raises(exc):
        c.create_order(req())
    assert len(tr.calls) == 1


def test_default_transport_is_disabled_offline():
    with pytest.raises(kc.OfflineError):
        kc.https_transport("GET", "demo-api.kalshi.co", "/trade-api/v2/x", {}, None)


def test_credentials_absent_and_key_must_live_outside_repo(tmp_path, monkeypatch):
    with pytest.raises(PermitError):
        kc.Credentials.from_environment("prod")
    key = tmp_path / "k.pem"
    key.write_text("x")
    key.chmod(0o600)
    monkeypatch.setenv("KALSHI_DEMO_KEY_ID", "abc")
    monkeypatch.setenv("KALSHI_DEMO_PRIVATE_KEY_FILE", str(key))
    with pytest.raises(PermitError):
        kc.Credentials.from_environment("demo", repo_root=str(tmp_path))       # inside the "repo"
    creds = kc.Credentials.from_environment("demo", repo_root=str(tmp_path / "elsewhere"))
    assert "abc" not in creds.account and creds.account.startswith("demo-key-")
    with pytest.raises(PermitError):
        kc.Credentials.from_environment("prod")                                # demo creds never satisfy prod
    key.chmod(0o644)
    with pytest.raises(PermitError):
        kc.Credentials.from_environment("demo", repo_root=str(tmp_path / "elsewhere"))


def test_fill_parsing_requires_fee_cost_and_paginates():
    page1 = {"fills": [{"fill_id": "F1", "order_id": "O1", "ticker": T, "side": "no", "count_fp": "0.50",
                        "no_price_dollars": "0.1500", "yes_price_dollars": "0.8500", "fee_cost": "0.0100",
                        "created_time": "2030-01-01T00:00:00Z"}], "cursor": "c2"}
    c, tr = client("demo", [(200, json.dumps(page1).encode()),
                            (200, json.dumps({"fills": [{"fill_id": "F2", "order_id": "O1", "ticker": T, "side": "no",
                                                         "count_fp": "1.00", "no_price_dollars": "0.15"}]}).encode())])
    fills, cur = c.get_fills(order_id="O1")
    assert cur == "c2" and fills[0].price == D("0.15") and fills[0].count == D("0.5") and fills[0].fee == D("0.01")
    with pytest.raises(Exception, match="fee_cost"):
        c.get_fills(order_id="O1", cursor=cur)
    assert "cursor=c2" in tr.calls[1][2] and tr.calls[1][0] == "GET"


def test_rsa_pss_signer_roundtrip(tmp_path):
    """Local-only check that the signer produces a verifiable RSA-PSS/SHA-256 signature."""
    pytest.importorskip("cryptography")
    import base64
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import padding, rsa
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    path = tmp_path / "k.pem"
    path.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                       serialization.NoEncryption()))
    sig = kc.Credentials("demo", "kid", str(path)).signer()(b"1000GET/trade-api/v2/portfolio/balance")
    key.public_key().verify(base64.b64decode(sig), b"1000GET/trade-api/v2/portfolio/balance",
                            padding.PSS(mgf=padding.MGF1(hashes.SHA256()), salt_length=padding.PSS.DIGEST_LENGTH),
                            hashes.SHA256())
