"""Stage B's switch, recorded (Prompt 21): what makes an approval void once Stage B is switched off.

Until Prompt 21 `[prodcheck] enabled = true` in the configuration file was the whole switch, and an approval recorded
neither it nor the file: switched off and on again within the five minutes, by editing that file, the approval was
still usable (tests/test_switch_base.py reproduces it on 8665c1d's code). A digest of the settings cannot see that,
because the file ends as it began. So the switch is now also RECORDED in Stage B's record (its ledger, meta key
`stage_b_switch`), and an approval belongs to one recorded period of it:

  `kt prodcheck on`    records the switch ON: the next generation, this boot, and the configuration file's exact
                       instance (device, inode, size, modification and change times to the nanosecond, SHA-256 of
                       its bytes), and revokes every approval still open, in one transaction. It requires
                       `enabled = true` in that file and every STOP switch set: switching on never itself lets an
                       order out. It needs the record's writer lock (nothing else of Stage B may be running).
  `kt prodcheck off`   records the switch OFF: the next generation, every open approval revoked, in one
                       transaction. It needs no writer lock, as `disarm` needs none, so it works while a preview or
                       an execute runs. `disarm` and `kt-emergency-stop` do the same to a switch that is on.

A preview stores the generation it was made in. The preview (before its first request and in the transaction that
stores the approval) and execute (before its first request, in the transaction that uses the approval, before the
order's reservation, and at the transport, after the reservation and before the first byte of the order is written)
all require: the record ON, in that same generation, on this boot, in that same record as it was then (its path and
its migration marker: a migration or a rollback since voids it), and the configuration file still that same instance
and still saying `enabled = true`. So:

  * the supported way off (`prodcheck off`, `disarm`, `kt-emergency-stop`) revokes in the record: those approvals stay
    revoked whatever happens to the file afterwards, and a new `prodcheck on` starts another generation;
  * any other way off, editing the file by any tool and even back to the same bytes, changes the file's change time,
    which the kernel sets to the current time on every write, rename, link, chmod, chown or touch, and which no system
    call sets to a chosen value: the approvals are void at once, and Stage B stays blocked until `prodcheck on` starts
    a new generation. Nothing has to run in between;
  * a restart of the machine (a new boot id) ends the period: switch on again after it.

What this cannot detect (inside root's trust; docs/EXECUTION_KEY.md section 10): root stepping the clock back and
editing the file so that its change time comes out exactly as recorded, to the nanosecond; writes below the
filesystem (a raw device, debugfs, a disk restored from a snapshot); root editing the record itself or replacing the
code. A local check cannot see past any of those.
"""
from __future__ import annotations

import hashlib
import json
import os
import stat
import time
import tomllib
from decimal import Decimal

META = "stage_b_switch"
BOOT_ID_PATH = "/proc/sys/kernel/random/boot_id"     # Linux draws a new one at every boot
MAX_BYTES = 1 << 20                                 # a configuration file is a few kilobytes
SETTLE_NS = 20_000_000                              # `on` records a file whose change time is at least this old (below)
IDENTITY = ("dev", "ino", "size", "mtime_ns", "ctime_ns", "sha256")
RECORD_MARKER = "stage_b_record"                     # stage_b_record.META: the marker a migration or a rollback rewrites


class SwitchError(Exception):
    """Stage B is not switched on for this approval or this moment. Raised before anything is stored, used, reserved or
    written; at the transport (after the reservation) it proves the order unsent (`exchange.NotSent`). Not a fault
    of the record: it does not halt it."""
    kind = "stage_b_switch"
    halt = False


