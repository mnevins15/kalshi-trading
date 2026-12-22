"""Research's Deribit day reader (S2), as an executable SPECIFICATION. Standard library only.

NOT AN ADAPTER. Nothing here opens a connection, names a host, or is called by any mode, command, service or startup
path. `read_day` is handed its `ask` (one request in, one answer out) by whoever calls it, and only the synthetic tests
(`tests/test_option_days.py`) call it. Deribit stays blocked (`strategy_a.sources.BLOCKED_HOSTS`) and the options input
stays unresolved (`docs/OPTIONS_ADAPTER_SPEC.md`, section 4). The point of this file is to close S2 (how research's
reader cut a day into requests) in a form that can be checked, so that a future, permitted adapter can be compared
with research's record request by request.

THE RULE, as research supplied it, sanitized, on 22 December 2026:

* Integer UTC milliseconds and inclusive windows [a, b]. A day is [start, start + 86,399,999].
* A page that says `has_more` is true is discarded, and its window is split at m = (a + b) // 2 into [a, m] and then
  [m + 1, b]. Only final pages are kept. If a window of a single millisecond still says `has_more`, the day is aborted
  and nothing of it is written.
* The next window begins at b + 1.
* A row stamped outside its window is rejected.
* Within a window, the last copy of each `trade_id` wins.
* The day is sorted by timestamp, `trade_seq` and `trade_id`. Distinct trades in the same millisecond are all kept.
* The reader accepts an empty answer, so an empty response alone establishes no coverage.
* The first window is 20 minutes long. After each window, the width is adapted toward 500 trades: it is multiplied
  by 500 / (the window's trades), with that factor held between 0.25 and 4 and the width between 1 minute and 6 hours.
* Requests ask for 1,000 trades a page, sorted ascending.
* Network errors, HTTP 429 and 5xx are tried again, seven attempts in all. The waits double from 0.5 s, are capped
  at 30 s, and are then jittered by 30 %. At least 0.25 s passes between the starts of two requests. Any other
  answer stops the day.

WHERE THE SUPPLIED TEXT LEAVES A CHOICE, this file states its reading (never a guess about research's record). These
readings stay PROVISIONAL until research supplies the exact reference semantics (owner, 22 December 2026); `PROVISIONAL`
below names each. The owner confirmed that a jitter factor range of 0.7 to 1.3 is consistent with the handoff. How the
factor is drawn from that range is not confirmed.

* "30 % jitter" is read as a factor drawn uniformly from 0.7 to 1.3, the form of the collector's reconnection jitter.
* For a window with no trade, 500 / 0 has no value. The factor's upper bound, 4, is used (500 / max(n, 1) gives the
  same).
* The new width is rounded down to a whole millisecond.
* "The window's trades" are the trades the window kept, after rejection and de-duplication.
* "Within a window" means the window as the day steps through it, across the final pages of its splits. A
  `trade_id` that turns up in two windows is kept in both, as the rule says, and counted.
* A row without a usable timestamp or `trade_id` is rejected, and counted with its reason.
* A 200 page that cannot be read (not JSON, no `result`, no list of trades, or a `has_more` that is not true or
  false) stops the day.
* `trade_id` is compared as the venue writes it (text).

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


# The readings above that stay provisional until research supplies the exact reference semantics.
PROVISIONAL = {
    "jitter sampling": "a factor drawn uniformly from [0.7, 1.3) with the caller's rand(), applied after the 30 s cap",
    "empty-window width": "a window that kept no trade widens by the factor's upper bound, 4",
    "rounding": "the new width is rounded down to a whole millisecond",
    "malformed rows": "a row without a usable timestamp or trade_id is rejected and counted; a 200 page that cannot be read stops the day",
    "de-duplication boundary": "the last copy of a trade_id wins within a window, across the final pages of its splits; "
                               "a trade_id in two windows is kept in both and counted",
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
    rejected: dict = field(default_factory=dict)         # reason -> rows
    copies_replaced: int = 0                             # a later copy of a trade_id within its window replaced an earlier one
    ids_in_more_than_one_window: int = 0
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
    """The wait after the `failed`-th failed attempt (1, 2, ...): 0.5 s doubling, capped at 30 s, then jittered."""
    base = min(WAIT_CAP_S, WAIT_FIRST_S * 2 ** (int(failed) - 1))
    return base * (JITTER[0] + (JITTER[1] - JITTER[0]) * rand())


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

    seen: set = set()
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
                ts = r.get("timestamp") if isinstance(r, dict) else None
                tid = r.get("trade_id") if isinstance(r, dict) else None
                if not isinstance(ts, int) or isinstance(ts, bool):
                    why = "no timestamp"
                elif not x <= ts <= y:
                    why = "outside its window"
                elif tid is None or tid == "":
                    why = "no trade_id"
                else:
                    if tid in kept:
                        day.copies_replaced += 1
                    kept[tid] = r                        # the last copy wins
                    continue
                day.rejected[why] = day.rejected.get(why, 0) + 1
        day.windows.append((a, b, len(kept)))
        for tid in kept:
            if tid in seen:
                day.ids_in_more_than_one_window += 1
            seen.add(tid)
        rows.extend(kept.values())
        width = next_width(width, len(kept))
        a = b + 1
    day.trades = sorted(rows, key=lambda r: (r["timestamp"], r.get("trade_seq") if isinstance(r.get("trade_seq"), int) else -1,
                                             str(r["trade_id"])))
    return day
