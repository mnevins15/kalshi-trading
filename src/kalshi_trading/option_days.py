"""Research's Deribit day reader (S2), as an executable SPECIFICATION. Standard library only.

NOT AN ADAPTER. Nothing here opens a connection, names a host, or is called by any mode, command, service or startup
path. `read_day` is handed its `ask` (one request in, one answer out) by whoever calls it, and only the synthetic tests
(`tests/test_option_days.py`) call it. Deribit stays blocked (`strategy_a.sources.BLOCKED_HOSTS`) and the options input
stays unresolved (`docs/OPTIONS_ADAPTER_SPEC.md`, section 4). The point of this file is to close S2 (how research's
reader cut a day into requests) in a form that can be checked, so that a future, permitted adapter can be compared
with research's record request by request.

THE RULE, as research first supplied it, sanitized, on 22 December 2026 (its row rule was later made exact: below):

* Integer UTC milliseconds and inclusive windows [a, b]. A day is [start, start + 86,399,999].
* A page that says `has_more` is true is discarded, and its window is split at m = (a + b) // 2 into [a, m] and then
  [m + 1, b]. Only final pages are kept. If a window of a single millisecond still says `has_more`, the day is aborted
  and nothing of it is written.
* The next window begins at b + 1.
* A row stamped outside its window is rejected (made exact below: it fails the day).
* Within a window, the last copy of each `trade_id` wins.
* The day is sorted by timestamp, `trade_seq` and `trade_id`. Distinct trades in the same millisecond are all kept.
* The reader accepts an empty answer, so an empty response alone establishes no coverage.
* The first window is 20 minutes long. After each window, the width is adapted toward 500 trades: it is multiplied
  by 500 / (the window's trades), with that factor held between 0.25 and 4 and the width between 1 minute and 6 hours.
* Requests ask for 1,000 trades a page, sorted ascending.
* Network errors, HTTP 429 and 5xx are tried again, seven attempts in all. The waits double from 0.5 s, are capped
  at 30 s, and are then jittered by 30 %. At least 0.25 s passes between the starts of two requests. Any other
  answer stops the day.

THE EXACT REFERENCE, as research supplied it on 22 December 2026 (a second, closer handoff), and as this file now
reproduces it. It replaces the earlier provisional readings:

* The span starts at 1,200,000 ms. b = min(a + span - 1, the day's last millisecond); the next window starts at b + 1.
  With n = max(the trades the window kept, 1), the next span is
  int(min(21,600,000, max(60,000, span * min(4.0, max(0.25, 500 / n))))): floating point, then truncated. An empty
  window and a window of one trade quadruple the span, up to the cap.
* A page with has_more true is discarded and its window split at mid = (a + b) // 2 into [a, mid] and then [mid + 1, b].
  A window of one millisecond that still has more fails the day.
* De-duplication is by the string of trade_id over the original window and its split halves, the later copy winning.
  There is no de-duplication across disjoint original windows, or across days.
* The day is sorted by timestamp, trade_seq, trade_id.
* Network errors, 429 and 5xx only: up to 7 attempts a page. After failed attempt k (from 1) the wait is
  min(30, 0.5 * 2 ** (k - 1)) * (0.7 + 0.6 * U) seconds, U a fresh random.random() draw. Request starts are at least
  0.25 s apart.
* Any other non-200 answer, an unreadable body, a row stamped outside its window, a missing, null or non-numeric
  timestamp, and a row without a trade_id field fail the day, and nothing of it is written.
* The reference accepts empty results.

TWO QUIRKS OF THE REFERENCE, reproduced here only so that research's record can be compared request by request, and
never inherited by the live record (`option_record.py` refuses both, and the tests show the difference):

* A trade_id that is present but null becomes the text "None" (and two such rows of one window are one trade).
* A missing trade_seq sorts as zero.

STILL THIS FILE'S READING where the supplied text says nothing (`PROVISIONAL`): what makes a body unreadable; that a
timestamp is "numeric" when it is a JSON number (a boolean is not); how a null (present) trade_seq sorts; that "out of
range" is outside the window of the page that returned the row.

KEPT APART FROM THE LIVE CHECKS. This file is the historical reference only. Whether a live record of trades can be
relied on is decided by `option_record.py`, which imports nothing from here. No reading here loosens a check there.

ADDED BY THIS ENGINE, not part of research's rule: a day inside the protected window (7 to 29 December 2026) is refused
before anything is asked (`guards.assert_ts_allowed`).

None of these changes which trades a day holds when the venue answers consistently, that is each trade once, with one
stamp. The windows only cut the day into requests, and the order of trades within a millisecond does not change the
frozen fit (a regression over the window's trades) or which expiries have traded.
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field

from . import guards

DAY_MS = 86_400_000
LAST_MS_OF_DAY = DAY_MS - 1                      # a day is [start, start + 86,399,999]
FIRST_WIDTH_MS = 20 * 60_000
TARGET_TRADES = 500
FACTOR_MIN, FACTOR_MAX = 0.25, 4.0
WIDTH_MIN_MS, WIDTH_MAX_MS = 60_000, 6 * 3_600_000
PAGE = 1000
SORTING = "asc"
ATTEMPTS = 7
WAIT_FIRST_S, WAIT_CAP_S = 0.5, 30.0
JITTER = (0.7, 1.3)
MIN_START_GAP_S = 0.25
# The request, as research's reader made it (OPS_HANDOFF_COMPARISON.md, P7). Its host is not named here.
METHOD = "public/get_last_trades_by_currency_and_time"
CURRENCY, KIND = "BTC", "option"


# What the supplied reference does not say, and this file reads (everything else above is research's own rule).
PROVISIONAL = {
    "unreadable body": "not JSON, no result object, trades not a list, or has_more not true or false: the day fails",
    "numeric timestamp": "a JSON number (an integer or a float, not a boolean); anything else fails the day",
    "null trade_seq": "a trade_seq that is present but null sorts as zero, like a missing one",
    "out of range": "a row stamped outside the window of the page that returned it (the split half asked, not only the "
                    "original window) fails the day",
}
# The reference's own quirks (research, 22 December 2026): reproduced here, refused by the live record.
QUIRKS = {
    "null trade_id": 'a trade_id present but null is the text "None"',
    "missing trade_seq": "a row without trade_seq sorts as zero",
}


class DayAborted(Exception):
    """The day is not written, not even in part. The text names the window and the reason."""


@dataclass
class Day:
    start_ms: int
    end_ms: int
    trades: list = field(default_factory=list)           # sorted by (timestamp, trade_seq, trade_id)
    windows: list = field(default_factory=list)          # (a, b, trades kept), in order: they meet exactly and cover the day
    requests: list = field(default_factory=list)         # every request: (a, b, attempt, outcome)
    pages_discarded: int = 0                             # pages that said has_more
    empty_windows: list = field(default_factory=list)    # final pages with no trade: (a, b). No coverage is established by them
    copies_replaced: int = 0                             # a later copy of a trade_id within its window replaced an earlier one
    ids_in_more_than_one_window: int = 0
    quirks: dict = field(default_factory=dict)           # rows on which a quirk of the reference decided (`QUIRKS`), counted
    coverage_established: bool = False                   # never by this reader alone: an empty answer is accepted

    def empty_ms(self) -> int:
        return sum(b - a + 1 for a, b in self.empty_windows)


def day_window(start_ms: int) -> tuple[int, int]:
    start_ms = int(start_ms)
    if start_ms % DAY_MS:
        raise ValueError("a day starts at 00:00:00.000 UTC")
    return start_ms, start_ms + LAST_MS_OF_DAY


def split(a: int, b: int) -> tuple[tuple[int, int], tuple[int, int]]:
    """[a, b] as [a, m] and [m + 1, b], m = (a + b) // 2. A single millisecond cannot be split."""
    a, b = int(a), int(b)
    if a >= b:
        raise ValueError("a window of one millisecond cannot be split")
    m = (a + b) // 2
    return (a, m), (m + 1, b)


