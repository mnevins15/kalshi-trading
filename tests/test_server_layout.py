"""kt-server-check's layout check (deploy/admin/kt_layout.py): which supported layout a server is in, from evidence
that must agree, and the owners, modes, installed files and access boundaries of that layout alone.

The machine is a stand-in here (FakeWorld): owners, modes and users as the bootstrap, kt-exec-key and kt-exec-migrate
leave them, access decided by the same POSIX rules the kernel applies, and both Stage B ledgers' answers made by the
engine's own record code (`kt stage-b-record inspect`, the real command, on real ledgers). What it does on a real
systemd, as real users, is tests/systemd/check_update.sh (CI)."""
import contextlib
import copy
import importlib.util
import io
import json
import os
import pathlib
import re
import stat
import subprocess
import sys
import types

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1]
DEPLOY = ROOT / "deploy"
MODULE = DEPLOY / "admin" / "kt_layout.py"


def load(path, name):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


kl = load(MODULE, "kt_layout_under_test")
UIDS = {"root": 0, "kt": 999, "kt-deploy": 998, "kt-strategy": 997, "kt-exec": 996, "kt-watch": 995}
OWNER_DIGEST = "d" * 64


# ---------------------------------------------------------------------------------------------------- the stand-in
class FakeWorld(kl.World):
    """A machine: paths with modes and owners, users with groups, and the two ledgers' inspect answers."""

    def __init__(self):
        self.nodes = {"/": ("d", 0o755, 0, 0, b"")}
        self.users = {}
        self.gids = {"root": 0}
        self.answers = {}                  # db -> (exit status, JSON text)
        self.access_error = set()          # (user, path) whose test does not run
        self.calls = []

    # building it
    def group(self, name, gid=None):
        self.gids.setdefault(name, gid if gid is not None else UIDS.get(name, 900 + len(self.gids)))
        return self.gids[name]

    def add_user(self, name, groups=(), home="/nonexistent"):
        uid = UIDS[name]
        self.group(name, uid)
        for g in groups:
            self.group(g)
        self.users[name] = dict(uid=uid, home=home, shell="/usr/sbin/nologin", primary=name, groups={name, *groups})

    def _gid(self, group):
        return int(group) if str(group).isdigit() else self.group(group)

    def _parents(self, path):
        parts = path.strip("/").split("/")
        for i in range(1, len(parts)):
            p = "/" + "/".join(parts[:i])
            self.nodes.setdefault(p, ("d", 0o755, 0, 0, b""))

    def put(self, path, mode, owner="root", group="root", data=b"x", kind="f"):
        self._parents(path)
        self.nodes[path] = (kind, mode, UIDS[owner] if owner in UIDS else int(owner), self._gid(group), data)

    def mkdir(self, path, mode, owner="root", group="root"):
        self.put(path, mode, owner, group, b"", "d")

    def chmod(self, path, mode):
        k, _, u, g, d = self.nodes[path]
        self.nodes[path] = (k, mode, u, g, d)

    def chown(self, path, owner, group):
        k, m, _, _, d = self.nodes[path]
        self.nodes[path] = (k, m, UIDS[owner] if owner in UIDS else int(owner), self._gid(group), d)

    def remove(self, path):
        del self.nodes[path]

    # World: read-only, as the real one
    def is_root(self):
        return True

    def lstat(self, path):
        self.calls.append(("lstat", path))
        n = self.nodes.get(path)
        if n is None:
            return None
        kind = {"d": stat.S_IFDIR, "f": stat.S_IFREG, "l": stat.S_IFLNK, "p": stat.S_IFIFO}[n[0]]
        return types.SimpleNamespace(st_mode=kind | n[1], st_uid=n[2], st_gid=n[3])

    def names(self, st):
        user = next((u for u, v in self.users.items() if v["uid"] == st.st_uid), "root" if st.st_uid == 0 else str(st.st_uid))
        group = next((g for g, v in self.gids.items() if v == st.st_gid), str(st.st_gid))
        return user, group

    def read(self, path, limit=1 << 20):
        self.calls.append(("read", path))
        n = self.nodes.get(path)
        if n is None or n[0] != "f":
            raise kl.Unreadable(f"{path} cannot be read")
        return n[4]

    def user(self, name):
        u = self.users.get(name)
        return copy.deepcopy(u) if u else None

    def members(self, group):
        if group not in self.gids:
            return None
        return {n for n, u in self.users.items() if group in u["groups"]}

    def allowed(self, user, path, bit):
        u = self.users[user]
        gids = {self.gids[g] for g in u["groups"]}

        def perm(n, b):
            if n[2] == u["uid"]:
                return n[1] >> 6 & b
            if n[3] in gids:
                return n[1] >> 3 & b
            return n[1] & b
        parts = path.strip("/").split("/")
        for i in range(0, len(parts)):
            p = "/" + "/".join(parts[:i]) if i else "/"
            if not perm(self.nodes[p], 1):
                return False                                         # cannot search a folder on the way
        n = self.nodes.get(path)
        return n is not None and bool(perm(n, bit))

    def access(self, user, flag, path):
        self.calls.append(("access", user, flag, path))
        if (user, path) in self.access_error or user not in self.users:
            return "error"
        return "yes" if self.allowed(user, path, {"-r": 4, "-w": 2, "-x": 1}[flag]) else "no"

    def run_as(self, user, argv):
        self.calls.append(("run_as", user, tuple(argv)))
        assert argv[:3] == [kl.KT, "stage-b-record", "inspect"] and argv[5:] == ["--as", "other"], argv
        db = argv[4]
        if user not in self.users or not self.allowed(user, db, 4):
            return 1, ""                                              # the ledger's own user only
        return self.answers[db]


def inspect_answer(local: str, server_path: str) -> tuple[int, str]:
    """`kt stage-b-record inspect --db LOCAL --as other`, the real command, as if LOCAL were at SERVER_PATH."""
    from kalshi_trading import cli
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc = cli.main(["stage-b-record", "inspect", "--db", local, "--as", "other"])
    d = json.loads(buf.getvalue().strip().splitlines()[-1])
    d["path"] = server_path
    return rc, json.dumps(d, sort_keys=True)


