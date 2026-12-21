"""Strategy A integration. The first half needs nothing private and runs in CI. The second half needs the imported
handoff and the separate strategy environment; it skips where they are absent (the handoff never enters the repo or CI)."""
import base64
import glob
import hashlib
import json
import os
import shutil
import socket
import struct
import threading
from decimal import Decimal

import pytest

from kalshi_trading import guards
from kalshi_trading import importer as im
from kalshi_trading import ledger as L
from kalshi_trading.engine import Health
from kalshi_trading.live_loop import LiveLoop
from kalshi_trading.strategy import Decision, ModelNotAvailable, load_strategy
from kalshi_trading.strategy_a import client, live, sources
from kalshi_trading.strategy_a.wsclient import GUID, WsClient, WsClosed

D = Decimal
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
RECORDS = sorted(glob.glob(os.path.join(ROOT, "artifacts", "IMPORT_RECORD-*.json")))
HAVE = bool(RECORDS) and os.path.exists(os.path.join(ROOT, ".venv-strategy", "bin", "python"))
private = pytest.mark.skipif(not HAVE, reason="the private handoff or the strategy environment is not present")


# ------------------------------------------------------------------ nothing private needed
def test_manifest_with_a_file_list_is_the_exact_payload_and_other_digests_are_provenance():
    man = {"files": [{"path": "a.py", "sha256": "1" * 64, "bytes": 3}], "provenance": {"src/x/policy.py": {"sha256": "2" * 64}}}
    listed, sizes, prov = im.payload_listing(man)
    assert listed == {"a.py": "1" * 64} and sizes == {"a.py": 3} and "a.py" not in prov and any("policy.py" in k for k in prov)


def test_research_fee_is_cost_plus_fees_rounded_up_to_the_balance_grid():
    assert client.reference_order_fee([(D("0.5"), D(1))]) == D("0.0175")
    assert client.reference_order_fee([(D("0.055"), D(1))]) == D("0.0037")              # 0.00363825 -> 0.003639 -> grid
    assert client.reference_order_fee([(D("0.41"), D("0.4")), (D("0.42"), D("0.6"))]) == D("0.0171")
    assert client.reference_order_fee([(D("0.5"), D(1))], D("0.01")) == D("0.02")


def test_strategy_a_stays_unavailable_without_approval_and_without_verified_parity(tmp_path):
    art = str(tmp_path)
    with pytest.raises(ModelNotAvailable, match="not approved"):
        load_strategy("strategy-a", {"ticker": "X"}, art)
    pin = {"version": "strategy-a-v1", "outer_sha256": "a" * 64, "path": art, "reviewed_by": "t"}
    with open(os.path.join(art, "APPROVED_MODEL.json"), "w") as fh:
        json.dump(pin, fh)
    with pytest.raises(ModelNotAvailable, match="does not cover 'offline-replay'"):     # a pin that names no scope covers nothing
        load_strategy("strategy-a", {"ticker": "X"}, art)
    with open(os.path.join(art, "APPROVED_MODEL.json"), "w") as fh:
        json.dump(dict(pin, scope=list(im.LIMITED_SCOPE)), fh)
    with pytest.raises(ModelNotAvailable, match="does not cover 'real-money-trading'"):  # the limited approval is not a trading approval
        load_strategy("strategy-a", {"ticker": "X"}, art, use=im.REAL_MONEY)
    with pytest.raises(ModelNotAvailable, match="parity is not verified"):
        load_strategy("strategy-a", {"ticker": "X"}, art)
    for rec, why in (({"outer_sha256": "b" * 64, "btc_parity_verified": True}, "parity is not verified"),          # another artifact's record
                     ({"outer_sha256": "a" * 64, "btc_parity_verified": False}, "parity is not verified"),
                     ({"outer_sha256": "a" * 64, "btc_parity_verified": True, "wrapper_sha256": "old"}, "wrapper changed")):
        with open(os.path.join(art, "PARITY_VERIFIED.json"), "w") as fh:
            json.dump(rec, fh)
        with pytest.raises(ModelNotAvailable, match=why):
            load_strategy("strategy-a", {"ticker": "X"}, art)


