"""P2 (Prompt 17): the BTC pilot's own record of its authorized run and its cumulative budget, beside its ledger and
independent of it (`pilot_record.py`).

REPRODUCED FIRST, before the record existed (tests/test_restore_evidence.py at e645b11, "THE LIMITATION"): a pilot
ledger deleted, or restored alone from before its use, showed nothing spent, and another market previewed with a fresh
$5 as if no pilot had run. Here, every such case is refused by the record, before any preview, arm or reservation.

Every exchange is the in-process mock. The pilot runs through its rehearsal (`pilot_run.Rehearsal`: the same preview,
phrase, arm, engine and record as the real pilot, none of the BTC gates), and once through the isolated sender in this
process (test_sender's World: the route a real BTC pilot takes). These are tests of the record's code, not of a
machine: what no local file can see (a restore of the whole folder or machine) is shown as the limitation it is.
"""
from __future__ import annotations

import gc
import json
import os
import shutil
import time
from decimal import Decimal as D

import pytest

from kalshi_trading import ledger as L
from kalshi_trading import pilot_record as pr
from kalshi_trading.modes import pilot, pilot_run, standin
from kalshi_trading.modes.pilot_run import Rehearsal
from test_sender import World, Peer, at_open, blocks, finish, gates, start  # noqa: F401 - gates is a fixture
from test_stage_b_record import _restore, _snapshot

T0 = standin.T0_S
TK = standin.TICKER
OTHER = "SYN15M-B"


class Crash(BaseException):
    """The process dies here: no `except Exception` of the engine sees it (as with a kill or a power cut)."""


@pytest.fixture
def rehearsal(tmp_path):
    made = []

    def _make(sub="state"):
        r = Rehearsal(standin.scenario(), str(tmp_path / sub), standin.ScriptedStrategy, ticker=TK, label=pilot_run.STANDIN_LABEL)
        made.append(r)
        return r
    yield _make
    for r in made:
        r.close()


def _start(r: Rehearsal, snaps: dict | None = None, where: str | None = None) -> dict:
    """`Rehearsal.start`, step by step, with a consistent copy of the ledger after each step when asked."""
    def snap(name):
        if snaps is not None:
            snaps[name] = os.path.join(where, name + ".db")
            _snapshot(r.ledger.path, snaps[name])
    r.strategy = r._strategy()
    r.ledger = L.Ledger(os.path.join(r.state_dir, r.name + ".db"), writer=True, clock=r.clock)
    r.ledger.set_meta("baseline_cash", r.baseline_cash)
    snap("empty")
    r.preview = pilot.preview(r.ex, None, r.ledger, r.artifacts_dir, ticker=r.ticker, account=r.ACCOUNT,
                              end_ts=r.market["close_ts"], rehearsal=True, model_pin=r.strategy.MODEL_PIN)
    r.run_id = r.preview["run_id"]
    snap("previewed")
    permit, stored = pilot.arm(r.ex, None, r.ledger, r.artifacts_dir, run_id=r.run_id, approval=r.preview["approval_phrase"], account=r.ACCOUNT)
    snap("armed")
    r.actual = pilot.session(r.ex, r.ledger, r.fees, permit, stored, stop_file=r.stop_file,
                             model_pin=r.strategy.MODEL_PIN, required_margin=r.strategy.required_margin)
    r._market_run()
    return r.preview


def _preview(r, led, ticker):
    if ticker != TK and ticker not in r.ex.markets:
        r.ex.add_market(ticker, category="Synthetic", title="another synthetic market", close_ts=r.market["close_ts"])
    return pilot.preview(r.ex, None, led, r.artifacts_dir, ticker=ticker, account=r.ACCOUNT, end_ts=r.market["close_ts"],
                         rehearsal=True, model_pin="x")


def _gone(path):
    gc.collect()
    for suffix in ("", "-wal", "-shm"):
        if os.path.exists(path + suffix):
            os.remove(path + suffix)


def _client_ids(led):
    return [i["client_order_id"] for i in led.intents()]