def ledgers(tmp_path, kind: str) -> dict:
    """Both Stage B ledgers, moved between roles by the engine's own record code exactly as kt-exec-migrate does."""
    from kalshi_trading import ledger as L
    from kalshi_trading import stage_b_record as sbr
    d = tmp_path / "ledgers"
    (d / "old").mkdir(parents=True)
    (d / "new").mkdir()
    old, new = str(d / "old" / "prodcheck.db"), str(d / "new" / "prodcheck.db")
    led = L.Ledger(old)
    led.set_meta("stage_a:data", json.dumps({"ts": 1}))                  # the Stage A checks left their records
    led.close()
    out = {}
    if kind in ("migrated", "rolled-back", "remigrated"):
        rec = sbr.supersede(old, op_id="m-test-1", authoritative=kl.NEW_DB, by="kt-exec-migrate apply")
        sbr.claim(new, op_id="m-test-1", superseded=kl.OLD_DB, superseded_digest=rec["digest"], by="kt-exec-migrate apply")
    if kind in ("rolled-back", "remigrated"):
        rel = sbr.release(new, op_id="r-test-1", authoritative=kl.OLD_DB, by="kt-exec-migrate rollback")
        sbr.reclaim(old, op_id="r-test-1", superseded=kl.NEW_DB, superseded_digest=rel["digest"], by="kt-exec-migrate rollback")
    if kind == "remigrated":                                              # apply again after the rollback: the first halt stays
        rec = sbr.supersede(old, op_id="m-test-2", authoritative=kl.NEW_DB, by="kt-exec-migrate apply")
        sbr.claim(new, op_id="m-test-2", superseded=kl.OLD_DB, superseded_digest=rec["digest"], by="kt-exec-migrate apply")
    out[kl.OLD_DB] = inspect_answer(old, kl.OLD_DB)
    if kind != "original":
        out[kl.NEW_DB] = inspect_answer(new, kl.NEW_DB)
    return out


def server(tmp_path, layout: str = "original", *, key=True) -> FakeWorld:
    """A server as deploy/bootstrap.sh and kt-exec-key leave it, then (migrated) as kt-exec-migrate apply leaves it,
    then (rolled-back) as kt-exec-migrate rollback leaves it."""
    w = FakeWorld()
    w.add_user("kt", home="/var/lib/kt")
    w.add_user("kt-deploy", home="/var/lib/kt-deploy")
    w.add_user("kt-strategy")
    w.mkdir("/etc/kt", 0o750, "root", "kt")
    w.put(kl.CONF, 0o640, "root", "kt", b'state_dir = "/var/lib/kt/state"\n')
    w.mkdir("/var/lib/kt", 0o755)
    w.mkdir(kl.STATE, 0o700, "kt", "kt")
    w.mkdir(kl.EXEC, 0o750, "root", "kt")
    if key:
        w.put(kl.KEY, 0o600, "kt", "kt", b"stand-in, not a key")
        w.put(kl.ENV, 0o640, "root", "kt", b"KALSHI_PROD_EXEC_KEY_ID=stand-in\n")
        w.put(kl.INSTALLED, 0o640, "root", "kt", b"{}")
    for path, rel in kl.SENDER_FILES:
        w.put(f"{kl.REPO}/{rel}", 0o644 if rel.endswith(".service") else 0o755, "kt-deploy", "kt-deploy", (ROOT / rel).read_bytes())
    path, rel = kl.PERMIT_FILE
    w.put(f"{kl.REPO}/{rel}", 0o644, "kt-deploy", "kt-deploy", (ROOT / rel).read_bytes())
    w.put(path, 0o644, "root", "root", (ROOT / rel).read_bytes())
    w.mkdir(kl.PERMIT_DIR, 0o2750, "kt", "kt")                            # by systemd-tmpfiles, at every boot and at the set-up
    answers = ledgers(tmp_path, {"original": "original", "migrated": "migrated", "rolled-back": "rolled-back",
                                 "remigrated": "remigrated"}[layout])
    w.put(kl.OLD_DB, 0o600, "kt", "kt", b"a ledger")
    w.answers.update(answers)
    if layout == "original":
        return w
    # kt-exec-migrate apply
    w.add_user("kt-exec", groups=("kt", "kt-strategy"), home=kl.SENDER)
    w.group(kl.KEY_HOLDERS)                                  # groupadd --system kt-sender: no member
    w.mkdir(kl.SENDER, 0o750, "kt-exec", "kt-exec")
    w.mkdir(kl.SENDER_STATE, 0o700, "kt-exec", "kt-exec")
    w.put(kl.SENDER_MARK, 0o644, "kt-exec", "kt-exec")
    w.put(f"{kl.SENDER_STATE}/STOP", 0o644, "kt-exec", "kt-exec", b"")
    w.put(kl.NEW_DB, 0o600, "kt-exec", "kt-exec", b"a ledger")
    w.chmod(kl.STATE, 0o710)
    w.mkdir(kl.PUBLISHED, 0o2750, "kt", "kt")
    w.chown(kl.EXEC, "root", "kt-exec")
    if key:
        w.chown(kl.KEY, "root", "root")
        w.chown(kl.ENV, "root", "kt-exec")
        w.chown(kl.INSTALLED, "root", "kt-exec")
    for path, rel in kl.SENDER_FILES:
        w.put(path, 0o644 if rel.endswith(".service") else 0o755, "root", "root", (ROOT / rel).read_bytes())
    w.put(kl.CONF, 0o640, "root", "kt", b'state_dir = "/var/lib/kt/state"\n[pilot]\nsender_state_dir = "/var/lib/kt-exec/state"\n'
                                       b'publish_dir = "/var/lib/kt/state/published"\n')
    ptr_id = "m-test-2" if layout == "remigrated" else "m-test-1"
    w.put(kl.POINTER, 0o640, "root", "kt", json.dumps(dict(authoritative=kl.NEW_DB, id=ptr_id, by="kt-exec-migrate apply", ts=1),
                                                        sort_keys=True).encode())
    if layout in ("migrated", "remigrated"):
        return w
    # kt-exec-migrate rollback
    w.chown(kl.EXEC, "root", "kt")
    if key:
        w.chown(kl.KEY, "kt", "kt")
        w.chown(kl.ENV, "root", "kt")
        w.chown(kl.INSTALLED, "root", "kt")
    w.chmod(kl.STATE, 0o700)
    for path, _ in kl.SENDER_FILES:
        w.remove(path)
    w.put(kl.POINTER, 0o640, "root", "kt", json.dumps(dict(authoritative=kl.OLD_DB, id="r-test-1", by="kt-exec-migrate rollback", ts=2),
                                                        sort_keys=True).encode())
    return w


