"""Which markets may count toward the eight observed and the eight paper markets (owner, Prompt 26).

THE REPRODUCTION comes first: three records, written field for field as the build at f509680 writes them, which that
build's gates accept and which must not count.

  1. Eight paper markets in which the model had NO VALUE in any second. `pilot_live._market_faults` asked only for an
     "eligible" second, a healthy feed and a frozen-ledger sentence that did not begin with "unavailable".
  2. Eight paper markets whose frozen ledger is a list of orders that ALL met a book the frozen code could not read.
     The run wrote "776 orders through the frozen one-second code" for them, every one with a zero fill, and the gate
     read the sentence.
  3. The same hole one gate earlier: eight OBSERVED markets with no value in any second make every input of the paper
     phase "shown whole" (`pilot_live.observed_inputs` asked only for a row).

Invented records; no market data, no strategy process, no network.
"""
from __future__ import annotations

import os
from decimal import Decimal as D

import pytest

import qkit
import test_paper_readiness as pr
import test_pilot_live as tp
import test_sender as tsd
from test_sender import gates  # noqa: F401 - a fixture

from kalshi_trading import guards, measure, qualify
from kalshi_trading.modes import pilot, pilot_live, prodcheck, sender, series, shadow, standin
from kalshi_trading.modes import series_rehearsal as sr
from kalshi_trading.money import TickTable

BASE_ACCEPTS = lambda f: f      # at 20dff90 these three were xfail(strict): that build accepted the records. The marks went with the fix.
NOW = tp.jan(15)


def paper_as_f509680_wrote_it(i: int, close_s: int, *, valued: int, orders: int, frozen_filled: int) -> dict:
    """One paper-phase market report with the fields, names and sentences of the build at f509680
    (`series.SeriesRun._report`, `Watch.report`): 898 seconds with a row and "eligible", `valued` of them with a model
    value, `orders` decided by the rule and handed to the frozen code, `frozen_filled` of them filled there."""
    open_s = close_s - 900
    cause = {"decisions": orders, "in_the_frozen_ledger": orders, "filled_in_the_frozen_ledger": frozen_filled, "frozen_pnl": "0", "pilot_pnl": "0",
             "frozen_minus_pilot": "0"}
    return {"run_id": "shadow-x", "ticker": f"KXBTC15M-T{i:02d}", "phase": "paper", "open_ts": open_s * 1000, "close_ts": close_s * 1000,
            "first_listed_s": open_s - 300, "first_listed_after_its_open": False, "note": None, "result": "yes", "result_known": True,
            "result_seen_s_after_close": 20, "listed": {"floor_strike": "90000", "expiration_value": "90010", "status": "finalized"},
            "inputs": {"seconds": 900, "seconds_with_a_row": 898, "eligible_seconds": 898, "seconds_with_a_book_mid": 898, "seconds_with_a_value": valued,
                       "seconds_the_value_fell_back_to_realized_variance": 0, "seconds_with_a_ladder_value": 898, "seconds_with_flow": 898,
                       "seconds_the_feed_was_unhealthy": 0, "seconds_the_ladder_read_was_judged": 840, "seconds_the_ladder_read_was_whole": 840,
                       "seconds_the_options_input_was_judged": 900, "seconds_the_options_input_was_current": 900, "seen_from_open": True,
                       "why_no_value": {} if valued == 898 else {"no value: a trailing window holds a missing minute, or the inputs are not finite": 898 - valued},
                       "why_unhealthy": {}, "kalshi_reconnections_in_market": 0, "kalshi_hole_in_market": False, "look_backs": tp.covered(open_s)},
            "model_pin": "pin", "seconds_decided": 900, "orders_decided_by_the_rule": orders,
            "skips_by_reason": {"no row: the market is not open at this second or was not listed": 2, **({"no value": 898 - orders} if orders < 898 else {})},
            "safeguard_blocks": 0, "safeguard_blocks_by_reason": {}, "safeguard_blocks_by_kind": {},
            "frozen_minus_pilot_by_cause": {"blocked: pilot_stopped:cap": cause} if orders else {},
            "feed_faults": [], "connection_break_in_market": None, "handoff": None, "unhealthy_seconds_in_market": 0,
            "frozen_ledger": f"{orders} orders through the frozen one-second code",            # the sentence that build's gate read
            "paper_vs_frozen_on_the_same_orders": {"first_difference": None, "identical_fill_and_price": 0, "orders_given_to_both": 0},
            "paper_stopped": "cap" if orders else None,
            "frozen": {"contracts": str(frozen_filled), "net_pnl": "0", "opportunities": orders, "pnl_per_contract": None, "pnl_per_opportunity": "0" if orders else None},
            "pilot": {"contracts": "0", "net_pnl": "0", "opportunities": orders, "pnl_per_contract": None, "pnl_per_opportunity": "0" if orders else None},
            "frozen_pnl": "0", "pilot_pnl": "0", "cap_effect": "0", "paper_ledger": "/invented/paper.db", "disclaimer": "invented"}


def eight_paper(**kw) -> list:
    return [paper_as_f509680_wrote_it(i, NOW - 900 * (7 - i), **kw) for i in range(8)]


@BASE_ACCEPTS
def test_reproduction_eight_paper_markets_in_which_the_model_had_no_value_do_not_open_the_pilots_shadow_gate(tmp_path):
    state = str(tmp_path)
    tp.shadow_record(state, eight_paper(valued=0, orders=0, frozen_filled=0))          # not one second of the eight markets was valued
    ev = pilot_live.shadow_evidence(state, NOW + 600)
    assert ev["healthy"] is False and ev["feed_status"] is None, ev["blockers"]
    assert ev["blockers"]


