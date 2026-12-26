"""Prompt 22: Stage B's one attempt, made by 3588cc0's own code, then read after the update by this commit's code.

3588cc0 is the Prompt 21 candidate the owner may install, and may run Stage B on, before this commit. Each outcome
below is made in a process of its own that runs 3588cc0's `src` and `tests`, taken from this clone with `git archive`
(CI fetches the history for this: .github/workflows/ci.yml). That process uses 3588cc0's own Stage B rig: Stage A,
the preview and the one order, on its in-process mock exchange (tests/test_stage_b_recovery.py `attempt`). It leaves
the ledger, the witness file and the mock exchange's state, pickled; `kalshi_trading/exchange.py` is the same file in
both commits, which a test here checks. This commit's code then reads all of it:
- whether the attempt qualifies;
- whether it is used (a new preview says so);
- what recovery and a recheck of the proof conclude;
- that reading changed nothing in the record.

Nothing here reaches any exchange: every key is a made-up id, and every order is the mock's.
"""
import json
import os
import pickle
import shutil
import subprocess
import sys
from decimal import Decimal as D
from pathlib import Path

import pytest

import test_stage_b_proof as P
import test_stage_b_recovery as R
from kalshi_trading import ledger as L, stage_b_record as sbr
from kalshi_trading.fees import FeeBook, FeeSchedule
from kalshi_trading.modes import prodcheck, stage_b_recovery as rec

ROOT = Path(__file__).resolve().parents[1]
BASE = "3588cc09a98f13d84ea62167367b99bda86d70ba"      # the Prompt 21 candidate
# The files Stage B's record is written and read with. A change to one since BASE needs this file's cases to pass on
# the new reading (they do not assume the files are the same; the list says which are).
STAGE_B_FILES = ("src/kalshi_trading/exchange.py", "src/kalshi_trading/ledger.py", "src/kalshi_trading/modes/prodcheck.py",
                 "src/kalshi_trading/modes/stage_b_recovery.py", "src/kalshi_trading/stage_b_record.py",
                 "src/kalshi_trading/stage_b_switch.py", "src/kalshi_trading/modes/prodread.py", "src/kalshi_trading/fees.py",
                 "src/kalshi_trading/keyscope.py", "src/kalshi_trading/engine.py")

DRIVER = r'''
import json, os, pickle, sys, warnings
from pathlib import Path
old, out = Path(sys.argv[1]).resolve(), Path(sys.argv[2])
import kalshi_trading
here = Path(kalshi_trading.__file__).resolve()
assert old in here.parents, f"not the old code: {here}"
from decimal import Decimal as D
import test_stage_b_recovery as R
from kalshi_trading import ledger as L, stage_b_record as sbr
from kalshi_trading.modes import prodcheck, prodread, stage_b_recovery as rec


def keep(name, ex, led, r):
    rows = [dict(i) for i in led.intents()]
    s = dict(code=str(here), stage_b_passed=prodcheck.stage_b_passed(led), halted=bool(led.halted()),
             statuses=[i["status"] for i in rows], filled=[str(i["filled_count"]) for i in rows],
             charged=[str(i["charged"]) for i in rows], proof=rec.proof(led), digest=sbr.digest(led),
             create_calls=ex.create_calls, armed=len(led.armed()), blocked=[b["reason"] for b in led.blocked()],
             witness=len(sbr.witness_entries(str(out / name))),
             execute={k: (v if isinstance(v, (bool, int, str, type(None))) else str(v)) for k, v in (r or {}).items()
                      if k in ("submitted", "fill_confirmed", "status", "engine_status", "position_reconciled")})
    led.close()
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", DeprecationWarning)          # itertools.count's pickling, on Python 3.13
        (out / name / "exchange.pickle").write_bytes(pickle.dumps(ex))
    (out / name / "summary.json").write_text(json.dumps(s, sort_keys=True, default=str))


CASES = {"full": {}, "partial": dict(book=((D("0.10"), D("0.5")),)), "zero": dict(limit="0.05"),
         "rejected": dict(fault="reject"), "unknown": dict(fault="lost_ack")}
for name, kw in CASES.items():
    (out / name).mkdir(parents=True)
    ex, led, _fees, _clock, r = R.attempt(out / name, **kw)
    keep(name, ex, led, r)

# STOP set after the approval and before anything is reserved: blocked, no order on record, nothing spent
name = "stop_before_reserve"
(out / name).mkdir(parents=True)
ex, led, fees, clock = R.rig(out / name)
assert prodread.read_check(ex, led, fees, account="acct", ticker=R.PC, sleep=lambda s: None)["passed"]
p = prodcheck.preview(ex, led, fees, ticker=R.PC, side="yes", count="1", limit="0.15", account="acct")
(out / name / "STOP").write_text("")
r = prodcheck.execute(ex, led, fees, run_id=p["run_id"], approval=p["approval_phrase"], account="acct",
                      stop_file=str(out / name / "STOP"))
os.unlink(out / name / "STOP")
keep(name, ex, led, r)
print("made by", here)
'''