def check(world) -> tuple[int, str, str]:
    """(exit status, every line, the layout) of the check on this machine."""
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc = kl.main([], world=world)
    out = buf.getvalue()
    layout = re.findall(r"^layout: (\S+)$", out, re.M)
    assert len(layout) == 1 and out.rstrip().endswith(f"layout: {layout[0]}"), out           # exactly one, the last line
    return rc, out, layout[0]


def fails(out: str) -> list[str]:
    return [line[6:] for line in out.splitlines() if line.startswith("FAIL  ")]


def set_answer(world, db, **changes):
    """Change what `kt stage-b-record inspect` reports for one ledger (a marker field, its halt...)."""
    rc, text = world.answers[db]
    d = json.loads(text)
    for k, v in changes.items():
        if k.startswith("marker."):
            d["marker"][k.split(".", 1)[1]] = v
        else:
            d[k] = v
    world.answers[db] = (rc, json.dumps(d))


# ---------------------------------------------------------------------------------------------------- what passes
@pytest.mark.parametrize("layout", ["original", "migrated", "rolled-back", "remigrated"])
def test_each_supported_layout_passes_its_own_check_and_says_which_it_is(tmp_path, layout):
    w = server(tmp_path, layout)
    rc, out, found = check(w)
    assert (rc, fails(out)) == (0, []), out
    assert found == {"remigrated": "migrated"}.get(layout, layout)
    for secret in ("m-test-1", "m-test-2", "r-test-1", "stand-in"):          # no record id, nothing of the key files
        assert secret not in out
    if layout == "rolled-back":                                               # the rollback's halt stays, the owner's to clear
        assert "WARN  the migration's halt is still on the engine user's ledger" in out


def test_a_server_with_no_execution_key_yet_passes_and_says_so(tmp_path):
    for layout in ("original", "migrated"):
        rc, out, found = check(server(tmp_path / layout, layout, key=False))
        assert (rc, found) == (0, layout) and "SKIP  no execution key installed" in out, out


def test_the_owners_migrated_server_passes_where_the_installed_checker_failed_its_four_lines(tmp_path):
    """December 25: 8665c1d's kt-server-check failed exactly these four on the owner's migrated server, because its
    lines were written before the migration existed (6ba5ea3; kt-exec-migrate came with c51782e)."""
    installed = subprocess.run(["git", "-C", str(ROOT), "show", "8665c1d4053392660f0112cbec91abb14de4d019:deploy/bin/kt-server-check"],
                               capture_output=True, text=True)
    if installed.returncode != 0:
        pytest.skip("the installed commit is not in this clone")
    observed = {kl.STATE: "710 kt:kt", kl.EXEC: "750 root:kt-exec", kl.KEY: "600 root:root", kl.ENV: "640 root:kt-exec"}
    old_wants = {kl.STATE: "700 kt:kt", kl.EXEC: "750 root:kt", kl.KEY: "600 kt:kt", kl.ENV: "640 root:kt"}
    for path, want in old_wants.items():
        assert f"mode_is {path} {want}" in installed.stdout, path               # the installed checker's own lines
    rc, out, found = check(server(tmp_path, "migrated"))
    assert (rc, found) == (0, "migrated"), out
    for path, got in observed.items():
        assert f"PASS  {path} {got} (migrated:" in out, path
        assert got != old_wants[path]                                         # what the installed checker failed


# ---------------------------------------------------------------------------------------------------- one negative per path
@pytest.mark.parametrize("layout, path, change, wanted", [
    ("migrated", kl.STATE, ("chmod", 0o700), "710 kt:kt"),
    ("migrated", kl.EXEC, ("chown", "root", "kt"), "750 root:kt-exec"),
    ("migrated", kl.KEY, ("chown", "kt", "kt"), "600 root:root"),
    ("migrated", kl.ENV, ("chown", "root", "kt"), "640 root:kt-exec"),
    ("original", kl.STATE, ("chmod", 0o710), "700 kt:kt"),
    ("original", kl.EXEC, ("chown", "root", "996"), "750 root:kt"),
    ("original", kl.KEY, ("chown", "root", "root"), "600 kt:kt"),
    ("original", kl.ENV, ("chown", "root", "996"), "640 root:kt"),
    ("rolled-back", kl.STATE, ("chmod", 0o710), "700 kt:kt"),
    ("rolled-back", kl.EXEC, ("chown", "root", "kt-exec"), "750 root:kt"),
    ("rolled-back", kl.KEY, ("chown", "root", "root"), "600 kt:kt"),
    ("rolled-back", kl.ENV, ("chown", "root", "kt-exec"), "640 root:kt"),
])
def test_each_path_of_the_other_layout_fails_never_accepted_unconditionally(tmp_path, layout, path, change, wanted):
    """The migrated permission set is wrong on a server that was never migrated (or was rolled back), and the
    original set is wrong on a migrated one: each path is compared with its own layout's table alone."""
    w = server(tmp_path, layout)
    getattr(w, change[0])(path, *change[1:])
    rc, out, found = check(w)
    assert rc == 1 and found == layout, out                                   # the layout is still known; this path is wrong
    bad = [f for f in fails(out) if f.startswith(f"{path} is ")]
    assert len(bad) == 1 and f"the {layout} layout wants {wanted}" in bad[0], out


def test_a_mode_or_owner_that_is_unsafe_in_both_layouts_fails_and_the_access_tests_see_it(tmp_path):
    w = server(tmp_path, "migrated")
    w.chmod(kl.KEY, 0o644)                                                    # world-readable private key
    w.chmod(kl.EXEC, 0o755)
    rc, out, _ = check(w)
    assert rc == 1
    assert any(f.startswith(f"{kl.KEY} is 644 root:root") for f in fails(out))
    for user in ("kt", "kt-exec"):                                            # both could read it now: really tried, as each
        assert any("cannot read the" in f and "key" in f and f"NOT SO (the test as {user} said yes)" in f for f in fails(out)), user
    for user in ("kt-strategy", "kt-deploy"):                                 # /etc/kt (750 root:kt) still keeps these two out
        assert f"PASS  the user {user} cannot read the execution key" in out


