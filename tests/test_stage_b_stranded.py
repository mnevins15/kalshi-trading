"""Prompt 22: an approval stored by a Stage B preview whose phrase never reached the owner. Either the connection was
lost or the process ended between the approval's storage and its display (an iPad's SSH app sent to the
background, say). The tests show:
- what shows such an approval;
- what it can do: nothing without its phrase, which was never shown;
- what revokes it, and that the attempt was not used.

In-process, on the mock exchange, through the CLI as on the migrated server (the user kt-exec, as through
`sudo kt-exec-run`). A hang-up's default action ends the process where it stands; here it is a BaseException raised
at that moment, which nothing in the command catches. Every key is a made-up id.
"""
import json
import time

import pytest

from test_stage_b_record import PC
from test_stage_b_recovery import srv  # noqa: F401 - the fixture
from kalshi_trading import ledger as L


class HungUp(BaseException):
    """The process ends here: as SIGHUP's default action does, or SIGKILL, before anything after it runs."""


def _migrated(srv):
    assert srv.stage_a("kt")[0] == 0
    assert srv.migrate("apply").returncode == 0
    srv.configure_sender()
    assert srv.stage_a("kt-exec")[0] == 0
    srv.unstop()


def _armed(srv) -> int:
    led = L.Ledger(str(srv.new_db), readonly=True)
    try:
        return len(led.armed())
    finally:
        led.close()


def _shown_armed(status_out: str) -> int:
    """What the owner's status filter prints as "approvals armed" for the record (docs/SERVER_SETUP.md)."""
    return len(json.loads(status_out)["ledgers"]["prodcheck.db"]["armed_authorizations"])


def _preview_dies_at_the_phrase(srv, monkeypatch):
    """`prodcheck preview` (Stage B switched on first), the terminal gone as its phrase is shown."""
    srv.switch_on("kt-exec")
    shown = srv.term.show

    def show(text):
        if "APPROVAL PHRASE" in text:
            raise HungUp()
        shown(text)
    monkeypatch.setattr(srv.term, "show", show)
    with pytest.raises(HungUp):
        srv.run("kt-exec", "prodcheck", "preview", "--ticker", PC, "--side", "yes", "--count", "1", "--limit", "0.15")
    monkeypatch.setattr(srv.term, "show", shown)


def test_a_preview_ended_after_its_approval_was_stored_leaves_one_that_status_shows_and_disarm_revokes(srv, monkeypatch):
    _migrated(srv)
    _preview_dies_at_the_phrase(srv, monkeypatch)
    assert srv.term.phrase() is None and _armed(srv) == 1                 # stored; its phrase shown nowhere
    # what shows it: `sudo kt-exec-run status` (the owner's filter prints "approvals armed: 1"), and the review's guard;
    # neither shows its phrase, which needs the stored preview hash that no command prints
    rc, out, err = srv.run("kt-exec", "status")
    assert rc == 0 and _shown_armed(out) == 1
    [run_id] = [a["run_id"] for a in json.loads(out)["ledgers"]["prodcheck.db"]["armed_authorizations"]]
    assert "APPROVE" not in out + err and srv.stored_hash(run_id)[:16] not in out + err
    # what it can do: nothing without the phrase; a guess is refused and nothing is sent
    rc, out, err = srv.execute("kt-exec", "APPROVE pc-0123456789abcdef 0123456789abcdef")
    assert rc == 2 and srv.ex.create_calls == 0 and _armed(srv) == 1
    # what revokes it
    rc, out, err = srv.run("kt-exec", "disarm")
    assert rc == 0 and _armed(srv) == 0 and "revoked 1 outstanding authorization(s)" in out
    rc, out, err = srv.run("kt-exec", "status")
    assert rc == 0 and _shown_armed(out) == 0
    rc, out, err = srv.execute("kt-exec", "APPROVE pc-0123456789abcdef 0123456789abcdef")
    # disarm also switched Stage B off in its record: every approval made before is void, whatever it was
    assert rc == 2 and "Stage B is switched off in its record" in err and srv.ex.create_calls == 0
    # the attempt was not used: a fresh preview shows a fresh phrase, and it alone is good for the one order
    srv.unstop()
    assert srv.stage_b("kt-exec")[0] == 0 and srv.ex.create_calls == 1


def test_a_stranded_approval_lapses_by_itself_five_minutes_after_its_preview(srv, monkeypatch):
    _migrated(srv)
    _preview_dies_at_the_phrase(srv, monkeypatch)
    assert _armed(srv) == 1
    later = time.time() + 300.001                                         # the preview's own lifetime: five minutes
    monkeypatch.setattr(time, "time", lambda: later)                      # the ledgers' clock (ledger.Ledger)
    assert _armed(srv) == 0
    rc, out, err = srv.run("kt-exec", "status")
    assert rc == 0 and _shown_armed(out) == 0
    rc, out, err = srv.execute("kt-exec", "APPROVE pc-0123456789abcdef 0123456789abcdef")
    assert rc == 2 and "no Stage B approval is armed" in err and srv.ex.create_calls == 0


def test_a_phrase_the_terminal_refuses_to_show_revokes_its_approval_at_once(srv, monkeypatch):
    """The other way the display can fail: the terminal's write fails (an OSError), and the command is still running.
    The approval is revoked at once (cli.cmd_prodcheck), so nothing is stranded."""
    _migrated(srv)
    srv.switch_on("kt-exec")

    def show(text):
        if "APPROVAL PHRASE" in text:
            raise OSError(5, "Input/output error")
    monkeypatch.setattr(srv.term, "show", show)
    rc, out, err = srv.run("kt-exec", "prodcheck", "preview", "--ticker", PC, "--side", "yes", "--count", "1", "--limit", "0.15")
    assert rc == 2 and "the approval was revoked at once" in err and _armed(srv) == 0 and srv.ex.create_calls == 0
    assert "APPROVE" not in out + err


def test_switching_stage_b_off_also_voids_a_stranded_approval(srv, monkeypatch):
    _migrated(srv)
    _preview_dies_at_the_phrase(srv, monkeypatch)
    assert _armed(srv) == 1
    (srv.new_dir / "STOP").touch()
    (srv.old_dir / "STOP").touch()
    rc, out, err = srv.run("kt-exec", "prodcheck", "off")
    assert rc == 0 and _armed(srv) == 0, out + err
    led = L.Ledger(str(srv.new_db), readonly=True)
    try:
        assert json.loads(led.get_meta("stage_b_switch"))["state"] == "off"
    finally:
        led.close()
