"""Prompt 26, item 5: the calendar under the launch criteria (docs/LAUNCH_CRITERIA.md), read from the gates' own
functions on INVENTED times, minutes and records. Nothing is fetched and nothing is adopted: `warmup.ADOPTED` stays
False and the options adapter stays disabled in the build.

What the criteria change. A market counts toward either run of eight only if the frozen clock's whole history (the 63
UTC days before the market's day, the minute before them and the day's own minutes) was on hand at its open and in
every second the rule schedules. Under the owner's date policy no second before 4 March 2027 00:00:00 UTC has it:
29 December 23:59 is never held. So

* no market of 3 March counts, in either phase. The earlier rounds' first pilot, 00:15 UTC on 4 March, rested on eight
  PAPER markets of 3 March (22:00 to 00:00). It cannot be reached and is claimed nowhere any more;
* the first market that can count opens at 00:00 UTC on 4 March. Eight observed markets close at 02:00; the paper
  phase's gate is met when the eighth's checks are done; the paper run is a new process and its look-backs start
  again (the index's hour), so its first counted market opens at 03:15; its eighth closes at 05:15; the first pilot
  market opens at 05:30 UTC on 4 March (00:30 in New York), armed no later than two seconds before.

LABELLED, TEST ONLY. Every sequence below needs an options input, which the build does not have: its adapter is
disabled and its host blocked. The tests that walk a sequence enable it in their own process (`options_route`) and
give the made-up markets made-up options evidence; the stock build is shown first, where the paper phase can never be
armed whatever the date. Also assumed, as everywhere in these calendar tests: Stage B's proof, verified BTC fees, data
grants, the owner's release and every approval; a result listed 60 s after a close and the published candles answered
130 s after it (`COMPARED_S`: the engine first asks 120 s after a close, `ladder.FIRST_ASK_S`; when the exchange
answers is not known from here). These are lower bounds by the calendar alone, not forecasts."""
from __future__ import annotations

import json
import os
import shutil
from bisect import bisect_left
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

import pytest

import qkit
from test_december import PAPER_START_AFTER_S
from test_january import COMPARED_S, Q, reports
from test_paper_readiness import on_record, unblocked, with_options, write_run
from test_pilot_live import ladder_record, shadow_record
from test_release_calendar import held_study_minutes
from test_warmup import at, flat

from kalshi_trading import fivepm, guards, qualify
from kalshi_trading.modes import backfill, pilot, pilot_live, series, shadow, warmup
from kalshi_trading.strategy_a import ladder, lookback, store

DAY = 86_400
NY = ZoneInfo("America/New_York")
ORDERS = {60: ("yes", "filled"), 61: ("yes", "filled"), 62: ("yes", "filled")}   # a paper market's three made-up orders (tests/test_pilot_live.py `clean`)
WINDOW_END = guards.PROTECTED_END_MS // 1000                                      # 30 December 00:00 UTC: the first minute the policy holds
NOT_WHOLE = "the options record's widest window is not whole yet (made up)"


def utc(s: int | None) -> str | None:
    return None if s is None else datetime.fromtimestamp(s, timezone.utc).strftime("%m-%d %H:%M:%S")


def ny(s: int | None) -> str | None:
    return None if s is None else datetime.fromtimestamp(s, NY).strftime("%m-%d %H:%M %Z")


