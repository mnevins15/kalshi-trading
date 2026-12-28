"""How deploy/bin/kt-exec-run decides what to run (Prompt 20): the command comes first; no --config anywhere; one --key,
written in full, data or execution; the execution key's credential only for the commands that sign with it, decided
by whole words; a fixed unit description, so the journal never repeats the arguments.

The wrapper itself, with stand-ins for `id` and `systemd-run` on PATH (the stand-in records its arguments and runs
nothing) and its one folder check pointed at a temporary folder. What systemd does with those arguments is tested
under real systemd in tests/systemd/stage_b_operator.sh and tests/systemd/stage_b_review.sh."""
import os
import subprocess

import pytest

REPO = os.path.normpath(os.path.join(os.path.dirname(__file__), ".."))
WRAPPER = os.path.join(REPO, "deploy", "bin", "kt-exec-run")
EXEC_CRED = "LoadCredential=kalshi-exec.key:/etc/kt/exec/kalshi-exec.key"


@pytest.fixture
def run(tmp_path):
    bin_ = tmp_path / "bin"
    bin_.mkdir()
    (bin_ / "id").write_text('#!/bin/sh\ncase "$*" in "-u") echo 0 ;; "-u kt-exec") echo 990 ;; *) exit 1 ;; esac\n')
    (bin_ / "systemd-run").write_text('#!/bin/sh\nprintf "%s\\n" "$@" > "$KT_TEST_ARGS"\n')
    # the group of the execution key's holders (Prompt 22), unless a test removes it ($KT_TEST_NO_GROUP)
    (bin_ / "getent").write_text('#!/bin/sh\n[ -z "$KT_TEST_NO_GROUP" ] && [ "$*" = "group kt-sender" ] && echo "kt-sender:x:989:" && exit 0\nexit 2\n')
    for f in ("id", "systemd-run", "getent"):
        os.chmod(bin_ / f, 0o755)
    state = tmp_path / "state"
    state.mkdir()
    (state / ".kt-exec-state").write_text("the sender's folder\n")
    script = tmp_path / "kt-exec-run"
    text = open(WRAPPER).read()
    assert text.count("/var/lib/kt-exec/state/.kt-exec-state") == 1
    script.write_text(text.replace("/var/lib/kt-exec/state/.kt-exec-state", str(state / ".kt-exec-state")))
    args = tmp_path / "args"

    def go(*argv, no_group=False):
        if args.exists():
            args.unlink()
        env = dict(os.environ, PATH=f"{bin_}:{os.environ['PATH']}", KT_TEST_ARGS=str(args), KT_TEST_NO_GROUP="1" if no_group else "")
        r = subprocess.run(["bash", str(script), *argv], env=env, capture_output=True, text=True, stdin=subprocess.DEVNULL)
        return r.returncode, r.stderr, (args.read_text().splitlines() if args.exists() else None)
    return go


def engine_args(called):
    """What the unit runs: everything after the engine's path."""
    i = called.index("/opt/kalshi-trading/.venv/bin/kt")
    return called[i + 1:]


REFUSED = {
    "an option before the command": (["--config", "/tmp/other.toml", "prodcheck", "review"], "the command comes first"),
    "a short option before the command": (["-h"], "the command comes first"),
    "an abbreviated option before the command": (["--conf", "/tmp/other.toml", "status"], "the command comes first"),
    "--config after the command": (["prodcheck", "review", "--config", "/tmp/other.toml"], "--config is not taken"),
    "--config= after the command": (["status", "--config=/tmp/other.toml"], "--config is not taken"),
    "two --key": (["prod", "read-check", "--key", "data", "--key", "execution", "--ticker", "T"], "given 2 times"),
    "--key and --key=": (["prod", "read-check", "--key=execution", "--key", "data", "--ticker", "T"], "given 2 times"),
    "an abbreviated --key": (["prod", "read-check", "--ke", "execution", "--ticker", "T"], "write --key in full"),
    "an abbreviated --key=": (["prod", "read-check", "--k=execution", "--ticker", "T"], "write --key in full"),
    "another --key value": (["prod", "read-check", "--key", "admin", "--ticker", "T"], "data or execution"),
    "a --key with no value": (["prod", "read-check", "--ticker", "T", "--key"], "data or execution"),
    "the sender's own run": (["pilot", "run", "--run-id", "x"], "kt-pilot-start"),
    "the feed check, a data command of the engine user": (["feed-check", "--seconds", "60", "--permission", "x"], "kt feed-check"),
}
MARKER = "APPROVE pc-5e1ec7ed0a11c0de 0ff1ce0fdeadbeef"      # made up: a phrase as it was given before Prompt 21
REFUSED.update({
    "execute with the phrase and run id (the earlier form)": (["prodcheck", "execute", "--run-id", "pc-5e1ec7ed0a11c0de",
                                                               "--approve", MARKER], "takes no arguments"),
    "execute with the phrase alone": (["prodcheck", "execute", "--approve", MARKER], "takes no arguments"),
    "execute with --approve=": (["prodcheck", "execute", f"--approve={MARKER}"], "takes no arguments"),
    "execute with the phrase as bare words": (["prodcheck", "execute", *MARKER.split()], "takes no arguments"),
    "execute with an empty argument": (["prodcheck", "execute", ""], "takes no arguments"),
    "reinstate-proof with its phrase": (["prodcheck", "reinstate-proof", "--approve", MARKER], "takes no arguments"),
})


