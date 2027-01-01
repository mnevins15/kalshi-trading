"""The read-only run over a series (`modes/series.py`), played from made-up scenarios through the connection runner
(`modes/series_rehearsal.py`), and its live assembly on fake transports. No test here opens a network connection
(conftest forbids it); every message is made up, and the "strategy" is the scripted stand-in except in the tests
marked private, which need the private handoff.
"""
import glob
import json
import os
import queue
import threading
import time
from collections import Counter
from datetime import datetime, timezone
from decimal import Decimal

import pytest
from conftest import grant_all
from kit import MS, NS, T0, iso, listing

from kalshi_trading import fivepm, guards, permissions, qualify
from kalshi_trading import ledger as L
from kalshi_trading.modes import series, shadow, standin
from kalshi_trading.modes import series_rehearsal as sr
from kalshi_trading.money import TickTable
from kalshi_trading.strategy_a import live, pump, roll, sources, store

D = Decimal
A, B, C = (f"{standin.SERIES}-{x}" for x in "ABC")
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
HAVE = (bool(glob.glob(os.path.join(ROOT, "artifacts", "IMPORT_RECORD-*.json")))
        and os.path.exists(os.path.join(ROOT, "artifacts", "PARITY_VERIFIED.json"))
        and os.path.exists(os.path.join(ROOT, ".venv-strategy", "bin", "python")))
private = pytest.mark.skipif(not HAVE, reason="the private handoff, its approval or the strategy environment is not present")
SAME = {"orders_given_to_both": 6, "identical_fill_and_price": 6, "first_difference": None, "orders_the_frozen_code_could_not_read": 0}
LATE_SCRIPT = {60: ("yes", "0.55", "0.60"), 61: ("yes", "0.55", "0.60"), 62: ("yes", "0.56", "0.61"),
               400: ("yes", "0.55", "0.60"), 401: ("yes", "0.55", "0.60"), 402: ("yes", "0.55", "0.60")}


def rehearsal(tmp_path, n=3, *, phase="paper", scenario=None, script=None, **kw):
    """A series rehearsal with the scripted stand-in: made-up messages, a fixed list of "decisions"."""
    core = standin.ScriptedCore(script)
    r = sr.Rehearsal(scenario or standin.series_scenario(n), core=core, view=lambda market: standin.ScriptedView(market, core), series=standin.SERIES,
                     label="TEST", phase=phase, state_dir=str(tmp_path / "state") if phase == "paper" else None,
                     sim=sr.InlineSim(core.worker) if phase == "paper" else None, fees=sr._rehearsal_fees(standin.SERIES), ticks=TickTable.linear_cent(), **kw)
    return r, core


# ------------------------------------------------------------------------------------------ market after market
def test_markets_follow_one_another_on_one_strategy_process_each_with_its_own_paper_pilot(tmp_path):
    sc = standin.series_scenario(3)
    r, core = rehearsal(tmp_path, scenario=sc)
    longest = [0]

    def hook(r, s):
        longest[0] = max(longest[0], len(r.run.record))
    out = r.run_all(hook)
    assert sr.rehearsal_problems(out, phase="paper") == [] and out["can_send_orders"] is False and out["label"] == "TEST"
    assert [m["ticker"] for m in out["markets"]] == [A, B, C] and [m["result"] for m in out["markets"]] == ["yes", "no", "yes"]
    for m in out["markets"]:
        assert m["seconds_decided"] == 900 == m["inputs"]["seconds"] == m["inputs"]["eligible_seconds"] and m["inputs"]["seen_from_open"] is True
        assert m["orders_decided_by_the_rule"] == 6 and m["frozen_ledger"] == "6 orders through the frozen one-second code"
        assert m["paper_vs_frozen_on_the_same_orders"] == SAME and m["paper_stopped"] is None and m["feed_faults"] == [] and m["safeguard_blocks"] == 0
        assert D(m["frozen_pnl"]) == D(m["pilot_pnl"]) == D("-0.1647") and D(m["frozen_minus_pilot_all_causes"]) == 0   # three contracts won, three lost, fees paid
        assert m["cap_effect"]["decisions_blocked_by_the_caps"] == 0 == D(m["cap_effect"]["dollars"]) and m["frozen_available"] is True
        assert m["frozen_orders_with_an_unknown_outcome"] == 0
        assert m["result_known"] and m["result_seen_s_after_close"] == 30 and m["first_listed_after_its_open"] is False
        assert m["listed"] == {"floor_strike": "50000.5", "expiration_value": "50001.25", "status": "finalized"} and os.path.exists(m["paper_ledger"])
    c = out["counts"]
    assert (c["markets_begun"], c["markets_reported"], c["markets_settled"], c["markets_without_a_result"]) == (3, 3, 3, 0)
    assert c["markets_without_a_paper_pilot"] == 0 and out["markets_left_unreported"] == [] and out["markets_running"] == []
    # One strategy process, stepped once a second whatever the number of markets, and handed every message once.
    assert core.steps == c["seconds"] == out["pump"]["seconds"] and sum(core.streams.values()) == out["pump"]["messages"]
    assert core.streams["kalshi_rest"] == len(sc["kalshi_rest"]) and out["pump"]["late_seconds"] == 0 == out["pump"]["late_handoffs"]
    # The recorded stream (the frozen simulation's input) is dropped as markets are reported: memory does not grow with the run.
    assert r.run.record == [] and 600 < longest[0] < 1500 < len(sc["kalshi_ws"])
    # Each market is its own paper pilot: its own ledger file, its own caps. The run's sums are the markets' sums.
    assert len(glob.glob(str(tmp_path / "state" / "paper" / "*-paper.db"))) == 3
    assert D(out["paper"]["frozen_pnl"]) == D(out["paper"]["pilot_pnl"]) == D("-0.4941") and D(out["paper"]["frozen_minus_pilot_all_causes"]) == 0
    assert out["paper"]["frozen_orders_with_an_unknown_outcome"] == 0 == out["paper"]["markets_with_a_frozen_order_of_unknown_outcome"]
    assert out["paper"]["orders_decided_by_the_rule"] == 18 == out["paper"]["frozen_orders"] and out["paper"]["markets_with_a_frozen_ledger"] == 3
    assert list(out["paper"]["by_day"]) == ["2026-11-18"] and "annualize" in out["paper"]["disclaimer"]
    # The connection opened naming the market listed by then; the two listed later were added on the same connection.
    cmds = [(x["cmd"]["id"], x["opening"], x["cmd"]["params"].get("market_tickers")) for x in out["subscription_commands"]]
    assert cmds == [(1, True, None), (2, True, [A]), (3, True, [A]), (100, False, [B]), (101, False, [B]), (102, False, [C]), (103, False, [C])]
    sub = out["subscriptions"]["kalshi"]
    assert sub["faults"] == [] and sub["not_confirmed"] == [] and sub["book_snapshots"]["markets_with_one"] == 3 and sub["commands_sent"] == 4


def test_the_simulation_in_a_thread_of_its_own_gives_the_same_reports(tmp_path):
    inline = sr.rehearse_standin(str(tmp_path / "a"), n_markets=2)
    threaded = sr.rehearse_standin(str(tmp_path / "b"), n_markets=2, threaded=True)
    assert inline["problems"] == [] == threaded["problems"] and "SCRIPTED STAND-IN" in inline["label"] and "not Strategy A" in inline["label"]

    def bare(m):
        return {k: v for k, v in m.items() if k not in ("run_id", "paper_ledger")}
    assert [bare(m) for m in inline["markets"]] == [bare(m) for m in threaded["markets"]] and len(inline["markets"]) == 2
    assert not any(t.name == "kt-frozen-sim" and t.is_alive() for t in threading.enumerate())          # the thread ends with the rehearsal


