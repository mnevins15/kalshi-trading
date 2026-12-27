"""One virtual timeline for a whole test process, so that the production run (`shadow_run.start`, which calls
`series.live_run`) can be played for hours of made-up market time in minutes, unchanged.

WHAT IS REPLACED, AND NOTHING ELSE:
- the clock the run is given (`clock=`: its `now_ns`, `wall_ns`, `__call__`), and this process's `time.time`, so that
  every read of the time of day in this process reads the same timeline;
- the run's `halt` (an Event whose `wait` is where the pump lets time pass): here it moves the timeline instead of
  sleeping, and only once every source's thread has gone quiet;
- each source thread's own sleep (`_Source._wait`, set in the run's `on_ready`, before any thread starts): it waits for
  the timeline, not the machine's clock;
- the transports (`connect`, `get`, the exchange client): fakes whose messages are due at instants of the timeline.

Every gate, check, parser, ledger, subscription, screen and record of the run is the production code, called as
`kt shadow run` calls it. The threads are the production threads, started by the production pump.

HOW TIME MOVES (stepped mode): the pump thread asks to wait until its next second is due. The timeline then moves to
the earliest instant anything is due (a message of a fake connection, the end of a source's sleep, or the pump's own
second), but only when every source's thread is quiet: blocked in a fake connection's `recv` with nothing due and
nothing to send, asleep until a later instant, or ended. A message is therefore received, and stamped by the source's
own thread, at exactly the instant the fake made it due. No time passes while code runs, so a stepped run says
nothing about how long anything takes: that is measured only in live mode (below) and by the timing tests.

LIVE MODE (`go_live`): the timeline flows at the machine's rate from where it stood (a fixed offset to the monotonic
clock), the waits are real waits, and other processes given the same offset (`KT_TEST_CLOCK_OFFSET_MS`) read the same
clock. It is used where a real process boundary and real latency matter (the pilot's market)."""
from __future__ import annotations

import collections
import heapq
import threading
import time

NS, MS = 1_000_000_000, 1_000_000
QUIET_WITHIN_S = 30.0                # a source that never goes quiet is a fault of the harness or of the run: the test fails


class Stuck(AssertionError):
    pass


