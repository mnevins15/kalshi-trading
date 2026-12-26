"""The options input's route into the live run (Prompt 22): `series.options_inputs`, the guarded transports of the
Deribit adapter, and `series.live_run`, which attaches them to a paper-phase run (refused while the adapter is
disabled, as in this build) and to an observe-phase run only once it is enabled, so that the run's own records show
whether the input was current (`series.Watch`, read by `pilot_live.observed_inputs`).

Every transport here is a fake: no socket is opened (conftest forbids them) and the adapter stays disabled in the
build; a test that needs it enabled says so with monkeypatch, and its host is unblocked the same way."""
from __future__ import annotations

import json
import queue
import urllib.parse

import pytest
from test_series import BTC, Approved, FakeWorld, control_file, jan, permit_for

from kalshi_trading import guards
from kalshi_trading.modes import series, shadow
from kalshi_trading.strategy_a import deribit, live, sources

MIN = 60_000


def enabled(monkeypatch):
    monkeypatch.setattr(deribit, "ENABLED", True)
    monkeypatch.delitem(sources.BLOCKED_HOSTS, "www.deribit.com")


class DeribitWs:
    """Stands where the stream's connection stands: it confirms the subscription as JSON-RPC does."""

    def __init__(self, host, path, headers):
        self.host, self.path, self.headers = host, path, dict(headers)
        self.sent, self.q, self.closed = [], queue.Queue(), False

    def send_text(self, text):
        cmd = json.loads(text)
        self.sent.append(cmd)
        if cmd["method"] == "public/subscribe":
            self.q.put(json.dumps({"jsonrpc": "2.0", "id": cmd["id"], "result": list(cmd["params"]["channels"])}))
        elif cmd["method"] == "public/set_heartbeat":
            self.q.put(json.dumps({"jsonrpc": "2.0", "id": cmd["id"], "result": "ok"}))

    def recv(self, timeout):
        try:
            return self.q.get(timeout=min(timeout, 0.02))
        except queue.Empty:
            return None

    def ping(self):
        pass

    def close(self):
        self.closed = True


class DeribitWorld(FakeWorld):
    """test_series's fake transports, and Deribit's: its stream, its instrument list and an empty trade history."""

    def __init__(self, tmp_path, **kw):
        super().__init__(tmp_path, **kw)
        self.deribit_ws, self.deribit_gets = [], []

    def connect(self, host, path, headers=None):
        if host != deribit.HOST:
            return super().connect(host, path, headers)
        ws = DeribitWs(host, path, headers or {})
        self.deribit_ws.append(ws)
        return ws

    def get(self, host, path, timeout):
        if host != deribit.HOST:
            return super().get(host, path, timeout)
        method, _, query = path.partition("?")
        q = dict(urllib.parse.parse_qsl(query))
        self.deribit_gets.append((method, q))
        if method == f"/api/v2/{deribit.INSTRUMENTS_METHOD}":
            return 200, json.dumps({"result": []}).encode()
        assert method == f"/api/v2/{deribit.HISTORY_METHOD}", method
        return 200, json.dumps({"result": {"trades": [], "has_more": False}}).encode()


