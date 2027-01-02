"""Stage B's recorded switch (Prompt 21, item 2): every approval is bound to the generation of the switch it was made
in, and any switch-off voids it for good: `prodcheck off`, `disarm`, an emergency stop, a restart of the machine, or a
direct edit of the configuration file (even back to the very same bytes, with no command in between). All of it on the
mock exchange and temporary files; nothing here reaches a network.

The base (8665c1d) let such an approval through: an off/on cycle of the file by direct edits, then execute, sent the
order (tests/test_switch_base.py runs that on 8665c1d's own code; `test_prodcheck_review` keeps the closed case)."""
import contextlib
import io
import json
import os
import pathlib
import sqlite3
import time
from decimal import Decimal as D

import pytest

from conftest import Clock, FakeTerminal, stage_b_on
from kalshi_trading import cli, kalshi_client as kc, ledger as L, stage_b_record, stage_b_switch as sw
from kalshi_trading.engine import PermitError
from kalshi_trading.exchange import MockExchange
from kalshi_trading.fees import FeeBook, FeeSchedule
from kalshi_trading.modes import prodcheck, prodread

PC = "KXHIGHNY-TEST-1"


def rig(tmp_path):
    """Stage A passed and Stage B switched on (as `prodcheck on` records it) in a test record at tmp_path."""
    clock = Clock()
    ex = MockExchange(clock=clock)
    ex.add_market(PC, category="Climate and Weather", title="Highest temperature in NYC today?")
    ex.set_book(PC, yes_asks=[(D("0.10"), D("5"))])
    led = L.Ledger(str(tmp_path / "prodcheck.db"), writer=True, clock=clock)
    book = FeeBook([FeeSchedule("KXHIGHNY", D("0.07"), "t", "n/a", verified=True)], membership_confirmed=True)
    assert prodread.read_check(ex, led, book, account="acct", ticker=PC, sleep=lambda s: None)["passed"]
    cfg = stage_b_on(led, tmp_path)
    return ex, led, book, clock, cfg


def preview(ex, led, book):
    return prodcheck.preview(ex, led, book, ticker=PC, side="yes", count="1", limit="0.15", account="acct")


def execute(ex, led, book, p, tmp_path):
    return prodcheck.execute(ex, led, book, run_id=p["run_id"], approval=p["approval_phrase"], account="acct",
                             stop_file=str(tmp_path / "STOP"))


class Counted:
    """The mock behind a counter of every method called on it: each is a request the real client would make."""

    def __init__(self, ex):
        object.__setattr__(self, "_ex", ex)
        object.__setattr__(self, "calls", [])

    def __getattr__(self, name):
        v = getattr(self._ex, name)
        if not callable(v):
            return v

        def call(*a, **k):
            self.calls.append(name)
            return v(*a, **k)
        return call


def settle():
    """Past one step of a coarse file clock, as `prodcheck on` waits (stage_b_switch.SETTLE_NS)."""
    time.sleep(sw.SETTLE_NS / 1e9 + 0.005)


def row(led, run_id):
    return led.db.execute("SELECT consumed_ts, revoked_ts FROM authorizations WHERE run_id=?", (run_id,)).fetchone()


def other(led, clock):
    """A second connection to the record, as another command opens it (`prodcheck off` and `disarm` take no writer
    lock: they run while a preview or an execute holds it)."""
    return L.Ledger(led.path, clock=clock)


# ------------------------------------------------------------------------------------------------- direct edits
EDITS = {
    "off and on again, the same bytes": lambda f: (f.write_text(f.read_text().replace("enabled = true", "enabled = false")),
                                                   f.write_text(f.read_text().replace("enabled = false", "enabled = true"))),
    "rewritten with the same bytes": lambda f: f.write_bytes(f.read_bytes()),
    "touched only": lambda f: os.utime(f),
    "times put back by hand": lambda f: (lambda st: (f.write_bytes(f.read_bytes()),
                                                     os.utime(f, ns=(st.st_atime_ns, st.st_mtime_ns))))(os.stat(f)),
    "replaced by a copy (another inode)": lambda f: (f.with_name("copy").write_bytes(f.read_bytes()),
                                                     os.replace(f.with_name("copy"), f)),
    "an unrelated setting edited": lambda f: f.write_text(f.read_text() + "# a comment\n"),
}


