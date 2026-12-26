"""Prompt 22: the strategy's own step, MEASURED on this machine, through the real isolated strategy process, on the
handoff's SYNTHETIC two-market scenario. This is the part of a decision before the sender is given it:
- each second's messages are handed in, one request over the process's pipe (`client.Core.step`);
- there they are parsed, stamped and normalized, and the features and the frozen model are computed;
- the answer is read back.
The decisions are checked to be the handoff's own, so the timed path is the one that decides.

Skipped where the private handoff, its approval or the strategy environment is absent: CI has none of them. No
network, no exchange, no key. The numbers are this container's; the server's own are unknown until it is measured
there (`docs/EXECUTION_KEY.md` section 9). `KT_STEP_TIMING` names a file for a copy of the figures. A step over 50 ms
is reported with how much of it this process (pytest's) spent in its own garbage collection; the strategy process's
own pauses are not seen from here.
"""
import gc
import glob
import json
import math
import os
import statistics
import time
from decimal import Decimal

import pytest
from kit import NS

from kalshi_trading.modes import pilot_run, series_rehearsal as sr
from kalshi_trading.money import TickTable
from kalshi_trading.strategy import require_scope
from kalshi_trading.strategy_a import client

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
HAVE = (bool(glob.glob(os.path.join(ROOT, "artifacts", "IMPORT_RECORD-*.json")))
        and os.path.exists(os.path.join(ROOT, "artifacts", "PARITY_VERIFIED.json"))
        and os.path.exists(os.path.join(ROOT, ".venv-strategy", "bin", "python")))
pytestmark = pytest.mark.skipif(not HAVE, reason="the private handoff, its approval or the strategy environment is not present")


def _stats(xs: list) -> dict:
    xs = sorted(xs)
    if not xs:
        return {"n": 0}
    return {"n": len(xs), "median": round(statistics.median(xs), 3), "p95": round(xs[max(0, math.ceil(0.95 * len(xs)) - 1)], 3),
            "max": round(xs[-1], 3)}


def test_private_the_strategy_step_measured_on_the_handoff_scenario(tmp_path):
    art = os.path.join(ROOT, "artifacts")
    pin = require_scope(art, "offline-replay")
    path = pin["path"] if os.path.isabs(pin["path"]) else os.path.join(ROOT, pin["path"])
    sc = pilot_run.handoff_scenario(path)
    with open(os.path.join(path, "fixtures", "scenario", "expected.json")) as fh:
        expected = json.load(fh)
    ticks = TickTable.from_rows([{"start": Decimal(a) * sr.PRICE_UNIT, "end": Decimal(b) * sr.PRICE_UNIT, "step": Decimal(x) * sr.PRICE_UNIT}
                                 for a, b, x in sc["price_grid"]])
    series_name = sorted(sc["markets"])[0].rsplit("-", 1)[0]
    core = client.Core(art, repo_root=ROOT, use="offline-replay")
    sim = sr.InlineSim(core.worker)
    took, events, spans, pauses, step = [], [], [], [], core.step

    def timed(ts):
        t = ts // 1000
        fresh = (core.stepped is None or t > core.stepped) and not core.fault     # a second asked again is answered from memory
        n = sum(1 for e in core.pending if e[1] <= t * NS)
        t0 = time.perf_counter_ns()
        out = step(ts)
        t1 = time.perf_counter_ns()
        if fresh:
            took.append((t1 - t0) / 1e6)
            events.append(n)
            spans.append((t0, t1, t))
        return out

    def collected(phase, info):                                         # this (pytest's) process's own collections
        if phase == "start":
            collected.t = time.perf_counter_ns()
        else:
            pauses.append((collected.t, time.perf_counter_ns(), info["generation"]))
    core.step = timed
    gc.callbacks.append(collected)
    try:
        r = sr.Rehearsal(sc, core=core, view=lambda m: client.StrategyA(m, core=core), series=series_name, label=sr.REHEARSAL_LABEL,
                         phase="paper", state_dir=str(tmp_path / "state"), sim=sim, fees=sr._rehearsal_fees(series_name), ticks=ticks)
        out = r.run_all()
        against = {t: sr.against_handoff(expected, d["market"], d["result"], d["record"]) for t, d in sorted(r.details.items())}
    finally:
        gc.callbacks.remove(collected)
        sim.close()
        core.close()
    assert core.fault is None and len(against) == 2
    for ticker, c in against.items():                                  # the timed path is the one that decides
        assert c["result"] == "PASS" and c["seconds_compared"] == 900 == c["seconds_identical"], (ticker, c)
    assert sr.rehearsal_problems(out, phase="paper") == []
    later = took[1:]
    busy = [x for x, n in zip(took[1:], events[1:]) if n >= 8]
    slow = [{"ms": round(took[i], 3), "messages": events[i], "second_of_its_minute": spans[i][2] % 60,
             "inside_it_this_process_collected_ms": round(sum(max(0, min(b, spans[i][1]) - max(a, spans[i][0])) for a, b, _ in pauses) / 1e6, 3)}
            for i in range(1, len(took)) if took[i] > 50]
    by_second = {}
    for i in range(1, len(took)):
        by_second.setdefault(spans[i][2] % 60, []).append(took[i])
    report = {"what": "MEASURED in this container: the strategy process's step per second (hand-in, parse, features, frozen model, answer)",
              "on": "the handoff's SYNTHETIC two-market scenario; decisions identical to the handoff's",
              "first_step_ms": round(took[0], 3), "later_steps_ms": _stats(later), "steps_with_8_or_more_messages_ms": _stats(busy),
              "messages_per_second": _stats(events[1:]), "over_100_ms": sum(x > 100 for x in later), "over_300_ms": sum(x > 300 for x in later),
              "steps_over_50_ms": slow, "this_process_s_full_collections_ms": _stats([(b - a) / 1e6 for a, b, g in pauses if g == 2]),
              "by_second_of_the_minute_ms": {str(k): _stats(v) for k, v in sorted(by_second.items()) if _stats(v)["max"] > 30}}
    print(json.dumps(report, indent=1))
    if os.environ.get("KT_STEP_TIMING"):
        with open(os.environ["KT_STEP_TIMING"], "w") as fh:
            json.dump(report, fh, indent=1)
    # MEASURED, so nothing here is required to be fast: the decision's own deadline is enforced where it is made, and
    # again at the sender's handoff (300 ms from the second; tests/test_sender_e2e.py). Only the count is checked.
    assert len(took) >= 1800
