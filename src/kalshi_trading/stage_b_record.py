"""Which Stage B ledger (`prodcheck.db`) is THE record, across the isolated sender's migration and its rollback.

The problem (round 15R, reproduced before it was fixed): `kt-exec-migrate apply` moved Stage B's commands to the
sender's own folder (/var/lib/kt-exec/state, user kt-exec) and left the engine user's ledger
(/var/lib/kt/state/prodcheck.db) where it was. Each user then read its own file only: a fill on the old ledger lost its
proof, a halt there was no longer seen, and the new, empty ledger let another $5 check through.

The rule now. Exactly one prodcheck.db is the record. It is named by a POINTER that only the migration and its
rollback write, as root (`/etc/kt/stage-b-record`, root:kt 0640: both engine users can read it and neither can change
it), and that ledger's own MARKER (meta `stage_b_record`) must say the same thing: authoritative, under the same id.
Every Stage B write is refused anywhere else and whenever the two disagree: either key's Stage A, the preview, the
order, the recovery, a settlement read into the ledger, a halt cleared, a rebind. A server that was never migrated has
no pointer and keeps its one ledger, as before, unless that ledger's marker says it was superseded.

The migration moves NOTHING (no import, no reset, no rebind). It inspects both locations, each under its writer lock,
and refuses on any prior attempt, unresolved order, halt, armed authorization, reservation, unreadable file or
conflicting history. Otherwise it marks the old ledger superseded, with a halt that an old binary (which knows nothing
of markers) still obeys, claims the new ledger and points the pointer at it. The old ledger's Stage A records stay there
as records; the new ledger needs its own, made after its claim. A rollback is the same in reverse. It is refused while
the sender's ledgers hold any history, because returning to the old path would let it spend again.

The WITNESS (`stage-b.witness`, next to the ledger) is a line written and synced for every Stage B order BEFORE its
reservation is stored, and so before anything is sent. A ledger that does not hold an order its witness names was
replaced by an earlier copy, or the attempt stopped between its witness line and its reservation (nothing was sent
then); either way nothing more is previewed or written there. A witness that cannot be written leaves the attempt
reserved, proven unsent, and the ledger halted. What remains unseen: that failure AND a restore of the ledger alone
from before it (nothing was sent then either; tests/test_restore_evidence.py).

What no local record can do: survive a restore of the whole machine (the pointer, the markers and the witness all go
back with it), or stop an old binary that ignores them (that binary obeys only the halt and the key's file modes).
Nothing here asks the exchange whether the account holds an engine order this record does not. After any restore what
stands is the owner's own off-machine note compared with Kalshi's order history, a fresh preview and its phrase, and
both STOP switches, which only the owner clears. See docs/EXECUTION_KEY.md section 10.
"""
from __future__ import annotations

import hashlib
import json
import os
from collections import Counter

from . import ledger as L
from .money import ZERO, dec

NAME = "prodcheck.db"
META = "stage_b_record"
WITNESS = "stage-b.witness"
DEFAULT_POINTER = "/etc/kt/stage-b-record"
POINTER = DEFAULT_POINTER                          # set from the configuration (`record_pointer`) by cli.main
AUTHORITATIVE, SUPERSEDED = "authoritative", "superseded"
TOMBSTONE = "superseded by kt-exec-migrate {id}: Stage B's record is {where}; this ledger is kept as a record"
ROLES = ("data", "execution")                      # the two keys' Stage A records (meta "stage_a:<role>")


class RecordRefused(Exception):
    """Not the record, or it cannot be shown to be: nothing is written."""


def _real(path: str) -> str:
    return os.path.realpath(str(path))


# ---------------------------------------------------------------------------------------------------- reading
def marker(led: L.Ledger) -> dict | None:
    raw = led.get_meta(META)
    if raw is None:
        return None
    try:
        rec = json.loads(raw)
    except ValueError:
        raise RecordRefused(f"{led.path}: its record marker cannot be read") from None
    if not isinstance(rec, dict) or rec.get("role") not in (AUTHORITATIVE, SUPERSEDED) or not rec.get("id"):
        raise RecordRefused(f"{led.path}: its record marker is not one this engine writes")
    return rec


