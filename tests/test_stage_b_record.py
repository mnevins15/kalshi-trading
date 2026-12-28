"""Stage B's one record across the isolated sender's migration (round 15R).

The problem, reproduced first on 9111d77 (the commands as they were, a mock production exchange): after the migration
switched Stage B's commands to the sender's folder, the old ledger's fill lost its proof, its halt was no longer seen
and a fresh Stage A let a second $5 check through (two orders in all). Here: the same sequence is refused; the
migration (kt-exec-migrate, dry run, its record steps run for real as this user) inspects both ledgers first, refuses on
any history and otherwise moves the record in three steps that can each be run again; rollback is refused while the
sender's ledgers hold history; a restored earlier copy of either ledger takes no write.

One uid runs the tests: who a command runs as on a server (kt, or kt-exec through `sudo kt-exec-run`) decides its side
there, and is set here by hand (`Server.run`). Every exchange is the in-process mock; every key is a made-up id."""
import contextlib
import io
import json
import os
import shutil
import subprocess
import sys
from decimal import Decimal as D

import pytest

from conftest import Clock, FakeTerminal
from kalshi_trading import cli, guards, kalshi_client as kc, ledger as L, stage_b_record as sbr
from kalshi_trading.exchange import MockExchange
from kalshi_trading.modes import prodcheck

REPO = os.path.normpath(os.path.join(os.path.dirname(__file__), ".."))
MIGRATE = os.path.join(REPO, "deploy", "admin", "kt-exec-migrate")
PC, PC2 = "KXHIGHNY-TEST-1", "KXHIGHCHI-TEST-2"