@BASE_ACCEPTS
def test_reproduction_eight_reports_whose_frozen_orders_all_met_an_unreadable_book_do_not_open_the_pilots_shadow_gate(tmp_path):
    state = str(tmp_path)
    tp.shadow_record(state, eight_paper(valued=898, orders=776, frozen_filled=0))      # 776 orders "through the frozen code", none of them judged
    ev = pilot_live.shadow_evidence(state, NOW + 600)
    assert ev["healthy"] is False and ev["feed_status"] is None, ev["blockers"]
    assert ev["blockers"]


def observed_as_f509680_wrote_it(i: int, close_s: int, *, valued: int) -> dict:
    """One observe-phase market report with the fields of the build at f509680 (`Watch.report`): 898 seconds with a
    row, `valued` of them with a model value."""
    open_s = close_s - 900
    return {"run_id": "obs-1", "ticker": f"KXBTC15M-27JAN10-{i:02d}", "phase": "observe", "open_ts": open_s * 1000, "close_ts": close_s * 1000,
            "first_listed_s": open_s - 300, "first_listed_after_its_open": False, "note": None, "result": "yes", "result_known": True,
            "result_seen_s_after_close": 20, "listed": {"floor_strike": "90000", "expiration_value": "90010", "status": "finalized"},
            "inputs": {"seconds": 900, "seconds_with_a_row": 898, "eligible_seconds": 898, "seconds_with_a_book_mid": 898, "seconds_with_a_value": valued,
                       "seconds_the_value_fell_back_to_realized_variance": 0, "seconds_with_a_ladder_value": 898, "seconds_with_flow": 898,
                       "seconds_the_feed_was_unhealthy": 0, "seconds_the_ladder_read_was_judged": 840, "seconds_the_ladder_read_was_whole": 840,
                       "seconds_the_options_input_was_judged": 900, "seconds_the_options_input_was_current": 0, "seen_from_open": True,
                       "why_no_value": {"no spot minutes received": 898 - valued} if valued < 898 else {}, "why_unhealthy": {},
                       "kalshi_reconnections_in_market": 0, "kalshi_hole_in_market": False, "look_backs": tp.covered(open_s)},
            "what_this_is": "OBSERVATION ONLY"}


@BASE_ACCEPTS
def test_reproduction_eight_observed_markets_in_which_the_model_had_no_value_do_not_make_the_paper_phases_inputs_ready(tmp_path):
    state = str(tmp_path)
    pr.on_record(state, [observed_as_f509680_wrote_it(i, pr.LAST_CLOSE - 900 * (7 - i), valued=0) for i in range(8)])
    fs = pilot_live.observed_inputs(state, pr.NOW)
    shown = {name: ok for name, (ok, _) in fs.items() if name not in ("options", "warmup")}
    assert shown and not any(shown.values()), shown


# =========================================================================================== the launch criteria
# What follows is the fix: `qualify.py`, the one judge every consumer asks. The evidence in these reports is made by
# the real builder (`qualify.Coverage`, `qualify.evidence`) from invented seconds (tests/qkit.py): a test says which
# second lacked what, never a count or a verdict.
OPEN = tp.jan(12)                                    # 5 January 2027 12:00:00 UTC: a market from 12:00 to 12:15
MIDNIGHT = tp.jan(0) + 86_400                        # 6 January 2027 00:00:00 UTC
LEFT_OUT = "seconds 898 to 899: after the frozen rule's last decision second (897)"


def report(phase: str = "paper", open_s: int = OPEN, **lacking) -> dict:
    m = {"ticker": "KXBTC15M-Q", "phase": phase, "open_ts": open_s * 1000, "close_ts": (open_s + 900) * 1000}
    return qkit.qualified(m, **lacking)


def parts(m: dict, phase: str) -> list:
    return [part for part, _ in qualify.judge(m, phase)]


# ------------------------------------------------------------------------------------------ the denominator
def test_the_denominator_is_fixed_from_the_markets_own_times_before_any_second_is_decided():
    m = {"open_ts": OPEN * 1000, "close_ts": (OPEN + 900) * 1000}
    assert qualify.schedule(m) == {"unit": "seconds of the market", "market_seconds": 900, "first_second": 0, "last_second": 897, "expected": 898,
                                   "left_out": {LEFT_OUT: 2}}
    cov = qualify.Coverage(m)                        # nothing decided yet: the 898 are already there, and none is covered
    rep = cov.report()
    assert rep["schedule"]["expected"] == 898 == rep["model"]["expected"] == rep["options"]["expected"]
    assert (rep["model"]["decided_by_this_run"], rep["model"]["covered"]) == (0, 0)
    assert rep["model"]["not_covered"] == {"the second was never decided by this run (it began late, stopped, or skipped it)": 898}
    # a second outside the schedule adds nothing, and a second handed in twice counts once
    for second in (OPEN - 1, OPEN + 898, OPEN + 899, OPEN + 900):
        cov.on_second(second, qkit.row(second), 12, qkit.Judged())
    cov.on_second(OPEN + 5, qkit.row(OPEN + 5, value=None), 12, qkit.Judged())          # no value the first time
    cov.on_second(OPEN + 5, qkit.row(OPEN + 5), 12, qkit.Judged())                      # a second answer for the same second is not taken
    rep = cov.report()
    assert (rep["model"]["decided_by_this_run"], rep["model"]["with_a_finite_value"], rep["model"]["covered"]) == (1, 0, 0)
    # a market with no life has no scheduled second: nothing can be established, and it does not count
    none = report(open_s=OPEN)
    none["close_ts"] = none["open_ts"]
    assert qualify.faults(none, "paper") == ["the frozen rule schedules no second of this market: nothing can be established"]