def test_the_reports_are_kept_one_line_a_market_and_summed_by_day(tmp_path):
    out = sr.rehearse_standin(str(tmp_path / "s"), n_markets=3)
    path = str(tmp_path / "shadow" / "run.markets.jsonl")
    log = series.MarketLog(path)
    for m in out["markets"]:
        log(m)
    with open(path, "a") as fh:
        fh.write('{"ticker": "cut short by a cra')                               # a line a crash left unfinished is not a market
    back = series.read_markets(path)
    assert [m["ticker"] for m in back] == [A, B, C] and back == json.loads(json.dumps(out["markets"], default=str))
    s = series.summarize(back)
    assert s["phase"] == "paper" and s["can_send_orders"] is False and s["first_market"] == A and s["last_market"] == C
    assert s["totals"]["markets"] == 3 == s["totals"]["with_a_result"] and s["totals"]["seconds"] == 2700 == s["totals"]["eligible_seconds"]
    p = s["paper"]
    assert p["orders_decided_by_the_rule"] == 18 and p["markets_with_a_frozen_ledger"] == 3 and p["paper_pilots_stopped"] == {}
    assert D(p["frozen_pnl"]) == D(p["pilot_pnl"]) == D("-0.4941") and D(p["frozen_minus_pilot_all_causes"]) == 0 and "annualize" in s["disclaimer"]
    assert D(p["cap_effect"]["dollars"]) == 0 == p["cap_effect"]["decisions_blocked_by_the_caps"] and p["cap_effect"]["markets_where_it_is_stated"] == 3
    assert s["by_day"] == {"2026-11-18": {"markets": 3, "with_a_result": 3, "eligible_seconds": 2700, "seconds_the_feed_was_unhealthy": 0,
                                          "frozen_pnl": "-0.4941", "pilot_pnl": "-0.494100", "orders_decided_by_the_rule": 18}}
    assert series.summarize([]) == {"markets": 0} and series.read_markets(str(tmp_path / "absent.jsonl")) == []


def test_a_market_whose_result_never_comes_is_reported_unsettled_and_never_guessed(tmp_path):
    r, core = rehearsal(tmp_path, scenario=standin.series_scenario(2, results=("yes", None)), result_wait_s=40)
    out = r.run_all()
    a, b = out["markets"]
    assert (a["ticker"], a["result"], D(a["pilot_pnl"])) == (A, "yes", D("-0.1647"))
    assert (b["ticker"], b["result"], b["result_known"], b["result_seen_s_after_close"]) == (B, None, False, None)
    assert b["frozen_pnl"] is None and b["pilot_pnl"] is None and b["cap_effect"] is None          # no result: no profit or loss is stated
    assert b["frozen_minus_pilot_all_causes"] is None
    assert b["orders_decided_by_the_rule"] == 6 and b["paper_vs_frozen_on_the_same_orders"] == SAME and b["listed"]["status"] == "active"
    c = out["counts"]
    assert (c["markets_settled"], c["markets_without_a_result"]) == (1, 1) and out["last_second"] == T0 + 1800 + 40      # waited for, then given up
    assert D(out["paper"]["frozen_pnl"]) == D("-0.1647") and out["paper"]["by_day"]["2026-11-18"]["markets"] == "1"
    assert sr.rehearsal_problems(out, phase="paper") == [f"{B}: the listing gave no result"]
    s = series.summarize(out["markets"])
    assert s["totals"]["with_a_result"] == 1 and s["paper"]["markets_with_a_frozen_ledger"] == 1 and D(s["paper"]["pilot_pnl"]) == D("-0.1647")


# ------------------------------------------------------------------------------------------ the observe phase
def test_the_observe_phase_keeps_counts_about_the_inputs_and_nothing_else(tmp_path):
    r, core = rehearsal(tmp_path, phase="observe")
    kept = [0]

    def hook(r, s):
        kept[0] = max(kept[0], len(r.run.record))
    out = r.run_all(hook)
    assert sr.rehearsal_problems(out, phase="observe") == [] and out["phase"] == "observe" and out["what_this_is"] == series.OBSERVE_NOTE
    assert "paper" not in out and out["can_send_orders"] is False and not os.path.exists(tmp_path / "state")      # no paper pilot, no ledger, no folder
    keys = {"run_id", "ticker", "phase", "open_ts", "close_ts", "first_listed_s", "first_listed_after_its_open", "note", "result", "result_known",
            "result_seen_s_after_close", "listed", "inputs", "label", "what_this_is", "qualification"}
    for m in out["markets"]:
        assert set(m) == keys and m["what_this_is"] == series.OBSERVE_NOTE          # no side, limit, order count, fill or profit and loss
        # the launch criteria's evidence (counts of seconds; no order): an observe report holds no frozen-order tally and no decisions
        q = m["qualification"]
        assert set(q) == {"rules", "phase", "what_this_is", "schedule", "model", "history", "options", "frozen_book"} and q["phase"] == "observe"
        assert q["model"]["expected"] == 898 == q["model"]["decided_by_this_run"] == q["model"]["with_a_finite_value"] == q["model"]["on_time"]
        # a scripted stand-in has no spot history and no frozen reader: its markets are observed and never count
        assert q["model"]["covered"] == 0 == q["model"]["on_a_whole_history"] and q["frozen_book"]["unavailable_because"].startswith("the frozen reader was not run")
        assert q["options"]["current"] == 0 and q["options"]["first_not_current"] == {"second": 0, "why": "options input: not attached to this run"}
        assert [part for part, _ in qualify.judge(m, "observe")] == ["model", "history", "options", "book"]
        assert m["inputs"]["seconds"] == 900 == m["inputs"]["seconds_with_a_value"] and m["inputs"]["seconds_the_feed_was_unhealthy"] == 0
    assert [m["ticker"] for m in out["markets"]] == [A, B, C] and [m["result"] for m in out["markets"]] == ["yes", "no", "yes"]
    assert core.steps == out["counts"]["seconds"] and kept[0] == 0             # the strategy process is fed and prices every second; no stream is recorded
    s = series.summarize(out["markets"])
    assert s["phase"] == "observe" and "paper" not in s and s["what_this_is"] == series.OBSERVE_NOTE and s["totals"]["markets"] == 3


def test_each_phase_takes_only_the_hub_made_for_it(tmp_path):
    core = standin.ScriptedCore()
    base = dict(core=core, view=None, clock=lambda: T0 * 1000, series=roll.Series(standin.SERIES))
    paper = dict(state_dir=str(tmp_path), fees=sr._rehearsal_fees(standin.SERIES), ticks_of=lambda listed: None, sim=sr.InlineSim(core.worker))
    with pytest.raises(ValueError, match="does not ask for the options input"):
        series.SeriesRun(hub=live.RawHub(), phase="observe", **base)
    with pytest.raises(ValueError, match="no silent fallback"):
        series.SeriesRun(hub=live.RawHub(options_required=False), phase="paper", **base, **paper)
    with pytest.raises(ValueError, match="needs a state folder"):
        series.SeriesRun(hub=live.RawHub(), phase="paper", **base)
    with pytest.raises(ValueError, match="phase must be one of"):
        series.SeriesRun(hub=live.RawHub(), phase="live", **base)
    with pytest.raises(guards.IsolationError, match="synthetic, non-crypto series"):
        sr.Rehearsal(standin.series_scenario(1), core=core, view=None, series="KXBTC15M", label="TEST", phase="observe")


