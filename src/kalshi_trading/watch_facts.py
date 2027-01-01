"""What one engine user's side tells the watcher (`kt watch facts`): a handful of closed facts, written every few seconds.

The watcher (`watch.py`) runs as a user of its own and can open no ledger. What it must know of one is said here, by a
small loop that runs AS the user that owns the ledgers (kt for the engine's folder, kt-exec for the sender's:
deploy/systemd/kt-watch-facts@.service), apart from every process it speaks of. So the facts go on when the sender, or a
one-off command, was killed in the middle of an order.

It opens the two ledgers that can hold a real order READ-ONLY and writes one small file for the watcher's group. What it
may say is closed (`watch.FIELDS`): yes or no, and times. Never an order, a count, a market, a side, a price, a value,
a signal, a result, an account, or the words of a halt. Nothing at all of paper, replay or rehearsal ledgers: it
never opens one. An order that is under way is not reported either, for that would show when the rule acts; only one
whose outcome is not known. Of an observation it says that one is open, and when each source's last data came.

A ledger it cannot read, or whose contents it does not understand, is never reported as quiet: one that can hold an order is
"not readable", and an observation's counts as open, with data of an unknown age.
"""
from __future__ import annotations

import json
import os
import time

from . import pilot_record, stage_b_record, watch
from .ledger import TERMINAL, UNKNOWN, Ledger
from .modes import shadow
from .money import dec

ORDER_LEDGERS = (stage_b_record.NAME, "pilot.db")      # the only files of a state folder that can hold a real order
OPEN_TOO_LONG_MS = 30_000                               # an order still open after this long is one whose outcome is not known
EVERY_S = 5


def stop_state(path: str) -> bool | None:
    """Whether the STOP switch is there. None: it could not be looked at. The engines take that as set, to be safe; the
    watcher must not, or it would believe a STOP that nobody has seen."""
    try:
        os.stat(path)
    except FileNotFoundError:
        return False
    except OSError:
        return None
    return True


def _recorded(folder: str, name: str, now_ms: int) -> set[str]:
    """The orders that the record beside the ledger saw, but for the newest: each is written there a moment before it is in
    the ledger. One of these that the ledger does not hold is an order whose outcome is not known."""
    if name == stage_b_record.NAME:
        seen = stage_b_record.witness_entries(folder)
    else:
        seen = [e for e in pilot_record.entries(os.path.join(folder, name)) if e["kind"] == pilot_record.RESERVED]
    return {e["intent_id"] for e in seen if _old(int(e["ts"]), now_ms)}


def _old(ts_ms: int, now_ms: int) -> bool:
    """Longer ago than an order under way can be: the engine reads its records for a few seconds and then gives up. `now_ms` is
    when this pass began, so an order made while it was reading is dated after it, and so is one whose process keeps to a clock
    that was since set back a little. That is an order under way. Dated further ahead, its age cannot be told: it counts as old."""
    return not -watch.CLOCK_STEP_MS <= now_ms - ts_ms <= OPEN_TOO_LONG_MS


def _one_ledger(f: dict, folder: str, name: str, now_ms: int) -> None:
    path = os.path.join(folder, name)
    if not os.path.lexists(path):
        if _recorded(folder, name, now_ms):                    # its record saw orders, and the ledger is gone
            f["orders"] = f["unknown"] = True
        return
    led = Ledger(path, readonly=True, clock=lambda: now_ms)
    try:
        if name == stage_b_record.NAME and (stage_b_record.marker(led) or {}).get("role") == stage_b_record.SUPERSEDED:
            return                                               # kept as a record, and halted for good by the migration: nothing to tell
        f["orders"] = True
        rows = led.intents()
        f["unknown"] |= bool(_recorded(folder, name, now_ms) - {r["intent_id"] for r in rows}) or any(
            r["status"] == UNKNOWN or _old(int(r["created_ts"] or 0), now_ms) for r in rows if r["status"] not in TERMINAL)
        f["halted"] |= bool(led.halted())
        f["approval"] |= bool(led.armed())
        armed, stopped = led.get_meta("pilot_armed"), led.get_meta("pilot_stopped")
        if armed and not stopped:
            f["run"], f["run_until_ms"] = True, int(json.loads(armed)["end_ts"])
        f["cutoff"] |= stopped == "cap"
        f["over_limit"] |= any(led.charged(b["scope"]) > dec(b["cap"]) for b in led.db.execute("SELECT scope, cap FROM budgets").fetchall())
    finally:
        led.close()


def _observation(f: dict, folder: str, now_ms: int) -> None:
    path = os.path.join(folder, "shadow.db")
    if not os.path.lexists(path):
        return
    led = Ledger(path, readonly=True, clock=lambda: now_ms)
    try:
        f["observing"] = shadow.active(led) is not None
    finally:
        led.close()
    if f["observing"]:
        with open(os.path.join(folder, "shadow", "status.json"), encoding="utf-8") as fh:      # the feed owner's own, once a minute
            st = json.load(fh)
        f["feeds"] = {s: int(st["last_data_ms"][s]) for s in watch.SOURCES if s in st["last_data_ms"]}
        f["feeds_at_ms"] = int(st["at_s"]) * 1000


def facts(side: str, folder: str, world: watch.World) -> dict:
    now = world.wall_ms()
    f = dict(form=watch.FORM, side=side, boot_id=world.boot_id(), written_ms=now, mono_ms=world.mono_ms(), stop=stop_state(os.path.join(folder, "STOP")),
             orders=False, readable=True, unknown=False, halted=False, approval=False, run=False, run_until_ms=None, cutoff=False, over_limit=False,
             observing=False, feeds_at_ms=None, feeds={})
    for name in ORDER_LEDGERS:
        try:
            _one_ledger(f, folder, name, now)
        except Exception:  # noqa: BLE001 - whatever it was: nobody can vouch for the orders in it
            f["orders"], f["readable"] = True, False
    try:
        _observation(f, folder, now)
    except Exception:  # noqa: BLE001 - its ledger, or what its feed owner says: open for all anybody knows, and how old its data is is not known
        f["observing"], f["feeds"], f["feeds_at_ms"] = True, {}, None
    return f


def loop(side: str, *, lib: str | None = None, out: str | None = None, world: watch.World | None = None, sleep=time.sleep, passes: int | None = None) -> int:
    """`kt watch facts --side <user>`: until systemd ends it. Started as that user; its folder in /run was made by systemd
    and hands every file to the watcher's group."""
    world = world or watch.World()
    folder, target = os.path.join(lib or world.LIB, side, "state"), os.path.join(out or world.FACTS, side, "facts.json")
    n = 0
    while passes is None or n < passes:
        try:
            watch.write_whole(target, json.dumps(facts(side, folder, world), sort_keys=True), 0o640)
        except OSError as e:                                     # not written: the watcher finds the last ones too old
            print(json.dumps(dict(kind="fault", type=type(e).__name__)), flush=True)
        n += 1
        sleep(EVERY_S)
    return 0