class Server:
    def __init__(self, tmp_path, monkeypatch, *, ex=None):
        self.tmp, self.mp = tmp_path, monkeypatch
        self.root = tmp_path / "root"
        self.old_dir, self.new_dir = self.root / "var/lib/kt/state", self.root / "var/lib/kt-exec/state"
        self.old_db, self.new_db = self.old_dir / "prodcheck.db", self.new_dir / "prodcheck.db"
        self.pointer = self.root / "etc/kt/stage-b-record"
        for d in ("var/lib/kt/state", "etc/kt/exec"):
            os.makedirs(self.root / d, exist_ok=True)
        (self.old_dir / ".kt-state").write_text("state folder\n")
        (self.old_dir / "STOP").write_text("")
        for name in ("kalshi-exec.key", "env", "installed.json"):
            (self.root / "etc/kt/exec" / name).write_text("stand-in\n")
        if ex is None:
            ex = MockExchange(clock=Clock())
            ex.env, ex.account = "prod", "prod-key-0123456789ab-sub0"
            for t, city in ((PC, "NYC"), (PC2, "Chicago")):
                ex.add_market(t, category="Climate and Weather", title=f"Highest temperature in {city} today?")
                ex.set_book(t, yes_asks=[(D("0.10"), D("5"))])
        self.ex = ex
        monkeypatch.setattr(kc, "connect", lambda env, repo_root=None, subaccount=0, role="data", **kw: self.ex)
        self.term = FakeTerminal()                             # the owner's terminal: phrases shown there, typed there
        monkeypatch.setattr(cli, "_terminal", self.term)
        self.cfg = tmp_path / "local.toml"
        self.cfg.write_text(
            f'state_dir = "{self.old_dir}"\nartifacts_dir = "{tmp_path}/art"\nrecord_pointer = "{self.pointer}"\n'
            '[production]\nread_enabled = true\n[prodcheck]\nenabled = true\n'
            '[fee_schedule]\nversion = "t"\nmembership_confirmed = true\n'
            + "".join(f'[[fees]]\nseries = "{x}"\ntaker_rate = "0.07"\nsource = "test"\nas_of = "2026-12-01"\nverified = true\n'
                      for x in ("KXHIGHNY", "KXHIGHCHI")))
        self.launcher = tmp_path / "kt-launcher"
        self.launcher.write_text(f"#!{sys.executable}\nimport sys\nsys.path.insert(0, {os.path.join(REPO, 'src')!r})\n"
                                 "from kalshi_trading.cli import main\nsys.exit(main())\n")
        os.chmod(self.launcher, 0o755)

    def configure_sender(self):
        """The [pilot] line the owner adds after the migration (here under the test root)."""
        with open(self.cfg, "a") as fh:
            fh.write(f'[pilot]\nsender_state_dir = "{self.new_dir}"\n')

    def run(self, user, *argv):
        """A command as `user` ("kt", or "kt-exec" as through `sudo kt-exec-run`): (exit code, stdout, stderr)."""
        self.mp.setattr(cli, "_sender_side", lambda cfg: user == "kt-exec")
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = cli.main(["--config", str(self.cfg), *argv])
        return rc, out.getvalue(), err.getvalue()

    def stage_a(self, user, ticker=PC):
        return self.run(user, "prod", "read-check", "--key", "execution", "--ticker", ticker)

    def switch_on(self, user):
        """`kt prodcheck on` as `user`, as the owner runs it after setting `enabled = true` (SERVER_SETUP.md section 8):
        with every STOP switch set (one this test had removed is set for it and removed again after). (exit code,
        output): a refusal here is the preview's to report."""
        unset = [d / "STOP" for d in (self.old_dir, self.new_dir) if d.is_dir() and not (d / "STOP").exists()]
        for s in unset:
            s.touch()
        try:
            rc, out, err = self.run(user, "prodcheck", "on")
        finally:
            for s in unset:
                s.unlink()
        return rc, out + err

    def preview(self, user, ticker=PC):
        """`prodcheck on` (when the configuration says `enabled = true`), then the preview."""
        if "[prodcheck]\nenabled = true\n" in self.cfg.read_text():
            self.switch_on(user)
        rc, out, err = self.run(user, "prodcheck", "preview", "--ticker", ticker, "--side", "yes", "--count", "1", "--limit", "0.15")
        if rc != 0:
            return rc, err
        p = json.loads(out[out.index("{"):out.rindex("}") + 1])
        assert "approval_phrase" not in p and "preview_hash" not in p and "APPROVE" not in out + err
        return rc, dict(p, approval_phrase=self.term.phrase(), preview_hash=self.stored_hash(p["run_id"]))

    def stored_hash(self, run_id):
        """A preview's hash, as its record stores it (no longer in the preview's output: it holds the phrase's code)."""
        for db in (self.new_db, self.old_db):
            if db.exists():
                led = L.Ledger(str(db), readonly=True)
                try:
                    r = led.db.execute("SELECT preview_hash FROM authorizations WHERE run_id=?", (run_id,)).fetchone()
                finally:
                    led.close()
                if r is not None:
                    return r["preview_hash"]
        return None

    def execute(self, user, phrase):
        """`prodcheck execute`, the owner typing `phrase` at its prompt (echo off on a real terminal)."""
        self.term.typed.append(phrase)
        try:
            return self.run(user, "prodcheck", "execute")
        finally:
            self.term.typed.clear()                                     # what was not asked for is not typed later

    def stage_b(self, user, ticker=PC):
        """Preview, then execute it: (exit code, the result or the refusal)."""
        rc, p = self.preview(user, ticker)
        if rc != 0:
            return rc, p
        rc, out, err = self.execute(user, p["approval_phrase"])
        return rc, (out if rc in (0, 3) else err)                       # 3: sent, and how it ended is not proven yet

    def unstop(self):
        for d in (self.old_dir, self.new_dir):
            if (d / "STOP").exists():
                (d / "STOP").unlink()

    def migrate(self, *args, launcher=None):
        env = dict(os.environ, KT_MIGRATE_DRYROOT=str(self.root), KT_MIGRATE_KT=str(launcher or self.launcher))
        (self.old_dir / "STOP").touch()                           # the migration asks for it
        return subprocess.run(["bash", MIGRATE, *args], capture_output=True, text=True, env=env)

    def ledger(self, path, **kw):
        return L.Ledger(str(path), **kw)

    def marker(self, path):
        led = self.ledger(path, readonly=True)
        try:
            return sbr.marker(led)
        finally:
            led.close()

    def digest(self, path):
        led = self.ledger(path, readonly=True)
        try:
            return sbr.digest(led), led.halted(), len(led.intents())
        finally:
            led.close()

    def stage_b_on_record(self, user):
        self.mp.setattr(cli, "_sender_side", lambda cfg: user == "kt-exec")
        return cli._stage_b(cli._read_cfg(str(self.cfg)))


@pytest.fixture
def srv(tmp_path, monkeypatch):
    return Server(tmp_path, monkeypatch)


def a_fill_before_the_migration(srv):
    """Stage B, done before the migration as kt (the layout of the installed commit): one FILLED order."""
    assert srv.stage_a("kt")[0] == 0
    srv.unstop()
    rc, out = srv.stage_b("kt")
    assert rc == 0, out
    assert srv.ex.create_calls == 1 and srv.stage_b_on_record("kt")


