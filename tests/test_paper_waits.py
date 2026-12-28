"""A paper process that was let in before its newest spot minutes were on record: what it does while it waits, what ends the
wait, and which market is the first it begins (Prompt 28, item 3). tests/test_hand_over.py has the question that lets it in.

The process is the production run (`shadow_run.start`, as `kt shadow run` calls it) on the stepped timeline of `vtime.py`
and the made-up venues of `btc_world.py`: every gate, source, parser, record and ledger is the production code; the clock,
the transports and the strategy (the suite's scripted stand-in) are the test's. CI-capable: no private artifact.

HYPOTHETICAL, in this test's process only: the options input is enabled and its made-up route granted. In the build it is
disabled, so a paper run is refused before any of this. The eight observed markets are made-up reports, each whole.
"""
from __future__ import annotations

import collections
import glob
import json
import os
import time

import pytest
from btc_world import Q, World, btc15
from conftest import grant_all
from test_paper_readiness import on_record, seen, unblocked, with_options
from test_series import Approved, ApprovedView
from test_vtime_run import DIGEST, utc, write
from vtime import NS, Halt, VTime, attach

from kalshi_trading import guards
from kalshi_trading import ledger as L
from kalshi_trading.modes import pilot_live, series, shadow, shadow_run
from kalshi_trading.modes import series_rehearsal as sr
from kalshi_trading.strategy_a import client, store

COINBASE = "api.exchange.coinbase.com"
EIGHTH = utc(2027, 6, 14, 20, 0)                   # the eighth observed market closed here: a made-up Monday, after the 5 pm block
SPOT_END = EIGHTH + 120                            # the newest minute on record ended here
DISARMED = EIGHTH + 150                            # and the owner ended the observe run here
MINUTES = 7 * 1440 + 1


