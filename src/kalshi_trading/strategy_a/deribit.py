"""The Deribit options adapter: BTC option trades from the venue's public stream and its public history, through the
live record's checks (`option_record.Record`), onto the one input path the frozen rule reads: `RawHub.on_slow(
"option_trades")`, then the strategy process (`worker.py`, op "option_trades") and `LiveChain.add_option_trades`.

DISABLED. `ENABLED` is False: a constant of this file, changed only by a reviewed change. No setting, flag or
variable of the process reads it. `www.deribit.com` stays in `sources.BLOCKED_HOSTS`, so `live.open_source` refuses it,
and `attach` and `opener` below refuse before anything else, for every observe, paper and pilot run. Two read-only
diagnostics may attach it, each under the options route's own gate in that lock's place, off by default
(`series.options_route_check`): `kt feed-check` with the route on, and `kt feed-check --options-health`, this adapter
alone (`modes/options_diagnostic.py`). The tests give it fake connections and a fake history (`tests/test_deribit.py`).
Nothing here has met the venue.

WHAT IT DOES, part by part.
* The stream: one WebSocket connection, subscribed to `CHANNEL` (trades.option.BTC.100ms, the owner's proposal) with a
  JSON-RPC heartbeat. Each notification's trades go to `Record.stream`, stamped on the run's timeline when the reader's
  thread read them (receipt). The stream is the earlier copy: it measures receipt and checks the history, and nothing
  it brings reaches the rule before the history holds it.
* The history (`public/get_last_trades_by_currency_and_time`), bounded: every read is cut into windows of at most
  an hour, each halved while the venue says it has more (research's split), at most `MAX_REQUESTS` requests a read,
  request starts at least 0.25 s apart, one attempt each, and the caller's `gate` (the release, read afresh) before
  every one. No window that touches the protected December 2026 window is ever asked. A failure is a fault of the
  record at once; the window is asked again later, no sooner than `REREAD_AFTER_MS`, waiting longer after each
  failure in a row, and nothing else is asked before that. What was read and is still open afterwards (an answer that is
  not clean, a trade of the stream that it does not hold) waits the same way, and only that: the next grid time's read
  and every other window are asked when they are due (`holds`). A rate limit (HTTP 429, or the venue's own error code
  or name for one, `rate_limited`, under any status) ends the history poller, as it does everywhere in this engine: the
  run is then unhealthy until a person restarts it. A planned read is asked once, however often the poller wakes.
* What an answer says: any `error` that is not null is an error, whatever stands beside it. No text of the venue goes
  into a fault, a reason or a report: the HTTP status and the error's number alone.
* Start-up: the stream is subscribed FIRST, so that what arrives during the load is held (pending in the record),
  then the history is read from the record's start (`lookback`: 24 hours before the first grid time served) to now,
  resuming from the record's edge after a failure; the record reconciles the overlap, and each execution is handed
  over once, whichever route brought it first. No value is served for a grid time whose widest window reaches
  before the record's start.
* Each grid time g: `POLL_LEAD_MS` before g, the history is asked for every trade stamped to g - 60 s. Once a clean
  answer covers that, the value at g reads exactly the trades the frozen code reads at g, all of them received by g.
* A reconnection alone is never enough: the stream may have missed trades stamped up to `STREAM_LAG_MS` before it
  ended and until it was subscribed again. That interval is read again from the history, and the input stays
  unhealthy until a clean answer received after the new subscription covers it. A stream message that cannot be read
  is treated the same way. A trade without a usable id is the record's (bounded re-read, or a fresh start).
* The stream-lag check is this engine's (`STREAM_LAG_MS`, PROVISIONAL), not the frozen rule's 60-second cutoff
  (`MARGIN_MS`, from e018/options.py). The cutoff decides which trades the value at g reads; the check decides how far
  back a lost connection may have lost trades. A screen trade that the stream brings later than `STREAM_LAG_MS` after
  its stamp shows that this guess was too short: it is counted, and every later recovery window reaches back at least
  as far as the longest such lag seen (`recovery_lag_ms`). A block trade published late (its original stamp and
  trade_seq, `block_delayed`) is expected, counted, and widens nothing: the frozen screen leaves it out.
* Completeness is never inferred from an unchanged answer. Reading a window again 30 s later and finding it unchanged
  proves nothing about a trade published later still; every later answer is compared with the record, and a screen
  trade it adds is a late trade (the record's rule), read only by later seconds.
* Expiries: the frozen code picks the two nearest expiries at least an hour after g that ever had a usable screen
  trade at or before g - 60 s (`Book.listed`), however long ago. A process holds only what it loaded. So the venue's
  instrument list is read once at start-up (for this check alone, never as an input), and an expiry it lists, with an
  instrument created before the record's start, that the record has not seen by g - 60 s and that is nearer than the
  second expiry the record would pick, is in doubt (`expiry_gap`): whether research's record lists it depends on
  trades older than the record. An expiry whose instruments were all created after the record's start cannot have
  traded before it, so the record settles it.
* The read-back, for an expiry in doubt and nothing else (`read_back_span`, `read_back_windows`): the same history
  method, backwards from the record's start in windows of at most an hour, down to the earliest creation of its
  instruments, never into or across the protected window, and stopping at the first window that holds one of its
  usable screen trades. Found: that one trade is handed over with the answer's receipt, so the chain's book lists the
  expiry as the frozen code's would (it is older than every fit window, and the chain keeps each expiry's first usable
  trade; it changes nothing else). Read back to its creation without one: the record settles it. Cut short by the
  protected window, or by the request ceiling: it stays in doubt, the input stays blocked, and the reason says which.
* One request ceiling for the whole warm-up (`MAX_REQUESTS`): every request before the input is first ready counts,
  whatever asked it (the start-up load, its splits, a read asked again after a failure, a recovery read overlapping
  the load, a read-back, the instrument list). Spent before the input is ready: blocked until a person restarts it.
  Request starts are at least 0.25 s apart, so 600 take at least 149.75 s (`MIN_WARMUP_S`); the input is ready when
  its health is first good, never after an elapsed time. After that, each read is bounded by the same ceiling.
* Hand-over: `Record.take()` gives each execution at most once, after a clean answer holds it, with the receipt of
  that answer. The rows go to the hub as the ten columns of `e018.options.COLS` (`sources.deribit_trade_row`), the venue's
  own iv and index price unaltered, block trades included (the frozen screen leaves them out). Exchange time (the
  trade's stamp) and local receipt (the stream's and the answer's) are kept apart; only the answer's receipt decides
  when the rule may read a trade. Nothing is ever decided again for a second already decided.
* Health (`health`, one of the hub's checks): the record's own, the stream's, the start-up's and the expiry check's.
  While any fails, every signal is blocked; S3 has no value, and the realized-variance value is never put in its place.
  No quote, mark price or vendor's volatility stands in for a trade's iv.

UNVERIFIED until observed. This build session cannot open the venue's documentation; what follows was read in search
excerpts of its public pages (22 December 2026 and 1 January 2027; docs/OPTIONS_ADAPTER_SPEC.md, section 5c). As this
file has it: the WebSocket and HTTP paths; the history method, its parameters, a count of at most 1,000, both bounds
inclusive, its order by trade id; the channel, its kinds and its raw (after a login only), 100ms and agg2 intervals;
the heartbeat's command, its interval from 10 to 300 s, its `test_request` and the answer to it; a trade's fields; the
instrument list's creation time in milliseconds; block_trade_id a text and block_rfq_id an integer, each there "when
the trade was part of one"; block_delayed the time a late Block RFQ trade is published, with its original stamp and
trade_seq. The excerpts do NOT state the unit of a trade's iv in words (their samples are in percent), what has_more
means, the HTTP status of a JSON-RPC error, or what the venue answers to a place it does not serve. An absent block id
is read as an on-screen trade, as the frozen code reads it. block_delayed is publication metadata: checked
(`option_record.invalid`), never compared. An empty page proves neither access nor its absence.

PROVISIONAL settings: `HEARTBEAT_S`, `POLL_LEAD_MS`, `SETTLE_MS`, `STREAM_LAG_MS`, `REREAD_AFTER_MS`, `MAX_REQUESTS`,
`MAX_WINDOW_MS`. The instrument list is read once: an expiry listed later was created after the record began.
"""
from __future__ import annotations

