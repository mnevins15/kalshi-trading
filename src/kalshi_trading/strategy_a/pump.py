"""The connections of a live run: who connects, who reconnects, and how each message reaches the strategy.

Nothing here knows a host. A `Reader` is given an `opener` (in practice `live.open_source` with its arguments bound,
which refuses until the owner has acknowledged the release of the protected window, refuses Deribit and refuses under
KT_OFFLINE); a `Poller` is given a `fetch`. Tests give both fakes. Nothing in this module is started by a test, CI,
replay, parity or any startup path, and nothing here can send an order.

Time (handoff STRATEGY.md section 3). Decisions live on the collector's timeline: "the receipt time of a message on
the recording machine (its monotonic clock plus a per-run offset)". `SteadyClock` is that clock. A message is stamped
by the thread that read it from its socket, the moment it was read. One thread, the pump, then hands the messages to
the strategy in stamp order and decides second S only after

  * the timeline has passed S by `grace_ms` (time for a reader to hand over what it stamped just before S), and
  * every message stamped at or before S has been handed over.

A message that reaches the pump after its second was decided is the one case that cannot be put right: the decision
is made. It is handed over as received just after that second, counted, and its delay kept (`late_handoffs`).
Research, reading its record afterwards, would have used it one second earlier.

Seconds are never skipped. If the process was held up, every missed second is still decided, in order, so that the
rule's rolling windows have every row; the execution safeguards then block whatever was decided too late.

Reconnection (Kalshi Developer Agreement 4.3: retries back off and are bounded; Kalshi's WebSocket documentation:
"The server can close the connection at any time. Reconnect with exponential backoff and subscribe again;
subscriptions and `sid` values do not carry over to a new connection"). The research collector's rule (operational
handoff 3.1, D8 of docs/OPS_HANDOFF_COMPARISON.md): a connection that lived longer than 60 s is replaced at once; one
that failed sooner is tried again after a doubling wait, 2, 4, 8, 16 and then 30 s, each jittered by a factor of 0.7
to 1.3 (1.4 s to 39 s), so that a refusing venue is not hammered and readers do not reconnect in step. Unlike the
collector, a reader gives up for good after `max_failures` attempts in a row without a connection that lasted; from
then on the feed is unhealthy until the process is restarted by its operator. A refusal is never retried: a sealed
window, a blocked host, an ended authorization, KT_OFFLINE, or an HTTP 4xx answer to the opening request (bad
credentials, forbidden, rate limited). The documentation would allow a 429 to be retried after a wait; this engine's
own rule is that a rate limit halts.

Keeping a connection alive (D6, D7; `sources.KEEPALIVE`). A reader sends a ping frame every 20 s and closes the
connection when its pong has not come back within 20 s; it sends a venue's own keep-alive text every 30 s where the
venue has one (Kraken, Bitstamp); it closes the connection when the venue asks for a reconnection (Bitstamp's
`bts:request_reconnect`); and it closes a connection that has delivered no MARKET DATA (`sources.is_data`) for the
venue's silence limit: 15 s Coinbase, 20 s Kraken and Kalshi, 30 s Bitstamp. Pings, pongs, heartbeats and the answers
to commands keep a connection open; they never count as data, here or in the hub's own freshness test.

After a break in Kalshi's numbering the connection is NOT ended at once where a `roll.Subscriber` follows it: the
subscriber asks, on the same connection, for fresh whole books of every market of the subscription (`get_snapshot`,
as the documentation offers and the research collector did), and ends the connection only if they have not all come
within its bound (D5). The hub stays unhealthy from the break until they have. A source without such a subscriber
has its connection ended, as before.
"""
from __future__ import annotations

import heapq
import json
import queue
import re
import random
import threading
import time
from collections import deque

from .. import guards, permissions
from ..engine import Health
from ..exchange import ExchangeError, OfflineError, RateLimited
from ..feeds import Backoff
from . import sources
from .wsclient import WsClosed, WsRefused

NS, MS = 1_000_000_000, 1_000_000
GRACE_MS = 10                    # after a second ends, how long the pump waits for readers to hand over what they stamped before it
MAX_STEP_MS = 250                # how far the machine's wall clock may move away from the run's timeline
RECONNECT = Backoff(base_ms=2_000, cap_ms=30_000)    # 2, 4, 8, 16, 30, 30 ... s before the jitter (the research collector's)
JITTER = (0.7, 0.6)              # each wait is multiplied by 0.7 + 0.6 x a uniform random number in [0, 1)
POLL_BACKOFF = Backoff(base_ms=500, cap_ms=60_000)  # a poller's (REST) waits after a failure: unchanged by D8
MAX_FAILURES = 30                # attempts in a row without a lasting connection before a source gives up (about 13 minutes):
#                                  PROVISIONAL (owner, 22 December 2026), unverified on real feeds ((c) of `sources.PROVISIONAL_CONNECTION_LIMITS`)
STABLE_MS = sources.SETTLED_AFTER_MS  # a connection that lived longer than this is replaced at once and clears the count
POLL_S = 0.1                     # a reader looks this often for something to send or a request to end its connection
INBOX_MAX = 200_000              # PROVISIONAL: messages handed over and not yet taken by the pump. Past it a message is LOST:
                                 # its reader notes a break on the latch, ends its connection and makes a new one (fresh snapshots)