def read(path: str) -> tuple[bytes, dict]:
    """The file's bytes and its identity, from ONE open: what is parsed and what is recorded are the same instance. A
    file that is not a regular file, is too big, or changes while it is read, refuses."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_CLOEXEC | os.O_NOCTTY | os.O_NONBLOCK)
    except OSError as e:
        raise SwitchError(f"the configuration file {path} cannot be opened ({type(e).__name__})") from e
    try:
        before = os.fstat(fd)
        if not stat.S_ISREG(before.st_mode):
            raise SwitchError(f"the configuration file {path} is not a regular file")
        if before.st_size > MAX_BYTES:
            raise SwitchError(f"the configuration file {path} is larger than {MAX_BYTES} bytes")
        chunks, total = [], 0
        while True:
            b = os.read(fd, 65536)
            if not b:
                break
            chunks.append(b)
            total += len(b)
            if total > MAX_BYTES:
                raise SwitchError(f"the configuration file {path} is larger than {MAX_BYTES} bytes")
        after = os.fstat(fd)
    finally:
        os.close(fd)
    data = b"".join(chunks)
    ident = _ident(before, data)
    if _ident(after, data) != ident or len(data) != before.st_size:
        raise SwitchError(f"the configuration file {path} changed while it was read: read it again")
    return data, ident


def _ident(st, data: bytes) -> dict:
    return dict(dev=st.st_dev, ino=st.st_ino, size=st.st_size, mtime_ns=st.st_mtime_ns, ctime_ns=st.st_ctime_ns,
                sha256=hashlib.sha256(data).hexdigest())


def parse(data: bytes) -> dict:
    """The file as the engine parses it (`cli._read_cfg`: TOML, decimals as Decimal)."""
    return tomllib.loads(data.decode("utf-8"), parse_float=Decimal)


def snapshot(path: str) -> dict:
    """The file now: its real path, its identity, and whether it says `[prodcheck] enabled = true` (the TOML boolean;
    anything else is off). A file that cannot be read or parsed refuses."""
    data, ident = read(path)
    try:
        enabled = parse(data).get("prodcheck", {}).get("enabled") is True
    except (UnicodeDecodeError, tomllib.TOMLDecodeError, AttributeError) as e:
        raise SwitchError(f"the configuration file {path} cannot be parsed ({type(e).__name__})") from e
    return dict(path=os.path.realpath(path), identity=ident, enabled=enabled)


def boot_id() -> str | None:
    try:
        with open(BOOT_ID_PATH) as fh:
            return fh.read().strip() or None
    except OSError:
        return None


def _meta(ledger, key: str, db=None):
    if db is None:
        return ledger.get_meta(key)
    r = db.execute("SELECT v FROM meta WHERE k=?", (key,)).fetchone()
    return r["v"] if r else None


def record_of(ledger, db=None) -> dict:
    """The ledger the switch is recorded in: its real path and a digest of its record marker as stored. A migration
    (claim, supersede) and a rollback (release, reclaim) rewrite that marker; a copy of the ledger has another path.
    Either way a switch recorded before does not hold after."""
    raw = _meta(ledger, RECORD_MARKER, db)
    return dict(path=os.path.realpath(ledger.path), marker=hashlib.sha256(raw.encode()).hexdigest() if raw else None)


def state(ledger, db=None) -> dict | None:
    """The switch as recorded, or None when it never was (a record from before Prompt 21: Stage B is off)."""
    v = _meta(ledger, META, db)
    return json.loads(v) if v else None


def require(ledger, *, generation: int | None = None, db=None) -> dict:
    """Raises `SwitchError` unless Stage B is switched on in this record now, in `generation` (an approval's), on this
    boot, with the configuration file still the recorded instance and still saying `enabled = true`. `db`: inside the
    caller's transaction (the one that stores or uses an approval), so that no transition lands between the check and
    the write. Reads files only; changes nothing."""
    st = state(ledger, db)
    if st is None:
        raise SwitchError("Stage B has never been switched on in its record: with `enabled = true` in the configuration "
                          "and every STOP switch set, `prodcheck on` switches it on")
    if st.get("state") != "on":
        raise SwitchError(f"Stage B is switched off in its record (generation {st.get('generation')}): every approval "
                          "made before is void")
    if generation is not None and st.get("generation") != generation:
        raise SwitchError(f"this approval was made in generation {generation} of Stage B's switch, and the record is now in "
                          f"generation {st.get('generation')}: Stage B was switched off (and on) since, so the approval is "
                          "void; run a new preview")
    if not st.get("boot_id") or st.get("boot_id") != boot_id():
        raise SwitchError("Stage B was switched on before this machine last started: a restart ends the switch and every "
                          "approval; switch it on again")
    if st.get("record") != record_of(ledger, db):
        raise SwitchError("Stage B's record is not the one its switch was recorded in, as it was then (a migration or a "
                          "rollback since, or a copy of the record elsewhere): every approval of that period is void; "
                          "`prodcheck on` again")
    cfg = st.get("config") or {}
    try:
        now = snapshot(cfg.get("path") or "")
    except SwitchError as e:
        raise SwitchError(f"the configuration file Stage B was switched on with cannot be read now: {e}") from e
    if now["identity"] != cfg.get("identity"):
        raise SwitchError("the configuration file changed after Stage B was switched on (edited, switched off or on by "
                          "hand, replaced, touched or restored, even back to the same text): every approval of that period "
                          "is void, and Stage B stays off until `prodcheck on` switches it on again")
    if not now["enabled"]:
        raise SwitchError("Stage B is switched off in the configuration file (prodcheck.enabled is not true)")
    return st


def same_file(loaded: dict | None, st: dict) -> bool:
    """Is the file the CLI parsed (`cli._read_cfg`, from one read) the very instance the switch was recorded with?"""
    cfg = (st or {}).get("config") or {}
    return bool(loaded) and loaded.get("path") == cfg.get("path") and loaded.get("identity") == cfg.get("identity")


def _settled(path: str, now_ns, sleep, wait_ns: int) -> dict:
    """The file once its change time is at least `wait_ns` old. A filesystem may keep that time in coarse steps
    (a few milliseconds); an edit within the same step as the last one could carry the same time. Recorded only once the
    last change is two steps or more in the past, any later change carries a later time."""
    for _ in range(100):
        snap = snapshot(path)
        age = now_ns() - snap["identity"]["ctime_ns"]
        if age >= wait_ns:
            return snap
        if age < -wait_ns:              # changed "later" than now: the clock was set back since; never wait it out
            raise SwitchError(f"the configuration file {path} last changed at a time later than this machine's clock "
                              "says it is now (the clock was set back): nothing was switched on")
        sleep(min(wait_ns, wait_ns - age) / 1e9)
    raise SwitchError(f"the configuration file {path} keeps changing: nothing was switched on")


def switch_on(ledger, config_path: str, loaded: dict | None, *, stop_files, now_ns=time.time_ns, sleep=time.sleep,
              wait_ns: int = SETTLE_NS) -> tuple[dict, int]:
    """Record Stage B switched ON for `config_path` as it is now. `loaded`: the identity of the file the command parsed
    (it must be this one). Refuses unless the file says `enabled = true` and every STOP switch in `stop_files` is set
    (one that cannot be examined is not verifiably set). Returns (the recorded switch, approvals revoked)."""
    stop_files = [p for p in stop_files if p]
    if not stop_files:
        raise SwitchError("no STOP switch is known to this command: nothing was switched on")
    for p in stop_files:
        try:
            os.stat(p)
        except FileNotFoundError:
            raise SwitchError(f"the STOP switch {p} is not set: Stage B is switched on only while every STOP switch is set "
                              "(switching on never itself lets an order out)") from None
        except OSError as e:
            raise SwitchError(f"the STOP switch {p} cannot be examined ({type(e).__name__}): it is not verifiably set") from e
    boot = boot_id()
    if not boot:
        raise SwitchError(f"this machine's boot id ({BOOT_ID_PATH}) cannot be read: a switch that a restart cannot end is "
                          "not recorded")
    snap = _settled(config_path, now_ns, sleep, wait_ns)
    if not snap["enabled"]:
        raise SwitchError("the configuration file does not say `[prodcheck] enabled = true`: switch it on there first")
    if loaded is None or loaded.get("identity") != snap["identity"] or loaded.get("path") != snap["path"]:
        raise SwitchError("the configuration file changed after this command read it: nothing was switched on; run it again")

    def change(_current):               # inside the transaction: the record's marker as it is when the switch is recorded
        return dict(state="on", config=dict(path=snap["path"], identity=snap["identity"]), boot_id=boot,
                    record=record_of(ledger), by="prodcheck on")
    return ledger.stage_b_switch(change)


def switch_off(ledger, *, by: str) -> tuple[dict, int]:
    """Record Stage B switched OFF, whatever it was, and revoke every open approval, in one transaction."""
    return ledger.stage_b_switch(lambda _current: dict(state="off", by=by))


def off_if_on(ledger, *, by: str) -> dict | None:
    """`disarm` and the emergency stop: a switch recorded ON is recorded OFF (the approvals are revoked by them anyway). A
    record whose switch was never recorded, or is off, is left as it is. Returns the new switch, or None."""
    if (state(ledger) or {}).get("state") != "on":
        return None
    new, _n = ledger.stage_b_switch(lambda current: dict(state="off", by=by) if (current or {}).get("state") == "on" else None)
    return new


def describe(ledger, loaded: dict | None = None) -> dict:
    """For `status`: the recorded switch and whether it holds now, without paths' identities, ids or anything of the
    account."""
    st = state(ledger)
    if st is None:
        return dict(state="never recorded (off)", generation=0, holds_now=False,
                    why_not="never switched on in this record")
    out = dict(state=st.get("state"), generation=st.get("generation"), since_ms=st.get("ts"), by=st.get("by"))
    try:
        require(ledger)
    except SwitchError as e:
        return dict(out, holds_now=False, why_not=str(e))
    if loaded is not None and not same_file(loaded, st):
        return dict(out, holds_now=False, why_not="this command read another configuration file than the one recorded")
    return dict(out, holds_now=True, why_not=None)
