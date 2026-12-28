"""30 and 31 December 2026 through the production entry points and the real gates, offline (Prompt 27, section 3): what
the build AS IT IS does on that calendar, and what a HYPOTHETICAL start, with a fully authorized options route and an
independently approved Coinbase-only start-up history, would have to get through before one pilot market could open.

PRIVATE, like tests/test_btc_continuous.py, whose steps, stand-in venues, clock and checks it runs on another calendar:
skipped where the approved handoff is absent (CI has none). Nothing is a measurement of a venue, an observation or a
forecast; no socket leaves the machine.

NOTHING IS GIVEN TO A GATE. The 63 whole days and the minute before them are downloaded from the stand-in venue by the
candle backfill under its own authorizations, at its own pace; every report the gates count is made by the run that
is reported; every approval is typed by the step an owner would type it in. No history is shortened, no gap waived,
no report written in advance.

HYPOTHETICAL, IN THIS TEST'S PROCESS ONLY, AND LABELLED WHERE IT HAPPENS
- `warmup.ADOPTED` is False in the build. `hypothetical_exception` sets it for the test and gives it a private folder
  in the place of `/run/kt-warmup`, which no installation makes.
- The options adapter is disabled and its host blocked in the build. `hypothetical_options_route` lifts both for the
  test. No permitted route is known.
Both are attributes of this process, set by monkeypatch and undone after each test: no file, setting, option or
environment variable of the build reads them, so nothing outside a test can turn them on."""
from __future__ import annotations

import glob
import json
import os
from datetime import datetime

import pytest
from btc_world import Q, btc15
from test_btc_continuous import ART, HAVE, NS, UTC, Scenario, judge_the_pilot, real_tree, utc, what_counted

from kalshi_trading import guards, qualify
from kalshi_trading import ledger as L
from kalshi_trading.modes import backfill, pilot_live, shadow_run, warmup
from kalshi_trading.strategy_a import deribit, lookback, store

pytestmark = pytest.mark.skipif(not HAVE, reason="the private handoff or its parity record is not present")

ARCHIVED = "MADE UP FOR A TEST: the official evaluation is complete and archived by research"
SCOPE = "MADE UP FOR A TEST: the venue's answer covers fresh BTC-USD one-minute candles of these dates for this use"
SAID = "MADE UP FOR A TEST: no agreement was read; the candles are a stand-in's"
WINDOW = (utc(2026, 12, 7), utc(2026, 12, 30))         # 7 December 00:00 to 30 December 00:00 UTC: the protected minutes
ANSWER_MS = 300                                        # made up: how long the stand-in venue takes to answer one candle request
hms = lambda s: datetime.fromtimestamp(s, UTC).strftime("%d %H:%M:%S")  # noqa: E731


