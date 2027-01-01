"""Live integrity checks for the options input, as an executable SPECIFICATION. Standard library only.

NOT AN ADAPTER. Nothing here opens a connection or names a host. Its one caller outside the tests is the DISABLED
Deribit adapter (`strategy_a/deribit.py`), which no mode, command, service or startup path enables. Deribit stays
blocked (`strategy_a.sources.BLOCKED_HOSTS`) and the options input stays unresolved (`docs/OPTIONS_ADAPTER_SPEC.md`,
section 4).

KEPT APART FROM THE HISTORICAL REFERENCE, on purpose. `option_days.py` reproduces how research's reader cut a day into
requests, provisional readings included. This file decides whether a live record of trades can be relied on. Neither
imports the other. A reading of the reference never loosens a check here, and nothing here changes the reference.
Where the two treat the same copies differently, the tests show both. For example, with two different copies of one
trade the reference keeps the last one, and this record refuses to choose.

WHAT IT IS GIVEN: copies of trades from two routes.
* Stream batches, on numbered connections, so that a reconnect that replays trades is seen as one.
* Completed history answers, one per window [a, b] of integer UTC milliseconds, inclusive, with every final page.
  Answers may overlap earlier ones.
The history is the record. The stream is an earlier copy, used to check the record and to measure receipt. This is the
baseline of `OPTIONS_ADAPTER_SPEC.md`, section 5.

WHAT IT GIVES.
* `take()`: the trades for the strategy. Each execution is handed over at most once, ever, and only once a clean
  history answer holds it. `LiveChain.add_option_trades` weights every row it is handed, so the hand-over is the one
  place where a copy could be weighted twice.
* `health(now_ms)`: whether the input may be relied on now.
* `to_reread()`: the windows that a clean history answer must cover again before the faults about them are cleared.

THE RULES. They are this engine's, not research's: the registered rule never saw a live stream.
* Identity. One trade is one (currency, trade_id): Deribit documents trade_id as unique per currency. trade_seq is
  per instrument: one (instrument, trade_seq) is one trade_id.
* Identical copies are one execution. Copies are identical when every compared field (`COMPARED`: the fields the
  frozen rule reads, trade_seq and the price) is equal after `normal()`. `normal()` treats as equal only differences
  known to be harmless: an absent field and a null one, an integer and a float of the same value. Every other
  difference (another precision of iv, index or price; text where a number is expected) is a conflict until real data
  shows otherwise. The later copies are counted and never handed over again, whether they come from a reconnect, an overlapping
  request, another window, or one route after the other.
* A fault stops reliance on the whole input from the moment it is seen until it is resolved. S3 then has no value, so
  no signal is computed, and the realized-variance value is never used in its place. The faults:
    - a conflicting duplicate: two copies of one trade that differ in a compared field, or two trade_ids with one
      (instrument, trade_seq);
    - a row stamped outside the window of the answer that holds it;
    - a row with an invalid essential field (below), from either route;
    - a screen trade that the stream brought and that a clean history answer covering its stamp does not hold;
    - a history query that failed;
    - a change to the record: an answer that drops or alters a trade the record holds.
* Resolution comes from the record only, never from the stream and never from the passage of time.
    - A fault with a stamp interval is resolved by clean history answers that were received after it was seen and
      that cover the interval.
    - A fault about one trade also needs such an answer to hold that trade.
    - A change to the record cannot be undone in the strategy, which has weighted the trade. Only a fresh start (a
      new record loaded from the history) clears it. The same holds for an invalid stream row without a usable
      trade_id, which no later answer can be matched with.
* An answer with any fault in it is not clean: none of it joins the record.
* Delayed block publication. A Block RFQ trade can be published hours after its stamp. A block trade (either block id
  present) that arrives after its window was confirmed changes no value of the rule, whether it comes by the stream
  or by a later answer: the frozen screen leaves every block trade out of every fit and out of the choice of
  expiries. It is counted and is not a fault. It is not counted as a late screen trade either. A screen trade that
  arrives the same way is a late trade (section 2 of the spec): it is added once a clean answer holds it, and
  counted. A block id that appears on a trade first seen without one, or that changes, is a conflicting duplicate:
  the block id decides whether the trade is in a fit.
* Essential fields, checked on every row:
    - timestamp: an integer of milliseconds;
    - trade_id: text or an integer, not empty;
    - instrument_name: a BTC option by research's own pattern (`strategy_a.sources.deribit_trade_row`);
    - iv, index_price and amount: finite numbers that a float can hold; iv in PERCENT: a positive iv below 1 is refused as a fraction in the
      wrong units (`IV_MIN_PERCENT`, PROVISIONAL); an iv of 0 is valid, and the frozen screen leaves the trade out;
    - direction: "buy" or "sell";
    - trade_seq: an integer;
    - block_trade_id: absent, null or non-empty text (text in research's record). Empty text would count as a block
      id in the frozen screen, which tests for a missing value;
    - block_rfq_id: absent, null or an integer (an integer in research's record: its reader coerced the field to
      numbers, so a text id there would have become missing and the trade a screen trade). Text is refused.
    - block_delayed: absent, null, or an integer not before the trade's own timestamp: the time (ms) a Block RFQ trade
      with delayed publication is published, as the venue documents it (read in search excerpts, 1 January 2027; the
      owner's reading of 23 December had no type). True and false are still accepted. It marks a late publication,
      which keeps the trade's original timestamp and trade_seq. Set on a trade with no block id it is refused: the
      frozen screen decides by the block ids alone, and the two would disagree about whether the trade is in a fit
      (PROVISIONAL).
  A stream row more than a second in the future is invalid too.
* Publication metadata (`PUBLICATION`: block_delayed) is checked and never compared: a copy published late and one
  published on time are the same execution, as are copies received at different times. Receipt is never a field.
* A stream row without a usable trade_id is matched with nothing, so its interval is what is re-read: with a valid
  stamp, the fault is resolved by a clean answer, received after it, that covers that stamp. With no valid stamp
  either, its interval cannot be bounded, and only a fresh start clears it. Whether a valid row is usable (iv, index, strike
  and amount positive, stamped before its expiry) is the frozen rule's own screen, and is left to it.
* An empty answer is not an answer of "no trades" (spec, section 2). An hour or more of confirmed history that a fit
  can read and that holds no trade makes the input unavailable, however finely the hour was cut into requests.
* A row stamped inside the protected window is refused before anything of its batch is kept (`guards`), and so are a
  history window that touches it and a record that would start inside it.

PROVISIONAL: these are this engine's choices, to be confirmed on real data.
* Which fields are compared (`COMPARED`), and which differences `normal()` treats as harmless.
* That a stream row with neither a usable trade_id nor a usable stamp needs a fresh start.
* That a positive iv below 1 percent is in the wrong units.
* The one-second limit on future stamps, and the hour without a trade.
* That an (instrument, trade_seq) names one trade. That is Deribit's documented meaning, not yet seen on its data.
* That block_delayed is a time in milliseconds on the live messages too, and that it appears only on block trades.
"""
from __future__ import annotations

