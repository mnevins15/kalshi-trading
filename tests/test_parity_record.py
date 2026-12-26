"""Prompt 22: evaluating a candidate model must never change the release under test.

Reproduced first: a parity run of a candidate (a later version, imported beside the approved one and not approved)
deleted the approved artifact's PARITY_VERIFIED.json. That blocked the release under test until `kt parity` was run on
it again. It failed safe, but evaluating the candidate changed the release's state. Now only a run of the same
artifact withdraws its own earlier pass; a record that cannot be read is withdrawn by any run.

Every archive here is made up, and the parity process is a stand-in that writes a passing report: the frozen code is
never run, and no private handoff file is read.
"""

import json
import subprocess
import sys

import pytest

from test_importer import build
from kalshi_trading import importer as im
from kalshi_trading.strategy import ModelNotAvailable
from kalshi_trading.strategy_a import client


def _files(tag: str) -> dict:
    return {"STRATEGY.md": f"# s {tag}".encode(), "frozen/model.json": f'{{"v": "{tag}"}}'.encode(),
            "reference/strategy_a_reference/decision.py": b"x = 1\n"}


@pytest.fixture
def art(tmp_path):
    """v1 imported, approved, and recorded as parity-verified, as a complete passing `kt parity` run records it."""
    d = tmp_path / "artifacts"
    d.mkdir()
    z1, v1 = build(tmp_path, files=_files("v1"), name="v1.zip")
    rec = im.import_archive(z1, f"EXPECTED_SHA256={v1}", str(d))
    im.approve(str(d), v1, "owner")
    payload = client.verify_payload(rec["extracted_to"])
    verified = {"outer_sha256": v1, "manifest_sha256": payload["manifest_sha256"], "wrapper": "chain-test", "wrapper_sha256": client.wrapper_sha256(),
                "policy": "test", "config_digest": "c" * 64, "model_digest": "m" * 64, "btc_parity_verified": True,
                "approval_scope": list(im.LIMITED_SCOPE), "at": 0}
    (d / "PARITY_VERIFIED.json").write_text(json.dumps(verified))
    cfg = tmp_path / "kt.toml"
    cfg.write_text(f'state_dir = "{tmp_path / "state"}"\nartifacts_dir = "{d}"\n')
    return d, v1, cfg, tmp_path


def _candidate(tmp_path, d) -> str:
    z2, v2 = build(tmp_path, files=_files("v2"), name="v2.zip")
    im.import_archive(z2, f"EXPECTED_SHA256={v2}", str(d))
    return v2


@pytest.fixture
def parity_stand_in(monkeypatch):
    """`run_parity` with its process replaced: a report that passes, complete. The arithmetic checks read fixtures the
    made-up archives do not have, so they pass too. The rest of `run_parity` runs as it is."""
    def run(cmd, **kw):
        out = cmd[cmd.index("--out") + 1]
        with open(out, "w") as fh:
            json.dump({"result": "PASS", "complete": True, "wrapper": "chain-test", "policy": "test", "config_digest": "c" * 64,
                       "model_digest": "m" * 64}, fh)
        return subprocess.CompletedProcess(cmd, 0, "", "")
    monkeypatch.setattr(client, "isolation", lambda: ([], "stand-in"))
    monkeypatch.setattr(client, "strategy_python", lambda repo_root=None: sys.executable)
    monkeypatch.setattr(client.subprocess, "run", run)
    monkeypatch.setattr(client, "engine_checks", lambda artifact: {"result": "PASS"})


def test_reproduced_a_candidate_s_parity_run_kept_the_approved_artifact_s_verified_parity(art, parity_stand_in):
    """BEFORE the fix this failed: the candidate's run, not approved and so never verified, removed the approved
    artifact's PARITY_VERIFIED.json. Now only a run of the same artifact withdraws its own earlier pass."""
    d, v1, _, tmp_path = art
    v2 = _candidate(tmp_path, d)
    before = (d / "PARITY_VERIFIED.json").read_bytes()
    r = client.run_parity(str(d), v2)
    assert r["result"] == "PASS" and r["btc_parity_verified"] is False and r["why_not_verified"] == ["the owner has not approved this artifact"]
    assert (d / "PARITY_VERIFIED.json").read_bytes() == before                 # the release under test is as it was
    assert json.loads((d / "APPROVED_MODEL.json").read_text())["outer_sha256"] == v1
    assert (d / f"PARITY_REPORT-{v2[:16]}.json").exists()


def test_a_failed_run_of_the_approved_artifact_still_withdraws_its_own_pass(art, parity_stand_in, monkeypatch):
    d, v1, _, _ = art
    monkeypatch.setattr(client, "engine_checks", lambda artifact: {"result": "FAIL"})
    r = client.run_parity(str(d), v1)
    assert r["btc_parity_verified"] is False and not (d / "PARITY_VERIFIED.json").exists()


def test_an_unreadable_parity_record_is_withdrawn_by_the_next_run_whatever_artifact_it_is_for(art, parity_stand_in):
    d, _, _, tmp_path = art
    (d / "PARITY_VERIFIED.json").write_text("{not json")
    v2 = _candidate(tmp_path, d)
    client.run_parity(str(d), v2)
    assert not (d / "PARITY_VERIFIED.json").exists()
    with pytest.raises(ModelNotAvailable, match="parity is not verified"):
        client.start_verified(str(d))
