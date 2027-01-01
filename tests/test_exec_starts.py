"""Prompt 16: who can start a process as the isolated sender's user (kt-exec), with or without its sandbox, and why a
live invocation can never reach the tests' stand-in of the exchange.

STATIC: it reads deploy/ (all an install or the migration puts on a server). Every start as kt-exec there is listed
below, and a new one fails this test until it is listed too:
- SANDBOXED, for anyone allowed to run them (root, i.e. the owner's sudo login): `sudo kt-exec-run ...` (a
  `systemd-run` unit) and the pilot's sender unit (`sudo kt-pilot-start <run>`); the execution key reaches them as a
  systemd credential, a copy under /run/credentials/<unit> for the unit's lifetime;
- UNSANDBOXED, from root-only administration scripts, each of which refuses any other user before anything else:
  `kt-emergency-stop` (`kt disarm` and `kt status` as kt-exec, after it has stopped every kt-exec unit), `kt-update`
  (`kt status` as kt-exec) and `kt-exec-migrate` (its record steps as kt-exec). None of these commands loads the
  execution key's settings (`cli.needs_execution_settings`), and after the migration the key file itself is root's
  alone (0600).
- SANDBOXED WITHOUT A NETWORK OR A KEY, by systemd itself and only after the owner turned the watcher on: its facts loop
  (`kt-watch-facts@kt-exec`, which runs all the time) and the one-line unit that creates the sender's STOP switch
  (`kt-watch-stop@kt-exec`). The watcher's user can make the second run, by asking for a STOP; what it runs is fixed.
Nothing in deploy/ gives another user a way to act as kt-exec: no sudoers or polkit rule is installed. The privileged
ADMINISTRATOR (root, the owner's sudo login) can do anything, including start an unsandboxed kt-exec process that reads
a running unit's credential copy: tests/systemd/stage_b_operator.sh shows both that and that the users kt and
kt-strategy cannot (through sudo and through systemd).

THE TEST VENUE: `KT_TEST_VENUE` is honoured only with `KT_OFFLINE=1` and only on this machine
(tests/test_https_test_venue.py); with `KT_OFFLINE=1` no request reaches Kalshi at all. No installed file sets either for
the engine, and `kt-exec-run` passes its unit none of the caller's environment (sudo resets it, and every `-E` here
names its own value)."""
import os
import re

import pytest

from kalshi_trading import cli

REPO = os.path.normpath(os.path.join(os.path.dirname(__file__), ".."))
DEPLOY = os.path.join(REPO, "deploy")

# (file, a fragment of the line, how it runs). The fragment must appear on exactly one line of that file.
STARTS = [
    ("bin/kt-exec-run", '--uid=kt-exec "--gid=$gid"', "sandboxed"),       # $gid: kt-sender for a command that signs (Prompt 22)
    ("systemd/kt-exec-sender@.service", "User=kt-exec", "sandboxed"),
    ("bin/kt-emergency-stop", "sudo -u kt-exec -H '$KT' --config '$CONF' disarm", "root only"),
    ("bin/kt-emergency-stop", "ledgers kt-exec", "root only"),
    ("bin/kt-update", "count kt-exec", "root only"),
    ("admin/kt-exec-migrate", "kt_as kt-exec stage-b-record claim", "root only"),
    ("admin/kt-exec-migrate", "kt_as kt-exec stage-b-record release", "root only"),
    ("systemd/kt-watch-facts@.service", "User=%i", "no network"),         # the instance names the user: kt or kt-exec
    ("systemd/kt-watch-stop@.service", "User=%i", "no network"),
]
AS_KT_EXEC = re.compile(r"(--uid[= ]kt-exec|User=kt-exec|User=%|\b(sudo|runuser)\s+(-\S+\s+)*-u\s+kt-exec|kt_as kt-exec|"
                        r"(count|ledgers) kt-exec|\bsetpriv\b|\bsu\s+-|\bsu\s+kt-exec)")
SANDBOX = ("ProtectSystem=strict", "ProtectHome=yes", "PrivateTmp=yes", "NoNewPrivileges=yes", "UMask=0077",
           "RestrictAddressFamilies=AF_UNIX AF_INET AF_INET6")


