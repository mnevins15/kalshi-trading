"""The execution key's settings reach only the commands that use that key (`cli.execution_settings`, `deploy/bin/kt`).

The server's wrapper names the settings file and never reads it. The engine reads it for Stage A of the execution
key, Stage B's preview and execute, the pilot's preview and run, and `rebind` / `resolve-unknown` with `--key
execution` (which load no key material). Every other command runs with the two settings taken out of its
environment. Everything here is made up: no key, no network."""
import os
import subprocess

import pytest

from kalshi_trading import cli, keyscope, kalshi_client
from kalshi_trading.engine import PermitError

REPO = os.path.normpath(os.path.join(os.path.dirname(__file__), ".."))
NAMES = ("KALSHI_PROD_EXEC_KEY_ID", "KALSHI_PROD_EXEC_PRIVATE_KEY_FILE")
STATED = ("--filled", "0", "--answered-at", "2027-01-05T12:00Z", "--statement", "s")
DATA_ONLY = [["status"], ["reconcile", "--db", "x.db"], ["fees", "--ticker", "KXFED-X", "--count", "1", "--limit", "0.10"],
             ["prod", "read-check", "--ticker", "KXFED-X"], ["prod", "read-check", "--ticker", "KXFED-X", "--key", "data"],
             ["prodcheck", "status", "--order-id", "o-1"], ["prodcheck", "review-proof"], ["pilot", "report"], ["pilot", "recover"],
             ["pilot", "recover", "--apply", "--plan", "c", "--by", "me"], ["pilot", "gates"], ["pilot", "rehearse", "--stand-in"],
             ["rebind", "--db", "x.db", "--env", "prod", "--by", "me"], ["resolve-unknown", "--db", "x.db", "--intent", "i", *STATED],
             ["resolve-unknown", "--db", "x.db", "--intent", "i", *STATED, "--apply", "--plan", "c", "--by", "me"], ["prodcheck", "recover"],
             ["prodcheck", "recover", "--apply", "--plan", "c", "--by", "me"],
             ["disarm"], ["recover"], ["shadow", "status"], ["warmup", "status"], ["backfill", "status"], ["exposure"],
             ["feed-check", "--permission", "the owner's own statement"]]
EXECUTION = [["prod", "read-check", "--ticker", "KXFED-X", "--key", "execution"], ["prodcheck", "preview", "--ticker", "KXFED-X", "--side", "yes", "--count", "1", "--limit", "0.10"],
             ["prodcheck", "review", "--ticker", "KXFED-X", "--side", "yes", "--count", "1", "--limit", "0.10"],
             ["prodcheck", "execute"], ["pilot", "preview", "--ticker", "KXBTC15M-X"], ["pilot", "run", "--run-id", "r", "--approval-file", "a"],
             ["rebind", "--db", "x.db", "--env", "prod", "--by", "me", "--key", "execution"],
             ["resolve-unknown", "--db", "x.db", "--intent", "i", *STATED, "--key", "execution"]]


def args(words):
    return cli.parser().parse_args(["--config", "kt.toml", *words])


def written_by_kt_exec_key(folder) -> str:
    """The file exactly as `kt-exec-key install` writes it (deploy/admin/kt_exec_key.py)."""
    path = os.path.join(folder, "env")
    with open(path, "w") as fh:
        fh.write("KALSHI_PROD_EXEC_KEY_ID=8f3c1d2e-0000-4000-8000-00000000abcd\nKALSHI_PROD_EXEC_PRIVATE_KEY_FILE=/etc/kt/exec/kalshi-exec.key\n")
    return path


def test_the_command_list_is_exactly_the_commands_that_use_the_execution_key():
    assert all(not cli.needs_execution_settings(args(w)) for w in DATA_ONLY)
    assert all(cli.needs_execution_settings(args(w)) for w in EXECUTION)
    # and every command the parser knows is one or the other (a new command is data-only until it is listed here)
    sub = next(a for a in cli.parser()._actions if a.dest == "cmd")
    assert set(sub.choices) >= {w[0] for w in DATA_ONLY + EXECUTION}


