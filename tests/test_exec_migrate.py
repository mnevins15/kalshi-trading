"""The isolated sender's deployment files: the migration (dry run only: every path under a temporary folder, nothing
on this machine changed), the sender's unit, kt-pilot-start and kt-exec-run. What they do under a real systemd is
tests/systemd/sender_isolation.sh (CI, a disposable machine); this file checks only what can be read or dry-run."""
import os
import shutil
import stat
import subprocess
import sys

import pytest

from kalshi_trading import ledger as L

REPO = os.path.normpath(os.path.join(os.path.dirname(__file__), ".."))
DEPLOY = os.path.join(REPO, "deploy")
MIGRATE = os.path.join(DEPLOY, "admin", "kt-exec-migrate")


def server(root, *, stop=True, pending=False):
    """The files the bootstrap and kt-exec-key leave, under `root`."""
    for d in ("var/lib/kt/state", "etc/kt/exec"):
        os.makedirs(root / d, exist_ok=True)
    os.chmod(root / "var/lib/kt/state", 0o700)
    (root / "var/lib/kt/state/.kt-state").write_text("state folder\n")
    (root / "var/lib/kt/state/control.db").write_text("ledger")
    if stop:
        (root / "var/lib/kt/state/STOP").write_text("")
    for name, mode in (("kalshi-exec.key", 0o600), ("env", 0o640), ("installed.json", 0o640)):
        (root / "etc/kt/exec" / name).write_text("stand-in\n")
        os.chmod(root / "etc/kt/exec" / name, mode)
    if pending:
        (root / "etc/kt/exec/pending.key").write_text("half made\n")


def launcher(root):
    """The kt command the migration's Stage B record steps run (as this user, in a dry run): this checkout's."""
    path = root.parent / "kt-launcher"
    if not path.exists():
        path.write_text(f"#!{sys.executable}\nimport sys\nsys.path.insert(0, {os.path.join(REPO, 'src')!r})\n"
                        "from kalshi_trading.cli import main\nsys.exit(main())\n")
        os.chmod(path, 0o755)
    return str(path)


def migrate(root, *args):
    env = dict(os.environ, KT_MIGRATE_DRYROOT=str(root), KT_MIGRATE_KT=launcher(root))
    return subprocess.run(["bash", MIGRATE, *args], capture_output=True, text=True, env=env)


def mode(path):
    return oct(stat.S_IMODE(os.stat(path).st_mode))


def would_run(root):
    return (root / ".would-run").read_text().splitlines()


@pytest.mark.parametrize("state, refused", [("active", True), ("activating", True), ("inactive", False), ("failed", False)])
def test_neither_way_while_the_watcher_is_on(tmp_path, state, refused):
    """Its parts for the sender's side are started, or left out, only together with it: migrated under it, that side would never be
    seen, both switches would be set, and the sender's could not be confirmed. The script's own text, with the one line that keeps
    a dry run from asking systemd left out, and systemd stood in for."""
    root, bins = tmp_path / "root", tmp_path / "bin"
    server(root)
    shutil.copytree(DEPLOY, tmp_path / "src" / "deploy")
    script = tmp_path / "src" / "deploy" / "admin" / "kt-exec-migrate"
    text = script.read_text()
    body = text[text.index("watcher_on() {"):]
    guard = '    [ -z "$ROOT" ] || return 1\n'
    assert body.index(guard) < body.index("}")
    script.write_text(text[:text.index("watcher_on() {")] + body.replace(guard, "", 1))
    bins.mkdir()
    (bins / "systemctl").write_text(f'#!/bin/sh\n[ "$*" = "is-active kt-watch.service" ] || exit 9\necho {state}\n[ {state} = active ]\n')
    (bins / "systemctl").chmod(0o755)
    env = dict(os.environ, KT_MIGRATE_DRYROOT=str(root), KT_MIGRATE_KT=launcher(root), PATH=f"{bins}:{os.environ['PATH']}")
    before = sorted(str(p) for p in root.rglob("*"))
    for way in ("apply", "rollback"):
        r = subprocess.run(["bash", str(script), way], capture_output=True, text=True, env=env)
        if refused:
            assert r.returncode == 2 and "the watcher is turned on" in r.stderr and "sudo systemctl disable --now kt-watch" in r.stderr
            assert sorted(str(p) for p in root.rglob("*")) == sorted([*before, str(root / ".would-run")]) and would_run(root) == []
        else:
            assert r.returncode == 0, r.stderr