class VTime:
    def __init__(self, start_ns: int):
        self._t = int(start_ns)
        self._off: int | None = None                     # live mode: now = monotonic_ns() + _off
        self.cv = threading.Condition()
        self.state: dict = {}                            # thread -> ("recv", socket) | ("sleep", wake ns)
        self.threads: list = []                          # the source threads whose quiet the timeline waits for
        self.sockets: list = []                          # every fake connection made
        self.busy_checks: list = []                      # callables: True while some other worker is busy (the simulation)
        self.steps = 0

    # ---- the clock interface the run is given (`pump.SteadyClock`'s)
    def now_ns(self) -> int:
        off = self._off
        return self._t if off is None else time.monotonic_ns() + off

    def wall_ns(self) -> int:
        return self.now_ns()

    def __call__(self) -> int:
        return self.now_ns() // MS

    def stepped_ms(self) -> int:
        return 0

    def time(self) -> float:
        """This process's `time.time` while the timeline is in force."""
        return self.now_ns() / NS

    @property
    def live(self) -> bool:
        return self._off is not None

    def offset_ms(self) -> int:
        """For another process: its wall clock plus this is the timeline (live mode only)."""
        assert self.live
        return (self.now_ns() - time.time_ns()) // MS

    # ---- moving the timeline
    def go_live(self) -> None:
        with self.cv:
            if self._off is None:
                self._off = self._t - time.monotonic_ns()
            self.cv.notify_all()

    def go_stepped(self) -> None:
        with self.cv:
            if self._off is not None:
                self._t, self._off = time.monotonic_ns() + self._off, None
            self.cv.notify_all()

    def set(self, ns: int) -> None:
        """Move a stepped timeline forward (never back) while the run is not running (between phases)."""
        with self.cv:
            assert not self.live and ns >= self._t, (ns, self._t)
            self._t = int(ns)
            self.cv.notify_all()

    # ---- the barrier
    def _quiet(self, thread) -> bool:
        if not thread.is_alive():
            return True
        st = self.state.get(thread)
        if st is None:
            return False
        if st[0] == "sleep":
            return st[1] > self._t
        ws = st[1]
        out = getattr(thread, "_out", None)
        return (out is None or out.empty()) and getattr(thread, "_why", None) is None and ws.next_due() > self._t

    def quiet(self) -> None:
        deadline = time.monotonic() + QUIET_WITHIN_S
        with self.cv:
            while True:
                if self.live:
                    return
                if all(self._quiet(th) for th in list(self.threads)) and not any(b() for b in self.busy_checks):
                    return
                if time.monotonic() > deadline:
                    raise Stuck("a source never went quiet: " + ", ".join(f"{th.name}={self.state.get(th)}" for th in self.threads
                                                                         if not self._quiet(th)))
                self.cv.notify_all()
                self.cv.wait(0.002)

    def next_event(self) -> int | None:
        due = [ws.next_due() for ws in self.sockets if not ws.closed]
        due += [st[1] for st in self.state.values() if st[0] == "sleep"]
        due = [d for d in due if d is not None and d > self._t]
        return min(due) if due else None

    def advance_to(self, target_ns: int, halted=lambda: False) -> None:
        """From the pump's thread: move to `target_ns`, through every instant something is due before it."""
        while not halted() and not self.live:
            self.quiet()
            with self.cv:
                nxt = self.next_event()
                to = target_ns if nxt is None else min(nxt, target_ns)
                if to > self._t:
                    self._t = to
                    self.steps += 1
                self.cv.notify_all()
            if to >= target_ns:
                self.quiet()
                return

    # ---- what a source's thread calls in place of sleeping
    def sleeper(self, src):
        """`src._wait`: wait `seconds` of the timeline, or until the source is stopped. True when stopped."""
        def wait(seconds: float) -> bool:
            me = threading.current_thread()
            if seconds <= 0:
                return src._halt.is_set()
            with self.cv:
                wake = self.now_ns() + int(seconds * NS)
                self.state[me] = ("sleep", wake)
                self.cv.notify_all()
                try:
                    while not src._halt.is_set():
                        now = self.now_ns()
                        if now >= wake:
                            break
                        self.cv.wait(min(0.05, (wake - now) / NS) if self.live else 0.05)
                finally:
                    self.state.pop(me, None)
                    self.cv.notify_all()
            return src._halt.is_set()
        return wait


class Halt:
    """The run's `halt`: `set`, `is_set` and `wait` as an Event's, but `wait` moves a stepped timeline."""

    def __init__(self, vt: VTime):
        self.vt, self.ev = vt, threading.Event()

    def set(self) -> None:
        self.ev.set()
        with self.vt.cv:
            self.vt.cv.notify_all()

    def is_set(self) -> bool:
        return self.ev.is_set()

    def clear(self) -> None:
        self.ev.clear()

    def wait(self, seconds: float | None = None) -> bool:
        if self.ev.is_set():
            return True
        if self.vt.live or seconds is None:
            return self.ev.wait(seconds)
        self.vt.advance_to(self.vt.now_ns() + max(1, int(seconds * NS)), self.ev.is_set)
        if self.vt.live:                                 # it went live while this wait moved it
            return self.ev.wait(0)
        return self.ev.is_set()


