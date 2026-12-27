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

import json
import os

import pytest

import test_paper_readiness as pr
import test_pilot_live as tp
from kalshi_trading.modes import pilot_live

BASE_ACCEPTS = pytest.mark.xfail(strict=True, reason="REPRODUCTION on f509680: that build's gate accepts this record. The fix follows in the next commit.")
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