import json
import re
import time
from collections import deque

from .. import guards, option_record, permissions
from ..engine import Health
from ..exchange import RateLimited
from . import sources

ENABLED = False                       # a reviewed change sets it; nothing else reads or writes it

HOST = sources.SOURCES["deribit"]["host"]
WS_PATH = "/ws/api/v2"                                            # UNVERIFIED
HISTORY_METHOD = "public/get_last_trades_by_currency_and_time"   # research's method (P7 of OPS_HANDOFF_COMPARISON.md)
INSTRUMENTS_METHOD = "public/get_instruments"                    # UNVERIFIED: for the expiry check only
CHANNEL = "trades.option.BTC.100ms"
CURRENCY, KIND = "BTC", "option"
PAGE, SORTING = 1000, "asc"           # research's page and order

HEARTBEAT_S = 30                      # PROVISIONAL: the venue's JSON-RPC heartbeat, answered with public/test
POLL_LEAD_MS = 30_000                 # PROVISIONAL: the history to g - 60 s is asked this long before g
SETTLE_MS = 30_000                    # PROVISIONAL: no window is asked sooner than this after its end (the grid read's own margin:
                                      # g - 60 s asked at g - 30 s), so that the history has had as long to publish as the stream
STREAM_LAG_MS = 60_000                # PROVISIONAL, this engine's stream-lag check (not the frozen cutoff, MARGIN_MS): an ended
                                      # stream may have missed trades stamped this long before its end
REREAD_AFTER_MS = 15_000              # PROVISIONAL: a failed read is asked again no sooner than this, doubling to 5 minutes
REREAD_CAP_MS = 300_000
MAX_REQUESTS = 600                    # PROVISIONAL: the whole warm-up, and after it each read, makes at most this many requests
MAX_WINDOW_MS = 3_600_000             # PROVISIONAL: a read is cut into windows of at most an hour before any split
MIN_START_GAP_S = 0.25                # research's spacing of request starts
MIN_WARMUP_S = (MAX_REQUESTS - 1) * MIN_START_GAP_S   # 149.75 s: the least time the ceiling's requests take, first start to last
GATE_UNREAD = "not asked: this engine could not read its own permission"     # no fault of the venue's (`permissions.CannotTell`)

# Derived from the frozen code (e018/options.py; checked against its text by a private test): GRID_MS, MARGIN_MS,
# WINDOWS_MIN, AHEAD_MS. A value at grid time g serves the seconds [g, g + 5 min) and reads the usable screen trades
# stamped in (g - w, g - 60 s], w = 90 minutes, then 6 and 24 hours while too few are usable.
GRID_MS = 300_000
MARGIN_MS = 60_000
WINDOWS_MIN = (90, 360, 1440)
AHEAD_MS = 3_600_000
MS = 1_000_000


class AdapterDisabled(guards.IsolationError):
    """The adapter is disabled, or its host is blocked: nothing was opened or asked."""


def refuse_unless_enabled() -> None:
    if not ENABLED:
        raise AdapterDisabled("the Deribit adapter is disabled (deribit.ENABLED is False): the options input is unresolved "
                              "(docs/OPTIONS_ADAPTER_SPEC.md, section 4)")
    if HOST in sources.BLOCKED_HOSTS:
        raise AdapterDisabled(f"{HOST}: {sources.BLOCKED_HOSTS[HOST]}")


def opener(*args, **kwargs):
    """The stream's opener for a live run. Refused: there is none until the adapter is enabled by a reviewed change."""
    refuse_unless_enabled()
    raise AdapterDisabled("no network opener is built for Deribit: an enabling change adds it with its host")


# ------------------------------------------------------------------------------------------------ the lookback
def grid_of(second: int) -> int:
    """The grid time (ms) whose value a decision at `second` reads: the last multiple of five minutes at or before it
    (`e018.options.grid_of_seconds`)."""
    return int(second) // (GRID_MS // 1000) * GRID_MS


def lookback(first_decision_s: int) -> dict:
    """What a process must hold before its first decision at `first_decision_s`, from the frozen code: every trade
    stamped in (g - 24 h, g - 60 s] for the grid time g of that second (the widest fit window, closed 60 s before g), and
    for every expiry the frozen `Book.listed` would list at g, one usable screen trade of it stamped at or before
    g - 60 s, however old (`expiry_gap`). The live chain keeps 25 hours and each expiry's first usable trade."""
    g = grid_of(first_decision_s)
    return dict(grid_ms=g, first_ms=g - WINDOWS_MIN[-1] * 60_000 + 1, last_ms=g - MARGIN_MS,
                newest_trade_lag_ms=(int(first_decision_s) * 1000 - (g - MARGIN_MS)))


def available(trades, g_ms: int) -> list:
    """The trades the frozen code reads at grid time g: stamped at or before g - 60 s (and after g - 24 h)."""
    return [t for t in trades if g_ms - WINDOWS_MIN[-1] * 60_000 < t["timestamp"] <= g_ms - MARGIN_MS]


