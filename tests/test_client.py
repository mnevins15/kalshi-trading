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


def client(env, responses, permit=True, auth=None, gate=True, role="execution"):
    """A client holding the EXECUTION key (only that key writes; `keyscope.py`)."""
    tr = Transport(responses)
    c = kc.KalshiClient(env, "acct", "key-id", lambda m: "sig", transport=tr, clock=lambda: 1.0, key_role=role)
    if permit:
        mode = "demo" if env == "demo" else "prodcheck"
        c.bind_permit(WritePermit(env, "acct", mode, frozenset([T]), max_orders=1, authorization_run_id=auth))
    if gate:
        c.open_write_gate(stage_a(env))
    return c, tr


def stage_a(env="demo", account="acct", ts=1000, passed=True, **kw):
    """A passing Stage A of the execution key "key-id", as `prodread.read_check` records it."""
    return dict(dict(env=env, account=account, ts=ts, passed=passed, key_role="execution",
                     key_scopes=["read", "write::trade"], key_fingerprint=kc.keyscope.fingerprint("key-id"),
                     key_subaccount_lock=0, execution_read=True), **kw)


def test_socket_headers_are_signed_like_a_read_and_send_nothing():
    from kalshi_trading.modes import shadow
    from kalshi_trading.strategy_a import sources
    signed, now = [], [1_795_000_000.123]
    tr = Transport([])
    c = kc.KalshiClient("prod", "acct", "key-id", lambda m: signed.append(m) or "sig", transport=tr, clock=lambda: now[0])
    h = c.ws_headers()
    # the documentation: timestamp + "GET" + "/trade-api/ws/v2", no query, no host
    assert signed == [b"1795000000123GET/trade-api/ws/v2"] and kc.WS_PATH == sources.KALSHI_WS_PATH
    assert h == {"KALSHI-ACCESS-KEY": "key-id", "KALSHI-ACCESS-TIMESTAMP": "1795000000123", "KALSHI-ACCESS-SIGNATURE": "sig"}
    now[0] += 40                                                  # a later attempt needs a later timestamp (the exchange allows 30 seconds)
    assert c.ws_headers()["KALSHI-ACCESS-TIMESTAMP"] == "1795000040123" and len(signed) == 2
    assert tr.calls == [] and c.requests_made == 0                # nothing was sent
    ro = shadow.ReadOnlyApi(c)                                    # shadow may sign for the data socket, and still cannot write
    assert ro.ws_headers()["KALSHI-ACCESS-KEY"] == "key-id"
    with pytest.raises(PermitError, match="read-only"):
        ro.create_order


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


def test_writes_refused_until_a_read_only_verification_opens_the_gate():
    c, tr = client("demo", [], gate=False)
    with pytest.raises(PermitError, match="write gate"):
        c.create_order(req())
    legacy = {k: v for k, v in stage_a().items() if not k.startswith("key_")}      # made before keys had roles
    for bad in (None, stage_a(passed=False), stage_a(env="prod"), stage_a(account="other"),
                stage_a(ts=1000 - kc.STAGE_A_MAX_AGE_MS - 1), stage_a(ts=2000),       # stale, or from the future
                legacy, stage_a(key_role="data"), stage_a(key_scopes=["read"]), stage_a(key_scopes=["read", "write"]),
                stage_a(key_scopes=["read", "write::trade", "write"]), stage_a(key_fingerprint=kc.keyscope.fingerprint("other-key")),
                stage_a(key_subaccount_lock=None), stage_a(key_subaccount_lock=3), stage_a(key_subaccount_lock=False),
                stage_a(key_subaccount_lock="0"), stage_a(execution_read=False), stage_a(execution_read="yes"),
                {k: v for k, v in stage_a().items() if k != "execution_read"}):     # made before the two-key binding
        with pytest.raises(PermitError):
            c.open_write_gate(bad)
        with pytest.raises(PermitError):
            c.create_order(req())
    assert tr.calls == []