# ------------------------------------------------------------------------------------------ the transports
def test_the_transports_are_refused_while_disabled_and_pass_every_gate_at_every_call(tmp_path, monkeypatch):
    calls = []
    connect = lambda host, path, headers=None: calls.append(("connect", host, path, dict(headers or {}))) or DeribitWs(host, path, headers or {})  # noqa: E731
    get = lambda host, path, timeout: calls.append(("get", host, path)) or (200, b'{"result": []}')                                            # noqa: E731
    (tmp_path / "r").mkdir()
    (tmp_path / "s").mkdir()
    released, sealed = control_file(tmp_path / "r"), control_file(tmp_path / "s", released=False)
    now = jan(15, 1) * 1000
    with pytest.raises(deribit.AdapterDisabled, match="disabled"):                # as built: nothing is built
        series.options_inputs(released, check=lambda: None, now_ms=now, connect=connect, get=get)
    monkeypatch.setattr(deribit, "ENABLED", True)
    with pytest.raises(deribit.AdapterDisabled, match="BLOCKED"):                 # its host still blocked
        series.options_inputs(released, check=lambda: None, now_ms=now, connect=connect, get=get)
    assert series.options_enabled() is False
    monkeypatch.delitem(sources.BLOCKED_HOSTS, "www.deribit.com")
    assert series.options_enabled() is True
    o = series.options_inputs(released, check=lambda: None, now_ms=now, connect=connect, get=get)
    assert set(o) == {"opener", "ask", "ask_instruments", "gate", "start_ms"} and o["start_ms"] == series.options_record_start(now)
    window = {"currency": "BTC", "kind": "option", "start_timestamp": jan(14) * 1000, "end_timestamp": jan(14, 59) * 1000, "count": 1000, "sorting": "asc"}
    # KT_OFFLINE=1, as in every test and in CI: every connection and request refused
    for call in (o["opener"], lambda: o["ask"](window), lambda: o["ask_instruments"](deribit.instruments_params()), o["gate"]):
        with pytest.raises(live.SourceBlocked, match="KT_OFFLINE"):
            call()
    monkeypatch.delenv("KT_OFFLINE")
    o_sealed = series.options_inputs(sealed, check=lambda: None, now_ms=now, connect=connect, get=get)
    for call in (o_sealed["opener"], lambda: o_sealed["ask"](window)):           # the release is read afresh at each call
        with pytest.raises(guards.NotReleased):
            call()

    def over():
        raise shadow.ShadowBlocked("the authorization's window is over")
    o_over = series.options_inputs(released, check=over, now_ms=now, connect=connect, get=get)
    for call in (o_over["opener"], lambda: o_over["ask"](window)):
        with pytest.raises(shadow.ShadowBlocked, match="window is over"):
            call()
    assert calls == []                                                            # nothing reached a transport
    ws = o["opener"]()
    assert calls == [("connect", "www.deribit.com", "/ws/api/v2", {})] and ws.subscribed == () and ws.sent == []     # no header, no message
    assert o["ask"](window) == (200, b'{"result": []}')
    assert o["ask_instruments"](deribit.instruments_params()) == (200, b'{"result": []}')
    asked = [c[2] for c in calls[1:]]
    assert asked[0] == "/api/v2/public/get_last_trades_by_currency_and_time?" + urllib.parse.urlencode(window)
    assert asked[1] == "/api/v2/public/get_instruments?currency=BTC&kind=option&expired=false"
    n = len(calls)
    for lo, hi in ((guards.PROTECTED_END_MS - 1, guards.PROTECTED_END_MS + MIN), (guards.PROTECTED_START_MS - MIN, guards.PROTECTED_START_MS)):
        with pytest.raises(guards.IsolationError, match="protected"):           # a window touching December 7-29: never asked
            o["ask"](dict(window, start_timestamp=lo, end_timestamp=hi))
    monkeypatch.setattr(deribit, "ENABLED", False)                                # disabled again after the build: refused at the next call
    for call in (o["opener"], lambda: o["ask"](window), o["gate"]):
        with pytest.raises(deribit.AdapterDisabled):
            call()
    assert len(calls) == n


def test_the_record_starts_where_the_current_grid_reads_and_never_inside_the_protected_window():
    def at(*a):
        from test_warmup import at as _at
        return _at(*a) * 1000
    # the first run after the earliest release: the record may not begin before 30 December 00:00 UTC
    assert series.options_record_start(at(2026, 12, 30, 0, 50)) == guards.PROTECTED_END_MS == at(2026, 12, 30)
    assert deribit.first_grid(series.options_record_start(at(2026, 12, 30, 0, 50))) == at(2026, 12, 31)
    # later: 24 hours before the current grid time, and the current grid is the first it serves
    start = series.options_record_start(at(2027, 1, 5, 15, 1, 7))
    assert start == at(2027, 1, 4, 15) + 1 and deribit.first_grid(start) == at(2027, 1, 5, 15)
    assert series.options_record_start(at(2027, 1, 5, 15, 4, 59)) == start and series.options_record_start(at(2027, 1, 5, 15, 5)) == start + 5 * MIN


# ------------------------------------------------------------------------------------------ the live run
def test_an_observe_run_does_not_attach_the_disabled_adapter_and_its_markets_record_the_options_input_not_current(tmp_path, monkeypatch):
    monkeypatch.delenv("KT_OFFLINE")
    monkeypatch.setattr(shadow, "parity_blocker", lambda artifacts_dir, pin: None)
    w = DeribitWorld(tmp_path)
    seen = {}

    def until(a):
        e = a.run.live.get(BTC)
        if e is None or e["watch"].c["seconds"] < 2:
            return False
        seen.update(c=dict(e["watch"].c), why=dict(e["watch"].options_not_current), options=a.options)
        return True
    w.run(permit_for(), until, artifacts=str(tmp_path / "artifacts"))
    assert w.deribit_ws == [] and w.deribit_gets == [] and seen["options"] is None
    assert seen["c"]["seconds_the_options_input_was_judged"] == seen["c"]["seconds"] and seen["c"]["seconds_the_options_input_was_current"] == 0
    assert seen["why"] == {"options input: not attached to this run": seen["c"]["seconds"]}
    w.shadow.close()


