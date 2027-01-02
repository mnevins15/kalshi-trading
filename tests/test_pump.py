"""The connection runner (`strategy_a/pump.py`): on scripted connections, on socket pairs inside this process, and
against the rehearsal's own direct delivery. No test here opens a network connection (conftest forbids it), and every
message is made up.
"""
import base64
import glob
import hashlib
import http.client
import json
import os
import queue
import socket
import struct
import threading
import time
from datetime import datetime, timezone
from decimal import Decimal

import pytest
from conftest import grant_all

from kalshi_trading import guards, permissions
from kalshi_trading import ledger as L
from kalshi_trading.exchange import ExchangeError, OfflineError, RateLimited
from kalshi_trading.feeds import Backoff
from kalshi_trading.modes import pilot_run, standin
from kalshi_trading.modes.pilot_run import Rehearsal
from kalshi_trading.strategy_a import ladder, live, pump, roll, wsclient
from kalshi_trading.strategy_a.wsclient import GUID, WsClient, WsClosed, WsRefused

D = Decimal
NS, MS = pump.NS, pump.MS
T0 = standin.T0_S                                    # 18 November 2026: outside the protected window
BASE = T0 * NS
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
HAVE = (bool(glob.glob(os.path.join(ROOT, "artifacts", "IMPORT_RECORD-*.json")))
        and os.path.exists(os.path.join(ROOT, "artifacts", "PARITY_VERIFIED.json"))
        and os.path.exists(os.path.join(ROOT, ".venv-strategy", "bin", "python")))
private = pytest.mark.skipif(not HAVE, reason="the private handoff, its approval or the strategy environment is not present")


class Hand:
    """A timeline moved by hand. `step` moves the wall clock away from it."""

    def __init__(self, s: int = T0):
        self.t, self.step = s * NS, 0

    def at(self, s: int, ms: int = 0):
        self.t = s * NS + ms * MS
        return self

    def now_ns(self):
        return self.t

    def wall_ns(self):
        return self.t + self.step

    def __call__(self):
        return self.t // MS

    def stepped_ms(self):
        return self.step // MS


class Recorder:
    """Stands where a MarketRun stands: a real hub, and a list of everything the pump did to it."""

    def __init__(self):
        self.hub = live.RawHub()
        self.calls, self.health = [], None

    def on_raw(self, stream, raw, recv_ns, *, conn=None, wall_ns=None):
        self.hub.on_raw(stream, raw, recv_ns, wall_ns, conn)
        e = self.hub.queue[-1]
        self.calls.append(("raw", stream, e["recv_ns"], e["conn"], raw))

    def tick(self, now_ms):
        self.calls.append(("tick", now_ms))
        self.health = self.hub.status(now_ms)

    def raws(self):
        return [c[4] for c in self.calls if c[0] == "raw"]


def rig(*names):
    """A pump on a hand clock with unstarted sources; its first second to decide is T0 + 1."""
    clock, run = Hand(), Recorder()
    p = pump.Pump(run, clock)
    for name in names or ("kalshi",):
        p.add_reader(name, None, stream=name)
    assert p.round() == 0 and p.next_s == T0 + 1
    return p, run, clock


def put(p, name, stamp, kind="raw", payload=None, gen=1):
    """What a source's thread would put in the inbox, with a stamp of the test's choosing."""
    src = p.sources[name]
    src._count += 1
    p.inbox.put((stamp, src.index, src._count, kind, name, gen, payload, stamp))


def kmsg(seq, kind="orderbook_delta", sid=1, sent_ms=None, ticker="SYN-A", **msg):
    d = {"type": kind, "sid": sid, "seq": seq, "msg": {"market_ticker": ticker, **msg}}
    if sent_ms is not None:
        d["sending_ts_ms"] = sent_ms
    return json.dumps(d)


def released(tmp_path):
    control = L.Ledger(str(tmp_path / "control.db"), writer=True, clock=lambda: guards.EARLIEST_ACK_MS + 1)
    guards.ack_release(control, guards.RELEASE_STATEMENT, "owner", read_completed_ms=guards.READ_SCHEDULED_MS, evidence="made up, in a test")
    grant_all(control)
    return control


# ------------------------------------------------------------------------------------------ the timeline
def test_the_timeline_is_the_monotonic_clock_plus_one_offset_and_a_stepped_wall_clock_does_not_move_it():
    wall, mono = [1_000 * NS], [5 * NS]
    c = pump.SteadyClock(wall_ns=lambda: wall[0], mono_ns=lambda: mono[0])
    assert c.now_ns() == 1_000 * NS and c() == 1_000_000 and c.stepped_ms() == 0
    mono[0] += 2 * NS
    wall[0] += 2 * NS
    assert c.now_ns() == 1_002 * NS and c.stepped_ms() == 0
    wall[0] += 3 * NS                                            # the wall clock is set forward
    assert c.now_ns() == 1_002 * NS and c.wall_ns() == 1_005 * NS and c.stepped_ms() == 3000
    real = pump.SteadyClock()
    a = real.now_ns()
    assert real.now_ns() >= a and abs(real.stepped_ms()) <= 5


# ------------------------------------------------------------------------------------------ the hand-over
def test_messages_of_different_sources_reach_the_strategy_in_stamp_order_whatever_order_they_were_handed_over():
    p, run, clock = rig("kalshi", "coinbase", "kraken")
    for name, at in (("kraken", 30), ("kalshi", 10), ("coinbase", 20)):
        put(p, name, BASE + at, "connected")
    put(p, "kraken", BASE + 300, payload="k1")
    put(p, "coinbase", BASE + 200, payload="c1")
    put(p, "kalshi", BASE + 100, payload="a1")
    put(p, "kalshi", BASE + 250, payload="a2")
    clock.at(T0 + 1, 10)
    assert p.round() == 1
    assert run.raws() == ["a1", "c1", "a2", "k1"] and run.calls[-1] == ("tick", (T0 + 1) * 1000 + 10)
    stamps = [c[2] for c in run.calls if c[0] == "raw"]
    assert stamps == sorted(stamps) == [BASE + 100, BASE + 200, BASE + 250, BASE + 300]
    assert p.counts["messages"] == 4 and p.counts["seconds"] == 1 and p.counts["late_handoffs"] == 0


def test_a_second_is_decided_after_its_grace_and_after_exactly_the_messages_stamped_by_it():
    p, run, clock = rig()
    edge = (T0 + 1) * NS
    put(p, "kalshi", BASE + 1, "connected")
    for name, stamp in (("before", edge - 1), ("on", edge), ("after", edge + 1)):
        put(p, "kalshi", stamp, payload=name)
    clock.at(T0 + 1, 9)
    assert p.round() == 0 and run.calls == []                    # the grace has not passed: nothing decided, nothing handed over
    clock.at(T0 + 1, 10)
    assert p.round() == 1
    # the handoff's rule: "a message stamped exactly T is included; one stamped a nanosecond later is not"
    assert [c[:1] + c[4:] if c[0] == "raw" else c for c in run.calls] == [("raw", "before"), ("raw", "on"), ("tick", (T0 + 1) * 1000 + 10)]
    assert p.round() == 0                                        # the same second is never decided twice
    clock.at(T0 + 2, 10)
    assert p.round() == 1 and run.calls[-2][4] == "after" and run.calls[-1] == ("tick", (T0 + 2) * 1000 + 10)


def test_a_message_handed_over_after_its_second_was_decided_is_moved_past_it_and_counted():
    p, run, clock = rig()
    edge = (T0 + 1) * NS
    put(p, "kalshi", BASE + 1, "connected")
    put(p, "kalshi", BASE + 5, payload="in time")
    clock.at(T0 + 1, 10)
    assert p.round() == 1
    put(p, "kalshi", edge - 2 * MS, payload="late")              # read 2 ms before the second ended, handed over after its decision
    put(p, "kalshi", edge + 5 * MS, payload="fine")
    clock.at(T0 + 2, 10)
    assert p.round() == 1
    after = [c for c in run.calls[run.calls.index(("tick", (T0 + 1) * 1000 + 10)) + 1:] if c[0] == "raw"]
    assert [(c[4], c[2]) for c in after] == [("late", edge + 1), ("fine", edge + 5 * MS)]
    assert p.counts["late_handoffs"] == 1 and p.report()["worst_handoff_ms"] == 2.0
    # nothing the strategy is given after a decision carries a stamp inside a decided second
    decided = 0
    for c in run.calls:
        if c[0] == "tick":
            decided = c[1] // 1000 * NS
        else:
            assert c[2] > decided


def test_a_held_up_process_decides_every_missed_second_in_order_and_counts_them_late():
    p, run, clock = rig()
    put(p, "kalshi", BASE + 1, "connected")
    for i in (0, 1, 2):
        put(p, "kalshi", (T0 + i) * NS + 500 * MS, payload=f"m{i}")
    clock.at(T0 + 3, 400)                                        # nothing ran for more than three seconds
    assert p.round() == 3
    shape = [c[4] if c[0] == "raw" else c[1] for c in run.calls]
    assert shape == ["m0", (T0 + 1) * 1000 + 999, "m1", (T0 + 2) * 1000 + 999, "m2", (T0 + 3) * 1000 + 400]
    assert p.counts["seconds"] == 3 and p.counts["late_seconds"] == 3