def _base_in_clone() -> bool:
    return subprocess.run(["git", "-C", str(ROOT), "cat-file", "-e", f"{BASE}^{{commit}}"], capture_output=True).returncode == 0


@pytest.fixture(scope="module")
def made(tmp_path_factory):
    """BASE's src and tests in a folder of their own; the outcomes made there by BASE's code. {case: folder}"""
    if not _base_in_clone():
        pytest.fail(f"{BASE[:7]} is not in this clone: fetch the history (CI's checkout does: fetch-depth 0)")
    top = tmp_path_factory.mktemp("stage-b-upgrade")
    old = top / "base"
    old.mkdir()
    arch = subprocess.run(["git", "-C", str(ROOT), "archive", "--format=tar", BASE, "src", "tests"], capture_output=True, check=True)
    subprocess.run(["tar", "-x", "-C", str(old)], input=arch.stdout, check=True)
    driver = top / "driver.py"
    driver.write_text(DRIVER)
    out = top / "made"
    env = {k: v for k, v in os.environ.items() if not k.startswith(("KALSHI_", "PYTHONPATH"))}
    env.update(PYTHONPATH=os.pathsep.join([str(old / "src"), str(old / "tests")]), PYTHONDONTWRITEBYTECODE="1", KT_OFFLINE="1")
    r = subprocess.run([sys.executable, "-B", "-s", str(driver), str(old), str(out)], cwd=str(old / "tests"), env=env,
                       capture_output=True, text=True, timeout=300)
    assert r.returncode == 0, r.stdout + r.stderr
    assert f"made by {old.resolve()}" in r.stdout
    return {d.name: d for d in out.iterdir()}


def _open(folder: Path):
    """This commit's reading of what BASE left: the mock exchange as it stood, and the record (read-only, or a copy
    to write on, as recovery and the recheck write their own verdicts)."""
    ex = pickle.loads((folder / "exchange.pickle").read_bytes())
    return ex, json.loads((folder / "summary.json").read_text())


def _copy(folder: Path, tmp_path: Path) -> Path:
    dst = tmp_path / folder.name
    shutil.copytree(folder, dst)
    return dst


def _ledger(folder: Path, ex, *, writer=False):
    return L.Ledger(str(folder / "prodcheck.db"), writer=writer, readonly=not writer, clock=ex._clock)


def _preview(ex, led):
    fees = FeeBook([FeeSchedule("KXHIGHNY", D("0.07"), "t", "n/a", verified=True)], membership_confirmed=True)   # as the rig's
    return prodcheck.preview(ex, led, fees, ticker=R.PC, side="yes", count="1", limit="0.15", account="acct")


def test_the_outcomes_were_made_by_the_base_commit_s_own_code(made):
    assert sorted(made) == ["full", "partial", "rejected", "stop_before_reserve", "unknown", "zero"]
    for folder in made.values():
        s = json.loads((folder / "summary.json").read_text())
        assert "/base/src/kalshi_trading/" in s["code"] and "/base/" not in prodcheck.__file__


def test_which_stage_b_files_differ_from_the_base_commit_is_known():
    """The mock exchange is pickled across the two commits: its file must be the same in both. The others are listed
    as they are, for the report (the cases below read whatever this commit has)."""
    differ = [f for f in STAGE_B_FILES
              if subprocess.run(["git", "-C", str(ROOT), "diff", "--quiet", BASE, "--", f], capture_output=True).returncode != 0]
    assert "src/kalshi_trading/exchange.py" not in differ, "the mock exchange changed: its pickled state cannot be read across"
    print("Stage B files changed since", BASE[:7], ":", differ or "none")


