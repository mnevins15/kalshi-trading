"""31T item 4: a Coinbase gap of 128 minutes (16:05 to 18:12 UTC, none of them served) against every launch and arm check.
INVENTED minutes, days and answers only; nothing is asked of any host, and no rule or gate is changed here: these tests
write down what the build does today.

Research reported one gap of this shape, on a day inside the protected window, which this engine never reads. The same
shape is put here on invented Saturdays. Research's rule: a minute without a candle is a row with empty prices, never
filled, so the frozen clock has no value from the first second that reads it until 7 days and 2 minutes after the last
such minute began (`BACK`; every figure is checked against the frozen code itself in tests/test_coinbase_gap_private.py).

The checks it is held against, and what each of them reads:
  the launch criteria         `qualify.judge`, both phases: every scheduled second of a market on a whole history, which
                              is the 63 UTC days before today, the minute before them AND today's own minutes so far
  the pilot's history gate    `backfill.history_evidence`, read by the pilot's preview and again by its arm: the 63 days
                              before today, and the minutes CONFIRMED absent among the last seven days
  the paper phase's start     `pilot_live._seven_days`, and the same with `entering=True` for the waiting state
What the strategy process itself then does in a second without a value is in the private tests (no order is decided)."""
from __future__ import annotations

import json
import os
import shutil
import sqlite3
import subprocess
from bisect import bisect_left
from decimal import Decimal as Dec

import pytest

import qkit
from btc_world import btc15
from conftest import grant_all
from kit import NS
from test_launch_calendar import NY, ORDERS, History, Then, as_paper, gate_faults, ny, options_route, sequence, told, utc  # noqa: F401 - a fixture
from test_minutes import feed, trade
from test_pilot_live import clean, shadow_record
from test_warmup import at, flat

from kalshi_trading import guards, qualify, safety
from kalshi_trading import importer as im
from kalshi_trading import ledger as L
from kalshi_trading.engine import Health
from kalshi_trading.exchange import MockExchange
from kalshi_trading.fees import FeeBook, FeeSchedule
from kalshi_trading.modes import backfill, backfill_demo, pilot, pilot_live, shadow, warmup
from kalshi_trading.money import TickTable
from kalshi_trading.strategy import Decision
from kalshi_trading.strategy_a import live, lookback, pump, store

DAY, Q = 86_400, 900
BACK = 7 * DAY + 120                                   # after the last empty minute began: the frozen clock has a value again
D = at(2027, 3, 20)                                    # an INVENTED gap day, a Saturday
F, LAST = D + 16 * 3600 + 5 * 60, D + 18 * 3600 + 12 * 60
GAP = range(F, LAST + 60, 60)                          # the reported shape
V, W = LAST + BACK, D + 64 * DAY                       # 27 March 18:14:00; 23 May 00:00:00, the first second whose 63 days and the minute before no longer hold D
FIRST, END = D - 63 * DAY - 60, W + DAY                # the invented record: every minute the gates below read


def test_the_shape_is_research_s():
    assert len(GAP) == 128 and 1_440 - len(GAP) == 1_312 and D // DAY % 7 == 2                     # 1 January 1970 was a Thursday: a Saturday
    assert (utc(F), utc(LAST), utc(V), utc(W)) == ("03-20 16:05:00", "03-20 18:12:00", "03-27 18:14:00", "05-23 00:00:00")
    assert warmup.ADOPTED is False and guards.PROTECTED_END_MS // 1000 < FIRST                      # no exception, and nothing near the protected window


# ------------------------------------------------------------------------------------------ the record and the questions asked of it
@pytest.fixture(scope="module")
def whole(tmp_path_factory) -> str:
    """The engine's own spot record with every minute of the invented days."""
    path = str(tmp_path_factory.mktemp("gap") / "spot-minutes.db")
    st = store.MinuteStore(path)
    try:
        st.put(flat(FIRST, END), "rest", D)
    finally:
        st.close()
    return path


def without(whole: str, folder, gone) -> str:
    """A state folder whose record never got the minutes `gone`. Every note about them is then made by the real code."""
    os.makedirs(folder, exist_ok=True)
    path = os.path.join(folder, "spot-minutes.db")
    shutil.copy(whole, path)
    db = sqlite3.connect(path)
    with db:
        db.executemany("DELETE FROM minutes WHERE t=?", [(t,) for t in gone])
    db.close()
    return str(folder)


def record(state: str, **kw) -> store.MinuteStore:
    return store.MinuteStore(os.path.join(state, "spot-minutes.db"), **kw)


def looked_twice(state: str, minutes, at_s: int) -> None:
    """Two looks at the venue's history that did not return `minutes`, by the record's own rule for them."""
    st = record(state)
    for s in (at_s, at_s + store.AGAIN_FIRST_S):
        st.not_in_the_history(minutes, s)
    st.close()


def pilot_history(state: str, now_s: int) -> list:
    return backfill.history_evidence(state, now_s)["blockers"]


def paper_start(state: str, now_s: int) -> bool:
    return pilot_live._seven_days(state, now_s)[0]