def _files():
    for d, _, names in os.walk(DEPLOY):
        if "__pycache__" in d:
            continue
        for n in names:
            p = os.path.join(d, n)
            try:
                with open(p, encoding="utf-8") as fh:
                    yield os.path.relpath(p, DEPLOY), fh.read().splitlines()
            except UnicodeDecodeError:
                continue


def _code(line: str) -> str:
    """The line without a shell or unit comment (help text and comments name these commands too)."""
    s = line.strip()
    return "" if s.startswith("#") else line


def test_every_start_as_kt_exec_in_deploy_is_listed_and_each_is_sandboxed_or_root_only():
    found = {}
    for rel, lines in _files():
        for i, line in enumerate(lines):
            if AS_KT_EXEC.search(_code(line)):
                found.setdefault(rel, []).append((i, line))
    listed = {(f, frag) for f, frag, _ in STARTS}
    for rel, hits in found.items():
        for i, line in hits:
            assert any(f == rel and frag in line for f, frag in listed), f"an unlisted start as kt-exec: {rel}:{i + 1}: {line.strip()}"
    for f, frag, how in STARTS:
        lines = dict(_files())[f]
        at = [i for i, line in enumerate(lines) if frag in _code(line)]
        assert len(at) == 1, (f, frag, at)
        if how == "root only":
            root = next(i for i, line in enumerate(lines) if re.search(r'\$\(id -u\)"? (!=|=) "?0', line))
            assert root < at[0], f"{f} refuses other users only after starting as kt-exec"
        elif how == "no network":
            for prop in (*SANDBOX[:-1], "RestrictAddressFamilies=AF_UNIX", "PrivateNetwork=yes", "IPAddressDeny=any", "CapabilityBoundingSet="):
                assert prop in lines, f"{f} lacks {prop}"
            hidden = next(line for line in lines if line.startswith("InaccessiblePaths=")).split("=", 1)[1].split()
            assert {"-/etc/kt", "-/run/credentials"} <= set(hidden), f"{f} could reach the execution key's settings or a running sender's copy"
            assert not any("kt-sender" in _code(line) for line in lines), f"{f} runs in the key holders' group"
        else:
            text = "\n".join(lines)
            for prop in SANDBOX:
                assert prop in text, f"{f} lacks {prop}"


def test_kt_exec_run_refuses_any_user_but_root_and_never_starts_the_sender_itself():
    text = open(os.path.join(DEPLOY, "bin/kt-exec-run")).read()
    first = text.index('if [ "$(id -u)" != 0 ]')
    assert first < text.index("exec systemd-run") and "kt-pilot-start <run id>\\` only" in text


@pytest.mark.parametrize("argv", [["status"], ["disarm"], ["stage-b-record", "claim", "--db", "x", "--id", "m-1", "--other", "y",
                                                           "--by", "kt-exec-migrate apply", "--digest", "d"],
                                  ["stage-b-record", "release", "--db", "x", "--id", "r-1", "--other", "y", "--by", "kt-exec-migrate rollback"]])
def test_the_unsandboxed_kt_exec_commands_load_no_execution_settings(argv):
    assert not cli.needs_execution_settings(cli.parser().parse_args(["--config", "x", *argv]))


def test_deploy_installs_no_rule_that_lets_another_user_act_as_kt_exec():
    for rel, lines in _files():
        for line in lines:
            code = _code(line)
            assert not re.search(r"sudoers|NOPASSWD|polkit|\.pkla\b|/etc/polkit-1", code), f"{rel}: {line.strip()}"


def test_no_installed_file_selects_the_test_venue_and_kt_exec_run_passes_no_caller_environment():
    for rel, lines in _files():
        for line in lines:
            assert "KT_TEST_VENUE" not in _code(line), f"{rel}: {line.strip()}"
            if "KT_OFFLINE=1" in _code(line):           # only the offline test runners: kt-offline and kt-server-check --tests
                assert rel in ("bin/kt-offline", "bin/kt-server-check"), f"{rel}: {line.strip()}"
    run = open(os.path.join(DEPLOY, "bin/kt-exec-run")).read()
    for m in re.finditer(r"(?:-E|--setenv)[ =](\S+)", run):
        assert "=" in m.group(1), f"kt-exec-run copies the caller's {m.group(1)} into the unit"
    assert "KT_OFFLINE" not in run and "--pty" in run and "-p EnvironmentFile=/etc/kt/env" in run