# ------------------------------------------------------------------------------------- the reproduction, fixed
def test_a_pilot_ledger_deleted_or_restored_alone_is_no_longer_a_fresh_budget_for_any_market(rehearsal, tmp_path):
    r = rehearsal()
    snaps: dict = {}
    os.makedirs(tmp_path / "snaps")
    p = _start(r, snaps, str(tmp_path / "snaps"))
    for t in range(r.first_s, T0 + 62):                           # two qualifying seconds, two orders
        r.step(t)
    assert r.ex.create_calls == 2
    sent = _client_ids(r.ledger)
    path = r.ledger.path
    record = pr.path_for(path)
    assert os.path.basename(record) == r.name + "-run.record" and not os.path.basename(record).startswith(r.name + ".db")
    assert [e["kind"] for e in pr.entries(path)] == ["armed", "reserved", "reserved"]
    assert [e["client_order_id"] for e in pr.entries(path)[1:]] == sent      # each order was on the record before it was reserved
    r.crash()
    rec = r.restart()                                             # a restart stops the pilot for good and rearms nothing
    assert rec["pilot_stopped"] == "restart" and rec["record"]["lost"] == []
    [(run_id, run)] = rec["record"]["runs"].items()
    assert run_id == p["run_id"] and run["armed"]["ticker"] == TK and [o["client_order_id"] for o in run["orders"]] == sent
    for ticker in (TK, OTHER):
        with pytest.raises(pilot.PilotBlocked, match="already been used"):
            _preview(r, r.ledger, ticker)
    r.ledger.close()
    r.ledger = None
    # the pilot ledger deleted (a missing one is made anew), or restored alone from before the arm or before its first use
    for case in ("deleted", "empty", "previewed"):
        _gone(path)
        if case != "deleted":
            _restore(snaps[case], path)
        led = L.Ledger(path, writer=True, clock=r.clock)
        try:
            assert led.intents() == [] and not led.get_meta("pilot_stopped")          # nothing spent, as far as the ledger knows
            for ticker in (TK, OTHER):                                               # the same market, or a switch to another
                with pytest.raises(pilot.PilotBlocked, match="shows the initial pilot armed") as e:
                    _preview(r, led, ticker)
                assert "does not hold 2 order(s)" in str(e.value) and all(c in str(e.value) for c in sent), case
            if case == "previewed":                       # the earlier, still unconsumed authorization arms nothing either
                with pytest.raises(pilot.PilotBlocked, match="shows the initial pilot armed"):
                    pilot.arm(r.ex, None, led, r.artifacts_dir, run_id=p["run_id"], approval=p["approval_phrase"], account=r.ACCOUNT)
            # and a session the old permit might still name refuses before its reservation (the record's own check)
            assert pr.lost(led) and [e["client_order_id"] for e in pr.lost(led)] == sent
        finally:
            led.close()
    # restored alone from after the arm: its own marks refuse it, and the record lists what it lacks
    _gone(path)
    _restore(snaps["armed"], path)
    led = L.Ledger(path, writer=True, clock=r.clock)
    try:
        with pytest.raises(pilot.PilotBlocked, match="already been used"):
            _preview(r, led, OTHER)
        assert any("does not hold 2 order(s)" in b for b in pr.blockers(led))
    finally:
        led.close()
    assert r.ex.create_calls == 2                                 # nothing more was sent, at any step


def test_the_limitation_a_whole_folder_restore_is_not_seen_by_the_record(rehearsal, tmp_path):
    """No claim that a local file can detect a rollback of the whole folder or machine: the record goes back with
    the ledger. What stands then is the owner's off-machine note (docs/EXECUTION_KEY.md section 10), Kalshi's order
    history (the client order ids below), a fresh preview and its phrase, and the STOP switches only the owner clears."""
    r = rehearsal()
    folder = r.state_dir
    os.makedirs(folder, exist_ok=True)
    before = str(tmp_path / "folder-before")
    shutil.copytree(folder, before)                               # the whole folder, before the pilot's first use
    _start(r)
    for t in range(r.first_s, T0 + 62):
        r.step(t)
    assert r.ex.create_calls == 2
    sent = _client_ids(r.ledger)
    r.crash()
    gc.collect()
    shutil.rmtree(folder)
    shutil.copytree(before, folder)
    led = L.Ledger(os.path.join(folder, r.name + ".db"), writer=True, clock=r.clock)
    try:
        assert pr.entries(led.path) == [] and pr.blockers(led) == []
        q = _preview(r, led, OTHER)                               # THE LIMITATION: previewed with a fresh $5
        assert q["pilot_total_cap"] == str(pilot.PILOT_TOTAL_CAP)
        assert sorted(o.client_order_id for o in r.ex.orders.values()) == sorted(sent)   # what Kalshi's history would show
    finally:
        led.close()