class Room:
    """How many messages the sources may have handed to the pump and the pump not yet taken (`INBOX_MAX`). Shared by
    every source of one pump; thread-safe. Only messages count: what a source says of its connection always goes in."""

    def __init__(self, limit: int = INBOX_MAX):
        self.limit, self.used, self.overflowed = int(limit), 0, 0
        self._lock = threading.Lock()

    def take(self) -> bool:
        with self._lock:
            if self.used >= self.limit:
                self.overflowed += 1
                return False
            self.used += 1
            return True

    def give(self) -> None:
        with self._lock:
            self.used = max(0, self.used - 1)


# Error codes of Kalshi's WebSocket that say the connection or a subscription broke, not that the request was wrong
# (10 channel error, 18 command timeout, 25 buffer overflow, 27 commands sent too fast): a new connection, subscribed
# afresh, is the remedy. Every other code means asking again would be refused again.
PASSING_ERRORS = frozenset({10, 18, 25, 27})


_REFUSED_STATUS = re.compile(r"\bHTTP (4\d\d)\b")


def _failure(e) -> str:
    """A failed request in a few words: the error's type, and the venue's status when it refused the request (4xx),
    which says whether asking again can help. Nothing else of its text (a path, a market) is kept."""
    m = _REFUSED_STATUS.search(str(e))
    return f"{type(e).__name__} (HTTP {m.group(1)})" if m else type(e).__name__


class SteadyClock:
    """The run's timeline: the monotonic clock plus the offset to the wall clock read once, when the run begins. It
    never jumps. `wall_ns` is the machine's wall clock, which can; the two are carried side by side on every
    message, as the research record carried them."""

    def __init__(self, *, wall_ns=time.time_ns, mono_ns=time.monotonic_ns):
        self._wall, self._mono = wall_ns, mono_ns
        self.offset_ns = wall_ns() - mono_ns()

    def now_ns(self) -> int:
        return self._mono() + self.offset_ns

    def wall_ns(self) -> int:
        return self._wall()

    def __call__(self) -> int:
        """Milliseconds on the timeline: the clock the sessions and the safeguards are given."""
        return self.now_ns() // MS

    def stepped_ms(self) -> int:
        """How far the wall clock has moved away from the timeline since the run began (a step, not a slew)."""
        return (self._wall() - self.now_ns()) // MS


class _Source(threading.Thread):
    """One input's own thread. Everything it learns goes to the pump's inbox as
    (stamp, source index, count, kind, source, connection, payload, wall clock); it touches nothing else."""

    BACKOFF = POLL_BACKOFF

    def __init__(self, name: str, index: int, inbox: queue.Queue, clock, *, backoff: Backoff | None = None,
                 max_failures: int = MAX_FAILURES, wait=None):
        super().__init__(name=f"kt-feed-{name}", daemon=True)
        self.source, self.index, self.inbox, self.clock = name, index, inbox, clock
        self.backoff, self.max_failures = backoff or self.BACKOFF, max_failures
        self._halt = threading.Event()
        self._wait = wait or self._halt.wait             # wait(seconds) -> True when asked to stop
        self._count = 0
        self.gen = 0                                     # this source's own count of its connections
        self.screen = None                               # fn(text) -> text or None (`Pump.screen`), applied to every message here
        self.screened_out = 0
        self.room: Room | None = None                    # the pump's bound on messages in flight (`Pump._add`)
        self.lost = 0                                    # messages lost to a full inbox

    def screened(self, text):
        """`text` as the screen lets it go on, or None when it is discarded (counted): nothing else ever sees it."""
        if self.screen is None or text is None:
            return text
        out = self.screen(text)
        if out is None:
            self.screened_out += 1
        return out

    def _emit(self, kind: str, payload=None):
        """Hand one event to the pump. For a message, returns the text that went on (None when the screen discarded it,
        or the inbox was full and it was lost: `overflow`)."""
        if kind == "raw":
            payload = self.screened(payload)
            if payload is None:
                return None
            if self.room is not None and not self.room.take():
                self.lost += 1
                self.overflow()
                return None
        self._count += 1
        self.inbox.put((self.clock.now_ns(), self.index, self._count, kind, self.source, self.gen, payload, self.clock.wall_ns()))
        return payload

    def run(self) -> None:
        try:
            self._loop()
        except Exception as e:  # noqa: BLE001 - a source must never end without saying so: silence would look like a quiet market
            self._emit("gave_up", f"the source's thread failed ({type(e).__name__})")

    def stop(self) -> None:
        self._halt.set()

    def drop(self, gen: int, why: str) -> bool:
        return False

    def send(self, gen: int, text: str) -> bool:
        return False

    def overflow(self) -> None:
        """A message was lost to a full inbox. A poll's next answer is whole again; a stream's state is not (`Reader`)."""