def read_pointer(path: str | None) -> dict | None:
    """The pointer, or None where there is none (a server never migrated). One that cannot be read or is not exactly
    what the migration writes refuses: it never counts as absent."""
    if not path:
        return None
    try:
        with open(path, encoding="utf-8") as fh:
            text = fh.read(4096)
    except FileNotFoundError:
        return None
    except OSError as e:
        raise RecordRefused(f"the record pointer {path} cannot be read ({type(e).__name__}): nothing is written") from None
    try:
        ptr = json.loads(text)
    except ValueError:
        raise RecordRefused(f"the record pointer {path} is not what the migration writes: nothing is written") from None
    if (not isinstance(ptr, dict) or not isinstance(ptr.get("authoritative"), str) or not os.path.isabs(ptr["authoritative"])
            or not isinstance(ptr.get("id"), str) or not ptr["id"]):
        raise RecordRefused(f"the record pointer {path} is not what the migration writes: nothing is written")
    return ptr


def witness_entries(folder: str) -> list[dict]:
    """The Stage B orders whose reservation the witness saw, oldest first. Unreadable refuses."""
    path = os.path.join(folder, WITNESS)
    try:
        with open(path, encoding="utf-8") as fh:
            lines = fh.read().splitlines()
    except FileNotFoundError:
        return []
    except OSError as e:
        raise RecordRefused(f"the witness {path} cannot be read ({type(e).__name__})") from None
    out = []
    for line in lines:
        parts = line.split()
        if len(parts) != 4:
            raise RecordRefused(f"the witness {path} holds a line this engine never writes")
        out.append(dict(run_id=parts[0], intent_id=parts[1], client_order_id=parts[2], ts=parts[3]))
    return out


def witness(folder: str, *, run_id: str, intent_id: str, client_order_id: str, ts: int) -> None:
    """One line for the order about to be reserved, synced with its folder before its reservation and any send."""
    for v in (run_id, intent_id, client_order_id):
        if not v or any(c.isspace() for c in str(v)):
            raise ValueError("a witness field holds no space")
    path = os.path.join(folder, WITNESS)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    try:
        os.write(fd, f"{run_id} {intent_id} {client_order_id} {int(ts)}\n".encode())
        os.fsync(fd)
    finally:
        os.close(fd)
    dfd = os.open(folder, os.O_RDONLY)
    try:
        os.fsync(dfd)
    finally:
        os.close(dfd)


def lost(led: L.Ledger) -> list[str]:
    """The orders the witness saw that this ledger does not hold: an earlier copy, or an attempt stopped before its reservation."""
    have = {r["intent_id"] for r in led.intents()}
    return [w["intent_id"] for w in witness_entries(os.path.dirname(os.path.abspath(led.path))) if w["intent_id"] not in have]


def digest(led: L.Ledger) -> str:
    """What the record holds, as rows (not file bytes): orders, fills, settlements, authorizations, the halt."""
    rows = dict(
        intents=[[r["intent_id"], r["client_order_id"], r["order_id"], r["status"], r["filled_count"], r["charged"]] for r in led.intents()],
        fills=[r["fill_id"] for r in led.fills()],
        settlements=[[r["ticker"], r["result"], r["payout"]] for r in led.settlements()],
        authorizations=[list(r) for r in led.db.execute(
            "SELECT run_id, consumed_ts IS NOT NULL, revoked_ts IS NOT NULL FROM authorizations ORDER BY run_id")],
        halt=led.halted())
    return hashlib.sha256(json.dumps(rows, sort_keys=True, default=str).encode()).hexdigest()


def summary(led: L.Ledger) -> dict:
    """What a migration must know of a Stage B ledger. Reads only."""
    intents = led.intents()
    charged = sum((led.charged(r["scope"]) for r in led.db.execute("SELECT scope FROM budgets")), ZERO)
    stage_a = {}
    for role in ROLES:
        raw = led.get_meta(f"stage_a:{role}")
        try:
            stage_a[role] = json.loads(raw)["ts"] if raw else None
        except (ValueError, KeyError, TypeError):
            stage_a[role] = "unreadable"
    gone = []
    if os.path.basename(str(led.path)) == NAME:         # the witness is Stage B's alone
        try:
            gone = lost(led)
        except RecordRefused as e:
            gone = [str(e)]
    return dict(intents=len(intents), statuses=dict(Counter(r["status"] for r in intents)), unresolved=len(led.unresolved()),
                halted=led.halted(), armed=len(led.armed()), charged=str(charged), stage_a=stage_a, marker=marker(led),
                lost=gone, digest=digest(led))


