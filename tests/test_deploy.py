"""The server set-up material in deploy/: the bootstrap script is idempotent and never touches what belongs to the
owner; the service units start the engine disarmed and keep the strategy process off the network and away from the
credentials; nothing in there can arm, trade or contact an exchange.

What these tests are: the bootstrap script run for real against an empty folder (its documented dry root), where it
writes every file and only LISTS the commands that would change a system. What they are not: a run on a server.
"""
import hashlib
import importlib.util
import json
import os
import re
import shutil
import stat
import subprocess
import tomllib
from decimal import Decimal

import pytest

from kalshi_trading import cli

REPO = os.path.normpath(os.path.join(os.path.dirname(__file__), ".."))
DEPLOY = os.path.join(REPO, "deploy")
SCRIPTS = ["bootstrap.sh", "bin/kt", "bin/kt-offline", "bin/kt-emergency-stop", "bin/kt-update", "bin/kt-set-key", "bin/kt-exec-key", "bin/kt-server-check",
           "bin/kt-scan-keys"]
UNITS = ["kt.service", "kt-strategy.socket", "kt-strategy@.service", "kt-shadow.service"]
WATCHER_UNITS = ["kt-watch.service", "kt-watch-facts@.service", "kt-watch-stop@.path", "kt-watch-stop@.service"]
UNITS += WATCHER_UNITS


def unit(name: str) -> dict:
    """{section: {key: [values in order]}} of a unit file."""
    out, section = {}, None
    with open(os.path.join(DEPLOY, "systemd", name)) as fh:
        for line in fh:
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            if line.startswith("["):
                section = line.strip("[]")
                out[section] = {}
                continue
            k, v = line.split("=", 1)
            out[section].setdefault(k, []).append(v)
    return out


def tree(root: str) -> dict:
    out = {}
    for d, dirs, files in os.walk(root):
        for name in dirs + files:
            if name == ".would-run":                                         # the listing itself is compared separately
                continue
            p = os.path.join(d, name)
            st = os.lstat(p)
            digest = hashlib.sha256(open(p, "rb").read()).hexdigest() if stat.S_ISREG(st.st_mode) else "dir"
            out[os.path.relpath(p, root)] = (oct(stat.S_IMODE(st.st_mode)), digest)
    return out


def bootstrap(root, *args) -> list[str]:
    env = {k: v for k, v in os.environ.items() if k != "SUDO_USER"}
    env["KT_BOOTSTRAP_DRYROOT"] = str(root)
    run = subprocess.run(["bash", os.path.join(DEPLOY, "bootstrap.sh"), *args], capture_output=True, text=True, env=env)
    assert run.returncode == 0, run.stderr + run.stdout
    with open(os.path.join(root, ".would-run")) as fh:
        return fh.read().splitlines()


@pytest.mark.parametrize("name", SCRIPTS)
def test_every_script_parses_and_is_executable(name):
    path = os.path.join(DEPLOY, name)
    shell = open(path).readline().strip()
    assert shell in ("#!/bin/sh", "#!/bin/bash", "#!/usr/bin/env bash")
    assert os.access(path, os.X_OK) or name == "bootstrap.sh"               # bootstrap is started with `bash <path>`
    assert subprocess.run(["sh" if shell == "#!/bin/sh" else "bash", "-n", path], capture_output=True).returncode == 0


def test_bootstrap_is_idempotent_and_never_touches_what_is_the_owners(tmp_path):
    root = tmp_path / "root"
    first = bootstrap(root)
    after_first = tree(root)
    second = bootstrap(root)
    assert tree(root) == after_first                                        # a second run writes nothing
    # ... and does less: what only follows a change (reloads, the first-install STOP switch) is not repeated
    assert set(second) < set(first) and sorted(set(first) - set(second)) == [
        "chown kt:kt /var/lib/kt/state/STOP", "systemctl daemon-reload", "systemctl reload ssh", "systemctl restart chrony", "systemctl restart systemd-journald"]
    assert bootstrap(root) == second and tree(root) == after_first          # and a third is the second again

    # what a server is given
    assert after_first["var/lib/kt/state"][0] == "0o700"
    assert after_first["var/lib/kt/artifacts"][0] == "0o2750"               # set-group-id: the strategy user may read the model
    assert after_first["var/lib/kt/incoming"][0] == "0o700"
    assert after_first["etc/kt"][0] == "0o750"                              # and it stays so after files are put inside it
    assert after_first["etc/kt/local.toml"][0] == "0o640"
    assert after_first["var/lib/kt-deploy/.ssh"][0] == "0o700" and after_first["var/lib/kt-deploy/.ssh/known_hosts"][0] == "0o600"
    assert "var/lib/kt-deploy/.ssh/id_ed25519" not in after_first          # the key is made on the server, by the owner's first block
    assert after_first["etc/systemd/system/kt.service"][0] == "0o644"
    for name in ("usr/local/bin/kt", "usr/local/sbin/kt-emergency-stop", "usr/local/sbin/kt-offline", "usr/local/sbin/kt-update",
                 "usr/local/sbin/kt-set-key", "usr/local/sbin/kt-exec-key", "usr/local/sbin/kt-server-check", "usr/local/sbin/kt-scan-keys"):
        assert after_first[name][0] == "0o755"
    # root's key tool: root's own copy of the module, and the execution key's folder made before the services start
    assert after_first["usr/local/lib/kt-admin/kt_exec_key.py"] == (
        "0o644", hashlib.sha256(open(os.path.join(DEPLOY, "admin", "kt_exec_key.py"), "rb").read()).hexdigest())
    assert after_first["etc/kt/exec"] == ("0o750", "dir") and not [k for k in after_first if k.startswith("etc/kt/exec/")]
    for name in UNITS:
        assert after_first[f"etc/systemd/system/{name}"][1] == hashlib.sha256(open(os.path.join(DEPLOY, "systemd", name), "rb").read()).hexdigest()
    assert "var/lib/kt/state/.kt-state" in after_first and "var/lib/kt/state/STOP" in after_first      # a new server starts stopped
    assert "etc/kt/kalshi.key" not in after_first and "etc/kt/env" not in after_first                   # credentials are never its business
    ssh = (root / "etc/ssh/sshd_config.d/01-kt-hardening.conf").read_text()
    assert "PasswordAuthentication no" in ssh and "PermitRootLogin no" in ssh and "AllowUsers" not in ssh   # no login name known here

    # the owner's own changes survive every later run
    (root / "etc/kt/local.toml").write_text("# the owner's edit\n")
    (root / "etc/kt/kalshi.key").write_text("not a real key\n")
    (root / "etc/kt/env").write_text("KALSHI_PROD_KEY_ID=x\n")
    (root / "etc/kt/exec/env").write_text("KALSHI_PROD_EXEC_KEY_ID=y\n")
    (root / "etc/kt/exec/kalshi-exec.key").write_text("not a real key either\n")
    os.remove(root / "var/lib/kt/state/STOP")                               # the owner removed the STOP switch deliberately
    (root / "var/lib/kt/state/pilot.db").write_text("a ledger")
    again = bootstrap(root)
    assert (root / "etc/kt/local.toml").read_text() == "# the owner's edit\n"
    assert (root / "etc/kt/kalshi.key").read_text() == "not a real key\n" and (root / "etc/kt/env").read_text() == "KALSHI_PROD_KEY_ID=x\n"
    assert (root / "etc/kt/exec/env").read_text() == "KALSHI_PROD_EXEC_KEY_ID=y\n"
    assert (root / "etc/kt/exec/kalshi-exec.key").read_text() == "not a real key either\n"
    assert not (root / "var/lib/kt/state/STOP").exists()                    # set on a first install only
    assert (root / "var/lib/kt/state/pilot.db").read_text() == "a ledger"
    assert again == second


def test_a_later_bootstrap_leaves_what_the_sender_migration_changed(tmp_path):
    """kt-update runs the bootstrap again. After kt-exec-migrate it must neither give the execution key's folder back
    to kt (root:kt) nor close the state folder the sender passes through (round 15R)."""
    root = tmp_path / "root"
    first = bootstrap(root)
    assert "chown root:kt /etc/kt/exec" in first and oct(os.stat(root / "var/lib/kt/state").st_mode & 0o777) == "0o700"
    os.makedirs(root / "var/lib/kt-exec/state")
    (root / "var/lib/kt-exec/state/.kt-exec-state").write_text("the sender's folder\n")      # what the migration leaves
    os.chmod(root / "var/lib/kt/state", 0o710)
    pointer = root / "etc/kt/stage-b-record"
    pointer.write_text(json.dumps(dict(authoritative=str(root / "var/lib/kt-exec/state/prodcheck.db"), by="kt-exec-migrate apply",
                                       id="m-1", ts=1), sort_keys=True) + "\n")
    again = bootstrap(root)
    assert "chown root:kt /etc/kt/exec" not in again and not any(c.endswith(" /etc/kt/exec") for c in again)
    assert oct(os.stat(root / "var/lib/kt/state").st_mode & 0o777) == "0o710"
    # after a rollback the pointer names the engine user's ledger again: the bootstrap's own modes are back, though the
    # sender's folder (and its marker) stay as records
    pointer.write_text(json.dumps(dict(authoritative=str(root / "var/lib/kt/state/prodcheck.db"), by="kt-exec-migrate rollback",
                                       id="r-1", ts=2), sort_keys=True) + "\n")
    back = bootstrap(root)
    assert "chown root:kt /etc/kt/exec" in back and oct(os.stat(root / "var/lib/kt/state").st_mode & 0o777) == "0o700"