def let_in_to_wait(state: str, now_s: int) -> bool:
    return pilot_live._seven_days(state, now_s, entering=True)[0]


class Less(History):
    """`of`, with the minutes of `gone` (consecutive) never served."""

    def __init__(self, of: History, gone):
        i, j = bisect_left(of.minutes, gone[0]), bisect_left(of.minutes, gone[-1] + 60)
        self.minutes = of.minutes[:i] + of.minutes[j:]


ALL = History(range(FIRST, END, 60))


def judged(history: History, open_s: int, phase: str, *, value_again: int = V) -> dict:
    """The launch criteria's own verdict on an invented market in which nothing lacks but what `history` lacks: no value
    from the first second that reads 16:05 until `value_again`, no whole history while a needed minute is missing. {} when
    it counts."""
    short = history.lacking({"open_ts": open_s * 1000, "close_ts": (open_s + Q) * 1000})
    silent = [s for s in range(898) if F + 60 <= open_s + s < value_again]
    m = {"ticker": "KXBTC15M-GAP", "phase": phase, "open_ts": open_s * 1000, "close_ts": (open_s + Q) * 1000}
    return dict(qualify.judge(qkit.qualified(m, history_short=short, no_value=silent, **({"orders": ORDERS} if phase == "paper" else {})), phase))


# ------------------------------------------------------------------------------------------ the launch criteria
def test_the_launch_criteria_see_the_gap_in_the_running_day_at_once_and_count_no_market_until_the_day_has_left_the_history():
    """Stricter than research's rule at the far end: 64 whole days instead of 7 days and 2 minutes. At the near end the
    same: the first second that reads 16:05 is 16:06:00, and the criteria read the running day's own minutes."""
    h = Less(ALL, GAP)
    lacks = lambda s: h.at(s)[0] - h.at(s)[1]                                                      # noqa: E731
    assert [lacks(s) for s in (F + 59, F + 60, F + 120, LAST + 60)] == [0, 1, 2, 128] and h.at(F + 60)[2] == F
    assert [lacks(s) for s in (V - 1, V, W - 1, W)] == [128, 128, 128, 0]                            # the frozen clock has a value from V: still not a whole history
    for phase in ("observe", "paper"):
        assert judged(h, D + 15 * 3600 + 45 * 60, phase) == judged(h, W, phase) == {}               # the last market before, the first after
        first = judged(h, D + 16 * 3600, phase)                                                     # the 16:00 market: whole at its open, and not to its end
        assert set(first) == {"model"} and "in 360 of the 898 seconds" in first["model"] and "on a whole history 360" in first["model"]
        for open_s in (D + 16 * 3600 + Q, V - V % Q, V - V % Q + Q, W - Q):                         # without a value, and with one: none counts
            got = judged(h, open_s, phase)
            assert set(got) == {"model", "history"} and f"first missing begins at {F}" in got["history"], utc(open_s)
        assert "with a finite value 898, on time 898, on a whole history 0" in judged(h, W - Q, phase)["model"]
    # every quarter-hour between, by its first and its last scheduled second (the missing minutes are one run): 6,080 markets, and no other
    opens = range(D + 15 * 3600, W + 3600, Q)
    counts = [o for o in opens if h.at(o)[2] is None and h.at(o + 897)[2] is None]
    assert counts == [*range(D + 15 * 3600, D + 16 * 3600, Q), *range(W, W + 3600, Q)] and len(opens) - len(counts) == 6_080 == 64 * 96 - 64


@pytest.mark.parametrize("gone, whole_again", [
    (range(D + 11_520, D + 11_580, 60), D + 64 * DAY),                     # one minute, 03:12
    (range(D + DAY - 60, D + DAY, 60), D + 65 * DAY),                      # one minute, 23:59: it is also the minute before the next day's own
    (range(D + 23 * 3600, D + DAY + 4_080, 60), D + 65 * DAY)],            # 128 minutes from 23:00 over midnight
    ids=["03:12 alone", "23:59 alone", "128 minutes over midnight"])
def test_one_minute_costs_the_criteria_as_long_as_128_and_a_gap_at_the_days_end_a_day_more(gone, whole_again):
    h = Less(History(range(D - 64 * DAY, D + 66 * DAY, 60)), gone)
    assert h.at(gone[0] + 59)[2] is None and h.at(gone[0] + 60)[2] == gone[0] and h.at(whole_again - 1)[2] in gone and h.at(whole_again)[2] is None


