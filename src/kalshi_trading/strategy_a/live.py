"""Engine-side live plumbing for Strategy A: standard library only, exercised with recorded and synthetic messages.

  RawHub          receives raw messages from any transport, stamps them, numbers connections, tracks silence, breaks
                  in Kalshi's numbering and clock drift, and hands them to the existing `live_loop.LiveLoop` (which
                  keeps its release and parity gates).
  MinuteBuilder   one-minute spot candles from Coinbase trades (the handoff: "a live system builds minutes from
                  trades"), only for minutes of which every trade was provably received.
  HourlyQuotes    the hourly ladder's bid and ask at each minute end, read from its books (the handoff: "a live system
                  must read the hourly books itself at each minute end").
  BookMirror      the resting book of a market, rebuilt from the exchange's own messages, for the PAPER exchange only.
  safeguards      execution checks added on top of the frozen rule. They can only BLOCK a signal, never create or
                  change one, and every blocked signal is returned for the record.
  open_source     the only place a BTC data connection could be opened. Refuses unless the permissions its caller names
                  are in force (`permissions.require`), refuses Deribit outright, refuses under KT_OFFLINE.
  opener          `open_source` as a call for the thread that owns one source's connections (`pump.Reader`).
  candle_fetch    the only place the venue's candle history could be asked: one guarded GET per call, for a poller.
  listing_fetch   the only place a BTC listing could be asked of Kalshi: one guarded, read-only call, for a poller.
  ladder_candle_fetch  the only place the hourly ladder's published candles could be asked of Kalshi, for comparison.
"""
from __future__ import annotations

import json
import threading
from collections import deque
from dataclasses import replace
from datetime import datetime, timezone
from decimal import Decimal

from .. import guards, permissions
from ..engine import Health
from ..exchange import ExchangeError, RateLimited
from ..feeds import ClockDriftMonitor
from ..money import ONE
from . import sources, store

NS = 1_000_000_000
EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)
STREAMS = ("kalshi", "kalshi_rest", "coinbase", "kraken", "bitstamp")
# How long each stream may be silent before the feed counts as stale for EXECUTION. The frozen rule has its own
# freshness tests (5,000 ms: a venue leaves the flow, the index makes a second ineligible) and would go on with two
# fresh venues; the pilot is stricter and treats any silent stream as a fault. An execution safeguard, not the rule.
# `kalshi_index` is the index channel inside Kalshi's stream: books can go on arriving while the index has stopped (a
# subscription the key is not entitled to answers with an error and then sends nothing), so it has its own clock.
PILOT_SILENCE_MS = {"kalshi": 5_000, "kalshi_index": 5_000, "coinbase": 5_000, "kraken": 5_000, "bitstamp": 5_000}
INDEX_TYPE = "cfbenchmarks_value"


class SourceBlocked(guards.IsolationError):
    pass


def open_source(name: str, control_ledger, *, tickers=None, headers=None, connect=None, permits=()):
    """Open one WebSocket source and subscribe. Never called by tests, CI, replay, parity or any startup path. `permits`
    are the permissions the caller's activity needs (`permissions.USES`); with none named, only the release acknowledgment
    could open it."""
    if guards.offline():
        raise SourceBlocked("KT_OFFLINE=1: no data connection is opened")
    spec = sources.SOURCES[name]
    if spec["host"] in sources.BLOCKED_HOSTS:
        raise SourceBlocked(f"{name}: {sources.BLOCKED_HOSTS[spec['host']]}")
    permissions.require(control_ledger, permits)                 # raises NotReleased while the gate is closed
    if spec["transport"] != "websocket":
        raise SourceBlocked(f"{name} is polled over REST, not opened here")
    messages = [json.dumps(msg) for msg in sources.subscriptions(name, tickers=tickers)]    # before connecting: a bad request opens nothing
    if connect is None:
        from .wsclient import WsClient as connect
    ws = connect(spec["host"], spec["path"], headers=headers or {})
    for text in messages:
        ws.send_text(text)
    ws.subscribed = tuple(str(t) for t in (tickers or ()))       # the markets its opening subscription named
    return ws


def opener(name: str, control_path: str, *, tickers=None, headers=None, connect=None, check=None, permits=()):
    """`open_source` as a call without arguments, safe in any thread. The permissions are read afresh from the control
    ledger's FILE at every attempt (a ledger object belongs to the thread that made it, and a permission must be in
    force at the moment of each connection, not once at start). `headers` and `tickers` may be functions, called
    per attempt: a signed header is good for one attempt only. `check`, if given, runs first and refuses by raising
    (an authorization whose window is over)."""
    def open_():
        if check is not None:
            check()
        return permissions.read_file(control_path, lambda control: open_source(
            name, control, tickers=tickers() if callable(tickers) else tickers, headers=headers() if callable(headers) else headers,
            connect=connect, permits=permits))
    return open_


def gates_open(control_path: str, check=None, permits=()) -> permissions.Pass:
    """The gates every guarded read passes at EVERY call, before anything leaves this machine: not offline, the caller's
    authorization still open (`check` raises otherwise), and the permissions the caller names in force at this moment, read
    from the control ledger's file (`permissions.require`). Returns the pass: what the exchange client asks to be shown, and
    the closed intervals, of which nothing is asked for. A caller that waits between two requests asks it meanwhile too."""
    if guards.offline():
        raise SourceBlocked("KT_OFFLINE=1: no data request is made")
    if check is not None:
        check()
    return permissions.require_file(control_path, permits)


