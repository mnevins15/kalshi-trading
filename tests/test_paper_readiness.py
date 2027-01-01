"""The paper phase's input gate in production: what `kt shadow check / preview / arm` and the run's own start read.

Before this change the command line passed no input status at all, so the paper phase reported every input's
default blocker and could never be armed outside a test (cli.py, "No check of the real inputs exists in this build").
Now each input's readiness is what the shadow runs' own records show (`pilot_live.observed_inputs`, files only):
the last eight reported markets consecutive, recent and whole; the options input never ready while the Deribit
adapter is disabled; the warm-up ready once the frozen clock's seven-day window is whole. Invented data only.
"""
from __future__ import annotations

import dataclasses
import json
import os
from datetime import datetime, timezone

import pytest

from kalshi_trading import cli, fivepm
from kalshi_trading import ledger as L
from kalshi_trading.modes import pilot_live, shadow, shadow_run
from kalshi_trading.strategy_a import deribit, sources, store
import qkit
from test_pilot_live import covered, ladder_record
from test_shadow_auth import World
from test_shadow_run import cfg_file
from test_warmup import at, flat

NOW = at(2027, 1, 10, 3, 2, 10)                  # two minutes after the eighth market closed at 03:00 UTC
LAST_CLOSE = at(2027, 1, 10, 3)


def seen(i: int, close_s: int, *, run_id: str = "obs-1", phase: str = "observe", **over) -> dict:
    """A market as an observe-phase run reports it (`series.SeriesRun` / `Watch.report`), with nothing wrong in it."""
    inputs = {"seconds": 900, "seconds_with_a_row": 900, "eligible_seconds": 700, "seconds_the_feed_was_unhealthy": 0, "seen_from_open": True,
              "seconds_the_ladder_read_was_judged": 840, "seconds_the_ladder_read_was_whole": 840, "look_backs": covered(close_s - 900)}
    inputs.update(over.pop("inputs", {}))
    m = {"run_id": run_id, "ticker": f"KXBTC15M-27JAN10-{i:02d}", "phase": phase, "open_ts": (close_s - 900) * 1000, "close_ts": close_s * 1000,
         "result_known": True, "result": "yes", "first_listed_after_its_open": False, "note": None, "inputs": inputs}
    lacking = over.pop("evidence", {})               # the launch criteria's evidence, by the real builder (tests/qkit.py)
    m.update(over)
    if "qualification" not in over:
        qkit.qualified(m, **lacking)
    return m


def eight(**kw) -> list:
    return [seen(i, LAST_CLOSE - 900 * (7 - i), **kw) for i in range(8)]


def write_run(state: str, rows: list, run_id: str = "obs-1") -> None:
    os.makedirs(os.path.join(state, "shadow"), exist_ok=True)
    with open(os.path.join(state, "shadow", f"{run_id}.markets.jsonl"), "w") as fh:
        for m in rows:
            fh.write(json.dumps(m) + "\n")


def on_record(state: str, rows: list, run_id: str = "obs-1", **ladder_kw) -> None:
    write_run(state, rows, run_id)
    ladder_record(state, rows, **ladder_kw)


def inputs_but(fs: dict, *names) -> dict:
    return {k: v for k, v in fs.items() if k not in names}


# ------------------------------------------------------------------------------------------ the record decides
def test_with_nothing_on_record_no_input_is_ready_and_the_options_input_says_why(tmp_path):
    fs = pilot_live.observed_inputs(str(tmp_path), NOW)
    assert set(fs) == set(shadow.INPUTS)
    for name, (ok, why) in inputs_but(fs, "options", "warmup").items():
        assert ok is False and "0 market(s) reported by shadow runs" in why, name
    assert fs["options"] == (False, pilot_live.OPTIONS_NOT_OBSERVED) and "deribit.ENABLED is False" in fs["options"][1]
    assert fs["warmup"][0] is False and "no spot record yet" in fs["warmup"][1]


