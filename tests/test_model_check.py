"""Prompt 22: one tested way to verify the frozen model version, and to see a separately validated later version
beside it without changing the release under test.

`kt model-check` reads files only: no network, no strategy process, nothing written. It checks that:
- the owner's approval pins one artifact;
- every file of that artifact still matches its manifest;
- its import record matches;
- parity was verified for this artifact, this manifest and the wrapper as it is now.
It prints the model pin each run records (`client.Core.MODEL_PIN`). Any other imported artifact is listed as a
candidate that unlocks nothing.

Every archive here is made up (tests/test_parity_record.py makes them).
"""
import json
import os

import pytest

from test_parity_record import _candidate, art, parity_stand_in  # noqa: F401  (fixtures)
from kalshi_trading import cli, importer as im
from kalshi_trading.strategy import ModelNotAvailable
from kalshi_trading.strategy_a import client


def _check(cfg, capsys) -> tuple[int, str]:
    capsys.readouterr()
    rc = cli.main(["--config", str(cfg), "model-check"])
    return rc, capsys.readouterr().out


def _snapshot(d) -> dict:
    return {os.path.join(r, f): (os.stat(os.path.join(r, f)).st_mtime_ns, os.stat(os.path.join(r, f)).st_size)
            for r, _, fs in os.walk(d) for f in fs}


def test_model_check_passes_on_the_approved_verified_artifact_and_prints_the_pin_each_run_records(art, capsys):
    d, v1, cfg, _ = art
    before = _snapshot(d)
    rc, out = _check(cfg, capsys)
    assert rc == 0 and "MODEL CHECK: PASS" in out
    pin = f"strategy-a-v1 outer={v1[:16]} config={'c' * 16} model={'m' * 16} chain-test:{client.wrapper_sha256()[:12]}"
    assert f"model pin: {pin}" in out
    assert "3 file(s) re-hashed against the manifest: unchanged" in out
    assert "real money: NOT in the approval's scope" in out and "other imported artifacts: none" in out
    assert _snapshot(d) == before                                             # it writes nothing


def test_a_candidate_beside_it_changes_nothing_and_unlocks_nothing(art, parity_stand_in, capsys):
    d, v1, cfg, tmp_path = art
    v2 = _candidate(tmp_path, d)
    client.run_parity(str(d), v2)
    rc, out = _check(cfg, capsys)
    assert rc == 0 and "MODEL CHECK: PASS" in out and f"outer={v1[:16]}" in out
    assert f"{v2[:16]}: imported, NOT approved: it unlocks nothing (its parity report: PASS, offline evaluation only)" in out
    with pytest.raises(ModelNotAvailable, match="name the digest"):         # with two imports, parity names its artifact
        client.run_parity(str(d))
    held = (d / "APPROVED_MODEL.json").read_bytes()
    with pytest.raises(FileExistsError):                                      # a second approval cannot replace the first
        im.approve(str(d), v2, "owner")
    assert (d / "APPROVED_MODEL.json").read_bytes() == held


@pytest.mark.parametrize("break_it, why", [
    ("payload", "no longer matches its manifest"),
    ("wrapper", "the wrapper changed since parity was verified"),
    ("parity_other", "parity was verified for another artifact"),
    ("no_parity", "parity is not verified"),
    ("no_pin", "no approved model"),
])
def test_model_check_fails_on_any_mismatch_and_says_which(art, capsys, break_it, why):
    d, v1, cfg, _ = art
    ver = d / "PARITY_VERIFIED.json"
    if break_it == "payload":
        pin = json.loads((d / "APPROVED_MODEL.json").read_text())
        f = os.path.join(pin["path"], "frozen", "model.json")
        os.chmod(f, 0o644)
        with open(f, "a") as fh:
            fh.write(" ")
    elif break_it == "wrapper":
        ver.write_text(json.dumps(dict(json.loads(ver.read_text()), wrapper_sha256="0" * 64)))
    elif break_it == "parity_other":
        ver.write_text(json.dumps(dict(json.loads(ver.read_text()), outer_sha256="f" * 64)))
    elif break_it == "no_parity":
        ver.unlink()
    elif break_it == "no_pin":
        (d / "APPROVED_MODEL.json").unlink()
    rc, out = _check(cfg, capsys)
    assert rc == 1 and "MODEL CHECK: FAIL" in out and why in out, out


def test_model_check_needs_no_network_and_no_strategy_process(art, capsys, monkeypatch):
    d, _, cfg, _ = art

    def nothing(*a, **k):
        raise AssertionError("model-check started a process or opened a connection")
    monkeypatch.setattr(client.subprocess, "Popen", nothing)
    monkeypatch.setattr(client.subprocess, "run", nothing)
    monkeypatch.setattr(client, "Worker", nothing)
    rc, out = _check(cfg, capsys)
    assert rc == 0, out