# ---------------------------------------------------------------------------------------------------- mixed, missing, unreadable
def _mixed(tmp_path, layout, mutate):
    w = server(tmp_path, layout)
    mutate(w)
    rc, out, found = check(w)
    assert rc == 1 and found == "mixed", out
    assert fails(out)[-1].startswith("layout: mixed: the evidence does not agree on one layout")
    judged = [line for line in out.splitlines()
              if line.startswith("PASS  ") and any(f" ({t}:" in line for t in ("original", "migrated", "rolled-back"))]
    assert judged == [], out                                                  # no permission set accepted
    return out


@pytest.mark.parametrize("case", ["user", "folder", "unit", "wrapper", "marker"])
def test_an_unmigrated_server_with_migration_evidence_is_mixed(tmp_path, case):
    def mutate(w):
        if case == "user":
            w.add_user("kt-exec", groups=("kt", "kt-strategy"), home=kl.SENDER)    # apply stopped after useradd
        elif case == "folder":
            w.mkdir(kl.SENDER, 0o750, "root", "root")
        elif case in ("unit", "wrapper"):
            w.put(kl.UNIT if case == "unit" else kl.EXEC_RUN, 0o755)
        else:                                                                       # the record moved; the pointer is gone
            w.answers[kl.OLD_DB] = server(tmp_path / "m", "migrated").answers[kl.OLD_DB]
    out = _mixed(tmp_path, "original", mutate)
    assert "there is no record pointer" in out


@pytest.mark.parametrize("case, says", [
    ("no-unit", "kt-exec-sender@.service is missing"),
    ("no-pilot-start", "kt-pilot-start is missing"),
    ("no-wrapper", "kt-exec-run is missing"),
    ("no-user", "the user kt-exec does not exist"),
    ("no-sender-marker", "has no marker (.kt-exec-state)"),
    ("no-new-db", "missing or could not be read: lost state"),
    ("new-marker-id", "does not carry the record's marker under the pointer's id"),
    ("new-marker-role", "does not carry the record's marker under the pointer's id"),
    ("new-names-other", "does not name /var/lib/kt/state/prodcheck.db"),
    ("old-not-superseded", "is not marked superseded toward"),
    ("old-other-id", "is not marked superseded toward"),
    ("digests", "record different digests of the superseded ledger"),
    ("halt-cleared", "is not halted by its migration (halt: none)"),
    ("halt-other", "is not halted by its migration (halt: another reason)"),
    ("old-gained-orders", "it changed since"),
    ("no-old-db", "/var/lib/kt/state/prodcheck.db is missing"),
])
def test_a_migrated_server_whose_evidence_disagrees_is_mixed(tmp_path, case, says):
    def mutate(w):
        if case == "no-unit":
            w.remove(kl.UNIT)
        elif case == "no-pilot-start":
            w.remove(kl.PILOT_START)
        elif case == "no-wrapper":
            w.remove(kl.EXEC_RUN)
        elif case == "no-user":
            del w.users["kt-exec"]
        elif case == "no-sender-marker":
            w.remove(kl.SENDER_MARK)
        elif case == "no-new-db":
            w.remove(kl.NEW_DB)
        elif case == "new-marker-id":
            set_answer(w, kl.NEW_DB, **{"marker.id": "m-other"})
        elif case == "new-marker-role":
            set_answer(w, kl.NEW_DB, **{"marker.role": "superseded"})
        elif case == "new-names-other":
            set_answer(w, kl.NEW_DB, **{"marker.superseded": "/var/lib/elsewhere/prodcheck.db"})
        elif case == "old-not-superseded":
            set_answer(w, kl.OLD_DB, **{"marker.role": "authoritative"})
        elif case == "old-other-id":
            set_answer(w, kl.OLD_DB, **{"marker.id": "m-other"})
        elif case == "digests":
            set_answer(w, kl.NEW_DB, **{"marker.superseded_digest": OWNER_DIGEST})
        elif case == "halt-cleared":
            set_answer(w, kl.OLD_DB, halted=None)
        elif case == "halt-other":
            set_answer(w, kl.OLD_DB, halted="an operator's halt")
        elif case == "old-gained-orders":
            set_answer(w, kl.OLD_DB, intents=1)
        else:
            w.remove(kl.OLD_DB)
    out = _mixed(tmp_path, "migrated", mutate)
    assert any(says in f for f in fails(out)), out


@pytest.mark.parametrize("case, says", [
    ("unit-left", "kt-exec-sender@.service is still installed"),
    ("not-reclaimed", "does not carry the rollback's marker"),
    ("new-not-released", "is not marked superseded toward"),
    ("digests", "record different digests of the released ledger"),
])
def test_a_rolled_back_server_whose_evidence_disagrees_is_mixed(tmp_path, case, says):
    def mutate(w):
        if case == "unit-left":
            w.put(kl.UNIT, 0o644)
        elif case == "not-reclaimed":
            set_answer(w, kl.OLD_DB, **{"marker.role": "superseded"})
        elif case == "new-not-released":
            set_answer(w, kl.NEW_DB, **{"marker.role": "authoritative"})
        else:
            set_answer(w, kl.OLD_DB, **{"marker.superseded_digest": OWNER_DIGEST})
    out = _mixed(tmp_path, "rolled-back", mutate)
    assert any(says in f for f in fails(out)), out


