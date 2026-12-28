"""How late each prerequisite of a HYPOTHETICAL pilot market at 05:30 UTC on 31 December 2026 may begin, how long the
work takes that takes time, and what a late release, a missing options grid, a restart or a reboot costs (Prompt 27,
section 3). Fast and without a private file: the production functions and gates, on INVENTED times, minutes and
records, and the made-up candle venue of `kt backfill demo`. The same calendar through the whole production path, with
the frozen strategy process, is tests/test_december_continuous.py (private).

HYPOTHETICAL, IN A TEST'S PROCESS ONLY: `warmup.ADOPTED` is False in the build and the options adapter is disabled and
its host blocked. The fixtures `adopted` (tests/test_warmup.py) and `options_route` (tests/test_launch_calendar.py)
lift them for one test and are undone after it. Without them the build has no pilot on 31 December at all: under the
owner's date policy the first is 4 March 2027 05:30 UTC, and with the options adapter disabled there is none.

THE ORDER THE CODE IMPOSES (UTC; the owner's own steps in brackets)
  after the archived read [release acknowledgment, data grants]
  22:40:00        F, the exception's approved forward start: the observe run starts at or after it, and within 15 min
                  [before it: exception previewed and approved; STOP of the engine lifted; two downloads, each
                  previewed and armed; observe previewed and armed]
  00:00:00        the options record's first grid time; the first observed market that can count opens
  02:02:10        the eighth has closed (02:00) and its published candles are compared (130 s): the paper gate is met
                  [`kt disarm`, paper previewed, paper armed, STOP of the engine lifted again, the paper run started: the process is
                  let in for an hour after the newest spot minute on record, and waits for the minutes nobody received
                  (tests/test_hand_over.py, tests/test_paper_waits.py)]
  03:15:00        the first paper market the NEW process covers by its look-backs opens
  05:17:10        the eighth has closed (05:15) and is compared: the pilot's gate is met
                  [STOP of the sender lifted, pilot previewed, the sender started with the phrase]
  05:29:58.000    the last instant the arm may begin
  05:30:00        the pilot's market opens"""
import json
import os

import pytest
from test_january import COMPARED_S, Q, reports
from test_launch_calendar import (NOT_WHOLE, History, as_paper, first_seen, gate_faults, options_route, pilot_gate,  # noqa: F401 - a fixture
                                  sequence, told, utc)
from test_paper_readiness import on_record, with_options
from test_warmup import ARCHIVED, OTHER_BOOT, SCOPE, World, adopted, at, online  # noqa: F401 - adopted and online are fixtures

from kalshi_trading import fivepm, keyscope
from kalshi_trading import ledger as L
from kalshi_trading.modes import backfill, backfill_demo, pilot, pilot_keys, pilot_live, prodread, warmup
from kalshi_trading.strategy_a import deribit, lookback, store

F = at(2026, 12, 30, 22, 40)                       # the example's forward start
MIDNIGHT, PILOT = at(2026, 12, 31), at(2026, 12, 31, 5, 30)
FIRST_PAPER = at(2026, 12, 31, 3, 15)
W0, W1 = at(2026, 12, 7), at(2026, 12, 30)         # the protected window
MS = 1000


def whole_history(last_s: int) -> History:
    """HYPOTHETICAL: every minute from 27 October 23:59 on, as an adopted exception and the permitted downloads give."""
    return History(range(at(2026, 10, 27, 23, 59), last_s + Q, 60))


def before_the_options_record(first_s: int, last_s: int) -> dict:
    """The markets that open before the options record's first grid time (31 December 00:00 UTC) have no options input."""
    return {q: {"options_off": {s: NOT_WHOLE for s in range(900)}} for q in range(first_s, last_s + Q, Q) if q < MIDNIGHT}


def chain(tmp_path, observe_from_s: int, last_s: int, **lacked) -> dict:
    obs = {**before_the_options_record(first_seen(observe_from_s * MS), last_s), **lacked.pop("observe_lacked", {})}
    return sequence(tmp_path, whole_history(last_s), observe_from_ms=observe_from_s * MS, last_s=last_s, observe_lacked=obs, **lacked)