def test_a_market_with_nothing_lacking_counts_in_both_phases_whether_or_not_the_rule_decided_an_order():
    for phase in ("observe", "paper"):
        quiet = report(phase)                        # the rule abstained in every second: no order, no fill, no profit
        assert qualify.faults(quiet, phase) == []
        q = quiet["qualification"]
        assert q["rules"] == qualify.RULES and "no permission to trade" in q["what_this_is"]
        assert q["schedule"]["expected"] == 898 and q["schedule"]["left_out"] == {LEFT_OUT: 2}
        assert q["model"] == {"unit": "scheduled seconds", "expected": 898, "decided_by_this_run": 898, "with_a_row": 898, "with_a_finite_value": 898,
                              "on_time": 898, "on_a_whole_history": 898, "covered": 898, "took_the_realized_value": 0, "on_time_means_ms": 300,
                              "not_covered": {}, "first_not_covered": None}
        assert q["history"]["minutes_needed_at_open"] == 63 * 1440 + 1 + 12 * 60 == q["history"]["at_open"]["minutes_held"]
        assert q["options"] == {"unit": "scheduled seconds", "expected": 898, "current": 898, "first_not_current": None}
        assert (q["frozen_book"]["seconds"], q["frozen_book"]["readable"], q["frozen_book"]["unavailable"], q["frozen_book"]["closed"]) == (898, 898, 0, 0)
        assert ("frozen_orders" in q) is (phase == "paper")
    assert quiet["qualification"]["frozen_orders"] == {"unit": "orders given to the frozen one-second code", "attempted": 0, "readable": 0, "filled": 0,
                                                       "partial": 0, "readable_no_fill": 0, "unavailable": 0, "closed": 0, "accepted_unavailable": 0}
    assert quiet["qualification"]["decisions"]["abstained"] == 898 and quiet["qualification"]["decisions"]["with_a_side"] == 0
    # orders the frozen code could read count whatever came of them: a fill, a partial fill, and a readable book that held nothing at the limit
    busy = report(orders={60: ("yes", "filled"), 61: ("no", "missed"), 62: ("yes", "partial")})
    assert qualify.faults(busy, "paper") == [] == qualify.faults(busy, "observe")       # a paper report holds all an observed one does
    assert busy["qualification"]["frozen_orders"] == {"unit": "orders given to the frozen one-second code", "attempted": 3, "readable": 3, "filled": 1,
                                                      "partial": 1, "readable_no_fill": 1, "unavailable": 0, "closed": 0, "accepted_unavailable": 0}
    # exactly 300 ms is on time; the two seconds after the rule's last decision second are not asked anything
    assert qualify.faults(report(late={s: 300 for s in range(898)}), "paper") == []
    assert qualify.faults(report(no_row={898, 899}, not_decided=(), no_value=(), late={898: 5000, 899: 5000}), "paper") == []
    # the realized-variance value the frozen rule takes "without notice" counts when it is finite and the options input current; it is reported
    took = report(realized=range(100, 130))
    assert qualify.faults(took, "paper") == [] and took["qualification"]["model"]["took_the_realized_value"] == 30


MODEL_DEFECTS = {
    "no value in any second": (dict(no_value=range(900)), 0, "no finite value in [0, 1]"),
    "one second without a value": (dict(no_value={500}), 897, "no finite value in [0, 1]"),
    "one value that is not a number (NaN)": (dict(value_of={500: float("nan")}), 897, "no finite value in [0, 1]"),
    "one infinite value": (dict(value_of={500: float("inf")}), 897, "no finite value in [0, 1]"),
    "one value above 1": (dict(value_of={500: 1.0000001}), 897, "no finite value in [0, 1]"),
    "one value below 0": (dict(value_of={500: -0.01}), 897, "no finite value in [0, 1]"),
    "one value given as text": (dict(value_of={500: "0.5"}), 897, "no finite value in [0, 1]"),
    "one value given as a truth value": (dict(value_of={500: True}), 897, "no finite value in [0, 1]"),
    "one second decided 301 ms after it": (dict(late={500: 301}), 897, "decided more than 300 ms after its second"),
    "one second whose lateness is not known": (dict(late={500: None}), 897, "decided more than 300 ms after its second"),
    "one second without a row": (dict(no_row={500}), 897, "no row from the strategy process"),
    "one second the run never decided": (dict(not_decided={500}), 897, "the second was never decided by this run"),
    "a run that began 40 seconds into the market": (dict(not_decided=range(40)), 858, "the second was never decided by this run"),
    "a worker that stopped for the last minute": (dict(not_decided=range(838, 900)), 838, "the second was never decided by this run"),
    "the last scheduled second alone": (dict(no_value={897}), 897, "no finite value in [0, 1]"),
    "one second on a history a minute short": (dict(history_short={500: 1}), 897, "the spot history the value was computed on was not whole"),
}


@pytest.mark.parametrize("name", list(MODEL_DEFECTS))
def test_every_second_the_frozen_rule_schedules_needs_a_valid_finite_on_time_value_and_nothing_shrinks_the_denominator(name):
    lacking, covered, why = MODEL_DEFECTS[name]
    for phase in ("observe", "paper"):
        m = report(phase, **lacking)
        q = m["qualification"]
        assert q["schedule"]["expected"] == 898 == q["model"]["expected"], name                 # the denominator is what it was
        assert q["model"]["covered"] == covered and why in q["model"]["first_not_covered"]["why"], name
        found = qualify.judge(m, phase)
        assert found and found[0][0] == "model", name
        assert f"in {covered} of the 898 seconds the frozen rule schedules" in found[0][1] and why in found[0][1], name