@pytest.mark.parametrize("edit", sorted(EDITS))
def test_any_direct_edit_of_the_configuration_voids_the_approval_before_any_request(tmp_path, edit):
    ex, led, book, clock, cfg = rig(tmp_path)
    p = preview(ex, led, book)
    before = open(cfg, "rb").read()
    EDITS[edit](pathlib.Path(cfg))
    if edit != "an unrelated setting edited":
        assert open(cfg, "rb").read() == before                     # identical final settings
    api = Counted(ex)
    with pytest.raises(prodcheck.CheckRefused, match="changed after Stage B was switched on"):
        execute(api, led, book, p, tmp_path)
    assert api.calls == [] and ex.create_calls == 0                 # refused before any request
    assert led.intents() == [] and row(led, p["run_id"])["consumed_ts"] is None
    # The row stays armed (nothing could revoke it while no command ran), void: `prodcheck on` again revokes it.
    assert [r["run_id"] for r in led.armed()] == [p["run_id"]]
    stage_b_on(led, tmp_path)
    assert led.armed() == [] and row(led, p["run_id"])["revoked_ts"] is not None
    with pytest.raises(prodcheck.CheckRefused):
        execute(ex, led, book, p, tmp_path)
    assert ex.create_calls == 0


def test_the_files_change_time_is_what_sees_the_times_put_back(tmp_path):
    """A process can set a file's modification time to anything; its change time only the kernel sets (a root user
    stepping the clock back aside). `on` waits until the file's change time is SETTLE_NS old, so a later change carries a
    later time even on a filesystem keeping coarse times."""
    f = tmp_path / "c.toml"
    f.write_text("[prodcheck]\nenabled = true\n")
    a = sw.snapshot(str(f))["identity"]
    st = os.stat(f)
    settle()
    f.write_bytes(f.read_bytes())
    os.utime(f, ns=(st.st_atime_ns, st.st_mtime_ns))
    b = sw.snapshot(str(f))["identity"]
    assert (a["sha256"], a["size"], a["mtime_ns"], a["ino"]) == (b["sha256"], b["size"], b["mtime_ns"], b["ino"])
    assert a["ctime_ns"] != b["ctime_ns"]


def test_on_records_a_file_only_once_its_last_change_is_settled(tmp_path):
    f = tmp_path / "c.toml"
    f.write_text("[prodcheck]\nenabled = true\n")
    ctime = os.stat(f).st_ctime_ns
    t, slept = [ctime + 5_000_000], []

    def sleep(s):
        slept.append(s)
        t[0] += int(s * 1e9) + 1
    snap = sw._settled(str(f), lambda: t[0], sleep, sw.SETTLE_NS)
    assert len(slept) == 1 and abs(slept[0] - 0.015) < 1e-6 and snap["identity"]["ctime_ns"] == ctime
    with pytest.raises(sw.SwitchError, match="keeps changing"):
        sw._settled(str(f), lambda: ctime, lambda s: None, sw.SETTLE_NS)