def test_connections_are_numbered_by_the_hub_and_a_reconnection_is_seen():
    p, run, clock = rig()
    put(p, "kalshi", BASE + 1, "connected", gen=1)
    put(p, "kalshi", BASE + 2, payload="x", gen=1)
    put(p, "kalshi", BASE + 3, "closed", "closed by the server", gen=1)
    put(p, "kalshi", BASE + 4, "failed", "TimeoutError", gen=1)
    put(p, "kalshi", BASE + 5, "connected", gen=2)
    put(p, "kalshi", BASE + 6, payload="y", gen=2)
    clock.at(T0 + 1, 10)
    p.round()
    assert [(c[4], c[3]) for c in run.calls if c[0] == "raw"] == [("x", 1), ("y", 2)]
    assert run.hub.reconnects == {"kalshi": 1} and p.report()["connections"] == {"kalshi": 2}
    assert [(e["what"], e["connection"]) for e in p.log] == [("connected", 1), ("closed", 1), ("failed", 1), ("connected", 2)]
    with pytest.raises(ValueError, match="already attached"):
        p.add_reader("kalshi", None, stream="kalshi")


def test_a_break_in_kalshi_numbering_ends_that_connection_and_health_returns_with_a_snapshot_on_the_next():
    p, run, clock = rig()
    p.before_tick.append(lambda s: run.hub.options_polled(s * 1000))
    dropped = []
    p.sources["kalshi"].drop = lambda gen, why: dropped.append((gen, why)) or True
    put(p, "kalshi", BASE + 1 * MS, "connected")
    put(p, "kalshi", BASE + 2 * MS, payload=kmsg(1, "orderbook_snapshot", sent_ms=T0 * 1000 + 2))
    put(p, "kalshi", BASE + 3 * MS, payload=kmsg(2))
    clock.at(T0 + 1, 10)
    p.round()
    assert run.health.ok and dropped == []
    put(p, "kalshi", (T0 + 1) * NS + 100 * MS, payload=kmsg(4))  # number 3 never arrived
    clock.at(T0 + 2, 10)
    p.round()
    assert not run.health.ok and "numbering broke on subscription 1 (expected 3, got 4)" in run.health.reason
    assert dropped == [(1, "numbering broke: reconnecting for a fresh snapshot")] and p.counts["reconnections_asked"] == 1
    put(p, "kalshi", (T0 + 2) * NS + 100 * MS, payload=kmsg(5))  # the old connection is still talking
    clock.at(T0 + 3, 10)
    p.round()
    assert not run.health.ok and len(dropped) == 1               # asked once, not once a second
    put(p, "kalshi", (T0 + 3) * NS + 100 * MS, "closed", "numbering broke: reconnecting for a fresh snapshot")
    put(p, "kalshi", (T0 + 3) * NS + 200 * MS, "connected", gen=2)
    put(p, "kalshi", (T0 + 3) * NS + 300 * MS, payload=kmsg(1), gen=2)
    clock.at(T0 + 4, 10)
    p.round()
    assert not run.health.ok and "waiting for fresh snapshots" in run.health.reason      # a new connection alone proves nothing about the book
    put(p, "kalshi", (T0 + 4) * NS + 100 * MS, payload=kmsg(2, "orderbook_snapshot", sent_ms=(T0 + 4) * 1000 + 100), gen=2)
    clock.at(T0 + 5, 10)
    p.round()
    assert run.health.ok and len(run.hub.gaps) == 1 and p.report()["numbering_breaks"] == 1


def test_a_source_that_ended_or_a_stepped_clock_makes_the_feed_unhealthy():
    p, run, clock = rig("kalshi", "coinbase")
    p.before_tick.append(lambda s: run.hub.options_polled(s * 1000))
    put(p, "kalshi", BASE + 1 * MS, "connected")
    put(p, "kalshi", BASE + 2 * MS, payload=kmsg(1, "orderbook_snapshot", sent_ms=T0 * 1000 + 2))
    clock.at(T0 + 1, 10)
    p.round()
    assert run.health.ok
    clock.step = 300 * MS                                        # the machine's clock was set 0.3 s forward
    put(p, "kalshi", (T0 + 1) * NS + MS, payload=kmsg(2))
    clock.at(T0 + 2, 10)
    p.round()
    assert not run.health.ok and "moved 300 ms away from this run's timeline" in run.health.reason
    clock.step = 0
    put(p, "kalshi", (T0 + 2) * NS + MS, payload=kmsg(3))
    put(p, "coinbase", (T0 + 2) * NS + 2 * MS, "gave_up", "30 attempts in a row without a lasting connection")
    clock.at(T0 + 3, 10)
    p.round()
    assert not run.health.ok and run.health.reason == "coinbase: gave up: 30 attempts in a row without a lasting connection"
    assert p.report()["ended"] == {"coinbase": "gave up: 30 attempts in a row without a lasting connection"}


# ------------------------------------------------------------------------------------------ a reader, step by step
class FakeWs:
    """A scripted connection: strings are messages, a callable is a quiet moment in which it runs (the read then comes
    back empty, as a read with a timeout does), an exception is raised. When the script is used up the connection ends."""

    def __init__(self, *script, answers=True):
        self.script, self.closed, self.sent = list(script), False, []
        self.pings, self.pongs, self.answers = 0, 0, answers           # a ping is answered at once unless told otherwise

    def send_text(self, text):
        self.sent.append(text)

    def ping(self):
        self.pings += 1
        self.pongs += self.answers

    def recv(self, timeout=None):
        if not self.script:
            raise WsClosed("the connection ended")
        x = self.script.pop(0)
        if isinstance(x, BaseException):
            raise x
        if callable(x):
            x()
            return None
        return x

    def close(self):
        self.closed = True


def reader(outcomes, clock=None, name="kalshi", **kw):
    """A Reader whose opener plays `outcomes` and whose waits are recorded; it stops when the script is used up. The
    jitter's random number is fixed at 0.5 (a factor of exactly 1) unless `rand` is given, and the keep-alive is off
    unless asked for (the tests of the keep-alive below turn it on)."""
    inbox, waits, opened = queue.Queue(), [], []

    def opener():
        opened.append(1)
        x = outcomes.pop(0)
        if isinstance(x, BaseException):
            raise x
        return x
    kw.setdefault("rand", lambda: 0.5)
    for k in ("stale_after_ms", "app_ping", "reconnect_marker", "ping_every_ms"):
        kw.setdefault(k, None)
    r = pump.Reader(name, 0, inbox, clock or Hand(), opener, wait=lambda s: waits.append(s) or not outcomes, **kw)
    return r, inbox, waits, opened


def said(inbox):
    out = []
    while not inbox.empty():
        i = inbox.get_nowait()
        out.append((i[3], i[5], i[6]))
    return out


def test_a_reader_waits_longer_after_each_failure_up_to_a_cap_and_gives_up_after_its_bound():
    """D8: the research collector's doubling wait, 2 to 30 s, jittered by 0.7 to 1.3; and this engine's own bound."""
    r, inbox, waits, opened = reader([OSError("down")] * 40, max_failures=12)
    r._loop()
    assert len(opened) == 12 and waits == [2.0, 4.0, 8.0, 16.0, 30.0, 30.0, 30.0, 30.0, 30.0, 30.0, 30.0]
    events = said(inbox)
    assert events[:-1] == [("failed", 0, "OSError")] * 12
    assert events[-1] == ("gave_up", 0, "12 attempts in a row without a lasting connection")
    minutes = sum(pump.RECONNECT.delay(n) for n in range(1, pump.MAX_FAILURES)) / 60_000
    assert 12 < minutes < 14                                     # the default bound: about 13 minutes of trying, then it stops
    for rand, factor in ((0.0, 0.7), (0.999999, 1.3)):           # the jitter's ends: 1.4 s to 39 s, as the handoff gives them
        r, _, waits, _ = reader([OSError()] * 6, max_failures=6, rand=lambda rand=rand: rand)
        r._loop()
        assert waits == pytest.approx([2.0 * factor, 4.0 * factor, 8.0 * factor, 16.0 * factor, 30.0 * factor], rel=1e-5)
    jittered = [reader([OSError()] * 3, max_failures=3, rand=__import__("random").Random(seed).random) for seed in (1, 2)]
    for r, *_ in jittered:
        r._loop()
    assert jittered[0][2] != jittered[1][2]                      # two readers do not wait in step


def test_a_lasting_connection_clears_the_count_and_one_that_drops_at_once_does_not():
    """D8: a connection that lived longer than 60 s is replaced at once (no wait at all); one that did not is not."""
    clock = Hand()
    long = FakeWs("a", lambda: clock.at(T0 + 61), "b")           # up for 61 s
    short1 = FakeWs(lambda: clock.at(T0 + 120), "c")             # up for 59 s: not settled
    short2 = FakeWs("d")
    r, inbox, waits, opened = reader([OSError(), OSError(), long, short1, short2], clock=clock)
    r._loop()
    assert waits == [2.0, 4.0, 2.0, 4.0]                         # two failures; a lasting connection, replaced at once; then two short ones
    assert r.kept["replaced_at_once"] == 1
    assert said(inbox) == [("failed", 0, "OSError"), ("failed", 0, "OSError"), ("connected", 1, None), ("raw", 1, "a"), ("raw", 1, "b"),
                           ("closed", 1, "WsClosed: the connection ended"), ("connected", 2, None), ("raw", 2, "c"),
                           ("closed", 2, "WsClosed: the connection ended"), ("connected", 3, None), ("raw", 3, "d"),
                           ("closed", 3, "WsClosed: the connection ended")]
    assert long.closed and short1.closed and short2.closed


