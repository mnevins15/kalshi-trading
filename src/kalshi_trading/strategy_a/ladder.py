"""The hourly ladder, accounted for. Standard library only; nothing in this module prices anything or decides an order.

The rule reads, for a 15-minute market with strike K, "the ten strikes of the hourly event nearest K, the five at or
below K and the five above it, among the strikes already open at the minute that is read" (frozen `e021/ladder.py`),
at the close of the last whole minute that had ended by the decision. Research had the exchange's published candles
for every strike, fetched a day or more later. A live engine has only the books it subscribed to, read at the
minute's last instant from what it had RECEIVED by then (`live.HourlyQuotes`). This module keeps the account the
frozen code cannot keep:

  hour_ladder, window   the rule's choice of event and of strikes, restated for ACCOUNTING only. The value and the gap
                        are always the frozen code's, computed from the rows it is handed; the restatement is compared
                        with the frozen functions in the tests.
  Coverage              at each minute's end, what was known of every book; for each market and minute, whether every
                        strike the rule was about to read was known ("whole") and, if not, which were not and why.
  Reader                the connection runner's hook: books advanced to each second, the minute-end rows handed to the
                        rule, the record kept.
  QuoteStore            on disk, for later: the quotes read, the changes of each strike's best bid and ask around each
                        minute end, the rule's window per market and minute, each second's inputs, and the candles the
                        exchange published afterwards. A record for measurement, not a ledger.
  Backcheck             which published candles to ask for and when: a market's strikes shortly after its close, and
                        once more an hour later (are candles revised?).
  reconcile             live quotes against published candles: how often they differ, by the state of the book and by
                        the strike's distance from K, by how much, and when the live book showed what the candle shows.
  export                what the strategy environment needs to recompute the ladder's value, the rule's decisions and
                        their modelled edge from the published candles in place of the live rows (`ladder_study.py`).

A read that is not whole is never repaired, padded or guessed: the rows handed to the rule are exactly the books that
were known, the rule's own numbers are left as they are, and an order decided on such a read is blocked and recorded
(`modes/series.py`). Nothing stamped inside the protected window is stored or asked for.

TWO CONVENTIONS OF THIS ENGINE, NEITHER VERIFIED AGAINST THE EXCHANGE (its documentation says nothing on either; the
comparison with published candles after release is what settles them, `reconcile`):
  an empty side    A book side with no order is written as the candles of the handoff's fixtures write it: no bid is
                   0.0000, no ask is 1.0000 (`live.HourlyQuotes.quote`). Such a strike counts in the rule's curve.
  a first minute   A strike's row is handed to the rule for a minute end only when the strike had been open for that
                   whole minute (`FIRST_MINUTE_S`). Whether the exchange publishes a candle for the minute in which a
                   strike opened is not known. If it does not, research had no row there and neither has the rule
                   here; if it does, the rule here lacks a row research had. Where every strike of the window is in
                   its first minute (an event that has just opened) the rule then has no ladder value and gives no
                   order. Where only some are, the value is interpolated over the others and may differ from the one
                   research's data gave, so an order decided on such a read is blocked and recorded (`Coverage.block`).
                   The quote is kept on record either way, and the comparison counts what the exchange published.
"""
from __future__ import annotations

import bisect
import json
import os
import sqlite3
from decimal import Decimal, InvalidOperation

from .. import fivepm, guards
from . import live, roll

NS, MS = 1_000_000_000, 1_000_000
HALF = 5                                    # frozen e021.ladder.HALF, restated; compared with the frozen code in the tests
TRAIL_BEFORE_S, TRAIL_AFTER_S = 30, 30      # changes of the best bid and ask kept around each minute end (the widest delay studied is 30 s)
TRAIL_MOST = 96                             # changes kept per strike and minute: the 48 nearest before the end and the 48 after it
FIRST_ASK_S, SECOND_ASK_S = 120, 3600       # published candles are asked for this long after a market's close, and once more
GIVE_UP_S = 6 * 3600                        # a request not answered by then is dropped (the candles move to the historical API)
KEEP_DAYS = 21
REFUSED_HERE = "refused by the exchange on this connection"   # why a strike of the rule's window has no row (D13)
MINUTES_KEPT = 8                            # minute ends remembered in memory
FIRST_MINUTE_S = 60                         # a strike's row is handed over only once it has been open this long at the minute's end
# What is kept of each second's row: enough for the frozen `features` and `decision.trace` to be run again on other candles.
SECOND_KEYS = ("second", "mid", "strike_from_the_frame", "hourly_close_s", "minute_read_end_s", "minutes_between_settlements", "has_ladder",
               "ladder_value", "ladder_gap", "eligible", "yes_bid_px", "no_bid_px", "S3", "S3_took_the_realized_value", "flow_30", "side",
               "limit_px", "quantity", "reason")
NOT_DEFINED = "two events of the ladder close at the same instant and opened at the same instant: the hour's ladder is not defined"
NO_READ = "no read was made at this minute's end (the engine was not running then, or the ladder's connection was not attached yet)"


# ------------------------------------------------------------------------------------------- the rule's window, restated
def listing_problem(strikes: dict) -> str | None:
    """The frozen `listing_table` refuses a listing in which two events close at one instant and opened at one instant;
    the strategy process then keeps the listing it had before. What the rule reads in that state the engine cannot
    know, so no read counts as whole while the listing is like that."""
    opened: dict = {}
    for m in strikes.values():
        key = (m["close_s"], m["event"])
        opened[key] = min(opened.get(key, m["open_s"]), m["open_s"])
    by_close: dict = {}
    for (close_s, _), first in opened.items():
        by_close.setdefault(close_s, []).append(first)
    for firsts in by_close.values():
        if firsts.count(max(firsts)) > 1:
            return NOT_DEFINED
    return None


def hour_ladder(strikes: dict, close_s: int) -> tuple[str | None, list[tuple[float, str, int]]]:
    """(event, [(strike, ticker, open second)] by ascending strike) of the hour's ladder, as the frozen `listing_table`
    and `by_close` choose it: the event closing at `close_s`; of two, the one whose strikes were listed last.
    `strikes` is `roll.Ladder.strikes`. (None, []) when the listing shows no event closing then."""
    by_event: dict = {}
    for ticker, m in strikes.items():
        if m["close_s"] == close_s:
            by_event.setdefault(m["event"], []).append((m["strike"], ticker, m["open_s"]))
    if not by_event:
        return None, []
    event = max(by_event, key=lambda ev: min(o for _, _, o in by_event[ev]))
    return event, sorted(by_event[event])


def window(rows: list, k: float, minute_end_s: int, half: int = HALF) -> tuple[list, int]:
    """(the rows the rule reads, how many of them are at or below `k`): among the strikes open at the minute read,
    `half` at or below `k` and `half` above it (frozen `features`: `open_now`, then `window`)."""
    open_now = [r for r in rows if r[2] <= minute_end_s]
    j = bisect.bisect_right([r[0] for r in open_now], float(k))          # strikes[j - 1] <= k < strikes[j]
    lo = max(0, j - half)
    return open_now[lo:j + half], j - lo