# ------------------------------------------------------------------------------------------ the pilot's history gate, with the live record's own requests
class Hub:
    def __init__(self):
        self.handed = []

    def on_slow(self, kind, ms, rows=None):
        self.handed.append((ms // 1000, [r[0] for r in rows or []]))


def poll(state: str, answer, from_s: int, to_s: int, *, looks=()) -> dict:
    """The live record's own request loop (`store.Backfill`), a second at a time on an invented clock: it plans, and
    `answer(a, b, now)` is the venue's text one second later, or None where the request failed (the poller drops a
    failure and asks again: the record never hears of it). `looks`: seconds at which the pilot's gate is read."""
    st, hub, seen, first = record(state), Hub(), {}, None
    f = store.Backfill(st, hub, earliest_s=FIRST)
    try:
        for now in range(from_s, to_s):
            f.plan(now)
            if f.request() is not None:
                raw = answer(*f.request(), now)
                if raw is not None:
                    f.on_answer(raw, (now + 1) * NS)
            if first is None and st.absent_in_the_longest_window(now + 1):
                first = now + 1
            if now + 1 in looks:
                seen[now + 1] = pilot_history(state, now + 1)
    finally:
        st.close()
    return {"first_confirmed_s": first, "handed": hub.handed, "counts": f.counts, "gate": seen}


def venue(gone=GAP) -> backfill_demo.Venue:
    """A scripted venue: it has every candle but those of `gone`, and simply does not send them."""
    return backfill_demo.Venue({t: r for t, *r in flat(F - 3600, LAST + 4 * 3600) if t not in gone})


@pytest.fixture(scope="module")
def answered(whole, tmp_path_factory) -> dict:
    """The gap as the live record meets it when the venue goes on answering: each minute is asked for from five seconds
    after its end, and noted once it is not there five minutes after it."""
    state = without(whole, tmp_path_factory.mktemp("answered") / "state", GAP)
    v = venue()
    return dict(poll(state, lambda a, b, now: v.answer(a, b), F + 30, LAST + 900, looks=range(F, F + 1_800, 60)), state=state)


def test_the_pilots_history_gate_does_not_see_the_gap_in_the_running_day_before_the_venue_has_been_asked_twice(answered):
    """THE CURRENT-DAY BLIND SPOT, as it is today (documented, not changed). `store.history` judges the 63 days BEFORE
    today, and of today only minutes CONFIRMED absent are read (two requests, the first five minutes after the minute
    ended). From 16:06:00 the frozen rule has no value and no market counts; the gate still passes until 16:16:07."""
    gate, first = answered["gate"], answered["first_confirmed_s"]
    assert first == F + 667 and utc(first) == "03-20 16:16:07"                # 606 s after the minute ended, and a second for the answer
    assert [utc(s) for s in sorted(gate) if F + 60 <= s and gate[s] == []] == [f"03-20 16:{m:02d}:00" for m in range(6, 17)]
    assert gate[F + 720] == ["1 minute(s) of the seven days the frozen clock's longest mean reads have no candle at the venue (the newest 2027-03-20 16:05 UTC): "
                             "that mean has no value until 2027-03-27 16:07 UTC, and nothing fills them"]
    h = Less(ALL, GAP)
    assert all(h.at(s)[2] == F and not paper_start(answered["state"], s) for s in gate if F + 60 <= s)   # the criteria and the paper start see it at once
    assert answered["handed"] == [] and answered["counts"]["minutes_the_venue_does_not_have"] == 128      # nothing was filled in


def test_the_second_at_which_the_first_minute_is_confirmed_follows_the_15_seconds_of_the_asks(whole, tmp_path):
    """The record asks every 15 seconds, from the moment the process began. So the blind spot ends somewhere in these seconds."""
    found = []
    for phase in range(15):                                                       # the first ask that can hold the minute, this long after 16:06:05
        v = venue()
        got = poll(without(whole, tmp_path / str(phase), GAP), lambda a, b, now: v.answer(a, b), F + 65 + phase, F + 700)
        found.append(utc(got["first_confirmed_s"])[6:])
    assert (min(found), max(found)) == ("16:16:01", "16:16:15"), found


def test_while_every_request_fails_no_minute_is_noted_and_the_pilots_gate_passes_until_the_venue_answers_again(whole, tmp_path):
    """A request that fails says nothing about a minute, and nothing is written down for it. Here every request fails until
    18:13: the first minute is confirmed at 18:18:02, more than two hours after the frozen clock fell silent."""
    state, v, up_again = without(whole, tmp_path / "down", GAP), venue(), LAST + 60
    got = poll(state, lambda a, b, now: v.answer(a, b) if now >= up_again else None, F + 30, up_again + 900, looks=range(F, up_again + 900, 60))
    assert utc(got["first_confirmed_s"]) == "03-20 18:18:02" and got["first_confirmed_s"] - (F + 60) == 7_922
    passes = [s for s in sorted(got["gate"]) if F + 60 <= s and got["gate"][s] == []]
    assert (utc(passes[0]), utc(passes[-1]), len(passes)) == ("03-20 16:06:00", "03-20 18:18:00", 133)
    count = {utc(s)[6:]: int(got["gate"][s][0].split()[0]) for s in sorted(got["gate"]) if s > passes[-1]}
    assert (count["18:19:00"], count["18:23:00"], count["18:24:00"]) == (123, 127, 128)              # nearly all of them at once, the last ones a minute apart


@pytest.mark.parametrize("missing", [1, 128])
def test_an_unconfirmed_minute_is_unknown_and_the_pilots_gate_learns_of_it_at_midnight_utc_and_then_blocks_for_as_long_as_its_day_is_read(whole, tmp_path, missing):
    """Never asked for, or asked once and not served: not yet absent, and nothing says it is missing either while its day
    runs. From midnight the day is one of the 63 and short, so one such minute blocks the pilot until 64 days after its
    day, as 61 confirmed ones would. Unknown is never taken for empty: confirmed, one minute costs 7 days and 2 minutes.
    An operator can see it all day: `kt backfill status` says "the pilot's history gate: met" and, on the line before,
    that the seven-day window is not whole."""
    state, gone = without(whole, tmp_path / "state", GAP[:missing]), GAP[:missing]
    back = gone[-1] + BACK
    short = [f"62 of the 63 whole days the frozen clock reads are on hand (2027-01-17 to 2027-03-20); 1 day(s) lack {missing} minute(s) (kt backfill)"]
    for asked in (0, 1):
        if asked:
            st = record(state)
            st.not_in_the_history(gone, D + 20 * 3600)                                               # one look
            st.close()
        assert [pilot_history(state, s) for s in (F + 60, back - 7 * DAY, D + DAY - 1)] == [[], [], []], asked
        assert pilot_history(state, D + DAY) == short, asked
        assert [bool(pilot_history(state, s)) for s in (back - 1, back, W - 1, W)] == [True, True, True, False], asked
        assert not paper_start(state, D + DAY - 1)                                                   # the gates that read candles never passed it
        said = backfill.render(backfill.status(state, D + DAY - 1))
        assert "the pilot's history gate: met" in said and f"seven-day window whole now: no ({10_080 - missing} of 10080 minutes)" in said
    st = record(state)
    st.not_in_the_history(gone, D + 20 * 3600 + store.AGAIN_FIRST_S)                                 # the second look: confirmed
    st.close()
    assert "no candle at the venue" in pilot_history(state, D + DAY - 1)[0]
    assert [bool(pilot_history(state, s)) for s in (back - 1, back, W - 1, W)] == [True, missing > 60, missing > 60, False]


def test_two_answers_with_nothing_in_them_at_all_are_enough_for_the_live_record_to_call_a_minute_absent(whole, tmp_path):
    """FINDING, documented and not changed: what `confirmed` rests on in a live run. `store.Backfill` counts a look by the
    minutes an answer does not hold, and an answer may hold none: two empty ones confirm every minute asked for. The
    separate history mode asks for more (its second answer must hold a usable candle, tests/test_backfill.py). For up to 60
    minutes of a day the pilot's gate then opens 56 days sooner than it does for minutes nobody established. Contained:
    the launch criteria read candles, not notes, and count no market before the day has left the history; and the record
    goes on asking until the minute is eight days old."""
    state, gone = without(whole, tmp_path / "state", GAP[:60]), GAP[:60]
    got = poll(state, lambda a, b, now: json.dumps({"asked": [a, b], "candles": []}), F + 30, gone[-1] + 900)
    assert got["first_confirmed_s"] == F + 667 and got["counts"]["minutes_the_venue_does_not_have"] == 60
    back = gone[-1] + BACK
    assert [bool(pilot_history(state, s)) for s in (D + DAY, back - 1, back, W - 1)] == [True, True, False, False]
    h = Less(ALL, gone)
    assert h.at(back)[2] == F == h.at(W - 1)[2] and h.at(W)[2] is None
    assert backfill.Fill.__doc__ and "An answer with nothing in it confirms nothing" in " ".join(backfill.Fill.__doc__.split())


def test_once_confirmed_the_gap_blocks_the_pilot_until_its_day_has_left_the_history(answered):
    """More than 60 minutes of one day without a candle: the day is not on hand, whatever the seven-day window says. So for
    this shape the pilot's gate passes again at the same second as the launch criteria, 56 days after the frozen clock."""
    state = answered["state"]
    week = lambda n: (f"{n} minute(s) of the seven days the frozen clock's longest mean reads have no candle at the venue (the newest 2027-03-20 18:12 UTC): "   # noqa: E731
                      "that mean has no value until 2027-03-27 18:14 UTC, and nothing fills them")
    day = lambda a, b: (f"62 of the 63 whole days the frozen clock reads are on hand ({a} to {b}); 1 day(s) hold more minutes without a candle than the 60 a "   # noqa: E731
                        "day that are accepted without a look")
    assert pilot_history(state, LAST + 900) == pilot_history(state, D + DAY - 1) == [week(128)]
    assert pilot_history(state, D + DAY) == [day("2027-01-17", "2027-03-20"), week(128)]
    assert pilot_history(state, V - 1) == [day("2027-01-23", "2027-03-26"), week(1)]
    assert pilot_history(state, V) == [day("2027-01-23", "2027-03-26")] and pilot_history(state, W - 1) == [day("2027-03-20", "2027-05-21")]
    assert pilot_history(state, W) == []


@pytest.mark.parametrize("missing", [59, 60, 61, 128])
def test_sixty_confirmed_minutes_of_a_day_are_the_most_the_pilots_gate_accepts_and_the_launch_criteria_decide_first_at_every_number(whole, tmp_path, missing):
    """The threshold exists in one place, the pilot's history gate, and counts confirmed minutes only. Up to 60 the gate
    passes again with the frozen clock; from 61 on, 64 days after the day. It decides nothing today: the eight paper
    markets the same pilot needs count under the launch criteria, which accept not one such minute."""
    gone = GAP[:missing]
    state, back = without(whole, tmp_path / "state", gone), gone[-1] + BACK
    looked_twice(state, gone, LAST + 3600)
    assert pilot_history(state, back - 1) and pilot_history(state, D + DAY)
    accepted = missing <= 60                                                                        # written out: the setting is `store.ABSENT_DAY_MOST`
    assert [bool(pilot_history(state, s)) for s in (back, W - 1, W)] == ([False] * 3 if accepted else [True, True, False])
    assert paper_start(state, back) and not paper_start(state, back - 1)                             # the paper phase's start follows the frozen clock at every number
    h = Less(ALL, gone)
    assert [h.at(s)[0] - h.at(s)[1] for s in (back, W - 1, W)] == [missing, missing, 0]


# ------------------------------------------------------------------------------------------ a minute served after all
@pytest.mark.parametrize("published_after_s", [0, 400, 2_000], ids=["the engine had missed it", "late by 400 s", "late by 2,000 s, and confirmed absent by then"])
def test_a_minute_that_is_served_later_is_missing_until_it_is_there_and_then_every_gate_is_clear_again(whole, tmp_path, published_after_s):
    """Unknown is not absent: whatever was noted about the minute goes when its candle comes. Only the markets decided
    while it was missing stay uncounted. One minute, 16:05; the venue's own candle is the only thing that stands for it."""
    m, end = F, F + 60
    state, v = without(whole, tmp_path / "state", [m]), venue(gone=())
    candle = v.record.pop(m)

    def answer(a, b, now):
        if now >= end + published_after_s:
            v.record[m] = candle
        return v.answer(a, b)
    got = poll(state, answer, F + 30, end + 3_000, looks=range(F, end + 3_000, 60))
    (there, minutes), = got["handed"]
    assert minutes == [m] and there - end == {0: 6, 400: 607, 2_000: 2_409}[published_after_s]            # the first of its own asks that finds it
    assert got["first_confirmed_s"] == (end + 607 if published_after_s == 2_000 else None)
    for s, why in got["gate"].items():                                     # the pilot's gate: closed only while the minute stood as confirmed absent
        assert bool(why) == (published_after_s == 2_000 and end + 607 <= s < there), utc(s)
    st = record(state, readonly=True)
    assert st.db.execute("SELECT COUNT(*) FROM absent").fetchone() == (0,) and st.sources_of([m]) == {m: "rest"} and st.load(m, m + 60) == [[m, *candle]]
    st.close()
    assert paper_start(state, there) and pilot_history(state, D + DAY) == pilot_history(state, V) == []
    h = Then(Less(ALL, [m]), ALL, there)                                   # what a process that gets it at that second has held, second by second
    missed = [o for o in range(D + 15 * 3600, D + 18 * 3600, Q) if judged(h, o, "observe", value_again=there)]
    assert missed == [o for o in range(D + 15 * 3600, D + 18 * 3600, Q) if o <= there - 1 and o + 897 >= F + 60]


# ------------------------------------------------------------------------------------------ the paper phase's start
def test_the_paper_phase_may_not_start_while_the_frozen_clock_is_silent_and_may_be_let_in_to_wait_for_an_hour(answered):
    """The start gate is research's rule to the second: whole until 16:05:59, and again at V. The waiting state (an entry,
    never a credit) is granted for one hour after the last whole minute; waiting cannot bring these minutes back."""
    state = answered["state"]
    assert [paper_start(state, s) for s in (F + 59, F + 60, V - 1, V)] == [True, False, False, True]
    assert [let_in_to_wait(state, s) for s in (F + 60, F + 3_600, F + 3_601, V - 1, V)] == [True, True, False, False, True]
    ok, why, *rest = pilot_live._seven_days(state, F + 60)
    lacks = lambda have, n, last, then: (f"the frozen clock's seven-day window is not whole ({have} of 10080 minutes, and the one before them): it has no value yet. "   # noqa: E731
                                         f"Not on record: {n} minute(s), the first beginning 2027-03-20 at 16:05 UTC, the last 2027-03-20 at {last} UTC. If they never "
                                         f"come, it is whole on 2027-03-27 at {then} UTC at the earliest")
    assert why == lacks(10_079, 1, "16:05", "16:07")                                                # what is missing and from when, and no fixed date
    assert pilot_live._seven_days(state, F + 3_600, entering=True)[2] == dict(on_record_up_to_s=F, age_s=3_600, minutes_missing=60)
    assert pilot_live.ENTER_WITHIN_S == 3_600
    # confirmed, unconfirmed or not asked for: this gate reads candles, so it says the same
    assert not paper_start(state, LAST + 900) and pilot_live._seven_days(state, LAST + 900)[1] == lacks(9_952, 128, "18:12", "18:14")      # V, asserted above
    later = pilot_live._seven_days(state, F + 3_601, entering=True)
    assert later[0] is False and later[1].startswith(lacks(10_020, 60, "17:04", "17:06") + ". The paper process may not start waiting for them either: ")


# ------------------------------------------------------------------------------------------ the arm, inside the blind spot
class ArmWorld:
    """The pilot's gates, met with made-up records at 16:10:30 of the gap day, on the in-process mock exchange: the release,
    the grants, both approvals, the safety record, eight clean paper markets to 16:00. TEST ONLY and stood in for:
    Stage B's proof and the parity record. The spot history and the eight markets are judged by the real functions."""

    def __init__(self, folder, state: str, monkeypatch):
        monkeypatch.setattr(shadow, "parity_blocker", lambda artifacts_dir, pin: None)
        digest = "a" * 64
        self.now, self.state, self.art = F + 330, state, str(folder / "artifacts")
        os.makedirs(self.art)
        with open(os.path.join(self.art, "APPROVED_MODEL.json"), "w") as fh:
            json.dump({"version": "strategy-a-v1", "outer_sha256": digest, "path": self.art, "reviewed_by": "owner", "scope": list(im.LIMITED_SCOPE)}, fh)
        im.approve_real_money(self.art, digest, im.REAL_MONEY_STATEMENT.format(d16=digest[:16]), "owner")
        clock = lambda: self.now * 1000                                                               # noqa: E731
        self.control, self.led = L.Ledger(os.path.join(state, "control.db"), clock=clock), L.Ledger(os.path.join(state, "pilot.db"), writer=True, clock=clock)
        guards.ack_release(self.control, guards.RELEASE_STATEMENT, "owner", read_completed_ms=guards.READ_SCHEDULED_MS, evidence="made up, in a test")
        grant_all(self.control)
        safety.run(self.control, runner=lambda cmd, **kw: subprocess.CompletedProcess(cmd, 0, stdout="9 passed\n", stderr=""))
        shadow_record(state, as_paper([clean(i, D + 16 * 3600 - Q * (7 - i)) for i in range(8)], Less(ALL, GAP)))
        self.ex = MockExchange(cash=Dec("100"), clock=clock, user_id="mock-user")
        for close_s in (D + 16 * 3600 + 30 * 60, D + 16 * 3600 + 45 * 60):
            self.ex.add_market(btc15(close_s), series="KXBTC15M", ticks=TickTable.linear_cent(), close_ts=close_s * 1000, status=pilot.NOT_YET_OPEN)
        self.fees = FeeBook([FeeSchedule("KXBTC15M", Dec("0.07"), "made up for this test", "2027-03-20", verified=True)], membership="direct",
                            membership_confirmed=True)

    def gates(self) -> dict:
        """As `pilot_live.preview` and the arm read them, now; only Stage B's proof is stood in for."""
        return dict(pilot_live.evidence(self.state, self.now)["gate_kw"], stage_b_passed=True, account_reconciled=True)

    def preview(self, close_s: int) -> dict:
        ev = pilot_live.evidence(self.state, self.now)
        pilot_live._refuse(pilot_live.intervening_since_the_eight(ev["shadow"], close_s * 1000))
        return pilot.preview(self.ex, self.control, self.led, self.art, ticker=btc15(close_s), account="acct-1", end_ts=close_s * 1000, **self.gates())

    def arm(self, p: dict):
        pilot_live._refuse_late_arm({"end_ts": p["end_ts"]}, self.now * 1000)
        return pilot.arm(self.ex, self.control, self.led, self.art, run_id=p["run_id"], approval=p["approval_phrase"], account="acct-1", **self.gates())


def test_inside_the_blind_spot_every_gate_lets_a_pilot_be_armed_for_a_market_in_which_the_frozen_rule_has_no_value(whole, tmp_path, monkeypatch):
    """FINDING, documented and not changed. At 16:14:58 the frozen clock has been silent for nine minutes and stays so for a
    week, and every gate of the pilot passes. What contains it: a second without a value decides no order (private tests),
    so nothing is sent and nothing is spent; the cost is the one pilot run, used on a market it could not trade. Only the
    16:15 market can be armed so, however long the venue says nothing: the 16:00 market no longer counts, so for any later
    one the eight are too old. Where the venue's TRADES stop as well, the hand-over before the open refuses."""
    w = ArmWorld(tmp_path, without(whole, tmp_path / "state", GAP), monkeypatch)
    opens, closes = D + 16 * 3600 + Q, D + 16 * 3600 + 2 * Q                                          # the 16:15 market
    for s in (F + 60, w.now, opens - 2):
        assert Less(ALL, GAP).at(s)[2] == F and not paper_start(w.state, s) and pilot_history(w.state, s) == []
    assert pilot.gates(w.control, w.art, **w.gates()) == []
    with pytest.raises(pilot.PilotBlocked, match=r"2 scheduled quarter-hour market\(s\) lie between"):
        w.preview(closes + Q)
    p = w.preview(closes)
    w.now = opens - 1                                                                                # a second too late, and nothing is used
    with pytest.raises(pilot.PilotBlocked, match="too late to arm"):
        w.arm(p)
    w.now = opens - 2                                                                                # 16:14:58: the last second an arm is taken
    permit, stored = w.arm(p)
    assert utc(w.now) == "03-20 16:14:58" and w.led.get_meta("pilot_armed") and stored["ticker"] == btc15(closes)
    heard = {source: 0 for source in lookback.REQUIRED}                                               # received unbroken since long ago
    assert lookback.evaluator_blockers(opens, closes - 1, heard) == []
    assert "Coinbase's trades" in lookback.evaluator_blockers(opens, closes - 1, {**heard, "coinbase": None})[0]
    # the market opens; what the strategy process hands over in a second without a value is a decision with a reason and no side
    w.now = opens + 1
    w.ex.set_status(btc15(closes), "active")
    s = pilot.session(w.ex, w.led, w.fees, permit, stored, stop_file=str(tmp_path / "STOP"), model_pin="made up", required_margin=pilot.REQUIRED_MARGIN)
    assert s.on_decision(Decision(w.now * 1000, btc15(closes), {}, "no value"), Health(True)) is None
    assert w.ex.create_calls == 0 and w.led.intents() == [] and w.led.halted() is None and s.stopped is None
    # and the run is spent: no second one, on this market or another
    w.now = closes + 60
    w.led.set_meta("pilot_stopped", "market_closed")                                                 # as `pilot_live.start` leaves it when its market is reported
    with pytest.raises(pilot.PilotBlocked, match="already been used; budgets never reset"):
        pilot.preview(w.ex, w.control, w.led, w.art, ticker=btc15(closes + Q), account="acct-1", end_ts=(closes + Q) * 1000, **w.gates())


def test_from_the_moment_the_first_minute_is_confirmed_the_preview_and_the_arm_refuse(whole, tmp_path, monkeypatch):
    """The other end of the blind spot, and a preview from before does not carry an arm over it. The note is written here
    at once, so that the 16:15 market is still ahead: the live record confirms at 16:16:01 at the earliest."""
    w = ArmWorld(tmp_path, without(whole, tmp_path / "state", GAP), monkeypatch)
    closes = D + 16 * 3600 + 2 * Q
    p = w.preview(closes)
    looked_twice(w.state, [F], F + 60)
    w.now += 60
    for refused in (lambda: w.arm(p), lambda: w.preview(closes)):
        with pytest.raises(pilot.PilotBlocked, match=r"spot history: 1 minute\(s\) of the seven days .* no candle at the venue \(the newest 2027-03-20 16:05 UTC\)"):
            refused()
    assert w.led.get_meta("pilot_armed") is None and w.ex.create_calls == 0


# ------------------------------------------------------------------------------------------ a minute the stream built and the venue never serves
def test_had_the_trades_gone_on_the_engine_would_have_built_all_128_minutes_itself_and_no_gate_would_have_known_of_a_gap(whole, tmp_path):
    """FINDING: LOOSER than research's record, documented and not changed. The engine makes a minute from the venue's trades
    when it has heard every one of them (`live.MinuteBuilder`), and compares it with the venue's own candle afterwards.
    Where the venue has none, the built minute stays a candle (`store.KEPT`): the strategy has it, every gate counts it,
    and one number in a report says so. Research's record would hold an empty row, and no value for 7 days and 2 minutes.
    Here: the same 128 minutes, no candle ever served, and two invented trades in each. Whether there were trades in the
    reported gap is NOT KNOWN (an absent candle is no evidence that there were none), and research calls minutes built from
    trades a proxy it has not validated. Nothing but the builder's own rule contains it: an unbroken run of the venue's
    trade numbers, and at least one trade in the minute, so an outage that stops the trades makes no such minute."""
    state, hub, v = without(whole, tmp_path / "state", GAP), Hub(), venue()
    st, built = record(state), live.MinuteBuilder()
    minutes, f = pump.minutes_from(hub, built, st), store.Backfill(st, hub, earliest_s=FIRST)
    number = iter(range(1_000, 10_000))
    feed(built, F - 90, trade(next(number), F - 95, "90000.00", "last_match"))                        # the trade before the subscription
    for now in range(F - 89, LAST + 4_000):
        if now % 60 in (20, 57):
            feed(built, now, trade(next(number), now, "90000.00"))
        minutes(now)
        f.plan(now)
        if f.request() is not None:
            f.on_answer(v.answer(*f.request()), (now + 1) * NS)
    assert [t for _, ts in hub.handed for t in ts] == list(GAP) and all(s == ts[0] + 60 for s, ts in hub.handed)      # each at the second it ended
    assert set(st.sources_of(GAP).values()) == {store.KEPT} and st.absent_in_the_longest_window(LAST + 4_000) == []
    assert st.coverage(LAST + 4_000)["from_the_stream_and_absent_from_the_history"] == 128            # the one place that says so
    held = History.of(st)
    st.close()
    for s in (F + 60, LAST + 4_000, D + DAY, V, W - 1):
        assert pilot_history(state, s) == [] and paper_start(state, s) and held.at(s)[2] is None, utc(s)   # and the launch criteria count them as held


# ------------------------------------------------------------------------------------------ the earliest dates, under the unchanged rules
POLICY = History(range(guards.PROTECTED_END_MS // 1000, at(2027, 5, 10), 60))      # every minute the date policy holds from 30 December on, none missing


@pytest.mark.parametrize("gap_day, new_york", [((2027, 1, 16), "03-21 01:30 EDT"), ((2027, 2, 20), "04-25 01:30 EDT")])
def test_a_gap_on_a_later_day_moves_the_first_pilot_to_64_days_after_that_day(tmp_path, options_route, gap_day, new_york):
    """Two INVENTED Saturdays. The whole sequence, gate by gate, with the options input stood in for (`options_route`,
    TEST ONLY: this build has none): first counted observed market, paper gate, first counted paper market, first pilot.
    One missing minute of the day costs the same as the 128."""
    day = at(*gap_day)
    gone, back = range(day + F - D, day + F - D + 128 * 60, 60), day + 64 * DAY
    h = Less(POLICY, gone)
    assert day // DAY % 7 == 2 and h.at(back - 1)[2] == gone[0] and h.at(back)[2] is None
    assert Less(POLICY, gone[:1]).at(back - 1)[2] == gone[0] and Less(POLICY, gone[:1]).at(back)[2] is None
    seq = sequence(tmp_path, h, observe_from_ms=(back - 7_180) * 1000, last_s=back + 7 * 3600)          # the observe run up since two hours before
    md = utc(back)[:6]
    assert told(seq) == (md + "00:00:00", md + "02:02:10", md + "03:15:00", md + "05:30:00") and ny(seq["pilot"]) == new_york
    assert all(gate_faults(m) for m in seq["observed"] if m["open_ts"] // 1000 < back)
    # and the pilot's own history gate agrees at that moment, on the engine's own record with the gap confirmed: not the evening before
    state = str(tmp_path / "state")
    os.makedirs(state)
    st = record(state)
    st.put([r for r in flat(back - 64 * DAY, back + 6 * 3600) if r[0] not in gone], "rest", back)
    st.close()
    looked_twice(state, gone, gone[-1] + 600)
    assert pilot_history(state, seq["pilot_gate"]) == [] and paper_start(state, seq["pilot_gate"])
    assert "hold more minutes without a candle than the 60 a day" in pilot_history(state, back - 1)[0]


def test_the_first_market_that_can_count_opens_at_midnight_utc_64_days_after_the_day_of_the_gap_and_never_before_4_march():
    """The formula, for every day from 30 December to 3 March. Later gaps than that fall after the first sequence can have
    been run. The pilot follows 5 h 30 min after that midnight (the sequence above, and tests/test_launch_calendar.py)."""
    fourth, days = at(2027, 3, 4), range(at(2026, 12, 30), at(2027, 3, 4), DAY)

    def first_market(gone) -> int:
        h = Less(POLICY, gone)
        return next(s for s in range(fourth, at(2027, 5, 10), DAY) if h.at(s)[2] is None and h.at(s + DAY - 1)[2] is None)
    assert len(days) == 64 and POLICY.at(fourth)[2] is None and POLICY.at(fourth - 1)[2] == at(2026, 12, 29, 23, 59)
    for d in days:
        assert first_market(range(d + F - D, d + F - D + 128 * 60, 60)) == first_market(range(d + 11_520, d + 11_580, 60)) == d + 64 * DAY
        assert first_market(range(d + DAY - 60, d + DAY, 60)) == first_market(range(d + 23 * 3600, d + DAY + 4_080, 60)) == d + 65 * DAY
    # so a gap on 30 December costs nothing unless it holds 23:59, the minute before the first history's 63 days
    assert days[0] + 64 * DAY == fourth and utc(days[0] + 64 * DAY + 19_800) == "03-04 05:30:00"
    assert NY.utcoffset(None) is None and ny(days[0] + 64 * DAY + 19_800) == "03-04 00:30 EST" and ny(days[-1] + 64 * DAY + 19_800) == "05-06 01:30 EDT"


def test_the_hypothetical_exception_would_read_the_gap_reported_for_19_december_and_open_on_21_february(tmp_path, options_route):
    """The exception (`warmup.ADOPTED`, False) would hold the protected days' minutes, and research's reported gap lies in them.
    31 December 05:30 UTC (tests/test_launch_calendar.py) is the date for a history without one. Dates only: every minute is made up."""
    from kalshi_trading.modes import warmup
    assert warmup.ADOPTED is False
    whole_one, gap = History(range(at(2026, 10, 20), at(2027, 3, 10), 60)), at(2026, 12, 19, 16, 5)
    h = Less(whole_one, range(gap, gap + 128 * 60, 60))
    midnights = range(at(2026, 12, 31), at(2027, 3, 10), DAY)
    assert whole_one.at(midnights[0])[2] is None
    first = next(s for s in midnights if h.at(s)[2] is None)
    seq = sequence(tmp_path, h, observe_from_ms=(first - 7_180) * 1000, last_s=first + 7 * 3600)
    assert told(seq) == ("02-21 00:00:00", "02-21 02:02:10", "02-21 03:15:00", "02-21 05:30:00") and ny(seq["pilot"]) == "02-21 00:30 EST"