def test_an_update_puts_its_own_sender_wrapper_in_place_on_a_migrated_server_only(tmp_path):
    """Prompt 20: kt-exec-migrate apply installs /usr/local/sbin/kt-exec-run, and an update never runs the migration
    again, so the bootstrap an update runs puts the wrapper of the code it installs in its place, on a migrated server
    only. Before the migration (and after its rollback) nothing of the sender is installed by the bootstrap.
    Prompt 21: kt-pilot-start and the sender's unit too (kt-server-check compares all three with the checkout; they
    are unchanged since the migration, so on the owner's server nothing is written for them), with a reload of
    systemd when the unit was written."""
    root = tmp_path / "root"
    wrapper, mine = root / "usr/local/sbin/kt-exec-run", os.path.join(DEPLOY, "bin", "kt-exec-run")
    sender_files = {root / "usr/local/sbin/kt-pilot-start": (os.path.join(DEPLOY, "bin", "kt-pilot-start"), "0o755"),
                    root / "etc/systemd/system/kt-exec-sender@.service": (os.path.join(DEPLOY, "systemd", "kt-exec-sender@.service"), "0o644")}
    first = bootstrap(root)
    assert not wrapper.exists() and not any("kt-exec-run" in c for c in first)
    assert not any("kt-sender" in c for c in first)              # Prompt 22: the key holders' group, on a migrated server only
    assert not any(p.exists() for p in sender_files) and not any("kt-pilot-start" in c or "kt-exec-sender" in c for c in first)
    os.makedirs(root / "var/lib/kt-exec/state")
    (root / "var/lib/kt-exec/state/.kt-exec-state").write_text("the sender's folder\n")
    pointer = root / "etc/kt/stage-b-record"
    pointer.write_text(json.dumps(dict(authoritative=str(root / "var/lib/kt-exec/state/prodcheck.db"), by="kt-exec-migrate apply",
                                       id="m-1", ts=1), sort_keys=True) + "\n")
    wrapper.write_text("#!/bin/bash\n# the wrapper an earlier migration installed\n")
    os.chmod(wrapper, 0o755)
    again = bootstrap(root)
    assert open(wrapper, "rb").read() == open(mine, "rb").read() and oct(os.stat(wrapper).st_mode & 0o777) == "0o755"
    assert "chown root:root /usr/local/sbin/kt-exec-run" in again
    for path, (src, mode) in sender_files.items():
        assert open(path, "rb").read() == open(src, "rb").read() and oct(os.stat(path).st_mode & 0o777) == mode, path
        assert f"chown root:root /{path.relative_to(root)}" in again
    assert "systemctl daemon-reload" in again                    # the sender's unit was written in this run
    assert "groupadd --system kt-sender" in again and again.index("groupadd --system kt-sender") < again.index("chown root:root /usr/local/sbin/kt-exec-run")
    before = os.stat(wrapper).st_mtime_ns
    same = bootstrap(root)                                       # the same code again: the file is left as it is
    assert os.stat(wrapper).st_mtime_ns == before and open(wrapper, "rb").read() == open(mine, "rb").read()
    assert "chown root:root /usr/local/sbin/kt-exec-run" in same     # its owner and mode are set again (`put`)
    pointer.write_text(json.dumps(dict(authoritative=str(root / "var/lib/kt/state/prodcheck.db"), by="kt-exec-migrate rollback",
                                       id="r-1", ts=2), sort_keys=True) + "\n")
    os.remove(wrapper)                                           # what the migration's rollback removes
    for path in sender_files:
        os.remove(path)
    back = bootstrap(root)
    assert not wrapper.exists() and not any("kt-exec-run" in c for c in back)
    assert not any(p.exists() for p in sender_files) and not any("kt-pilot-start" in c or "kt-exec-sender" in c for c in back)


def test_what_bootstrap_would_run_on_a_server_arms_nothing_and_contacts_no_exchange(tmp_path):
    cmds = bootstrap(tmp_path / "root")
    text = "\n".join(cmds)
    for needed in ("apt-get install -y -q --no-install-recommends git make", "useradd --system --user-group --home-dir /var/lib/kt --no-create-home --shell /usr/sbin/nologin kt",
                   "useradd --system --user-group --home-dir /nonexistent --no-create-home --shell /usr/sbin/nologin kt-strategy",
                   "ufw default deny incoming", "ufw allow 22/tcp", "ufw default allow outgoing", "ufw --force enable", "sshd -t",
                   "chown kt:kt /var/lib/kt/state", "chown kt:kt-strategy /var/lib/kt/artifacts", "chown root:kt /etc/kt/local.toml",
                   "chown root:kt /etc/kt/exec", "chown root:root /usr/local/lib/kt-admin/kt_exec_key.py", "python3-cryptography",
                   "systemctl daemon-reload", "systemctl enable --now kt-strategy.socket", "systemctl enable kt.service", "systemctl restart kt.service"):
        assert needed in text, needed
    # every package is installed against a hash-locked file, as the unprivileged deploy user
    installs = [c for c in cmds if "pip install" in c or "make -C" in c or "uv python install" in c or "-m venv" in c]
    assert len(installs) == 5 and all(c.startswith("as kt-deploy: ") for c in installs)
    assert "--require-hashes --only-binary :all: -r /opt/kalshi-trading/requirements/tools.lock" in text
    assert "uv python install --no-bin 3.13.14" in text
    assert "make -C /opt/kalshi-trading install install-live PY=/opt/kt-python/cpython-3.13.14-linux-x86_64-gnu/bin/python3.13" in text
    assert "make -C /opt/kalshi-trading install-strategy" in text
    # nothing that arms, trades, releases, or talks to an exchange or a data source
    for forbidden in ("kalshi.com", "ack-release", "prodcheck", "prod read-check", "approve-model", "pilot", "shadow arm", "shadow run", "shadow preview",
                      "resume", "clear-halt", "coinbase", "kraken", "bitstamp", "deribit", "cfbenchmarks", "curl ", "wget ", "ufw default deny outgoing", "KALSHI_"):
        assert forbidden not in text, forbidden
    # the shadow unit's file is put in place, and that is all: no command enables, starts or otherwise names it
    assert [c for c in cmds if "shadow" in c] == ["chown root:root /etc/systemd/system/kt-shadow.service"]
    # outgoing filtering is opt-in, and then DHCP, DNS and time stay open
    strict = "\n".join(bootstrap(tmp_path / "strict", "--restrict-outbound"))
    for needed in ("ufw default deny outgoing", "ufw allow out 53", "ufw allow out 67:68/udp", "ufw allow out 123/udp", "ufw allow out 443/tcp", "ufw allow out 22/tcp"):
        assert needed in strict
    assert "ufw default allow outgoing" not in strict
    quiet = "\n".join(bootstrap(tmp_path / "quiet", "--no-firewall", "--no-ssh-hardening"))
    assert not re.search(r"^(ufw|sshd) ", quiet, re.M) and "reload ssh" not in quiet and not (tmp_path / "quiet/etc/ssh").exists()
    bad = subprocess.run(["bash", os.path.join(DEPLOY, "bootstrap.sh"), "--arm"], capture_output=True, text=True, env=dict(os.environ, KT_BOOTSTRAP_DRYROOT=str(tmp_path / "bad")))
    assert bad.returncode == 1 and "unknown option" in bad.stderr


def test_the_engine_service_starts_disarmed_restarts_itself_and_may_write_only_its_ledgers(capsys):
    u = unit("kt.service")
    svc = u["Service"]
    words = svc["ExecStart"][0].split()
    assert words[:3] == ["/opt/kalshi-trading/.venv/bin/kt", "--config", "/etc/kt/local.toml"] and words[3] == "service"
    with pytest.raises(SystemExit) as e:                                    # the command line exists exactly as written
        cli.main(words[3:] + ["--help"])
    assert e.value.code == 0 and "heartbeat" in capsys.readouterr().out
    interval = int(words[words.index("--interval") + 1])
    assert svc["Type"] == ["notify"] and int(svc["WatchdogSec"][0]) >= 3 * interval          # a hang is noticed, a slow beat is not one
    assert svc["Restart"] == ["always"] and svc["User"] == ["kt"] and svc["Group"] == ["kt"]
    assert svc["EnvironmentFile"] == ["-/etc/kt/env"]                       # optional: a fresh server has no credentials
    assert svc["InaccessiblePaths"] == ["-/etc/kt/exec"]                    # the execution key is not the service's
    assert not any("KALSHI" in v for v in svc.get("Environment", []))       # and none are written into the unit
    assert svc["ReadWritePaths"] == ["/var/lib/kt/state"] and svc["ProtectSystem"] == ["strict"] and svc["NoNewPrivileges"] == ["yes"]
    assert svc["CapabilityBoundingSet"] == [""] and svc["StandardOutput"] == ["journal"]
    assert u["Unit"]["AssertPathExists"] == ["/var/lib/kt/state/.kt-state"]  # missing storage stops the start; it is never re-created
    assert u["Install"]["WantedBy"] == ["multi-user.target"]
    # what "starts disarmed" rests on: the service command runs recovery before anything else
    import inspect
    body = inspect.getsource(cli.cmd_service)
    assert body.index("cmd_recover(a, cfg)") < body.index('_sd_notify("READY=1")')


