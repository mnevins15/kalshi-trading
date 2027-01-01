"""kt_layout: READ-ONLY. Which supported layout this server is in, from evidence that must agree, and whether every
owner, mode, installed file and access boundary is the one that layout requires.

Run by kt-server-check as root, from root's own copy (/usr/local/lib/kt-admin/kt_layout.py, put there by
deploy/bootstrap.sh; never from the code folder, which another user owns), with the system's Python and an empty
environment:

    /usr/bin/env -i PATH=/usr/sbin:/usr/bin:/sbin:/bin LANG=C.UTF-8 /usr/bin/python3 -I -B /usr/local/lib/kt-admin/kt_layout.py

The supported layouts (docs/EXECUTION_KEY.md sections 9 and 10):

  original      deploy/bootstrap.sh and kt-exec-key, never migrated: no record pointer, no user kt-exec, no sender
  migrated      `kt-exec-migrate apply` finished: the pointer and both ledgers' markers make the sender's ledger
                Stage B's record; the execution key is root's, its settings kt-exec's
  rolled-back   `kt-exec-migrate rollback` finished: the pointer and both markers make the engine user's ledger the
                record again; every mode as before apply; the user kt-exec and its folder left in place

The record pointer says which ledger is Stage B's record. Every other piece of evidence (the user kt-exec, the
sender's folder, the three files the migration installs, both ledgers' markers and the superseded ledger's halt) must
agree with it. When it does not, the layout is "mixed" and no permission set is accepted: each disagreement is a FAIL.
Evidence that cannot be read makes it "unknown". Only for an agreed layout are owners and modes compared, with that
layout's table alone, and the access boundaries tried for real, as each user (sudo -u ... test).

It changes nothing: it creates, repairs, moves and removes no file, clears no halt and runs no migration step. Root
never opens a ledger (SQLite could leave root-owned side files beside it): each is read by its own user with
`kt stage-b-record inspect`, as kt-exec-migrate does. It prints no secret, key id, account detail or record id.

Output: one line per check (PASS, FAIL, WARN, SKIP), then `layout: <name>`. Exit 0 when nothing FAILED, 1 when
something did, 2 when it could not run at all.
"""
import grp
import json
import os
import pwd
import stat
import subprocess
import sys

REPO = "/opt/kalshi-trading"
KT = f"{REPO}/.venv/bin/kt"
CONF = "/etc/kt/local.toml"
STATE = "/var/lib/kt/state"
PUBLISHED = f"{STATE}/published"
SENDER = "/var/lib/kt-exec"
SENDER_STATE = f"{SENDER}/state"
SENDER_MARK = f"{SENDER_STATE}/.kt-exec-state"
EXEC = "/etc/kt/exec"
KEY = f"{EXEC}/kalshi-exec.key"
ENV = f"{EXEC}/env"
INSTALLED = f"{EXEC}/installed.json"
PENDING = f"{EXEC}/pending.key"
PENDING_PUB = f"{EXEC}/pending.pub"
POINTER = "/etc/kt/stage-b-record"
OLD_DB = f"{STATE}/prodcheck.db"
NEW_DB = f"{SENDER_STATE}/prodcheck.db"
UNIT = "/etc/systemd/system/kt-exec-sender@.service"
PILOT_START = "/usr/local/sbin/kt-pilot-start"
EXEC_RUN = "/usr/local/sbin/kt-exec-run"
# What kt-exec-migrate apply installs (and rollback removes), and the file of the checkout each must be identical to.
SENDER_FILES = ((UNIT, "deploy/systemd/kt-exec-sender@.service"),
                (PILOT_START, "deploy/bin/kt-pilot-start"),
                (EXEC_RUN, "deploy/bin/kt-exec-run"))
# The halt kt-exec-migrate writes on the ledger it supersedes (kalshi_trading.stage_b_record.TOMBSTONE: a test keeps
# the two the same; this file runs without the engine's code).
TOMBSTONE = "superseded by kt-exec-migrate {id}: Stage B's record is {where}; this ledger is kept as a record"
SENDER_GROUPS = {"kt-exec", "kt", "kt-strategy"}     # kt-exec-migrate: useradd --user-group; usermod -a -G kt,kt-strategy
# The group the execution key's holders run in (the sender's unit and kt-exec-run's signing commands), with no member:
# kt-exec-migrate apply makes it, and the update's set-up on a server migrated before it existed (Prompt 22).
KEY_HOLDERS = "kt-sender"
LAYOUTS = ("original", "migrated", "rolled-back")
# The independent watcher (docs/RUNBOOK.md), the same in every layout: its user and unit files, which deploy/bootstrap.sh
# puts there, and the folders that exist once the owner has turned it on.
WATCHER = "kt-watch"
WATCHER_FILES = tuple((f"/etc/systemd/system/{n}", f"deploy/systemd/{n}") for n in
                      ("kt-watch.service", "kt-watch-facts@.service", "kt-watch-stop@.path", "kt-watch-stop@.service"))