def inspect(path: str) -> dict:
    """A Stage B ledger as it is: read-only, nothing created or changed."""
    out = dict(path=str(path), exists=os.path.exists(path))
    if not out["exists"]:
        return out
    try:
        if not L.is_ledger(path):
            return dict(out, readable=True, ledger=False)
    except L.LedgerError as e:
        return dict(out, readable=False, error=str(e))
    led = None
    try:
        led = L.Ledger(path, readonly=True)
        return dict(out, readable=True, ledger=True, **summary(led))
    except Exception as e:  # noqa: BLE001 - a ledger that cannot be read is reported, never assumed empty
        return dict(out, readable=False, error=f"{type(e).__name__}: {e}")
    finally:
        if led is not None:
            led.close()


# ---------------------------------------------------------------------------------------------------- the rule
def decide(path: str, pointer_path: str | None = None, *, sender_side: bool) -> tuple[bool, str]:
    """(is this file THE record, why). `sender_side`: the caller is the isolated sender's user, which has no record
    before the migration made one. `pointer_path`: the configured pointer when None."""
    pointer_path = pointer_path or POINTER
    try:
        ptr = read_pointer(pointer_path)
    except RecordRefused as e:
        return False, str(e)
    exists = os.path.exists(path)
    mk = None
    if exists:
        try:
            if not L.is_ledger(path):
                return False, f"{path} is not a ledger"
        except L.LedgerError as e:
            return False, f"{path} cannot be read ({e}): nothing is known about it"
        led = L.Ledger(path, readonly=True)
        try:
            mk = marker(led)
        except RecordRefused as e:
            return False, str(e)
        finally:
            led.close()
    if ptr is None:
        if sender_side:
            return False, ("this is the isolated sender's folder and no migration has made its ledger the record (no "
                           f"{pointer_path}): run `sudo bash /opt/kalshi-trading/deploy/admin/kt-exec-migrate apply`")
        if mk is not None and mk["role"] == SUPERSEDED:
            return False, (f"this ledger was superseded by {mk['id']} ({mk.get('by', '?')}): Stage B's record is "
                           f"{mk.get('authoritative')}; use `sudo kt-exec-run ...`. The record pointer is missing: see "
                           "docs/EXECUTION_KEY.md section 10")
        return True, "the one Stage B ledger of a server that was never migrated"
    if _real(ptr["authoritative"]) != _real(path):
        return False, (f"Stage B's record is {ptr['authoritative']} ({ptr['id']}), not {path}"
                       + ("; use `sudo kt-exec-run ...`" if not sender_side else ""))
    if not exists:
        return False, (f"the record the pointer names ({path}) is missing: that is lost state, and an empty ledger is "
                       "never made in its place. Nothing is written; see docs/EXECUTION_KEY.md section 10")
    if mk is None or mk["role"] != AUTHORITATIVE or mk["id"] != ptr["id"]:
        return False, (f"{path} does not carry the record's marker {ptr['id']} (it carries "
                       f"{(mk or {}).get('role', 'none')} {(mk or {}).get('id', '')}): an earlier copy, or a migration "
                       "or rollback that did not finish. Nothing is written; run the migration's `check`")
    return True, f"the record ({ptr['id']})"


def side_of(folder: str) -> bool:
    """Is this the isolated sender's folder? The migration marks it (`.kt-exec-state`; the sender refuses to start
    without it). For a caller that has no configuration; the commands decide by who owns the folder (cli._sender_side)."""
    return os.path.exists(os.path.join(str(folder), ".kt-exec-state"))


def is_record(path: str) -> tuple[bool, str]:
    return decide(path, sender_side=side_of(os.path.dirname(os.path.abspath(str(path)))))


def require(path: str, pointer_path: str | None = None, *, sender_side: bool) -> None:
    ok, why = decide(path, pointer_path, sender_side=sender_side)
    if not ok:
        raise RecordRefused(f"not Stage B's record: {why}")


def refuse_if_superseded(led: L.Ledger) -> None:
    """For a command handed any ledger path (`kt clear-halt`, `kt rebind`, `kt resolve-unknown`): a ledger marked
    superseded is a record and takes no change."""
    mk = marker(led)
    if mk is not None and mk["role"] == SUPERSEDED:
        raise RecordRefused(f"{led.path} was superseded by {mk['id']}: it is kept as a record and takes no change "
                            f"(Stage B's record is {mk.get('authoritative')})")


def claimed_ts(led: L.Ledger) -> int | None:
    """When this ledger became the record (migration or rollback): Stage A records made before it do not count here."""
    mk = marker(led)
    return int(mk["claimed_ts"]) if mk and mk["role"] == AUTHORITATIVE and mk.get("claimed_ts") is not None else None