import math
from dataclasses import dataclass

from . import guards
from .engine import Health
from .strategy_a.sources import deribit_trade_row

GRID_MS = 300_000            # the frozen grid: a value every five minutes
MARGIN_MS = 60_000           # the fit at g reads trades stamped at or before g - 60 s
FIT_REACH_MS = 24 * 3_600_000  # and none stamped at or before g - 24 h, the widest window of a fit
EMPTY_MS = 3_600_000         # an hour of confirmed history without any trade is read as unavailable (PROVISIONAL: the hour)
FUTURE_MS = 1_000
IV_MIN_PERCENT = 1.0         # a positive iv below this is a fraction, not percent (PROVISIONAL)
# The fields that decide the ten columns the frozen rule reads, trade_seq and the price (the owner, 22 December 2026).
COMPARED = ("timestamp", "trade_seq", "instrument_name", "iv", "index_price", "amount", "direction", "block_trade_id", "block_rfq_id",
            "price")
BLOCK_IDS = ("block_trade_id", "block_rfq_id")
PUBLICATION = ("block_delayed",)   # checked by `invalid`, never compared: when a trade was published, not what it was


def _int(v) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def _finite(v) -> bool:
    """A number that a float can hold. A whole number too large for one is not (`math.isfinite` raises for it)."""
    try:
        return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)
    except OverflowError:
        return False


