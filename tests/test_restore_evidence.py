"""Prompt 16: what a restore of a ledger ALONE can hide, and what covers each budget.

Every exchange is the in-process mock; every key is a made-up id. Stage B runs through the real `kt prodcheck`
commands in-process (the Server harness of test_stage_b_record.py; who a command runs as is set by hand), the BTC
pilot through its rehearsal on the mock (the same preview, phrase, arm and engine; none of the BTC gates).

STAGE B (the unrelated $5 check). Its one attempt is spent once its intent exists, whatever follows (round 15R). What a
ledger restored alone from before an attempt cannot take back is the WITNESS (`stage_b_record.witness`), a line beside
the ledger, synced before anything is sent:
- an order that failed before any network send (the transport could not open its connection: NotSent) is UNSENT and
  charged nothing, and its witness line refuses the earlier copy, on either layout;
- THE BOUNDARY, since E2: the witness line is written and synced BEFORE the reservation's commit. A process that dies
  between the two leaves the witness line alone, and every later preview is refused, restored or not; one that dies
  just after the commit leaves both, and the earlier copy is refused the same way. Nothing was sent in either case.
  What remains unseen: a witness that could not be written at all (the attempt is then reserved, proven unsent, and
  halted, and the next preview is refused) AND a restore of the ledger alone from before it (both shown below).
- a restore of the ledger AND its witness is invisible to every local record
  (test_stage_b_record.py::test_a_whole_folder_restore_is_not_seen_by_any_local_record): independent evidence only
  (the off-host record, docs/EXECUTION_KEY.md section 10).

THE BTC PILOT. Its budget is covered by: a single-use ledger (any intent, arm or stop refuses another preview:
"budgets never reset"), scopes per run and per market reserved before every order, a fresh preview and phrase for
exactly one listed market that has not opened, a flat position and no resting order there on the exchange, a stop for
good at any restart, the revocation of every authorization at each start, and since P2 (Prompt 17) its own record
beside the ledger (`pilot_record.py`: the run, written at its arm, and each order, written before its reservation).
Reproduced here first, before the record: a pilot ledger restored alone from before its use (or missing: it is then
made anew) showed nothing spent, and another market previewed with a fresh $5. The record now refuses it, for the same
market and another (below; the record's own tests: test_pilot_record.py). What it cannot see is a restore of the whole
folder or machine (test_pilot_record.py::test_the_limitation_a_whole_folder_restore_is_not_seen_by_the_record): the
off-host record, Kalshi's order history and the owner's fresh approval stand then.
"""
import gc
import os
import re
import time
from decimal import Decimal as D

import pytest

from kalshi_trading import exchange, kalshi_client as kc, ledger as L, pilot_record, stage_b_record as sbr
from kalshi_trading.modes import pilot, pilot_run, standin
from kalshi_trading.modes.pilot_run import Rehearsal
from test_stage_b_record import PC2, Server, _migrated_with_stage_a, _restore, _snapshot
from test_stage_b_recovery import DataKey


@pytest.fixture
def srv(tmp_path, monkeypatch):
    """The data key reads (it can never write or sign the execution key's read: test_stage_b_recovery.DataKey); every
    other role is the mock exchange itself."""
    s = Server(tmp_path, monkeypatch)
    monkeypatch.setattr(kc, "connect", lambda env, repo_root=None, subaccount=0, role="data", **kw:
                        DataKey(s.ex) if role == "data" else s.ex)
    return s


class Crash(BaseException):
    """The process dies here: no `except Exception` of the engine sees it (as with a kill or a power cut)."""


def _layout(srv, layout):
    """Both Stage A checks made, then (the user Stage B runs as, its ledger, its folder): the installed layout, or the
    isolated sender's after the migration."""
    if layout == "unmigrated":
        assert srv.stage_a("kt")[0] == 0
        return "kt", srv.old_db, srv.old_dir
    _migrated_with_stage_a(srv)
    return "kt-exec", srv.new_db, srv.new_dir


def _no_network(srv):
    """The transport could not open its connection: NotSent before one byte was written (`kalshi_client`,
    `https_pool`). Returns the client ids it was asked to send."""
    asked = []

    def refused(req, **kw):
        asked.append(req.client_order_id)
        raise exchange.NotSent("the connection to the exchange could not be opened (ConnectionRefusedError); nothing was "
                               "written", halt=True)
    srv.mp.setattr(srv.ex, "create_order", refused)
    return asked