# ---------------------------------------------------------------------------------------------------- what blocks
def _own_tombstone(halt: str | None, mk: dict | None) -> bool:
    """Is this halt the one a migration wrote when it superseded this ledger (this marker or an earlier one)?"""
    while halt and isinstance(mk, dict):
        if mk.get("role") == SUPERSEDED and halt == TOMBSTONE.format(id=mk.get("id"), where=mk.get("authoritative")):
            return True
        mk = mk.get("previous")
    return False


def _history(s: dict, where: str, *, own_halt_ok: bool) -> list[str]:
    """The facts about a ledger that keep anything from moving, each with what to do."""
    out = []
    if not s.get("readable", True) or s.get("ledger") is False:
        return [f"{where}: {s['path']} cannot be read as a ledger ({s.get('error', 'not a ledger')}): nothing is known "
                "about it. Recovery: look at the file (`kt status`); nothing is moved while it is unknown"]
    if s["intents"] and os.path.basename(s["path"]) == NAME:
        out.append(f"{where}: a Stage B attempt is on record ({s['intents']} order(s): {s['statuses']}). An attempt is "
                   "never carried to another ledger (no import). Recovery: it stays the record; reconcile it read-only "
                   "(`kt prodcheck recover`) and leave the layout as it is")
    elif s["intents"]:
        out.append(f"{where}: {s['intents']} order(s) are on record ({s['statuses']}): their budget is spent there and "
                   "is never given again by a new ledger. Recovery: leave the layout as it is")
    if s["unresolved"]:
        out.append(f"{where}: {s['unresolved']} unresolved order(s): reconcile read-only first (`kt prodcheck recover`)")
    if dec(s["charged"]) > ZERO and not s["intents"]:
        out.append(f"{where}: a reservation of {s['charged']} is held without an order: the ledger is inconsistent")
    if s["halted"] and not (own_halt_ok and _own_tombstone(s["halted"], s["marker"])):
        out.append(f"{where}: halted ({s['halted']}). Recovery: find out why (`kt status`); a halt is never cleared by "
                   "a migration")
    if s["armed"]:
        out.append(f"{where}: {s['armed']} armed authorization(s). Recovery: `kt disarm` (it revokes them)")
    if s["lost"]:
        out.append(f"{where}: the witness names order(s) the ledger does not hold ({', '.join(s['lost'])}): an "
                   "earlier copy, or an attempt stopped before its reservation. Recovery: owner review with the exchange's records (section 10)")
    return out


def source_blockers(s: dict, *, destination: str) -> list[str]:
    """Why the engine user's ledger cannot stop being the record (the migration then changes nothing)."""
    if not s["exists"]:
        return []
    out = _history(s, "the engine user's ledger", own_halt_ok=True)
    mk = s.get("marker")
    if mk and mk["role"] == SUPERSEDED and _real(mk.get("authoritative", "")) != _real(destination):
        out.append(f"the engine user's ledger was superseded toward {mk.get('authoritative')} ({mk['id']}), not "
                   f"{destination}: conflicting records")
    return out


def destination_blockers(d: dict, *, source_marker: dict | None) -> list[str]:
    """Why the sender's ledger cannot become the record. A ledger that does not exist yet is the expected case."""
    if not d["exists"]:
        return []
    out = _history(d, "the sender's ledger", own_halt_ok=False)
    mk = d.get("marker")
    if mk and mk["role"] == AUTHORITATIVE and not (source_marker and source_marker.get("id") == mk["id"]):
        out.append(f"the sender's ledger is already the record under another id ({mk['id']}): conflicting records")
    return [o + " (nothing is merged: conflicting histories)" if "attempt" in o else o for o in out]


# ---------------------------------------------------------------------------------------------------- the changes
def _write_marker(led: L.Ledger, rec: dict, *, halt: str | None = None) -> None:
    with led.tx() as db:
        db.execute("INSERT INTO meta(k,v) VALUES(?,?) ON CONFLICT(k) DO UPDATE SET v=excluded.v", (META, json.dumps(rec, sort_keys=True)))
        led.journal("stage_b_record", rec)
        if halt and not led.get_meta("halt"):
            db.execute("INSERT INTO meta(k,v) VALUES('halt',?) ON CONFLICT(k) DO UPDATE SET v=excluded.v", (halt,))
            led.journal("halt", {"reason": halt})


def _summary_now(led: L.Ledger, path: str) -> dict:
    return dict(path=str(path), exists=True, readable=True, ledger=True, **summary(led))