# ------------------------------------------------------------------------------------------ the 63-day history
def test_the_history_must_be_whole_at_the_open_and_at_every_later_second_minute_by_minute():
    need = 63 * 1440 + 1 + 12 * 60                   # 63 whole UTC days, the minute before them, and the day's 720 minutes before 12:00
    short_at_open = report(history_short={0: 1})
    assert parts(short_at_open, "paper") == ["model", "history"] == parts(report("observe", history_short={0: 1}), "observe")
    said = dict(qualify.judge(short_at_open, "paper"))["history"]
    assert f"the spot history was not whole at the market's open: {need - 1} of the {need} minutes" in said
    assert short_at_open["qualification"]["history"]["at_open"] == {"minutes_needed": need, "minutes_held": need - 1, "first_minute_missing_s": OPEN - 86_400}
    # whole at the open and a minute short later (a minute of the day that never came): the value of that second does not count
    later = report(history_short={s: 1 for s in range(420, 480)})
    assert parts(later, "paper") == ["model"] and later["qualification"]["model"]["covered"] == 838
    assert later["qualification"]["history"]["first_not_whole"]["second"] == 420
    # a count of rows is not the test: as many minutes as needed but not the needed ones is what the strategy process reports as
    # fewer held (its own minute-by-minute check, `chain._history_held`); and "more held than needed" is not whole either
    cov = qualify.Coverage(short_at_open)
    for sec in range(900):
        row = dict(qkit.row(OPEN + sec), history_minutes_held=qkit.minutes_needed(OPEN + sec) + 5)
        cov.on_second(OPEN + sec, row, 12, qkit.Judged())
    assert cov.report()["model"]["on_a_whole_history"] == 0
    # the first second undecided, or decided without a row: the history at the open is not on record
    for lacking in (dict(not_decided={0}), dict(no_row={0})):
        assert "history" in parts(report(**lacking), "paper")
        assert "is not on record" in dict(qualify.judge(report(**lacking), "paper"))["history"]


def test_across_utc_midnight_the_minutes_the_clock_reads_are_those_of_each_second_s_own_day():
    last_of_the_day, first_of_the_day = report(open_s=MIDNIGHT - 900), report(open_s=MIDNIGHT)       # 23:45 to 00:00, and 00:00 to 00:15
    assert qualify.faults(last_of_the_day, "paper") == [] == qualify.faults(first_of_the_day, "paper")
    assert last_of_the_day["qualification"]["history"]["minutes_needed_at_open"] == 63 * 1440 + 1 + 1425
    assert first_of_the_day["qualification"]["history"]["minutes_needed_at_open"] == 63 * 1440 + 1          # the window moved on a day: the day has no minute yet
    assert qkit.minutes_needed(MIDNIGHT - 3) == 63 * 1440 + 1 + 1439 and qkit.minutes_needed(MIDNIGHT) == 63 * 1440 + 1
    # the market that opens at midnight judged with the count of the day before (a row that says the old day's window) is at odds with itself
    stale = report(open_s=MIDNIGHT)
    stale["qualification"]["history"]["at_open"]["minutes_needed"] += 1440
    assert qualify.faults(stale, "paper") == ["its history evidence does not agree with the market's open (the minutes the clock reads there): "
                                              "inconsistent, it does not count"]


# ------------------------------------------------------------------------------------------ the options input
def test_the_options_input_must_be_current_in_every_scheduled_second_of_an_observed_and_of_a_paper_market():
    why = "options: the newest trade of the chain is 3700 s old"
    for phase in ("observe", "paper"):
        m = report(phase, options_off={500: why})
        assert parts(m, phase) == ["options"]
        said = qualify.faults(m, phase)[0]
        assert said == f"the options input was current in 897 of the 898 scheduled seconds; first at second 500: {why}"
        # shown apart by a caller that lists one input at a time, and left out by one that lists the others
        assert qualify.faults(m, phase, only=("options",)) == [said] and qualify.faults(m, phase, without=("options",)) == []
        never = report(phase, options_never_judged=True)
        assert qualify.faults(never, phase) == ["the options input was current in 0 of the 898 scheduled seconds; first at second 0: "
                                                "the options input was not judged"]


# ------------------------------------------------------------------------------------------ the book, as the frozen reader reads it
def test_the_frozen_fill_code_must_be_able_to_read_the_book_at_every_scheduled_second_with_or_without_an_order():
    for phase in ("observe", "paper"):
        # a stream the frozen tape could not use at all (no snapshot it could find, changes without the exchange's stamp): no order is needed to see it
        blind = report(phase, unreadable={s: "unavailable" for s in range(898)},
                       tape={"snapshots": 0, "changes": 1800, "changes_applied": 0, "changes_without_a_stamp": 1800})
        assert parts(blind, phase) == ["book"]
        assert qualify.faults(blind, phase) == [
            "the frozen fill code could read the book at 0 of the 898 scheduled seconds (898 unavailable, 0 closed); first at second 0: unavailable; "
            "the frozen tape counted 0 snapshot(s), 1800 change(s) without the exchange's stamp, 0 numbering gap(s), 0 reconnection(s)"]
        one = report(phase, unreadable={700: "unavailable"})
        assert parts(one, phase) == ["book"] and "at 897 of the 898 scheduled seconds (1 unavailable, 0 closed); first at second 700" in qualify.faults(one, phase)[0]
        shut = report(phase, unreadable={s: "closed" for s in range(890, 898)})
        assert parts(shut, phase) == ["book"] and "(0 unavailable, 8 closed); first at second 890: closed" in qualify.faults(shut, phase)[0]
        # no word of the frozen reader at all: a stand-in or an older wrapper (no book states), a reader that was never run, one that failed
        assert "gave no book states" in dict(qualify.judge(report(phase, book=False), phase))["book"]
        assert "the frozen reader was not run on this market" in dict(qualify.judge(report(phase, frozen=None), phase))["book"]
        assert "RuntimeError: the recorded stream was lost" in dict(qualify.judge(report(phase, frozen=RuntimeError("the recorded stream was lost")), phase))["book"]
    assert parts(report(frozen=None), "paper") == ["book", "orders"] == parts(report(frozen=RuntimeError("x")), "paper")
    assert dict(qualify.judge(report(frozen=None), "paper"))["orders"] == "no frozen ledger: there is no frozen ledger for this market"