def test_the_shadow_unit_runs_the_read_only_command_is_never_started_for_the_owner_and_never_retries_a_refusal(capsys, tmp_path):
    u = unit("kt-shadow.service")
    svc, engine = u["Service"], unit("kt.service")["Service"]
    words = svc["ExecStart"][0].split()
    assert words == ["/opt/kalshi-trading/.venv/bin/kt", "--config", "/etc/kt/local.toml", "shadow", "run"]
    with pytest.raises(SystemExit) as e:                                    # the command line exists exactly as written
        cli.main(words[3:] + ["--help"])
    assert e.value.code == 0 and "usage: kt shadow run" in capsys.readouterr().out
    # a refusal is exit 2 and is not retried; a fault is restarted, where the resume rule of the authorization decides
    assert svc["Restart"] == ["on-failure"] and svc["RestartPreventExitStatus"] == ["2"] and int(u["Unit"]["StartLimitBurst"][0]) <= 5
    import inspect
    from kalshi_trading.modes import shadow_run
    body = inspect.getsource(cli.cmd_shadow)
    assert "return 3" in body and "except (guards.IsolationError, PermitError)" in body
    # the watchdog is fed from the loop that decides seconds, many times within its limit
    assert svc["Type"] == ["notify"] and int(svc["WatchdogSec"][0]) >= 20 * shadow_run.WATCH_EVERY_S
    run = inspect.getsource(shadow_run.start)
    assert 'notify("WATCHDOG=1")' in run and 'notify("READY=1")' in run
    assert run.index("shadow.require_ready(") < run.index("api = connect_api()") < run.index("series.live_run(")    # every gate, then the client, then the run
    # the same confinement as the engine service: its own user, the state folder and nothing else, no privilege
    for key in ("User", "Group", "UMask", "EnvironmentFile", "InaccessiblePaths", "ReadWritePaths", "ProtectSystem", "NoNewPrivileges", "CapabilityBoundingSet",
                "RestrictAddressFamilies", "SystemCallFilter", "PrivateTmp", "ProtectHome", "StandardOutput"):
        assert svc[key] == engine[key], key
    assert not any("KALSHI" in v for v in svc.get("Environment", []))
    assert "kt.service" in u["Unit"]["After"][0].split()                     # the engine's start-up recovery runs first
    # installed by the bootstrap, and neither enabled nor started by it or by anything else here
    cmds = bootstrap(tmp_path / "root")
    assert os.path.exists(tmp_path / "root/etc/systemd/system/kt-shadow.service")
    assert [c for c in cmds if "shadow" in c] == ["chown root:root /etc/systemd/system/kt-shadow.service"]          # its file's owner, nothing else
    for name in ("kt-emergency-stop", "kt-update", "kt-set-key"):           # what touches the unit only ever stops it
        code = open(os.path.join(DEPLOY, "bin", name)).read()
        uses = [line.strip() for line in code.splitlines() if "kt-shadow" in line and not line.lstrip().startswith("#")]
        assert uses and all("systemctl stop kt-shadow.service" in x or "is-active kt-shadow.service" in x for x in uses), (name, uses)


def test_a_process_that_holds_what_is_sealed_or_the_order_key_leaves_no_core_file():
    """systemd ends one that hangs (`WatchdogSec`) by SIGABRT, whose default is a core file with all its memory in it."""
    for name in ("kt-shadow.service", "kt-strategy@.service", "kt-exec-sender@.service"):
        assert unit(name)["Service"]["LimitCORE"] == ["0"], name
    with open(os.path.join(DEPLOY, "bin", "kt-exec-run"), encoding="utf-8") as fh:
        assert "LimitCORE=0" in fh.read()


def test_a_read_only_system_holds_run_too():
    """`ProtectSystem=strict` alone makes /run read-only. Beside any option that brings the API file systems with it, systemd 255
    leaves /run out, and the engine's own service could write into this boot's record of permissions: CI's machine showed it
    (tests/systemd/permits.sh). Every unit and every one-time command is held to it, whichever of them is added next."""
    brings = ("MountAPIVFS=", "ProtectKernelTunables=", "ProtectControlGroups=", "ProtectProc=", "ProcSubset=")
    texts = {os.path.relpath(p, DEPLOY): open(p, encoding="utf-8").read() for folder in ("systemd", "bin", "admin")
             for p in (os.path.join(DEPLOY, folder, n) for n in sorted(os.listdir(os.path.join(DEPLOY, folder)))) if os.path.isfile(p)}
    strict = {n for n, t in texts.items() if "ProtectSystem=strict" in t}
    both = {n for n in strict if any(b in texts[n] for b in brings)}
    assert both == {"bin/kt-offline", *(f"systemd/{n}" for n in (*UNITS, *WATCHER_UNITS, "kt-exec-sender@.service") if n.endswith(".service"))}
    assert strict - both == {"bin/kt-exec-run", "bin/kt-server-check"}
    for name in both:
        assert texts[name].count("ReadOnlyPaths=/run") == 1, name
        if name.startswith("systemd/"):
            svc = unit(name.split("/")[1])["Service"]
            assert svc["ReadOnlyPaths"] == ["/run"] and "MountAPIVFS" not in svc, name
    # what may be written there all the same, each by its own path
    written = {n: [p for p in unit(n.split("/")[1])["Service"].get("ReadWritePaths", [""])[0].split() if "/run/" in p] for n in both if n.startswith("systemd/")}
    assert {n: p for n, p in written.items() if p} == {
        "systemd/kt-exec-sender@.service": ["/run/kt-pilot", "/run/kt-exec/arm"], "systemd/kt-watch.service": ["-/run/kt-watch-stop"],
        "systemd/kt-watch-facts@.service": ["-/run/kt-watch-facts/%i"]}


def test_this_boots_record_of_permissions_is_made_empty_in_memory_and_nothing_here_gives_one(tmp_path):
    """docs/RUNBOOK.md, "Permissions". systemd makes the folder at every boot, and the set-up makes it once; /run is emptied by a
    restart of the machine, which ends every permission. No script, unit or file of this folder gives one."""
    from kalshi_trading import permissions
    root = tmp_path / "root"
    cmds = bootstrap(root)
    create = "systemd-tmpfiles --create /etc/tmpfiles.d/kt.conf"
    assert cmds.count(create) == 1 and cmds.index("chown root:root /etc/tmpfiles.d/kt.conf") < cmds.index(create) < cmds.index("systemctl restart kt.service")
    assert bootstrap(root).count(create) == 1                                # at every update: a folder that is there keeps what it holds
    assert not (root / "run").exists() and tree(root)["etc/tmpfiles.d/kt.conf"][0] == "0o644"
    lines = [line.split() for line in (root / "etc/tmpfiles.d/kt.conf").read_text().splitlines() if line.strip() and not line.startswith("#")]
    assert lines == [["d", permissions.RUN_DIR, "2750", "kt", "kt", "-"]] and permissions.RUN_DIR.startswith("/run/")
    for d, _, files in os.walk(DEPLOY):
        for name in files:
            if not name.endswith(".pyc"):
                text = open(os.path.join(d, name)).read()
                assert not re.search(r"permit\s+give|PERMIT (diagnostic|history|blind|paper|pilot)|KT_TEST_PERMIT_DIR", text), name
                assert "kt-permit" not in text or name in ("tmpfiles-kt.conf", "bootstrap.sh", "kt_layout.py"), name


def test_the_watcher_is_installed_off_and_one_that_is_on_goes_on_with_the_new_code(tmp_path):
    """docs/RUNBOOK.md, "The watcher". Its files are put in place and its user is made; nothing enables or starts it. The one
    command that names it restarts it only if it runs already."""
    cmds = bootstrap(tmp_path / "root")
    assert [c for c in cmds if "kt-watch" in c] == [
        "useradd --system --user-group --home-dir /nonexistent --no-create-home --shell /usr/sbin/nologin kt-watch",
        *(f"chown root:root /etc/systemd/system/{name}" for name in WATCHER_UNITS), "systemctl try-restart kt-watch.service"]
    assert bootstrap(tmp_path / "root")[-1:] == cmds[-1:] == ["systemctl try-restart kt-watch.service"]
    for name in WATCHER_UNITS:                                              # one switch: the rest starts and stops with it
        assert ("Install" in unit(name)) is (name == "kt-watch.service"), name
        assert name == "kt-watch.service" or "/var/lib/%i/state" in unit(name).get("Unit", {}).get("ConditionPathExists", []) + [
            w.strip("\"'").removesuffix("/STOP") for w in unit(name).get("Service", {}).get("ExecStart", [""])[0].split()], name
    u = unit("kt-watch.service")
    assert sorted(u["Unit"]["Wants"][0].split()) == ["kt-watch-facts@kt-exec.service", "kt-watch-facts@kt.service", "kt-watch-stop@kt-exec.path", "kt-watch-stop@kt.path"]
    for name in ("kt-watch-facts@.service", "kt-watch-stop@.path"):
        assert unit(name)["Unit"]["PartOf"] == ["kt-watch.service"]
    for rel in ("kt-emergency-stop", "kt-offline", "kt-set-key", "kt-exec-run", "kt-pilot-start"):
        assert "kt-watch" not in open(os.path.join(DEPLOY, "bin", rel)).read(), rel
    for rel in ("bin/kt-update", "admin/kt-exec-migrate"):                  # these two ask whether it is on, and name the owner's command to turn it off
        text = open(os.path.join(DEPLOY, rel)).read()
        assert set(re.findall(r"systemctl ([a-z-]+(?: --now)?) kt-watch", text)) <= {"is-active", "is-enabled", "disable --now"}, rel
        assert re.findall(r"sudo systemctl disable --now kt-watch", text) and not re.search(r"^\s*systemctl disable", text, re.M), rel


