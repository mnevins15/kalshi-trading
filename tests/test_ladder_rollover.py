"""The ladder-hour rollover through the series run, against the frozen batch code (Prompt 23, section 2).

PRIVATE: the approved model, the strategy environment and the handoff's synthetic scenario (skipped where any is
absent; CI has none). Everything here is SYNTHETIC and says nothing about any market.

The record (`strategy_a/holes.rollover`) is the handoff's scenario and then the same messages 30 minutes later under
new names, on the SAME connections: no hole and no reconnect. Markets A and B (closing 10:45 and 11:00) read the hourly
event closing at 11:00; C and D (closing 11:15 and 11:30) read the one closing at 12:00, whose candles arrive from 10:56
while B still reads the 11:00 event to its close. The frozen batch code's output for it is made in the strategy
environment, isolated as `kt parity` is (`parity.py --rollover-out`, which is not a parity run).

What is shown here: the series run (listing, roll from market to market, subscriptions, the connection runner's
order of messages, one shared strategy process, the paper path) decides every second of all four markets exactly as
the frozen batch code, and its frozen one-second ledger matches order by order. The same record, column by column
against the chain with a negative control, is part of `kt parity` itself (`holes.rollover_check`). What is NOT shown
here: the ladder's own subscriptions and minute-end reads across an hour (the ladder is handed whole, as research had
its files; that path is `tests/test_ladder_hour.py`, with the scripted stand-in), and anything about real feeds.
"""
from __future__ import annotations

import glob
import json
import os
import subprocess
from decimal import Decimal

import pytest

from kalshi_trading.modes import series_rehearsal as sr
from kalshi_trading.money import TickTable

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ART = os.path.join(ROOT, "artifacts")
HAVE = (bool(glob.glob(os.path.join(ART, "IMPORT_RECORD-*.json"))) and os.path.exists(os.path.join(ART, "PARITY_VERIFIED.json"))
        and os.path.exists(os.path.join(ROOT, ".venv-strategy", "bin", "python")))
pytestmark = pytest.mark.skipif(not HAVE, reason="the private handoff, its approval or the strategy environment is not present")
MARKETS = ("SYN15M-A", "SYN15M-B", "SYN15M-C", "SYN15M-D")


@pytest.fixture(scope="module")
def fixture(tmp_path_factory):
    """The rollover record and the frozen batch code's output for it, from the strategy environment."""
    from kalshi_trading.strategy_a import client
    outer = client.only_import(ART)
    artifact = client.import_record(ART, outer)["extracted_to"]
    client.verify_payload(artifact)
    tmp = tmp_path_factory.mktemp("rollover")
    out, fx = str(tmp / "not-a-parity-report.json"), str(tmp / "rollover.json")
    iso, _how = client.isolation()
    cmd = iso + [client.strategy_python(ROOT), "-I", "-B", os.path.join(ROOT, "src", "kalshi_trading", "strategy_a", "parity.py"),
                 "--artifact", artifact, "--out", out, "--rollover-out", fx]
    run = subprocess.run(cmd, capture_output=True, text=True, timeout=600, env=client.clean_env())
    assert run.returncode == 0, run.stderr[-2000:]
    with open(out) as fh:
        assert json.load(fh) == {"what": "the ladder-hour rollover fixture only: NOT a parity run", "result": "NOT A PARITY RUN", "complete": False}
    with open(fx) as fh:
        data = json.load(fh)
    with open(os.path.join(artifact, "fixtures", "decision", "expected.json")) as fh:
        data["price_grid"] = json.load(fh)["price_grid"]
    return data


def test_the_frozen_batch_code_reads_the_11_00_event_to_its_close_and_the_12_00_event_from_the_next_open(fixture):
    ps = fixture["expected"]["per_second"]
    t0 = int(fixture["record"]["t0_ns"]) // 1_000_000_000
    read = {m: sorted({h - t0 for t, h in zip(ps["ticker"], ps["hourly_close_s"]) if t == m}) for m in MARKETS}
    assert read == {"SYN15M-A": [1800], "SYN15M-B": [1800], "SYN15M-C": [5400], "SYN15M-D": [5400]}       # 11:00 and 12:00 UTC
    first = {}
    for t, s, e in zip(ps["ticker"], ps["t_s"], ps["minute_read_end_s"]):
        first.setdefault(t, (s - t0, e - t0))
    assert first == {"SYN15M-A": (0, 0), "SYN15M-B": (900, 900), "SYN15M-C": (1800, 1800), "SYN15M-D": (2700, 2700)}   # the minute that ended at the open
    # the record: one Kalshi connection whose every subscription's seq runs on, and the venues' connections go on
    ws = fixture["record"]["kalshi_ws"]
    assert {c for _, c, _ in ws} == {1}
    seen = {}
    for _, _, raw in ws:
        d = json.loads(raw)
        assert d["seq"] == seen.get(d["sid"], 0) + 1
        seen[d["sid"]] = d["seq"]
    for key in ("kraken", "bitstamp", "kraken_futures"):
        assert {c for _, c, _ in fixture["record"][key]} == {1}
    assert sorted({c for _, c, _ in fixture["record"]["coinbase"]}) == [1, 2, 3]       # the handoff's own reconnect, then again 30 minutes later
    assert sorted(fixture["record"]["ladder_candles"]) == ["SYNBTCD-H11", "SYNBTCD-H12"]


def test_the_series_run_decides_every_second_of_all_four_markets_as_the_frozen_batch_code(fixture, tmp_path):
    from kalshi_trading.strategy_a import client
    expected = fixture["expected"]
    sc = dict(fixture["record"], markets=expected["markets"], price_grid=fixture["price_grid"])
    ticks = TickTable.from_rows([{"start": Decimal(a) * sr.PRICE_UNIT, "end": Decimal(b) * sr.PRICE_UNIT, "step": Decimal(x) * sr.PRICE_UNIT}
                                 for a, b, x in fixture["price_grid"]])
    core = client.Core(ART, repo_root=ROOT, use="offline-replay")
    try:
        r = sr.Rehearsal(sc, core=core, view=lambda m: client.StrategyA(m, core=core), series="SYN15M", label=sr.REHEARSAL_LABEL, phase="paper",
                         state_dir=str(tmp_path / "state"), sim=sr.InlineSim(core.worker), fees=sr._rehearsal_fees("SYN15M"), ticks=ticks)
        out = r.run_all()
        assert sr.rehearsal_problems(out, phase="paper") == []
        assert [m["ticker"] for m in out["markets"]] == list(MARKETS)
        for ticker in MARKETS:
            d = r.details[ticker]
            check = sr.against_handoff(expected, d["market"], d["result"], d["record"])
            assert check["result"] == "PASS", (ticker, check)
            assert check["seconds_compared"] == check["seconds_identical"] == 900
            assert check["orders_identical"] == check["orders_in_the_handoffs_ledger"] == check["orders_in_the_runs_frozen_ledger"] > 0
    finally:
        core.close()
