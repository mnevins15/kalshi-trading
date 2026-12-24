"""The BTC pilot's own record of its authorized run and its cumulative budget, beside its ledger and independent of it
(P2, Prompt 17).

The problem (Prompt 16, `tests/test_restore_evidence.py`, reproduced there before this change): the pilot's ledger
(`pilot.db`) is single use, and its scopes per run and per market hold the budget, but only while the ledger itself
stands. Deleted, or restored alone from before its use, it showed nothing spent: another market previewed with a fresh
$5 as if no pilot had run.

The record (`pilot-run.record` for `pilot.db`: the ledger's name without `.db`, then `-run.record`, so that a glob of
`pilot.db*` does not take it) is a file of JSON lines, each written and synced with its folder before what it records
can act:
- `armed`: the run the owner approved (run id, market, account, environment, the preview's hash, both caps), written
  when its single-use authorization is consumed and before any write permit exists. A record that shows any run armed
  refuses every later preview and arm, for any market: the initial pilot is one run of one market, and a later run
  needs a distinct, explicitly approved total budget, which this build does not offer.
- `reserved`: each order of that run (intent and client order ids, market, side, the reservation at its economic limit
  with the fee bound), written before its reservation is stored in the ledger and so before anything is sent.

Before every reservation the record and the ledger must agree: the run is the record's armed run, for its market; the
ledger holds every order the record saw reserved (none missing: an earlier copy, or a reservation that never committed)
and no reserved order of the run the record lacks (a replaced record). The run's cumulative budget is then the ledger's,
to the cent (each order at its full reservation until a confirmed terminal status, then at its actual charge), and both
caps are checked against it there. A reservation the caps refuse is not written, and the ledger refuses it next with
its own cap check, as before: a normal stop at the first cap, no halt. Anything else that disagrees (the ledger allowing
what the record's check refused included), or a record that cannot be read or written, refuses the order before its
reservation commits; the engine then proves it unsent, records it and halts (`Engine._submit`, block reason "witness",
the name it gives every write-ahead record).

What stays outside it: Kalshi's order history and fills, which the data key reads and the owner compares with the
client order ids listed here (corroborating evidence, not a budget); and what no local file can see: a restore of the
whole folder or machine (the record goes back with the ledger), and a record and ledger removed together. After any
restore what stands is the owner's off-machine note (docs/EXECUTION_KEY.md section 10), Kalshi's order history, a fresh
preview and its phrase, and the STOP switches only the owner clears.
"""
from __future__ import annotations

import json
import os
from decimal import Decimal

from . import ledger as L
from .money import dec

ARMED, RESERVED = "armed", "reserved"
KINDS = (ARMED, RESERVED)
SUFFIX = "-run.record"


class RecordRefused(Exception):
    """The record cannot be read, written or shown to agree with the ledger: nothing more is armed, reserved or sent."""


def path_for(ledger_path: str) -> str:
    folder, name = os.path.split(os.path.abspath(str(ledger_path)))
    stem = name[:-3] if name.endswith(".db") else name
    return os.path.join(folder, stem + SUFFIX)


def entries(ledger_path: str) -> list[dict]:
    """The record's lines, oldest first; none when there is no record. Unreadable, or a line this engine never writes,
    refuses: a record that cannot be read never counts as empty."""
    path = path_for(ledger_path)
    try:
        with open(path, encoding="utf-8") as fh:
            lines = fh.read().splitlines()
    except FileNotFoundError:
        return []
    except OSError as e:
        raise RecordRefused(f"the pilot's record {path} cannot be read ({type(e).__name__})") from None
    out = []
    for line in lines:
        try:
            e = json.loads(line)
        except ValueError:
            raise RecordRefused(f"the pilot's record {path} holds a line this engine never writes") from None
        if not isinstance(e, dict) or e.get("kind") not in KINDS or not isinstance(e.get("run_id"), str) or not e["run_id"]:
            raise RecordRefused(f"the pilot's record {path} holds a line this engine never writes")
        if e["kind"] == RESERVED and not all(isinstance(e.get(k), str) and e[k] for k in ("intent_id", "client_order_id", "ticker", "reserved")):
            raise RecordRefused(f"the pilot's record {path} holds a reservation line this engine never writes")
        out.append(e)
    return out


def _append(ledger_path: str, line: dict) -> None:
    path = path_for(ledger_path)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW, 0o600)   # never through a link
    try:
        os.write(fd, (json.dumps(line, sort_keys=True, separators=(",", ":")) + "\n").encode())
        os.fsync(fd)
    finally:
        os.close(fd)
    dfd = os.open(os.path.dirname(path), os.O_RDONLY)
    try:
        os.fsync(dfd)
    finally:
        os.close(dfd)


def runs(items: list[dict]) -> dict:
    """run id -> {armed line or None, its reservations}."""
    out: dict = {}
    for e in items:
        r = out.setdefault(e["run_id"], {"armed": None, "reserved": []})
        if e["kind"] == ARMED:
            r["armed"] = e
        else:
            r["reserved"].append(e)
    return out


def lost(led: L.Ledger, items: list[dict] | None = None) -> list[dict]:
    """The orders the record saw reserved that the ledger does not hold."""
    items = entries(led.path) if items is None else items
    have = {r["intent_id"] for r in led.intents()}
    return [e for e in items if e["kind"] == RESERVED and e["intent_id"] not in have]