def https_get(host: str, path: str, timeout: float) -> tuple[int, bytes]:
    """One unauthenticated GET: one attempt, no redirect followed, at most 4 MB read. A 200 answer that ends before the length
    the server gave is `http.client.IncompleteRead`, as one cut off within its chunks is: a failed request, never a short
    answer. Any other status is returned with what came of its text, so that a rate limit or a refusal counts all the same."""
    import http.client
    conn = http.client.HTTPSConnection(host, timeout=timeout)
    try:
        conn.request("GET", path, headers={"Accept": "application/json", "User-Agent": "kt-engine"})
        resp = conn.getresponse()
        most = 4_000_000
        try:
            body = resp.read(most)
            if resp.length and len(body) < most:                          # `length`: what the server announced and did not send
                raise http.client.IncompleteRead(body, resp.length)
        except (http.client.IncompleteRead, OSError) as e:
            if resp.status == 200:
                raise
            body = getattr(e, "partial", b"")
        return resp.status, body
    finally:
        conn.close()


def _iso(s: int) -> str:
    return datetime.fromtimestamp(s, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def candle_fetch(control_path: str, want, *, earliest_s: int, get=https_get, check=None, timeout: float = 10.0, held=None, permits=(), steps_around=False):
    """`fetch()` for the poller of Coinbase's public one-minute candle history (`pump.Poller`). `want()` gives the
    minutes [a, b) the record lacks (`store.Backfill.request`) or None. The answer is the text
    `{"asked": [a, b], "candles": [[time, low, high, open, close, volume], ...]}`, or `{}` when nothing was wanted.

    Before any request, at every call: the gates of `gates_open`; whole minutes, at most `store.Backfill.CHUNK` of
    them; nothing before `earliest_s` (the owner's choice of where the history may begin); nothing inside the
    protected window, whatever was asked, nor inside a closed interval of the permissions in force. A rate limit ends
    the poller (`RateLimited`), as everywhere in this engine.
    With `held` (only the warm-up exception's own run passes one, `modes/backfill.py`): nothing but minutes it holds.
    With `steps_around` (a run, whose plan leaves a closed interval out from its next second on, `store.Backfill`): a range
    that touches one is answered as if nothing had been wanted, since the interval was named after the range was planned. A
    refusal would end this source for the rest of the run.

    The request names the range's first second and its LAST second: `end` is one second before `b`. Research's reader
    (operational handoff, coinbase.py `CoinbaseTape.candles`) named instead the START of the last minute wanted
    (`end` = b - 60), 290 minutes a request, and met no missing minute in 623,520: so the venue reads `end` as the last
    candle wanted, and under that reading both forms ask for the same candles. Read as the instant to stop before,
    this form still covers [a, b); and the instant `b` itself is never named, which matters where a range ends at the
    first instant of the protected window. NOT DEMONSTRATED: that the venue accepts an `end` that is not on a minute;
    a refusal would be loud (`ExchangeError`), never a silent gap. The range is one short of the venue's limit of 300,
    and whoever reads the answer keeps only [a, b), whatever comes back. NEVER SENT TO THE HOST by this engine.

    Raises what a poller or the history mode handles and nothing else: a refusal (`guards.IsolationError`),
    `RateLimited`, `ExchangeError` (a status other than 200, an answer that is cut short or is not a list) or OSError."""
    import http.client
    spec = sources.SOURCES["coinbase_candles"]

    def fetch() -> str:
        opened = gates_open(control_path, check, permits)
        asked = want()
        if asked is None:
            return "{}"
        a, b = int(asked[0]), int(asked[1])
        if a % 60 or b % 60 or not 0 < (b - a) // 60 <= store.Backfill.CHUNK:
            raise SourceBlocked(f"candles: [{a}, {b}) is not a range of 1 to {store.Backfill.CHUNK} whole minutes")
        if a < earliest_s:
            raise SourceBlocked("candles: the range begins before the history is allowed to begin")
        if opened.touches_closed(a, b):
            if steps_around:
                return "{}"
            raise SourceBlocked("candles: the range touches a closed interval on record; nothing is asked")
        if held is None and store.outside_window(a, b) != [(a, b)]:
            raise SourceBlocked("candles: the range touches the protected window; nothing is asked")
        if held is not None and held.parts(a, b) != [(a, b)]:
            raise SourceBlocked(f"candles: the range is not wholly among the minutes {held.name} holds; nothing is asked")
        try:
            status, body = get(spec["host"], f"{spec['path']}?granularity=60&start={_iso(a)}&end={_iso(b - 1)}", timeout)
        except http.client.HTTPException as e:                       # cut short, or not HTTP at all: a failed request like any other
            raise ExchangeError(f"candles: the answer could not be read ({type(e).__name__})") from e
        if status == 429:
            raise RateLimited("candles: rate limited")
        if status != 200:
            raise ExchangeError(f"candles: HTTP {status}")
        try:
            candles = json.loads(body)
        except (ValueError, RecursionError) as e:
            raise ExchangeError("candles: the answer is not JSON") from e
        if not isinstance(candles, list):
            raise ExchangeError("candles: the answer is not a list")
        return json.dumps({"asked": [a, b], "candles": candles}, separators=(",", ":"))
    return fetch


def _without_closed(text: str, over: list, *, ladder: bool) -> str:
    """A listing answer without what belongs to the closed intervals `over` ([a, b) in milliseconds, all of them past): of the
    15-minute series every market that was open in one, and every one that does not say when it opened; of the hourly ladder
    every strike that closed in one (a strike still open after it is a strike of now). Untouched when nothing is taken out."""
    from .roll import epoch_s
    try:
        d = json.loads(text)
        kept = []
        for m in d["markets"]:
            opened, closes = epoch_s(m.get("open_time")), epoch_s(m.get("close_time"))
            if closes is None:
                raise ValueError("a record without a readable close time")
            if ladder:
                inside = any(a < closes * 1000 <= b for a, b in over)
            else:
                inside = opened is None or any(opened * 1000 < b and a < closes * 1000 for a, b in over)
            if not inside:
                kept.append(m)
    except (ValueError, TypeError, KeyError, AttributeError, RecursionError) as e:
        raise ExchangeError("a listing answer could not be held against the closed intervals on record; it was discarded unread") from e
    return text if len(kept) == len(d["markets"]) else json.dumps(dict(d, markets=kept), separators=(",", ":"))


def listing_fetch(control_path: str, api, query, *, check=None, pages: bool = False, policy=None, permits=()):
    """`fetch()` for a poller of a Kalshi listing (`pump.Poller`): the 15-minute series, or the hourly ladder with
    `pages=True` (its listing may take several requests and must be whole, `roll.paged`). `api` is a read-only view of
    the exchange client (`modes.shadow.ReadOnlyApi`); `query()` gives the filters for this moment. The gates of
    `gates_open` are passed before every request, each page of a listing included, and the pass they give is shown to the
    client, which refuses a BTC listing without it.

    Under a permission, nothing that closed before it began is asked for, nor anything that closed before the end of a closed
    interval that has passed: the lower close-time bound is raised to that moment (`Pass.first_s`). What the answer still
    holds of such an interval is taken out before anything reads it (`_without_closed`).

    A lower close-time bound that reaches back into the protected window is moved to its end:
    a market that closed inside it is not asked for. An UPPER bound inside the window is never moved (moving it to
    the window's end would widen the request across the whole window): the request is refused. With the clock right,
    an upper bound is an hour or two after a moment after the release, so this happens only with a clock weeks
    wrong.

    With a `policy` (`fivepm.Policy`, always given by the series run): a listing of the hourly series is asked as
    several requests whose close-time bounds leave out every protected 5 pm instant, and every page is filtered the
    moment the client returns it, before anything else (the pager included) reads it: protected records are taken
    out, Strategy A's excluded 15-minute markets are taken out of its own series' listing, and an answer that cannot
    be told apart safely is discarded whole and counted as a failed read."""
    from . import roll
    floor_s = guards.PROTECTED_END_MS // 1000

    def screened(text: str, q: dict) -> str:
        if policy is None:
            return text
        out = policy.ladder_listing(text) if str(q.get("series_ticker")) == policy.ladder_series else policy.series_listing(text)
        if out is None:
            raise ExchangeError("5 pm policy: a listing answer could not be classified safely; it was discarded unread")
        return out

    def fetch() -> str:
        opened = [gates_open(control_path, check, permits)]
        q = dict(query())
        if not opened[0].released:
            q["min_close_ts"] = max(int(q.get("min_close_ts") or 0), opened[0].first_s())

        def page(one: dict) -> str:
            shown = opened.pop() if opened else gates_open(control_path, check, permits)     # every page is a request of its own
            text = screened(api.markets_text(one, control_ledger=shown), one)
            # An interval that ended before every close asked for (for the 15-minute series: a day before) has nothing in this answer.
            reach = (int(one.get("min_close_ts") or 0) - (0 if pages else 86_400)) * 1000
            over = [(a, b) for a, b in shown.over() if b >= reach]
            return _without_closed(text, over, ladder=pages) if over else text
        if q.get("max_close_ts") is not None and guards.is_protected_ts(int(q["max_close_ts"]) * 1000):
            raise guards.IsolationError("listing filter max_close_ts falls inside the protected window: moving it would "
                                        "widen the request across the window, so nothing is asked (is the clock right?)")
        if q.get("min_close_ts") is not None and guards.is_protected_ts(int(q["min_close_ts"]) * 1000):
            q["min_close_ts"] = floor_s
        asks = [q] if policy is None else policy.narrow(q)
        if not pages:
            if len(asks) != 1:
                raise ExchangeError("a one-page listing cannot be split around the protected instants")
            return page(asks[0])
        if len(asks) == 1:
            return roll.paged(page, asks[0])
        seen, out = set(), []
        for one in asks:
            for m in json.loads(roll.paged(page, one))["markets"]:
                if m.get("ticker") not in seen:
                    seen.add(m.get("ticker"))
                    out.append(m)
        return json.dumps({"markets": out}, separators=(",", ":"))
    return fetch


def ladder_candle_fetch(control_path: str, api, want, *, check=None, policy=None, permits=()):
    """`fetch()` for the poller of the hourly ladder's PUBLISHED candles (`pump.Poller`). `want()` gives what is due,
    {"market", "tickers", "start_ts", "end_ts", "round"} (`ladder.Backcheck.request`), or None. The answer is the text
    `{"asked": {...}, "answer": <the exchange's own JSON>}`, or `{}` when nothing was due. The gates of `gates_open`
    are passed at every call and the pass they give is shown to the client, which refuses the request
    without it, refuses a ticker or a minute of the protected window, and refuses a request beyond the documented
    limits. A range that touches a closed interval on record is answered as if nothing had been due: the interval was named
    after the range was planned, and the plan settles that market at its next second. A refusal would end this source for
    the rest of the run. These candles are for comparison with what this engine read from the books; they never reach the rule.
    NEVER SENT TO THE HOST by this engine."""
    def fetch() -> str:
        shown = gates_open(control_path, check, permits)
        asked = want()
        if asked is None:
            return "{}"
        if policy is not None and any(policy.names_protected(t) for t in asked["tickers"]):
            raise guards.IsolationError("5 pm policy: a protected strike's candles are never asked for")
        if shown.touches_closed(int(asked["start_ts"]) - 60, int(asked["end_ts"])):
            return "{}"
        text = api.candles_text(asked["tickers"], asked["start_ts"], asked["end_ts"], control_ledger=shown)
        try:
            answer = json.loads(text)
        except ValueError as e:
            raise ExchangeError("ladder candles: the answer is not JSON") from e
        if not isinstance(answer, dict):
            raise ExchangeError("ladder candles: the answer is not an object")
        return json.dumps({"asked": asked, "answer": answer}, separators=(",", ":"))
    return fetch


class BreakLatch:
    """Every end of a market-data connection, noted by the reader's own thread at the moment it saw it, before the
    pump hears of it (`pump.Reader`): a close for any reason but the run's own end, a failed or refused opening, a
    source that gave up. Never cleared. A market is judged on whether ANY break fell inside its life, however soon
    the connection was mended: the pilot's market run stops its sessions at its next second, and an order's last check
    (`modes/handoff.py`) refuses at once, whatever the ticks since have shown. Thread-safe; bounded (the most recent
    are kept, which are the ones a market still open can be judged on)."""

    KEEP = 20_000

    def __init__(self):
        self._lock = threading.Lock()
        self._breaks: deque = deque(maxlen=self.KEEP)
        self.count = 0
        self.listeners: list = []                     # each `break -> None`, told at once in the noting thread (`modes/evaluator.py`)

    def trip(self, source: str, stamp_ns: int, kind: str, why) -> None:
        b = {"source": source, "ts_ms": stamp_ns // 1_000_000, "kind": kind, "why": str(why)[:200]}
        with self._lock:
            self._breaks.append(b)
            self.count += 1
        for fn in list(self.listeners):
            try:
                fn(dict(b))
            except Exception:  # noqa: BLE001 - a listener must never stop a reader from noting a break
                pass

    def first_within(self, lo_ms: int, hi_ms: int) -> dict | None:
        """The first break noted from `lo_ms` (included) to `hi_ms` (excluded), or None."""
        with self._lock:
            hits = [b for b in self._breaks if lo_ms <= b["ts_ms"] < hi_ms]
        return dict(min(hits, key=lambda b: b["ts_ms"])) if hits else None

    def latest(self, source: str, before_ms: int) -> int | None:
        """The stamp (ms) of the latest break of `source` noted before `before_ms`, or None (`lookback.InputCoverage`)."""
        with self._lock:
            hits = [b["ts_ms"] for b in self._breaks if b["source"] == source and b["ts_ms"] < before_ms]
        return max(hits) if hits else None


class RawHub:
    """Stands where `feeds.Synchronizer` stands for `LiveLoop`: `drain()` and `status(now_ms)`."""

    # The clock offset is judged from order-book messages only: their `sending_ts_ms` is when the exchange sent them.
    # An index message is stamped with the index's own second and arrives later by design (300 ms in the handoff's
    # synthetic scenario). UNVERIFIED against the real host: shadow must measure what each stamp means.
    DRIFT_TYPES = ("orderbook_delta", "orderbook_snapshot")

    def __init__(self, *, max_silence_ms: dict | None = None, options_max_age_ms: int = 600_000, drift: ClockDriftMonitor | None = None,
                 options_required: bool = True):
        self.max_silence_ms = {"kalshi": 5_000, **(max_silence_ms or {})}
        self.options_max_age_ms = options_max_age_ms
        # False only for a run that records no decision at all (the observe phase of `modes/series.py`): there the
        # options input is known to be absent, and saying so every second would hide every other fault of the feed.
        self.options_required = options_required
        self.drift = drift or ClockDriftMonitor()
        self.queue: list[dict] = []
        self.last: dict[str, int] = {}
        self.conn: dict[str, int] = {}
        self.reconnects: dict[str, int] = {}
        self.last_recv_ns = 0
        self.options_ok_ms: int | None = None
        self.kalshi_seq: dict[tuple[int, int], int] = {}        # (connection, subscription) -> last number seen
        self.gaps: list[dict] = []                               # every break in Kalshi's numbering; never cleared
        self.gap_conn: int | None = None                         # the connection whose numbering broke, until recovery
        self.errors: list[dict] = []                             # every error message the exchange sent; never cleared
        self.error_conn: int | None = None                       # the connection that received the last one not accounted for
        self.accounted: set = set()                              # (connection, command id) of errors a subscriber has judged
        self.kalshi_conn: int | None = None                      # the connection of the latest Kalshi message
        self.checks: list = []                                   # further health tests, each `now_ms -> Health` (the connection runner's)
        self.option_checks: list = []                            # the options input's own tests (also in `checks`): `options_health`
        self.latch = BreakLatch()                                # every end of a market-data connection, noted at once by its reader

    def connected(self, stream: str) -> int:
        """A transport calls this for every new connection; the number travels with each message so that the frozen
        passes see the reconnection exactly as the research recorder's files showed it."""
        if stream in self.conn:
            self.reconnects[stream] = self.reconnects.get(stream, 0) + 1
        self.conn[stream] = self.conn.get(stream, 0) + 1
        return self.conn[stream]

    def on_raw(self, stream: str, raw: str, recv_ns: int, wall_ns: int | None = None, conn: int | None = None) -> None:
        if stream not in STREAMS:
            raise ValueError(f"unknown stream {stream!r}")
        recv_ns = max(recv_ns, self.last_recv_ns + 1)            # receipt stamps strictly increase: one timeline for every stream
        self.last_recv_ns = recv_ns
        wall_ns = recv_ns if wall_ns is None else wall_ns
        if sources.is_data(stream, raw):                         # a pong, a heartbeat or an answer never shows the data is current (D7)
            self.last[stream] = recv_ns // 1_000_000
        conn = conn if conn is not None else self.conn.get(stream, 1)
        self.queue.append({"source": stream, "raw": raw, "recv_ns": recv_ns, "wall_ns": wall_ns, "conn": conn,
                           "recv_ts": recv_ns // 1_000_000, "seq": None})
        if stream == "kalshi":
            self._kalshi(raw, recv_ns, wall_ns, conn)

    def _kalshi(self, raw: str, recv_ns: int, wall_ns: int, conn: int) -> None:
        """Continuity of Kalshi's numbering and the clock offset. The frozen passes read the raw text themselves and
        only COUNT a break in the numbering; for execution a break means messages were lost and the books are in
        doubt, so the feed is unhealthy from the break until either the connection's subscriber has received a fresh
        snapshot of every book in doubt on the same connection (`recovered`, D5) or a book snapshot arrives on a LATER
        connection. Every break stays in `gaps`, and the pilot stops on any of them inside a market's life whatever
        follows (`modes/pilot_run.py`): recovery mends the feed, never a stopped pilot."""
        try:
            d = json.loads(raw)
        except ValueError:
            return
        if not isinstance(d, dict):
            return
        kind, sid, seq, sent = d.get("type"), d.get("sid"), d.get("seq"), d.get("sending_ts_ms")
        self.kalshi_conn = conn
        if kind == INDEX_TYPE:
            self.last["kalshi_index"] = recv_ns // 1_000_000
        elif kind == "error":                                    # a command was refused: this connection is not what was asked for
            m = d.get("msg") if isinstance(d.get("msg"), dict) else {}
            cmd = d.get("id") if type(d.get("id")) is int else None
            self.errors.append({"recv_ms": recv_ns // 1_000_000, "conn": conn, "code": m.get("code"), "msg": str(m.get("msg"))[:200], "id": cmd})
            self.error_conn = conn
        if isinstance(sid, int) and isinstance(seq, int):
            last = self.kalshi_seq.get((conn, sid))
            if last is not None and seq != last + 1:
                self.gaps.append({"recv_ms": recv_ns // 1_000_000, "conn": conn, "sid": sid, "expected": last + 1, "got": seq})
                self.gap_conn = conn
            self.kalshi_seq[(conn, sid)] = seq
        if self.gap_conn is not None and kind == "orderbook_snapshot" and conn != self.gap_conn:
            self.gap_conn = None
        if sent and kind in self.DRIFT_TYPES:
            try:
                self.drift.observe(wall_ns // 1_000_000, int(sent))
            except (TypeError, ValueError):
                pass

    @staticmethod
    def gap_text(g: dict) -> str:
        return f"kalshi: numbering broke on subscription {g['sid']} (expected {g['expected']}, got {g['got']})"

    def _open_errors(self, conn: int | None) -> list[dict]:
        return [e for e in self.errors if e["conn"] == conn and (e["conn"], e.get("id")) not in self.accounted]

    def account(self, conn: int, cmd_id: int) -> None:
        """The subscriber that sent command `cmd_id` on connection `conn` has judged the error that answered it (a
        refused market it now reports itself while the market is wanted, D13; a refused request for fresh books, which
        ends the connection, D5). Only an error that answers one of its own commands can be accounted for: one without
        a command (the connection's own), or answering another command (the index), keeps the connection unhealthy."""
        self.accounted.add((conn, cmd_id))
        if self.error_conn == conn and not self._open_errors(conn):
            self.error_conn = None

    def recovered(self, conn: int, breaks_seen: int) -> bool:
        """The subscriber of connection `conn` has received a fresh snapshot of every book that the breaks in its
        numbering left in doubt, on that same connection (D5). Health returns only if the hub has counted no break on
        it that the subscriber has not seen."""
        if self.gap_conn != conn or sum(1 for g in self.gaps if g["conn"] == conn) > breaks_seen:
            return False
        self.gap_conn = None
        return True

    def on_slow(self, kind: str, recv_ms: int, **payload) -> None:
        """minutes | option_trades | ladder_listing | ladder_candles, with the second it was received."""
        if kind == "option_trades":
            self.options_ok_ms = recv_ms
        self.queue.append({"source": kind, "recv_ts": recv_ms, "seq": None, "received_s": -(-recv_ms // 1000), **payload})

    def options_polled(self, recv_ms: int) -> None:
        """A successful poll that returned no new trade still shows the input is current."""
        self.options_ok_ms = recv_ms

    def options_health(self, now: int) -> Health:
        """The options input alone, now: current, and each of its own checks good (the adapter's health: its record, its
        read-backs, its warm-up). What a hand-over to the pilot asks: readiness shown, never assumed from time."""
        if not self.options_required:
            return Health(True, "")
        return self._options_verdict(now)

    def options_judged(self, now: int) -> Health:
        """The options input's own verdict whatever this run asks of it: what the observe phase records second by second
        as evidence (`series.Watch`). The same verdict as `options_health` gives when the input is required, with one
        reason made plain: nothing attached (no adapter's check) and nothing ever shown is "not attached"."""
        if self.options_ok_ms is None and not self.option_checks:
            return Health(False, "options input: not attached to this run")
        return self._options_verdict(now)

    def _options_verdict(self, now: int) -> Health:
        if self.options_ok_ms is None:
            return Health(False, "options input: never shown ready")
        if now - self.options_ok_ms > self.options_max_age_ms:
            return Health(False, f"options input: last shown ready {now - self.options_ok_ms} ms ago")
        for check in self.option_checks:
            h = check(now)
            if not h.ok:
                return h
        return Health(True, "")

    def drain(self) -> list[dict]:
        out, self.queue = self.queue, []
        return out

    def status(self, now: int, without=()) -> Health:
        """Whether every input is current and unbroken now. `without`: sources that were never attached, whose absence
        is then no fault. Only the feed check names any (a set the owner granted in part, `modes/feed_check.py`), for its
        own result; the run's health, in every mode, is asked with none left out."""
        for stream, limit in self.max_silence_ms.items():
            if stream in without:
                continue
            last = self.last.get(stream)
            if last is None:
                return Health(False, f"{stream}: nothing received yet")
            if now - last > limit:
                return Health(False, f"{stream}: silent for {now - last} ms")
        if self.gap_conn is not None:
            return Health(False, self.gap_text(self.gaps[-1]) + "; waiting for fresh snapshots")
        if self.error_conn is not None and self.error_conn == self.kalshi_conn:
            e = (self._open_errors(self.error_conn) or self.errors)[-1]
            return Health(False, f"kalshi: the exchange answered a command with an error (code {e['code']}: {e['msg']})")
        if self.options_required and (self.options_ok_ms is None or now - self.options_ok_ms > self.options_max_age_ms):
            return Health(False, "options input not current: the model is not allowed to fall back silently to its realized-variance value")
        for check in self.checks:
            h = check(now)
            if not h.ok and not (without and h.reason.split(":", 1)[0] in without):      # a check names its source first
                return h
        return Health(True) if "kalshi" in without else self.drift.status()              # the offset is measured on Kalshi's stream


def venue_ns(text) -> int:
    """A venue's own time stamp (ISO 8601 with its zone) as whole nanoseconds, without passing through a float."""
    at = datetime.fromisoformat(str(text).replace("Z", "+00:00"))
    if at.tzinfo is None:
        raise ValueError("a time without a zone")
    since = at - EPOCH
    return (since.days * 86_400 + since.seconds) * NS + since.microseconds * 1000


class MinuteBuilder:
    """[t, low, high, open, close] of each finished minute, from Coinbase `match` messages, and ONLY of minutes this
    process can vouch for. The venue's own candle of a minute is made of every trade in it, so a minute is handed
    out only if

      * at least one trade fell in it (the venue's history has no candle for a minute without one, and nothing is
        carried forward into such a minute: the rule must see an empty row there, handoff STRATEGY.md 4.5);
      * every trade of it was received: an unbroken run of the venue's trade numbers that began before the minute
        did. A connection's first `last_match` is the trade before its subscription: it anchors the run and adds no
        price. After a reconnection the run goes on only if the numbers do;
      * the stream was still being heard when the minute was judged.

    A minute that fails any of these is not handed out and is left to the venue's candle history (`store.Backfill`),
    which is the input research used. Minutes are handed out at the second they end, from the trades received by
    then, as research took a candle to be known at its minute's end; a trade of a minute already judged is counted
    and the minute listed as in doubt, and so is the minute before a break found later.

    A trade is placed by the venue's own time. Messages without trade numbers (made-up records: the venue always
    sends them) can prove nothing, so there a new connection or a silence longer than `alive_s` is a break.

    REPLACEMENT of the research input (the venue's candle history). The handoff: "A live system builds minutes from
    trades and will differ in the same way" a later fetch of that history differs."""

    def __init__(self, *, alive_s: float = 5.0, max_skew_s: float = 120.0):
        self.alive_ns, self.skew_ns = int(alive_s * NS), int(max_skew_s * NS)
        self.open: dict[int, list] = {}                          # minute -> [low, high, open, close], not yet judged
        self.sent: deque = deque(maxlen=2880)                    # minutes handed out
        self.doubt: deque = deque(maxlen=500)                    # handed out, then put in doubt
        self.clean_from_ns: int | None = None                    # every trade since this instant is known
        self.last_id: int | None = None                          # the venue's number of the last trade seen
        self.last_trade_ns: int | None = None                    # and its time
        self.conn: int | None = None
        self.unproven = False                                    # a new connection has not yet shown that nothing was missed
        self.first_recv_ns: int | None = None
        self.last_recv_ns: int | None = None
        self.emitted_to: int | None = None                       # the next minute to judge
        self.counts = {"minutes_handed_out": 0, "minutes_not_vouched_for": 0, "minutes_without_a_trade": 0, "breaks": 0,
                       "late_trades": 0, "repeats": 0, "unreadable": 0, "minutes_put_in_doubt": 0}

    def _doubt(self, at_ns: int | None) -> None:
        minute = None if at_ns is None else at_ns // NS // 60 * 60
        if minute is not None and minute in self.sent and minute not in self.doubt:
            self.doubt.append(minute)
            self.counts["minutes_put_in_doubt"] += 1

    def _break(self, last_known_ns: int | None, now_ns: int) -> None:
        """Trades may be missing between the two instants. Minutes not yet judged that began at or before `now_ns`
        can no longer be vouched for; the minute of the last trade known, if already handed out, is in doubt."""
        self.counts["breaks"] += 1
        self.clean_from_ns = now_ns
        self._doubt(last_known_ns)

    def on_raw(self, raw: str, recv_ns: int, conn: int = 1) -> None:
        if self.first_recv_ns is None:
            self.first_recv_ns = recv_ns
        changed = self.conn is not None and conn != self.conn
        before, self.conn, self.last_recv_ns = self.last_recv_ns, conn, recv_ns
        if self.last_id is not None:
            self.unproven = self.unproven or changed             # the numbers will tell
        elif self.clean_from_ns is None:
            self.clean_from_ns = recv_ns                         # no numbers seen (yet): from the first message heard
        elif changed or recv_ns - before > self.alive_ns:
            self._break(before, recv_ns)
        if '"match"' not in raw and '"last_match"' not in raw:
            return
        try:
            d = json.loads(raw)
            if not isinstance(d, dict) or d.get("type") not in ("match", "last_match"):
                return
            kind, px = d["type"], float(d["price"])
            at = recv_ns if "time" not in d else venue_ns(d["time"])
            if not 0 < px < float("inf") or abs(at - recv_ns) > self.skew_ns:
                raise ValueError("a price or a time no trade can have")
            number = d.get("trade_id")
            if number is not None and (isinstance(number, bool) or not isinstance(number, int)):
                raise ValueError("a trade number that is not a number")
        except (ValueError, KeyError, TypeError, OverflowError):
            self.counts["unreadable"] += 1
            self._break(self.last_trade_ns, recv_ns)             # a trade was sent and could not be read
            return
        if number is None:
            if self.last_id is not None:                         # a numbered stream sent an unnumbered trade: nothing vouches for it
                self._break(self.last_trade_ns, max(at, recv_ns))
        elif self.last_id is None:
            self.clean_from_ns, self.last_id = at, number        # the anchor: every trade after this one will be seen
        elif number == self.last_id and kind == "last_match":
            self.unproven = False                                # the trade already known: nothing happened in between
            return
        elif number <= self.last_id:
            self.counts["repeats"] += 1
            return
        else:
            if number != self.last_id + 1:
                self._break(self.last_trade_ns, at)
            self.last_id, self.unproven = number, False
        self.last_trade_ns = at if self.last_trade_ns is None else max(self.last_trade_ns, at)
        if kind != "match":
            return
        minute = at // NS // 60 * 60
        if self.emitted_to is not None and minute < self.emitted_to:
            self.counts["late_trades"] += 1
            self._doubt(at)
            return
        c = self.open.get(minute)
        if c is None:
            self.open[minute] = [px, px, px, px]                 # low, high, open, close
        else:
            c[0], c[1], c[3] = min(c[0], px), max(c[1], px), px

    def finished(self, now_s: int) -> list[list]:
        """Candles of the minutes that ended at or before `now_s`, were not judged yet, and can be vouched for."""
        end = now_s // 60 * 60
        if self.emitted_to is None:
            if self.first_recv_ns is None:
                return []
            self.emitted_to = self.first_recv_ns // NS // 60 * 60    # the minute the stream began in: never whole
        heard = self.last_recv_ns is not None and now_s * NS - self.last_recv_ns <= self.alive_ns
        out = []
        while self.emitted_to < end:
            minute = self.emitted_to
            c = self.open.pop(minute, None)
            whole = heard and not self.unproven and self.clean_from_ns is not None and self.clean_from_ns < minute * NS
            if whole and c is not None:
                out.append([minute, c[0], c[1], c[2], c[3]])
                self.sent.append(minute)
                self.counts["minutes_handed_out"] += 1
            else:
                self.counts["minutes_without_a_trade" if whole else "minutes_not_vouched_for"] += 1
            self.emitted_to += 60
        return out

    def report(self) -> dict:
        return dict(self.counts, trade_numbers_seen=self.last_id is not None, waiting_for_proof_after_a_reconnection=self.unproven,
                    minutes_in_doubt=list(self.doubt)[-20:])


class BookMirror:
    """The resting bids of each market it follows, rebuilt from the exchange's snapshot and delta messages on the
    present connection. The frozen rule never reads this (it parses the raw messages itself). It exists so that a
    paper exchange, or the mock standing in for the real one in a rehearsal, can be shown the book an order would
    have met. Messages are held with their receipt stamps and applied only up to the instant asked for.

    A book is unknown from a new connection, or from a break in the numbering of ANY subscription of the connection,
    until its next snapshot: the frozen simulation's own rule (`replay/causal.py`: "A market's book is unknown from a
    reconnection or a gap in the numbering until its next snapshot"). After a break the engine asks for those
    snapshots on the same connection (`roll.Subscriber`, D5)."""

    CHECKS_NUMBERING = True                                      # False where the connection's own handler checks it first

    def __init__(self, tickers=None):
        self.tickers = None if tickers is None else set(tickers)
        self.books: dict[str, dict] = {}
        self.held: list[tuple[int, int, str]] = []
        self.conn: int | None = None
        self.now_ns = 0                                          # the receipt stamp of the message being applied
        self.seq: dict[int, int] = {}                            # subscription -> the last number applied on this connection
        self.breaks = 0

    def reconnected(self) -> None:
        self.books.clear()
        self.seq.clear()

    def hold(self, recv_ns: int, conn: int, raw: str) -> None:
        self.held.append((recv_ns, conn, raw))

    def advance(self, until_ns: int) -> None:
        """Apply every held message stamped at or before `until_ns`, in order."""
        n = 0
        for recv_ns, conn, raw in self.held:
            if recv_ns > until_ns:
                break
            self.now_ns = recv_ns
            if self.conn is not None and conn != self.conn:
                self.reconnected()                               # a new connection knows no book until its snapshot
            self.conn = conn
            self.on_raw(raw)
            n += 1
        del self.held[:n]

    def on_raw(self, raw: str):
        """Apply one snapshot or delta. Returns the message's `msg` when it set or changed a book that is followed,
        None otherwise (another kind of message, a market not followed, a delta for a book not known, a bad text)."""
        try:
            d = json.loads(raw, parse_float=str)
            sid, seq = d.get("sid"), d.get("seq")
            if self.CHECKS_NUMBERING and type(sid) is int and type(seq) is int:
                last = self.seq.get(sid)
                if last is not None and seq != last + 1:
                    self.breaks += 1
                    self.reconnected()                           # every book of the connection is unknown until its snapshot
                self.seq[sid] = seq
            m = d.get("msg") or {}
            ticker = m.get("market_ticker")
            if self.tickers is not None and ticker not in self.tickers:
                return None
            if d.get("type") == "orderbook_snapshot":
                self.books[ticker] = {side: {Decimal(str(p)): Decimal(str(q)) for p, q in (m.get(f"{side}_dollars_fp") or []) if Decimal(str(q)) > 0} for side in ("yes", "no")}
                return m
            if d.get("type") == "orderbook_delta" and ticker in self.books:
                level = self.books[ticker][m["side"]]
                p = Decimal(str(m["price_dollars"]))
                q = level.get(p, Decimal(0)) + Decimal(str(m["delta_fp"]))
                if q > 0:
                    level[p] = q
                else:
                    level.pop(p, None)
                return m
        except (ValueError, KeyError, TypeError, AttributeError, ArithmeticError):
            return None
        return None

    def asks(self, ticker: str, taken: dict | None = None):
        """([(price to buy YES, size)], [(price to buy NO, size)]) or None when the book is not known on this
        connection. A YES buyer meets the NO bids at one dollar less their price, and the reverse. `taken` maps
        (side bought, price paid) to contracts our own earlier paper orders already took from that level."""
        b = self.books.get(ticker)
        if b is None:
            return None
        out = []
        for side, other in (("yes", "no"), ("no", "yes")):
            levels = []
            for p, q in sorted(b[other].items(), reverse=True):
                q = q - (taken or {}).get((side, ONE - p), Decimal(0))
                if q > 0:
                    levels.append((ONE - p, q))
            out.append(levels)
        return out[0], out[1]


NO_BID, NO_ASK = "0.0000", "1.0000"      # how a side without a resting order is written: the way the exchange's candles show it
QUOTE_STATES = ("two-sided", "no bid", "no ask", "empty", "crossed")


def candle_row(ticker: str, end_s: int, bid: str, ask: str) -> dict:
    """A minute-end quote in the shape of the exchange's candle rows that the frozen `e016.relval.load_candles` reads."""
    return {"ticker": ticker, "end_period_ts": int(end_s), "volume_fp": "0.00", "yes_bid": {"close_dollars": bid}, "yes_ask": {"close_dollars": ask}}


class HourlyQuotes(BookMirror):
    """Best YES bid and ask (one dollar less the best NO bid) of each hourly strike at a minute's end, in the shape of
    the exchange's candle rows that `e021.ladder` reads. REPLACEMENT of the research input (public candles fetched
    later); equivalence is not verified, and `strategy_a/ladder.py` keeps what is needed to measure it.

    A side with no resting order is written the way research's candles showed it: a bid of 0.0000, an ask of 1.0000
    (STRATEGY.md 4.4: "A strike showing a bid of 0 and an ask of one dollar counts, with a mid of 50 cents"; the
    handoff's ladder fixture has both cases, and a strike at "0 bid, 1 cent ask" is read at half a cent). Kalshi's
    documentation does not say how a candle shows an empty side (asked 2026-12-21), so this is the handoff's word, and
    the first thing the comparison with published candles has to confirm. A strike whose book is NOT KNOWN on the
    present connection gives no row at all: that is not a quote, and it is never dressed up as one.

    Every change of a strike's best bid or ask is remembered for `TRAIL_KEEP_S` with the stamp of the message that
    made it, so that a later comparison can say when the book showed what a published candle shows."""

    TRAIL_KEEP_S = 150
    CHECKS_NUMBERING = False         # `pump.LadderFeed` checks the hourly connection's numbering before a message is held, and says so here

    def __init__(self, tickers=None):
        super().__init__(tickers)
        self.tops: dict[str, tuple] = {}                         # ticker -> (bid, ask) as last noted
        self.changes: deque = deque()                            # (stamp ns, ticker, bid or None, ask or None, the exchange's ms or None)

    def reconnected(self, at_ns: int | None = None) -> None:
        """Every book is unknown from here on; each strike's trail says so."""
        if at_ns is not None:
            self.now_ns = max(self.now_ns, at_ns)
        for ticker in self.tops:
            self.changes.append((self.now_ns, ticker, None, None, None))
        self.tops.clear()
        super().reconnected()

    def on_raw(self, raw: str):
        m = super().on_raw(raw)
        if m is None:
            return None
        ticker = m["market_ticker"]
        q = self.quote(ticker)
        if q is not None and self.tops.get(ticker) != q[:2]:
            self.tops[ticker] = q[:2]
            sent = m.get("ts_ms")
            self.changes.append((self.now_ns, ticker, q[0], q[1], int(sent) if isinstance(sent, (int, str)) and str(sent).isdigit() else None))
            floor = self.now_ns - self.TRAIL_KEEP_S * NS
            while self.changes and self.changes[0][0] < floor:
                self.changes.popleft()
        return m

    def quote(self, ticker: str) -> tuple[str, str, str] | None:
        """(bid, ask, state) of a strike whose book is known on the present connection; None when it is not known.
        `state` is one of `QUOTE_STATES`: "crossed" when the bid is not below the ask (the rule does not count it)."""
        b = self.books.get(ticker)
        if b is None:
            return None
        bid = max(b["yes"]) if b["yes"] else None
        ask = ONE - max(b["no"]) if b["no"] else None
        if bid is None or ask is None:
            state = "empty" if bid is None and ask is None else ("no bid" if bid is None else "no ask")
        else:
            state = "two-sided" if ask > bid else "crossed"
        return NO_BID if bid is None else f"{bid:.4f}", NO_ASK if ask is None else f"{ask:.4f}", state

    def minute_rows(self, end_s: int) -> list[dict]:
        return [candle_row(ticker, end_s, *self.quote(ticker)[:2]) for ticker in sorted(self.books)]


# The additional execution safeguards, by kind. PRELIMINARY ENGINEERING SETTINGS of this engine, not part of the rule:
# each can only block an order of the capped pilot and of its paper twin; every block is recorded with its kind, and
# its effect is reported apart from the caps' (`measure.by_cause`). None of them reaches the frozen ledger, which is
# computed on the rule's own orders before any safeguard, and none of them reaches a registered test.
SAFEGUARD_KINDS = {"feed": "unhealthy feed", "late": "decided too long after its second", "open": "market not seen from its open",
                   "hole": "hole in Kalshi's stream", "ladder": "hourly ladder not read whole",
                   "young": "hourly ladder held a strike in its first minute"}


def safeguards(d, *, now_ms: int, health: Health, max_decision_lag_ms: int = 300):
    """Additional execution safeguards on one decision. Returns (decision, blocked): `decision` is `d` itself when it
    asks for nothing or passes; otherwise the same decision with the order removed and the reason in `skip`, and
    `blocked` describes what was blocked, for the record. The frozen rule's own numbers are never altered."""
    if d.skip is not None:
        return d, None
    f = d.features
    kind = why = None
    if not health.ok:
        kind, why = "feed", health.reason
    elif now_ms - d.ts > max_decision_lag_ms:
        kind, why = "late", f"decided {now_ms - d.ts} ms after its second"
    elif f.get("seen_from_open") is False:
        kind, why = "open", "the market was not observed from its open (research took only markets seen whole)"
    elif f.get("kalshi_hole_in_market"):
        kind, why = "hole", "Kalshi's stream was silent for more than an hour inside this market's life (research wrote no rows across such a hole)"
    if why is None:
        return d, None
    blocked = {"ts": d.ts, "ticker": d.ticker, "side": d.side, "limit": str(d.limit), "count": str(d.count), "why": why, "kind": SAFEGUARD_KINDS[kind]}
    return replace(d, skip=f"safeguard: {why}", side=None, count=None, limit=None), blocked
