"""Spot minutes on disk: Coinbase BTC-USD one-minute candles [t, low, high, open, close], the variance clock's input.

The clock reads seven days of minutes, and for each of those days a seasonal profile made from the 56 days before it
(frozen `e018.clock`): 63 days back from today. A strategy process holds them in memory only, so they are kept here
from one process to the next and handed to each new process whole (`load`, from a UTC midnight, because the clock's
profiles are made of whole days).

Two origins, both the venue's own trades:

  stream   built by `live.MinuteBuilder` from the trades of a minute it watched whole;
  rest     the venue's public candle history, which is what research used.

A minute the stream could not vouch for is asked of the history; so, later and in batches, is every minute the
stream did supply. A `rest` candle then takes the place of the `stream` candle FOR LATER PROCESSES, and how many
differed is counted; the running strategy process keeps the copy it was first given.

A minute with no candle is an empty row to the rule, as the handoff says it must be, and the rule has no value while
a seven-day window holds one. So a minute the history does not return is not given up lightly: five minutes after it
ended it is noted as absent, and it is asked for again after 5, 10, 20 ... minutes (at most six hours apart) until it
is eight days old. A minute the stream had built and the history does not return is kept as built.

Nothing stamped inside the protected window can be stored or asked for: `put` refuses it, and `Backfill` steps
around it whatever it is told to fetch.
"""
from __future__ import annotations

import json
import sqlite3

from .. import guards
from . import sources

DAY_S = 86_400
NS = 1_000_000_000
LOAD_DAYS = 64                      # whole days before today handed to a new strategy process (63 are read; one to spare)
WEEK_MIN = 10_080
ORIGINS = ("stream", "rest")
AGAIN_FIRST_S, AGAIN_MOST_S = 300, 21_600   # an absent minute is asked for again after 5, 10, 20 ... minutes, six hours at most,
GIVE_UP_S = 8 * DAY_S                       # until it is eight days old: it has then left the seven-day window
NEVER = 1 << 62
KEPT = "stream, absent from the history"
SCHEMA = """
CREATE TABLE IF NOT EXISTS minutes (t INTEGER PRIMARY KEY, low REAL NOT NULL, high REAL NOT NULL, open REAL NOT NULL, close REAL NOT NULL,
                                    source TEXT NOT NULL, received_s INTEGER NOT NULL);
CREATE INDEX IF NOT EXISTS minutes_unchecked ON minutes (t) WHERE source = 'stream';
CREATE TABLE IF NOT EXISTS absent (t INTEGER PRIMARY KEY, asked_s INTEGER NOT NULL, tries INTEGER NOT NULL, again_s INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS notes (key TEXT PRIMARY KEY, value TEXT NOT NULL);
"""


def protected_minute(t: int) -> bool:
    """Whether any instant of the minute beginning at second `t` lies inside the protected window."""
    return guards.is_protected_ts(t * 1000) or guards.is_protected_ts(t * 1000 + 59_999)


def outside_window(a: int, b: int) -> list[tuple[int, int]]:
    """The parts of the minutes [a, b) that lie wholly outside the protected window."""
    lo, hi = guards.PROTECTED_START_MS // 1000 // 60 * 60, -(-guards.PROTECTED_END_MS // 1000 // 60) * 60
    return [(x, y) for x, y in ((a, min(b, lo)), (max(a, hi), b)) if x < y]


def _runs(minutes) -> list[tuple[int, int]]:
    out: list = []
    for t in minutes:
        if out and out[-1][1] == t:
            out[-1][1] = t + 60
        else:
            out.append([t, t + 60])
    return [(a, b) for a, b in out]