# ------------------------------------------------------------------------------------------- what was known, minute by minute
class Coverage:
    """Whether the rule's strikes were known when it read them.

    `at_minute_end` is told, at each minute's last instant, every book known then (`Reader`). `on_row` is shown each
    per-second row the strategy process returned, which names the hour, the minute and the strike the rule used
    (`hourly_close_s`, `minute_read_end_s`, `strike_from_the_frame`), and answers with a verdict:

        {"market", "minute", "hour", "strike", "event", "read": [[ticker, strike], ...], "below": n, "states": {state: n},
         "unknown": {ticker: why}, "young": [ticker, ...], "problem": text or None, "whole": bool}

    `whole` is True only when the listing defines the hour's ladder and every strike in the rule's window had a book
    known at that minute's end on a connection that was still trusted. An empty or one-sided book IS known: it is a
    fact about the market, written as the candles write it. `young` names the strikes of the window that had not been
    open for the whole minute read: no row of theirs is handed to the rule (the module's note on a first minute), so
    they are neither known nor unknown and do not count against a whole read. A row that names no hour or no strike (a stand-in; the
    first seconds of a market, before its strike is known) gets no verdict: the rule has no ladder value there, with
    candles or with books. Should a market's strike change inside a minute, each strike has its own verdict."""

    def __init__(self, listing, sub=None, *, half: int = HALF, store=None):
        self.listing, self.sub, self.half, self.store = listing, sub, half, store
        self.minutes: dict[int, dict] = {}
        self.cache: dict = {}
        self.counted: set = set()
        self.reads_of: dict[int, set] = {}                     # minute end -> strikes some market read at it
        self.counts = {"minute_ends_read": 0, "books_known_at_a_minute_end": 0, "market_minutes_judged": 0, "market_minutes_whole": 0,
                       "market_minutes_not_whole": 0, "market_minutes_with_a_strike_in_its_first_minute": 0, "strikes_read": 0,
                       "strikes_read_unknown": 0, "strikes_read_in_their_first_minute": 0}
        self.states: dict = {}
        self.why: dict = {}
        self.heard: dict = {}                                  # how long before each minute's end the ladder's connection was last heard
        self.last: dict | None = None

    def at_minute_end(self, end_s: int, quotes: dict) -> None:
        """`quotes` is every book known at the minute's last instant."""
        sub = self.sub
        refused = getattr(sub, "refused", None) if sub is not None else None
        self.minutes[end_s] = {"quotes": dict(quotes), "wanted": frozenset(sub.wanted) if sub is not None else None,
                               "confirmed": frozenset(sub.ever.get(roll.BOOK, ())) if sub is not None else None,
                               "refused": frozenset(refused.get(roll.BOOK, ())) if isinstance(refused, dict) else frozenset(),
                               "connection": sub.gen if sub is not None else 0}
        self.counts["minute_ends_read"] += 1
        self.counts["books_known_at_a_minute_end"] += len(quotes)

    def heard_at(self, heard_ms: int | None) -> None:
        """At a minute's end: how long before it the last message of the ladder's connection had been received (None:
        none yet). A count for the report, not a rule: a quiet market is not a fault, and a connection that died
        without saying so shows here as a long silence before the transport gave it up."""
        if self.sub is not None and self.sub.gen is None:
            said = "no connection"
        else:
            said = "nothing heard yet on this connection" if heard_ms is None else _bucket(heard_ms, HEARD_MS, "ms")
        self.heard[said] = self.heard.get(said, 0) + 1
        for old in sorted(self.minutes)[:-MINUTES_KEPT]:
            del self.minutes[old]
            self.reads_of.pop(old, None)
        if len(self.cache) > 4096:
            keep = set(self.minutes)
            self.cache = {k: v for k, v in self.cache.items() if k[1] in keep}
            self.counted = {k for k in self.counted if k[1] in keep}

    @staticmethod
    def _why(minute: dict, ticker: str) -> str:
        if minute["connection"] is None:
            return "no connection to the hourly ladder"
        if minute["wanted"] is not None and ticker not in minute["wanted"]:
            return "not among the strikes held"
        if ticker in minute.get("refused", ()):
            return REFUSED_HERE
        if minute["confirmed"] is not None and ticker not in minute["confirmed"]:
            return "subscription not confirmed"
        return "no book snapshot on this connection yet"

    def judge(self, market: str, k, hour_s: int, minute_end_s: int) -> dict:
        v = {"market": market, "minute": int(minute_end_s), "hour": int(hour_s), "strike": k, "event": None, "read": [], "below": 0, "states": {},
             "unknown": {}, "young": [], "problem": None, "whole": False}
        if k is None:
            v["problem"] = "the market's strike is not known at this second"
            return v
        strikes = self.listing.strikes
        v["problem"] = listing_problem(strikes)
        if v["problem"] is not None:
            return v
        event, rows = hour_ladder(strikes, int(hour_s))
        if event is None:
            v["problem"] = "the listing shows no event of the ladder closing at this market's hour"
            return v
        read, below = window(rows, float(k), int(minute_end_s), self.half)
        v.update(event=event, read=[[t, s] for s, t, _ in read], below=below)
        minute = self.minutes.get(int(minute_end_s))
        if minute is None:
            v["problem"] = NO_READ
            return v
        for _, ticker, open_s in read:
            if open_s + FIRST_MINUTE_S > int(minute_end_s):      # its first minute: no row of it was handed over
                v["young"].append(ticker)
                continue
            q = minute["quotes"].get(ticker)
            if q is None:
                v["unknown"][ticker] = self._why(minute, ticker)
            else:
                v["states"][q[2]] = v["states"].get(q[2], 0) + 1
        v["whole"] = not v["unknown"]
        return v

    def verdict(self, row: dict) -> dict | None:
        """The verdict `on_row` gives for this row, with nothing counted, cached or stored: for a second consumer of the
        same ladder (the pilot's evaluator, `modes/evaluator.py`), whose rows must leave the shadow run's record as it is."""
        hour_s, minute_end_s, k = row.get("hourly_close_s"), row.get("minute_read_end_s"), row.get("strike_from_the_frame")
        if hour_s is None or minute_end_s is None or k is None or fivepm.protected_close(hour_s):
            return None
        key = (row["ticker"], minute_end_s, hour_s, k, self.listing.version)
        v = self.cache.get(key)
        return v if v is not None else self.judge(row["ticker"], k, hour_s, minute_end_s)

    def on_row(self, row: dict) -> dict | None:
        hour_s, minute_end_s, k = row.get("hourly_close_s"), row.get("minute_read_end_s"), row.get("strike_from_the_frame")
        if hour_s is None or minute_end_s is None or k is None:
            return None
        if fivepm.protected_close(hour_s):                       # the 5 pm policy: a protected hour is never read (no such row is expected)
            self.counts["rows_of_a_protected_hour_not_read"] = self.counts.get("rows_of_a_protected_hour_not_read", 0) + 1
            return None
        market = row["ticker"]
        key = (market, minute_end_s, hour_s, k, self.listing.version)
        v = self.cache.get(key)
        if v is None:
            v = self.cache[key] = self.judge(market, k, hour_s, minute_end_s)
            self.reads_of.setdefault(int(minute_end_s), set()).update(t for t, _ in v["read"])
            if (market, minute_end_s, k) not in self.counted:    # counted as first judged; a listing that changes inside the minute is judged again
                self.counted.add((market, minute_end_s, k))
                self._count(v)
                if self.store is not None:
                    self.store.put_read(v, strikes=self.listing.strikes, version=self.listing.version)
        self.last = v
        if self.store is not None:
            self.store.put_second(market, int(row["t_s"]), row)
        return v

    def quotes_of(self, v: dict) -> dict:
        """The quotes of a verdict's strikes as they stood at its minute's end, {ticker: [bid, ask, state]}. A strike whose book
        was not known then is not in it (`v["unknown"]` says why)."""
        known = (self.minutes.get(v["minute"]) or {"quotes": {}})["quotes"]
        return {t: list(known[t]) for t, _ in v["read"] if t in known}

    def _count(self, v: dict) -> None:
        c = self.counts
        c["market_minutes_judged"] += 1
        c["market_minutes_whole" if v["whole"] else "market_minutes_not_whole"] += 1
        c["strikes_read"] += len(v["read"])
        c["strikes_read_unknown"] += len(v["unknown"])
        c["strikes_read_in_their_first_minute"] += len(v["young"])
        c["market_minutes_with_a_strike_in_its_first_minute"] += bool(v["young"])
        for state, n in v["states"].items():
            self.states[state] = self.states.get(state, 0) + n
        if not v["whole"]:
            for why in sorted(set(v["unknown"].values())) or [v["problem"]]:
                if len(self.why) < 20 or why in self.why:
                    self.why[why] = self.why.get(why, 0) + 1

    @staticmethod
    def reason(v: dict) -> str:
        """One line for the record of a blocked order or an unhealthy second."""
        if v["problem"] is not None:
            return f"the hourly ladder was not read whole at the minute's end: {v['problem']}"
        whys = sorted(set(v["unknown"].values()))
        return (f"the hourly ladder was not read whole at the minute's end: {len(v['unknown'])} of the rule's {len(v['read'])} strikes had no known book "
                f"({'; '.join(whys)})")

    @staticmethod
    def block(v: dict) -> tuple[str, str] | None:
        """(kind, why) when an order decided on this read is to be blocked, else None. An execution safeguard of this
        engine, not the rule: a ladder value interpolated over other strikes than research's data held is not the
        input the rule was tested on. Two cases: a strike of the window had no known book (the read was not whole);
        or a strike of the window was in its first minute, so that no row of it was handed over while research may
        have had one (the module's note). It only blocks; the rule's numbers and the frozen ledger are left as they are."""
        if not v["whole"]:
            return live.SAFEGUARD_KINDS["ladder"], Coverage.reason(v)
        if v["young"]:
            return live.SAFEGUARD_KINDS["young"], (f"{len(v['young'])} of the rule's {len(v['read'])} hourly strikes had opened within the minute read: no row of "
                                                   "theirs was handed to the rule, and whether research's candles held one is not known")
        return None

    def report(self) -> dict:
        return dict(self.counts, states_of_the_books_read=dict(self.states), why_not_whole=dict(self.why),
                    the_ladders_connection_was_last_heard_before_a_minute_end=dict(self.heard),
                    last=None if self.last is None else {k: self.last[k] for k in ("market", "minute", "strike", "event", "whole", "problem", "states")} |
                    {"strikes_read": len(self.last["read"]), "unknown": len(self.last["unknown"]), "in_their_first_minute": len(self.last["young"])})