class Reader(_Source):
    """A WebSocket source: connect, read, keep the connection alive, and connect again when it ends. This thread alone
    touches the connection. What another thread wants of it (a command to send, an end to this connection) is left in a
    queue or a flag and picked up between reads, at most `poll_s` later.

    Keep-alive (`sources.KEEPALIVE`, given by the source's name unless set here): `ping_every_ms` and `pong_within_ms`
    for the protocol's own ping, `app_ping` (a text) every `app_ping_every_ms`, `reconnect_marker` (a text by which the
    venue asks for a new connection), and `stale_after_ms`, the longest a connection may go without market data
    (`sources.is_data`); None turns each off. Each wait between attempts is jittered by `rand()` (`JITTER`)."""

    BACKOFF = RECONNECT
    _UNSET = object()
    BREAKS = ("closed", "failed", "refused", "gave_up")     # noted on the hub's break latch at once (`live.BreakLatch`)

    def __init__(self, name, index, inbox, clock, opener, *, stable_ms: int = STABLE_MS, poll_s: float = POLL_S, stale_after_ms=_UNSET,
                 app_ping=_UNSET, reconnect_marker=_UNSET, ping_every_ms: int | None = sources.PROTOCOL_PING_EVERY_MS,
                 pong_within_ms: int = sources.PROTOCOL_PONG_WITHIN_MS, app_ping_every_ms: int = sources.APP_PING_EVERY_MS, rand=random.random,
                 latch=None, **kw):
        super().__init__(name, index, inbox, clock, **kw)
        self.latch = latch
        self.lost_on = None                              # the connection a lost message was noted for (once each)
        self.opener, self.stable_ns, self.poll_s = opener, stable_ms * MS, poll_s
        k = sources.keepalive(name)
        stale = k["stale_after_ms"] if stale_after_ms is self._UNSET else stale_after_ms
        self.stale_ns = None if stale is None else stale * MS
        self.app_ping = k["ping"] if app_ping is self._UNSET else app_ping
        self.reconnect_marker = k["reconnect_marker"] if reconnect_marker is self._UNSET else reconnect_marker
        self.ping_ns = None if ping_every_ms is None else ping_every_ms * MS
        self.pong_ns, self.app_ping_ns = pong_within_ms * MS, app_ping_every_ms * MS
        self.rand = rand
        self.kept = {"protocol_pings": 0, "pongs_missed": 0, "app_pings": 0, "closed_for_silence": 0, "reconnections_asked_by_the_venue": 0,
                     "replaced_at_once": 0}
        self._lock = threading.Lock()
        self._live = False                               # a connection is up
        self._why = None                                 # why the pump asked for it to end
        self._out: queue.SimpleQueue = queue.SimpleQueue()    # (connection, text) to send

    def _emit(self, kind: str, payload=None):
        """As `_Source._emit`; an end of the connection (any but the run's own end) is first noted on the break latch,
        from this thread, at this moment: an order's last check sees it before the pump has routed it."""
        if self.latch is not None and kind in self.BREAKS and not (kind == "closed" and payload == "stopped"):
            self.latch.trip(self.source, self.clock.now_ns(), kind, payload)
        return super()._emit(kind, payload)

    def pause_s(self, failures: int) -> float:
        """The wait before attempt number `failures` + 1 after `failures` in a row: doubling to its cap, then jittered."""
        lo, width = JITTER
        return self.backoff.delay(failures) / 1000 * (lo + width * self.rand())

    def overflow(self) -> None:
        """A message of this connection was lost: noted on the break latch at once, as any end of a connection is (the
        state built from the stream is no longer what the venue sent), and the connection is ended so that a new one
        starts from fresh snapshots. Nothing is bridged: coverage restarts from the new connection's first message."""
        if self.latch is not None and self.lost_on != self.gen:
            self.latch.trip(self.source, self.clock.now_ns(), "overflow", "the pump's inbox was full: a message was lost")
        self.lost_on = self.gen
        with self._lock:
            if self._live and self._why is None:
                self._why = "the pump's inbox was full: a message was lost"

    def _keep(self, ws, now: int, state: dict) -> str | None:
        """The keep-alive of one connection, between two reads. Returns why the connection must end, or None."""
        if self.stale_ns is not None and now - state["data"] > self.stale_ns:
            self.kept["closed_for_silence"] += 1
            return f"no market data for {self.stale_ns // MS / 1000:g} s: the connection is closed as stale"
        if state["pinged"] is not None:
            if getattr(ws, "pongs", 0) > state["pinged"][1]:
                state["pinged"] = None                   # answered
            elif now - state["pinged"][0] > self.pong_ns:
                self.kept["pongs_missed"] += 1
                return f"no answer to a ping within {self.pong_ns // MS / 1000:g} s"
        if self.ping_ns is not None and state["pinged"] is None and now >= state["next_ping"]:
            before = getattr(ws, "pongs", 0)             # counted before the ping goes: an answer that comes at once still counts
            ws.ping()
            self.kept["protocol_pings"] += 1
            state["pinged"], state["next_ping"] = (now, before), now + self.ping_ns
        if self.app_ping is not None and now >= state["next_app"]:
            ws.send_text(self.app_ping)                  # a fixed text of the venue's own (`sources.KEEPALIVE`), nothing else
            self.kept["app_pings"] += 1
            state["next_app"] = now + self.app_ping_ns
        return None

    def start(self) -> None:
        """No thread for a reader with nothing to open: a source left out of the run (no data grant for its use: see
        `series.data_rights_for`) or one whose messages a test hands in itself. It never connects and says nothing."""
        if self.opener is None:
            return
        super().start()

    def _loop(self) -> None:
        failures = 0
        while not self._halt.is_set():
            if failures:
                if failures >= self.max_failures:
                    self._emit("gave_up", f"{failures} attempts in a row without a lasting connection")
                    return
                if self._wait(self.pause_s(failures)):
                    return
            try:
                ws = self.opener()
            except permissions.CannotTell as e:          # not opened; but nobody closed the gate: it is asked again at the next attempt
                failures += 1
                self._emit("failed", type(e).__name__)
                continue
            except guards.IsolationError as e:           # sealed window, blocked host, offline, authorization over
                self._emit("refused", f"{type(e).__name__}: {e}")
                return
            except WsRefused as e:
                if e.status is not None and 400 <= e.status < 500:
                    self._emit("refused", str(e))        # credentials, forbidden, rate limited: asking again cannot help
                    return
                failures += 1
                self._emit("failed", str(e))
                continue
            except (OSError, WsClosed) as e:
                failures += 1
                self._emit("failed", type(e).__name__)
                continue
            with self._lock:
                self.gen += 1
                self._live, self._why = True, None
            up = self.clock.now_ns()
            self._emit("connected", getattr(ws, "subscribed", None))      # what the opening subscription named, if anything
            why = "stopped"
            state = {"data": up, "pinged": None, "next_ping": up + (self.ping_ns or 0), "next_app": up + self.app_ping_ns}
            try:
                while not self._halt.is_set():
                    if self._why is not None:            # the pump asked for this connection to end
                        why = self._why
                        break
                    self._flush(ws)
                    text = ws.recv(self.poll_s)
                    now = self.clock.now_ns()
                    if text is not None:
                        went = self._emit("raw", text)
                        if went is not None and sources.is_data(self.source, went):
                            state["data"] = now          # only market data that went on shows the connection is current
                        if self.reconnect_marker is not None and self.reconnect_marker in text[:300]:
                            self.kept["reconnections_asked_by_the_venue"] += 1
                            why = "the venue asked for a new connection"
                            break
                    stop = self._keep(ws, now, state)
                    if stop is not None:
                        why = stop
                        break
            except (OSError, WsClosed) as e:
                why = f"{type(e).__name__}: {e}"
            except ValueError as e:                      # a message that is not text: the connection is not to be trusted
                why = f"unreadable message ({type(e).__name__})"
            finally:
                with self._lock:
                    self._live = False
                try:
                    ws.close()
                except OSError:
                    pass
            self._emit("closed", why)
            if self.clock.now_ns() - up > self.stable_ns:
                failures = 0                             # it had settled: replaced at once
                self.kept["replaced_at_once"] += 1
            else:
                failures += 1

    def _flush(self, ws) -> None:
        """Send what was queued for THIS connection; a text queued for an earlier one is dropped."""
        while True:
            try:
                gen, text = self._out.get_nowait()
            except queue.Empty:
                return
            if gen == self.gen:
                ws.send_text(text)
                self._emit("sent", text[:300])

    def send(self, gen: int, text: str) -> bool:
        """Queue a text for connection number `gen`. False when that is no longer the connection that is up. A text
        accepted here is still lost if the connection ends before the reader gets to it: whoever asked must look
        for the answer, not assume it."""
        with self._lock:
            if not self._live or self.gen != gen:
                return False
            self._out.put((gen, text))
            return True

    def drop(self, gen: int, why: str) -> bool:
        """End connection number `gen` of this source (if it is still the current one) so that a new one is made."""
        with self._lock:
            if not self._live or self.gen != gen or self._why is not None:
                return False
            self._why = why
            return True

    def stop(self) -> None:
        self._halt.set()