# --------------------------------------------------------------------------------------------- Stage B
@pytest.mark.parametrize("layout", ["unmigrated", "migrated"])
def test_an_order_that_failed_before_any_send_spends_the_attempt_and_its_witness_refuses_the_ledger_restored_alone(srv, layout):
    user, db, folder = _layout(srv, layout)
    before = srv.tmp / "before-the-attempt.db"
    _snapshot(db, before)                                         # the ledger as a snapshot taken before the attempt holds it
    srv.unstop()
    asked = _no_network(srv)
    srv.stage_b(user)
    gc.collect()
    led = srv.ledger(db, readonly=True)
    [row] = led.intents()
    assert len(asked) == 1 and srv.ex.create_calls == 0 and srv.ex.orders == {}      # asked once; the exchange saw nothing
    assert row["status"] == L.UNSENT and D(row["charged"]) == 0 and led.halted().startswith("handoff_transport")
    assert [w["intent_id"] for w in sbr.witness_entries(str(folder))] == [row["intent_id"]]
    led.close()
    rc, err = srv.preview(user, PC2)                              # spent: refused before anything is asked of the exchange
    assert rc == 2 and "already contains an order" in err
    _restore(before, db)                                          # the ledger alone, from before the attempt: no intent, no halt
    rc, err = srv.preview(user, PC2)
    assert rc == 2 and "the witness saw order(s)" in err and row["intent_id"] in err
    assert srv.stage_b_on_record(user) is False and len(asked) == 1 and srv.ex.create_calls == 0


@pytest.mark.parametrize("layout", ["unmigrated", "migrated"])
def test_a_crash_just_after_the_witness_line_leaves_the_attempt_spent_even_if_the_ledger_is_restored_alone(srv, monkeypatch, layout):
    """E2: the line is written before the reservation, so the process dies with no intent stored: refused already."""
    user, db, folder = _layout(srv, layout)
    before = srv.tmp / "before-the-attempt.db"
    _snapshot(db, before)
    srv.unstop()
    asked = _no_network(srv)
    real = sbr.witness

    def written_then_killed(*a, **k):
        real(*a, **k)
        raise Crash("killed just after the witness line was synced")
    monkeypatch.setattr(sbr, "witness", written_then_killed)
    with pytest.raises(Crash):
        srv.stage_b(user)
    monkeypatch.setattr(sbr, "witness", real)
    assert asked == [] and srv.ex.create_calls == 0               # killed before the transport was asked
    assert len(sbr.witness_entries(str(folder))) == 1
    led = srv.ledger(db, readonly=True)
    assert led.intents() == [] and led.charged("prodcheck") == 0   # E2: killed before its reservation
    led.close()
    rc, err = srv.preview(user, PC2)
    assert rc == 2 and "the witness saw order(s)" in err and "stopped between its witness line and its reservation" in err
    _restore(before, db)
    rc, err = srv.preview(user, PC2)
    assert rc == 2 and "the witness saw order(s)" in err


@pytest.mark.parametrize("layout", ["unmigrated", "migrated"])
def test_the_boundary_a_crash_just_after_the_reservation_commit_is_refused_restored_or_not(srv, monkeypatch, layout):
    """E2 closes the gap this test showed before it: the witness line is synced before the reservation's commit."""
    user, db, folder = _layout(srv, layout)
    before = srv.tmp / "before-the-attempt.db"
    _snapshot(db, before)
    srv.unstop()
    asked = _no_network(srv)
    real = L.Ledger.reserve

    def stored_then_killed(self, *a, **k):
        real(self, *a, **k)
        raise Crash("killed just after the reservation's commit")
    monkeypatch.setattr(L.Ledger, "reserve", stored_then_killed)
    with pytest.raises(Crash):
        srv.stage_b(user)
    monkeypatch.setattr(L.Ledger, "reserve", real)
    gc.collect()
    assert asked == [] and srv.ex.create_calls == 0
    led = srv.ledger(db, readonly=True)
    [row] = led.intents()
    assert row["status"] == L.RESERVED
    led.close()
    assert [w["intent_id"] for w in sbr.witness_entries(str(folder))] == [row["intent_id"]]   # written before the commit
    # unrestored: the attempt is spent; recovery (data key, read-only) shows it never reached the exchange, and its apply says so
    rc, err = srv.preview(user, PC2)
    assert rc == 2 and "already contains an order" in err
    rc, out, err = srv.run(user, "prodcheck", "recover")
    assert rc == 3 and "reserved less than ten minutes ago: its process may still be ending" in out and "--apply" not in out, out + err
    real_time = time.time
    monkeypatch.setattr(time, "time", lambda: real_time() + 11 * 60)
    rc, out, err = srv.run(user, "prodcheck", "recover")
    assert rc == 3 and "it was never sent" in out, out + err
    [code] = re.findall(r"--apply --plan ([0-9a-f]{12}) --by", out)
    led = srv.ledger(db, readonly=True)
    assert led.intents() == [row]                                 # shown, and nothing changed
    led.close()
    rc, out, err = srv.run(user, "prodcheck", "recover", "--apply", "--plan", code, "--by", "The Owner")
    assert rc == 0, out + err
    monkeypatch.setattr(time, "time", real_time)
    led = srv.ledger(db, readonly=True)
    assert [(r["status"], D(r["charged"])) for r in led.intents()] == [(L.UNSENT, 0)]
    led.close()
    # restored alone, from before the attempt: its witness line refuses the earlier copy (before E2: allowed, the gap)
    _restore(before, db)
    rc, err = srv.preview(user, PC2)
    assert rc == 2 and "the witness saw order(s)" in err and row["intent_id"] in err
    assert srv.ex.create_calls == 0 and asked == []