def test_on_refuses_a_file_changed_later_than_the_clock_says_it_is_and_never_waits_that_out(tmp_path):
    f = tmp_path / "c.toml"
    f.write_text("[prodcheck]\nenabled = true\n")
    ctime, slept = os.stat(f).st_ctime_ns, []
    with pytest.raises(sw.SwitchError, match="the clock was set back"):
        sw._settled(str(f), lambda: ctime - 3600 * 10**9, slept.append, sw.SETTLE_NS)     # the clock set an hour back
    assert slept == []
    t = [ctime - sw.SETTLE_NS // 2]                                  # a few milliseconds back: waited out, a step at a time
    def sleep(x):
        slept.append(x)
        t[0] += int(x * 1e9) + 1
    assert sw._settled(str(f), lambda: t[0], sleep, sw.SETTLE_NS)["identity"]["ctime_ns"] == ctime
    assert slept and max(slept) <= sw.SETTLE_NS / 1e9


def test_the_switch_holds_only_in_the_record_it_was_recorded_in_as_it_was_then(tmp_path):
    """A rollback makes the engine user's old ledger the record again with whatever switch it held; a migration's
    claim or supersession, and a copy of the record elsewhere, change what the switch was recorded in. Each voids it."""
    assert sw.RECORD_MARKER == stage_b_record.META
    ex, led, book, clock, cfg = rig(tmp_path)
    assert sw.require(led)["record"] == sw.record_of(led)
    p = preview(ex, led, book)
    led.close()
    copy = tmp_path / "elsewhere"
    copy.mkdir()
    import shutil
    shutil.copy2(tmp_path / "prodcheck.db", copy / "prodcheck.db")
    moved = L.Ledger(str(copy / "prodcheck.db"), writer=True, clock=clock)
    try:
        with pytest.raises(sw.SwitchError, match="not the one its switch was recorded in"):
            sw.require(moved)
    finally:
        moved.close()
    led = L.Ledger(str(tmp_path / "prodcheck.db"), writer=True, clock=clock)
    sw.require(led, generation=p["switch_generation"])                # unchanged: it still holds where it was recorded
    stage_b_record._write_marker(led, dict(role=stage_b_record.AUTHORITATIVE, id="m-test", ts=1, claimed_ts=1,
                                           by="a test: a migration's claim", superseded="/elsewhere", superseded_digest="d",
                                           previous=None))
    api = Counted(ex)
    with pytest.raises(prodcheck.CheckRefused, match="a migration or a rollback since"):
        execute(api, led, book, p, tmp_path)
    assert api.calls == [] and ex.create_calls == 0 and led.intents() == []
    led.close()


# ------------------------------------------------------------------------------------------------- the operator's off
def test_off_revokes_every_open_approval_for_good_and_on_again_does_not_bring_one_back(tmp_path):
    ex, led, book, clock, cfg = rig(tmp_path)
    g = sw.state(led)["generation"]
    p = preview(ex, led, book)
    assert p["switch_generation"] == g
    st, n = sw.switch_off(led, by="prodcheck off")
    assert (st["state"], st["generation"], n) == ("off", g + 1, 1) and row(led, p["run_id"])["revoked_ts"] is not None
    stage_b_on(led, tmp_path)                                       # the same file, the same bytes, switched on again
    assert sw.state(led)["generation"] == g + 2
    api = Counted(ex)
    with pytest.raises(prodcheck.CheckRefused, match=f"generation {g} of Stage B's switch"):
        execute(api, led, book, p, tmp_path)
    assert api.calls == [] and ex.create_calls == 0 and led.intents() == []
    journal = [json.loads(r["body"]) for r in led.db.execute("SELECT body FROM journal WHERE kind='stage_b_switch' ORDER BY id")]
    assert [(j["state"], j["generation"], j["revoked"]) for j in journal][-2:] == [("off", g + 1, 1), ("on", g + 2, 0)]


def test_preview_and_execute_refuse_while_the_switch_is_off_or_was_never_recorded(tmp_path):
    ex, led, book, clock, cfg = rig(tmp_path)
    sw.switch_off(led, by="test")
    with pytest.raises(prodcheck.CheckRefused, match="switched off in its record"):
        preview(ex, led, book)
    fresh = L.Ledger(str(tmp_path / "fresh.db"), writer=True, clock=clock)
    assert prodread.read_check(ex, fresh, book, account="acct", ticker=PC, sleep=lambda s: None)["passed"]
    with pytest.raises(prodcheck.CheckRefused, match="never been switched on"):
        preview(ex, fresh, book)
    assert ex.create_calls == 0 and led.db.execute("SELECT COUNT(*) FROM authorizations").fetchone()[0] == 0


def test_a_legacy_approval_without_a_generation_is_refused_before_any_request_and_never_used(tmp_path):
    """An approval stored by an earlier version (8665c1d stores no generation): refused, not consumed, never used; the
    next `prodcheck on` (or `off`, `disarm`) revokes it."""
    ex, led, book, clock, cfg = rig(tmp_path)
    p = preview(ex, led, book)
    legacy = {k: v for k, v in p.items() if k not in ("preview_hash", "approval_phrase", "switch_generation")}
    legacy["run_id"] = "pc-1111111111111111"
    h = prodcheck._hash(legacy)
    led.create_authorization(run_id=legacy["run_id"], kind=prodcheck.KIND, preview_hash=h, account="acct", env=ex.env,
                             expires_ts=legacy["expires_ts"], preview=legacy)
    api = Counted(ex)
    with pytest.raises(prodcheck.CheckRefused, match="earlier version"):
        prodcheck.execute(api, led, book, run_id=legacy["run_id"], approval=prodcheck.phrase(legacy["run_id"], h),
                          account="acct", stop_file=str(tmp_path / "STOP"))
    assert api.calls == [] and ex.create_calls == 0
    assert led.intents() == [] and row(led, legacy["run_id"])["consumed_ts"] is None
    stage_b_on(led, tmp_path)
    assert row(led, legacy["run_id"])["revoked_ts"] is not None and led.armed() == []


def test_a_restart_of_the_machine_ends_the_switch_and_its_approvals(tmp_path, monkeypatch):
    ex, led, book, clock, cfg = rig(tmp_path)
    p = preview(ex, led, book)
    boot = tmp_path / "boot_id"
    boot.write_text("another-boot\n")
    monkeypatch.setattr(sw, "BOOT_ID_PATH", str(boot))
    api = Counted(ex)
    with pytest.raises(prodcheck.CheckRefused, match="before this machine last started"):
        execute(api, led, book, p, tmp_path)
    assert api.calls == [] and ex.create_calls == 0 and led.intents() == []
    assert sw.describe(led)["holds_now"] is False


def test_a_used_approval_is_never_used_again(tmp_path):
    ex, led, book, clock, cfg = rig(tmp_path)
    p = preview(ex, led, book)
    r = execute(ex, led, book, p, tmp_path)
    assert r["submitted"] and ex.create_calls == 1
    with pytest.raises(prodcheck.CheckRefused):
        execute(ex, led, book, p, tmp_path)
    assert ex.create_calls == 1


# ------------------------------------------------------------------------------------------------- off while they run
def test_off_during_a_previews_reads_stores_nothing(tmp_path, monkeypatch):
    ex, led, book, clock, cfg = rig(tmp_path)
    real = ex.get_market

    def during(*a, **k):
        sw.switch_off(other(led, clock), by="prodcheck off")
        monkeypatch.setattr(ex, "get_market", real)
        return real(*a, **k)
    monkeypatch.setattr(ex, "get_market", during)
    with pytest.raises(prodcheck.CheckRefused, match="nothing was stored"):
        preview(ex, led, book)
    assert led.db.execute("SELECT COUNT(*) FROM authorizations").fetchone()[0] == 0 and ex.create_calls == 0


def test_off_during_an_executes_reads_uses_nothing_and_sends_nothing(tmp_path, monkeypatch):
    ex, led, book, clock, cfg = rig(tmp_path)
    p = preview(ex, led, book)
    real = ex.get_market

    def during(*a, **k):
        sw.switch_off(other(led, clock), by="prodcheck off")
        monkeypatch.setattr(ex, "get_market", real)
        return real(*a, **k)
    monkeypatch.setattr(ex, "get_market", during)
    with pytest.raises(prodcheck.CheckRefused):
        execute(ex, led, book, p, tmp_path)
    r = row(led, p["run_id"])
    assert r["consumed_ts"] is None and r["revoked_ts"] is not None
    assert ex.create_calls == 0 and led.intents() == [] and stage_b_record.witness_entries(str(tmp_path)) == []


def test_off_between_the_approvals_use_and_the_reservation_blocks_and_spends_no_attempt(tmp_path, monkeypatch):
    """Off after the approval is used and before anything is reserved: the engine's pre-send check blocks it (Stage B's
    own reason, no halt), no intent, no witness line, no reservation. The approval is used; the attempt is not: after
    `prodcheck on` a new preview runs."""
    ex, led, book, clock, cfg = rig(tmp_path)
    p = preview(ex, led, book)
    real = led.consume_authorization

    def then_off(**kw):
        out = real(**kw)
        sw.switch_off(other(led, clock), by="prodcheck off")
        return out
    monkeypatch.setattr(led, "consume_authorization", then_off)
    r = execute(ex, led, book, p, tmp_path)
    assert r["submitted"] is False and r["reason"] and "switched off" in r["reason"]
    assert ex.create_calls == 0 and led.intents() == [] and stage_b_record.witness_entries(str(tmp_path)) == []
    assert led.halted() is None and [b["reason"] for b in led.blocked()] == ["stage_b_switch"]
    monkeypatch.setattr(led, "consume_authorization", real)
    stage_b_on(led, tmp_path)
    assert preview(ex, led, book)["switch_generation"] == sw.state(led)["generation"]


@pytest.mark.parametrize("what", ["prodcheck off", "a STOP switch set"])
def test_off_or_stop_after_the_reservation_is_seen_at_the_handoff_and_the_order_is_proven_unsent(tmp_path, monkeypatch, what):
    """After the witness line and the reservation, before one byte of the order is written: the last look at the
    transport refuses. UNSENT, the reservation released, the attempt used (it is on record), nothing sent, no halt."""
    ex, led, book, clock, cfg = rig(tmp_path)
    p = preview(ex, led, book)
    real = stage_b_record.witness

    def witness_then(*a, **k):
        out = real(*a, **k)
        if what == "prodcheck off":
            sw.switch_off(other(led, clock), by="prodcheck off")
        else:
            (tmp_path / "STOP").touch()
        return out
    monkeypatch.setattr(stage_b_record, "witness", witness_then)
    r = execute(ex, led, book, p, tmp_path)
    assert r["submitted"] is False and r["status"] == L.UNSENT and ex.create_calls == 0
    (it,) = led.intents()
    assert it["status"] == L.UNSENT and len(stage_b_record.witness_entries(str(tmp_path))) == 1
    assert (D(it["charged"]), D(it["filled_count"])) == (0, 0)       # nothing charged: the reservation released
    assert [b["reason"] for b in led.blocked()] == ["handoff_stage_b_switch"] and led.halted() is None
    (tmp_path / "STOP").unlink(missing_ok=True)
    with pytest.raises(prodcheck.CheckRefused, match="already contains an order"):
        preview(ex, led, book)                                      # one attempt: used, unsent; no second one


@pytest.mark.parametrize("what", ["a STOP switch set", "a signal"])
def test_a_stop_that_comes_while_the_last_look_reads_the_switch_stops_that_order_too(tmp_path, monkeypatch, what):
    """Reading the switch's record takes longest of the three: what comes meanwhile is asked for after it."""
    ex, led, book, clock, cfg = rig(tmp_path)
    p, real, told, at = preview(ex, led, book), sw.require, [], []

    def while_it_is_read(ledger, **kw):
        out = real(ledger, **kw)
        if stage_b_record.witness_entries(str(tmp_path)) and "db" not in kw:     # the order is on record: this is the last look
            at.append(led.intents()[0]["status"])
            told.append("signal") if what == "a signal" else (tmp_path / "STOP").touch()
        return out
    monkeypatch.setattr(sw, "require", while_it_is_read)
    r = prodcheck.execute(ex, led, book, run_id=p["run_id"], approval=p["approval_phrase"], account="acct",
                          stop_file=str(tmp_path / "STOP"), interrupted=lambda: bool(told))
    assert len(at) == 1 and r["submitted"] is False and r["status"] == L.UNSENT and ex.create_calls == 0
    (it,) = led.intents()
    assert it["status"] == L.UNSENT and (D(it["charged"]), D(it["filled_count"])) == (0, 0) and led.halted() is None
    assert [b["reason"] for b in led.blocked()] == ["handoff_stage_b_switch"]


def test_off_after_the_handoff_is_too_late_the_order_is_sent_once_and_its_evidence_kept(tmp_path, monkeypatch):
    """The send becomes irreversible once the handoff check has passed and the transport begins to write. Switched off
    from then on, the order is sent exactly once and recorded; nothing is resent; the switch-off is recorded and revokes
    nothing (the approval was used); recovery evidence stays: the intent, its client order id, the witness line, its
    fills."""
    ex, led, book, clock, cfg = rig(tmp_path)
    p = preview(ex, led, book)
    real = ex.create_order

    def write_then_off(req, handoff=None):
        ack = real(req, handoff=handoff)
        sw.switch_off(other(led, clock), by="prodcheck off")
        return ack
    monkeypatch.setattr(ex, "create_order", write_then_off)
    r = execute(ex, led, book, p, tmp_path)
    assert r["submitted"] and r["fill_confirmed"] and ex.create_calls == 1
    (it,) = led.intents()
    assert it["client_order_id"] and it["order_id"] and it["status"] == L.FILLED
    assert [w["intent_id"] for w in stage_b_record.witness_entries(str(tmp_path))] == [it["intent_id"]]
    assert sw.state(led)["state"] == "off" and led.armed() == []


def test_an_ambiguous_send_keeps_unknown_and_the_switch_off_does_not_hide_it(tmp_path):
    ex, led, book, clock, cfg = rig(tmp_path)
    p = preview(ex, led, book)
    ex.inject.append("lost_ack")
    r = execute(ex, led, book, p, tmp_path)
    assert r["status"] == L.UNKNOWN and ex.create_calls == 1 and led.halted()
    sw.switch_off(led, by="prodcheck off")
    (it,) = led.intents()
    assert it["status"] == L.UNKNOWN and len(stage_b_record.witness_entries(str(tmp_path))) == 1


# ------------------------------------------------------------------------------------------------- failed writes
def test_a_failed_off_changes_nothing_and_says_so_and_the_configuration_edit_still_voids(tmp_path, monkeypatch):
    ex, led, book, clock, cfg = rig(tmp_path)
    p = preview(ex, led, book)
    g = sw.state(led)["generation"]
    real = L.Ledger.journal

    def failing(self, kind, body):
        if kind == "stage_b_switch":
            raise sqlite3.OperationalError("disk I/O error (injected)")
        return real(self, kind, body)
    monkeypatch.setattr(L.Ledger, "journal", failing)
    with pytest.raises(sqlite3.OperationalError):
        sw.switch_off(led, by="prodcheck off")
    assert sw.state(led) is not None and (sw.state(led)["state"], sw.state(led)["generation"]) == ("on", g)
    assert row(led, p["run_id"])["revoked_ts"] is None                # the transaction did not commit: nothing changed
    with pytest.raises(sqlite3.OperationalError):
        stage_b_on(led, tmp_path)
    assert sw.state(led)["generation"] == g
    monkeypatch.setattr(L.Ledger, "journal", real)
    # the documented fallback when `off` fails: `enabled = false` in the file voids every approval, with no command
    text = open(cfg).read()
    open(cfg, "w").write(text.replace("enabled = true", "enabled = false"))
    with pytest.raises(prodcheck.CheckRefused):
        execute(ex, led, book, p, tmp_path)
    assert ex.create_calls == 0


def test_an_interrupted_on_records_nothing(tmp_path):
    ex, led, book, clock, cfg = rig(tmp_path)
    sw.switch_off(led, by="test")
    g = sw.state(led)["generation"]

    def interrupt(_s):
        raise KeyboardInterrupt
    (tmp_path / "STOP").touch()
    os.utime(cfg)                                                   # just changed: `on` waits, and is interrupted
    with pytest.raises(KeyboardInterrupt):
        sw.switch_on(led, cfg, None, stop_files=[str(tmp_path / "STOP")], sleep=interrupt)
    assert (sw.state(led)["state"], sw.state(led)["generation"]) == ("off", g)


def test_on_refuses_unless_every_stop_switch_is_set_and_the_file_says_enabled(tmp_path):
    ex, led, book, clock, cfg = rig(tmp_path)
    stop, other_stop = tmp_path / "STOP", tmp_path / "sender-STOP"
    stop.touch()
    with pytest.raises(sw.SwitchError, match="is not set"):
        sw.switch_on(led, cfg, None, stop_files=[str(stop), str(other_stop)])
    with pytest.raises(sw.SwitchError, match="no STOP switch"):
        sw.switch_on(led, cfg, None, stop_files=[])
    other_stop.touch()
    open(cfg, "w").write("[prodcheck]\nenabled = false\n")
    with pytest.raises(sw.SwitchError, match="enabled"):
        sw.switch_on(led, cfg, None, stop_files=[str(stop), str(other_stop)])
    open(cfg, "w").write("[prodcheck]\nenabled = true\n")
    read = sw.snapshot(cfg)
    loaded = dict(path=read["path"], identity=read["identity"])     # what the command parsed
    settle()
    os.utime(cfg)                                                   # changed after the command read it
    with pytest.raises(sw.SwitchError, match="changed after this command read it"):
        sw.switch_on(led, cfg, loaded, stop_files=[str(stop), str(other_stop)])
    read = sw.snapshot(cfg)
    st, _ = sw.switch_on(led, cfg, dict(path=read["path"], identity=read["identity"]), stop_files=[str(stop), str(other_stop)])
    assert st["state"] == "on"


# ------------------------------------------------------------------------------------------------- the commands
def kt(cfg, *argv):
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        rc = cli.main(["--config", str(cfg), *argv])
    return rc, out.getvalue(), err.getvalue()


@pytest.fixture
def server(tmp_path, monkeypatch):
    """An unmigrated layout: the record in the state folder, its STOP switch set, Stage B enabled in the file."""
    state = tmp_path / "state"
    state.mkdir()
    (state / "STOP").touch()
    cfg = tmp_path / "local.toml"
    cfg.write_text(f'state_dir = "{state}"\n[production]\nread_enabled = true\n[prodcheck]\nenabled = true\n')
    seen = []

    def connect(*a, **k):
        seen.append(k.get("role"))
        raise PermitError("no key in this test")
    monkeypatch.setattr(kc, "connect", connect)
    monkeypatch.setattr(cli, "_terminal", FakeTerminal())             # the owner's terminal (a preview shows its phrase there)
    return cfg, state, seen


def record(state):
    return L.Ledger(str(state / "prodcheck.db"))


def test_the_commands_on_and_off_load_no_key_and_say_what_they_did(server):
    cfg, state, seen = server
    rc, out, err = kt(cfg, "prodcheck", "on")
    assert rc == 0 and "Stage B switched ON" in out and "Every STOP switch is still set" in out, out + err
    led = record(state)
    g = sw.state(led)["generation"]
    led.create_authorization(run_id="pc-2222222222222222", kind=prodcheck.KIND, preview_hash="h", account="a", env="prod",
                             expires_ts=led.now() + 60_000, preview={"switch_generation": g})
    led.close()
    rc, out, err = kt(cfg, "prodcheck", "off")
    assert rc == 0 and "1 open approval(s) revoked, for good" in out, out + err
    led = record(state)
    assert (sw.state(led)["state"], sw.state(led)["generation"]) == ("off", g + 1) and led.armed() == []
    led.close()
    assert seen == []


def test_on_refuses_with_a_stop_switch_removed_with_the_file_disabled_and_while_a_writer_runs(server):
    cfg, state, seen = server
    (state / "STOP").unlink()
    rc, out, _ = kt(cfg, "prodcheck", "on")
    assert rc == 2 and "is not set" in out
    (state / "STOP").touch()
    text = cfg.read_text()
    cfg.write_text(text.replace("enabled = true", "enabled = false"))
    rc, out, _ = kt(cfg, "prodcheck", "on")
    assert rc == 2 and "does not say" in out
    cfg.write_text(text)
    holder = L.Ledger(str(state / "prodcheck.db"), writer=True)
    try:
        rc, out, _ = kt(cfg, "prodcheck", "on")
        assert rc == 2 and "writer lock" in out
        rc, out, _ = kt(cfg, "prodcheck", "off")                     # off takes no writer lock: it runs now
        assert rc == 0, out
    finally:
        holder.close()
    led = record(state)
    led.halt("an unresolved order (test)")
    led.close()
    rc, out, _ = kt(cfg, "prodcheck", "on")
    assert rc == 2 and "halted" in out
    assert seen == []


def test_on_refuses_once_stage_bs_attempt_is_on_the_record(tmp_path, monkeypatch):
    ex, led, book, clock, cfg = rig(tmp_path)
    p = preview(ex, led, book)
    assert execute(ex, led, book, p, tmp_path)["submitted"]
    led.close()
    (tmp_path / "STOP").touch()
    local = tmp_path / "local.toml"
    local.write_text(f'state_dir = "{tmp_path}"\n[prodcheck]\nenabled = true\n')
    rc, out, _ = kt(local, "prodcheck", "on")
    assert rc == 2 and "one attempt is on this record" in out


def test_a_preview_through_another_configuration_file_is_refused_before_any_key_is_loaded(server, tmp_path):
    cfg, state, seen = server
    assert kt(cfg, "prodcheck", "on")[0] == 0
    copy = tmp_path / "copy.toml"
    copy.write_bytes(cfg.read_bytes())                               # the same settings, another file
    rc, out, err = kt(copy, "prodcheck", "preview", "--ticker", PC, "--side", "yes", "--count", "1", "--limit", "0.15")
    assert rc == 2 and "another configuration file" in out + err and seen == []
    rc, out, err = kt(cfg, "prodcheck", "preview", "--ticker", PC, "--side", "yes", "--count", "1", "--limit", "0.15")
    assert rc == 2 and seen == ["execution"]                         # the recorded file: on to the key (absent here)


def test_disarm_and_the_emergency_stops_disarm_record_the_switch_off(server):
    """`kt disarm` (which kt-emergency-stop runs as each user) records a switch that is on as off: every approval
    revoked, a new generation, `prodcheck on` needed again. A switch already off is left as it is."""
    cfg, state, seen = server
    assert kt(cfg, "prodcheck", "on")[0] == 0
    led = record(state)
    g = sw.state(led)["generation"]
    led.close()
    rc, out, err = kt(cfg, "disarm")
    assert rc == 0 and "Stage B's switch recorded off" in out + err, out + err
    led = record(state)
    assert (sw.state(led)["state"], sw.state(led)["generation"]) == ("off", g + 1)
    led.close()
    assert kt(cfg, "disarm")[0] == 0
    led = record(state)
    assert sw.state(led)["generation"] == g + 1                       # off already: not recorded again
    led.close()


def test_status_shows_the_switch_and_whether_it_holds_without_identities(server):
    cfg, state, seen = server
    rc, out, _ = kt(cfg, "status")
    assert rc == 0 and json.loads(out)["stage_b_switch"] == "no Stage B record on this side"
    assert kt(cfg, "prodcheck", "on")[0] == 0
    rc, out, _ = kt(cfg, "status")
    s = json.loads(out)["stage_b_switch"]
    assert (s["state"], s["holds_now"], s["why_not"]) == ("on", True, None)
    assert not {"config", "identity", "path", "boot_id", "ino", "sha256"} & set(s)
    os.utime(cfg)
    rc, out, _ = kt(cfg, "status")
    s = json.loads(out)["stage_b_switch"]
    assert s["state"] == "on" and s["holds_now"] is False and "changed after" in s["why_not"]