def test_payload_check_catches_a_changed_an_added_and_a_linked_file(tmp_path):
    root = tmp_path / "a"
    root.mkdir()
    (root / "x.py").write_bytes(b"x = 1\n")
    man = {"files": [{"path": "x.py", "sha256": hashlib.sha256(b"x = 1\n").hexdigest(), "bytes": 6}]}
    (root / "MANIFEST.json").write_text(json.dumps(man))
    assert client.verify_payload(str(root))["files"] == 1
    (root / "y.py").write_bytes(b"")
    with pytest.raises(ModelNotAvailable, match="no longer matches"):
        client.verify_payload(str(root))
    os.remove(root / "y.py")
    (root / "x.py").write_bytes(b"x = 2\n")
    with pytest.raises(ModelNotAvailable, match="no longer matches"):
        client.verify_payload(str(root))
    (root / "x.py").write_bytes(b"x = 1\n")
    os.symlink(root / "x.py", root / "z.py")
    with pytest.raises(ModelNotAvailable, match="link"):
        client.verify_payload(str(root))


def test_strategy_process_gets_no_credentials_in_its_environment(monkeypatch):
    monkeypatch.setenv("KALSHI_PROD_KEY_ID", "k")
    monkeypatch.setenv("KALSHI_PROD_PRIVATE_KEY_PEM", "p")
    env = client.clean_env()
    assert not any("KALSHI" in k or "KEY" in k or "TOKEN" in k or "PROXY" in k.upper() for k in env)


def test_hub_stamps_one_increasing_timeline_and_reports_silence_and_stale_options():
    hub = live.RawHub()
    assert not hub.status(1000).ok                                       # nothing received
    hub.on_raw("kalshi", '{"type":"orderbook_delta","sending_ts_ms":1000}', 1_000_000_000, 1_000_000_000)
    hub.on_raw("coinbase", "{}", 1_000_000_000)                          # same instant: pushed one nanosecond on
    ev = hub.drain()
    assert [e["recv_ns"] for e in ev] == [1_000_000_000, 1_000_000_001] and hub.drain() == []
    assert "options input not current" in hub.status(1500).reason        # never polled: no silent fallback to the RV value
    hub.options_polled(1400)
    assert hub.status(1500).ok
    assert "kalshi: silent" in hub.status(7000).reason
    hub.on_raw("kalshi", "{}", 7_000_000_000)
    assert "options input not current" in hub.status(700_000).reason or "silent" in hub.status(700_000).reason
    assert hub.connected("kraken") == 1 and hub.connected("kraken") == 2 and hub.reconnects["kraken"] == 1
    with pytest.raises(ValueError):
        hub.on_raw("kraken_futures", "{}", 8_000_000_000)                # the rule does not read it


def test_hourly_quotes_read_the_book_at_the_minute_end_and_forget_it_on_reconnection():
    hq = live.HourlyQuotes()
    snap = {"type": "orderbook_snapshot", "msg": {"market_ticker": "SYNH-T1", "yes_dollars_fp": [["0.5200", "10.00"], ["0.5000", "5.00"]], "no_dollars_fp": [["0.4600", "7.00"]]}}
    hq.on_raw(json.dumps(snap))
    hq.on_raw(json.dumps({"type": "orderbook_delta", "msg": {"market_ticker": "SYNH-T1", "price_dollars": "0.5200", "delta_fp": "-10.00", "side": "yes"}}))
    hq.on_raw(json.dumps({"type": "orderbook_delta", "msg": {"market_ticker": "UNKNOWN", "price_dollars": "0.5", "delta_fp": "1.00", "side": "yes"}}))
    hq.on_raw(json.dumps({"type": "orderbook_snapshot", "msg": {"market_ticker": "SYNH-T2", "yes_dollars_fp": [["0.1000", "1.00"]], "no_dollars_fp": []}}))
    hq.on_raw(json.dumps({"type": "orderbook_snapshot", "msg": {"market_ticker": "SYNH-T3"}}))                  # a book with no order on either side
    hq.on_raw(json.dumps({"type": "orderbook_snapshot", "msg": {"market_ticker": "SYNH-T4", "no_dollars_fp": [["0.9900", "3.00"]]}}))
    rows = hq.minute_rows(1_795_000_080)
    row = lambda t, bid, ask: {"ticker": t, "end_period_ts": 1_795_000_080, "volume_fp": "0.00", "yes_bid": {"close_dollars": bid}, "yes_ask": {"close_dollars": ask}}  # noqa: E731
    # A side without an order is written as research's candles showed it: no bid 0.0000, no ask 1.0000. A book that is known is always a row.
    assert rows == [row("SYNH-T1", "0.5000", "0.5400"), row("SYNH-T2", "0.1000", "1.0000"), row("SYNH-T3", "0.0000", "1.0000"), row("SYNH-T4", "0.0000", "0.0100")]
    assert [hq.quote(t)[2] for t in ("SYNH-T1", "SYNH-T2", "SYNH-T3", "SYNH-T4")] == ["two-sided", "no ask", "empty", "no bid"]
    assert hq.quote("UNKNOWN") is None                                   # a book that is not known is not a quote, and gives no row
    assert [(t, b, a) for _, t, b, a, _ in hq.changes] == [("SYNH-T1", "0.5200", "0.5400"), ("SYNH-T1", "0.5000", "0.5400"), ("SYNH-T2", "0.1000", "1.0000"),
                                                           ("SYNH-T3", "0.0000", "1.0000"), ("SYNH-T4", "0.0000", "0.0100")]
    hq.reconnected()
    assert hq.minute_rows(1_795_000_140) == [] and hq.quote("SYNH-T1") is None
    assert [(t, b, a) for _, t, b, a, _ in hq.changes][-4:] == [(t, None, None) for t in ("SYNH-T1", "SYNH-T2", "SYNH-T3", "SYNH-T4")]   # each trail says so


