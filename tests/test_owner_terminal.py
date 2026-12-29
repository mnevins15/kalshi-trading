"""Prompt 21, item 3: the owner's terminal (`owner_terminal`), on REAL terminals. Each case runs a child process on a
new pseudo-terminal of its own, as its controlling terminal; this test plays the person at the keyboard (it writes to
the terminal's other end) and the screen (it keeps all that the terminal shows). Nothing here prints a marker: what
is typed is made up at run time and only compared.

What is shown is what a person would see; what the child got back, and its terminal's settings before and after, come
back in a file, never on the terminal. The same entry runs through `sudo kt-exec-run` under systemd in
tests/systemd/stage_b_operator.sh (`systemd-run --pty`)."""
from __future__ import annotations

import json
import os
import secrets
import select
import signal
import subprocess
import sys
import termios
import time

import pytest

from kalshi_trading import owner_terminal as ot

SRC = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src")
PROMPT = b"Approval phrase: "

CHILD = r'''
import fcntl, json, os, signal, sys, termios, time
sys.path.insert(0, sys.argv[3])
from kalshi_trading import owner_terminal as ot
out, case = sys.argv[1], sys.argv[2]
res = {}
try:
    if case != "no-controlling-terminal":
        fcntl.ioctl(1, termios.TIOCSCTTY, 0)          # this new session's controlling terminal: the one it was given
    if case == "background":                          # the same terminal, a process group that is not its foreground
        pid = os.fork()
        if pid == 0:
            os.setpgid(0, 0)
            r = {}
            try:
                ot.Terminal.open("prodcheck execute")
                r["opened"] = True
            except ot.TerminalRefused as e:
                r["refused"] = str(e)
            with open(out, "w") as fh:
                json.dump(r, fh)
            os._exit(0)
        os.waitpid(pid, 0)
        os._exit(0)
    t = ot.Terminal.open("prodcheck execute")
    before = termios.tcgetattr(t.fd)
    if case == "typeahead":
        os.write(1, b"WAITING\n")
        while not os.path.exists(out + ".go"):
            time.sleep(0.01)
    try:
        res["value"] = t.ask_hidden("Approval phrase: ")
    except ot.TerminalRefused as e:
        res["refused"] = str(e)
    res["sigint_handler_back"] = signal.getsignal(signal.SIGINT) is signal.default_int_handler
    res["sigtstp_back"] = signal.getsignal(signal.SIGTSTP) == signal.SIG_DFL
    res["sigterm_back"] = signal.getsignal(signal.SIGTERM) == signal.SIG_DFL
    try:
        res["settings_back"] = termios.tcgetattr(t.fd) == before
        fl = fcntl.fcntl(t.fd, fcntl.F_GETFL)
        fcntl.fcntl(t.fd, fcntl.F_SETFL, fl | os.O_NONBLOCK)
        try:
            res["left_unread"] = len(os.read(t.fd, 4096))
        except BlockingIOError:
            res["left_unread"] = 0
    except (OSError, termios.error) as e:
        res["after_hangup"] = type(e).__name__
    t.close()
except ot.TerminalRefused as e:
    res["refused_open"] = str(e)
except BaseException as e:
    res["error"] = repr(e)
with open(out, "w") as fh:
    json.dump(res, fh)
'''


class Keyboard:
    """A child on a new pseudo-terminal, and its other end: what is typed in, and all that is shown."""

    def __init__(self, tmp_path, case, *, stdin_is_terminal=True, child=CHILD):
        self.out = tmp_path / f"{case}.json"
        script = tmp_path / "child.py"
        script.write_text(child)
        self.master, slave = os.openpty()
        stdin = slave if stdin_is_terminal else subprocess.PIPE
        self.p = subprocess.Popen([sys.executable, "-I", str(script), str(self.out), case, SRC],
                                  stdin=stdin, stdout=slave, stderr=slave, start_new_session=True, close_fds=True)
        os.close(slave)
        self.shown = bytearray()

    def wait_for(self, token: bytes, timeout=20.0):
        deadline = time.monotonic() + timeout
        while token not in self.shown:
            left = deadline - time.monotonic()
            r, _, _ = select.select([self.master], [], [], max(0.0, left))
            assert r, f"the terminal never showed {token!r}"
            try:
                b = os.read(self.master, 4096)
            except OSError:
                b = b""
            assert b, f"the terminal closed before it showed {token!r}"
            self.shown.extend(b)

    def type(self, data: bytes):
        os.write(self.master, data)

    def finish(self, timeout=20.0, *, hang_up=False) -> dict:
        if hang_up:
            os.close(self.master)
        else:
            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline:
                r, _, _ = select.select([self.master], [], [], 0.2)
                if r:
                    try:
                        b = os.read(self.master, 4096)
                    except OSError:
                        break
                    if not b:
                        break
                    self.shown.extend(b)
                elif self.p.poll() is not None:
                    break
            os.close(self.master)
        assert self.p.wait(timeout=timeout) == 0
        return json.loads(self.out.read_text())