def next_width(width_ms: int, kept: int) -> int:
    factor = min(FACTOR_MAX, max(FACTOR_MIN, TARGET_TRADES / max(int(kept), 1)))
    return int(min(WIDTH_MAX_MS, max(WIDTH_MIN_MS, int(width_ms) * factor)))


def request(a: int, b: int) -> dict:
    return {"currency": CURRENCY, "kind": KIND, "start_timestamp": int(a), "end_timestamp": int(b), "count": PAGE, "sorting": SORTING}


def retry_wait_s(failed: int, rand) -> float:
    """The wait after failed attempt `failed` (1, 2, ...), exactly as research wrote it:
    min(30, 0.5 * 2 ** (k - 1)) * (0.7 + 0.6 * U), U a fresh draw of `rand` (research: random.random())."""
    return min(30, 0.5 * 2 ** (int(failed) - 1)) * (0.7 + 0.6 * rand())


def _retryable(status: int) -> bool:
    return status == 429 or 500 <= status <= 599


def _page(body) -> tuple[list, bool] | None:
    try:
        d = json.loads(body)
    except (ValueError, TypeError, RecursionError):
        return None
    result = d.get("result") if isinstance(d, dict) else None
    trades = result.get("trades") if isinstance(result, dict) else None
    more = result.get("has_more") if isinstance(result, dict) else None
    if not isinstance(trades, list) or not isinstance(more, bool):
        return None
    return trades, more