@pytest.mark.parametrize("case, qualifies, status", [
    ("full", True, L.FILLED),
    ("partial", True, L.PARTIAL),
    ("zero", False, L.ZERO_FILL),
    ("rejected", False, L.REJECTED),
    ("unknown", False, L.UNKNOWN),
])
def test_an_attempt_made_before_the_update_reads_the_same_after_it_and_is_used(made, tmp_path, case, qualifies, status):
    """Read by this commit: qualifies exactly as BASE said; reading changes nothing (the record's digest); the one
    attempt is used, so a preview here is refused, whatever the outcome; nothing is written to the exchange."""
    ex, old = _open(made[case])
    assert old["statuses"] == [status] and old["stage_b_passed"] is qualifies and old["create_calls"] == 1
    assert old["witness"] == 1                                          # the witness line, written before the reservation
    led = _ledger(made[case], ex)
    try:
        assert prodcheck.stage_b_passed(led) is qualifies
        assert [i["status"] for i in led.intents()] == [status] and sbr.digest(led) == old["digest"]
        assert (rec.proof(led) is not None) is (status in (L.FILLED, L.PARTIAL)) and rec.proof(led) == old["proof"]
    finally:
        led.close()
    work = _copy(made[case], tmp_path)
    led = _ledger(work, ex, writer=True)
    try:
        with pytest.raises(prodcheck.CheckRefused, match="no second attempt is authorized|already contains an order"):
            _preview(ex, led)
        assert led.armed() == [] and ex.create_calls == 1
    finally:
        led.close()


def test_an_order_left_unknown_before_the_update_is_settled_after_it_read_only_and_never_resent(made, tmp_path):
    """Lost acknowledgment on BASE: UNKNOWN, halted. This commit's recovery reads the exchange with the data key, finds
    the order by its client id and settles it; it never writes an order. The halt stays the owner's to clear, then the
    attempt qualifies; it is still the only one."""
    ex, old = _open(made["unknown"])
    assert old["halted"] and old["proof"] is None
    work = _copy(made["unknown"], tmp_path)
    led = _ledger(work, ex, writer=True)
    try:
        data = R.DataKey(ex)
        out = rec.recover(data, led)
        [x] = out["intents"]
        assert x["now"] == L.FILLED and out["proof"]["proven"] and ex.create_calls == 1
        assert "create_order" not in data.calls and led.halted()
        assert prodcheck.stage_b_passed(led) is False                # halted: the owner's to clear
        led.clear_halt("the owner")
        assert prodcheck.stage_b_passed(led) is True
        with pytest.raises(prodcheck.CheckRefused, match="no second attempt is authorized|already contains an order"):
            _preview(ex, led)
    finally:
        led.close()


def test_a_fill_found_after_the_update_invalidates_a_proof_made_before_it(made, tmp_path):
    """A full fill proven on BASE; after the update the exchange shows a further fill for the same order. This commit's
    recheck (data key, read-only) finds it: the proof is invalid, durably, and the record halts."""
    ex, old = _open(made["full"])
    assert old["stage_b_passed"] is True
    work = _copy(made["full"], tmp_path)
    led = _ledger(work, ex, writer=True)
    try:
        [i] = led.intents()
        assert P.check(ex, led)["verdict"] == "valid"                 # unchanged: still valid after the update
        P.late_fill(ex, i["order_id"], "1")
        v = P.check(ex, led)
        assert v["verdict"] == "invalid" and led.halted() and prodcheck.stage_b_passed(led) is False
        assert ex.create_calls == 1
    finally:
        led.close()
    led = _ledger(work, ex)
    try:
        assert prodcheck.stage_b_passed(led) is False and P.invalid_id(led)   # persisted: a new process reads it so
    finally:
        led.close()


def test_a_stop_set_before_the_reservation_on_the_base_spent_nothing_and_a_fresh_preview_works_after_the_update(made):
    """In place, as the update leaves it: Stage B's switch is bound to its record where it was recorded, and a copy
    elsewhere voids it (Prompt 21: `stage_b_switch`), so this case opens the record BASE left, where BASE left it."""
    ex, old = _open(made["stop_before_reserve"])
    assert old["statuses"] == [] and old["create_calls"] == 0 and old["blocked"] == ["stop_switch"] and old["witness"] == 0
    assert old["armed"] == 0                                            # the approval was used up; nothing left armed
    led = _ledger(made["stop_before_reserve"], ex, writer=True)
    try:
        assert prodcheck.stage_b_passed(led) is False
        p = _preview(ex, led)                                           # a fresh preview, a fresh phrase
        assert p["run_id"] and len(led.armed()) == 1 and ex.create_calls == 0
    finally:
        led.close()
