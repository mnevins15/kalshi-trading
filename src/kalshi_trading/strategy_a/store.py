"""Spot minutes on disk: Coinbase BTC-USD one-minute candles [t, low, high, open, close], the variance clock's input.

The clock reads seven days of minutes, and for each of those days a seasonal profile made from the 56 days before it
(frozen `e018.clock`): 63 days back from today. A strategy process holds them in memory only, so they are kept here
from one process to the next and handed to each new process whole (`load`, from a UTC midnight, because the clock's
profiles are made of whole days).

Exactly how far back (measured on made-up minutes with the frozen code, `strategy_a/clock_study.py`): a second reads
its own minute's seasonal factor and the means of the last minute that had CLOSED, whose seven-day window always
touches the seventh day before today and never the eighth (in the first minute of a day it is exactly the seven days
before today). So the days read are the 63 whole UTC days before today (`CLOCK_DAYS`), and ONE MINUTE more: the
oldest of those days needs the minute before it for its first return. Without that minute the day's first quarter
hour is incomplete, the profile made from it shifts, and the seven-day mean differs in the fifth digit. The history
is therefore 63 days and one minute, and a process is handed 64 whole days (`LOAD_DAYS`).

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

The separate history mode (`modes/backfill.py`) adds three things here: `read_answer`, which reads an answer of the
venue's history strictly and counts what it leaves out (a stamp off the minute, a row outside what was asked, a second
copy, prices no candle can have); `revise`, which stores a candle that was asked for a second time and keeps both
copies where the venue changed it; and `history`, which says day by day how much of the 63 days the clock reads is on
hand. A day counts as on hand with at most `ABSENT_DAY_MOST` minutes the venue has no candle for: more than that is not
accepted without a look, whoever noted them. Every write is one transaction that begins by taking the record's write
lock, so that the history mode and a live run can use one record at the same time without either acting on what the
other has since changed.
"""
from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager

from .. import guards
from . import sources

DAY_S = 86_400
NS = 1_000_000_000
CLOCK_DAYS = 63                     # whole days before today that a second reads: seven days of means, each day's profile from the 56 before it
LOAD_DAYS = 64                      # whole days before today handed to a new strategy process: CLOCK_DAYS, and the day whose last minute gives
#                                     the oldest of them its first return
ABSENT_CONFIRMED = 2                # a minute counts as one the venue has no candle for once it was asked for twice and not returned
ABSENT_DAY_MOST = 60                # a day with more such minutes is NOT on hand: an hour without a candle in one day is not accepted
#                                     without a look (a request the venue answers with nothing would otherwise read as a whole history).
#                                     A PRELIMINARY ENGINEERING SETTING, not part of the frozen rule; raising it is a reviewed change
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
CREATE TABLE IF NOT EXISTS revisions (id INTEGER PRIMARY KEY, t INTEGER NOT NULL,
                                      was_low REAL NOT NULL, was_high REAL NOT NULL, was_open REAL NOT NULL, was_close REAL NOT NULL, was_received_s INTEGER NOT NULL,
                                      low REAL NOT NULL, high REAL NOT NULL, open REAL NOT NULL, close REAL NOT NULL, received_s INTEGER NOT NULL);