def test_without_the_options_input_every_paper_pilot_stops_and_nothing_falls_back(tmp_path):
    r, core = rehearsal(tmp_path, 2)
    r.options_down = True                                                        # the poll never succeeds: the input is not current
    out = r.run_all()
    for m in out["markets"]:
        assert m["paper_stopped"] == "fault" and m["feed_faults"][0]["reason"].startswith("options input not current")
        assert m["feed_faults"][0]["ts"] == m["open_ts"] + 40 and m["unhealthy_seconds_in_market"] == 900 == m["inputs"]["seconds_the_feed_was_unhealthy"]
        assert m["orders_decided_by_the_rule"] == 6 and m["frozen_ledger"].startswith("6 orders")      # the rule's own decisions are still on record,
        assert m["pilot"]["contracts"] == "0" and D(m["pilot_pnl"]) == 0                             # and the paper pilot took none of them
        # the whole difference is the fault's stop, not a cap's: all causes -0.1647, of which the caps nothing
        assert D(m["frozen_pnl"]) == D("-0.1647") == D(m["frozen_minus_pilot_all_causes"])
        assert m["cap_effect"]["decisions_blocked_by_the_caps"] == 0 == D(m["cap_effect"]["dollars"])
        assert m["frozen_minus_pilot_by_cause"]["blocked: pilot_stopped:fault"]["decisions"] == 6


def test_a_market_without_a_fee_rule_gets_no_paper_pilot_and_the_run_goes_on(tmp_path):
    from kalshi_trading.fees import FeeBook, FeeSchedule
    core = standin.ScriptedCore()
    other = FeeBook([FeeSchedule("SOMETHINGELSE", D("0.07"), "a rule for another series", "n/a")], membership="direct")
    r = sr.Rehearsal(standin.series_scenario(2), core=core, view=lambda market: standin.ScriptedView(market, core), series=standin.SERIES, label="TEST",
                     state_dir=str(tmp_path / "state"), sim=sr.InlineSim(core.worker), fees=other, ticks=TickTable.linear_cent())
    out = r.run_all()
    assert out["counts"]["markets_without_a_paper_pilot"] == 2 == out["counts"]["markets_reported"] and out["paper"]["orders_decided_by_the_rule"] == 0
    for m in out["markets"]:
        assert m["note"].startswith("no paper pilot: FeeScheduleMissing: no fee rule in schedule") and m["result_known"] and m["inputs"]["seconds"] == 900
        assert "pilot_pnl" not in m and "orders_decided_by_the_rule" not in m and "paper_ledger" not in m          # an unknown fee is never assumed
    assert not glob.glob(str(tmp_path / "state" / "paper" / "*.db"))
    s = series.summarize(out["markets"])
    assert s["totals"]["markets"] == 2 and s["paper"]["orders_decided_by_the_rule"] == 0 and s["paper"]["markets_with_a_frozen_ledger"] == 0


# ------------------------------------------------------------------------------------------ the gates of a BTC series
class Approved(standin.ScriptedCore):
    """A test double for the gates: it says it is the approved strategy. It is still the scripted stand-in."""
    APPROVED = True


BTC = "KXBTC15M-27JAN051515-00"                      # a made-up market name after the protected window


def jan(*hms):
    return int(datetime(2027, 1, 5, *hms, tzinfo=timezone.utc).timestamp())


def control_file(tmp_path, *, released=True) -> str:
    path = str(tmp_path / "control.db")
    led = L.Ledger(path, clock=lambda: guards.EARLIEST_ACK_MS + 1)
    if released:
        guards.ack_release(led, guards.RELEASE_STATEMENT, "owner", read_completed_ms=guards.READ_SCHEDULED_MS, evidence="made up, in a test")
        grant_all(led)
    led.close()
    return path


def permit_for(phase="observe", *, start_s=None, end_s=None, five_pm=fivepm.POLICY):
    return shadow.ShadowPermit("shadow-test", "prod", "acct-1", "KXBTC15M", (start_s or jan(14)) * 1000, (end_s or jan(18)) * 1000, "pin", False, phase, five_pm)


def test_a_btc_series_needs_this_phases_authorization_the_release_parity_and_the_approved_strategy(tmp_path):
    now = {"ms": jan(15, 1) * 1000}
    control = L.Ledger(control_file(tmp_path), readonly=True)
    os.makedirs(tmp_path / "sealed")
    sealed = L.Ledger(control_file(tmp_path / "sealed", released=False), readonly=True)

    def make(**kw):
        args = dict(core=Approved(), view=None, hub=live.RawHub(options_required=False), clock=lambda: now["ms"], series=roll.Series("KXBTC15M"),
                    phase="observe", permit=permit_for(), control_ledger=control, parity_verified=True)
        return series.SeriesRun(**{**args, **kw})
    run = make()                                                                  # every gate met
    assert run.run_id == "shadow-test"
    for other in (None, "an earlier policy"):                                     # an authorization not previewed with the 5 pm policy now in force
        with pytest.raises(shadow.ShadowBlocked, match="5 pm policy now in force"):
            make(permit=permit_for(five_pm=other))
    with pytest.raises(guards.IsolationError, match="needs a shadow authorization"):
        make(permit=None)
    with pytest.raises(shadow.ShadowBlocked, match="approved Strategy A"):
        make(core=standin.ScriptedCore())                                         # a stand-in never observes a BTC series
    with pytest.raises(shadow.ShadowBlocked, match="is for the paper phase, not observe"):
        make(permit=permit_for("paper"))
    with pytest.raises(guards.NotReleased):
        make(control_ledger=sealed)
    with pytest.raises(guards.NotReleased):
        make(control_ledger=None)
    with pytest.raises(shadow.ShadowBlocked, match="parity is not verified"):
        make(parity_verified=False)
    with pytest.raises(shadow.ShadowBlocked, match="window is over"):
        make(permit=permit_for(end_s=jan(15)))
    # The window ends while the run is going: the next second is refused, and so the run ends.
    run.tick(now["ms"])
    now["ms"] = jan(18) * 1000
    with pytest.raises(shadow.ShadowBlocked, match="window is over"):
        run.tick(now["ms"])
    # A clock inside the protected window decides nothing, authorization or not.
    inside = int(datetime(2026, 12, 15, 12, tzinfo=timezone.utc).timestamp() * 1000)
    free = series.SeriesRun(core=standin.ScriptedCore(), view=None, hub=live.RawHub(options_required=False), clock=lambda: inside,
                            series=roll.Series(standin.SERIES), phase="observe")
    with pytest.raises(guards.IsolationError, match="protected December 2026 window"):
        free.tick(inside)
    control.close()
    sealed.close()


def test_a_listing_that_names_a_market_dated_inside_the_protected_window_is_not_used_at_all():
    core = standin.ScriptedCore()
    run = series.SeriesRun(core=core, view=None, hub=live.RawHub(options_required=False), clock=lambda: T0 * 1000, series=roll.Series(standin.SERIES),
                           phase="observe")
    bad = listing((f"{standin.SERIES}-X", T0, T0 + 900), (f"{standin.SERIES}-26DEC15-Y", T0 + 900, T0 + 1800))
    assert series.protected_names(bad) == [f"{standin.SERIES}-26DEC15", f"{standin.SERIES}-26DEC15-Y"]          # the event's name and the market's
    assert series.protected_names(listing((A, T0, T0 + 900))) == []
    run.on_listing(bad, T0 * NS, 1)
    assert run.counts["listings_unused_because_they_name_the_protected_window"] == 1
    assert run.hub.queue == [] and run.series.markets == {} and run.series.listings == 0          # not the strategy, not the subscriptions, not a record
    run.on_listing(listing((A, T0, T0 + 900)), T0 * NS + 1, 1)                  # one without such a name is used as before
    assert list(run.series.markets) == [A] and [e["source"] for e in run.hub.queue] == ["kalshi_rest"]
    # An event name is read too: a market whose own ticker carries no date is still dated by its event.
    by_event = json.dumps({"markets": [{"ticker": f"{standin.SERIES}-Z", "event_ticker": "SYN-26DEC20", "open_time": iso(T0), "close_time": iso(T0 + 900)}]})
    assert series.protected_names(by_event) == ["SYN-26DEC20"]