def test_deribit_and_coinbase_rows_take_the_shape_the_frozen_loaders_read():
    tr = {"instrument_name": "BTC-27NOV26-90000-P", "timestamp": 1_795_000_000_000, "iv": 48.5, "index_price": 91000.0, "amount": 0.5, "direction": "sell"}
    row = sources.deribit_trade_row(tr)
    assert row[:7] == [1_795_000_000_000, 48.5, 91000.0, 0.5, 90000.0, False, "sell"] and row[8] is None and row[9] is None
    assert row[7] == 1_795_766_400_000.0                                 # 2026-11-27 08:00 UTC
    assert sources.deribit_trade_row({"instrument_name": "BTC-PERPETUAL"}) is None
    assert sources.deribit_trade_row({"instrument_name": "ETH-27NOV26-3000-C"}) is None
    # research's own pattern (operational handoff, e018/deribit.py): what it read is read; nothing else is
    one = dict(tr, instrument_name="BTC-5JAN27-95000-C")
    assert sources.deribit_trade_row(one)[4:6] == [95000.0, True] and sources.deribit_trade_row(one)[7] == 1_799_136_000_000.0   # 5 January 2027 08:00 UTC
    for name in ("BTC-27NOV26-90000.5-P", "BTC-27NOV26-1e5-P", "BTC-127NOV26-90000-P", "BTC-27Nov26-90000-P", "BTC-27NOV2026-90000-P",
                 "BTC-27XYZ26-90000-P", "BTC-31FEB27-90000-P", "BTC-27NOV26-90000-X", "BTC-27NOV26", "BTC-CS-27NOV26-90000_95000",
                 "BTC-27NOV26-90000-P-X", "btc-27NOV26-90000-P", " BTC-27NOV26-90000-P", None):
        assert sources.deribit_trade_row(dict(tr, instrument_name=name)) is None, name
    # a block or Block RFQ trade is passed through with its ids: the frozen screen leaves it out, not this row
    blk = sources.deribit_trade_row(dict(tr, block_trade_id="BLOCK-1", block_rfq_id=7))
    assert blk[8:] == ["BLOCK-1", 7]
    assert sources.coinbase_candle_rows([[120, 1, 2, 1.5, 1.7, 9], [60, 1, 2, 1.5, 1.6, 9]]) == [[60, 1.0, 2.0, 1.5, 1.6], [120, 1.0, 2.0, 1.5, 1.7]]


def test_no_data_connection_offline_before_release_or_to_deribit(tmp_path, monkeypatch):
    control = L.Ledger(str(tmp_path / "control.db"), writer=True)
    opened = []
    fake = lambda *a, **k: opened.append(a) or pytest.fail("a connection was opened")   # noqa: E731
    with pytest.raises(live.SourceBlocked, match="KT_OFFLINE"):
        live.open_source("coinbase", control, connect=fake)
    monkeypatch.delenv("KT_OFFLINE")
    with pytest.raises(guards.NotReleased):
        live.open_source("coinbase", control, connect=fake)             # the window is sealed
    with pytest.raises(guards.NotReleased):
        live.open_source("kalshi", control, connect=fake)
    with pytest.raises(live.SourceBlocked, match="Deribit"):
        live.open_source("deribit", control, connect=fake)              # refused even after a release
    assert opened == [] and "www.deribit.com" not in sources.STAGE_C_HOSTS
    assert not any("research" in h for h in sources.STAGE_C_HOSTS)
    control.close()