class Poller(_Source):
    """A source that is asked at a fixed interval. One failure waits at least the interval, then longer; a rate
    limit or a refusal ends it. A gate that could not be read (`permissions.CannotTell`) is a failure: nothing was asked."""

    def __init__(self, name, index, inbox, clock, fetch, interval_ms: int, **kw):
        super().__init__(name, index, inbox, clock, **kw)
        self.fetch, self.interval_ms = fetch, interval_ms

    def _loop(self) -> None:
        self.gen = 1
        self._emit("connected")
        failures = 0
        while not self._halt.is_set():
            pause = self.interval_ms
            try:
                text = self.fetch()
            except (guards.IsolationError, OfflineError, RateLimited, ExchangeError, OSError) as e:
                if isinstance(e, (guards.IsolationError, OfflineError)) and not isinstance(e, permissions.CannotTell):
                    self._emit("refused", f"{type(e).__name__}: {e}")
                    return
                if isinstance(e, RateLimited):
                    self._emit("refused", f"rate limited: {e}")
                    return
                failures += 1
                self._emit("failed", _failure(e))
                if failures >= self.max_failures:
                    self._emit("gave_up", f"{failures} failed requests in a row")
                    return
                pause = max(pause, self.backoff.delay(failures))
            else:
                failures = 0
                self._emit("raw", text)
            if self._wait(pause / 1000):
                return


