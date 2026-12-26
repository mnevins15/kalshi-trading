"""The frozen fit itself on the boundaries of tests/test_options_interval.py: research's `e018.options.Book`, run in
the strategy environment with no network (`client.isolation`), on made-up trades placed a millisecond either side of
g - 24 h and g - 60 s. Needs the imported handoff and the strategy environment; skipped without them. Nothing of the
handoff is changed, and the trades are invented (an iv of 50 %, the strike at the index, so every trade is kept)."""
import glob
import json
import os
import subprocess
from datetime import datetime, timezone

import pytest

from kalshi_trading.strategy_a import client

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
RECORDS = sorted(glob.glob(os.path.join(ROOT, "artifacts", "IMPORT_RECORD-*.json")))
HAVE = bool(RECORDS) and os.path.exists(os.path.join(ROOT, ".venv-strategy", "bin", "python"))
private = pytest.mark.skipif(not HAVE, reason="the private handoff or the strategy environment is not present")

SCRIPT = r'''
import json, sys
sys.path.insert(0, sys.argv[1])
from strategy_a_reference import frozen
frozen.attach()
import numpy as np, pandas as pd
from kalshi_research.e018 import options as o
out = {}
for name, c in json.load(sys.stdin).items():
    rows = sorted(c["rows"])
    t = pd.DataFrame({"ts": np.array([r[0] for r in rows], np.int64), "expiry": np.array([r[1] for r in rows], np.int64)})
    t = t.assign(iv=0.5, index=90000.0, amount=0.1, strike=90000.0, call=True, buy=True, screen=True)
    b = o.Book(t)
    f = b.fit(int(c["expiry"]), int(c["g"])) if int(c["expiry"]) in b.by else None
    out[name] = {"fit": None if f is None else [int(f["n"]), int(f["window"])], "listed": b.listed(int(c["g"]))}
json.dump(out, sys.stdout)
'''


def ms(*a) -> int:
    return int(datetime(*a, tzinfo=timezone.utc).timestamp() * 1000)


H, DAY = 3_600_000, 86_400_000
G2355, G0000 = ms(2026, 12, 30, 23, 55), ms(2026, 12, 31)
E1, E2 = ms(2027, 1, 29, 8), ms(2027, 1, 8, 8)            # made-up expiries, 08:00 UTC


def frozen_fits(tmp_path, cases):
    with open(RECORDS[0]) as fh:
        rec = json.load(fh)
    base = rec["extracted_to"] if os.path.isabs(rec["extracted_to"]) else os.path.join(ROOT, rec["extracted_to"])
    script = tmp_path / "fit.py"
    script.write_text(SCRIPT)
    prefix, _how = client.isolation()
    p = subprocess.run([*prefix, os.path.join(ROOT, ".venv-strategy", "bin", "python"), "-I", str(script), os.path.join(base, "reference")],
                       input=json.dumps(cases), capture_output=True, text=True, env=client.clean_env(), timeout=120, cwd=str(tmp_path))
    assert p.returncode == 0, p.stderr[-2000:]
    return json.loads(p.stdout)


@private
def test_the_frozen_fit_reads_g_minus_24_h_plus_1_ms_to_g_minus_60_s_and_nothing_either_side(tmp_path):
    g = G0000
    seven_far = [[g - k * H, E1] for k in range(17, 24)]              # 17 to 23 hours old: only the 24-hour window holds them
    seven_near = [[g - k * 10 * 60_000, E1] for k in range(2, 9)]     # 20 to 80 minutes old: the 90-minute window
    got = frozen_fits(tmp_path, {
        "start: one at g - 24 h + 1 ms": dict(g=g, expiry=E1, rows=seven_far + [[g - DAY + 1, E1]]),
        "start: that one at g - 24 h": dict(g=g, expiry=E1, rows=seven_far + [[g - DAY, E1]]),
        "end: one at g - 60 s": dict(g=g, expiry=E1, rows=seven_near + [[g - 60_000, E1]]),
        "end: that one at g - 60 s + 1 ms": dict(g=g, expiry=E1, rows=seven_near + [[g - 60_000 + 1, E1]]),
        # the preceding grid time, 23:55, with its narrower windows thin: its value reads a trade stamped on 29 December
        "23:55 with a trade at 29 December 23:57": dict(g=G2355, expiry=E1, rows=[[G2355 - k * H, E1] for k in range(17, 24)] + [[ms(2026, 12, 29, 23, 57), E1]]),
        "23:55 without it": dict(g=G2355, expiry=E1, rows=[[G2355 - k * H, E1] for k in range(17, 24)]),
        # the choice of expiries reads older than any window: E2's only trade is on 5 December, yet it is listed first
        "listing": dict(g=g, expiry=E2, rows=seven_near + [[g - 60_000, E1], [ms(2026, 12, 5, 12), E2]]),
    })
    assert got["start: one at g - 24 h + 1 ms"]["fit"] == [8, 1440]           # (g - 24 h, ...]: 30 December 00:00:00.001 is read
    assert got["start: that one at g - 24 h"]["fit"] is None                  # 30 December 00:00:00.000 is not: seven remain
    assert got["end: one at g - 60 s"]["fit"] == [8, 90]                      # (..., g - 60 s]: 23:59:00.000 is read
    assert got["end: that one at g - 60 s + 1 ms"]["fit"] is None             # 23:59:00.001 is not, at any width
    assert got["23:55 with a trade at 29 December 23:57"]["fit"] == [8, 1440]
    assert got["23:55 without it"]["fit"] is None                             # so a record from 30 December cannot serve 23:55
    assert got["listing"]["listed"] == [E2, E1] and got["listing"]["fit"] is None