WATCHER_FOLDERS = [
    ("/var/lib/kt-watch", "700 kt-watch:kt-watch", "its own record"),
    ("/run/kt-watch-stop", "1730 root:kt-watch", "where it asks for a STOP"),
    ("/run/kt-watch-facts/kt", "2750 kt:kt-watch", "the facts of the engine's user, which it can only read"),
    ("/run/kt-watch-facts/kt-exec", "2750 kt-exec:kt-watch", "the facts of the sender's user, which it can only read"),
]
# This boot's own record of the permissions the owner has given (docs/RUNBOOK.md, "Permissions"), the same in every layout:
# deploy/bootstrap.sh installs the file, and systemd makes the folder from it at every boot.
PERMIT_DIR = "/run/kt-permit"
PERMIT_FILE = ("/etc/tmpfiles.d/kt.conf", "deploy/systemd/tmpfiles-kt.conf")

# (path, mode, owner, group, must exist, what it is for), by layout. Each row is what the script named last wrote:
# a test compares these tables with deploy/bootstrap.sh, deploy/admin/kt-exec-migrate and kt_exec_key.owners().
ORIGINAL = [
    (STATE, "700", "kt", "kt", True, "the engine's ledgers and STOP switch, private to kt"),
    (EXEC, "750", "root", "kt", True, "the execution key's folder, readable by the engine's user kt"),
    (KEY, "600", "kt", "kt", False, "the execution key, the engine user's alone (before the migration)"),
    (PENDING, "600", "kt", "kt", False, "a half-made execution key (kt-exec-key new)"),
    (ENV, "640", "root", "kt", False, "the execution key's settings, readable by kt"),
    (INSTALLED, "640", "root", "kt", False, "the execution key's public record"),
    (PENDING_PUB, "640", "root", "kt", False, "a half-made key's public half"),
]
MIGRATED = [
    (STATE, "710", "kt", "kt", True, "the feed owner's folder: kt-exec may look up its STOP by name, never list it"),
    (PUBLISHED, "2750", "kt", "kt", True, "the feed owner's evidence for the sender"),
    (SENDER, "750", "kt-exec", "kt-exec", True, "the isolated sender's home"),
    (SENDER_STATE, "700", "kt-exec", "kt-exec", True, "the sender's ledgers (Stage B's record) and its STOP switch"),
    (EXEC, "750", "root", "kt-exec", True, "the execution key's folder: kt cannot even open it"),
    (KEY, "600", "root", "root", False, "the execution key, root's alone (systemd hands a copy to the sender's unit)"),
    (PENDING, "600", "root", "root", False, "a half-made execution key (kt-exec-key new)"),
    (ENV, "640", "root", "kt-exec", False, "the execution key's settings, readable by kt-exec"),
    (INSTALLED, "640", "root", "kt-exec", False, "the execution key's public record"),
    (PENDING_PUB, "640", "root", "kt-exec", False, "a half-made key's public half"),
    (POINTER, "640", "root", "kt", True, "the record pointer"),
    (UNIT, "644", "root", "root", True, "the sender's unit"),
    (PILOT_START, "755", "root", "root", True, "the pilot's start command"),
    (EXEC_RUN, "755", "root", "root", True, "the sender's command wrapper"),
]
ROLLED_BACK = ORIGINAL + [
    (POINTER, "640", "root", "kt", True, "the record pointer (rollback points it back)"),
    (PUBLISHED, "2750", "kt", "kt", False, "left in place by the rollback"),
    (SENDER, "750", "kt-exec", "kt-exec", False, "left in place by the rollback (its ledgers are records)"),
    (SENDER_STATE, "700", "kt-exec", "kt-exec", False, "left in place by the rollback"),
]
TABLES = {"original": ORIGINAL, "migrated": MIGRATED, "rolled-back": ROLLED_BACK}
EVERY_LAYOUT = [
    (PERMIT_FILE[0], "644", "root", "root", True, "what makes this boot's record of permissions at every boot"),
    (PERMIT_DIR, "2750", "kt", "kt", True, "this boot's own record of the permissions you have given"),
]


class Unreadable(Exception):
    """A piece of evidence could not be read: nothing is assumed about it."""