def marker() -> bytes:
    return ("APPROVE pc-" + secrets.token_hex(8) + " " + secrets.token_hex(8)).encode()


def test_what_is_typed_is_not_shown_and_the_terminal_is_put_back(tmp_path):
    k = Keyboard(tmp_path, "echo")
    k.wait_for(PROMPT)
    m = marker()
    k.type(b"  " + m + b"  \r")                                       # pasted with spaces around it, then Enter (CR)
    r = k.finish()
    assert r["value"] == m.decode()                                   # the spaces a paste adds are taken off
    assert m not in k.shown and m[8:] not in k.shown                  # never shown, in whole or in part
    assert r["settings_back"] and r["sigint_handler_back"] and r["sigtstp_back"] and r["sigterm_back"]
    assert r["left_unread"] == 0


@pytest.mark.parametrize("keys, why", [
    (b"\x03", "interrupted (Ctrl-C) at the prompt: nothing was used"),
    (b"\x04", "nothing was typed (the input ended): nothing was used"),
    (b"APPROVE pc-12\x04", "did not end with Enter"),
    (b"\r", "nothing was typed: nothing was used"),
    (b"APPROVE\tpc-1 2\r", "holds characters that no approval phrase has"),
    (b"APPROVE \x1b[A pc-1\r", "holds characters that no approval phrase has"),
    ("APPROVE pc-\u00e9 1\r".encode(), "holds characters that no approval phrase has"),
], ids=["ctrl-c", "ctrl-d", "no-enter", "empty", "tab", "escape", "not-ascii"])
def test_an_interrupted_or_unusable_line_is_refused_and_the_terminal_is_put_back(tmp_path, keys, why):
    k = Keyboard(tmp_path, "refused")
    k.wait_for(PROMPT)
    k.type(keys)
    r = k.finish()
    assert "value" not in r and why in r["refused"], r
    assert r["settings_back"] and r["sigint_handler_back"] and r["sigtstp_back"] and r["left_unread"] == 0
    typed = keys.rstrip(b"\r\x04\x03")
    assert not typed or typed not in k.shown                          # nothing typed was shown


def test_a_line_longer_than_any_phrase_is_refused_whole_and_the_rest_is_discarded(tmp_path):
    k = Keyboard(tmp_path, "long")
    k.wait_for(PROMPT)
    long = b"A" * 150 + secrets.token_hex(60).encode()                # 270 printable characters
    k.type(long + b"\r")
    r = k.finish()
    assert "value" not in r and "longer than any approval phrase" in r["refused"]
    assert r["left_unread"] == 0 and r["settings_back"]               # nothing typed reaches what runs next
    assert long[150:] not in k.shown


def test_sigterm_at_the_prompt_is_refused_and_puts_the_terminal_back(tmp_path):
    k = Keyboard(tmp_path, "sigterm")
    k.wait_for(PROMPT)
    k.type(b"APPROVE pc-")                                             # half typed
    time.sleep(0.2)
    os.kill(k.p.pid, signal.SIGTERM)
    r = k.finish()
    assert "value" not in r and "interrupted (SIGTERM) at the prompt: nothing was used" in r["refused"]
    assert r["settings_back"] and r["sigterm_back"] and r["left_unread"] == 0