def test_safeguards_only_block_and_every_blocked_signal_is_recorded():
    d = Decision(1_795_000_000_000, "X", {}, None, "yes", D(1), D("0.43"), D("0.47"), {"seen_from_open": True})
    assert live.safeguards(d, now_ms=d.ts + 100, health=Health(True)) == (d, None)
    for kw, why in ((dict(now_ms=d.ts + 100, health=Health(False, "kalshi: silent for 6000 ms")), "silent"), (dict(now_ms=d.ts + 900, health=Health(True)), "after its second")):
        out, blocked = live.safeguards(d, **kw)
        assert out.side is None and out.limit is None and why in out.skip and blocked["side"] == "yes" and blocked["limit"] == "0.43"
    late = Decision(d.ts, "X", {}, None, "no", D(1), D("0.20"), D("0.30"), {"seen_from_open": False})
    assert "not observed from its open" in live.safeguards(late, now_ms=d.ts, health=Health(True))[0].skip
    skip = Decision(d.ts, "X", {}, "no value")
    assert live.safeguards(skip, now_ms=d.ts + 10_000, health=Health(False, "x")) == (skip, None)       # a skip stays the rule's own skip


def _serve(sock, script):
    """A scripted WebSocket server on one end of a socket pair."""
    buf = b""
    while b"\r\n\r\n" not in buf:
        buf += sock.recv(4096)
    key = [ln.split(": ", 1)[1] for ln in buf.decode().split("\r\n") if ln.lower().startswith("sec-websocket-key")][0]
    accept = base64.b64encode(hashlib.sha1((key + GUID).encode()).digest()).decode()
    sock.sendall(f"HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Accept: {accept}\r\n\r\n".encode())

    def frame(op, data, fin=True):
        n = len(data)
        head = bytes([(0x80 if fin else 0) | op]) + (bytes([n]) if n < 126 else bytes([126]) + struct.pack(">H", n))
        sock.sendall(head + data)
    for step in script:
        step(frame, sock)


def _read_client_frame(sock):
    b0, b1 = sock.recv(2)
    n = b1 & 0x7F
    mask = sock.recv(4)
    data = b""
    while len(data) < n:
        data += sock.recv(n - len(data))
    return b0 & 0x0F, bytes(b ^ mask[i % 4] for i, b in enumerate(data))


def test_websocket_client_subscribes_reads_fragments_answers_pings_and_sees_the_close():
    a, b = socket.socketpair()
    seen = {}

    def script_sub(frame, sock):
        seen["sub"] = _read_client_frame(sock)
        frame(0x1, b'{"n":1}')
        frame(0x1, b'{"big":"', fin=False)
        frame(0x0, b"x" * 300 + b'"}')
        frame(0x9, b"hi")
        seen["pong"] = _read_client_frame(sock)
        frame(0x8, b"")
    t = threading.Thread(target=_serve, args=(b, [script_sub]), daemon=True)
    t.start()
    ws = WsClient("example.invalid", "/feed", sock=a)
    ws.send_text('{"type":"subscribe"}')
    assert ws.recv() == '{"n":1}' and json.loads(ws.recv())["big"] == "x" * 300
    with pytest.raises(WsClosed):
        ws.recv()
    t.join(2)
    assert seen["sub"] == (0x1, b'{"type":"subscribe"}') and seen["pong"] == (0xA, b"hi") and not ws.open
    ws.close()
    b.close()
    with pytest.raises(ValueError, match="loopback"):
        WsClient("example.invalid", tls=False)


