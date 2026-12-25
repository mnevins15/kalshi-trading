"""The BTC pilot's arm phrase: shown on the owner's terminal only and typed back with echo off, as Stage B's is
(Prompt 21, item 3). Before this change `kt pilot preview` printed it in its output ("it asks for this exact phrase:
...") and `kt-pilot-start` read it with echo on.

The real terminal is exercised in tests/test_sender_e2e.py (each preview there runs on a pseudo-terminal and takes the
phrase from what the terminal showed) and, for `kt-pilot-start`, under a real systemd in tests/systemd/sender_isolation.sh
(typed on a pseudo-terminal by tests/systemd/tty_drive.py; the capture must not hold what was typed)."""
from __future__ import annotations

import json
import os
import subprocess

import pytest

from kalshi_trading import cli, owner_terminal
from kalshi_trading.modes import sender

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
START = os.path.join(REPO, "deploy", "bin", "kt-pilot-start")
RUN = "pilot-0123456789abcdef"
PHRASE = f"ARM {RUN} fedcba9876543210"


class Term:
    def __init__(self, fail=False):
        self.shown, self.fail, self.closed = [], fail, False

    def show(self, text):
        if self.fail:
            raise OSError("the terminal went away")
        self.shown.append(text)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.closed = True


@pytest.fixture
def previewed(tmp_path, monkeypatch):
    cfg = tmp_path / "c.toml"
    cfg.write_text(f'state_dir = "{tmp_path / "state"}"\nartifacts_dir = "{tmp_path / "artifacts"}"\n[pilot]\nenabled = true\n')
    revoked = []
    monkeypatch.setattr(sender, "preview", lambda **kw: {"run_id": RUN, "ticker": "KXBTC15M-X", "approval_phrase": PHRASE, "preview_hash": "f" * 64,
                                                         "can_send_orders": False})
    monkeypatch.setattr(sender, "revoke_preview", lambda state, run_id, why: revoked.append((run_id, why)) or 1)
    monkeypatch.setattr(cli, "_fees", lambda cfg: None)
    return ["--config", str(cfg)], revoked


def test_the_phrase_is_on_the_terminal_only_never_in_the_output(previewed, capsys, monkeypatch):
    base, revoked = previewed
    term = Term()
    monkeypatch.setattr(cli, "_terminal", lambda what: term)
    assert cli.main(base + ["pilot", "preview", "--ticker", "KXBTC15M-X"]) == 0
    out = capsys.readouterr()
    assert PHRASE not in out.out + out.err and "fedcba9876543210" not in out.out + out.err and "f" * 64 not in out.out
    doc, _ = json.JSONDecoder().raw_decode(out.out[out.out.index("{"):])
    assert doc["run_id"] == RUN and "approval_phrase" not in doc
    assert len(term.shown) == 1 and PHRASE in term.shown[0] and f"sudo kt-pilot-start {RUN}" in term.shown[0] and term.closed
    assert revoked == []


def test_a_preview_whose_phrase_cannot_be_shown_is_revoked_at_once(previewed, capsys, monkeypatch):
    base, revoked = previewed
    monkeypatch.setattr(cli, "_terminal", lambda what: Term(fail=True))
    assert cli.main(base + ["pilot", "preview", "--ticker", "KXBTC15M-X"]) == 2
    out = capsys.readouterr()
    assert "revoked at once" in out.err and PHRASE not in out.out + out.err and revoked == [(RUN, "its phrase could not be shown on the owner's terminal")]


def test_without_a_terminal_the_preview_made_is_revoked_and_its_phrase_never_printed(previewed, capsys):
    base, revoked = previewed                                                     # pytest's standard input is not a terminal
    assert cli.main(base + ["pilot", "preview", "--ticker", "KXBTC15M-X"]) == 2
    out = capsys.readouterr()
    assert "needs your terminal" in out.err and PHRASE not in out.out + out.err and [r for r, _ in revoked] == [RUN]


def test_the_gates_refuse_before_any_terminal_is_asked_for(tmp_path, capsys, monkeypatch):
    cfg = tmp_path / "c.toml"
    cfg.write_text(f'state_dir = "{tmp_path / "state"}"\nartifacts_dir = "{tmp_path / "artifacts"}"\n')
    monkeypatch.setattr(cli, "_terminal", lambda what: pytest.fail("a terminal was asked for"))
    monkeypatch.setattr(cli, "_connect", lambda *a, **k: pytest.fail("a connection was attempted"))
    assert cli.main(["--config", str(cfg), "pilot", "preview", "--ticker", "KXBTC15M-X"]) == 2
    assert "pilot.enabled is false" in capsys.readouterr().err


def test_the_real_terminal_helper_refuses_a_command_that_is_not_interactive():
    with pytest.raises(owner_terminal.TerminalRefused, match="needs your terminal"):
        cli._terminal("`pilot preview`")


# ------------------------------------------------------------------------------------------ kt-pilot-start
def start(*args, stdin=subprocess.DEVNULL):
    return subprocess.run(["bash", START, *args], stdin=stdin, capture_output=True, text=True, timeout=30)


def test_kt_pilot_start_takes_the_run_id_alone_and_never_repeats_what_else_it_was_given():
    for args in ([RUN, PHRASE], [RUN, "--approve", PHRASE], [], [RUN, RUN]):
        r = start(*args)
        assert r.returncode == 2 and "takes the run id alone" in r.stderr, args
        assert "fedcba9876543210" not in r.stdout + r.stderr


@pytest.mark.skipif(os.geteuid() != 0, reason="its terminal check follows its root check")
def test_kt_pilot_start_refuses_a_phrase_that_is_not_typed_on_a_terminal():
    r = subprocess.run(["bash", START, RUN], input=PHRASE + "\n", capture_output=True, text=True, timeout=30)
    assert r.returncode == 2 and "needs your terminal" in r.stderr and "fedcba9876543210" not in r.stdout + r.stderr


def test_kt_pilot_start_reads_the_phrase_with_echo_off_and_puts_the_terminal_back():
    text = open(START).read()
    assert "IFS= read -rs phrase" in text and "read -r phrase" not in text
    assert text.index('if [ "$#" != 1 ]') < text.index('if [ "$(id -u)" != 0 ]') < text.index("[ ! -t 0 ]") < text.index("read -rs")
    assert "saved=$(stty -g)" in text and "trap restore EXIT" in text and "INT TERM HUP QUIT" in text
    assert text.index("[ ! -t 0 ]") < text.index('install -d -m 0700 -o kt-exec')     # nothing is written before the checks