# --------------------------------------------------------------------------------------------- the reproduction
def test_the_reproduced_split_record_no_longer_lets_a_second_check_through(srv):
    """9111d77: configuring the sender's folder made Stage B's commands use an empty new ledger there (the proof
    lost, the halt unseen) and a second order went out. Now that folder is no record until a migration made it one."""
    a_fill_before_the_migration(srv)
    led = srv.ledger(srv.old_db, writer=True)
    led.halt("CI: a halt left on the old record")
    led.close()
    os.makedirs(srv.new_dir)
    srv.configure_sender()
    rc, _, err = srv.stage_a("kt-exec", PC2)
    assert rc == 2 and "no migration has made its ledger the record" in err
    rc, err = srv.stage_b("kt-exec", PC2)
    assert rc == 2 and "not Stage B's record" in err
    assert srv.ex.create_calls == 1 and not srv.new_db.exists()                   # one order in all; no new ledger
    assert srv.stage_b_on_record("kt") is False                                    # the old record says halted...
    assert srv.digest(srv.old_db)[1] == "CI: a halt left on the old record"       # ...and still holds its order
    _, out, _ = srv.run("kt", "status")
    st = json.loads(out)["stage_b_record"]
    assert st["is_the_record"] and st["path"] == str(srv.old_db)


# --------------------------------------------------------------------------------------------- the migration
def test_a_prior_attempt_keeps_the_record_where_it_is_and_the_migration_changes_nothing(srv):
    a_fill_before_the_migration(srv)
    before = srv.digest(srv.old_db)
    r = srv.migrate("apply")
    assert r.returncode == 2 and "nothing was changed" in r.stderr
    assert "a Stage B attempt is on record" in r.stdout and "no import" in r.stdout
    assert srv.digest(srv.old_db) == before and srv.marker(srv.old_db) is None
    assert not (srv.root / "var/lib/kt-exec").exists() and not srv.pointer.exists()
    assert (srv.root / ".would-run").read_text() == ""
    r = srv.migrate("plan")
    assert r.returncode == 0 and "apply would stop here and change nothing" in r.stdout
    assert srv.stage_b_on_record("kt")                                             # the proof stays where it is


def _unknown(srv):
    assert srv.stage_a("kt")[0] == 0
    srv.unstop()
    srv.ex.inject.append("lost_ack")
    rc, _ = srv.stage_b("kt")
    led = srv.ledger(srv.old_db, readonly=True)
    assert [r["status"] for r in led.intents()] == [L.UNKNOWN] and led.halted()
    led.close()


def _halted(srv):
    assert srv.stage_a("kt")[0] == 0
    led = srv.ledger(srv.old_db, writer=True)
    led.halt("operator: halted by hand")
    led.close()


def _armed(srv):
    assert srv.stage_a("kt")[0] == 0
    assert srv.preview("kt")[0] == 0


def _lost(srv):
    assert srv.stage_a("kt")[0] == 0
    sbr.witness(str(srv.old_dir), run_id="pc-0123456789abcdef", intent_id="a" * 32, client_order_id="kt-" + "b" * 32, ts=1)


def _unreadable(srv):
    srv.old_db.write_bytes(b"this is not an SQLite database at all" * 40)


def _zero_fill(srv):
    assert srv.stage_a("kt")[0] == 0
    srv.unstop()
    srv.ex.set_book(PC, yes_asks=[])
    srv.stage_b("kt")
    led = srv.ledger(srv.old_db, readonly=True)
    assert [r["status"] for r in led.intents()] == [L.ZERO_FILL]
    led.close()


@pytest.mark.parametrize("make, why", [
    (_unknown, "unresolved order"), (_halted, "halted (operator: halted by hand)"), (_armed, "armed authorization"),
    (_lost, "the witness names order(s) the ledger does not hold"), (_unreadable, "cannot be read as a ledger"),
    (_zero_fill, "a Stage B attempt is on record")])
def test_the_migration_refuses_every_state_it_cannot_carry_and_says_what_to_do(srv, make, why):
    make(srv)
    before = srv.old_db.read_bytes()
    r = srv.migrate("apply")
    assert r.returncode == 2 and why in r.stdout and "Recovery" in r.stdout, r.stdout + r.stderr
    assert srv.old_db.read_bytes() == before and not srv.pointer.exists() and not (srv.root / "var/lib/kt-exec").exists()