def test_order_body_must_match_the_documented_schema_exactly():
    good = kc.order_body(req(), 0)
    kc.validate_order_body(good)
    for mutate in (lambda b: b.update(post_only=True), lambda b: b.update(expiration_ts=1), lambda b: b.pop("client_order_id"),
                   lambda b: b.update(price="0.15"), lambda b: b.update(price="1.0000"), lambda b: b.update(price=0.15),
                   lambda b: b.update(count="1"), lambda b: b.update(count="0.00"), lambda b: b.update(side="yes"),
                   lambda b: b.update(time_in_force="good_till_canceled"), lambda b: b.update(subaccount="0"),
                   lambda b: b.update(self_trade_prevention_type="maker")):
        b = dict(good)
        mutate(b)
        with pytest.raises(PermitError):
            kc.validate_order_body(b)


def test_pem_from_a_one_line_settings_field_is_rebuilt():
    pem = "-----BEGIN PRIVATE KEY-----\n" + "A" * 64 + "\n" + "B" * 20 + "\n-----END PRIVATE KEY-----\n"
    for mangled in (pem.replace("\n", " "), pem.replace("\n", "\\n"), pem.replace("\n", "")):
        assert kc.Credentials.normalize_pem(mangled).decode() == pem
    with pytest.raises(PermitError):
        kc.Credentials.normalize_pem("not a key")


def test_write_without_permit_or_with_wrong_scope_never_reaches_transport(monkeypatch):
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
    c, tr = client("demo", [(201, json.dumps({"order_id": "O1", "fill_count": "1.00", "remaining_count": "0.00", "ts_ms": 1715793600123}).encode())])
    ack = c.create_order(req())
    method, host, path, headers, body = tr.calls[0]
    assert (method, host, path) == ("POST", "external-api.demo.kalshi.co", "/trade-api/v2/portfolio/events/orders")
    assert ack.order_id == "O1" and ack.exchange_ts == 1715793600123 and json.loads(body)["price"] == "0.1500"
    assert "KALSHI-ACCESS-SIGNATURE" in headers
    for method, path in (("DELETE", kc.ORDERS_PATH), ("POST", "/trade-api/v2/portfolio/orders/batched"),
                         ("PUT", kc.ORDERS_PATH), ("GET", "/other")):
        with pytest.raises(PermitError):
            c._call(method, path)
    c.host = "external-api.kalshi.com"          # a demo client pointed at the production host
    with pytest.raises(PermitError):
        c._call("GET", "/trade-api/v2/portfolio/balance")
    c.host = kc.HOSTS["demo"]
    for wrong in ("external-api-read.kalshi.com", kc.HOSTS["demo"], "external-api.kalshi.com"):   # its reads pointed anywhere but demo's read host
        c.read_host = wrong
        with pytest.raises(PermitError):
            c._call("GET", "/trade-api/v2/portfolio/balance")
        with pytest.raises(PermitError):
            c.create_order(req())               # the order too: a client whose host table was altered sends nothing at all
    assert len(tr.calls) == 1
    assert not hasattr(c, "cancel_order")


@pytest.mark.parametrize("response,exc", [
    (TimeoutError("t"), AmbiguousSubmit), (ConnectionResetError("r"), AmbiguousSubmit), ((201, b"not json"), AmbiguousSubmit),
    # the answers the documentation calls a rejection of the order, whatever their code
    *[((status, b"{}"), Rejected) for status in (400, 401, 403, 404, 410)], ((429, b"{}"), RateLimited),
    # every other one: whether the exchange took the order is not known (408, 409 and 5xx as documented; the rest it does not name)
    *[((status, b"{}"), AmbiguousSubmit) for status in (402, 405, 408, 409, 411, 413, 415, 422, 425, 451, 499, 500, 502, 503, 504, 307, 202)]])
def test_write_is_attempted_exactly_once_whatever_happens(monkeypatch, response, exc):
    c, tr = client("demo", [response, (201, b'{"order_id":"SHOULD-NOT-BE-REACHED"}')])
    with pytest.raises(exc):
        c.create_order(req())
    assert len(tr.calls) == 1


def test_default_transport_is_disabled_offline():
    with pytest.raises(kc.OfflineError):
        kc.https_transport("GET", "external-api-read.demo.kalshi.co", "/trade-api/v2/x", {}, None)
    with pytest.raises(kc.OfflineError):
        kc.https_transport("POST", "external-api.demo.kalshi.co", kc.ORDERS_PATH, {}, b"{}")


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
    page1 = {"fills": [{"fill_id": "F1", "order_id": "O1", "ticker": T, "outcome_side": "no", "book_side": "ask", "count_fp": "0.50",
                        "no_price_dollars": "0.1500", "yes_price_dollars": "0.8500", "fee_cost": "0.0100",
                        "created_time": "2030-01-01T00:00:00Z"}], "cursor": "c2"}
    c, tr = client("demo", [(200, json.dumps(page1).encode()),
                            (200, json.dumps({"fills": [{"fill_id": "F2", "order_id": "O1", "ticker": T, "outcome_side": "no",
                                                         "count_fp": "1.00", "no_price_dollars": "0.15"}], "cursor": ""}).encode())],
                   permit=False, gate=False, role="data")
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


