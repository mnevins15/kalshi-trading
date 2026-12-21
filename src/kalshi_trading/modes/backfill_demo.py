"""The candle backfill on MADE-UP minutes and a made-up venue: DEVELOPMENT ONLY, offline, no market data of any kind.

`kt backfill demo` runs the mode's own request loop (`backfill.drive`, `backfill.Fill`) and the record's own code
(`store.read_answer`, `put`, `revise`, `history`) against `Venue`, a scripted candle history with the habits the real
one is documented to have and the faults a run must survive, and checks the record minute by minute against what the
venue holds at the end. Then, where the strategy environment and the approved artifact are present, the FROZEN clock
is run on what the record hands a strategy process and compared with the frozen clock on the venue's complete history
(`strategy_a/clock_study.py`), at several instants across several midnights.

What it does not show: anything about the real venue, the real series or any market; and the authorization's gates,
which have their own tests (`tests/test_backfill.py`). The prices are a random walk from a fixed seed.

Three parts, on made-up calendars:
  summer   80 days from 6 July 2026, read on 19 September 2026 and again four days later: no day of it lies in the
           protected window, and every day is before research's seal, so the frozen loader itself can read the made-up
           history for the comparison.
  winter   read from 10 January 2027: the days before it hold the protected window. Shows that the window is
           stepped around, that a row of it is dropped if the venue sends one, and what the history gate then says.
  nothing  a venue that answers every request with an empty list, as one would that read the request differently
           than this engine wrote it. Shows that the run stops, and that however often it is started again no minute
           comes to count as one the venue has no candle for.
"""
from __future__ import annotations

import json
import math
import os
import random
import shutil
from datetime import datetime, timezone

from ..strategy_a import store
from . import backfill

DAY_S = 86_400
SEED = 20261221
SUMMER_FIRST = int(datetime(2026, 7, 6, tzinfo=timezone.utc).timestamp())           # a Monday
SUMMER_DAYS = 80
SUMMER_NOW = SUMMER_FIRST + 75 * DAY_S + 3_600 + 30                                # 19 September 2026, 01:00:30 UTC: the first read
SUMMER_LATER = SUMMER_FIRST + 79 * DAY_S + 3_600 + 30                              # four days on: the 63 days have moved
WINTER_NOW = int(datetime(2027, 1, 10, 12, 0, 30, tzinfo=timezone.utc).timestamp())
INSTANTS = (30, 13 * 3_600 + 37 * 60 + 10, DAY_S - 1, DAY_S + 2 * 3_600 + 5, 2 * DAY_S - 1, 3 * DAY_S + 12 * 3_600)   # seconds after the 76th day's
#                                         midnight: the first minute of a Saturday, its afternoon and its last second, a Sunday to its last second, noon of a Tuesday
LABEL = "DEVELOPMENT ONLY: made-up minutes and a made-up venue. It shows how the mode handles what comes back and says nothing about any market"


def made_up_minutes(first_s: int, days: int, seed: int = SEED, *, start: float = 90_000.0) -> dict[int, list]:
    """minute -> [low, high, open, close]: a random walk whose size follows a made-up pattern over the day and is
    smaller at weekends, so that a seasonal term has something to find. Prices in whole cents, as a venue's are."""
    rng = random.Random(seed)
    out, px = {}, start
    for i in range(days * 1440):
        t = first_s + 60 * i
        quarter, weekend = (t % DAY_S) // 900, datetime.fromtimestamp(t, timezone.utc).weekday() >= 5
        size = 4e-4 * (1.0 + 0.6 * math.sin(2 * math.pi * quarter / 96 + 1.0)) * (0.7 if weekend else 1.0)
        open_ = px
        px = round(px * math.exp(rng.gauss(0.0, size)), 2)
        hi, lo = max(open_, px), min(open_, px)
        out[t] = [round(lo * (1 - abs(rng.gauss(0, size / 4))), 2), round(hi * (1 + abs(rng.gauss(0, size / 4))), 2), open_, px]
    return out