def test_a_clean_migration_makes_the_sender_ledger_the_one_record_and_needs_a_fresh_stage_a(srv):
    """Stage A records only (what the server holds today: both checks passed, no Stage B order): they stay where they
    are, as records; the sender's new ledger needs its own, made after its claim. Then one Stage B, on the sender's
    side only, and never a second."""
    assert srv.stage_a("kt")[0] == 0
    r = srv.migrate("apply")
    assert r.returncode == 0, r.stdout + r.stderr
    ptr = json.loads(srv.pointer.read_text())
    assert ptr["authoritative"] == str(srv.new_db) and ptr["id"].startswith("m-")
    old, new = srv.marker(srv.old_db), srv.marker(srv.new_db)
    assert old["role"] == sbr.SUPERSEDED and old["id"] == ptr["id"] and old["authoritative"] == str(srv.new_db)
    assert new["role"] == sbr.AUTHORITATIVE and new["id"] == ptr["id"] and new["superseded_digest"] == old["digest"]
    led = srv.ledger(srv.old_db, readonly=True)
    assert led.get_meta("stage_a:execution") and led.halted().startswith(f"superseded by kt-exec-migrate {ptr['id']}")
    led.close()
    assert "chown root:kt /etc/kt/stage-b-record.new" in (srv.root / ".would-run").read_text()
    srv.configure_sender()
    assert srv.migrate("check").returncode == 0
    # the engine user's side takes no Stage B write
    rc, _, err = srv.stage_a("kt")
    assert rc == 2 and "use `sudo kt-exec-run" in err
    assert srv.preview("kt")[0] == 2
    # the sender's side: no Stage A yet (the old one is not carried over)
    rc, err = srv.preview("kt-exec")
    assert rc == 2 and "Stage A" in err
    assert srv.stage_a("kt-exec")[0] == 0
    srv.unstop()
    rc, out = srv.stage_b("kt-exec")
    assert rc == 0, out
    assert srv.ex.create_calls == 1 and srv.stage_b_on_record("kt-exec") and not srv.stage_b_on_record("kt")
    rc, err = srv.stage_b("kt-exec", PC2)
    assert rc == 2 and "already contains an order" in err and srv.ex.create_calls == 1
    rc, err = srv.stage_b("kt", PC2)
    assert rc == 2 and srv.ex.create_calls == 1
    w = sbr.witness_entries(str(srv.new_dir))
    assert len(w) == 1 and w[0]["intent_id"] == srv.ledger(srv.new_db, readonly=True).intents()[0]["intent_id"]


def test_a_stage_a_made_before_the_claim_does_not_count_even_if_copied_in(srv):
    assert srv.stage_a("kt")[0] == 0
    led = srv.ledger(srv.old_db, readonly=True)
    rec = led.get_meta("stage_a:execution")
    led.close()
    assert srv.migrate("apply").returncode == 0
    srv.configure_sender()
    led = srv.ledger(srv.new_db, writer=True)
    led.set_meta("stage_a", rec)
    led.set_meta("stage_a:execution", rec)                        # copied by hand from the old record
    led.close()
    rc, err = srv.preview("kt-exec")
    assert rc == 2 and "before this ledger became Stage B's record" in err


def test_an_interrupted_migration_leaves_nothing_writable_and_apply_finishes_it(srv):
    """Stopped after its first step (the old ledger superseded) and after its second (the new one claimed, no
    pointer): neither side takes a Stage B write; apply, run again, finishes with the same id."""
    assert srv.stage_a("kt")[0] == 0
    os.makedirs(srv.new_dir)
    (srv.new_dir / ".kt-exec-state").write_text("x\n")
    srv.configure_sender()
    rec = sbr.supersede(str(srv.old_db), op_id="m-test-1", authoritative=str(srv.new_db), by="test")
    for user in ("kt", "kt-exec"):
        assert srv.stage_a(user)[0] == 2 and srv.preview(user)[0] == 2
    sbr.claim(str(srv.new_db), op_id="m-test-1", superseded=str(srv.old_db), superseded_digest=rec["digest"], by="test")
    for user in ("kt", "kt-exec"):
        assert srv.stage_a(user)[0] == 2, user
    r = srv.migrate("apply")
    assert r.returncode == 0, r.stdout + r.stderr
    assert json.loads(srv.pointer.read_text())["id"] == "m-test-1"
    assert srv.stage_a("kt-exec")[0] == 0 and srv.stage_a("kt")[0] == 2
    r = srv.migrate("apply")                                      # once more: nothing to move
    assert r.returncode == 0 and "already" in r.stdout and json.loads(srv.pointer.read_text())["id"] == "m-test-1"


def test_reapply_after_a_stage_b_attempt_on_the_record_changes_no_record(srv):
    assert srv.stage_a("kt")[0] == 0
    assert srv.migrate("apply").returncode == 0
    srv.configure_sender()
    assert srv.stage_a("kt-exec")[0] == 0
    srv.unstop()
    assert srv.stage_b("kt-exec")[0] == 0
    before = srv.digest(srv.new_db)
    r = srv.migrate("apply")
    assert r.returncode == 0 and "already" in r.stdout and srv.digest(srv.new_db) == before


