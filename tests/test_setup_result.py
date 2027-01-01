"""How the server's set-up, its update and its check say how they ended (Prompt 21).

On December 25 an update of a migrated server returned 0 while its own last lines said four checks had FAILED: the
set-up ran the final kt-server-check as `kt-server-check || true` (deploy/bootstrap.sh at 8665c1d, line 326), and
kt-update ends by exec'ing that set-up, so its status was the set-up's. Here the scripts' own text is run with
stand-ins for the commands that would change or inspect a machine (sudo, systemctl, git, the checker itself); what
they do on a real systemd, as real users, is tests/systemd/check_update.sh (CI)."""
import os
import pathlib
import re
import signal
import subprocess

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1]
DEPLOY = ROOT / "deploy"
INSTALLED = "8665c1d4053392660f0112cbec91abb14de4d019"


def at_installed(path: str) -> str:
    r = subprocess.run(["git", "-C", str(ROOT), "show", f"{INSTALLED}:{path}"], capture_output=True, text=True)
    if r.returncode != 0:
        pytest.skip("the installed commit is not in this clone")
    return r.stdout


def stub(folder: pathlib.Path, name: str, body: str) -> pathlib.Path:
    folder.mkdir(parents=True, exist_ok=True)
    p = folder / name
    p.write_text("#!/bin/bash\n" + body + "\n")
    p.chmod(0o755)
    return p


def last(out: str) -> str:
    return out.rstrip("\n").splitlines()[-1]


# ---------------------------------------------------------------------------------------------------- kt-server-check
def checker(tmp_path, layout_body: str, *, status_kt='{"x": 1}', status_exec='{"x": 1}', args=(), missing=False):
    """kt-server-check --layout (or with ARGS) with its layout module, `kt status` and sudo stood in for."""
    repo = tmp_path / "repo"
    stub(repo / ".venv" / "bin", "kt", 'echo "${KT_STATUS_FOR:?}"')
    (repo / ".venv" / "bin" / "python").symlink_to("/usr/bin/python3")
    layout = tmp_path / "kt_layout.py"
    layout.write_text(layout_body)
    bins = tmp_path / "bin"
    # sudo -u WHO -H CMD...: the status a user would see, chosen by WHO
    stub(bins, "sudo", 'who=$2; shift 3\n'
         f'if [ "$who" = kt ]; then KT_STATUS_FOR=\'{status_kt}\'; else KT_STATUS_FOR=\'{status_exec}\'; fi\n'
         'export KT_STATUS_FOR; exec "$@"')
    text = (DEPLOY / "bin" / "kt-server-check").read_text()
    text = text.replace("REPO=/opt/kalshi-trading", f"REPO={repo}", 1).replace(
        "LAYOUT_PY=/usr/local/lib/kt-admin/kt_layout.py", f"LAYOUT_PY={layout}", 1)
    script = tmp_path / "kt-server-check"
    script.write_text(text)
    if missing:
        layout.unlink()
    r = subprocess.run(["bash", str(script), *(args or ["--layout"])], capture_output=True, text=True,
                       env={"PATH": f"{bins}:/usr/bin:/bin"})
    said = re.findall(r"^kt-server-check: RESULT=(pass|fail) FAILED=(\d+) LAYOUT=\S+$", r.stdout, re.M)
    if said:                                   # FAILED= is the number of FAIL lines, always
        assert len(said) == 1 and int(said[0][1]) == len(re.findall(r"^FAIL  ", r.stdout, re.M)), r.stdout
        assert (said[0][0] == "pass") == (r.returncode == 0)
    return r.returncode, r.stdout, r.stderr


STATUS = ('{"stop_switch": true, "unreadable": {}, "ledgers": {"prodcheck.db": {"armed_authorizations": [], "pilot_armed": false, '
          '"pilot_stopped": false, "unresolved": 0, "halted": null}}}')
ENGINE = STATUS[:-1] + (', "stage_b_order_enabled_in_config": false, "stage_a_read_enabled_in_config": true, '
                        '"release_acknowledged": false, "model_approval_scope": [], "permissions": {"diagnostic": {"open": false}}}')


def layout_says(lines: list[str], rc: int) -> str:
    return "import sys\n" + "".join(f"print({line!r})\n" for line in lines) + f"sys.exit({rc})\n"


needs_root = pytest.mark.skipif(os.geteuid() != 0, reason="kt-server-check refuses to run unless as root")