COMMAND = r'''
import fcntl, os, signal, sys, termios
sys.path.insert(0, sys.argv[3])
fcntl.ioctl(1, termios.TIOCSCTTY, 0)
from kalshi_trading import cli, owner_terminal as ot
out, case, cli.LAST_WORDS_S = sys.argv[1], sys.argv[2], 1
def asks(a, cfg, attempt):
    with ot.Terminal.open("prodcheck execute") as t:
        if case == "dropped":
            type("Gone", (), {"__del__": lambda self: os.kill(os.getpid(), signal.SIGINT)})()
        t.ask_hidden("Approval phrase: ")
cli._prodcheck = asks
with open(out, "w") as fh:
    fh.write("state_dir = '%s.state'" % out)
sys.argv = ["kt", "--config", out, "prodcheck", "execute"]
sys.exit(cli.main())
'''


@pytest.mark.parametrize("case, keys", [("at the prompt", b"\x13"), ("after a refusal", b"\x13\r"), ("dropped", b"")])
def test_execute_ends_soon_after_the_first_signal_whatever_the_terminal_does_with_its_own_code_and_echo_on(tmp_path, case, keys):
    """The order command itself, up to its prompt. Ctrl-S holds the terminal, there or before the refusal of an empty line is
    shown, and `kt-emergency-stop` sends its one SIGTERM; or Ctrl-C comes just before the prompt and Python drops it. (At
    30dc8e9 the first two waited for systemd's forced kill, and the third left the terminal without echo.)"""
    k = Keyboard(tmp_path, case, child=COMMAND)
    k.wait_for(PROMPT)
    if keys:                                                           # (without them its time limit is running already)
        assert not termios.tcgetattr(k.master)[3] & termios.ECHO       # the settings are the terminal's, from either end
        k.type(keys)
        time.sleep(0.3)
        assert k.p.poll() is None
        os.kill(k.p.pid, signal.SIGTERM)
    assert k.p.wait(timeout=10) == 2 and termios.tcgetattr(k.master)[3] & termios.ECHO
    os.close(k.master)


def test_a_terminal_that_hangs_up_at_the_prompt_is_refused(tmp_path):
    k = Keyboard(tmp_path, "hangup")
    k.wait_for(PROMPT)
    k.type(b"APPROVE pc-")
    time.sleep(0.2)
    r = k.finish(hang_up=True)
    assert "value" not in r and "nothing was used" in r["refused"], r
    assert ("interrupted (SIGHUP)" in r["refused"]) or ("hung up" in r["refused"])


def test_what_was_typed_before_the_prompt_is_discarded_not_used(tmp_path):
    k = Keyboard(tmp_path, "typeahead")
    k.wait_for(b"WAITING")                                         # (the terminal shows it ending CR LF)
    early = marker()
    k.type(early + b"\r")                                              # typed too soon (echo was still on: it shows)
    time.sleep(0.3)
    (tmp_path / "typeahead.json.go").write_text("")
    k.wait_for(PROMPT)
    m = marker()
    k.type(m + b"\r")
    r = k.finish()
    assert r["value"] == m.decode() and r["value"] != early.decode()
    assert m not in k.shown


def test_it_refuses_a_command_that_is_not_interactive_in_the_foreground(tmp_path):
    k = Keyboard(tmp_path, "piped", stdin_is_terminal=False)          # input from a pipe, output on a terminal
    k.p.stdin.close()
    r = k.finish()
    assert "needs your terminal" in r["refused_open"] and "not piped" in r["refused_open"]
    k = Keyboard(tmp_path, "no-controlling-terminal")                 # a terminal on 0 and 1, but none of its own
    r = k.finish()
    assert "this command has none" in r["refused_open"]
    k = Keyboard(tmp_path, "background")                              # its terminal, from a background process group
    r = k.finish()
    assert r == {"refused": "prodcheck execute must run in the foreground of your terminal"}
    with pytest.raises(ot.TerminalRefused, match="needs your terminal"):
        ot.Terminal.open("prodcheck execute")                          # pytest's own: not a terminal on 0 and 1


def test_the_checks_on_a_line_never_repeat_it():
    for data in (b"", b"QZQZ", b"\x00\n", b"A" * 300 + b"\n", b" \n", "\u00e9\n".encode()):
        with pytest.raises(ot.TerminalRefused) as e:
            ot._checked(data)
        assert data.strip() not in str(e.value).encode() or not data.strip()
    assert ot._checked(b" APPROVE pc-0 1 \n") == "APPROVE pc-0 1"
