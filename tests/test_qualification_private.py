"""The launch criteria's history evidence at its source: the wrapper's own count of the spot minutes the frozen
variance clock reads (`strategy_a/chain.py`, `LiveChain._history_held`), run in the isolated strategy interpreter
where numpy lives, against the engine's independent arithmetic of the same quantity (`qualify.judge` restates it from
the market's open; `qkit.minutes_needed` is the tests' copy).

PRIVATE: needs the strategy environment (.venv-strategy). Every time and every minute here is invented. Nothing is
read from the handoff, no frozen code runs, no file outside the test's own folder is written.

What it shows: the count is of the NEEDED minutes themselves, never of rows (as many rows as needed, but one of them
older than the history, is a minute short); a minute off the grid or repeated fills nothing; the window moves on at
UTC midnight (the last minute of a day reads a day's own 1,439 minutes more than the first minute of the next day,
and a history that begins exactly where the new day's window begins was NOT whole a minute earlier)."""
import json
import os
import subprocess

import pytest

import qkit
from kalshi_trading import qualify

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PY = os.path.join(ROOT, ".venv-strategy", "bin", "python")
WRAPPER = os.path.join(ROOT, "src", "kalshi_trading", "strategy_a")
pytestmark = pytest.mark.skipif(not os.path.exists(PY), reason="the strategy environment is not present")

DAY = 86_400
SCRIPT = """
import json, sys
sys.path.insert(0, sys.argv[1])
import chain
cases = json.load(open(sys.argv[2]))
out = []
for cur, spans, drop, add in cases:
    known = sorted((set(m for a, b in spans for m in range(a, b, 60)) - set(drop)) | set(add))
    out.append(list(chain.LiveChain._history_held(cur, known)) + [len(known)])
json.dump({"history_days": chain.HISTORY_DAYS, "answers": out}, open(sys.argv[3], "w"))
"""


def held(tmp_path, cases):
    """`_history_held(cur, known)` for each case (cur, [[from, to) spans of minutes], minutes dropped, minutes added),
    computed by the wrapper's own function in the strategy interpreter."""
    (tmp_path / "check.py").write_text(SCRIPT)
    (tmp_path / "cases.json").write_text(json.dumps(cases))
    r = subprocess.run([PY, "-I", "-B", str(tmp_path / "check.py"), WRAPPER, str(tmp_path / "cases.json"), str(tmp_path / "out.json")],
                       capture_output=True, text=True, timeout=120, env={})
    assert r.returncode == 0, r.stderr[-2000:]
    got = json.loads((tmp_path / "out.json").read_text())
    assert got["history_days"] == qualify.HISTORY_DAYS == 63
    return [tuple(x) for x in got["answers"]]


def test_the_wrapper_counts_the_needed_minutes_themselves_never_rows_and_moves_its_window_at_utc_midnight(tmp_path):
    day = 1_800_000_000 // DAY * DAY                          # an invented UTC day (15 January 2027)
    noon, late, nxt = day + 12 * 3600, day + DAY - 60, day + DAY
    first = day - 63 * DAY - 60                               # the minute before the sixty-three whole days
    first2 = nxt - 63 * DAY - 60
    hole = day - 5 * DAY + 600
    cases = [
        (noon, [[first, noon]], [], []),                      # 0 whole
        (noon, [[first, noon]], [hole], []),                  # 1 one minute missing, five days back
        (noon, [[first, noon]], [hole], [first - 60]),        # 2 as many rows as needed: an older minute in the missing one's place
        (noon, [[first, noon]], [hole], [hole + 1, hole + 59]),   # 3 minutes off the grid fill nothing
        (noon, [[first, noon]], [first], []),                 # 4 the preceding minute alone missing
        (noon, [[first, noon]], [noon - 60], []),             # 5 the minute that closed last missing
        (noon, [], [], []),                                   # 6 nothing held
        (late, [[first, late]], [], []),                      # 7 the last minute of the day
        (nxt, [[first2, nxt]], [], []),                       # 8 the first minute of the next day, on exactly its own window
        (nxt, [[first, nxt]], [], []),                        # 9 ... and on the longer history that was whole the day before
        (late, [[first2, late]], [], []),                     # 10 a history beginning at the NEW day's window: not whole a minute earlier
        (noon, [[first, noon], [noon, noon + 600]], [], []),  # 11 minutes at or after the current one are not history
        (day, [[first, day]], [], []),                        # 12 00:00: sixty-three days and the minute before them
        (day + 60, [[first, day + 60]], [], []),              # 13 00:01
    ]
    got = held(tmp_path, cases)
    n = 63 * 1440 + 1
    assert got[0] == (n + 720, n + 720, None, n + 720)
    assert got[1] == (n + 720, n + 719, hole, n + 719)
    assert got[2] == (n + 720, n + 719, hole, n + 720)        # the rows number what is needed; the needed minute is still missing
    assert got[3] == (n + 720, n + 719, hole, n + 721)
    assert got[4] == (n + 720, n + 719, first, n + 719)
    assert got[5] == (n + 720, n + 719, noon - 60, n + 719)
    assert got[6] == (n + 720, 0, first, 0)
    assert got[7] == (n + 1439, n + 1439, None, n + 1439)
    assert got[8] == (n, n, None, n)
    assert got[9] == (n, n, None, n + 1440)
    assert got[10] == (n + 1439, n - 1, first, n - 1 + 0) and got[10][1] == (late - first2) // 60     # a day's minutes short, from the old window's first
    assert got[11][:3] == (n + 720, n + 720, None)
    assert got[12] == (n, n, None, n) and got[13] == (n + 1, n + 1, None, n + 1)
    # the engine's own arithmetic of the minutes needed (the judge restates it from the market's open; the kit copies it)
    for (cur, *_), answer in zip(cases, got):
        assert answer[0] == qkit.minutes_needed(cur) == qualify.HISTORY_DAYS * 1440 + 1 + (cur % DAY) // 60
    assert (qkit.minutes_needed(day), qkit.minutes_needed(day + 12 * 3600), qkit.minutes_needed(day + 23 * 3600 + 45 * 60), qkit.minutes_needed(late)) == (
        90721, 91441, 92146, 92160)


def test_a_row_of_the_wrapper_with_a_minute_short_is_a_fault_of_the_judge_whatever_its_value(tmp_path):
    """From the wrapper's count to the judge: a market whose every scheduled second has a finite, on-time value computed
    on a history ONE minute short does not count, and the judge names the missing minute the wrapper named."""
    day = 1_800_000_000 // DAY * DAY
    open_s = day + 12 * 3600
    first = day - 63 * DAY - 60
    hole = day - 20 * DAY + 4200
    (need, have, missing, _rows), = held(tmp_path, [(open_s, [[first, open_s]], [hole], [])])
    assert (need - have, missing) == (1, hole)
    market = {"ticker": "KXBTC15M-TEST", "phase": "paper", "open_ts": open_s * 1000, "close_ts": (open_s + 900) * 1000}
    short = qkit.qualified(dict(market), history_short={s: (1, hole) for s in range(900)})
    assert short["qualification"]["history"]["at_open"] == {"minutes_needed": need, "minutes_held": have, "first_minute_missing_s": missing}
    reasons = qualify.judge(short, "paper")
    assert [part for part, _ in reasons] == ["model", "history"]
    assert "with a finite value 898, on time 898, on a whole history 0" in reasons[0][1]
    assert f"{have} of the {need} minutes" in reasons[1][1] and f"the first missing begins at {hole}" in reasons[1][1]
    assert qualify.judge(qkit.qualified(dict(market)), "paper") == []
