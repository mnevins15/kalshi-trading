"""The offline safety tests, run on THIS machine for the build that is installed, and the record of that run.

The pilot's gate "successful safety tests" reads this record. It counts only while the code it was run for is the
code on disk: the record carries a hash of the engine's source and of the test files, and any change to either makes
it stale (`kt safety-check` again). The tests are the failure-injection tests of the order engine, the pipeline and
the pilot's run; all of them are offline (KT_OFFLINE=1, sockets blocked by the test harness) and none can reach an
exchange. Passing them shows that the safety rules hold in this build on this machine; it says nothing about a
market or about any real exchange.
"""
from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys

META_KEY = "safety_tests"
# The failure-injection tests: duplicate processes, lost acknowledgements, restarts, repeated approvals, partial
# fills, caps, stale data, wrong environments, the unreleased strategy, a missing fee schedule, the pilot's run.
SAFETY_TESTS = ("tests/test_engine_safety.py", "tests/test_guards_modes.py", "tests/test_pipeline.py", "tests/test_stages.py",
                "tests/test_shadow_auth.py", "tests/test_pilot_live.py")
ALSO_HASHED = ("tests/conftest.py", "tests/kit.py", "tests/test_series.py")
TIMEOUT_S = 1800


def repo_root_of_package() -> str:
    return os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))


def build_hash(repo_root: str | None = None) -> str:
    """One hash over the engine's source and the safety tests as they are on disk now."""
    root = repo_root or repo_root_of_package()
    pkg = os.path.dirname(os.path.abspath(__file__))
    files = []
    for folder, _, names in os.walk(pkg):
        files += [os.path.join(folder, n) for n in names if n.endswith(".py")]
    files += [os.path.join(root, t) for t in (*SAFETY_TESTS, *ALSO_HASHED)]
    h = hashlib.sha256()
    for path in sorted(files):
        rel = os.path.relpath(path, root)
        h.update(rel.encode() + b"\0")
        try:
            with open(path, "rb") as fh:
                h.update(hashlib.sha256(fh.read()).digest())
        except OSError:
            h.update(b"missing")                         # a test file that is not there is part of the answer
    return h.hexdigest()


def run(control_ledger, repo_root: str | None = None, *, runner=None) -> dict:
    """Run the safety tests in a process of their own and record the outcome in the control ledger. Offline: the
    child is started with KT_OFFLINE=1 and the test harness blocks every socket."""
    root = repo_root or repo_root_of_package()
    missing = [t for t in SAFETY_TESTS if not os.path.exists(os.path.join(root, t))]
    before = build_hash(root)
    if missing:
        rec = dict(passed=False, build=before, summary="test files missing: " + ", ".join(missing), tests=list(SAFETY_TESTS))
    else:
        cmd = [sys.executable, "-m", "pytest", "-o", "addopts=", "-q", "-p", "no:cacheprovider", *SAFETY_TESTS]
        env = {k: v for k, v in os.environ.items() if not k.startswith("KALSHI_")}
        env["KT_OFFLINE"] = "1"
        try:
            proc = (runner or subprocess.run)(cmd, cwd=root, env=env, capture_output=True, text=True, timeout=TIMEOUT_S)
            lines = [ln for ln in (proc.stdout or "").strip().splitlines() if ln.strip()]
            rec = dict(passed=proc.returncode == 0, build=before, summary=(lines[-1] if lines else "")[:300], tests=list(SAFETY_TESTS))
        except (OSError, subprocess.SubprocessError) as e:
            rec = dict(passed=False, build=before, summary=f"could not be run: {type(e).__name__}: {e}"[:300], tests=list(SAFETY_TESTS))
        if rec["passed"] and build_hash(root) != before:
            rec.update(passed=False, summary="the code changed while the tests ran; run them again")
    rec["at_ms"] = control_ledger.now()
    control_ledger.set_meta(META_KEY, json.dumps(rec, sort_keys=True))
    control_ledger.journal("safety_tests", rec)
    return rec


def blocker(control_ledger, repo_root: str | None = None) -> str | None:
    """Why the safety gate is closed; None when a passing run is on record for the code as it is on disk now."""
    raw = control_ledger.get_meta(META_KEY) if control_ledger is not None else None
    if not raw:
        return "safety: no record of a passing safety-test run for this build (`kt safety-check`)"
    rec = json.loads(raw)
    if not rec.get("passed"):
        return f"safety: the last safety-test run on record did not pass ({rec.get('summary') or 'no summary'})"
    if rec.get("build") != build_hash(repo_root):
        return "safety: the code changed since the safety tests passed; run `kt safety-check` again"
    return None
