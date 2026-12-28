"""From the observe run to the paper run: how long the paper phase's own gate leaves for it (Prompt 27, item 3).

The gate asks whether the frozen clock's seven-day window is whole NOW (`pilot_live._seven_days`): the 10,080 minutes
up to the one that has just ended, and the one before them. Only a running shadow run adds the newest minute to the
record. The paper preview is refused while the observe run is authorized, so that run has ended by then, and the same
question is put again at the arm, at the paper run's own start and at every resume after a restart. The hand-over
therefore has to happen inside ONE clock minute, the one that follows the newest minute on record: from the next
minute on the window is a minute short and the paper phase is refused.

The installed build (7b656aa) behaves the same: the gate dates from Prompt 22 and is NOT changed here. It fails
closed, and the observed markets stay on record. The rehearsal of June did not show it, because the owner's steps take
no time there; tests/test_december_continuous.py runs into it on the production path as soon as they do.

The last two tests are a TEST-ONLY comparison with the smallest change that would leave a person minutes instead of
seconds. No production file holds it, and whether to make it is the owner's decision. Invented data only; the options
input is enabled in these tests only.
"""
from __future__ import annotations

import json
import os

import pytest

from kalshi_trading import qualify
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
    """As `kt shadow check / preview / arm` and the run's own start read it: from files, at this second."""
    return pilot_live.observed_inputs(w.state, w.clock.t // 1000)


def lacking(w) -> dict:
    return {name: why for name, (ok, why) in gate(w).items() if not ok}


class Connects(Exception):
    """The run's start reached its first connection: every gate lies before it. These tests end there."""


def start(w) -> None:
    def connect():
        raise Connects
    shadow_run.start(state_dir=w.state, artifacts_dir=w.art, connect_api=connect, fees=None, stop_file=os.path.join(w.state, "STOP"), signals=False, clock=w.clock)


# ------------------------------------------------------------------------------------------ the build as it is
@pytest.mark.parametrize("after_s, held", ((0, 10_080), (59, 10_080), (60, 10_079), (119, 10_079), (240, 10_076)))
def test_the_gate_is_met_in_the_clock_minute_after_the_newest_minute_on_record_and_in_no_later_one(observed, after_s, held):
    w = observed
    w.clock.t = (END + after_s) * 1000
    if held == 10_080:
        assert lacking(w) == {}
    else:                                                                          # nothing else is lacking, and nothing else has changed
        assert list(lacking(w)) == ["warmup"] and f"is not whole ({held} of 10080 minutes" in lacking(w)["warmup"], lacking(w)


@pytest.mark.parametrize("late", (None, "preview", "arm", "start", "restart"))
def test_every_step_of_the_hand_over_puts_the_question_again_and_the_one_in_a_later_minute_is_refused(observed, late):
    """The preview, the arm, the start and a restart of the paper run at 10, 25, 40 and 55 seconds of the one minute: all
    pass. With one of them in the next minute, that one is refused before anything connects. The arm's own five minutes
    do not help. A run that was authorized stays authorized and cannot go on: each new start is refused the same way."""
    w = observed

    def moment(step: str) -> None:
        w.clock.t = (END + (60 if step == late else {"preview": 10, "arm": 25, "start": 40, "restart": 55}[step])) * 1000
    refused = pytest.raises(shadow.ShadowBlocked, match=r"input warmup: .* \(10079 of 10080 minutes")
    window = dict(end_ts=(END + 7200) * 1000, resume_after_restart=True)
    moment("preview")
    if late == "preview":
        with refused:
            w.preview(feed_status=gate(w), **window)
        assert w.led.db.execute("SELECT COUNT(*) FROM authorizations").fetchone()[0] == 0
        return
    p = w.preview(feed_status=gate(w), **window)
    moment("arm")
    if late == "arm":
        with refused:
            w.arm(p, feed_status=gate(w))
        assert shadow.active(w.led) is None and p["expires_ts"] - w.clock.t > 4 * 60_000
        return
    w.arm(p, feed_status=gate(w))
    moment("start")
    for _ in range(2 if late == "start" else 0):
        with refused:
            start(w)
    if late == "start":
        assert shadow.active(w.led).run_id == p["run_id"] and w.led.get_meta("shadow_started") is None
        return
    with pytest.raises(Connects):
        start(w)
    w.led.set_meta("shadow_started", w.clock())                                   # as the run does once its sources are attached
    moment("restart")
    if late is None:
        with pytest.raises(Connects):
            start(w)
        return
    for _ in range(2):
        with refused:
            start(w)
    assert shadow.active(w.led).run_id == p["run_id"]


def test_the_service_s_own_restart_is_in_time_only_after_a_crash_in_the_first_half_of_a_minute(observed):
    """`kt-shadow.service` starts again 30 seconds after a crash, and exit 2 (a refusal) is not tried again: with every
    minute on record up to the crash, the paper run goes on only if those 30 seconds and its own start-up end inside the
    minute it crashed in. Otherwise it is over until an observe run has filled the record."""
    with open(os.path.join(os.path.dirname(__file__), "..", "deploy", "systemd", "kt-shadow.service")) as fh:
        unit = fh.read().splitlines()
    assert "RestartSec=30" in unit and "RestartPreventExitStatus=2" in unit
    w, starts_up_s = observed, 3                                                  # made up: from the process's start to the gate
    for crash_s, ok in ((0, True), (26, True), (27, False), (59, False)):
        w.clock.t = (END + crash_s + 30 + starts_up_s) * 1000
        assert (lacking(w) == {}) is ok, crash_s


def test_the_candle_backfill_cannot_add_the_newest_minutes_and_a_further_observe_run_can_until_the_eighth_is_an_hour_old(observed, tmp_path, online):  # noqa: F811
    """`kt backfill` asks for no minute that ended less than an hour ago. A further observe run asks the venue for what is
    missing first (its own catch-up, `store.Backfill`), and from then on the gate is met again, a minute at a time; with
    no further market reported, that is open until the eighth's close is an hour old. After that, eight new markets."""
    w = observed
    v = test_warmup.World(tmp_path / "backfill", now=END + 300)
    with pytest.raises(backfill.BackfillBlocked, match="only minutes that ended 3600 s ago or more are asked for"):
        v.backfill(warmup_exception=False, permission=SAID, from_s=END, until_s=END + 240)
    assert v.venue.requests == 0
    now = END + 250
    w.clock.t = now * 1000
    assert list(lacking(w)) == ["warmup"]
    asked = catch_up(w.state, now)
    assert asked == (END, END + 240) and lacking(w) == {}
    w.clock.t = (END + 300) * 1000
    assert list(lacking(w)) == ["warmup"]                                         # and the next minute is wanted again
    w.clock.t = (LAST_CLOSE + pilot_live.HEALTHY_WITHIN_S + 1) * 1000
    assert "the last reported market closed 3601 s ago" in lacking(w)["kalshi"]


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


# --------------------------------------------- TEST ONLY: the smallest change that would leave minutes, and what it still refuses
NEWEST_MAY_LACK_S = pilot_live.HEALTHY_WITHIN_S   # an hour: the gate already lets the last reported market be that old


def as_of_the_newest_minute(state: str, now_s: int) -> tuple:
    """TEST ONLY, in no production file. The production question, put as of the newest minute on record when that minute
    ended no more than an hour ago: only the minutes since then, which nobody was up to receive, may be missing."""
    st = store.MinuteStore(os.path.join(state, "spot-minutes.db"), readonly=True)
    try:
        newest = st.db.execute("SELECT MAX(t) FROM minutes WHERE t < ?", (now_s // 60 * 60,)).fetchone()[0]
    finally:
        st.close()
    end = now_s if newest is None else newest + 60
    return pilot_live._seven_days(state, end if now_s - end <= NEWEST_MAY_LACK_S else now_s)


@pytest.mark.parametrize("after_s, gone, ok", (
    (240, (), True), (3600, (), True), (3601, (), False),                          # the newest minutes, for at most an hour
    (240, (END - 120,), False), (240, (END - WEEK // 2,), False),                  # any older minute: refused, as now
    (240, (END - WEEK,), False), (240, (END - WEEK - 60,), False),                 # the oldest one, and the one before the seven days
), ids=("4-minutes", "an-hour", "over-an-hour", "the-last-but-one", "mid-week", "the-oldest", "the-one-before"))
def test_only_hypothetically_would_the_newest_minutes_be_allowed_to_lack(tmp_path, after_s, gone, ok):
    state = str(tmp_path)
    spot(state, lacking=gone)
    assert pilot_live._seven_days(state, END + after_s)[0] is False                # the build as it is refuses every one of these
    assert as_of_the_newest_minute(state, END + after_s)[0] is ok


def test_only_hypothetically_the_paper_run_would_ask_for_those_minutes_first_and_no_market_would_count_without_them(tmp_path):
    """What keeps the comparison honest: the run's first request is for exactly the minutes the gate let pass, after which
    the production question is answered yes; and a market whose clock lacked them at any scheduled second does not count
    (the criteria want the 63 days and the minute before them whole at each market's own open, and are not touched)."""
    state, now = str(tmp_path), END + 600
    spot(state)
    assert as_of_the_newest_minute(state, now)[0] is True and pilot_live._seven_days(state, now)[0] is False
    assert catch_up(state, now) == (END, END + 540)                                # a minute is asked for five seconds after it ended
    assert catch_up(state, now + 5) == (END + 540, END + 600)
    assert pilot_live._seven_days(state, now + 5)[0] is True
    m = {"ticker": "KXBTC15M-27JAN10-08", "phase": "paper", "open_ts": (LAST_CLOSE + 900) * 1000, "close_ts": (LAST_CLOSE + 1800) * 1000}
    short = qkit.qualified(dict(m), history_short={s: (10, END) for s in range(900)})
    assert {part for part, _ in qualify.judge(short, "paper")} == {"model", "history"} and qualify.judge(qkit.qualified(dict(m)), "paper") == []