def test_a_refusal_is_never_asked_again(tmp_path, monkeypatch):
    never = lambda *a, **k: pytest.fail("a connection was opened")       # noqa: E731
    sealed = L.Ledger(str(tmp_path / "sealed.db"), writer=True)
    open_ = lambda name, control: (lambda: live.open_source(name, control, tickers=["KXBTC15M-X"], connect=never))   # noqa: E731
    cases = [("offline", open_("kalshi", sealed), "SourceBlocked: KT_OFFLINE=1")]
    for label, opener, expect in cases:
        r = pump.Reader("kalshi", 0, queue.Queue(), Hand(), opener, wait=lambda s: pytest.fail("it waited to try again"))
        r._loop()
        assert [(k, p[:len(expect)]) for k, _, p in said(r.inbox)] == [("refused", expect)], label
    monkeypatch.delenv("KT_OFFLINE")
    ok = released(tmp_path)
    cases = [("the window is sealed", open_("kalshi", sealed), "NotReleased: BTC modes are sealed"),
             ("Deribit, even after a release", open_("deribit", ok), "SourceBlocked: deribit: BLOCKED"),
             ("bad credentials", lambda: (_ for _ in ()).throw(WsRefused("HTTP/1.1 401 Unauthorized")), "handshake refused: HTTP/1.1 401"),
             ("forbidden", lambda: (_ for _ in ()).throw(WsRefused("HTTP/1.1 403 Forbidden")), "handshake refused: HTTP/1.1 403"),
             ("rate limited", lambda: (_ for _ in ()).throw(WsRefused("HTTP/1.1 429 Too Many Requests")), "handshake refused: HTTP/1.1 429")]
    for label, opener, expect in cases:
        r = pump.Reader("kalshi", 0, queue.Queue(), Hand(), opener, wait=lambda s: pytest.fail("it waited to try again"))
        r._loop()
        assert [(k, p[:len(expect)]) for k, _, p in said(r.inbox)] == [("refused", expect)], label
    # a server-side error is not a refusal: it is tried again, after a wait
    r, inbox, waits, opened = reader([WsRefused("HTTP/1.1 503 Service Unavailable"), FakeWs("x")])
    r._loop()
    assert waits == [2.0, 4.0] and [e[0] for e in said(inbox)] == ["failed", "connected", "raw", "closed"]
    sealed.close()
    ok.close()


def test_a_gate_that_could_not_be_read_is_an_attempt_that_failed_and_no_refusal():
    """Nobody closed it: the source asks again after its usual wait, as after any failure, and gives up after as many."""
    unread = lambda: permissions.CannotTell("made up: the folder could not be listed")     # noqa: E731
    r, inbox, waits, _ = reader([unread(), unread(), FakeWs("x")])
    r._loop()
    assert said(inbox) == [("failed", 0, "CannotTell"), ("failed", 0, "CannotTell"), ("connected", 1, None), ("raw", 1, "x"), ("closed", 1, "WsClosed: the connection ended")]
    assert waits == [2.0, 4.0, 8.0]
    r, inbox, _, _ = reader([unread()] * 9, max_failures=3)
    r._loop()
    assert said(inbox) == [*[("failed", 0, "CannotTell")] * 3, ("gave_up", 0, "3 attempts in a row without a lasting connection")]
    for final in (permissions.NotPermitted("revoked"), guards.NotReleased("sealed"), guards.DataNotGranted("withdrawn")):       # what somebody decided stays one
        r, inbox, waits, _ = reader([final, FakeWs("never opened")])
        r._loop()
        assert said(inbox) == [("refused", 0, f"{type(final).__name__}: {final}")] and waits == []


