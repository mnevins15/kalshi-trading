"""Prompt 22: `guards.undumpable`, the isolated sender's first step after its approval, with the REAL prctl, in processes
of their own: what a second process of the SAME user and group can still open of a process that called it, beside
one that did not. The sender's unit (and kt-exec-run's signing commands) run in the group kt-sender, which no other
process has, so a process of kt-exec-run's other commands (group kt-exec) is refused by the kernel's user-and-group
rule already; this is the second layer, for a process that matches both. Under systemd, with the sender's own unit,
the same is tried by tests/systemd/sender_isolation.sh.

When the test runs as root (which may open anything), the three processes run as `nobody` (setpriv); otherwise as the
test's own user."""
import os
import shutil
import subprocess
import sys

import pytest

GUARDS = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", "src", "kalshi_trading", "guards.py"))
# guards.py by its path (stdlib only): the same function the sender calls, nothing else of the engine
CHILD = """import importlib.util, sys
spec = importlib.util.spec_from_file_location("guards_under_test", sys.argv[1])
g = importlib.util.module_from_spec(spec)
spec.loader.exec_module(g)
if sys.argv[2] == "undumpable":
    g.undumpable()
print("ready", flush=True)
sys.stdin.read()
"""
READER = """import os, sys
pid = sys.argv[1]
out = []
for what, how in (("environ", lambda: open(f"/proc/{pid}/environ", "rb").read()),
                  ("root", lambda: os.listdir(f"/proc/{pid}/root/")),
                  ("fd", lambda: os.listdir(f"/proc/{pid}/fd"))):
    try:
        how()
        out.append(f"{what}=read")
    except PermissionError:
        out.append(f"{what}=denied")
print(" ".join(out))
"""


def _as_one_user():
    if os.geteuid() != 0:
        return []
    if shutil.which("setpriv") is None:
        pytest.fail("running as root without setpriv: the processes cannot be given one ordinary user")
    return ["setpriv", "--reuid=65534", "--regid=65534", "--clear-groups"]


def _start(mode):
    p = subprocess.Popen([*_as_one_user(), sys.executable, "-I", "-c", CHILD, GUARDS, mode], stdin=subprocess.PIPE,
                         stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    assert p.stdout.readline().strip() == "ready", p.stderr.read()
    return p


def _read(pid):
    r = subprocess.run([*_as_one_user(), sys.executable, "-I", "-c", READER, str(pid)], capture_output=True, text=True, timeout=30)
    assert r.returncode == 0, r.stderr
    return r.stdout.strip()


def test_a_non_dumpable_process_is_closed_to_its_own_user_and_group_and_an_ordinary_one_is_not():
    plain, closed = _start("plain"), _start("undumpable")
    try:
        assert _read(plain.pid) == "environ=read root=read fd=read"          # the hole the sender closes: same user, same group
        assert _read(closed.pid) == "environ=denied root=denied fd=denied"
        # the kernel shows the entries of a non-dumpable process (not its folder) as root's: what CI checks on the sender
        st_plain, st_closed = os.stat(f"/proc/{plain.pid}/status"), os.stat(f"/proc/{closed.pid}/status")
        assert st_plain.st_uid == (65534 if os.geteuid() == 0 else os.geteuid())
        assert (st_closed.st_uid, st_closed.st_gid) == (0, 0)
    finally:
        for p in (plain, closed):
            p.stdin.close()
            p.wait(timeout=30)


def test_undumpable_refuses_where_prctl_does_not_take(monkeypatch):
    """A kernel or C library that does not take PR_SET_DUMPABLE: an OSError, which the sender turns into its refusal."""
    import ctypes

    from kalshi_trading import guards

    class NoPrctl:
        def __init__(self, *a, **k):
            pass

        def __getattr__(self, name):
            raise AttributeError(name)
    monkeypatch.setattr(ctypes, "CDLL", NoPrctl)
    with pytest.raises(OSError, match="prctl is not available"):
        guards.undumpable()

    class Refuses:
        def __init__(self, *a, **k):
            self.prctl = lambda *args: -1
    monkeypatch.setattr(ctypes, "CDLL", Refuses)
    with pytest.raises(OSError, match="was refused"):
        guards.undumpable()

    class Ignores:
        def __init__(self, *a, **k):
            self.prctl = lambda option, *args: 0 if option == guards.PR_SET_DUMPABLE else 1
    monkeypatch.setattr(ctypes, "CDLL", Ignores)
    with pytest.raises(OSError, match="still dumpable"):
        guards.undumpable()