class World:
    """This machine, read-only. Tests stand in their own."""

    def is_root(self) -> bool:
        return os.geteuid() == 0

    def lstat(self, path: str):
        """os.lstat, or None when nothing is there. Anything else (a folder root cannot search) is Unreadable."""
        try:
            return os.lstat(path)
        except FileNotFoundError:
            return None
        except OSError as e:
            raise Unreadable(f"{path} cannot be looked at ({type(e).__name__})") from None

    def names(self, st) -> tuple[str, str]:
        try:
            user = pwd.getpwuid(st.st_uid).pw_name
        except KeyError:
            user = str(st.st_uid)
        try:
            group = grp.getgrgid(st.st_gid).gr_name
        except KeyError:
            group = str(st.st_gid)
        return user, group

    def read(self, path: str, limit: int = 1 << 20) -> bytes:
        try:
            with open(path, "rb") as fh:            # read only: never created, never written
                data = fh.read(limit + 1)
        except OSError as e:
            raise Unreadable(f"{path} cannot be read ({type(e).__name__})") from None
        if len(data) > limit:
            raise Unreadable(f"{path} is larger than any file it should be")
        return data

    def user(self, name: str) -> dict | None:
        try:
            p = pwd.getpwnam(name)
        except KeyError:
            return None
        try:
            primary = grp.getgrgid(p.pw_gid).gr_name
        except KeyError:
            primary = str(p.pw_gid)
        groups = set()
        for gid in os.getgrouplist(name, p.pw_gid):
            try:
                groups.add(grp.getgrgid(gid).gr_name)
            except KeyError:
                groups.add(str(gid))
        return dict(uid=p.pw_uid, home=p.pw_dir, shell=p.pw_shell, primary=primary, groups=groups)

    def members(self, group: str) -> set[str] | None:
        """Every user whose primary or supplementary group this is (None when there is no such group)."""
        try:
            g = grp.getgrnam(group)
        except KeyError:
            return None
        return set(g.gr_mem) | {p.pw_name for p in pwd.getpwall() if p.pw_gid == g.gr_gid}

    def run_as(self, user: str, argv: list[str]) -> tuple[int, str]:
        """A read-only command as `user` (never as root), from / with a plain environment: (exit status, stdout)."""
        try:
            r = subprocess.run(["sudo", "-n", "-u", user, "-H", *argv], cwd="/", capture_output=True, text=True,
                               timeout=120, env={"PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "LANG": "C.UTF-8"})
        except (OSError, subprocess.TimeoutExpired) as e:
            return 255, f"{type(e).__name__}"
        return r.returncode, r.stdout

    def access(self, user: str, flag: str, path: str) -> str:
        """Can `user` do it (`test -r|-w|-x PATH`, run as that user)? "yes", "no", or "error" when the test did not
        run: an answer that is not "ran:0" or "ran:1" is never taken for either."""
        rc, out = self.run_as(user, ["/bin/sh", "-c", 'test "$1" "$2"; echo "ran:$?"', "sh", flag, path])
        return {"ran:0": "yes", "ran:1": "no"}.get(out.strip(), "error") if rc == 0 else "error"


class Report:
    def __init__(self):
        self.lines: list[str] = []
        self.failed = 0

    def ok(self, text: str) -> None:
        self.lines.append(f"PASS  {text}")

    def bad(self, text: str) -> None:
        self.lines.append(f"FAIL  {text}")
        self.failed += 1

    def warn(self, text: str) -> None:
        self.lines.append(f"WARN  {text}")

    def skip(self, text: str) -> None:
        self.lines.append(f"SKIP  {text}")

    def check(self, cond: bool, good: str, bad: str) -> bool:
        (self.ok if cond else self.bad)(good if cond else bad)
        return cond


def _mode(st) -> str:
    return format(stat.S_IMODE(st.st_mode), "o")       # as `stat -c %a` prints it: 710, 2750


def _exists(world: World, path: str) -> bool:
    return world.lstat(path) is not None


def regular(world: World, path: str) -> str:
    """The path, when it is a plain file (not a link, a pipe or a device): only those are read."""
    st = world.lstat(path)
    if st is None or not stat.S_ISREG(st.st_mode):
        raise Unreadable(f"{path} is {'missing' if st is None else 'not a plain file'}")
    return path


def observed(world: World) -> str:
    """The owners and modes of the paths the two permission sets differ on, as they are (for the owner's review)."""
    out = []
    for path in (STATE, EXEC, KEY, ENV):
        try:
            st = world.lstat(path)
        except Unreadable:
            st = "unreadable"
        if st is None or st == "unreadable":
            out.append(f"{path} {st or 'absent'}")
        else:
            user, group = world.names(st)
            out.append(f"{path} {_mode(st)} {user}:{group}")
    return "; ".join(out)


def _real(path) -> str:
    return os.path.normpath(str(path)) if isinstance(path, str) else ""


# ---------------------------------------------------------------------------------------------------- the evidence
def read_pointer(world: World) -> dict | None:
    """The record pointer as kt-exec-migrate writes it, or None when there is none. Anything else is Unreadable: a
    pointer that cannot be read never counts as absent (kalshi_trading.stage_b_record.read_pointer, the same rule)."""
    st = world.lstat(POINTER)
    if st is None:
        return None
    if not stat.S_ISREG(st.st_mode):
        raise Unreadable(f"the record pointer {POINTER} is not a plain file")
    try:
        ptr = json.loads(world.read(POINTER, 4096).decode())
    except (ValueError, UnicodeDecodeError):
        raise Unreadable(f"the record pointer {POINTER} is not what the migration writes") from None
    if (not isinstance(ptr, dict) or not isinstance(ptr.get("authoritative"), str) or not ptr["authoritative"].startswith("/")
            or not isinstance(ptr.get("id"), str) or not ptr["id"]):
        raise Unreadable(f"the record pointer {POINTER} is not what the migration writes")
    return ptr


def inspect(world: World, user: str, db: str) -> dict:
    """What a Stage B ledger holds, read by its own user (`kt stage-b-record inspect`, which only reads). Unreadable
    when the command does not answer, when its answer is not what it prints, or when the file is not a ledger."""
    rc, out = world.run_as(user, [KT, "stage-b-record", "inspect", "--db", db, "--as", "other"])
    if rc not in (0, 3):                     # 3: it found something that would keep a migration from moving the record
        raise Unreadable(f"{db} could not be read as {user} (kt stage-b-record inspect: exit {rc})")
    try:
        s = json.loads(out.strip().splitlines()[-1])
    except (ValueError, IndexError):
        raise Unreadable(f"{db}: kt stage-b-record inspect, as {user}, did not answer as it should") from None
    if not isinstance(s, dict) or s.get("path") != db:
        raise Unreadable(f"{db}: kt stage-b-record inspect, as {user}, answered for another file")
    if s.get("exists") and (not s.get("readable") or not s.get("ledger")):
        raise Unreadable(f"{db} cannot be read as a ledger as {user} ({s.get('error', 'not a ledger')})")
    return s


def own_tombstone(halt, mk) -> bool:
    """Is this halt the one a migration wrote when it superseded this ledger (this marker or an earlier one)? The same
    walk as kalshi_trading.stage_b_record._own_tombstone: a migration after a rollback keeps the first halt."""
    while halt and isinstance(mk, dict):
        if mk.get("role") == "superseded" and halt == TOMBSTONE.format(id=mk.get("id"), where=mk.get("authoritative")):
            return True
        mk = mk.get("previous")
    return False


def evidence(world: World) -> dict:
    """Everything the layout is decided from. Raises Unreadable."""
    ev = dict(pointer=read_pointer(world), user=world.user("kt-exec"), sender=_exists(world, SENDER),
              sender_mark=_exists(world, SENDER_MARK), files={p: _exists(world, p) for p, _ in SENDER_FILES},
              old_db=_exists(world, OLD_DB), new_db=_exists(world, NEW_DB))
    ev["old"] = inspect(world, "kt", OLD_DB) if ev["old_db"] else None
    ev["new"] = inspect(world, "kt-exec", NEW_DB) if ev["new_db"] and ev["user"] else None
    return ev


# ---------------------------------------------------------------------------------------------------- the decision
def decide(world: World, rep: Report) -> tuple[str, dict | None]:
    """(layout, evidence). Each piece of evidence that disagrees with the record pointer is a FAIL, and the layout is
    then "mixed": neither permission set is accepted. Evidence that cannot be read: "unknown"."""
    try:
        ev = evidence(world)
    except Unreadable as e:
        rep.bad(f"layout: {e}: nothing is assumed about the layout")
        return "unknown", None
    ptr, n0 = ev["pointer"], rep.failed
    if ptr is None:
        layout = "original"
        rep.check(ev["user"] is None, "no user kt-exec (never migrated)",
                  "the user kt-exec exists but there is no record pointer: a migration that did not finish, or a "
                  "pointer that was removed (owner review: docs/EXECUTION_KEY.md section 10)")
        rep.check(not ev["sender"], f"no {SENDER} (never migrated)",
                  f"{SENDER} exists but there is no record pointer (owner review: docs/EXECUTION_KEY.md section 10)")
        for path, _ in SENDER_FILES:
            rep.check(not ev["files"][path], f"no {path} (installed only by the migration)",
                      f"{path} exists but there is no record pointer: the migration's file without its record")
        mk = (ev["old"] or {}).get("marker")
        rep.check(mk is None, "the engine user's Stage B ledger carries no migration marker",
                  f"{OLD_DB} carries a migration marker ({(mk or {}).get('role')}) but there is no record pointer: "
                  "lost state (owner review: docs/EXECUTION_KEY.md section 10)")
    elif _real(ptr["authoritative"]) == NEW_DB:
        layout = "migrated"
        rep.check(ev["user"] is not None, "the user kt-exec exists", "the record pointer names the sender's ledger "
                  "but the user kt-exec does not exist")
        rep.check(ev["sender_mark"], f"{SENDER_STATE} carries its marker (.kt-exec-state)",
                  f"{SENDER_STATE} is missing or has no marker (.kt-exec-state)")
        for path, _ in SENDER_FILES:
            rep.check(ev["files"][path], f"{path} is installed", f"{path} is missing (the migration installs it)")
        _migrated_records(ev, rep)
    elif _real(ptr["authoritative"]) == OLD_DB:
        layout = "rolled-back"
        for path, _ in SENDER_FILES:
            rep.check(not ev["files"][path], f"no {path} (the rollback removed it)",
                      f"{path} is still installed but the record pointer names the engine user's ledger")
        _rolled_back_records(ev, rep)
    else:
        rep.bad(f"the record pointer names {ptr['authoritative']}, which is neither Stage B ledger: conflicting records")
        return "unknown", ev
    if rep.failed > n0:
        rep.bad(f"layout: mixed: the evidence does not agree on one layout (the pointer says {layout}); no permission "
                "set is accepted until it does. Nothing was changed. Owner review: docs/EXECUTION_KEY.md section 10. "
                f"As found: {observed(world)}")
        return "mixed", ev
    return layout, ev


def _migrated_records(ev: dict, rep: Report) -> None:
    ptr, new, old = ev["pointer"], ev["new"], ev["old"]
    if not rep.check(bool(new and new.get("exists")), f"{NEW_DB} exists and is read by kt-exec",
                     f"the record pointer names {NEW_DB} but it is missing or could not be read: lost state"):
        return
    nm = new.get("marker") or {}
    rep.check(nm.get("role") == "authoritative" and nm.get("id") == ptr["id"],
              "the sender's ledger is Stage B's record, under the pointer's id",
              f"{NEW_DB} does not carry the record's marker under the pointer's id (it carries "
              f"{nm.get('role', 'none')}): an earlier copy, or a migration that did not finish")
    rep.check(_real(nm.get("superseded")) == OLD_DB, "  its marker names the engine user's ledger as the one it took over from",
              f"{NEW_DB}'s marker does not name {OLD_DB} as the ledger it took over from")
    if not rep.check(bool(old and old.get("exists")), f"{OLD_DB} exists (kept as a record, read by kt)",
                     f"{OLD_DB} is missing: the migration keeps it, halted, so that an old binary never starts a fresh one"):
        return
    om = old.get("marker") or {}
    rep.check(om.get("role") == "superseded" and om.get("id") == ptr["id"] and _real(om.get("authoritative")) == NEW_DB,
              "the engine user's ledger is superseded toward the sender's, under the same id",
              f"{OLD_DB} is not marked superseded toward {NEW_DB} under the pointer's id (it carries "
              f"{om.get('role', 'none')}): conflicting records")
    rep.check(bool(om.get("digest")) and nm.get("superseded_digest") == om.get("digest"),
              "  both markers record the same digest of the superseded ledger",
              "the two markers record different digests of the superseded ledger: conflicting records")
    rep.check(own_tombstone(old.get("halted"), om), "  it is halted by its migration (an old binary obeys that halt)",
              f"{OLD_DB} is not halted by its migration (halt: {'another reason' if old.get('halted') else 'none'}): "
              "an old binary could take a Stage B order there")
    was = (om.get("summary") or {}).get("intents")
    rep.check(old.get("intents") == was, "  it holds the same orders as when it was superseded",
              f"{OLD_DB} holds {old.get('intents')} order(s), {was} when it was superseded: it changed since")


def _rolled_back_records(ev: dict, rep: Report) -> None:
    ptr, new, old = ev["pointer"], ev["new"], ev["old"]
    if not rep.check(bool(old and old.get("exists")), f"{OLD_DB} exists and is read by kt",
                     f"the record pointer names {OLD_DB} but it is missing or could not be read: lost state"):
        return
    om = old.get("marker") or {}
    rep.check(om.get("role") == "authoritative" and om.get("id") == ptr["id"] and _real(om.get("superseded")) == NEW_DB
              and (om.get("previous") or {}).get("role") == "superseded",
              "the engine user's ledger is Stage B's record again, under the pointer's id (rollback)",
              f"{OLD_DB} does not carry the rollback's marker under the pointer's id (it carries "
              f"{om.get('role', 'none')}): a rollback that did not finish, or conflicting records")
    if ev["new_db"]:
        if not rep.check(new is not None, f"{NEW_DB} is read by kt-exec",
                         f"{NEW_DB} exists but the user kt-exec does not: owner review"):
            return
        nm = new.get("marker") or {}
        rep.check(nm.get("role") == "superseded" and nm.get("id") == ptr["id"] and _real(nm.get("authoritative")) == OLD_DB,
                  "  the sender's ledger is superseded toward it, under the same id",
                  f"{NEW_DB} is not marked superseded toward {OLD_DB} under the pointer's id: conflicting records")
        rep.check(om.get("superseded_digest") == nm.get("digest"), "  both markers record the same digest of the released ledger",
                  "the two markers record different digests of the released ledger: conflicting records")
    else:
        rep.check(om.get("superseded_digest") == "none", f"  {NEW_DB} never existed, as the rollback recorded",
                  f"{NEW_DB} is missing but the rollback recorded one: lost state")
    if old.get("halted") and own_tombstone(old.get("halted"), om):
        rep.warn("the migration's halt is still on the engine user's ledger: clearing it is yours, after a look "
                 "(kt status; kt clear-halt)")


# ---------------------------------------------------------------------------------------------------- the layout's own
def compare(world: World, rep: Report, layout: str) -> None:
    """Owners and modes, with this layout's table and no other (and the two paths that are the same in every layout)."""
    for path, mode, owner, group, required, what in TABLES[layout] + EVERY_LAYOUT:
        st = world.lstat(path)
        want = f"{mode} {owner}:{group}"
        if st is None:
            if required:
                rep.bad(f"{path} is missing ({layout}: {what}, {want})")
            continue
        if stat.S_ISLNK(st.st_mode):
            rep.bad(f"{path} is a link ({layout} wants the {what} itself, {want})")
            continue
        user, grp_ = world.names(st)
        got = f"{_mode(st)} {user}:{grp_}"
        rep.check(got == want, f"{path} {got} ({layout}: {what})", f"{path} is {got}; the {layout} layout wants {want} ({what})")
    if not _exists(world, KEY):
        rep.skip("no execution key installed (sudo kt-exec-key, only before Stage B)")


def same_as_checkout(world: World, rep: Report, files=SENDER_FILES) -> None:
    """Installed files (the migration's three, by default) against this checkout's: a stale copy, left from older code, fails."""
    for path, rel in files:
        src = f"{REPO}/{rel}"
        try:
            same = world.read(regular(world, path)) == world.read(regular(world, src))
        except Unreadable as e:
            rep.bad(f"{path} could not be compared with the checkout's {rel}: {e}")
            continue
        rep.check(same, f"{path} is the checkout's own {rel}",
                  f"{path} differs from the checkout's {rel}: a stale copy. The update's set-up puts the checkout's in "
                  "place (sudo bash /opt/kalshi-trading/deploy/bootstrap.sh); never run the migration again for it")


def sender_user(world: World, rep: Report) -> None:
    u = world.user("kt-exec")
    if u is None:
        return
    rep.check(u["shell"] == "/usr/sbin/nologin" and 0 < u["uid"] < 1000 and u["home"] == SENDER and u["primary"] == "kt-exec",
              "user kt-exec is a system user that cannot log in (home /var/lib/kt-exec, its own group)",
              f"user kt-exec is not the system user the migration makes (shell {u['shell']}, home {u['home']}, "
              f"group {u['primary']})")
    rep.check(u["groups"] == SENDER_GROUPS, "user kt-exec is in exactly its own group, kt and kt-strategy (no privileged group)",
              f"user kt-exec is in groups {sorted(u['groups'])}; the migration gives it exactly {sorted(SENDER_GROUPS)}")
    m = world.members("kt-exec")
    rep.check(m == {"kt-exec"}, "no other user is in the group kt-exec",
              f"the group kt-exec has other members ({sorted((m or set()) - {'kt-exec'})}): they could read the "
              "execution key's settings")


def key_holders(world: World, rep: Report, layout: str) -> None:
    """The group kt-sender: required on a migrated server (the sender's unit and kt-exec-run's signing commands run in
    it, and start nowhere without it), and never with a member, whatever the layout: a member could take it as its
    group (newgrp, sg), and only the processes that hold the execution key may have it."""
    m = world.members(KEY_HOLDERS)
    if layout == "migrated" and not rep.check(
            m is not None, "the group kt-sender exists (the processes that hold the execution key run in it)",
            "there is no group kt-sender: the sender's unit and kt-exec-run's signing commands cannot start; the "
            "update's set-up makes it on a migrated server (sudo bash /opt/kalshi-trading/deploy/bootstrap.sh)"):
        return
    if m is not None:
        rep.check(m == set(), "no user is in the group kt-sender",
                  f"the group kt-sender has members ({sorted(m)}): a member could take it as its group, which only the "
                  "processes that hold the execution key may have")


def config(world: World, rep: Report) -> None:
    import tomllib
    try:
        p = tomllib.loads(world.read(regular(world, CONF)).decode()).get("pilot", {})
    except (Unreadable, ValueError, UnicodeDecodeError) as e:
        rep.bad(f"{CONF} could not be read ({type(e).__name__}) to find its [pilot] lines")
        return
    rep.check(p.get("sender_state_dir") == SENDER_STATE and p.get("publish_dir") == PUBLISHED,
              f"{CONF} [pilot] names the sender's folder and the published folder",
              f"{CONF} has no [pilot] lines naming {SENDER_STATE} and {PUBLISHED} (kt-exec-migrate apply printed them)")


def boundaries(world: World, rep: Report, layout: str) -> None:
    """The access boundaries, tried as each user. "cannot" passes only when the test ran and said no; "can" only
    when it ran and said yes (the same rule as kt-server-check's cannot)."""
    def can(user, flag, path, what):
        if _exists(world, path):
            got = world.access(user, flag, path)
            rep.check(got == "yes", what, f"{what}: NOT SO (the test as {user} {'did not run' if got == 'error' else 'said no'})")

    def cannot(user, flag, path, what):
        if _exists(world, path):
            got = world.access(user, flag, path)
            rep.check(got == "no", what, f"{what}: NOT SO (the test as {user} {'did not run' if got == 'error' else 'said yes'})")

    for u in ("kt-strategy", "kt-deploy"):
        cannot(u, "-r", KEY, f"the user {u} cannot read the execution key")
        cannot(u, "-x", PERMIT_DIR, f"the user {u} cannot open this boot's record of permissions")
    if world.user("kt-exec") is not None:
        can("kt-exec", "-r", PERMIT_DIR, "the sender's user reads this boot's record of permissions")
        cannot("kt-exec", "-w", PERMIT_DIR, "the sender's user cannot write this boot's record of permissions")
    if layout == "migrated":
        cannot("kt", "-x", EXEC, "the engine's user kt cannot open the execution key's folder")
        cannot("kt", "-r", KEY, "the engine's user kt cannot read the execution key")
        cannot("kt-exec", "-r", KEY, "the sender's user cannot read the key file itself (systemd hands its unit a copy)")
        cannot("kt", "-r", ENV, "the engine's user kt cannot read the execution key's settings")
        can("kt-exec", "-r", ENV, "the sender's user reads the execution key's settings")
        cannot("kt", "-x", SENDER, "the engine's user kt cannot open the sender's folder")
        cannot("kt-strategy", "-x", SENDER, "the strategy user cannot open the sender's folder")
        cannot("kt-deploy", "-x", SENDER, "the deploy user cannot open the sender's folder")
        cannot("kt-exec", "-r", STATE, "the sender's user cannot list the feed owner's folder")
        can("kt-exec", "-x", STATE, "the sender's user may look up the feed owner's STOP by name")
        can("kt-exec", "-r", PUBLISHED, "the sender's user reads the feed owner's published evidence")
        cannot("kt-exec", "-w", PUBLISHED, "the sender's user cannot write the feed owner's published evidence")
    else:
        can("kt", "-r", KEY, "the engine's user kt reads its execution key (before the migration)")
        if world.user("kt-exec") is not None:
            cannot("kt-exec", "-r", KEY, "the user kt-exec (left by the rollback) cannot read the execution key")
            cannot("kt-exec", "-x", STATE, "the user kt-exec (left by the rollback) cannot open the engine's folder")


def watcher(world: World, rep: Report) -> None:
    """The independent watcher: there whole, or not at all (an earlier build). On or off is a line of kt-server-check's.
    It can ask for a STOP switch and can clear none, read no ledger and no key, because of what is checked here."""
    u = world.user(WATCHER)
    have = [path for path, _ in WATCHER_FILES if _exists(world, path)]
    if u is None and not have:
        rep.skip("the watcher is not installed (this server's build comes before it)")
        return
    if not rep.check(u is not None and len(have) == len(WATCHER_FILES), "the watcher's user and its four unit files are there",
                     f"the watcher is half installed (its user {'exists' if u else 'is missing'}; {len(have)} of {len(WATCHER_FILES)} unit "
                     "files): the update's set-up completes it (sudo bash /opt/kalshi-trading/deploy/bootstrap.sh)"):
        return
    m = world.members(WATCHER) or set()
    rep.check(u["shell"] == "/usr/sbin/nologin" and 0 < u["uid"] < 1000 and u["groups"] == {WATCHER} and m == {WATCHER},
              "user kt-watch cannot log in, is in no group but its own, and nobody else is in that one",
              f"user kt-watch is not as the set-up makes it (shell {u['shell']}, groups {sorted(u['groups'])}, its group's members {sorted(m)})")
    for path, rel in WATCHER_FILES:
        try:
            same = world.read(regular(world, path)) == world.read(regular(world, f"{REPO}/{rel}"))
        except Unreadable as e:
            rep.bad(f"{path} could not be compared with the checkout's {rel}: {e}")
            continue
        st = world.lstat(path)
        rep.check(same and f"{_mode(st)} {':'.join(world.names(st))}" == "644 root:root", f"{path} is root's and the checkout's own",
                  f"{path} is not root's copy (644 root:root) of the checkout's {rel}: the update's set-up puts it right "
                  "(sudo bash /opt/kalshi-trading/deploy/bootstrap.sh)")
    for path, want, what in WATCHER_FOLDERS:
        st = world.lstat(path)
        if st is not None:
            got = f"{_mode(st)} {':'.join(world.names(st))}"
            rep.check(got == want and stat.S_ISDIR(st.st_mode), f"{path} {got} (the watcher: {what})", f"{path} is {got}; it must be a folder, {want} ({what})")
    for flag, path, what in (("-x", STATE, "cannot open the engine's folder: its STOP switch and its ledgers"),
                             ("-x", PERMIT_DIR, "cannot open this boot's record of permissions"),
                             ("-x", SENDER, "cannot open the sender's folder: its STOP switch and its ledgers"),
                             ("-x", "/etc/kt", "cannot open the settings' and the keys' folder"),
                             ("-w", f"{REPO}/src/kalshi_trading/watch.py", "cannot change the code")):
        if _exists(world, path):
            got = world.access(WATCHER, flag, path)
            rep.check(got == "no", f"the watcher's user {what}",
                      f"the watcher's user {what}: NOT SO (the test as {WATCHER} {'did not run' if got == 'error' else 'said yes'})")


def run(world: World, rep: Report) -> str:
    layout, _ = decide(world, rep)
    if layout not in LAYOUTS:
        return layout
    try:
        compare(world, rep, layout)
        same_as_checkout(world, rep, (PERMIT_FILE,))
        if layout == "migrated":
            same_as_checkout(world, rep)
            config(world, rep)
        if layout in ("migrated", "rolled-back"):
            sender_user(world, rep)
            key_holders(world, rep, layout)
        boundaries(world, rep, layout)
        watcher(world, rep)
    except Unreadable as e:
        rep.bad(f"layout: {e}")
    return layout


USAGE = "usage: /usr/bin/python3 -I -B /usr/local/lib/kt-admin/kt_layout.py   (as root; kt-server-check runs it)"


def main(argv=None, world: World | None = None) -> int:
    argv = sys.argv[1:] if argv is None else list(argv)
    world = world or World()
    if argv:
        print(USAGE)
        return 2
    if not world.is_root():
        print("kt_layout: run it as root (sudo kt-server-check runs it)")
        return 2
    rep = Report()
    try:
        layout = run(world, rep)
    except Exception as e:  # noqa: BLE001 - a check that stops says so; it never passes by stopping
        rep.bad(f"layout: the check stopped ({type(e).__name__}): nothing is known about the layout")
        layout = "unknown"
    for line in rep.lines:
        print(line)
    print(f"layout: {layout}")
    return 1 if rep.failed else 0


if __name__ == "__main__":
    sys.exit(main())
