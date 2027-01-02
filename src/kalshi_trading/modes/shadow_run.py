"""`kt shadow run`: the one process that holds an armed shadow run. READ-ONLY.

It begins only what the owner armed (`kt shadow preview`, then `kt shadow arm`), for the key, subaccount and
environment that authorization is bound to, and it begins it once: a later start of the same run is a restart, which
goes on only if the authorization itself says it may resume. The run has begun when its sources are about to be
attached; a start that failed before that (the strategy process, the spot record) read nothing and is not the
beginning. It ends when it is told to (SIGTERM, SIGINT), when the
STOP switch appears, when `kt disarm` ends the run, when the authorization's window is over, or, for good, when a permission
it stands on ends, is revoked or comes to a closed interval (`permissions.py`). The exchange client is
held through `shadow.ReadOnlyApi` and no write permit exists here; nothing in this file can lead to an order.

A paper run let in before its newest spot minutes are on record (`pilot_live.entry_inputs`) starts WAITING: no market is
begun. Every `WATCH_EVERY_S` seconds the gate it was let in by is asked again, whole: every input ready and nothing left
to wait for ends the wait; only minutes missing goes on with it; anything else ends the run for good.

A BLIND observation (`modes/blind.py`) starts and resumes only with the sealing key its owner approved. Once it has begun,
whatever it prints, records or raises is of the closed list: the reasons it ended for are fixed words, and an error is its type.

NEVER RUN AGAINST A HOST by this engine. Tests call `start` with fake transports (`**fakes` goes on to
`series.live_run`); with KT_OFFLINE=1 every source refuses.
"""
from __future__ import annotations

import fcntl
import json
import os
import signal
import threading
import time

from .. import fivepm, guards, permissions, stopping
from .. import ledger as L
from . import blind, series, shadow

WATCH_EVERY_S = 5                           # the STOP switch and the run's record are looked at this often; so is the watchdog fed
LOG_EVERY_S = 600                           # one line for the journal this often; the detail is in shadow/status.json
NOT_ARMED = "no shadow run is authorized on this ledger (none armed, or ended, or its window is over): `kt shadow preview`, then `kt shadow arm`"


def _line(a, second: int) -> str:
    """One line for the journal: that the run is alive, what it has counted and whether its feed is healthy."""
    if a.run.sealer is not None:
        return blind.line(a, second)
    r, p = a.run.report(), a.pump.report()
    return json.dumps(dict(shadow_run=r["run_id"], phase=r["phase"], at_s=second, counts=r["counts"], markets_running=r["markets_running"], feed=r["feed"],
                           sources_ended=sorted(p["ended"]), reconnections=p["reconnections"], can_send_orders=False,
                           **({"waiting": r["waiting"]} if "waiting" in r else {})), sort_keys=True, default=str)


def still_waits(state_dir: str, artifacts_dir: str, now_s: int, permits: tuple | None = None) -> dict | None:
    """What a paper run in the waiting state still waits for at `now_s`; None: nothing, every gate is met. Raises
    `shadow.ShadowBlocked` when any gate is not met for another reason; and `permissions.CannotTell` when whether the
    permissions stand cannot be read at this moment, which says nothing of them. The whole gate the process was let in by,
    on files as they are now: the permissions, the approval, parity, and every input from the shadow runs' own records with
    their own validity (`pilot_live.HEALTHY_WITHIN_S`)."""
    from . import pilot_live
    permits = shadow.permits_for("paper") if permits is None else permits
    control = L.Ledger(os.path.join(state_dir, "control.db"), readonly=True)
    try:
        try:
            permissions.require(control, permits)
        except permissions.CannotTell:
            raise
        except guards.NotReleased:
            pass                                                 # `require_ready` says it, beside whatever else is not met
        inputs = pilot_live.entry_inputs(state_dir, now_s)
        shadow.require_ready(control, artifacts_dir, inputs, phase="paper", permits=permits)
        return shadow.waits_for(inputs)
    finally:
        control.close()