@pytest.mark.parametrize("case, says", [
    ("pointer-garbage", "is not what the migration writes"),
    ("pointer-relative", "is not what the migration writes"),
    ("pointer-link", "is not a plain file"),
    ("pointer-elsewhere", "which is neither Stage B ledger: conflicting records"),
    ("inspect-fails", "could not be read as kt (kt stage-b-record inspect: exit 2)"),
    ("inspect-garbage", "did not answer as it should"),
    ("inspect-other-file", "answered for another file"),
    ("not-a-ledger", "cannot be read as a ledger"),
    ("wrong-owner", "could not be read as kt"),
])
def test_evidence_that_cannot_be_read_is_unknown_and_fails(tmp_path, case, says):
    w = server(tmp_path, "migrated")
    if case == "pointer-garbage":
        w.put(kl.POINTER, 0o640, "root", "kt", b"\x00not json")
    elif case == "pointer-relative":
        w.put(kl.POINTER, 0o640, "root", "kt", json.dumps(dict(authoritative="var/lib/kt-exec/state/prodcheck.db", id="m-test-1")).encode())
    elif case == "pointer-link":
        w.put(kl.POINTER, 0o777, kind="l")
    elif case == "pointer-elsewhere":
        w.put(kl.POINTER, 0o640, "root", "kt", json.dumps(dict(authoritative="/var/lib/other/prodcheck.db", id="m-test-1")).encode())
    elif case == "inspect-fails":
        w.answers[kl.OLD_DB] = (2, "")
    elif case == "inspect-garbage":
        w.answers[kl.OLD_DB] = (0, "Traceback (most recent call last):")
    elif case == "inspect-other-file":
        w.answers[kl.OLD_DB] = w.answers[kl.NEW_DB]
    elif case == "not-a-ledger":
        set_answer(w, kl.OLD_DB, ledger=False)
    else:
        w.chown(kl.OLD_DB, "root", "root")                                    # kt can no longer read its own ledger
    rc, out, found = check(w)
    assert rc == 1 and found == "unknown", out
    assert any(says in f for f in fails(out)), out
    assert not [line for line in out.splitlines() if line.startswith("PASS  ")], out    # nothing else is judged


def test_a_check_that_stops_never_passes(tmp_path):
    class Broken(FakeWorld):
        def user(self, name):
            raise RuntimeError("boom")
    w = server(tmp_path, "migrated")
    w.__class__ = Broken
    rc, out, found = check(w)
    assert (rc, found) == (1, "unknown") and "the check stopped (RuntimeError)" in out


# ---------------------------------------------------------------------------------------------------- the layout's own checks
def test_a_stale_installed_wrapper_or_sender_file_fails(tmp_path):
    for path, rel in kl.SENDER_FILES:
        w = server(tmp_path / os.path.basename(path), "migrated")
        k, m, u, g, d = w.nodes[path]
        w.nodes[path] = (k, m, u, g, d + b"\n# an older copy\n")
        rc, out, found = check(w)
        assert (rc, found) == (1, "migrated"), out
        assert fails(out) == [f"{path} differs from the checkout's {rel}: a stale copy. The update's set-up puts the checkout's in "
                              "place (sudo bash /opt/kalshi-trading/deploy/bootstrap.sh); never run the migration again for it"], out


def test_a_sender_file_that_is_a_pipe_or_link_in_the_checkout_is_never_read(tmp_path):
    w = server(tmp_path, "migrated")
    w.put(f"{kl.REPO}/deploy/bin/kt-exec-run", 0o644, "kt-deploy", "kt-deploy", kind="p")     # a FIFO would block a read
    rc, out, _ = check(w)
    assert rc == 1 and any("could not be compared" in f and "not a plain file" in f for f in fails(out))
    assert ("read", f"{kl.REPO}/deploy/bin/kt-exec-run") not in w.calls


@pytest.mark.parametrize("case, says", [
    ("privileged-group", "the migration gives it exactly"),
    ("login-shell", "is not the system user the migration makes"),
    ("kt-in-exec-group", "the group kt-exec has other members (['kt'])"),
    ("no-pilot-lines", "has no [pilot] lines"),
    # Prompt 22: the group the execution key's holders run in, on a server migrated before it existed and not updated
    ("no-key-holders-group", "there is no group kt-sender"),
    ("member-of-key-holders", "the group kt-sender has members (['kt'])"),
])
def test_the_senders_user_its_group_and_the_configuration(tmp_path, case, says):
    w = server(tmp_path, "migrated")
    if case == "no-key-holders-group":
        del w.gids[kl.KEY_HOLDERS]
    elif case == "member-of-key-holders":
        w.users["kt"]["groups"].add(kl.KEY_HOLDERS)
    elif case == "privileged-group":
        w.users["kt-exec"]["groups"].add("sudo")
        w.group("sudo", 27)
    elif case == "login-shell":
        w.users["kt-exec"]["shell"] = "/bin/bash"
    elif case == "kt-in-exec-group":
        w.users["kt"]["groups"].add("kt-exec")
    else:
        w.put(kl.CONF, 0o640, "root", "kt", b'state_dir = "/var/lib/kt/state"\n')
    rc, out, found = check(w)
    assert (rc, found) == (1, "migrated") and any(says in f for f in fails(out)), out
    if case == "kt-in-exec-group":                        # and the boundary tests, run as kt, see what that gives it
        assert any("kt cannot read the execution key's settings: NOT SO" in f for f in fails(out)), out


def test_an_access_test_that_did_not_run_is_never_a_pass(tmp_path):
    w = server(tmp_path, "migrated")
    w.access_error.add(("kt", kl.ENV))
    rc, out, _ = check(w)
    assert rc == 1 and fails(out) == ["the engine's user kt cannot read the execution key's settings: NOT SO (the test as kt did not run)"]


def test_the_access_boundaries_of_each_layout_are_tried_as_each_user(tmp_path):
    tried = {}
    for layout in ("original", "migrated", "rolled-back"):
        w = server(tmp_path / layout, layout)
        rc, out, _ = check(w)
        assert rc == 0, out
        tried[layout] = {(c[1], c[2], c[3]) for c in w.calls if c[0] == "access"}
    assert ("kt", "-x", kl.EXEC) in tried["migrated"] and ("kt-exec", "-r", kl.KEY) in tried["migrated"]
    assert ("kt", "-r", kl.ENV) in tried["migrated"] and ("kt-exec", "-r", kl.STATE) in tried["migrated"]
    assert ("kt", "-r", kl.KEY) in tried["original"] and not any(u == "kt-exec" for u, _, _ in tried["original"])
    assert all(("kt-strategy", "-x", kl.PERMIT_DIR) in t for t in tried.values()) and ("kt-exec", "-w", kl.PERMIT_DIR) in tried["migrated"]
    assert ("kt-exec", "-x", kl.STATE) in tried["rolled-back"] and ("kt-exec", "-r", kl.KEY) in tried["rolled-back"]
    for layout in tried:
        assert {("kt-strategy", "-r", kl.KEY), ("kt-deploy", "-r", kl.KEY)} <= tried[layout]