class December(Scenario):
    """The same steps on 30 and 31 December 2026. The owner's own times are examples; the gates' are the code's."""
    EARLY, ACK, READ_DONE = utc(2026, 12, 30, 0, 30), utc(2026, 12, 30, 13, 0), "2026-12-30T02:10:00Z"
    CHECK = utc(2026, 12, 30, 13, 15)
    APPROVE = utc(2026, 12, 30, 22, 0)                 # the exception's approval; then the downloads
    OBSERVE = utc(2026, 12, 30, 22, 40)                # F, the approved forward start
    PILOT_OPEN = utc(2026, 12, 31, 5, 30)
    PILOT = btc15(PILOT_OPEN + Q)
    LIVE_FROM = PILOT_OPEN - 120
    OBSERVE_UNTIL, PAPER_UNTIL = "2026-12-31T04:00", "2026-12-31T07:00"
    LOOK_FROM_S, LOOK_EVERY_S = 3 * 3600 + 20 * 60, 1  # every second from 02:00:00, the eighth observed market's close
    BACKFILL, FEES_READ_ON = True, "2026-12-30"
    OWNER_STEP_S = 120                                 # made up: two minutes for each of the owner's steps before a run
    HAND_OVER_S = (120, 120, 120, 120, 120)            # and for each of the five from the observe run to the paper run: ten minutes in all
    STOP_LIFTED_EARLIER = True                         # the candle downloads already needed it

    def json_of(self, out: str) -> dict:
        return json.JSONDecoder().raw_decode(out[out.index("{"):])[0]

    def now_s(self) -> int:
        return self.vt.now_ns() // NS

    # ---- the hypothetical exception, in this process only
    def hypothetical_exception(self) -> None:
        """TEST-ONLY HYPOTHESIS: a reviewed change adopted the exception and made its runtime folder."""
        self.note("HYPOTHETICAL: the Coinbase warm-up exception adopted, its runtime folder made (in this process only)")
        self.mp.setattr(warmup, "ADOPTED", True)
        self.run_dir = os.path.join(self.tmp, "run-kt-warmup")
        os.mkdir(self.run_dir, 0o700)
        self.mp.setattr(warmup, "RUN_DIR", self.run_dir)

    def approve_the_exception(self) -> str:
        code, out = self.kt("warmup", "preview", "--forward-start", datetime.fromtimestamp(self.OBSERVE, UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
                            "--evaluation-archived", ARCHIVED, "--permission-scope", SCOPE)
        assert code == 0, out
        p = self.json_of(out)
        code, out = self.kt("warmup", "approve", "--run-id", p["run_id"], "--approve", p["approval_phrase"])
        assert code == 0 and '"can_send_orders": false' in out, out
        self.note("warm-up exception approved for its forward start")
        self.interval = p["interval"]
        return p["run_id"]

    def judge_the_gates(self, code: int, lines: list[str]) -> None:
        """`kt pilot gates` runs in a process of its own, where nothing is adopted: the build as it is. It reads the spot
        record itself and refuses, on the history alone: the hypothesis never left this test's process. In this process
        the same read passes. (The pilot's preview takes the history from the evidence the paper run publishes, as the
        isolated sender always does.)"""
        assert code == 1 and lines[0] == "PILOT: BLOCKED, disarmed" and len(lines) == 3, lines
        assert lines[1].startswith("  - spot history: 40 of the 63 whole days the frozen clock reads are on hand (2026-10-29 to 2026-12-30); "
                                   "23 of them lie inside the protected window, which is never read"), lines
        assert lines[1].endswith("the history is first unbroken on 2027-03-04"), lines
        assert lines[2] == "  - account: not reconciled   (judged from the exchange at `kt pilot preview`)", lines
        assert backfill.history_evidence(self.state, self.PILOT_OPEN)["blockers"] == []

    # ---- one round of the candle download, as `kt backfill` makes it, on the timeline
    def download(self, *under: str) -> dict:
        """Preview, arm and run. The run is `backfill.run` with the arguments the command gives it; its transport,
        clock and sleep are the test's, and an answer takes `ANSWER_MS`."""
        code, out = self.kt("backfill", "preview", "--permission", SAID, *under)
        assert code == 0, out
        p = self.json_of(out)
        code, out = self.kt("backfill", "arm", "--run-id", p["run_id"], "--approve", p["approval_phrase"])
        assert code == 0, out

        def sleep(s: float) -> None:
            self.vt.set(self.vt.now_ns() + round(s * NS))

        def get(host, path, timeout):
            self.vt.set(self.vt.now_ns() + ANSWER_MS * 1_000_000)
            return self.world.get(host, path, timeout)
        from kalshi_trading import cli
        began = self.vt.now_ns()
        rep = backfill.run(state_dir=self.state, enabled=lambda: cli._switch(self.cfg, "backfill", "enabled"), stop_file=cli._stop_file(self.conf()),
                           get=get, clock=self.vt, sleep=sleep)
        took = (self.vt.now_ns() - began) / NS
        self.note(f"candle download {' '.join(under) or '(the permitted dates)'}: {rep['ended']}, {rep['requests_sent']} requests, {took:.0f} s of made-up time")
        return dict(preview=p, report=rep, took_s=took, ended_at=self.now_s())

    def held(self) -> dict:
        """Which minutes the two records hold, by a read of the files."""
        out = {}
        for key, name in (("ordinary", "spot-minutes.db"), ("exception", warmup.STORE)):
            path = os.path.join(self.state, name)
            if os.path.exists(path):
                st = store.MinuteStore(path, readonly=True)
                try:
                    out[key] = [r[0] for r in st.load(0)]
                finally:
                    st.close()
        return out

    def market_rows(self) -> list[dict]:
        rows = []
        for f in glob.glob(os.path.join(self.state, "shadow", "*.markets.jsonl")):
            with open(f) as fh:
                rows += [json.loads(line) for line in fh]
        return sorted(rows, key=lambda m: (m["open_ts"], m["reported_ts"] if "reported_ts" in m else 0))

    def start_observing(self, *, resume: bool = False) -> str:
        """The observe run's preview and arm, with the engine's STOP lifted (for the downloads, or here)."""
        extra = ("--resume-after-restart",) if resume else ()
        code, out = self.kt("shadow", "preview", "--phase", "observe", "--until", self.OBSERVE_UNTIL, *extra)
        assert code == 0, out
        p = self.json_of(out)
        code, out = self.kt("shadow", "arm", "--run-id", p["run_id"], "--approve", p["approval_phrase"])
        assert code == 0 and '"can_send_orders": false' in out, out
        if os.path.exists(os.path.join(self.state, "STOP")):
            self.lift_the_engine_s_stop()
        return p["run_id"]


def verdict(m: dict) -> dict:
    """What one reported market shows for the observe phase's run of eight: its own reasons, in the gate's words."""
    return dict(opens=hms(m["open_ts"] // 1000)[:8], launch_criteria=qualify.faults(m, "observe"), other=pilot_live._observed_faults(m),
                options=pilot_live._options_faults(m))


def asked_of_coinbase(s: December) -> dict:
    """Every candle request the stand-in served: none before the acknowledgment; how many touched the window, and when."""
    asked = s.world.coinbase_gets
    assert all(at >= s.ACK for _, _, at in asked), [a for a in asked if a[2] < s.ACK][:3]
    inside = [(a, b, at) for a, b, at in asked if a < WINDOW[1] and b >= WINDOW[0]]
    return dict(requests=len(asked), touching_the_window=len(inside), first_of_them=hms(inside[0][2]) if inside else None)


# ================================================================================================== the build as it is
def test_the_build_as_it_is_may_observe_on_30_december_and_no_market_counts_and_the_paper_phase_is_refused(tmp_path, monkeypatch):
    """The stock refusals, then a real observe run from 22:40 UTC to the report of the market of midnight. The first
    failed gate is named by the gates themselves."""
    s = December(tmp_path, monkeypatch)
    try:
        assert warmup.ADOPTED is False and deribit.ENABLED is False
        s.model_and_release()
        refused = s.grants()
        code, out = s.kt("warmup", "preview", "--forward-start", "2026-12-30T22:40:00Z", "--evaluation-archived", ARCHIVED, "--permission-scope", SCOPE)
        assert code == 2 and "not adopted in this build" in out, out
        code, out = s.kt("backfill", "preview", "--permission", SAID, "--warmup-exception")
        assert code == 2 and "no warm-up exception is in force (not adopted in this build" in out, out
        s.at(s.APPROVE, "the permitted dates' candles")
        code, out = s.kt("backfill", "preview", "--permission", SAID)
        assert code == 0, out
        s.lift_the_engine_s_stop()
        s.kt("disarm")                                                    # that preview goes unused; the STOP is set again
        s.lift_the_engine_s_stop()
        d = s.download()
        assert d["report"]["ended"] == "complete" and d["preview"]["minutes_of_the_protected_window_stepped_around"] == 33_120, d["report"]
        s.at(s.OBSERVE, "observe preview and arm")
        s.start_observing()
        s.owner("observe run starts")
        st = s.run_feed_owner(until_s=utc(2026, 12, 31, 0, 17, 30))
        assert st["phase"] == "observe" and st["can_send_orders"] is False, st
        rows = s.market_rows()
        opens = [m["open_ts"] // 1000 for m in rows]
        assert opens[-1] == utc(2026, 12, 31) and all(b - a == Q for a, b in zip(opens, opens[1:])), [hms(o) for o in opens]
        said = [verdict(m) for m in rows]
        # not one of them counts: every scheduled second lacks the whole history, and the options input was never attached
        assert all(v["launch_criteria"] and v["options"] for v in said), said
        # the first one seen from its open, 22:45 (the run came up inside the one before it), by the endpoints: 27 October 23:59 to
        # 30 December 22:45, of which 7 December 00:00 to 30 December 00:00 is never held
        first = rows[opens.index(utc(2026, 12, 30, 22, 45))]["qualification"]["history"]["at_open"]
        assert first == {"minutes_needed": 92_086, "minutes_held": 58_966, "first_minute_missing_s": WINDOW[0]}, first
        assert rows[0]["qualification"]["history"]["at_open"] is None and opens[0] == utc(2026, 12, 30, 22, 30), opens[0]
        midnight = rows[-1]
        assert pilot_live._observed_faults(midnight), said[-1]            # by its look-backs alone it would have been the first
        hist = midnight["qualification"]["history"]
        assert hist["minutes_needed_at_open"] == 63 * 1440 + 1 and hist["at_open"]["minutes_held"] == 63 * 1440 + 1 - 33_120, hist
        assert hist["at_open"]["first_minute_missing_s"] == WINDOW[0] and hist["scheduled_seconds_on_a_whole_history"] == 0, hist
        # no minute of the window was asked for, by anything, and none is held
        coinbase = asked_of_coinbase(s)
        assert coinbase["touching_the_window"] == 0, coinbase
        assert not [t for t in s.held()["ordinary"] if WINDOW[0] <= t < WINDOW[1]] and "exception" not in s.held()
        assert s.world.option_gets == [] and not [w for w in s.world.sockets if w.host == deribit.HOST]     # nothing went to the options venue
        # the paper phase: refused, and why, in the gate's own order
        code, out = s.kt("shadow", "check", "--phase", "paper")
        assert code == 1 and "BLOCKED" in out, out
        lines = [x.strip() for x in out.splitlines() if x.strip().startswith("- ") or "BLOCKED" in x]
        ob = pilot_live.observed_inputs(s.state, s.now_s())
        lacking = {k: v[1] for k, v in ob.items() if not v[0]}
        assert "options" in lacking and "disabled in this build" in lacking["options"] and "warmup" in lacking, lacking
        code, out = s.kt("shadow", "preview", "--phase", "paper", "--until", s.PAPER_UNTIL)
        assert code == 2, out
        assert real_tree(ART) == s.real_before
        print("\n" + json.dumps(dict(trace=s.trace, refused=refused, downloaded={k: d[k] for k in ("took_s",)}, requests=d["report"]["requests_sent"],
                                     observe_start_up_s=st["_start_up_s"], markets=said, history_at_midnight=hist, coinbase=coinbase,
                                     paper_check=lines, inputs_lacking=lacking, paper_preview=out.strip().splitlines()[-1][:600]), default=str, indent=1)[:20000])
    finally:
        s.close()


# ======================================================================================= the hypothetical, start to end
def test_hypothetically_with_an_options_route_and_the_exception_the_first_pilot_market_opens_at_05_30_utc_on_31_december(tmp_path, monkeypatch):
    """HYPOTHETICAL (the module's docstring). From the acknowledgment to one capped pilot on the stand-in exchange, in
    the order the code imposes, with two minutes for each of the owner's steps. The five between the observe run and the
    paper run take ten: at none of them is the paper phase's gate still met (the newest spot minutes are missing), each
    is let in to wait for them, and the run begins its first market once they are there (Prompt 28, item 3)."""
    s = December(tmp_path, monkeypatch)
    try:
        s.model_and_release()
        s.grants()
        diag = s.feed_check()
        assert diag["can_send_orders"] is False and diag["qualifies_nothing"] is True, diag
        s.hypothetical_options_route()
        s.hypothetical_exception()
        # ---- the exception's approval, then two downloads, one authorization each; the engine's STOP refuses them until it is lifted
        s.at(s.APPROVE, "the owner's step: the exception")
        s.owner("exception preview read")
        approval = s.approve_the_exception()
        iv = s.interval
        assert (iv["first_minute"], iv["last_minute"], iv["minutes_expected"]) == ("2026-10-27T23:59Z", "2026-12-30T22:39Z", 92_081), iv
        assert iv["held_under_the_exception"]["minutes"] == 33_120
        code, out = s.kt("backfill", "preview", "--permission", SAID)
        p = s.json_of(out)
        assert s.kt("backfill", "arm", "--run-id", p["run_id"], "--approve", p["approval_phrase"])[0] == 0
        asked = len(s.world.coinbase_gets)
        code, out = s.kt("backfill", "run")                                # the engine's STOP is still set: refused, and not one request
        assert code == 3 and '"ended": "refused"' in out and "the STOP switch is set" in out and '"requests_sent": 0' in out, out
        assert len(s.world.coinbase_gets) == asked, "a candle request left with the STOP set"
        assert s.kt("disarm")[0] == 0                                      # ends that authorization; the exception stays in force
        assert warmup_in_force(s) == approval
        s.lift_the_engine_s_stop()
        s.owner("the engine's STOP lifted for the downloads (the sender's stays set)")
        first = s.download()
        second = s.download("--warmup-exception")
        for d in (first, second):
            assert d["report"]["ended"] == "complete", d["report"]
        assert second["report"]["requests_sent"] == 111 == -(-33_120 // store.Backfill.CHUNK)
        ready_s = second["ended_at"]
        assert ready_s < s.OBSERVE, hms(ready_s)
        held = s.held()
        assert len(held["exception"]) == 33_120 and not [t for t in held["ordinary"] if WINDOW[0] <= t < WINDOW[1]]
        # ---- observation from F: the look-backs and the first options grid, then eight that count
        obs = s.observe()
        a = obs["status"].pop("_a")
        opts = a.options.report()
        assert opts["bootstrapped"] is True and opts["warm_up"]["requests"] <= deribit.MAX_REQUESTS, opts["warm_up"]
        # Good for the first time at the first grid time whose 24 hours are permitted: never before it, and within its first second.
        assert 0 <= opts["warm_up"]["ready at"] - utc(2026, 12, 31) * 1000 < 1000, opts["warm_up"]
        assert a.warm_up_exception_at_start == approval
        # The eighth closed at 02:00; its published candles are due 120 s later and asked for by the next poll of 20 s.
        assert utc(2026, 12, 31, 2, 2) < s.observe_ready_s <= utc(2026, 12, 31, 2, 2, 20), hms(s.observe_ready_s)
        # The gate wants the minute that has just ended, and with the observe run over nobody receives the next one: not
        # changed. What lets the paper PROCESS in accepts that, for an hour, and for the newest spot minutes only.
        minute = s.observe_ready_s // 60 * 60
        assert pilot_live.observed_inputs(s.state, minute + 59)["warmup"][0] is True
        ok, why = pilot_live.observed_inputs(s.state, minute + 60)["warmup"]
        assert ok is False and "(10079 of 10080 minutes" in why, why
        assert pilot_live.entry_inputs(s.state, minute + 3600)["warmup"][0] is True is not pilot_live.entry_inputs(s.state, minute + 3601)["warmup"][0]
        ready = s.paper_ready()
        s.safety_and_approval()
        s.make_venue()
        stage_b = s.stage_a_and_b()
        # ---- the paper run: a new process, started inside the time its first market's look-backs leave
        paper = s.paper_and_pilot()
        pa = paper["status"].pop("_a")
        assert pa.warm_up_exception_at_start == approval == warmup_in_force(s)      # the same approval, through `kt disarm` and into a new process
        assert not [x for x in s.disarm_lines if "warm-up exception" in x], s.disarm_lines
        waited = the_wait(s, minute)
        started = s.hand_over_steps[-1][1]
        assert started == s.observe_ready_s + 600 and waited["over_s"] < utc(2026, 12, 31, 2, 14, 54), waited      # in time for its first market's look-backs
        assert paper["status"]["counts"]["markets_left_out_by_the_wait"] == 1                        # 02:00 to 02:15 was open when the gate was met
        did = judge_the_pilot(s, paper)
        counted = what_counted(s.state, live_from=s.LIVE_FROM, midnight_in="observe")
        assert counted["observe"]["opens_utc"][:8] == [f"31 {h:02d}:{m:02d}" for h in (0, 1) for m in (0, 15, 30, 45)], counted["observe"]
        eight = [f"31 {h:02d}:{m:02d}" for h, m in ((3, 15), (3, 30), (3, 45), (4, 0), (4, 15), (4, 30), (4, 45), (5, 0))]
        assert counted["paper"]["opens_utc"][:8] == eight, counted["paper"]
        coinbase = asked_of_coinbase(s)
        assert coinbase["touching_the_window"] == 111, coinbase             # the exception's round, and no other request
        assert real_tree(ART) == s.real_before
        print("\n" + json.dumps(dict(trace=s.trace, downloads=[dict(requests=d["report"]["requests_sent"], took_s=d["took_s"], ended=hms(d["ended_at"]))
                                                              for d in (first, second)],
                                     options_warm_up=opts["warm_up"], observe_ready_at=hms(s.observe_ready_s), paper_ready=ready.get("ready"), wait=waited,
                                     start_up_s=dict(observe=obs["status"]["_start_up_s"], paper=paper["status"]["_start_up_s"]),
                                     stage_b=stage_b, counted=counted, coinbase=coinbase, **did), default=str, indent=1)[:24000])
    finally:
        s.close()


def the_wait(s: December, minute: int) -> dict:
    """What the five steps met, and what the paper process did until its gate was met. `minute`: the newest spot minute on
    record ended then."""
    # the strict gate lacked the newest spot minutes and nothing else at every step; the process was let in at every one
    assert [x[2:] for x in s.hand_over_steps] == [(["warmup"], [])] * 5, s.hand_over_steps
    began, over = s.shadow_journal("shadow_process_started")[-1], s.shadow_journal("shadow_wait_over")
    started = s.hand_over_steps[-1][1]
    lag = started - minute
    assert began["phase"] == "paper" and began["waiting_for"] == {"on_record_up_to_s": minute, "age_s": lag, "minutes_missing": lag // 60}, began
    assert len(over) == 1 and 0 < over[0]["every_gate_met_at_s"] - started <= 10, (over, started)
    # asked of the venue in one request, only for minutes that had ended; none of the live inputs has a history that was asked
    asked = [(a, b, at) for a, b, at in s.world.coinbase_gets if started <= at <= over[0]["every_gate_met_at_s"]]
    assert len(asked) == 1 and asked[0][0] == minute and asked[0][1] < asked[0][2] // 60 * 60, asked
    return dict(steps=[(w, hms(t)) for w, t, *_ in s.hand_over_steps], newest_minute_ended=hms(minute), lag_s=lag, minutes_missing=lag // 60,
                over=hms(over[0]["every_gate_met_at_s"]), over_s=over[0]["every_gate_met_at_s"])


def test_hypothetically_half_an_hour_away_after_the_disarm_costs_two_quarter_hours_and_nothing_observed(tmp_path, monkeypatch):
    """HYPOTHETICAL. The owner ends the observe run and is then called away for twenty minutes more: the paper run starts half
    an hour after the gate was met. It is let in on the record as it was left, asks for the thirty minutes nobody
    received, and the first market that counts opens at 03:45 instead of 03:15: an hour of the live index is needed again,
    whatever the history gives. (The pilot's opening then follows at 06:00: tests/test_december_feasibility.py.)"""
    s = December(tmp_path, monkeypatch)
    try:
        s.HAND_OVER_S = (120, 1320, 120, 120, 120)
        hypothetical_start(s)
        s.world.cheap.clear()
        s.observe()["status"].pop("_a")
        minute = s.observe_ready_s // 60 * 60
        run_id = s.hand_over(evaluator=False)
        s.hand_over_step("paper run starts", s.HAND_OVER_S[4])
        st = s.run_feed_owner(until_s=utc(2026, 12, 31, 4, 2, 30))
        waited = the_wait(s, minute)
        assert s.hand_over_steps[-1][1] == s.observe_ready_s + 1800 and waited["minutes_missing"] == 30, waited
        rows = [m for m in s.market_rows() if m["run_id"] == run_id]
        opens = [hms(m["open_ts"] // 1000)[:8] for m in rows]
        assert opens == ["31 02:45", "31 03:00", "31 03:15", "31 03:30", "31 03:45"] and st["counts"]["markets_left_out_by_the_wait"] == 1, opens
        faults = [pilot_live._market_faults(m) for m in rows]
        assert all(f and "lacked a look-back received unbroken" in " ".join(f) for f in faults[:4]) and faults[4] == [], faults
        # on the frozen strategy's own account: a whole 63-day history at every scheduled second, in every one of them
        assert all(m["qualification"]["history"]["scheduled_seconds_on_a_whole_history"] == 898 for m in rows)
        assert all(m["paper_vs_frozen_on_the_same_orders"]["orders_the_frozen_code_could_not_read"] == 0 for m in rows)
        assert real_tree(ART) == s.real_before
        print("\n" + json.dumps(dict(trace=s.trace, wait=waited, markets=[dict(opens=o, faults=f) for o, f in zip(opens, faults)]), default=str, indent=1)[:12000])
    finally:
        s.close()


def warmup_in_force(s: December) -> str | None:
    c = L.Ledger(os.path.join(s.state, "control.db"), clock=s.vt, readonly=True)
    try:
        lift = warmup.current(c)
        return None if lift is None else lift.run_id
    finally:
        c.close()


def hypothetical_start(s: December) -> str:
    """HYPOTHETICAL: everything up to the observe run's start, as in the test above, without the feed check."""
    s.model_and_release()
    s.grants()
    s.hypothetical_options_route()
    s.hypothetical_exception()
    s.at(s.APPROVE, "the owner's step: the exception")
    approval = s.approve_the_exception()
    s.lift_the_engine_s_stop()
    for d in (s.download(), s.download("--warmup-exception")):
        assert d["report"]["ended"] == "complete", d["report"]
    s.at(s.OBSERVE, "observe preview and arm")
    return approval


# ========================================================================================================== stresses
def test_hypothetically_a_first_options_grid_that_cannot_be_read_costs_the_midnight_market_and_the_next_one_counts(tmp_path, monkeypatch):
    """HYPOTHETICAL. The options venue stops answering, history and stream, around the first grid time a permitted
    record can serve (31 December 00:00 UTC). The market of midnight does not count; the one after it does: the run of
    eight, and with it everything after, starts fifteen minutes later."""
    s = December(tmp_path, monkeypatch)
    try:
        hypothetical_start(s)
        midnight = utc(2026, 12, 31)
        s.world.get_fails[deribit.HOST] = [(midnight - 60, midnight + 330)]
        s.world.down["deribit"] = [(midnight - 90, midnight + 330)]
        s.start_observing()
        s.owner("observe run starts")
        st = s.run_feed_owner(until_s=midnight + 2 * Q + 150)
        rows = {m["open_ts"] // 1000: m for m in s.market_rows()}
        first, then = rows[midnight], rows[midnight + Q]
        assert pilot_live._options_faults(first) and not qualify.faults(dict(first), "observe") == [], verdict(first)
        assert first["qualification"]["history"]["scheduled_seconds_on_a_whole_history"] == 898       # nothing else was missing
        assert not pilot_live._observed_faults(then) and not pilot_live._options_faults(then) and not qualify.faults(then, "observe"), verdict(then)
        assert s.world.failed_gets, "the stand-in was never asked while it did not answer"
        opts = st["_a"].options.report()
        print("\n" + json.dumps(dict(trace=s.trace, midnight=verdict(first), next=verdict(then), why=first["inputs"]["why_the_options_input_was_not_current"],
                                     unanswered=len(s.world.failed_gets), options_warm_up=opts["warm_up"]), default=str, indent=1)[:12000])
    finally:
        s.close()


@pytest.mark.parametrize("allowed", (True, False), ids=("resuming-allowed-in-its-preview", "resuming-not-allowed"))
def test_hypothetically_a_restart_of_the_service_keeps_the_history_and_starts_the_look_backs_again(tmp_path, monkeypatch, allowed):
    """HYPOTHETICAL. The feed owner is stopped at 22:50 and the service starts again: `kt recover`, then the run. The
    exception stays in force on this boot, past the 15 minutes an unused one would have lasted, because a process has
    used it; the whole history is handed to the new process; the look-backs begin again at its start."""
    s = December(tmp_path, monkeypatch)
    try:
        approval = hypothetical_start(s)
        run_id = s.start_observing(resume=allowed)
        s.owner("observe run starts")
        s.run_feed_owner(until_s=s.OBSERVE + 600)
        code, out = s.kt("recover")                                        # what kt.service runs before anything else
        assert code == 0 and "nothing is armed" in out, out
        s.at(s.OBSERVE + warmup.LAPSE_UNUSED_S + 60, "the service has started again (22:56)")
        assert warmup_in_force(s) == approval, out
        if not allowed:                                                    # the run ended with the restart: a new preview and arm are needed
            assert f"shadow run {run_id} ended (restart)" in out, out
            with pytest.raises(Exception) as e:
                s.run_feed_owner(until_s=s.now_s() + 60)
            assert "authoriz" in str(e.value), e.value
            s.start_observing()
        st = s.run_feed_owner(until_s=utc(2026, 12, 31, 0, 17, 30))
        assert st["_a"].warm_up_exception_at_start == approval
        rows = [m for m in s.market_rows() if m["open_ts"] // 1000 >= s.now_s() - 6 * 3600]
        at_midnight = [m for m in rows if m["open_ts"] == utc(2026, 12, 31) * 1000][-1]
        assert not pilot_live._observed_faults(at_midnight) and not pilot_live._options_faults(at_midnight) and not qualify.faults(at_midnight, "observe"), \
            verdict(at_midnight)
        assert lookback.first_coverable("kalshi", s.OBSERVE + warmup.LAPSE_UNUSED_S + 60) <= utc(2026, 12, 31)      # 22:56:00 + 3605.001 s is before midnight
        before = [m for m in rows if m["open_ts"] == utc(2026, 12, 30, 23, 45) * 1000][-1]
        assert pilot_live._observed_faults(before), verdict(before)        # its look-backs reach across the restart
        print("\n" + json.dumps(dict(trace=s.trace, recover=out.strip().splitlines(), at_23_45=verdict(before), at_midnight=verdict(at_midnight),
                                     handed=st["_a"].spot_minutes_handed_over_at_start), default=str, indent=1)[:12000])
    finally:
        s.close()


def test_hypothetically_after_a_reboot_the_exception_is_gone_and_the_first_failed_gate_is_the_history(tmp_path, monkeypatch):
    """HYPOTHETICAL. The machine reboots at 22:50: the runtime folder is emptied and the boot has another id. The
    approval is revoked for good by the restart's recovery, the observe run (resuming was allowed) starts without the
    window's minutes, and its markets fail on the history alone."""
    s = December(tmp_path, monkeypatch)
    try:
        hypothetical_start(s)
        s.start_observing(resume=True)
        s.owner("observe run starts")
        s.run_feed_owner(until_s=s.OBSERVE + 600)
        for f in os.listdir(s.run_dir):
            os.unlink(os.path.join(s.run_dir, f))
        s.mp.setattr(warmup, "boot_id", lambda: "99999999-8888-4777-8666-555555555555")
        code, out = s.kt("recover")
        assert code == 0 and "revoked for good" in out and "another boot" in out, out
        s.at(s.OBSERVE + 780, "the machine is up again (22:53)")
        assert warmup_in_force(s) is None
        st = s.run_feed_owner(until_s=utc(2026, 12, 31, 0, 17, 30))
        assert st["_a"].warm_up_exception_at_start is None
        m = [m for m in s.market_rows() if m["open_ts"] == utc(2026, 12, 31) * 1000][-1]
        v = verdict(m)
        assert v["options"] == [] and v["launch_criteria"] and m["qualification"]["history"]["at_open"]["first_minute_missing_s"] == WINDOW[0], v
        held = s.held()
        assert len(held["exception"]) == 33_120                            # still on disk, read by nothing
        print("\n" + json.dumps(dict(trace=s.trace, recover=[x for x in out.splitlines() if "warm-up" in x], at_midnight=v), default=str, indent=1)[:12000])
    finally:
        s.close()