@needs_root
def test_a_migrated_layout_that_passes_also_reads_the_senders_ledgers_and_says_so_on_its_last_line(tmp_path):
    rc, out, _ = checker(tmp_path, layout_says(["PASS  one", "layout: migrated"], 0), status_kt=ENGINE, status_exec=STATUS)
    assert rc == 0 and last(out) == "kt-server-check: RESULT=pass FAILED=0 LAYOUT=migrated", out
    assert "PASS  unresolved orders: 0" in out and "PASS  the isolated sender (kt-exec): unresolved orders: 0" in out
    assert "PASS  Stage B (real order) enabled in the configuration: False" in out
    assert "the isolated sender (kt-exec): Stage B" not in out                  # its status holds only its own folder


@needs_root
def test_each_failed_layout_line_is_counted_and_the_sender_is_not_asked_unless_migrated(tmp_path):
    rc, out, _ = checker(tmp_path, layout_says(["PASS  a", "FAIL  b", "FAIL  c", "layout: original"], 1), status_kt=ENGINE)
    assert rc == 1 and last(out) == "kt-server-check: RESULT=fail FAILED=2 LAYOUT=original", out
    assert "the isolated sender (kt-exec):" not in out


@needs_root
@pytest.mark.parametrize("body, rc, says", [
    ("raise SystemExit('boom')", None, "the layout check printed a line it never prints: boom"),
    ("print('PASS  fine')\nprint('layout: migrated', flush=True)\nimport os\nos._exit(3)", None, "did not run to its end (exit 3, layout migrated)"),
    (layout_says(["FAIL  x", "layout: migrated"], 0), None, "said it passed but printed FAIL lines"),
    (layout_says(["PASS  x", "layout: migrated"], 1), None, "failed (exit 1) without saying why"),
    (layout_says(["PASS  x"], 0), None, "did not run to its end (exit 0)"),
])
def test_a_layout_check_that_did_not_run_as_it_should_is_a_failure_and_the_layout_is_unknown(tmp_path, body, rc, says):
    code, out, _ = checker(tmp_path, body, status_kt=ENGINE)
    assert code == 1 and any(says in line for line in out.splitlines() if line.startswith("FAIL  ")), out
    assert re.fullmatch(r"kt-server-check: RESULT=fail FAILED=[1-9]\d* LAYOUT=(unknown|migrated)", last(out)), out
    if "did not run" in says or "said it passed" in says:
        assert last(out).endswith("LAYOUT=unknown")
        assert "the isolated sender (kt-exec):" not in out                      # nothing known: not read as migrated


@needs_root
def test_a_missing_layout_module_fails(tmp_path):
    code, out, _ = checker(tmp_path, "", status_kt=ENGINE, missing=True)
    assert code == 1 and last(out) == "kt-server-check: RESULT=fail FAILED=2 LAYOUT=unknown", out
    assert "FAIL  the layout check printed a line it never prints: /usr/bin/python3: can't open file" in out


@needs_root
def test_status_that_does_not_run_as_the_sender_is_a_failure(tmp_path):
    rc, out, _ = checker(tmp_path / "1", layout_says(["layout: migrated"], 0), status_kt=ENGINE, status_exec="")
    assert rc == 1 and "FAIL  kt status did not run as kt-exec" in out and last(out).endswith("FAILED=1 LAYOUT=migrated")
    rc, out, _ = checker(tmp_path / "2", layout_says(["layout: migrated"], 0), status_kt=ENGINE,
                         status_exec=STATUS.replace('"unresolved": 0', '"unresolved": 1'))
    assert rc == 1 and "FAIL  the isolated sender (kt-exec): unresolved orders: 1" in out


@needs_root
@pytest.mark.parametrize("args", [["--fix"], ["--tests", "x"], ["--layout", "--layout"], ["-x"], ["layout"]])
def test_an_unknown_option_is_refused_before_anything_is_checked(tmp_path, args):
    rc, out, err = checker(tmp_path, layout_says(["layout: migrated"], 0), args=args)
    assert (rc, out) == (2, "") and err.startswith("usage: sudo kt-server-check [--tests | --layout]"), (rc, out, err)