# ---------------------------------------------------------------------------------------------------- this boot's record of permissions
@pytest.mark.parametrize("layout", ["original", "migrated", "rolled-back"])
@pytest.mark.parametrize("case, says", [
    ("no-folder", ["/run/kt-permit is missing (%s: this boot's own record of the permissions you have given, 2750 kt:kt)"]),
    ("no-file", ["/etc/tmpfiles.d/kt.conf is missing", "/etc/tmpfiles.d/kt.conf could not be compared"]),
    ("open-to-all", ["/run/kt-permit is 2755 kt:kt; the %s layout wants 2750 kt:kt", "the user kt-strategy cannot open this boot's record of permissions: NOT SO",
                     "the user kt-deploy cannot open this boot's record of permissions: NOT SO", "the watcher's user cannot open this boot's record of permissions: NOT SO"]),
    ("another-owner", ["/run/kt-permit is 2750 root:kt; the %s layout wants 2750 kt:kt"]),
    ("a-link", ["/run/kt-permit is a link"]),
    ("older-file", ["/etc/tmpfiles.d/kt.conf differs from the checkout's deploy/systemd/tmpfiles-kt.conf: a stale copy"]),
])
def test_this_boots_record_of_permissions_is_there_in_every_layout_and_closed_to_the_strategy(tmp_path, layout, case, says):
    w = with_watcher(server(tmp_path, layout))
    assert check(w)[0] == 0
    path, _ = kl.PERMIT_FILE
    if case == "no-folder":
        w.remove(kl.PERMIT_DIR)
    elif case == "no-file":
        w.remove(path)
    elif case == "open-to-all":
        w.chmod(kl.PERMIT_DIR, 0o2755)
    elif case == "another-owner":
        w.chown(kl.PERMIT_DIR, "root", "kt")
    elif case == "a-link":
        w.put(kl.PERMIT_DIR, 0o777, "kt", "kt", kind="l")
    else:
        w.put(path, 0o644, "root", "root", b"d /var/lib/kt/permit 2750 kt kt -\n")       # a record on a disk would outlive a restart
    rc, out, found = check(w)
    assert (rc, found) == (1, layout) and len(fails(out)) >= len(says), out
    for want in says:
        assert any((want % layout if "%s" in want else want) in f for f in fails(out)), (want, out)


def test_the_sender_reads_this_boots_record_of_permissions_and_writes_nothing_in_it(tmp_path):
    w = server(tmp_path, "migrated")
    _, out, _ = check(w)
    assert "PASS  the sender's user reads this boot's record of permissions" in out and "PASS  the sender's user cannot write this boot's record of permissions" in out
    w.chmod(kl.PERMIT_DIR, 0o2770)
    rc, out, _ = check(w)
    assert rc == 1 and any("the sender's user cannot write this boot's record of permissions: NOT SO (the test as kt-exec said yes)" in f for f in fails(out)), out
    w.chmod(kl.PERMIT_DIR, 0o2700)
    assert any("the sender's user reads this boot's record of permissions: NOT SO" in f for f in fails(check(w)[1]))


# ---------------------------------------------------------------------------------------------------- the watcher
def with_watcher(w, *, on=False) -> FakeWorld:
    """The watcher as deploy/bootstrap.sh installs it; ON: and the folders its units make."""
    w.add_user(kl.WATCHER)
    for path, rel in kl.WATCHER_FILES:
        w.put(path, 0o644, "root", "root", (ROOT / rel).read_bytes())
        w.put(f"{kl.REPO}/{rel}", 0o644, "kt-deploy", "kt-deploy", (ROOT / rel).read_bytes())
    w.put(f"{kl.REPO}/src/kalshi_trading/watch.py", 0o644, "kt-deploy", "kt-deploy")
    if on:
        for path, want, _ in kl.WATCHER_FOLDERS:
            mode, owner = want.split()
            owner, group = owner.split(":")
            if owner in w.users or owner == "root":
                w.mkdir(path, int(mode, 8), owner, group)
    return w


@pytest.mark.parametrize("layout", ["original", "migrated", "rolled-back"])
def test_the_watcher_passes_in_every_layout_on_or_off_and_a_server_without_it_passes_too(tmp_path, layout):
    w = server(tmp_path, layout)
    rc, out, _ = check(w)
    assert rc == 0 and "SKIP  the watcher is not installed" in out, out
    for on in (False, True):
        rc, out, found = check(with_watcher(server(tmp_path / f"watcher-{on}", layout), on=on))
        assert (rc, fails(out), found) == (0, [], layout), out
        assert "PASS  the watcher's user cannot open the engine's folder: its STOP switch and its ledgers" in out
        assert ("PASS  the watcher's user cannot open the sender's folder" in out) is (layout != "original")
        assert ("PASS  /run/kt-watch-stop 1730 root:kt-watch" in out) is on