def test_apply_gives_the_key_to_root_and_its_settings_to_kt_exec_and_rollback_puts_everything_back(tmp_path):
    root = tmp_path / "root"
    server(root)
    before = {p: mode(root / p) for p in ("var/lib/kt/state", "etc/kt/exec/kalshi-exec.key", "etc/kt/exec/env")}
    r = migrate(root, "plan")
    assert r.returncode == 0 and "make the system user kt-exec" in r.stdout and not (root / ".would-run").exists()   # plan changes nothing
    assert "make the system group kt-sender, with no member" in r.stdout
    r = migrate(root, "apply")
    assert r.returncode == 0, r.stderr
    cmds = would_run(root)
    assert cmds[0].startswith("useradd --system --user-group --home-dir /var/lib/kt-exec") and "--shell /usr/sbin/nologin kt-exec" in cmds[0]
    assert "usermod -a -G kt,kt-strategy kt-exec" in cmds
    assert "groupadd --system kt-sender" in cmds                     # Prompt 22: the execution key's holders' group, no member
    assert not any(c.startswith(("usermod", "gpasswd")) and "kt-sender" in c for c in cmds)
    for line in ("chown root:kt-exec /etc/kt/exec", "chown root:root /etc/kt/exec/kalshi-exec.key", "chown root:kt-exec /etc/kt/exec/env",
                 "chown root:kt-exec /etc/kt/exec/installed.json", "chown kt-exec:kt-exec /var/lib/kt-exec/state", "chown kt:kt /var/lib/kt/state/published",
                 "systemctl daemon-reload"):
        assert line in cmds, line
    assert not any(c.startswith("chown") and c.endswith("/etc/kt/kalshi.key") for c in cmds)          # the data key is never touched
    assert mode(root / "var/lib/kt/state") == "0o710" and mode(root / "var/lib/kt/state/published") == "0o2750"
    assert mode(root / "var/lib/kt-exec/state") == "0o700" and (root / "var/lib/kt-exec/state/STOP").exists()   # a new sender starts stopped
    assert mode(root / "etc/kt/exec/kalshi-exec.key") == "0o600" and mode(root / "etc/kt/exec/env") == "0o640"
    unit = root / "etc/systemd/system/kt-exec-sender@.service"
    assert unit.read_text() == open(os.path.join(DEPLOY, "systemd", "kt-exec-sender@.service")).read()
    for name in ("kt-pilot-start", "kt-exec-run"):
        assert mode(root / "usr/local/sbin" / name) == "0o755"
    assert 'sender_state_dir = "/var/lib/kt-exec/state"' in r.stdout and "never edits" not in r.stdout
    assert (root / "var/lib/kt/state/control.db").read_text() == "ledger"                              # no ledger touched
    assert migrate(root, "check").returncode == 0
    pilot = root / "var/lib/kt-exec/state/pilot.db"
    pilot.write_text("the sender's records")                       # a file of the sender's that no one can read as a ledger
    r = migrate(root, "rollback")
    assert r.returncode != 0 and "cannot be read as a ledger" in r.stdout and "nothing was changed" in r.stderr
    assert migrate(root, "check").returncode == 0                   # refused before anything changed (round 15R: fail-closed)
    pilot.unlink()
    L.Ledger(str(pilot), writer=True).close()                       # the sender's ledger with no history at all
    (root / ".would-run").unlink()
    r = migrate(root, "rollback")
    assert r.returncode == 0, r.stderr
    cmds = would_run(root)
    for line in ("chown root:kt /etc/kt/exec", "chown kt:kt /etc/kt/exec/kalshi-exec.key", "chown root:kt /etc/kt/exec/env", "systemctl daemon-reload"):
        assert line in cmds, line
    assert {p: mode(root / p) for p in before} == before
    assert not unit.exists() and not (root / "usr/local/sbin/kt-pilot-start").exists() and not (root / "usr/local/sbin/kt-exec-run").exists()
    assert pilot.exists() and L.Ledger(str(pilot), readonly=True).intents() == []                        # its ledgers are records: kept
    assert "LEFT IN PLACE" in r.stdout and not any(c.startswith(("userdel", "rm -rf", "rm -r ")) for c in cmds)
    assert "the group kt-sender" in r.stdout and not any(c.startswith("groupdel") for c in cmds)
    assert migrate(root, "check").returncode != 0


@pytest.mark.parametrize("case, why", [("no_stop", "the STOP switch is not set"), ("pending", "half made"),
                                       ("no_server", "run deploy/bootstrap.sh first")])
def test_apply_and_rollback_refuse_before_changing_anything(tmp_path, case, why):
    root = tmp_path / "root"
    if case != "no_server":
        server(root, stop=case != "no_stop", pending=case == "pending")
    else:
        os.makedirs(root)
    for action in ("apply", "rollback"):
        r = migrate(root, action)
        assert r.returncode == 2 and why in r.stderr, (action, r.stderr)
        assert not (root / ".would-run").exists() or would_run(root) == []
        assert not (root / "var/lib/kt-exec").exists() and not (root / "etc/systemd").exists()


def unit(name):
    out, section = {}, None
    for line in open(os.path.join(DEPLOY, "systemd", name)):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("["):
            section = line.strip("[]")
            continue
        k, _, v = line.partition("=")
        out.setdefault(section, {}).setdefault(k, []).append(v)
    return out