def test_the_checker_prints_one_result_line_on_every_path_and_the_layout_section_runs_once():
    text = (DEPLOY / "bin" / "kt-server-check").read_text()
    code = "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("#"))
    lines = code.splitlines()
    assert code.count('echo "kt-server-check: RESULT=') == 2 and lines[-1] == "finish"
    assert lines.count("finish") == 1 and lines.count("    finish") == 1     # the full run's end, and --layout's
    assert lines.count("layout_section") == 1 and lines.count("    layout_section") == 1
    assert "|| true" not in re.search(r"^layout_section\(\) \{.*?^\}$", code, re.S | re.M).group(0)


# ---------------------------------------------------------------------------------------------------- deploy/bootstrap.sh
def setup_driver(tmp_path, text: str, overrides: str, *, check_body: str | None = None) -> pathlib.Path:
    """The set-up script's own text up to its call of main, with the named steps stood in for, and (if given) the
    final check replaced by a stand-in at the same place in the script."""
    cut = text.rindex('\nmain "$@"')
    head, tail = text[:cut], text[cut:]
    if check_body is not None:
        check = stub(tmp_path / "bin", "check", check_body)
        assert head.count("/usr/local/sbin/kt-server-check") == 1
        head = head.replace("/usr/local/sbin/kt-server-check", str(check))
    stub(tmp_path / "bin", "sudo", 'echo "abc123  Fri Dec 25 2026"')
    stub(tmp_path / "bin", "systemctl", "echo inactive")
    p = tmp_path / "setup.sh"
    p.write_text(head + "\n" + overrides + tail)                     # the script's own ending, as it is
    return p


STEPS = "\n".join(f'{name}() {{ step "{name}"; }}' for name in
                  ("packages", "users", "folders", "clock", "firewall", "ssh_hardening", "upkeep", "environments",
                   "configuration", "services"))


def _default_signals():
    """The set-up as a terminal starts it: SIGHUP, SIGINT and SIGTERM at their defaults. A runner started under
    `nohup` (or with a signal ignored) hands that on, and bash cannot trap a signal it was started with ignored: such
    a set-up is not stopped by that signal at all."""
    for sig in (signal.SIGHUP, signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, signal.SIG_DFL)


def run_setup(path, *args, env=None):
    return subprocess.run(["bash", str(path), *args], capture_output=True, text=True, preexec_fn=_default_signals,
                          env={"PATH": f"{path.parent / 'bin'}:/usr/bin:/bin", **(env or {})}, timeout=60)


def current() -> str:
    return (DEPLOY / "bootstrap.sh").read_text()


@pytest.mark.parametrize("says, rc, line", [
    ("kt-server-check: RESULT=pass FAILED=0 LAYOUT=migrated", 0, "kt-bootstrap: RESULT=healthy EXIT=0 FAILED_CHECKS=0 LAYOUT=migrated"),
    ("FAIL  a\nFAIL  b\nkt-server-check: RESULT=fail FAILED=2 LAYOUT=migrated", 1,
     "kt-bootstrap: RESULT=unhealthy EXIT=4 FAILED_CHECKS=2 LAYOUT=migrated"),
    ("4 CHECK(S) FAILED", 1, "kt-bootstrap: RESULT=unhealthy EXIT=4 FAILED_CHECKS=unknown LAYOUT=unknown"),     # an older checker
    ("kt-server-check: RESULT=fail FAILED=2 LAYOUT=migrated", 0, "kt-bootstrap: RESULT=unhealthy EXIT=4 FAILED_CHECKS=unknown LAYOUT=unknown"),
    ("kt-server-check: RESULT=pass FAILED=0 LAYOUT=migrated", 1, "kt-bootstrap: RESULT=unhealthy EXIT=4 FAILED_CHECKS=unknown LAYOUT=unknown"),
    ("kt-server-check: RESULT=fail FAILED=0 LAYOUT=migrated", 1, "kt-bootstrap: RESULT=unhealthy EXIT=4 FAILED_CHECKS=unknown LAYOUT=unknown"),
    ("", 127, "kt-bootstrap: RESULT=unhealthy EXIT=4 FAILED_CHECKS=unknown LAYOUT=unknown"),
])
def test_the_final_check_decides_how_the_set_up_ended(tmp_path, says, rc, line):
    body = f"cat <<'EOF'\n{says}\nEOF\nexit {rc}" if says else f"exit {rc}"
    p = setup_driver(tmp_path, current(), "preflight() { :; }\n" + STEPS, check_body=body)
    r = run_setup(p)
    assert r.returncode == int(line.split("EXIT=")[1].split()[0]) and last(r.stdout) == line, r.stdout + r.stderr
    if "unhealthy" in line:
        assert "THE SET-UP FINISHED, BUT" in r.stdout and "Do not continue to any later step" in r.stdout
    if says:
        assert says.splitlines()[0] in r.stdout                              # the check's own lines are shown as they came


