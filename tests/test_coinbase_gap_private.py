"""31T item 4: a Coinbase gap of the shape research reported (128 consecutive one-minute candles the venue did not serve,
16:05 to 18:12 UTC of a Saturday), rebuilt from INVENTED minutes and read by the FROZEN code as it is.

Research's record of a minute without a candle is a row with empty prices, never filled. `tests/gap_probe.py` gives the
frozen loader, clock, seasonal tables and value such rows, in the isolated strategy environment; the engine's wrapper
gets the same minutes as the engine's record hands them over, with no row at all. Research's figures are written out
below as it gave them, relative to the day D of the gap, and every one is checked against what the frozen code does.

Then the same hole in the handoff's SYNTHETIC scenario, through the whole pilot path on the in-process mock exchange
(preview, phrase, arm, isolated strategy process, order engine): what the running pilot does in a second without a value.

PRIVATE: needs the handoff, its limited approval and the strategy environment; skipped where they are absent (CI). No
network, no real candle, no market. The gates of the engine are in tests/test_coinbase_gap.py."""
import glob
import json
import os
import subprocess
from datetime import datetime, timezone

import pytest

from kalshi_trading.modes import backfill_demo, pilot_run
from kalshi_trading.strategy import require_scope
from kalshi_trading.strategy_a import client

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ART = os.path.join(ROOT, "artifacts")
HAVE = (bool(glob.glob(os.path.join(ART, "IMPORT_RECORD-*.json"))) and os.path.exists(os.path.join(ART, "PARITY_VERIFIED.json"))
        and os.path.exists(os.path.join(ROOT, ".venv-strategy", "bin", "python")))
pytestmark = pytest.mark.skipif(not HAVE, reason="the private handoff, its approval or the strategy environment is not present")

DAY = 86_400


def at(*ymdhms) -> int:
    return int(datetime(*ymdhms, tzinfo=timezone.utc).timestamp())


def day(s: str, n: int = 0) -> str:
    return datetime.fromtimestamp(at(*map(int, s.split("-"))) + n * DAY, timezone.utc).strftime("%Y-%m-%d")


D = at(2026, 6, 13)                                                # an INVENTED gap day: a Saturday, as the reported one was
F, L = D + 16 * 3600 + 5 * 60, D + 18 * 3600 + 12 * 60             # the reported shape: the first and the last minute without a candle
ONE = D + 3 * 3600 + 12 * 60                                       # and, apart, one single minute
BACK = 7 * DAY + 120                                               # "value returns 7 days and 2 minutes after the last empty minute began"
WHOLE = 64 * DAY                                                   # from the day's start: the first second whose history no longer holds the day