def test_eight_whole_observed_markets_show_every_input_but_the_options_input_and_arming_a_paper_run_does_not_hide_them(tmp_path):
    state = str(tmp_path)
    on_record(state, eight())
    fs = pilot_live.observed_inputs(state, NOW)
    assert all(ok for ok, _ in inputs_but(fs, "options", "warmup").values())
    assert fs["options"][0] is False                                              # never shown in this build: the paper phase stays blocked
    # `shadow.arm` points the ledger's current run at the new paper run, which has reported nothing yet: its own
    # start reads the same evidence (the bug this guards against: a paper run that refused at its own start)
    led = L.Ledger(os.path.join(state, "shadow.db"))
    permit = shadow.ShadowPermit("paper-2", "prod", "acct", "KXBTC15M", NOW * 1000, (NOW + 7200) * 1000, "pin", True, "paper", fivepm.POLICY)
    led.set_meta("shadow_run", json.dumps(dataclasses.asdict(permit)))
    led.close()
    assert pilot_live.observed_inputs(state, NOW) == fs


def broken(case: str) -> tuple[list, dict, int]:
    rows, kw, now = eight(), {}, NOW
    if case == "a market missing between them":
        rows = rows[:3] + rows[4:]
        rows.insert(0, seen(9, LAST_CLOSE - 900 * 8))
    elif case == "fewer than eight":
        rows = rows[1:]
    elif case == "not seen from its open":
        rows[2]["inputs"]["seen_from_open"] = False
    elif case == "listed after its open":
        rows[2]["first_listed_after_its_open"] = True
    elif case == "one unhealthy second":
        rows[5]["inputs"]["seconds_the_feed_was_unhealthy"] = 1
    elif case == "no result seen":
        rows[7]["result_known"] = False
    elif case == "nothing priced":
        rows[4]["inputs"]["seconds_with_a_row"] = 0
    elif case == "the ladder never judged":
        rows[3]["inputs"].update(seconds_the_ladder_read_was_judged=0, seconds_the_ladder_read_was_whole=0)
    elif case == "the ladder not whole for a second":
        rows[3]["inputs"]["seconds_the_ladder_read_was_whole"] = 839
    elif case == "a look-back short for one decision second":
        rows[6]["inputs"]["look_backs"] = covered(rows[6]["open_ts"] // 1000, short={rows[6]["open_ts"] // 1000 + 40: "kalshi_index: a gap"})
    elif case == "no look-backs judged":
        rows[6]["inputs"].pop("look_backs")
    elif case == "a note on the market":
        rows[1]["note"] = "unsettled: no result within the wait"
    elif case == "the last closed more than an hour ago":
        now = LAST_CLOSE + pilot_live.HEALTHY_WITHIN_S + 1
    elif case == "a published candle differs from the live quote":
        kw = dict(candles={(0, 3): ("0.4100", "0.5000")})
    return rows, kw, now


@pytest.mark.parametrize("case", ["a market missing between them", "fewer than eight", "not seen from its open", "listed after its open",
                                  "one unhealthy second", "no result seen", "nothing priced", "the ladder never judged",
                                  "the ladder not whole for a second", "a look-back short for one decision second", "no look-backs judged",
                                  "a note on the market", "the last closed more than an hour ago", "a published candle differs from the live quote"])
def test_any_fault_in_the_eight_leaves_every_input_unready(tmp_path, case):
    rows, kw, now = broken(case)
    on_record(str(tmp_path), rows, **kw)
    fs = pilot_live.observed_inputs(str(tmp_path), now)
    assert not any(ok for ok, _ in inputs_but(fs, "warmup").values()), case
    assert all("not shown by the shadow runs' records" in why for _, why in inputs_but(fs, "options", "warmup").values())


def test_a_paper_runs_own_markets_show_the_inputs_after_a_restart_and_the_market_a_restart_cut_does_not(tmp_path):
    state = str(tmp_path)
    write_run(state, eight()[:4])                                                 # the observe run's last four
    rows = eight(run_id="paper-2", phase="paper")
    on_record(state, rows, run_id="paper-2")
    assert all(ok for ok, _ in inputs_but(pilot_live.observed_inputs(state, NOW), "options", "warmup").values())
    rows[-1]["inputs"]["seen_from_open"] = False                                  # the restart came inside it
    write_run(state, rows, "paper-2")
    assert not any(ok for ok, _ in inputs_but(pilot_live.observed_inputs(state, NOW), "options", "warmup").values())


def test_the_warm_up_is_ready_only_once_the_frozen_clocks_seven_day_window_is_whole(tmp_path):
    state, end = str(tmp_path), NOW // 60 * 60
    st = store.MinuteStore(os.path.join(state, "spot-minutes.db"))
    st.put(flat(end - 7 * 86_400, end), "rest", NOW)                              # the seven days, without the minute before them
    st.close()
    ok, why = pilot_live.observed_inputs(state, NOW)["warmup"]
    assert ok is False and "10080 of 10080 minutes, and the one before them" in why
    begins, whole = (datetime.fromtimestamp(s, tz=timezone.utc).strftime("%Y-%m-%d at %H:%M UTC") for s in (end - 7 * 86_400 - 60, end + 60))
    assert f"Not on record: 1 minute(s), the first beginning {begins}, the last {begins}. If they never come, it is whole on {whole} at the earliest" in why
    st = store.MinuteStore(os.path.join(state, "spot-minutes.db"))
    st.put(flat(end - 7 * 86_400 - 60, end - 7 * 86_400), "rest", NOW)            # the preceding minute: the window is whole
    st.close()
    ok, why = pilot_live.observed_inputs(state, NOW)["warmup"]
    assert ok is True and "the pilot's own gate asks for all of them" in why


def test_before_6_january_the_refusal_names_the_minutes_the_date_policy_never_holds_and_when_the_window_is_whole_without_them(tmp_path):
    state, now = str(tmp_path), at(2027, 1, 3, 12)
    st = store.MinuteStore(os.path.join(state, "spot-minutes.db"))
    st.put(flat(at(2026, 12, 30), now), "rest", now)
    st.close()
    ok, why = pilot_live.observed_inputs(state, now)["warmup"]
    assert ok is False and ("(6480 of 10080 minutes, and the one before them): it has no value yet. Not on record: 3601 minute(s), the first beginning "
                            "2026-12-27 at 11:59 UTC, the last 2026-12-29 at 23:59 UTC. If they never come, it is whole on 2027-01-06 at 00:01 UTC at the earliest") in why


def with_options(current: int = 900, judged: int = 900, why: dict | None = None) -> dict:
    """A market's options evidence as `series.Watch` counts it (`RawHub.options_judged`, each second of its life)."""
    return {"inputs": {"seconds_the_options_input_was_judged": judged, "seconds_the_options_input_was_current": current,
                       "why_the_options_input_was_not_current": why or {}}}


def unblocked(monkeypatch):
    monkeypatch.setattr(deribit, "ENABLED", True)
    monkeypatch.delitem(sources.BLOCKED_HOSTS, "www.deribit.com")


def test_enabling_the_adapter_alone_does_not_make_the_options_input_ready(tmp_path, monkeypatch):
    monkeypatch.setattr(deribit, "ENABLED", True)                                 # its host still blocked: not enabled at all
    on_record(str(tmp_path), [seen(i, LAST_CLOSE - 900 * (7 - i), **with_options()) for i in range(8)])
    assert pilot_live.observed_inputs(str(tmp_path), NOW)["options"] == (False, pilot_live.OPTIONS_NOT_OBSERVED)
    unblocked(monkeypatch)                                                        # enabled, but records that hold no options evidence
    on_record(str(tmp_path / "old"), eight())
    ok, why = pilot_live.observed_inputs(str(tmp_path / "old"), NOW)["options"]
    assert ok is False and why.startswith(pilot_live.OPTIONS_ENABLED_NOT_OBSERVED) and "no second's options input was judged" in why
    assert "Nothing stands in for it" in why


def test_a_disabled_build_never_counts_options_evidence_however_good(tmp_path):
    on_record(str(tmp_path), [seen(i, LAST_CLOSE - 900 * (7 - i), **with_options()) for i in range(8)])
    fs = pilot_live.observed_inputs(str(tmp_path), NOW)
    assert fs["options"] == (False, pilot_live.OPTIONS_NOT_OBSERVED) and all(fs[n][0] for n in shadow.INPUTS if n not in ("options", "warmup"))


def test_once_enabled_the_options_input_is_ready_only_when_every_second_of_the_eight_showed_it_current(tmp_path, monkeypatch):
    unblocked(monkeypatch)
    on_record(str(tmp_path / "all"), [seen(i, LAST_CLOSE - 900 * (7 - i), **with_options()) for i in range(8)])
    ok, why = pilot_live.observed_inputs(str(tmp_path / "all"), NOW)["options"]
    assert ok is True and "every second of the last 8 markets" in why
    rows = [seen(i, LAST_CLOSE - 900 * (7 - i), **with_options()) for i in range(8)]
    rows[5] = seen(5, LAST_CLOSE - 900 * 2, **with_options(current=899, why={"options input: last shown ready 61000 ms ago": 1}))
    on_record(str(tmp_path / "one"), rows)
    ok, why = pilot_live.observed_inputs(str(tmp_path / "one"), NOW)["options"]
    assert ok is False and "KXBTC15M-27JAN10-05: the options input was current in 899 of 900 second(s) (options input: last shown ready" in why
    rows[5] = seen(5, LAST_CLOSE - 900 * 2, **with_options(judged=600, current=600))      # a second not judged is not current
    on_record(str(tmp_path / "part"), rows)
    ok, why = pilot_live.observed_inputs(str(tmp_path / "part"), NOW)["options"]
    assert ok is False and "current in 600 of 900" in why
    rows[5] = seen(5, LAST_CLOSE - 900 * 2, inputs={**with_options()["inputs"], "seconds_the_feed_was_unhealthy": 3})
    on_record(str(tmp_path / "feed"), rows)                                       # the other inputs' faults hold the options input back too
    fs = pilot_live.observed_inputs(str(tmp_path / "feed"), NOW)
    assert fs["options"][0] is False and "the markets' records are not whole" in fs["options"][1] and fs["kalshi"][0] is False


# ------------------------------------------------------------------------------------------ the production commands read it
def test_kt_shadow_check_reads_the_record_and_the_gate_opens_only_when_every_input_is_shown(tmp_path, capsys, monkeypatch):
    w = World(tmp_path / "w")
    state = os.path.dirname(w.art)
    base = ["--config", cfg_file(tmp_path, state, w.art)]
    asked = []

    def fake(state_dir, now_s, ready=None):
        asked.append(state_dir)
        return {n: (True, "shown in this test") if (ready is None or n != "options") else (False, pilot_live.OPTIONS_NOT_OBSERVED) for n in shadow.INPUTS}
    monkeypatch.setattr(pilot_live, "observed_inputs", lambda s, n: fake(s, n, ready=False))
    assert cli.main(base + ["shadow", "check"]) == 1
    out = capsys.readouterr().out
    assert "BLOCKED" in out and out.count("input options:") == 1 and "input kalshi:" not in out and asked == [state]
    monkeypatch.setattr(pilot_live, "observed_inputs", lambda s, n: fake(s, n))
    assert cli.main(base + ["shadow", "check"]) == 0                              # met only where the record shows every input
    assert "SHADOW (paper phase): ready" in capsys.readouterr().out
    asked.clear()
    assert cli.main(base + ["shadow", "check", "--phase", "observe"]) == 0 and asked == []      # the observe phase is how inputs are checked
    capsys.readouterr()


def test_the_paper_runs_own_start_reads_the_record_before_anything_connects(tmp_path, monkeypatch):
    w = World(tmp_path / "w")
    w.arm(w.preview(phase="paper"))
    state, calls = os.path.dirname(w.art), []

    def start():
        return shadow_run.start(state_dir=state, artifacts_dir=w.art, connect_api=lambda: calls.append("connect") or pytest.fail("stop here"),
                                fees=None, stop_file=os.path.join(state, "STOP"), signals=False, clock=w.clock)
    with pytest.raises(shadow.ShadowBlocked, match="input options: no observed record of the options input"):
        start()
    assert calls == []                                                            # refused before any client or connection
    monkeypatch.setattr(pilot_live, "observed_inputs", lambda s, n: {k: (True, "shown in this test") for k in shadow.INPUTS})
    with pytest.raises(pytest.fail.Exception, match="stop here"):
        start()
    assert calls == ["connect"]                                                   # with every input shown, the gates are passed