class AfterObserving:
    """The files an observe run leaves, and the owner's steps from there to a running paper process, on a timeline."""

    def __init__(self, tmp_path, mp, *, eighth=EIGHTH, spot_end=None, lacking=(), disarmed=None, hours=4, phase_of_the_eight="observe"):
        self.tmp, self.mp, self.hours = tmp_path, mp, hours
        self.eighth, self.spot_end = eighth, eighth + 120 if spot_end is None else spot_end
        self.vt = VTime((self.spot_end + 30 if disarmed is None else disarmed) * NS)
        unblocked(mp)
        mp.setattr(time, "time", self.vt.time)
        mp.delenv("KT_OFFLINE")                                    # conftest still forbids every socket: the transports are fakes
        self.state, self.art = str(tmp_path / "state"), str(tmp_path / "artifacts")
        os.makedirs(self.state)
        os.makedirs(self.art)
        self.stop_file = os.path.join(self.state, "STOP")
        write(os.path.join(self.art, "APPROVED_MODEL.json"), {"version": "strategy-a-v1", "outer_sha256": DIGEST, "path": self.art, "reviewed_by": "owner",
                                                              "scope": ["infrastructure-development", "offline-replay", "paper-trading"]})
        write(os.path.join(self.art, "PARITY_VERIFIED.json"), {"outer_sha256": DIGEST, "btc_parity_verified": True, "wrapper_sha256": client.wrapper_sha256()})
        self.control = L.Ledger(os.path.join(self.state, "control.db"))
        guards.ack_release(self.control, guards.RELEASE_STATEMENT, "owner", read_completed_ms=guards.READ_SCHEDULED_MS,
                           evidence="made up for an offline test: no read was checked")
        grant_all(self.control)
        self.world = World(self.vt)
        self.led = L.Ledger(os.path.join(self.state, "shadow.db"), clock=self.vt)
        first = self.spot_end - MINUTES * 60
        p = shadow.preview(self.control, self.led, self.art, env="prod", account=self.world.account, end_ts=self.vt() + 3_600_000, phase="observe",
                           history_from_s=first)
        shadow.arm(self.control, self.led, self.art, run_id=p["run_id"], approval=p["approval_phrase"], env="prod", account=self.world.account)
        on_record(self.state, [seen(i, eighth - Q * (7 - i), run_id=p["run_id"], phase=phase_of_the_eight, **with_options()) for i in range(8)], run_id=p["run_id"])
        st = store.MinuteStore(os.path.join(self.state, "spot-minutes.db"))
        st.put([World.candle(m) for m in range(first, self.spot_end, 60) if m not in lacking], "rest", self.spot_end)
        st.close()
        shadow.end(self.led, "disarm")                             # as `kt disarm`: the run ended, the STOP switch set
        open(self.stop_file, "w").close()
        self.said: list = []
        self.seconds: list = []                                    # (second, waiting?, markets running) of every second of the process
        self.decided: collections.Counter = collections.Counter()  # market -> seconds decided

    def now(self) -> int:
        return self.vt.now_ns() // NS

    def at(self, s: int) -> None:
        self.vt.set(s * NS)

    def strict(self) -> list:
        return [n for n, v in pilot_live.observed_inputs(self.state, self.now()).items() if not v[0]]

    def entry(self) -> dict:
        return pilot_live.entry_inputs(self.state, self.now())

    # ---- the owner's steps
    def preview(self, **kw) -> dict:
        return shadow.preview(self.control, self.led, self.art, env="prod", account=self.world.account, end_ts=self.vt() + self.hours * 3_600_000,
                              phase="paper", feed_status=self.entry(), **kw)

    def arm(self, p: dict) -> None:
        shadow.arm(self.control, self.led, self.art, run_id=p["run_id"], approval=p["approval_phrase"], env="prod", account=self.world.account,
                   feed_status=self.entry())
        self.run_id = p["run_id"]

    def hand_over(self, start_s: int, **kw) -> dict:
        """The three steps before the start, evenly spaced from the disarm to it: preview, arm, the STOP switch lifted."""
        t0 = self.now()
        self.at(t0 + (start_s - t0) // 4)
        p = self.preview(**kw)
        self.at(t0 + (start_s - t0) // 2 if (start_s - t0) // 4 <= 300 else t0 + (start_s - t0) // 4 + 120)
        self.arm(p)
        self.at(t0 + (start_s - t0) * 3 // 4)
        os.remove(self.stop_file)
        self.at(start_s)
        return p

    # ---- the process
    def view(self, core):
        rig = self

        class View(ApprovedView):
            def decide(self, ts):
                rig.decided[self.ticker] += 1
                return super().decide(ts)
        return lambda market: View(market, core)

    def run(self, until_s: int, *, each=None, **kw) -> dict:
        halt, seen_, core = Halt(self.vt), {}, Approved()

        def ready(a):
            attach(self.vt, a)
            seen_["a"] = a

            def look(second: int) -> None:
                self.seconds.append((second, a.run.waiting is not None, sorted(a.run.live)))
                if each is not None:
                    each(a, second)
                if second >= until_s:
                    halt.set()
            a.run.after.append(look)
        out = shadow_run.start(state_dir=self.state, artifacts_dir=self.art, connect_api=lambda: self.world, fees=sr._rehearsal_fees("KXBTC15M"),
                               stop_file=self.stop_file, halt=halt, signals=False, say=self.said.append, clock=self.vt, connect=self.world.connect,
                               get=self.world.get, core=core, view=self.view(core), sim=series.InlineSim(core.worker), on_ready=ready, **kw)
        out["_a"] = seen_.get("a")
        return out

    # ---- what it left
    def journal(self, kind: str) -> list[dict]:
        return [json.loads(r["body"]) for r in self.led.db.execute("SELECT body FROM journal WHERE kind=? ORDER BY id", (kind,))]

    def reported(self) -> list[dict]:
        path = os.path.join(self.state, "shadow", f"{self.run_id}.markets.jsonl")
        return series.read_markets(path) if os.path.exists(path) else []

    def paper_ledgers(self) -> list[str]:
        return glob.glob(os.path.join(self.state, "shadow", "paper", "*.db"))

    def waited(self) -> list[int]:
        return [s for s, w, _ in self.seconds if w]


def hm(h: int, m: int, s: int = 0) -> int:
    return EIGHTH - 20 * 3600 + h * 3600 + m * 60 + s


def ticker(open_s: int) -> str:
    return btc15(open_s + Q)


def asked_only_for_ended_minutes(w) -> None:
    """No candle request ever named a minute that had not ended five seconds before it, nor one already on record when the process
    began (the run checks minutes its own stream built against the history later: those are after the start)."""
    for a, b, at in w.world.coinbase_gets:
        assert w.spot_end <= a or a in w.expected_gaps, (a, b, at)
        assert b // 60 * 60 + 60 + store.Backfill.SETTLE_S <= at, (a, b, at)


# ================================================================================================== the owner's steps, two minutes each
def test_with_two_minutes_for_each_step_the_run_waits_catches_up_and_begins_the_next_market_to_open(tmp_path, monkeypatch):
    """Disarm 20:02:30, preview 20:04:30, arm 20:06:30, the STOP switch lifted 20:08:30, start 20:10:30: at none of them is the
    paper phase's gate met (it was, for the last time, at 20:02:59), and each is let in. The run asks for the eight missing
    minutes, waits until the gate is met, and the first market it begins is the first that opens after that."""
    w = AfterObserving(tmp_path, monkeypatch)
    assert w.strict() == [] and w.now() == DISARMED == hm(20, 2, 30)
    refused = []

    def step(name):
        refused.append((name, w.now() - DISARMED, w.strict()))
    w.at(hm(20, 4, 30))
    step("preview")
    p = w.preview()
    assert p["spot_minutes_missing_now"] == {"on_record_up_to_s": SPOT_END, "age_s": 150, "minutes_missing": 2} and p["how_it_starts"] == shadow.WAITING_NOTE
    w.at(hm(20, 6, 30))
    step("arm")
    w.arm(p)
    w.at(hm(20, 8, 30))
    os.remove(w.stop_file)
    w.at(hm(20, 10, 30))
    step("start")
    assert refused == [(name, s, ["warmup"]) for name, s in (("preview", 120), ("arm", 240), ("start", 480))]
    status = []

    def each(a, second):
        if second == hm(20, 10, 33):
            status.append(a.status())
    st = w.run(hm(20, 31, 30), each=each)
    (began,), (over,) = w.journal("shadow_process_started"), w.journal("shadow_wait_over")
    assert began["waiting_for"] == {"on_record_up_to_s": SPOT_END, "age_s": 510, "minutes_missing": 8} and began["restart"] is False
    # ---- the wait
    assert w.waited() == list(range(hm(20, 10, 31), hm(20, 10, 35))) and over["every_gate_met_at_s"] == hm(20, 10, 35) == over["markets_begin_from_s"] - 1
    assert status[0]["waiting"]["what"] == series.WAITING_NOW and status[0]["waiting"]["markets_held_back"] == 2 and status[0]["markets_running"] == []
    assert w.world.coinbase_gets[0] == (SPOT_END, hm(20, 9, 59), hm(20, 10, 32))      # the eight whole minutes, once; not the one in progress
    w.expected_gaps = ()
    asked_only_for_ended_minutes(w)
    # ---- the market open at that moment is left out for good; the next one is begun, in time and from its first second
    c = st["counts"]
    # five waiting seconds: 20:10:31 to 20:10:35, the last of them the one after which the question was answered yes
    assert (c["seconds_waiting"], c["markets_left_out_by_the_wait"], c["markets_first_listed_after_their_open"]) == (5, 1, 0)
    assert set(w.decided) == {ticker(hm(20, 15)), ticker(hm(20, 30))} and w.decided[ticker(hm(20, 15))] == 900
    (m,) = w.reported()
    assert m["ticker"] == ticker(hm(20, 15)) and m["seconds_decided"] == 900 == m["inputs"]["seconds"] and m["inputs"]["seen_from_open"] is True
    assert m["first_listed_after_its_open"] is False and m["feed_faults"] == [] and m["result_known"] and m["paper_stopped"] is None
    # the frozen reader is given the held market's stream from its first book on: every order it was handed could be read
    assert m["paper_vs_frozen_on_the_same_orders"] == {"orders_given_to_both": 6, "identical_fill_and_price": 6, "first_difference": None,
                                                       "orders_the_frozen_code_could_not_read": 0}
    # and it does not count, by the criteria as they were: an hour of the live index is asked for first, and no download stands in for it
    faults = " | ".join(pilot_live._market_faults(m))
    assert "900 of its 900 decision second(s)" in faults and "lacked a look-back received unbroken" in faults
    assert w.paper_ledgers() and not any(ticker(hm(20, 0)) in x for x in w.paper_ledgers())
    # from this report on a restart would be refused, whole spot record or not: the last eight markets reported are asked for
    # whole at every start, this one is now among them, and its look-backs are not (tests/test_december_feasibility.py)
    assert w.entry()["kalshi"][0] is False and "lacked a look-back received unbroken" in w.entry()["kalshi"][1]
    assert '"can_send_orders": false' in w.said[0] and "waiting_for" in w.said[0] and "shadow_wait_over" in w.said[1]


def test_a_longer_interruption_a_download_that_fails_at_first_and_the_first_market_that_can_count(tmp_path, monkeypatch):
    """The owner is called away: 26 minutes from the disarm to the start (20:28:30). Then the venue's history does not answer for
    five more, over a market's open. The wait ends in the middle of a market (20:33:2x): that one is left out and the next one,
    20:45, is begun. The first whose look-backs were all received by THIS process opens at 21:30, the first open an hour and
    five seconds after its first message: a wait never makes up what only a live stream can show."""
    w = AfterObserving(tmp_path, monkeypatch, disarmed=DISARMED, hours=4)
    w.world.get_fails[COINBASE] = [(hm(20, 28), hm(20, 33, 20))]
    w.hand_over(hm(20, 28, 30))
    held_most = [0]

    def each(a, second):
        if a.run.waiting is not None:
            assert a.run.live == {} and w.decided == {} and w.reported() == [] and w.paper_ledgers() == [], second
            held_most[0] = max(held_most[0], len(a.run.record))
            assert all(h[0]["open_s"] > second for h in a.run.held) and (not a.run.record or a.run.held)
    st = w.run(hm(21, 46, 30), each=each)
    (over,) = w.journal("shadow_wait_over")
    assert hm(20, 33, 20) <= over["every_gate_met_at_s"] <= hm(20, 33, 40) and w.waited() == list(range(hm(20, 28, 31), over["every_gate_met_at_s"]))
    assert len(w.world.failed_gets) >= 5 and 0 < held_most[0]                          # asked again and again, and the held markets' stream was kept
    c = st["counts"]
    assert c["markets_left_out_by_the_wait"] == 2 and c["markets_first_listed_after_their_open"] == 0      # 20:15 (open at the start) and 20:30
    rows = w.reported()
    assert [m["ticker"] for m in rows] == [ticker(hm(20, 45)), ticker(hm(21, 0)), ticker(hm(21, 15)), ticker(hm(21, 30))]
    whole = {m["ticker"]: m["inputs"]["look_backs"]["with_every_look_back_received"] for m in rows}
    assert all(m["seconds_decided"] == 900 and m["inputs"]["seen_from_open"] is True for m in rows)
    assert whole[ticker(hm(20, 45))] == 0 and 0 <= whole[ticker(hm(21, 15))] < 900 == whole[ticker(hm(21, 30))], whole
    assert [("lacked a look-back" in " ".join(pilot_live._market_faults(m))) for m in rows] == [True, True, True, False]
    # the gate's own count: the eight observed markets and the four of this run are not consecutive (20:00 to 20:45 is a gap of its own)
    assert pilot_live.shadow_evidence(w.state, w.now())["healthy"] is False


# ================================================================================================== a wait that cannot end
def test_a_download_that_never_answers_ends_the_run_for_good_when_the_eighth_market_s_hour_is_over(tmp_path, monkeypatch):
    w = AfterObserving(tmp_path, monkeypatch)
    w.world.get_fails[COINBASE] = [(0, 10**12)]
    w.hand_over(hm(20, 50, 30))
    st = w.run(hm(21, 10))
    assert st["ended"].startswith("the wait for the newest spot minutes is over: ") and "the last reported market closed 3605 s ago (more than 3600)" in st["ended"]
    assert w.waited() == list(range(hm(20, 50, 31), hm(21, 0, 6))) and w.decided == {} and w.reported() == [] and w.paper_ledgers() == []
    assert shadow.active(w.led) is None and w.led.get_meta("shadow_ended") == st["ended"] and w.journal("shadow_wait_over") == []
    assert w.world.coinbase_gets == [] and len(w.world.failed_gets) >= 10               # asked again and again, further and further apart
    with pytest.raises(shadow.ShadowBlocked, match="no shadow run is authorized"):       # over for good: a new preview, on a new observation
        w.run(hm(21, 20))
    with pytest.raises(shadow.ShadowBlocked, match="closed 36.. s ago"):
        w.preview()


@pytest.mark.parametrize("the_venue", ["has_it_later", "never_has_it"])
def test_an_interior_minute_without_a_candle_is_never_made_up(tmp_path, monkeypatch, the_venue):
    """20:31 is missing between minutes that are there, and the venue's history has no candle for it. Its answer cannot show that
    nothing traded, so the minute stays missing and is asked for again after five minutes. Given then, the wait ends; never
    given, the run ends with the eighth market's hour. No market is begun either way before the window is whole."""
    gap = hm(20, 31)
    w = AfterObserving(tmp_path, monkeypatch, spot_end=hm(20, 49), lacking=(gap,))
    w.expected_gaps = (gap,)
    w.world.no_candle.add(gap)
    w.hand_over(hm(20, 50, 30))
    waits_for = set()

    def each(a, second):
        if second == hm(20, 54) and the_venue == "has_it_later":
            w.world.no_candle.clear()
        if a.run.waiting is not None:
            waits_for.add(a.run.waiting["on_record_up_to_s"])
    st = w.run(hm(21, 0, 10), each=each)
    asked_only_for_ended_minutes(w)
    asks = [at for a, b, at in w.world.coinbase_gets if a <= gap <= b]
    assert waits_for == {gap}                                                           # it waits for that minute, all along
    assert hm(20, 50, 31) <= asks[0] <= hm(20, 50, 36) and 300 <= asks[1] - asks[0] <= 305, asks     # asked at once, and again five minutes later
    st_ = store.MinuteStore(os.path.join(w.state, "spot-minutes.db"), readonly=True)
    try:
        missing = st_.not_on_record(hm(20, 0), hm(21, 0))
    finally:
        st_.close()
    if the_venue == "has_it_later":
        (over,) = w.journal("shadow_wait_over")
        assert hm(20, 55, 32) <= over["every_gate_met_at_s"] <= hm(20, 55, 40) and set(w.decided) == {ticker(hm(21, 0))} and gap not in missing
        assert st["ended"] == "stopped"
    else:
        assert "closed 3605 s ago" in st["ended"] and w.decided == {} and missing == [gap] and shadow.active(w.led) is None


# ================================================================================================== the edge of a minute
@pytest.mark.parametrize("second, waits_s", ((59, 0), (60, None), (61, None)))
def test_a_start_at_the_edge_of_a_minute_always_ends_up_with_its_gate_met(tmp_path, monkeypatch, second, waits_s):
    """The newest minute on record ended at 20:02:00. A start at 20:02:59 meets the gate and never waits; one at 20:03:00 or a
    second later was refused before this change, and now waits a few seconds for the minute that has just ended."""
    w = AfterObserving(tmp_path, monkeypatch, disarmed=SPOT_END + 5)
    w.hand_over(SPOT_END + second)
    st = w.run(SPOT_END + second + 25)
    if waits_s == 0:
        assert w.waited() == [] and w.journal("shadow_wait_over") == [] and "waiting_for" not in w.journal("shadow_process_started")[0]
        assert st["counts"].get("seconds_waiting") is None
        return
    (over,) = w.journal("shadow_wait_over")
    assert 0 < over["every_gate_met_at_s"] - (SPOT_END + second) <= 12 and st["ended"] == "stopped" and w.strict() == []


# ================================================================================================== ended while it waits
@pytest.mark.parametrize("what", ["stop", "disarm", "a grant withdrawn", "the window over", "parity lost", "an observed report changed"])
def test_whatever_ends_a_run_or_undoes_a_gate_ends_a_waiting_one_with_nothing_begun(tmp_path, monkeypatch, what):
    w = AfterObserving(tmp_path, monkeypatch)
    w.world.get_fails[COINBASE] = [(0, 10**12)]
    if what == "the window over":
        w.hours = (hm(20, 11) - hm(20, 4, 30)) / 3600
    w.hand_over(hm(20, 10, 30))
    reports = glob.glob(os.path.join(w.state, "shadow", "*.markets.jsonl"))

    def each(a, second):
        if second != hm(20, 10, 50):
            return
        if what == "stop":
            open(w.stop_file, "w").close()
        elif what == "disarm":
            shadow.end(w.led, "disarm")
        elif what == "a grant withdrawn":
            guards.withdraw_data(w.control, "coinbase_candles", by="owner", why="made up, in a test: withdrawn")
        elif what == "parity lost":
            os.remove(os.path.join(w.art, "PARITY_VERIFIED.json"))
        elif what == "an observed report changed":
            rows = series.read_markets(reports[0])
            rows[3]["inputs"]["seconds_the_feed_was_unhealthy"] = 1
            write_rows(reports[0], rows)
    if what == "a grant withdrawn":
        with pytest.raises(guards.DataNotGranted, match="coinbase_candles for paper use: the grant was withdrawn"):
            w.run(hm(20, 12), each=each)
    else:
        w.run(hm(20, 12), each=each)
    ended = {"stop": "the STOP switch was set", "disarm": "the run was ended (`kt disarm`), or its window is over",
             "the window over": "the authorization's window is over", "parity lost": "the wait for the newest spot minutes is over",
             "an observed report changed": "the wait for the newest spot minutes is over"}.get(what)
    if ended:
        assert w.journal("shadow_process_stopped")[0]["why"].startswith(ended)
    assert w.seconds[-1][0] <= hm(20, 11, 1) and w.decided == {} and w.reported() == [] and w.paper_ledgers() == [] and w.journal("shadow_wait_over") == []
    for_good = what in ("disarm", "the window over", "parity lost", "an observed report changed")
    assert (shadow.active(w.led) is None) is for_good                                     # STOP ends the process and leaves the authorization, as for any run


def write_rows(path: str, rows: list) -> None:
    with open(path, "w") as fh:
        for r in rows:
            fh.write(json.dumps(r) + "\n")


# ================================================================================================== restarts and midnight
def test_a_restart_while_it_waits_waits_again_and_one_afterwards_leaves_out_the_market_it_cut(tmp_path, monkeypatch):
    """The service starts it again 30 seconds after a crash. (1) While it waits: it waits again, for what is missing then. (2)
    With a market running: the gate is not met in that second half-minute, so before this change the run was over for good; it
    now waits a few seconds, and the market it cut through is not begun again."""
    w = AfterObserving(tmp_path, monkeypatch)
    w.world.get_fails[COINBASE] = [(0, hm(20, 12))]
    w.hand_over(hm(20, 10, 30), resume_after_restart=True)
    w.run(hm(20, 11, 20))
    assert w.waited()[-1] == w.seconds[-1][0] == hm(20, 11, 20) and w.decided == {}
    w.at(hm(20, 11, 50))
    w.run(hm(20, 16, 40))
    first, second = w.journal("shadow_process_started")
    assert (first["restart"], second["restart"]) == (False, True) and second["waiting_for"] == {"on_record_up_to_s": SPOT_END, "age_s": 590, "minutes_missing": 9}
    (over,) = w.journal("shadow_wait_over")
    assert hm(20, 12) <= over["every_gate_met_at_s"] <= hm(20, 12, 25) and set(w.decided) == {ticker(hm(20, 15))}
    w.at(hm(20, 17, 10))
    assert w.strict() == ["warmup"]
    cut = w.decided[ticker(hm(20, 15))]
    w.run(hm(20, 30, 5))
    assert w.journal("shadow_process_started")[-1]["waiting_for"]["minutes_missing"] == 1 and len(w.journal("shadow_wait_over")) == 2
    assert w.decided[ticker(hm(20, 15))] == cut < 900 and w.decided[ticker(hm(20, 30))] == 6 and w.reported() == []


def test_the_wait_goes_over_midnight_utc(tmp_path, monkeypatch):
    """23:45 is the eighth close, the process starts at 23:57 and the history answers from 00:02 on: the seven days asked for move
    with the clock, the minutes of both days are asked for, and the first market begun opens at 00:15."""
    late = EIGHTH + 3 * 3600 + 45 * 60
    w = AfterObserving(tmp_path, monkeypatch, eighth=late)
    assert late % 86400 == 23 * 3600 + 45 * 60
    midnight = late + 900
    w.world.get_fails[COINBASE] = [(0, midnight + 120)]
    w.hand_over(midnight - 180)
    missing = {}

    def each(a, second):
        if a.run.waiting is not None:
            missing[second] = a.run.waiting["minutes_missing"]
    st = w.run(midnight + 905, each=each)
    (over,) = w.journal("shadow_wait_over")
    assert midnight + 120 <= over["every_gate_met_at_s"] <= midnight + 145
    # 23:47 to 23:57 are what the history alone can give; every minute after the start is built from this process's own stream meanwhile
    assert missing[midnight - 100] == missing[midnight - 5] == missing[midnight + 119] == 11
    assert set(w.decided) == {ticker(midnight + 900)} and st["counts"]["markets_left_out_by_the_wait"] == 2       # 23:45 to 00:00, and 00:00 itself
    w.expected_gaps = ()
    asked_only_for_ended_minutes(w)


# ================================================================================================== nothing for a pilot meanwhile
def test_while_it_waits_nothing_can_be_handed_to_a_pilot_and_the_published_evidence_says_so(tmp_path, monkeypatch):
    """The feed owner with the pilot's evaluator. The eight markets on record are an earlier PAPER run's here, and the pilot's
    evidence is made to call them clean (a stand-in answer: the harshest case for the wait). Even so, the process that waits
    publishes that it is not healthy, and says why."""
    import shutil
    import tempfile

    from kalshi_trading.modes import evaluator as ev
    folder = tempfile.mkdtemp(prefix="kt", dir="/tmp")                                 # a Unix socket's path is short
    try:
        w = AfterObserving(tmp_path, monkeypatch, phase_of_the_eight="paper")
        w.world.get_fails[COINBASE] = [(0, hm(20, 11, 30))]
        clean = {"healthy": True, "blockers": [], "feed_status": {"kalshi": (True, "made up")}, "run_id": "earlier", "markets_read": 8}
        monkeypatch.setattr(pilot_live, "shadow_evidence", lambda state, now_s: dict(clean))
        w.hand_over(hm(20, 10, 30), evaluator=True)
        said, core = {}, Approved()

        def each(a, second):
            doc, _ = ev.read_evidence(folder, w.vt())
            hello = {"ticker": ticker(hm(20, 15)), "open_ts": hm(20, 15) * 1000, "close_ts": hm(20, 30) * 1000}
            said[second] = (a.run.waiting is not None, None if doc is None else (doc["shadow"]["healthy"], tuple(doc["shadow"]["blockers"])),
                            series.WAITING_NOW in a.evaluator.handover_blockers(hello, w.vt()) if second >= hm(20, 10, 33) else None)
        w.run(hm(20, 12, 30), each=each, evaluator={"socket_path": os.path.join(folder, "s"), "publish_dir": folder}, evaluator_core=core,
              evaluator_view=lambda market: ApprovedView(market, core))
        waiting = {s: x for s, x in said.items() if x[0]}
        after = {s: x for s, x in said.items() if not x[0]}
        assert waiting and after and all(x[2] for s, x in waiting.items() if x[2] is not None) and not any(x[2] for x in after.values())
        assert {x[1] for x in waiting.values() if x[1] is not None} == {(False, (series.WAITING_NOW,))}
        assert after[max(after)][1] == (True, ())                      # the stand-in answer itself, once the wait is over
    finally:
        shutil.rmtree(folder)


# ================================================================================================== which market is begun, to the second
def series_run(tmp_path, name, *, waits_from=None, begins_at=None):
    """Three stand-in markets one after the other through the run over a series (tests/test_series.py), with or without a wait."""
    from test_series import rehearsal
    r, _ = rehearsal(tmp_path / name, n=3)
    if waits_from is not None:
        r.run.hold_back({"minutes_missing": 1})

        def after(second):
            if second == begins_at:
                r.run.begin(second)
        r.run.after.append(after)
    out = r.run_all()
    return r, out


@pytest.mark.parametrize("met_at, begun", ((-1, "ABC"), (0, "BC"), (1, "BC"), (450, "BC"), (898, "BC"), (899, "BC"), (900, "C"), (1799, "C")))
def test_the_first_market_begun_is_the_first_that_opens_after_the_gate_was_met_and_a_wait_changes_nothing_in_it(tmp_path, met_at, begun):
    """Markets A, B and C open at 0, 900 and 1800. The gate is met at a given second, which was decided before the question was
    answered: a market that opens at that very second has already had its first one. A market that is begun after a wait gives,
    figure for figure, the report it gives in a run that never waited."""
    from kalshi_trading.modes import standin
    from test_series import A, B, C
    t0 = standin.T0_S
    _, plain = series_run(tmp_path, "plain")
    r, out = series_run(tmp_path, "waits", waits_from=0, begins_at=t0 + met_at)

    def bare(m):
        return {k: v for k, v in m.items() if k not in ("run_id", "paper_ledger")}
    names = dict(zip("ABC", (A, B, C)))
    assert [m["ticker"] for m in out["markets"]] == [names[x] for x in begun]
    assert [bare(m) for m in out["markets"]] == [bare(m) for m in plain["markets"] if m["ticker"] in {names[x] for x in begun}]
    assert out["counts"]["markets_left_out_by_the_wait"] == 3 - len(begun) and "waiting" not in out and r.run.record == []


def test_only_a_paper_run_that_has_begun_nothing_can_wait(tmp_path):
    from test_series import rehearsal
    r, _ = rehearsal(tmp_path / "o", n=2, phase="observe")
    with pytest.raises(ValueError, match="only a paper run"):
        r.run.hold_back({"minutes_missing": 1})
    r, _ = rehearsal(tmp_path / "p", n=2)

    def late(rehearsal_, second):
        if rehearsal_.run.live and not hasattr(late, "said"):
            with pytest.raises(ValueError, match="has begun no market"):
                rehearsal_.run.hold_back({"minutes_missing": 1})
            late.said = True
    r.run_all(late)
    assert late.said is True