def test_the_watchers_units_can_set_a_stop_and_do_nothing_else(capsys):
    """What each of them runs, as whom, and what is closed to it (the modes of the folders: tests/test_watch.py, and the layout
    check's own tests)."""
    main, facts, path, stop = (unit(name) for name in WATCHER_UNITS)
    kt = "/opt/kalshi-trading/.venv/bin/kt"
    assert main["Service"]["ExecStart"] == [f"{kt} watch run"] and facts["Service"]["ExecStart"] == [f"{kt} watch facts --side %i"]
    for words in (["watch", "run"], ["watch", "facts"], ["watch", "status"]):
        with pytest.raises(SystemExit) as e:
            cli.main([*words, "--help"])
        assert e.value.code == 0 and "usage: kt " + " ".join(words) in capsys.readouterr().out
    with pytest.raises(SystemExit):                                         # and there is no other: none that clears, arms or sends
        cli.main(["watch", "--help"])
    assert "{status,run,facts}" in capsys.readouterr().out
    # the only program that touches a switch creates it, as the folder's owner; root only takes the request away, afterwards
    assert stop["Service"]["User"] == ["%i"] and stop["Service"]["Type"] == ["oneshot"]
    assert stop["Service"]["ExecStart"] == ["""/bin/sh -c ': >> "/var/lib/%i/state/STOP"'"""]
    assert stop["Service"]["ExecStartPost"] == ["+/bin/rm -f /run/kt-watch-stop/%i"] and path["Path"] == {"PathExists": ["/run/kt-watch-stop/%i"]}
    root = [v for u in (main, facts, stop) for k, vs in u["Service"].items() if k.startswith("Exec") for v in vs if v.lstrip("-@:").startswith("+")]
    assert sorted(root) == sorted(["+/usr/bin/install -d -m 1730 -o root -g kt-watch /run/kt-watch-stop",
                                   "+/usr/bin/install -d -m 2750 -o %i -g kt-watch /run/kt-watch-facts/%i", "+/bin/rm -f /run/kt-watch-stop/%i",
                                   "+/bin/mkdir -p -m 0755 /run/credentials", "-+/usr/bin/install -d -m 0700 -o kt-exec -g kt-exec /run/kt-exec",
                                   "+/bin/rm -f /run/kt-watch-stop/kt /run/kt-watch-stop/kt-exec"])
    assert main["Service"]["ExecStopPost"] == ["+/bin/rm -f /run/kt-watch-stop/kt /run/kt-watch-stop/kt-exec"]      # no request outlives the watcher
    # the watcher: its own user, no network, no key, no ledger; it may write its own two folders and the requests
    svc = main["Service"]
    assert svc["User"] == svc["Group"] == ["kt-watch"] and "SupplementaryGroups" not in svc
    assert {"-/etc/kt", "-/var/lib/kt/state", "-/var/lib/kt-exec/state", "-/run/credentials"} <= set(svc["InaccessiblePaths"][0].split())
    assert svc["ReadWritePaths"] == ["-/run/kt-watch-stop"] and svc["StateDirectory"] == svc["RuntimeDirectory"] == ["kt-watch"]
    assert facts["Service"]["User"] == ["%i"] and facts["Service"]["ReadWritePaths"] == ["/var/lib/%i/state -/run/kt-watch-facts/%i"]
    # a sender's credentials and the approval that waits for it belong to the sender's facts step's own user: hidden by path, and the
    # folders are made first, for one that is made after the step has started would not be
    hidden = facts["Service"]["InaccessiblePaths"][0].split()
    assert {"-/etc/kt", "-/run/credentials", "-/run/kt-exec", "-/var/lib/kt/artifacts", "-/var/lib/kt/incoming"} <= set(hidden)
    made = [re.search(r"(?:install -d|mkdir -p) .*?(/run/\S+)$", v).group(1) for v in facts["Service"]["ExecStartPre"]]
    assert set(made) == {p[1:] for p in hidden if p.startswith("-/run/")} | {"/run/kt-watch-facts/%i"}
    for name in ("kt-watch.service", "kt-watch-facts@.service", "kt-watch-stop@.service"):
        svc = unit(name)["Service"]
        for key, want in dict(PrivateNetwork="yes", IPAddressDeny="any", RestrictAddressFamilies="AF_UNIX", ProtectSystem="strict", NoNewPrivileges="yes",
                              CapabilityBoundingSet="", AmbientCapabilities="", UMask="0077", PrivateTmp="yes", ProtectHome="yes").items():
            assert svc[key] == [want], (name, key)
        assert not {"EnvironmentFile", "LoadCredential"} & set(svc) and not any("KT_" in v or "KALSHI" in v for v in svc.get("Environment", [])), name


def test_the_server_check_reads_the_watcher_as_off_running_or_broken(tmp_path):
    """The function of kt-server-check itself, with systemctl and sudo stood in for. Off is a SKIP: only a watcher that is
    turned on and does not watch fails a server."""
    text = open(os.path.join(DEPLOY, "bin", "kt-server-check")).read()
    fn = re.search(r"^watcher_check\(\) \{.*?^\}$", text, re.S | re.M).group(0)
    unit_file = "/etc/systemd/system/kt-watch.service"
    assert text.count("\nwatcher_check\n") == 1 and fn.count(unit_file) == 1
    (tmp_path / "there").write_text("")
    bins = tmp_path / "bin"
    bins.mkdir()
    os.makedirs(tmp_path / "lib" / "kt" / "state")
    for name, body in (("systemctl", 'case "$1 $2" in "is-active kt-watch.service") echo "$IS"; [ "$IS" = active ];; "is-enabled "*) [ "$ENABLED" = yes ];;\n'
                                     '"is-active kt-watch-"*) case " $DOWN " in *" $2 "*) echo inactive; exit 3;; esac; echo active;; *) exit 9;; esac'),
                       ("sudo", '[ "$*" = "-u kt -H timeout -k 5 20 /x/kt watch status" ] || exit 9\necho "a line the check does not repeat"; exit "$WATCH"')):
        (bins / name).write_text(f"#!/bin/sh\n{body}\n")
        (bins / name).chmod(0o755)

    def says(there="there", IS="inactive", ENABLED="no", WATCH="9", DOWN=""):
        prog = ('pass() { echo "PASS $*"; }; fail() { echo "FAIL $*"; }; warn() { echo "WARN $*"; }; skip() { echo "SKIP $*"; }\nKT=/x/kt\n'
                + fn.replace(unit_file, str(tmp_path / there)).replace("/var/lib/$side/state", f"{tmp_path}/lib/$side/state") + "\nwatcher_check")
        r = subprocess.run(["bash", "-c", prog], capture_output=True, text=True, env=dict(PATH=f"{bins}:/usr/bin:/bin", IS=IS, ENABLED=ENABLED, WATCH=WATCH, DOWN=DOWN))
        assert r.returncode == 0 and r.stderr == ""
        return r.stdout
    assert says(there="absent") == ""                                    # an earlier build: the layout section has said so
    assert says().startswith("SKIP the watcher is installed and not turned on")
    assert says(IS="failed").startswith("SKIP") and says(IS="activating", ENABLED="yes").startswith("FAIL the watcher is turned on but not running (activating)")
    assert says(ENABLED="yes").startswith("FAIL the watcher is turned on but not running (inactive)")
    assert says(IS="active", ENABLED="yes", WATCH="0") == "PASS the watcher is running and has nothing open\n"
    assert says(IS="active", WATCH="1") == "WARN the watcher is running and something is open: kt watch status\n"
    assert says(IS="active", WATCH="2").startswith("FAIL the watcher is running but its status is missing or old (exit 2)")
    assert says(IS="active", WATCH="124").startswith("FAIL the watcher is running but its status is missing or old (exit 124)")      # no answer in 20 s
    # its own parts, of each side that is there: without one, a fault or a STOP of that side does not get through
    for part in ("kt-watch-facts@kt.service", "kt-watch-stop@kt.path"):
        assert says(IS="active", WATCH="0", DOWN=part).splitlines()[1:] == [f"FAIL the watcher's part {part} is not running: sudo systemctl restart kt-watch"]
        assert says(DOWN=part).startswith("SKIP")                         # turned off: with all of them
    senders = "kt-watch-facts@kt-exec.service kt-watch-stop@kt-exec.path"
    assert says(IS="active", WATCH="0", DOWN=senders) == "PASS the watcher is running and has nothing open\n"      # no sender's folder, no parts
    os.makedirs(tmp_path / "lib" / "kt-exec" / "state")
    assert len(says(IS="active", WATCH="0", DOWN=senders).splitlines()) == 3 and says(IS="active", WATCH="0").count("\n") == 1


def test_the_strategy_unit_has_no_network_no_credentials_and_runs_the_approved_folder_only():
    svc = unit("kt-strategy@.service")["Service"]
    sock = unit("kt-strategy.socket")["Socket"]
    words = svc["ExecStart"][0].split()
    assert words[0] == "/opt/kalshi-trading/.venv-strategy/bin/python" and words[1:3] == ["-I", "-B"]
    assert words[3] == "/opt/kalshi-trading/src/kalshi_trading/strategy_a/worker.py" and os.path.exists(os.path.join(REPO, "src/kalshi_trading/strategy_a/worker.py"))
    assert words[4:] == ["--artifact", "/var/lib/kt/artifacts/approved"]
    assert svc["User"] == ["kt-strategy"] and svc["PrivateNetwork"] == ["yes"] and svc["IPAddressDeny"] == ["any"]
    assert svc["StandardInput"] == ["socket"] and svc["StandardOutput"] == ["socket"]
    assert svc["StandardError"] == ["null"]                                  # what the frozen code says there may hold the rule's own numbers
    hidden = svc["InaccessiblePaths"][0].split()
    assert "-/etc/kt" in hidden and "-/var/lib/kt/state" in hidden
    assert svc["ProtectSystem"] == ["strict"] and svc["NoNewPrivileges"] == ["yes"] and svc["CapabilityBoundingSet"] == [""]
    assert "AF_INET" not in svc["RestrictAddressFamilies"][0]
    assert not any("KALSHI" in v or "KEY" in v for v in svc.get("Environment", [])) and "EnvironmentFile" not in svc
    assert sock["Accept"] == ["yes"] and sock["SocketGroup"] == ["kt"] and sock["SocketMode"] == ["0660"]
    with open(os.path.join(DEPLOY, "etc", "local.toml"), "rb") as fh:
        conf = tomllib.load(fh, parse_float=Decimal)
    assert sock["ListenStream"] == [conf["strategy_socket"]]                # the engine connects where the unit listens
    from kalshi_trading import importer
    assert words[5].endswith("/" + importer.APPROVED_LINK)                  # the name `kt approve-model` links


def test_the_server_configuration_template_has_everything_off_and_no_secret():
    path = os.path.join(DEPLOY, "etc", "local.toml")
    with open(path, "rb") as fh:
        conf = tomllib.load(fh, parse_float=Decimal)
    assert conf["production"] == {"read_enabled": False} and conf["prodcheck"] == {"enabled": False} and conf["backfill"] == {"enabled": False}
    assert conf["fee_schedule"]["membership_confirmed"] is False and "fees" not in conf and "pilot" not in conf
    assert conf["sizing"] == {"method": "fixed_contracts", "contracts": "1"}
    assert conf["state_dir"] == "/var/lib/kt/state" and conf["state_must_exist"] is True and conf["artifacts_dir"] == "/var/lib/kt/artifacts"
    text = open(path).read()
    assert "BEGIN" not in text and "KEY_ID" not in text and not re.search(r"[0-9a-f]{8}-[0-9a-f]{4}-", text)


