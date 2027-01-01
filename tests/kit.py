"""Shared pieces for tests of the live plumbing: a clock moved by hand, a stand-in for a market run, and the items a
source's thread would hand to the pump. Everything is made up; nothing here opens a connection."""
import json
import os
import queue
import signal
import threading
import time

from kalshi_trading import stopping
from kalshi_trading.modes import standin
from kalshi_trading.strategy_a import live, pump

NS, MS = pump.NS, pump.MS
T0 = standin.T0_S                                    # 18 November 2026: outside the protected window
BASE = T0 * NS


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


class HeldMono:
    """CLOCK_MONOTONIC for one made-up world, which can be held still. Held, it reads the moment it was held at. After
    `release` it is the real clock again: what passed meanwhile counts, and it never goes back. After `go_on` it
    continues from where it stood: what passed meanwhile does not count. Every clock of the world reads it: the run's
    timeline (`w.clock`), the sender's own `mono`, the exchange's and the ledgers' times.

    Why hold it while an instruction is on its way (`test_sender.Peer(hold=True)`, Prompt 22): the sender runs there as
    a thread of the test process. A pause of that whole process (a full garbage collection of everything the suite has
    made, measured at hundreds of milliseconds in a long run; a busy CI runner) could make an instruction late, and the
    sender then refused it, correctly. A test of what one valid instruction DOES therefore holds the clock still from
    the moment its evaluator would send it until its outcome: every check still runs, the 300 ms deadline included, and
    the result no longer depends on how this machine schedules threads. The timing is tested where it is the point:
    deterministically in test_handoff.py and the deadline tests of test_sender.py, and measured, in processes of their
    own, in test_sender_e2e.py.

    Why hold it until the run starts (`test_pilot_live.PilotWorld`, Prompt 27): these markets open five seconds after
    their timeline begins, and the arm is refused less than two seconds before the opening (`pilot.ARM_LEAD_MIN_MS`).
    Building the world and making its preview takes a tenth of a second and about 170 disk syncs. Where that takes three
    seconds (one pause of the process, or a disk that needs 15 ms a sync: both tried), the sender refuses, correctly, to
    arm; one CI run failed in the way that looks like. The preparation is not what those tests are about: the timeline
    goes on when the run is started, with the whole five seconds, and the two-second limit stays in force."""

    def __init__(self):
        self.held: int | None = None
        self.holds = 0
        self.stood = 0                              # nanoseconds that did not count (`go_on`)

    def __call__(self) -> int:
        h = self.held
        return time.monotonic_ns() - self.stood if h is None else h

    def hold(self) -> None:
        self.held = self()
        self.holds += 1

    def release(self) -> None:
        self.held = None

    def go_on(self) -> None:
        h = self.held
        if h is not None:
            self.stood = time.monotonic_ns() - h    # before `held`: a reader sees the held moment or the time after it
            self.held = None


class OwnLock:
    """A plain lock, as `threading.Event` has one, that says so where the real one would wait for ever: when the thread that holds
    it asks for it again."""

    def __init__(self):
        self.lock, self.owner = threading.Lock(), None

    def acquire(self, *a):
        assert not self._is_owned(), "the thread waits for the lock that it holds itself: nothing but SIGKILL ends it"
        got = self.lock.acquire(*a)
        self.owner = threading.get_ident() if got else self.owner
        return got

    def release(self):
        self.owner = None
        self.lock.release()

    def _is_owned(self):
        return self.owner == threading.get_ident()

    def __enter__(self):
        return self.acquire()

    def __exit__(self, *_):
        self.release()


class Interrupted(threading.Event):
    """A run's `halt` event, in whose own lock the main thread is when `sig` comes, once `when()` says so. That is where a second
    signal finds it while the first one's handler sets the event, and for a moment each `halt.wait()`. A handler that asks for
    the lock there waits for its own thread, for ever: here it raises (`OwnLock`), and `returned` stays False (a run may take
    what a handler raises for a fault of its own and end all the same)."""

    def __init__(self, sig: int, when):
        super().__init__()
        self._cond = threading.Condition(OwnLock())
        self.sig, self.when, self.sent, self.returned = sig, when, 0, False

    def interrupt(self) -> None:
        self.sent += 1
        with self._cond:
            os.kill(os.getpid(), self.sig)
            for _ in range(1000):                               # the handler runs in here
                pass
        self.returned = True

    def _look(self) -> None:
        if not self.sent and threading.current_thread() is threading.main_thread() and self.when():
            self.interrupt()

    def is_set(self) -> bool:
        self._look()
        return super().is_set()

    def wait(self, timeout: float | None = None) -> bool:
        self._look()
        return super().wait(timeout)


def signal_that_can_start_no_thread(sig: int) -> None:
    """`sig`, handled while the process can start no further thread (its limit is reached, or it has no memory)."""
    real = stopping._thread.start_new_thread
    stopping._thread.start_new_thread = lambda *a: (_ for _ in ()).throw(RuntimeError("can't start new thread"))
    try:
        signal.raise_signal(sig)
    finally:
        stopping._thread.start_new_thread = real


class Recorder:
    """Stands where a market run stands: a real hub, and a list of everything the pump did to it."""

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


def put(p, name, stamp, kind="raw", payload=None, gen=1):
    """What a source's thread would put in the inbox, with a stamp of the test's choosing."""
    src = p.sources[name]
    if kind == "raw":
        payload = src.screened(payload)                  # as the source's own thread does (the 5 pm policy's screen)
        if payload is None:
            return
    src._count += 1
    p.inbox.put((stamp, src.index, src._count, kind, name, gen, payload, stamp))


def up(p, name, stamp, tickers=(), gen=1):
    """Source `name` has connection number `gen` up, opened with a subscription naming `tickers`: what its thread
    would have done and said. From here `pump.send` reaches it; `sent` shows what it was asked to send."""
    src = p.sources[name]
    src.gen, src._live, src._why = gen, True, None
    put(p, name, stamp, "connected", tuple(tickers), gen)


def down(p, name, stamp, gen=1, why="closed by the server"):
    src = p.sources[name]
    src._live = False
    put(p, name, stamp, "closed", why, gen)


def sent(p, name) -> list[dict]:
    """The commands waiting in a reader's queue for its connection, oldest first (and taken off it)."""
    out, q = [], p.sources[name]._out
    while True:
        try:
            gen, text = q.get_nowait()
        except queue.Empty:
            return out
        out.append(dict(json.loads(text), _connection=gen))


def kmsg(seq, kind="orderbook_delta", sid=1, sent_ms=None, ticker="SYN-A", **msg):
    d = {"type": kind, "sid": sid, "seq": seq, "msg": {"market_ticker": ticker, **msg}}
    if sent_ms is not None:
        d["sending_ts_ms"] = sent_ms
    return json.dumps(d)


def iso(s: int) -> str:
    from datetime import datetime, timezone
    return datetime.fromtimestamp(s, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def listing(*markets) -> str:
    """A `GET /markets` answer: each market (ticker, open s, close s, {extra fields})."""
    rows = []
    for ticker, open_s, close_s, *more in markets:
        rows.append({"ticker": ticker, "event_ticker": ticker.rsplit("-", 1)[0] if ticker.count("-") > 1 else ticker, "open_time": iso(open_s),
                     "close_time": iso(close_s), "status": "active", "floor_strike": None, "result": "", "expiration_value": "", **(more[0] if more else {})})
    return json.dumps({"markets": rows, "cursor": ""})