# ------------------------------------------------------------------------------------------ beginning late, failing, restarting
def test_a_process_that_begins_inside_a_market_blocks_its_signals_and_takes_the_next_market_whole(tmp_path):
    r, core = rehearsal(tmp_path, 2, from_s=T0 + 100)
    out = r.run_all()
    a, b = out["markets"]
    # The first listing this process sees comes 105 s into market A: seconds 105-899 of it are observed.
    assert a["ticker"] == A and a["first_listed_after_its_open"] is True and a["inputs"]["seen_from_open"] is False and a["inputs"]["seconds"] == 795
    # The stand-in "decides" at seconds 200-202 as ever. Research took only markets seen whole, so those signals are
    # blocked, each one on record, and they are not part of the frozen ledger either.
    assert a["orders_decided_by_the_rule"] == 3 and a["safeguard_blocks"] == 3 and a["frozen_ledger"] == "0 orders through the frozen one-second code"
    assert a["safeguard_blocks_by_reason"] == {"the market was not observed from its open (research took only markets seen whole)": 3}
    assert a["pilot"]["contracts"] == "0" and D(a["pilot_pnl"]) == 0 == D(a["frozen_pnl"]) and a["paper_stopped"] is None
    assert b["ticker"] == B and b["first_listed_after_its_open"] is False and b["orders_decided_by_the_rule"] == 6 and b["paper_vs_frozen_on_the_same_orders"] == SAME
    assert out["counts"]["markets_first_listed_after_their_open"] == 1 and sr.rehearsal_problems(out, phase="paper") == []


def test_a_failed_strategy_process_ends_the_run_at_once(tmp_path):
    r, core = rehearsal(tmp_path, 1)

    def hook(r, s):
        if s == T0 + 50:
            core.fault = "the strategy process ended"
    with pytest.raises(series.SeriesFault, match="the strategy process ended"):
        r.run_all(hook)
    assert r.run.counts["seconds"] == 50 + 30 and r.run.counts["markets_reported"] == 0          # nothing was decided after the fault
    assert r.run.close() == [A] and r.run.live == {}                              # left unreported, its paper ledger closed and on disk
    assert len(glob.glob(str(tmp_path / "state" / "paper" / "*-paper.db"))) == 1


def test_a_restart_inside_a_market_stops_that_markets_paper_pilot_and_the_next_market_is_clean(tmp_path):
    sc = standin.series_scenario(3)
    r1, _ = rehearsal(tmp_path, scenario=sc, run_id="series-restart")
    for s in range(r1.first_s, T0 + 900 + 100 + 1):                               # into market B: its orders of seconds 60-62 are in its paper ledger
        r1.step(s)
    assert [m["ticker"] for m in r1.reports] == [A] and sorted(r1.run.live) == [B]
    r1.close()                                                                    # the process is gone: B was neither finished nor reported
    r2, core2 = rehearsal(tmp_path, scenario=sc, run_id="series-restart", from_s=T0 + 900 + 101)
    out = r2.run_all()
    b, c = out["markets"]
    assert b["ticker"] == B and b["paper_stopped"] == "restart" and b["first_listed_after_its_open"] is True
    assert b["frozen_ledger"] == "unavailable: RuntimeError: the process restarted inside this market and the recorded stream was lost"
    assert b["frozen_pnl"] is None and b["cap_effect"] is None and b["paper_vs_frozen_on_the_same_orders"] is None
    assert b["frozen_available"] is False and b["frozen_minus_pilot_all_causes"] is None
    # What the first process had bought on paper is still there and is settled: three YES contracts at 0.54, and NO won.
    assert b["pilot"]["contracts"] == "3" and D(b["pilot_pnl"]) == -(3 * D("0.54") + 3 * D("0.0174"))
    assert b["safeguard_blocks"] == 3 and b["orders_decided_by_the_rule"] == 3     # seconds 200-202, decided by a process that had not seen the open
    assert c["ticker"] == C and c["paper_stopped"] is None and c["orders_decided_by_the_rule"] == 6 and c["paper_vs_frozen_on_the_same_orders"] == SAME
    assert D(c["pilot_pnl"]) == D("-0.1647") == D(c["frozen_pnl"])
    assert out["counts"]["markets_listed_after_their_close"] == 1                 # A, still in the listing: not begun again
    assert out["paper"]["markets_with_a_frozen_ledger"] == 1 and core2.steps == out["counts"]["seconds"]


def test_a_break_in_the_numbering_stops_that_markets_paper_pilot_only_and_a_new_connection_mends_the_feed(tmp_path):
    """D5: after the break the engine asks for B's book again on the same connection. This scenario's exchange does
    not answer; its own new connection, ten seconds later, comes before the engine's bound would have ended the old one."""
    sc = standin.series_scenario(3, reconnect_s=900 + 300)                        # the exchange's side of a reconnection, 300 s into market B
    r, core = rehearsal(tmp_path, scenario=sc, script=LATE_SCRIPT)
    r.drop = {"kalshi": [(T0 + 900 + 290.3, T0 + 900 + 290.5)]}                   # one message of market B never arrives
    out = r.run_all()
    a, b, c = out["markets"]
    assert out["pump"]["numbering_breaks"] == 1 and out["pump"]["reconnections_asked"] == 0 and out["pump"]["reconnections"] == {"kalshi": 1}
    assert [e for e in out["pump"]["events"] if e["what"] == "dropped"] == []      # the runner did not end the connection itself
    asked = [(x["connection"], x["cmd"]) for x in out["subscription_commands"] if x["cmd"]["cmd"] == "update_subscription"]
    assert asked == [(1, {"id": 102, "cmd": "update_subscription", "params": {"sids": [5], "action": "get_snapshot", "market_tickers": [B]}})]
    rec = out["subscriptions"]["kalshi"]["recoveries"]
    assert [(x["connection"], x["breaks"], x["requests"], x["books_awaited_at_the_end"], x["result"]) for x in rec] == [(1, 1, 1, 1, "the connection ended first")]
    assert b["paper_stopped"] == "fault" and b["feed_faults"][0]["reason"].startswith("kalshi: numbering broke on subscription 5")
    assert b["feed_faults"][0]["stopped"] == ["paper"] and 0 < b["unhealthy_seconds_in_market"] < 12          # until the new connection's snapshot
    assert b["orders_decided_by_the_rule"] == 6 and b["frozen_ledger"].startswith("6 orders")                 # the rule went on deciding,
    assert b["pilot"]["contracts"] == "3" and b["paper_vs_frozen_on_the_same_orders"]["orders_given_to_both"] == 3      # the paper pilot did not
    for m in (a, c):
        assert m["paper_stopped"] is None and m["feed_faults"] == [] and m["pilot"]["contracts"] == "6" and m["unhealthy_seconds_in_market"] == 0
    # The new connection opened naming what was wanted then (B), and C was added on it when it was listed.
    second = [(x["cmd"]["id"], x["opening"], x["cmd"]["params"].get("market_tickers")) for x in out["subscription_commands"] if x["connection"] == 2]
    assert second == [(1, True, None), (2, True, [B]), (3, True, [B]), (103, False, [C]), (104, False, [C])]
    assert out["subscriptions"]["kalshi"]["faults"] == [] and out["feed"]["ok"] is True          # the feed is whole again