def test_subscriptions_name_only_the_channels_the_rule_reads():
    k = sources.subscriptions("kalshi", tickers=["T"])
    # as Kalshi's documentation gives them: the index first, one command per channel, the old NO-price format asked for by name
    assert k == [{"id": 1, "cmd": "subscribe", "params": {"channels": ["cfbenchmarks_value"], "index_ids": ["BRTI"]}},
                 {"id": 2, "cmd": "subscribe", "params": {"channels": ["orderbook_delta"], "market_tickers": ["T"], "use_yes_price": False}},
                 {"id": 3, "cmd": "subscribe", "params": {"channels": ["trade"], "market_tickers": ["T"]}}]
    assert json.dumps(k[1]).count('"use_yes_price": false') == 1
    k_book = k[1]["params"]
    h = sources.subscriptions("kalshi_hourly", tickers=["H-1", "H-2"])
    assert h == [{"id": 1, "cmd": "subscribe", "params": {"channels": ["orderbook_delta"], "market_tickers": ["H-1", "H-2"], "use_yes_price": False}}]
    # before any market is listed: the index alone, and nothing at all for the ladder. No market command without a market.
    for none in (None, []):
        assert sources.subscriptions("kalshi", tickers=none) == k[:1] and sources.subscriptions("kalshi_hourly", tickers=none) == []
        with pytest.raises(ValueError, match="at least one market ticker"):
            sources.market_subscribe("orderbook_delta", none or [], 7)
    # a market listed later is added by the same command, repeated with the new tickers: what the research collector sent
    # every time a market was listed, and so the one way of adding a market whose answer the research record shows
    again = sources.market_subscribe("orderbook_delta", ["NEW-1", "NEW-2"], 124)
    assert again == {"id": 124, "cmd": "subscribe", "params": {"channels": ["orderbook_delta"], "market_tickers": ["NEW-1", "NEW-2"], "use_yes_price": False}}
    assert {k: v for k, v in again["params"].items() if k != "market_tickers"} == {k: v for k, v in k_book.items() if k != "market_tickers"}
    assert "market_ticker" not in again["params"]                                           # one of the two only
    assert not hasattr(sources, "add_markets_command")                                      # the documentation's other way is not used
    # the venues: the research collector's own texts, without the one channel the frozen pass ignores
    assert sources.subscriptions("coinbase") == [{"type": "subscribe", "product_ids": ["BTC-USD"], "channels": ["level2_batch", "matches", "heartbeat"]}]
    assert sources.subscriptions("kraken") == [{"method": "subscribe", "params": {"channel": "book", "symbol": ["BTC/USD"], "depth": 100, "snapshot": True}},
                                               {"method": "subscribe", "params": {"channel": "trade", "symbol": ["BTC/USD"], "snapshot": False}}]
    assert sources.subscriptions("bitstamp") == [{"event": "bts:subscribe", "data": {"channel": "live_trades_btcusd"}},
                                                 {"event": "bts:subscribe", "data": {"channel": "order_book_btcusd"}}]
    assert all(v["status"] and v["rights"] for v in sources.SOURCES.values())


# ------------------------------------------------------------------ with the imported handoff (never in CI)
@pytest.fixture(scope="module")
def art(tmp_path_factory):
    """A scratch artifacts folder pointing at the real, read-only extraction: the real records are never touched."""
    d = tmp_path_factory.mktemp("artifacts")
    with open(RECORDS[0]) as fh:
        rec = json.load(fh)
    rec["extracted_to"] = os.path.join(ROOT, rec["extracted_to"]) if not os.path.isabs(rec["extracted_to"]) else rec["extracted_to"]
    with open(d / os.path.basename(RECORDS[0]), "w") as fh:
        json.dump(rec, fh)
    return str(d), rec


@pytest.fixture(scope="module")
def scenario(art):
    fx = os.path.join(art[1]["extracted_to"], "fixtures", "scenario")
    with open(os.path.join(fx, "input.json")) as fh:
        inp = json.load(fh)
    with open(os.path.join(fx, "expected.json")) as fh:
        exp = json.load(fh)
    return inp, exp


@private
def test_quick_parity_passes_but_verifies_nothing_before_owner_approval(art):
    d, rec = art
    r = client.run_parity(d, rec["outer_sha256"], repo_root=ROOT, quick=True)
    assert r["result"] == "PASS" and r["per_second"]["earliest_divergence"] is None and r["engine_checks"]["result"] == "PASS"
    assert r["decisions"]["orders_from_the_chain"] == r["decisions"]["orders_expected"] > 0
    assert all(f["earliest_divergence"] is None for f in r["fills"].values())
    assert r["btc_parity_verified"] is False and not os.path.exists(os.path.join(d, "PARITY_VERIFIED.json"))
    assert "the owner has not approved this artifact" in r["why_not_verified"] and "the run was the quick one" in r["why_not_verified"]
    with pytest.raises(ModelNotAvailable):
        load_strategy("strategy-a", {"ticker": "SYN15M-A"}, d)
    assert "NOT APPROVED" in client.approval_summary(d, rec["outer_sha256"])