class FakeWs:
    """A fake connection on the timeline. `script` is called with (socket, from ns, to ns) and returns the
    (instant ns, text) it makes due in [from, to), in order; `answer(socket, cmd)` returns the (instant ns, text) the
    venue says back to a command at once. Replies and the script are merged by instant."""

    CHUNK_NS = NS                                        # the script is asked one second at a time, once that second has come

    def __init__(self, vt: VTime, host: str, path: str, headers: dict, *, script, answer=None):
        self.vt, self.host, self.path, self.headers = vt, host, path, dict(headers or {})
        self.script, self.answer = script, answer
        self.sent: list = []
        self.closed = False
        self.pongs = 0
        self.q: list = []                                # heap of (instant, n, text)
        self.n = 0
        self.made_to = vt.now_ns()                       # the script has been asked up to here
        self.opened_ns = vt.now_ns()
        self.received = collections.Counter()
        vt.sockets.append(self)

    def _fill(self, upto: int) -> None:
        while self.made_to <= upto:
            to = self.made_to + self.CHUNK_NS
            for at, text in self.script(self, self.made_to, to):
                self.push(at, text)
            self.made_to = to

    def push(self, at: int, text) -> None:
        """`text` is the message, or a callable that makes it when it is sent (a venue numbers its messages in the
        order it sends them: Kalshi's `seq`)."""
        self.n += 1
        heapq.heappush(self.q, (int(at), self.n, text))

    def next_due(self) -> int | None:
        """The instant of the next message, or the start of the next second not yet asked of the script (where a
        message may be made): never more than a second ahead, so that what the script makes reflects the state of
        the connection (its subscriptions) as it is when that second comes."""
        if self.closed:
            return None
        self._fill(self.vt.now_ns())
        return min(self.q[0][0], self.made_to) if self.q else self.made_to

    # the connection's interface, as the reader uses it
    def send_text(self, text: str) -> None:
        self.sent.append(text)
        if self.answer is not None:
            with self.vt.cv:
                for at, reply in self.answer(self, text) or ():
                    self.push(at, reply)
                self.vt.cv.notify_all()

    def ping(self) -> None:
        self.pongs += 1

    def recv(self, timeout: float):
        me = threading.current_thread()
        end = time.monotonic() + timeout
        with self.vt.cv:
            self.vt.state[me] = ("recv", self)
            self.vt.cv.notify_all()
            try:
                while not self.closed:
                    now = self.vt.now_ns()
                    self._fill(now)
                    if self.q and self.q[0][0] <= now:
                        _, _, text = heapq.heappop(self.q)
                        if callable(text):
                            text = text()
                        self.received[text[:24]] += 1
                        return text
                    out = getattr(me, "_out", None)
                    if (out is not None and not out.empty()) or getattr(me, "_why", None) is not None:
                        return None                      # let the reader send what it was asked to, or end the connection
                    left = end - time.monotonic()
                    if left <= 0:
                        return None
                    if self.vt.live:
                        due = self.q[0][0] if self.q else self.made_to
                        self.vt.cv.wait(max(0.0005, min(left, 0.02, (due - now) / NS)))
                    else:
                        self.vt.cv.wait(min(left, 0.05))
                return None
            finally:
                self.vt.state.pop(me, None)
                self.vt.cv.notify_all()

    def close(self) -> None:
        self.closed = True
        with self.vt.cv:
            self.vt.cv.notify_all()


def attach(vt: VTime, a) -> None:
    """In the run's `on_ready` (before any source's thread starts): every source sleeps on the timeline, and the
    timeline waits for every source to be quiet before it moves. It also waits for the two helper threads of the run
    that are not sources: the frozen simulation of a finished market (`series.SimThread`, paper phase) and the
    evaluator's publication of its evidence (`kt-publish`). On a host each takes real time and its result comes that
    much later in the run; here it comes at the instant it was asked for (a stepped run measures no durations)."""
    for src in a.pump.sources.values():
        src._wait = vt.sleeper(src)
        if src not in vt.threads:
            vt.threads.append(src)
    from kalshi_trading.modes import series
    sim = getattr(a.run, "sim", None)
    if isinstance(sim, series.SimThread):
        pending, lock = [0], threading.Lock()
        submit, put = sim.submit, sim.results.put

        def counted_submit(*args):
            with lock:
                pending[0] += 1
            submit(*args)

        def counted_put(item, *args, **kw):
            put(item, *args, **kw)
            with lock:
                pending[0] -= 1
            with vt.cv:
                vt.cv.notify_all()
        sim.submit, sim.results.put = counted_submit, counted_put
        vt.busy_checks.append(lambda: pending[0] > 0)
    vt.busy_checks.append(lambda: any(t.name == "kt-publish" and t.is_alive() for t in threading.enumerate()))