def start(*, state_dir: str, artifacts_dir: str, connect_api, fees, stop_file: str, repo_root: str | None = None, notify=None,
          halt: threading.Event | None = None, signals: bool = True, say=None, evaluator: dict | None = None, seal_key: str | None = None,
          **fakes) -> dict:
    """Run the armed shadow run until it ends; returns its last status with `ended` saying why. Every refusal is
    raised (`shadow.ShadowBlocked`, `guards.NotReleased`) before anything connects. `connect_api()` gives the exchange
    client (it is called only after every gate has passed); `notify` is given systemd's READY, WATCHDOG and STOPPING;
    `say` is given a line when the run begins and one every `LOG_EVERY_S` seconds (printed, for the journal).
    `evaluator` is the `[pilot]` settings of the pilot's evaluator (`{"socket_path", "publish_dir"}`, or None): it runs
    when the owner's authorization showed it, and a run whose authorization and configuration disagree is refused. `seal_key` is
    the configuration's sealing key, which a blind observation's authorization must name."""
    notify = notify or (lambda msg: None)
    say = say or (lambda line: print(line, flush=True))
    halt = halt or threading.Event()
    extra = fakes.pop("on_ready", None)
    lock = open(os.path.join(state_dir, "shadow.lock"), "a+")
    control = led = None
    begun: dict = {"assembly": None}                             # from a blind run's beginning on, no error leaves here in its own words
    closed = None
    try:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise shadow.ShadowBlocked("another shadow process holds the lock: one run, one process") from None
        if os.path.exists(stop_file):
            raise shadow.ShadowBlocked("the STOP switch is set: nothing starts while it exists")
        control_path, shadow_path = os.path.join(state_dir, "control.db"), os.path.join(state_dir, "shadow.db")
        if not os.path.exists(shadow_path):
            raise shadow.ShadowBlocked(NOT_ARMED)
        control = L.Ledger(control_path, readonly=True) if os.path.exists(control_path) else None
        led = L.Ledger(shadow_path, **({"clock": fakes["clock"]} if fakes.get("clock") is not None else {}))
        permit = shadow.active(led)
        if permit is None:
            raise shadow.ShadowBlocked(NOT_ARMED)
        if permit.evaluator and evaluator is None:
            raise shadow.ShadowBlocked("this run's authorization shows the pilot's evaluator, and the configuration has none ([pilot] "
                                       "evaluator = true): set it, or preview a run without it")
        if evaluator is not None and not permit.evaluator:
            raise shadow.ShadowBlocked("the configuration asks for the pilot's evaluator, and this run's authorization did not show one: "
                                       "preview again")
        blind.agreed(permit, seal_key)
        if permit.blind:                                         # before it holds anything the rule answers: systemd ends a process that hangs in a
            blind.keep_in_memory()                               # way that would otherwise leave its memory on the disk, in clear
        restart = led.get_meta("shadow_started") is not None
        observed = None
        if permit.phase == "paper":                              # what the observe phase's own record shows, files only
            from . import pilot_live
            observed = pilot_live.entry_inputs(state_dir, (fakes["clock"]() // 1000) if fakes.get("clock") is not None else int(time.time()))
        waits_for = shadow.waits_for(observed)                   # the newest spot minutes, when they are all it lacks: the run starts waiting
        if restart:
            permit = shadow.resume(control, led, artifacts_dir, observed)   # ends the run for good unless its authorization allows resuming
        else:
            shadow.require_ready(control, artifacts_dir, observed, phase=permit.phase,
                                 permits=shadow.permits_for(permit.phase, evaluator=permit.evaluator, blind=permit.blind))
        opened = shadow.stands(control, led, permit)             # the permissions themselves: others than it was armed or last ran under end it
        api = connect_api()
        if (api.env, getattr(api, "account", None)) != (permit.env, permit.account):
            raise shadow.ShadowBlocked("the authorization is bound to another key, subaccount or environment: after a credential change "
                                       "shadow needs a new preview and phrase")
        if control is not None:
            control.close()
            control = None
        why = {"ended": None}

        def on_ready(a):
            # The run begins HERE, once: everything local is in place (the strategy process, the spot record, the
            # assembly) and the sources are about to be attached. A start that failed before this point connected
            # to nothing and read nothing, so it is not the run's one beginning and may be tried again.
            begun["assembly"] = a
            gone = a.run.opened.follows(opened)
            if gone is not None:
                raise permissions.NotPermitted(gone)
            shadow.stands_on(led, permit.run_id, a.run.opened)
            if not restart:
                led.set_meta("shadow_started", led.now())
            waiting = {} if waits_for is None else {"waiting_for": waits_for}
            lacks = None if a.backfill is None else shadow.left_out(os.path.join(state_dir, "spot-minutes.db"), a.backfill.earliest_s, led.now() // 1000,
                                                                    a.run.opened.closed)
            if lacks is not None:                                # said at once: the rule is without a value for a week after the last of them
                waiting["spot_minutes_nobody_asks_for"] = lacks
            if waits_for is not None:
                a.run.hold_back(waits_for)
            led.journal("shadow_process_started", {"run_id": permit.run_id, "phase": permit.phase, "restart": restart, **waiting})
            say(json.dumps(dict(shadow_run=permit.run_id, phase=permit.phase, series=permit.series, began="after a restart" if restart else "now",
                                until_ts=permit.end_ts, can_send_orders=False, **waiting, **({"blind": True} if permit.blind else {})), sort_keys=True))

            def watch(second: int) -> None:                      # in the pump's thread, which is this one (`Assembly.seen`)
                if second % LOG_EVERY_S == 0:
                    say(_line(a, second))
                if second % WATCH_EVERY_S:
                    return
                notify("WATCHDOG=1")
                if why["ended"]:                                 # a process some seconds behind still works through them: the first reason stays
                    halt.set()
                    return
                now = shadow.active(led)
                if os.path.exists(stop_file):
                    why["ended"] = "the STOP switch was set"
                elif now is None or now.run_id != permit.run_id:
                    why["ended"] = "the run was ended (`kt disarm`), or its window is over"
                elif a.run.waiting is not None:
                    wait_on(second)
                if why["ended"]:
                    halt.set()

            def wait_on(second: int) -> None:
                try:
                    left = still_waits(state_dir, artifacts_dir, second, a.run.permits)
                except permissions.CannotTell:                   # it says nothing of them: looked at again in a few seconds
                    return
                except shadow.ShadowBlocked as e:                # for good: what the paper phase rests on does not hold any more
                    why["ended"] = f"the wait for the newest spot minutes is over: {e}"
                    shadow.end(led, why["ended"])
                    return
                if left is None:
                    a.run.begin(second)
                    done = {"run_id": permit.run_id, "every_gate_met_at_s": second, "markets_begin_from_s": a.run.not_before}
                    led.journal("shadow_wait_over", done)
                    say(json.dumps(dict(shadow_wait_over=done, can_send_orders=False), sort_keys=True))
                else:
                    a.run.waiting = left
            a.seen.append(watch)
            notify("READY=1")
            if extra is not None:
                extra(a)

        def on_signal(*_):
            why["ended"] = why["ended"] or stopping.BY_SIGNAL
            stopping.ask(halt)
        if signals:
            for sig in (signal.SIGTERM, signal.SIGINT):
                try:
                    signal.signal(sig, on_signal)
                except ValueError:                               # not the main thread (tests)
                    pass
        try:
            status = series.live_run(permit=permit, control_path=control_path, shadow_ledger=led, artifacts_dir=artifacts_dir, state_dir=state_dir,
                                     api=shadow.ReadOnlyApi(api), fees=fees, halt=halt, repo_root=repo_root, on_ready=on_ready,
                                     evaluator=evaluator if permit.evaluator else None, **fakes)
        except shadow.ShadowBlocked:
            if led.now() < permit.end_ts:                        # refused for another reason: a fault, not the natural end
                raise
            why["ended"] = blind.WINDOW_OVER
            status = _last_of(state_dir, permit)
        except guards.NotReleased as e:
            if led.get_meta("shadow_started") is None:           # refused before the run began: the whole answer
                raise
            if isinstance(e, permissions.CannotTell):            # nobody ended it: the run stays on record, and may be started again
                raise shadow.GateUnread(f"{e}"[:300]) from None
            # Its permission ended, was revoked or came to a closed interval: the run is over for good. Another permission, or
            # the end of the interval, never brings it back: that takes a new preview and a new arm.
            why["ended"] = blind.PERMISSION_OVER if permit.blind else f"its permission closed: {e}"[:300]
            shadow.end(led, why["ended"])
            status = _last_of(state_dir, permit)
        finally:
            notify("STOPPING=1")
        if begun["assembly"] is not None and begun["assembly"].unwritten is not None:    # over, for good where its permission ended, and on record as
            raise begun["assembly"].unwritten                                            # that; but the last of its own files is not there: no success
        ended = why["ended"] or "stopped"
        led.journal("shadow_process_stopped", {"run_id": permit.run_id, "why": ended})
        return dict(status, ended=ended, restart=restart)
    except BaseException as e:
        if led is not None and led.get_meta("shadow_started") is None and not isinstance(e, guards.IsolationError):
            try:                                                 # a fault before the run began: on record, and the run is still to begin
                led.journal("shadow_process_failed_before_it_began", {"error": f"{type(e).__name__}: {e}"[:300]})
            except Exception:  # noqa: BLE001 - the record is a courtesy; the fault itself is what is raised
                pass
        if begun["assembly"] is None or begun["assembly"].run.sealer is None:
            raise
        closed = blind.closed(e, begun["assembly"].run.sealer)
    finally:
        for x in (control, led):
            if x is not None:
                x.close()
        lock.close()
    raise closed                                                 # out here it carries neither the error it stands for nor its traceback


def _last_of(state_dir: str, permit) -> dict:
    """The last status written, for the end of a run; a blind run's own alone, and only the closed list of it."""
    last = _last_status(state_dir)
    if permit.blind:
        mine = (last or {}).get("run_id") == permit.run_id
        return blind.shown(last) if mine else {"run_id": permit.run_id, "phase": permit.phase, "blind": True, "can_send_orders": False}
    return last or {"run_id": permit.run_id, "phase": permit.phase, "can_send_orders": False}


def _last_status(state_dir: str) -> dict | None:
    path = os.path.join(state_dir, "shadow", "status.json")
    try:
        with open(path) as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return None


def status(state_dir: str, now_s: int) -> dict:
    """What is on record, read from files only: the run and its authorization, the last status the process wrote,
    and how much of the spot record the clock would be given now. No network; nothing is written. `now_s` judges all
    of it, the run's window too (the command hands the machine's clock; only a test hands another)."""
    from ..strategy_a import store
    out: dict = {"shadow_run": None, "can_send_orders": False}
    path = os.path.join(state_dir, "shadow.db")
    if os.path.exists(path):
        led = L.Ledger(path, readonly=True, clock=lambda: int(now_s) * 1000)
        try:
            run, raw = shadow.active(led), led.get_meta("shadow_run")
            out["shadow_run"] = run and dict(run_id=run.run_id, phase=run.phase, env=run.env, end_ts=run.end_ts, resume_after_restart=run.resume_after_restart,
                                             **({"blind": True} if run.blind else {}))
            out["last_run_on_record"] = json.loads(raw)["run_id"] if raw else None
            out["ended"] = led.get_meta("shadow_ended")
            out["a_process_has_begun_it"] = led.get_meta("shadow_started") is not None
        finally:
            led.close()
    last = _last_status(state_dir)
    if last is not None and last.get("blind"):
        out["last_status_written"] = dict(blind.shown(last), age_s=now_s - int(last["at_s"]) if last.get("at_s") is not None else None)
    elif last is not None:
        out["last_status_written"] = {k: last.get(k) for k in ("run_id", "phase", "at_s", "stopped", "waiting", "counts", "feed", "markets_running", "markets_left_unreported",
                                                                "strategy_process", "contract_check", "paper", "what_this_is", "five_pm_exclusion") if k in last}
        p = last.get("pump") or {}
        out["last_status_written"]["connections"] = {k: p.get(k) for k in ("connections", "reconnections", "ended", "late_seconds", "late_handoffs",
                                                                          "numbering_breaks", "worst_handoff_ms") if k in p}
        out["last_status_written"]["age_s"] = now_s - int(last["at_s"]) if last.get("at_s") is not None else None
    minutes = os.path.join(state_dir, "spot-minutes.db")
    if os.path.exists(minutes):
        st = store.MinuteStore(minutes, readonly=True)
        try:
            out["spot_record"] = st.coverage(now_s)
        finally:
            st.close()
    return out


def report(state_dir: str, run_id: str | None = None, *, markets: bool = False) -> dict:
    """The markets a shadow run reported (`<state>/shadow/<run id>.markets.jsonl`), summed. Files only. A blind observation has
    no such file: its answer is that it is blind and how many records are sealed (`blind.report`), whatever is asked of it."""
    folder, blinded = os.path.join(state_dir, "shadow"), False
    if run_id is None:
        path = os.path.join(state_dir, "shadow.db")
        if os.path.exists(path):
            led = L.Ledger(path, readonly=True)
            try:
                raw = led.get_meta("shadow_run")
            finally:
                led.close()
            on_record = json.loads(raw) if raw else {}
            run_id, blinded = on_record.get("run_id"), bool(on_record.get("blind"))
    on_disk = sorted(f[:-len(".markets.jsonl")] for f in (os.listdir(folder) if os.path.isdir(folder) else []) if f.endswith(".markets.jsonl"))
    if run_id is None:
        return {"markets": 0, "note": "no shadow run is on record", "runs_with_reports_on_disk": on_disk, "can_send_orders": False}
    if not all(c.isalnum() or c in "-_" for c in run_id):
        raise ValueError("a run id is letters, digits, '-' and '_'")
    sealed = os.path.join(folder, f"{run_id}.sealed")
    if os.path.isdir(sealed) or blinded:
        return blind.report(run_id, sealed)
    rows = series.read_markets(os.path.join(folder, f"{run_id}.markets.jsonl"))
    out = dict(series.summarize(rows), run_id=run_id, runs_with_reports_on_disk=on_disk, can_send_orders=False)
    last = _last_status(state_dir)                               # the 5 pm policy and, from the process's last status, its counts only
    out["five_pm_exclusion"] = dict(fivepm.statement(), counts_in_the_last_status_written=((last or {}).get("five_pm_exclusion") or {}).get("counts"))
    if markets:
        out["each_market"] = rows
    return out