def test_the_sender_unit_alone_gets_the_execution_key_and_is_never_enabled_or_restarted():
    u = unit("kt-exec-sender@.service")
    svc = u["Service"]
    assert "Install" not in u                                                   # never enabled, never at boot
    assert svc["User"] == ["kt-exec"] and svc["Restart"] == ["no"] and u["Unit"]["StartLimitIntervalSec"] == ["0"]
    assert svc["LoadCredential"] == ["kalshi-data.key:/etc/kt/kalshi.key", "kalshi-exec.key:/etc/kt/exec/kalshi-exec.key"]
    assert svc["ExecStart"] == ["/opt/kalshi-trading/.venv/bin/kt --config /etc/kt/local.toml pilot run --run-id %i --approval-file /run/kt-exec/arm/%i"]
    assert svc["ReadWritePaths"] == ["/var/lib/kt-exec/state /run/kt-pilot /run/kt-exec/arm"] and svc["ProtectSystem"] == ["strict"]
    assert svc["ProtectProc"] == ["default"]                                    # it reads the peer's cgroup
    assert svc["EnvironmentFile"] == ["/etc/kt/env"] and not any("PRIVATE_KEY_FILE" in v for v in svc.get("Environment", []))
    assert "AssertPathExists" in u["Unit"] and "/run/kt-exec/arm/%i" in u["Unit"]["AssertPathExists"]
    for other in ("kt.service", "kt-shadow.service", "kt-strategy@.service"):   # no other unit is given a key, and none sees /etc/kt/exec
        o = unit(other)["Service"]
        assert "LoadCredential" not in o and "kt-exec" not in str(o.get("User")), other
        hidden = " ".join(o.get("InaccessiblePaths", [])).split()
        assert "-/etc/kt/exec" in hidden or "-/etc/kt" in hidden, other


def test_kt_pilot_start_asks_for_the_phrase_and_never_takes_it_as_an_argument():
    text = open(os.path.join(DEPLOY, "bin", "kt-pilot-start")).read()
    code = "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("#"))
    assert "IFS= read -rs phrase" in code and '"$2"' not in code and "${2" not in code      # one argument: the run id; echo off
    assert 'if [ "$#" != 1 ]' in code and "[ ! -t 0 ] || [ ! -t 1 ]" in code                 # nothing else; a terminal only
    assert "chown kt-exec:kt-exec" in code and "chmod 0600" in code and "umask 077" in code
    for refusal in ("STOP switch is set", "already running", "the shadow run is not running", "not a run id", "takes the run id alone", "needs your terminal"):
        assert refusal in code, refusal
    assert code.index("STOP") < code.index("read -rs phrase") < code.index("systemctl start")
    assert "systemctl enable" not in code and "--no-block" not in code


def test_kt_exec_run_loads_the_execution_key_only_for_the_commands_that_sign_with_it():
    text = open(os.path.join(DEPLOY, "bin", "kt-exec-run")).read()
    code = "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("#"))
    # Two such blocks since Prompt 22: the group choice (kt-sender for a command that signs), then the credential.
    # Neither the code before the last one nor the first one names the execution key's file.
    assert code.count('if [ "$exec_key" = yes ]; then') == 2
    always, _, rest = code.rpartition('if [ "$exec_key" = yes ]; then')
    assert "kalshi-exec.key" not in always and "LoadCredential=kalshi-exec.key" in rest.split("fi", 1)[0]
    assert "gid=kt-sender" in always.split('if [ "$exec_key" = yes ]; then', 1)[1].split("fi", 1)[0]
    assert "LoadCredential=kalshi-data.key:/etc/kt/kalshi.key" in always
    assert 'only kt-pilot-start starts the sender' in text or "started by `sudo kt-pilot-start" in code
    assert "--uid=kt-exec" in code and "ProtectSystem=strict" in code and "ReadWritePaths=/var/lib/kt-exec/state" in code
    for c in ('"prodcheck preview"', '"prodcheck execute"', '"prodcheck review"', '"pilot preview"', 'if [ "$key" = execution ]'):
        assert c in code, c
    assert '" --key execution "' not in code and 'args=" $* "' not in code      # whole words only (Prompt 20): no substring


def test_kt_exec_run_names_its_units_so_the_emergency_stop_and_the_migration_find_them():
    run = open(os.path.join(DEPLOY, "bin", "kt-exec-run")).read()
    assert '--unit="kt-exec-run-$(date -u +%Y%m%dT%H%M%S)-$$"' in run
    migrate = open(os.path.join(DEPLOY, "admin", "kt-exec-migrate")).read()
    running = migrate[migrate.index("running() {"):migrate.index("}", migrate.index("running() {"))]
    assert "'kt-exec-sender@*' 'kt-exec-run-*'" in running                  # no migration while either runs


def test_the_scripts_parse_and_are_executable():
    for rel in ("bin/kt-pilot-start", "bin/kt-exec-run", "admin/kt-exec-migrate"):
        path = os.path.join(DEPLOY, rel)
        assert os.access(path, os.X_OK), rel
        assert subprocess.run(["bash", "-n", path], capture_output=True).returncode == 0, rel
    for rel in ("tests/systemd/sender_isolation.sh", "tests/systemd/key_isolation.sh", "tests/systemd/stage_b_operator.sh",
                "tests/systemd/update_path.sh"):
        assert subprocess.run(["bash", "-n", os.path.join(REPO, rel)], capture_output=True).returncode == 0, rel
