"""Prompt 21, item 2, reproduced on the installed base, 8665c1d, with that commit's own code and its own test rig.

A copy of 8665c1d's src/, tests/, deploy/ and pyproject.toml (`git archive`) runs one probe in a child pytest, on a
disposable migrated server behind the strict stand-in exchange (that commit's tests/test_prodcheck_review.py `Host`):
  1. Stage B switched on in the configuration file, then a preview, which stores its approval;
  2. Stage B switched off and on again by two direct edits, back to the very same bytes, with no command between;
  3. both STOP switches removed, and the execute.
On 8665c1d the execute exits 0 and the stand-in receives one order. This checkout refuses the same sequence before
any request (tests/test_stage_b_switch.py, the `stage-b-review (preview)` CI job).

The probe prints facts only, never a run id or a phrase. It needs 8665c1d in this clone: the minimal CI job's shallow
clone skips it, and the check-update job runs it with the full history, where a skip fails the job."""
from __future__ import annotations

import io
import json
import os
import pathlib
import subprocess
import sys
import tarfile

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1]
BASE = "8665c1d4053392660f0112cbec91abb14de4d019"

PROBE = '''
import json
import kalshi_trading
from test_prodcheck_review import Host


def test_the_base_executes_an_approval_made_before_an_off_on_cycle(tmp_path, monkeypatch, capsys):
    host = Host(tmp_path, monkeypatch)            # migrated; both Stage A passed; Stage B off; both STOP switches set
    host.switch(True)
    on = host.cfg.read_bytes()
    rc, p = host.preview_now("0.15")
    assert rc == 0, p
    host.switch(False)                            # off by a direct edit of the configuration file ...
    host.switch(True)                             # ... and on again: the same bytes, no command run between
    same = host.cfg.read_bytes() == on
    host.stops(False)
    n = len(host.k.log)
    rc, out, err = host.run("kt-exec", "prodcheck", "execute", "--run-id", p["run_id"],
                            "--approve", p["approval_phrase"])
    host.stops(True)
    host.switch(False)
    writes = [(m, path) for _k, m, path, *_ in host.k.log[n:] if m != "GET"]
    with capsys.disabled():
        print("BASE-REPRO " + json.dumps(dict(code=kalshi_trading.__file__, same_bytes=same, execute_exit=rc,
                                              writes=writes), sort_keys=True))
'''


def _base_tree(dest: pathlib.Path) -> None:
    r = subprocess.run(["git", "-C", str(ROOT), "archive", "--format=tar", BASE,
                        "src", "tests", "deploy", "pyproject.toml"], capture_output=True)
    if r.returncode != 0:
        pytest.skip("the installed commit is not in this clone")
    with tarfile.open(fileobj=io.BytesIO(r.stdout)) as t:
        t.extractall(dest, filter="data")


def test_on_8665c1d_an_approval_outlives_stage_b_switched_off_and_on_again_and_its_order_is_sent(tmp_path):
    base = tmp_path / "base"
    _base_tree(base)
    (base / "tests" / "test_base_probe.py").write_text(PROBE)
    env = {k: v for k, v in os.environ.items() if not k.startswith(("KALSHI_", "PYTEST_"))}
    env.update(KT_OFFLINE="1", PYTHONDONTWRITEBYTECODE="1")
    run = subprocess.run([sys.executable, "-m", "pytest", "-p", "no:cacheprovider", "-q", "-s",
                          "tests/test_base_probe.py"], cwd=base, env=env, capture_output=True, text=True, timeout=300)
    assert run.returncode == 0, run.stdout[-3000:] + run.stderr[-3000:]
    line = next(x for x in run.stdout.splitlines() if x.startswith("BASE-REPRO "))
    got = json.loads(line.removeprefix("BASE-REPRO "))
    assert pathlib.Path(got["code"]).resolve().is_relative_to(base.resolve())    # 8665c1d's code ran, not this one
    assert got["same_bytes"] is True and got["execute_exit"] == 0
    assert got["writes"] == [["POST", "/portfolio/events/orders"]]                 # the one order reached the stand-in
    print(f"8665c1d: {line}")