@private
def test_engine_loop_over_the_scenario_gives_the_reference_decisions_exactly(art, scenario, tmp_path):
    """Raw messages -> hub -> LiveLoop -> isolated strategy process -> Decision, against the handoff's expected orders.
    ONE strategy process prices both markets of the scenario; each market's loop reads its own view of it."""
    d, rec = art
    inp, exp = scenario
    t0 = inp["t0_ns"]
    core = client.Core(d, repo_root=ROOT, candidate=rec["outer_sha256"])
    strat, strat_b = (client.StrategyA({"ticker": t}, core=core) for t in ("SYN15M-A", "SYN15M-B"))
    try:
        assert strat.worker is strat_b.worker is core.worker
        assert strat.IS_REAL and not strat.APPROVED and rec["outer_sha256"][:16] in strat.MODEL_PIN and strat.required_margin == D("0.02")
        strat.on_event({"source": "minutes", "rows": inp["spot_minutes"]})
        for rows in inp["option_trades"].values():
            strat.on_event({"source": "option_trades", "rows": rows})
        strat.on_event({"source": "ladder_listing", "markets": inp["ladder_listing"]})
        for event, rows in inp["ladder_candles"].items():
            strat.on_event({"source": "ladder_candles", "event": event, "rows": rows})
        hub = live.RawHub()
        ev = sorted([(t0 + round(at * 1e9), rank, n, stream, conn, raw) for rank, (key, stream) in enumerate(
            (("kalshi_ws", "kalshi"), ("kalshi_rest", "kalshi_rest"), ("coinbase", "coinbase"), ("kraken", "kraken"), ("bitstamp", "bitstamp")))
            for n, (at, conn, raw) in enumerate(inp[key])])
        signals, signals_b = [], []
        loop = LiveLoop(strategy=strat, sync=hub, ticker="SYN15M-A", sink=lambda dec, h: signals.append(dec))
        loop_b = LiveLoop(strategy=strat_b, sync=hub, ticker="SYN15M-B", sink=lambda dec, h: signals_b.append(dec))
        i, both = 0, {}
        first, last = -(-ev[0][0] // 10**9), ev[-1][0] // 10**9
        for t in range(first, last + 1):
            while i < len(ev) and ev[i][0] <= t * 10**9:
                hub.on_raw(ev[i][3], ev[i][5], ev[i][0], conn=ev[i][4])
                i += 1
            dec = loop.tick(t * 1000)
            dec_b = loop_b.tick(t * 1000)                                 # the same second, priced once
            for ticker, r in strat.rows.items():
                both[(ticker, r["t_s"])] = (r["side"], r["limit_px"], r["quantity"], r["reason"])
            if dec.skip is None:
                assert dec.limit == D(strat.rows["SYN15M-A"]["limit_px"]) / 10000 and dec.count == 1
            assert dec_b.ticker == "SYN15M-B" and (dec_b.skip is None) == (strat.rows.get("SYN15M-B", {}).get("side") is not None)
        ps = exp["per_second"]
        want = {(ps["ticker"][k], ps["t_s"][k]): (ps["side"][k], ps["limit_px"][k], ps["quantity"][k], ps["reason"][k]) for k in range(len(ps["ticker"]))}
        assert both == want                                               # every second of both markets: side, limit, quantity, reason
        a_orders = [(k[1], v[0], v[1]) for k, v in sorted(want.items()) if k[0] == "SYN15M-A" and v[0] is not None]
        assert [(s.ts // 1000, s.side, int(s.limit * 10000)) for s in signals] == a_orders and len(a_orders) > 50
        b_orders = [(k[1], v[0], v[1]) for k, v in sorted(want.items()) if k[0] == "SYN15M-B" and v[0] is not None]
        assert [(s.ts // 1000, s.side, int(s.limit * 10000)) for s in signals_b] == b_orders and len(b_orders) > 50
        assert core.stepped == last and core.refusals == [] and core.fault is None
        # the frozen one-second fill code on the recorded stream, through the same process: the uncapped research ledger
        led = exp["ledgers"]["S3, one second (the registered primary accounting)"]
        mk = {t: [m["open_ns"], m["close_ns"]] for t, m in exp["markets"].items()}
        orders = {}
        for (ticker, t_s), v in sorted(want.items()):
            if v[0] is not None:
                orders.setdefault(ticker, []).append([0 if v[0] == "yes" else 1, t_s - mk[ticker][0] // 10**9, v[1]])
        got = strat.worker.request({"op": "simulate", "ws": [[e[0], e[0], e[4], e[5]] for e in ev if e[3] == "kalshi"], "markets": mk, "orders": orders})["fills"]
        flat = [f for ticker in sorted(got, key=lambda t: mk[t][1]) for f in got[ticker]]
        assert [f["got_hundredths"] for f in flat] == led["got_hundredths"] and [f["cost_micro"] for f in flat] == led["cost_micro"]
        assert [f["fee_direct_micro"] for f in flat] == led["fee_direct_micro"] and [f["arrival_ms"] for f in flat] == led["a_ms"]
        # research fee arithmetic in the engine agrees with the frozen ledger, order by order
        for f in flat:
            if f["got_hundredths"] == 100:
                assert client.reference_order_fee([(D(f["cost_micro"]) / 1_000_000, D(1))]) * 1_000_000 == f["fee_direct_micro"]
        # the frozen contract check on what was received: both markets' strikes and settlements against the index averages
        con = core.ask({"op": "contract", "last": 1})
        chk, shown = con["contract"], con["markets"]
        assert chk["markets"] == 2 and chk["strike_listed_and_computed"] == chk["strike_equal"] >= 1 and chk["examples"] == []
        assert chk["result_checked"] == chk["result_as_rule"] >= 1
        assert [m["ticker"] for m in shown] == ["SYN15M-B"] and shown[0]["result"] in ("yes", "no") and core.ask({"op": "contract", "last": 0})["markets"] == []
        # what the process holds, for the operator: sizes of every table and the memory high-water mark
        sizes = core.ask({"op": "counts"})
        assert sizes["counts"]["ticks"] == last - first + 1 and sizes["counts"]["candles_dropped_after_their_minute"] > 0
        assert sizes["sizes"]["kalshi_markets"] == 2 and sizes["sizes"]["spot_minutes"] == len(inp["spot_minutes"]) and sizes["max_rss_kb"] > 10_000
        # a ladder listing the frozen table cannot read is declined: the listing before stays, and nothing faults
        events = {m["event_ticker"] for m in inp["ladder_listing"]}
        twin = [dict(m, event_ticker=m["event_ticker"] + "-TWIN", ticker=m["ticker"] + "-TWIN") for m in inp["ladder_listing"]]
        got = strat.on_event({"source": "ladder_listing", "markets": inp["ladder_listing"] + twin})
        assert "refused" in got and got["hourly_events"] == len(events) and core.refusals[-1]["what"] == "ladder_listing" and core.fault is None
        assert strat.on_event({"source": "ladder_listing", "markets": inp["ladder_listing"]}) == {"ok": True, "hourly_events": len(events)}
        # a message stamped inside a second already decided is a fault, and a fault ends decisions for good, for both markets
        strat.pending.append(["kalshi", (last - 5) * 10**9, (last - 5) * 10**9, 1, "{}"])
        bad = strat.decide((last + 1) * 1000)
        assert bad.skip.startswith("fault:") and "CausalityError" in bad.skip
        assert strat.decide((last + 2) * 1000).skip.startswith("fault:") and strat_b.decide((last + 2) * 1000).skip.startswith("fault:")
        strat.close()
        strat_b.close()
        assert core.worker.proc is not None                               # a view does not end the process it shares
    finally:
        core.close()
    assert client.verify_payload(rec["extracted_to"])["files"] == rec["files"] - 1          # nothing was written into the handoff


@private
def test_private_venue_subscriptions_are_the_research_collectors_own_texts(art):
    """The collector's module is shipped as reference and is read here as text: parsed, never imported or run."""
    import ast
    path = os.path.join(art[1]["extracted_to"], "frozen", "src", "kalshi_research", "live", "feeds.py")
    with open(path) as fh:
        tree = ast.parse(fh.read())
    theirs = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and getattr(node.func, "id", None) == "Venue" and len(node.args) >= 3 and isinstance(node.args[0], ast.Constant):
            theirs[node.args[0].value] = [ast.literal_eval(call.args[0]) for call in node.args[2].elts]      # each element is _j({...})
    assert {"coinbase", "kraken", "bitstamp"} <= set(theirs)
    coinbase = dict(theirs["coinbase"][0], channels=[c for c in theirs["coinbase"][0]["channels"] if c != "ticker"])
    assert sources.subscriptions("coinbase") == [coinbase] and len(theirs["coinbase"]) == 1
    assert sources.subscriptions("kraken") == theirs["kraken"]
    assert sources.subscriptions("bitstamp") == theirs["bitstamp"]
    # and Kalshi's commands use only parameters and channels the collector was allowed to send, plus the one stated on purpose
    allow = open(os.path.join(os.path.dirname(os.path.dirname(path)), "kalshi", "allowlist.py")).read()
    for cmd in sources.subscriptions("kalshi", tickers=["T"]) + sources.subscriptions("kalshi_hourly", tickers=["H"]) + [sources.market_subscribe("trade", ["T2"], 9)]:
        assert cmd["cmd"] == "subscribe" and f'"{cmd["cmd"]}"' in allow
        for key in cmd["params"]:
            assert key == "use_yes_price" or f'"{key}"' in allow
        assert all(f'"{c}"' in allow for c in cmd["params"].get("channels", []))
    # a market listed later: the collector repeats `subscribe` with the new tickers, and so does this engine
    src = open(path).read()
    assert 'await self.command(ws, "subscribe", {"channels": [channel], "market_tickers": new})' in src


@private
def test_a_tampered_copy_of_the_handoff_is_refused_before_anything_runs(art, tmp_path):
    d, rec = art
    copy = tmp_path / "copy"
    shutil.copytree(rec["extracted_to"], copy)
    target = copy / "frozen" / "reports" / "e021" / "model.json"
    os.chmod(target, 0o644)
    target.write_bytes(target.read_bytes().replace(b"0", b"1", 1))
    fake = dict(rec, extracted_to=str(copy))
    other = tmp_path / "art"
    other.mkdir()
    with open(other / os.path.basename(RECORDS[0]), "w") as fh:
        json.dump(fake, fh)
    with pytest.raises(ModelNotAvailable, match="no longer matches"):
        client.run_parity(str(other), rec["outer_sha256"], repo_root=ROOT, quick=True)
    with pytest.raises(ModelNotAvailable, match="no longer matches"):
        client.StrategyA({"ticker": "SYN15M-A"}, str(other), repo_root=ROOT, candidate=rec["outer_sha256"])


@private
def test_private_the_recorded_complete_parity_run_covers_feed_holes_and_the_day_boundary_for_the_wrapper_as_it_is_now():
    """The complete run takes minutes, so it is not repeated here: this reads its record and fails loudly if the
    wrapper changed since (BTC modes are blocked then anyway; `kt parity` must be run again)."""
    art = os.path.join(ROOT, "artifacts")
    if not os.path.exists(os.path.join(art, "PARITY_VERIFIED.json")):
        pytest.skip("no complete parity run on record")
    with open(os.path.join(art, "PARITY_VERIFIED.json")) as fh:
        ver = json.load(fh)
    assert ver["wrapper_sha256"] == client.wrapper_sha256(), "the wrapper changed since the complete parity run: run `kt parity` again"
    with open(os.path.join(art, f"PARITY_REPORT-{ver['outer_sha256'][:16]}.json")) as fh:
        rep = json.load(fh)
    assert rep["complete"] and rep["result"] == "PASS" and rep["btc_parity_verified"] and rep["wrapper_sha256"] == ver["wrapper_sha256"]
    assert rep["network_removed_for_the_run"] is True and rep["per_second"]["earliest_divergence"] is None
    assert all(f["earliest_divergence"] is None and f["orders_expected"] == f["orders_from_the_chain"] for f in rep["fills"].values())
    h = rep["feed_holes"]
    assert h["complete"] and h["result"] == "PASS" and "SYNTHETIC" in h["what"]
    fc = h["frozen_clock"]
    assert fc["result"] == "PASS" and fc["sequences"] == 300 and fc["sequences_that_differ"] == 0 and fc["holes_longer_than_the_frozen_hour"] > 1000
    assert len(h["records"]) == 4
    for x in h["records"]:
        assert x["result"] == "PASS" and x["problems"] == [] and x["unexplained"] == {"values": 0, "earliest": None}, x["name"]
        assert x["rows_research_has_and_the_chain_does_not"] == 0 and x["columns_compared"] == 60 and x["values_compared"] > 100_000
    longer, shorter = h["records"][2], h["records"][3]                 # the frozen hour, from both sides
    assert longer["hole_lengths_s"]["kalshi"] == [3601] and shorter["hole_lengths_s"]["kalshi"] == []
    assert shorter["rows_from_the_chain"] == shorter["rows_from_the_frozen_batch_code"]
    assert h["negative_control"]["must"] == "FAIL" == h["negative_control"]["did"] and h["negative_control"]["unexplained_values"] > 0
    d = rep["day_boundary"]                                             # R9: carried over a midnight the way the frozen passes are
    assert d["result"] == "PASS" and d["problems"] == [] and "SYNTHETIC" in d["what"] and d["messages_after_midnight"] > 0
    k = d["kalshi"]
    assert k["values_that_differ"] == 0 and k["earliest"] is None and k["rows_only_in_the_chain"] == 0
    assert k["rows_from_the_chain"] == k["rows_from_the_frozen_two_day_carry"] > k["rows_after_midnight"] > 500 and k["columns_in_a_row"] > 100
    assert set(d["venues"]) == {"coinbase", "kraken", "bitstamp"}
    assert all(v["seconds_that_differ"] == 0 and v["seconds_after_midnight"] > 500 for v in d["venues"].values())
    st = d["state"]
    assert all(st["identical"].values()) and len(st["identical"]) == 7 and st["day_boundaries_the_chain_applied"] == 1
    assert st["left_behind"] == ["SYN15M-OLD-LEFT"] and "SYN15M-OLD-KEPT" in st["markets_held_by_the_chain_afterwards"]
    assert st["markets_held_by_the_chain_afterwards"] == st["markets_held_by_research_afterwards"]
    nc = d["negative_control"]
    assert nc["must"] == "FAIL" == nc["did"] and nc["state_that_differs"] and nc["markets_still_held"] == ["SYN15M-OLD-LEFT"]