# ================================================================================== the latest start of each prerequisite
def covered(first_s: int, receiving_from_ms: int) -> bool:
    """Does a process that receives every source unbroken from then on cover the market opening at `first_s`?"""
    return lookback.evaluator_blockers(first_s, first_s + Q - 1, {s: receiving_from_ms for s in lookback.REQUIRED}) == []


def arm_in_time(ms: int) -> bool:
    try:
        pilot_live._refuse_late_arm({"end_ts": (PILOT + Q) * MS}, ms)
    except pilot.PilotBlocked:
        return False
    return True


def keys_fresh_to_the_close(ms: int) -> bool:
    try:
        pilot_keys.lasts_until({keyscope.DATA: {"ts": ms}, keyscope.EXECUTION: {"ts": ms}}, (PILOT + Q) * MS)
    except pilot_keys.BindingRefused:
        return False
    return True


LATEST = {   # what must have begun or happened: (the last millisecond it may, the production check at a millisecond)
    "the pilot's arm": (PILOT * MS - 2_000, arm_in_time),                                                             # 05:29:58.000
    "the paper run receives its feeds": (at(2026, 12, 31, 2, 14, 54) * MS + 999, lambda ms: covered(FIRST_PAPER, ms)),
    "the observe run receives its feeds": (at(2026, 12, 30, 22, 59, 54) * MS + 999, lambda ms: covered(MIDNIGHT, ms)),
}


@pytest.mark.parametrize("what", list(LATEST))
def test_the_latest_instant_of_each_step_is_the_production_check_s_own_boundary(what):
    last_ms, holds = LATEST[what]
    assert holds(last_ms) and not holds(last_ms + 1), what