def test_a_migration_waits_for_any_command_holding_a_ledger_and_two_never_run_at_once(srv):
    assert srv.stage_a("kt")[0] == 0
    held = srv.ledger(srv.old_db, writer=True)                   # a read check running as kt
    try:
        r = srv.migrate("apply")
        assert r.returncode == 2 and "SingleWriterError" in r.stderr and "was not superseded" in r.stderr
        assert srv.marker(srv.old_db) is None and not srv.pointer.exists()
    finally:
        held.close()
    import fcntl
    os.makedirs(srv.root / "run/lock", exist_ok=True)
    with open(srv.root / "run/lock/kt-exec-migrate.lock", "w") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        r = srv.migrate("apply")
        assert r.returncode == 2 and "another kt-exec-migrate is running" in r.stderr
    assert srv.migrate("apply").returncode == 0


def test_a_command_that_checked_before_the_supersede_is_refused_once_it_holds_the_lock(srv, monkeypatch):
    """The record is asked twice: before the file is opened, and again under its writer lock, which the migration's
    steps also take. A supersede landing between the two leaves the command nothing to write."""
    assert srv.stage_a("kt")[0] == 0
    real = cli._check_state

    def then_supersede(cfg, **kw):
        out = real(cfg, **kw)
        if not srv.marker(srv.old_db):
            sbr.supersede(str(srv.old_db), op_id="m-race", authoritative=str(srv.new_db), by="test")
        return out
    monkeypatch.setattr(cli, "_check_state", then_supersede)
    rc, _, err = srv.stage_a("kt")
    assert rc == 2 and "superseded by m-race" in err


def test_a_new_execution_key_needs_a_fresh_stage_a_and_nothing_rebinds_by_itself(srv):
    assert srv.stage_a("kt")[0] == 0
    assert srv.migrate("apply").returncode == 0
    srv.configure_sender()
    assert srv.stage_a("kt-exec")[0] == 0
    srv.ex.account = "prod-key-fedcba987654-sub0"               # the execution key rotated: another key id
    rc, err = srv.preview("kt-exec")
    assert rc == 2 and "Stage A" in err
    led = srv.ledger(srv.new_db, readonly=True)
    assert led.get_meta("binding") in (None, "prod|prod-key-0123456789ab-sub0")
    led.close()


# --------------------------------------------------------------------------------------------- rollback
def test_a_clean_rollback_makes_the_old_ledger_the_record_again_halted_and_without_a_stage_a(srv):
    assert srv.stage_a("kt")[0] == 0
    assert srv.migrate("apply").returncode == 0
    srv.configure_sender()
    assert srv.stage_a("kt-exec")[0] == 0                        # Stage A only: no history
    r = srv.migrate("rollback")
    assert r.returncode == 0, r.stdout + r.stderr
    ptr = json.loads(srv.pointer.read_text())
    assert ptr["authoritative"] == str(srv.old_db) and ptr["id"].startswith("r-")
    assert srv.marker(srv.new_db)["role"] == sbr.SUPERSEDED and srv.marker(srv.old_db)["role"] == sbr.AUTHORITATIVE
    rc, err = srv.preview("kt-exec")
    assert rc == 2 and "not Stage B's record" in err
    assert srv.stage_a("kt")[0] == 0
    rc, err = srv.preview("kt")
    assert rc == 2 and "halted (superseded by kt-exec-migrate" in err      # the owner clears it, deliberately
    rc, _, _ = srv.run("kt", "clear-halt", "--db", str(srv.old_db), "--by", "owner")
    assert rc == 0
    rc, err = srv.preview("kt")
    assert rc == 0, err
    r = srv.migrate("apply")                                      # migrate again later: a new id
    assert r.returncode == 2 and "armed authorization" in r.stdout
    srv.run("kt", "disarm")
    r = srv.migrate("apply")
    assert r.returncode == 0, r.stdout + r.stderr
    assert json.loads(srv.pointer.read_text())["id"] not in (ptr["id"],)


@pytest.mark.parametrize("what", ["stage_b", "pilot_halt"])
def test_rollback_is_refused_while_any_ledger_of_the_sender_holds_history(srv, what):
    assert srv.stage_a("kt")[0] == 0
    assert srv.migrate("apply").returncode == 0
    srv.configure_sender()
    if what == "stage_b":
        assert srv.stage_a("kt-exec")[0] == 0
        srv.unstop()
        assert srv.stage_b("kt-exec")[0] == 0
    else:
        led = srv.ledger(srv.new_dir / "pilot.db", writer=True)
        led.halt("pilot: an order is unresolved")
        led.close()
    ptr, before = srv.pointer.read_text(), srv.digest(srv.new_db)
    r = srv.migrate("rollback")
    assert r.returncode == 2 and "stay migrated" in r.stderr and "could spend again" in r.stderr
    assert srv.pointer.read_text() == ptr and srv.digest(srv.new_db) == before
    assert srv.marker(srv.old_db)["role"] == sbr.SUPERSEDED
    assert (srv.root / "usr/local/sbin/kt-exec-run").exists()       # nothing of the layout was taken back either