def _tid(row):
    tid = row.get("trade_id") if isinstance(row, dict) else None
    return str(tid) if (isinstance(tid, str) and tid) or _int(tid) else None


def invalid(row) -> str | None:
    """The first essential field of `row` that is not valid, or None when all are."""
    if not isinstance(row, dict):
        return "trade (not an object)"
    if not _int(row.get("timestamp")) or row["timestamp"] < 0:
        return "timestamp"
    if _tid(row) is None:
        return "trade_id"
    if deribit_trade_row(row) is None:
        return "instrument_name"
    for k in ("iv", "index_price", "amount"):
        if not _finite(row.get(k)):
            return k
    if 0 < row["iv"] < IV_MIN_PERCENT:
        return "iv (below 1: a fraction, not percent)"
    if row.get("direction") not in ("buy", "sell"):
        return "direction"
    if not _int(row.get("trade_seq")):
        return "trade_seq"
    v = row.get("block_trade_id")                   # text in research's record (astype "string")
    if not (v is None or (isinstance(v, str) and v)):
        return "block_trade_id"
    v = row.get("block_rfq_id")                     # an integer in research's record (to_numeric, Int64): text is refused
    if not (v is None or _int(v)):
        return "block_rfq_id"
    v = row.get("block_delayed")                    # publication metadata: a time in ms (documented), true, false or missing
    if not (v is None or isinstance(v, bool) or (_int(v) and v >= row["timestamp"])):
        return "block_delayed"                      # no trade is published before it was made
    if v is not None and v is not False and not is_block(row):
        return "block_delayed (a late block publication on a trade with no block id)"
    return None


def normal(v):
    """A compared value with the differences known to be harmless taken out: absent and null are both None, and an
    integer equals the float of the same value (Python's own equality). Nothing else is normalized."""
    if isinstance(v, bool):
        return ("bool", v)                           # never equal to 0 or 1
    if isinstance(v, int):
        return float(v) if abs(v) < 2 ** 53 else v
    return v


def compared(row) -> tuple:
    """What two copies must share to be one execution. An absent block id and a null one are the same (both are
    missing to the frozen screen)."""
    return tuple(normal(row.get(k)) for k in COMPARED)


def is_block(row) -> bool:
    return any(row.get(k) is not None for k in BLOCK_IDS)


@dataclass
class Fault:
    why: str
    seen: int                        # the record's event number when it was seen
    lo: int | None = None            # the stamps in doubt, inclusive
    hi: int | None = None
    trade: tuple | None = None       # (currency, trade_id), when the fault is about one trade
    fresh_start: bool = False        # only a new record clears it
    resolved: int | None = None      # the event number that resolved it