def hm(m: dict) -> str:
    return utc(m["open_ts"] // 1000)[6:11]


@pytest.fixture
def options_route(monkeypatch):
    """LABELLED, TEST ONLY: the options adapter enabled and its host unblocked in this test's process, so that the
    paper phase's gate reads the made-up options evidence of the made-up markets. The build ships with both off."""
    assert series.options_enabled() is False
    unblocked(monkeypatch)


# ------------------------------------------------------------------------------------------ the history a second reads
class History:
    """The spot minutes a strategy process would hold, and the account of them the launch criteria read. At a second:
    the minutes the frozen clock needs (the 63 whole UTC days before the second's day, the minute before them, and the
    day's own minutes up to the one that closed last), how many of those have a candle, and the first that has none.
    The arithmetic of the wrapper's own account (`strategy_a/chain.py`, `_history_held`, pinned against the wrapper
    itself in tests/test_qualification_private.py). A minute the venue has no candle for is not held: a note that it
    is absent is not a candle. Every candle is taken as on hand from the start (invented), except in `Then`."""

    def __init__(self, minutes):
        self.minutes = sorted(set(minutes))

    @classmethod
    def of(cls, st: store.MinuteStore, without=()) -> "History":
        gone = set(without)
        return cls(t for (t,) in st.db.execute("SELECT t FROM minutes") if t not in gone)

    def at(self, second: int) -> tuple[int, int, int | None]:
        cur = second // 60 * 60
        first = cur // DAY * DAY - qualify.HISTORY_DAYS * DAY - 60
        need = (cur - first) // 60
        i, j = bisect_left(self.minutes, first), bisect_left(self.minutes, cur)
        if j - i == need:
            return need, need, None
        lo, hi = i, j                                  # the first held minute that is later than its place on the grid
        while lo < hi:
            mid = (lo + hi) // 2
            if self.minutes[mid] > first + 60 * (mid - i):
                hi = mid
            else:
                lo = mid + 1
        return need, j - i, first + 60 * (lo - i)

    def lacking(self, market: dict) -> dict:
        """{second of the market: (minutes missing, the first of them)} over the seconds the frozen rule schedules:
        what `qkit.coverage` is told, so that the evidence in the report is the real builder's."""
        open_s, out = market["open_ts"] // 1000, {}
        for sec in range(qualify.schedule(market)["expected"]):
            need, held, first = self.at(open_s + sec)
            if held != need:
                out[sec] = (need - held, first)
        return out


class Then(History):
    """`before` until `from_s`, `after` from then on: a candle that arrives late (invented)."""

    def __init__(self, before: History, after: History, from_s: int):
        self.before, self.after, self.from_s = before, after, from_s

    def at(self, second: int):
        return (self.before if second < self.from_s else self.after).at(second)


@pytest.fixture(scope="module")
def policy_record(tmp_path_factory):
    """Every minute the owner's policy allows from 30 December 00:00 to 23 March 2027, made up, in the engine's own
    record (`store.MinuteStore`), which refuses a minute of the protected window whoever asks."""
    path = str(tmp_path_factory.mktemp("policy") / "spot-minutes.db")
    st = store.MinuteStore(path)
    try:
        with pytest.raises(guards.IsolationError):
            st.put(flat(WINDOW_END - 60, WINDOW_END), "rest", WINDOW_END)             # 29 December 23:59: never held
        st.put(flat(WINDOW_END, at(2027, 3, 23)), "rest", at(2027, 3, 23))
    finally:
        st.close()
    return path


@pytest.fixture(scope="module")
def policy(policy_record) -> History:
    st = store.MinuteStore(policy_record, readonly=True)
    try:
        return History.of(st)
    finally:
        st.close()


# ------------------------------------------------------------------------------------------ the sequence, gate by gate
def as_observed(rows: list, history: History, lacked: dict | None = None) -> list:
    """Made-up markets as an OBSERVE-phase run reports them (the counts `pilot_live.observed_inputs` reads), each with
    the launch criteria's evidence made by the real builder: its history as `history` holds it at every scheduled
    second, the options input current (made up), and whatever `lacked` says of the market that opens at a given second."""
    out = []
    for m in rows:
        m = json.loads(json.dumps(m))
        kw = dict((lacked or {}).get(m["open_ts"] // 1000, {}))
        off = kw.get("options_off") or {}
        m.update(phase="observe", run_id="obs-1")
        m["inputs"].update(seconds_with_a_row=900, seconds_the_ladder_read_was_judged=840, seconds_the_ladder_read_was_whole=840,
                           **with_options(current=900 - len(off), why={NOT_WHOLE: len(off)} if off else None)["inputs"])
        out.append(qkit.qualified(m, history_short=history.lacking(m), **kw))
    return out


def as_paper(rows: list, history: History, lacked: dict | None = None) -> list:
    return [qkit.qualified(m, **{"orders": ORDERS, "history_short": history.lacking(m), **(lacked or {}).get(m["open_ts"] // 1000, {})}) for m in rows]


def gate_faults(m: dict) -> list[str]:
    """Why the gate of the market's own phase does not count it: the paper phase's gate for an observed market (its
    inputs and, apart, its options input), the pilot's gate for a paper market."""
    return pilot_live._observed_faults(m) + pilot_live._options_faults(m) if m["phase"] == "observe" else pilot_live._market_faults(m)


def why_not(m: dict) -> tuple[set, list]:
    """(the parts of the launch criteria the market fails, the gate's other reasons)."""
    criteria = qualify.judge(m, m["phase"])
    texts = {text for _, text in criteria}
    return {part for part, _ in criteria}, [w for w in gate_faults(m) if w not in texts]


def paper_gate(tmp_path, rows: list, first_s: int, last_s: int, *, no_candles=()) -> int | None:
    """The first moment the paper phase's input gate (`pilot_live.observed_inputs`) shows every input ready, on what the
    observe run had reported by then: a close and the 130 s of its checks. The warm-up input is read apart (these
    folders hold no spot record); in the stock build the options input is never ready, and this returns None."""
    for c in range(first_s + Q, last_s + Q + 1, Q):
        done = [m for m in rows if m["close_ts"] // 1000 <= c][-10:]
        if len(done) < pilot_live.HEALTHY_MARKETS:
            continue
        state = str(tmp_path / f"o{c}")
        on_record(state, done, not_fetched=tuple(m["ticker"] for m in done if m["open_ts"] // 1000 in no_candles))
        fs = pilot_live.observed_inputs(state, c + COMPARED_S)
        if all(ok for n, (ok, _) in fs.items() if n != "warmup"):
            return c + COMPARED_S
    return None


def pilot_gate(tmp_path, rows: list, first_s: int, last_s: int, *, feed_from_ms: int, no_candles=()) -> tuple[int | None, int | None]:
    """The opening of the first pilot market the gate allows (`pilot_live.shadow_evidence` and what follows the eight),
    and when the gate was read: the eighth's close and the 130 s of its checks. As tests/test_december.py."""
    for p in range(first_s, last_s + 1, Q):
        done = [m for m in rows if m["close_ts"] // 1000 <= p - Q][-10:]
        if len(done) < pilot_live.HEALTHY_MARKETS:
            continue
        state = str(tmp_path / f"p{p}")
        shadow_record(state, done, not_fetched=tuple(m["ticker"] for m in done if m["open_ts"] // 1000 in no_candles))
        checked, close_ms = p - Q + COMPARED_S, (p + Q) * 1000
        ev = pilot_live.shadow_evidence(state, checked)
        if (ev["healthy"] and not fivepm.market_excluded(p + Q) and not pilot_live.excluded_since_the_eight(ev, close_ms)
                and not pilot_live.intervening_since_the_eight(ev, close_ms)):
            assert lookback.evaluator_blockers(p, p + Q - 1, {s: feed_from_ms for s in lookback.REQUIRED}) == []
            return p, checked
    return None, None


def first_seen(start_ms: int) -> int:
    """The first market a process started at `start_ms` sees from its open."""
    return start_ms // 1000 - start_ms // 1000 % Q + Q


def sequence(tmp_path, history: History, *, observe_from_ms: int, last_s: int, observe_lacked=None, paper_lacked=None, no_candles=(),
             paper_start_after_s: float = PAPER_START_AFTER_S) -> dict:
    """Observation, the paper phase's gate, the paper run (a new process), the pilot's gate: each read from the
    production gate, in the order the commands enforce, on reports whose evidence the real builders made."""
    first_s = first_seen(observe_from_ms)
    obs = as_observed(reports(first_s, last_s, start_ms=observe_from_ms), history, observe_lacked)
    gate = paper_gate(tmp_path / "observe", obs, first_s, last_s, no_candles=no_candles)
    out = dict(first_observed_counted=next((m["open_ts"] // 1000 for m in obs if not gate_faults(m)), None), paper_gate=gate,
               paper_from=None, first_paper_counted=None, pilot_gate=None, pilot=None, observed=obs, paper=[])
    if gate is None:
        return out
    paper_from = round((gate + paper_start_after_s) * 1000)
    p_first = first_seen(paper_from)
    paper = as_paper(reports(p_first, last_s, start_ms=paper_from), history, paper_lacked)
    p, checked = pilot_gate(tmp_path / "paper", paper, p_first, last_s, feed_from_ms=paper_from, no_candles=no_candles)
    out.update(paper_from=paper_from // 1000, first_paper_counted=next((m["open_ts"] // 1000 for m in paper if not gate_faults(m)), None),
               pilot_gate=checked, pilot=p, paper=paper)
    return out


def told(seq: dict) -> tuple:
    return tuple(utc(seq[k]) for k in ("first_observed_counted", "paper_gate", "first_paper_counted", "pilot"))


# ------------------------------------------------------------------------------------------ the history decides the first market
def test_no_second_of_3_march_has_the_whole_history_and_the_first_market_that_can_count_opens_at_midnight_utc(policy):
    """The UTC midnight rollover, by the arithmetic the criteria read. Through 3 March 23:59:59 the clock reads
    29 December 23:59 (the minute before its 63 days), which the policy never holds: one minute short, every second.
    At 4 March 00:00:00 the window has moved on a day: 63 x 1,440 + 1 minutes, all on hand."""
    assert warmup.NOT_NEEDED_FROM_S == at(2027, 3, 4) and qualify.HISTORY_DAYS == store.CLOCK_DAYS == 63
    for second, minutes_of_the_day in ((at(2027, 3, 3, 0, 0), 0), (at(2027, 3, 3, 23, 45), 1425), (at(2027, 3, 3, 23, 59, 59), 1439)):
        need, held, first = policy.at(second)
        assert (need, held) == (63 * 1440 + 1 + minutes_of_the_day, 63 * 1440 + minutes_of_the_day), utc(second)
        assert first == at(2026, 12, 29, 23, 59) == warmup.needed_from(second) and store.protected_minute(first)
    assert policy.at(at(2027, 3, 4)) == (63 * 1440 + 1, 63 * 1440 + 1, None)
    assert warmup.needed_from(at(2027, 3, 4)) == at(2026, 12, 30, 23, 59) and not store.protected_minute(at(2026, 12, 30, 23, 59))
    assert policy.at(at(2027, 3, 4, 0, 14, 57)) == (63 * 1440 + 1 + 14, 63 * 1440 + 1 + 14, None)
    # the same through the criteria's own judge, on evidence the real builder made from those seconds
    last_of_3_march, first_of_4_march = ({"ticker": "KXBTC15M-A", "phase": "observe", "open_ts": o * 1000, "close_ts": (o + Q) * 1000}
                                         for o in (at(2027, 3, 3, 23, 45), at(2027, 3, 4)))
    lack = policy.lacking(last_of_3_march)
    assert len(lack) == qualify.schedule(last_of_3_march)["expected"] == 898 and set(lack.values()) == {(1, at(2026, 12, 29, 23, 59))}
    short = qkit.qualified(last_of_3_march, history_short=lack)
    hist, model = short["qualification"]["history"], short["qualification"]["model"]
    assert hist["at_open"] == {"minutes_needed": 63 * 1440 + 1 + 1425, "minutes_held": 63 * 1440 + 1425, "first_minute_missing_s": at(2026, 12, 29, 23, 59)}
    assert hist["scheduled_seconds_on_a_whole_history"] == 0 == model["on_a_whole_history"] == model["covered"] and model["with_a_finite_value"] == 898
    judged = dict(qualify.judge(short, "observe"))
    assert set(judged) == {"model", "history"}
    assert f"{63 * 1440 + 1425} of the {63 * 1440 + 1 + 1425} minutes" in judged["history"] and str(at(2026, 12, 29, 23, 59)) in judged["history"]
    assert policy.lacking(first_of_4_march) == {} and qualify.judge(qkit.qualified(first_of_4_march), "observe") == []
    whole = first_of_4_march["qualification"]["history"]
    assert whole["minutes_needed_at_open"] == 63 * 1440 + 1 == whole["at_open"]["minutes_held"] and whole["scheduled_seconds_on_a_whole_history"] == 898


# ------------------------------------------------------------------------------------------ the policy's first full sequence
def test_under_the_policy_the_first_pilot_market_opens_at_05_30_utc_on_4_march(tmp_path, policy, policy_record, options_route):
    """The build's date policy, no exception; the options input enabled in this test only. The observe run has been up
    since 22:00:20 on 3 March (any earlier unbroken start gives the same): its look-backs cover the markets from 23:15,
    and those of 3 March still do not count, for their history alone."""
    assert warmup.ADOPTED is False
    seq = sequence(tmp_path, policy, observe_from_ms=at(2027, 3, 3, 22, 0, 20) * 1000, last_s=at(2027, 3, 4, 7))
    assert told(seq) == ("03-04 00:00:00", "03-04 02:02:10", "03-04 03:15:00", "03-04 05:30:00") and utc(seq["pilot_gate"]) == "03-04 05:17:10"
    assert (ny(seq["first_observed_counted"]), ny(seq["paper_gate"]), ny(seq["first_paper_counted"]), ny(seq["pilot"])) == (
        "03-03 19:00 EST", "03-03 21:02 EST", "03-03 22:15 EST", "03-04 00:30 EST")
    # 3 March: covered by the look-backs from 23:15, and not counted, for the history alone
    third = {hm(m): why_not(m) for m in seq["observed"] if m["open_ts"] // 1000 < at(2027, 3, 4)}
    assert list(third) == ["22:15", "22:30", "22:45", "23:00", "23:15", "23:30", "23:45"]
    assert all(third[o] == ({"model", "history"}, []) for o in ("23:15", "23:30", "23:45"))
    assert all(third[o][0] == {"model", "history"} and len(third[o][1]) == 1 and "look-back" in third[o][1][0] for o in ("22:15", "22:30", "22:45", "23:00"))
    # the eight observed markets are 00:00 to 01:45; the paper run, a new process from 02:03:00, counts from 03:15
    assert [hm(m) for m in seq["observed"] if not gate_faults(m)][:8] == ["00:00", "00:15", "00:30", "00:45", "01:00", "01:15", "01:30", "01:45"]
    assert utc(seq["paper_from"]) == "03-04 02:03:00" and lookback.first_coverable("kalshi", seq["paper_from"]) == at(2027, 3, 4, 3, 3, 6)
    paper = {hm(m): why_not(m) for m in seq["paper"] if m["close_ts"] // 1000 <= at(2027, 3, 4, 5, 15)}
    assert [o for o, why in paper.items() if why == (set(), [])] == ["03:15", "03:30", "03:45", "04:00", "04:15", "04:30", "04:45", "05:00"]
    assert [o for o, why in paper.items() if why != (set(), [])] == ["02:15", "02:30", "02:45", "03:00"]
    assert all(why[0] == set() and len(why[1]) == 1 and "look-back" in why[1][0] for o, why in paper.items() if o < "03:15")
    # the arm: two seconds before the opening is in time, 1,999 ms is not
    close_ms = (seq["pilot"] + Q) * 1000
    pilot_live._refuse_late_arm({"end_ts": close_ms}, seq["pilot"] * 1000 - pilot.ARM_LEAD_MIN_MS)
    with pytest.raises(pilot.PilotBlocked, match="too late to arm"):
        pilot_live._refuse_late_arm({"end_ts": close_ms}, seq["pilot"] * 1000 - pilot.ARM_LEAD_MIN_MS + 1)
    assert pilot.ARM_LEAD_MIN_MS == 2000 and not fivepm.market_excluded(seq["pilot"] + Q)
    # the pilot's own history gate, from the engine's record: whole when the gate is read, not whole a day earlier
    state = str(tmp_path / "state")
    os.makedirs(state)
    shutil.copy(policy_record, os.path.join(state, "spot-minutes.db"))
    assert backfill.history_evidence(state, seq["pilot_gate"])["blockers"] == []
    assert "first unbroken on 2027-03-04" in backfill.history_evidence(state, seq["pilot_gate"] - DAY)["blockers"][0]


def test_the_stock_build_never_meets_the_paper_gate_and_with_the_options_input_enabled_here_only_it_is_met_at_02_02_10(tmp_path, policy, policy_record, monkeypatch):
    """The stock build first: the same observed markets, the same evidence, the engine's own spot record beside them.
    Every input reads ready but the options input, which no record can show while the adapter is disabled: the paper
    phase cannot be armed on any date. Then, LABELLED, with the adapter enabled and its host unblocked in this test
    only: every input reads ready at 02:02:10 on 4 March, and at no earlier close."""
    start = at(2027, 3, 3, 22, 0, 20) * 1000
    rows = as_observed(reports(first_seen(start), at(2027, 3, 4, 3), start_ms=start), policy)
    assert series.options_enabled() is False and warmup.ADOPTED is False
    assert paper_gate(tmp_path / "stock", rows, first_seen(start), at(2027, 3, 4, 3)) is None
    state, now = str(tmp_path / "at-0202"), at(2027, 3, 4, 2, 2, 10)
    on_record(state, [m for m in rows if m["close_ts"] // 1000 <= at(2027, 3, 4, 2)][-10:])
    shutil.copy(policy_record, os.path.join(state, "spot-minutes.db"))
    stock = pilot_live.observed_inputs(state, now)
    assert set(stock) == set(shadow.INPUTS) and stock["options"] == (False, pilot_live.OPTIONS_NOT_OBSERVED)
    assert all(ok for n, (ok, _) in stock.items() if n != "options")
    unblocked(monkeypatch)                                                            # TEST ONLY, from here on
    assert all(ok for ok, _ in pilot_live.observed_inputs(state, now).values())
    assert utc(paper_gate(tmp_path / "enabled", rows, first_seen(start), at(2027, 3, 4, 3))) == "03-04 02:02:10"
    early = str(tmp_path / "at-0147")                                                 # one close earlier: the eight still hold a market of 3 March
    on_record(early, [m for m in rows if m["close_ts"] // 1000 <= at(2027, 3, 4, 1, 45)][-10:])
    assert not any(ok for ok, _ in pilot_live.observed_inputs(early, now - Q).values())
    assert ladder.FIRST_ASK_S == 120 and COMPARED_S == 130                            # the engine asks 120 s after a close; the answer's 10 s are invented


def test_the_earlier_claim_of_a_pilot_at_00_15_on_4_march_rested_on_paper_markets_of_3_march_and_none_of_them_counts(tmp_path, policy):
    """The eight paper markets 22:00 to 00:00 of 3 March, reported as the earlier rounds' test reported them (every
    look-back covered, nothing unhealthy), with the history the policy gives them: each is one minute short in every
    second, none counts, and the pilot's gate is not met at 00:02:10 or at any reading through 01:00."""
    first, feed_from = at(2027, 3, 3, 22), at(2027, 3, 3, 20) * 1000
    rows = as_paper(reports(first, at(2027, 3, 4, 1), start_ms=feed_from), policy)
    eight = [m for m in rows if m["close_ts"] // 1000 <= at(2027, 3, 4)]
    assert [hm(m) for m in eight] == ["22:00", "22:15", "22:30", "22:45", "23:00", "23:15", "23:30", "23:45"]
    assert all(why_not(m) == ({"model", "history"}, []) for m in eight)
    state = str(tmp_path / "old")
    shadow_record(state, eight)
    ev = pilot_live.shadow_evidence(state, at(2027, 3, 4, 0, 2, 10))
    assert ev["healthy"] is False and len(ev["blockers"]) == 8 and all("the spot history was not whole at the market's open" in b for b in ev["blockers"])
    assert [c["counts"] for c in ev["launch_criteria"]] == [False] * 8
    assert pilot_gate(tmp_path, rows, first, at(2027, 3, 4, 1), feed_from_ms=feed_from) == (None, None)


# ------------------------------------------------------------------------------------------ what moves it
MOVES = {
    # the observe run's start and what its markets lacked; then: the first observed market counted, the paper gate, the first
    # paper market counted, the pilot (UTC); the pilot in New York; the parts of the criteria the failed market fails
    "a later acknowledged release: 10 March 14:07 UTC, the observe run from 14:07:20": (
        dict(observe_from_ms=at(2027, 3, 10, 14, 7, 20) * 1000, last_s=at(2027, 3, 10, 23)),
        ("03-10 15:15:00", "03-10 17:17:10", "03-10 18:30:00", "03-10 20:45:00"), "03-10 15:45 EST", None),
    "a release after the clocks change in New York: 15 March 13:00 UTC": (
        dict(observe_from_ms=at(2027, 3, 15, 13, 0, 20) * 1000, last_s=at(2027, 3, 15, 22)),
        ("03-15 14:15:00", "03-15 16:17:10", "03-15 17:30:00", "03-15 19:45:00"), "03-15 15:45 EDT", None),
    "a release on 4 March at 16:00 UTC: the 5 pm exclusion breaks the paper run": (
        dict(observe_from_ms=at(2027, 3, 4, 16, 0, 20) * 1000, last_s=at(2027, 3, 5, 2)),
        ("03-04 17:15:00", "03-04 19:17:10", "03-04 20:30:00", "03-05 00:15:00"), "03-04 19:15 EST", None),
    "an observed market fails: one decision of the 00:30 market 301 ms after its second": (
        dict(observe_from_ms=at(2027, 3, 3, 22, 0, 20) * 1000, last_s=at(2027, 3, 4, 8), observe_lacked={at(2027, 3, 4, 0, 30): {"late": {412: 301}}}),
        ("03-04 00:00:00", "03-04 02:47:10", "03-04 04:00:00", "03-04 06:15:00"), "03-04 01:15 EST", {"model"}),
    "a paper market fails: the frozen code could not read the book at one order of the 04:15 market": (
        dict(observe_from_ms=at(2027, 3, 3, 22, 0, 20) * 1000, last_s=at(2027, 3, 4, 8),
             paper_lacked={at(2027, 3, 4, 4, 15): {"orders": {**ORDERS, 300: ("no", "unavailable")}, "unreadable": {301: "unavailable"}}}),
        ("03-04 00:00:00", "03-04 02:02:10", "03-04 03:15:00", "03-04 06:45:00"), "03-04 01:45 EST", {"book", "orders"}),
    "the exchange never answers for the published candles of one observed market (00:45)": (
        dict(observe_from_ms=at(2027, 3, 3, 22, 0, 20) * 1000, last_s=at(2027, 3, 4, 8), no_candles={at(2027, 3, 4, 0, 45)}),
        ("03-04 00:00:00", "03-04 03:02:10", "03-04 04:15:00", "03-04 06:30:00"), "03-04 01:30 EST", None),
}


@pytest.mark.parametrize("case", list(MOVES))
def test_what_moves_the_first_pilot_opening_a_later_release_a_failed_market_a_candle_that_never_comes(tmp_path, policy, options_route, case):
    """Each read from the same gates. From the first counted observed market O of an unbroken run of eight: the paper
    gate at O + 2 h + 130 s, the first counted paper market at O + 3 h 15 min (the paper run's own look-backs), the
    pilot at O + 5 h 30 min, unless the 5 pm exclusion or a failed market breaks a run; then eight new consecutive
    markets are needed after it."""
    kw, expected, new_york, parts = MOVES[case]
    seq = sequence(tmp_path, policy, **kw)
    assert told(seq) == expected and ny(seq["pilot"]) == new_york
    if parts is not None:                                 # the market that failed is named by the criteria's own judge, and by nothing else
        failed = [m for rows, lacked in (("observed", "observe_lacked"), ("paper", "paper_lacked")) for m in seq[rows] if m["open_ts"] // 1000 in (kw.get(lacked) or {})]
        assert [why_not(m) for m in failed] == [(parts, [])]


def test_a_spot_candle_that_arrives_late_costs_the_markets_decided_without_it_and_nothing_more(tmp_path, policy_record, policy, options_route):
    """Invented: Coinbase's stream breaks inside the minute 00:07 of 4 March, so that minute is left to the venue's own
    candle history, which answers at 00:09:40. From 00:08:00 until then the clock reads a minute that is not on hand:
    100 scheduled seconds of the 00:00 market are not on a whole history, and it does not count. The next market does."""
    minute, arrives = at(2027, 3, 4, 0, 7), at(2027, 3, 4, 0, 9, 40)
    st = store.MinuteStore(policy_record, readonly=True)
    try:
        h = Then(History.of(st, without={minute}), policy, arrives)
    finally:
        st.close()
    assert h.at(at(2027, 3, 4, 0, 7, 59)) == (63 * 1440 + 1 + 7, 63 * 1440 + 1 + 7, None)          # the minute is still open: not read yet
    assert h.at(at(2027, 3, 4, 0, 8, 0)) == (63 * 1440 + 1 + 8, 63 * 1440 + 8, minute) and h.at(arrives)[2] is None
    seq = sequence(tmp_path, h, observe_from_ms=at(2027, 3, 3, 22, 0, 20) * 1000, last_s=at(2027, 3, 4, 7))
    first = next(m for m in seq["observed"] if m["open_ts"] // 1000 == at(2027, 3, 4))
    assert why_not(first) == ({"model"}, []) and first["qualification"]["model"]["on_a_whole_history"] == 898 - 100
    assert first["qualification"]["model"]["first_not_covered"]["second"] == 480
    assert told(seq) == ("03-04 00:15:00", "03-04 02:17:10", "03-04 03:30:00", "03-04 05:45:00") and ny(seq["pilot"]) == "03-04 00:45 EST"


def test_one_spot_minute_the_venue_has_no_candle_for_keeps_every_market_from_counting_for_64_days(tmp_path, policy_record, options_route):
    """REPORTED AS A CONFLICT (docs/LAUNCH_CRITERIA.md): the frozen clock has its own rule for a minute without a
    candle and the pilot's existing history gate accepts a confirmed one; the launch criteria, read literally
    ("contiguous usable coverage"), do not. One such minute, 17 January 03:12 UTC here (invented), is in the history
    of every second from 03:13 that day through 21 March: the first market that can count opens at 00:00 UTC on
    22 March (20:00 on 21 March in New York, EDT), and the first pilot at 05:30 UTC, eighteen days after 4 March."""
    absent = at(2027, 1, 17, 3, 12)
    st = store.MinuteStore(policy_record, readonly=True)
    try:
        h = History.of(st, without={absent})
    finally:
        st.close()
    for second in (at(2027, 3, 4), at(2027, 3, 21, 23, 59, 59)):
        need, held, first = h.at(second)
        assert (need - held, first) == (1, absent), utc(second)
    assert h.at(at(2027, 3, 22)) == (63 * 1440 + 1, 63 * 1440 + 1, None)
    assert (at(2027, 3, 22) - absent // DAY * DAY) // DAY == 64
    seq = sequence(tmp_path, h, observe_from_ms=at(2027, 3, 21, 22, 0, 20) * 1000, last_s=at(2027, 3, 22, 7))
    assert told(seq) == ("03-22 00:00:00", "03-22 02:02:10", "03-22 03:15:00", "03-22 05:30:00")
    assert (ny(seq["first_observed_counted"]), ny(seq["pilot"])) == ("03-21 20:00 EDT", "03-22 01:30 EDT")
    # the day's last minute is also the minute BEFORE the 63 days of the day 64 days later: one day more
    late = History(t for t in h.minutes + [absent] if t != at(2027, 1, 17, 23, 59))
    assert late.at(at(2027, 3, 22))[1:] == (63 * 1440, at(2027, 1, 17, 23, 59)) and late.at(at(2027, 3, 23)) == (63 * 1440 + 1, 63 * 1440 + 1, None)
    # the pilot's existing history gate, on the same day and a record that NOTES the minute as absent (asked for twice): it passes on 4 March
    state = str(tmp_path / "noted")
    os.makedirs(state)
    shutil.copy(policy_record, os.path.join(state, "spot-minutes.db"))
    st = store.MinuteStore(os.path.join(state, "spot-minutes.db"))
    try:
        st.db.execute("DELETE FROM minutes WHERE t = ?", (absent,))
        st.db.commit()
        for asked in (at(2027, 1, 17, 3, 20), at(2027, 1, 17, 4, 20)):
            st.not_in_the_history([absent], asked)
        assert st.history(at(2027, 3, 4, 5, 17, 10))["days_whole_but_for_minutes_the_venue_does_not_have"] == 1
    finally:
        st.close()
    assert backfill.history_evidence(state, at(2027, 3, 4, 5, 17, 10))["blockers"] == []


# ------------------------------------------------------------------------------------------ what a restart resets
def test_a_restart_of_the_observe_run_starts_its_look_backs_and_the_run_of_eight_again_and_the_spot_record_stays(tmp_path, policy, policy_record, options_route):
    """The observe run ends at 00:40:00 on 4 March, two counted markets in, and a new process starts at once. What
    starts again: the index's hour (and its 5.001 s boundary sample), the ladder's preceding minute, 30 s of each
    venue's flow, "seen from its open" for the market the restart cut, and the run of eight. What does not: the
    durable spot record (the history is as whole as before)."""
    restart = at(2027, 3, 4, 0, 40)
    assert lookback.first_coverable("kalshi", restart) == restart + 3606 and lookback.first_coverable("coinbase", restart) == restart + 30
    assert lookback.first_coverable("kalshi_hourly", restart) == restart + 60          # the minute after the one in which it started
    before = as_observed(reports(at(2027, 3, 3, 22, 15), at(2027, 3, 4, 0, 15), start_ms=at(2027, 3, 3, 22, 0, 20) * 1000), policy)
    after = as_observed(reports(first_seen(restart * 1000), at(2027, 3, 4, 5), start_ms=restart * 1000), policy)
    for i, m in enumerate(after):                                                       # the second run's own markets and run id
        m.update(run_id="obs-2", ticker=f"KXBTC15M-R{i:02d}")
    assert [hm(m) for m in before if not gate_faults(m)] == ["00:00", "00:15"]
    assert hm(next(m for m in after if not gate_faults(m))) == "01:45"                  # the first quarter-hour after 01:40:06
    met = None
    for c in range(at(2027, 3, 4, 0, 30), at(2027, 3, 4, 5) + 1, Q):
        state = str(tmp_path / f"s{c}")
        done1, done2 = [m for m in before if m["close_ts"] // 1000 <= c], [m for m in after if m["close_ts"] // 1000 <= c]
        write_run(state, done1[-10:], "obs-1")
        write_run(state, done2[-10:], "obs-2")
        ladder_record(state, (done1 + done2)[-10:])
        if all(ok for n, (ok, _) in pilot_live.observed_inputs(state, c + COMPARED_S).items() if n != "warmup"):
            met = c + COMPARED_S
            break
    assert utc(met) == "03-04 03:47:10"                                                 # without the restart: 02:02:10
    st = store.MinuteStore(policy_record, readonly=True)                                # the record a new process is handed: unchanged
    try:
        assert st.history(restart)["complete"] is True
    finally:
        st.close()
    assert policy.at(restart) == (63 * 1440 + 1 + 40, 63 * 1440 + 1 + 40, None)


# ------------------------------------------------------------------------------------------ the hypothetical exception
def test_the_hypothetical_exception_for_observation_from_22_40_on_30_december_begins_at_27_october_23_59(tmp_path):
    """UNADOPTED (`warmup.ADOPTED` is False): arithmetic only. Under the launch criteria the history must be whole at
    the open of every counted market, in the observe phase too, so the exception's forward start has to be the OBSERVE
    run's start, not the pilot's: its minutes are handed only to a process started at or after the forward start, and
    an approval lapses unused 15 minutes after it. For an observe run from 30 December 22:40 UTC the interval begins at
    27 October 23:59 and holds 92,081 minutes. 1,680 of the 5 pm study's observed minutes lie in the part only the
    exception could give (7 to 29 December); the whole interval holds 1,800, the other 120 being 30 December's own
    20:00 to 22:00, fetched under the existing policy."""
    f = at(2026, 12, 30, 22, 40)
    assert warmup.ADOPTED is False and warmup.for_process(str(tmp_path), f) is None
    iv = warmup.interval(f)
    assert (iv["first_minute"], iv["last_minute"], iv["minutes_expected"]) == ("2026-10-27T23:59Z", "2026-12-30T22:39Z", 92_081)
    assert iv["minutes_expected"] == 1 + 63 * 1440 + (22 * 60 + 40)
    held = iv["held_under_the_exception"]
    assert (held["first_minute"], held["last_minute"], held["minutes"]) == ("2026-12-07T00:00Z", "2026-12-29T23:59Z", 33_120)
    assert [r["minutes"] for r in iv["fetched_under_the_existing_policy"]["ranges"]] == [57_601, 1_360]
    # the first market an observe run from F covers by its look-backs opens at 23:45: its history begins at the interval's first minute
    first_covered = -(-lookback.first_coverable("kalshi", f) // Q) * Q
    assert utc(first_covered) == "12-30 23:45:00" and warmup.needed_from(first_covered) == iv["first_minute_s"] == at(2026, 10, 27, 23, 59)
    assert all(warmup.needed_from(t) >= iv["first_minute_s"] for t in (f, at(2026, 12, 31), at(2027, 1, 15), at(2027, 3, 3, 23, 59)))
    # a forward start at the PILOT's opening would begin a day later, and an observe run of 30 December would be handed nothing of it
    assert warmup.interval(at(2026, 12, 31, 5, 30))["first_minute"] == "2026-10-28T23:59Z" and warmup.LAPSE_UNUSED_S == 900
    # the 5 pm study's observed minutes: 1,680 inside the exception's own part, 1,800 in the whole interval
    a, b = held["range_s"]
    assert held_study_minutes(a, b) == 14 * 120 == 1_680
    assert held_study_minutes(iv["first_minute_s"], iv["end_s"]) == 1_800
    assert held_study_minutes(b, iv["end_s"]) == 120 and held_study_minutes(iv["first_minute_s"], a) == 0 and f > at(2026, 12, 30, 22)


def the_study_s_minutes_of_the_window(t: int) -> bool:
    """A minute of the protected window in the 5 pm study's observed hours (20:00 to 22:00 UTC on its close dates)."""
    return store.protected_minute(t) and fivepm.market_excluded(t // DAY * DAY + 22 * 3600) and 20 * 3600 <= t % DAY < 22 * 3600


HYPOTHETICAL = {
    "the exception whole (a test-only stand-in), observation from 22:40 on 30 December": (
        lambda t: True, at(2026, 12, 30, 22, 40) * 1000, at(2026, 12, 31, 7),
        ("12-31 00:00:00", "12-31 02:02:10", "12-31 03:15:00", "12-31 05:30:00"), "12-31 00:30 EST"),
    "the same with the study's 1,680 minutes left out: nothing counts before 3 March": (
        lambda t: not the_study_s_minutes_of_the_window(t), at(2027, 3, 2, 22, 0, 20) * 1000, at(2027, 3, 3, 7),
        ("03-03 00:00:00", "03-03 02:02:10", "03-03 03:15:00", "03-03 05:30:00"), "03-03 00:30 EST"),
}


@pytest.mark.parametrize("case", list(HYPOTHETICAL))
def test_hypothetically_with_the_coinbase_only_exception_the_first_pilot_opening(tmp_path, options_route, case):
    """HYPOTHETICAL, TEST ONLY: `warmup.ADOPTED` is False in the build and stays False here. A stand-in history holds
    what an adopted exception would (every minute from 27 October 23:59), or the same without the 5 pm study's observed
    minutes of 16 to 29 December (which the build's exception cannot do: it holds the window whole or not at all).
    The options record is made up as first whole at 31 December 00:00 UTC (its 24-hour window may not reach into 7 to
    29 December: tests/test_release_calendar.py), so no market of 30 December counts either way."""
    holds, observe_from_ms, last_s, expected, new_york = HYPOTHETICAL[case]
    assert warmup.ADOPTED is False
    h = History(t for t in range(at(2026, 10, 27, 23, 59), last_s + Q, 60) if holds(t))
    assert len([t for t in range(at(2026, 12, 7), at(2026, 12, 30), 60) if not holds(t)]) in (0, 1_680)
    options_first = at(2026, 12, 31)
    off = {q: {"options_off": {s: NOT_WHOLE for s in range(900)}} for q in range(first_seen(observe_from_ms), last_s + Q, Q) if q < options_first}
    seq = sequence(tmp_path, h, observe_from_ms=observe_from_ms, last_s=last_s, observe_lacked=off, paper_lacked=off)
    assert told(seq) == expected and ny(seq["pilot"]) == new_york
    if off:                                               # 23:45 on 30 December: every look-back covered, the history whole, and no options input
        last_of_the_30th = next(m for m in seq["observed"] if m["open_ts"] // 1000 == at(2026, 12, 30, 23, 45))
        assert qualify.faults(last_of_the_30th, "observe", without=("options",)) == [] and pilot_live._observed_faults(last_of_the_30th) == []
        assert len(pilot_live._options_faults(last_of_the_30th)) == 1