def test_an_interrupted_final_check_is_unhealthy_never_healthy(tmp_path):
    p = setup_driver(tmp_path, current(), "preflight() { :; }\n" + STEPS,
                     check_body='echo "PASS  first"\nkill -TERM $PPID\nsleep 1\necho "kt-server-check: RESULT=pass FAILED=0 LAYOUT=migrated"')
    r = run_setup(p)
    assert r.returncode == 4 and last(r.stdout) == "kt-bootstrap: RESULT=unhealthy EXIT=4 FAILED_CHECKS=unknown LAYOUT=unknown", r.stdout
    assert "THE FINAL CHECK DID NOT (interrupted by SIGTERM)" in r.stdout


@pytest.mark.parametrize("override, step, why", [
    ('packages() { step "system packages"; false; }', "packages", "exit 1"),
    ('configuration() { step "configuration and commands"; die "a file could not be written"; }', "configuration", "exit 1"),
    ('services() { step "services"; kill -TERM $$; sleep 2; }', "services", "interrupted by SIGTERM"),
    ('users() { step "users"; kill -INT $$; sleep 2; }', "users", "interrupted by SIGINT"),
    ('folders() { step "folders"; kill -HUP $$; sleep 2; }', "folders", "interrupted by SIGHUP"),
])
def test_a_set_up_that_stops_part_way_is_incomplete_and_says_where(tmp_path, override, step, why):
    p = setup_driver(tmp_path, current(), "preflight() { :; }\n" + STEPS + "\n" + override,
                     check_body="echo never; exit 0")
    r = run_setup(p)
    assert r.returncode == 5 and last(r.stdout) == f"kt-bootstrap: RESULT=incomplete EXIT=5 STEP={step}", r.stdout + r.stderr
    assert f"THE SET-UP STOPPED PART-WAY (step {step}, {why})" in r.stdout and "never" not in r.stdout


def test_a_refusal_before_anything_changed_is_refused_unless_an_update_had_already_begun(tmp_path):
    p = setup_driver(tmp_path, current(), STEPS, check_body="exit 0")
    r = run_setup(p, "--no-such-option")
    assert r.returncode == 1 and last(r.stdout) == "kt-bootstrap: RESULT=refused EXIT=1" and "unknown option --no-such-option" in r.stderr
    # an updater older than this commit (8665c1d's) starts the set-up without KT_UPDATE_STARTED: the refusal says what
    # that update may already have done, since the set-up cannot tell who started it
    assert "THE SET-UP REFUSED TO START (exit 1): it changed nothing on this machine." in r.stdout
    assert "that command had already stopped the services and checked out the new" in r.stdout
    r = run_setup(p, "--no-such-option", env={"KT_UPDATE_STARTED": "1"})
    assert r.returncode == 5 and last(r.stdout) == "kt-bootstrap: RESULT=incomplete EXIT=5 STEP=preflight"
    assert "kt-update had already checked out the new code" in r.stdout


def test_a_dry_root_says_dry_run(tmp_path):
    r = subprocess.run(["bash", str(DEPLOY / "bootstrap.sh")], capture_output=True, text=True,
                       env={"PATH": "/usr/bin:/bin", "KT_BOOTSTRAP_DRYROOT": str(tmp_path / "root")}, timeout=60)
    assert r.returncode == 0 and last(r.stdout) == "kt-bootstrap: RESULT=dry-run EXIT=0", r.stdout + r.stderr