"""
ANSWER_COUNTS = ("rows_that_cannot_be_read", "rows_not_on_a_whole_minute", "rows_of_the_protected_window", "rows_outside_what_was_asked",
                 "rows_with_prices_no_candle_can_have", "rows_repeated_in_an_answer", "minutes_with_two_different_candles_in_one_answer")


def protected_minute(t: int) -> bool:
    """Whether any instant of the minute beginning at second `t` lies inside the protected window."""
    return guards.is_protected_ts(t * 1000) or guards.is_protected_ts(t * 1000 + 59_999)


def outside_window(a: int, b: int) -> list[tuple[int, int]]:
    """The parts of the minutes [a, b) that lie wholly outside the protected window."""
    lo, hi = guards.PROTECTED_START_MS // 1000 // 60 * 60, -(-guards.PROTECTED_END_MS // 1000 // 60) * 60
    return [(x, y) for x, y in ((a, min(b, lo)), (max(a, hi), b)) if x < y]


def without_closed(runs, closed) -> list[tuple[int, int]]:
    """The minutes of `runs` ([a, b), whole minutes) that touch none of the intervals `closed` ([from, until) in milliseconds,
    `permissions.Pass.closed`): nothing of one is asked for, nor of the minute it begins or ends in."""
    out = list(runs)
    for x, y in closed:
        lo, hi = x // 60_000 * 60, -(-y // 60_000) * 60
        out = [(p, q) for a, b in out for p, q in ((a, min(b, lo)), (max(a, hi), b)) if p < q]
    return out


class Held:
    """Which minutes a record may hold, and so which may be asked for, kept from an answer or stored. The default,
    `OUTSIDE`, is the owner's date policy: every minute outside the protected window, none inside it. Every record,
    reader and request uses it unless it is handed the one other kind there is: a verified warm-up exception
    (`modes/warmup.Lift`, disabled by default), which holds exactly the minutes of the window that one approved forward
    start needs, in a record of its own (`modes/warmup.STORE`), never in this engine's ordinary record."""
    name = "the owner's date policy (nothing of the protected window)"

    def holds(self, t: int) -> bool:
        return not protected_minute(t)

    def parts(self, a: int, b: int) -> list[tuple[int, int]]:
        """The parts of the minutes [a, b) that this rule lets a record hold."""
        return outside_window(a, b)

    def refusal(self, t: int) -> str:
        return f"a spot minute at {t} lies inside the protected December 2026 window: not stored"


OUTSIDE = Held()


def read_answer(raw: str, held: Held = OUTSIDE) -> tuple[int, int, list[list], dict, set]:
    """An answer of the venue's candle history, read strictly: `{"asked": [a, b], "candles": [[time, low, high, open,
    close, volume], ...]}` as (a, b, rows, counts, unusable). `rows` are [t, low, high, open, close] for minutes of
    [a, b), oldest first, one a minute, where `t` is the FIRST second of the minute (the venue stamps a candle with
    its bucket's start, which is what the frozen loader reads). Left out and counted (`ANSWER_COUNTS`):

      a row that is not a candle; a stamp that is not a whole minute (never rounded to one); a row of the protected
      window; a row outside what was asked (the venue may return candles before the start it was given); a candle whose
      prices no candle can have (not positive and finite, or open or close outside low..high); a second, equal copy of
      a minute; and BOTH copies of a minute that came twice with different prices.

    `unusable` holds the minutes of the last two kinds: the answer spoke of them and nothing can be kept, which is not
    the same as the venue having no candle. Raises ValueError when the answer as a whole cannot be read.

    `held` says which minutes may be kept (`Held`); by default none of the protected window. A row the rule does not
    let this reader keep is counted as a row of the protected window when it lies inside the window, and otherwise as
    a row outside what was asked (a reader under the warm-up exception asks only for minutes of the window)."""
    try:
        d = json.loads(raw)
    except RecursionError as e:                                          # brackets nested without end
        raise ValueError("not an answer of the candle history") from e
    if not isinstance(d, dict) or not isinstance(d.get("asked"), list) or len(d["asked"]) != 2 or not isinstance(d.get("candles"), list):
        raise ValueError("not an answer of the candle history")
    try:
        a, b = int(d["asked"][0]), int(d["asked"][1])
    except (TypeError, ValueError, OverflowError) as e:
        raise ValueError("not an answer of the candle history") from e
    counts, seen, unusable = dict.fromkeys(ANSWER_COUNTS, 0), {}, set()
    for c in d["candles"]:
        try:
            t = c[0]
            if isinstance(t, bool) or not isinstance(t, (int, float)) or t != int(t):      # int() of an infinity raises OverflowError
                raise ValueError("the stamp is not a whole second")
            if any(isinstance(v, bool) for v in c[1:5]):
                raise ValueError("true or false is not a price")
            row = [int(t), float(c[1]), float(c[2]), float(c[3]), float(c[4])]
        except (TypeError, ValueError, IndexError, KeyError, OverflowError):
            counts["rows_that_cannot_be_read"] += 1
            continue
        t, low, high, open_, close = row
        if t % 60:
            counts["rows_not_on_a_whole_minute"] += 1
        elif not held.holds(t):
            counts["rows_of_the_protected_window" if protected_minute(t) else "rows_outside_what_was_asked"] += 1
        elif not a <= t < b:
            counts["rows_outside_what_was_asked"] += 1
        elif not (all(0 < v < float("inf") for v in row[1:]) and low <= min(open_, close) and max(open_, close) <= high):
            counts["rows_with_prices_no_candle_can_have"] += 1
            unusable.add(t)
        else:
            seen.setdefault(t, []).append(row)
    rows = []
    for t in sorted(seen):
        copies = seen[t]
        if any(c != copies[0] for c in copies[1:]):
            counts["minutes_with_two_different_candles_in_one_answer"] += 1
            unusable.add(t)
        elif t not in unusable:
            counts["rows_repeated_in_an_answer"] += len(copies) - 1
            rows.append(copies[0])
    return a, b, rows, counts, unusable