class MinuteStore:
    def __init__(self, path: str, *, readonly: bool = False):
        self.path, self.readonly = path, readonly
        self.db = sqlite3.connect(f"file:{path}?mode=ro", uri=True) if readonly else sqlite3.connect(path)
        if not readonly:
            self.db.executescript(SCHEMA)
            self.db.commit()

    def close(self) -> None:
        self.db.close()

    # ---- writing ---------------------------------------------------------------------------------
    def put(self, rows, source: str, received_s: int) -> list[list]:
        """Store candles [t, low, high, open, close]. Returns the rows of minutes that had no candle before."""
        if source not in ORIGINS:
            raise ValueError(f"unknown origin {source!r}")
        rows = [[int(r[0]), float(r[1]), float(r[2]), float(r[3]), float(r[4])] for r in rows]
        for r in rows:
            if r[0] % 60:
                raise ValueError(f"a minute must begin on a whole minute, not at {r[0]}")
            if not all(0 < v < float("inf") for v in r[1:]):
                raise ValueError(f"a candle at {r[0]} with a price no trade can have")
            if protected_minute(r[0]):
                raise guards.IsolationError(f"a spot minute at {r[0]} lies inside the protected December 2026 window: not stored")
        new = []
        with self.db:
            for r in rows:
                old = self.db.execute("SELECT low, high, open, close, source FROM minutes WHERE t=?", (r[0],)).fetchone()
                if old is None:
                    self.db.execute("INSERT INTO minutes VALUES (?,?,?,?,?,?,?)", (*r, source, int(received_s)))
                    self.db.execute("DELETE FROM absent WHERE t=?", (r[0],))
                    new.append(r)
                elif source == "rest" and old[4] != "rest":      # the venue's own candle takes the stream's place
                    self._count("stream_minutes_checked_against_the_history")
                    if list(old[:4]) != r[1:]:
                        self._count("stream_minutes_that_differed_from_the_history")
                        if old[3] != r[4]:
                            self._count("of_those_with_a_different_close")
                            self._largest("largest_close_difference_bp", abs(old[3] / r[4] - 1) * 1e4)
                    self.db.execute("UPDATE minutes SET low=?, high=?, open=?, close=?, source=?, received_s=? WHERE t=?", (*r[1:], source, int(received_s), r[0]))
                elif source == old[4] and list(old[:4]) != r[1:]:
                    self._count(f"second_copies_from_the_{source}_that_differed")      # the first copy of an origin stays
        return new

    def _count(self, key: str, by: int = 1) -> None:
        self.db.execute("INSERT INTO notes VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = CAST(CAST(value AS INTEGER) + ? AS TEXT)", (key, str(by), by))

    def _largest(self, key: str, value: float) -> None:
        old = self.db.execute("SELECT value FROM notes WHERE key=?", (key,)).fetchone()
        if old is None or float(old[0]) < value:
            self.db.execute("INSERT OR REPLACE INTO notes VALUES (?, ?)", (key, repr(round(value, 4))))

    def not_in_the_history(self, minutes, asked_s: int) -> tuple[int, int]:
        """Minutes the venue's history did not return. One the stream had built is kept as built and not asked for
        again; one with no candle at all is noted as absent, with the second it will be asked for again. Returns how
        many of each were newly so."""
        kept = gone = 0
        with self.db:
            for t in minutes:
                old = self.db.execute("SELECT source FROM minutes WHERE t=?", (int(t),)).fetchone()
                if old is None:
                    tries = (self.db.execute("SELECT tries FROM absent WHERE t=?", (int(t),)).fetchone() or (0,))[0] + 1
                    again = NEVER if asked_s - int(t) >= GIVE_UP_S else int(asked_s) + min(AGAIN_MOST_S, AGAIN_FIRST_S << min(tries - 1, 20))
                    self.db.execute("INSERT OR REPLACE INTO absent VALUES (?,?,?,?)", (int(t), int(asked_s), tries, again))
                    gone += tries == 1
                elif old[0] == "stream":
                    self.db.execute("UPDATE minutes SET source=? WHERE t=?", (KEPT, int(t)))
                    self._count("stream_minutes_the_history_does_not_have")
                    kept += 1
        return kept, gone

    # ---- reading ---------------------------------------------------------------------------------
    def load(self, from_s: int, to_s: int | None = None) -> list[list]:
        q = "SELECT t, low, high, open, close FROM minutes WHERE t >= ?" + ("" if to_s is None else " AND t < ?") + " ORDER BY t"
        return [list(r) for r in self.db.execute(q, (from_s,) if to_s is None else (from_s, to_s))]

    @staticmethod
    def load_from(now_s: int) -> int:
        """The UTC midnight a new strategy process is given minutes from."""
        return (now_s // DAY_S - LOAD_DAYS) * DAY_S

    def missing(self, from_s: int, to_s: int) -> list[tuple[int, int]]:
        """Runs [a, b) of minutes in [from_s, to_s) that have neither a candle nor a note that the venue has none."""
        a, b = -(-from_s // 60) * 60, to_s // 60 * 60
        if a >= b:
            return []
        have = [r[0] for r in self.db.execute("SELECT t FROM minutes WHERE t >= ? AND t < ? UNION SELECT t FROM absent WHERE t >= ? AND t < ? ORDER BY 1", (a, b, a, b))]
        out, at = [], a
        for t in have:
            if t > at:
                out.append((at, t))
            at = t + 60
        if at < b:
            out.append((at, b))
        return out

    def due_again(self, from_s: int, now_s: int) -> list[tuple[int, int]]:
        """Runs of minutes noted as absent that are due to be asked for once more."""
        return _runs(r[0] for r in self.db.execute("SELECT t FROM absent WHERE t >= ? AND again_s <= ? ORDER BY t", (from_s, now_s)))

    def unchecked(self, from_s: int, to_s: int) -> list[tuple[int, int]]:
        """Runs [a, b) of minutes in [from_s, to_s) that the stream built and the history has not been asked about."""
        return _runs(r[0] for r in self.db.execute("SELECT t FROM minutes WHERE t >= ? AND t < ? AND source='stream' ORDER BY t", (from_s, to_s // 60 * 60)))

    def notes(self) -> dict:
        return dict(self.db.execute("SELECT key, value FROM notes"))

    def coverage(self, now_s: int) -> dict:
        """What the clock would be given now, and what it still lacks. Numbers of minutes only: no price is shown."""
        end, first = now_s // 60 * 60, self.load_from(now_s)
        row = self.db.execute("SELECT MIN(t), MAX(t), COUNT(*), SUM(source='rest'), SUM(source='stream'), SUM(source=?) FROM minutes WHERE t >= ? AND t < ?", (KEPT, first, end)).fetchone()
        absent = self.db.execute("SELECT COUNT(*) FROM absent WHERE t >= ? AND t < ?", (first, end)).fetchone()[0]
        week = end - WEEK_MIN * 60
        in_week = self.db.execute("SELECT COUNT(*) FROM minutes WHERE t >= ? AND t < ?", (week, end)).fetchone()[0]
        holes = self.missing(max(first, row[0] or first), end)
        days = [r[0] for r in self.db.execute("SELECT t / 86400 FROM minutes WHERE t >= ? AND t < ? GROUP BY 1 HAVING COUNT(*) = 1440", (first, end // DAY_S * DAY_S))]
        notes = self.notes()
        # the clock's own arithmetic: a window is whole when it holds 10,080 returns, which takes one more minute before it
        whole_week = in_week == WEEK_MIN and self.db.execute("SELECT 1 FROM minutes WHERE t = ?", (week - 60,)).fetchone() is not None
        return dict(first_minute=row[0], last_minute=row[1], minutes=row[2], from_the_venues_history=row[3] or 0, from_the_stream_not_yet_checked=row[4] or 0,
                    from_the_stream_and_absent_from_the_history=row[5] or 0, absent_at_the_venue=absent,
                    runs_still_missing=len(holes), minutes_still_missing=sum((b - a) // 60 for a, b in holes),
                    seven_day_window_whole=whole_week, minutes_in_the_last_seven_days=in_week, of=WEEK_MIN,
                    whole_days_on_hand=len(days), whole_days_the_clock_reads=63,
                    seasonal_profile="none yet (fewer than 7 whole earlier days: the frozen clock uses a factor of one)" if len(days) < 7
                    else ("from fewer days than research had" if len(days) < 63 else "from as many days as the frozen clock reads"),
                    stream_minutes_checked_against_the_history=int(notes.get("stream_minutes_checked_against_the_history", 0)),
                    stream_minutes_that_differed_from_the_history=int(notes.get("stream_minutes_that_differed_from_the_history", 0)),
                    of_those_with_a_different_close=int(notes.get("of_those_with_a_different_close", 0)),
                    largest_close_difference_bp=float(notes.get("largest_close_difference_bp", 0)),
                    stream_minutes_the_history_does_not_have=int(notes.get("stream_minutes_the_history_does_not_have", 0)))


class Backfill:
    """Asks the venue's public candle history for minutes the record lacks (the warm-up before this process began, and
    minutes the stream could not vouch for), then once more for minutes it did not return, and last for the minutes
    the stream did build, so that the record kept for later processes is the venue's own. One request at a time.
    `plan` and `on_answer` run in the pump's thread; `request` is all the poller's thread reads. The newest gap is
    filled first: the short windows come back before the week does."""

    CHUNK = 299                      # minutes asked at once: the venue returns at most 300 candles, and whether it counts the
                                     # candle at the range's end is not known here (`live.candle_fetch`); 299 fits either way
    SETTLE_S = 5                     # a minute is asked for this long after it ended, not before
    ABSENT_AFTER_S = 300             # not in the history this long after it ended: the venue has no candle for it
    AGAIN_S = 15                     # a minute asked for and not answered is not asked for again sooner
    CHECK_AFTER_S = 300              # a minute the stream built is checked against the history this long after it ended,
    CHECK_BATCH = 30                 # once this many are waiting,
    CHECK_AT_LATEST_S = 3_600        # or the oldest has waited this long

    def __init__(self, store: MinuteStore, hub, *, earliest_s: int):
        self.store, self.hub, self.earliest_s = store, hub, int(earliest_s)
        self.want: tuple[int, int] | None = None
        self.solid_to = 0                                   # nothing is missing before this minute (and nothing is ever removed)
        self.asked_at: dict[int, int] = {}                  # minute -> second it was last asked for, while still unanswered
        self.counts = {"requests_answered": 0, "minutes_stored": 0, "minutes_the_venue_does_not_have": 0, "stream_minutes_replaced_or_confirmed": 0,
                       "stream_minutes_kept_as_built": 0, "unreadable_answers": 0, "rows_refused_as_protected": 0}

    def _ask(self, a: int, b: int, now_s: int) -> bool:
        minutes = [t for t in range(a, b, 60) if now_s - self.asked_at.get(t, -10**12) >= self.AGAIN_S]
        if not minutes:
            return False
        self.want = (minutes[0], minutes[-1] + 60)
        for t in range(*self.want, 60):
            self.asked_at[t] = now_s
        return True

    def plan(self, now_s: int) -> None:
        if self.want is not None:
            return
        first = max(self.earliest_s, MinuteStore.load_from(now_s))
        gaps = [g for a, b in self.store.missing(max(first, self.solid_to), now_s - self.SETTLE_S) for g in outside_window(a, b)]
        self.solid_to = gaps[0][0] if gaps else max(first, self.solid_to, (now_s - self.SETTLE_S) // 60 * 60)
        for a, b in reversed(gaps):
            if self._ask(max(a, b - self.CHUNK * 60), b, now_s):
                return
        for a, b in reversed(self.store.due_again(first, now_s)):
            if self._ask(max(a, b - self.CHUNK * 60), b, now_s):
                return
        runs = self.store.unchecked(first, now_s - self.CHECK_AFTER_S)
        if runs and (sum(b - a for a, b in runs) >= self.CHECK_BATCH * 60 or runs[0][0] + 60 <= now_s - self.CHECK_AT_LATEST_S):
            a, b = runs[0]
            self._ask(a, min(b, a + self.CHUNK * 60), now_s)

    def request(self) -> tuple[int, int] | None:
        return self.want

    def on_answer(self, raw: str, stamp: int, number: int = 0) -> None:
        """`raw` is {"asked": [a, b], "candles": [[time, low, high, open, close, volume], ...]} or {} (nothing was asked)."""
        try:
            d = json.loads(raw)
            asked = d.get("asked") if isinstance(d, dict) else None
            if not asked:
                return
            a, b = int(asked[0]), int(asked[1])
            rows = [r for r in sources.coinbase_candle_rows(d.get("candles") or []) if a <= r[0] < b and r[0] % 60 == 0 and all(0 < v < float("inf") for v in r[1:])]
        except (ValueError, TypeError, IndexError):
            self.counts["unreadable_answers"] += 1
            self.want = None
            return
        now_s = stamp // NS
        allowed = [r for r in rows if not protected_minute(r[0])]
        self.counts["rows_refused_as_protected"] += len(rows) - len(allowed)
        before = int(self.store.notes().get("stream_minutes_checked_against_the_history", 0))
        new = self.store.put(allowed, "rest", now_s)
        got = {r[0] for r in rows}
        late = [t for t in range(a, b, 60) if t not in got and not protected_minute(t) and now_s - (t + 60) >= self.ABSENT_AFTER_S]
        kept, gone = self.store.not_in_the_history(late, now_s)
        self.counts["requests_answered"] += 1
        self.counts["minutes_stored"] += len(new)
        self.counts["minutes_the_venue_does_not_have"] += gone
        self.counts["stream_minutes_kept_as_built"] += kept
        self.counts["stream_minutes_replaced_or_confirmed"] += int(self.store.notes().get("stream_minutes_checked_against_the_history", 0)) - before
        for t in list(got) + late:
            self.asked_at.pop(t, None)
        if new:
            self.hub.on_slow("minutes", stamp // 1_000_000, rows=new)
        if self.want == (a, b):
            self.want = None

    def report(self) -> dict:
        return dict(self.counts, waiting_for_an_answer=self.want is not None)