# ------------------------------------------------------------------------------------------- the connection runner's hook
class Reader:
    """Once a second, before the second is decided. The books are advanced to the second's boundary, so that every
    change is on the trail with the stamp it was received at: a message stamped at the boundary itself is in the read,
    one stamped a nanosecond later is not. At a minute's end the quotes of every listed strike whose book is known,
    whose market has not closed and which has been open for the whole minute are handed to the rule grouped by hourly
    event, in the shape of the exchange's candle rows; every known quote is noted for the record, handed or not. Half
    a minute later the changes around that minute end are written for the strikes the rule read."""

    def __init__(self, hub, quotes, listing, *, coverage: Coverage | None = None, store=None, feed=None):
        self.hub, self.quotes, self.listing, self.coverage, self.store, self.feed = hub, quotes, listing, coverage, store, feed
        self.minutes = 0
        self.counts = {"minute_ends": 0, "rows_handed_to_the_rule": 0, "rows_kept_back_in_a_strikes_first_minute": 0, "books_held_ahead_of_their_open": 0}

    def __call__(self, second: int) -> None:
        self.quotes.advance(second * NS)
        if self.store is not None and second % 60 == TRAIL_AFTER_S:
            self._trails(second - TRAIL_AFTER_S)
        if second % 60:
            return
        known, by_event = {}, {}
        for ticker in sorted(self.quotes.books):
            m = self.listing.strikes.get(ticker)
            if m is None or second >= m["close_s"]:              # not a strike of a listed event, or its market has closed: not a quote
                continue
            q = self.quotes.quote(ticker)
            known[ticker] = q
            if m["open_s"] > second:                             # held ahead of its open: on record; the rule reads no strike before it is open
                self.counts["books_held_ahead_of_their_open"] += 1
                continue
            if m["open_s"] + FIRST_MINUTE_S > second:            # its first minute (the module's note): on record, not handed over
                self.counts["rows_kept_back_in_a_strikes_first_minute"] += 1
                continue
            by_event.setdefault(m["event"], []).append(live.candle_row(ticker, second, q[0], q[1]))
            self.counts["rows_handed_to_the_rule"] += 1
        for event in sorted(by_event):
            self.hub.on_slow("ladder_candles", second * 1000, event=event, rows=by_event[event])
        self.minutes += 1
        self.counts["minute_ends"] += 1
        if self.coverage is not None:
            self.coverage.at_minute_end(second, known)
            if self.feed is not None:                            # `pump.LadderFeed`: the last message of a connection still believed
                heard = self.feed.heard_ns
                self.coverage.heard_at(None if heard is None else (second * NS - heard) // MS)
        if self.store is not None:
            self.store.put_quotes(second, known, self.quotes.conn)
            self.store.flush(second)

    def _trails(self, end_s: int) -> None:
        tickers = self.coverage.reads_of.get(end_s, ()) if self.coverage is not None else ()
        if not tickers:
            return
        lo, hi = (end_s - TRAIL_BEFORE_S) * NS, (end_s + TRAIL_AFTER_S) * NS
        per: dict = {}
        for stamp, ticker, bid, ask, sent in self.quotes.changes:
            if ticker in tickers and stamp <= hi:
                per.setdefault(ticker, []).append((stamp, bid, ask, sent))
        for ticker, changes in per.items():
            inside = [c for c in changes if c[0] > lo]
            if not inside:
                continue                                         # nothing changed around the minute's end: the quote read stood throughout
            anchor = [c for c in changes if c[0] <= lo][-1:]     # what stood when the window began
            before, after = [c for c in inside if c[0] <= end_s * NS], [c for c in inside if c[0] > end_s * NS]
            kept = anchor + before[-TRAIL_MOST // 2:] + after[:TRAIL_MOST // 2]
            trail = [[-((end_s * NS - stamp) // MS), None if sent is None else sent - end_s * 1000, bid, ask] for stamp, bid, ask, sent in kept]   # 1 ns late is 1 ms
            self.store.put_trail(ticker, end_s, trail, len(inside) - len(kept) + len(anchor))


# ------------------------------------------------------------------------------------------- the record on disk
SCHEMA = """
CREATE TABLE IF NOT EXISTS quotes (ticker TEXT NOT NULL, end_s INTEGER NOT NULL, bid TEXT NOT NULL, ask TEXT NOT NULL, state TEXT NOT NULL, conn INTEGER,
                                   PRIMARY KEY (ticker, end_s)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS trails (ticker TEXT NOT NULL, end_s INTEGER NOT NULL, trail TEXT NOT NULL, left_out INTEGER NOT NULL,
                                   PRIMARY KEY (ticker, end_s)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS reads (market TEXT NOT NULL, end_s INTEGER NOT NULL, strike REAL NOT NULL, hour_s INTEGER NOT NULL, event TEXT, tickers TEXT NOT NULL,
                                  below INTEGER NOT NULL, whole INTEGER NOT NULL, unknown TEXT NOT NULL, problem TEXT, young TEXT NOT NULL,
                                  PRIMARY KEY (market, end_s, strike)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS strikes (ticker TEXT PRIMARY KEY, event TEXT NOT NULL, strike REAL NOT NULL, open_s INTEGER NOT NULL, close_s INTEGER NOT NULL,
                                    row TEXT NOT NULL) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS strikes_by_close ON strikes (close_s);
CREATE TABLE IF NOT EXISTS seconds (market TEXT NOT NULL, t_s INTEGER NOT NULL, row TEXT NOT NULL, PRIMARY KEY (market, t_s)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS candles (ticker TEXT NOT NULL, end_s INTEGER NOT NULL, bid TEXT, ask TEXT, raw TEXT NOT NULL, fetched_s INTEGER NOT NULL,
                                    first_bid TEXT, first_ask TEXT, copies INTEGER NOT NULL DEFAULT 1, copies_that_differed INTEGER NOT NULL DEFAULT 0,
                                    PRIMARY KEY (ticker, end_s)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS markets (market TEXT PRIMARY KEY, close_s INTEGER NOT NULL, result TEXT, asked INTEGER NOT NULL DEFAULT 0,
                                    answered INTEGER NOT NULL DEFAULT 0, last_asked_s INTEGER, last_answered_s INTEGER, note TEXT) WITHOUT ROWID;
"""
TABLES = (("quotes", "end_s"), ("trails", "end_s"), ("reads", "end_s"), ("strikes", "close_s"), ("seconds", "t_s"), ("candles", "end_s"), ("markets", "close_s"))


def _allowed(end_s: int, what: str) -> None:
    guards.assert_ts_allowed(int(end_s) * 1000, what)
    guards.assert_ts_allowed(int(end_s) * 1000 - 59_999, what)      # the minute that ends at `end_s`, whole


def _protected_range(first_s: int, last_s: int) -> bool:
    return first_s * 1000 < guards.PROTECTED_END_MS and last_s * 1000 >= guards.PROTECTED_START_MS


class QuoteStore:
    """The ladder's record on disk. Open it in the thread that uses it. Writes are gathered and committed at `flush`
    (once a minute, and at `close`): a crash loses at most the last minute of a measurement record, never anything an
    order depends on. Rows older than `keep_days` are dropped once an hour. Roughly 30 MB a day of running."""

    def __init__(self, path: str, *, readonly: bool = False, keep_days: int = KEEP_DAYS, policy=None):
        self.path, self.readonly, self.keep_s = path, readonly, keep_days * 86_400
        self.policy = policy if policy is not None else fivepm.DEFAULT    # the 5 pm policy: a protected strike is never written here
        if readonly:
            self.db = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        else:
            os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
            self.db = sqlite3.connect(path)
            self.db.execute("PRAGMA journal_mode=WAL")
            self.db.execute("PRAGMA synchronous=NORMAL")
            self.db.executescript(SCHEMA)
            self.db.commit()
        self.db.row_factory = sqlite3.Row
        self._pruned_s = 0
        self._listed: set = set()                                # (hour, listing version) whose strikes are on disk

    def close(self) -> None:
        if not self.readonly:
            self.db.commit()
        self.db.close()

    # ---- writing ---------------------------------------------------------------------------------
    def _not_protected(self, *names) -> None:
        if any(self.policy.names_protected(n) for n in names if n):
            raise fivepm.Excluded("5 pm policy: a protected event's strike is never written to the ladder's record")

    def put_quotes(self, end_s: int, quotes: dict, conn: int | None) -> None:
        _allowed(end_s, "a ladder quote")
        self._not_protected(*quotes)
        self.db.executemany("INSERT OR IGNORE INTO quotes VALUES (?,?,?,?,?,?)", [(t, int(end_s), q[0], q[1], q[2], conn) for t, q in quotes.items()])

    def put_trail(self, ticker: str, end_s: int, trail: list, left_out: int) -> None:
        _allowed(end_s, "a ladder quote")
        self._not_protected(ticker)
        self.db.execute("INSERT OR IGNORE INTO trails VALUES (?,?,?,?)", (ticker, int(end_s), json.dumps(trail, separators=(",", ":")), int(left_out)))

    def put_read(self, v: dict, *, strikes: dict | None = None, version: int = 0) -> None:
        """A verdict of `Coverage`, once per market, minute and strike, and with it the WHOLE listing of every event closing at
        that hour as it stood then (kept as last seen): what a later comparison needs to say which strikes a complete
        listing gives, and to choose between two events closing together as the frozen code does."""
        _allowed(v["minute"], "a ladder read")
        if fivepm.protected_close(v["hour"]):
            raise fivepm.Excluded("5 pm policy: a read of a protected hour is never written to the ladder's record")
        self._not_protected(v.get("event"), *(t for t, _ in v.get("read") or ()), *(strikes or {}))
        self.db.execute("INSERT OR IGNORE INTO reads VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                        (v["market"], v["minute"], float(v["strike"]), v["hour"], v["event"], json.dumps(v["read"], separators=(",", ":")), v["below"],
                         int(v["whole"]), json.dumps(v["unknown"], separators=(",", ":"), sort_keys=True), v["problem"],
                         json.dumps(v["young"], separators=(",", ":"))))
        if strikes is None or (v["hour"], version) in self._listed:
            return
        if len(self._listed) > 64:
            self._listed.clear()
        self._listed.add((v["hour"], version))
        self.db.executemany("INSERT OR REPLACE INTO strikes VALUES (?,?,?,?,?,?)",
                            [(t, m["event"], m["strike"], m["open_s"], m["close_s"], json.dumps(m["row"], separators=(",", ":"), sort_keys=True))
                             for t, m in strikes.items() if m["close_s"] == v["hour"]])

    def put_second(self, market: str, t_s: int, row: dict) -> None:
        _allowed(t_s, "a second")
        self.db.execute("INSERT OR IGNORE INTO seconds VALUES (?,?,?)", (market, int(t_s), json.dumps([row.get(k) for k in SECOND_KEYS], separators=(",", ":"))))

    def put_market(self, market: str, close_s: int, result: str | None) -> None:
        guards.assert_ticker_allowed(market)
        _allowed(close_s, "a market")
        self.db.execute("INSERT INTO markets (market, close_s, result) VALUES (?,?,?) ON CONFLICT(market) DO UPDATE SET result = COALESCE(excluded.result, result)",
                        (market, int(close_s), result))

    def put_candles(self, rows: list[dict], fetched_s: int) -> dict:
        """Published candles, each with its `ticker`. The LATEST copy of a (strike, minute) is the one compared (it is
        what a researcher fetching a day later reads); the first copy's closing bid and ask are kept beside it, and a
        later copy that differs from the one held is counted: that is how a revised candle shows. A candle of the
        protected window is refused."""
        out = {"stored": 0, "seen_again": 0, "seen_again_and_different": 0, "refused_as_protected": 0, "unreadable": 0}
        for c in rows:
            try:
                ticker, end_s = str(c["ticker"]), int(c["end_period_ts"])
                bid, ask = _close(c.get("yes_bid")), _close(c.get("yes_ask"))
            except (KeyError, TypeError, ValueError):
                out["unreadable"] += 1
                continue
            if (guards.is_protected_ts(end_s * 1000) or guards.is_protected_ts(end_s * 1000 - 59_999) or guards.ticker_in_protected_window(ticker)
                    or self.policy.names_protected(ticker)):
                out["refused_as_protected"] += 1
                continue
            raw = json.dumps(c, separators=(",", ":"), sort_keys=True)
            old = self.db.execute("SELECT bid, ask FROM candles WHERE ticker=? AND end_s=?", (ticker, end_s)).fetchone()
            if old is None:
                self.db.execute("INSERT INTO candles (ticker, end_s, bid, ask, raw, fetched_s, first_bid, first_ask) VALUES (?,?,?,?,?,?,?,?)",
                                (ticker, end_s, bid, ask, raw, int(fetched_s), bid, ask))
                out["stored"] += 1
            else:
                differs = not (_same(old["bid"], bid) and _same(old["ask"], ask))
                self.db.execute("UPDATE candles SET bid=?, ask=?, raw=?, fetched_s=?, copies = copies + 1, copies_that_differed = copies_that_differed + ? "
                                "WHERE ticker=? AND end_s=?", (bid, ask, raw, int(fetched_s), int(differs), ticker, end_s))
                out["seen_again"] += 1
                out["seen_again_and_different"] += differs
        return out

    def asked(self, market: str, now_s: int) -> None:
        self.db.execute("UPDATE markets SET asked = asked + 1, last_asked_s = ? WHERE market = ?", (int(now_s), market))

    def answered(self, market: str, now_s: int) -> None:
        self.db.execute("UPDATE markets SET answered = answered + 1, last_answered_s = ? WHERE market = ?", (int(now_s), market))

    def settle(self, market: str, note: str) -> None:
        """Nothing more is asked for this market, and why."""
        self.db.execute("UPDATE markets SET answered = 2, note = ? WHERE market = ?", (note, market))

    def flush(self, now_s: int | None = None) -> None:
        if now_s is not None and now_s - self._pruned_s >= 3600:
            self._pruned_s = now_s
            for table, col in TABLES:
                self.db.execute(f"DELETE FROM {table} WHERE {col} < ?", (now_s - self.keep_s,))
        self.db.commit()

    # ---- reading ---------------------------------------------------------------------------------
    def reads(self, from_s: int | None = None, to_s: int | None = None, market: str | None = None) -> list[dict]:
        q, args = "SELECT * FROM reads WHERE end_s >= ? AND end_s < ?", [from_s if from_s is not None else 0, to_s if to_s is not None else 1 << 62]
        if market is not None:
            q, args = q + " AND market = ?", args + [market]
        return [dict(r, tickers=json.loads(r["tickers"]), unknown=json.loads(r["unknown"]), young=json.loads(r["young"]), whole=bool(r["whole"]))
                for r in self.db.execute(q + " ORDER BY end_s, market, strike", args)]

    def quote(self, ticker: str, end_s: int):
        return self.db.execute("SELECT bid, ask, state, conn FROM quotes WHERE ticker=? AND end_s=?", (ticker, end_s)).fetchone()

    def candle(self, ticker: str, end_s: int):
        return self.db.execute("SELECT bid, ask, raw, fetched_s, first_bid, first_ask, copies, copies_that_differed FROM candles WHERE ticker=? AND end_s=?", (ticker, end_s)).fetchone()

    def trail(self, ticker: str, end_s: int) -> tuple[list, int] | None:
        r = self.db.execute("SELECT trail, left_out FROM trails WHERE ticker=? AND end_s=?", (ticker, end_s)).fetchone()
        return None if r is None else (json.loads(r["trail"]), r["left_out"])

    def markets(self) -> dict:
        return {r["market"]: dict(r) for r in self.db.execute("SELECT * FROM markets ORDER BY close_s")}

    def seconds(self, market: str) -> list[dict]:
        return [dict(zip(SECOND_KEYS, json.loads(r["row"])), t_s=r["t_s"]) for r in self.db.execute("SELECT t_s, row FROM seconds WHERE market=? ORDER BY t_s", (market,))]

    def listed(self, hour_s: int) -> dict:
        """Every strike on record of the events closing at `hour_s`, in the shape of `roll.Ladder.strikes`."""
        return {r["ticker"]: {"event": r["event"], "strike": r["strike"], "open_s": r["open_s"], "close_s": r["close_s"], "row": json.loads(r["row"])}
                for r in self.db.execute("SELECT * FROM strikes WHERE close_s = ?", (int(hour_s),))}

    def sizes(self) -> dict:
        out = {t: self.db.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t, _ in TABLES}
        try:
            out["bytes_on_disk"] = sum(os.path.getsize(self.path + ext) for ext in ("", "-wal") if os.path.exists(self.path + ext))
        except OSError:
            out["bytes_on_disk"] = None
        return out


def _close(side) -> str | None:
    v = side.get("close_dollars") if isinstance(side, dict) else None
    return None if v is None else str(v)


def _dec(v) -> Decimal | None:
    try:
        return None if v is None else Decimal(str(v))
    except InvalidOperation:
        return None


def _same(a, b) -> bool:
    """Two quotes as numbers ("0.5" and "0.5000" are the same); two absent quotes are the same; nothing else is."""
    x, y = _dec(a), _dec(b)
    return x == y if x is not None and y is not None else a is None and b is None


def complete_window(listed: dict, read: dict, half: int = HALF) -> tuple[str | None, list, int]:
    """(event, [(strike, ticker, open second)], how many are at or below the strike): what the rule's choice gives on
    `listed`, the hour's listing as last seen, for the market, minute and strike of the recorded read `read`. Research
    had the complete listing afterwards; the engine had the listing as it stood at that second."""
    if listing_problem(listed) is not None:
        return None, [], 0
    event, rows = hour_ladder(listed, read["hour_s"])
    got, below = window(rows, read["strike"], read["end_s"], half)
    return event, got, below


# ------------------------------------------------------------------------------------------- the published candles, asked for later
class Backcheck:
    """Which published candles to ask for. For each market that has been reported: the candles of every strike the
    rule read in it, and of every strike the listing as last seen says it should have read, over the minutes it read
    (one more on each side); `FIRST_ASK_S` after the market's close, and the same once more `SECOND_ASK_S` after it,
    which is how a revised candle would be noticed. One request at a time. `plan`, `closed` and `on_answer` run in the
    pump's thread; `request` is all the poller's thread reads.

    The candles go to the record only. They are NEVER handed to the rule: the rule has already decided on the rows it
    was given, and the strategy process ignores a later copy in any case.

    `withheld(first_s, end_s)` says whether candles of that time are never to be asked for (the closed intervals on record,
    `permissions.Pass.touches_closed`): such a market is settled here, as one of the protected window is. So is one that was
    read before `earliest_s`, the first second this run may ask for (`Pass.first_s`): the record outlives a run and its
    permission. It is settled whole: half of its minutes would read as candles the exchange does not have."""

    MOST_TICKERS = 100                                           # the documented limit of one request

    def __init__(self, store: QuoteStore, *, first_s: int = FIRST_ASK_S, second_s: int = SECOND_ASK_S, give_up_s: int = GIVE_UP_S, again_s: int = 60,
                 withheld=None, earliest_s: int | None = None):
        self.store, self.first_s, self.second_s, self.give_up_s, self.again_s = store, first_s, second_s, give_up_s, again_s
        self.withheld, self.earliest_s = withheld, earliest_s
        self.want: dict | None = None
        self.counts = {"requests_planned": 0, "requests_answered": 0, "candles_stored": 0, "candles_seen_again": 0, "candles_seen_again_and_different": 0,
                       "candles_refused_as_protected": 0, "candles_unreadable": 0, "unreadable_answers": 0, "markets_given_up": 0, "markets_without_a_read": 0,
                       "markets_never_asked_as_protected": 0, "markets_never_asked_as_a_closed_interval": 0,
                       "markets_never_asked_as_from_before_the_permission": 0, "markets_with_more_strikes_than_one_request_takes": 0}

    def closed(self, market: str, close_s: int, result: str | None) -> None:
        self.store.put_market(market, close_s, result)

    def _shut(self, first: int, last: int) -> bool:
        """Whether the request for these minutes, as its own check reads its range, touches what is never to be asked for."""
        return self.withheld is not None and self.withheld(first - 120, last + 60)

    def plan(self, now_s: int) -> None:
        if self.want is not None and self._shut(self.want["first"], self.want["last"]):
            self._closed_interval(self.want["market"])           # named since it was planned: never asked (`live.ladder_candle_fetch`)
            self.want = None
        if self.want is not None or now_s % 5:                   # one request at a time; looked at every five seconds: nothing here is urgent
            return
        for m in [dict(r) for r in self.store.db.execute("SELECT * FROM markets WHERE answered < 2 ORDER BY close_s")]:
            market = m["market"]
            due = m["close_s"] + (self.first_s if m["answered"] == 0 else self.second_s)
            if now_s < due or (m["last_asked_s"] is not None and now_s - m["last_asked_s"] < self.again_s):
                continue
            if now_s - m["close_s"] > self.give_up_s:
                self.store.settle(market, "not answered in time")
                self.counts["markets_given_up"] += 1
                continue
            reads = self.store.reads(market=market)
            tickers = {t for r in reads for t, _ in r["tickers"]}
            for r in reads:
                tickers.update(t for _, t, _ in complete_window(self.store.listed(r["hour_s"]), r)[1])
            if not tickers:
                self.store.settle(market, "no read on record")
                self.counts["markets_without_a_read"] += 1
                continue
            first, last = min(r["end_s"] for r in reads), max(r["end_s"] for r in reads)
            if (_protected_range(first - 120, last + 60) or any(guards.ticker_in_protected_window(t) for t in tickers)
                    or any(self.store.policy.names_protected(t) for t in tickers) or any(fivepm.protected_close(r["hour_s"]) for r in reads)):
                self.store.settle(market, "the protected window: never asked")
                self.counts["markets_never_asked_as_protected"] += 1
                continue
            if self._shut(first, last):
                self._closed_interval(market)
                continue
            if self.earliest_s is not None and first - 120 < self.earliest_s:
                self.store.settle(market, "from before this run's permission: never asked")
                self.counts["markets_never_asked_as_from_before_the_permission"] += 1
                continue
            tickers = sorted(tickers)
            if len(tickers) > self.MOST_TICKERS:
                self.counts["markets_with_more_strikes_than_one_request_takes"] += 1
                tickers = tickers[:self.MOST_TICKERS]
            self.store.asked(market, now_s)
            self.counts["requests_planned"] += 1
            self.want = {"market": market, "tickers": tickers, "start_ts": first - 60, "end_ts": last + 60, "first": first, "last": last, "round": m["answered"] + 1}
            return

    def _closed_interval(self, market: str) -> None:
        self.store.settle(market, "a closed interval: never asked")
        self.counts["markets_never_asked_as_a_closed_interval"] += 1

    def request(self) -> dict | None:
        return self.want

    def on_answer(self, raw: str, stamp: int, number: int = 0) -> None:
        """`raw` is {"asked": {...}, "answer": {"markets": [{"market_ticker", "candlesticks": [...]}]}} or {}. Only
        candles of the strikes and minutes that were asked for are stored."""
        try:
            d = json.loads(raw)
            asked = d.get("asked") if isinstance(d, dict) else None
            if not asked:
                return
            rows = []
            for m in (d.get("answer") or {}).get("markets") or []:
                if m.get("market_ticker") not in asked["tickers"]:
                    continue
                for c in m.get("candlesticks") or []:
                    if isinstance(c, dict) and asked["first"] <= int(c.get("end_period_ts", -1)) <= asked["last"]:
                        rows.append(dict(c, ticker=m["market_ticker"]))
            market = str(asked["market"])
        except (ValueError, TypeError, KeyError, AttributeError):
            self.counts["unreadable_answers"] += 1
            self.want = None                                     # asked again after `again_s`
            return
        got = self.store.put_candles(rows, stamp // NS)
        self.store.answered(market, stamp // NS)
        self.store.flush()
        c = self.counts
        c["requests_answered"] += 1
        c["candles_stored"] += got["stored"]
        c["candles_seen_again"] += got["seen_again"]
        c["candles_seen_again_and_different"] += got["seen_again_and_different"]
        c["candles_refused_as_protected"] += got["refused_as_protected"]
        c["candles_unreadable"] += got["unreadable"]
        if self.want is not None and self.want.get("market") == market:
            self.want = None

    def report(self) -> dict:
        return dict(self.counts, waiting_for_an_answer=self.want is not None)


# ------------------------------------------------------------------------------------------- live quotes against published candles
CENTS = (Decimal("0.01"), Decimal("0.02"), Decimal("0.05"))
LAG_MS = (100, 250, 500, 1000, 2000, 5000, 10_000, 20_000, 30_000)
WAITS_S = (1, 2, 5, 10, 20, 30)                                  # the delays studied (`ladder_study.py sensitivity`)
HEARD_MS = (1000, 5000, 15_000, 30_000)                          # the transport gives a connection up after 30 s without a byte


def _bucket(v, edges, unit: str) -> str:
    for e in edges:
        if v <= e:
            return f"up to {e} {unit}"
    return f"over {edges[-1]} {unit}"


def _position(i: int, below: int) -> int:
    """-1 the nearest strike at or below K, -2 the next one down, ...; +1 the nearest above, +2 the next one up, ..."""
    return i - below if i < below else i - below + 1


def lag_of(trail: list, bid: str, ask: str) -> int | None:
    """When, by this engine's receipt stamps, the book showed the quote `(bid, ask)`, in milliseconds from the minute's
    end: positive when the book came to show it only that long AFTER the end (this engine heard of the change late, or
    the candle closes later than the minute's last instant); negative when the book had stopped showing it that long
    BEFORE the end (the candle's close is an older quote). 0 when it stood at the end. None when the book never
    showed it inside the trail. Each trail entry is [ms from the end, the exchange's own stamp in ms from the end or
    None, bid, ask] and stands until the next entry."""
    best = None
    for i, (at, _, b, a) in enumerate(trail):
        if b is None or not (_same(b, bid) and _same(a, ask)):
            continue
        until = trail[i + 1][0] if i + 1 < len(trail) else None
        if at <= 0 and (until is None or until > 0):
            return 0
        lag = at if at > 0 else until
        if best is None or abs(lag) < abs(best):
            best = lag
    return best


def by_the_exchanges_stamps(trail: list) -> tuple[str, str, int] | None:
    """(bid, ask, ms after the minute's end at which this engine received it) of the last change the EXCHANGE stamped
    at or before the minute's end: the quote a read made "as of the minute's end by the exchange's clock" would have
    given, once that change had arrived. None when the trail has no stamped change at or before the end, or when the
    last one left the book unknown."""
    last = None
    for at, sent, b, a in trail:
        if sent is not None and sent <= 0:
            last = (b, a, at)
    return None if last is None or last[0] is None else last


def reconcile(store: QuoteStore, *, from_s: int | None = None, to_s: int | None = None, examples: int = 10) -> dict:
    """The quotes this engine read at each minute's end, for the strikes the rule read, against the candles the
    exchange published for the same minutes. Counts only: nothing here re-prices anything (`export` and
    `ladder_study.py revalue` do that, in the strategy environment)."""
    markets = store.markets()
    out = {"what": "live minute-end quotes of the hourly ladder against the exchange's published one-minute candles, for the strikes the rule read",
           "market_minutes": 0, "market_minutes_read_whole": 0, "market_minutes_not_fetched_yet": 0, "market_minutes_compared": 0,
           "market_minutes_with_every_strike_equal": 0, "market_minutes_with_the_two_strikes_around_K_equal": 0,
           "market_minutes_where_the_listing_as_last_seen_gives_other_strikes": 0, "market_minutes_with_a_strike_in_its_first_minute": 0,
           "strikes": {}, "strikes_in_their_first_minute_whose_row_was_kept_back": {}, "by_state_of_the_live_book": {}, "by_position_from_K": {},
           "difference_of_the_bid": {}, "difference_of_the_ask": {},
           "difference_of_the_mid_cents": {"n": 0, "mean_absolute": None, "largest": None},
           "when_the_live_book_showed_the_candle": {}, "differing_strikes_equal_when_read_by_the_exchanges_stamps": 0,
           "that_change_had_arrived_within": {f"{w} s": 0 for w in WAITS_S}, "differing_strikes_with_no_stamped_change_on_record": 0,
           "candles_fetched_more_than_once": 0, "candles_that_changed_between_fetches": 0, "examples": []}
    mids: list = []
    listed: dict = {}

    def add(bucket: dict, key, kind: str) -> None:
        row = bucket.setdefault(str(key), {})
        row[kind] = row.get(kind, 0) + 1

    for r in store.reads(from_s, to_s):
        out["market_minutes"] += 1
        out["market_minutes_read_whole"] += r["whole"]
        if r["hour_s"] not in listed:
            listed[r["hour_s"]] = store.listed(r["hour_s"])
        _, complete, _ = complete_window(listed[r["hour_s"]], r)
        if [t for _, t, _ in complete] != [t for t, _ in r["tickers"]]:
            out["market_minutes_where_the_listing_as_last_seen_gives_other_strikes"] += 1
        if markets.get(r["market"], {}).get("answered", 0) <= 0 or markets[r["market"]]["last_answered_s"] is None:
            out["market_minutes_not_fetched_yet"] += 1
            continue
        out["market_minutes_compared"] += 1
        out["market_minutes_with_a_strike_in_its_first_minute"] += bool(r["young"])
        all_equal, pair_equal = True, True
        for i, (ticker, _) in enumerate(r["tickers"]):
            pos = _position(i, r["below"])
            q, c = store.quote(ticker, r["end_s"]), store.candle(ticker, r["end_s"])
            have_c = c is not None and c["bid"] is not None and c["ask"] is not None
            if c is not None:
                out["candles_fetched_more_than_once"] += c["copies"] > 1
                out["candles_that_changed_between_fetches"] += c["copies_that_differed"] > 0
            if ticker in r["young"]:                             # no row was handed over: does the exchange publish one?
                if c is None:
                    kind = "no candle published (as the rule here had it)"
                elif not have_c:
                    kind = "candle published without a quote (it would not have counted)"
                else:
                    kind = "candle published with a quote: research had a row the rule here did not" + (
                        "" if q is None else (", equal to the book then" if _same(q["bid"], c["bid"]) and _same(q["ask"], c["ask"]) else ", different from the book then"))
                    all_equal = False
                    pair_equal = pair_equal and pos not in (-1, 1)
                first = out["strikes_in_their_first_minute_whose_row_was_kept_back"]
                first[kind] = first.get(kind, 0) + 1
                continue
            if q is None:
                kind = "no live quote, candle published" if have_c else "no live quote, no candle"
                state = "unknown: " + r["unknown"].get(ticker, r["problem"] or "not recorded")
            elif not have_c:
                kind, state = ("no candle published" if c is None else "candle published without a quote"), q["state"]
            else:
                state = q["state"]
                same_bid, same_ask = _same(q["bid"], c["bid"]), _same(q["ask"], c["ask"])
                kind = "equal" if same_bid and same_ask else ("both differ" if not same_bid and not same_ask else ("bid differs" if not same_bid else "ask differs"))
                if not same_bid:
                    add(out, "difference_of_the_bid", _bucket(abs(_dec(q["bid"]) - _dec(c["bid"])), CENTS, "dollars"))
                if not same_ask:
                    add(out, "difference_of_the_ask", _bucket(abs(_dec(q["ask"]) - _dec(c["ask"])), CENTS, "dollars"))
                if kind != "equal":
                    mids.append(abs((_dec(q["bid"]) + _dec(q["ask"])) - (_dec(c["bid"]) + _dec(c["ask"]))) * 50)
                    got = store.trail(ticker, r["end_s"])
                    lag = None if got is None else lag_of(got[0], c["bid"], c["ask"])
                    if got is None:
                        when = "never: the live quote did not change around the minute's end"
                    elif lag is None:
                        when = "never within the changes kept"
                    elif lag == 0:
                        when = "at the minute's end by the changes kept, yet the quote recorded differs (not expected)"
                    else:
                        when = f"{_bucket(abs(lag), LAG_MS, 'ms')} {'after' if lag > 0 else 'before'} the minute's end"
                    add(out, "when_the_live_book_showed_the_candle", when)
                    stamped = None if got is None else by_the_exchanges_stamps(got[0])
                    if stamped is None:
                        out["differing_strikes_with_no_stamped_change_on_record"] += 1
                    elif _same(stamped[0], c["bid"]) and _same(stamped[1], c["ask"]):
                        out["differing_strikes_equal_when_read_by_the_exchanges_stamps"] += 1
                        for w in WAITS_S:
                            out["that_change_had_arrived_within"][f"{w} s"] += stamped[2] <= w * 1000
                    if len(out["examples"]) < examples:
                        out["examples"].append({"market": r["market"], "minute_end": r["end_s"], "ticker": ticker, "position_from_K": pos, "live": [q["bid"], q["ask"], q["state"]],
                                                "candle": [c["bid"], c["ask"]], "when_the_live_book_showed_it": when})
            out["strikes"][kind] = out["strikes"].get(kind, 0) + 1
            add(out["by_state_of_the_live_book"], state, kind)
            add(out["by_position_from_K"], pos, kind)
            if kind != "equal":
                all_equal = False
                if pos in (-1, 1):
                    pair_equal = False
        out["market_minutes_with_every_strike_equal"] += all_equal
        out["market_minutes_with_the_two_strikes_around_K_equal"] += pair_equal
    if mids:
        out["difference_of_the_mid_cents"] = {"n": len(mids), "mean_absolute": str((sum(mids) / len(mids)).quantize(Decimal("0.001"))), "largest": str(max(mids))}
    n = sum(out["strikes"].values())
    out["strikes_compared"] = n
    out["share_of_strikes_equal"] = None if not n else round(out["strikes"].get("equal", 0) / n, 6)
    out["share_of_market_minutes_with_every_strike_equal"] = (None if not out["market_minutes_compared"]
                                                              else round(out["market_minutes_with_every_strike_equal"] / out["market_minutes_compared"], 6))
    out["by_position_from_K"] = dict(sorted(out["by_position_from_K"].items(), key=lambda kv: int(kv[0])))
    out["record"] = store.sizes()
    return out


def export(store: QuoteStore, *, from_s: int | None = None, to_s: int | None = None) -> dict:
    """What `ladder_study.py revalue` reads, for every market whose published candles have been fetched: each second
    kept; per minute read (and strike it was read around), the listing rows and the quotes of the strikes the rule
    read (what it was handed); and per hour, the listing as last seen with the published candles of the strikes it
    gives. Quotes and candles are both in the exchange's candle shape."""
    out = {"what": "the hourly ladder as it was handed to the rule, and as the exchange published it afterwards", "second_keys": list(SECOND_KEYS) + ["t_s"],
           "markets": {}, "hours": {}}
    for market, m in store.markets().items():
        if m["answered"] <= 0 or m["last_answered_s"] is None:
            continue
        reads = store.reads(from_s, to_s, market=market)
        if not reads:
            continue
        minutes = []
        for r in reads:
            hour = out["hours"].setdefault(str(r["hour_s"]), {"listing": None, "published": {}})
            if hour["listing"] is None:
                hour["_listed"] = store.listed(r["hour_s"])
                hour["listing"] = [x["row"] for _, x in sorted(hour["_listed"].items())]
            handed = []
            for ticker, _ in r["tickers"]:
                q = store.quote(ticker, r["end_s"])
                if q is not None and ticker not in r["young"]:   # a strike in its first minute is on record and was not handed over
                    handed.append(live.candle_row(ticker, r["end_s"], q["bid"], q["ask"]))
            wanted = {t for t, _ in r["tickers"]} | {t for _, t, _ in complete_window(hour["_listed"], r)[1]}
            for ticker in sorted(wanted):
                c = store.candle(ticker, r["end_s"])
                if c is not None:
                    hour["published"][f"{ticker}|{r['end_s']}"] = dict(json.loads(c["raw"]), ticker=ticker)
            minutes.append({"end_s": r["end_s"], "strike": r["strike"], "hour_s": r["hour_s"], "event": r["event"], "whole": r["whole"],
                            "listing": [hour["_listed"][t]["row"] for t, _ in r["tickers"] if t in hour["_listed"]], "handed": handed})
        out["markets"][market] = {"close_s": m["close_s"], "result": m["result"], "minutes": minutes,
                                  "seconds": [[s[k] for k in out["second_keys"]] for s in store.seconds(market)]}
    for hour in out["hours"].values():
        hour.pop("_listed", None)
        hour["published"] = [hour["published"][k] for k in sorted(hour["published"])]
    return out


# ------------------------------------------------------------------------------------------- the reports as text
NOT_EVIDENCE = "Counts of what was read and what was published. Not evidence about profitability, and nothing here may be used to tune the rule."


def _counts(d: dict) -> str:
    return "; ".join(f"{k}: {v}" for k, v in d.items()) or "none"


def _kinds(d: dict) -> str:
    """Kinds of outcome with their counts: "equal" first, then the most frequent."""
    return "; ".join(f"{k}: {v}" for k, v in sorted(d.items(), key=lambda kv: (kv[0] != "equal", -kv[1], kv[0]))) or "none"


def _utc(s: int) -> str:
    from datetime import datetime, timezone
    return datetime.fromtimestamp(int(s), timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")


def render(rep: dict) -> str:
    """`reconcile`'s report as the text `kt ladder report` prints."""
    n, mm = rep["strikes_compared"], rep["market_minutes_compared"]
    share = lambda a, b: "n/a" if not b else f"{100 * a / b:.2f}%"               # noqa: E731
    lines = ["HOURLY LADDER: this engine's minute-end reads of the books against the candles the exchange published afterwards",
             f"market-minutes read {rep['market_minutes']}; read whole {rep['market_minutes_read_whole']}; published candles fetched for {mm}"
             f" (not fetched yet: {rep['market_minutes_not_fetched_yet']})",
             f"market-minutes with every strike equal: {rep['market_minutes_with_every_strike_equal']} of {mm} ({share(rep['market_minutes_with_every_strike_equal'], mm)});"
             f" with the two strikes around K equal: {rep['market_minutes_with_the_two_strikes_around_K_equal']} ({share(rep['market_minutes_with_the_two_strikes_around_K_equal'], mm)})",
             f"strikes compared {n}: {_kinds(rep['strikes'])}   (equal: {share(rep['strikes'].get('equal', 0), n)})"]
    for state, kinds in rep["by_state_of_the_live_book"].items():
        lines.append(f"  live book {state}: {_kinds(kinds)}")
    for pos, kinds in rep["by_position_from_K"].items():
        lines.append(f"  position {int(pos):+d} from K: {_kinds(kinds)}")
    mid = rep["difference_of_the_mid_cents"]
    lines += [f"where they differ: the bid by {_counts(rep['difference_of_the_bid'])}; the ask by {_counts(rep['difference_of_the_ask'])}; "
              f"the mid in {mid['n']} strike(s), mean {mid['mean_absolute']} cents, largest {mid['largest']} cents",
              f"when the live book showed the candle's quote: {_counts(rep['when_the_live_book_showed_the_candle'])}",
              f"differing strikes that are equal when read as of the minute's end by the exchange's own stamps: "
              f"{rep['differing_strikes_equal_when_read_by_the_exchanges_stamps']}; that change had arrived within {_counts(rep['that_change_had_arrived_within'])}; "
              f"no stamped change on record for {rep['differing_strikes_with_no_stamped_change_on_record']}",
              f"market-minutes with a strike in its first minute: {rep['market_minutes_with_a_strike_in_its_first_minute']}; such strikes (their row was kept back): "
              f"{_counts(rep['strikes_in_their_first_minute_whose_row_was_kept_back'])}",
              f"market-minutes where the listing as last seen gives other strikes than were read: {rep['market_minutes_where_the_listing_as_last_seen_gives_other_strikes']}",
              f"candles fetched more than once: {rep['candles_fetched_more_than_once']}; of those, changed between fetches: {rep['candles_that_changed_between_fetches']}"]
    for x in rep["examples"]:
        lines.append(f"  e.g. {x['market']} minute end {_utc(x['minute_end'])} {x['ticker']} (position {x['position_from_K']:+d}): live {x['live'][0]}/{x['live'][1]} "
                     f"({x['live'][2]}), candle {x['candle'][0]}/{x['candle'][1]}; the live book showed it {x['when_the_live_book_showed_it']}")
    lines += [f"record: {_counts(rep['record'])}", NOT_EVIDENCE]
    return "\n".join(lines)


def render_revalue(rep: dict) -> str:
    """`ladder_study.py revalue`'s report as the text `kt ladder revalue` prints."""
    lv, d, rp = rep["ladder_value"], rep["decisions"], rep["reproduced"]
    fl = d["if_filled_in_full_at_the_limit"]
    lines = ["HOURLY LADDER, RE-PRICED by the frozen code: the rows the rule was handed (books read at each minute's end) against the candles published afterwards",
             f"MODEL PIN: {rep.get('model_pin')}   markets {rep['markets']}; seconds {rep['seconds']}",
             f"the record reproduced the run's own numbers: {rp['result']} ({rp['seconds_checked']} seconds checked, {rp['seconds_that_did_not_reproduce']} did not)"
             + ("" if rp["earliest"] is None else f"; earliest: {rp['earliest']}"),
             f"seconds with a ladder value: as handed {lv['seconds_with_one_as_handed']}, as published {lv['seconds_with_one_as_published']}; only as handed "
             f"{lv['only_as_handed']}, only as published {lv['only_as_published']}; both {lv['both']}, of which equal {lv['both_and_equal']}",
             f"where the value differs: {_counts({k: v for k, v in lv['difference_by_size'].items() if v})}; mean {lv['mean_absolute_difference']}, largest {lv['largest_difference']}",
             f"gates that changed (seconds): {_counts(rep['gates_that_changed'])}",
             f"decisions: as handed {d['as_handed']}, as published {d['as_published']}; the same {d['same']}; only as handed {d['only_as_handed']}; "
             f"only as published {d['only_as_published']}; changed {d['changed']}",
             f"modelled edge of the decisions that differ (dollars a contract, summed): {_counts(d['modelled_edge'])}",
             f"settlement P&L IF FILLED IN FULL AT THE LIMIT (a bound, not a fill simulation): as handed {fl['as_handed']:.4f}, as published {fl['as_published']:.4f}, "
             f"published minus handed {fl['published_minus_handed']:.4f}; markets without a result left out: {fl['markets_without_a_result_left_out']}"]
    for k, v in d["reasons_where_they_differ"].items():
        lines.append(f"  {v} x  {k}")
    for m in rep["by_market"][:10]:
        lines.append(f"  {m['market']}: ladder value differs in {m['seconds_where_the_ladder_value_differs']} of {m['seconds']} seconds; decisions that differ {m['decisions_that_differ']}")
    for h, note in (rep.get("published_side_notes") or {}).items():
        lines.append(f"  hour {h}: the listing as last seen is refused by the frozen code ({note}); the published side has no ladder value there")
    lines.append(rep["disclaimer"])
    return "\n".join(lines)


def render_sensitivity(rep: dict) -> str:
    """`ladder_study.py sensitivity`'s report as the text `kt ladder sensitivity` prints."""
    b = rep["without_a_delay"]
    lines = [rep["what"], f"MODEL PIN: {rep.get('model_pin')}",
             f"without a delay: {b['seconds']} seconds, {b['seconds_with_a_ladder_value']} with a ladder value, {b['orders_decided']} orders, "
             f"{b['orders_with_fills']} with fills, net {b['net_dollars_direct_member']:.4f} (equals the handoff's own ledger: {b['equals_the_handoffs_ledger']})",
             "LATE: " + rep["the_two_forms"]["late"],
             "  delay  with a value  lost value  orders  lost  gained  changed  with fills      net  net - base"]
    for r in rep["late"]:
        lines.append(f"  {r['delay_s']:>3} s  {r['seconds_with_a_ladder_value']:>12}  {r['seconds_that_lost_their_ladder_value']:>10}  {r['orders_decided']:>6}  "
                     f"{r['decisions_lost']:>4}  {r['decisions_gained']:>6}  {r['decisions_changed']:>7}  {r['orders_with_fills']:>10}  "
                     f"{r['net_dollars_direct_member']:>7.4f}  {r['net_minus_the_run_without_a_delay']:>+10.4f}")
    lines += ["STALE: " + rep["the_two_forms"]["stale"],
              "  delay  value changed  largest change  orders  lost  gained  changed  with fills      net  net - base"]
    for r in rep["stale"]:
        lines.append(f"  {r['delay_s']:>3} s  {r['seconds_whose_ladder_value_changed']:>13}  {r['largest_change_of_the_ladder_value']:>14.4f}  {r['orders_decided']:>6}  "
                     f"{r['decisions_lost']:>4}  {r['decisions_gained']:>6}  {r['decisions_changed']:>7}  {r['orders_with_fills']:>10}  "
                     f"{r['net_dollars_direct_member']:>7.4f}  {r['net_minus_the_run_without_a_delay']:>+10.4f}")
    lines += [f"the study's own checks: {rep['self_checks']}   (the re-pricing against complete reruns of the chain: {rep['revalue_against_complete_reruns']['result']})",
              rep["disclaimer"]]
    return "\n".join(lines)