def test_a_data_only_command_never_opens_the_file_and_runs_without_the_two_settings(tmp_path, monkeypatch):
    garbage = tmp_path / "env"
    garbage.write_text("this is not a settings file $(rm -rf /)\n")       # read, it would be refused: never read
    opened = []
    real_open = open

    def watch(path, *a, **k):
        opened.append(str(path))
        return real_open(path, *a, **k)
    monkeypatch.setattr("builtins.open", watch)
    for w in DATA_ONLY:
        env = {cli.EXEC_SETTINGS_FILE: str(garbage), NAMES[0]: "leaked-id", NAMES[1]: "/etc/kt/exec/kalshi-exec.key", "KALSHI_PROD_KEY_ID": "data"}
        assert cli.execution_settings(args(w), env) == [], w
        assert env == {"KALSHI_PROD_KEY_ID": "data"}, w                     # the data key's settings stay; the execution key's are gone
    assert str(garbage) not in opened
    # nothing it calls can then find the execution key
    monkeypatch.setattr("builtins.open", real_open)
    for n in NAMES:
        monkeypatch.setenv(n, "x")
    monkeypatch.setenv(cli.EXEC_SETTINGS_FILE, str(garbage))
    cli.execution_settings(args(["status"]))
    assert not {n for n in NAMES if n in os.environ} and cli.EXEC_SETTINGS_FILE not in os.environ
    with pytest.raises(PermitError, match="no execution key is installed"):
        kalshi_client.Credentials.from_environment("prod", role=keyscope.EXECUTION)


def test_an_execution_command_reads_exactly_the_two_settings_kt_exec_key_writes(tmp_path):
    path = written_by_kt_exec_key(tmp_path)
    for w in EXECUTION:
        env = {cli.EXEC_SETTINGS_FILE: path}
        assert cli.execution_settings(args(w), env) == sorted(NAMES), w
        assert env == {NAMES[0]: "8f3c1d2e-0000-4000-8000-00000000abcd", NAMES[1]: "/etc/kt/exec/kalshi-exec.key"}, w
    # no execution key installed: nothing set; the command then says so itself
    env = {cli.EXEC_SETTINGS_FILE: str(tmp_path / "none" / "env")}
    assert cli.execution_settings(args(EXECUTION[0]), env) == [] and env == {}
    # not on the server (no file named): the environment as given, as before (tests, a development machine)
    env = {NAMES[0]: "dev-id", NAMES[1]: "/home/dev/exec.key"}
    assert cli.execution_settings(args(EXECUTION[0]), env) == [] and env == {NAMES[0]: "dev-id", NAMES[1]: "/home/dev/exec.key"}


@pytest.mark.parametrize("text", [
    "KALSHI_PROD_EXEC_KEY_ID=abc\nKALSHI_PROD_EXEC_PRIVATE_KEY_FILE=/etc/kt/exec/kalshi-exec.key\nKALSHI_PROD_KEY_ID=data\n",   # another setting
    "KALSHI_PROD_EXEC_KEY_ID=$(id)\nKALSHI_PROD_EXEC_PRIVATE_KEY_FILE=/etc/kt/exec/kalshi-exec.key\n",                          # shell text
    "export KALSHI_PROD_EXEC_KEY_ID=abc\nKALSHI_PROD_EXEC_PRIVATE_KEY_FILE=/etc/kt/exec/kalshi-exec.key\n",
    "KALSHI_PROD_EXEC_KEY_ID=abc\nKALSHI_PROD_EXEC_KEY_ID=abd\nKALSHI_PROD_EXEC_PRIVATE_KEY_FILE=/etc/kt/exec/kalshi-exec.key\n",  # twice
    "KALSHI_PROD_EXEC_KEY_ID=abc\n",                                                                                              # one of two
    "KALSHI_PROD_EXEC_KEY_ID=abc\nKALSHI_PROD_EXEC_PRIVATE_KEY_FILE=kalshi-exec.key\n",                                          # not absolute
    "KALSHI_PROD_EXEC_KEY_ID='abc'\nKALSHI_PROD_EXEC_PRIVATE_KEY_FILE=/etc/kt/exec/kalshi-exec.key\n",                           # quoted
    "-----BEGIN PRIVATE KEY-----\nMIIE\n-----END PRIVATE KEY-----\n"])                                                             # a key