def test_fresh_books_on_the_same_connection_mend_the_feed_and_never_rearm_the_paper_pilot(tmp_path):
    """D5 on the exchange's documented answer: a whole book of the market asked for, numbered in its subscription. The
    feed is healthy again within the second; the market's paper pilot stays stopped to its end (a break is a fault
    even when it is mended), the rule's own ledger is untouched, and the next market is clean."""
    r, core = rehearsal(tmp_path, script=LATE_SCRIPT)
    r.play.resnap = True
    r.drop = {"kalshi": [(T0 + 900 + 290.3, T0 + 900 + 290.5)]}
    out = r.run_all()
    a, b, c = out["markets"]
    assert out["pump"]["numbering_breaks"] == 1 and out["pump"]["reconnections_asked"] == 0 and out["pump"]["reconnections"] == {}
    assert [(x[0], x[1], x[2]) for x in r.play.resnapped] == [("kalshi", 1, B)]       # one fresh book, on the same connection
    rec = out["subscriptions"]["kalshi"]["recoveries"]
    assert [(x["connection"], x["requests"], x["markets_asked"], x["books_awaited_at_the_end"], x["result"]) for x in rec] == [
        (1, 1, 1, 0, "fresh books on the same connection")] and 0 < rec[0]["ms"] < 1000
    assert b["paper_stopped"] == "fault" and b["feed_faults"][0]["stopped"] == ["paper"] and len(b["feed_faults"]) == 1
    assert b["unhealthy_seconds_in_market"] == 1                                  # healthy again from the next second,
    assert b["pilot"]["contracts"] == "3" and b["orders_decided_by_the_rule"] == 6 and b["frozen_ledger"].startswith("6 orders")   # and still stopped
    for m in (a, c):
        assert m["paper_stopped"] is None and m["feed_faults"] == [] and m["pilot"]["contracts"] == "6" and m["unhealthy_seconds_in_market"] == 0
    assert out["subscriptions"]["kalshi"]["faults"] == [] and out["feed"]["ok"] is True