def test_an_interrupted_rollback_leaves_nothing_writable_and_rollback_finishes_it(srv):
    assert srv.stage_a("kt")[0] == 0
    assert srv.migrate("apply").returncode == 0
    srv.configure_sender()
    sbr.release(str(srv.new_db), op_id="r-test-1", authoritative=str(srv.old_db), by="test")
    for user in ("kt", "kt-exec"):
        assert srv.stage_a(user)[0] == 2, user
    r = srv.migrate("rollback")
    assert r.returncode == 0, r.stdout + r.stderr
    assert json.loads(srv.pointer.read_text())["id"] == "r-test-1" and srv.marker(srv.old_db)["id"] == "r-test-1"


# --------------------------------------------------------------------------------------------- restored copies
def _snapshot(src, dst):
    """A consistent copy of a ledger, as a snapshot of the stopped machine holds it (SQLite's backup)."""
    import gc
    import sqlite3
    gc.collect()                                                  # the in-process commands' connections, closed
    a, b = sqlite3.connect(str(src)), sqlite3.connect(str(dst))
    try:
        a.backup(b)
    finally:
        a.close()
        b.close()


def _migrated_with_stage_a(srv):
    assert srv.stage_a("kt")[0] == 0
    srv.old_copy = srv.tmp / "old-before.db"
    _snapshot(srv.old_db, srv.old_copy)                           # a snapshot of the old record before the migration
    assert srv.migrate("apply").returncode == 0
    srv.configure_sender()
    assert srv.stage_a("kt-exec")[0] == 0


def _restore(src, dst):
    import gc
    gc.collect()                                                  # restored with nothing running, as on a server
    for suffix in ("-wal", "-shm"):
        if os.path.exists(str(dst) + suffix):
            os.remove(str(dst) + suffix)
    shutil.copy(src, dst)


def test_restoring_the_old_ledger_from_before_the_migration_gives_it_no_write(srv):
    _migrated_with_stage_a(srv)
    _restore(srv.old_copy, srv.old_db)                           # (a): no marker, no halt
    rc, _, err = srv.stage_a("kt")
    assert rc == 2 and "Stage B's record is" in err
    assert srv.preview("kt")[0] == 2 and srv.stage_b_on_record("kt") is False


def test_restoring_the_sender_ledger_from_before_its_claim_gives_it_no_write(srv):
    _migrated_with_stage_a(srv)
    fresh = srv.tmp / "fresh.db"
    led = L.Ledger(str(fresh), writer=True)                       # (b): what the folder held before the claim: nothing
    led.close()
    _restore(fresh, srv.new_db)
    rc, err = srv.preview("kt-exec")
    assert rc == 2 and "does not carry the record's marker" in err


def test_an_earlier_copy_of_the_record_that_lost_an_attempt_is_refused_by_the_witness(srv):
    """(c, d): the record restored, alone, from before an attempt. The attempt's witness line is still in the folder:
    nothing is previewed or sent, and Stage B does not count as passed, whether or not the order reached the exchange."""
    _migrated_with_stage_a(srv)
    copy = srv.tmp / "new-before.db"
    _snapshot(srv.new_db, copy)
    srv.unstop()
    assert srv.stage_b("kt-exec")[0] == 0 and srv.ex.create_calls == 1
    _restore(copy, srv.new_db)
    rc, err = srv.preview("kt-exec", PC2)
    assert rc == 2 and "the witness saw order(s)" in err and srv.ex.create_calls == 1
    assert srv.stage_b_on_record("kt-exec") is False


def test_a_witness_that_cannot_be_written_stops_the_order_before_anything_is_sent(srv, monkeypatch):
    _migrated_with_stage_a(srv)
    srv.unstop()

    def full(*a, **k):
        raise OSError(28, "No space left on device")
    monkeypatch.setattr(sbr, "witness", full)
    rc, out = srv.stage_b("kt-exec")
    led = srv.ledger(srv.new_db, readonly=True)
    rows = led.intents()
    assert srv.ex.create_calls == 0 and [r["status"] for r in rows] == [L.UNSENT] and led.charged(prodcheck.SCOPE) == 0
    assert led.halted().startswith("witness: OSError") and rows[0]["detail"].startswith("not sent: witness: OSError")
    led.close()