def test_anything_but_the_two_lines_is_refused_and_nothing_of_it_is_used(tmp_path, text):
    path = tmp_path / "env"
    path.write_text(text)
    env = {cli.EXEC_SETTINGS_FILE: str(path)}
    with pytest.raises(PermitError) as e:
        cli.execution_settings(args(EXECUTION[0]), env)
    assert env == {} and "MIIE" not in str(e.value) and "$(id)" not in str(e.value) and "abc" not in str(e.value)


def test_the_whole_command_line_refuses_a_bad_file_before_anything_runs(tmp_path, monkeypatch, capsys):
    cfg = tmp_path / "kt.toml"
    cfg.write_text(f'state_dir = "{tmp_path / "state"}"\nartifacts_dir = "{tmp_path / "artifacts"}"\n')
    bad = tmp_path / "env"
    bad.write_text("KALSHI_PROD_EXEC_KEY_ID=$(id)\n")
    monkeypatch.setenv(cli.EXEC_SETTINGS_FILE, str(bad))
    assert cli.main(["--config", str(cfg), "prodcheck", "execute"]) == 2
    assert "not one of the execution key's two settings" in capsys.readouterr().err
    # a phrase given as an argument (as before Prompt 21) is refused before the file is read, and nothing is loaded
    assert cli.main(["--config", str(cfg), "prodcheck", "execute", "--run-id", "r", "--approve", "a"]) == 2
    out, err = capsys.readouterr()
    assert "takes no arguments" in out and "not one of the execution key's two settings" not in err
    monkeypatch.setenv(cli.EXEC_SETTINGS_FILE, str(bad))                   # a data-only command: the same file is never read
    monkeypatch.setenv(NAMES[0], "leaked")
    assert cli.main(["--config", str(cfg), "exposure"]) == 0
    assert NAMES[0] not in os.environ


def test_the_wrapper_names_the_file_and_never_reads_it(tmp_path):
    """deploy/bin/kt's own shell text, run with its paths moved into a folder and the engine replaced by a script that
    prints the environment it was given."""
    text = open(os.path.join(REPO, "deploy", "bin", "kt")).read()
    run = next(line for line in text.splitlines() if line.startswith("run='"))[len("run='"):-1]
    (tmp_path / "exec").mkdir()
    (tmp_path / "env").write_text("KALSHI_PROD_KEY_ID=data-id\nKALSHI_PROD_PRIVATE_KEY_FILE=/etc/kt/kalshi.key\n")
    (tmp_path / "exec" / "env").write_text("KALSHI_PROD_EXEC_KEY_ID=exec-id\nKALSHI_PROD_EXEC_PRIVATE_KEY_FILE=/etc/kt/exec/kalshi-exec.key\n")
    fake = tmp_path / "fake-kt"
    fake.write_text("#!/bin/sh\nenv\necho ARGS \"$@\"\n")
    fake.chmod(0o755)
    run = (run.replace("/etc/kt/exec/env", str(tmp_path / "exec" / "env")).replace("/etc/kt/env", str(tmp_path / "env"))
              .replace("/var/lib/kt", str(tmp_path)).replace("/opt/kalshi-trading/.venv/bin/kt", str(fake)))
    for words in (["status"], ["prodcheck", "execute"]):
        out = subprocess.run(["/bin/sh", "-c", run, "kt", *words], env={"PATH": "/usr/bin:/bin"}, capture_output=True, text=True, timeout=20).stdout
        got = dict(line.split("=", 1) for line in out.splitlines() if "=" in line and not line.startswith("ARGS"))
        assert got["KALSHI_PROD_KEY_ID"] == "data-id" and got[cli.EXEC_SETTINGS_FILE] == str(tmp_path / "exec" / "env")
        assert not [n for n in NAMES if n in got], words                    # the engine alone decides, by command
        assert f"ARGS --config /etc/kt/local.toml {' '.join(words)}" in out