def test_a_missing_state_folder_on_a_server_is_an_error_and_is_never_created(tmp_path, capsys):
    conf = tmp_path / "server.toml"
    missing = tmp_path / "gone" / "state"
    conf.write_text(f'state_dir = "{missing}"\nstate_must_exist = true\n')
    assert cli.main(["--config", str(conf), "status"]) == 2
    assert "nothing is created in its place" in capsys.readouterr().err and not missing.exists()
    assert cli.main(["--config", str(conf), "service", "--interval", "1"]) == 2 and not missing.exists()
    missing.mkdir(parents=True)                                             # present: the same command works
    assert cli.main(["--config", str(conf), "status"]) == 0
    # without the setting (a development checkout) the folder is created as before
    plain = tmp_path / "dev.toml"
    plain.write_text(f'state_dir = "{tmp_path / "dev-state"}"\n')
    assert cli.main(["--config", str(plain), "status"]) == 0 and (tmp_path / "dev-state").is_dir()


def test_the_pinned_github_host_key_has_the_fingerprint_the_setup_guide_tells_the_owner_to_compare():
    import base64
    host, kind, key = open(os.path.join(DEPLOY, "etc", "github_known_hosts")).read().split()
    assert (host, kind) == ("github.com", "ssh-ed25519")
    fingerprint = "SHA256:" + base64.b64encode(hashlib.sha256(base64.b64decode(key)).digest()).decode().rstrip("=")
    guide = open(os.path.join(REPO, "docs", "SERVER_SETUP.md")).read()
    assert fingerprint in guide and key in guide


def test_the_emergency_stop_sets_the_switch_before_anything_else_and_sells_nothing():
    text = open(os.path.join(DEPLOY, "bin", "kt-emergency-stop")).read()
    code = "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("#"))
    order = [code.index("/STOP'"), code.index("systemctl stop kt-shadow.service"), code.index("systemctl stop kt.service"), code.index(" disarm")]
    assert order == sorted(order)                                           # the switch, then the processes, then the durable revoke
    assert "set -e" not in code                                             # a failing step never prevents the next one
    for forbidden in ("prodcheck", "execute", "cancel", "sell", "resume", "clear-halt", "rm -"):
        assert forbidden not in code.replace("sells nothing", "").replace("Nothing was sold or cancelled", "").replace("kt resume --confirm REMOVE-STOP", ""), forbidden


def test_the_emergency_stop_sets_the_senders_switch_too_and_stops_its_units_before_their_disarm():
    """After the migration the isolated sender obeys two switches and runs in its own units (kt-exec-sender@ for the
    pilot, kt-exec-run-* for a Stage B command): both switches are set first, those units are stopped with or without
    --keep-service, and only then does the disarm run as kt-exec (no execution credential copy is left by then)."""
    text = open(os.path.join(DEPLOY, "bin", "kt-emergency-stop")).read()
    code = "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("#"))
    units = "systemctl stop 'kt-exec-sender@*.service' 'kt-exec-run-*.service'"
    order = [code.index("$STATE/STOP'"), code.index("$SENDER_STATE/STOP'"), code.index(units), code.index("systemctl stop kt-shadow.service"),
             code.index("sudo -u kt-exec")]
    assert order == sorted(order)
    keep_block = code[code.index('if [ "$keep" = no ]'):code.index("fi", code.index('if [ "$keep" = no ]'))]
    assert units not in keep_block                                          # --keep-service keeps the engine, never the sender
    assert "chown kt-exec:kt-exec '$SENDER_STATE/STOP'" in code


def _status_programs(script: str) -> list[str]:
    """The Python a server script feeds `kt status` into: the single-quoted argument of its `python -I -c`."""
    text = open(os.path.join(DEPLOY, "bin", script)).read()
    return [p for p in re.findall(r"-I -c '\n(.*?)'", text, flags=re.S) if "json.load(sys.stdin)" in p]


def test_the_server_scripts_read_the_status_the_engine_really_prints(tmp_path, capsys, this_boot):
    """kt-emergency-stop, kt-update and kt-server-check each feed `kt status` into a few lines of Python. Those lines
    are run here on the engine's real output: a quiet state folder that also holds a shadow run's spot-minute record,
    then something armed, then a file that cannot be read."""
    import sys

    from kalshi_trading import ledger as L
    from kalshi_trading import permissions
    from kalshi_trading.strategy_a import store
    state = tmp_path / "state"
    state.mkdir()
    conf = tmp_path / "c.toml"
    conf.write_text(f'state_dir = "{state}"\nartifacts_dir = "{tmp_path}/artifacts"\n')
    programs = {name: _status_programs(name) for name in ("kt-emergency-stop", "kt-update", "kt-server-check")}
    assert {name: len(found) for name, found in programs.items()} == {"kt-emergency-stop": 1, "kt-update": 1, "kt-server-check": 1}

    def fed(name) -> tuple[int, str]:
        assert cli.main(["--config", str(conf), "status"]) == 0
        run = subprocess.run([sys.executable, "-I", "-c", programs[name][0]], input=capsys.readouterr().out, capture_output=True, text=True)
        assert run.stderr == "", run.stderr
        return run.returncode, run.stdout
    L.Ledger(str(state / "control.db")).close()
    store.MinuteStore(str(state / "spot-minutes.db")).close()
    assert fed("kt-update") == (0, "0\n")                                    # nothing armed: an update may go ahead
    assert fed("kt-emergency-stop") == (0, "  armed authorizations  0\n  unresolved orders     0\n")
    code, out = fed("kt-server-check")
    assert code == 0 and "PASS  files in the state folder that could not be read: None" in out and "PASS  armed authorizations or pilots: 0" in out
    assert "WARN  STOP switch is NOT set" in out and "PASS  release acknowledged: False" in out
    in_force = "BTC permissions in force (each given by you; kt permit status): "
    assert f"PASS  {in_force}none" in out
    this_boot.give(str(state / "control.db"), "history", "diagnostic", clock=None)      # made up, in a folder of this test's own
    code, out = fed("kt-server-check")
    assert code == 0 and f"WARN  {in_force}diagnostic, history" in out
    this_boot.revoke(str(state / "control.db"), "history")
    assert f"WARN  {in_force}diagnostic\n" in fed("kt-server-check")[1]
    assert "open BY THEMSELVES" not in fed("kt-server-check")[1]
    led = L.Ledger(str(state / "control.db"))                                # one that is not open yet and needs nothing more from the owner
    later = led.now() + 7_200_000
    this_boot.give(led, "history", from_ts=later)
    led.close()
    code, out = fed("kt-server-check")
    assert code == 0 and f"WARN  {in_force}diagnostic\n" in out and out.count("open BY THEMSELVES") == 1
    assert f"WARN  BTC permissions that open BY THEMSELVES later: history at {permissions._utc(later)}" in out
    this_boot.again()                                                        # the machine has restarted
    assert f"PASS  {in_force}none" in fed("kt-server-check")[1] and "open BY THEMSELVES" not in fed("kt-server-check")[1]
    # something armed: a pilot authorization, and a shadow run
    led = L.Ledger(str(state / "pilot.db"))
    led.create_authorization(run_id="x", kind="pilot", preview_hash="h", account="a", env="prod", expires_ts=4 * 10**12, preview={})
    led.close()
    led = L.Ledger(str(state / "shadow.db"))
    led.set_meta("shadow_run", '{"run_id": "s", "env": "prod", "account": "a", "series": "KXBTC15M", "start_ts": 0, "end_ts": 4000000000000, "model_pin": "m"}')
    led.close()
    assert fed("kt-update") == (0, "2\n")                                    # refused unless the owner insists
    assert fed("kt-emergency-stop")[1].startswith("  armed authorizations  1\n")
    assert "WARN  armed authorizations or pilots: 1" in fed("kt-server-check")[1]
    # an armed candle backfill counts too: an update would end it
    led = L.Ledger(str(state / "backfill.db"))
    led.set_meta("backfill_run", '{"run_id": "b", "first_s": 0, "end_s": 60, "start_ts": 0, "end_ts": 4000000000000, "pace_ms": 2000, "max_requests": 1, "check_days": 0}')
    led.close()
    assert fed("kt-update") == (0, "3\n")
    led = L.Ledger(str(state / "backfill.db"))
    led.set_meta("backfill_ended:b", "disarm")
    led.close()
    assert fed("kt-update") == (0, "2\n")
    # a file that cannot be read: nobody knows what it holds, so nothing counts as quiet
    (state / "junk.db").write_text("not an SQLite file " * 10)
    assert fed("kt-update") == (0, "3\n")
    assert "  unreadable files      junk.db   <- nothing is known about them" in fed("kt-emergency-stop")[1]
    code, out = fed("kt-server-check")
    assert code == 1 and "FAIL  files in the state folder that could not be read: ['junk.db']" in out