def test_a_whole_folder_restore_is_not_seen_by_any_local_record(srv):
    """(e), the limitation, shown: the record and its witness restored together from before an attempt look like a
    ledger that never tried. Nothing local can tell (and a restore of the whole machine takes the pointer back too).
    What still stands: the owner's off-machine receipt, Kalshi's own history, and a fresh preview, a fresh approval
    phrase and both STOP switches cleared by hand before anything can be sent. docs/EXECUTION_KEY.md section 10."""
    _migrated_with_stage_a(srv)
    import gc
    gc.collect()
    snap = srv.tmp / "snap"
    shutil.copytree(srv.new_dir, snap)
    srv.unstop()
    (srv.new_dir / "STOP").unlink(missing_ok=True)
    assert srv.stage_b("kt-exec")[0] == 0
    gc.collect()
    shutil.rmtree(srv.new_dir)
    shutil.copytree(snap, srv.new_dir)
    assert (srv.new_dir / "STOP").exists()                        # the snapshot was taken while it was stopped
    ok, _ = sbr.is_record(str(srv.new_db))
    assert ok and sbr.lost(srv.ledger(srv.new_db, readonly=True)) == []    # the gap: not detected here


# --------------------------------------------------------------------------------------------- the old binary
def test_a_superseded_ledger_halts_any_engine_including_one_that_knows_nothing_of_markers(srv, rig):
    """The installed commit's engine checks the halt before every order (`Engine._submit`: STOP, then halted). The
    migration's tombstone is such a halt: an old binary that ignores the pointer and the marker still sends nothing
    there. (Its other block: after the migration it cannot read the execution key at all.)"""
    rig.ledger.close()
    sbr.supersede(rig.ledger.path, op_id="m-old", authoritative="/elsewhere/prodcheck.db", by="test")
    rig.ledger = rig.engine.ledger = L.Ledger(rig.ledger.path, writer=True)
    out = rig.engine.submit(rig_signal())
    assert out.status == "BLOCKED" and rig.ex.create_calls == 0 and "superseded by kt-exec-migrate m-old" in (rig.ledger.halted() or "")


def rig_signal():
    from conftest import T
    from kalshi_trading.engine import Signal
    return Signal(T, "yes", D("1"), D("0.40"), 0)


# --------------------------------------------------------------------------------------------- other commands
def test_commands_handed_a_superseded_ledger_change_nothing_in_it_but_disarm_still_revokes(srv):
    assert srv.stage_a("kt")[0] == 0
    assert srv.preview("kt")[0] == 0                              # an authorization, then disarmed below
    srv.run("kt", "disarm")
    assert srv.migrate("apply").returncode == 0
    srv.configure_sender()
    for argv in (("clear-halt", "--db", str(srv.old_db), "--by", "owner"),
                 ("rebind", "--db", str(srv.old_db), "--env", "prod", "--key", "execution", "--by", "owner", "--confirm", "REBIND")):
        rc, _, err = srv.run("kt", *argv)
        assert rc == 2 and "not Stage B's record" in err, argv
    assert srv.marker(srv.old_db)["role"] == sbr.SUPERSEDED and srv.digest(srv.old_db)[1].startswith("superseded by")
    rc, out, _ = srv.run("kt", "disarm")
    assert rc == 0


def test_status_shows_which_ledger_is_the_record_on_each_side(srv):
    assert srv.stage_a("kt")[0] == 0
    assert srv.migrate("apply").returncode == 0
    srv.configure_sender()
    st = {u: json.loads(srv.run(u, "status")[1])["stage_b_record"] for u in ("kt", "kt-exec")}
    assert st["kt-exec"]["is_the_record"] and st["kt-exec"]["marker"]["role"] == "authoritative"
    assert not st["kt"]["is_the_record"] and "Stage B's record is" in st["kt"]["why"] and st["kt"]["marker"]["role"] == "superseded"


def test_after_a_clean_migration_both_stop_switches_are_set_and_only_the_old_ledger_carries_the_superseded_halt(srv):
    """How a successful migration looks (Prompt 16), from each side's `kt status`: BOTH STOP switches present (the
    migration asks for the feed owner's and sets the sender's); the engine user's old ledger halted with the migration's
    own tombstone, "superseded by kt-exec-migrate m-...", which is expected and permanent (it is the record of where
    Stage B went; never clear it); the sender's ledger, the record, not halted and with no Stage A until both keys'
    are run again on it."""
    assert srv.stage_a("kt")[0] == 0
    assert srv.migrate("apply").returncode == 0
    srv.configure_sender()
    ptr = json.loads(srv.pointer.read_text())
    kt, ex = (json.loads(srv.run(u, "status")[1]) for u in ("kt", "kt-exec"))
    assert kt["stop_switch"] is True and ex["stop_switch"] is True and ex["feed_owner_stop_switch"] is True
    old, new = kt["ledgers"]["prodcheck.db"], ex["ledgers"]["prodcheck.db"]
    assert old["halted"] == sbr.TOMBSTONE.format(id=ptr["id"], where=srv.new_db) and old["unresolved"] == 0
    assert new["halted"] is None and new["unresolved"] == 0
    assert not kt["stage_b_record"]["is_the_record"] and ex["stage_b_record"]["is_the_record"]
    led = srv.ledger(srv.new_db, readonly=True)
    assert led.get_meta("stage_a:execution") is None and led.get_meta("stage_a:data") is None
    led.close()