def test_a_source_never_ends_in_silence():
    r, inbox, _, _ = reader([RuntimeError("something nobody expected")])
    r.run()                                                      # the thread's own entry point, called here directly
    assert said(inbox) == [("gave_up", 0, "the source's thread failed (RuntimeError)")]
    bad = FakeWs("ok", UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid start byte"))
    r, inbox, waits, _ = reader([bad, FakeWs("again")])
    r._loop()
    assert said(inbox) == [("connected", 1, None), ("raw", 1, "ok"), ("closed", 1, "unreadable message (UnicodeDecodeError)"),
                           ("connected", 2, None), ("raw", 2, "again"), ("closed", 2, "WsClosed: the connection ended")]
    assert waits == [2.0, 4.0]


def test_drop_ends_only_the_connection_it_names():
    box = {}
    ws = FakeWs("a", lambda: box.update(wrong=box["r"].drop(7, "not this one"), right=box["r"].drop(1, "numbering broke")), "never read")
    r, inbox, _, _ = reader([ws])
    box["r"] = r
    r._loop()
    assert box == {"r": r, "wrong": False, "right": True} and ws.closed and ws.script == ["never read"]
    assert said(inbox) == [("connected", 1, None), ("raw", 1, "a"), ("closed", 1, "numbering broke")]
    assert r.drop(1, "again") is False                           # nothing is connected any more


def test_a_reader_sends_what_it_is_asked_to_on_the_connection_named_and_nothing_on_another():
    """Only the reader's own thread touches its connection: a command is queued and sent between two reads."""
    box = {}
    first = FakeWs("a", lambda: box.update(now=box["r"].send(1, "to the first"), wrong=box["r"].send(2, "to no connection yet")), "b",
                   lambda: box.update(late=box["r"].send(1, "queued, then the connection ends"), drop=box["r"].drop(1, "ended by the pump")))
    second = FakeWs("c")
    r, inbox, _, _ = reader([first, second])
    box["r"] = r
    assert r.send(1, "before any connection") is False
    r._loop()
    assert box["now"] is True and box["wrong"] is False and box["late"] is True
    assert first.sent == ["to the first"] and second.sent == []                  # the late one died with its connection
    assert said(inbox) == [("connected", 1, None), ("raw", 1, "a"), ("sent", 1, "to the first"), ("raw", 1, "b"), ("closed", 1, "ended by the pump"),
                           ("connected", 2, None), ("raw", 2, "c"), ("closed", 2, "WsClosed: the connection ended")]
    assert r.send(2, "after the end") is False


def test_a_connection_says_what_its_opening_subscription_named():
    ws = FakeWs("a")
    ws.subscribed = ("T-1", "T-2")
    r, inbox, _, _ = reader([ws])
    r._loop()
    assert said(inbox)[0] == ("connected", 1, ("T-1", "T-2"))


def test_a_poller_keeps_its_interval_backs_off_on_failures_and_stops_on_a_rate_limit_or_a_refusal():
    def poller(outcomes, **kw):
        inbox, waits = queue.Queue(), []

        def fetch():
            x = outcomes.pop(0)
            if isinstance(x, BaseException):
                raise x
            return x
        return pump.Poller("kalshi_rest", 0, inbox, Hand(), fetch, 200, wait=lambda s: waits.append(s) or not outcomes, **kw), inbox, waits
    p, inbox, waits = poller(["a", ExchangeError("read failed"), OSError(), "b", RateLimited("rate limited on read"), "never asked"])
    p._loop()
    assert said(inbox) == [("connected", 1, None), ("raw", 1, "a"), ("failed", 1, "ExchangeError"), ("failed", 1, "OSError"), ("raw", 1, "b"),
                           ("refused", 1, "rate limited: rate limited on read")]
    assert waits == [0.2, 0.5, 1.0, 0.2]
    for refusal, text in ((OfflineError("network disabled (KT_OFFLINE=1)"), "OfflineError: network disabled (KT_OFFLINE=1)"),
                          (guards.NotReleased("sealed"), "NotReleased: sealed")):
        p, inbox, waits = poller([refusal, "never asked"])
        p._loop()
        assert said(inbox) == [("connected", 1, None), ("refused", 1, text)] and waits == []
    for failure in (ExchangeError("x"), permissions.CannotTell("made up: a gate that could not be read at that moment")):
        p, inbox, waits = poller([failure] * 9, max_failures=3)
        p._loop()
        assert said(inbox) == [("connected", 1, None), *[("failed", 1, type(failure).__name__)] * 3, ("gave_up", 1, "3 failed requests in a row")] and waits == [0.5, 1.0]


# ------------------------------------------------------------------------------------------ real sockets, real threads
def _serve(sock, steps, status="101 Switching Protocols"):
    """A scripted WebSocket server on one end of a socket pair."""
    buf = b""
    while b"\r\n\r\n" not in buf:
        buf += sock.recv(4096)
    if not status.startswith("101"):
        sock.sendall(f"HTTP/1.1 {status}\r\nContent-Length: 0\r\n\r\n".encode())
        return
    key = [ln.split(": ", 1)[1] for ln in buf.decode().split("\r\n") if ln.lower().startswith("sec-websocket-key")][0]
    accept = base64.b64encode(hashlib.sha1((key + GUID).encode()).digest()).decode()
    sock.sendall(f"HTTP/1.1 {status}\r\nUpgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Accept: {accept}\r\n\r\n".encode())

    def frame(op, data):
        n = len(data)
        sock.sendall(bytes([0x80 | op]) + (bytes([n]) if n < 126 else bytes([126]) + struct.pack(">H", n)) + data)
    for step in steps:
        step(frame, sock)


def _client_frame(sock):
    b0, b1 = sock.recv(2)
    n = b1 & 0x7F
    mask = sock.recv(4)
    data = b""
    while len(data) < n:
        data += sock.recv(n - len(data))
    return bytes(b ^ mask[i % 4] for i, b in enumerate(data))


def serving(scripts, **kw):
    """A `connect` for `live.open_source`: each call makes a socket pair and serves the next script on its far end."""
    def connect(host, path, headers=None):
        a, b = socket.socketpair()
        a.settimeout(5)
        b.settimeout(5)
        threading.Thread(target=_serve, args=(b, scripts.pop(0)), kwargs=kw, daemon=True).start()
        return WsClient(host, path, headers=headers, sock=a)
    return connect


def test_real_sockets_and_threads_a_dropped_connection_is_replaced_and_every_message_arrives_in_order(tmp_path, monkeypatch):
    monkeypatch.delenv("KT_OFFLINE")
    control = released(tmp_path)
    subs, hold = [], threading.Event()

    def first(frame, sock):
        subs.append(_client_frame(sock))
        for i in (1, 2, 3):
            frame(0x1, b'{"n":%d}' % i)
        frame(0x8, b"")                                          # the server closes

    def second(frame, sock):
        subs.append(_client_frame(sock))
        for i in (4, 5, 6):
            frame(0x1, b'{"n":%d}' % i)
        hold.wait(10)                                            # and this one stays up
    mono0 = time.monotonic_ns()
    clock = pump.SteadyClock(wall_ns=lambda: BASE + time.monotonic_ns() - mono0)       # real speed, begun on a date outside the window
    run = Recorder()
    p = pump.Pump(run, clock)
    connect = serving([[first], [second]])
    # `control` stays open in this thread: the reader's thread reads the acknowledgment from the file itself
    src = p.add_reader("coinbase", live.opener("coinbase", control.path, connect=connect), stream="coinbase", backoff=Backoff(base_ms=50, cap_ms=50))
    halt = threading.Event()
    loop = threading.Thread(target=p.run_forever, args=(halt,), daemon=True)
    loop.start()
    deadline = time.monotonic() + 10
    while len(run.raws()) < 6 and time.monotonic() < deadline:
        time.sleep(0.01)
    halt.set()
    hold.set()
    loop.join(5)
    assert not loop.is_alive() and not src.is_alive()            # stopping the pump stops its sources
    assert [json.loads(x)["n"] for x in run.raws()] == [1, 2, 3, 4, 5, 6]
    assert [c[3] for c in run.calls if c[0] == "raw"] == [1, 1, 1, 2, 2, 2] and run.hub.reconnects == {"coinbase": 1}
    stamps = [c[2] for c in run.calls if c[0] == "raw"]
    assert stamps == sorted(stamps) and all(BASE <= s < BASE + 200 * NS for s in stamps)
    assert [e["what"] for e in p.log][:3] == ["connected", "closed", "connected"] and "closed by the server" in p.log[1]["detail"]
    assert [json.loads(s)["type"] for s in subs] == ["subscribe", "subscribe"]          # each connection subscribed for itself
    ticks = [c[1] // 1000 for c in run.calls if c[0] == "tick"]
    assert ticks == list(range(ticks[0], ticks[0] + len(ticks))) and len(ticks) >= 1     # every second, in order
    control.close()


def test_a_refused_opening_request_carries_its_status_and_ends_the_reader(tmp_path, monkeypatch):
    monkeypatch.delenv("KT_OFFLINE")
    control = released(tmp_path)
    a, b = socket.socketpair()
    threading.Thread(target=_serve, args=(b, []), kwargs={"status": "401 Unauthorized"}, daemon=True).start()
    with pytest.raises(WsRefused) as e:
        WsClient("example.invalid", "/x", sock=a)
    assert e.value.status == 401 and "401" in str(e.value)
    connect = serving([[]], status="429 Too Many Requests")
    signed = []
    r = pump.Reader("kalshi", 0, queue.Queue(), Hand(),
                    live.opener("kalshi", control.path, tickers=lambda: ["KXBTC15M-X"], headers=lambda: signed.append(1) or {"X-Test": "1"}, connect=connect),
                    wait=lambda s: pytest.fail("it waited to try again"))
    r._loop()
    assert said(r.inbox) == [("refused", 0, "handshake refused: HTTP/1.1 429 Too Many Requests")] and signed == [1]
    control.close()


@pytest.mark.parametrize("headers, sent, kept", [
    ("Content-Length: 33\r\n", b"not available from your country.\n" + b"and more", b"not available from your country.\n"),
    ("", b"no length given, then the end", b"no length given, then the end"),
    ("Content-Length: 0\r\n", b"", b""),
    ("Content-Length: 99999\r\n", b"x" * 40_000, b"x" * wsclient.REFUSED_BODY),
])
def test_a_refused_opening_keeps_the_start_of_what_the_server_said_on_the_exception_alone(headers, sent, kept):
    a, b = socket.socketpair()

    def serve():
        b.recv(65536)
        b.sendall(f"HTTP/1.1 403 Forbidden\r\n{headers}\r\n".encode() + sent)
        b.close()
    threading.Thread(target=serve, daemon=True).start()
    with pytest.raises(WsRefused) as e:
        WsClient("example.invalid", "/x", sock=a, refusal_wait_s=wsclient.REFUSED_WAIT_S)
    assert (e.value.status, e.value.body) == (403, kept) and str(e.value) == "handshake refused: HTTP/1.1 403 Forbidden"


def refusing(answer: bytes, *then: bytes):
    """A connection whose server refuses with `answer`, sends each of `then` 0.1 s after what came before, and then stays open."""
    a, b = socket.socketpair()

    def serve():
        b.recv(65536)
        b.sendall(answer)
        for more in then:
            time.sleep(0.1)
            b.sendall(more)
        b.recv(1)                                                                    # until the client closes
        b.close()
    threading.Thread(target=serve, daemon=True).start()
    return a


def refused(sock, **kw):
    began = time.monotonic()
    with pytest.raises(WsRefused) as e:
        WsClient("example.invalid", "/x", sock=sock, timeout=30.0, **kw)
    return e.value, time.monotonic() - began


def test_a_server_that_refuses_and_then_says_nothing_is_waited_for_no_longer_than_the_bound():
    e, took = refused(refusing(b"HTTP/1.1 503 Service Unavailable\r\n\r\nhalf"), refusal_wait_s=0.05)
    assert (e.status, e.body) == (503, b"half") and took < 5


@pytest.mark.parametrize("headers", [b"", b"Transfer-Encoding: chunked\r\n", b"Content-Length: 500\r\n"])
def test_a_refusal_ends_a_feed_s_opening_at_once_whatever_the_server_leaves_open(headers):
    """Reading the text of a refusal is for the one caller that asks for it. Every feed waited a second longer for each."""
    e, took = refused(refusing(b"HTTP/1.1 503 Service Unavailable\r\n" + headers + b"\r\n"))
    assert e.status == 503 and took < 0.5


@pytest.mark.parametrize("answer, status", [(b"HTTP/1.1 503 Service Unavailable\r\nContent-Length: " + b"9" * 5_000 + b"\r\n\r\n", 503),
                                            (b"HTTP/1.1 503 Service Unavailable\r\nContent-Length: 1\xb2\r\n\r\n", 503),
                                            (b"HTTP/1.1 " + b"5" * 5_000 + b" x\r\n\r\n", None), (b"HTTP/1.1 \xb2\xb2\xb2 x\r\n\r\n", None)],
                         ids=["a length of 5000 digits", "a length with a superscript", "a status of 5000 digits", "a status in superscripts"])
def test_a_number_that_python_will_not_read_is_still_a_refusal_and_the_reader_asks_again(answer, status):
    """It was a ValueError, which no caller expects: the reader's thread of any feed ended for good after one attempt."""
    e, _took = refused(refusing(answer))
    assert e.status == status
    waits = []
    r = pump.Reader("kraken", 0, queue.Queue(), Hand(), lambda: WsClient("example.invalid", "/x", sock=refusing(answer)),
                    wait=lambda s: waits.append(s) or len(waits) == 3)
    r._loop()
    assert len(waits) == 3 and [k for k, _g, _p in said(r.inbox)] == ["failed"] * 3


def test_a_refusal_sent_in_chunks_is_read_without_the_chunk_lines_and_no_longer_than_to_its_end():
    """The line between two chunks stood in the middle of a sentence, and could split the words that say why."""
    parts = b"<p>This service is not available in y", b"our country.</p>"
    sent = [b"%x\r\n%s\r\n" % (len(p), p) for p in parts]
    head = b"HTTP/1.1 403 Forbidden\r\nTransfer-Encoding: gzip, chunked\r\n\r\n"
    e, took = refused(refusing(head + sent[0], sent[1] + b"0\r\n\r\n"), refusal_wait_s=20.0)
    assert (e.status, e.body) == (403, b"".join(parts)) and took < 10                                 # its last chunk is the end of it
    e, _ = refused(refusing(head + sent[0] + b"40;name=x\r\nnot the whole chu"), refusal_wait_s=0.05)
    assert e.body == parts[0] + b"not the whole chu"
    e, _ = refused(refusing(head + b"said without chunks"), refusal_wait_s=0.05)                   # left as it came
    assert e.body == b"said without chunks"


# ---- the one HTTP transport of the candle history and the options history (`live.https_get`)
def answered(monkeypatch, raw: bytes):
    """What the transport returns when the server sends `raw` and then ends the connection. No network: a socket pair."""
    a, b = socket.socketpair()
    threading.Thread(target=lambda: (b.recv(65536), b.sendall(raw), b.shutdown(socket.SHUT_WR)), daemon=True).start()
    monkeypatch.setattr(http.client.HTTPSConnection, "connect", lambda self: setattr(self, "sock", a))
    return live.https_get("made.up", "/", 5)


WHOLE = b'{"result": {"trades": [], "has_more": false}}'


@pytest.mark.parametrize("head, body, kept", [
    (b"Content-Length: %d\r\n" % len(WHOLE), WHOLE[:30], WHOLE[:30]), (b"Content-Length: %d\r\n" % len(WHOLE), b"", b""),
    (b"Transfer-Encoding: chunked\r\n", b"1e\r\n" + WHOLE[:30] + b"\r\n", WHOLE[:30]),
    (b"Transfer-Encoding: chunked\r\n", b"40\r\n" + WHOLE[:30], b"")],                  # Python drops the part of a chunk
    ids=["short of its length", "nothing of it", "between two chunks", "within a chunk"])
def test_an_answer_that_ends_before_its_own_length_is_a_failed_request_never_a_short_answer(monkeypatch, head, body, kept):
    """Python returns what came, without an error, when a body that is read with a limit ends before its length: half an answer was
    handed on as a whole one. A refusal or a rate limit stays what it is, however little of its text came."""
    with pytest.raises(http.client.IncompleteRead):
        answered(monkeypatch, b"HTTP/1.1 200 OK\r\n" + head + b"\r\n" + body)
    for status in (429, 403, 503):
        assert answered(monkeypatch, b"HTTP/1.1 %d x\r\n" % status + head + b"\r\n" + body) == (status, kept)


def test_an_answer_that_came_whole_or_gave_no_length_or_is_over_the_limit_is_returned_as_before(monkeypatch):
    assert answered(monkeypatch, b"HTTP/1.1 200 OK\r\nContent-Length: %d\r\n\r\n" % len(WHOLE) + WHOLE) == (200, WHOLE)
    assert answered(monkeypatch, b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n%x\r\n" % len(WHOLE) + WHOLE + b"\r\n0\r\n\r\n") == (200, WHOLE)
    assert answered(monkeypatch, b"HTTP/1.1 200 OK\r\n\r\n" + WHOLE[:30]) == (200, WHOLE[:30])          # nothing says how long it should be
    assert answered(monkeypatch, b"HTTP/1.1 200 OK\r\nContent-Length: 4000001\r\n\r\n" + b"x" * 4_000_001) == (200, b"x" * 4_000_000)


def test_the_opener_reads_the_acknowledgment_from_the_file_at_every_attempt_and_in_any_thread(tmp_path, monkeypatch):
    monkeypatch.delenv("KT_OFFLINE")
    never = lambda *a, **k: pytest.fail("a connection was opened")       # noqa: E731
    path = str(tmp_path / "control.db")
    with pytest.raises(guards.NotReleased, match="no control ledger"):
        live.opener("coinbase", path, connect=never)()
    control = L.Ledger(path, writer=True, clock=lambda: guards.EARLIEST_ACK_MS + 1)
    open_ = live.opener("coinbase", path, connect=lambda host, path, headers=None: FakeWs())
    with pytest.raises(guards.NotReleased, match="sealed"):
        open_()                                                  # the ledger exists; nothing is acknowledged
    guards.ack_release(control, guards.RELEASE_STATEMENT, "owner", read_completed_ms=guards.READ_SCHEDULED_MS, evidence="made up, in a test")
    grant_all(control)
    got = []
    t = threading.Thread(target=lambda: got.append(open_()))    # another thread than the one that holds the ledger
    t.start()
    t.join(5)
    assert len(got) == 1 and isinstance(got[0], FakeWs) and json.loads(got[0].sent[0])["type"] == "subscribe"
    over = lambda: (_ for _ in ()).throw(guards.IsolationError("the shadow authorization's window is over"))     # noqa: E731
    with pytest.raises(guards.IsolationError, match="window is over"):
        live.opener("coinbase", path, connect=never, check=over)()
    with pytest.raises(live.SourceBlocked, match="Deribit"):
        live.opener("deribit", path, connect=never)()
    control.close()


def test_a_connection_is_dead_only_after_long_silence_and_a_ping_counts_as_being_heard():
    """Kalshi pings only after 10 s without data, so a read that gave up at 10 s would drop a quiet connection."""
    a, b = socket.socketpair()
    t = threading.Thread(target=_serve, args=(b, []), daemon=True)
    t.start()
    assert WsClient("example.invalid", "/x", sock=a).read_timeout == 30.0          # the default: three ping intervals
    t.join(5)
    b.close()
    a, b = socket.socketpair()
    hold, pongs = threading.Event(), []

    def quiet_then_ping(frame, sock):
        time.sleep(0.25)
        frame(0x9, b"heartbeat")
        pongs.append(_client_frame(sock))
        hold.wait(5)
    threading.Thread(target=_serve, args=(b, [quiet_then_ping]), daemon=True).start()
    ws = WsClient("example.invalid", "/x", sock=a, read_timeout=0.4)
    began = time.monotonic()
    assert ws.recv(0.1) is None                                  # nothing yet: a short read comes back empty, the connection lives
    assert ws.recv(0.3) is None and pongs == [b"heartbeat"]      # the ping was answered and is no message
    with pytest.raises(WsClosed, match="nothing received for 0.4 s"):
        ws.recv()
    assert 0.6 < time.monotonic() - began < 2.0                  # 0.25 s to the ping, then 0.4 s of silence: not 0.4 s from the start
    hold.set()
    ws.close()
    b.close()


def test_a_read_that_runs_out_of_time_loses_no_part_of_a_message():
    a, b = socket.socketpair()
    go = threading.Event()

    def in_pieces(frame, sock):
        whole = bytes([0x81, 11]) + b'{"n":"one"}'
        sock.sendall(whole[:5])                                  # the head and three bytes of the message ...
        go.wait(5)
        sock.sendall(whole[5:])                                  # ... and the rest
        sock.sendall(bytes([0x01, 4]) + b'{"n"')                 # a message in two fragments, with a ping between them
        go.clear()
        go.wait(5)
        frame(0x9, b"")
        sock.sendall(bytes([0x80, 7]) + b':"two"}')
    threading.Thread(target=_serve, args=(b, [in_pieces]), daemon=True).start()
    ws = WsClient("example.invalid", "/x", sock=a)
    assert ws.recv(0.1) is None
    go.set()
    assert ws.recv(2) == '{"n":"one"}'
    assert ws.recv(0.1) is None
    go.set()
    assert ws.recv(2) == '{"n":"two"}'
    ws.close()
    b.close()


@pytest.mark.parametrize("sent,code,reason", [(b"", None, b""), (struct.pack(">H", 1001), 1001, b""),
                                              (struct.pack(">H", 1008) + b"a policy of the made-up server", 1008, b"a policy of the made-up server")])
def test_a_server_s_closing_message_keeps_its_code_and_reason_on_the_exception_alone(sent, code, reason):
    a, b = socket.socketpair()
    threading.Thread(target=_serve, args=(b, [lambda frame, sock: frame(0x8, sent)]), daemon=True).start()
    ws = WsClient("example.invalid", "/x", sock=a)
    with pytest.raises(WsClosed) as e:
        ws.recv(2)
    assert (e.value.code, e.value.reason) == (code, reason) and str(e.value) == "closed by the server" and ws.open is False
    b.close()


def test_a_connection_opens_with_the_index_alone_until_a_market_is_known(tmp_path, monkeypatch):
    monkeypatch.delenv("KT_OFFLINE")
    control = released(tmp_path)
    made = []

    def connect(host, path, headers=None):
        made.append(FakeWs())
        return made[-1]
    ws = live.open_source("kalshi", control, tickers=[], connect=connect)
    assert [json.loads(t)["params"]["channels"] for t in ws.sent] == [["cfbenchmarks_value"]] and ws.subscribed == ()
    ws = live.open_source("kalshi", control, tickers=["KXBTC15M-X"], connect=connect)
    assert [json.loads(t)["params"]["channels"] for t in ws.sent] == [["cfbenchmarks_value"], ["orderbook_delta"], ["trade"]]
    assert ws.subscribed == ("KXBTC15M-X",)
    ws = live.open_source("kalshi_hourly", control, tickers=None, connect=connect)
    assert ws.sent == [] and ws.subscribed == ()                 # the ladder's connection may open with nothing to ask for
    control.close()


def test_an_error_message_from_the_exchange_makes_the_feed_unhealthy_until_another_connection():
    p, run, clock = rig()
    p.before_tick.append(lambda s: run.hub.options_polled(s * 1000))
    put(p, "kalshi", BASE + 1 * MS, "connected")
    put(p, "kalshi", BASE + 2 * MS, payload=kmsg(1, "orderbook_snapshot", sent_ms=T0 * 1000 + 2))
    put(p, "kalshi", BASE + 3 * MS, payload=json.dumps({"id": 3, "type": "error", "msg": {"code": 9, "msg": "Authentication required"}}))
    clock.at(T0 + 1, 10)
    p.round()
    assert not run.health.ok and run.health.reason == "kalshi: the exchange answered a command with an error (code 9: Authentication required)"
    put(p, "kalshi", (T0 + 1) * NS + MS, payload=kmsg(2))
    clock.at(T0 + 2, 10)
    p.round()
    assert not run.health.ok                                     # the books go on arriving; the connection is still not what was asked for
    put(p, "kalshi", (T0 + 2) * NS + MS, "closed", "stopped")
    put(p, "kalshi", (T0 + 2) * NS + 2 * MS, "connected", gen=2)
    put(p, "kalshi", (T0 + 2) * NS + 3 * MS, payload=kmsg(1, "orderbook_snapshot", sent_ms=(T0 + 2) * 1000 + 3), gen=2)
    clock.at(T0 + 3, 10)
    p.round()
    assert run.health.ok and len(run.hub.errors) == 1 and run.hub.errors[0]["conn"] == 1      # kept on record


def test_the_index_has_its_own_silence_clock():
    hub = live.RawHub(max_silence_ms={"kalshi_index": live.PILOT_SILENCE_MS["kalshi_index"]})
    hub.options_polled(T0 * 1000)
    assert live.PILOT_SILENCE_MS["kalshi_index"] == 5_000
    index = lambda seq, ms: json.dumps({"type": "cfbenchmarks_value", "sid": 2, "seq": seq, "sending_ts_ms": ms,                     # noqa: E731
                                        "msg": {"index_id": "SYNIDX", "data": '{"time": %d, "value": "50000.00"}' % ms}})
    hub.on_raw("kalshi", kmsg(1, "orderbook_snapshot", sent_ms=T0 * 1000), BASE, conn=1)
    assert hub.status(T0 * 1000 + 1).reason == "kalshi_index: nothing received yet"
    hub.on_raw("kalshi", index(1, T0 * 1000 + 100), BASE + 100 * MS, conn=1)
    assert hub.status(T0 * 1000 + 200).ok
    for s in range(1, 8):                                        # the books go on; the index has stopped
        hub.on_raw("kalshi", kmsg(1 + s), BASE + s * NS, conn=1)
        hub.options_polled((T0 + s) * 1000)
    assert hub.status((T0 + 5) * 1000).ok
    h = hub.status((T0 + 7) * 1000)
    assert not h.ok and h.reason == "kalshi_index: silent for 6900 ms"
    hub.on_raw("kalshi", index(2, (T0 + 7) * 1000 + 100), (T0 + 7) * NS + 100 * MS, conn=1)
    assert hub.status((T0 + 7) * 1000 + 200).ok


# ------------------------------------------------------------------------------------------ inputs built from the streams
def test_minutes_and_ladder_quotes_are_handed_over_at_the_second_they_are_complete():
    p, run, clock = rig("kalshi", "coinbase")
    minute = T0 // 60 * 60 + 60                                  # the first whole minute after T0
    builder, quotes = live.MinuteBuilder(), live.HourlyQuotes()
    p.routes["coinbase"] = ("coinbase", builder.on_raw)
    p.add_reader("kalshi_hourly", None, handler=pump.LadderFeed(p, "kalshi_hourly", quotes))
    iso = lambda s: datetime.fromtimestamp(s, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000000Z")      # noqa: E731
    hour = (minute // 3600 + 2) * 3600
    listing = roll.Ladder("H")                                   # the ladder's listing: two events, three strikes
    listing.on_listing(json.dumps({"markets": [{"ticker": t, "event_ticker": t.rsplit("-", 1)[0], "floor_strike": k, "open_time": iso(hour - 7200), "close_time": iso(c)}
                                               for t, k, c in (("H-11-T100", 100, hour), ("H-11-T200", 200, hour), ("H-12-T100", 100, hour + 3600))]}), T0 * NS)
    p.before_tick += [pump.minutes_from(run.hub, builder), ladder.Reader(run.hub, quotes, listing)]
    put(p, "coinbase", (minute - 20) * NS, "connected")
    # the trade before the subscription anchors the run of trade numbers; a minute is handed over only if none is missing
    put(p, "coinbase", (minute - 20) * NS + MS, payload=json.dumps({"type": "last_match", "trade_id": 40, "price": "49999.0", "time": iso(minute - 25)}))
    for number, (s, px) in enumerate(((5, "50000.5"), (30, "50010.0"), (59, "50004.25"), (61, "50007.0")), start=41):
        put(p, "coinbase", (minute + s) * NS + MS, payload=json.dumps({"type": "match", "trade_id": number, "price": px, "time": iso(minute + s)}))
    put(p, "coinbase", (minute + 119) * NS, payload='{"type":"heartbeat"}')                 # still being heard when the second minute ends
    put(p, "kalshi_hourly", (minute + 1) * NS, "connected")
    for n, (ticker, yes, no) in enumerate((("H-11-T100", "0.6000", "0.3500"), ("H-11-T200", "0.3000", "0.6500"), ("H-12-T100", "0.5500", "0.4000"),
                                           ("OTHER-T1", "0.5000", "0.4500")), start=1):
        put(p, "kalshi_hourly", (minute + 2) * NS + n, payload=kmsg(n, "orderbook_snapshot", sid=3, ticker=ticker,
                                                                    yes_dollars_fp=[[yes, "10.00"]], no_dollars_fp=[[no, "10.00"]]))
    put(p, "kalshi_hourly", (minute + 61) * NS, payload=kmsg(5, sid=3, ticker="H-11-T100", side="yes", price_dollars="0.6100", delta_fp="5.00"))
    slow = []
    for s in range(T0 + 1, minute + 121):
        clock.at(s, 10)
        p.round()
        slow += [(s, e) for e in run.hub.drain() if e["source"] in ("minutes", "ladder_candles")]
    assert [(s - minute, e["source"]) for s, e in slow] == [(60, "minutes"), (60, "ladder_candles"), (60, "ladder_candles"),
                                                            (120, "minutes"), (120, "ladder_candles"), (120, "ladder_candles")]
    first = slow[0][1]
    assert first["rows"] == [[minute, 50000.5, 50010.0, 50000.5, 50004.25]] and first["received_s"] == minute + 60
    assert slow[3][1]["rows"] == [[minute + 60, 50007.0, 50007.0, 50007.0, 50007.0]]
    h11, h12 = slow[1][1], slow[2][1]
    assert (h11["event"], h12["event"]) == ("H-11", "H-12") and h11["received_s"] == minute + 60
    assert [(r["ticker"], r["end_period_ts"], r["yes_bid"]["close_dollars"], r["yes_ask"]["close_dollars"]) for r in h11["rows"]] == [
        ("H-11-T100", minute + 60, "0.6000", "0.6500"), ("H-11-T200", minute + 60, "0.3000", "0.3500")]
    assert [r["ticker"] for r in h12["rows"]] == ["H-12-T100"]                      # a strike of no listed event is left out
    assert slow[4][1]["rows"][0]["yes_bid"]["close_dollars"] == "0.6100"            # the change of the second minute is in its close only


def test_a_break_in_the_ladder_numbering_discards_that_connection_and_asks_for_another():
    p, run, clock = rig()
    quotes = live.HourlyQuotes()
    feed = pump.LadderFeed(p, "kalshi_hourly", quotes)
    src = p.add_reader("kalshi_hourly", None, handler=feed)
    dropped = []
    src.drop = lambda gen, why: dropped.append((gen, why)) or True
    snap = lambda seq, ticker="H11-T100": kmsg(seq, "orderbook_snapshot", sid=3, ticker=ticker, yes_dollars_fp=[["0.6000", "10.00"]],      # noqa: E731
                                               no_dollars_fp=[["0.3500", "10.00"]])
    put(p, "kalshi_hourly", BASE + 1, "connected")
    put(p, "kalshi_hourly", BASE + 2, payload=snap(1))
    put(p, "kalshi_hourly", BASE + 3, payload=kmsg(2, sid=3, ticker="H11-T100", side="yes", price_dollars="0.6100", delta_fp="5.00"))
    clock.at(T0 + 1, 10)
    p.round()
    quotes.advance((T0 + 1) * NS)
    assert [r["yes_bid"]["close_dollars"] for r in quotes.minute_rows(T0 + 1)] == ["0.6100"]
    put(p, "kalshi_hourly", (T0 + 1) * NS + 1, payload=kmsg(4, sid=3, ticker="H11-T100", side="yes", price_dollars="0.6200", delta_fp="5.00"))
    put(p, "kalshi_hourly", (T0 + 1) * NS + 2, payload=kmsg(5, sid=3, ticker="H11-T100", side="yes", price_dollars="0.6300", delta_fp="5.00"))
    clock.at(T0 + 2, 10)
    p.round()
    quotes.advance((T0 + 2) * NS)
    assert feed.breaks == 1 and dropped == [(1, "numbering broke on the hourly ladder: reconnecting for fresh snapshots")]
    assert quotes.minute_rows(T0 + 2) == [] and quotes.held == []           # nothing of that connection is believed any more
    put(p, "kalshi_hourly", (T0 + 2) * NS + 1, "connected", gen=2)
    put(p, "kalshi_hourly", (T0 + 2) * NS + 2, payload=snap(1), gen=2)
    clock.at(T0 + 3, 10)
    p.round()
    quotes.advance((T0 + 3) * NS)
    assert [r["yes_bid"]["close_dollars"] for r in quotes.minute_rows(T0 + 3)] == ["0.6000"]
    assert [e["what"] for e in p.log] == ["connected", "dropped", "connected"]
    # a refused subscription: what that connection had built is discarded, and the same request is not made again
    put(p, "kalshi_hourly", (T0 + 3) * NS + 1, payload=json.dumps({"id": 1, "type": "error", "msg": {"code": 26, "msg": "Too many markets"}}), gen=2)
    put(p, "kalshi_hourly", (T0 + 3) * NS + 2, payload=snap(2), gen=2)
    clock.at(T0 + 4, 10)
    p.round()
    quotes.advance((T0 + 4) * NS)
    assert quotes.minute_rows(T0 + 4) == [] and len(dropped) == 1 and feed.errors[0]["code"] == 26
    assert p.log[-1]["what"] == "error from the exchange" and p.log[-1]["detail"] == "code 26: Too many markets (answer to command 1)"


def test_a_ladder_connection_that_has_ended_leaves_no_book_behind_it():
    """A book last heard of on a dead connection is not a quote at a later minute's end: what the connection had sent
    is applied up to the moment it ended, and from then on every book is unknown until the next connection's snapshot."""
    p, run, clock = rig()
    quotes = live.HourlyQuotes()
    feed = pump.LadderFeed(p, "kalshi_hourly", quotes)
    p.add_reader("kalshi_hourly", None, handler=feed)
    snap = lambda seq, bid="0.6000": kmsg(seq, "orderbook_snapshot", sid=3, ticker="H11-T100", yes_dollars_fp=[[bid, "10.00"]],     # noqa: E731
                                          no_dollars_fp=[["0.3500", "10.00"]])
    assert feed.heard_ns is None
    put(p, "kalshi_hourly", BASE + 1, "connected")
    put(p, "kalshi_hourly", BASE + 2, payload=snap(1))
    put(p, "kalshi_hourly", (T0 + 1) * NS - 400 * MS, payload=kmsg(2, sid=3, ticker="H11-T100", side="yes", price_dollars="0.6100", delta_fp="5.00"))
    put(p, "kalshi_hourly", (T0 + 1) * NS - 300 * MS, "closed", payload="closed by the server")
    clock.at(T0 + 1, 10)
    p.round()
    quotes.advance((T0 + 1) * NS)
    assert quotes.minute_rows(T0 + 1) == [] and quotes.held == [] and feed.ended == 1 and feed.heard_ns is None
    # the trail says what happened and when: the snapshot, the change received before the end, then unknown from the end on
    assert [(at - T0 * NS, bid, ask) for at, _, bid, ask, _ in quotes.changes] == [
        (BASE + 2 - T0 * NS, "0.6000", "0.6500"), (NS - 400 * MS, "0.6100", "0.6500"), (NS - 300 * MS, None, None)]
    # a message of the dead connection that turns up afterwards builds nothing
    put(p, "kalshi_hourly", (T0 + 1) * NS + 1, payload=kmsg(3, sid=3, ticker="H11-T100", side="yes", price_dollars="0.6200", delta_fp="5.00"))
    clock.at(T0 + 2, 10)
    p.round()
    quotes.advance((T0 + 2) * NS)
    assert quotes.minute_rows(T0 + 2) == []
    # the next connection: unknown until its snapshot, then known again
    put(p, "kalshi_hourly", (T0 + 2) * NS + 1, "connected", gen=2)
    clock.at(T0 + 3, 10)
    p.round()
    quotes.advance((T0 + 3) * NS)
    assert quotes.minute_rows(T0 + 3) == [] and feed.heard_ns is None
    put(p, "kalshi_hourly", (T0 + 3) * NS + 5, payload=snap(1, "0.5900"), gen=2)
    clock.at(T0 + 4, 10)
    p.round()
    quotes.advance((T0 + 4) * NS)
    assert [r["yes_bid"]["close_dollars"] for r in quotes.minute_rows(T0 + 4)] == ["0.5900"] and feed.heard_ns == (T0 + 3) * NS + 5
    # a connection that ends with nothing held is not counted, and ends nothing
    put(p, "kalshi_hourly", (T0 + 4) * NS + 1, "closed", payload="closed", gen=2)
    put(p, "kalshi_hourly", (T0 + 4) * NS + 2, "connected", gen=3)
    put(p, "kalshi_hourly", (T0 + 4) * NS + 3, "closed", payload="closed", gen=3)
    clock.at(T0 + 5, 10)
    p.round()
    assert feed.ended == 2 and feed.breaks == 0 and quotes.books == {}


# ------------------------------------------------------------------------------------------ the whole path, through the pump
class SimTime:
    """The rehearsal's own clock (milliseconds), read by the pump in nanoseconds."""

    def __init__(self, sim):
        self.sim = sim

    def now_ns(self):
        return self.sim.t * MS

    wall_ns = now_ns

    def __call__(self):
        return self.sim.t

    def stepped_ms(self):
        return 0


def through_the_pump(r):
    """Run a started rehearsal by handing its scenario to the pump as the sources' threads would: each message with
    its own stamp, everything read up to the moment of each decision already in the inbox."""
    p = pump.Pump(r.run, SimTime(r.clock), grace_ms=r.lag_ms)
    for key, stream in pilot_run.STREAMS:
        if r.sc.get(key):
            p.add_reader(stream, None, stream=stream)
    p.before_tick.append(lambda s: r.run.hub.options_polled(r.clock.t))
    r.clock.t = (r.first_s - 1) * 1000
    assert p.round() == 0 and p.next_s == r.first_s
    seen, i = set(), 0
    for t in range(r.first_s, r.last_s + 1):
        r.clock.t = t * 1000 + r.lag_ms
        while i < len(r.events) and r.events[i][0] <= r.clock.t * MS:
            t_ns, _, _, stream, conn, raw = r.events[i]
            i += 1
            if (stream, conn) not in seen:
                seen.add((stream, conn))
                put(p, stream, t_ns, "connected", gen=conn)
            put(p, stream, t_ns, payload=raw, gen=conn)
        assert p.round() == 1
    assert i == len(r.events) or all(e[0] > r.clock.t * MS for e in r.events[i:])
    assert p.hub.conn == {stream: max(c for s, c in seen if s == stream) for stream in {s for s, _ in seen}}      # numbered as the scenario numbers them
    return p


def essence(out):
    """What a run decided, sent and booked, without the identifiers that differ from run to run."""
    strip = lambda book: {k: {a: b for a, b in o.items() if a != "intent_id"} for k, o in book.items()}       # noqa: E731
    return dict(seconds=out["seconds_decided"], by_rule=out["orders_decided_by_the_rule"], skips=out["skips_by_reason"],
                sent=out["orders_sent_to_the_mock_exchange"], stopped=(out["actual_stopped"], out["paper_stopped"]),
                faults=out["feed_faults"], breaks=out["numbering_breaks"], blocks=out["safeguard_blocks"], frozen_ledger=out["frozen_ledger"],
                frozen=strip(out["frozen"]), paper=strip(out["paper"]), actual=strip(out["actual"]),
                same=out["paper_vs_frozen_on_the_same_orders"], charged=sorted(str(v["charged"]) for v in out["budgets"].values()),
                reconciled=out["reconciliation"]["reconciled"], unresolved=out["unresolved"])


def test_the_pump_gives_the_same_decisions_orders_and_fills_as_direct_delivery(tmp_path):
    direct = Rehearsal(standin.scenario(), str(tmp_path / "direct"), standin.ScriptedStrategy, ticker=standin.TICKER, label=pilot_run.STANDIN_LABEL)
    piped = Rehearsal(standin.scenario(), str(tmp_path / "piped"), standin.ScriptedStrategy, ticker=standin.TICKER, label=pilot_run.STANDIN_LABEL)
    try:
        direct.start()
        a = direct.run_all()
        piped.start()
        p = through_the_pump(piped)
        b = piped.finish()
        assert essence(a) == essence(b)
        assert b["orders_decided_by_the_rule"] == 6 == b["orders_sent_to_the_mock_exchange"] and b["reconciliation"]["reconciled"]
        assert b["frozen_ledger"] == "6 orders through the frozen one-second code"
        rep = p.report()
        assert rep["seconds"] == b["seconds_decided"] and rep["late_handoffs"] == 0 == rep["late_seconds"] and rep["ended"] == {}
        due = sum(1 for e in piped.events if e[0] <= piped.last_s * NS)
        assert rep["messages"] == due                             # nothing stamped after the last decided second was handed over
    finally:
        direct.close()
        piped.close()


def test_a_message_held_back_by_the_pump_is_not_seen_a_second_early(tmp_path):
    """The stand-in's first order is decided at second 60 of the market from the book as it stood then. The same
    scenario with every message of the market's first minute stamped 30 ms after the second it was written for must
    still decide each second from the messages stamped by it, although the pump already holds the later ones."""
    sc = standin.scenario()
    sc["kalshi_ws"] = [[at + 0.03, conn, raw] for at, conn, raw in sc["kalshi_ws"]]
    r = Rehearsal(sc, str(tmp_path / "shifted"), standin.ScriptedStrategy, ticker=standin.TICKER, label=pilot_run.STANDIN_LABEL)
    twin = Rehearsal(sc, str(tmp_path / "twin"), standin.ScriptedStrategy, ticker=standin.TICKER, label=pilot_run.STANDIN_LABEL)
    try:
        twin.start()
        a = twin.run_all()
        r.start()
        through_the_pump(r)
        b = r.finish()
        assert essence(a) == essence(b)
    finally:
        r.close()
        twin.close()


@private
def test_private_strategy_a_through_the_pump_matches_the_handoff_ledger(tmp_path):
    from kalshi_trading.strategy import require_scope
    from kalshi_trading.strategy_a.client import StrategyA
    art = os.path.join(ROOT, "artifacts")
    pin = require_scope(art, "offline-replay")
    path = pin["path"] if os.path.isabs(pin["path"]) else os.path.join(ROOT, pin["path"])
    r = Rehearsal(pilot_run.handoff_scenario(path), str(tmp_path / "state"),
                  lambda market: StrategyA(market, art, repo_root=ROOT, use="offline-replay"), ticker="SYN15M-A", artifacts_dir=art)
    try:
        r.start()
        p = through_the_pump(r)
        out = r.finish()
        assert out["orders_decided_by_the_rule"] == 192 and out["frozen_ledger"] == "192 orders through the frozen one-second code"
        assert out["orders_sent_to_the_mock_exchange"] == 8 and out["actual_stopped"] == "cap" == out["paper_stopped"]
        assert out["paper_vs_frozen_on_the_same_orders"] == {"orders_given_to_both": 8, "identical_fill_and_price": 8, "first_difference": None,
                                                             "orders_the_frozen_code_could_not_read": 0}
        assert out["feed_faults"] == [] and out["numbering_breaks"] == [] and out["safeguard_blocks"] == []
        assert out["unresolved"] == [] and out["reconciliation"]["reconciled"]
        with open(os.path.join(art, "strategy-a-43df7dbed5b592de", "fixtures", "scenario", "expected.json")) as fh:
            exp = json.load(fh)["ledgers"]["S3, one second (the registered primary accounting)"]
        rows = [i for i, tk in enumerate(exp["ticker"]) if tk == "SYN15M-A"]
        assert len(rows) == 192 == len(out["frozen"])
        for i in rows:
            o = out["frozen"][("SYN15M-A", exp["t_ms"][i], ("yes", "no")[exp["side"][i]])]
            filled = D(exp["got_hundredths"][i]) / 100
            assert D(o["filled"]) == filled and D(o["limit"]) == D(exp["limit_px"][i]) / 10000 and D(o["fee"]) == D(exp["fee_direct_micro"][i]) / 10**6
            assert (o["arrival_ms"], o["frozen_status"], o["flagged"]) == (exp["a_ms"][i], exp["status"][i], exp["flagged"][i])
        rep = p.report()
        assert rep["late_handoffs"] == 0 and rep["messages"] == sum(1 for e in r.events if e[0] <= r.last_s * NS) and rep["ended"] == {}
        assert rep["connections"]["kalshi"] >= 1 and set(rep["connections"]) == {"kalshi", "kalshi_rest", "coinbase", "kraken", "bitstamp"}
    finally:
        r.close()


def test_a_confirmed_empty_side_is_a_quote_and_a_book_never_seen_or_gone_stale_is_not():
    """Three states that must never be confused. A book whose snapshot arrived on the connection still believed, with
    one side or both sides empty, is a QUOTE: the empty side is written the way the exchange's candles show it (bid
    0.0000, ask 1.0000) and the row is handed over. A book never snapshotted on the present connection, or one whose
    connection broke its numbering, is NOT a quote and gives no row at all: never an empty side, never the last value."""
    p, run, clock = rig()
    quotes = live.HourlyQuotes()
    feed = pump.LadderFeed(p, "kalshi_hourly", quotes)
    p.add_reader("kalshi_hourly", None, handler=feed)
    snap = lambda seq, ticker, yes, no: kmsg(seq, "orderbook_snapshot", sid=3, ticker=ticker, yes_dollars_fp=yes, no_dollars_fp=no)  # noqa: E731
    put(p, "kalshi_hourly", BASE + 1, "connected")
    put(p, "kalshi_hourly", BASE + 2, payload=snap(1, "H11-NOBID", [], [["0.3500", "10.00"]]))                  # fresh, YES side empty
    put(p, "kalshi_hourly", BASE + 3, payload=snap(2, "H11-EMPTY", [], []))                                      # fresh, both sides empty
    put(p, "kalshi_hourly", BASE + 4, payload=snap(3, "H11-TWO", [["0.4000", "5.00"]], [["0.5000", "5.00"]]))
    put(p, "kalshi_hourly", BASE + 5, payload=kmsg(4, sid=3, ticker="H11-TWO", side="yes", price_dollars="0.4000", delta_fp="-5.00"))  # its only bid leaves
    put(p, "kalshi_hourly", BASE + 6, payload=kmsg(5, sid=3, ticker="H11-NEVER", side="yes", price_dollars="0.2000", delta_fp="3.00"))  # no snapshot of it
    clock.at(T0 + 1, 10)
    p.round()
    quotes.advance((T0 + 1) * NS)
    assert quotes.quote("H11-NOBID") == ("0.0000", "0.6500", "no bid")
    assert quotes.quote("H11-EMPTY") == ("0.0000", "1.0000", "empty")
    assert quotes.quote("H11-TWO") == ("0.0000", "0.5000", "no bid")              # emptied by a change on a believed connection: still known
    assert quotes.quote("H11-NEVER") is None                                     # a change to a book never seen builds nothing
    rows = {r["ticker"]: (r["yes_bid"]["close_dollars"], r["yes_ask"]["close_dollars"]) for r in quotes.minute_rows(T0 + 1)}
    assert rows == {"H11-NOBID": ("0.0000", "0.6500"), "H11-EMPTY": ("0.0000", "1.0000"), "H11-TWO": ("0.0000", "0.5000")}
    # the numbering breaks: every book of that connection is stale, so none is a quote, not even the empty ones
    put(p, "kalshi_hourly", (T0 + 1) * NS + 1, payload=kmsg(7, sid=3, ticker="H11-TWO", side="yes", price_dollars="0.4100", delta_fp="1.00"))
    clock.at(T0 + 2, 10)
    p.round()
    quotes.advance((T0 + 2) * NS)
    assert feed.breaks == 1 and quotes.minute_rows(T0 + 2) == []
    assert [quotes.quote(t) for t in ("H11-NOBID", "H11-EMPTY", "H11-TWO", "H11-NEVER")] == [None] * 4
    # the next connection: a book is a quote again only from its own snapshot, and only that book
    put(p, "kalshi_hourly", (T0 + 2) * NS + 1, "connected", gen=2)
    put(p, "kalshi_hourly", (T0 + 2) * NS + 2, payload=snap(1, "H11-EMPTY", [], []), gen=2)
    clock.at(T0 + 3, 10)
    p.round()
    quotes.advance((T0 + 3) * NS)
    assert [r["ticker"] for r in quotes.minute_rows(T0 + 3)] == ["H11-EMPTY"] and quotes.quote("H11-NOBID") is None
    # the 15-minute market's own book, read for the paper fills: an empty side offers nothing to buy; an unknown book is no book
    book = live.BookMirror()
    assert book.asks("SYN-A") is None
    book.on_raw(snap(1, "SYN-A", [["0.4000", "5.00"]], []))
    assert book.asks("SYN-A") == ([], [(Decimal("0.6000"), Decimal("5.00"))])     # no NO bid: nothing to buy YES from; NO at 0.60


# ------------------------------------------------------------------------------------------ the bounded inbox
def test_a_full_inbox_loses_a_message_notes_a_break_at_once_and_ends_that_connection_and_the_others_are_untouched():
    clock, run = Hand(), Recorder()
    p = pump.Pump(run, clock, inbox_max=3)
    k = p.add_reader("kalshi", None, stream="kalshi")
    c = p.add_reader("coinbase", None, stream="coinbase")
    for src in (k, c):
        src.gen, src._live, src._why = 1, True, None
    clock.at(T0, 100)
    assert [k._emit("raw", kmsg(i)) is not None for i in (1, 2, 3)] == [True, True, True]
    assert k._emit("raw", kmsg(4)) is None and k.lost == 1 and p.room.overflowed == 1   # the fourth: no room, lost
    assert c._emit("raw", '{"n":1}') is None and c.lost == 1                            # the room is shared: another source's too
    n = p.inbox.qsize()
    k._emit("connected", None)
    assert p.inbox.qsize() == n + 1                                                     # what a source says of its connection always goes in
    trips = [b for b in [run.hub.latch.latest("kalshi", (T0 + 1) * 1000), run.hub.latch.latest("coinbase", (T0 + 1) * 1000)]]
    assert all(t is not None for t in trips) and run.hub.latch.count == 2               # noted at once, once per connection
    k.overflow()
    assert run.hub.latch.count == 2                                                     # a second loss on the same connection: no new note
    assert k._why == "the pump's inbox was full: a message was lost" and c._why == k._why   # each connection is ended
    assert not p._health(T0 * 1000 + 200).ok and "lost to the pump's full inbox" in p._health(T0 * 1000 + 200).reason
    rep = p.report()
    assert rep["messages_lost_to_a_full_inbox"] == {"kalshi": 1, "coinbase": 1} and rep["inbox_bound"] == 3
    clock.at(T0 + 1, 50)
    p.round()                                                                           # taken: the room is free again
    assert p.room.used == 0 and k._emit("raw", kmsg(5)) is not None
    k.gen, c.gen = 2, 2                                                                 # new connections: healthy again, nothing bridged
    assert p._health(T0 * 1000 + 1200).ok