# ------------------------------------------------------------------------------------------ everything attached
def test_the_assembly_also_feeds_the_spot_record_the_candle_history_and_the_hourly_ladder(tmp_path):
    st = store.MinuteStore(str(tmp_path / "minutes.db"))
    r, core = rehearsal(tmp_path, status_path=str(tmp_path / "status.json"), also_readers=("coinbase", "kalshi_hourly"),
                        also_pollers=("coinbase_candles", "kalshi_hourly_rest"), minute_store=st, earliest_minute_s=T0 - 600, ladder_series="SYNLAD")
    a, play = r.a, r.play
    hour = -(-(T0 + 900) // 3600) * 3600                                          # the hourly event the three markets look to
    lad = {f"SYNLAD-H1-T{k}.00": k for k in range(49000, 51001, 250)}
    ladder_listing = json.dumps({"markets": [{"ticker": t, "event_ticker": "SYNLAD-H1", "floor_strike": k, "open_time": iso(hour - 3600), "close_time": iso(hour)}
                                             for t, k in lad.items()], "cursor": ""})
    asked, state = set(), {"trade": 5000, "books": False}

    def at(ns):
        return datetime.fromtimestamp(ns / NS, timezone.utc).isoformat()

    def trade(kind, ns):
        return json.dumps({"type": kind, "trade_id": state["trade"], "price": "50000.00", "size": "0.01", "side": "sell", "time": at(ns)})

    def hook(r, s):
        """What the other sources' threads would have handed over in the second before `s`."""
        base = s * NS
        if s == r.first_s:
            for n, name in enumerate(("coinbase", "kalshi_hourly", "coinbase_candles", "kalshi_hourly_rest")):
                play.up(name, base - (900 - n) * MS)
            play.put("coinbase", base - 890 * MS, trade("last_match", base - 890 * MS))          # the trade before the subscription: an anchor, no price
            play.put("kalshi_hourly_rest", base - 850 * MS, ladder_listing)
        state["trade"] += 1
        play.put("coinbase", base - 500 * MS, trade("match", base - 500 * MS))    # one trade a second, numbered without a break
        want = a.backfill.request()                                               # the venue's candle history answers what the planner asked
        if want is not None and want not in asked:
            asked.add(want)
            play.put("coinbase_candles", base - 400 * MS, json.dumps({"asked": list(want), "candles": [[t, 50000.0, 50000.0, 50000.0, 50000.0, 1.0]
                                                                                                         for t in range(want[0], want[1], 60)]}))
        confirmed = sorted(a.subs["kalshi_hourly"].ever["orderbook_delta"])
        if confirmed and not state["books"]:                                      # the exchange confirmed the strikes: their snapshots follow
            state["books"] = True
            for i, t in enumerate(confirmed):
                play.put("kalshi_hourly", base - 300 * MS + i, json.dumps({"type": "orderbook_snapshot", "sid": 1, "seq": i + 1, "msg": {
                    "market_ticker": t, "yes_dollars_fp": [["0.4000", "10.00"]], "no_dollars_fp": [["0.5000", "10.00"]]}}))
    out = r.run_all(hook)
    assert sr.rehearsal_problems(out, phase="paper") == [] and [m["orders_decided_by_the_rule"] for m in out["markets"]] == [6, 6, 6]
    kinds = Counter(k for k, _ in core.slow)
    # The hourly ladder: its listing handed to the rule once (it did not change), its strikes subscribed, a row of quotes per strike each minute.
    assert kinds["ladder_listing"] == 1 and len(next(p for k, p in core.slow if k == "ladder_listing")["markets"]) == 9
    lad_out = out["hourly_ladder"]
    assert {k: lad_out[k] for k in ("listings", "strikes_listed", "numbering_breaks", "errors")} == {"listings": 1, "strikes_listed": 9, "numbering_breaks": 0, "errors": []}
    # The stand-in rule names no hour, so no read is judged; what was known at each minute's end is counted all the same.
    cov = lad_out["coverage"]
    assert cov["market_minutes_judged"] == 0 and cov["minute_ends_read"] == len([s for s in range(r.first_s + 1, out["last_second"] + 1) if s % 60 == 0])
    assert cov["books_known_at_a_minute_end"] == 9 * cov["minute_ends_read"] and lad_out["record"] is None and lad_out["published_candles"] is None
    hourly = out["subscriptions"]["kalshi_hourly"]
    assert hourly["confirmed"]["orderbook_delta"] == sorted(lad) and hourly["faults"] == [] and hourly["book_snapshots"]["markets_with_one"] == 9
    minutes_ended = [s for s in range(r.first_s + 1, out["last_second"] + 1) if s % 60 == 0]
    candles = [p for k, p in core.slow if k == "ladder_candles"]
    assert len(candles) == len(minutes_ended) > 40 and all(p["event"] == "SYNLAD-H1" and len(p["rows"]) == 9 for p in candles)
    assert candles[0]["rows"][0]["yes_bid"] == {"close_dollars": "0.4000"} and candles[0]["rows"][0]["yes_ask"] == {"close_dollars": "0.5000"}
    assert [p["received_s"] for p in candles] == minutes_ended                    # each handed over at the second its minute ended
    # The spot record: the ten minutes before the run from the venue's history, then each whole minute from the stream,
    # each handed to the strategy process exactly once, and none missing.
    stored = st.load(0)
    assert stored[0][0] == T0 - 600 and st.missing(T0 - 600, stored[-1][0] + 60) == [] and len(stored) > 50
    assert sum(len(p["rows"]) for k, p in core.slow if k == "minutes") == len(stored)
    built = out["spot_minutes_from_the_stream"]
    assert built["minutes_handed_out"] > 40 and built["breaks"] == 0 and built["trade_numbers_seen"] is True
    hist = out["candle_history"]
    assert hist["requests_answered"] == len(asked) >= 3 and hist["minutes_stored"] == 10 and hist["rows_refused_as_protected"] == 0
    # ... and the minutes the stream built were later checked against that history (the same prices here: none differed).
    assert hist["stream_minutes_replaced_or_confirmed"] >= 30 and out["spot_record"]["stream_minutes_that_differed_from_the_history"] == 0
    assert out["spot_record"]["minutes_still_missing"] == 0 and out["spot_record"]["from_the_venues_history"] >= 40
    with open(tmp_path / "status.json") as fh:
        status = json.load(fh)
    assert {"spot_record", "candle_history", "hourly_ladder", "spot_minutes_from_the_stream", "subscriptions", "pump", "counts"} <= set(status)
    assert status["can_send_orders"] is False and status["at_s"] % 1 == 0 and status["spot_record"]["minutes"] > 0
    # For the watcher (watch_facts.py): when each watched source last gave data, in this clock's milliseconds, and nothing of it.
    assert set(status["last_data_ms"]) == {"kalshi"} and 0 <= status["at_s"] * 1000 - status["last_data_ms"]["kalshi"] <= 2_000   # (the one watched here)
    # A later process is handed the record whole, a day at a time, as received now.
    fresh, now_s = standin.ScriptedCore(), out["last_second"]
    n = series.reload_minutes(fresh, st, now_s)
    assert n == len(st.load(st.load_from(now_s), now_s // 60 * 60)) == len([row for row in stored if row[0] < now_s // 60 * 60])
    assert all(k == "minutes" and p["received_s"] == now_s and 0 < len(p["rows"]) <= 1440 for k, p in fresh.slow) and fresh.slow
    st.close()


def test_a_new_process_is_handed_the_stored_minutes_of_the_last_64_days_and_no_minute_that_has_not_ended(tmp_path):
    st = store.MinuteStore(str(tmp_path / "minutes.db"))
    now_s = jan(15, 1) + 30
    first = st.load_from(now_s)
    days = [first - 86_400, first, first + 86_400, jan(0)]                        # a day too old to be read, two old ones, today
    for day in days:
        st.put([[day + 60 * i, 1.0, 2.0, 1.5, 1.7] for i in range(1440 if day != jan(0) else 902)], "rest", now_s - 10)
    core = standin.ScriptedCore()
    n = series.reload_minutes(core, st, now_s)
    assert first % 86_400 == 0 and (now_s // 86_400 * 86_400 - first) // 86_400 == store.LOAD_DAYS
    assert n == 1440 + 1440 + 901                                                 # not the day before the first, not the minute still running
    rows = [row for k, p in core.slow for row in p["rows"]]
    assert rows[0][0] == first and rows[-1][0] == jan(15, 0) and all(k == "minutes" and p["received_s"] == now_s for k, p in core.slow)
    assert [len(p["rows"]) for _, p in core.slow] == [1440, 1440, 901]
    st.close()


# ------------------------------------------------------------------------------------------ the live assembly, on fakes
class ApprovedView(standin.ScriptedView):
    """A test double for the live loop's own gate: it says it is the real strategy. It is still the scripted stand-in."""
    IS_REAL = True


class FakeWs:
    """Stands where a WebSocket connection stands. For Kalshi's host it answers subscriptions as the documentation
    says the exchange does and sends a book snapshot for each market named."""

    def __init__(self, world, host, path, headers):
        self.world, self.host, self.path, self.headers = world, host, path, dict(headers)
        self.sent, self.q, self.closed, self.seq = [], queue.Queue(), False, 0
        self.answers = sr.Answers()

    def send_text(self, text):
        cmd = json.loads(text)
        self.sent.append(cmd)
        if self.host != sources.KALSHI_WS_HOST:
            return
        reply = self.answers.to(cmd)
        if reply is not None:
            self.q.put(reply)
        if cmd["params"]["channels"] == ["orderbook_delta"]:
            for t in cmd["params"]["market_tickers"]:
                self.seq += 1
                self.q.put(json.dumps({"type": "orderbook_snapshot", "sid": self.answers.sids["orderbook_delta"], "seq": self.seq, "msg": {
                    "market_ticker": t, "yes_dollars_fp": [["0.4000", "10.00"]], "no_dollars_fp": [["0.5000", "10.00"]]}}))

    def recv(self, timeout):
        try:
            return self.q.get(timeout=min(timeout, 0.02))
        except queue.Empty:
            return None

    pongs = 0

    def ping(self):                                      # a protocol ping is answered at once
        self.pongs += 1

    def close(self):
        self.closed = True


class FakeWorld:
    """Fake transports for `series.live_run`, and a timeline that begins at 15:01:00 on 5 January 2027."""

    env, account = "prod", "acct-1"

    def __init__(self, tmp_path, *, released=True, price_grid=True):
        os.makedirs(tmp_path, exist_ok=True)
        self.clock = self.timeline(jan(15, 1))
        self.control = control_file(tmp_path, released=released)
        self.shadow = L.Ledger(str(tmp_path / "shadow.db"), clock=self.clock)
        self.shadow.set_meta("candle_history_from_s", jan(14, 50))
        self.state = str(tmp_path / "state")
        self.sockets, self.listings, self.gets, self.headers, self.candles = [], [], [], 0, []
        self.more = {"floor_strike": 97000.5, **({"price_ranges": [{"start": "0.0000", "end": "1.0000", "step": "0.0100"}]} if price_grid else {})}
        self.assembly = self.error = None

    def timeline(self, begin_s: int) -> pump.SteadyClock:
        """The world's clock: real time, counted from `begin_s`."""
        shift = begin_s * NS - time.time_ns()
        return pump.SteadyClock(wall_ns=lambda: time.time_ns() + shift)

    # the exchange client's reads
    def ws_headers(self):
        self.headers += 1
        return {"KALSHI-ACCESS-KEY": "key-id", "KALSHI-ACCESS-TIMESTAMP": str(self.headers), "KALSHI-ACCESS-SIGNATURE": "sig"}

    def markets_text(self, query, *, control_ledger=None):
        permissions.shown(control_ledger)                                    # what opened the gate just now comes with every call
        self.listings.append(dict(query))
        if query["series_ticker"] == "KXBTC15M":
            return listing((BTC, jan(15), jan(15, 15), self.more))
        return json.dumps({"markets": [{"ticker": f"KXBTCD-27JAN0516-T{k}", "event_ticker": "KXBTCD-27JAN0516", "floor_strike": k,
                                        "open_time": iso(jan(15)), "close_time": iso(jan(16))} for k in range(96000, 98001, 250)], "cursor": ""})

    def candles_text(self, tickers, start_ts, end_ts, *, control_ledger=None):
        permissions.shown(control_ledger)
        self.candles.append((list(tickers), start_ts, end_ts))
        return json.dumps({"markets": [{"market_ticker": t, "candlesticks": [
            {"end_period_ts": e, "yes_bid": {"close_dollars": "0.4000"}, "yes_ask": {"close_dollars": "0.5000"}, "price": {"close_dollars": None}, "volume_fp": "0.00"}
            for e in range(-(-start_ts // 60) * 60, end_ts + 1, 60)]} for t in tickers]})

    # the transports
    def connect(self, host, path, headers=None):
        ws = FakeWs(self, host, path, headers or {})
        self.sockets.append(ws)
        return ws

    def get(self, host, path, timeout):
        self.gets.append((host, path))
        a = int(datetime.fromisoformat(path.split("start=")[1].split("&")[0].replace("Z", "+00:00")).timestamp())
        b = int(datetime.fromisoformat(path.split("end=")[1].replace("Z", "+00:00")).timestamp())
        return 200, json.dumps([[t, 96990.0, 97010.0, 97000.0, 97005.0, 2.5] for t in range(a, b + 60, 60)]).encode()

    def run(self, permit, until, *, artifacts, timeout_s=15.0, core=None, **kw):
        halt = threading.Event()

        def watch(a):
            self.assembly = a
            deadline = time.monotonic() + timeout_s

            def loop():
                try:
                    while time.monotonic() < deadline and not until(a):
                        time.sleep(0.05)
                except BaseException as err:  # noqa: BLE001 - shown by the test's own thread, below
                    self.error = err
                finally:
                    halt.set()                                                    # whatever happened to the watcher, the run is stopped
            threading.Thread(target=loop, daemon=True).start()
        status = series.live_run(permit=permit, control_path=self.control, shadow_ledger=self.shadow, artifacts_dir=artifacts, state_dir=self.state,
                                 api=shadow.ReadOnlyApi(self), halt=halt, clock=self.clock, connect=self.connect, get=self.get,
                                 core=core or Approved(), on_ready=watch, **{"fees": None, **kw})
        if self.error is not None:
            raise self.error
        return status


def test_the_live_assembly_attaches_every_guarded_source_and_observes_read_only(tmp_path, monkeypatch):
    monkeypatch.delenv("KT_OFFLINE")                                              # sockets stay forbidden by conftest; the transports are fakes
    monkeypatch.setattr(shadow, "parity_blocker", lambda artifacts_dir, pin: None)      # the parity gate has its own tests; none of it exists in CI
    w = FakeWorld(tmp_path)

    def until(a):
        return (a.run.counts["seconds"] >= 2 and a.run.counts["markets_begun"] == 1 and a.subs["kalshi"].wanted and not a.subs["kalshi"].missing()
                and len(a.subs["kalshi_hourly"].ever["orderbook_delta"]) == 9 and a.backfill.counts["minutes_stored"] > 0)
    status = w.run(permit_for(), until, artifacts=str(tmp_path / "artifacts"))
    assert status["phase"] == "observe" and status["what_this_is"] == series.OBSERVE_NOTE and status["can_send_orders"] is False and status["stopped"] is True
    assert status["pump"]["ended"] == {} and status["counts"]["markets_begun"] == 1 and status["markets_left_unreported"] == [BTC]
    # Five connections: Kalshi twice (the 15-minute series; the hourly ladder), each opened with freshly signed headers, and the three venues.
    hosts = Counter(ws.host for ws in w.sockets)
    assert hosts == {sources.KALSHI_WS_HOST: 2, "ws-feed.exchange.coinbase.com": 1, "ws.kraken.com": 1, "ws.bitstamp.net": 1}
    assert all((ws.headers.get("KALSHI-ACCESS-KEY") == "key-id") == (ws.host == sources.KALSHI_WS_HOST) for ws in w.sockets) and w.headers == 2
    assert all(ws.closed for ws in w.sockets)                                     # stopping the run closes every connection
    assert status["subscriptions"]["kalshi"]["confirmed"] == {"orderbook_delta": [BTC], "trade": [BTC]}
    assert len(status["subscriptions"]["kalshi_hourly"]["confirmed"]["orderbook_delta"]) == 9 and status["hourly_ladder"]["strikes_listed"] == 9
    index = [c for ws in w.sockets for c in ws.sent if c.get("params", {}).get("channels") == ["cfbenchmarks_value"]]
    assert index == [{"id": 1, "cmd": "subscribe", "params": {"channels": ["cfbenchmarks_value"], "index_ids": ["BRTI"]}}]
    # The listings asked for: this series and the ladder's, nothing else, each with the acknowledgment shown.
    assert {q["series_ticker"] for q in w.listings} == {"KXBTC15M", "KXBTCD"} and all(set(q) <= {"series_ticker", "min_close_ts", "max_close_ts", "limit"} for q in w.listings)
    # The candle history: from the second the authorization allows, whole minutes, the venue's public endpoint.
    assert w.gets and all(h == "api.exchange.coinbase.com" and p.startswith("/products/BTC-USD/candles?granularity=60&start=2027-01-05T14:") for h, p in w.gets)
    assert status["spot_record"]["first_minute"] == jan(14, 50) and status["candle_history"]["minutes_stored"] >= 10
    assert status["spot_record"]["from_the_venues_history"] == status["spot_record"]["minutes"] > 0
    with open(os.path.join(w.state, "shadow", "status.json")) as fh:
        assert json.load(fh)["stopped"] is True
    assert not os.path.exists(os.path.join(w.state, "shadow", "paper")) and not glob.glob(os.path.join(w.state, "shadow", "*.jsonl"))
    w.shadow.close()


def test_a_paper_phase_live_run_refuses_before_anything_starts_while_the_options_adapter_is_disabled(tmp_path, monkeypatch):
    """Since Prompt 22 the paper phase attaches its options input (`series.options_inputs`), and refuses to start
    while the adapter is disabled, as in this build: before a folder is made, a process started, or anything connected,
    listed, signed or asked."""
    from kalshi_trading.strategy_a import deribit
    monkeypatch.delenv("KT_OFFLINE")
    monkeypatch.setattr(shadow, "parity_blocker", lambda artifacts_dir, pin: None)
    w = FakeWorld(tmp_path)
    with pytest.raises(deribit.AdapterDisabled, match=r"disabled \(deribit.ENABLED is False\)"):
        w.run(permit_for("paper"), lambda a: True, artifacts=str(tmp_path / "artifacts"), core=Approved(), sim=series.InlineSim(None),
              fees=sr._rehearsal_fees("KXBTC15M"))
    assert (w.sockets, w.gets, w.listings, w.headers, w.candles, w.assembly) == ([], [], [], 0, [], None)
    assert not os.path.exists(os.path.join(w.state, "shadow"))
    w.shadow.close()


def without_options(monkeypatch):
    """As if a paper-phase run could start with no options input attached (it cannot: the test above)."""
    monkeypatch.setattr(series, "options_inputs", lambda *a, **k: None)


def test_a_paper_phase_live_run_has_no_options_source_and_so_its_paper_pilot_stops_and_buys_nothing(tmp_path, monkeypatch):
    """What a paper-phase run would do if it could start with no options input (it cannot: it refuses at its start
    while the adapter is disabled, and `kt shadow arm` refuses before that). The hub asks for the options input,
    nothing attached provides it, and so the market's paper pilot stops at its first second. The fee row here is made
    up for the test."""
    monkeypatch.delenv("KT_OFFLINE")
    monkeypatch.setattr(shadow, "parity_blocker", lambda artifacts_dir, pin: None)
    without_options(monkeypatch)
    w, core, seen = FakeWorld(tmp_path), Approved(), {}

    def until(a):                                                                 # (another thread: plain attributes only, never the ledger)
        e = a.run.live.get(BTC)
        if e is None or e["run"] is None or not e["run"].feed_faults:
            return False
        seen.update(faults=list(e["run"].feed_faults), ledger=e["run"].paper.ledger.path)
        return True
    status = w.run(permit_for("paper"), until, artifacts=str(tmp_path / "artifacts"), core=core, view=lambda market: ApprovedView(market, core),
                   sim=series.InlineSim(core.worker), fees=sr._rehearsal_fees("KXBTC15M"))
    assert status["phase"] == "paper" and status["can_send_orders"] is False and status["counts"]["markets_without_a_paper_pilot"] == 0
    assert seen["faults"][0]["stopped"] == ["paper"] and status["feed"]["ok"] is False
    assert seen["ledger"] == os.path.join(w.state, "shadow", "paper", f"shadow-test-{BTC}-paper.db") and status["markets_left_unreported"] == [BTC]
    # No source of the assembly ever says the options input is current; with every stream heard the hub still refuses.
    hub, now_ms = w.assembly.run.hub, w.clock()
    assert hub.options_required is True and hub.options_ok_ms is None
    hub.last.update({name: now_ms for name in hub.max_silence_ms})
    hub.gap_conn = hub.error_conn = None
    assert hub.status(now_ms).reason.startswith("options input not current")
    led = L.Ledger(seen["ledger"], readonly=True)
    assert led.get_meta("pilot_stopped") == "fault" and led.fills() == [] and led.halted().startswith("feed_unhealthy")      # stopped for good; nothing bought
    led.close()
    w.shadow.close()


def test_a_listing_without_a_price_grid_gives_no_paper_pilot_and_says_why(tmp_path, monkeypatch):
    monkeypatch.delenv("KT_OFFLINE")
    monkeypatch.setattr(shadow, "parity_blocker", lambda artifacts_dir, pin: None)
    without_options(monkeypatch)
    w, core, seen = FakeWorld(tmp_path, price_grid=False), Approved(), {}

    def until(a):
        e = a.run.live.get(BTC)
        if e is None:
            return False
        seen.update(note=e["note"], run=e["run"])
        return True
    status = w.run(permit_for("paper"), until, artifacts=str(tmp_path / "artifacts"), core=core, view=lambda market: ApprovedView(market, core),
                   sim=series.InlineSim(core.worker), fees=sr._rehearsal_fees("KXBTC15M"))
    assert seen == {"note": "no paper pilot: ValueError: the listing gives no price grid for this market", "run": None}
    assert status["counts"]["markets_without_a_paper_pilot"] == 1 and not os.path.exists(os.path.join(w.state, "shadow", "paper"))
    assert series.ticks_from_listing({"price_ranges": [{"start": "0.0000", "end": "1.0000", "step": "0.0100"}]}).is_on_tick(D("0.55"))
    assert series.ticks_from_listing({"price_ranges": None}) is None and series.ticks_from_listing({}) is None
    w.shadow.close()


def test_the_live_assembly_refuses_before_any_transport_while_sealed_offline_or_out_of_its_window(tmp_path, monkeypatch):
    art = str(tmp_path / "artifacts")
    w = FakeWorld(tmp_path)
    with pytest.raises(shadow.ShadowBlocked, match="parity is not verified"):
        w.run(permit_for(), lambda a: True, artifacts=art)                        # no artifacts, no verified parity, no run
    monkeypatch.setattr(shadow, "parity_blocker", lambda artifacts_dir, pin: None)
    sealed = FakeWorld(tmp_path / "sealed", released=False)
    with pytest.raises(guards.NotReleased):
        sealed.run(permit_for(), lambda a: True, artifacts=art)
    with pytest.raises(shadow.ShadowBlocked, match="window is over"):
        w.run(permit_for(end_s=jan(15)), lambda a: True, artifacts=art)
    with pytest.raises(shadow.ShadowBlocked, match="approved Strategy A"):
        w.run(permit_for(), lambda a: True, artifacts=art, core=standin.ScriptedCore())
    from kalshi_trading.strategy_a import deribit
    with pytest.raises(deribit.AdapterDisabled):                                  # a paper authorization: refused first for its options input
        w.run(permit_for("paper"), lambda a: True, artifacts=art, sim=series.InlineSim(None))
    without_options(monkeypatch)
    with pytest.raises(ValueError, match="the paper phase needs"):                # a paper authorization without a fee book: nothing is built
        w.run(permit_for("paper"), lambda a: True, artifacts=art, sim=series.InlineSim(None))
    # KT_OFFLINE=1 (as in every test and in CI): the run can be built, and every one of its nine sources refuses.
    status = w.run(permit_for(), lambda a: len(a.pump.ended) == 9, artifacts=art)
    assert sorted(status["pump"]["ended"]) == ["bitstamp", "coinbase", "coinbase_candles", "kalshi", "kalshi_hourly", "kalshi_hourly_candles", "kalshi_hourly_rest",
                                               "kalshi_rest", "kraken"]
    assert all("KT_OFFLINE=1" in why for why in status["pump"]["ended"].values()) and status["feed"]["ok"] is False
    for world in (sealed, w):
        assert world.sockets == [] and world.listings == [] and world.gets == [] and world.candles == []     # nothing was opened, asked or fetched
        world.shadow.close()


# ------------------------------------------------------------------------------------------ the approved Strategy A (private)
@private
def test_private_one_strategy_process_runs_both_markets_of_the_handoffs_scenario_to_the_handoffs_own_ledger(tmp_path):
    art = os.path.join(ROOT, "artifacts")
    out = sr.rehearse(art, str(tmp_path / "state"), repo_root=ROOT)
    assert out["problems"] == [] and "SYNTHETIC" in out["label"] and out["model_pin"].startswith("strategy-a-v1 outer=43df7dbed5b592de")
    assert out["markets_in_the_handoffs_scenario"] == ["SYN15M-A", "SYN15M-B"] == [m["ticker"] for m in out["markets"]]
    # Decision for decision and order for order, the run over the series is the handoff's own expected output.
    want = {"SYN15M-A": 192, "SYN15M-B": 134}
    for ticker, c in out["against_the_handoff"].items():
        assert c["result"] == "PASS" and c["seconds_compared"] == 900 == c["seconds_identical"] and c["earliest_different_decision"] is None
        assert c["orders_in_the_handoffs_ledger"] == want[ticker] == c["orders_in_the_runs_frozen_ledger"] == c["orders_identical"] and c["earliest_different_order"] is None
    with open(glob.glob(os.path.join(art, "strategy-a-*", "fixtures", "scenario", "expected.json"))[0]) as fh:
        totals = json.load(fh)["ledgers"][sr.PRIMARY]["totals"]
    assert D(out["paper"]["frozen_pnl"]) == D(str(totals["net_dollars_direct_member"])) and out["paper"]["frozen_orders"] == totals["orders"] == 326
    for m in out["markets"]:
        assert m["result"] == "yes" and m["paper_stopped"] == "cap" and m["feed_faults"] == [] and m["inputs"]["seconds_with_a_row"] == 898
        assert m["paper_vs_frozen_on_the_same_orders"]["first_difference"] is None and m["safeguard_blocks"] == 0
    assert out["pump"]["reconnections"] == {"coinbase": 1} and out["pump"]["late_handoffs"] == 0 and out["strategy_process"]["fault"] is None
    # The frozen contract check, asked of the strategy process: the listed strike and settlement value equal the ones computed from the index.
    cc = out["contract_check"]
    assert cc["markets"] == 2 and cc["strike_equal"] == cc["strike_listed_and_computed"] == 1 and cc["expiration_equal"] == cc["expiration_listed_and_computed"] == 1
    assert cc["result_as_rule"] == cc["result_checked"] == 2


@private
def test_private_the_observe_phase_with_the_approved_strategy_records_inputs_only(tmp_path):
    out = sr.rehearse(os.path.join(ROOT, "artifacts"), str(tmp_path / "state"), repo_root=ROOT, phase="observe")
    assert out["problems"] == [] and "paper" not in out and "against_the_handoff" not in out and not os.path.exists(tmp_path / "state")
    a, b = out["markets"]
    assert a["inputs"]["seconds_with_a_row"] == 898 == a["inputs"]["seconds_with_a_value"] and a["inputs"]["seconds_the_value_fell_back_to_realized_variance"] == 300
    assert b["inputs"]["seconds_with_a_value"] == 888 and b["inputs"]["why_no_value"] == {"no value: a trailing window holds a missing minute, or the inputs are not finite": 10}
    assert all("orders_decided_by_the_rule" not in m and "pilot_pnl" not in m and m["what_this_is"] == series.OBSERVE_NOTE for m in (a, b))