def first_grid(start_ms: int) -> int:
    """The first grid time whose widest window, (g - 24 h, g - 60 s], lies wholly within a record from `start_ms`."""
    lo = int(start_ms) + WINDOWS_MIN[-1] * 60_000 - 1
    return -(-lo // GRID_MS) * GRID_MS


def usable_screen(t: dict, expiry: int | None = None) -> int | None:
    """The stamp of `t` if the frozen `usable` screen keeps it (a screen trade with an iv, an index, a strike and a
    size, stamped before its expiry), of `expiry` where one is given; else None. Pure: the poller's thread calls it."""
    row = sources.deribit_trade_row(t) if isinstance(t, dict) and isinstance(t.get("timestamp"), int) else None
    if row is None or row[8] is not None or row[9] is not None:
        return None
    ts, iv, index, amount, strike, e = row[0], row[1], row[2], row[3], row[4], int(row[7])
    try:
        ok = iv > 0 and index > 0 and strike > 0 and amount > 0 and ts < e
    except TypeError:
        return None
    return ts if ok and (expiry is None or e == int(expiry)) else None


def expiry_gap(g_ms: int, listed: dict, held, start_ms: int, before: dict | None = None, *, seen: dict | None = None) -> list[int]:
    """Expiries (ms) the venue lists that could change which two expiries the frozen code picks at g, and that the
    record cannot settle: at least an hour after g, with an instrument created before the record's start (so it may
    have traded before it), no usable screen trade in the record stamped by g - 60 s, and nearer than the second
    expiry the record would pick. `listed` maps expiry -> earliest creation (ms) of its instruments; `held` is the
    record's trades; `before` what the read-back settled: expiry -> the stamp of a usable screen trade it found before
    the record (the frozen code lists the expiry), or None (none back to its creation: the record settles it). Empty
    when nothing is in doubt. `seen`, where given, stands for `held`: expiry -> its earliest usable screen trade."""
    before = before or {}
    if seen is None:
        seen = {}
        for t in held:
            ts = usable_screen(t)
            if ts is not None:
                expiry = int(sources.deribit_trade_row(t)[7])
                seen[expiry] = min(seen.get(expiry, ts), ts)
    else:
        seen = dict(seen)
    for expiry, ts in before.items():
        if ts is not None:
            seen[int(expiry)] = min(seen.get(int(expiry), ts), ts)
    seen = {e: ts for e, ts in seen.items() if ts <= g_ms - MARGIN_MS}
    picked = sorted(e for e in seen if e >= g_ms + AHEAD_MS)[:2]
    bound = picked[1] if len(picked) == 2 else float("inf")
    return sorted(e for e, made in listed.items() if e >= g_ms + AHEAD_MS and made < start_ms and e not in seen and e not in before
                  and e < bound)


def read_back_span(made_ms: int, start_ms: int) -> tuple:
    """((lo, hi), cut) for the read-back of an expiry whose first instrument was created at `made_ms`: the stamps
    before the record that could hold one of its trades, [made, start - 1], never into or across the protected window.
    `cut` is True when the protected window cut the span short (what lies before it is never read). ((None, None),
    True) when nothing before the record can be read at all."""
    lo, hi = int(made_ms), int(start_ms) - 1
    cut = False
    if lo <= hi and lo < guards.PROTECTED_END_MS and hi >= guards.PROTECTED_START_MS:
        cut = True
        if hi < guards.PROTECTED_END_MS:
            return (None, None), True
        lo = guards.PROTECTED_END_MS
    return (lo, hi), cut


def read_back_windows(lo: int, hi: int) -> list[tuple[int, int]]:
    """[lo, hi] as windows of at most `MAX_WINDOW_MS`, newest first."""
    out, b = [], int(hi)
    while b >= lo:
        a = max(int(lo), b - MAX_WINDOW_MS + 1)
        out.append((a, b))
        b = a - 1
    return out


# ------------------------------------------------------------------------------------------------ the history
def history_params(a: int, b: int) -> dict:
    return {"currency": CURRENCY, "kind": KIND, "start_timestamp": int(a), "end_timestamp": int(b), "count": PAGE, "sorting": SORTING}


RATE_LIMIT_CODES = (10028, 10066)     # too_many_requests, too_many_concurrent_requests (the venue's error list, in search excerpts)
RATE_LIMIT_NAMES = ("too_many_requests", "too_many_concurrent_requests")      # the same two, by name


class Unusable(ValueError):
    """An answer that cannot be used. Its text is this file's own, never the venue's: what was wrong, and at most a status and
    an error's number."""


def error_code(error) -> int | None:
    """The number of an answer's `error`, also when it is given as text or as a whole float; None when it names none."""
    code = error.get("code") if isinstance(error, dict) else error
    if isinstance(code, str) and re.fullmatch(r"\s*-?\d{1,6}\s*", code):
        code = int(code)
    if isinstance(code, float) and code.is_integer():
        code = int(code)
    return code if isinstance(code, int) and not isinstance(code, bool) and abs(code) < 1_000_000 else None


def rate_limited(error) -> bool:
    """Is an answer's `error` one of the venue's two documented rate limits, by its number or by its name?"""
    told = [error.get("code"), error.get("message")] if isinstance(error, dict) else [error]
    return error_code(error) in RATE_LIMIT_CODES or any(isinstance(t, str) and "_".join(re.split(r"[\s_-]+", t.strip().lower())) in RATE_LIMIT_NAMES
                                                        for t in told)


def _numbered(error) -> str:
    """An error, by its number alone: its text is the venue's, and stays out."""
    code = error_code(error)
    return f"error {code}" if code is not None else "no error named" if error is None else "an error without a number"


def _json(status: int, body, what: str):
    """The JSON of an answer that is neither a rate limit nor an error. Raises RateLimited for a rate limit: HTTP 429, or
    one of the venue's own errors for it under any HTTP status (the pages read do not say which status carries a
    JSON-RPC error). Raises `Unusable`, with the status and the error's number, for anything else that cannot be used."""
    try:
        d, readable = json.loads(body), True
    except (ValueError, TypeError, RecursionError):
        d, readable = None, False
    e = d.get("error") if isinstance(d, dict) else None
    said = "" if e is None else f" ({_numbered(e)})"
    if status == 429 or rate_limited(e):
        raise RateLimited(f"{what}: HTTP {status}{said}; the poller stops, as on every rate limit in this engine")
    if status != 200 or e is not None:
        raise Unusable(f"HTTP {status}{said}")
    if not readable:
        raise Unusable("a 200 answer that is not JSON")
    return d


def _page(status: int, body) -> tuple:
    """(trades, has_more) of a readable 200 page, or raises (`_json`; `Unusable` with what was wrong)."""
    d = _json(status, body, "options history")
    result = d.get("result") if isinstance(d, dict) else None
    trades = result.get("trades") if isinstance(result, dict) else None
    more = result.get("has_more") if isinstance(result, dict) else None
    if not isinstance(trades, list) or not isinstance(more, bool):
        raise Unusable("a 200 answer without a list of trades and a true or false has_more")
    return trades, more


def touches_protected(a: int, b: int) -> bool:
    return int(a) < guards.PROTECTED_END_MS and int(b) >= guards.PROTECTED_START_MS


_FAILED_STATUS = re.compile(r"\bHTTP (?:200 \((?:error -?\d+|an error without a number)|\d{3})\b")


class History:
    """One bounded read of the history, in the poller's thread. `ask(params) -> (status, body)` makes one request;
    `gate()` runs before each and refuses by raising (the release, read afresh: `guards.IsolationError`); `sleep` and
    `now` (seconds) are the caller's. A refusal and a rate limit (`RateLimited`) end the read and the poller; any other
    failure of a request (a network error, an exception of the transport, a status or body that cannot be used) fails
    the window. So does a gate that could not be read at that moment (`GATE_UNREAD`): nothing was asked."""

    def __init__(self, ask, gate, *, sleep=time.sleep, now=time.monotonic, max_requests: int = MAX_REQUESTS):
        self.ask, self.gate, self.sleep, self.now, self.max_requests = ask, gate, sleep, now, max_requests
        self.requests = 0
        self.splits = 0
        self.starts: list[float] = []                      # when each request started (the caller's clock)
        self._last = None

    def _one(self, params: dict):
        if touches_protected(params["start_timestamp"], params["end_timestamp"]):
            raise guards.IsolationError(f"options history: [{params['start_timestamp']}, {params['end_timestamp']}] touches the "
                                        "protected December 2026 window; nothing is asked")
        if self.requests >= self.max_requests:
            raise ValueError(f"more than {self.max_requests} requests in one read")
        if self._last is not None:
            gap = MIN_START_GAP_S - (self.now() - self._last)
            if gap > 0:
                self.sleep(gap)
        try:
            self.gate()
        except permissions.CannotTell:
            raise ValueError(GATE_UNREAD) from None
        self._last = self.now()
        self.starts.append(self._last)
        self.requests += 1
        try:
            status, body = self.ask(params)
        except permissions.CannotTell:                      # `ask` looks at the gate once more, right before it asks: counted, and not asked
            raise ValueError(GATE_UNREAD) from None
        except (guards.IsolationError, RateLimited):
            raise
        except Exception as e:                              # the request's outcome is unknown: the window is not confirmed
            raise ValueError(f"the request failed ({type(e).__name__})") from None
        return status, body

    def read(self, a: int, b: int, out: dict) -> None:
        """[a, b] (inclusive ms) as clean final pages, appended to out["answers"] as [x, y, trades], or a failure in
        out["failed"] as [x, y, why] for the first window that could not be read (the rest of [a, b] with it)."""
        if touches_protected(a, b):
            raise guards.IsolationError(f"options history: [{a}, {b}] touches the protected December 2026 window; nothing is asked")
        x = a
        while x <= b:
            y = min(x + MAX_WINDOW_MS - 1, b)
            todo = [(x, y)]
            while todo:
                lo, hi = todo.pop(0)
                try:
                    trades, more = _page(*self._one(history_params(lo, hi)))
                except ValueError as e:
                    out["failed"].append([lo, b, str(e)])
                    return
                if more:
                    if lo == hi:
                        out["failed"].append([lo, b, "a single millisecond has more trades than a page"])
                        return
                    m = (lo + hi) // 2
                    todo = [(lo, m), (m + 1, hi)] + todo
                    self.splits += 1
                    continue
                out["answers"].append([lo, hi, trades])
            x = y + 1


def instruments_params() -> dict:
    return {"currency": CURRENCY, "kind": KIND, "expired": "false"}     # UNVERIFIED


def listed_expiries(status: int, body) -> dict:
    """expiry (ms, as research derives it from the name) -> earliest creation (ms) of its instruments. Raises RateLimited
    for a rate limit, `Unusable` for an answer it cannot read. UNVERIFIED field names: instrument_name,
    creation_timestamp."""
    d = _json(status, body, "options instruments")
    rows = d.get("result") if isinstance(d, dict) else None
    if not isinstance(rows, list):
        raise Unusable("an instrument list that is not a list")
    out: dict = {}
    for r in rows:
        name, made = (r.get("instrument_name"), r.get("creation_timestamp")) if isinstance(r, dict) else (None, None)
        row = sources.deribit_trade_row({"instrument_name": name, "timestamp": 0}) if isinstance(name, str) else None
        if row is None or not isinstance(made, int) or isinstance(made, bool):
            raise Unusable("an instrument whose name or creation time cannot be read")
        e = int(row[7])
        out[e] = min(out.get(e, made), made)
    return out


# ------------------------------------------------------------------------------------------------ the adapter
class OptionFeed:
    """The adapter's state. Everything but the poller's `fetch` runs in the pump's thread; `fetch` (the history
    poller's thread) reads only `want`, a tuple that `plan` replaces and `on_answer` clears, and asks each planned read
    once (by its number), however often it wakes."""

    def __init__(self, hub, *, start_ms: int, clock_ms=None):
        guards.assert_ts_allowed(int(start_ms), "the start of the options record")
        self.hub, self.start_ms = hub, int(start_ms)
        self.record = option_record.Record(self.start_ms)
        self.clock_ms = clock_ms
        self.want: tuple | None = None                  # (number, purpose, ((a, b), ...), options) for the poller; None when nothing is asked
        self._number = 0
        self.bootstrapped = False
        self.conn: int | None = None                    # the stream's connection, while up
        self.subscribed_ms: int | None = None           # when its subscription was confirmed, while up
        self.refused: str | None = None                 # the venue refused the subscription
        self.gaps: list[list] = []                      # [lo, hi or None, the record's event at hi]: what the stream may have missed
        self.listed: dict | None = None                 # the instrument list's expiries -> earliest creation, read once
        self.failures = 0                               # reads in a row that failed
        self.retry_ms = 0                               # after a failed read, nothing is asked before this
        self.holds: dict = {}                           # (lo, hi), read and still open -> (times in a row, not asked again before this)
        self.send = None                                # (connection, text) -> bool: the pump's send to this source
        self._id = 0
        self._sub_ids: dict[int, int] = {}              # connection -> the id of its subscribe command
        self.lags_ms: deque = deque(maxlen=20_000)      # receipt - stamp of each stream trade (exchange time and receipt kept apart)
        self.screen_lag_max_ms = 0                      # the longest receipt - stamp of a screen trade on the stream
        self.before: dict = {}                          # expiry -> a usable screen trade's stamp before the record (listed), or None (none)
        self.in_doubt: dict = {}                        # expiry -> why its read-back cannot settle it: blocked for good
        self._seen: dict = {}                           # expiry -> its earliest usable screen trade handed over (what the chain lists from)
        self.ready_ms: int | None = None                # the first moment the input's health was good: never set by elapsed time
        self.spent: str | None = None                   # why the warm-up's requests ran out before it was ready
        self.failed_reads: dict[str, int] = {}          # failed reads by kind ("HTTP 403", "the request failed"): for reports only
        self.warmup = {"requests": 0, "by purpose": {}, "splits": 0, "reads asked again after a failure": 0,
                       "first request answered at": None, "ready at": None, "ceiling": MAX_REQUESTS,
                       "least time for the ceiling s": MIN_WARMUP_S}
        self.counts = {"stream batches": 0, "stream trades": 0, "heartbeats answered": 0, "unreadable stream messages": 0,
                       "stream batches refused for a protected stamp": 0, "notifications of another channel": 0,
                       "history reads": 0, "history reads failed": 0, "history requests": 0, "history splits": 0,
                       "trades handed over": 0, "screen trades later than the stream-lag check": 0,
                       "block trades published late (stream)": 0, "subscriptions refused": 0, "reconnections": 0,
                       "read-backs": 0, "read-backs failed": 0, "expiries read back: traded before the record": 0,
                       "expiries read back: none before the record": 0}
        hub.checks.append(self.health)
        hub.option_checks.append(self.health)

    # ------------------------------------------------------------------------------------------ the stream
    def _command(self, conn: int, method: str, params: dict) -> int:
        self._id += 1
        if self.send is not None:
            self.send(conn, json.dumps({"jsonrpc": "2.0", "id": self._id, "method": method, "params": params}, separators=(",", ":")))
        return self._id

    def on_connection(self, kind: str, gen: int, payload, stamp_ns: int) -> None:
        now = stamp_ns // MS
        if kind == "connected":
            self.conn, self.subscribed_ms = gen, None
            self._command(gen, "public/set_heartbeat", {"interval": HEARTBEAT_S})
            self._sub_ids[gen] = self._command(gen, "public/subscribe", {"channels": [CHANNEL]})
        elif kind == "closed":
            if self.subscribed_ms is not None:          # it was delivering: what it may have missed is read again
                self.gaps.append([max(self.start_ms, now - self.recovery_lag_ms()), None, None])
                self.counts["reconnections"] += 1
            self.conn, self.subscribed_ms = None, None

    def recovery_lag_ms(self) -> int:
        """How far back before a loss the stream may have lost trades: the stream-lag check, or the longest lag of a
        screen trade the stream has brought, whichever is longer."""
        return max(STREAM_LAG_MS, self.screen_lag_max_ms)

    def _doubt(self, now: int) -> None:
        """Trades of the last `recovery_lag_ms()` may have been lost on the stream: they are read again."""
        self.gaps.append([max(self.start_ms, now - self.recovery_lag_ms()), now, self.record.n])

    def on_stream(self, raw: str, stamp_ns: int, conn: int) -> None:
        now = stamp_ns // MS
        try:
            d = json.loads(raw)
            if not isinstance(d, dict):
                raise ValueError
        except (ValueError, RecursionError):
            self.counts["unreadable stream messages"] += 1
            self._doubt(now)
            return
        method = d.get("method")
        params = d.get("params") if isinstance(d.get("params"), dict) else {}
        if method == "subscription":
            if params.get("channel") != CHANNEL:
                self.counts["notifications of another channel"] += 1
                return
            rows = params.get("data")
            if not isinstance(rows, list):
                self.counts["unreadable stream messages"] += 1
                self._doubt(now)
                return
            try:
                self.record.stream(conn, rows, now)
            except guards.IsolationError:               # nothing of the batch was kept
                self.counts["stream batches refused for a protected stamp"] += 1
                self._doubt(now)
                return
            self.counts["stream batches"] += 1
            for r in rows:
                ts = r.get("timestamp") if isinstance(r, dict) else None
                if isinstance(ts, int) and not isinstance(ts, bool):
                    self.lags_ms.append(now - ts)
                    self.counts["stream trades"] += 1
                    if now - ts > STREAM_LAG_MS:            # this engine's stream-lag check, not the frozen cutoff
                        if option_record.is_block(r):
                            self.counts["block trades published late (stream)"] += 1
                        else:                               # a lost connection may lose trades this old: later recoveries reach back as far
                            self.counts["screen trades later than the stream-lag check"] += 1
                            self.screen_lag_max_ms = max(self.screen_lag_max_ms, now - ts)
            return
        if method == "heartbeat":
            if params.get("type") == "test_request":
                self._command(conn, "public/test", {})
                self.counts["heartbeats answered"] += 1
            return
        if d.get("id") is not None and d.get("id") == self._sub_ids.get(conn):
            result = d.get("result")
            if isinstance(result, list) and CHANNEL in result:
                self.subscribed_ms, self.refused = now, None
                for g in self.gaps:                     # the interval it may have missed now has an end
                    if g[1] is None:
                        g[1], g[2] = now, self.record.n
            else:
                self.refused = f"the venue did not subscribe {CHANNEL} ({_numbered(d.get('error'))})"
                self.counts["subscriptions refused"] += 1

    # ------------------------------------------------------------------------------------------ the history
    def _open_gaps(self) -> list:
        """The stream's gaps that no clean answer received after their end covers yet."""
        out = []
        for lo, hi, n in self.gaps:
            if hi is None or not option_record._covers(sorted((a, b) for a, b, m in self.record.clean if m > n), lo, hi):
                out.append((lo, hi, n))
        return out

    def _ask(self, purpose: str, windows, *, again: bool = False, **opts) -> bool:
        """Plans one read for the poller (`again`: of something read before and still open). During the warm-up its requests
        are bounded by what remains of the ceiling; nothing is planned once the warm-up's requests have run out."""
        limit = MAX_REQUESTS if self.ready_ms is not None else MAX_REQUESTS - self.warmup["requests"]
        if limit <= 0:
            self.spent = (f"the warm-up made its {MAX_REQUESTS} requests (the ceiling: every split, every read asked again and every "
                          "recovery or read-back counted) before the input was ready")
            return False
        if (self.failures or again) and self.ready_ms is None:
            self.warmup["reads asked again after a failure"] += 1
        self._number += 1
        self.want = (self._number, purpose, tuple(windows), dict(opts, max_requests=limit))
        return True

    def _read_back_next(self, now: int) -> bool:
        """Plans the read-back of the first expiry in doubt at this grid time or the next, if one can be read."""
        g = now // GRID_MS * GRID_MS
        for gg in (g, g + GRID_MS):
            for e in expiry_gap(gg, self.listed, (), self.start_ms, self.before, seen=self._seen):
                if e in self.in_doubt:
                    continue
                (lo, hi), cut = read_back_span(self.listed[e], self.start_ms)
                if lo is None:
                    self.in_doubt[e] = (f"expiry {e}: the record begins at the end of the protected window, so nothing before it can be read; "
                                        "whether research's record lists it depends on trades never read")
                    continue
                self.counts["read-backs"] += 1
                return self._ask("read-back", read_back_windows(lo, hi), expiry=e, lo=lo, made=self.listed[e], cut=cut)
        return False

    def plan(self, second: int) -> None:
        """What the history poller asks next (before each second, in the pump's thread). Nothing before the stream is
        subscribed; then the instrument list; then the start-up load; then the stream's gaps, the record's doubts and
        the next grid time, merged."""
        if self.want is not None or self.spent is not None:
            return
        now = int(second) * 1000
        if now < self.retry_ms or self.subscribed_ms is None:
            return
        if self.listed is None:
            self._ask("instruments", ())
            return
        first = self._unconfirmed()
        if not self.bootstrapped:
            if not self._held((first, first), now):
                self._ask("start-up", ((first, now - SETTLE_MS),), again=(first, first) in self.holds)
            return
        if self._read_back_next(now):
            return
        due = [(lo, hi) for lo, hi, _ in self._open_gaps() if hi is not None and now >= hi + SETTLE_MS]
        due += [(lo, hi) for lo, hi in self.record.to_reread() if hi <= now - SETTLE_MS]
        windows = [w for w in due if not self._held(w, now)]
        again = any(w in self.holds for w in windows)
        g = (now // GRID_MS + 1) * GRID_MS
        need = (g if now >= g - POLL_LEAD_MS else g - GRID_MS) - MARGIN_MS
        if first <= need and not self._held((first, first), now):
            windows.append((first, need))
            again = again or (first, first) in self.holds
        merged: list = []
        for lo, hi in sorted(windows):
            if merged and lo <= merged[-1][1] + 1:
                merged[-1] = (merged[-1][0], max(merged[-1][1], hi))
            else:
                merged.append((lo, hi))
        if merged:
            self._ask("read", merged, again=again)

    def _unconfirmed(self) -> int:
        """The first stamp from the record's start that no clean answer covers yet."""
        edge = self.record.edge()
        return self.start_ms if edge is None else edge + 1

    def _held(self, window: tuple, now: int) -> bool:
        """Was this window read and left open, and is its wait not over?"""
        return window in self.holds and now < self.holds[window][1]

    def _hold(self, asked, before: int, now: int) -> None:
        """What a read left open waits before it is asked again, longer each time in a row: the faults it was asked to clear or
        found itself (the record's events after `before`), the gaps it was asked to fill, and the first stamp still not
        confirmed. Each wait is that window's own. Everything else is asked when it is due, so one trade that the history
        does not show never holds up the next grid time's read."""
        first = self._unconfirmed()
        still_open = {(first, first): 0, **{(lo, hi): 0 for lo, hi, _ in self._open_gaps() if hi is not None}}
        still_open.update({(f.lo, f.hi): f.seen for f in self.record.open_faults() if not f.fresh_start and f.lo is not None})
        holds = {w: h for w, h in self.holds.items() if w in still_open}
        for (lo, hi), seen in still_open.items():
            if seen > before or any(a <= lo and hi <= b for a, b in asked):
                times = 1 + max((n for (a, b), (n, _) in self.holds.items() if a <= hi and lo <= b), default=0)
                holds[lo, hi] = (times, now + min(REREAD_CAP_MS, REREAD_AFTER_MS * 2 ** (times - 1)))
        self.holds = holds

    def fetch_with(self, ask, ask_instruments, gate, *, sleep=time.sleep, now=time.monotonic):
        """The poller's `fetch`: reads what `want` names and returns it as text for `on_answer`; "{}" when nothing new
        is asked. Runs in the poller's thread and touches nothing else of the adapter. `gate()` runs before every
        request."""
        served = [0]

        def fetch() -> str:
            want = self.want
            if want is None or want[0] == served[0]:
                return "{}"
            number, purpose, windows, opts = want
            served[0] = number
            out = {"number": number, "purpose": purpose, "asked": [list(w) for w in windows], "answers": [], "failed": [], "requests": 0,
                   "splits": 0}
            if purpose == "instruments":
                try:
                    gate()
                    out["requests"] = 1
                    status, body = ask_instruments(instruments_params())
                    out["listed"] = {str(k): v for k, v in listed_expiries(status, body).items()}
                except permissions.CannotTell:
                    out["failed"].append([None, None, f"{GATE_UNREAD} (the instrument list)"])
                except (guards.IsolationError, RateLimited):
                    raise
                except Exception as e:                      # a transport's text can hold the venue's words: its type alone
                    why = str(e) if isinstance(e, Unusable) else f"the request failed: {type(e).__name__}"
                    out["failed"].append([None, None, f"the instrument list ({why})"])
                return json.dumps(out)
            h = History(ask, gate, sleep=sleep, now=now, max_requests=opts["max_requests"])
            try:
                if purpose == "read-back":                  # newest window first; the first that holds a usable screen trade settles it
                    e = opts["expiry"]
                    out.update(expiry=e, lo=opts["lo"], made=opts["made"], cut=opts["cut"], complete=False)
                    for a, b in windows:
                        k = len(out["answers"])
                        h.read(a, b, out)
                        if out["failed"] or any(usable_screen(r, e) is not None for _x, _y, rows in out["answers"][k:] for r in rows):
                            break
                    else:
                        out["complete"] = True
                else:
                    for a, b in windows:
                        h.read(a, b, out)
                        if out["failed"]:
                            break
            finally:
                out["requests"], out["splits"] = h.requests, h.splits
            return json.dumps(out)
        return fetch

    def on_answer(self, raw: str, stamp_ns: int, number: int = 0) -> None:
        recv = stamp_ns // MS
        d = json.loads(raw)
        if not d:
            return
        if self.want is not None and self.want[0] == d.get("number"):
            self.want = None
        req = int(d.get("requests") or 0)
        self.counts["history requests"] += req
        self.counts["history splits"] += int(d.get("splits") or 0)
        if self.ready_ms is None:                       # the warm-up: every request counts against its one ceiling
            w = self.warmup
            w["requests"] += req
            w["by purpose"][d["purpose"]] = w["by purpose"].get(d["purpose"], 0) + req
            w["splits"] += int(d.get("splits") or 0)
            if w["first request answered at"] is None and req:
                w["first request answered at"] = recv
        if d["purpose"] == "read-back":
            self._read_back_answer(d, recv)
            if self.health(recv).ok:                    # the read-back can be the answer that shows the input ready
                self.hub.options_polled(recv)
            return
        if d["purpose"] == "instruments":
            if d["failed"]:
                self._note_failures(d["failed"])
                self._failed(recv)
            else:
                self.listed, self.failures = {int(k): v for k, v in d["listed"].items()}, 0
            return
        self.counts["history reads"] += 1
        before = self.record.n
        for a, b, rows in d["answers"]:
            try:
                self.record.answer(a, b, rows, recv)
            except guards.IsolationError:               # a row stamped in the protected window: nothing of it is kept
                self.record.failed(a, b, "an answer naming the protected window")
        for a, b, why in d["failed"]:
            self.record.failed(a, b, why)
        if d["failed"]:
            self._note_failures(d["failed"])
            self._failed(recv)
        else:
            self.failures = 0
        self._hold(d["asked"], before, recv)            # answered or not: what it left open waits on its own
        if d["purpose"] == "start-up" and not d["failed"]:
            edge = self.record.edge()
            if edge is not None and edge >= d["asked"][0][1]:
                self.bootstrapped = True
        self._hand_over(recv)

    def _read_back_answer(self, d: dict, recv: int) -> None:
        e = int(d["expiry"])
        bad = d["failed"][0][2] if d["failed"] else None
        for a, b, rows in d["answers"]:
            for r in rows:
                why = option_record.invalid(r)
                if why is None and not a <= r["timestamp"] <= b:
                    why = f"a row stamped {r['timestamp']}, outside its window [{a}, {b}]"
                if why is None and guards.PROTECTED_START_MS <= r["timestamp"] < guards.PROTECTED_END_MS:
                    why = "a row stamped inside the protected December 2026 window"
                if why is not None and bad is None:
                    bad = f"an invalid {why}" if not why.startswith("a row") else why
        if bad is not None:
            self.counts["read-backs failed"] += 1
            if bad.startswith("more than"):             # the ceiling: never read further
                self.in_doubt[e] = (f"expiry {e}: its read-back reached the request ceiling ({bad}) before it found a usable screen trade "
                                    "or the expiry's creation")
                return
            self._failed(recv)                          # asked again after the growing wait, counted against the warm-up's ceiling
            return
        found = [(ts, r) for _a, _b, rows in d["answers"] for r in rows for ts in (usable_screen(r, e),) if ts is not None]
        self.failures = 0
        if found:
            ts, r = max(found, key=lambda x: (x[0], x[1]["trade_seq"]))
            self.before[e] = ts
            self._seen[e] = min(self._seen.get(e, ts), ts)
            self.counts["expiries read back: traded before the record"] += 1
            self.counts["trades handed over"] += 1
            self.hub.on_slow("option_trades", recv, rows=[sources.deribit_trade_row(r)])
            return
        if not d.get("complete"):
            self.in_doubt[e] = f"expiry {e}: its read-back ended without settling it"
            return
        if d["cut"]:
            self.in_doubt[e] = (f"expiry {e}: its first instrument was created at {d['made']}, before the end of the protected window; it has "
                                f"no usable screen trade from {d['lo']} to the record's start, and what it had inside or before the window is "
                                "never read, so whether research's record lists it cannot be known")
            return
        self.before[e] = None                           # none back to its creation: the record settles it
        self.counts["expiries read back: none before the record"] += 1

    def _note_failures(self, failed) -> None:
        """Count each failed read by its kind, for reports alone (the feed check tells a venue's refusal, HTTP 401, 403
        or 451, from a fault): the HTTP status when the answer had one (with the error's code when that was 200), else the
        first words of the reason."""
        for _a, _b, why in failed:
            m = _FAILED_STATUS.search(str(why))
            kind = m.group(0) + (")" if "(" in m.group(0) else "") if m else str(why).split(" (")[0][:60]
            self.failed_reads[kind] = self.failed_reads.get(kind, 0) + 1

    def _failed(self, now: int) -> None:
        """A read that failed: nothing is asked for a while, longer each time in a row."""
        self.counts["history reads failed"] += 1
        self.failures += 1
        self.retry_ms = now + min(REREAD_CAP_MS, REREAD_AFTER_MS * 2 ** (self.failures - 1))

    def _hand_over(self, recv: int) -> None:
        got = self.record.take()
        rows = [sources.deribit_trade_row(r) for r, _ in got]
        for (r, _), row in zip(got, rows):
            ts = usable_screen(r)
            if ts is not None:
                self._seen[int(row[7])] = min(self._seen.get(int(row[7]), ts), ts)
        if rows:
            self.counts["trades handed over"] += len(rows)
            self.hub.on_slow("option_trades", recv, rows=rows)
        if self.health(recv).ok:
            self.hub.options_polled(recv)

    # ------------------------------------------------------------------------------------------ health
    def health(self, now_ms: int) -> Health:
        tail = "no signal is computed, and the realized-variance value is never used in its place"
        if self.spent is not None:
            return Health(False, f"options: {self.spent}; nothing more is asked until a person restarts it: {tail}")
        if self.refused is not None:
            return Health(False, f"options stream: {self.refused}: {tail}")
        if self.subscribed_ms is None:
            return Health(False, f"options stream: not subscribed: {tail}")
        if self.listed is None:
            return Health(False, f"options: the venue's instrument list has not been read, so no expiry can be checked: {tail}")
        if not self.bootstrapped:
            return Health(False, f"options: the start-up load from the history is not complete: {tail}")
        g = int(now_ms) // GRID_MS * GRID_MS
        if g < first_grid(self.start_ms):
            return Health(False, f"options: the record begins at {self.start_ms}; the value at grid time {g} may read trades from 24 hours "
                                 f"before it, so the first grid time it serves is {first_grid(self.start_ms)}: {tail}")
        gaps = self._open_gaps()
        if gaps:
            lo, hi, _ = gaps[0]
            to = "its new subscription" if hi is None else str(hi)
            return Health(False, f"options stream: trades stamped from {lo} to {to} may have been missed; a reconnection is not enough, "
                                 f"a clean history answer received after it must cover them: {tail}")
        h = self.record.health(now_ms)
        if not h.ok:
            return h
        missing = expiry_gap(g, self.listed, (), self.start_ms, self.before, seen=self._seen)
        if missing:
            e = missing[0]
            if e in self.in_doubt:
                return Health(False, f"options: {self.in_doubt[e]}: {tail}")
            return Health(False, f"options: expiry {e} was listed before the record began and has no trade in it by {g - MARGIN_MS}; "
                                 f"whether research's record lists it at {g} depends on older trades, which are being read back: {tail}")
        if self.ready_ms is None:
            self.ready_ms = int(now_ms)
            self.warmup["ready at"] = int(now_ms)
        return Health(True, "")

    def report(self) -> dict:
        lags = sorted(self.lags_ms)
        pick = (lambda q: lags[min(len(lags) - 1, int(q * len(lags)))]) if lags else (lambda q: None)
        return dict(self.counts, record=dict(self.record.counts), open_faults=[f.why for f in self.record.open_faults()][:5],
                    failed_reads=dict(self.failed_reads), refused=self.refused,
                    edge=self.record.edge(), bootstrapped=self.bootstrapped, ready_ms=self.ready_ms, warm_up=dict(self.warmup, spent=self.spent),
                    recovery_lag_ms=self.recovery_lag_ms(),
                    read_back=dict(before_the_record={str(k): v for k, v in self.before.items()}, in_doubt={str(k): v for k, v in self.in_doubt.items()}),
                    receipt_minus_stamp_ms=dict(
                        n=len(lags), median=pick(0.5), p99=pick(0.99), max=lags[-1] if lags else None))


def attach(pump, hub, *, opener, ask, ask_instruments, gate, start_ms: int, sleep=time.sleep, now=time.monotonic,
           interval_ms: int = 1_000, refuse=None) -> OptionFeed:
    """The adapter on a run's pump: its stream as a reader whose messages go to the adapter alone (not to the frozen
    passes), its history as a poller, its plan before every second. REFUSED while the adapter is disabled: nothing is
    attached, opened or asked. `refuse` is the feed check's own route check in place of that lock (`series.
    options_route_check`, given by `series.options_inputs` for a diagnostic run alone); it raises the same way."""
    (refuse or refuse_unless_enabled)()
    feed = OptionFeed(hub, start_ms=start_ms)
    pump.add_reader("deribit", opener, stream=None, handler=feed.on_stream, stale_after_ms=None, app_ping=None, reconnect_marker=None)
    pump.watch("deribit", feed.on_connection)
    feed.send = lambda conn, text: pump.send("deribit", conn, text)
    pump.add_poller("deribit_history", feed.fetch_with(ask, ask_instruments, gate, sleep=sleep, now=now), interval_ms, handler=feed.on_answer)
    pump.before_tick.append(feed.plan)
    return feed


# ------------------------------------------------------------------------------------------------ the Ohio check
OHIO_STATES = ("unreachable", "reachable", "restricted", "empty", "incomplete", "usable")
RESTRICTION_WORDS = ("forbidden", "not allowed", "restricted", "country", "region", "jurisdiction", "unauthorized", "not available")   # PROVISIONAL


def _error_of(body) -> str | None:
    try:
        e = json.loads(body).get("error")
    except (ValueError, TypeError, AttributeError, RecursionError):
        return None
    if e is None:
        return None
    return json.dumps(e)[:200] if not isinstance(e, str) else e[:200]


OHIO_KINDS = ("history", "live")


def ohio_verdict(obs: dict, kind: str = "live") -> tuple[str, str]:
    """The verdict of one of the two separate, read-only Ohio checks. NEITHER IS RUN, and each needs the owner's
    written permission first. The live kind now has its command, `kt feed-check --options-health`, which judges by its
    own finer outcomes (`modes/options_diagnostic.py`); nothing here makes the history kind's requests. Here
    "restricted" is ANY refusal, never a finding that the place was the reason.

    kind "history", the development-only check: the public history alone, for one past UTC day outside every
    protected window, read by the day reader's rule. It can show that the host answers the server and that the rows
    validate; it shows nothing about the stream, the record's completeness against research's, or permission, and
    nothing it reads is an input of the strategy or of any evaluation. Its `obs` has no stream fields; `covered` is
    whether every window of the day ended with has_more false (no window overflowed at one millisecond), and `day`
    the [first, last] millisecond read.

    kind "live", after the release: the stream and the history together. `obs` is what such a run observed from the
    server:

      {"connected": bool,                                   a TLS connection to the host, and an HTTP answer
       "history": [(status, body), ...],                    every answer to one recent window of at least an hour
       "subscribed": bool | None, "stream_error": str|None, the stream's subscription
       "record_faults": [str, ...], "covered": bool,        the live record over the run
       "lags_ms": [int, ...]}                               receipt - stamp of the stream's trades

    Exactly one state, the first that applies:
      unreachable  no connection, or no HTTP answer;
      restricted   HTTP 401, 403 or 451, an error answer whose text names a restriction (`RESTRICTION_WORDS`), or a
                   refused subscription;
      reachable    the host answered, but not with readable trade pages (another status, an error, a body that cannot
                   be read): the host is reachable, and nothing else is established;
      empty        only readable 200 pages, with no trade in the window: an empty answer shows that the host answered,
                   nothing about coverage or permission;
      incomplete   trades, but a fault of the record, an interval it did not cover, a stream that did not deliver, or
                   a stream trade later than 60 s;
      usable       none of these. A technical fact about one run, not a permission and not an acceptance (spec,
                   section 6). For the history kind: about one past day, for development only.

    The history kind's day must not touch the protected December 2026 window: a verdict is never given on one."""
    if kind not in OHIO_KINDS:
        raise ValueError(f"an Ohio check is {' or '.join(OHIO_KINDS)}, not {kind!r}")
    if kind == "history":
        day = obs.get("day")
        if (not isinstance(day, (list, tuple)) or len(day) != 2 or not all(isinstance(x, int) and not isinstance(x, bool) for x in day)
                or day[0] > day[1]):
            raise ValueError("the history check names the [first, last] millisecond it read")
        if day[0] < guards.PROTECTED_END_MS and day[1] >= guards.PROTECTED_START_MS:
            raise guards.IsolationError("the history check never reads a day of the protected December 2026 window")
    if not obs.get("connected"):
        return "unreachable", "no connection to the host, or no HTTP answer"
    pages = obs.get("history") or []
    for status, body in pages:
        err = _error_of(body)
        if status in (401, 403, 451) or (err and any(w in err.lower() for w in RESTRICTION_WORDS)):
            return "restricted", f"HTTP {status}" + (f": {err}" if err else "")
    if kind == "live" and (obs.get("stream_error") or obs.get("subscribed") is False):
        return "restricted", f"the stream's subscription was refused: {obs.get('stream_error')}"
    rows = 0
    for status, body in pages:
        if status != 200:
            return "reachable", f"HTTP {status}" + (f": {_error_of(body)}" if _error_of(body) else "") + "; nothing is established"
        try:
            rows += len(_page(200, body)[0])
        except (ValueError, RateLimited) as e:
            return "reachable", f"a 200 answer that cannot be read ({e}); nothing is established"
    if not pages:
        return "reachable", "no history page was read"
    if rows == 0:
        return "empty", "every answer was a readable HTTP 200 with no trade: that shows the host answered, nothing about coverage or permission"
    if obs.get("record_faults"):
        return "incomplete", f"the record found a fault: {obs['record_faults'][0]}"
    if kind == "history":
        if not obs.get("covered"):
            return "incomplete", "a window of the day did not end with has_more false: the day is not read"
        return "usable", ("the rows of one past day validated and every window of it ended: for development only; nothing "
                          "about the stream, completeness against research's record, or permission, and never a strategy input")
    if not obs.get("covered"):
        return "incomplete", "the history did not cover the run"
    lags = obs.get("lags_ms") or []
    if not lags:
        return "incomplete", "the stream delivered no trade while the history held some"
    if max(lags) > MARGIN_MS:
        return "incomplete", f"a stream trade arrived {max(lags)} ms after its stamp, later than the 60 s the rule assumes"
    return "usable", "the fields, the record, the coverage and the timing held over this run; not a permission"