@pytest.mark.parametrize("case, says", [
    ("no-user", "the watcher is half installed (its user is missing; 4 of 4 unit files)"),
    ("one-file-missing", "the watcher is half installed (its user exists; 3 of 4 unit files)"),
    ("only-the-user", "the watcher is half installed (its user exists; 0 of 4 unit files)"),
    ("login-shell", "user kt-watch is not as the set-up makes it (shell /bin/bash"),
    ("in-the-engines-group", "user kt-watch is not as the set-up makes it"),
    ("someone-in-its-group", "its group's members ['kt', 'kt-watch']"),
    ("an-edited-unit", "/etc/systemd/system/kt-watch-stop@.service is not root's copy (644 root:root) of the checkout's"),
    ("a-unit-others-may-write", "/etc/systemd/system/kt-watch.service is not root's copy (644 root:root) of the checkout's"),
    ("its-record-open-to-all", "/var/lib/kt-watch is 755 kt-watch:kt-watch; it must be a folder, 700 kt-watch:kt-watch"),
    ("requests-it-owns", "/run/kt-watch-stop is 1730 kt-watch:kt-watch; it must be a folder, 1730 root:kt-watch"),
    ("facts-it-could-write", "/run/kt-watch-facts/kt is 2770 kt:kt-watch; it must be a folder, 2750 kt:kt-watch"),
    ("the-code", "the watcher's user cannot change the code: NOT SO (the test as kt-watch said yes)"),
    ("test-did-not-run", "the watcher's user cannot open the sender's folder: its STOP switch and its ledgers: NOT SO (the test as kt-watch did not run)"),
])
def test_a_watcher_that_is_not_as_installed_fails(tmp_path, case, says):
    w = with_watcher(server(tmp_path, "migrated"), on=True)
    unit, stop = (f"/etc/systemd/system/{n}" for n in ("kt-watch.service", "kt-watch-stop@.service"))
    if case == "no-user":
        del w.users["kt-watch"]
    elif case == "one-file-missing":
        w.remove(unit)
    elif case == "only-the-user":
        for path, _ in kl.WATCHER_FILES:
            w.remove(path)
    elif case == "login-shell":
        w.users["kt-watch"]["shell"] = "/bin/bash"
    elif case == "in-the-engines-group":
        w.users["kt-watch"]["groups"].add("kt")
    elif case == "someone-in-its-group":
        w.users["kt"]["groups"].add("kt-watch")
    elif case == "an-edited-unit":
        w.put(stop, 0o644, data=w.nodes[stop][4] + b"\nExecStart=/bin/rm -f /var/lib/kt/state/STOP\n")
    elif case == "a-unit-others-may-write":
        w.chmod(unit, 0o666)
    elif case == "its-record-open-to-all":
        w.chmod("/var/lib/kt-watch", 0o755)
    elif case == "requests-it-owns":
        w.chown("/run/kt-watch-stop", "kt-watch", "kt-watch")
    elif case == "facts-it-could-write":
        w.chmod("/run/kt-watch-facts/kt", 0o2770)
    elif case == "the-code":
        w.chmod(f"{kl.REPO}/src/kalshi_trading/watch.py", 0o666)
    else:
        w.access_error.add(("kt-watch", kl.SENDER))
    rc, out, found = check(w)
    assert (rc, found) == (1, "migrated") and any(says in f for f in fails(out)), out
    if case == "in-the-engines-group":                    # and the access test sees what that would give it
        assert any("the watcher's user cannot open the engine's folder" in f and "said yes" in f for f in fails(out)), out


def test_the_watchers_files_and_folders_are_the_ones_its_units_and_the_set_up_make():
    setup = (DEPLOY / "bootstrap.sh").read_text()
    units = {path: (ROOT / rel).read_text() for path, rel in kl.WATCHER_FILES}
    assert sorted(p.rsplit("/", 1)[1] for p in units) == sorted(n.name for n in (DEPLOY / "systemd").glob("kt-watch*"))
    for path in units:
        assert path.rsplit("/", 1)[1] in setup
    main, facts = units["/etc/systemd/system/kt-watch.service"], units["/etc/systemd/system/kt-watch-facts@.service"]
    want = {path: w for path, w, _ in kl.WATCHER_FOLDERS}
    assert "StateDirectory=kt-watch\nStateDirectoryMode=0700\n" in main and "User=kt-watch\nGroup=kt-watch\n" in main
    assert want["/var/lib/kt-watch"] == "700 kt-watch:kt-watch"
    assert "install -d -m 1730 -o root -g kt-watch /run/kt-watch-stop\n" in main and want["/run/kt-watch-stop"] == "1730 root:kt-watch"
    assert "install -d -m 2750 -o %i -g kt-watch /run/kt-watch-facts/%i\n" in facts
    for user in ("kt", "kt-exec"):
        assert want[f"/run/kt-watch-facts/{user}"] == f"2750 {user}:kt-watch"


# ---------------------------------------------------------------------------------------------------- read-only
def test_it_only_reads_and_runs_nothing_but_inspect_and_test_as_each_ledgers_own_user(tmp_path):
    w = server(tmp_path, "migrated")
    before = copy.deepcopy(w.nodes), copy.deepcopy(w.users)
    check(w)
    assert (w.nodes, w.users) == before
    kinds = {c[0] for c in w.calls}
    assert kinds <= {"lstat", "read", "access", "run_as"}
    runs = [c for c in w.calls if c[0] == "run_as"]
    assert sorted((c[1], c[2][4]) for c in runs) == [("kt", kl.OLD_DB), ("kt-exec", kl.NEW_DB)]     # never as root
    text = MODULE.read_text()
    for forbidden in ("os.chmod(", "os.chown(", "os.remove(", "os.unlink(", "os.rename(", "os.replace(", "os.mkdir(", "os.makedirs(",
                      "os.rmdir(", "os.symlink(", "os.utime(", "os.truncate(", "shutil", "sqlite3", "import tempfile"):
        assert forbidden not in text, forbidden
    assert re.findall(r"open\(([^)]*)\)", text) == ['path, "rb"']                    # one open, for reading
    assert text.count("subprocess.run(") == 1 and '["sudo", "-n", "-u", user, "-H", *argv]' in text
    commands = re.findall(r"run_as\([^,]+, (\[[^\]]*\])", text)
    assert sorted(commands) == ['["/bin/sh", "-c", \'test "$1" "$2"; echo "ran:$?"\', "sh", flag, path]',
                                '[KT, "stage-b-record", "inspect", "--db", db, "--as", "other"]'], commands