# ------------------------------------------------------------------------------------- one run, one ceiling
def test_one_run_places_several_orders_each_on_the_record_under_one_total_ceiling(rehearsal):
    r = rehearsal()
    _start(r)
    for t in range(r.first_s, r.market["close_ts"] // 1000 + 3):
        r.step(t)
    intents = r.ledger.intents()
    assert r.ex.create_calls == len(intents) >= 3 and not r.ledger.halted()
    lines = pr.entries(r.ledger.path)
    assert [e["kind"] for e in lines] == ["armed"] + ["reserved"] * len(intents)
    assert [(e["intent_id"], e["client_order_id"], D(e["reserved"])) for e in lines[1:]] == \
        [(i["intent_id"], i["client_order_id"], D(i["reserved"])) for i in intents]
    assert sum(D(i["charged"]) for i in intents) <= pilot.PILOT_TOTAL_CAP
    assert lines[0]["caps"] == {"pilot": str(pilot.PILOT_TOTAL_CAP), "market": str(pilot.PER_MARKET_CAP)}
    assert pr.blockers(r.ledger) and pr.lost(r.ledger) == []


def test_the_first_cap_still_stops_the_pilot_normally_and_the_refused_order_is_not_recorded(rehearsal, monkeypatch):
    monkeypatch.setattr(pilot, "PILOT_TOTAL_CAP", D("1.50"))   # a smaller ceiling, to reach it in a short run
    r = rehearsal()
    _start(r)
    for t in range(r.first_s, r.market["close_ts"] // 1000 + 3):
        r.step(t)
    assert r.ex.create_calls == 2 and r.ledger.get_meta("pilot_stopped") == "cap" and not r.ledger.halted()
    assert [b["reason"] for b in r.ledger.blocked()][:1] == ["cap"]
    assert len(pr.entries(r.ledger.path)) == 3 and pr.lost(r.ledger) == []   # armed + the two orders sent
    assert sum(D(i["charged"]) for i in r.ledger.intents()) <= D("1.50")


# ------------------------------------------------------------------------------------- failures
def test_a_crash_between_the_record_line_and_the_reservation_spends_the_run_and_sends_nothing(rehearsal, monkeypatch):
    real = pr.reserve

    def then_die(*a, **kw):
        real(*a, **kw)
        raise Crash()
    r = rehearsal()
    _start(r)
    monkeypatch.setattr(pr, "reserve", then_die)
    with pytest.raises(Crash):
        for t in range(r.first_s, T0 + 62):
            r.step(t)
    assert r.ex.create_calls == 0
    [line] = [e for e in pr.entries(r.ledger.path) if e["kind"] == "reserved"]
    r.crash()
    monkeypatch.setattr(pr, "reserve", real)
    rec = r.restart()
    assert rec["record"]["lost"] == [line["client_order_id"]] and r.ledger.intents() == []
    for ticker in (TK, OTHER):
        with pytest.raises(pilot.PilotBlocked, match="already been used"):    # the restart stopped this ledger for good
            _preview(r, r.ledger, ticker)
    assert any("does not hold 1 order(s)" in b and line["client_order_id"] in b for b in pr.blockers(r.ledger))
    path = r.ledger.path                                          # and with the ledger gone too, the record alone refuses
    r.ledger.close()
    r.ledger = None
    _gone(path)
    led = L.Ledger(path, writer=True, clock=r.clock)
    try:
        for ticker in (TK, OTHER):
            with pytest.raises(pilot.PilotBlocked, match="does not hold 1 order"):
                _preview(r, led, ticker)
    finally:
        led.close()
    assert line["client_order_id"] not in {o.client_order_id for o in r.ex.orders.values()}  # never reached the exchange
    assert r.ex.create_calls == 0


def test_a_record_that_cannot_be_written_at_arm_arms_nothing(rehearsal, monkeypatch):
    def fail(*a, **kw):
        raise OSError("no space left on device")
    monkeypatch.setattr(pr, "_append", fail)
    r = rehearsal()
    with pytest.raises(pilot.PilotBlocked, match="armed nothing: the pilot's record could not be written"):
        _start(r)
    assert r.ledger.get_meta("pilot_stopped").startswith("the pilot's record could not be written")
    assert r.actual is None and r.ex.create_calls == 0              # no permit, no session
    monkeypatch.undo()
    with pytest.raises(pilot.PilotBlocked):                       # the authorization was consumed: the phrase arms nothing
        pilot.arm(r.ex, None, r.ledger, r.artifacts_dir, run_id=r.run_id, approval=r.preview["approval_phrase"], account=r.ACCOUNT)
    with pytest.raises(pilot.PilotBlocked, match="already been used"):
        _preview(r, r.ledger, TK)


def test_a_record_that_cannot_be_written_before_an_order_sends_nothing_and_halts(rehearsal, monkeypatch):
    r = rehearsal()
    _start(r)

    def fail(*a, **kw):
        raise OSError("no space left on device")
    monkeypatch.setattr(pr, "_append", fail)
    for t in range(r.first_s, T0 + 62):
        r.step(t)
    assert r.ex.create_calls == 0
    [i] = r.ledger.intents()
    assert i["status"] == L.UNSENT and D(i["charged"]) == 0
    assert r.ledger.halted().startswith("witness: OSError") and r.ledger.get_meta("pilot_stopped") == "fault"


@pytest.mark.parametrize("case", ["removed", "replaced", "garbled", "unreadable", "another run"])
def test_a_record_removed_replaced_or_unreadable_mid_run_stops_the_next_order(rehearsal, case):
    r = rehearsal()
    _start(r)
    path = pr.path_for(r.ledger.path)
    for t in range(r.first_s, T0 + 61):                           # the first order
        r.step(t)
    assert r.ex.create_calls == 1
    lines = open(path).read().splitlines()
    if case == "removed":
        os.remove(path)
    elif case == "replaced":
        open(path, "w").write(lines[0] + "\n")                    # its armed line only
    elif case == "garbled":
        open(path, "a").write("not a line this engine writes\n")
    elif case == "unreadable":
        os.remove(path)
        os.mkdir(path)
    else:
        a = json.loads(lines[0])
        open(path, "a").write(json.dumps(dict(a, run_id="another")) + "\n")
    r.step(T0 + 61)                                               # the second qualifying second
    assert r.ex.create_calls == 1                                 # nothing more was sent
    assert r.ledger.halted() and r.ledger.halted().startswith("witness: ") and r.ledger.get_meta("pilot_stopped") == "fault"
    assert [i["status"] for i in r.ledger.intents()][-1] == L.UNSENT
    if case in ("garbled", "unreadable"):
        assert any(b.endswith("nothing more is previewed or armed") for b in pr.blockers(r.ledger))


def test_the_record_refuses_another_market_another_run_and_an_unarmed_run(tmp_path):
    led = L.Ledger(str(tmp_path / "pilot.db"), writer=True)
    try:
        for scope in ("pilot:R", f"market:{TK}"):
            led.ensure_budget(scope, D("5"))
        scopes = {"pilot:R": D("5"), f"market:{TK}": D("5")}
        intent = dict(intent_id="i1", client_order_id="kt-i1", ticker=TK, side="yes", reserved="0.60")
        with pytest.raises(pr.RecordRefused, match="does not show run R armed"):
            pr.reserve(led, intent, scopes, run_id="R", ticker=TK)
        pr.armed(led, run_id="R", ticker=TK, account="acct", env="mock", preview_hash="h", caps={"pilot": D("5")}, ts=0, rehearsal=True)
        with pytest.raises(pr.RecordRefused, match="already shows"):           # one run per record, ever
            pr.armed(led, run_id="R2", ticker=OTHER, account="acct", env="mock", preview_hash="h", caps={}, ts=0, rehearsal=True)
        with pytest.raises(pr.RecordRefused, match=f"armed for {TK}, not {OTHER}"):
            pr.reserve(led, dict(intent, ticker=OTHER), scopes, run_id="R", ticker=TK)
        with pytest.raises(pr.RecordRefused, match="cannot take"):             # a reservation the caps refuse is not written
            pr.reserve(led, dict(intent, reserved="5.01"), scopes, run_id="R", ticker=TK)
        pr.reserve(led, intent, scopes, run_id="R", ticker=TK)
        assert [e["kind"] for e in pr.entries(led.path)] == ["armed", "reserved"]
        with pytest.raises(pr.RecordRefused, match="does not hold 1 order"):   # the reservation never committed
            pr.reserve(led, dict(intent, intent_id="i2", client_order_id="kt-i2"), scopes, run_id="R", ticker=TK)
    finally:
        led.close()


def test_the_record_is_named_after_its_ledger_so_a_rehearsal_and_the_pilot_never_share_one(tmp_path):
    assert pr.path_for(str(tmp_path / "pilot.db")) == str(tmp_path / "pilot-run.record")
    assert pr.path_for(str(tmp_path / "rehearsal-1a2b.db")) == str(tmp_path / "rehearsal-1a2b-run.record")
    reh = L.Ledger(str(tmp_path / "rehearsal-1a2b.db"), writer=True)
    pr.armed(reh, run_id="R", ticker=TK, account="a", env="mock", preview_hash="h", caps={}, ts=0, rehearsal=True)
    reh.close()
    led = L.Ledger(str(tmp_path / "pilot.db"), writer=True)
    try:
        assert pr.blockers(led) == []                             # a rehearsal's record is not the pilot's
    finally:
        led.close()


# ------------------------------------------------------------------------------------- the real route
def test_the_isolated_sender_keeps_the_record_and_its_deleted_ledger_reopens_no_budget(tmp_path, gates):
    w = World(tmp_path)
    p = w.preview()
    peer = Peer(w, hold=True)                                     # sent at its decision, the clock held (`test_sender.HeldMono`)
    t, box = start(w, p, peer)
    at_open(w, 1.0)
    peer.todo.put(dict(second_s=w.open_s + 1))
    end = time.monotonic() + 10
    while not peer.outcomes() and time.monotonic() < end:
        time.sleep(0.02)
    from kalshi_trading.modes import link
    peer.todo.put(lambda pr_: {"v": link.VERSION, "type": "done", "session": pr_.hello["session"], "result": None})
    box = finish(w, t, box, peer)
    assert "error" not in box, box.get("error")
    assert w.ex.create_calls == 1, json.dumps(dict(out=box["out"], blocked=blocks(w)), default=str)[:6000]
    db = os.path.join(w.state, "pilot.db")
    lines = pr.entries(db)
    assert [e["kind"] for e in lines] == ["armed", "reserved"] and lines[0]["rehearsal"] is False and lines[0]["run_id"] == p["run_id"]
    assert oct(os.stat(pr.path_for(db)).st_mode & 0o777) == "0o600"
    _gone(db)                                                     # the sender's pilot ledger deleted
    with pytest.raises(pilot.PilotBlocked, match="shows the initial pilot armed"):
        w.preview()
    assert w.ex.create_calls == 1


def test_status_shows_the_record_beside_a_ledger_read_only(rehearsal):
    from kalshi_trading import cli
    r = rehearsal()
    _start(r)
    for t in range(r.first_s, T0 + 61):
        r.step(t)
    before = open(pr.path_for(r.ledger.path)).read()
    ledgers = cli._ledgers_status(r.state_dir)["ledgers"]
    assert ledgers[r.name + ".db"]["pilot_run_record"] == dict(runs=[r.run_id], orders=1, lost=[])
    assert len(ledgers) > 1 and all(v["pilot_run_record"] is None for k, v in ledgers.items() if k != r.name + ".db")   # the paper ledger has none
    assert open(pr.path_for(r.ledger.path)).read() == before      # read only