def test_once_enabled_an_observe_run_attaches_the_stream_and_the_history_through_the_gates_and_records_the_verdict(tmp_path, monkeypatch):
    monkeypatch.delenv("KT_OFFLINE")
    monkeypatch.setattr(shadow, "parity_blocker", lambda artifacts_dir, pin: None)
    enabled(monkeypatch)
    w = DeribitWorld(tmp_path)
    seen = {}

    def until(a):
        e = a.run.live.get(BTC)
        hist = [q for m, q in w.deribit_gets if m.endswith(deribit.HISTORY_METHOD)]
        if e is None or e["watch"].c["seconds"] < 2 or len(hist) < 2:
            return False
        seen.update(c=dict(e["watch"].c), why=dict(e["watch"].options_not_current), start=a.options.start_ms, counts=dict(a.options.counts))
        return True
    begun = w.clock()
    status = w.run(permit_for(), until, artifacts=str(tmp_path / "artifacts"), timeout_s=30.0)
    assert status["phase"] == "observe" and status["can_send_orders"] is False
    # the stream: one connection, no header, the heartbeat set and the one channel subscribed, nothing else
    assert [(ws.host, ws.path, ws.headers) for ws in w.deribit_ws] == [("www.deribit.com", "/ws/api/v2", {})] and w.deribit_ws[0].closed
    assert [(c["method"], c["params"]) for c in w.deribit_ws[0].sent] == [("public/set_heartbeat", {"interval": 30}),
                                                                          ("public/subscribe", {"channels": ["trades.option.BTC.100ms"]})]
    assert all("KALSHI-ACCESS-KEY" not in ws.headers for ws in w.deribit_ws)
    # the history: the instrument list first, then the start-up read from the record's start, in windows of at most an hour
    assert w.deribit_gets[0] == (f"/api/v2/{deribit.INSTRUMENTS_METHOD}", {"currency": "BTC", "kind": "option", "expired": "false"})
    hist = [q for m, q in w.deribit_gets[1:]]
    assert seen["start"] == series.options_record_start(begun) == jan(15) * 1000 - 24 * 3600_000 + 1
    assert int(hist[0]["start_timestamp"]) == seen["start"] and all(int(q["end_timestamp"]) - int(q["start_timestamp"]) < deribit.MAX_WINDOW_MS for q in hist)
    assert all(int(q["start_timestamp"]) >= guards.PROTECTED_END_MS for q in hist) and all(q["count"] == "1000" and q["sorting"] == "asc" for q in hist)
    # the observe phase does not ask the input of the rule; its markets record the hub's own verdict, every second
    assert seen["c"]["seconds_the_options_input_was_judged"] == seen["c"]["seconds"] >= 2
    assert seen["c"]["seconds_the_options_input_was_current"] == 0 and list(seen["why"]) == ["options input: never shown ready"]
    w.shadow.close()


def test_the_observe_preview_names_the_options_source_only_once_it_is_enabled(tmp_path, monkeypatch):
    from test_shadow_auth import World
    w = World(tmp_path)
    p = w.preview(phase="observe", feed_status={})
    assert "deribit" not in p["sources_it_connects_to"] and p["sources_it_never_opens"] == ["deribit (options): rights unresolved"]
    enabled(monkeypatch)
    q = w.preview(phase="observe", feed_status={})
    assert q["sources_it_connects_to"] == list(shadow.OBSERVE_SOURCES) + ["deribit"] and q["sources_it_never_opens"] == []
    assert q["preview_hash"] != p["preview_hash"]                                 # an approval of the one is not an approval of the other


def test_the_paper_phase_needs_the_input_and_an_enabled_build_refuses_it_at_its_first_request_under_kt_offline(tmp_path, monkeypatch):
    """Enabled (as a later change would make it) and under KT_OFFLINE, as in CI: the paper run starts, and its options
    stream and history are refused at their first attempt like every other source; nothing is connected or asked."""
    monkeypatch.setattr(shadow, "parity_blocker", lambda artifacts_dir, pin: None)
    enabled(monkeypatch)
    w = DeribitWorld(tmp_path)
    from test_series import ApprovedView
    from kalshi_trading.modes import series_rehearsal as sr
    core = Approved()
    status = w.run(permit_for("paper"), lambda a: "deribit" in a.pump.ended, artifacts=str(tmp_path / "artifacts"), core=core,
                   view=lambda market: ApprovedView(market, core), sim=series.InlineSim(core.worker), fees=sr._rehearsal_fees("KXBTC15M"))
    assert "KT_OFFLINE=1" in status["pump"]["ended"]["deribit"] and w.deribit_ws == [] and w.deribit_gets == []
    assert w.sockets == [] and w.gets == [] and w.listings == []
    w.shadow.close()
