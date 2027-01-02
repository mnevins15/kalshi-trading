"""`kt feed-check` (modes/feed_check.py, Prompt 22): bounded and read-only through the actual adapters, on fake
transports. Every refusal comes before anything is opened; a run leaves nothing behind, qualifies nothing, names no
market, strike, key or account, and runs only while every STOP switch is set (Prompt 26; test_feed_reading.py has the
tests of that rule, of the book text's counts and of the frozen reader's reading). `World` sets both switches."""
from __future__ import annotations

import ast
import fcntl
import hashlib
import json
import os
import pty
import queue
import signal
import socket
import sys
import threading
import time
from datetime import datetime, timezone

import pytest
from kit import Interrupted, signal_that_can_start_no_thread
from test_series import BTC, Approved, FakeWorld, FakeWs, jan

from kalshi_trading import cli, guards, stopping
from kalshi_trading import ledger as L
from kalshi_trading.modes import feed_check as fc
from kalshi_trading.modes import shadow
from kalshi_trading.strategy_a import client, sources, store

DIGEST = "ab" * 32
PERMISSION = "the owner's own statement of the basis for this use (test)"


def iso(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).isoformat().replace("+00:00", "Z")


class ChattyWs(FakeWs):
    """A connection that also speaks: Kalshi's index once every 200 ms, with the sender's stamp the reference reads;
    each venue a message every 100 ms: Coinbase trades (its fifth without its size, a missing field the check must
    count); Kraken and Bitstamp a trade, then their whole book, in turn (the reference reads their lag from the book)."""

    def __init__(self, world, host, path, headers):
        super().__init__(world, host, path, headers)
        self.n, self.next_ms = 0, None

    def recv(self, timeout):
        try:
            return self.q.get_nowait()
        except queue.Empty:
            pass
        now = self.world.clock()
        if self.next_ms is None:
            self.next_ms = now + 50
        if now < self.next_ms:
            time.sleep(min(timeout, 0.02))
            return None
        self.n += 1
        sent = now - 40                                                           # made up: 40 ms on the way
        if self.host == sources.KALSHI_WS_HOST and "orderbook_delta" not in self.answers.sids:
            return None                                                           # nothing before the subscription is answered
        if self.host == sources.KALSHI_WS_HOST:
            if self.answers.sids.get("cfbenchmarks_value") is None or self.path.endswith("hourly"):
                return None
            self.next_ms = now + 200
            return json.dumps({"type": "cfbenchmarks_value", "sid": self.answers.sids["cfbenchmarks_value"], "sending_ts_ms": sent,
                               "msg": {"data": json.dumps({"type": "value", "id": "BRTI", "value": 97000.0 + self.n, "time": sent})}})
        self.next_ms = now + 100
        if "coinbase" in self.host:
            m = {"type": "match", "trade_id": self.n, "sequence": 1000 + self.n, "product_id": "BTC-USD", "price": "97000.00", "size": "0.01",
                 "side": "sell" if self.n % 2 else "buy", "time": iso(sent)}
            if self.n == 5:
                del m["size"]
            return json.dumps(m)
        if "kraken" in self.host and self.n % 2 == 0:
            return json.dumps({"channel": "book", "type": "snapshot", "data": [{"symbol": "BTC/USD", "bids": [{"price": 96999.0, "qty": 0.5}],
                                                                                 "asks": [{"price": 97001.0, "qty": 0.5}], "checksum": 0,
                                                                                 "timestamp": iso(sent)}]})
        if "kraken" in self.host:
            return json.dumps({"channel": "trade", "type": "update", "data": [{"symbol": "BTC/USD", "side": "buy", "price": 97000.0, "qty": 0.01,
                                                                                "ord_type": "market", "trade_id": self.n, "timestamp": iso(sent)}]})
        if "bitstamp" in self.host and self.n % 2 == 0:
            return json.dumps({"event": "data", "channel": "order_book_btcusd", "data": {"bids": [["96999", "0.5"]], "asks": [["97001", "0.5"]],
                                                                                          "timestamp": str(sent // 1000), "microtimestamp": str(sent * 1000)}})
        if "bitstamp" in self.host:
            return json.dumps({"event": "trade", "channel": "live_trades_btcusd", "data": {"id": self.n, "amount": 0.01, "amount_str": "0.01000000",
                                                                                            "price": 97000, "price_str": "97000", "type": 0,
                                                                                            "microtimestamp": str(sent * 1000)}})
        return None


class World(FakeWorld):
    def __init__(self, tmp_path):
        super().__init__(tmp_path)
        self.shadow.close()                                                       # the feed check never opens the shadow ledger
        os.remove(str(tmp_path / "shadow.db"))
        self.state_dir = str(tmp_path)                                            # control.db is here, as in <state>
        self.art = str(tmp_path / "artifacts")
        os.makedirs(self.art)
        with open(os.path.join(self.art, "APPROVED_MODEL.json"), "w") as fh:
            json.dump({"version": "strategy-a-v1", "outer_sha256": DIGEST, "path": self.art, "reviewed_by": "owner", "scope": ["infrastructure-development"]}, fh)
        self.calls = 0
        # both STOP switches, set: the feed owner's in <state>, the order sender's in a folder of its own (made up)
        self.stops = [os.path.join(self.state_dir, "STOP"), str(tmp_path / "kt-exec" / "STOP")]
        os.makedirs(os.path.dirname(self.stops[1]))
        for path in self.stops:
            open(path, "w").close()

    def connect(self, host, path, headers=None):
        ws = ChattyWs(self, host, path, headers or {})
        self.sockets.append(ws)
        return ws

    def connect_api(self):
        self.calls += 1
        return self


EMPTY = hashlib.sha256(b"").hexdigest()


def files(root: str) -> dict:
    """Every file under `root` and the hash of its bytes, but SQLite's own side files of a ledger opened read-only:
    its shared-memory index (`-shm`) and its write-ahead log (`-wal`), which must be EMPTY (nothing was written)."""
    out = {}
    for d, _, names in os.walk(root):
        for n in names:
            p = os.path.join(d, n)
            with open(p, "rb") as fh:
                h = hashlib.sha256(fh.read()).hexdigest()
            if n.endswith("-shm") or (n.endswith("-wal") and h == EMPTY):
                continue
            out[os.path.relpath(p, root)] = h
    return out


@pytest.fixture
def gates(monkeypatch):
    monkeypatch.delenv("KT_OFFLINE")                                              # sockets stay forbidden by conftest; the transports are fakes
    monkeypatch.setattr(shadow, "parity_blocker", lambda artifacts_dir, pin: None)      # the parity gate has its own tests


def start(w, seconds=4, **kw):
    kw.setdefault("permission", PERMISSION)
    kw.setdefault("stop_files", w.stops)
    kw.setdefault("signals", False)
    return fc.run(state_dir=w.state_dir, artifacts_dir=w.art, connect_api=w.connect_api, seconds=seconds,
                  clock=w.clock, connect=w.connect, get=w.get, core=Approved(), **kw)


# ------------------------------------------------------------------------------------------------ refusals
def test_every_refusal_comes_before_anything_is_opened_and_leaves_nothing(tmp_path, gates, monkeypatch):
    w = World(tmp_path)
    before = files(w.state_dir)
    cases = [(dict(seconds=9), "--seconds must be"), (dict(seconds=901), "--seconds must be"), (dict(seconds=4.5), "--seconds must be"),
             (dict(permission=""), "state the basis"), (dict(permission="  yes  "), "state the basis")]
    for kw, why in cases:
        with pytest.raises(fc.FeedCheckBlocked, match=why):
            start(w, **{"seconds": 60, **kw})
    asked = dict(state_dir=w.state_dir, artifacts_dir=w.art, seconds=60, permission=PERMISSION, stop_files=w.stops)
    for value, offline in (("1", True), ("yes", True), (" true", True), (" 0 ", False), ("", False)):      # read as every other place reads it
        monkeypatch.setenv("KT_OFFLINE", value)
        assert (fc.refusal(**asked) == "offline (KT_OFFLINE=1): every source would be refused; nothing was opened") is offline
        if offline:
            with pytest.raises(fc.FeedCheckBlocked, match="KT_OFFLINE=1"):
                start(w, seconds=60)
    monkeypatch.delenv("KT_OFFLINE")
    os.rename(os.path.join(w.art, "APPROVED_MODEL.json"), os.path.join(w.art, "moved"))
    with pytest.raises(fc.FeedCheckBlocked, match="model: Strategy A artifact not imported and approved"):
        start(w, seconds=60)
    os.rename(os.path.join(w.art, "moved"), os.path.join(w.art, "APPROVED_MODEL.json"))
    pin = os.path.join(w.art, "APPROVED_MODEL.json")
    with open(pin) as fh:
        approved = fh.read()
    with open(pin, "w") as fh:                                                    # an approval that does not cover observing
        json.dump({**json.loads(approved), "scope": ["paper-trading"]}, fh)
    with pytest.raises(fc.FeedCheckBlocked, match="does not cover infrastructure development"):
        start(w, seconds=60)
    with open(pin, "w") as fh:
        fh.write(approved)
    monkeypatch.setattr(shadow, "parity_blocker", lambda artifacts_dir, pin: "parity: replay equivalence with the reference is not verified")
    with pytest.raises(fc.FeedCheckBlocked, match="parity: replay equivalence"):
        start(w, seconds=60)
    monkeypatch.setattr(shadow, "parity_blocker", lambda artifacts_dir, pin: None)
    lock = open(os.path.join(w.state_dir, "shadow.lock"), "a+")                 # a shadow run holds the feeds
    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    with pytest.raises(fc.FeedCheckBlocked, match="a shadow run holds the feeds"):
        start(w, seconds=60)
    lock.close()
    assert w.calls == 0 and w.sockets == [] and w.gets == [] and w.listings == [] and w.headers == 0
    after = files(w.state_dir)
    assert {k: v for k, v in after.items() if k != "shadow.lock"} == before and after.get("shadow.lock", EMPTY) == EMPTY
    assert not [n for n in os.listdir(w.state_dir) if n.startswith("feed-check-")]


@pytest.mark.parametrize("sealed", ["no control ledger", "not acknowledged"])
def test_before_the_release_it_refuses_whatever_the_date(tmp_path, gates, sealed):
    """Early access: the date is past the read in this world (5 January 2027), and still nothing opens without the
    owner's acknowledgment on the control ledger."""
    w = World(tmp_path)
    os.remove(os.path.join(w.state_dir, "control.db"))
    if sealed == "not acknowledged":
        L.Ledger(os.path.join(w.state_dir, "control.db"), clock=lambda: guards.EARLIEST_ACK_MS + 1).close()
    with pytest.raises(fc.FeedCheckBlocked, match="release:"):
        start(w, seconds=60)
    assert w.calls == 0 and w.sockets == [] and w.gets == [] and w.listings == []


def test_the_command_refuses_with_production_reads_off_and_never_names_the_execution_key(tmp_path, capsys):
    cfg = {"production": {"read_enabled": False}, "state_dir": str(tmp_path), "artifacts_dir": str(tmp_path)}
    a = cli.parser().parse_args(["--config", "kt.toml", "feed-check", "--permission", PERMISSION])
    assert cli.needs_execution_settings(a) is False and a.seconds == 120
    assert cli.cmd_feed_check(a, cfg) == 2 and "production read access is disabled" in capsys.readouterr().out
    with pytest.raises(SystemExit):
        cli.parser().parse_args(["--config", "kt.toml", "feed-check"])            # the statement is required
    with open(fc.__file__) as fh:
        src = fh.read()
    assert "KALSHI_PROD_EXEC" not in src and "exec_key" not in src and 'role="execution"' not in src and "pilot_keys" not in src


def test_the_command_refuses_before_the_release_without_loading_a_key(tmp_path, monkeypatch, capsys):
    monkeypatch.delenv("KT_OFFLINE")
    monkeypatch.setattr(shadow, "parity_blocker", lambda artifacts_dir, pin: None)
    monkeypatch.setattr(cli, "_connect", lambda *a, **kw: pytest.fail("no key may be loaded before the gates pass"))
    w = World(tmp_path)
    os.remove(os.path.join(w.state_dir, "control.db"))
    cfg = {"production": {"read_enabled": True}, "state_dir": w.state_dir, "artifacts_dir": w.art, "pilot": {"sender_state_dir": os.path.dirname(w.stops[1])}}
    assert cli._stop_files(cfg) == w.stops                                        # the command names both switches, the feed owner's first
    a = cli.parser().parse_args(["--config", "kt.toml", "feed-check", "--seconds", "60", "--permission", PERMISSION])
    assert cli.cmd_feed_check(a, cfg) == 2
    assert capsys.readouterr().out.startswith("REFUSED: release: no control ledger")
    assert w.sockets == [] and not os.path.exists(os.path.join(w.state_dir, "control.db"))


def test_a_fault_of_the_run_is_shown_with_its_names_replaced(tmp_path, monkeypatch, capsys):
    def fails(**kw):
        raise RuntimeError("KXBTC15M-27JAN051515: the book of KXBTCD-27JAN0516-T97249.99 went wrong")
    monkeypatch.setattr(fc, "run", fails)
    cfg = {"production": {"read_enabled": True}, "state_dir": str(tmp_path), "artifacts_dir": str(tmp_path), "pilot": {}}
    a = cli.parser().parse_args(["--config", "kt.toml", "feed-check", "--permission", PERMISSION])
    assert cli.cmd_feed_check(a, cfg) == 2
    out = capsys.readouterr().out
    assert out == "ERROR: RuntimeError: <market>: the book of <market> went wrong\n"


# ------------------------------------------------------------------------------------------------ a run
def test_a_run_counts_every_source_and_leaves_nothing_a_gate_reads(tmp_path, gates, monkeypatch):
    monkeypatch.setattr(fc, "MIN_SECONDS", 3)
    monkeypatch.setattr(fc, "GRACE_S", 1)
    w = World(tmp_path)                                                           # both STOP switches set (it runs only so), and it changes neither
    exec_stop = tmp_path / "kt-exec" / "STOP"
    assert os.path.exists(w.stops[0]) and str(exec_stop) == w.stops[1] and exec_stop.exists()
    rec = store.MinuteStore(os.path.join(w.state_dir, "spot-minutes.db"))      # the real spot record: copied, never written
    rec.put([[t, 96990.0, 97010.0, 97000.0, 97005.0, 2.5] for t in range(jan(14, 0), jan(14, 30), 60)], "rest", jan(14, 31))
    rec.close()
    before = files(w.state_dir)
    rep = start(w, seconds=4)
    # what ran: the observe phase's sources, Deribit not among them, through fake transports only
    hosts = sorted({ws.host for ws in w.sockets})
    assert hosts == sorted({sources.KALSHI_WS_HOST, "ws-feed.exchange.coinbase.com", "ws.kraken.com", "ws.bitstamp.net"}) and w.calls == 1
    assert all(ws.closed for ws in w.sockets) and "www.deribit.com" not in hosts
    assert rep["can_send_orders"] is False and rep["qualifies_nothing"] is True and rep["what_this_is"] == fc.WHAT
    assert rep["seconds_asked"] == 4 and rep["seconds_run"] >= 4 and rep["ended"] == "its time was up"
    assert rep["data_permission_stated_by_the_owner"] == PERMISSION and rep["options_input"] == fc.OPTIONS_OFF
    assert rep["five_pm_policy"] and isinstance(rep["five_pm_exclusion"], dict)
    # what it counted
    s = rep["sources"]
    assert s["coinbase"]["messages"] >= 10 and s["kraken"]["messages"] >= 10 and s["bitstamp"]["messages"] >= 10 and s["kalshi"]["messages"] >= 5
    assert s["coinbase"]["missing_fields"] == {"match.size": 1} and s["kraken"]["missing_fields"] == {} and s["bitstamp"]["missing_fields"] == {}
    assert set(s["coinbase"]["taker_sides"]) == {"buy (side: sell)", "sell (side: buy)"} and set(s["kraken"]["taker_sides"]) == {"buy"}
    assert set(s["bitstamp"]["taker_sides"]) == {"buy (type: 0)"} and s["coinbase"]["size_types"]["str"] >= 9
    assert s["kraken"]["size_types"] == {"float": s["kraken"]["taker_sides"]["buy"]} and s["bitstamp"]["size_types"]["str"] >= 4
    assert s["kalshi"]["events"]["connected"] >= 1 and s["coinbase"]["reconnections"] == 0 and s["coinbase"]["ended"] is None
    lag = rep["receipt_lag_ms"]
    for key in ("kalshi", "kalshi_index", "coinbase", "kraken", "bitstamp"):    # Kraken's and Bitstamp's from their books, as the reference reads them
        assert lag[key]["values"] > 0 and 30 <= lag[key]["p50_ms"] <= 1000, (key, lag[key])
    assert s["kalshi_index"]["messages"] >= 5 and s["kalshi_index"]["first_message_after_ms"] is not None
    assert rep["subscriptions"]["kalshi"]["markets_with_a_book_snapshot"] == 1 and rep["hourly_ladder"]["strikes_listed"] == 9
    assert rep["spot_history"]["before"]["minutes"] == 30 and rep["spot_history"]["after"]["minutes"] >= 30
    # nothing qualifies: the gate of the paper phase still sees no shadow run, and names the options input
    assert any(b.startswith("input options:") for b in rep["paper_phase_blockers"]) and rep["first_blocking_reason"] is not None
    # nothing a gate reads was written, nothing is left, both STOPs stand, no identifier is shown
    after = files(w.state_dir)
    assert {k: v for k, v in after.items() if k != "shadow.lock"} == before
    assert not [n for n in os.listdir(w.state_dir) if n.startswith("feed-check-")] and not os.path.exists(os.path.join(w.state_dir, "shadow"))
    assert not os.path.exists(os.path.join(w.state_dir, "shadow.db")) and os.path.exists(os.path.join(w.state_dir, "STOP")) and exec_stop.exists()
    text = json.dumps(rep)
    for word in (BTC, "KXBTC15M-", "KXBTCD-", "key-id", "acct-1", "sig", "97000.5", "feed-check-"):
        assert word not in text, word
    lock = open(os.path.join(w.state_dir, "shadow.lock"), "a+")                 # the lock is free again: a shadow run may start
    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    lock.close()


def test_a_ledger_that_cannot_be_read_ends_the_check_and_what_it_measured_is_reported_all_the_same(tmp_path, gates, monkeypatch):
    """The control ledger is away from the third second on: nothing says whether the permission still stands, so the check is over.
    It says that much, and looks for no grant that was withdrawn."""
    monkeypatch.setattr(fc, "MIN_SECONDS", 3)
    w, seen = World(tmp_path), []
    control = os.path.join(w.state_dir, "control.db")

    def away(second):
        seen.append(second)
        if len(seen) == 3:
            os.rename(control, control + ".away")
    rep = start(w, seconds=8, on_ready_extra=lambda a: a.run.after.append(away))
    os.rename(control + ".away", control)
    assert rep["ended"].startswith("whether its permission still stands could not be read") and "withdrawn" not in rep["ended"] and len(seen) in (3, 4)
    assert rep["diagnostic_result"]["success"] is False and rep["sources"]
    assert fc.paper_phase_blockers(str(tmp_path / "none"), w.art, w.clock() // 1000) == [
        "the control ledger cannot be read at this moment (LedgerError): what blocks the paper phase is not known"]


def test_a_silent_venue_is_the_first_feed_fault_and_its_silence_is_counted(tmp_path, gates, monkeypatch):
    monkeypatch.setattr(fc, "MIN_SECONDS", 3)
    monkeypatch.setattr(fc, "GRACE_S", 1)
    w = World(tmp_path)

    class Quiet(ChattyWs):
        def recv(self, timeout):
            if "kraken" in self.host:
                time.sleep(min(timeout, 0.02))
                return None
            return super().recv(timeout)
    w.connect = lambda host, path, headers=None: w.sockets.append(Quiet(w, host, path, headers or {})) or w.sockets[-1]
    rep = fc.run(state_dir=w.state_dir, artifacts_dir=w.art, connect_api=w.connect_api, seconds=4, signals=False, permission=PERMISSION,
                 stop_files=w.stops, clock=w.clock, connect=w.connect, get=w.get, core=Approved())
    k = rep["sources"]["kraken"]
    assert k["messages"] == 0 and k["first_message_after_ms"] is None and k["events"]["connected"] >= 1 and k["ended"] is None
    assert k["longest_silence_ms"] >= 4000                                       # from the start to the end: nothing came
    assert rep["first_feed_fault"] == "kraken: nothing received in the whole run" == rep["first_blocking_reason"]
    assert rep["health"]["seconds_unhealthy"] >= 1 and any("kraken" in r for r in rep["health"]["reasons"])
    assert rep["sources"]["coinbase"]["messages"] >= 10 and rep["sources"]["bitstamp"]["messages"] >= 10


def test_a_dropped_connection_is_counted_with_its_reconnection_and_its_reason_is_not_shown(tmp_path, gates, monkeypatch):
    monkeypatch.setattr(fc, "MIN_SECONDS", 3)
    monkeypatch.setattr(fc, "GRACE_S", 1)
    w = World(tmp_path)
    opened = []

    class Drops(ChattyWs):
        def recv(self, timeout):
            if "coinbase" in self.host and opened.count("coinbase") == 1 and self.n >= 5:
                raise OSError("connection reset by 203.0.113.7")                  # made up: an address that must not reach the report
            return super().recv(timeout)

    def connect(host, path, headers=None):
        opened.append("coinbase" if "coinbase" in host else host)
        ws = Drops(w, host, path, headers or {})
        w.sockets.append(ws)
        return ws
    rep = fc.run(state_dir=w.state_dir, artifacts_dir=w.art, connect_api=w.connect_api, seconds=7, signals=False, permission=PERMISSION,
                 stop_files=w.stops, clock=w.clock, connect=connect, get=w.get, core=Approved())
    c = rep["sources"]["coinbase"]
    assert opened.count("coinbase") >= 2 and c["events"]["closed"] >= 1 and c["events"]["connected"] >= 2 and c["reconnections"] >= 1
    assert c["ended"] is None and c["messages"] >= 10                             # it came back, and went on
    assert "203.0.113.7" not in json.dumps(rep) and all(ws.closed for ws in w.sockets)


@pytest.mark.parametrize("sig", [signal.SIGHUP, signal.SIGINT, signal.SIGTERM], ids=lambda s: s.name)
def test_a_signal_waits_for_no_lock_that_the_thread_it_interrupts_may_hold(tmp_path, gates, monkeypatch, handlers, sig):
    """The owner runs this check on a terminal, and a page that goes away sends more than one signal: see the same test of the
    options check (test_options_diagnostic.py), where it was found. Its report is still given, and `kt` itself lets no later
    signal cost it (`last_words`)."""
    monkeypatch.setattr(fc, "MIN_SECONDS", 3)
    monkeypatch.setattr(fc, "GRACE_S", 1)
    w, seconds = World(tmp_path), []
    halt = Interrupted(sig, lambda: len(seconds) >= 2)
    was, last = signal.getsignal(signal.SIGALRM), stopping.LastWords(2)
    rep = start(w, seconds=60, signals=True, last_words=last, halt=halt, on_ready_extra=lambda a: a.run.after.append(seconds.append))
    assert halt.returned and rep["ended"] == "stopped by a signal" and rep["seconds_run"] <= 5 and all(ws.closed for ws in w.sockets)
    assert {signal.getsignal(s) for s in handlers} == {last.first} and last.seen == []
    for s, handler in (*handlers.items(), (signal.SIGALRM, was)):
        signal.signal(s, handler)
    start(w, seconds=3, signals=True)
    assert {s: signal.getsignal(s) for s in handlers} == handlers                 # for any other caller, as it was


def test_a_signal_whose_handler_can_start_no_thread_ends_it_all_the_same(tmp_path, gates, monkeypatch, handlers):
    monkeypatch.setattr(fc, "MIN_SECONDS", 3)
    monkeypatch.setattr(fc, "GRACE_S", 1)
    w, seconds = World(tmp_path), []

    def second(s):
        seconds.append(s)
        if len(seconds) == 2:
            signal_that_can_start_no_thread(signal.SIGTERM)
    rep = start(w, seconds=60, signals=True, on_ready_extra=lambda a: a.run.after.append(second))
    assert rep["ended"] == "stopped by a signal" and rep["seconds_run"] <= 5


def on_a_terminal(tmp_path, monkeypatch, *, reads_it: bool, answers_in_s: float, at: bytes, send):
    """`kt feed-check` itself, in a process with a terminal of its own, and `send(pid, terminal)` once it says `at`. It is over within ten
    seconds of that: (its exit code, or None for one that had to be killed; how long it took; what the terminal showed)."""
    said, tell = os.pipe()
    pid, tty = pty.fork()
    if pid == 0:
        code = 99
        try:
            os.write(tell, b"started ")
            monkeypatch.setattr(stopping, "LAST_WORDS_S", 1)
            monkeypatch.setattr(fc, "MIN_SECONDS", 3)
            monkeypatch.setattr(fc, "GRACE_S", 1)
            w, real, show = World(tmp_path), fc.run, cli._p

            def frozen(rows, markets):
                os.write(tell, b"reading ")
                time.sleep(answers_in_s)
                return {"book": {}, "tape": {}}

            def report(obj):                                       # three times, which is surely more than a terminal holds
                os.write(tell, b"report ")
                for _ in range(3):
                    show(obj)
            monkeypatch.setattr(cli, "_p", report)
            monkeypatch.setattr(cli, "_connect", lambda *a, **k: w.connect_api())
            monkeypatch.setattr(cli, "_stop_files", lambda cfg: w.stops)
            monkeypatch.setattr(fc, "run", lambda **kw: real(**dict(kw, artifacts_dir=w.art, clock=w.clock, connect=w.connect, get=w.get, core=Approved(), frozen=frozen)))
            settings = os.path.join(w.state_dir, "local.toml")
            with open(settings, "w") as f:
                f.write(f'state_dir = "{w.state_dir}"\n[production]\nread_enabled = true\n')
            sys.stdin, sys.stdout, sys.stderr = open(0, closefd=False), open(1, "w", closefd=False), open(2, "w", closefd=False)
            monkeypatch.setattr(sys, "argv", ["kt", "--config", settings, "feed-check", "--seconds", "3", "--permission", PERMISSION])
            code = cli.main()
        except BaseException as e:  # noqa: BLE001
            os.write(tell, repr(e).encode())
        finally:
            os._exit(code)
    os.close(tell)
    for fd in (said, tty):
        os.set_blocking(fd, False)
    heard, shown, sent, status, end = b"", b"", None, None, time.monotonic() + 60
    while time.monotonic() < end and (sent is None or time.monotonic() < sent + 10):
        try:
            heard += os.read(said, 4096)
        except BlockingIOError:
            pass
        if reads_it or b"report" not in heard:
            try:
                shown += os.read(tty, 65536)
            except (BlockingIOError, OSError):
                pass
        if sent is None and at in heard:
            time.sleep(0.5)
            send(pid, tty)
            sent = time.monotonic()
        done, st = os.waitpid(pid, os.WNOHANG)
        if done:
            status = st
            break
        time.sleep(0.005)
    took = time.monotonic() - (sent or end)
    if status is None:
        os.kill(pid, signal.SIGKILL)
        os.waitpid(pid, 0)
    elif reads_it:
        try:
            while more := os.read(tty, 65536):
                shown += more
        except (BlockingIOError, OSError):
            pass
    for fd in (said, tty):
        os.close(fd)
    assert sent is not None, heard
    return None if status is None else os.waitstatus_to_exitcode(status), took, shown.decode()


WAYS = {"Ctrl-C": lambda pid, tty: os.write(tty, b"\x03"), "SIGTERM": lambda pid, tty: os.kill(pid, signal.SIGTERM),
        "a lost page": lambda pid, tty: [os.kill(pid, signal.SIGHUP) for _ in range(3)]}


@pytest.mark.parametrize("how", WAYS)
def test_a_signal_ends_the_question_to_the_frozen_reader_and_the_report_is_given(tmp_path, gates, monkeypatch, handlers, how):
    """Its feeds are closed, and the strategy process may take five minutes to answer. The report says that this was not checked."""
    code, took, shown = on_a_terminal(tmp_path, monkeypatch, reads_it=True, answers_in_s=30, at=b"reading", send=WAYS[how])
    assert code == 3 and took < 2 and '"verdict": "not checked"' in shown and "a signal ended this before the frozen reader had answered" in shown


@pytest.mark.parametrize("how", ["Ctrl-C", "SIGTERM"])
def test_a_report_that_the_terminal_does_not_take_does_not_keep_it_for_ever(tmp_path, gates, monkeypatch, handlers, how):
    """Held by Ctrl-S, or a page that is open and not read. A report that was not given is a run that failed: exit 2."""
    code, took, _shown = on_a_terminal(tmp_path, monkeypatch, reads_it=False, answers_in_s=0, at=b"report", send=WAYS[how])
    assert code == 2 and 0.8 < took < 3


def test_a_signal_ends_a_strategy_process_that_is_busy_with_the_question(monkeypatch, handlers):
    """It is not asked to close: it would not answer that before the question, and the check would wait five seconds for it."""
    ours, theirs = socket.socketpair()
    worker = object.__new__(client.Worker)
    worker.proc, worker.sock, worker._buf, worker._rfd, worker._wfd = None, ours, b"", ours.fileno(), ours.fileno()
    monkeypatch.setattr(client, "start_verified", lambda *a, **kw: (worker, {}))
    was, last, t0 = signal.getsignal(signal.SIGALRM), stopping.LastWords(2), time.monotonic()
    try:
        last.take(signal.SIGTERM)
        threading.Timer(0.3, os.kill, (os.getpid(), signal.SIGTERM)).start()
        with pytest.raises(stopping.Enough), last:
            fc.frozen_reader("made-up", None)([["row"]], {BTC: (0, 900)})
        assert time.monotonic() - t0 < 2 and worker.sock is None
        assert [json.loads(line)["op"] for line in theirs.recv(65536).splitlines()] == ["simulate"]
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, was)
        theirs.close()


def test_every_refusal_of_this_engine_s_own_is_told_as_one_and_not_as_a_venue_that_gave_no_answer():
    """A source whose gate the engine itself kept shut was reported as "no answer (NotPermitted)", as if its venue had been asked.
    Every class of refusal in the package is known by its name, whichever is added next."""
    parents, package = {}, os.path.dirname(guards.__file__)
    for folder, _dirs, names in os.walk(package):
        for name in names:
            if name.endswith(".py"):
                with open(os.path.join(folder, name), encoding="utf-8") as fh:
                    for node in ast.walk(ast.parse(fh.read())):
                        if isinstance(node, ast.ClassDef):
                            parents[node.name] = {ast.unparse(b).split(".")[-1] for b in node.bases}
    kinds = {"IsolationError"}
    while more := {n for n, b in parents.items() if b & kinds} - kinds:
        kinds |= more
    assert {"NotReleased", "NotPermitted", "CannotTell", "DataNotGranted", "SourceBlocked", "Excluded", "CheckOver"} <= kinds and len(kinds) >= 12
    for kind in kinds | {"OfflineError", "PermitError"}:
        assert fc.why_kind(f"{kind}: made up, with a HTTP 403 in it") == f"refused by this engine ({kind})"
    assert fc.why_kind("SomethingElse: made up") == "no answer (SomethingElse)"


def test_redaction_replaces_every_market_and_strike_name():
    assert fc.redact("KXBTC15M-27JAN051515 book not known; KXBTCD-27JAN0516-T97249.99 unknown") == "<market> book not known; <market> unknown"
    assert fc._shape("kalshi: silent for 5123 ms") == "kalshi: silent for N ms"