def test_as_the_senders_user_status_shows_its_own_ledgers_and_both_scripts_count_them(tmp_path, capsys, monkeypatch):
    """After the migration Stage B's record and the pilot's ledger are the sender's (kt-exec), which kt cannot read:
    `kt status` as kt-exec shows that folder alone (never kt's files), and kt-emergency-stop and kt-update ask it too.
    An unresolved Stage B order there was reported as "0" by the emergency stop's summary before (CI, crash run)."""
    import sys

    from kalshi_trading import ledger as L
    state, sender = tmp_path / "state", tmp_path / "sender"
    state.mkdir()
    sender.mkdir()
    conf = tmp_path / "c.toml"
    conf.write_text(f'state_dir = "{state}"\nartifacts_dir = "{tmp_path}/artifacts"\n[pilot]\nsender_state_dir = "{sender}"\n')
    programs = {name: _status_programs(name)[0] for name in ("kt-emergency-stop", "kt-update")}
    monkeypatch.setattr(cli, "_sender_side", lambda cfg: True)                # this process as kt-exec

    def fed(name) -> str:
        assert cli.main(["--config", str(conf), "status"]) == 0
        out = capsys.readouterr().out
        run = subprocess.run([sys.executable, "-I", "-c", programs[name]], input=out, capture_output=True, text=True)
        assert run.returncode == 0 and run.stderr == "", run.stderr
        return run.stdout
    L.Ledger(str(sender / "prodcheck.db")).close()
    assert fed("kt-emergency-stop") == "  armed authorizations  0\n  unresolved orders     0\n"
    led = L.Ledger(str(sender / "prodcheck.db"))
    with led.tx() as db:                                                      # a Stage B order whose answer never came
        db.execute("INSERT INTO intents(intent_id, client_order_id, run_id, mode, ticker, side, count, economic_limit, wire_price,"
                   " book_side, reserved, status, created_ts) VALUES('i','kt-c','pc-r','prodcheck','T','yes','1','0.15','0.15','bid',"
                   "'0.18','SENT',0)")
    led.create_authorization(run_id="p", kind="pilot", preview_hash="h", account="a", env="prod", expires_ts=4 * 10**12, preview={})
    led.close()
    assert fed("kt-emergency-stop").startswith("  armed authorizations  1\n  unresolved orders     1   <- reconcile read-only")
    assert fed("kt-update") == "1\n"
    assert cli.main(["--config", str(conf), "status"]) == 0
    st = json.loads(capsys.readouterr().out)
    assert st["side"].startswith("the isolated sender") and set(st["ledgers"]) == {"prodcheck.db"} and not os.listdir(state)
    # the scripts ask kt-exec, after the migration only, and the emergency stop labels each side
    stop = open(os.path.join(DEPLOY, "bin", "kt-emergency-stop")).read()
    assert 'ledgers kt /var/lib/kt' in stop and 'ledgers kt-exec /var/lib/kt-exec' in stop
    assert stop.index('if [ -d "$SENDER_STATE" ] && id -u kt-exec', stop.index("ledgers kt /var/lib/kt")) < stop.index("ledgers kt-exec /var/lib/kt-exec")
    update = open(os.path.join(DEPLOY, "bin", "kt-update")).read()
    code = "\n".join(line for line in update.splitlines() if not line.lstrip().startswith("#"))
    assert "sender=$(count kt-exec)" in code and code.index("running=$(systemctl list-units") < code.index("git_ checkout")
    assert code.index("systemctl stop 'kt-exec-sender@*.service' 'kt-exec-run-*.service'") < code.index("git_ checkout")


def test_the_key_scan_finds_a_private_key_and_does_not_cry_wolf(tmp_path):
    """The server check and CI both rest on this scan, so it is shown both to find a key and to pass a folder that only
    talks about keys. (Its first version could not fail at all: the options came after `--` and were read as file names.)"""
    scan = os.path.join(DEPLOY, "bin", "kt-scan-keys")
    begin = "-" * 5 + "BEGIN PRIVATE KEY" + "-" * 5                          # built here so that this file is not itself a finding
    body = "\n".join(["MIIEvQIBADANBgkqhkiG9w0BAQEFAASCBKcwggSjAgEAAoIBAQC7" + "A" * 12] * 3)

    def run(folder):
        r = subprocess.run(["sh", scan, str(folder)], capture_output=True, text=True)
        return r.returncode, r.stdout

    clean = tmp_path / "clean"
    (clean / "docs").mkdir(parents=True)
    (clean / "docs" / "guide.md").write_text(f"Paste the whole block from {begin} to the END line.\n")
    (clean / "test_x.py").write_text(f'    pem = "{begin}\\n" + "A" * 64\n')
    (clean / ".venv" / "lib").mkdir(parents=True)
    (clean / ".venv" / "lib" / "vendored.pem").write_text(f"{begin}\n{body}\n")      # an installed package's own test key
    assert run(clean) == (0, "")

    pem = tmp_path / "pem"
    (pem / "deep" / "er").mkdir(parents=True)
    (pem / "deep" / "er" / "kalshi.txt").write_text(f"some notes\n{begin}\n{body}\n" + begin.replace("BEGIN", "END") + "\n")
    code, out = run(pem)
    assert code == 1 and out.strip().endswith("deep/er/kalshi.txt") and "MIIE" not in out      # the file is named, the key is not shown

    for name, text in (("rsa", "-" * 5 + "BEGIN RSA PRIVATE KEY" + "-" * 5 + "\n" + body),
                       ("ssh", "-" * 5 + "BEGIN OPENSSH PRIVATE KEY" + "-" * 5 + "\n" + body),
                       ("env", f'KALSHI_PROD_PRIVATE_KEY_PEM="{begin}\\n{body[:40]}"\n'),
                       ("toml", f"private_key = '{begin}'\n")):
        d = tmp_path / name
        d.mkdir()
        (d / "file").write_text(text)
        assert run(d)[0] == 1, name

    assert run(tmp_path / "missing")[0] == 2
    assert run(REPO)[0] == 0                                                 # and this repository, as it is, holds none
    check = open(os.path.join(DEPLOY, "bin", "kt-server-check")).read()
    assert '/usr/local/sbin/kt-scan-keys "$REPO"' in check and "grep -rIlE" not in check


def test_a_cannot_check_of_the_server_check_passes_only_when_the_test_really_ran_and_said_no(tmp_path):
    """`cannot <user> -r <path>` must not pass because sudo failed, the user is missing or the path is not there: a check
    that cannot fail verifies nothing. The function is taken from the script and run with a stand-in for sudo."""
    text = open(os.path.join(DEPLOY, "bin", "kt-server-check")).read()
    fn = re.search(r"^cannot\(\) \{.*?^\}$", text, re.S | re.M).group(0)
    assert "sh -c \"! sudo" not in text                                      # the earlier form: true whenever sudo itself failed
    readable, private = tmp_path / "readable", tmp_path / "private"
    readable.write_text("x")
    private.write_text("x")

    def run(sudo_body, path):
        stub = tmp_path / "bin"
        stub.mkdir(exist_ok=True)
        (stub / "sudo").write_text("#!/bin/sh\n" + sudo_body + "\n")
        os.chmod(stub / "sudo", 0o755)
        script = fn + f'\nif cannot someone -r "{path}"; then echo PASS; else echo FAIL; fi\n'
        return subprocess.run(["bash", "-c", script], capture_output=True, text=True, env={"PATH": f"{stub}:/usr/bin:/bin"}).stdout.strip()

    as_user = 'shift 2; exec "$@"'                                           # runs the test (as this user: enough to see both answers)
    assert run(as_user, readable) == "FAIL"                                  # the other user CAN read it
    assert run('shift 2; shift; echo "ran:1"', private) == "PASS"            # the test ran and said no
    assert run("exit 1", private) == "FAIL"                                  # sudo refused: no answer is not a pass
    assert run("exit 127", private) == "FAIL"
    assert run('echo "ran:1"', tmp_path / "missing") == "FAIL"               # nothing there to protect: not a pass either


def test_the_clock_check_passes_only_when_chrony_follows_a_time_server(tmp_path):
    """Found on a real systemd (the build session's rig, 2026-12-21): with no time source at all chrony reports
    "System time : 0.000000000 seconds fast of NTP time", and a check that read only that number passed. The function
    is taken from the script and run with a stand-in for `chronyc`."""
    text = open(os.path.join(DEPLOY, "bin", "kt-server-check")).read()
    fn = re.search(r"^clock_check\(\) \{.*?^\}$", text, re.S | re.M).group(0)
    helpers = "\n".join(re.search(rf"^{name}\(\) \{{.*$", text, re.M).group(0) for name in ("pass", "fail", "warn"))
    assert text.count("clock_check") == 2                                    # defined once, called once

    def run(tracking: str | None) -> str:
        stub = tmp_path / "bin"
        stub.mkdir(exist_ok=True)
        if tracking is None:
            (stub / "chronyc").write_text("#!/bin/sh\necho '506 Cannot talk to daemon' >&2\nexit 1\n")
        else:
            (tmp_path / "tracking").write_text(tracking)
            (stub / "chronyc").write_text(f"#!/bin/sh\ncat '{tmp_path / 'tracking'}'\n")
        os.chmod(stub / "chronyc", 0o755)
        return subprocess.run(["bash", "-c", f"fails=0\n{helpers}\n{fn}\nclock_check\n"], capture_output=True, text=True,
                              env={"PATH": f"{stub}:/usr/bin:/bin"}).stdout.strip()

    def tracking(ref: str, offset: str, leap: str) -> str:
        return (f"Reference ID    : {ref}\nStratum         : 4\nRef time (UTC)  : Sat Nov 28 10:00:00 2026\n"
                f"System time     : {offset} seconds fast of NTP time\nLast offset     : +0.000001234 seconds\n"
                f"RMS offset      : 0.000004321 seconds\nFrequency       : 3.210 ppm slow\nUpdate interval : 16.0 seconds\nLeap status     : {leap}\n")

    ok = run(tracking("A9FEA97B (169.254.169.123)", "0.000012345", "Normal"))
    assert ok.startswith("PASS  clock follows a time server (A9FEA97B (169.254.169.123))") and "0.000012345 s" in ok
    # exactly what the rig printed: no source, and an offset of zero
    lost = run(tracking("00000000 ()", "0.000000000", "Not synchronised"))
    assert lost.startswith("FAIL  clock is NOT following any time server") and "Not synchronised" in lost
    assert run(tracking("A9FEA97B (169.254.169.123)", "0.512000000", "Normal")).startswith("FAIL  clock is 0.512000000 s away")
    assert run(None).startswith("FAIL  clock: no answer from chrony")
    assert run("").startswith("FAIL  clock: no answer from chrony")
    assert run(tracking("A9FEA97B (169.254.169.123)", "0.000012345", "Insert second")).startswith("PASS")   # following a source, a leap second pending