def _j(obj):
    return (200, json.dumps(obj).encode())


def test_market_read_uses_series_category_price_ranges_and_fee_model():
    market = {"market": {"ticker": T, "event_ticker": "KXWEATHER-TEST", "status": "active", "title": "Rain?",
                         "close_time": "2030-01-01T00:15:00Z", "result": "",
                         "price_ranges": [{"start": "0.0000", "end": "0.1000", "step": "0.0010"},
                                          {"start": "0.1000", "end": "0.9000", "step": "0.0100"},
                                          {"start": "0.9000", "end": "1.0000", "step": "0.0010"}]}}
    event = {"event": {"event_ticker": "KXWEATHER-TEST", "series_ticker": "KXWEATHER", "title": "Weather"}}
    series = {"series": {"category": "Climate and Weather", "fee_type": "quadratic", "fee_multiplier": 1}}
    c, tr = client("demo", [_j(market), _j(event), _j(series)], permit=False, gate=False, role="data")
    m = c.get_market(T)
    assert (m.status, m.series, m.category, m.fee_type, m.result) == ("active", "KXWEATHER", "Climate and Weather", "quadratic", None)
    assert [x[2] for x in tr.calls] == ["/trade-api/v2/markets/" + T, "/trade-api/v2/events/KXWEATHER-TEST",
                                        "/trade-api/v2/series/KXWEATHER"]
    assert to_wire("yes", D("0.0557"), m.ticks).wire == "0.0550" and to_wire("no", D("0.0557"), m.ticks).wire == "0.9450"
    from kalshi_trading.money import MoneyError
    for side, lim in (("yes", "0.0009"), ("no", "0.0009")):     # would land on 0.00 / 1.00: never tradable
        with pytest.raises(MoneyError):
            to_wire(side, D(lim), m.ticks)
    c, _ = client("demo", [_j({"market": dict(market["market"], price_ranges=[])}), _j(event), _j(series)], permit=False,
                  gate=False, role="data")
    with pytest.raises(Exception, match="price_ranges"):
        c.get_market(T)


def test_account_reads_parse_fixed_point_fields():
    c, _ = client("demo", [
        _j({"order": {"order_id": "O1", "client_order_id": "kt-abc", "ticker": T, "status": "canceled",
                      "initial_count_fp": "2.00", "fill_count_fp": "0.50", "remaining_count_fp": "0.00"}}),
        (404, b"{}"),
        _j({"market_positions": [{"ticker": T, "position_fp": "-3.00"}], "cursor": ""}),
        _j({"balance": 1234, "balance_dollars": "12.3456"}),
        _j({"settlements": [{"ticker": T, "market_result": "no", "revenue_dollars": "3.0000", "fee_cost": "0.0000",
                             "settled_time": "2030-01-01T00:20:00Z"}], "cursor": ""})], permit=False, gate=False, role="data")
    o = c.get_order("O1")
    assert (o.status, o.count, o.filled, o.client_order_id) == ("canceled", D("2"), D("0.5"), "kt-abc")
    assert c.get_order("O2") is None                             # a just-created order can briefly 404
    assert c.get_position(T) == D("-3") and c.get_balance() == D("12.3456")
    s = c.get_settlement(T)
    assert (s["result"], s["payout"]) == ("no", D("3"))


def test_ed25519_signer_roundtrip(tmp_path):
    pytest.importorskip("cryptography")
    import base64
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ed25519
    key = ed25519.Ed25519PrivateKey.generate()
    path = tmp_path / "k.pem"
    path.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                       serialization.NoEncryption()))
    sig = kc.Credentials("demo", "kid", str(path)).signer()(b"1000POST/trade-api/v2/portfolio/events/orders")
    key.public_key().verify(base64.b64decode(sig), b"1000POST/trade-api/v2/portfolio/events/orders")
