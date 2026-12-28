"""From the observe run to the paper run, on files alone: the paper phase's gate, and what lets the paper PROCESS in
before it is met (Prompt 27, item 3; Prompt 28, item 3).

THE GATE IS NOT CHANGED. It asks whether the frozen clock's seven-day window is whole NOW (`pilot_live.observed_inputs`):
the 10,080 minutes up to the one that has just ended, and the one before them. Only a running shadow run adds the newest
minute to the record, and the paper preview is refused while the observe run is authorized. So between the two runs the
gate is met inside ONE clock minute, the one that follows the newest minute on record, and at no time after it.

WHAT CHANGED (owner, 28 December 2026). The steps that only let the process in (its preview, arm, start and restart)
read `pilot_live.entry_inputs`: the same answers, except that the newest spot minutes may still be missing when every one
of them belongs to the last hour. The process then starts in the WAITING STATE, asks the venue for them, and begins no
market until the gate above is met. tests/test_paper_waits.py runs that process; here is what lets it in and what does not.

Invented data only; the options input is enabled in these tests only.
"""
from __future__ import annotations

import json
import os

import pytest

from kalshi_trading import fivepm, qualify
from kalshi_trading.modes import backfill, pilot_live, shadow, shadow_run
from kalshi_trading.strategy_a import store
import qkit
import test_warmup
from test_paper_readiness import LAST_CLOSE, on_record, seen, unblocked, with_options
from test_shadow_auth import World
from test_warmup import SAID, at, flat, online  # noqa: F401 - `online` is a fixture

END = at(2027, 1, 10, 3, 2)                       # the newest minute on record ended here, two minutes after the eighth's close
WEEK = 7 * 86_400


def spot(state: str, *, lacking=()) -> None:
    st = store.MinuteStore(os.path.join(state, "spot-minutes.db"))
    st.put([r for r in flat(END - WEEK - 60, END) if r[0] not in lacking], "rest", END)
    st.close()


@pytest.fixture
def observed(tmp_path, monkeypatch):
    """What an observe run leaves when it has shown everything asked of it: eight whole markets, the ladder's comparison
    clean, every minute of the seven days. HYPOTHETICAL: the options input is enabled in this test only."""
    unblocked(monkeypatch)
    w = World(tmp_path / "w", now=END * 1000)
    w.state = os.path.dirname(w.art)
    on_record(w.state, [seen(i, LAST_CLOSE - 900 * (7 - i), **with_options()) for i in range(8)])
    spot(w.state)
    return w