def read_day(start_ms: int, ask, *, sleep, now, rand) -> Day:
    """One UTC day of BTC option trades by research's rule. `ask(params) -> (status, body)` makes one request (an
    OSError is a network error); `sleep(seconds)`, `now() -> seconds` and `rand() -> [0, 1)` are the caller's. Raises
    DayAborted, and returns nothing, when the day cannot be read whole."""
    a, end = day_window(start_ms)
    for t in (a, end):                                   # this engine's own rule, added to research's: never a day of the protected window
        guards.assert_ts_allowed(t, "an options history day")
    day = Day(a, end)
    last_start = [None]

    def one(x: int, y: int) -> tuple[list, bool]:
        for attempt in range(1, ATTEMPTS + 1):
            if last_start[0] is not None:
                gap = MIN_START_GAP_S - (now() - last_start[0])
                if gap > 0:
                    sleep(gap)
            last_start[0] = now()
            try:
                status, body = ask(request(x, y))
            except OSError as e:
                outcome, again = f"network error ({type(e).__name__})", True
            else:
                if status == 200:
                    page = _page(body)
                    if page is None:
                        day.requests.append((x, y, attempt, "HTTP 200, unreadable"))
                        raise DayAborted(f"[{x}, {y}]: a page that cannot be read; the day is not written")
                    day.requests.append((x, y, attempt, "has_more" if page[1] else f"final: {len(page[0])} row(s)"))
                    return page
                outcome, again = f"HTTP {status}", _retryable(status)
            day.requests.append((x, y, attempt, outcome))
            if not again:
                raise DayAborted(f"[{x}, {y}]: {outcome}; the pull stops and the day is not written")
            if attempt == ATTEMPTS:
                raise DayAborted(f"[{x}, {y}]: {ATTEMPTS} attempts failed (the last: {outcome}); the day is not written")
            sleep(retry_wait_s(attempt, rand))
        raise AssertionError("unreachable")

    seen: set = set()                                    # ids kept by earlier windows: counted, never removed (no de-duplication across windows)
    rows: list = []
    width = FIRST_WIDTH_MS
    while a <= end:
        b = min(a + width - 1, end)
        kept: dict = {}
        todo = [(a, b)]
        while todo:
            x, y = todo.pop(0)
            trades, more = one(x, y)
            if more:
                day.pages_discarded += 1
                if x == y:
                    raise DayAborted(f"[{x}, {y}]: a single millisecond still has more trades than a page; the day is not written")
                todo = list(split(x, y)) + todo          # [x, m] first, then [m + 1, y]
                continue
            if not trades:
                day.empty_windows.append((x, y))
            for r in trades:
                if not isinstance(r, dict):
                    raise DayAborted(f"[{x}, {y}]: a trade that is not an object; the day is not written")
                ts = r.get("timestamp")
                if not _number(ts):
                    raise DayAborted(f"[{x}, {y}]: a trade with a missing, null or non-numeric timestamp; the day is not written")
                if not x <= ts <= y:
                    raise DayAborted(f"[{x}, {y}]: a trade stamped {ts}, outside its window; the day is not written")
                if "trade_id" not in r:
                    raise DayAborted(f"[{x}, {y}]: a trade without a trade_id field; the day is not written")
                if r["trade_id"] is None:
                    day.quirks["null trade_id"] = day.quirks.get("null trade_id", 0) + 1
                if "trade_seq" not in r:
                    day.quirks["missing trade_seq"] = day.quirks.get("missing trade_seq", 0) + 1
                tid = str(r["trade_id"])                 # research's key: the text of the id ("None" for a null one)
                if tid in kept:
                    day.copies_replaced += 1
                kept[tid] = r                            # the later copy wins
        day.windows.append((a, b, len(kept)))
        for tid in kept:
            if tid in seen:
                day.ids_in_more_than_one_window += 1
            seen.add(tid)
        rows.extend(kept.values())
        width = next_width(width, len(kept))
        a = b + 1
    day.trades = sorted(rows, key=_order)
    return day


def _number(v) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def _order(r: dict) -> tuple:
    """Research's order: timestamp, trade_seq (a missing one as zero), the text of trade_id."""
    seq = r.get("trade_seq")
    return (r["timestamp"], 0 if seq is None else seq, str(r["trade_id"]))