def supersede(path: str, *, op_id: str, authoritative: str, by: str) -> dict:
    """This ledger stops being the record, toward `authoritative`. Under its writer lock and re-inspected now. A
    ledger that does not exist is made, holding only the marker and its halt, so that an old binary never starts a
    fresh one here. Run again after an interruption: the marker it already wrote is returned unchanged."""
    led = L.Ledger(path, writer=True)
    try:
        s = _summary_now(led, path)
        mk = s["marker"]
        if mk and mk["role"] == SUPERSEDED and _real(mk.get("authoritative", "")) == _real(authoritative):
            return dict(mk, already=True)
        why = source_blockers(s, destination=authoritative)
        if why:
            raise RecordRefused("\n".join(why))
        rec = dict(role=SUPERSEDED, id=op_id, ts=led.now(), by=by, authoritative=str(authoritative), digest=s["digest"],
                   summary={k: s[k] for k in ("intents", "statuses", "halted", "armed", "stage_a")}, previous=mk)
        _write_marker(led, rec, halt=TOMBSTONE.format(id=op_id, where=authoritative))
        return rec
    finally:
        led.close()


def claim(path: str, *, op_id: str, superseded: str, superseded_digest: str, by: str) -> dict:
    """This ledger becomes the record, under `op_id` (the id the other ledger was superseded with). Made if it does
    not exist. Its earlier Stage A records, if any, no longer count (`claimed_ts`)."""
    led = L.Ledger(path, writer=True)
    try:
        s = _summary_now(led, path)
        mk = s["marker"]
        if mk and mk["role"] == AUTHORITATIVE and mk["id"] == op_id:
            return dict(mk, already=True)
        why = destination_blockers(s, source_marker=dict(id=op_id))
        if why:
            raise RecordRefused("\n".join(why))
        now = led.now()
        rec = dict(role=AUTHORITATIVE, id=op_id, ts=now, claimed_ts=now, by=by, superseded=str(superseded),
                   superseded_digest=superseded_digest, previous=mk)
        _write_marker(led, rec)
        return rec
    finally:
        led.close()


def release(path: str, *, op_id: str, authoritative: str, by: str) -> dict:
    """The rollback's first step, on the sender's ledger: it stops being the record. Refused while it holds any
    history (the recovery is to stay migrated), and while it is not the record the migration made."""
    led = L.Ledger(path, writer=True)
    try:
        s = _summary_now(led, path)
        mk = s["marker"]
        if mk and mk["role"] == SUPERSEDED and _real(mk.get("authoritative", "")) == _real(authoritative):
            return dict(mk, already=True)
        why = _history(s, "the sender's ledger", own_halt_ok=False)
        if why:
            raise RecordRefused("a rollback would return Stage B to a path that could spend again:\n" + "\n".join(why)
                                + "\nRecovery: stay migrated (sudo kt-exec-run prodcheck recover)")
        rec = dict(role=SUPERSEDED, id=op_id, ts=led.now(), by=by, authoritative=str(authoritative), digest=s["digest"],
                   summary={k: s[k] for k in ("intents", "statuses", "halted", "armed", "stage_a")}, previous=mk)
        _write_marker(led, rec)
        return rec
    finally:
        led.close()


def reclaim(path: str, *, op_id: str, superseded: str, superseded_digest: str, by: str) -> dict:
    """The rollback's second step, on the engine user's ledger: the record again. Its halt from the migration stays:
    clearing it is the owner's, deliberately (`kt clear-halt`)."""
    led = L.Ledger(path, writer=True)
    try:
        s = _summary_now(led, path)
        mk = s["marker"]
        if mk and mk["role"] == AUTHORITATIVE and mk["id"] == op_id:
            return dict(mk, already=True)
        if mk is None or mk["role"] != SUPERSEDED:
            raise RecordRefused(f"{path} was not superseded by a migration: nothing to take back")
        why = [w for w in _history(s, "the engine user's ledger", own_halt_ok=True) if "attempt" not in w and "unresolved" not in w]
        if s["intents"] or s["unresolved"]:
            why.append("the engine user's ledger gained orders after it was superseded: conflicting records")
        if why:
            raise RecordRefused("\n".join(why))
        now = led.now()
        rec = dict(role=AUTHORITATIVE, id=op_id, ts=now, claimed_ts=now, by=by, superseded=str(superseded),
                   superseded_digest=superseded_digest, previous=mk)
        _write_marker(led, rec)
        return rec
    finally:
        led.close()