def test_the_setup_runs_uv_from_a_folder_every_user_can_read_and_with_no_configuration_file(tmp_path, monkeypatch):
    """The earlier regression on the server: started from /home/ubuntu (0750 on Ubuntu), `uv` running as kt-deploy could
    not open ./uv.toml there and stopped ("failed to open file `/home/ubuntu/uv.toml`: Permission denied (os error
    13)"). The set-up and the update now move to / before anything runs, and every `uv` they start reads no
    configuration file at all (`UV_NO_CONFIG=1`), wherever it was started from."""
    uv = [c for c in bootstrap(tmp_path / "root") if "/uv " in c or "install-strategy" in c]
    assert len(uv) == 2 and all(c.startswith("as kt-deploy: env UV_NO_CONFIG=1 ") for c in uv), uv
    for name, first in (("bootstrap.sh", "\nsay()"), ("bin/kt-update", "\ngit_()")):
        text = open(os.path.join(DEPLOY, name)).read()
        moved = re.search(r"^cd /(\s|$)", text, re.M)
        assert moved and moved.start() < text.index(first) and moved.start() < text.index("sudo -u"), name
    # a dry run started from another folder with a RELATIVE root still writes under that root, not under /
    monkeypatch.chdir(tmp_path)
    env = {k: v for k, v in os.environ.items() if k != "SUDO_USER"}
    run = subprocess.run(["bash", os.path.join(DEPLOY, "bootstrap.sh")], capture_output=True, text=True, env=dict(env, KT_BOOTSTRAP_DRYROOT="rel"))
    assert run.returncode == 0, run.stderr + run.stdout
    assert (tmp_path / "rel" / ".would-run").exists() and (tmp_path / "rel" / "etc" / "kt").is_dir()


def test_the_setup_script_waits_for_a_busy_package_system_and_gives_up_cleanly(tmp_path):
    """A new server holds the package lock for its own first update, and `apt-get` then fails at once. The set-up
    script tries again for four minutes; its function is taken from the script and run with stand-ins for `apt-get`
    and `sleep`."""
    text = open(os.path.join(DEPLOY, "bootstrap.sh")).read()
    parts = [re.search(rf"^{name}\(\)\s+\{{.*?^\}}$", text, re.S | re.M).group(0) for name in ("sys", "patiently")]
    parts = [re.search(r"^say\(\).*$", text, re.M).group(0), re.search(r"^die\(\).*$", text, re.M).group(0)] + parts
    assert text.count("patiently apt-get ") == 2 and not re.search(r"^\s+sys apt-get", text, re.M)       # both package commands go through it
    stub = tmp_path / "bin"
    stub.mkdir()
    (stub / "sleep").write_text(f"#!/bin/sh\necho \"$1\" >> '{tmp_path / 'slept'}'\n")
    os.chmod(stub / "sleep", 0o755)

    def run(fail_first: int):
        (tmp_path / "slept").write_text("")
        (tmp_path / "calls").write_text("")
        (stub / "apt-get").write_text(f"#!/bin/sh\necho \"$*\" >> '{tmp_path / 'calls'}'\n"
                                      f"[ \"$(wc -l < '{tmp_path / 'calls'}')\" -gt {fail_first} ] || {{ echo 'E: Could not get lock /var/lib/dpkg/lock-frontend' >&2; exit 100; }}\n")
        os.chmod(stub / "apt-get", 0o755)
        script = "set -Eeuo pipefail\nROOT=\n" + "\n".join(parts) + "\npatiently apt-get install -y -q git\necho DONE\n"
        r = subprocess.run(["bash", "-c", script], capture_output=True, text=True, env={"PATH": f"{stub}:/usr/bin:/bin"})
        return r.returncode, r.stdout, r.stderr, (tmp_path / "calls").read_text().splitlines(), (tmp_path / "slept").read_text().split()

    code, out, _, calls, slept = run(0)
    assert code == 0 and out.strip() == "DONE" and len(calls) == 1 and slept == []                   # nothing in the way: one call, no wait
    code, out, _, calls, slept = run(2)
    assert code == 0 and out.strip().endswith("DONE") and len(calls) == 3 and slept == ["20", "20"]
    assert out.count("trying again in 20 s") == 2 and "(attempt 2 of 12)" in out
    code, out, err, calls, slept = run(99)
    assert code == 1 and "DONE" not in out and len(calls) == 12 and len(slept) == 11                 # four minutes, then a plain statement
    assert "Nothing is half-done" in err and calls == ["install -y -q git"] * 12


@pytest.mark.skipif(not shutil.which("systemd-analyze"), reason="systemd-analyze is not installed here")
def test_systemd_accepts_the_unit_files(tmp_path):
    """systemd's own verifier on the units. It only reads them: nothing is started here."""
    for name in UNITS:
        shutil.copy(os.path.join(DEPLOY, "systemd", name), tmp_path / name)
    run = subprocess.run(["systemd-analyze", "verify", str(tmp_path / "kt.service"), str(tmp_path / "kt-strategy.socket"), str(tmp_path / "kt-strategy@x.service"),
                          str(tmp_path / "kt-shadow.service"), str(tmp_path / "kt-watch.service"), str(tmp_path / "kt-watch-facts@kt.service"),
                          str(tmp_path / "kt-watch-stop@kt.path"), str(tmp_path / "kt-watch-stop@kt-exec.service")],
                         capture_output=True, text=True, env=dict(os.environ, SYSTEMD_UNIT_PATH=f"{tmp_path}:"))
    complaints = [line for line in (run.stderr + run.stdout).splitlines() if line.strip()
                  and "is not executable: No such file or directory" not in line]       # the server's own paths do not exist here
    assert complaints == [], complaints


# ---- the owner's guide (docs/SERVER_SETUP.md): what it tells the owner to paste is checked against the real thing ----

GUIDE = os.path.join(REPO, "docs", "SERVER_SETUP.md")


def guide_blocks() -> list[str]:
    """Every ```sh block of the guide as the owner pastes it (a rendered page drops a list item's indentation)."""
    blocks, cur, indent = [], None, 0
    for line in open(GUIDE).read().splitlines():
        if cur is None and line.strip() == "```sh":
            cur, indent = [], len(line) - len(line.lstrip())
        elif cur is not None and line.strip() == "```":
            blocks.append("\n".join(cur) + "\n")
            cur = None
        elif cur is not None:
            assert line[:indent].strip() == "", line                        # nothing sticks out of its block
            cur.append(line[indent:])
    assert cur is None and len(blocks) >= 10
    return blocks


def guide_commands() -> list[list[str]]:
    """Every shell command of the guide, in blocks and in running text, as words (comments and here-documents left out)."""
    import shlex
    text = open(GUIDE).read()
    lines = []
    for block in guide_blocks():
        inside = None
        for line in block.splitlines():
            if inside:
                inside = None if line == inside else inside
                continue
            m = re.search(r"<<'(\w+)'", line)
            inside = m.group(1) if m else None
            lines.append(line)
    lines += re.findall(r"`((?:sudo |kt |journalctl |systemctl )[^`]*)`", re.sub(r"```.*?```", "", text, flags=re.S))
    out = []
    for line in lines:
        for part in re.split(r"\s+(?:&&|\|\||;|\|)\s+", line):
            words = shlex.split(part, comments=True)
            if words:
                out.append(words)
    return out


def test_every_block_of_the_setup_guide_is_valid_shell_that_pastes_cleanly():
    for block in guide_blocks():
        run = subprocess.run(["bash", "-n"], input=block, capture_output=True, text=True)
        assert run.returncode == 0, block + run.stderr
        assert "\t" not in block and "\\\n" not in block                    # no tab and no continuation line to lose in a paste
        assert not re.search(r"\b(nano|vim?|emacs)\b", block)               # and no editor: an iPad browser terminal has no Control key
        for line in block.splitlines():
            assert not line.startswith(("$ ", "# ")), line                  # no prompt to strip, no line that is only a comment


def test_every_engine_command_in_the_setup_guide_exists_with_those_options(capsys):
    ours = {"kt": 0, "kt-offline": 0}
    for words in guide_commands():
        if words[0] == "sudo":
            words = words[1:]
        if words[0] not in ours or len(words) == 1:                         # one word: the command is being named, not given
            continue
        ours[words[0]] += 1
        try:
            a = cli.parser().parse_args(words[1:])                          # parsed only: nothing is run
        except SystemExit:
            pytest.fail("the guide has a command the engine does not accept: " + " ".join(words) + "\n" + capsys.readouterr().err)
        assert a.config is None                                             # the server's commands add the configuration themselves
        if words[0] == "kt-offline":                                        # only what needs no network and no credential goes there
            assert a.cmd in ("import-model", "model-summary", "model-check", "approve-model", "parity", "pilot"), words
    assert ours["kt"] >= 8 and ours["kt-offline"] >= 4
    said = {" ".join(w[1:] if w[0] == "sudo" else w) for w in guide_commands()}
    for needed in ("kt status", "kt stop", "kt resume --confirm REMOVE-STOP", "kt-offline parity", "kt pilot rehearse", "kt-emergency-stop", "kt-set-key"):
        assert needed in said, needed


def test_no_document_gives_stage_b_a_phrase_as_an_argument():
    """Prompt 21: `prodcheck execute` and `reinstate-proof` take no argument; each asks for its phrase on the owner's
    terminal, echo off. No command the guide gives passes one (parsed, as the engine would), and no document the owner
    copies from shows `--approve` or `--run-id` after either."""
    for words in guide_commands():
        if words[0] == "sudo":
            words = words[1:]
        if words[0] in ("kt", "kt-offline") and len(words) > 1:
            assert not cli._phrase_arguments(cli.parser().parse_args(words[1:])), words
    for doc in ("SERVER_SETUP.md", "PRODUCTION_SETUP.md", "RUNBOOK.md", "EXECUTION_KEY.md", "../README.md"):
        text = open(os.path.join(REPO, "docs", doc)).read()
        assert not re.search(r"prodcheck\s+(execute|reinstate-proof)\b[^\n`]*--(approve|run-id)", text), doc


