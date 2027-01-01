"""Prompt 22: Stage B's one attempt, made by 3588cc0's own code, then read after the update by this commit's code.

3588cc0 is the Prompt 21 candidate the owner may install, and may run Stage B on, before this commit. Each outcome
below is made in a process of its own that runs 3588cc0's `src` and `tests`, taken from this clone with `git archive`
(CI fetches the history for this: .github/workflows/ci.yml). That process uses 3588cc0's own Stage B rig: Stage A,
the preview and the one order, on its in-process mock exchange (tests/test_stage_b_recovery.py `attempt`). It leaves
the ledger, the witness file and the mock exchange's state, pickled, with BASE's own answers to every read the cases
can make of that state. A test here checks that this commit's code answers each of them the same from the pickle
(the mock's file may change; what the state BASE left answers may not). This commit's code then reads all of it:
- whether the attempt qualifies;
- whether it is used (a new preview says so);
- what recovery and a recheck of the proof conclude;
- that reading changed nothing in the record.

Nothing here reaches any exchange: every key is a made-up id, and every order is the mock's.
"""
import dataclasses
import inspect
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
from kalshi_trading.exchange import MarketInfo, MockExchange, OrderState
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



def plain(x):
    """A read's answer as plain values, the same in both commits' processes (this function's source runs in both)."""
    import dataclasses
    from decimal import Decimal
    if dataclasses.is_dataclass(x) and not isinstance(x, type):
        return {f.name: plain(getattr(x, f.name)) for f in dataclasses.fields(x)}
    if isinstance(x, dict):
        return {str(k): plain(v) for k, v in sorted(x.items(), key=lambda kv: str(kv[0]))}
    if isinstance(x, (list, tuple)):
        return [plain(v) for v in x]
    if isinstance(x, Decimal):
        return "D" + str(x)
    if x is None or isinstance(x, (str, int, float, bool)):
        return x
    if hasattr(x, "__dict__"):
        return {"__class__": type(x).__name__, **plain(vars(x))}
    return type(x).__name__ + ":" + str(x)


def reads(ex, ticker, client_ids):
    """Every read the cases' recovery and recheck can make of the mock exchange, in one fixed order, each answered on
    a copy of `ex` (reads move the mock's own counters) and made plain. Run by BASE's code before the pickle and by
    this commit's code after it."""
    import pickle
    import warnings
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", DeprecationWarning)          # itertools.count's pickling, on Python 3.13
        e = pickle.loads(pickle.dumps(ex))
    calls = [("get_market", (ticker,), {}), ("resting_orders", (ticker,), {}), ("get_position", (ticker,), {}),
             ("get_balance", (), {}), ("get_settlement", (ticker,), {}), ("historical_cutoff", (), {}),
             ("order_records", (ticker,), {}), ("order_records", (ticker,), {"historical": True}),
             ("fill_records", (), {"ticker": ticker}), ("fill_records", (), {"ticker": ticker, "historical": True}),
             ("get_fills", (), {"ticker": ticker})]
    calls += [("get_order", (oid,), {}) for oid in sorted(e.orders)]
    calls += [("find_order_by_client_id", (ticker, c), {}) for c in client_ids]
    out = {}
    for name, a, kw in calls:
        try:
            v = plain(getattr(e, name)(*a, **kw))
        except Exception as x:  # noqa: BLE001 - a refusal is an answer like any other
            v = "raised " + type(x).__name__
        out[f"{name} {list(a)} {sorted(kw.items())}"] = v
    return out