def test_the_frozen_readers_word_counts_only_when_the_text_it_was_handed_is_shown_to_be_the_text_received():
    """Every scheduled second readable is not enough: the strategy process's digest of the text that ARRIVED there
    must equal the engine's digest of what it received (`client.text_digest`, compared in `frozen_simulation`)."""
    for phase in ("observe", "paper"):
        assert report(phase)["qualification"]["frozen_book"]["text"] == {"messages": 2000, "same_as_received": True}
        assert qualify.faults(report(phase), phase) == []
        differs = report(phase, text={"messages": 2000, "same_as_received": False})
        assert parts(differs, phase) == ["book"]
        assert qualify.faults(differs, phase) == ["the text the frozen reader was handed is not shown to be the text this engine received (the digests "
                                                  "differ, 2000 messages): its reading of the book does not count"]
        silent = report(phase, text={"messages": 2000, "same_as_received": None})            # a strategy process that gave no digest
        assert parts(silent, phase) == ["book"] and "the strategy process gave no digest of it" in qualify.faults(silent, phase)[0]
        # no account of the text at all, or one that is not an account: a fault of the evidence, never a pass
        for text in (None, {}, {"messages": "2000", "same_as_received": True}, {"messages": 2000, "same_as_received": "yes"},
                     {"messages": 2000, "same_as_received": 1}):
            assert parts(report(phase, text=text), phase) == ["evidence"], text


# ------------------------------------------------------------------------------------------ the frozen orders (paper)
def test_no_frozen_order_may_have_met_an_unreadable_book_and_a_readable_order_that_filled_nothing_is_a_miss():
    one = report(orders={60: ("yes", "filled"), 61: ("yes", "unavailable"), 62: ("yes", "missed")})
    assert parts(one, "paper") == ["orders"] and qualify.UNREADABLE_FROZEN_ORDERS_ACCEPTED == 0
    assert qualify.faults(one, "paper") == ["1 of the 3 orders given to the frozen one-second code met a book it could not read (1 unavailable, 0 closed; "
                                            "accepted: 0): their outcome is unknown, not a miss"]
    assert one["qualification"]["frozen_orders"] == {"unit": "orders given to the frozen one-second code", "attempted": 3, "readable": 2, "filled": 1,
                                                     "partial": 0, "readable_no_fill": 1, "unavailable": 1, "closed": 0, "accepted_unavailable": 0}
    # the record of the reproduction, as this build writes it: 776 orders, every one met with an unreadable book
    every = report(orders={s: ("yes", "unavailable") for s in range(60, 836)}, unreadable={s: "unavailable" for s in range(898)})
    assert parts(every, "paper") == ["book", "orders"]
    assert "776 of the 776 orders given to the frozen one-second code met a book it could not read" in qualify.faults(every, "paper")[1]
    assert "1 of the 1 orders" in qualify.faults(report(orders={890: ("no", "closed")}), "paper")[0]
    # orders the frozen code could read, none of which filled: a quiet book, and the market counts
    assert qualify.faults(report(orders={s: ("no", "missed") for s in range(60, 80)}), "paper") == []
    # the observe criteria ask nothing about orders, and an observed market's report holds none
    assert "frozen_orders" not in report("observe")["qualification"]


# ------------------------------------------------------------------------------------------ evidence that is missing, foreign or at odds with itself
def _tamper(path: tuple, value, phase: str = "paper", **lacking) -> dict:
    m = report(phase, **lacking)
    at = m["qualification"]
    for key in path[:-1]:
        at = at[key]
    if value is ...:
        del at[path[-1]]
    else:
        at[path[-1]] = value
    return m


NOT_EVIDENCE = {
    "the tally of scheduled seconds made smaller": (("schedule", "expected"), 10),
    "the last scheduled second moved": (("schedule", "last_second"), 600),
    "the model's denominator made smaller": (("model", "expected"), 10),
    "more seconds covered than had a finite value": (("model", "with_a_finite_value"), 0),
    "more seconds with a value than with a row": (("model", "with_a_row"), 100),
    "more rows than seconds decided": (("model", "decided_by_this_run"), 100),
    "a count above the denominator": (("model", "covered"), 899),
    "a negative count": (("model", "on_time"), -1),
    "a count given as text": (("model", "covered"), "898"),
    "a count given as a truth value": (("model", "covered"), True),
    "a count that is missing": (("model", "on_a_whole_history"), ...),
    "the options denominator made smaller": (("options", "expected"), 10),
    "more seconds current than scheduled": (("options", "current"), 900),
    "the options count missing": (("options", "current"), ...),
    "a whole part missing": (("options",), ...),
    "a part that is not a table": (("history",), "whole"),
    "the minutes needed at the open not those of the open": (("history", "minutes_needed_at_open"), 63 * 1440 + 1),
    "the history at the open with another count of minutes needed": (("history", "at_open", "minutes_needed"), 63 * 1440 + 1),
    "the minutes held at the open given as text": (("history", "at_open", "minutes_held"), "all"),
    "book seconds that do not add up": (("frozen_book", "readable"), 800),
    "book seconds not those scheduled": (("frozen_book", "seconds"), 10),
    "a book count missing": (("frozen_book", "closed"), ...),
    "the account of the text handed to the frozen reader missing": (("frozen_book", "text"), ...),
    "the count of texts handed over given as text": (("frozen_book", "text", "messages"), "2000"),
    "the frozen-order tally missing": (("frozen_orders",), ...),
    "the decisions missing": (("decisions",), ...),
    "orders that do not add up to those attempted": (("frozen_orders", "attempted"), 5),
    "readable orders that do not add up": (("frozen_orders", "readable"), 0),
    "an order the tally could not place": (("frozen_orders", "unknown"), 1),
    "orders given to the frozen code not those the rule decided": (("decisions", "orders_given_to_the_frozen_code"), 7),
    "evidence written under other rules": (("rules",), "launch-criteria-0"),
    "evidence without a rules tag": (("rules",), ...),
    "evidence of the observe phase in a paper report": (("phase",), "observe"),
    "evidence of no known phase": (("phase",), "pilot"),
}