def test_the_installed_set_up_returned_0_when_its_final_check_failed(tmp_path):
    """The December 25 discrepancy, reproduced on the installed commit's own set-up script: its final check failed
    (exit 1, four FAIL lines) and the set-up, so the update, returned 0."""
    old = at_installed("deploy/bootstrap.sh")
    assert "    /usr/local/sbin/kt-server-check || true\n" in old and old.rstrip().endswith('main "$@"; exit')
    p = setup_driver(tmp_path, old, "preflight() { :; }\n" + STEPS,
                     check_body='for i in 1 2 3 4; do echo "FAIL  layout line $i"; done\necho "4 CHECK(S) FAILED"\nexit 1')
    r = run_setup(p)
    assert r.returncode == 0 and r.stdout.count("FAIL  layout line") == 4 and "4 CHECK(S) FAILED" in r.stdout
    assert "kt-bootstrap: RESULT=" not in r.stdout
    # and this set-up, on the same check
    p = setup_driver(tmp_path / "now", current(), "preflight() { :; }\n" + STEPS,
                     check_body='for i in 1 2 3 4; do echo "FAIL  layout line $i"; done\necho "4 CHECK(S) FAILED"\n'
                                'echo "kt-server-check: RESULT=fail FAILED=4 LAYOUT=migrated"\nexit 1')
    r = run_setup(p)
    assert r.returncode == 4 and last(r.stdout) == "kt-bootstrap: RESULT=unhealthy EXIT=4 FAILED_CHECKS=4 LAYOUT=migrated"


def test_the_set_up_never_ignores_its_final_check_and_retries_rolls_back_or_loosens_nothing():
    text = current()
    code = "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("#"))
    assert "kt-server-check || true" not in code and code.count("/usr/local/sbin/kt-server-check") == 1
    summary = re.search(r"^summary\(\) \{.*?^\}$", code, re.S | re.M).group(0)
    for word in ("rollback", "--force", "kt resume", "REMOVE-STOP", "clear-halt", "rm -f /var", "git checkout", "retry", "sleep"):
        assert word not in summary, word
    assert code.index("trap 'ended $?' EXIT") < code.index("\npreflight() {")


# ---------------------------------------------------------------------------------------------------- kt-update
def updater(tmp_path, text: str, *, fetch=0, checkout=0, setup_rc=4, ref="target", armed="0", args=(), in_target=True, watcher=("inactive", "disabled")):
    """kt-update's own text with its repository moved to a temporary folder and stand-ins for sudo, git, systemctl
    and the set-up it starts (which records how it was started)."""
    repo = tmp_path / "repo"
    log = tmp_path / "log"
    bins = tmp_path / "bin"
    stub(repo / ".venv" / "bin", "kt", f"echo '{{\"x\": 1}}'")
    stub(repo / ".venv" / "bin", "python", f"cat >/dev/null; echo {armed}")
    stub(repo / "deploy", "bootstrap.sh", f'echo "setup KT_UPDATE_STARTED=${{KT_UPDATE_STARTED:-unset}}" >> {log}\n'
                                          f'echo "kt-bootstrap: RESULT=unhealthy EXIT={setup_rc}"\nexit {setup_rc}')
    stub(bins, "sudo", 'shift 3; exec "$@"')
    stub(bins, "git", f'shift 2; echo "git $*" >> {log}\ncase "$1" in\n'
                      f'  fetch) exit {fetch} ;;\n  checkout) exit {checkout} ;;\n  status) exit 0 ;;\n'
                      '  rev-parse) case "$*" in *HEAD*) echo 1111 ;; *--quiet*) exit 1 ;; *) echo 2222 ;; esac ;;\n'
                      f'  log) echo "a commit" ;;\n  cat-file) exit {0 if in_target else 128} ;;\nesac')
    stub(bins, "systemctl", f'echo "systemctl $*" >> {log}\ncase "$1" in is-active) echo {watcher[0]} ;; is-enabled) echo {watcher[1]} ;; *) exit 0 ;; esac\nexit 3')
    script = tmp_path / "kt-update"
    script.write_text(text.replace("REPO=/opt/kalshi-trading", f"REPO={repo}", 1))
    r = subprocess.run(["bash", str(script), *([ref] if ref else []), *args], capture_output=True, text=True,
                       env={"PATH": f"{bins}:/usr/bin:/bin"}, timeout=60)
    return r, (log.read_text() if log.exists() else "")


@needs_root
def test_the_update_says_refused_when_nothing_was_changed(tmp_path):
    r, log = updater(tmp_path / "usage", (DEPLOY / "bin" / "kt-update").read_text(), ref="")
    assert r.returncode == 2 and last(r.stdout) == "kt-update: RESULT=refused EXIT=2 (nothing was changed)" and log == ""
    r, log = updater(tmp_path / "armed", (DEPLOY / "bin" / "kt-update").read_text(), armed="1")
    assert r.returncode == 3 and last(r.stdout) == "kt-update: RESULT=refused EXIT=3 (nothing was changed)" and "REFUSED" in r.stderr
    r, log = updater(tmp_path / "fetch", (DEPLOY / "bin" / "kt-update").read_text(), fetch=128)
    assert r.returncode == 3 and last(r.stdout) == "kt-update: RESULT=refused EXIT=3 (nothing was changed)"
    assert "systemctl stop" not in log and "checkout" not in log and "setup" not in log