class Pump:
    """The one thread that owns the strategy's input. `run` is a `MarketRun` (or anything with `on_raw`, `tick` and
    `hub`): the pump calls nothing else on it."""

    def __init__(self, run, clock, *, grace_ms: int = GRACE_MS, max_step_ms: int = MAX_STEP_MS, lag_ms: int = 300, inbox_max: int = INBOX_MAX):
        self.run, self.hub, self.clock = run, run.hub, clock
        self.room = Room(inbox_max)
        self.grace_ns, self.max_step_ms, self.lag_ms = grace_ms * MS, max_step_ms, lag_ms
        self.inbox: queue.Queue = queue.Queue()
        self.sources: dict[str, _Source] = {}
        self.routes: dict[str, tuple] = {}               # source -> (stream of the hub or None, handler(raw, stamp, connection) or None)
        self.watchers: dict[str, list] = {}              # source -> [fn(kind, its own connection count, payload, stamp)] for connected / closed
        self.before_tick: list = []                      # each `second -> None`: slow inputs due at this second (minutes, ladder rows)
        self.held: list = []                             # a heap by stamp: what has arrived and is not yet due
        self.conn: dict[tuple[str, int], int] = {}       # (source, its own connection count) -> the hub's connection number
        self.next_s: int | None = None                   # the next second to decide
        self.decided_ns: int | None = None               # the boundary of the last decided second
        self.ended: dict[str, str] = {}                  # sources that stopped for good, and why
        self.log: deque = deque(maxlen=1000)             # connected / closed / failed / refused / gave_up / dropped
        self.counts = {"messages": 0, "seconds": 0, "late_seconds": 0, "late_handoffs": 0, "reconnections_asked": 0}
        self.worst_handoff_ns = 0
        self._asked: set = set()
        self.recovers: dict[str, object] = {}            # source -> the subscriber that asks for fresh books in place after a break (D5)
        # Each `fn(source, kind, payload, stamp_ns, wall_ns)` is shown every item, in stamp order, before it is routed.
        # An observer only reads: it is given what the run is given and changes nothing (the feed check, `modes/feed_check.py`).
        self.observers: list = []
        self.hub.checks.append(self._health)

    # ---- assembly ----------------------------------------------------------------------------------
    def _add(self, src: _Source, stream, handler) -> _Source:
        if src.source in self.sources:
            raise ValueError(f"source {src.source!r} is already attached")
        src.room = self.room
        self.sources[src.source], self.routes[src.source] = src, (stream, handler)
        return src

    def add_reader(self, name: str, opener, *, stream: str | None = None, handler=None, **kw) -> Reader:
        kw.setdefault("latch", getattr(self.hub, "latch", None))
        return self._add(Reader(name, len(self.sources), self.inbox, self.clock, opener, **kw), stream, handler)

    def add_poller(self, name: str, fetch, interval_ms: int, *, stream: str | None = None, handler=None, **kw) -> Poller:
        return self._add(Poller(name, len(self.sources), self.inbox, self.clock, fetch, interval_ms, **kw), stream, handler)

    # ---- health ------------------------------------------------------------------------------------
    def _health(self, now_ms: int) -> Health:
        for name, why in self.ended.items():
            return Health(False, f"{name}: {why}")
        lost = {n: s.lost for n, s in self.sources.items() if s.lost and isinstance(s, Reader)}
        for name in lost:                                # a stream that lost a message is unhealthy until its new connection's books
            if self.sources[name].lost_on == self.sources[name].gen:
                return Health(False, f"{name}: a message was lost to the pump's full inbox; waiting for a new connection")
        step = self.clock.stepped_ms()
        if abs(step) > self.max_step_ms:
            return Health(False, f"the machine's clock moved {step} ms away from this run's timeline; restart to take a new offset")
        return Health(True)

    # ---- one pass ----------------------------------------------------------------------------------
    def _take(self) -> None:
        """Everything the sources have handed over so far, into stamp order."""
        while True:
            try:
                item = self.inbox.get_nowait()
            except queue.Empty:
                return
            if item[3] == "raw":
                self.room.give()
            if self.decided_ns is not None and item[0] <= self.decided_ns:
                if item[3] == "raw":
                    self.counts["late_handoffs"] += 1
                    self.worst_handoff_ns = max(self.worst_handoff_ns, self.decided_ns - item[0])
                item = (self.decided_ns + 1,) + item[1:]
            heapq.heappush(self.held, item)

    def _route(self, item) -> None:
        stamp, _, _, kind, name, gen, payload, wall = item
        for fn in self.observers:
            fn(name, kind, payload, stamp, wall)
        stream, handler = self.routes[name]
        if kind == "raw":
            number = self.conn.get((name, gen), gen)
            self.counts["messages"] += 1
            if stream is not None:
                self.run.on_raw(stream, payload, stamp, conn=number, wall_ns=wall)
            if handler is not None:
                handler(payload, stamp, number)
            return
        if kind == "connected":
            for key in [k for k in self.conn if k[0] == name]:
                del self.conn[key]
            self.conn[(name, gen)] = self.hub.connected(stream) if stream is not None else gen
        elif kind in ("refused", "gave_up"):
            self.ended[name] = f"{kind.replace('_', ' ')}: {payload}"
        self.log.append({"ts": stamp // MS, "source": name, "what": kind, "connection": self.conn.get((name, gen)), "detail": payload})
        if kind in ("connected", "closed"):
            for fn in self.watchers.get(name, ()):
                fn(kind, gen, payload, stamp)

    def round(self) -> int:
        """Hand over what is due and decide every second that is due. Returns the number of seconds decided."""
        now = self.clock.now_ns()
        if self.next_s is None:
            self.next_s = now // NS + 1
        self._take()
        done = 0
        while self.next_s * NS + self.grace_ns <= now:
            second, boundary = self.next_s, self.next_s * NS
            while self.held and self.held[0][0] <= boundary:
                self._route(heapq.heappop(self.held))
            for hook in self.before_tick:
                hook(second)
            now_ms = self.clock.now_ns() // MS
            if now_ms - second * 1000 > self.lag_ms:
                self.counts["late_seconds"] += 1
            self.run.tick(min(now_ms, second * 1000 + 999))      # a missed second is decided as itself; the session's clock shows it is late
            self.decided_ns, self.next_s = boundary, second + 1
            self.counts["seconds"] += 1
            done += 1
            self._mend()
        return done

    def _mend(self) -> None:
        """A break in Kalshi's numbering means messages were lost. Where a subscriber follows that source
        (`recovers`), it asks for fresh books on the same connection and ends it only if they do not all come
        (`roll.Subscriber`); the hub stays unhealthy until they have. Otherwise that connection is ended here, and the
        hub stays unhealthy until a book snapshot arrives on the next one. An error message that says the connection
        or a subscription broke (`PASSING_ERRORS`) ends the connection either way; any other error is a refused
        request, which a new connection would only repeat, so it is left to whoever sent the request."""
        broken, why = self.hub.gap_conn, "numbering broke"
        if broken is not None and any(number == broken and name in self.recovers for (name, _), number in self.conn.items()):
            broken = None                                # recovered in place by its subscriber, or ended by it
        if broken is None or broken in self._asked:
            e = self.hub.errors[-1] if self.hub.errors else None
            if e is None or e["code"] not in PASSING_ERRORS or e["conn"] != self.hub.kalshi_conn or e["conn"] in self._asked:
                return
            broken, why = e["conn"], f"error {e['code']} from the exchange"
        for (name, gen), number in list(self.conn.items()):
            if self.routes[name][0] == "kalshi" and number == broken:
                self._asked.add(broken)
                self.counts["reconnections_asked"] += 1
                asked = self.sources[name].drop(gen, f"{why}: reconnecting for a fresh snapshot")
                self.log.append({"ts": self.clock.now_ns() // MS, "source": name, "what": "dropped" if asked else "drop not needed",
                                 "connection": number, "detail": why})

    def screen(self, name: str, fn) -> None:
        """`fn(raw)` sees every message or answer of source `name` in that source's own thread, the moment it is
        received, before it enters the inbox: the text it returns (the same, or a part of it) goes on, and None
        discards it. Nothing else of the engine ever sees a discarded text, and it is neither recorded nor logged. A
        screen is a filter of what may be read (the 5 pm policy, `fivepm.py`). Set before the sources start."""
        self.sources[name].screen = fn

    def watch(self, name: str, fn) -> None:
        """`fn(kind, connection, payload, stamp)` for every "connected" and "closed" of source `name`, in stamp order with
        its messages. `connection` is the source's own count, the one `send` and `reconnect` take; `stamp` is the
        moment on the run's timeline (ns) at which the source's thread reported it."""
        self.watchers.setdefault(name, []).append(fn)

    def send(self, name: str, connection: int, text: str) -> bool:
        """Ask source `name` to send `text` on its connection number `connection` (False if that one is gone)."""
        return self.sources[name].send(connection, text)

    def reconnect(self, name: str, connection: int, why: str) -> bool:
        """For a handler that finds its own source's connection unusable (sources the hub does not follow)."""
        asked = self.sources[name].drop(connection, why)
        self.counts["reconnections_asked"] += 1
        self.log.append({"ts": self.clock.now_ns() // MS, "source": name, "what": "dropped" if asked else "drop not needed",
                         "connection": connection, "detail": why})
        return asked

    # ---- running -----------------------------------------------------------------------------------
    def start(self) -> None:
        if self.next_s is None:
            self.next_s = self.clock.now_ns() // NS + 1
        for src in self.sources.values():
            src.start()

    def stop(self, timeout: float = 5.0) -> None:
        for src in self.sources.values():
            src.stop()
        for src in self.sources.values():
            if src.is_alive():
                src.join(timeout)

    def run_forever(self, halt: threading.Event) -> None:
        """Until `halt` is set. An error from the run (a refused authorization, a closed market) ends the loop and is
        raised to the caller after the sources have been stopped."""
        self.start()
        try:
            while not halt.is_set():
                wait_ns = self.next_s * NS + self.grace_ns - self.clock.now_ns()
                if wait_ns > 0:
                    halt.wait(wait_ns / NS)
                else:
                    self.round()
        finally:
            self.stop()

    def report(self) -> dict:
        return dict(self.counts, messages_screened_out=sum(s.screened_out for s in self.sources.values()),
                    messages_lost_to_a_full_inbox={n: s.lost for n, s in self.sources.items() if s.lost}, inbox_bound=self.room.limit,
                    keepalive={n: dict(s.kept) for n, s in self.sources.items() if isinstance(s, Reader)},
                    worst_handoff_ms=self.worst_handoff_ns / MS, ended=dict(self.ended), connections=dict(self.hub.conn),
                    reconnections=dict(self.hub.reconnects), clock_stepped_ms=self.clock.stepped_ms(), numbering_breaks=len(self.hub.gaps),
                    events=list(self.log)[-50:])


# ---- slow inputs made from the streams (the replacements the handoff asks a live system to build) -------------
def minutes_from(hub, builder, store=None):
    """One-minute spot candles from Coinbase trades (`live.MinuteBuilder`), handed over at the second each minute ends.
    With a `store.MinuteStore` each is kept for later processes, and only a minute the record did not hold yet is
    handed on: the strategy keeps the first copy it was given, and so does the record."""
    def hook(second: int) -> None:
        rows = builder.finished(second)
        if rows and store is not None:
            rows = store.put(rows, "stream", second)
        if rows:
            hub.on_slow("minutes", second * 1000, rows=rows)
    return hook


class LadderFeed:
    """The handler of the hourly ladder's own connection. Its books are not the hub's concern, so the numbering of its
    messages is checked here. After a break every book it had built is discarded at once: until each strike's next
    snapshot it gives no quote, and the rule itself then gives no order ("no ladder value: no order"); a missing book
    is never an empty one. Where a subscriber follows the connection (`recovery`, the assembly's `roll.Subscriber`),
    that subscriber asks for fresh books on the same connection and ends it only if they do not all come (D5); the
    messages that follow the break are believed again, and each book returns with its snapshot. Without one, nothing
    more from that connection is believed and a new connection is asked for.

    An error message from the exchange that answers a command of the subscriber's (it carries the command's `id`) is
    the subscriber's to judge: a refused addition of a strike does not touch the books already held (D13). Any other
    error discards the connection's quotes. A new connection is asked for only where the error says the connection or
    a subscription broke (`PASSING_ERRORS`); after any other error the same request would be refused again, so the
    ladder stays without quotes until an operator acts.

    A connection that has ENDED tells nothing more either: what it had sent by then is applied, and from the moment
    it ended every book is unknown until a snapshot arrives on the next connection. A book last heard of on a dead
    connection is not a quote at a later minute's end, and is never handed to the rule as one.

    `heard_ns` is the stamp of the last message of a connection still believed: how fresh the ladder's connection was
    at a minute's end is counted from it (`ladder.Coverage`). A connection that dies without saying so is noticed only
    when the transport gives it up (`wsclient`: 30 s without a byte); a minute's end inside that silence is read from
    books that may have missed a change, and the comparison with published candles is what shows it."""

    def __init__(self, pump: Pump, name: str, quotes):
        self.pump, self.name, self.quotes = pump, name, quotes
        self.seq: dict[tuple[int, int], int] = {}
        self.bad: set[int] = set()
        self.breaks = 0
        self.ended = 0                                           # connections that ended with books still held
        self.errors: list[dict] = []
        self.heard_ns: int | None = None
        self.recovery = None                                     # the subscriber that recovers this connection in place, if any
        pump.watch(name, self.on_event)

    def on_event(self, kind: str, gen: int, payload, stamp: int | None = None) -> None:
        if kind != "closed":
            return
        number = self.pump.conn.get((self.name, gen), gen)
        if stamp is not None:
            self.quotes.advance(stamp)                           # what it had sent before it ended was received
        if self.quotes.conn in (None, number):
            self.ended += bool(self.quotes.books)
            self.quotes.held = [h for h in self.quotes.held if h[1] != number]
            self.quotes.reconnected(at_ns=stamp)
        self.bad.add(number)                                     # nothing that turns up from it afterwards is believed
        self.heard_ns = None

    def _distrust(self, conn: int, stamp: int) -> None:
        self.bad.add(conn)
        self.heard_ns = None
        self._forget(conn, stamp)

    def _forget(self, conn: int, stamp: int) -> None:
        """Every book of the connection is unknown from `stamp` until its next snapshot; nothing it sent before is applied."""
        self.quotes.held = [h for h in self.quotes.held if h[1] != conn]
        self.quotes.reconnected(at_ns=stamp)

    def __call__(self, raw: str, stamp: int, conn: int) -> None:
        if conn in self.bad:
            return
        self.heard_ns = stamp
        try:
            d = json.loads(raw)
        except ValueError:
            return
        if not isinstance(d, dict):
            return
        if d.get("type") == "error":
            m = d.get("msg") if isinstance(d.get("msg"), dict) else {}
            cmd = d.get("id") if isinstance(d.get("id"), int) and not isinstance(d.get("id"), bool) else None
            self.errors.append({"ts": stamp // MS, "connection": conn, "code": m.get("code"), "msg": str(m.get("msg"))[:200], "id": cmd})
            self.pump.log.append({"ts": stamp // MS, "source": self.name, "what": "error from the exchange", "connection": conn,
                                  "detail": f"code {m.get('code')}: {str(m.get('msg'))[:200]}" + ("" if cmd is None else f" (answer to command {cmd})")})
            if self.recovery is not None and cmd is not None and m.get("code") not in PASSING_ERRORS:
                return                                           # a refused command of the subscriber's: the books held are not touched
            self._distrust(conn, stamp)
            if m.get("code") in PASSING_ERRORS:
                self.pump.reconnect(self.name, conn, f"error {m.get('code')} from the exchange on the hourly ladder: reconnecting")
            return
        sid, seq = d.get("sid"), d.get("seq")
        if isinstance(sid, int) and isinstance(seq, int):
            last = self.seq.get((conn, sid))
            self.seq[(conn, sid)] = seq
            if last is not None and seq != last + 1:
                self.breaks += 1
                if self.recovery is None:
                    self._distrust(conn, stamp)
                    self.pump.reconnect(self.name, conn, "numbering broke on the hourly ladder: reconnecting for fresh snapshots")
                    return
                self._forget(conn, stamp)                        # the subscriber asks for fresh books on this connection
        self.quotes.hold(stamp, conn, raw)