@pytest.mark.parametrize("name", list(NOT_EVIDENCE))
def test_evidence_that_is_missing_foreign_malformed_or_at_odds_with_itself_never_counts(name):
    path, value = NOT_EVIDENCE[name]
    m = _tamper(path, value, orders={60: ("yes", "filled"), 61: ("yes", "missed")})
    found = qualify.judge(m, "paper")
    assert found and found[-1][0] == "evidence", (name, found)                 # a fault of the evidence itself, never a pass
    # and no caller that shows one input apart from the others can show it met on such evidence
    for narrowed in (dict(only=("options",)), dict(without=("options",)), dict(only=("book",)), dict(only=("orders",))):
        assert qualify.faults(m, "paper", **narrowed), (name, narrowed)


def test_a_report_without_the_evidence_or_judged_for_another_phase_does_not_count():
    legacy = {"ticker": "KXBTC15M-OLD", "phase": "paper", "open_ts": OPEN * 1000, "close_ts": (OPEN + 900) * 1000,
              "frozen_ledger": "776 orders through the frozen one-second code", "inputs": {"eligible_seconds": 898, "seconds_with_a_value": 898}}
    for phase in ("observe", "paper"):
        assert qualify.faults(legacy, phase) == [qualify.LEGACY] and "does not count" in qualify.LEGACY
    for block in ("counts", ["counts"], 1, True, None):
        assert qualify.faults(dict(legacy, qualification=block), "paper") == [qualify.LEGACY]
    assert qualify.faults(None, "paper") == [qualify.LEGACY] == qualify.faults("a report", "observe")
    # the paper criteria are never met by an observed market (it has no frozen order to show), whatever its evidence
    observed = report("observe")
    assert qualify.faults(observed, "observe") == [] and qualify.faults(observed, "paper") == [
        "its qualification evidence is for the observe phase (report: observe), not paper"]
    assert "not pilot" in qualify.faults(report(), "pilot")[0]                # no such criteria: nothing counts under them
    # a report whose own phase is not its evidence's, or that has lost its times
    assert qualify.faults(dict(report(), phase="observe"), "observe")[0].startswith("its qualification evidence is for the paper phase (report: observe)")
    lost = report()
    del lost["open_ts"]
    assert qualify.faults(lost, "paper") == ["its report has no open and close time: the scheduled seconds cannot be established"]
    assert qualify.summary(None) == qualify.LEGACY and qualify.summary(report()["qualification"]).startswith("scheduled seconds 898: valued on time")


# ------------------------------------------------------------------------------------------ every consumer agrees
DEFECTS = {                                          # what one market of the eight lacked -> the part of the criteria that says so
    "no value in any second": (dict(no_value=range(900)), "model"),
    "one second without a value": (dict(no_value={500}), "model"),
    "one second decided late": (dict(late={500: 301}), "model"),
    "the history a minute short at the open": (dict(history_short={0: 1}), "model"),
    "the history a minute short later": (dict(history_short={500: 1}), "model"),
    "the options input not current for a second": (dict(options_off={500: "stale"}), "options"),
    "the book unreadable by the frozen code": (dict(unreadable={s: "unavailable" for s in range(898)}), "book"),
    "no word of the frozen reader": (dict(book=False), "book"),
    "a frozen order that met an unreadable book": (dict(orders={60: ("yes", "unavailable")}), "orders"),
    "no frozen ledger": (dict(frozen=RuntimeError("lost")), "book"),
}


@pytest.mark.parametrize("name", list(DEFECTS))
def test_the_pilots_shadow_gate_and_the_paper_phases_readiness_give_the_judges_own_reason(tmp_path, monkeypatch, name):
    lacking, part = DEFECTS[name]
    # ---- the pilot's shadow gate: eight paper markets, the last of them lacking something
    state = str(tmp_path / "paper")
    os.makedirs(state)
    rows = tp.eight(NOW, evidence=lacking)
    reasons = qualify.faults(rows[-1], "paper")
    assert reasons and parts(rows[-1], "paper")[0] == part and all(qualify.faults(m, "paper") == [] for m in rows[:-1])
    tp.shadow_record(state, rows)
    ev = pilot_live.shadow_evidence(state, NOW + 200)
    assert ev["healthy"] is False and ev["feed_status"] is None and ev["rules"] == qualify.RULES
    assert all(why in ev["blockers"][0] for why in reasons), ev["blockers"]
    assert [c["counts"] for c in ev["launch_criteria"]] == [True] * 7 + [False]
    # ---- the paper phase's readiness: the same market as an observe run reports it (an order-only defect is no defect there)
    state = str(tmp_path / "observe")
    os.makedirs(state)
    if part == "orders" or name == "no frozen ledger":
        lacking = dict(unreadable={5: "unavailable"})                         # what an observed market can show of a book the frozen code could not read
    seen = [pr.seen(i, pr.LAST_CLOSE - 900 * (7 - i), evidence=lacking if i == 7 else {}, **pr.with_options()) for i in range(8)]
    reasons = qualify.faults(seen[-1], "observe")
    assert reasons
    pr.on_record(state, seen)
    fs = pilot_live.observed_inputs(state, pr.NOW)
    assert fs["options"] == (False, pilot_live.OPTIONS_NOT_OBSERVED)          # THE STOCK BUILD: the options input is never ready, whatever the record
    pr.unblocked(monkeypatch)                        # TEST-ONLY: the adapter enabled and its host unblocked, to see the options input judged at all
    fs = pilot_live.observed_inputs(state, pr.NOW)
    if part == "options":                            # shown on the options input alone, as before: the other inputs were whole
        assert fs["options"][0] is False and reasons[0] in fs["options"][1]
        assert all(ok for k, (ok, _) in fs.items() if k not in ("options", "warmup"))
    else:
        others = {k: v for k, v in fs.items() if k not in ("options", "warmup")}
        assert others and not any(ok for ok, _ in others.values())
        assert all(reasons[0] in why for _, why in others.values())
    # with nothing lacking the same eight open both
    tp.shadow_record(str(tmp_path / "paper"), tp.eight(NOW))
    assert pilot_live.shadow_evidence(str(tmp_path / "paper"), NOW + 200)["healthy"] is True
    pr.on_record(state, [pr.seen(i, pr.LAST_CLOSE - 900 * (7 - i), **pr.with_options()) for i in range(8)])
    assert all(ok for k, (ok, _) in pilot_live.observed_inputs(state, pr.NOW).items() if k != "warmup")