def gate(w) -> dict:
    """The paper phase's gate, from files, at this second: what must be met before anything is decided or counted."""
    return pilot_live.observed_inputs(w.state, w.clock.t // 1000)


def entry(w) -> dict:
    """What `kt shadow check / preview / arm` and the run's own start read: whether the process may be let in."""
    return pilot_live.entry_inputs(w.state, w.clock.t // 1000)


def lacking(fs: dict) -> dict:
    return {name: why for name, (ok, why, *_) in fs.items() if not ok}


@pytest.mark.parametrize("phase", ("observe", "paper"))
def test_with_the_5_pm_exclusion_the_gate_of_a_run_that_goes_on_cleanly_is_not_met_from_22_00_to_00_02_utc(tmp_path, monkeypatch, phase):
    """A day on which nothing goes wrong (11 January 2027). The four markets that close from 21:15 to 22:00 UTC are left out, so
    the last eight reported stay those up to 21:00, whose hour ends at 22:00:00, and the next eight in a row are reported by
    00:02:10. In between no paper process is let in: neither after an observe run ended then, nor at a restart of a paper run
    that has eight clean markets of its own."""
    unblocked(monkeypatch)
    state = str(tmp_path)
    day = at(2027, 1, 11)
    closes = [c for c in range(day + 18 * 3600, day + 25 * 3600, 900) if not fivepm.market_excluded(c)]
    assert [c - day for c in closes if 21 * 3600 <= c - day <= 22 * 3600 + 900] == [21 * 3600, 22 * 3600 + 900]
    st = store.MinuteStore(os.path.join(state, "spot-minutes.db"))
    st.put(flat(day + 18 * 3600 - WEEK - 60, day + 25 * 3600), "rest", day + 25 * 3600)
    st.close()

    def met(asked, now_s) -> bool:
        reported = [c for c in closes if c + 130 <= now_s]       # each is reported 130 seconds after its close
        on_record(state, [seen(i, c, phase=phase, **with_options()) for i, c in enumerate(reported)])
        return all(v[0] for v in asked(state, now_s).values())
    at_ = {hms: day + s for hms, s in (("21:59:59", 79_199), ("22:00:00", 79_200), ("22:00:01", 79_201), ("22:17:10", 80_230), ("23:59:59", 86_399),
                                       ("00:02:09", 86_529), ("00:02:10", 86_530))}
    assert {k: met(pilot_live.observed_inputs, s) for k, s in at_.items()} == {k: met(pilot_live.entry_inputs, s) for k, s in at_.items()} == {
        "21:59:59": True, "22:00:00": True, "22:00:01": False, "22:17:10": False, "23:59:59": False, "00:02:09": False, "00:02:10": True}


class Connects(Exception):
    """The run's start reached its first connection: every gate lies before it. These tests end there."""


def start(w) -> None:
    def connect():
        raise Connects
    shadow_run.start(state_dir=w.state, artifacts_dir=w.art, connect_api=connect, fees=None, stop_file=os.path.join(w.state, "STOP"), signals=False, clock=w.clock)


# ------------------------------------------------------------------------------------------ the gate, as it was
@pytest.mark.parametrize("after_s, held", ((0, 10_080), (59, 10_080), (60, 10_079), (119, 10_079), (240, 10_076)))
def test_the_gate_is_met_in_the_clock_minute_after_the_newest_minute_on_record_and_in_no_later_one(observed, after_s, held):
    w = observed
    w.clock.t = (END + after_s) * 1000
    if held == 10_080:
        assert lacking(gate(w)) == {}
    else:                                                                          # nothing else is lacking, and nothing else has changed
        assert list(lacking(gate(w))) == ["warmup"] and f"is not whole ({held} of 10080 minutes" in lacking(gate(w))["warmup"], lacking(gate(w))


# ------------------------------------------------------------------------------------------ what lets the process in, waiting
REFUSED, NOTHING = "refused", "nothing"
INTERIOR = END - 120                                                              # a minute with newer ones on record after it


@pytest.mark.parametrize("after_s, gone, waits", (
    (0, (), NOTHING), (59, (), NOTHING),                                          # the minute in progress is neither read nor missed
    (60, (), (END, 60, 1)), (119, (), (END, 119, 1)), (120, (), (END, 120, 2)),
    (3599, (), (END, 3599, 59)), (3600, (), (END, 3600, 60)), (3601, (), REFUSED),     # an hour, to the second
    (59, (INTERIOR,), (INTERIOR, 179, 1)), (240, (INTERIOR,), (INTERIOR, 360, 5)),      # counted from the FIRST minute missing, not the newest there
    (240, (END - 3360,), (END - 3360, 3600, 5)), (241, (END - 3360,), REFUSED), (240, (END - 3420,), REFUSED),
    (240, (END - WEEK // 2,), REFUSED), (240, (END + 240 - WEEK,), REFUSED), (240, (END + 240 - WEEK - 60,), REFUSED),
    (240, (END - WEEK,), (END, 240, 4)),                                          # the window has moved past it: not needed now
), ids=("at-once", "the-minute-in-progress", "one-minute", "still-one", "two", "just-below", "at-the-limit", "just-over", "interior-alone", "interior-and-newest",
        "interior-at-the-limit", "interior-just-over", "interior-a-minute-over", "mid-week", "the-oldest", "the-one-before", "older-than-the-window"))
def test_the_process_is_let_in_only_when_every_missing_minute_belongs_to_the_last_hour(tmp_path, after_s, gone, waits):
    """An interior minute is never filled by assumption: missing within the last hour it is waited for (the venue is asked
    for it like any other), missing from before it keeps the process out, however new the newest minute is."""
    state, now = str(tmp_path), END + after_s
    spot(state, lacking=gone)
    strict, let_in = pilot_live.observed_inputs(state, now)["warmup"], pilot_live.entry_inputs(state, now)["warmup"]
    if waits == NOTHING:
        assert strict[0] is True and let_in == strict and shadow.waits_for({"warmup": let_in}) is None
        return
    assert strict[0] is False and len(strict) == 2 and "may not start waiting" not in strict[1]
    if waits == REFUSED:
        assert let_in[0] is False and len(let_in) == 2 and let_in[1].startswith(strict[1]) and "may not start waiting for them either" in let_in[1]
        assert shadow.waits_for({"warmup": let_in}) is None
        return
    up_to, age, n = waits
    assert let_in[0] is True and shadow.waits_for({"warmup": let_in}) == {"on_record_up_to_s": up_to, "age_s": age, "minutes_missing": n}
    assert f"ended {age} s ago (at most 3600), and {n} since then are missing" in let_in[1] and "and for nothing else" in let_in[1]


def test_nothing_but_the_newest_minutes_is_let_through_and_every_other_answer_is_the_gate_s_own(observed, tmp_path):
    w = observed
    assert pilot_live.ENTER_WITHIN_S == 3600                                       # the owner's hour
    empty = pilot_live.entry_inputs(str(tmp_path / "nothing"), END)
    assert empty == pilot_live.observed_inputs(str(tmp_path / "nothing"), END) and empty["warmup"] == (False, empty["warmup"][1])
    for after_s in (0, 240, LAST_CLOSE + 3600 - END, LAST_CLOSE + 3601 - END):
        w.clock.t = (END + after_s) * 1000
        strict, let_in = gate(w), entry(w)
        assert {k: v for k, v in let_in.items() if k != "warmup"} == {k: v for k, v in strict.items() if k != "warmup"}
    assert "the last reported market closed 3601 s ago" in lacking(entry(w))["kalshi"] and entry(w)["warmup"][0] is True   # the proof's own hour is over first
    with open(os.path.join(w.state, "shadow", "obs-1.markets.jsonl")) as fh:
        rows = [json.loads(x) for x in fh]
    rows[3]["inputs"]["seconds_the_feed_was_unhealthy"] = 1                        # one unhealthy second in one of the eight
    on_record(w.state, rows)
    w.clock.t = (END + 240) * 1000
    assert set(lacking(entry(w))) == set(shadow.INPUTS) - {"warmup"}


@pytest.mark.parametrize("step_s", (120, 850))
def test_the_hand_over_at_a_person_s_pace_is_let_in_at_every_step(observed, step_s):
    """The preview, the arm, the start and a restart, two minutes apart; then about fourteen minutes apart, which is the
    slowest even pace the eighth market's hour leaves. (The arm is due within its own five minutes: at the slow pace a new
    preview is made just before it.) Before this change the first of these steps was already refused."""
    w, window = observed, dict(end_ts=(END + 7200) * 1000, resume_after_restart=True)
    w.clock.t = (END + step_s) * 1000
    assert list(lacking(gate(w))) == ["warmup"] and lacking(entry(w)) == {}
    p = w.preview(feed_status=entry(w), **window)
    assert p["how_it_starts"] == shadow.WAITING_NOTE and p["spot_minutes_missing_now"] == {"on_record_up_to_s": END, "age_s": step_s, "minutes_missing": step_s // 60}
    if step_s * 1000 > shadow.ARM_WITHIN_MS:
        w.clock.t = (END + 2 * step_s - 60) * 1000
        with pytest.raises(shadow.ShadowBlocked, match="expired"):
            w.arm(p, feed_status=entry(w))
        p = w.preview(feed_status=entry(w), **window)
    w.clock.t = (END + 2 * step_s) * 1000
    w.arm(p, feed_status=entry(w))
    w.clock.t = (END + 3 * step_s) * 1000
    with pytest.raises(Connects):
        start(w)
    w.led.set_meta("shadow_started", w.clock())                                   # as the run does once its sources are attached
    w.clock.t = (END + 4 * step_s) * 1000
    with pytest.raises(Connects):
        start(w)
    assert shadow.active(w.led).run_id == p["run_id"] and w.clock.t // 1000 <= LAST_CLOSE + pilot_live.HEALTHY_WITHIN_S


@pytest.mark.parametrize("late", ("preview", "arm", "start", "restart"))
def test_a_step_after_the_eighth_market_s_hour_is_refused_and_a_run_that_was_authorized_stays_so(observed, late):
    """The observation proof keeps its own validity: an hour after the eighth market's close no step is let in, whatever
    the spot record holds. Before anything connects."""
    w = observed
    over = (LAST_CLOSE + pilot_live.HEALTHY_WITHIN_S + 1) * 1000
    refused = pytest.raises(shadow.ShadowBlocked, match="the last reported market closed 3601 s ago")
    window = dict(end_ts=(END + 7200) * 1000, resume_after_restart=True)
    if late == "preview":
        w.clock.t = over
        with refused:
            w.preview(feed_status=entry(w), **window)
        assert w.led.db.execute("SELECT COUNT(*) FROM authorizations").fetchone()[0] == 0
        return
    w.clock.t = over - 120_000
    p = w.preview(feed_status=entry(w), **window)
    if late == "arm":
        w.clock.t = over
        with refused:
            w.arm(p, feed_status=entry(w))
        assert shadow.active(w.led) is None
        return
    w.arm(p, feed_status=entry(w))
    if late == "restart":
        w.led.set_meta("shadow_started", w.clock())
    w.clock.t = over
    for _ in range(2):
        with refused:
            start(w)
    assert shadow.active(w.led).run_id == p["run_id"]


def test_the_service_s_own_restart_after_a_crash_is_let_in_at_any_second_of_a_minute(observed):
    """`kt-shadow.service` starts again 30 seconds after a crash, and exit 2 (a refusal) is not tried again. A crash in
    the second half of a minute used to end the paper run for good: the process came back in a later minute than the
    newest on record. It is now let in, waiting."""
    with open(os.path.join(os.path.dirname(__file__), "..", "deploy", "systemd", "kt-shadow.service")) as fh:
        unit = fh.read().splitlines()
    assert "RestartSec=30" in unit and "RestartPreventExitStatus=2" in unit
    w, starts_up_s = observed, 3                                                  # made up: from the process's start to the gate
    for crash_s, met_at_once in ((0, True), (26, True), (27, False), (59, False)):
        w.clock.t = (END + crash_s + 30 + starts_up_s) * 1000
        assert (lacking(gate(w)) == {}) is met_at_once and lacking(entry(w)) == {}, crash_s
        assert (shadow.waits_for(entry(w)) is None) is met_at_once


# ------------------------------------------------------------------------------------------ where the missing minutes come from
def test_the_candle_backfill_cannot_add_the_newest_minutes_and_a_run_s_own_catch_up_can(observed, tmp_path, online):  # noqa: F811
    """`kt backfill` asks for no minute that ended less than an hour ago. A run (an observe run, or a paper run that
    waits) asks the venue for what is missing first (`store.Backfill`): complete minutes only, each five seconds after it
    ended. From then on the gate is met again, a minute at a time."""
    w = observed
    v = test_warmup.World(tmp_path / "backfill", now=END + 300)
    with pytest.raises(backfill.BackfillBlocked, match="only minutes that ended 3600 s ago or more are asked for"):
        v.backfill(warmup_exception=False, permission=SAID, from_s=END, until_s=END + 240)
    assert v.venue.requests == 0
    now = END + 240
    w.clock.t = now * 1000
    assert list(lacking(gate(w))) == ["warmup"]
    assert catch_up(w.state, now) == (END, END + 180)                              # the minute that ended this second is not asked for yet
    assert list(lacking(gate(w))) == ["warmup"] and shadow.waits_for(entry(w)) == {"on_record_up_to_s": END + 180, "age_s": 60, "minutes_missing": 1}
    w.clock.t = (now + 5) * 1000
    assert catch_up(w.state, now + 5) == (END + 180, END + 240) and lacking(gate(w)) == {} and shadow.waits_for(entry(w)) is None
    w.clock.t = (END + 300) * 1000
    assert list(lacking(gate(w))) == ["warmup"]                                   # and the next minute is wanted again


def catch_up(state: str, now_s: int) -> tuple[int, int]:
    """The first request of a run's own catch-up (`store.Backfill`), answered in full by a made-up venue."""
    class Hub:
        def on_slow(self, *a, **kw):
            pass
    st = store.MinuteStore(os.path.join(state, "spot-minutes.db"))
    try:
        b = store.Backfill(st, Hub(), earliest_s=END - WEEK - 60)
        b.plan(now_s)
        a, z = b.request()
        b.on_answer(json.dumps({"asked": [a, z], "candles": [r + [1.0] for r in flat(a, z)]}), now_s * store.NS)
        return a, z
    finally:
        st.close()


def test_a_market_whose_clock_lacked_the_missing_minutes_would_not_count_either():
    """The criteria are not touched: the 63 days and the minute before them whole at every scheduled second of a market."""
    m = {"ticker": "KXBTC15M-27JAN10-08", "phase": "paper", "open_ts": (LAST_CLOSE + 900) * 1000, "close_ts": (LAST_CLOSE + 1800) * 1000}
    short = qkit.qualified(dict(m), history_short={s: (10, END) for s in range(900)})
    assert {part for part, _ in qualify.judge(short, "paper")} == {"model", "history"} and qualify.judge(qkit.qualified(dict(m)), "paper") == []
