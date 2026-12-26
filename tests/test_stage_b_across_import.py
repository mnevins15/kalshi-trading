"""A qualifying Stage B proof across a model import, an approval and a reopen (Prompt 23, section 2).

Stage B's record (`prodcheck.db`, the sender's own folder on a migrated server) and the model's records (the artifacts
folder) are separate files, written by separate commands. Shown here on the in-process mock exchange with a made-up
archive: importing and approving a model leaves the proof's file byte for byte as it was. The pilot's gate still reads
the proof as passed, and the data key's recheck finds it valid. The import code never names Stage B's record. An
install is `tests/test_stage_b_upgrade.py`: a proof made by 3588cc0's own code reads the same after the update.
"""
from __future__ import annotations

import hashlib
import inspect
import os

from test_importer import build
from test_stage_b_recovery import DataKey, attempt

from kalshi_trading import importer
from kalshi_trading import ledger as L
from kalshi_trading.modes import pilot_live, prodcheck, stage_b_recovery as rec


def digest(path) -> str:
    with open(path, "rb") as fh:
        return hashlib.sha256(fh.read()).hexdigest()


def test_a_model_import_and_approval_leave_a_qualifying_proof_as_it_was(tmp_path):
    ex, led, _fees, _clock, r = attempt(tmp_path)
    assert r["fill_confirmed"] and prodcheck.stage_b_passed(led) and ex.create_calls == 1
    assert rec.recheck(DataKey(ex), led, by="test")["verdict"] == "valid"
    path = str(tmp_path / "prodcheck.db")
    led.close()
    before = digest(path)
    assert not os.path.exists(path + "-wal") or os.path.getsize(path + "-wal") == 0

    art = tmp_path / "artifacts"
    art.mkdir()
    z, outer = build(tmp_path)
    assert importer.import_archive(z, f"EXPECTED_SHA256={outer}", str(art))["status"] == "EXTRACTED_PENDING_REVIEW"
    importer.approve(str(art), outer, "owner")

    assert digest(path) == before                                       # not a byte changed
    again = L.Ledger(path, readonly=True)
    try:
        assert prodcheck.stage_b_passed(again)
    finally:
        again.close()
    assert pilot_live.evidence(str(tmp_path), 0)["gate_kw"]["stage_b_passed"] is True
    led2 = L.Ledger(path, writer=True, clock=_clock)
    try:
        assert rec.recheck(DataKey(ex), led2, by="test")["verdict"] == "valid"   # the data key's reads alone
    finally:
        led2.close()
    assert ex.create_calls == 1                                          # nothing was sent again
    assert "prodcheck" not in inspect.getsource(importer)
