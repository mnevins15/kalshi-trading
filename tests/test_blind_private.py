"""Blind observation with the APPROVED strategy process (where it is installed; never in CI), on the handoff's synthetic
scenario: how large a market's record really is, and that the key opens every second's answer as the process gave it. What is
visible of a blind run is `test_blind.py`'s, which needs no private file."""
from __future__ import annotations

import collections
import json
import os

import pytest
from test_blind import keys  # noqa: F401 - the fixture: a key pair made for this test run
from test_series import HAVE, ROOT

from kalshi_trading import blind_log
from kalshi_trading.modes import blind, series, series_rehearsal, shadow
from kalshi_trading.strategy_a import client

pytestmark = pytest.mark.skipif(not HAVE, reason="the private handoff, its approval or the strategy environment is not present")


def test_a_whole_market_fits_its_record_three_times_over_and_the_key_opens_every_answer(tmp_path, monkeypatch, keys):  # noqa: F811
    said, packed, made = collections.defaultdict(dict), [], []
    step, compress = client.Core.step, blind_log.zlib.compress

    def keeps(self, ts):
        fresh, rows = self.stepped is None or ts // 1000 > self.stepped, step(self, ts)
        for ticker, row in (rows or {}).items() if fresh else ():
            said[ticker][ts // 1000] = json.loads(json.dumps(row))
        return rows

    def measured(data, level):
        packed.append(len(out := compress(data, level)))
        return out

    class Sealed(series.SeriesRun):
        def __init__(self, **kw):
            permit = shadow.ShadowPermit("blind-rehearsal", "prod", "acct", "SYN15M", 0, 1, "pin", False, "observe", None, False, True, keys.public)
            made.append(blind.Sealer(str(tmp_path), permit, kw["clock"]))
            made[0].start(note="a rehearsal")
            super().__init__(**{**kw, "label": None, "detail": None, "sink": None, "permits": ("blind",), "sealer": made[0]})
    monkeypatch.setattr(client.Core, "step", keeps)
    monkeypatch.setattr(blind_log.zlib, "compress", measured)
    monkeypatch.setattr(series_rehearsal, "SeriesRun", Sealed)
    monkeypatch.setattr(series_rehearsal, "rehearsal_problems", lambda out, *, phase: [])              # it reads the open report. A blind run has none
    out = series_rehearsal.rehearse(os.path.join(ROOT, "artifacts"), str(tmp_path / "state"), repo_root=ROOT, phase="observe")
    assert out["markets"] == [] and out["blind"] is True and "strategy_process" not in out
    made[0].write()                                              # (the rehearsal has no run around it that does, at the start of each second)
    markets = [r for _n, r, _why in blind_log.read_log(str(tmp_path / "blind-rehearsal.sealed"), keys.private) if r is not None and r["kind"] == "market"]
    assert len(markets) == 2 and all(r["report"]["result"] in ("yes", "no") for r in markets)
    for r in markets:
        rows = {x[0]: x[1] for x in r["seconds"]}
        assert rows == {t: said[r["ticker"]].get(t) for t in rows} and sum(v is not None for v in rows.values()) == 898
        assert sum(v["S3"] is not None for v in rows.values() if v is not None) > 100
    assert len(packed) == 3 and 100_000 < max(packed) < blind_log.BODY_BYTES // 3, packed                # measured on 1 January 2027: 120,238 and 159,146