DRIVER = inspect.getsource(plain) + "\n\n" + inspect.getsource(reads) + r'''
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
import dataclasses
from kalshi_trading.exchange import MarketInfo, MockExchange, OrderState


def keep(name, ex, led, r):
    rows = [dict(i) for i in led.intents()]
    s = dict(code=str(here), stage_b_passed=prodcheck.stage_b_passed(led), halted=bool(led.halted()),
             statuses=[i["status"] for i in rows], filled=[str(i["filled_count"]) for i in rows],
             charged=[str(i["charged"]) for i in rows], proof=rec.proof(led), digest=sbr.digest(led),
             create_calls=ex.create_calls, armed=len(led.armed()), blocked=[b["reason"] for b in led.blocked()],
             witness=len(sbr.witness_entries(str(out / name))),
             execute={k: (v if isinstance(v, (bool, int, str, type(None))) else str(v)) for k, v in (r or {}).items()
                      if k in ("submitted", "fill_confirmed", "status", "engine_status", "position_reconciled")},
             client_ids=[i["client_order_id"] for i in rows],
             mock_attrs=sorted(vars(MockExchange())), market_fields=[f.name for f in dataclasses.fields(MarketInfo)],   # BASE's own
             order_fields=[f.name for f in dataclasses.fields(OrderState)])
    s["reads"] = reads(ex, R.PC, s["client_ids"])                    # BASE's own answers, before the pickle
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


# What this commit's mock exchange, market record and order record add since BASE.
# - For the fee evidence the BTC pilot reads (Prompt 24): the scheduled fee changes a test can list, and a market's
#   event with its fee override and waiver. Stage B reads none of them (it reads the series figures alone).
# - For the end of an order (Prompt 28): the fees an order's own record shows in all. An order whose record shows more
#   fees than its fills waits; one that shows none is judged by its fills, as before.
# - For the exchange-shard funding check (Prompt 30): the shard a market trades on, and what each of the exchange's
#   objects showed of it. A market record BASE left shows no shard, and that reads as "not known", never as shard 0:
#   recovery, the recheck and the proof do not use it, and a NEW preview on such a record refuses (the last test).
# A state BASE left has none of them; each must read as "nothing shown": no scheduled change, no event override, no
# waiver, no fee total, no shard. The test computes the additions from BASE's own lists (recorded by the BASE process)
# and requires them to be exactly these, so a later addition is looked at, not let by.
ADDED_MOCK_ATTRS = {"series_fee_changes", "event_fee_changes", "paused"}
ADDED_MARKET_FIELDS = {"event", "fee_type_override", "fee_multiplier_override", "fee_waiver_expiration",
                       "exchange_index", "shard_note"}
ADDED_ORDER_FIELDS = {"fees"}
ADDED_FIELDS = {MarketInfo: ADDED_MARKET_FIELDS, OrderState: ADDED_ORDER_FIELDS}


def as_base_saw(answers: dict) -> dict:
    """This commit's plain answers with the market and order fields added since BASE taken out, each first required to
    read as its default, "nothing shown" (a value there is a changed answer, and fails)."""
    out = {}
    for k, v in answers.items():
        for record, added in ADDED_FIELDS.items():
            fields = {f.name: f for f in dataclasses.fields(record)}
            if isinstance(v, dict) and set(v) == set(fields):
                shown = {f: v[f] for f in added}
                assert shown == {f: plain(fields[f].default) for f in added}, (k, shown)
                v = {f: x for f, x in v.items() if f not in added}
                break
        out[k] = v
    return out


def test_the_mock_exchange_left_by_the_base_commit_answers_every_read_the_same_after_the_update(made):
    """The mock exchange is pickled across the two commits. Its file may change: since 3588cc0 a test can have it report
    a series' fee figures (`add_market(fee_type=, fee_multiplier=)`, kept by `set_status` and `settle`; `MarketInfo`
    had both fields already), since Prompt 24 its scheduled fee changes and a market's event fee terms
    (`ADDED_MOCK_ATTRS`, `ADDED_MARKET_FIELDS`), since Prompt 28 an order's fees in all (`ADDED_ORDER_FIELDS`), and since
    31T whether the exchange is paused (`exchange_status`, which no recovery and no recheck asks).
    What may not change is what the state BASE left answers:
    - every attribute BASE's mock is made with is in it, and what this commit's mock is made with besides is exactly
      `ADDED_MOCK_ATTRS` (absent from the old state: no read the cases make uses them, as the read comparison shows);
    - every market record has every field BASE's `MarketInfo` declares, and this commit's adds exactly
      `ADDED_MARKET_FIELDS`, each read from an old record as its default (nothing shown); the same for every order
      record, BASE's `OrderState` and `ADDED_ORDER_FIELDS`;
    - each read the cases can make, answered by BASE's own code before the pickle and by this commit's code after it,
      is the same value, but for the added market and order fields, which must read as nothing shown (`as_base_saw`).
    The Stage B files that differ from BASE are listed for the report; the cases below read whatever this commit has."""
    differ = [f for f in STAGE_B_FILES
              if subprocess.run(["git", "-C", str(ROOT), "diff", "--quiet", BASE, "--", f], capture_output=True).returncode != 0]
    print("Stage B files changed since", BASE[:7], ":", differ or "none")
    made_with = set(vars(MockExchange()))
    fields = {f.name for f in dataclasses.fields(MarketInfo)}
    order_fields = {f.name for f in dataclasses.fields(OrderState)}
    for name, folder in sorted(made.items()):
        ex, s = _open(folder)
        base_with, base_fields, base_order_fields = set(s["mock_attrs"]), set(s["market_fields"]), set(s["order_fields"])
        assert base_with <= set(vars(ex)), (name, sorted(base_with - set(vars(ex))))
        assert made_with - base_with == ADDED_MOCK_ATTRS and made_with - set(vars(ex)) == ADDED_MOCK_ATTRS, (name, sorted(made_with - set(vars(ex))))
        assert base_fields <= fields and fields - base_fields == ADDED_MARKET_FIELDS, (name, sorted(fields - base_fields))
        for m in ex.markets.values():
            assert base_fields <= set(vars(m)), (name, sorted(base_fields - set(vars(m))))
            assert not (ADDED_MARKET_FIELDS & set(vars(m))), name
            assert m.fee_type_override is None and m.fee_multiplier_override is None and m.fee_waiver_expiration is None and m.event == ""
            assert m.exchange_index is None and m.shard_note == ""     # no shard shown: not known, and never read as 0
        assert base_order_fields <= order_fields and order_fields - base_order_fields == ADDED_ORDER_FIELDS, (name, sorted(order_fields - base_order_fields))
        assert len(ex.orders) == (0 if name in ("rejected", "stop_before_reserve") else 1), name
        for o in ex.orders.values():
            assert base_order_fields <= set(vars(o)) and not (ADDED_ORDER_FIELDS & set(vars(o))) and o.fees is None, name
        assert len(s["reads"]) >= 11, name
        assert as_base_saw(reads(ex, R.PC, s["client_ids"])) == s["reads"], name


def test_the_read_comparison_sees_a_changed_answer(made, monkeypatch):
    """The comparison above is not empty: this commit's mock answering one read differently is caught, and so is an
    added market field or an added order field that shows anything at all."""
    ex, s = _open(made["full"])
    assert as_base_saw(reads(ex, R.PC, s["client_ids"])) == s["reads"]
    with monkeypatch.context() as m:
        m.setattr(MockExchange, "get_position", lambda self, ticker: D("999"))
        assert as_base_saw(reads(ex, R.PC, s["client_ids"])) != s["reads"]
    (oid, order), = ex.orders.items()
    ex.orders[oid] = dataclasses.replace(order, fees=D("0.02"))                                   # (a frozen record: a changed copy)
    with pytest.raises(AssertionError, match="'fees': 'D0.02'"):
        as_base_saw(reads(ex, R.PC, s["client_ids"]))
    ex.orders[oid] = order
    ex.markets[R.PC] = dataclasses.replace(ex.markets[R.PC], fee_type_override="quadratic")
    with pytest.raises(AssertionError, match="fee_type_override"):
        as_base_saw(reads(ex, R.PC, s["client_ids"]))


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
        data, before = R.DataKey(ex), sbr.digest(led)
        look = rec.inspect(data, led)
        assert look.final and sbr.digest(led) == before              # shown: nothing has changed yet
        done, now = rec.apply(data, led, plan=look.code, by="The Owner")
        [x] = (out := rec.report(led, now, done))["intents"]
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
        # BASE's mock made a market without a close time. That is "not known", and a preview refuses on it before anything
        # is stored; the attempt stays unused.
        with pytest.raises(prodcheck.CheckRefused, match="close time could not be read from the exchange's answer"):
            _preview(ex, led)
        ex.markets[R.PC] = dataclasses.replace(ex.markets[R.PC], close_ts=4_102_444_800_000)
        # The market record in BASE's pickled mock predates the exchange-shard field too, so it shows no shard: the same.
        with pytest.raises(prodcheck.CheckRefused, match="exchange shard this market trades on could not be told"):
            _preview(ex, led)
        assert len(led.armed()) == 0 and ex.create_calls == 0 and list(led.intents()) == []
        # The real exchange shows both on every market it serves (this commit's mock does too, `add_market`), and says
        # whether it takes orders. The old mock is given the rest here, as this commit's would have made it, and nothing
        # else is changed.
        ex.markets[R.PC] = dataclasses.replace(ex.markets[R.PC], exchange_index=0, shard_note="market 0 (given by this test)")
        ex.paused = False
        p = _preview(ex, led)                                           # a fresh preview, a fresh phrase
        assert p["run_id"] and len(led.armed()) == 1 and ex.create_calls == 0 and p["exchange_shard"] == 0
    finally:
        led.close()