@pytest.mark.parametrize("case", sorted(REFUSED))
def test_what_is_ambiguous_is_refused_before_anything_runs(run, case):
    argv, why = REFUSED[case]
    rc, err, called = run(*argv)
    assert rc == 2 and why in err and called is None, err
    for word in MARKER.split()[1:]:                                    # what was given is never repeated
        assert word not in err


PERMITTED = {
    # command: does it get the execution key's credential?
    ("prod", "read-check", "--key", "data", "--ticker", "T"): False,
    ("prod", "read-check", "--ticker", "T"): False,
    ("prod", "read-check", "--key", "execution", "--ticker", "T"): True,
    ("prod", "read-check", "--key=execution", "--ticker", "T"): True,
    ("prodcheck", "review", "--ticker", "T", "--side", "yes", "--count", "1", "--limit", "0.05"): True,
    ("prodcheck", "preview", "--ticker", "T", "--side", "yes", "--count", "1", "--limit", "0.05"): True,
    ("prodcheck", "execute"): True,
    ("pilot", "preview", "--ticker", "T"): True,
    ("status",): False, ("exposure",): False, ("disarm",): False, ("stop",): False, ("pilot", "report"): False,
    ("pilot", "recover"): False, ("pilot", "recover", "--apply", "--plan", "0123456789ab", "--by", "The Owner"): False,
    ("prodcheck", "on"): False, ("prodcheck", "off"): False,             # Stage B's recorded switch: files only, no key
    ("prodcheck", "status"): False, ("prodcheck", "recover"): False, ("prodcheck", "recheck"): False,
    ("prodcheck", "review-proof"): False, ("prodcheck", "reinstate-proof"): False,
    ("resume", "--confirm", "REMOVE-STOP"): False, ("clear-halt", "--db", "d", "--by", "b"): False,
    # a value that holds the words, which the earlier substring rule read as the execution key
    ("clear-halt", "--db", "d", "--by", "note: --key execution "): False,
    ("prodcheck", "statusx"): False,                                   # not a command the wrapper knows: the engine refuses it
}


@pytest.mark.parametrize("argv", sorted(PERMITTED), ids=" ".join)
def test_permitted_commands_still_run_with_exactly_their_arguments_and_credentials(run, argv):
    rc, err, called = run(*argv)
    assert rc == 0 and called is not None, err
    assert engine_args(called) == ["--config", "/etc/kt/local.toml", *argv]   # the one configuration, first
    assert (EXEC_CRED in called) is PERMITTED[argv]
    assert "LoadCredential=kalshi-data.key:/etc/kt/kalshi.key" in called
    assert "--description=kt-exec-run: one engine command as kt-exec" in called
    assert [a for a in called if a.startswith("--description")] == ["--description=kt-exec-run: one engine command as kt-exec"]
    assert "--uid=kt-exec" in called and "--pipe" in called and any(a.startswith("--unit=kt-exec-run-") for a in called)
    # Prompt 22: what holds the execution key runs in the group kt-sender, everything else in kt-exec; no core file
    signs = PERMITTED[argv]
    assert [a for a in called if a.startswith("--gid=")] == ["--gid=kt-sender" if signs else "--gid=kt-exec"]
    assert ("SupplementaryGroups=kt-exec kt kt-strategy" if signs else "SupplementaryGroups=kt kt-strategy") in called
    assert "LimitCORE=0" in called


def test_with_no_command_it_prints_its_usage_review_included(run):
    rc, err, called = run()
    assert rc == 2 and called is None
    assert "prodcheck review --ticker <market> --side yes|no --count <n> --limit <price>" in err
    assert "REVIEW ONLY" in err and err.strip().splitlines()[-1].startswith("#   sudo kt-exec-run status | exposure")


def test_a_command_that_signs_is_refused_without_the_key_holders_group_and_another_still_runs(run):
    """Prompt 22: a server migrated before the group kt-sender existed and not yet updated: the commands that hold
    the execution key are refused before systemd is asked for anything; the data commands are unchanged."""
    rc, err, called = run("prodcheck", "review", "--ticker", "T", "--side", "yes", "--count", "1", "--limit", "0.05", no_group=True)
    assert rc == 2 and called is None and "no group kt-sender" in err and "nothing was run" in err
    rc, err, called = run("prod", "read-check", "--key", "execution", "--ticker", "T", no_group=True)
    assert rc == 2 and called is None and "no group kt-sender" in err
    rc, err, called = run("prod", "read-check", "--key", "data", "--ticker", "T", no_group=True)
    assert rc == 0 and called is not None and "--gid=kt-exec" in called and EXEC_CRED not in called


def test_the_unit_properties_block_is_marked_for_the_systemd_probes():
    """tests/systemd/sender_isolation.sh evaluates the wrapper's own block of unit properties, between its two
    markers, to run its probes as kt-exec-run's units run: the block must be there once, whole."""
    text = open(WRAPPER).read()
    start, end = "# ---- the unit's properties", "# ---- end of the unit's properties"
    assert text.count(start) == 1 and text.count(end) == 1 and text.index(start) < text.index(end)
    block = text[text.index(start):text.index(end)]
    assert "props=(" in block and "--gid=$gid" in block and "LoadCredential=kalshi-exec.key" in block and "exec systemd-run" not in block