def _day(day: int) -> str:
    from datetime import datetime, timezone
    return datetime.fromtimestamp(day * DAY_S, timezone.utc).strftime("%Y-%m-%d")


def _runs(minutes) -> list[tuple[int, int]]:
    out: list = []
    for t in minutes:
        if out and out[-1][1] == t:
            out[-1][1] = t + 60
        else:
            out.append([t, t + 60])
    return [(a, b) for a, b in out]


class MinuteStore:
    def __init__(self, path: str, *, readonly: bool = False, held: Held = OUTSIDE):
        self.path, self.readonly, self.held = path, readonly, held            # `held`: which minutes this record may hold
        self.db = sqlite3.connect(f"file:{path}?mode=ro", uri=True) if readonly else sqlite3.connect(path)
        if not readonly:
            self.db.executescript(SCHEMA)
            self.db.commit()

    def close(self) -> None:
        self.db.close()

    # ---- writing ---------------------------------------------------------------------------------
    @contextmanager
    def _writing(self):
        """One write, whole or not at all, with the record's write lock held from before its first read: a second
        process on the same record (the history mode beside a live run) waits here, up to the connection's five
        seconds, and then acts on what the first one stored, never on what it read before."""
        self.db.execute("BEGIN IMMEDIATE")
        try:
            yield
        except BaseException:
            self.db.rollback()
            raise
        else:
            self.db.commit()

    def _checked(self, rows) -> list[list]:
        """The rows as [t, low, high, open, close], or an error before anything is written: a stamp off the minute, a
        price no trade can have, a minute this record may not hold (by default, any minute of the protected window)."""
        rows = [[int(r[0]), float(r[1]), float(r[2]), float(r[3]), float(r[4])] for r in rows]
        for r in rows:
            if r[0] % 60:
                raise ValueError(f"a minute must begin on a whole minute, not at {r[0]}")
            if not all(0 < v < float("inf") for v in r[1:]):
                raise ValueError(f"a candle at {r[0]} with a price no trade can have")
            if not self.held.holds(r[0]):
                raise guards.IsolationError(self.held.refusal(r[0]))
        return rows

    def put(self, rows, source: str, received_s: int) -> list[list]:
        """Store candles [t, low, high, open, close]. Returns the rows of minutes that had no candle before."""
        if source not in ORIGINS:
            raise ValueError(f"unknown origin {source!r}")
        if self.held is not OUTSIDE and source != "rest":
            raise guards.IsolationError(f"{self.held.name} holds only the venue's own candle history, not minutes of origin {source!r}")
        rows = self._checked(rows)
        with self._writing():
            return self._put(rows, source, received_s)

    def _put(self, rows, source: str, received_s: int) -> list[list]:
        new = []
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

    def revise(self, rows, received_s: int) -> dict:
        """Store candles of the venue's history that were ASKED FOR A SECOND TIME (the history mode's check of what
        is already kept). A minute with no candle, or with one the stream built, is stored exactly as `put` stores it.
        A minute whose kept candle is the history's own and equal is confirmed. One whose kept candle is the history's
        own and DIFFERENT was revised by the venue: both copies are written to `revisions`, and the later one, which
        is the venue's record now, takes the earlier one's place for later processes. A strategy process that is
        running keeps the copy it was first given (`chain.add_minutes`); a new one is started from the record."""
        rows = self._checked(rows)                                      # refuses a protected minute and an impossible price for the whole batch
        with self._writing():
            kept = {r[0]: self.db.execute("SELECT low, high, open, close, source, received_s FROM minutes WHERE t=?", (r[0],)).fetchone() for r in rows}
            first = [r for r in rows if kept[r[0]] is None or kept[r[0]][4] != "rest"]
            new = self._put(first, "rest", received_s)
            again = [r for r in rows if kept[r[0]] is not None and kept[r[0]][4] == "rest"]
            out = {"new": new, "took_the_streams_place": len(first) - len(new), "confirmed": 0, "revised": []}
            for r in again:
                old = kept[r[0]]
                if list(old[:4]) == r[1:]:
                    out["confirmed"] += 1
                    continue
                self.db.execute("INSERT INTO revisions (t, was_low, was_high, was_open, was_close, was_received_s, low, high, open, close, received_s) "
                                "VALUES (?,?,?,?,?,?,?,?,?,?,?)", (r[0], *old[:4], old[5], *r[1:], int(received_s)))
                self.db.execute("UPDATE minutes SET low=?, high=?, open=?, close=?, received_s=? WHERE t=?", (*r[1:], int(received_s), r[0]))
                self._count("candles_the_venue_revised")
                if old[3] != r[4]:
                    self._count("of_those_revised_with_a_different_close")
                    self._largest("largest_revision_of_a_close_bp", abs(old[3] / r[4] - 1) * 1e4)
                out["revised"].append(r[0])
            if out["confirmed"]:
                self._count("candles_confirmed_by_a_second_request", out["confirmed"])
        return out

    def revisions(self, from_s: int = 0, to_s: int | None = None) -> list[dict]:
        """Candles the venue changed between two requests: both copies, oldest change first. Prices: for the operator."""
        try:
            cur = self.db.execute("SELECT t, was_low, was_high, was_open, was_close, was_received_s, low, high, open, close, received_s FROM revisions "
                                  "WHERE t >= ? AND t < ? ORDER BY id", (from_s, NEVER if to_s is None else to_s))
        except sqlite3.OperationalError as e:
            if "no such table" not in str(e):                           # any other failure is a failure, not "no revisions"
                raise
            return []                                                   # a record made before revisions were kept
        return [dict(t=r[0], was=list(r[1:5]), was_received_s=r[5], now=list(r[6:10]), received_s=r[10]) for r in cur]

    def sources_of(self, minutes) -> dict:
        """minute -> origin, for the minutes that have a candle."""
        out = {}
        for t in minutes:
            row = self.db.execute("SELECT source FROM minutes WHERE t=?", (int(t),)).fetchone()
            if row is not None:
                out[int(t)] = row[0]
        return out

    def unconfirmed_absent(self, from_s: int, to_s: int, asked_before_s: int) -> list[tuple[int, int]]:
        """Runs of minutes noted as absent after fewer than `ABSENT_CONFIRMED` requests, last asked before `asked_before_s`."""
        return _runs(r[0] for r in self.db.execute("SELECT t FROM absent WHERE t >= ? AND t < ? AND tries < ? AND asked_s < ? ORDER BY t",
                                                    (from_s, to_s, ABSENT_CONFIRMED, asked_before_s)))

    def asked_once(self, from_s: int, to_s: int) -> list[tuple[int, int]]:
        """(minute, the second it was asked for) of the minutes noted as absent after fewer than `ABSENT_CONFIRMED` requests."""
        return [(r[0], r[1]) for r in self.db.execute("SELECT t, asked_s FROM absent WHERE t >= ? AND t < ? AND tries < ? ORDER BY t",
                                                      (from_s, to_s, ABSENT_CONFIRMED))]

    def _count(self, key: str, by: int = 1) -> None:
        self.db.execute("INSERT INTO notes VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = CAST(CAST(value AS INTEGER) + ? AS TEXT)", (key, str(by), by))

    def _largest(self, key: str, value: float) -> None:
        old = self.db.execute("SELECT value FROM notes WHERE key=?", (key,)).fetchone()
        if old is None or float(old[0]) < value:
            self.db.execute("INSERT OR REPLACE INTO notes VALUES (?, ?)", (key, repr(round(value, 4))))

    def not_in_the_history(self, minutes, asked_s: int, *, min_gap_s: int = 0) -> tuple[int, int]:
        """Minutes the venue's history did not return. One the stream had built is kept as built and not asked for
        again; one with no candle at all is noted as absent, with the second it will be asked for again. Returns how
        many of each were newly so. With `min_gap_s`, a minute already noted counts as asked once more only when this
        request came that long after the one on record: two requests seconds apart are one look, not two."""
        kept = gone = 0
        with self._writing():
            for t in minutes:
                old = self.db.execute("SELECT source FROM minutes WHERE t=?", (int(t),)).fetchone()
                if old is None:
                    note = self.db.execute("SELECT tries, asked_s FROM absent WHERE t=?", (int(t),)).fetchone()
                    if min_gap_s and note is not None and int(asked_s) - note[1] < min_gap_s:
                        continue
                    tries = (note[0] if note else 0) + 1
                    again = NEVER if asked_s - int(t) >= GIVE_UP_S else int(asked_s) + min(AGAIN_MOST_S, AGAIN_FIRST_S << min(tries - 1, 20))
                    self.db.execute("INSERT OR REPLACE INTO absent VALUES (?,?,?,?)", (int(t), int(asked_s), tries, again))
                    gone += tries == 1
                elif old[0] == "stream":
                    self.db.execute("UPDATE minutes SET source=? WHERE t=?", (KEPT, int(t)))
                    self._count("stream_minutes_the_history_does_not_have")
                    kept += 1
        return kept, gone

    # ---- reading ---------------------------------------------------------------------------------
    def absent_in_the_longest_window(self, now_s: int, *, lifted: "MinuteStore | None" = None) -> list[int]:
        """Minutes noted as ones the venue has no candle for, among those the frozen clock's seven-day mean reads at
        `now_s`: the 10,080 minutes up to the last one that closed, and the minute before them (the first return's).
        The frozen rule gives a window that holds an empty row no value, so while one of these is in it that mean has
        none, whatever `history` counts as on hand: a day may hold up to `ABSENT_DAY_MOST` of them and still be on
        hand, which accounts for a minute and never makes it a candle. Nothing here fills one. Only minutes asked for
        `ABSENT_CONFIRMED` times count: one asked for once is simply missing, and `history` already says so. With
        `lifted`, the record of a warm-up exception in force, its minutes are read too (`modes/warmup.py`)."""
        end = now_s // 60 * 60
        q, args = "SELECT t FROM absent WHERE t >= ? AND t < ? AND tries >= ? ORDER BY t", (end - (WEEK_MIN + 1) * 60, end, ABSENT_CONFIRMED)
        out = [r[0] for r in self.db.execute(q, args)]
        if lifted is not None:
            out = sorted(set(out) | {r[0] for r in lifted.db.execute(q, args) if lifted.held.holds(r[0])})
        return out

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

    def not_on_record(self, from_s: int, to_s: int) -> list[int]:
        """The minutes of [from_s, to_s) that have no candle here, one the venue is known not to have included, oldest first."""
        have = {r[0] for r in self.db.execute("SELECT t FROM minutes WHERE t >= ? AND t < ?", (from_s, to_s))}
        return [t for t in range(-(-from_s // 60) * 60, to_s, 60) if t not in have]

    def due_again(self, from_s: int, now_s: int) -> list[tuple[int, int]]:
        """Runs of minutes noted as absent that are due to be asked for once more."""
        return _runs(r[0] for r in self.db.execute("SELECT t FROM absent WHERE t >= ? AND again_s <= ? ORDER BY t", (from_s, now_s)))

    def unchecked(self, from_s: int, to_s: int) -> list[tuple[int, int]]:
        """Runs [a, b) of minutes in [from_s, to_s) that the stream built and the history has not been asked about."""
        return _runs(r[0] for r in self.db.execute("SELECT t FROM minutes WHERE t >= ? AND t < ? AND source='stream' ORDER BY t", (from_s, to_s // 60 * 60)))

    def notes(self) -> dict:
        return dict(self.db.execute("SELECT key, value FROM notes"))

    def history(self, now_s: int, *, lifted: "MinuteStore | None" = None) -> dict:
        """The history the frozen clock reads today, day by day: the `CLOCK_DAYS` whole UTC days before today and the
        one minute before them. A day is ON HAND when every one of its 1,440 minutes has a candle, or is noted as one
        the venue has no candle for after at least `ABSENT_CONFIRMED` requests (the venue's own record has such
        minutes, and the frozen clock has its own rule for them), and at most `ABSENT_DAY_MOST` of its minutes are of
        that second kind: a day that is mostly notes is not a day of the venue's history, however often it was asked
        for. A day of the protected window can never be on hand:
        the history is COMPLETE only when all 63 days and the minute before them are, which no day before
        `complete_possible_from` can be. Counts and days only: no price is shown.

        With `lifted`, the record of a warm-up exception IN FORCE (`modes/warmup.for_process`, which hands it over only
        then), a day of the window that the exception holds whole is judged from that record by the same rule, and so
        is the minute before the first day. Without it, nothing here differs from the owner's policy."""
        today = now_s // DAY_S
        first = today - CLOCK_DAYS

        def counts(db):
            have = dict(db.execute("SELECT t / 86400, COUNT(*) FROM minutes WHERE t >= ? AND t < ? GROUP BY 1", (first * DAY_S, today * DAY_S)))
            gone = dict(db.execute("SELECT t / 86400, COUNT(*) FROM absent WHERE t >= ? AND t < ? AND tries >= ? GROUP BY 1",
                                   (first * DAY_S, today * DAY_S, ABSENT_CONFIRMED)))
            once = db.execute("SELECT COUNT(*) FROM absent WHERE t >= ? AND t < ? AND tries < ?", (first * DAY_S, today * DAY_S, ABSENT_CONFIRMED)).fetchone()[0]
            return have, gone, once

        have, gone, once = counts(self.db)
        if lifted is not None:
            have_l, gone_l, once_l = counts(lifted.db)
            once += once_l
        whole = with_absent = short = protected = missing = too_absent = by_the_exception = 0
        not_on_hand = []
        for day in range(first, today):
            span = (day * DAY_S, (day + 1) * DAY_S)
            h, g = have, gone
            if outside_window(*span) != [span]:
                if lifted is None or lifted.held.parts(*span) != [span]:
                    protected += 1
                    continue
                h, g = have_l, gone_l                                    # a day of the window, held whole under the warm-up exception
                by_the_exception += 1
            if h.get(day, 0) == 1440:
                whole += 1
            elif h.get(day, 0) + g.get(day, 0) == 1440 and g.get(day, 0) <= ABSENT_DAY_MOST:
                with_absent += 1
            elif h.get(day, 0) + g.get(day, 0) == 1440:                # every minute answered for, and too many of them with nothing
                too_absent += 1
                not_on_hand.append(_day(day))
            else:
                short += 1
                missing += 1440 - h.get(day, 0) - g.get(day, 0)
                not_on_hand.append(_day(day))
        before = first * DAY_S - 60                                      # the minute that gives the oldest day its first return
        db = self.db
        if protected_minute(before) and lifted is not None and lifted.held.holds(before):
            db = lifted.db                                               # held under the warm-up exception
        if protected_minute(before) and db is self.db:
            minute = "inside the protected window"
        elif db.execute("SELECT 1 FROM minutes WHERE t = ?", (before,)).fetchone():
            minute = "on hand"
        elif db.execute("SELECT 1 FROM absent WHERE t = ? AND tries >= ?", (before, ABSENT_CONFIRMED)).fetchone():
            minute = "the venue has no candle for it"
        else:
            minute = "missing"
        after = -(-guards.PROTECTED_END_MS // 1000 // DAY_S)             # the first UTC day wholly after the protected window
        blocked = protected or minute == "inside the protected window"
        extra = {} if lifted is None else dict(days_held_under_the_warm_up_exception=by_the_exception,
                                               the_minute_before_held_under_the_warm_up_exception=db is not self.db)
        return dict(**extra, days_the_clock_reads=CLOCK_DAYS, and_one_minute="the last minute of the day before the first: it gives that day its first return",
                    first_day=_day(first), last_day=_day(today - 1),
                    days_on_hand=whole + with_absent, days_with_every_minute=whole, days_whole_but_for_minutes_the_venue_does_not_have=with_absent,
                    minutes_the_venue_has_no_candle_for=sum(gone.values()) + (0 if lifted is None else sum(gone_l.values())),
                    minutes_not_returned_and_asked_only_once=once,
                    days_with_minutes_missing=short, minutes_missing=missing, days_not_on_hand=not_on_hand[:5] + (["..."] if len(not_on_hand) > 5 else []),
                    days_with_more_minutes_without_a_candle_than_accepted=too_absent, minutes_without_a_candle_accepted_in_a_day=ABSENT_DAY_MOST,
                    days_inside_the_protected_window=protected, the_minute_before_the_first_day=minute,
                    complete=whole + with_absent == CLOCK_DAYS and minute in ("on hand", "the venue has no candle for it"),
                    complete_possible_from=_day(max(today, after + CLOCK_DAYS + 1)) if blocked else _day(today),
                    note="the protected window is never read: until it has left this history, the seasonal term is made from fewer days than "
                         "research had" if blocked else "")

    def coverage(self, now_s: int, *, lifted: "MinuteStore | None" = None) -> dict:
        """What the clock would be given now, and what it still lacks. Numbers of minutes only: no price is shown. With
        `lifted` (a warm-up exception in force), the seven-day window and the history count its minutes too."""
        end, first = now_s // 60 * 60, self.load_from(now_s)
        row = self.db.execute("SELECT MIN(t), MAX(t), COUNT(*), SUM(source='rest'), SUM(source='stream'), SUM(source=?) FROM minutes WHERE t >= ? AND t < ?", (KEPT, first, end)).fetchone()
        absent = self.db.execute("SELECT COUNT(*) FROM absent WHERE t >= ? AND t < ?", (first, end)).fetchone()[0]
        week = end - WEEK_MIN * 60
        in_week = self.db.execute("SELECT COUNT(*) FROM minutes WHERE t >= ? AND t < ?", (week, end)).fetchone()[0]
        if lifted is not None:
            in_week += lifted.db.execute("SELECT COUNT(*) FROM minutes WHERE t >= ? AND t < ?", (week, end)).fetchone()[0]
        holes = self.missing(max(first, row[0] or first), end)
        days = [r[0] for r in self.db.execute("SELECT t / 86400 FROM minutes WHERE t >= ? AND t < ? GROUP BY 1 HAVING COUNT(*) = 1440", (first, end // DAY_S * DAY_S))]
        notes = self.notes()
        # the clock's own arithmetic: a window is whole when it holds 10,080 returns, which takes one more minute before it
        whole_week = in_week == WEEK_MIN and any(d.execute("SELECT 1 FROM minutes WHERE t = ?", (week - 60,)).fetchone() is not None
                                                 for d in ((self.db,) if lifted is None else (self.db, lifted.db)))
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
                    stream_minutes_the_history_does_not_have=int(notes.get("stream_minutes_the_history_does_not_have", 0)),
                    candles_the_venue_revised=int(notes.get("candles_the_venue_revised", 0)),
                    of_those_revised_with_a_different_close=int(notes.get("of_those_revised_with_a_different_close", 0)),
                    largest_revision_of_a_close_bp=float(notes.get("largest_revision_of_a_close_bp", 0)),
                    candles_confirmed_by_a_second_request=int(notes.get("candles_confirmed_by_a_second_request", 0)),
                    the_history=self.history(now_s, lifted=lifted))


class Backfill:
    """Asks the venue's public candle history for minutes the record lacks (the warm-up before this process began, and
    minutes the stream could not vouch for), then once more for minutes it did not return, and last for the minutes
    the stream did build, so that the record kept for later processes is the venue's own. One request at a time.
    `plan` and `on_answer` run in the pump's thread; `request` is all the poller's thread reads. The newest gap is
    filled first: the short windows come back before the week does. `closed()` gives the closed intervals on record at that
    moment: no minute of one is asked for, and one named while the run is going is stepped around from then on."""

    CHUNK = 299                      # minutes asked at once: the venue returns at most 300 candles, and how it reads the end of a
                                     # range is not known here (`live.candle_fetch` names the range's last second); 299 fits any reading
    SETTLE_S = 5                     # a minute is asked for this long after it ended, not before
    ABSENT_AFTER_S = 300             # not in the history this long after it ended: the venue has no candle for it
    AGAIN_S = 15                     # a minute asked for and not answered is not asked for again sooner
    CHECK_AFTER_S = 300              # a minute the stream built is checked against the history this long after it ended,
    CHECK_BATCH = 30                 # once this many are waiting,
    CHECK_AT_LATEST_S = 3_600        # or the oldest has waited this long

    def __init__(self, store: MinuteStore, hub, *, earliest_s: int, closed=lambda: ()):
        self.store, self.hub, self.earliest_s, self.closed = store, hub, int(earliest_s), closed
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
        closed = self.closed()
        if self.want is not None and without_closed([self.want], closed) != [self.want]:
            self.want = None                                            # named since it was planned: never asked (`live.candle_fetch`)
        if self.want is not None:
            return
        first = max(self.earliest_s, MinuteStore.load_from(now_s))
        gaps = without_closed([g for a, b in self.store.missing(max(first, self.solid_to), now_s - self.SETTLE_S) for g in outside_window(a, b)], closed)
        self.solid_to = gaps[0][0] if gaps else max(first, self.solid_to, (now_s - self.SETTLE_S) // 60 * 60)
        for a, b in reversed(gaps):
            if self._ask(max(a, b - self.CHUNK * 60), b, now_s):
                return
        for a, b in reversed(without_closed(self.store.due_again(first, now_s), closed)):
            if self._ask(max(a, b - self.CHUNK * 60), b, now_s):
                return
        runs = without_closed(self.store.unchecked(first, now_s - self.CHECK_AFTER_S), closed)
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
            candles = d.get("candles") or []
            for c in candles:                                           # a stamp is a whole second or the answer is not read: never rounded to one
                if isinstance(c[0], bool) or not isinstance(c[0], (int, float)) or c[0] != int(c[0]) or any(isinstance(v, bool) for v in c[1:5]):
                    raise ValueError("not a candle")
            rows = [r for r in sources.coinbase_candle_rows(candles) if a <= r[0] < b and r[0] % 60 == 0 and all(0 < v < float("inf") for v in r[1:])]
        except (ValueError, TypeError, IndexError, KeyError, OverflowError, RecursionError):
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