def test_the_real_world_runs_only_read_only_commands_as_the_named_user():
    """World.run_as and World.access, with subprocess.run caught: sudo -n -u USER, from /, a plain environment."""
    seen = []

    def fake_run(argv, **kw):
        seen.append((argv, kw))
        return types.SimpleNamespace(returncode=0, stdout="ran:1\n")
    real = kl.subprocess.run
    kl.subprocess.run = fake_run
    try:
        assert kl.World().access("kt", "-r", kl.KEY) == "no"
    finally:
        kl.subprocess.run = real
    argv, kw = seen[0]
    assert argv[:6] == ["sudo", "-n", "-u", "kt", "-H", "/bin/sh"] and argv[-2:] == ["-r", kl.KEY]
    assert kw["cwd"] == "/" and kw["env"] == {"PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "LANG": "C.UTF-8"}


def test_it_runs_on_the_systems_python_alone_and_refuses_arguments_and_non_root():
    r = subprocess.run([sys.executable, "-I", "-B", str(MODULE), "--fix"], capture_output=True, text=True)
    assert r.returncode == 2 and r.stdout.startswith("usage:") and r.stderr == ""
    imports = set(re.findall(r"^\s*(?:import|from) (\w+)", MODULE.read_text(), re.M))
    assert imports <= {"grp", "json", "os", "pwd", "stat", "subprocess", "sys", "tomllib"}, imports
    nonroot = FakeWorld()
    nonroot.is_root = lambda: False
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        assert kl.main([], world=nonroot) == 2
    assert "run it as root" in buf.getvalue()


# ---------------------------------------------------------------------------------------------------- one source of truth
def test_the_tombstone_and_the_halt_walk_are_the_engines():
    from kalshi_trading import stage_b_record as sbr
    assert kl.TOMBSTONE == sbr.TOMBSTONE
    first = dict(role="superseded", id="m1", authoritative=kl.NEW_DB)
    chain = dict(role="superseded", id="m2", authoritative=kl.NEW_DB, previous=dict(role="authoritative", id="r1", previous=first))
    halt = sbr.TOMBSTONE.format(id="m1", where=kl.NEW_DB)
    for mk in (first, chain, dict(role="authoritative", id="r1", previous=first), None):
        assert kl.own_tombstone(halt, mk) == sbr._own_tombstone(halt, mk)
    assert not kl.own_tombstone("another halt", chain)


def _dry(tmp_path, action):
    """kt-exec-migrate in a dry root (tests/test_exec_migrate.py): what it sets, as {path: (mode, owner:group)}."""
    tm = load(ROOT / "tests" / "test_exec_migrate.py", "test_exec_migrate_helpers")
    root = tmp_path / "root"
    tm.server(root)
    r = tm.migrate(root, "apply")
    assert r.returncode == 0, r.stderr
    if action == "rollback":
        (root / ".would-run").unlink()
        r = tm.migrate(root, "rollback")
        assert r.returncode == 0, r.stderr
    owners = {}
    for line in tm.would_run(root):
        if line.startswith("chown "):
            _, who, path = line.split(" ", 2)
            owners[path.removesuffix(".new")] = who                         # the pointer is written as .new, then moved
    out = {}
    for path, who in owners.items():
        p = root / path.lstrip("/")
        if p.exists():
            out[path] = (format(stat.S_IMODE(os.stat(p).st_mode), "o"), who)
    return out


@pytest.mark.parametrize("action, table", [("apply", "migrated"), ("rollback", "rolled-back")])
def test_the_tables_are_what_the_migration_itself_sets(tmp_path, action, table):
    """The migrated and rolled-back tables against kt-exec-migrate's own apply and rollback (a dry root), and the
    migrated one against its `check` too: the checker reuses the migration's rules, never a second guess at them."""
    set_by = _dry(tmp_path, action)
    rows = {path: (mode, f"{owner}:{group}") for path, mode, owner, group, _, _ in kl.TABLES[table]}
    compared = 0
    for path, got in set_by.items():
        if path in rows:
            assert rows[path] == got, (path, rows[path], got)
            compared += 1
    assert compared >= (8 if table == "migrated" else 4), set_by
    if table == "migrated":
        text = (DEPLOY / "admin" / "kt-exec-migrate").read_text()
        names = dict(re.findall(r'^([A-Z_]+)=(\S+)$', text, re.M))

        def path_of(expr):
            for _ in range(3):
                expr = re.sub(r"\$([A-Z_]+)", lambda m: names[m.group(1)], expr)
            return expr
        expected = re.findall(r'expect "([^"]+)" "(\d+) ([a-z-]+:[a-z-]+)"', text)
        assert len(expected) == 6
        for expr, mode, who in expected:
            assert rows[path_of(expr)] == (mode, who), expr


def test_the_original_table_is_what_the_bootstrap_and_the_key_tool_set(tmp_path):
    text = (DEPLOY / "bootstrap.sh").read_text()
    rows = {path: (mode, f"{owner}:{group}") for path, mode, owner, group, _, _ in kl.ORIGINAL}
    assert "mkd 0700 kt:kt /var/lib/kt/state" in text and rows[kl.STATE] == ("700", "kt:kt")
    assert "mkd 0750 root:kt /etc/kt/exec" in text and rows[kl.EXEC] == ("750", "root:kt")
    assert "mkd 0710 kt:kt /var/lib/kt/state" in text                         # and on a migrated server, the migrated mode
    path, rel = kl.PERMIT_FILE                                                # and what is the same in every layout
    same = {p: (mode, f"{owner}:{group}") for p, mode, owner, group, _, _ in kl.EVERY_LAYOUT}
    assert f'put 0644 root:root "$SRC/{rel}" {path}' in text and same[path] == ("644", "root:root")
    made = [line.split() for line in (ROOT / rel).read_text().splitlines() if line.strip() and not line.startswith("#")]
    assert made == [["d", kl.PERMIT_DIR, "2750", "kt", "kt", "-"]] and same[kl.PERMIT_DIR] == ("2750", "kt:kt")
    kx = load(DEPLOY / "admin" / "kt_exec_key.py", "kt_exec_key_for_layout")
    for exists, table in ((False, kl.ORIGINAL), (True, kl.MIGRATED)):
        who = kx.owners(types.SimpleNamespace(user_exists=lambda name, e=exists: e))
        t = {path: f"{owner}:{group}" for path, _, owner, group, _, _ in table}
        assert t[kl.KEY] == t[kl.PENDING] == ":".join(who["key"])
        assert t[kl.ENV] == t[kl.INSTALLED] == t[kl.PENDING_PUB] == ":".join(who["shared"])
    tool = (DEPLOY / "admin" / "kt_exec_key.py").read_text()
    for call in ('write_new(world, p.pending, pem, 0o600, who["key"])', 'write_new(world, p.pending_pub, public_pem(key).encode(), 0o640, who["shared"])',
                 "0o640, owners(world)[\"shared\"])"):
        assert call in tool, call


def test_the_sender_files_are_the_ones_the_migration_installs():
    text = (DEPLOY / "admin" / "kt-exec-migrate").read_text()
    for path, rel in kl.SENDER_FILES:
        name = {kl.UNIT: '"$UNIT"', kl.PILOT_START: '"$SBIN/kt-pilot-start"', kl.EXEC_RUN: '"$SBIN/kt-exec-run"'}[path]
        assert f'"$SRC/{rel}" {name}' in text, rel
    for name in ("UNIT=/etc/systemd/system/kt-exec-sender@.service", "SBIN=/usr/local/sbin", "POINTER=/etc/kt/stage-b-record",
                 "STATE=/var/lib/kt/state", "SENDER=/var/lib/kt-exec", "EXEC=/etc/kt/exec"):
        assert name in text, name