@needs_root
@pytest.mark.parametrize("watcher, args", [(("active", "enabled"), ()), (("active", "disabled"), ()), (("activating", "enabled"), ()), (("failed", "enabled"), ()),
                                           (("active", "enabled"), ("--even-if-armed",))])
def test_a_build_from_before_the_watcher_is_refused_while_the_watcher_is_on(tmp_path, watcher, args):
    """It would fail to start under that build, over and over, and that build's check does not know it. Nothing is stopped for it here."""
    r, log = updater(tmp_path, (DEPLOY / "bin" / "kt-update").read_text(), in_target=False, watcher=watcher, args=args)
    assert r.returncode == 3 and last(r.stdout) == "kt-update: RESULT=refused EXIT=3 (nothing was changed)"
    assert r.stderr.splitlines() == ["REFUSED: the watcher is turned on, and that commit is from before it. Turn it off, then run this again:",
                                     "  sudo systemctl disable --now kt-watch"]
    assert "git cat-file -e 2222:deploy/systemd/kt-watch.service" in log
    assert "systemctl stop" not in log and "checkout" not in log and "setup" not in log


@needs_root
@pytest.mark.parametrize("in_target, watcher", [(False, ("inactive", "disabled")), (False, ("inactive", "not-found")), (False, ("failed", "disabled")),
                                                (True, ("active", "enabled")), (True, ("inactive", "disabled"))])
def test_any_other_update_goes_on_as_before(tmp_path, in_target, watcher):
    r, log = updater(tmp_path, (DEPLOY / "bin" / "kt-update").read_text(), in_target=in_target, watcher=watcher, setup_rc=0)
    assert r.returncode == 0 and "REFUSED" not in r.stderr and "git checkout --quiet --detach 2222" in log and "setup KT_UPDATE_STARTED=1" in log


@needs_root
def test_the_update_says_incomplete_when_it_stopped_after_the_services_were_stopped(tmp_path):
    r, log = updater(tmp_path, (DEPLOY / "bin" / "kt-update").read_text(), checkout=1)
    assert r.returncode == 5 and last(r.stdout) == "kt-update: RESULT=incomplete EXIT=5", r.stdout + r.stderr
    assert "systemctl stop kt.service" in log and "git checkout" in log and "setup" not in log
    assert "THE UPDATE STOPPED PART-WAY (exit 1)" in r.stdout


@needs_root
@pytest.mark.parametrize("setup_rc", [0, 4, 5])
def test_the_update_ends_as_its_set_up_ended_and_tells_it_an_update_began(tmp_path, setup_rc):
    r, log = updater(tmp_path, (DEPLOY / "bin" / "kt-update").read_text(), setup_rc=setup_rc)
    assert r.returncode == setup_rc and last(r.stdout) == f"kt-bootstrap: RESULT=unhealthy EXIT={setup_rc}", r.stdout
    assert "setup KT_UPDATE_STARTED=1" in log and "kt-update: RESULT" not in r.stdout


@needs_root
def test_what_the_installed_updater_reports_on_the_first_upgrade(tmp_path):
    """The first upgrade runs the INSTALLED updater (8665c1d). It exec's the set-up of the code it checked out, so that
    set-up's last line and exit status are the update's: an unhealthy candidate gives 4. A failure before that
    (fetch, checkout) prints no RESULT line at all: hence the independent `sudo kt-server-check` in the handoff."""
    old = at_installed("deploy/bin/kt-update")
    assert old.rstrip().endswith('exec bash "$REPO/deploy/bootstrap.sh"') and "RESULT=" not in old
    r, log = updater(tmp_path / "unhealthy", old, setup_rc=4)
    assert r.returncode == 4 and last(r.stdout) == "kt-bootstrap: RESULT=unhealthy EXIT=4" and "setup KT_UPDATE_STARTED=unset" in log
    r, log = updater(tmp_path / "fetch", old, fetch=128)
    assert r.returncode == 128 and "RESULT=" not in r.stdout and "systemctl stop" not in log
    r, log = updater(tmp_path / "checkout", old, checkout=1)
    assert r.returncode == 1 and "RESULT=" not in r.stdout and "systemctl stop kt.service" in log and "setup" not in log