@pytest.mark.parametrize("layout", ["unmigrated", "migrated"])
def test_a_witness_that_could_not_be_written_spends_the_attempt_and_the_next_preview_is_refused(srv, monkeypatch, layout):
    """E2, the other failure: the witness line could not be written at all (a full disk). The attempt is reserved,
    proven unsent and halted; the next preview is refused by the ledger itself. THE LIMITATION, kept explicit: that
    ledger restored alone from before the attempt shows nothing, and no witness line exists to refuse it. Nothing was
    sent; only the owner's off-machine record (docs/EXECUTION_KEY.md section 10) shows that an attempt existed."""
    user, db, folder = _layout(srv, layout)
    before = srv.tmp / "before-the-attempt.db"
    _snapshot(db, before)
    srv.unstop()
    asked = _no_network(srv)                                      # any send would be counted here
    real = sbr.witness

    def full(*a, **k):
        raise OSError(28, "No space left on device")
    monkeypatch.setattr(sbr, "witness", full)
    srv.stage_b(user)
    monkeypatch.setattr(sbr, "witness", real)
    gc.collect()
    led = srv.ledger(db, readonly=True)
    [row] = led.intents()
    assert asked == [] and srv.ex.create_calls == 0               # never handed to the transport
    assert row["status"] == L.UNSENT and D(row["charged"]) == 0 and led.halted().startswith("witness: OSError")
    led.close()
    assert sbr.witness_entries(str(folder)) == []                 # nothing beside the ledger
    rc, err = srv.preview(user, PC2)                              # what the next preview sees
    assert rc == 2 and "already contains an order" in err
    _restore(before, db)                                          # THE LIMITATION: the ledger alone, from before the attempt
    rc, p = srv.preview(user, PC2)
    assert rc == 0 and p["approval_phrase"]                       # a fresh preview, as if no attempt had existed
    assert srv.ex.create_calls == 0


# --------------------------------------------------------------------------------------------- the BTC pilot
T0 = standin.T0_S
TK = standin.TICKER
OTHER = "SYN15M-B"                                                # another synthetic market, never traded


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


def test_what_covers_the_pilots_budget_and_a_pilot_ledger_restored_alone_now_opens_no_fresh_one(rehearsal, tmp_path):
    r = rehearsal()
    p = r.start()
    for t in range(r.first_s, T0 + 62):                           # two qualifying seconds, two orders
        r.step(t)
    assert r.ex.create_calls == 2
    spent = sum(D(i["charged"]) for i in r.ledger.intents())
    assert D("0") < spent <= pilot.PILOT_TOTAL_CAP
    path = r.ledger.path
    r.crash()
    rec = r.restart()                                             # a restart stops the pilot for good
    assert rec["pilot_stopped"] == "restart"
    # (1) the ledger is single use: no second preview, any market, and the old phrase arms nothing
    for ticker in (TK, OTHER):
        with pytest.raises(pilot.PilotBlocked, match="already been used"):
            pilot.preview(r.ex, None, r.ledger, "artifacts", ticker=ticker, account=r.ACCOUNT, end_ts=r.market["close_ts"],
                          rehearsal=True, model_pin="x")
    with pytest.raises(pilot.PilotBlocked):
        pilot.arm(r.ex, None, r.ledger, "artifacts", run_id=p["run_id"], approval=p["approval_phrase"], account=r.ACCOUNT)
    r.ledger.close()
    r.ledger = None
    gc.collect()
    # (2) the pilot ledger restored alone from before its use: here, the folder without it (a missing one is made anew)
    for suffix in ("", "-wal", "-shm"):
        if os.path.exists(path + suffix):
            os.remove(path + suffix)
    fresh = L.Ledger(path, writer=True, clock=r.clock)
    try:
        assert fresh.intents() == [] and not fresh.get_meta("pilot_stopped")      # nothing spent, as far as it knows
        # the earlier authorization is not in it: the old phrase arms nothing
        with pytest.raises(pilot.PilotBlocked, match="unknown pilot run id"):
            pilot.arm(r.ex, None, fresh, "artifacts", run_id=p["run_id"], approval=p["approval_phrase"], account=r.ACCOUNT)
        # BEFORE P2, THE LIMITATION: another market previewed with a fresh $5 as if no pilot had run (and the SAME market
        # stood only on the exchange's flat-position check). Now the pilot's own record refuses both, listing the orders
        # the ledger lacks for comparison with Kalshi's order history.
        r.ex.add_market(OTHER, category="Synthetic", title="another synthetic market", close_ts=r.market["close_ts"])
        sent = [e["client_order_id"] for e in pilot_record.entries(path) if e["kind"] == "reserved"]
        assert len(sent) == 2
        for ticker in (TK, OTHER):
            with pytest.raises(pilot.PilotBlocked, match="shows the initial pilot armed") as e:
                pilot.preview(r.ex, None, fresh, "artifacts", ticker=ticker, account=r.ACCOUNT, end_ts=r.market["close_ts"],
                              rehearsal=True, model_pin="x")
            assert "does not hold 2 order(s)" in str(e.value) and all(c in str(e.value) for c in sent)
        assert r.ex.create_calls == 2                             # nothing more was sent
    finally:
        fresh.close()