def test_a_pointer_that_cannot_be_read_or_is_not_what_the_migration_writes_refuses(srv):
    assert srv.stage_a("kt")[0] == 0
    srv.pointer.parent.mkdir(parents=True, exist_ok=True)
    srv.pointer.write_text("not json")
    rc, _, err = srv.stage_a("kt")
    assert rc == 2 and "not what the migration writes" in err
    srv.pointer.write_text(json.dumps({"authoritative": "relative/path", "id": "m-x"}))
    assert srv.stage_a("kt")[0] == 2
    srv.pointer.write_text(json.dumps({"authoritative": str(srv.old_db), "id": "m-x"}))
    rc, _, err = srv.stage_a("kt")
    assert rc == 2 and "does not carry the record's marker m-x" in err


def test_a_missing_record_is_never_made_anew(srv):
    assert srv.stage_a("kt")[0] == 0
    assert srv.migrate("apply").returncode == 0
    srv.configure_sender()
    for suffix in ("", "-wal", "-shm"):
        if os.path.exists(str(srv.new_db) + suffix):
            os.remove(str(srv.new_db) + suffix)
    rc, _, err = srv.stage_a("kt-exec")
    assert rc == 2 and "is missing" in err and not srv.new_db.exists()


# --------------------------------------------------------------------------------------------- STOP
def test_a_stop_switch_that_cannot_be_examined_counts_as_set(monkeypatch, tmp_path):
    path = str(tmp_path / "locked" / "STOP")
    real = os.stat

    def stat(p, *a, **k):
        if str(p) == path:
            raise PermissionError(13, "Permission denied")
        return real(p, *a, **k)
    monkeypatch.setattr(os, "stat", stat)
    assert guards.stop_set(path) is True and guards.stop_set(str(tmp_path / "absent" / "STOP")) is False


@pytest.mark.parametrize("which", ["feed", "sender"])
def test_either_stop_switch_refuses_stage_b_before_any_reservation_and_a_fresh_preview_is_needed(srv, which):
    """After the migration Stage B obeys both switches. Set before the reservation, the attempt is not spent (no
    order on record) and the approval is used up: a fresh preview, a fresh phrase."""
    assert srv.stage_a("kt")[0] == 0
    assert srv.migrate("apply").returncode == 0
    srv.configure_sender()
    assert srv.stage_a("kt-exec")[0] == 0
    srv.unstop()
    (srv.old_dir if which == "feed" else srv.new_dir).joinpath("STOP").touch()
    rc, p = srv.preview("kt-exec")
    assert rc == 0
    rc, out, err = srv.execute("kt-exec", p["approval_phrase"])
    led = srv.ledger(srv.new_db, readonly=True)
    assert srv.ex.create_calls == 0 and led.intents() == [] and led.charged(prodcheck.SCOPE) == 0
    assert [b["reason"] for b in led.blocked()] == ["stop_switch"]
    led.close()
    asked = len(srv.term.asked)
    rc, out, err = srv.execute("kt-exec", p["approval_phrase"])
    # Used: nothing is armed, so execute refuses before it asks for anything (since Prompt 21; "already used" before)
    assert rc == 2 and "no Stage B approval is armed" in err and len(srv.term.asked) == asked
    srv.term.typed.clear()
    srv.unstop()
    assert srv.stage_b("kt-exec")[0] == 0 and srv.ex.create_calls == 1


def test_each_user_removes_only_its_own_stop_switch(srv):
    assert srv.stage_a("kt")[0] == 0
    assert srv.migrate("apply").returncode == 0
    srv.configure_sender()
    (srv.old_dir / "STOP").touch()
    srv.mp.setattr(cli, "_owned_state_dirs", lambda cfg: [str(srv.new_dir)])        # kt-exec owns only its folder
    rc, out, _ = srv.run("kt-exec", "resume", "--confirm", "REMOVE-STOP")
    assert rc == 0 and not (srv.new_dir / "STOP").exists() and (srv.old_dir / "STOP").exists()
