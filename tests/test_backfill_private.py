"""The spot-minute history against the PRIVATE handoff's frozen variance clock. Skipped where the handoff, its approval
or the strategy environment is absent (CI has none of them). Every minute is made up (`modes/backfill_demo.py`); the
frozen code runs without a network, and nothing here opens a connection (conftest forbids it)."""
import glob
import json
import os

import pytest

from kalshi_trading import cli

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ART = os.path.join(ROOT, "artifacts")
HAVE = (bool(glob.glob(os.path.join(ROOT, "artifacts", "IMPORT_RECORD-*.json")))
        and os.path.exists(os.path.join(ROOT, "artifacts", "PARITY_VERIFIED.json"))
        and os.path.exists(os.path.join(ROOT, ".venv-strategy", "bin", "python")))
pytestmark = pytest.mark.skipif(not HAVE, reason="the private handoff, its approval or the strategy environment is not present")


def test_the_frozen_clock_on_the_record_equals_the_frozen_clock_on_the_complete_history(tmp_path, capsys):
    cfg, out = tmp_path / "kt.toml", tmp_path / "demo.json"
    cfg.write_text(f'state_dir = "{tmp_path / "state"}"\nartifacts_dir = "{ART}"\n')
    assert cli.main(["--config", str(cfg), "backfill", "demo", "--out", str(out)]) == 0
    text, rep = capsys.readouterr().out, json.loads(out.read_text())
    fc = rep["frozen_clock"]
    assert rep["result"] == "PASS" and fc["result"] == "PASS" and fc["network_removed_for_the_run"] is True and fc["model_pin"].startswith("strategy-a-v1 outer=")
    assert fc["load_days"] == 64 and fc["tolerance"] == {"absolute": 0.0, "relative": 1e-9} and "made-up minutes" in fc["what_this_is"]
    assert [c["result"] for c in fc["checks"]] == ["PASS"] * 6
    # what a second of each instant's day reads, at six instants across three midnights; an instant at a day's last second covers the day
    assert [x["minutes_compared"] for x in fc["instants"]] == [1, 818, 1440, 121, 1440, 721]
    assert all(x["equal"] and x["whole_days_handed"] == 64 and x["trailing_means_with_a_value"] == x["minutes_compared"] for x in fc["instants"])
    assert max(x["largest_relative_difference"] for x in fc["instants"]) < 1e-9
    assert len(fc["rolling"]) == 5 and all(x["equal"] for x in fc["rolling"]) and fc["pruning"]["equal"] and fc["duplicates"]["equal"]
    assert fc["pruning"]["minutes_held_after"] < fc["pruning"]["minutes_held_before"]
    # the comparison sees what it must see: a one-minute shift, and the minute before the 63 days
    shifted, bare = fc["alignment_negative_control"], fc["without_the_minute_before_compared"]
    assert shifted["equal"] is False and shifted["trailing_means_minutes_that_differ"] == shifted["minutes_compared"] == 1440
    assert bare["equal"] is False and bare["seasonal_factor_minutes_that_differ"] == 0 and 1e-6 < bare["trailing_means_largest_relative_difference"] < 1e-3
    assert fc["the_63_days_and_the_minute_compared"]["equal"] is True
    # reported, not judged: the kinds of start that are not the whole history
    assert [x["whole_days_handed"] for x in fc["fewer_days"]] == [7, 14, 28, 42, 56] and all(x["has_a_value"] for x in fc["fewer_days"])
    assert fc["with_all_the_days"]["value_largest_difference_in_probability_points"] < 1e-6
    assert fc["without_the_minute_before"]["value_largest_difference_in_probability_points"] < 1e-3
    assert fc["a_missing_minute"][0]["has_a_value"] is False and fc["a_missing_minute"][1]["has_a_value"] is True
    hole = fc["a_hole_of_23_days"]
    assert hole["as_the_live_chain_reads_it"]["has_a_value"] and hole["as_the_frozen_loader_would_read_it"]["has_a_value"]
    assert fc["before_a_revision"]["candles_revised"] == 4
    assert "frozen clock: PASS" in text and "RESULT: PASS" in text and "REPORTED, NOT JUDGED (made-up numbers)" in text