@pytest.fixture(scope="module")
def probe(tmp_path_factory) -> dict:
    """One run of the frozen code on both holes, with the handoff's files verified before and after."""
    tmp = tmp_path_factory.mktemp("gap")
    minutes = backfill_demo.made_up_minutes(at(2026, 4, 10), 130)  # D - 64 days to D + 65 days, all before research's seal
    given, out = str(tmp / "given.json"), str(tmp / "out.json")
    with open(given, "w") as fh:
        json.dump({"minutes": [[t, *v] for t, v in sorted(minutes.items())], "holes": {"shape": [F, L], "one": [ONE, ONE]},
                   "instants": {"shape": [F + 59, F + 60, L + 60, D + DAY + DAY // 2, L + BACK - 1, L + BACK, D + WHOLE - 1, D + WHOLE],
                                "one": [ONE + 59, ONE + 60, ONE + BACK - 1, ONE + BACK, D + WHOLE - 1, D + WHOLE]}}, fh)
    pin = require_scope(ART, "offline-replay")
    before, (iso, _) = client.verify_payload(pin["path"]), client.isolation()
    run = subprocess.run(iso + [client.strategy_python(ROOT), "-I", "-B", os.path.join(ROOT, "tests", "gap_probe.py"), "--strategy-dir", client.HERE,
                                "--artifact", pin["path"], "--given", given, "--out", out], capture_output=True, text=True, timeout=300, env=client.clean_env())
    assert run.returncode == 0, run.stderr[-3000:]
    assert client.verify_payload(pin["path"])["manifest_sha256"] == before["manifest_sha256"]      # nothing was written into the handoff
    with open(out) as fh:
        return json.load(fh)


def test_private_the_frozen_clock_has_no_value_from_the_first_read_of_the_gap_until_seven_days_and_two_minutes_after_its_last_minute_began(probe):
    """Research's figures for the gap, one by one. All of them are what the frozen code does, to the second."""
    assert datetime.fromtimestamp(D, timezone.utc).strftime("%A") == "Saturday" and (L - F) // 60 + 1 == 128 and 1_440 - 128 == 1_312
    g = probe["holes"]["shape"]
    assert g["minutes"] == 128
    # k empty minutes leave k + 1 without a return: the minute after the last has no close before it
    assert g["undefined_returns"] == {"count": 129, "first": F, "last": L + 60, "unbroken": True}
    # no value from 16:06:00 that day to 18:14:00 seven days later: 7.0889 days, in every second between
    for way in ("the candles alone", "with an index that is never missing"):
        w = g[way]
        assert (w["first_second_without"], w["first_second_with_again"]) == (D + 16 * 3600 + 6 * 60, D + 7 * DAY + 18 * 3600 + 14 * 60), way
        assert w["first_second_with_again"] == L + BACK and w["unbroken"] and w["the_same_at_each_minutes_last_second"]
        assert w["minutes_without"] == 10_208 and round(w["minutes_without"] * 60 / DAY, 4) == 7.0889
    # each trailing mean comes back once its own window holds no undefined return; the index stands in for the 15-minute and the 1-hour mean only
    assert probe["windows_min"] == [15, 60, 240, 1_440, 10_080]
    assert g["the candles alone"]["windows_back_at"] == [L + 120 + w * 60 for w in probe["windows_min"]]
    assert g["with an index that is never missing"]["windows_back_at"] == [None, None, *(L + 120 + w * 60 for w in (240, 1_440, 10_080))]
    assert g["with an index that is never missing"]["short_windows_taken_from_the_index"] == [2] and g["the candles alone"]["short_windows_taken_from_the_index"] == [0]
    # and the frozen value itself, with and without the index: finite at the last second before, nowhere within, finite again at 18:14:00
    assert g["the_value_itself"] == {str(F + 59): [True, True], **{str(t): [False, False] for t in (F + 60, L + 3_600, L + DAY + 120, L + BACK - 1)},
                                     str(L + BACK): [True, True]}


def test_private_one_missing_minute_costs_the_frozen_clock_seven_days_and_two_minutes_too(probe):
    g = probe["holes"]["one"]
    assert g["minutes"] == 1 and g["undefined_returns"] == {"count": 2, "first": ONE, "last": ONE + 60, "unbroken": True}
    for way in ("the candles alone", "with an index that is never missing"):
        assert (g[way]["first_second_without"], g[way]["first_second_with_again"], g[way]["minutes_without"]) == (ONE + 60, ONE + BACK, 10_081), way
    assert g["quarter_hours_left_out"] == [[day("2026-06-13"), 12]]


def test_private_the_nine_quarter_hours_of_that_day_are_left_out_of_the_seasonal_tables_of_the_next_56_days_and_of_no_other(probe):
    """16:00 to 18:15 of D, out of the tables of D + 1 through D + 56: the same days after the gap as research gave for its
    own. Every cell of those tables moves, not only the nine: each day's table is made to average one."""
    g = probe["holes"]["shape"]
    gap_day = day("2026-06-13")
    assert g["quarter_hours_left_out"] == [[gap_day, q] for q in range(64, 73)]
    assert (64 * 900, 73 * 900) == (16 * 3600, 18 * 3600 + 15 * 60) and len(g["quarter_hours_left_out"]) == 9
    tables = g["seasonal_tables_that_differ"]
    assert (tables["first"], tables["last"], tables["days"]) == (day(gap_day, 1), day(gap_day, 56), 56)
    assert tables["cells_of_each"] == [tables["of"]] == [2 * 96]
    assert 0 < tables["largest_elsewhere"] < tables["largest_in_those_quarter_hours"] < 0.05          # on these invented prices: small, and not zero
    assert probe["factor_one_days"] == [day(probe["days"][0], n) for n in range(7)]                   # a factor of one with fewer than seven days


def test_private_the_wrapper_reads_minutes_that_are_not_on_record_as_the_empty_grid_does_and_says_that_the_history_is_short_until_64_days_after_the_day(probe):
    """The engine's record holds no row for a missing minute; the wrapper puts the empty one back (`chain._clock_at`), so
    at every instant asked the trailing means, the seasonal table and the value are the empty grid's. Its account of
    the history, which the launch criteria read, is short for longer than the frozen clock is silent."""
    for name, (first, last) in (("shape", (F, L)), ("one", (ONE, ONE))):
        got = {x["now"]: x for x in probe["holes"][name]["the_wrapper"]}
        k = (last - first) // 60 + 1
        assert all(x["the_same_as_the_empty_grid"] and x["value"] == x["value_on_the_empty_grid"] for x in got.values())
        assert {t: x["value"] for t, x in got.items()} == {t: not first + 60 <= t < last + BACK for t in got}
        short = {t: (x["history"][0] - x["history"][1], x["history"][2]) for t, x in got.items()}
        assert short[first + 59] == (0, None) and short[first + 60] == (1, first)
        assert short[last + BACK - 1] == short[last + BACK] == short[D + WHOLE - 1] == (k, first)     # a value again, and still not a whole history
        assert short[D + WHOLE] == (0, None) and (D + WHOLE - (last + BACK)) / DAY > 56
        # the complete record's numbers come back exactly when the history is whole: the last second that reads anything else is within its last day
        late = probe["holes"][name]["last_decision_minute_that_reads_something_different"]
        assert D + WHOLE - DAY < late < D + WHOLE
        # served after all, to a running process: a value from the second it arrives, and every number the complete record's
        assert probe["holes"][name]["served_after_all"] == {"before": False, "after": True, "then_the_same_as_the_complete_record": True}
    # CONTROL. Left out of the files instead of written as empty rows, the same minutes would shift what the frozen code reads: it finds a second's
    # candle by counting rows. For the long gap it would read one that begins 127 minutes AFTER the second it decides: hence the empty rows, by time
    assert probe["holes"]["shape"]["rows_left_out_instead"] == {"undefined_returns": 1, "the_row_read_begins_s_after_the_second": 127 * 60}
    assert probe["holes"]["one"]["rows_left_out_instead"] == {"undefined_returns": 1, "the_row_read_begins_s_after_the_second": 0}


SUNDAY = at(2026, 11, 29)                                          # the handoff's invented scenario: its first market runs 10:30 to 10:45 UTC of this day
CUTS = {
    # minutes taken out of the scenario's candles; the market's seconds with a value; what the armed pilot sends (eight orders, uncut)
    "the 128 minutes of the day before": (range(SUNDAY - DAY + 57_900, SUNDAY - DAY + 65_580, 60), range(0), 0),
    "the 128 minutes of the Saturday before that": (range(SUNDAY - 8 * DAY + 57_900, SUNDAY - 8 * DAY + 65_580, 60), range(898), 8),
    "the running market's own first minute": (range(SUNDAY + 37_800, SUNDAY + 37_860, 60), range(60), 0),
}


@pytest.mark.parametrize("cut", list(CUTS))
def test_private_the_armed_pilot_has_no_value_decides_no_order_and_sends_nothing_while_a_missing_minute_is_read(tmp_path, cut):
    """The real strategy process and order engine on the mock exchange. The pilot arms (a rehearsal has none of the BTC
    gates), runs the whole market, and in every second without a value the rule answers "no value": no order, no halt.
    The run is used all the same: one run, one market. A week on, the value is back and the decisions are the handoff's."""
    gone, with_a_value, sent = CUTS[cut]
    pin = require_scope(ART, "offline-replay")
    sc = pilot_run.handoff_scenario(pin["path"])
    had = len(sc["spot_minutes"])
    sc["spot_minutes"] = [r for r in sc["spot_minutes"] if r[0] not in gone]
    assert had - len(sc["spot_minutes"]) == len(gone) == (1 if "first minute" in cut else 128)
    with open(os.path.join(pin["path"], "fixtures", "scenario", "expected.json")) as fh:
        ps = json.load(fh)["per_second"]
    want = {s: (ps["side"][i], ps["limit_px"][i], None if ps["side"][i] else ps["reason"][i], ps["S3"][i])
            for i, (t, s) in enumerate(zip(ps["ticker"], ps["second"])) if t == "SYN15M-A"}
    r = pilot_run.Rehearsal(sc, str(tmp_path), lambda market: client.StrategyA(market, ART, repo_root=ROOT, use="offline-replay"), artifacts_dir=ART)
    try:
        r.start()
        out = r.run_all()
        open_ms = r.market["open_ts"]
        got = {(d.ts - open_ms) // 1000: d for d, _ in r.run.loop.record if 0 <= d.ts - open_ms < 898_000}
        assert r.ledger.halted() is None and r.ledger.get_meta("pilot_armed")
    finally:
        r.close()
    assert sorted(got) == list(range(898)) == sorted(want)
    assert [s for s, d in sorted(got.items()) if d.features.get("S3") is not None] == list(with_a_value)
    silent = [d for s, d in got.items() if s not in with_a_value]
    assert all((d.skip, d.side) == ("no value", None) and d.features["value_blocker"].startswith("no value: a trailing window holds a missing minute")
               for d in silent)
    # where there is a value, the decision is the handoff's own in every second; the week-old hole moves the value a little, and no decision here
    same = {s: (d.side, None if d.limit is None else int(d.limit * 10_000), d.skip) for s, d in got.items() if s in with_a_value}
    assert same == {s: want[s][:3] for s in with_a_value}
    moved = max((abs(got[s].features["S3"] - want[s][3]) for s in with_a_value), default=0.0)
    assert 0 < moved < 0.001 if sent else moved == 0
    assert out["orders_sent_to_the_mock_exchange"] == sent == len([o for o in out["actual"].values() if o["status"] == "filled"])
    assert out["orders_decided_by_the_rule"] == sum(want[s][0] is not None for s in with_a_value) == (192 if sent else 0)
    assert out["reconciliation"]["reconciled"] and out["unresolved"] == [] and (sent or all(b["charged"] == 0 for b in out["budgets"].values()))