def test_both_keys_stage_a_must_be_made_after_05_45_utc_on_30_december_to_last_until_the_pilot_market_closes():
    """A record is 24 hours old, and expired, at the close if it was made at or before 05:45:00 UTC on 30 December
    (00:45 in New York): a check made on the evening of the 29th does not last."""
    edge = (PILOT + Q) * MS - prodread.MAX_AGE_MS
    assert utc(edge // MS) == "12-30 05:45:00"
    assert keys_fresh_to_the_close(edge + 1) and not keys_fresh_to_the_close(edge)


def test_what_is_left_for_the_owner_between_a_gate_and_the_step_that_must_follow_it(tmp_path, options_route):
    """The two places where the calendar waits for a person, and how long each lasts. The gates are read from the
    production gate functions; the ends are the boundaries above. If either is missed, the next quarter-hour is the
    next chance, as long as the run goes on cleanly.

    Both are the owner's minutes. In the first the observe run has ended and nobody receives the newest spot minutes: the
    paper process is let in without them and waits (tests/test_hand_over.py). In the second the paper run is up."""
    seq = chain(tmp_path, F, at(2026, 12, 31, 7))
    assert told(seq) == ("12-31 00:00:00", "12-31 02:02:10", "12-31 03:15:00", "12-31 05:30:00")
    paper_window_ms = LATEST["the paper run receives its feeds"][0] - seq["paper_gate"] * MS
    pilot_window_ms = LATEST["the pilot's arm"][0] - seq["pilot_gate"] * MS
    assert (paper_window_ms, pilot_window_ms) == (764_999, 768_000)                   # 12 min 44.999 s and 12 min 48 s
    # a paper run that receives its feeds one millisecond too late covers its first market a quarter-hour later, and so on to the pilot
    late = LATEST["the paper run receives its feeds"][0] + 1
    h = whole_history(at(2026, 12, 31, 7))
    paper = as_paper(reports(first_seen(late), at(2026, 12, 31, 7), start_ms=late), h)
    p, _ = pilot_gate(tmp_path / "late", paper, first_seen(late), at(2026, 12, 31, 7), feed_from_ms=late)
    assert utc(next(m["open_ts"] // MS for m in paper if not gate_faults(m))) == "12-31 03:30:00" and utc(p) == "12-31 05:45:00"
    # the pilot's opening missed by its owner: 05:45 can still use the run, on the eight that end with the ninth market
    later, _ = pilot_gate(tmp_path / "missed", seq["paper"], PILOT + Q, at(2026, 12, 31, 7), feed_from_ms=seq["paper_from"] * MS)
    assert utc(later) == "12-31 05:45:00"


# =========================================================================================== the work that takes time
class Answers:
    """The made-up candle venue, taking `s` seconds of the made-up clock to answer each request."""

    def __init__(self, world: World, s: float):
        self.world, self.s = world, s

    def __call__(self, host, path, timeout):
        self.world.clock.sleep(self.s)
        return self.world.venue.get(host, path, timeout)


def downloads(tmp_path, *, begin: int, answer_s: float, f: int = F, **faults) -> dict:
    """HYPOTHETICAL: the exception approved at `begin`, then the two rounds a December start needs, one after the
    other, each under an authorization of its own (`kt backfill` allows one at a time), at the pace of the build."""
    w = World(tmp_path, now=begin, venue_from=at(2026, 10, 26), venue_days=66, **faults)
    w.approve(f)
    out = {"world": w}
    for name, under in (("permitted", False), ("exception", True)):
        p = w.backfill(warmup_exception=under)
        t0 = w.clock.t
        rep = w.run(get=Answers(w, answer_s))
        out[name] = dict(requests=rep["requests_sent"], at_most=rep["requests_at_most"], took_s=round(w.clock.t - t0, 1), ended=rep["ended"], why=rep["why"],
                         minutes=p["minutes_missing_from_the_record"], counts=rep["counts"])
    out["done"] = w.clock.t
    return out


@pytest.mark.parametrize("answer_s, permitted_s, exception_s", ((0.0, 404, 220), (0.3, 464.9, 253.3), (5.0, 1419, 775)), ids=("at-once", "0.3-s", "5-s"))
def test_the_two_candle_downloads_and_how_long_they_take(tmp_path, adopted, online, answer_s, permitted_s, exception_s):
    """314 requests, two seconds between an answer and the next request (`backfill.PACE_MS`), whatever the venue's own
    time to answer (made up: at once, 0.3 s, 5 s). About 10, 12 and 37 minutes. Both must be finished before the
    observe run starts: a strategy process is handed the record once, at its start, and never again."""
    begin = at(2026, 12, 30, 22, 0, 0)
    d = downloads(tmp_path / "s", begin=begin, answer_s=answer_s)
    assert (d["permitted"]["ended"], d["exception"]["ended"]) == ("complete", "complete"), d
    assert (d["permitted"]["requests"], d["exception"]["requests"]) == (203, 111)
    assert d["exception"]["minutes"] == 33_120 and d["permitted"]["minutes"] == 41 * 1440 + 21 * 60     # 27 October to 6 December; 30 December to 21:00
    assert (d["permitted"]["took_s"], d["exception"]["took_s"]) == (permitted_s, exception_s)
    assert (d["permitted"]["at_most"], d["exception"]["at_most"]) == (426, 242)                         # no authorization allows more
    # what the observe run is handed at F: everything but the last hour and more, which its own catch-up asks for
    ev = backfill.history_evidence(d["world"].state, F)
    assert ev["history"]["days_held_under_the_warm_up_exception"] == 23 and ev["history"]["first_day"] == "2026-10-28", ev


@pytest.mark.parametrize("late, more_s", ((W1 - 60, (2.3, 2.3)), (W0, (55, 65))), ids=("the-newest-minute", "the-oldest-minute"))
def test_a_candle_the_venue_publishes_late_is_asked_for_once_more_and_costs_at_most_a_minute(tmp_path, adopted, online, late, more_s):
    """A minute missing from its first answer and there at the second (made up). The run asks newest first and comes
    back to what was missing at the end, 60 seconds or more after the first time: one more request, and for a minute
    of the last answer the rest of those 60 seconds. The record is whole."""
    d = downloads(tmp_path / "s", begin=at(2026, 12, 30, 22, 0, 0), answer_s=0.3, miss_once=(late,))
    assert d["exception"]["ended"] == "complete" and d["exception"]["requests"] == 112, d["exception"]
    assert more_s[0] <= round(d["exception"]["took_s"] - 253.3, 1) <= more_s[1], d["exception"]
    assert len(d["world"].held()) == 33_120


def test_a_minute_the_venue_never_returns_is_noted_as_absent_and_nothing_can_tell_whether_anything_traded_in_it(tmp_path, adopted, online):
    """The answer for a minute in which nothing traded and the answer for one whose candle the venue has lost are the
    same: no row. (Its documentation says the data may be incomplete and that no candle is published for an interval
    without ticks.) The record notes the minute as one the venue has no candle for; that note is not a candle, and the
    history is not whole. The policy is unchanged: such a minute blocks (tests/test_launch_calendar.py: 64 days)."""
    gone = at(2026, 12, 15, 3, 0)
    record = backfill_demo.made_up_minutes(at(2026, 10, 26), 66)
    del record[gone]
    d = downloads(tmp_path / "s", begin=at(2026, 12, 30, 22, 0, 0), answer_s=0.0, record=record)
    assert d["exception"]["ended"] == "complete" and len(d["world"].held()) == 33_119 and gone not in d["world"].held()
    h = History(t for t in range(at(2026, 10, 27, 23, 59), MIDNIGHT + Q, 60) if t != gone)
    assert h.at(MIDNIGHT) == (63 * 1440 + 1, 63 * 1440, gone)                   # one short: no market counts while a second's 63 days hold it


def test_no_minute_of_the_window_can_be_asked_for_before_01_00_utc_on_30_december(tmp_path, adopted, online):
    """Only minutes that ended an hour ago or more are asked for (`backfill.SETTLED_S`), and the exception's part ends
    with 29 December 23:59. (No request of any kind can precede the release acknowledgment, which cannot be made
    before 00:40 UTC and needs a read completed by then.)"""
    w = World(tmp_path / "s", now=W1 + 3_599, venue_from=at(2026, 12, 6), venue_days=26)
    w.approve()
    with pytest.raises(backfill.BackfillBlocked, match=r"only minutes that ended 3600 s ago or more are asked for \(until 2026-12-29 23:59 UTC\)"):
        w.backfill()                                                              # 00:59:59: the last minute ended 3,599 seconds ago
    w.clock.t = W1 + 3_600
    p = w.backfill()
    assert (p["first_minute_s"], p["end_minute_s"]) == (W0, W1) and w.venue.requests == 0


def test_the_options_start_up_load_its_requests_and_its_last_start():
    """The record a start at 22:40 loads begins at 30 December 00:00 UTC (never inside 7 to 29 December) and is asked
    for in hourly windows: 23 for the start-up, far from the ceiling of 600. At the ceiling the load would take 149.75
    seconds at the least; it has to be complete before 00:00:00, so even that load may begin as late as 23:57:30. The
    observe run's look-backs need it running an hour earlier: they, not the options, set the observe run's last start."""
    assert deribit.MAX_REQUESTS == 600 and deribit.MIN_WARMUP_S == 599 * deribit.MIN_START_GAP_S == 149.75
    start_ms = F * MS
    windows = -(-((start_ms - deribit.POLL_LEAD_MS) - W1 * MS) // deribit.MAX_WINDOW_MS)
    assert windows == 23 and deribit.first_grid(W1 * MS) == MIDNIGHT * MS
    assert (W1 - deribit.lookback(MIDNIGHT)["first_ms"] / MS) <= 0                # the first grid time reads nothing before 30 December 00:00
    assert MIDNIGHT * MS - deribit.MIN_WARMUP_S * MS > LATEST["the observe run receives its feeds"][0]


def test_an_approval_of_the_exception_must_precede_its_forward_start_and_be_used_within_fifteen_minutes(tmp_path, adopted, online):
    """The two ends of the observe run's start: not before F (the minutes are refused to an earlier process), and not
    15 minutes after it (the approval lapses unused). With the look-backs' own limit, a forward start of 22:40 leaves
    until 22:54:59; the latest useful forward start is 22:59:54."""
    w = World(tmp_path / "s", now=F - 600)
    w.approve(F)
    c = w.control()
    try:
        last_ms = (F + warmup.LAPSE_UNUSED_S) * MS - 1
        assert warmup.current(c, now_ms=last_ms) is not None and warmup.current(c, now_ms=last_ms + 1) is None
        assert utc(last_ms // MS) == "12-30 22:54:59"
    finally:
        c.close()
    v = World(tmp_path / "t", now=F + 1)
    with pytest.raises(warmup.WarmupBlocked, match="the forward start has passed"):
        v.with_control(warmup.preview, forward_start_s=F, evaluation_archived=ARCHIVED, permission_scope=SCOPE)


# ================================================================================================ what moves the pilot
AFTER_THE_ACKNOWLEDGMENT_S = 45 * 60    # ASSUMED, not measured: grants (5 min), a feed check of 10 minutes and its reading (15),
#                                         the exception (5), both downloads (12 at 0.3 s an answer, rounded to 15), the observe run (5)
RELEASES = {   # the acknowledgment (UTC), and then: observation begins; first observed market that counts, paper gate, first paper, pilot
    "acknowledged 30 December 13:00": (at(2026, 12, 30, 13, 0), ("12-31 00:00:00", "12-31 02:02:10", "12-31 03:15:00", "12-31 05:30:00")),
    "the last minute for 05:30: acknowledged 22:14": (at(2026, 12, 30, 22, 14), ("12-31 00:00:00", "12-31 02:02:10", "12-31 03:15:00", "12-31 05:30:00")),
    "a minute later: acknowledged 22:15": (at(2026, 12, 30, 22, 15), ("12-31 00:15:00", "12-31 02:17:10", "12-31 03:30:00", "12-31 05:45:00")),
    "acknowledged 31 December 06:00": (at(2026, 12, 31, 6, 0), ("12-31 08:00:00", "12-31 10:02:10", "12-31 11:15:00", "12-31 13:30:00")),
    "the last of 31 December: acknowledged 13:29": (at(2026, 12, 31, 13, 29), ("12-31 15:15:00", "12-31 17:17:10", "12-31 18:30:00", "12-31 20:45:00")),
    "a minute later the 5 pm markets are in the way": (at(2026, 12, 31, 13, 30), ("12-31 15:30:00", "12-31 17:32:10", "12-31 18:45:00", "01-01 00:15:00")),
}


@pytest.mark.parametrize("case", list(RELEASES))
def test_hypothetically_what_a_later_release_costs(tmp_path, options_route, case):
    """The first pilot opening for an acknowledgment at each time, with `AFTER_THE_ACKNOWLEDGMENT_S` of assumed work
    before observation begins and `PAPER_START_AFTER_S` (50 s) between the paper gate and the paper run; any start up to
    the quarter-hour's own limit gives the same calendar (`PAPER_STARTS` below: ten minutes after it, for one). The
    read may run into January: the same arithmetic holds from then, day by day."""
    ack, expected = RELEASES[case]
    begins = ack + AFTER_THE_ACKNOWLEDGMENT_S
    last = max(PILOT + 2 * 3600, begins + 12 * 3600)
    seq = chain(tmp_path, begins, last)
    assert told(seq) == expected, (told(seq), utc(begins))
    assert not fivepm.market_excluded(seq["pilot"] + Q)


PAPER_STARTS = {   # the paper run receives its feeds so long after the paper gate (31 December 02:02:10): (first paper market that counts, pilot)
    "50 seconds, as in the other tables": (50, ("12-31 03:15:00", "12-31 05:30:00")),
    "ten minutes: five steps of two minutes each": (600, ("12-31 03:15:00", "12-31 05:30:00")),
    "12 minutes 44.999 s: the last for 05:30": (764.999, ("12-31 03:15:00", "12-31 05:30:00")),
    "a millisecond more": (765, ("12-31 03:30:00", "12-31 05:45:00")),
    "half an hour": (1_800, ("12-31 03:45:00", "12-31 06:00:00")),
    "02:59:53: the last start whose wait still ended inside the hour, with nothing slower than a test's venue": (3_463, ("12-31 04:00:00", "12-31 06:15:00")),
}


@pytest.mark.parametrize("case", list(PAPER_STARTS))
def test_hypothetically_what_a_slower_hand_over_costs(tmp_path, options_route, case):
    """The hand-over may take most of an hour from the eighth market's close; the wait has to end inside that hour too (the last row;
    tests/test_paper_waits.py runs it, and a start a second later). It costs the quarter-hours whose look-backs the new process
    did not receive, and nothing that was observed. The wait for the newest spot minutes is inside these times: the index's
    hour runs from the first message received, not from the end of the wait."""
    after_s, expected = PAPER_STARTS[case]
    seq = chain(tmp_path, F, at(2026, 12, 31, 8), paper_start_after_s=after_s)
    assert told(seq)[:2] == ("12-31 00:00:00", "12-31 02:02:10") and told(seq)[2:] == expected, told(seq)
    # the process is let in: the observed markets' own hour, and the newest minute on record (ended 02:02:00) within one
    eighth_close, newest_ended = at(2026, 12, 31, 2), at(2026, 12, 31, 2, 2)
    starts = seq["paper_gate"] + after_s
    assert starts - eighth_close <= pilot_live.HEALTHY_WITHIN_S == 3600 and starts - newest_ended <= pilot_live.ENTER_WITHIN_S == 3600


# ============================================================================================ the minutes, by their endpoints
def test_58_966_of_92_086_minutes_and_the_33_120_that_are_missing_by_their_endpoints():
    """The first market a run started at 22:42 on 30 December reports opens at 22:45. Its clock reads from the minute before
    its 63 whole UTC days (28 October to 29 December) to the last minute before its open. Every end is exclusive.

        [27 Oct 23:59, 7 Dec 00:00)     40 days and a minute      57,601    held
        [ 7 Dec 00:00, 30 Dec 00:00)    23 days                   33,120    never held under the owner's date policy
        [30 Dec 00:00, 30 Dec 22:45)    22 hours 45 minutes        1,365    held
        [27 Oct 23:59, 30 Dec 22:45)    63 days, a minute, 22 h 45 92,086   of which 58,966 held

    tests/test_december_continuous.py finds the same two figures in the frozen strategy process's own account of that market."""
    opens, first = at(2026, 12, 30, 22, 45), at(2026, 10, 27, 23, 59)
    assert warmup.needed_from(opens) == first and at(2026, 12, 30) - 63 * 86_400 - 60 == first
    parts = [(first, W0), (W0, W1), (W1, opens)]
    minutes = [(b - a) // 60 for a, b in parts]
    assert minutes == [57_601, 33_120, 1_365] == [40 * 1440 + 1, 23 * 1440, 22 * 60 + 45] and sum(minutes) == 92_086 == 63 * 1440 + 1 + 1_365
    assert minutes[0] + minutes[2] == 58_966 == 92_086 - 33_120
    # the production code's own division of that interval, and its own refusal of the middle part
    iv = warmup.interval(opens)
    assert iv["minutes_expected"] == 92_086 and iv["held_under_the_exception"]["minutes"] == 33_120 and iv["held_under_the_exception"]["range_s"] == [W0, W1]
    assert [r["range_s"] for r in iv["fetched_under_the_existing_policy"]["ranges"]] == [[first, W0], [W1, opens]]
    assert iv["fetched_under_the_existing_policy"]["minutes"] == 58_966
    assert [store.protected_minute(t) for t in (W0 - 60, W0, W1 - 60, W1)] == [False, True, True, False]
    # the history as the policy leaves it, asked as the criteria ask it: what is needed, what is held, the first minute missing
    policy = History([*range(first, W0, 60), *range(W1, opens, 60)])
    assert policy.at(opens) == (92_086, 58_966, W0)


def test_hypothetically_a_missing_options_grid_costs_a_quarter_hour_at_the_start_and_far_more_later(tmp_path, options_route):
    """At the start it costs one market: midnight's does not count and everything follows 15 minutes later. In the
    paper phase the run of eight begins again after the market that lacked it."""
    grid = {"options_off": {s: NOT_WHOLE for s in range(300)}}                    # one five-minute grid time's value missing
    first = chain(tmp_path / "a", F, at(2026, 12, 31, 7), observe_lacked={MIDNIGHT: grid})
    assert told(first) == ("12-31 00:15:00", "12-31 02:17:10", "12-31 03:30:00", "12-31 05:45:00")
    paper = chain(tmp_path / "b", F, at(2026, 12, 31, 8), paper_lacked={at(2026, 12, 31, 4): grid})
    assert told(paper) == ("12-31 00:00:00", "12-31 02:02:10", "12-31 03:15:00", "12-31 06:30:00")


def test_hypothetically_a_restart_of_the_observe_run_begins_its_look_backs_and_its_run_of_eight_again(tmp_path, options_route):
    """The spot record and the approval survive a restart of the service (tests/test_december_continuous.py shows both
    on the production path); what was received does not. Restarted at 22:56 the observe run still covers midnight's
    market; at 23:05 it does not; at 01:10 it begins again."""
    assert told(chain(tmp_path / "a", at(2026, 12, 30, 22, 56), at(2026, 12, 31, 7)))[3] == "12-31 05:30:00"
    assert told(chain(tmp_path / "b", at(2026, 12, 30, 23, 5), at(2026, 12, 31, 7))) == ("12-31 00:15:00", "12-31 02:17:10", "12-31 03:30:00", "12-31 05:45:00")
    assert told(chain(tmp_path / "c", at(2026, 12, 31, 1, 10), at(2026, 12, 31, 9))) == ("12-31 02:15:00", "12-31 04:17:10", "12-31 05:30:00", "12-31 07:45:00")


RESTARTS = {   # the paper run, up since 02:03, stops and is back 30 seconds later: (let in?, then the first paper market that counts, the pilot)
    "02:20, before it has reported a market": (at(2026, 12, 31, 2, 20), True, ("12-31 03:30:00", "12-31 05:45:00")),
    "02:33, its first market reported": (at(2026, 12, 31, 2, 33), False, ("12-31 07:00:00", "12-31 09:15:00")),
    "04:10, three of its markets have counted": (at(2026, 12, 31, 4, 10), False, ("12-31 08:45:00", "12-31 11:00:00")),
    "05:15, two minutes before its eighth is checked": (at(2026, 12, 31, 5, 15), False, ("12-31 09:45:00", "12-31 12:00:00")),
    "05:18, its own eight on record": (at(2026, 12, 31, 5, 18), True, ("12-31 06:30:00", "12-31 08:45:00")),
}
AGAIN_S = 600                 # ASSUMED: ten minutes from a refused restart to a new observe run that receives its feeds


@pytest.mark.parametrize("case", list(RESTARTS))
def test_hypothetically_a_restart_of_the_paper_run_goes_on_only_while_the_last_eight_reported_markets_are_whole(tmp_path, options_route, case):
    """The paper gate reads the last eight markets REPORTED, by either run, at every start (`pilot_live.observed_inputs`; not
    changed). The paper run's own first ones never have their look-backs, and the quarter-hour of the hand-over is reported by
    neither run. So from its first report until eight clean ones of its own a restart is refused, whatever the spot record
    holds, and observation begins again. Before that report and after those eight it is let in, and only its look-backs and its
    run of eight begin again.

    (Corrected on 28 December: this file and docs/WARMUP_EXCEPTION.md gave 07:30 and 08:45 "at the best" for a restart at 04:10
    and at 05:15. The gate refuses both.)"""
    stopped, let_in, expected = RESTARTS[case]
    last, back = at(2026, 12, 31, 13), stopped + 30
    seq = chain(tmp_path / "up", F, last)
    counts = dict(seconds_with_a_row=900, seconds_the_ladder_read_was_judged=840, seconds_the_ladder_read_was_whole=840, **with_options()["inputs"])
    paper = [dict(m, inputs={**m["inputs"], **counts}) for m in seq["paper"]]        # the counts of its inputs a run writes in either phase, made up whole
    record = [m for m in seq["observed"] if m["close_ts"] // MS + COMPARED_S <= seq["paper_gate"]] + paper
    reported = [m for m in record if m["close_ts"] // MS + COMPARED_S <= stopped]
    on_record(str(tmp_path / "state"), reported[-10:])
    gate = {n: v for n, v in pilot_live.observed_inputs(str(tmp_path / "state"), back).items() if n != "warmup"}      # the spot minutes apart
    assert all(v[0] for v in gate.values()) is let_in, gate
    if let_in:
        paper = as_paper(reports(first_seen(back * MS), last, start_ms=back * MS), whole_history(last))
        p, _ = pilot_gate(tmp_path / "again", paper, first_seen(back * MS), last, feed_from_ms=back * MS)
        assert (utc(next(m["open_ts"] // MS for m in paper if not gate_faults(m))), utc(p)) == expected
    else:
        why = gate["kalshi"][1].removeprefix("not shown by the shadow runs' records: ").split("; ")
        # two reasons and no other: its first markets have no look-backs, and the quarter-hour of the hand-over is in neither run's record
        spans = min(m["open_ts"] for m in reported[-8:]) // MS < at(2026, 12, 31, 2)
        assert any("lacked a look-back received unbroken" in w for w in why) and any("not consecutive quarter-hours" in w for w in why) is spans, why
        assert all(any(k in w for k in ("lacked a look-back", "not consecutive quarter-hours")) or w.startswith("and ") for w in why), why
        assert told(chain(tmp_path / "observed again", stopped + AGAIN_S, last))[2:] == expected


def test_hypothetically_after_a_reboot_the_exception_is_approved_and_downloaded_again(tmp_path, adopted, online, monkeypatch):
    """The approval ends with the boot, for good. A new one is for a new forward start and a record of its own: the old
    record is refused until the owner moves it aside, and its 33,120 minutes are asked for again (111 requests, about
    four minutes); the permitted dates' record is kept, and only its newest minutes are asked for."""
    d = downloads(tmp_path / "s", begin=at(2026, 12, 30, 22, 0, 0), answer_s=0.3)
    w = d["world"]
    for f in os.listdir(adopted):
        os.unlink(os.path.join(adopted, f))
    monkeypatch.setattr(warmup, "boot_id", lambda: OTHER_BOOT)
    w.clock.t = at(2026, 12, 30, 22, 50)
    c = w.control()
    try:
        assert warmup.current(c) is None and "made on another boot" in warmup.why_not(c)
        assert warmup.revoke_ended(c, "restart")[0]                               # what the service's own recovery does at the start
    finally:
        c.close()
    again = at(2026, 12, 30, 23, 5)
    w.approve(again)
    with pytest.raises(warmup.WarmupBlocked, match="made under another approval of the exception: it is not reused. Move it aside"):
        w.backfill()
    os.rename(w.lifted, w.lifted + ".before-the-reboot")
    p = w.backfill()
    t0 = w.clock.t
    rep = w.run(get=Answers(w, 0.3))
    assert rep["ended"] == "complete" and rep["requests_sent"] == 111 and p["minutes_missing_from_the_record"] == 33_120, rep
    assert round(w.clock.t - t0, 1) == 253.3 and w.clock.t < again
    assert L.Ledger(os.path.join(w.state, "control.db"), readonly=True).get_meta(warmup.META) is not None


# ==================================================================================================== the two lower bounds
def test_31_december_05_30_and_4_march_05_30_are_the_same_sequence_sixty_three_days_apart(tmp_path, options_route):
    """The whole difference is where the 63 whole days of spot minutes begin: 28 October under the hypothetical
    exception, 31 December under the owner's date policy (29 December 23:59 is never held, so 30 December is not a
    whole day). Everything after midnight UTC of the first day that has them is the same five hours and a half."""
    dec = chain(tmp_path / "dec", F, at(2026, 12, 31, 7))
    policy = History(range(W1, at(2027, 3, 4, 8), 60))                            # the permitted minutes: from 30 December 00:00 on
    mar = sequence(tmp_path / "mar", policy, observe_from_ms=at(2027, 3, 3, 22, 40) * MS, last_s=at(2027, 3, 4, 7))
    assert told(dec)[3] == "12-31 05:30:00" and told(mar)[3] == "03-04 05:30:00"
    assert mar["pilot"] - dec["pilot"] == 63 * 86_400 and pilot_live.HEALTHY_MARKETS == 8 and COMPARED_S == 130
    assert dec["pilot"] - MIDNIGHT == mar["pilot"] - at(2027, 3, 4) == 5 * 3600 + 1800
    assert warmup.interval(F)["fetched_under_the_existing_policy"]["ranges"][0]["first_minute"] == "2026-10-27T23:59Z" and store.CLOCK_DAYS == 63
    assert json.dumps(told(dec)[:3]).replace("12-31", "03-04") == json.dumps(told(mar)[:3])