def _described(items: list[dict]) -> str:
    parts = []
    for run_id, r in runs(items).items():
        a = r["armed"] or {}
        top = sum((dec(e["reserved"]) for e in r["reserved"]), Decimal(0))
        parts.append(f"run {run_id} ({a.get('ticker') or 'its market not recorded'}, armed at {a.get('ts', 'an unrecorded time')}): "
                     f"{len(r['reserved'])} order(s) reserved, at most ${top} at their reservations")
    return "; ".join(parts)


def blockers(led: L.Ledger) -> list[str]:
    """Why no preview or arm may follow on this ledger, from the record and its agreement with the ledger. Files only."""
    try:
        items = entries(led.path)
    except RecordRefused as e:
        return [str(e) + ": nothing more is previewed or armed"]
    out = []
    if items:
        out.append(f"the pilot's record ({path_for(led.path)}) shows the initial pilot armed: {_described(items)}. Budgets never reset, "
                   "for this market or another, after a restart, or with a ledger deleted or restored from an earlier copy; a later run "
                   "needs a distinct, explicitly approved total budget, which this build does not offer")
    missing = lost(led, items)
    if missing:
        out.append(f"the ledger {led.path} does not hold {len(missing)} order(s) the pilot's record saw reserved (client order ids "
                   f"{', '.join(e['client_order_id'] for e in missing[:5])}): it is an earlier copy or was replaced, or the reservation "
                   "never committed; compare Kalshi's order history (the data key) and your off-machine note")
    if not items and (led.intents() or led.get_meta("pilot_armed")):
        out.append(f"the ledger {led.path} shows a pilot run that the pilot's record does not: the record was removed or replaced")
    return out


def armed(led: L.Ledger, *, run_id: str, ticker: str, account: str, env: str, preview_hash: str, caps: dict, ts: int,
          rehearsal: bool) -> None:
    """The approved run, once its authorization is consumed and before any permit exists. Raises on any failure."""
    items = entries(led.path)
    if items:
        raise RecordRefused(f"the pilot's record already shows {_described(items)}: no second run is armed")
    _append(led.path, dict(kind=ARMED, run_id=run_id, ticker=ticker, account=account, env=env, preview_hash=preview_hash,
                           caps={k: str(v) for k, v in caps.items()}, ts=int(ts), rehearsal=bool(rehearsal)))


def reserve(led: L.Ledger, intent: dict, scopes: dict, *, run_id: str, ticker: str) -> None:
    """Before an order's reservation is stored: the record must show this run armed for this market and agree with the
    ledger; then the line is written and synced. Raises RecordRefused, writing nothing, on any disagreement or failure,
    and when the caps refuse the reservation: the ledger's own cap check then refuses it as a normal cap stop, and if
    the ledger allowed what this check refused, the engine proves the order unsent and halts. Never fails open."""
    items = entries(led.path)
    mine = runs(items).get(run_id)
    if mine is None or mine["armed"] is None:
        raise RecordRefused(f"the pilot's record does not show run {run_id} armed: nothing is reserved")
    if mine["armed"].get("ticker") != ticker or intent.get("ticker") != ticker:
        raise RecordRefused(f"run {run_id} was armed for {mine['armed'].get('ticker')}, not {intent.get('ticker')}")
    others = [r for r in runs(items) if r != run_id]
    if others:
        raise RecordRefused(f"the pilot's record shows another run ({', '.join(others)}): nothing is reserved")
    missing = lost(led, items)
    if missing:
        raise RecordRefused(f"the ledger does not hold {len(missing)} order(s) the pilot's record saw reserved: nothing is reserved")
    seen = {e["intent_id"] for e in mine["reserved"]}
    extra = sorted({r["intent_id"] for r in led.intents() if r["run_id"] == run_id} - seen)
    if extra:
        raise RecordRefused(f"the ledger holds {len(extra)} order(s) of run {run_id} that the pilot's record does not: it was replaced")
    reserved = dec(intent["reserved"])
    for scope in scopes:
        cap = led.budget_cap(scope)
        if cap is None or led.charged(scope) + reserved > cap:
            raise RecordRefused(f"the budget {scope} cannot take ${reserved} more (cap {cap}, used {led.charged(scope)}): not recorded")
    _append(led.path, dict(kind=RESERVED, run_id=run_id, intent_id=intent["intent_id"], client_order_id=intent["client_order_id"],
                           ticker=ticker, side=intent.get("side"), reserved=str(reserved), ts=int(led.now())))


def summary(led: L.Ledger) -> dict:
    """What the record shows, for reports: its runs, their orders' client ids and reservations, and what the ledger lacks."""
    try:
        items = entries(led.path)
    except RecordRefused as e:
        return dict(path=path_for(led.path), readable=False, why=str(e))
    rs = runs(items)
    return dict(path=path_for(led.path), readable=True,
                runs={k: dict(armed=v["armed"], orders=[{x: e.get(x) for x in ("intent_id", "client_order_id", "ticker", "side", "reserved")}
                                                         for e in v["reserved"]]) for k, v in rs.items()},
                lost=[e["client_order_id"] for e in lost(led, items)])