class Record:
    """The live record of one currency's option trades from `start_ms` on: the earliest stamp the start-up load must
    hold (24 hours before the start, the widest window of a fit)."""

    def __init__(self, start_ms: int, *, currency: str = "BTC"):
        guards.assert_ts_allowed(int(start_ms), "the start of an options record")
        self.start_ms, self.currency = int(start_ms), currency
        self.n = 0                                   # events: every batch, answer and failure
        self.held: dict = {}                         # key -> the record's copy, from clean answers
        self.held_at: dict = {}                      # key -> the last clean answer holding it
        self.seq: dict = {}                          # (instrument, trade_seq) -> key, for the record's copies
        self.pending: dict = {}                      # key -> (the first stream copy, its receipt), not yet held
        self.withheld: set = set()                   # held, but not handed over while a fault about it stands
        self.handed: set = set()                     # every key ever handed over
        self.out: list = []                          # (row, received_ms) not yet taken
        self.clean: list = []                        # (a, b, event) of clean answers
        self.faults: list[Fault] = []
        self.counts: dict = {}
        self.noted: set = set()

    # ------------------------------------------------------------------------------------------------ the routes
    def stream(self, conn: int, rows: list, received_ms: int) -> None:
        """One stream batch, received on connection `conn` at `received_ms`."""
        self._refuse_protected(rows)
        self.n += 1
        for r in rows:
            why = invalid(r)
            if why is None and r["timestamp"] > received_ms + FUTURE_MS:
                why = "timestamp (more than a second in the future)"
            k = self._key(r)
            if why:
                self._count("invalid rows")
                # a stamp that is itself in doubt says nothing about where the trade lies; a row with neither a usable id
                # nor a usable stamp cannot be bounded, and only a fresh start clears it
                ts = r["timestamp"] if not why.startswith(("timestamp", "trade (")) else None
                self._fault(f"a stream row on connection {conn} with an invalid {why}", ts, ts, trade=k, fresh_start=k is None and ts is None)
                continue
            ts = r["timestamp"]
            held, first = self.held.get(k), self.pending.get(k)
            if held is not None or first is not None:
                other = held if held is not None else first[0]
                if compared(other) == compared(r):
                    self._count("repeated copies (stream)")
                else:
                    self._fault(f"a stream copy on connection {conn} that differs from an earlier copy of trade {k[1]}",
                                min(ts, other["timestamp"]), max(ts, other["timestamp"]), trade=k)
                continue
            if self._seq_taken(r, k):
                self._fault(f"a stream copy on connection {conn} with the sequence number of another trade", ts, ts, trade=k)
                continue
            self.pending[k] = (r, int(received_ms))
            if self._covered(ts):                    # its window was confirmed without it
                if is_block(r):
                    self._count("block trades published after their window was confirmed", k)
                else:
                    self._fault(f"a screen trade on connection {conn} that the record does not hold, stamped in a window "
                                "already confirmed", ts, ts, trade=k)

    def answer(self, a: int, b: int, rows: list, received_ms: int) -> bool:
        """A completed history answer for [a, b] (every final page), received at `received_ms`. True when it is clean
        and joins the record."""
        a, b = int(a), int(b)
        if a > b:
            raise ValueError(f"a history window [{a}, {b}] that ends before it begins")
        if a < guards.PROTECTED_END_MS and b >= guards.PROTECTED_START_MS:
            raise guards.IsolationError(f"an options history window [{a}, {b}] that touches the protected December 2026 window")
        self._refuse_protected(rows)
        self.n += 1
        n, found, copies, seqs = self.n, [], {}, {}
        for r in rows:
            why = invalid(r)
            if why:
                found.append(dict(why=f"an invalid {why} in the history answer for [{a}, {b}]", lo=a, hi=b))
                continue
            k, ts = self._key(r), r["timestamp"]
            if not a <= ts <= b:
                found.append(dict(why=f"a row stamped {ts}, outside the window of the history answer for [{a}, {b}]",
                                  lo=min(a, ts), hi=max(b, ts)))
                continue
            if k in copies:
                if compared(copies[k]) == compared(r):
                    self._count("repeated copies (history)")
                else:
                    found.append(dict(why=f"two different copies of trade {k[1]} in the history answer for [{a}, {b}]", lo=a, hi=b))
                continue
            s = (r["instrument_name"], r["trade_seq"])
            if seqs.get(s, k) != k or self.seq.get(s, k) != k:
                found.append(dict(why=f"two trades with one sequence number in the history answer for [{a}, {b}]", lo=a, hi=b))
                continue
            copies[k], seqs[s] = r, k
        if not found:                                # the record is compared only with an answer that is clean in itself
            for k, r in copies.items():
                h = self.held.get(k)
                if h is not None and compared(h) != compared(r):
                    found.append(dict(why=f"the history changed trade {k[1]}, which the record holds", trade=k, fresh_start=True))
            for k, h in self.held.items():
                if a <= h["timestamp"] <= b and k not in copies:
                    found.append(dict(why=f"the history no longer holds trade {k[1]}, which the record holds", trade=k, fresh_start=True))
        if found:
            self._count("history answers not clean")
            for f in found:
                self._fault(**f)
            return False
        self.clean.append((a, b, n))
        if not copies:
            self._count("empty history answers")
        for k, r in sorted(copies.items(), key=lambda kv: (kv[1]["timestamp"], kv[1]["trade_seq"], kv[0][1])):
            if k in self.held:
                self._count("repeated copies (history)")
                self.held_at[k] = n
                continue
            late = self._covered(r["timestamp"], before=n)
            first = self.pending.pop(k, None)
            self.held[k], self.held_at[k] = r, n
            self.seq[(r["instrument_name"], r["trade_seq"])] = k
            if first is None:
                self._count("held by the history and not brought by the stream")
            elif compared(first[0]) != compared(r) and not self._open_about(k):
                self._fault(f"a stream copy of trade {k[1]} that differs from the record", min(r["timestamp"], first[0]["timestamp"]),
                            max(r["timestamp"], first[0]["timestamp"]), trade=k)
            if late:
                self._count("block trades published after their window was confirmed" if is_block(r)
                            else "screen trades added after their window was confirmed (late)", k)
            if self._open_about(k):
                self.withheld.add(k)
            else:
                self._hand(k, received_ms)
        for k, (r, _) in list(self.pending.items()):
            if a <= r["timestamp"] <= b:             # a clean answer covering its stamp does not hold it
                if is_block(r):
                    self._count("block trades brought by the stream and not yet held by the history", k)
                elif not self._open_about(k):
                    self._fault(f"a screen trade the stream brought (trade {k[1]}) that the history does not hold",
                                r["timestamp"], r["timestamp"], trade=k)
        self._resolve(received_ms)
        return True

    def failed(self, a: int, b: int, why: str) -> None:
        """A history query for [a, b] that failed: refused, rate limited, unreadable, or out of attempts."""
        self.n += 1
        self._fault(f"the history query for [{int(a)}, {int(b)}] failed ({why})", int(a), int(b))

    # ---------------------------------------------------------------------------------------------- what it gives
    def take(self) -> list:
        """The trades newly handed over to the strategy: (row, received_ms), each execution once, ever."""
        out, self.out = self.out, []
        return out

    def open_faults(self) -> list[Fault]:
        return [f for f in self.faults if f.resolved is None]

    def to_reread(self) -> list[tuple[int, int]]:
        """The stamp intervals that a clean answer must cover again, for the faults that such an answer can clear."""
        return [(f.lo, f.hi) for f in self.open_faults() if not f.fresh_start and f.lo is not None]

    def edge(self) -> int | None:
        """The last stamp up to which clean answers cover every millisecond from `start_ms`."""
        end = self.start_ms - 1
        for a, b, _ in sorted(self.clean):
            if a > end + 1:
                break
            end = max(end, b)
        return None if end < self.start_ms else end

    def health(self, now_ms: int) -> Health:
        """May the input be relied on at `now_ms`? Usable as one of `strategy_a.live.RawHub.checks`."""
        tail = "no signal is computed, and the realized-variance value is never used in its place"
        faults = self.open_faults()
        if faults:                                   # the one that only a fresh start clears is named first
            f = next((f for f in faults if f.fresh_start), faults[0])
            fix = "only a fresh start from the history clears it" if f.fresh_start else "until a clean history answer resolves it"
            more = f" (and {len(faults) - 1} other open fault(s))" if len(faults) > 1 else ""
            return Health(False, f"options record: {f.why}{more}; {fix}: {tail}")
        g = int(now_ms) // GRID_MS * GRID_MS
        need, edge = g - MARGIN_MS, self.edge()
        if edge is None or edge < need:
            have = "nothing confirmed yet" if edge is None else f"confirmed only to {edge}"
            return Health(False, f"options record: {have}, and the value for grid time {g} needs every trade to {need}: {tail}")
        # An empty answer is not an answer of "no trades" (spec, section 2), however finely the hours were cut into
        # requests: the longest run of confirmed milliseconds that a fit at g can read and that holds no trade.
        lo = max(self.start_ms, g - FIT_REACH_MS + 1)
        if need >= lo:
            fences = [lo - 1] + sorted(h["timestamp"] for h in self.held.values() if lo <= h["timestamp"] <= need) + [need + 1]
            run, at = max((b - a - 1, a + 1) for a, b in zip(fences, fences[1:]))
            if run >= EMPTY_MS:
                return Health(False, f"options record: {run // 60_000} minutes of confirmed history from {at} hold no trade; an empty "
                                     f"answer is read as unavailable, never as an empty market: {tail}")
        return Health(True, "")

    # ----------------------------------------------------------------------------------------------------- inside
    def _key(self, row):
        tid = _tid(row)
        return None if tid is None else (self.currency, tid)

    def _count(self, what: str, trade=None) -> None:
        """One more `what`; once per trade when the trade is named."""
        if trade is not None:
            if (what, trade) in self.noted:
                return
            self.noted.add((what, trade))
        self.counts[what] = self.counts.get(what, 0) + 1

    def _open_about(self, k) -> bool:
        return any(f.trade == k and f.resolved is None for f in self.faults)

    def _fault(self, why: str, lo=None, hi=None, *, trade=None, fresh_start=False) -> None:
        self.faults.append(Fault(why, self.n, lo, hi, trade, fresh_start))

    def _covered(self, ts: int, *, before: int | None = None) -> bool:
        return any(a <= ts <= b for a, b, m in self.clean if before is None or m < before)

    def _seq_taken(self, row, k) -> bool:
        s = (row["instrument_name"], row["trade_seq"])
        if self.seq.get(s, k) != k:
            return True
        return any(k2 != k and (r["instrument_name"], r["trade_seq"]) == s for k2, (r, _) in self.pending.items())

    def _hand(self, k, received_ms: int) -> None:
        if k in self.handed:                         # never twice
            return
        self.handed.add(k)
        self.out.append((self.held[k], int(received_ms)))

    def _resolve(self, received_ms: int) -> None:
        for f in self.faults:
            if f.resolved is not None or f.fresh_start:
                continue
            later = sorted((a, b) for a, b, m in self.clean if m > f.seen)
            if f.lo is not None and not _covers(later, f.lo, f.hi):
                continue
            if f.trade is not None and self.held_at.get(f.trade, -1) <= f.seen:
                continue
            f.resolved = self.n
        for k in sorted(self.withheld, key=lambda k: k[1]):
            if not self._open_about(k):
                self.withheld.discard(k)
                self._hand(k, received_ms)

    def _refuse_protected(self, rows) -> None:
        for r in rows:
            ts = r.get("timestamp") if isinstance(r, dict) else None
            if _int(ts):
                guards.assert_ts_allowed(ts, "an option trade")


def _covers(intervals: list, lo: int, hi: int) -> bool:
    """Do the sorted inclusive intervals cover every millisecond of [lo, hi]?"""
    end = lo - 1
    for a, b in intervals:
        if a > end + 1:
            break
        end = max(end, b)
    return end >= hi
