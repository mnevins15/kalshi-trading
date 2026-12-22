"""The look-backs of `strategy_a/lookback.py` against the frozen code's own text. Needs the imported handoff; skipped
without it. Reads source text only: nothing of the handoff is imported or run here."""
import glob
import json
import os

import pytest

from kalshi_trading.strategy_a import lookback

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
RECORDS = sorted(glob.glob(os.path.join(ROOT, "artifacts", "IMPORT_RECORD-*.json")))
HAVE = bool(RECORDS) and os.path.exists(os.path.join(ROOT, ".venv-strategy", "bin", "python"))
private = pytest.mark.skipif(not HAVE, reason="the private handoff or the strategy environment is not present")


def frozen(path: str) -> str:
    with open(RECORDS[0]) as fh:
        rec = json.load(fh)
    base = rec["extracted_to"] if os.path.isabs(rec["extracted_to"]) else os.path.join(ROOT, rec["extracted_to"])
    with open(os.path.join(base, "frozen", "src", "kalshi_research", path)) as fh:
        return fh.read()


@private
def test_the_index_hour_and_the_thirty_second_flow_are_the_frozen_code_s_own():
    struct = frozen("e018/struct.py")
    assert "grid = np.arange(0, 61)[None, :] * 60" in struct and "for col, k in ((0, 15), (1, 60)):" in struct
    assert lookback.INDEX_S == 60 * 60 == 3600                      # the sixty 60-second moves of the 1-hour mean end at t ... t - 3600 s
    policy = frozen("e021/policy.py")
    assert "flow of the last 30 seconds" in policy and "flow_30: float" in policy
    assert lookback.FLOW_S == 30
    table = frozen("replay/table.py")
    assert "the sixty one-second index values stamped in the minute BEFORE its close, [close - 60 s, close)" in table
    assert 60 <= lookback.INDEX_S                                   # the strike's sixty lie inside the index's hour