# ------------------------------------------------------------------------------------------ preview, arm, the sender, the displays
def test_the_sender_refuses_at_preview_and_at_arm_what_the_feed_owner_judged_not_to_count_or_judged_under_other_rules(tmp_path, gates, monkeypatch):
    monkeypatch.setattr(guards, "undumpable", lambda: None)                   # the sender runs in this test's own process (see test_sender.py)
    w = tsd.World(tmp_path)
    now = w.clock() // 1000
    n = w.connected
    # the feed owner publishes its own judgement of the eight (pilot_live.shadow_evidence): a market without a readable book does not count
    tp.shadow_record(w.state, tp.eight(now - 60, evidence=dict(unreadable={s: "unavailable" for s in range(898)})))
    w.publish()
    with pytest.raises(pilot.PilotBlocked, match="the frozen fill code could read the book at 0 of the 898 scheduled seconds"):
        w.preview()
    tp.shadow_record(w.state, tp.eight(now - 60))
    w.publish()
    p = w.preview()
    n = w.connected
    # at the arm: the newest evidence says a market's history was a minute short at its open
    tp.shadow_record(w.state, tp.eight(now - 60, evidence=dict(history_short={0: 1})))
    w.publish()
    with pytest.raises(pilot.PilotBlocked, match="the spot history was not whole at the market's open"):
        w.run(p)
    # evidence published by a feed owner of another build (no rules tag, or another): its verdict is not this sender's, whole
    tp.shadow_record(w.state, tp.eight(now - 60))
    for other in (None, "launch-criteria-0"):
        ev = pilot_live.shadow_evidence(w.state, w.clock() // 1000)
        assert ev["healthy"] is True and ev["rules"] == qualify.RULES
        ev["rules"] = other
        if other is None:
            del ev["rules"]                                                    # as the build at f509680 publishes it
        monkeypatch.setattr(pilot_live, "shadow_evidence", lambda state, now_s, _ev=ev: dict(_ev))
        w.publish()
        monkeypatch.undo()
        monkeypatch.setattr(guards, "undumpable", lambda: None)
        monkeypatch.setattr(shadow, "parity_blocker", lambda artifacts_dir, pin: None)
        monkeypatch.setattr(prodcheck, "stage_b_passed", lambda led: True)
        monkeypatch.setattr(prodcheck, "recheck_before_pilot", lambda api, state_dir, *, moment, clock=None: {"verdict": "valid", "stand_in": moment})
        got = sender.evidence(w.state, w.published, w.clock())
        assert got["shadow"]["healthy"] is False and got["gate_kw"]["feed_status"] is None
        assert "judged its markets under other launch criteria" in got["gate_kw"]["shadow_blockers"][0]
        with pytest.raises(pilot.PilotBlocked, match="other launch criteria"):
            w.run(p)
        with pytest.raises(pilot.PilotBlocked, match="other launch criteria"):
            w.preview()
    assert w.connected == n and w.ex.create_calls == 0                        # not one request for any refusal at the arm


# ------------------------------------------------------------------------------------------ the three ledgers: unknown is not zero
def _order(status: str, **kw) -> dict:
    return dict(dict(status=status, side="yes", count="1", limit="0.55", decision_ts=0, filled="0", fee="0", avg_price=None), **kw)


def test_an_order_the_frozen_code_could_not_judge_has_no_figure_and_the_cap_effect_is_only_what_the_caps_blocked():
    win = dict(filled="1", fee="0.0174", avg_price="0.5200")
    keys = [("T", 60_000 + i * 1000, "yes") for i in range(6)]
    frozen = {keys[0]: _order("filled", **win), keys[1]: _order("filled", **win), keys[2]: _order("missed"),
              keys[3]: _order("unavailable"), keys[4]: _order("filled", **win), keys[5]: _order("unavailable")}
    pilot_ledger = {keys[0]: _order("filled", **win),                                     # sent, the same fill
                    keys[1]: _order("blocked", reason="safeguard"),                       # blocked by a safeguard: not the caps
                    keys[2]: _order("missed"),
                    keys[3]: _order("filled", **win),                                     # the pilot filled what the frozen code could not judge
                    keys[4]: _order("blocked", reason="cap"),                             # blocked by the cap, known frozen outcome
                    keys[5]: _order("blocked", reason="pilot_stopped:cap")}               # blocked by the cap, frozen outcome unknown
    assert measure.opp_pnl(frozen[keys[3]], "yes") is None and measure.opp_pnl(frozen[keys[2]], "yes") == 0      # unknown is not a miss
    m = measure.compare(frozen, pilot_ledger, None, {"T": "yes"})
    each = D("1") - D("0.52") - D("0.0174")
    assert m["frozen"]["opportunities"] == 6 and m["frozen"]["opportunities_with_an_unknown_outcome"] == 2
    assert m["frozen"]["net_pnl"] == 3 * each and m["frozen"]["pnl_per_opportunity"] == 3 * each / 4        # over the four whose outcome is known
    assert m["pilot"]["net_pnl"] == 2 * each and m["pilot"]["opportunities_with_an_unknown_outcome"] == 0
    rows = {r["decision_ts"]: r for r in m["rows"]}
    assert rows[keys[3][1]]["frozen_pnl"] is None and rows[keys[3][1]]["frozen_minus_pilot"] is None        # no figure: not "the pilot gained 0.46"
    assert rows[keys[5][1]]["frozen_pnl"] is None and all("cap_effect" not in r for r in m["rows"])
    # the difference from ALL causes, and apart from it what the caps did: one known decision, one unknown that carries no dollars
    assert m["frozen_minus_pilot_total"] == each and "cap_effect_total" not in m
    assert m["cap_effect"] == {"unit": "dollars, at the frozen ledger's fills and fees", "decisions_blocked_by_the_caps": 2,
                               "of_those_with_an_unknown_frozen_outcome": 1, "dollars": each,
                               "covers": "only the blocked decisions whose frozen outcome is known"}
    causes = measure.by_cause(m["rows"], {keys[1]: "decided too long after its second"})
    assert causes["safeguard: decided too long after its second"]["frozen_minus_pilot"] == each                # the safeguard's, not the caps'
    assert causes["sent by the pilot"]["unknown_in_the_frozen_ledger"] == 1 and causes["blocked: pilot_stopped:cap"]["unknown_in_the_frozen_ledger"] == 1
    text = measure.render(m)
    assert "frozen - pilot, all causes:" in text and "cap effect (the 2 decision(s) the caps blocked" in text
    assert "1 of them have an unknown frozen outcome and no figure" in text and "frozen orders with an UNKNOWN outcome" in text
    # without a frozen ledger there is no cap effect to state
    assert measure.cap_effect(None) is None


class Unreadable(standin.StandInSimulator):
    """The scripted stand-in's fill simulation, answering as the frozen code does when it cannot read the book at an
    order's arrival: status "unavailable", nothing filled (reference `execution.run_orders`). TEST ONLY."""

    def request(self, obj, timeout=None):
        out = super().request(obj, timeout)
        for fills in out["fills"].values():
            for f in fills:
                f.update(status="unavailable", got_hundredths=0, cost_micro=0, fee_direct_micro=0)
        return out


def test_a_paper_market_whose_frozen_orders_met_an_unreadable_book_is_reported_as_unknown_and_never_as_a_ledger_of_misses(tmp_path):
    core = standin.ScriptedCore(None)
    core.worker = Unreadable()
    r = sr.Rehearsal(standin.series_scenario(1), core=core, view=lambda market: standin.ScriptedView(market, core), series=standin.SERIES, label="TEST",
                     phase="paper", state_dir=str(tmp_path / "state"), sim=sr.InlineSim(core.worker), fees=sr._rehearsal_fees(standin.SERIES),
                     ticks=TickTable.linear_cent())
    out = r.run_all()
    (m,) = out["markets"]
    # the rule's six orders are on record; the frozen code could judge none of them
    assert m["orders_decided_by_the_rule"] == 6 and m["frozen_available"] is True and m["frozen_orders_with_an_unknown_outcome"] == 6
    assert m["frozen_ledger"] == "6 orders through the frozen one-second code; 6 of them met a book it could not read: outcome UNKNOWN, not a miss"
    assert m["qualification"]["frozen_orders"] == {"unit": "orders given to the frozen one-second code", "attempted": 6, "readable": 0, "filled": 0,
                                                   "partial": 0, "readable_no_fill": 0, "unavailable": 6, "closed": 0, "accepted_unavailable": 0}
    # no frozen figure, no all-cause difference and no cap effect are stated for it: an unknown is not a zero
    assert m["frozen_pnl"] is None and m["frozen_minus_pilot_all_causes"] is None and m["cap_effect"] is None
    assert m["frozen"]["opportunities"] == 6 and m["frozen"]["opportunities_with_an_unknown_outcome"] == 6 and m["frozen"]["pnl_per_opportunity"] is None
    assert D(m["pilot_pnl"]) == D("-0.1647") and m["pilot"]["contracts"] == "6"           # the paper pilot's own record is what it was
    assert m["paper_vs_frozen_on_the_same_orders"] == {"orders_given_to_both": 0, "identical_fill_and_price": 0, "first_difference": None,
                                                       "orders_the_frozen_code_could_not_read": 6}
    assert "6 of the 6 orders given to the frozen one-second code met a book it could not read" in dict(qualify.judge(m, "paper"))["orders"]
    # the rehearsal's own check fails on it, from the structured record
    problems = sr.rehearsal_problems(out, phase="paper")
    assert len(problems) == 1 and "6 of the 6 orders given to the frozen one-second code met a book it could not read" in problems[0]
    assert out["paper"]["frozen_orders_with_an_unknown_outcome"] == 6 and out["paper"]["markets_with_a_frozen_order_of_unknown_outcome"] == 1
    s = series.summarize(out["markets"])
    assert s["paper"]["frozen_orders_with_an_unknown_outcome"] == 6 and s["paper"]["cap_effect"]["markets_where_it_is_not"] == 1
    out["problems"] = problems
    text = sr.render(out)
    assert "frozen orders with an unknown outcome 6" in text and "launch criteria (launch-criteria-1; no permission to trade)" in text