def test_every_server_command_and_unit_the_setup_guide_names_is_installed_by_the_bootstrap(tmp_path):
    bootstrap(tmp_path / "root")
    installed = set(os.listdir(tmp_path / "root/usr/local/sbin")) | set(os.listdir(tmp_path / "root/usr/local/bin"))
    units = set(os.listdir(tmp_path / "root/etc/systemd/system"))
    named = set()
    for words in guide_commands():
        if words[0] == "sudo":
            words = words[1:]
        if words[0].startswith("kt"):
            named.add(words[0])
            assert words[0] in installed or words[0] == "kt-exec-run", words
        if words[0] == "systemctl":
            for w in words[2:]:
                assert w in units, words
        if words[0] == "journalctl":
            assert words[words.index("-u") + 1] + ".service" in units, words
    assert named == {"kt", "kt-offline", "kt-emergency-stop", "kt-update", "kt-set-key", "kt-exec-key", "kt-server-check", "kt-exec-run"}   # each one is explained
    # the one that this guide's set-up does not install: the migration does, and wherever a command of it stands the guide says so
    text = " ".join(open(GUIDE).read().split())
    assert "kt-exec-run" not in installed and "`kt-exec-run`, which the migration installs (not the set-up in this guide)" in text
    assert text.count("`sudo kt-exec-run ") == text.count("(after the migration: `sudo kt-exec-run ") == 2     # the settlement day's check, and its review


def test_the_setup_guide_makes_the_deploy_user_exactly_as_the_bootstrap_would(tmp_path):
    """The owner's first block creates kt-deploy before the code is there; the script must agree with it on every point."""
    would = bootstrap(tmp_path / "root")
    first = [" ".join(w[1:]) for w in guide_commands() if w[:2] == ["sudo", "useradd"]]
    assert len(first) == 1 and first[0] in would
    made = [w for w in guide_commands() if w[:3] == ["sudo", "install", "-d"]]
    modes = {w[-1]: w[w.index("-m") + 1] for w in made} | {w[-2]: w[w.index("-m") + 1] for w in made if w[-2].startswith("/")}
    after = tree(tmp_path / "root")
    assert modes["/var/lib/kt-deploy/.ssh"] == "700" and after["var/lib/kt-deploy/.ssh"][0] == "0o700"
    assert modes["/opt/kalshi-trading"] == "755"
    pinned = open(os.path.join(DEPLOY, "etc", "github_known_hosts")).read().strip()
    assert f'echo "{pinned}"' in open(GUIDE).read()                         # the same host key, before the first contact with GitHub
    clone = [w for w in guide_commands() if "clone" in w]
    assert len(clone) == 1 and clone[0][-2:] == ["git@github.com:mnevins15/kalshi-trading.git", "/opt/kalshi-trading"]
    assert clone[0][:4] == ["sudo", "-u", "kt-deploy", "-H"]                 # never as root, never over https with a token


def _paste(block: str, conf, **values) -> None:
    """Run a block's configuration lines against a copy of the server's configuration (no sudo, no engine command)."""
    script = "\n".join(line for line in block.splitlines() if not line.startswith("kt ")).replace("sudo ", "").replace("/etc/kt/local.toml", str(conf))
    for k, v in values.items():
        assert k in script
        script = script.replace(k, v)
    run = subprocess.run(["bash", "-euo", "pipefail", "-c", script], capture_output=True, text=True)
    assert run.returncode == 0, run.stderr


def test_the_setup_guides_configuration_edits_do_what_the_guide_says(tmp_path):
    conf = tmp_path / "local.toml"
    shutil.copy(os.path.join(DEPLOY, "etc", "local.toml"), conf)
    (tmp_path / "state").mkdir()

    def at(path):                                                           # the template's folders do not exist here
        text = path.read_text().replace('"/var/lib/kt/state"', f'"{tmp_path / "state"}"')
        scratch = tmp_path / "read.toml"
        scratch.write_text(text)
        cfg = cli._cfg(str(scratch))
        assert cfg.pop(cli.CONFIG_FILE)["path"] == str(scratch.resolve())   # which file was read: provenance, not a setting
        return cfg

    stage_a, fees, stage_b_off = [b for b in guide_blocks() if "/etc/kt/local.toml" in b]
    assert "read_enabled" in stage_a and "tee -a" in fees and "membership_confirmed" in fees and "prodcheck" in fees
    assert "enabled = true /enabled = false" in stage_b_off

    before = at(conf)
    assert before["production"] == {"read_enabled": False} and before["prodcheck"] == {"enabled": False} and before["fees"] == []

    _paste(stage_a, conf)                                                    # step 7: the read-only stage, and nothing else
    cfg = at(conf)
    assert cfg["production"] == {"read_enabled": True} and cfg["prodcheck"] == {"enabled": False}
    assert cfg["fee_schedule"]["membership_confirmed"] is False and cfg["fees"] == []

    untouched = conf.read_text()
    _paste(fees, conf)                                                       # step 8 pasted WITHOUT editing its values first:
    with pytest.raises(ValueError, match="as_of must be the date"):         # the fee row is refused, so no order can be previewed
        cli._fees(at(conf))
    conf.write_text(untouched)

    _paste(fees, conf, **{"PUT-THE-SERIES-HERE": "KXHIGHNY", "YYYY-MM-DD": "2026-12-20"})
    cfg = at(conf)
    assert cfg["prodcheck"] == {"enabled": True} and cfg["production"] == {"read_enabled": True}
    assert cfg["fee_schedule"] == {"version": "owner-checked", "membership": "direct", "membership_confirmed": True}
    book = cli._fees(cfg)
    rule = book.for_ticker("KXHIGHNY-26DEC21-B40")
    assert (rule.series, rule.taker_rate, rule.multiplier, rule.verified, rule.as_of) == ("KXHIGHNY", Decimal("0.07"), Decimal("1"), True, "2026-12-20")
    assert book.membership_confirmed and book.version == "owner-checked"
    from kalshi_trading.fees import FeeScheduleMissing
    with pytest.raises(FeeScheduleMissing):                                 # one row covers one series and nothing else
        book.for_ticker("KXBTC15M-26DEC211200-T1")
    assert cfg["sizing"] == {"method": "fixed_contracts", "contracts": "1"} and cfg["state_must_exist"] is True   # the rest is as it was

    _paste(stage_b_off, conf)                                                # step 8.5: the order stage off again
    cfg = at(conf)
    assert cfg["prodcheck"] == {"enabled": False} and cfg["production"] == {"read_enabled": True} and len(cfg["fees"]) == 1
    _paste(stage_b_off, conf)                                                # pasting any of them twice changes nothing more
    _paste(stage_a, conf)
    assert at(conf) == cfg


def test_only_the_owners_own_commands_can_load_the_execution_key():
    """The `kt` command reads the execution key's settings when they are there (Stage B's commands load the key); the
    services cannot see its folder; the offline runner hides it; root's key tool runs on root's files with an empty
    environment."""
    wrapper = open(os.path.join(DEPLOY, "bin", "kt")).read()
    assert "KT_EXEC_ENV_FILE=/etc/kt/exec/env; export KT_EXEC_ENV_FILE" in wrapper     # named only: the engine reads it for its commands alone
    assert ". /etc/kt/exec/env" not in wrapper and "/etc/kt/exec/env;" in wrapper
    assert "-p InaccessiblePaths=-/etc/kt/exec" in open(os.path.join(DEPLOY, "bin", "kt-offline")).read()
    for name in ("kt.service", "kt-shadow.service"):
        assert unit(name)["Service"]["InaccessiblePaths"] == ["-/etc/kt/exec"], name
    assert "-/etc/kt" in unit("kt-strategy@.service")["Service"]["InaccessiblePaths"][0].split()
    tool = open(os.path.join(DEPLOY, "bin", "kt-exec-key")).read()
    assert "exec /usr/bin/env -i PATH=/usr/sbin:/usr/bin:/sbin:/bin LANG=C.UTF-8 /usr/bin/python3 -I -B /usr/local/lib/kt-admin/kt_exec_key.py" in tool
    check = open(os.path.join(DEPLOY, "bin", "kt-server-check")).read()
    for needed in ("systemctl show -p InaccessiblePaths kt.service", 'mode_is "$LAYOUT_PY" 644 root:root',
                   '/usr/bin/env -i PATH=/usr/sbin:/usr/bin:/sbin:/bin LANG=C.UTF-8 /usr/bin/python3 -I -B "$LAYOUT_PY"'):
        assert needed in check, needed
    # The key's owners and modes depend on the layout since the migration (Prompt 21): root's own copy of
    # deploy/admin/kt_layout.py checks them (tests/test_server_layout.py). Before the migration they are the rules
    # this test asserted here before, and in every layout both other users are tried for the key.
    spec = importlib.util.spec_from_file_location("kt_layout_for_deploy", os.path.join(DEPLOY, "admin", "kt_layout.py"))
    kl = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(kl)
    original = {row[0]: row[1:4] for row in kl.ORIGINAL}
    assert original["/etc/kt/exec"] == ("750", "root", "kt") and original["/etc/kt/exec/kalshi-exec.key"] == ("600", "kt", "kt")
    layout = open(os.path.join(DEPLOY, "admin", "kt_layout.py")).read()
    assert 'for u in ("kt-strategy", "kt-deploy"):\n        cannot(u, "-r", KEY, f"the user {u} cannot read the execution key")' in layout
    for name in ("mode_is /etc/kt/exec ", "mode_is /etc/kt/exec/kalshi-exec.key", "mode_is /var/lib/kt/state "):
        assert name not in check, name                                       # never one layout's rule for every server