class Venue:
    """A scripted candle history. `record` is what it holds: minute -> [low, high, open, close]. Every answer is the
    venue's shape, newest first: [[time, low, high, open, close, volume], ...].

    Habits (always):   candles of minutes BEFORE the start that was asked come along; a minute it has no candle for is
                       simply not there. Asked directly (`answer`), the candle that begins at the end of the range
                       comes along too. Asked as the engine really asks (`get`, the shape of an HTTP request whose
                       `end` is the range's last second), what comes at the end depends on `reading`, how this venue
                       reads `end`: one of `READINGS`. The engine's request must give the same record under each.
    Faults (scripted): `miss_once`    minutes left out of the first answer that should hold them;
                       `bad_once`     minutes sent once with a low above the high;
                       `twice_once`   minutes sent once as two different candles in one answer;
                       `twice_always` minutes sent that way every time;
                       `repeat`       minutes sent twice, equal;
                       `off_minute`   minutes after which a row stamped 30 s into the minute is sent as well;
                       `later`        minute -> the candle the venue holds from the second time the minute is asked for
                                      (a revision between two requests);
                       `fail`         the numbers of the requests that fail (HTTP 500); `limit` the one that is rate limited.
    `asked` keeps every range asked, for the checks; `paths` every request as it was sent."""

    READINGS = ("the last candle wanted", "the instant to stop before", "rounded up to the minute, and that candle sent too")

    def __init__(self, record: dict, *, miss_once=(), bad_once=(), twice_once=(), twice_always=(), repeat=(), off_minute=(), later=None, fail=(), limit=None,
                 reading: str = READINGS[0]):
        if reading not in self.READINGS:
            raise ValueError(f"unknown reading {reading!r}")
        self.reading, self.paths = reading, []
        self.record = dict(record)
        self.miss_once, self.bad_once, self.twice_once = set(miss_once), set(bad_once), set(twice_once)
        self.twice_always, self.repeat, self.off_minute = set(twice_always), set(repeat), set(off_minute)
        self.later, self.fail, self.limit = dict(later or {}), set(fail), limit
        self.times: dict[int, int] = {}
        self.asked: list[tuple[int, int]] = []
        self.requests = 0
        self.sent = dict.fromkeys(("rows_before_the_start", "rows_at_the_end", "rows_off_the_minute", "rows_repeated", "minutes_sent_twice_differently",
                                   "rows_with_a_low_above_the_high", "minutes_left_out_once"), 0)

    def final(self) -> dict:
        """What the history holds once every scripted revision has happened."""
        return {**self.record, **{t: row for t, row in self.later.items() if t in self.record}}

    def _rows(self, a: int, b: int, at_end: bool = True) -> list:
        self.asked.append((a, b))
        rows = []
        for t in range(a - 180, b + (60 if at_end else 0), 60):
            if t not in self.record:
                continue
            inside = a <= t < b
            n = self.times[t] = self.times.get(t, 0) + 1 if inside else self.times.get(t, 0)
            row = self.later[t] if t in self.later and n >= 2 else self.record[t]
            if not inside:
                self.sent["rows_before_the_start" if t < a else "rows_at_the_end"] += 1
                rows.append([t, *row, 1.5])
                continue
            if t in self.miss_once and n == 1:
                self.sent["minutes_left_out_once"] += 1
                continue
            if t in self.bad_once and n == 1:
                self.sent["rows_with_a_low_above_the_high"] += 1
                rows.append([t, row[1], row[0], row[2], row[3], 1.5])
                continue
            rows.append([t, *row, 1.5])
            if (t in self.twice_once and n == 1) or t in self.twice_always:
                self.sent["minutes_sent_twice_differently"] += 1
                rows.append([t, row[0], row[1], row[2], round(row[3] + 0.01, 2) if row[3] + 0.01 <= row[1] else round(row[3] - 0.01, 2), 1.5])
            elif t in self.repeat:
                self.sent["rows_repeated"] += 1
                rows.append([t, *row, 1.5])
            if t in self.off_minute:
                self.sent["rows_off_the_minute"] += 1
                rows.append([t + 30, *row, 0.2])
        return rows[::-1]

    def answer(self, a: int, b: int) -> str:
        """The text `live.candle_fetch` hands on for a request of [a, b)."""
        from ..exchange import ExchangeError, RateLimited
        self.requests += 1
        if self.requests == self.limit:
            raise RateLimited("candles: rate limited")
        if self.requests in self.fail:
            raise ExchangeError("candles: HTTP 500")
        return json.dumps({"asked": [a, b], "candles": self._rows(a, b)})

    def get(self, host: str, path: str, timeout: float) -> tuple[int, bytes]:
        """The same history behind the shape of an HTTP GET, for the tests of the guarded request."""
        from urllib.parse import parse_qs, urlsplit
        q = parse_qs(urlsplit(path).query)
        a, end = (int(datetime.strptime(q[k][0], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).timestamp()) for k in ("start", "end"))
        self.paths.append(path)
        self.requests += 1
        if self.requests == self.limit:
            return 429, b"{}"
        if self.requests in self.fail:
            return 500, b"{}"
        if self.reading == self.READINGS[0]:                    # candles whose minute begins at or before `end`
            b, at_end = end // 60 * 60 + 60, False
        else:                                                   # candles whose minute begins before `end`; the third reading sends one more
            b, at_end = -(-end // 60) * 60, self.reading == self.READINGS[2]
        return 200, json.dumps(self._rows(a, b, at_end)).encode()


class Clock:
    """A made-up clock: `sleep` moves it, nothing waits."""

    def __init__(self, now_s: float):
        self.t = float(now_s)

    def __call__(self) -> int:                    # milliseconds, as a ledger's clock
        return int(self.t * 1000)

    def now_s(self) -> int:
        return int(self.t)

    def sleep(self, seconds: float) -> None:
        self.t += seconds


def _check(checks: list, name: str, ok: bool, detail="") -> None:
    checks.append({"check": name, "result": "PASS" if ok else "FAIL", "detail": detail})


def _fill(st: store.MinuteStore, venue: Venue, clock: Clock, first: int, end: int, check_days: int) -> tuple[backfill.Fill, str, str]:
    permit = backfill.BackfillPermit("demo", first, end, clock(), clock() + 24 * 3_600_000, 2_000, 10_000, check_days)
    job = backfill.Fill(st, permit)
    ended, why = backfill.drive(job, lambda: venue.answer(*job.request()), now_s=clock.now_s, sleep=clock.sleep, pace_ms=permit.pace_ms,
                                closes_s=permit.end_ts // 1000)
    return job, ended, why


def summer(folder: str) -> dict:
    """The whole mode on a calendar without the protected window: missing minutes, minutes missed once, rows that
    cannot be used, duplicates, revisions, a record that already holds minutes a stream built, failed requests."""
    record = made_up_minutes(SUMMER_FIRST, SUMMER_DAYS)
    now = SUMMER_NOW
    pl = backfill.plan(os.path.join(folder, "none.db"), now)
    first, end = pl["first_minute_s"], pl["end_minute_s"]
    day = lambda n: first + n * DAY_S                                                     # noqa: E731 - the n-th day asked for
    outage = [day(43) + 7 * 3_600 + 60 * i for i in range(7)]                            # the venue has no candle: 7 minutes in a row,
    lone = [day(23) + 15 * 3_600 + 60 * 11]                                              # and one alone
    for t in outage + lone:
        del record[t]
    newest = end - 60
    revised = {t: [record[t][0], record[t][1], record[t][2], round((record[t][0] + record[t][1]) / 2, 2)] for t in (newest - 600, newest - 86_400, newest - 86_460)}
    revised[newest - 2 * 86_400] = [round(record[newest - 2 * 86_400][0] - 0.01, 2), *record[newest - 2 * 86_400][1:]]      # only the low: the close stands
    venue = Venue(record, miss_once=[day(10) + 60 * i for i in range(600, 640)] + [day(50) + 3_000], bad_once=[day(30) + 120], twice_once=[day(31) + 180],
                  twice_always=[day(32) + 240], repeat=[day(33) + 300, day(33) + 360], off_minute=[day(34) + 420], later=revised, fail=(3, 4))
    st = store.MinuteStore(os.path.join(folder, "spot-minutes.db"))
    try:
        # what a live process had left: three hours the stream built, two of them not what the venue's history says, and
        # one minute the stream built inside the venue's outage
        built = [[t, *record[t]] for t in range(day(55), day(55) + 3 * 3_600, 60)]
        built[5][4] = round(built[5][4] + 0.01, 2) if built[5][4] + 0.01 <= built[5][2] else round(built[5][4] - 0.01, 2)
        built[77][1] = round(built[77][1] - 0.01, 2)
        orphan = [outage[2], 89_990.0, 90_010.0, 90_000.0, 90_001.0]
        st.put(built + [orphan], "stream", day(55) + 4 * 3_600)
        clock = Clock(now)
        job, ended, why = _fill(st, venue, clock, first, end, 3)
        final, checks, c = venue.final(), [], job.counts
        kept = {r[0]: r[1:] for r in st.load(first, end)}
        want = {t: v for t, v in final.items() if first <= t < end and t != day(32) + 240}
        asked_first = list(venue.asked)
        _check(checks, "the run asked all it could and ended INCOMPLETE, naming the one minute it had to leave missing",
               ended == "incomplete" and why == "1 minute(s) whose rows could not be used are still missing", why)
        _check(checks, "every minute the venue holds is in the record with the venue's final candle", all(kept.get(t) == v for t, v in want.items()),
               f"{len(want)} minutes compared")
        extra = sorted(set(kept) - set(want))
        _check(checks, "the only minute in the record that the venue lacks is the one a stream had built", extra == [outage[2]],
               f"kept as built: {len(extra)}")
        h = st.history(now)
        gone = sorted(r[0] for r in st.db.execute("SELECT t FROM absent WHERE tries >= ?", (store.ABSENT_CONFIRMED,)))
        _check(checks, "minutes the venue has no candle for are noted after two requests, and only those",
               gone == sorted(set(outage + lone) - {outage[2]}), f"{len(gone)} minutes")
        _check(checks, "minutes left out of one answer came back with the next and were never noted as absent",
               venue.sent["minutes_left_out_once"] == 41 and all(t in kept for t in venue.miss_once), "41 minutes")
        sent, left_out = venue.sent, {k: c[k] for k in store.ANSWER_COUNTS}
        _check(checks, "every row left out of an answer was counted",
               left_out == {"rows_that_cannot_be_read": 0, "rows_not_on_a_whole_minute": sent["rows_off_the_minute"], "rows_of_the_protected_window": 0,
                            "rows_outside_what_was_asked": sent["rows_before_the_start"] + sent["rows_at_the_end"],
                            "rows_with_prices_no_candle_can_have": sent["rows_with_a_low_above_the_high"], "rows_repeated_in_an_answer": sent["rows_repeated"],
                            "minutes_with_two_different_candles_in_one_answer": sent["minutes_sent_twice_differently"]}, json.dumps(left_out))
        _check(checks, "a minute sent as two different candles every time is left missing and listed, not guessed at",
               job.left == {day(32) + 240} and day(32) + 240 not in kept and h["minutes_missing"] == 1, f"left: {len(job.left)}")
        revs = st.revisions()
        _check(checks, "candles the venue changed between two requests are found, both copies are kept, the later one is handed",
               sorted(r["t"] for r in revs) == sorted(revised) and all(r["now"] == revised[r["t"]] and r["was"] == record[r["t"]] for r in revs)
               and c["candles_the_venue_revised"] == 4 and st.notes().get("of_those_revised_with_a_different_close") == "3", f"{len(revs)} revisions")
        n = st.notes()
        _check(checks, "minutes a stream had built are replaced by the venue's own, and the differences counted",
               n.get("stream_minutes_checked_against_the_history") == "180" and n.get("stream_minutes_that_differed_from_the_history") == "2"
               and n.get("of_those_with_a_different_close") == "1" and n.get("stream_minutes_the_history_does_not_have") == "1", "180 checked, 2 differed")
        _check(checks, "requests that failed were asked again and nothing was lost", venue.requests - len(venue.asked) == 2 and c["requests_answered"] == len(venue.asked),
               f"{venue.requests} requests, {len(venue.asked)} answered")
        _check(checks, "no request was for more minutes than the venue returns at once, none began before the range or ended after it",
               max((b - a) // 60 for a, b in asked_first) <= store.Backfill.CHUNK and min(a for a, _ in asked_first) >= first and max(b for _, b in asked_first) <= end,
               f"largest: {max((b - a) // 60 for a, b in asked_first)} minutes")
        _check(checks, "62 of the 63 days are on hand, one lacks the minute that could not be used", h["days_on_hand"] == 62 and not h["complete"]
               and h["days_whole_but_for_minutes_the_venue_does_not_have"] == 2, json.dumps({k: h[k] for k in ("days_on_hand", "days_with_minutes_missing", "minutes_missing")}))
        before = len(venue.asked)
        venue.twice_always.clear()                                                        # the venue's fault ends
        job2, ended2, _ = _fill(st, venue, clock, first, end, 0)
        _check(checks, "a second run asks only for what is still missing, then the history is complete",
               ended2 == "complete" and len(venue.asked) - before == 1 and st.history(now)["complete"] and job2.counts["minutes_stored"] == 1, f"{len(venue.asked) - before} request")
        before = len(venue.asked)
        _, ended3, _ = _fill(st, venue, clock, first, end, 0)
        _check(checks, "a third run asks nothing", ended3 == "complete" and len(venue.asked) == before, "0 requests")
        # four days on: the 63 days have moved, and only the days that are new are asked for
        later = backfill.plan(st.path, SUMMER_LATER)
        before = len(venue.asked)
        _, ended4, _ = _fill(st, venue, Clock(SUMMER_LATER), later["first_minute_s"], later["end_minute_s"], 0)
        new = venue.asked[before:]
        _check(checks, "four days on, only the four new days are asked for and the 63 days then on hand are the later ones",
               ended4 == "complete" and later["minutes_missing_from_the_record"] == 4 * 1440 and len(new) == 20 and min(a for a, _ in new) == end
               and st.history(SUMMER_LATER)["complete"] and st.history(SUMMER_LATER)["first_day"] == "2026-07-22", f"{len(new)} requests")
        return dict(calendar="summer", read_from=backfill._utc(now), first_minute=pl["first_minute"], end_of_the_last_minute=pl["end_of_the_last_minute"],
                    requests=venue.requests, counts=c, the_history=st.history(SUMMER_LATER), checks=checks, venue=final, first_s=first, end_s=end,
                    absent=sorted(set(outage + lone)))
    finally:
        st.close()


def winter(folder: str) -> dict:
    """A calendar whose 63 days hold the protected window: made-up prices at real dates, nothing fetched."""
    now = WINTER_NOW
    os.makedirs(os.path.join(folder, "winter"))
    path = os.path.join(folder, "winter", "spot-minutes.db")
    pl = backfill.plan(path, now)
    first, end = pl["first_minute_s"], pl["end_minute_s"]
    record = made_up_minutes(first - DAY_S, (end - first) // DAY_S + 3, SEED + 1)        # the venue holds the protected days too; they must never be taken
    venue, clock, checks = Venue(record), Clock(now), []
    st = store.MinuteStore(path)
    try:
        job, ended, why = _fill(st, venue, clock, first, end, 2)
        lo, hi = store.outside_window(first, end)
        _check(checks, "the run ended complete", ended == "complete", why)
        _check(checks, "no request touched the protected window", all(store.outside_window(a, b) == [(a, b)] for a, b in venue.asked), f"{len(venue.asked)} requests")
        _check(checks, "the venue sent rows of the protected window (before a start it was given): each was dropped and counted",
               job.counts["rows_of_the_protected_window"] > 0 and not any(store.protected_minute(r[0]) for r in st.load(0)), f"{job.counts['rows_of_the_protected_window']} rows")
        kept = {r[0]: r[1:] for r in st.load(first, end)}
        want = {t: v for t, v in record.items() if lo[0] <= t < lo[1] or hi[0] <= t < hi[1]}
        _check(checks, "every permitted minute is in the record", kept == want, f"{len(want)} minutes")
        h = st.history(now)
        _check(checks, "the history is not complete and cannot be before 4 March 2027",
               not h["complete"] and h["days_inside_the_protected_window"] == 23 and h["days_on_hand"] == 40 and h["complete_possible_from"] == "2027-03-04",
               json.dumps({k: h[k] for k in ("days_on_hand", "days_inside_the_protected_window", "complete_possible_from")}))
        ev = backfill.history_evidence(os.path.join(folder, "winter"), now)["blockers"]
        _check(checks, "the pilot's history gate says so in words", len(ev) == 1 and "the history is first unbroken on 2027-03-04" in ev[0], ev[0] if ev else "")
        return dict(calendar="winter", read_from=backfill._utc(now), plan={k: v for k, v in pl.items() if k != "the_history_now"}, requests=venue.requests,
                    counts=job.counts, the_history=h, checks=checks, gate=ev)
    finally:
        st.close()


def nothing(folder: str) -> dict:
    """A venue that answers every request with an empty list. Nothing of it may become a history."""
    now, state = SUMMER_NOW, os.path.join(folder, "nothing")
    os.makedirs(state)
    path = os.path.join(state, "spot-minutes.db")
    pl = backfill.plan(path, now, days=3)
    first, end = pl["first_minute_s"], pl["end_minute_s"]
    venue, clock, checks = Venue({}), Clock(now), []
    st = store.MinuteStore(path)
    try:
        notes = lambda op: st.db.execute(f"SELECT COUNT(*) FROM absent WHERE tries {op} ?", (store.ABSENT_CONFIRMED,)).fetchone()[0]     # noqa: E731
        job, ended, why = _fill(st, venue, clock, first, end, 1)
        _check(checks, "the run stopped itself after three answers that held no candle", ended == "stopped" and venue.requests == backfill.EMPTY_ANSWERS_MOST
               and why.startswith("3 answers in a row held no candle"), f"{venue.requests} requests")
        _check(checks, "the minutes it asked for are noted as not returned ONCE; none counts as a minute the venue has no candle for",
               notes(">=") == 0 and notes("<") == 3 * store.Backfill.CHUNK and st.load(0) == [], f"{notes('<')} noted once, {notes('>=')} counted as absent")
        runs, ends = 0, []
        while runs < 12 and (not ends or ends[-1] != "incomplete"):                 # the owner starts it again, and again
            runs += 1
            last, ended, why = _fill(st, venue, clock, first, end, 0)
            ends.append(ended)
        h = st.history(now + 4 * DAY_S)
        _check(checks, "started again and again it asks every minute twice, and still counts none as absent: the last run says why it is incomplete",
               ends[-1] == "incomplete" and set(ends[:-1]) == {"stopped"} and notes(">=") == 0 and notes("<") == (end - first) // 60
               and "the second time by an answer that held no candle at all" in why, f"{runs} more runs, {venue.requests} requests in all")
        ev = backfill.history_evidence(state, now + 4 * DAY_S)["blockers"]
        _check(checks, "no day is on hand and the pilot's history gate is not met", h["days_on_hand"] == 0 and not h["complete"] and len(ev) == 1,
               f"{h['minutes_not_returned_and_asked_only_once']} minutes asked and not returned")
        return dict(calendar="nothing", read_from=backfill._utc(now), requests=venue.requests, counts=last.counts, the_history=h, checks=checks)
    finally:
        st.close()


def run(folder: str, *, artifacts_dir: str | None = None, out_path: str | None = None, clock_part: bool = True, repo_root: str | None = None) -> dict:
    if os.path.isdir(folder):
        shutil.rmtree(folder)
    os.makedirs(folder)
    s, w, n = summer(folder), winter(folder), nothing(folder)
    venue, first, end, absent = s.pop("venue"), s.pop("first_s"), s.pop("end_s"), s.pop("absent")
    rep = {"what_this_is": LABEL, "summer": s, "winter": w, "nothing": n, "frozen_clock": None}
    if clock_part:
        from ..strategy_a import client
        venue_path = os.path.join(folder, "venue.json")
        with open(venue_path, "w") as fh:                                                 # the venue's complete history, the protected-free summer calendar
            json.dump({"minutes": [[t, *row] for t, row in sorted(venue.items())], "absent": absent}, fh)
        midnight = SUMMER_FIRST + 75 * DAY_S
        try:
            rep["frozen_clock"] = client.run_clock_study(artifacts_dir, os.path.join(folder, "clock-study.json"), repo_root=repo_root, venue=venue_path,
                                                         record=os.path.join(folder, "spot-minutes.db"), instants=[midnight + x for x in INSTANTS],
                                                         load_days=store.LOAD_DAYS)
        except Exception as e:  # noqa: BLE001 - no strategy environment or no approved artifact: said, and not a pass
            rep["frozen_clock"] = {"result": "NOT RUN", "why": f"{type(e).__name__}: {e}"[:300]}
    bad = [c for part in (s, w, n) for c in part["checks"] if c["result"] != "PASS"]
    fc = rep["frozen_clock"]
    rep["result"] = "PASS" if not bad and (fc is None or fc.get("result") == "PASS") else "FAIL"
    if fc is None:
        rep["result_covers"] = "the record's handling only: the frozen clock was left out"
    if out_path:
        os.makedirs(os.path.dirname(os.path.abspath(out_path)), exist_ok=True)
        with open(out_path, "w") as fh:
            json.dump(rep, fh, indent=1)
    return rep


def _pp(x, digits: int = 3) -> str:
    return "none" if x is None else f"{x:.{digits}f}"


def _pct(x, digits: int = 2) -> str:
    return "none" if x is None else f"{100 * x:.{digits}f}%"


def _beside(d: dict, digits: int = 3) -> str:
    if not d.get("has_a_value"):
        return "NO VALUE (" + d.get("why", "") + ")"
    return (f"seasonal factor {_pct(d['seasonal_factor_relative_difference'], digits - 1)} off; variance forecast up to "
            f"{_pct(d['variance_forecast_largest_relative_difference'], digits - 1)} off; value up to "
            f"{_pp(d['value_largest_difference_in_probability_points'], digits)} points off (mean {_pp(d['value_mean_difference_in_probability_points'], digits)})")


def render_clock(fc: dict) -> str:
    """The clock study's report (`strategy_a/clock_study.py`) as text."""
    lines = ["THE FROZEN CLOCK ON WHAT THE RECORD HANDS A PROCESS, against the frozen clock on the venue's complete history",
             f"{fc['what_this_is']}   model pin: {fc.get('model_pin')}   network removed: {fc.get('network_removed_for_the_run')}"]
    for x in fc["instants"]:
        lines.append(f"  {x['now']}: {x['rows_handed']} rows handed ({x['whole_days_handed']} whole days); minutes of that day compared: {x['minutes_compared']}; "
                     f"seasonal factor differs in {x['seasonal_factor_minutes_that_differ']}, trailing means in {x['trailing_means_minutes_that_differ']}, "
                     f"today's table in {x['todays_table_cells_that_differ']} cells")
    for ch in fc["checks"]:
        lines.append(f"  {ch['result']}  {ch['check']}" + (f"  [{ch['detail']}]" if ch["detail"] else ""))
    g = fc["grid"]
    lines.append(f"  REPORTED, NOT JUDGED (made-up numbers), at {fc['sensitivities_at']}; the realized-variance value on a grid of "
                 f"{len(g['seconds_to_close']) * len(g['need_bp'])} rows, beside the value from the complete history:")
    lines.append(f"    started from the 63 whole days WITHOUT the minute before them: {_beside(fc['without_the_minute_before'], digits=6)}")
    for x in fc["fewer_days"]:
        lines.append(f"    started from {x['whole_days_handed']:>2} whole days in place of 63: {_beside(x)}")
    h = fc["a_hole_of_23_days"]
    lines.append(f"    a hole of 23 days ({h['from']} to {h['to']}), as the live chain reads it: {_beside(h['as_the_live_chain_reads_it'])}")
    lines.append(f"    the same hole as the frozen loader would read it (reaching further back): {_beside(h['as_the_frozen_loader_would_read_it'])}")
    for x in fc["a_missing_minute"]:
        lines.append(f"    one minute missing {x['which']}: {_beside(x)}" + ("" if x.get("has_a_value") else f"; the seven-day mean is whole again at {x['seven_day_mean_whole_again_at']}"))
    b = fc["before_a_revision"]
    lines.append(f"    a process holding {b['candles_revised']} candles as they were before the venue revised them: {_beside(b)}")
    lines.append(f"  frozen clock: {fc['result']}")
    return "\n".join(lines)


def render(rep: dict) -> str:
    lines = ["CANDLE BACKFILL ON MADE-UP MINUTES", rep["what_this_is"]]
    for name in ("summer", "winter", "nothing"):
        p = rep[name]
        c = p["counts"]
        title = f"{name} calendar" if name != "nothing" else "a venue that answers with nothing"
        lines.append(f"\n{title}, read from {p['read_from']}: {p['requests']} requests; minutes stored {c['minutes_stored']}; the venue has no candle for "
                     f"{c['minutes_the_venue_has_no_candle_for']}; revised {c['candles_the_venue_revised']} of {c['candles_asked_a_second_time']} asked a second time")
        for ch in p["checks"]:
            lines.append(f"  {ch['result']}  {ch['check']}" + (f"  [{ch['detail']}]" if ch["detail"] else ""))
    fc = rep.get("frozen_clock")
    if fc is None:
        lines.append("\nthe frozen clock on the record: left out (--no-clock)")
    elif fc.get("result") == "NOT RUN":
        lines.append(f"\nthe frozen clock on the record: NOT RUN ({fc['why']})")
    else:
        lines.append("")
        lines.append(render_clock(fc))
    lines.append(f"\nRESULT: {rep['result']}" + (f"   ({rep['result_covers']})" if rep.get("result_covers") else ""))
    return "\n".join(lines)
