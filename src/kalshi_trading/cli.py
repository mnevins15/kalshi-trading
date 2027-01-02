"""Operator CLI. `kt --help`.

Nothing here trades by default. Production is reached in stages:
  Stage A  `prod read-check`      authenticated, READ-ONLY (needs production.read_enabled), once per key:
                                  `--key data` (read scopes only) and `--key execution` (exactly read + write::trade)
  Stage B  `prodcheck execute`    the only command that can move real money: needs prodcheck.enabled, the
                                  execution key, its passing Stage A within 24h, a fresh preview and the exact
                                  approval phrase
  Stage C  the BTC pilot          blocked until release, import, parity, shadow and a reconciled Stage B
"""
from __future__ import annotations

import argparse
import glob
import json
import os
import re
import signal
import sqlite3
import sys
import threading
from contextlib import contextmanager

from . import guards, importer, owner_terminal, permissions, qualify, reconcile, stage_b_record, stage_b_switch, stopping
from .engine import PermitError
from .exchange import ExchangeError
from .fees import FeeBook
from .ledger import NON_TERMINAL, REJECTED, TERMINAL, UNSENT, Ledger, LedgerError, SingleWriterError, is_ledger
from .money import dec

DEFAULT_FIXTURE = os.path.join(os.path.dirname(__file__), "..", "..", "fixtures", "synthetic", "basic.json")


_SWITCHES = (("prodcheck", "enabled"), ("production", "read_enabled"), ("pilot", "enabled"), ("pilot", "evaluator"), ("backfill", "enabled"),
             ("fee_schedule", "membership_confirmed"), ("timing_diagnostic", "enabled"), ("options_diagnostic", "enabled"),
             ("options_health", "enabled"))
PILOT_SOCKET = "/run/kt-pilot/pilot.sock"        # the isolated sender listens here (made by `sudo kt-pilot-start`, mode 2750 kt-exec:kt)
PILOT_PUBLISHED = "/var/lib/kt/state/published"  # the feed owner's evidence for the sender (2750 kt:kt, made by the migration; kt-exec is in group kt)


CONFIG_FILE = "_config_file"   # set by `_read_cfg`, never by the file: the instance it read (`stage_b_switch.read`)


def _evaluator(cfg) -> dict | None:
    """The pilot's evaluator settings, when `[pilot] evaluator = true` (off by default)."""
    p = cfg["pilot"]
    if p.get("evaluator") is not True:
        return None
    return {"socket_path": str(p.get("socket", PILOT_SOCKET)), "publish_dir": str(p.get("publish_dir", PILOT_PUBLISHED))}


def _read_cfg(path) -> dict:
    """The configuration file over the defaults, and nothing else (no folder is made). A switch is on only when it is
    the TOML boolean `true`: a quoted "false", a 1 or any other value is an error here, before any command runs,
    because code that asked only whether the value was "truthy" would have read each of them as on."""
    cfg = {"state_dir": "state", "artifacts_dir": "artifacts", "fees": [], "fee_schedule": {}, "account": {},
           "prodcheck": {"enabled": False}, "production": {"read_enabled": False}, "pilot": {"enabled": False}, "backfill": {"enabled": False},
           "timing_diagnostic": {"enabled": False}, "options_diagnostic": {"enabled": False, "server_region": ""},
           "options_health": {"enabled": False, "server_region": ""}, "blind": {}}
    loaded = None
    if path:
        # One open: the settings parsed and the file instance Stage B's switch is bound to (`stage_b_switch`) are the same.
        try:
            data, ident = stage_b_switch.read(path)
        except stage_b_switch.SwitchError as e:
            if isinstance(e.__cause__, OSError):        # it cannot be opened: its own error, as before (a missing file
                raise e.__cause__ from None             # is a FileNotFoundError to every caller that names it)
            raise ValueError(f"configuration: {e}") from e
        parsed = stage_b_switch.parse(data)
        if CONFIG_FILE in parsed:
            raise ValueError(f"configuration: the top-level key {CONFIG_FILE} is reserved")
        cfg.update(parsed)
        loaded = dict(path=os.path.realpath(path), identity=ident)
    cfg[CONFIG_FILE] = loaded
    for table, key in _SWITCHES:
        if not isinstance(cfg.get(table), dict):
            raise ValueError(f"configuration: [{table}] must be a table")
        if key in cfg[table] and not isinstance(cfg[table][key], bool):
            raise ValueError(f"configuration: [{table}] {key} must be true or false, written without quotes; it is {cfg[table][key]!r}. "
                             "Nothing is switched on by a value that is not exactly true")
    if not isinstance(cfg["blind"], dict) or not all(k == "seal_public_key" and isinstance(v, str) for k, v in cfg["blind"].items()):
        raise ValueError("configuration: [blind] holds one setting, seal_public_key, a text in quotes: the PUBLIC key a blind observation is "
                         "sealed to. A private key has no place on this machine")
    if "record_pointer" in cfg and not (isinstance(cfg["record_pointer"], str) and os.path.isabs(cfg["record_pointer"])):
        raise ValueError(f"configuration: record_pointer must be an absolute path in quotes; it is {cfg['record_pointer']!r}")
    if not isinstance(cfg.get("state_must_exist", False), bool):
        raise ValueError(f"configuration: state_must_exist must be true or false, written without quotes; it is {cfg['state_must_exist']!r}")
    return cfg


def _switch(path, table: str, key: str) -> bool:
    """One switch, read from the configuration file as it is NOW (a long run asks before every request)."""
    return _read_cfg(path)[table].get(key) is True


def _cfg(path):
    cfg = _read_cfg(path)
    if cfg.get("state_must_exist") and not os.path.isdir(cfg["state_dir"]):
        # a server: persistent storage that is not there is an error, never a fresh, empty ledger
        raise RuntimeError(f"the state folder {cfg['state_dir']} is missing; nothing is created in its place (state_must_exist)")
    os.makedirs(cfg["state_dir"], exist_ok=True)
    return cfg


def _p(obj):
    print(json.dumps(obj, indent=2, default=str, sort_keys=True))


def _db(cfg, name, **kw):
    """A ledger of the state folder. Stage B's (prodcheck.db) is opened in the folder of this user's side, and is
    opened to be written only when it is THE record (`stage_b_record`): asked before the file is opened (so a record
    that is missing is never made anew) and again once the writer lock is held (the migration takes the same lock)."""
    if name != stage_b_record.NAME:
        return Ledger(os.path.join(cfg["state_dir"], name), **kw)
    write = not kw.get("readonly")
    path = os.path.join(_check_state(cfg, write=write), name)
    led = Ledger(path, **kw)
    if write:
        try:
            stage_b_record.require(path, sender_side=_sender_side(cfg))
        except BaseException:
            led.close()
            raise
    return led


def _sender_side(cfg) -> bool:
    """Is this process the isolated sender's user (it owns `[pilot] sender_state_dir`)?"""
    other = cfg["pilot"].get("sender_state_dir")
    if not other:
        return False
    try:
        return os.stat(str(other)).st_uid == os.getuid()
    except OSError:
        return False


def _check_state(cfg, *, write: bool = False) -> str:
    """Where the execution key's records live: the isolated sender's own folder once the server is migrated
    (`[pilot] sender_state_dir`, user kt-exec: both keys' Stage A, Stage B and the pilot's ledger) for the user who
    owns that folder, else the state folder, as before. `write`: the ledger there must also be Stage B's record, as
    the root-owned pointer and the ledger's own marker both say (`stage_b_record`), or `RecordRefused` is raised and
    nothing is written: one record, never a second one beside it."""
    side = _sender_side(cfg)
    folder = str(cfg["pilot"]["sender_state_dir"]) if side else str(cfg["state_dir"])
    if write:
        stage_b_record.require(os.path.join(folder, stage_b_record.NAME), sender_side=side)
    return folder


def _stop_files(cfg) -> list[str]:
    """Every STOP switch an order of this process obeys: the feed owner's and, once configured, the isolated
    sender's. Each one that cannot be examined counts as set (`guards.stop_set`)."""
    out = [_stop_file(cfg)]
    other = cfg["pilot"].get("sender_state_dir")
    if other:
        out.append(os.path.join(str(other), "STOP"))
    return out


def _refuse_if_not_record(cfg, path: str) -> None:
    """For a command handed a ledger path: a Stage B ledger that is not the record takes no change; any ledger marked
    superseded takes none either."""
    if os.path.basename(path) == stage_b_record.NAME:
        other = cfg["pilot"].get("sender_state_dir")
        side = bool(other) and _sender_side(cfg) and os.path.realpath(os.path.dirname(os.path.abspath(path))) == os.path.realpath(str(other))
        stage_b_record.require(path, sender_side=side)
    if os.path.exists(path) and is_ledger(path):
        led = Ledger(path, readonly=True)
        try:
            stage_b_record.refuse_if_superseded(led)
        finally:
            led.close()


def _owned_state_dirs(cfg) -> list[str]:
    """The state folders this command acts on for `kt stop` and `kt disarm`: the feed owner's and, once configured,
    the isolated sender's. A folder of another user is that user's to stop (`kt-emergency-stop` runs both); a folder
    that does not exist yet is left alone, except the main one."""
    out = [cfg["state_dir"]]
    other = cfg["pilot"].get("sender_state_dir")
    if other and os.path.realpath(str(other)) != os.path.realpath(cfg["state_dir"]):
        out.append(str(other))
    mine = []
    for i, d in enumerate(out):
        try:
            if os.stat(d).st_uid == os.getuid():
                mine.append(d)
        except FileNotFoundError:
            if i == 0:
                mine.append(d)
        except OSError:
            pass
    return mine


def _sender_link(cfg) -> dict:
    """The isolated sender's side of the link and its folders: `[pilot] socket`, `publish_dir`, `peer_user` (the feed
    owner's user, kt; offline tests may leave it out: this process's own), `peer_unit` (optional, kt-shadow.service)."""
    import pwd
    p = cfg["pilot"]
    peer = p.get("peer_user")
    if peer is None and guards.offline():
        uid = os.getuid()
    else:
        try:
            uid = pwd.getpwnam(str(peer or "kt")).pw_uid
        except KeyError:
            raise guards.IsolationError(f"the feed owner's user {peer or 'kt'!r} does not exist on this machine") from None
    return dict(state_dir=_check_state(cfg), feed_state_dir=cfg["state_dir"], published_dir=str(p.get("publish_dir", PILOT_PUBLISHED)),
                socket_path=str(p.get("socket", PILOT_SOCKET)), peer_uid=uid, peer_unit=p.get("peer_unit"))


def _clocks():
    """The sender's timeline (`SteadyClock`) and its clients' clock in seconds, both moved by the offline tests'
    clock offset alone (`guards.test_clock_offset_ms`: refused unless offline)."""
    import time as _t
    from .strategy_a.pump import SteadyClock
    off = guards.test_clock_offset_ms()
    if not off:
        return SteadyClock(), None
    return SteadyClock(wall_ns=lambda: _t.time_ns() + off * 1_000_000), (lambda: _t.time() + off / 1000)


def _fees(cfg):
    return FeeBook.from_config(cfg["fees"], cfg["fee_schedule"])


def _connect(cfg, env, role="data", **kw):
    """A client holding ONE key. Everything reads with the data key (read scopes only); only the commands that sign with
    the execution key load it: Stage A of that key, Stage B's preview and execute, and the pilot's preview and run
    (`keyscope.py`, `modes/pilot_keys.py`). `kw`: `execution_signs=False` for a read-only command on its ledger."""
    from . import kalshi_client
    return kalshi_client.connect(env, subaccount=int(cfg["account"].get("subaccount", 0)), role=role, **kw)


def _stop_file(cfg):
    return os.path.join(cfg["state_dir"], "STOP")


def cmd_replay(a, cfg):
    from . import measure
    from .modes import replay
    fx = replay.load_fixture(a.fixture)
    r = replay.run_replay(fx, cfg["state_dir"], simulate_actual=a.simulate_actual, artifacts_dir=cfg["artifacts_dir"])
    print(f"MODE: replay (offline)   fixture: {r['label']}\nMODEL PIN: {r['model_pin']}")
    print(f"decisions={r['n_decisions']} signals={r['n_signals']} pilot_stopped={r['pilot_stopped']} ledger={r['ledger_path']}")
    print(reconcile.render(r["reconciliation"]))
    print(measure.render(r["measurement"]))
    gate = replay.parity_gate(False, {"match": True}, {"match": True}, False)
    print("BTC PARITY: NOT VERIFIED\n  - " + "\n  - ".join(gate["blockers"]))
    return 0 if r["reconciliation"]["reconciled"] else 1


def cmd_import(a, cfg):
    if a.expected:
        expected = a.expected
    else:
        if not os.path.exists(a.expected_file):
            print(f"REFUSED: no separately supplied digest at {a.expected_file}. Nothing was opened.")
            return 2
        with open(a.expected_file) as fh:
            expected = fh.read()
    os.makedirs(cfg["artifacts_dir"], exist_ok=True)
    rec = importer.import_archive(a.zip, expected, cfg["artifacts_dir"])
    _p(rec)
    print("\nNext: read STRATEGY.md and RESEARCH_NOTES.md in the extracted directory, review the findings above,\n"
          "then `kt approve-model --digest <outer_sha256> --reviewed-by <name>`. No archive code has been executed.")
    return 0


def _expected_line(a):
    """The separately supplied digest line, from --expected or --expected-file; None if neither was given."""
    if a.expected:
        return a.expected
    if not a.expected_file or not os.path.exists(a.expected_file):
        return None
    with open(a.expected_file) as fh:
        return fh.read()


def cmd_import_handoff(a, cfg):
    """An OPERATIONAL handoff (documents about research's data collection): digest first, then its documents written
    with every numeral masked. Nothing in it is run, imported or approved; a file whose path names December 2026, or
    that looks as if it held a credential, is not written at all."""
    expected = _expected_line(a)
    if expected is None:
        print("REFUSED: no separately supplied digest (--expected \"EXPECTED_SHA256=...\" or --expected-file). Nothing was opened.")
        return 2
    os.makedirs(cfg["artifacts_dir"], exist_ok=True)
    rec = importer.import_handoff(a.zip, expected, cfg["artifacts_dir"], outer_digest_only=a.outer_digest_only)
    brief = {k: rec[k] for k in ("kind", "outer_sha256", "masked_copies", "status", "manifest", "entries", "files_written_masked",
                                 "files_left_in_the_archive", "left_because_the_path_names_the_period", "left_because_of_a_credential",
                                 "top_level", "files_naming_the_period")}
    _p(brief)
    for x in rec["left_in_the_archive"]:
        print(f"LEFT IN THE ARCHIVE  {x['path']}  ({x['bytes']} bytes): {x['why']}")
    print(f"\nRecord: {os.path.join(cfg['artifacts_dir'], 'HANDOFF_RECORD-' + rec['outer_sha256'][:16] + '.json')}\n"
          "Every numeral in the masked copies is '#'. Read all of them first; open a file with its numbers only with\n"
          "`kt handoff-open`, one at a time, when its masked copy shows documentation, code or configuration.\n"
          "Nothing from the archive was executed, and nothing in that folder is imported or approved by the engine.")
    return 0


def cmd_handoff_open(a, cfg):
    """One file of an imported handoff, written again with its numerals except in the blocks that name December 2026
    or the protected period. Digest first; only a file the import wrote masked; only once; only with a reason."""
    expected = _expected_line(a)
    if expected is None:
        print("REFUSED: no separately supplied digest (--expected \"EXPECTED_SHA256=...\" or --expected-file). Nothing was opened.")
        return 2
    log = importer.open_handoff_file(a.zip, expected, cfg["artifacts_dir"], a.path, a.reason)
    _p({k: log[k] for k in ("path", "kind", "lines", "lines_kept_masked", "kept_masked", "written_to", "reason")})
    print("\nOpened for reading. Blocks that name December 2026, the protected period or the 5 pm study are still masked\n"
          "(a JSON document that names them, whole); if what is shown reports the protected period anyway, stop reading\n"
          "it and tell the owner. Nothing was run.")
    return 0


def cmd_approve(a, cfg):
    if a.real_money:
        _p(importer.approve_real_money(cfg["artifacts_dir"], a.digest, a.statement, a.reviewed_by))
        print("\nRecorded. This arms nothing: the pilot's own permission, parity, healthy shadow operation, a reconciled\n"
              "Stage B and the single-use pilot authorization are all still required.")
        return 0
    _p(importer.approve(cfg["artifacts_dir"], a.digest, a.reviewed_by, statement=a.statement, recorded_by=a.recorded_by))
    print("\nApproved for infrastructure development, offline replay and paper trading ONLY. This does not release the\n"
          "protected window and does not permit real-money trading of the strategy. Next: `kt parity` (the complete run).")
    return 0


def cmd_model_summary(a, cfg):
    from .strategy_a import client
    text = client.approval_summary(cfg["artifacts_dir"], a.digest)
    with open(os.path.join(cfg["artifacts_dir"], "MODEL_APPROVAL_SUMMARY.txt"), "w") as fh:
        fh.write(text + "\n")
    print(text)
    return 0


def cmd_model_check(a, cfg):
    from .strategy_a import client
    r = client.model_check(cfg["artifacts_dir"])
    print("MODEL CHECK: " + ("PASS" if r["passed"] else "FAIL") + " (read-only: no network, no strategy process, nothing written)")
    for line in r["lines"]:
        print(line)
    for p in r["problems"]:
        print("FAIL: " + p)
    return 0 if r["passed"] else 1


def cmd_parity(a, cfg):
    from .strategy_a import client
    r = client.run_parity(cfg["artifacts_dir"], a.digest, quick=a.quick)
    ps = r["per_second"]
    print(f"MODE: parity (offline, SYNTHETIC scenario of the handoff)   artifact {r['outer_sha256'][:16]}   {r['wrapper']}")
    print(f"network removed for the run: {r['network_removed_for_the_run']} ({r.get('network_removed_how', 'unshare -n')})   files re-verified: {r['files_verified']}")
    print(f"per-second records {ps['rows_from_the_chain']}/{ps['rows_expected']}, {len(ps['columns'])} columns; earliest divergence: {ps['earliest_divergence']}")
    print(f"decisions {r['decisions']['orders_from_the_chain']}/{r['decisions']['orders_expected']}")
    for name, f in r["fills"].items():
        print(f"fills [{name}] {f['orders_from_the_chain']}/{f['orders_expected']} orders; earliest divergence: {f['earliest_divergence']}")
    for x in r["later_changes"] + r["late_hourly_updates"]:
        print(f"later data: {x['result']}  {x['name']}")
    holes = r.get("feed_holes")
    if holes:
        fc = holes["frozen_clock"]
        print(f"feed holes: {holes['result']}{'' if holes.get('complete') else ' (quick: the clock check only)'}; hole clock against the frozen passes: "
              f"{fc['sequences']} sequences, {fc['holes_longer_than_the_frozen_hour']} holes over the frozen hour, {fc['sequences_that_differ']} differ")
        for x in holes.get("records", []):
            print(f"  {x['result']}  {x['name']}: {x['values_compared']} values, {x['unexplained']['values']} unexplained")
        if holes.get("negative_control"):
            print(f"  negative control (the earlier, wrong rule): {holes['negative_control']['did']}S as it must")
        lr = holes.get("ladder_hour_rollover")
        if lr:
            nc = lr["negative_control"]
            print(f"ladder-hour rollover: {lr['result']}; {lr['name']}: {lr['rows_from_the_chain']}/{lr['rows_from_the_frozen_batch_code']} rows, "
                  f"{lr['values_compared']} values, {lr['unexplained']['values']} unexplained; one hourly event at a time: "
                  + ("FAILS as it must" if nc["did"] == "FAIL" else "PASSES: the record no longer tests two events held at once"))
    day = r.get("day_boundary")
    if day:
        k = day["kalshi"]
        print(f"day boundary: {day['result']}; through a UTC midnight against the frozen two-day carry: {k['rows_from_the_chain']}/{k['rows_from_the_frozen_two_day_carry']} rows "
              f"({k['rows_after_midnight']} after midnight), {k['values_that_differ']} values differ; without the rule: {day['negative_control']['did']}S as it must")
    elif not r.get("complete"):
        print("day boundary: not run (quick)")
    print(f"engine arithmetic: {r['engine_checks']['result']} {r['engine_checks']['wire_price_problems'] + r['engine_checks']['fee_problems']}")
    print(f"RESULT: {r['result']}   BTC PARITY VERIFIED: {r['btc_parity_verified']} {r['why_not_verified'] or ''}")
    return 0 if r["result"] == "PASS" and r["engine_checks"]["result"] == "PASS" else 1


def _state_files(cfg) -> tuple[list[str], list[str], dict]:
    """The state folder's *.db files by what they hold: (ledgers, files of something else, {name: why it could not be
    read}). The spot-minute record lives in the same folder and is not a ledger. Looking is read-only: no table is
    ever created in a file to find out what it is."""
    ledgers, other, unreadable = [], [], {}
    for path in sorted(glob.glob(os.path.join(cfg["state_dir"], "*.db"))):
        try:
            (ledgers if is_ledger(path) else other).append(path)
        except LedgerError as e:
            unreadable[os.path.basename(path)] = str(e)
    return ledgers, other, unreadable


def _ledgers_status(folder: str) -> dict:
    """The ledgers of one state folder, read-only: what `kt status` shows of each (and of the files it could not read)."""
    from .modes import backfill, shadow
    from . import pilot_record

    def _run_record(led):                                        # the pilot's own record beside its ledger (P2), when there is one
        if not os.path.lexists(pilot_record.path_for(led.path)):
            return None
        r = pilot_record.summary(led)
        return r if not r.get("readable") else dict(runs=sorted(r["runs"]), orders=sum(len(v["orders"]) for v in r["runs"].values()),
                                                    lost=r["lost"])
    ledgers, other, unreadable = _state_files(dict(state_dir=folder))
    out = {"stop_switch": os.path.exists(os.path.join(folder, "STOP")), "ledgers": {}, "not_ledgers": [os.path.basename(p) for p in other],
           "unreadable": unreadable}
    for path in ledgers:
        led = None
        try:                                                     # one ledger that cannot be read never hides the others
            led = Ledger(path, readonly=True)
            run, fill = shadow.active(led), backfill.active(led)
            out["ledgers"][os.path.basename(path)] = dict(
                binding=led.get_meta("binding"), halted=led.halted(), unresolved=len(led.unresolved()),
                armed_authorizations=[dict(r) for r in led.armed()], pilot_armed=led.get_meta("pilot_armed"),
                pilot_stopped=led.get_meta("pilot_stopped"), shadow_run=run and dict(run_id=run.run_id, end_ts=run.end_ts),
                backfill_run=fill and dict(run_id=fill.run_id, end_ts=fill.end_ts, can_send_orders=False),
                pilot_run_record=_run_record(led))
        except Exception as e:  # noqa: BLE001 - reported by name; nothing is assumed about what it holds
            unreadable[os.path.basename(path)] = f"{type(e).__name__}: {e}"
        finally:
            if led is not None:
                led.close()
    return out


def _status(cfg) -> dict:
    from .modes import shadow
    from . import kalshi_client
    from .strategy import approval_scope
    if _sender_side(cfg):
        # The isolated sender's user (kt-exec, after the migration): its own folder only, where Stage B's record and the
        # pilot's ledger are. The engine user's folder is not its to read. kt-emergency-stop and kt-update ask both users.
        folder = str(cfg["pilot"]["sender_state_dir"])
        return dict(_ledgers_status(folder), side="the isolated sender (kt-exec)", state_dir=folder,
                    feed_owner_stop_switch=os.path.exists(_stop_file(cfg)), stage_b_record=_record(cfg),
                    stage_b_switch=_switch_status(cfg))
    out = _ledgers_status(str(cfg["state_dir"]))
    control = _db(cfg, "control.db")
    rel = guards.release_state(control)
    out["release_acknowledged"] = rel["acknowledged"]
    if rel["on_record"] and not rel["acknowledged"]:
        out["release_problem"] = rel["problem"]
    out["permissions"] = permissions.state(control)                 # one a use; each closed unless it says open (`kt permit`)
    out["data_grants"] = guards.grants_state(control)               # the uses on record per source; never the basis text
    out["model_approval_scope"] = list(approval_scope(cfg["artifacts_dir"]))
    out["shadow"] = shadow.readiness(control, cfg["artifacts_dir"])["blockers"]
    out["pilot_blockers"] = _pilot_gates(cfg, control)
    out["pilot_enabled_in_config"] = cfg["pilot"].get("enabled") is True
    out["stage_a_read_enabled_in_config"] = cfg["production"].get("read_enabled") is True
    out["stage_b_order_enabled_in_config"] = cfg["prodcheck"].get("enabled") is True
    out["candle_backfill_enabled_in_config"] = cfg["backfill"].get("enabled") is True
    out["stage_a_last_result"] = _stage_a(cfg)
    out["stage_b_reconciled_execution_on_record"] = _stage_b(cfg)
    out["stage_b_record"] = _record(cfg)
    out["stage_b_switch"] = _switch_status(cfg)
    out["order_schema_docs_read_on"] = kalshi_client.SCHEMA_CHECKED_ON
    out["fee_schedule"] = dict(version=cfg["fee_schedule"].get("version", "unversioned"),
                               membership=cfg["fee_schedule"].get("membership", "direct"),
                               membership_confirmed=cfg["fee_schedule"].get("membership_confirmed", False) is True,
                               rules=[f.get("event") or f.get("series") for f in cfg["fees"]])
    control.close()
    return out


def cmd_status(a, cfg):
    _p(_status(cfg))
    return 0


def cmd_stop(a, cfg):
    for folder in _owned_state_dirs(cfg):
        path = os.path.join(folder, "STOP")
        with open(path, "a") as fh:
            fh.write("stop\n")
        print(f"STOP switch set at {path}. No engine will send a new order while it exists.")
    return 0


def cmd_disarm(a, cfg):
    cmd_stop(a, cfg)
    lines, failed = _disarm_all(cfg, "disarm")
    for line in lines:
        print(line)
    if failed:
        print("DISARM INCOMPLETE: nothing is known to be revoked in " + ", ".join(failed) + ". The STOP switch is set, so no engine "
              "sends a new order. Run `kt disarm` again, and look at those files before anything is armed.")
        return 1
    return 0


def _disarm_all(cfg, why: str) -> tuple[list[str], list[str]]:
    """Revoke every unused authorization, stop every armed pilot for good and end shadow runs, ledger by ledger: a
    file that fails never keeps the next one from being handled. Needs no writer lock and no network. `why` is
    'disarm' (the owner's command) or 'restart' (recovery at start). Returns (a line for every *.db file of the state
    folder, the names of those in which nothing is known to be revoked). A file that is not a ledger (the spot-minute
    record) is left exactly as it is."""
    from .modes import backfill, shadow, warmup
    ledgers, other, unreadable = [], [], {}
    for folder in _owned_state_dirs(cfg):
        lg, ot, un = _state_files(dict(cfg, state_dir=folder))
        ledgers += lg
        other += ot
        unreadable.update(un)
    out, failed = [], []
    for path in ledgers:
        name, led = os.path.basename(path), None
        try:
            led = Ledger(path)
            notes = [f"revoked {led.revoke_authorizations()} outstanding authorization(s)"]
            if name == stage_b_record.NAME and (sw := stage_b_switch.off_if_on(led, by=why)) is not None:
                notes.append(f"Stage B's switch recorded off (generation {sw['generation']}): `prodcheck on` is needed again")
            if led.get_meta("pilot_armed") and not led.get_meta("pilot_stopped"):
                led.set_meta("pilot_stopped", why)
                notes.append(f"armed pilot stopped for good ({why})")
            run = shadow.active(led)
            if run is not None and not (why == "restart" and run.resume_after_restart):
                shadow.end(led, why)
                notes.append(f"shadow run {run.run_id} ended ({why})")
            fill = backfill.end(led, why)                         # whatever the clock says; a restart never resumes a backfill: it is authorized afresh
            if fill:
                notes.append(f"candle backfill {fill} ended ({why})")
            if name == "control.db":
                gone = warmup.revoke_unless_adopted(led, why)     # an approval never outlives a build that does not adopt the exception
                if gone:
                    notes.append(f"warm-up exception {gone} revoked for good: this build does not adopt it")
                ended = warmup.revoke_ended(led, why)             # nor a reboot, a restored snapshot or its 15 minutes unused
                if ended:
                    notes.append(f"warm-up exception {ended[0]} revoked for good: {ended[1]}")
            if led.unresolved():
                notes.append(f"{len(led.unresolved())} UNRESOLVED intent(s): reconcile read-only before anything else")
            if led.halted():
                notes.append(f"halted: {led.halted()}")
            out.append(f"{name}: " + "; ".join(notes))
        except Exception as e:  # noqa: BLE001 - one ledger that fails must not leave the others armed
            failed.append(name)
            out.append(f"{name}: FAILED ({type(e).__name__}: {e}): nothing is known to be revoked in it")
        finally:
            if led is not None:
                led.close()
    for path in other:
        out.append(f"{os.path.basename(path)}: not a ledger, left alone")
    for name in sorted(unreadable):
        failed.append(name)
        out.append(f"{name}: COULD NOT BE READ ({unreadable[name]}): nothing is known to be revoked in it")
    return out, failed


def cmd_recover(a, cfg):
    """Run at every start (the service does it before anything else): leaves nothing armed. No network. If a file of
    the state folder cannot be handled, the STOP switch is set and the result is a failure: the service does not
    report itself started on a state it could not disarm."""
    lines, failed = _disarm_all(cfg, "restart")
    if failed:
        with open(_stop_file(cfg), "a") as fh:
            fh.write("stop: recovery incomplete\n")
        print("RECOVERY INCOMPLETE: nothing is known to be revoked in " + ", ".join(failed) + ". The STOP switch was set, so no engine "
              "sends a new order; nothing was sent or read from any exchange.")
    else:
        print("RECOVERY: nothing is armed. Halts and the STOP switch are left as they were; nothing was sent or read from any exchange.")
    for line in lines:
        print("  " + line)
    print(f"  stop switch: {'SET' if os.path.exists(_stop_file(cfg)) else 'not set'}")
    return 1 if failed else 0


def _sd_notify(msg: str) -> None:
    """Tell systemd (Type=notify, WatchdogSec) that the service is alive. Does nothing outside systemd."""
    addr = os.environ.get("NOTIFY_SOCKET")
    if not addr:
        return
    import socket
    with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as s:
        s.sendto(msg.encode(), "\0" + addr[1:] if addr.startswith("@") else addr)


def cmd_service(a, cfg, *, sleep=None, beats: int | None = None):
    """The long-running service of this build: recovery into a disarmed state, a single-instance lock, a heartbeat
    for the journal and the systemd watchdog. It reads no feed and sends no order; shadow and the pilot attach here
    only after their own gates and authorizations."""
    import fcntl
    import time
    lock = open(os.path.join(cfg["state_dir"], "service.lock"), "a+")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        print("REFUSED: another service instance holds the lock")
        return 2
    if cmd_recover(a, cfg) != 0:                 # not started: systemd tries again, and the STOP switch is set meanwhile
        return 1
    stop = {"now": False}

    def on_signal(*_):
        stop["now"] = True
    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            signal.signal(sig, on_signal)
        except ValueError:                      # not the main thread (tests)
            pass
    _sd_notify("READY=1")
    n = 0
    while not stop["now"] and (beats is None or n < beats):
        trading = "none: this build's service reads no feed and sends no order"
        try:
            st = _status(cfg)
            beat = dict(heartbeat=n, stop_switch=st["stop_switch"], release_acknowledged=st["release_acknowledged"],
                        permissions_open=sorted(u for u, p in st["permissions"].items() if p["open"]),
                        permissions_that_open_by_themselves={u: p["opens_by_itself"] for u, p in st["permissions"].items() if "opens_by_itself" in p},
                        halted=sorted(k for k, v in st["ledgers"].items() if v["halted"]),
                        unresolved=sum(v["unresolved"] for v in st["ledgers"].values()),
                        armed=sum(len(v["armed_authorizations"]) for v in st["ledgers"].values()),
                        shadow_runs=sorted(v["shadow_run"]["run_id"] for v in st["ledgers"].values() if v["shadow_run"]),
                        candle_backfills=sorted(v["backfill_run"]["run_id"] for v in st["ledgers"].values() if v["backfill_run"]),
                        unreadable=sorted(st["unreadable"]), trading=trading)
        except Exception as e:  # noqa: BLE001 - a status that cannot be read is reported, not died of: a restart would end runs for nothing
            beat = dict(heartbeat=n, status_error=f"{type(e).__name__}: {e}", trading=trading)
        print(json.dumps(beat, sort_keys=True), flush=True)
        _sd_notify("WATCHDOG=1")
        n += 1
        for _ in range(max(1, int(a.interval))):
            if stop["now"]:
                break
            (sleep or time.sleep)(1)
    _sd_notify("STOPPING=1")
    print("service stopped cleanly; nothing was armed", flush=True)
    return 0


def cmd_watch(a, cfg):
    """The independent watcher (`watch.py`): its own loop as user kt-watch, the facts each engine user publishes for it, and
    what it last saw. None of them reads a configuration or a key, uses a network, clears a STOP, arms or sends."""
    from . import watch, watch_facts
    if a.w_cmd == "facts":
        return watch_facts.loop(a.side)
    if a.w_cmd == "run":
        return watch.run(fake_recipient=a.fake_recipient, notify=_sd_notify)
    seen, code = watch.status(watch.STATUS)
    _p(seen)
    return code


def cmd_resume(a, cfg):
    if a.confirm != "REMOVE-STOP":
        print("refused: pass --confirm REMOVE-STOP")
        return 2
    for folder in _owned_state_dirs(cfg):          # each user removes its own: kt the feed owner's, kt-exec the sender's
        path = os.path.join(folder, "STOP")
        if os.path.exists(path):
            os.remove(path)
        print(f"STOP switch removed at {path}. Nothing is armed by this; authorizations stay revoked.")
    return 0


def cmd_clear_halt(a, cfg):
    _refuse_if_not_record(cfg, a.db)
    led = Ledger(a.db, writer=True)
    led.clear_halt(a.by)
    print("halt cleared")
    return 0


def cmd_rebind(a, cfg):
    if a.confirm != "REBIND":
        print("refused: pass --confirm REBIND. This revokes every outstanding authorization on the ledger.")
        return 2
    api = _connect(cfg, a.env, role=a.key, **({"execution_signs": False} if a.key == "execution" else {}))   # names the account; reads nothing
    _refuse_if_not_record(cfg, a.db)
    led = Ledger(a.db, writer=True)
    old = led.rebind(f"{a.env}|{api.account}", a.by)
    print(f"ledger re-bound from {old} to {a.env}|{api.account}; all authorizations revoked; nothing is armed")
    return 0


def _apply_options(a, name: str) -> bool:
    """A command that only shows until `--apply --plan CODE --by NAME` are given together. False: it was refused."""
    given = [bool(a.apply), bool(a.plan), bool(a.by)]
    if any(given) and not all(given):
        print(f"REFUSED: `{name}` alone inspects and writes nothing; to apply the plan it shows, all three are given: "
              "--apply --plan CODE --by \"YOUR NAME\"")
        return False
    return True


def cmd_resolve_unknown(a, cfg):
    """Kalshi's own written statement about one order whose outcome nothing on record proves (`resolution`)."""
    from . import resolution
    if not _apply_options(a, "resolve-unknown"):
        return 2
    _refuse_if_not_record(cfg, a.db)
    clock, client_clock = _clocks()
    led = Ledger(a.db, writer=True, clock=clock) if a.apply else Ledger(a.db, readonly=True, clock=clock)
    lock = None
    try:
        if not a.apply:                            # as the writer above: the process that sent the order has ended, and none starts meanwhile
            lock = _record_read_lock(a.db, "look at a statement", whose="this ledger")
        env = (led.get_meta("binding") or "").split("|")[0]
        if env != "prod":
            print(f"refused: ledger is bound to {env!r}; only the pilot's and Stage B's production ledgers have a recovery that reads a statement")
            return 2
        # Read-only use: no permit is bound, so no write is possible. With `--key execution` every read is still the data
        # key's (`TwoKeyClient`), and the execution key's private half is not even loaded.
        api = _connect(cfg, env, role=a.key, clock=client_clock, **({"execution_signs": False} if a.key == "execution" else {}))
        given = dict(filled=a.filled, answered_at=a.answered_at, statement=a.statement, account=api.account)
        if a.apply:
            _p(resolution.record(led, api, a.intent, plan=a.plan, by=a.by, **given))
            print("\nKalshi's statement is on record. The order itself is as it was, with its whole reservation held: the recovery judges it now, "
                  "with this statement, and shows what it would write (`prodcheck recover` for Stage B, `pilot recover` for the pilot).")
        else:
            r = resolution.propose(led, api, a.intent, **given)
            _p(r)
            if dec(r["statement"]["filled"]) == 0:
                print("\nREAD THIS FIRST. 0 says that Kalshi gave a count of zero for this exact order. \"We cannot find it\" or \"our systems do not "
                      "show it\" is not a count: their lists can be behind, as they are here. Do not record that as 0. Ask how many contracts of this "
                      "order were filled.")
            print(f"\nNOTHING WAS RECORDED. To record exactly this, give the same options again with: --apply --plan {r['plan']} --by \"YOUR NAME\"")
        return 0
    finally:
        led.close()
        if lock is not None:
            os.close(lock)


def cmd_stage_b_record(a, cfg):
    """kt-exec-migrate's steps, each run as the ledger's own user (kt for /var/lib/kt/state, kt-exec for the sender's
    folder): `inspect` reads only; the four changes take the ledger's writer lock, look again and refuse on any history
    (`stage_b_record`). One JSON line out; exit 3 when refused or when inspect finds something that blocks."""
    sbr = stage_b_record
    try:
        if a.sbr_cmd == "inspect":
            s = sbr.inspect(a.db)
            if a.side == "source":
                why = sbr.source_blockers(s, destination=a.other)
            elif a.side == "destination":
                why = sbr.destination_blockers(s, source_marker=dict(id=a.source_id) if a.source_id else None)
            elif s["exists"] and s.get("readable") and s.get("ledger") is False:
                why = []                               # another kind of file (not a ledger): nothing to keep
            else:
                why = sbr._history(s, os.path.basename(a.db), own_halt_ok=False) if s["exists"] else []
            print(json.dumps(dict(s, blockers=why), sort_keys=True, default=str))
            return 3 if why else 0
        if a.sbr_cmd == "supersede":
            rec = sbr.supersede(a.db, op_id=a.id, authoritative=a.other, by=a.by)
        elif a.sbr_cmd == "claim":
            rec = sbr.claim(a.db, op_id=a.id, superseded=a.other, superseded_digest=a.digest, by=a.by)
        elif a.sbr_cmd == "release":
            rec = sbr.release(a.db, op_id=a.id, authoritative=a.other, by=a.by)
        else:
            rec = sbr.reclaim(a.db, op_id=a.id, superseded=a.other, superseded_digest=a.digest, by=a.by)
    except sbr.RecordRefused as e:
        print(f"REFUSED: {e}", file=sys.stderr)
        return 3
    print(json.dumps(rec, sort_keys=True, default=str))
    return 0


def cmd_fees(a, cfg):
    from decimal import Decimal as D
    book = _fees(cfg)
    rule = book.for_ticker(a.ticker, on_date=a.date)
    count, limit = D(a.count), D(a.limit)
    _p(dict(schedule_version=book.version, membership=book.membership, membership_confirmed=book.membership_confirmed,
            rule=dict(key=rule.series, scope=rule.scope, taker_rate=rule.taker_rate, multiplier=rule.multiplier,
                      verified=rule.verified, source=rule.source, as_of=rule.as_of),
            expected_fee_single_fill_at_limit=rule.expected(count, limit),
            worst_case_fee_any_fragmentation=rule.worst_case(count, limit),
            reservation=rule.ceiling(count, limit),
            reservation_minus_expected=rule.ceiling(count, limit) - rule.expected(count, limit)))
    return 0


def cmd_ack_release(a, cfg):
    guards.ack_release(_db(cfg, "control.db"), a.statement, a.by, read_completed_ms=guards.parse_utc_ms(a.read_completed_at),
                       evidence=a.evidence)
    print("recorded in this offline rehearsal's own ledger, for offline processes only: on a machine that can reach a venue the form is "
          "closed, and this opens nothing there.")
    return 0


def _permit_revoke(a, cfg) -> int:
    """`kt permit revoke`: exit 0 only when it is closed on this boot AND in the ledger. A ledger that cannot be opened or
    written does not keep a permission open: what closes one at once is this boot's own record, which needs no ledger."""
    control, name = None, permissions.NAMES[a.use]
    try:
        control = _db(cfg, "control.db", clock=_clocks()[0])
    except (LedgerError, sqlite3.Error, OSError) as e:
        print(f"the control ledger cannot be opened ({type(e).__name__}): closing it on this boot's own record alone", file=sys.stderr)
    try:
        done = permissions.revoke(control, a.use, by=a.by, why=a.why)
    finally:
        if control is not None:
            control.close()
    if done["this_boot"] and done["ledger"]:
        print(f"revoked: {name}. Every new connection and request it stood behind is refused from now on. " + {
            "diagnostic": "A feed check that is going ends at its next second.",
            "history": "A backfill that is going ends within seconds. Its own authorization stays: with this permission given again, `kt backfill "
                       "run` goes on where it stopped. `kt disarm` ends it.",
        }.get(a.use, "A run under it ends at its next second, for good, and so does an armed pilot. A run whose process is down cannot go on "
                     "either: given again, the permission is another one, and the run needs a new preview."))
        return 0
    if done["this_boot"]:
        print(f"{name}: CLOSED ON THIS BOOT, as a revocation is, and a restart of this machine ends it too. But the control ledger could "
              "not be written: it does not show the revocation. Run `kt permit status`, and look at the disk before anything else. When it can "
              "be written again, run `kt disarm` before you give any permission: a run that stood on this one could go on under a new one")
    elif done["ledger"]:
        print(f"{name}: revoked in the ledger, so every new connection, request, preview and run is refused. But this boot's own record could not "
              "be changed: an armed pilot is NOT ended by this. Use the emergency stop (sudo kt-emergency-stop)")
    else:
        print(f"{name}: NOT REVOKED. Neither this boot's own record nor the ledger could be written, so it may still be in force. Use the "
              "emergency stop (sudo kt-emergency-stop); a restart of this machine ends the permission")
    return 1


def cmd_permit(a, cfg):
    """The owner's separate permissions (`permissions.py`), each closed until it is given here by hand: the exact terms are
    shown on the owner's own terminal, and recorded only when the line shown there is typed back (echo off). Nothing is
    started, armed or sent by any of these, and no venue is contacted."""
    if a.pm_cmd == "status":
        path = os.path.join(cfg["state_dir"], "control.db")
        control = _db(cfg, "control.db", readonly=True) if os.path.exists(path) else None
        try:
            _p(dict(permissions.state(control), closed_intervals_every_permission_keeps=permissions.closed_intervals(control),
                    **({} if control is not None else {"control_ledger": f"NOT THERE ({path}): no permission and no closed interval can be read. If "
                                                                         "anything was ever given on this machine, look at the disk first"})))
        finally:
            if control is not None:
                control.close()
        return 0
    if a.pm_cmd == "revoke":
        return _permit_revoke(a, cfg)
    control = _db(cfg, "control.db", clock=_clocks()[0])          # the wall clock (moved only by an offline test's offset)
    try:
        research = None if a.research_file is None and a.research_sha256 is None else {"name": a.research_file, "sha256": a.research_sha256}
        rec = permissions.terms(control, a.use, basis=a.basis, by=a.by, until_ts=guards.parse_utc_ms(a.until),
                                from_ts=None if a.begin is None else guards.parse_utc_ms(a.begin), research=research,
                                closed=[(guards.parse_utc_ms(x), guards.parse_utc_ms(y)) for x, y in a.closed or ()])
        with _terminal(f"`permit give {a.use}`") as term:
            term.show("\n" + "\n".join(permissions.lines(rec)) + "\n\nTo give it, type or paste this line within five minutes "
                      f"(it is not shown as you type):\n\n    {permissions.phrase(rec)}\n\n")
            typed = term.ask_hidden("The line (or Ctrl-C to give nothing): ")
        permissions.give(control, rec, typed)
        print(f"given: {permissions.NAMES[a.use]}, until {permissions._utc(rec['until_ts'])} or this machine's next restart. It starts and "
              f"arms nothing. To close it now: kt permit revoke {a.use}")
        return 0
    finally:
        control.close()


def cmd_data_grant(a, cfg):
    from datetime import datetime, timezone
    expires = None if a.expires is None else guards.parse_utc_ms(a.expires)
    rec = guards.grant_data(_db(cfg, "control.db"), a.source, a.use, basis=a.basis, by=a.by, regions=a.region, expires_ts=expires)
    where = f" in {', '.join(rec['regions'])}" if rec.get("regions") else ""
    until = f" until {datetime.fromtimestamp(rec['expires_ts'] / 1000, tz=timezone.utc):%Y-%m-%d %H:%M} UTC" if rec.get("expires_ts") else ""
    print(f"data grant recorded: {rec['subject']} for {', '.join(rec['uses'])} use{where}{until}. It is your record of a right you "
          "checked; this engine does not verify it, and it opens nothing by itself.")
    return 0


def _options_route(cfg, table: str = "options_diagnostic") -> dict | None:
    """A diagnostic's route to the options venue, or None while it is off (the default): the feed check's own
    (`[options_diagnostic]`), or that of `--options-health` (`[options_health]`). Neither switch opens the other."""
    o = cfg.get(table) or {}
    if o.get("enabled") is not True:
        return None
    return {"enabled": True, "server_region": str(o.get("server_region") or "")}


def cmd_data_withdraw(a, cfg):
    guards.withdraw_data(_db(cfg, "control.db"), a.source, by=a.by, why=a.why)
    print(f"data grant withdrawn: {a.source}. Its next connection or request is refused, and a run that uses it ends within a second.")
    return 0


def cmd_reconcile(a, cfg):
    led = Ledger(a.db, readonly=True)
    rep = reconcile.build_report(led)
    print(reconcile.render(rep))
    return 0 if rep["reconciled"] else 1


def cmd_demo(a, cfg):
    from .modes import demo
    if a.demo_cmd == "scenarios":
        res = demo.run_scenarios(os.path.join(cfg["state_dir"], "demo-sim"))
        for r in res:
            print(f"[{'PASS' if r['passed'] else 'FAIL'}] {r['scenario']}: {r['detail']}   <{r['label']}>")
        return 0 if all(r["passed"] for r in res) else 1
    print("NOTE: the Kalshi demo host is not part of the readiness path (owner decision 2026-12-20). "
          "Orders to it are refused by the write gate; use the production stages instead.")
    api = _connect(cfg, "demo")
    led = _db(cfg, "demo.db", writer=True)
    if a.demo_cmd == "order":
        _p(demo.demo_order(api, led, _fees(cfg), ticker=a.ticker, side=a.side, count=a.count,
                           limit=a.limit, account=api.account, stop_file=_stop_file(cfg)))
    reconcile.sync_settlements(led, api, sorted({r["ticker"] for r in led.intents()}))
    rep = reconcile.build_report(led, api)
    print(reconcile.render(rep))
    return 0 if rep["reconciled"] else 1


def _check_ledger(cfg):
    path = os.path.join(_check_state(cfg), "prodcheck.db")
    return Ledger(path, readonly=True) if os.path.exists(path) else None


def _stage_a(cfg):
    """The last Stage A of each key. A record made before keys had roles is shown apart: it opens no write."""
    from . import keyscope
    from .modes import prodread
    led = _check_ledger(cfg)
    if led is None:
        return None
    try:
        out = {}
        for role in keyscope.ROLES:
            rec = prodread.latest(led, role)
            out[role] = rec and dict(passed=rec["passed"], ts=rec["ts"], account=rec["account"], latency_ms=rec.get("latency_ms"),
                                     key_fingerprint=rec.get("key_fingerprint"), key_scopes=rec.get("key_scopes"),
                                     key_subaccount_lock=rec.get("key_subaccount_lock"))
            if rec and role == keyscope.EXECUTION:
                out[role].update(data_key_fingerprint=rec.get("data_key_fingerprint"), execution_read=rec.get("execution_read"))
        old = prodread.latest(led)
        if old and not old.get("key_role"):
            out["before_key_roles"] = dict(passed=old["passed"], ts=old["ts"], account=old["account"],
                                           note="made before keys had roles; it opens no write")
        return out
    finally:
        led.close()


def _stage_b(cfg):
    from .modes import prodcheck
    if not _record(cfg)["is_the_record"]:
        return False
    led = _check_ledger(cfg)
    if led is None:
        return False
    try:
        return prodcheck.stage_b_passed(led)
    finally:
        led.close()


def _record(cfg) -> dict:
    """This side's Stage B ledger and whether it is the record (`stage_b_record.decide`), for `kt status`."""
    side = _sender_side(cfg)
    path = os.path.join(_check_state(cfg), stage_b_record.NAME)
    ok, why = stage_b_record.decide(path, sender_side=side)
    out = dict(path=path, is_the_record=ok, why=why, pointer=stage_b_record.POINTER)
    if os.path.exists(path):
        try:
            led = Ledger(path, readonly=True)
            try:
                mk = stage_b_record.marker(led)
            finally:
                led.close()
            out["marker"] = mk and {k: mk.get(k) for k in ("role", "id", "ts", "by", "authoritative", "superseded")}
        except Exception as e:  # noqa: BLE001 - shown, never assumed
            out["marker"] = f"unreadable: {type(e).__name__}: {e}"
        out["proof"] = _proof_state(path)
    return out


def _switch_status(cfg) -> dict | str:
    """Stage B's recorded switch in this side's record (files only, read-only): on or off, its generation, and whether
    it holds now for the configuration file this command read. No path identity, key, account or id."""
    path = os.path.join(_check_state(cfg), stage_b_record.NAME)
    if not os.path.exists(path):
        return "no Stage B record on this side"
    try:
        led = Ledger(path, readonly=True)
        try:
            return stage_b_switch.describe(led, cfg.get(CONFIG_FILE))
        finally:
            led.close()
    except Exception as e:  # noqa: BLE001 - shown, never assumed
        return f"unreadable: {type(e).__name__}"


def _proof_state(path) -> dict | str:
    """Stage B's proof as the record holds it (files only): stored or not, invalidated or not, the last check."""
    from .modes import stage_b_recovery
    try:
        led = Ledger(path, readonly=True)
        try:
            st = stage_b_recovery.proof_state(led)
        finally:
            led.close()
    except Exception as e:  # noqa: BLE001 - shown, never assumed
        return f"unreadable: {type(e).__name__}: {e}"
    pr, inv = st["proof"], st["invalidated"]
    return dict(stored=bool(pr and pr.get("proven")), order_id=pr and pr.get("order_id"),
                invalidated=inv and {k: inv.get(k) for k in ("id", "ts", "by", "reasons")},
                reinstated=st["reinstated"], last_check=st["last_check"], last_verdict=st.get("last_verdict"),
                exchange_records=st.get("evidence"),
                note="a stored proof cannot see a later fill: `kt prodcheck recheck` reads the exchange (the pilot does at its preview and arm)")


STAGE_B_NOT_JUDGED_HERE = ("stage B: not judged here: once the isolated sender is set up, its own record is Stage B's proof, "
                           "and only its user reads it; it is judged at `sudo kt-exec-run pilot preview`")


def _pilot_gates(cfg, control) -> list[str]:
    """Every unmet precondition of the real pilot, from files only. The account is judged from the exchange, at the
    preview and again at the arm; here it is listed as not judged. Once the isolated sender is configured (`[pilot]
    sender_state_dir`), Stage B's proof is the sender's own record, never the engine user's (superseded by the
    migration): read there by the sender's user, and listed as not judged by any other user, who cannot read it."""
    from .modes import pilot, pilot_live
    ev = pilot_live.evidence(cfg["state_dir"], control.now() // 1000)
    kw, elsewhere = dict(ev["gate_kw"]), False
    if cfg["pilot"].get("sender_state_dir"):
        if _sender_side(cfg):
            kw["stage_b_passed"] = pilot_live.stage_b_on_record(_check_state(cfg))
        else:
            kw["stage_b_passed"], elsewhere = False, True
    out = pilot.gates(control, cfg["artifacts_dir"], **kw)
    if elsewhere:
        out = [STAGE_B_NOT_JUDGED_HERE if b.startswith("stage B:") else b for b in out]
    if not cfg["pilot"].get("enabled"):
        out.append("config: pilot.enabled is false")
    return out


def cmd_safety_check(a, cfg):
    """Offline: run the failure-injection tests for the code on disk and record the outcome for the pilot's gate."""
    from . import safety
    control = _db(cfg, "control.db")
    try:
        rec = safety.run(control)
    finally:
        control.close()
    _p(rec)
    print("SAFETY TESTS: " + ("PASSED for this build (offline; nothing was read from or sent to any exchange)" if rec["passed"] else "NOT PASSED"))
    return 0 if rec["passed"] else 1


def cmd_prod(a, cfg):
    """Stage A. Read-only: no write permit is ever bound to this client."""
    from .modes import prodread
    if not cfg["production"].get("read_enabled"):
        print("REFUSED: production read access is disabled (production.read_enabled is false in config).")
        return 2
    api = _connect(cfg, "prod", role=a.key)
    led = _db(cfg, "prodcheck.db", writer=True)
    _space_balance_reads(api, led)                       # its balance read is spaced from any other command's of this machine
    r = prodread.read_check(api, led, _fees(cfg), account=api.account, ticker=a.ticker,
                            expected_user_id=cfg["account"].get("expected_user_id"))
    for c in r["checks"]:
        print(f"[{'ok' if c['ok'] else 'FAIL'}] {c['check']}: {c['detail']}")
    lock = r.get("key_subaccount_lock")
    if r["key_role"] == "execution":
        print("balance: not shown (the execution key's own read proves the key; the data key's Stage A shows the balance)")
        print(f"key: execution {r.get('key_fingerprint') or '(not shown in the list)'}  scopes reported by the exchange: "
              f"{r.get('key_scopes') or 'not read'}  subaccount lock: {lock if lock is not None else 'not proven'}")
        print(f"read by: data key {r.get('data_key_fingerprint') or '(list not read)'} (lock: {r.get('data_key_lock') or 'not read'}; "
              "absent or null = account-wide)   own read by the execution key: "
              + ("passed" if r.get("execution_read") else "not passed"))
    else:
        print(f"balance: ${r['info'].get('balance', 'not read')}   (shown here only; not stored or logged)")
        print(f"key: {r['key_role']} {r.get('key_fingerprint') or '(fingerprint not read)'}  scopes reported by the exchange: "
              f"{r.get('key_scopes') or 'not read'}  subaccount lock: {'none (account-wide)' if lock is None else lock}")
    print(f"account binding: {r['account']}\n{r['note']}")
    use = "valid 24h for Stage B" if r["key_role"] == "execution" else "the data key never writes; Stage B needs `--key execution`"
    print("STAGE A: " + (f"PASSED (read-only; 0 writes attempted; {use})" if r["passed"] else "FAILED"))
    return 0 if r["passed"] else 1


def cmd_feed_check(a, cfg):
    """BOUNDED and READ-ONLY (modes/feed_check.py): the observe phase's sources through the actual adapters, for 10 to
    900 seconds, counted. The data key only; no order, approval, record a gate reads or qualification. It runs only
    while every STOP switch is set (it changes none) and works with Stage B off. Every refusal comes before the data
    key is loaded or anything is opened. Exit 0: the diagnostic succeeded (`diagnostic_result.success`: every stream
    attached sent enough whole data and the frozen reader read Kalshi's book as received), which is NOT eligibility
    and qualifies nothing; 3: it did not (`diagnostic_result.why_not`); 2: refused, or the run failed (redacted).

    `--options-health` (modes/options_diagnostic.py) is the options venue's two public routes ALONE, under a switch and a
    grant of its own (`[options_health]`, `--use health`): no key, strategy or model, counts and one outcome for each
    route; the same exit codes."""
    from .modes import feed_check as fc
    from .modes import options_diagnostic, shadow
    if not cfg["production"].get("read_enabled"):
        print("REFUSED: production read access is disabled (production.read_enabled is false in config). Nothing was opened.")
        return 2
    last = stopping.LastWords(2) if getattr(a, "whole_process", False) else None      # 2: a report that was not given is a run that failed
    try:
        if a.options_health:
            rep = options_diagnostic.run(state_dir=cfg["state_dir"], stop_files=_stop_files(cfg), seconds=a.seconds, permission=a.permission,
                                         options_route=_options_route(cfg, "options_health"), last_words=last)
        else:
            rep = fc.run(state_dir=cfg["state_dir"], artifacts_dir=cfg["artifacts_dir"], connect_api=lambda: _connect(cfg, "prod"),
                         stop_files=_stop_files(cfg), seconds=a.seconds, permission=a.permission, options_route=_options_route(cfg),
                         last_words=last)
    except (fc.FeedCheckBlocked, guards.IsolationError, shadow.ShadowBlocked) as e:
        print(f"REFUSED: {fc.redact(e)}")
        return 2
    except Exception as e:  # noqa: BLE001 - a fault of the run: its message with every market or strike name replaced
        print(f"ERROR: {type(e).__name__}: {fc.redact(e)}")
        return 2
    _p(rep)
    if a.options_health:                                 # the two lines to read, after the counts
        _say("".join(f"{route}: {rep[route]['outcome']} ({rep[route]['why']})\n" for route in ("stream", "history")) + f"ended: {rep['ended']}", "stderr")
    sys.stdout.flush()
    code = 0 if rep["diagnostic_result"]["success"] else 3
    if last is not None:
        last.code = code
    return code


def cmd_timing_diagnostic(a, cfg):
    """OPT-IN and READ-ONLY (modes/timing_diagnostic.py): the pilot's six pre-order reads on the data key's own
    connection pool, timed. No order capability, no ledger, no Stage A record, no STOP change; it works with STOP set
    and Stage B off. Every check that needs no request runs before the data key is loaded."""
    from .modes import timing_diagnostic as td
    if cfg["timing_diagnostic"].get("enabled") is not True:
        print("REFUSED: the timing diagnostic is off (timing_diagnostic.enabled is false in config). Nothing was requested.")
        return 2
    if not cfg["production"].get("read_enabled"):
        print("REFUSED: production read access is disabled (production.read_enabled is false in config). Nothing was requested.")
        return 2
    try:
        held = td.single_instance()
    except td.Blocked as e:
        print(f"BLOCKED: {e}")
        return 2
    api = None
    try:
        td.preflight(a.ticker, a.samples, a.interval, a.balance_once)
        api = _connect(cfg, "prod", role="data", pooled=True)
        r = td.run(api, ticker=a.ticker, samples=a.samples, interval_s=a.interval, balance_once=a.balance_once)
    except td.Blocked as e:
        print(f"BLOCKED: {e}")
        return 2
    finally:
        close = getattr(getattr(api, "_transport", None), "close", None)
        if close is not None:
            close()
        held.close()
    print(json.dumps(r, indent=2, sort_keys=True, default=str))
    print("TIMING DIAGNOSTIC: " + ("complete" if r["stopped"] is None else f"stopped ({r['stopped']['kind']})")
          + "; 0 writes attempted; nothing recorded; it qualifies nothing")
    return 0 if r["stopped"] is None else 1


def _show_order_answers(led) -> None:
    """What the exchange answered to this record's orders, as it was kept when each was sent (`order_answers`): the
    status, and the exchange's own code and words, made plain. No id and no body is shown; the file holds the rest and
    is the owner's alone. Evidence for the owner's eye: nothing here is judged by it, and it never fails a command."""
    from . import order_answers
    try:
        folder = os.path.dirname(os.path.abspath(led.path))
        lines = order_answers.lines_for(folder, [r["client_order_id"] for r in led.intents()])
        odd = sum(1 for r in order_answers.entries(folder) if r.get("unreadable"))
    except Exception:  # noqa: BLE001
        return
    if lines:
        print("\nWhat the exchange answered when the order was sent (kept for you in " + os.path.join(folder, order_answers.NAME) + "):")
        for text in lines:
            print("  " + text)
    if odd:
        print(f"\n{os.path.join(folder, order_answers.NAME)}: {odd} part(s) of it cannot be read as an answer this engine kept.")


def _prodcheck_recover(a, cfg) -> int:
    """`kt prodcheck recover`: read-only on the exchange, with the DATA key only; with STOP set and Stage B switched off.
    Alone it shows what became of Stage B's one attempt and what an apply would write, and changes nothing; with
    `--apply --plan CODE --by NAME` exactly that goes into the record, in one transaction, if a fresh read still makes
    the same plan. Never a write to the exchange, a resend, an arm or a halt cleared (`modes/stage_b_recovery.py`)."""
    from .modes import prodcheck, stage_b_recovery
    if not cfg["production"].get("read_enabled"):
        print("REFUSED: production reads are disabled in config (production.read_enabled is false); recovery reads the "
              "exchange with the data key")
        return 2
    if not _apply_options(a, "prodcheck recover"):
        return 2
    path = os.path.join(_check_state(cfg), stage_b_record.NAME)
    if not os.path.exists(path):
        print(f"REFUSED: there is no Stage B record at {path}: nothing to recover (an empty one is never made)")
        return 2
    lock = led = applied = None
    try:
        api = _connect(cfg, "prod", role="data")
        if a.apply:
            led = _db(cfg, stage_b_record.NAME, writer=True)
            applied, look = stage_b_recovery.apply(api, led, plan=a.plan, by=a.by)
        else:
            stage_b_record.require(path, sender_side=_sender_side(cfg))
            lock = _record_read_lock(path, "recovery")
            led = Ledger(path, readonly=True)
            look = stage_b_recovery.inspect(api, led)
        r = stage_b_recovery.report(led, look, applied)
        r["stage_b_passed"] = prodcheck.stage_b_passed(led)
        _p(r)
        if applied:
            print("\nThis is Stage B's record now. The journal keeps the row it replaced, your name and the plan's code.")
        elif r["plan"]:
            command = "sudo kt-exec-run prodcheck recover" if cfg["pilot"].get("sender_state_dir") else "kt prodcheck recover"
            print(f"\nNOTHING WAS CHANGED. To store exactly what `to_apply` says in Stage B's record: {command} --apply --plan {r['plan']} --by \"YOUR NAME\"")
        else:
            print("\nNOTHING WAS CHANGED, and there is nothing to apply.")
        if r["halted"]:
            print(f"\nThe record is halted ({r['halted']}). Nothing clears it but you, after your review: `kt clear-halt`.")
        _show_order_answers(led)
        if r["unresolved"] and not (look.after and look.after["status"] in TERMINAL):      # what is offered above would settle it
            print("\nStill unresolved: " + ", ".join(r["unresolved"]) + ". Its whole reservation stays held and nothing is ever resent. Run this again "
                  "later; if it stays so, see docs/RUNBOOK.md, \"An order whose outcome is not proven\".")
        print("\nNo second Stage B attempt is authorized, whatever this shows.")
        return stage_b_recovery.exit_code(look)
    except stage_b_recovery.Refused as e:
        print(f"REFUSED: {e}")
        return 2
    except (SingleWriterError, _HeldByAnother) as e:
        print("REFUSED: " + (str(e) if isinstance(e, _HeldByAnother) else "another kt command holds Stage B's record (its writer lock): run this again "
                             "once it has ended. Nothing was changed"))
        return 2
    finally:
        if led is not None:
            led.close()
        if lock is not None:
            os.close(lock)


def _show_kept(r: dict) -> None:
    """Which of the exchange's own records Stage B's record keeps (`stage_b_evidence`), and the code the owner writes down."""
    if "kept" not in r:
        return
    from .stage_b_evidence import SETTLED_POSITION
    print("\nThe exchange's own records, as Stage B's record keeps them:")
    for x in r["kept"]:
        seen = f"read {x['first_read']}" + (f", last change {x['last_change_read']}" if x.get("versions", 1) > 1 else "") + f", {x['tier']}" if "first_read" in x else x.get("note", "")
        lacks = f"; it gives no usable {', '.join(x['lacks'])}" if x.get("lacks") else f"; {x['why']}" if x.get("why") else ""
        print(f"  {x['item']:<17}" + ("kept      " + seen + lacks + ("; kept as it came, compared with nothing" if x["item"] == SETTLED_POSITION else "")
                                      if x["kept"] else "NOT KEPT" + (f" WHOLE: {seen}{lacks}" if lacks else "")))
    if r.get("kept_unreadable"):
        print(f"  {r['kept_unreadable']} row(s) that do not say which market they are of are kept as they came too: no record above is one of them")
    for x in r.get("could_not_be_kept", ()):
        print("  NOT READ NOW: " + x)
    print(f"Code of everything kept: {r['kept_fingerprint']}. It changes with every record that is kept. Write down each new one with its date: a record "
          "restored from an older copy shows an older one.")


def _reads_as_the_record(cfg) -> bool:
    """For a follow-up alone: whether this user's ledger is Stage B's record. One that is damaged inside is none to it, which then
    shows what the exchange says and names the damage (`_nothing_kept`)."""
    try:
        return _record(cfg)["is_the_record"]
    except Exception:  # noqa: BLE001 - every other command refuses over it
        return False


def _unusable(e: Exception) -> str:
    return f"this machine's own record of Stage B cannot be read ({type(e).__name__}). Do not edit, move or delete it"


@contextmanager
def _or_says_what_keeps_it(cfg):
    """Around the reads of a follow-up: one that fails, or that shows no such order, ends it, and what came before it is kept nowhere.
    That may be the settlement of Stage B's market, which the exchange does not list for ever: the owner is told which command
    keeps it (that one needs no order id), and when to run it."""
    from .modes import prodcheck
    try:
        yield
    except (ExchangeError, prodcheck.OrderNotShown) as e:
        print(("The exchange shows no order of this id now" if isinstance(e, prodcheck.OrderNotShown) else "This read of the exchange failed") +
              ": count on NOTHING of it being kept. If this is Stage B's order and its market may have settled, run this "
              "TODAY: " + ("sudo kt-exec-run prodcheck" if cfg["pilot"].get("sender_state_dir") else "kt prodcheck") + " recheck")
        raise


def _nothing_kept(cfg, r: dict) -> dict:
    """A follow-up whose answer is kept nowhere, with its last words: that nothing of it is kept and, where it may be of Stage
    B's order, which command keeps the settlement, and when it is to be run, or that the very settlement it was shown is on record
    already, whole and in every figure as the order's fills make it (or that a whole one is, where the exchange lists none now).
    Only the exchange lists it, and not for ever. This machine's record is looked at for these words alone: one that cannot be
    read changes nothing of what the exchange showed. (After the migration it is the sender's, which the engine's user cannot
    read: then the words are said without having looked.)"""
    from . import stage_b_evidence
    from .modes import stage_b_recovery
    alone = "source" in r and "RECORD" not in r              # (a record that turned out damaged was used first, and may have been written to)
    r = dict(r)
    row = r.pop("settlement_row", None)                      # for the comparison alone
    last = dict(KEPT="NOTHING of this" + (": it read the exchange alone, and this machine's own record was neither used nor written" if alone else ""))
    sender = cfg["pilot"].get("sender_state_dir")
    run = "sudo kt-exec-run prodcheck" if sender else "kt prodcheck"
    attempt, proven, same, whole, before, invalid, look, led = None, False, False, False, False, False, bool(sender), None
    try:
        led = _check_ledger(cfg)
        attempt = None if led is None else stage_b_recovery._attempt(led)
        if attempt is not None:
            proven, invalid = stage_b_recovery._proven(led)[1] is not None, stage_b_recovery.current_invalidation(led) is not None
            same = stage_b_evidence.settlement_is(led, attempt["ticker"], row) and stage_b_recovery.kept_settlement_fits(led, attempt["ticker"])
            whole = stage_b_evidence.settlement_whole(led, attempt["ticker"]) is not None
            before = stage_b_recovery.has_settled(led, attempt["ticker"])
    except Exception as e:  # noqa: BLE001 - what the exchange showed is the owner's answer, whatever this record is like
        last["RECORD"] = _unusable(e)
        attempt, look = None, True
    finally:
        if led is not None:
            led.close()
    here = attempt is not None and attempt["order_id"] == r["order_id"]
    if here and invalid:
        last["TO_DO"] = ("Stage B's proof is invalidated. " + ("Run these TODAY: " if r["settled"] else "Run these: ") + f"{run} recheck , and then {run} review-proof . "
                         + stage_b_recovery.ONLY_WHILE_LISTED)
    elif here and proven and same and "RECORD" not in r:
        last["TO_DO"] = "nothing: this settlement is kept whole in Stage B's record already"
    elif here and proven and whole and not r["settled"] and "RECORD" not in r:
        last["TO_DO"] = ("nothing can be captured now: Stage B's record keeps this market's settlement whole already, and the exchange does not list it now. "
                         "While it does not, the pilot's own check refuses")
    elif here or (attempt is None and look) or (attempt is not None and not attempt["order_id"]):
        last["TO_DO"] = (("" if here else "If this is Stage B's order: ") +
                         ("the market has settled. Run this TODAY: " if r["settled"] or (here and before) else "on the day the market settles, run this: ") +
                         f"{run} recheck . It keeps the market's settlement in Stage B's record. Kalshi has no archive of settlements: once it lists this one "
                         "no more, nothing can stand in for it" + ("" if proven else
                         f". Where Stage B is not proven yet, run `{run} recover` the same day as well: with the settlement it may show how the order ended, "
                         "and a plan to put that on record, which may not be possible later"))
    return dict(r, **last)


def _prodcheck_proof(a, cfg) -> int:
    """`kt prodcheck recheck`, `review-proof` and `reinstate-proof`: Stage B's stored proof against the exchange's
    records now, read-only on the exchange with the DATA key only; with STOP set and Stage B switched off. `recheck`
    invalidates the proof (and halts the record) on a contradiction; `review-proof` reads and shows what a reinstatement
    would write, changing nothing; `reinstate-proof` applies exactly that with the phrase the review showed. None of
    them writes to the exchange, resends, arms or clears a halt (`modes/stage_b_recovery.py`)."""
    from .modes import prodcheck, stage_b_recovery
    if not cfg["production"].get("read_enabled"):
        print("REFUSED: production reads are disabled in config (production.read_enabled is false); this reads the exchange "
              "with the data key")
        return 2
    path = os.path.join(_check_state(cfg), stage_b_record.NAME)
    if not os.path.exists(path):
        print(f"REFUSED: there is no Stage B record at {path} (an empty one is never made)")
        return 2
    try:
        led = _db(cfg, stage_b_record.NAME, writer=True)
    except SingleWriterError:
        print("REFUSED: another kt command holds Stage B's record (its writer lock): run this again once it has ended")
        return 2
    try:
        try:
            typed = None
            if a.pc_cmd == "reinstate-proof":          # its phrase typed on the owner's terminal, echo off, before any read
                with _terminal("prodcheck reinstate-proof") as term:
                    term.show("This writes the records `prodcheck review-proof` showed into Stage B's record (nothing is sent "
                              "and the halt stays). Type the reinstatement phrase it showed, then Enter. It is not shown as "
                              "you type; Ctrl-C stops and writes nothing.\n")
                    typed = term.ask_hidden("Reinstatement phrase: ")
                if REINSTATEMENT.fullmatch(typed) is None:
                    print("REFUSED: what was typed is not a reinstatement phrase (REINSTATE, then the invalidation and its "
                          "code, as `prodcheck review-proof` showed them): nothing was read or written")
                    return 2
            api = _connect(cfg, "prod", role="data")
            if a.pc_cmd == "recheck":
                # a page that goes away (SIGHUP) or a stop ends it as Ctrl-C does: what was read until then is stored first
                with _one_interrupt([], lambda: 1, to_the_end=False):
                    try:
                        r = stage_b_recovery.recheck(api, led, by="owner: kt prodcheck recheck")
                    except KeyboardInterrupt as e:
                        _say(f"\nSTOPPED ({e or 'SIGINT'}) before it could say what it found. Run this again; if the market has settled, today.")
                        return 1
            elif a.pc_cmd == "review-proof":
                r = stage_b_recovery.review(api, led)
            else:
                r = stage_b_recovery.reinstate(api, led, typed, by="owner: kt prodcheck reinstate-proof")
            typed = None
        except stage_b_recovery.Refused as e:
            print(f"REFUSED: {e}" + (". Nothing of the exchange's records was read or kept by this. If the market has settled, this check is still to be "
                                     "made today" if a.pc_cmd == "recheck" else ""))
            return 2
        r["stage_b_passed"] = prodcheck.stage_b_passed(led)
        r["halted"] = led.halted()
        _p({k: v for k, v in r.items() if k != "approval_phrase"})       # a phrase: on the owner's terminal only
        if a.pc_cmd == "recheck":
            _show_kept(r)
            print({"valid": "\nVALID: the order, its fills and the market's settlement or position, as the exchange shows them now, agree with Stage B's record.",
                   "incomplete": "\nINCOMPLETE: something could not be read, reads as an earlier state, or is not shown any more (`incomplete` "
                                 "says which). Nothing was concluded and the proof is as it was; the pilot refuses until a check reads VALID.",
                   "invalid": "\nINVALID: Stage B's proof is invalidated and the record is halted. Clearing the halt does not restore "
                              "it. Read `kt prodcheck review-proof`; only your reviewed reinstatement can. " + stage_b_recovery.ONLY_WHILE_LISTED + ".",
                   "no_proof": "\nThere is no Stage B proof on this record to check." + ("" if "kept" not in r else
                               " The market's settlement was asked for all the same, because Kalshi has no archive of settlements; what is kept of it is shown "
                               "above. It closes nothing by itself. `prodcheck recover` shows what became of the attempt: once the market has settled, run it "
                               "the same day and, if you agree with the plan it shows, apply it then")}[r["verdict"]])
            return 0 if r["verdict"] == "valid" else 1
        if a.pc_cmd == "review-proof":
            if r.get("approval_phrase"):
                print("\nThis was READ-ONLY. If you have reviewed the records above and want exactly this written into Stage B's "
                      "record (nothing is sent), run `prodcheck reinstate-proof` (after the migration: sudo kt-exec-run "
                      "prodcheck reinstate-proof) and type the reinstatement phrase at its prompt. The halt stays after it, "
                      "for you to clear.", flush=True)
                try:
                    with _terminal("prodcheck review-proof's phrase") as term:
                        term.show(f"\nREINSTATEMENT PHRASE, shown on this terminal only:\n\n    {r['approval_phrase']}\n\n")
                except (owner_terminal.TerminalRefused, OSError):
                    print("Its phrase is shown on an interactive terminal only, and this command has none: run it again by "
                          "hand in an interactive session to see it.")
                return 0
            print("\nIt cannot be reinstated now: " + "; ".join(r["cannot_reinstate"]) + ". Until it is, Stage B stays failed and the pilot blocked. "
                  + stage_b_recovery.ONLY_WHILE_LISTED + ".")
            return 1
        print(f"\nREINSTATED. {r['note']}")
        return 0
    finally:
        led.close()


BALANCE_STAMP = "balance.stamp"   # the machine's balance limit, in the sender's folder: modes/sender.py's file (a test keeps them equal)


def _space_balance_reads(api, ledger):
    """Every balance request of this command, by either key, keeps the machine's balance limit as a person's command
    does (`kalshi_client.owner_balance_spacing`): Stage A, and Stage B's review, preview and execute, which each ask
    the balance twice. Its file lies beside the record the command uses. What it writes there, at each request and at
    each answer, is a boot id and a clock reading, no account data."""
    from . import kalshi_client
    spacing = kalshi_client.owner_balance_spacing(os.path.join(os.path.dirname(os.path.abspath(ledger.path)), BALANCE_STAMP))
    if hasattr(api, "share_balance_limit"):
        api.share_balance_limit(spacing)                 # both keys' requests, counted together
    elif hasattr(api, "balance_spacing"):
        api.balance_spacing = spacing                    # a client holding the data key alone
    return spacing


def _review_blockers(path) -> list[str]:
    """Every reason `kt prodcheck review` refuses, read from the files as they are NOW: the review asks before its
    first request and again after its last. Nothing here waits, clears, repairs or makes anything."""
    from .money import ZERO, dec
    from .modes import stage_b_recovery
    try:
        cfg = _read_cfg(path)
    except Exception as e:  # noqa: BLE001 - a configuration that cannot be read now refuses
        return [f"the configuration cannot be read now ({type(e).__name__})"]
    out = []
    if cfg["prodcheck"].get("enabled") is True:
        out.append("Stage B is switched on (prodcheck.enabled is true): a review runs only while it is off; with it on, the "
                   "command is `prodcheck preview`, which stores an approval")
    if cfg["production"].get("read_enabled") is not True:
        out.append("production reads are off (production.read_enabled is false): a review reads the exchange")
    folder = cfg["pilot"].get("sender_state_dir")
    if not folder or not _sender_side(cfg):
        return out + ["a review runs as the isolated sender's user, after the migration: `sudo kt-exec-run prodcheck review ...`"]
    folder = str(folder)
    for name, stop in (("the feed owner's", os.path.join(str(cfg["state_dir"]), "STOP")), ("the sender's", os.path.join(folder, "STOP"))):
        try:
            os.stat(stop)
        except FileNotFoundError:
            out.append(f"{name} STOP switch ({stop}) is not set: a review runs only with both set (`kt stop`; `sudo kt-exec-run stop`)")
        except OSError as e:
            out.append(f"{name} STOP switch ({stop}) cannot be examined ({type(e).__name__}): it is not verifiably set")
    pointer = str(cfg.get("record_pointer") or stage_b_record.DEFAULT_POINTER)
    if pointer != stage_b_record.POINTER:
        return out + ["the configuration names another record pointer than when this command started"]
    record = os.path.join(folder, stage_b_record.NAME)
    ok, why = stage_b_record.decide(record, pointer, sender_side=True)
    if not ok:
        return out + [f"not Stage B's record: {why}"]
    led = None
    try:
        led = Ledger(record, readonly=True)
        s, proof = stage_b_record.summary(led), stage_b_recovery.proof_state(led)
        fills, settlements = len(led.fills()), len(led.settlements())
    except Exception as e:  # noqa: BLE001 - shown by name; nothing is assumed about what it holds
        return out + [f"Stage B's record cannot be read ({type(e).__name__}): nothing is known about it"]
    finally:
        if led is not None:
            led.close()
    try:
        seen = len(stage_b_record.witness_entries(folder))
    except stage_b_record.RecordRefused as e:
        return out + [str(e)]
    spent = [f"{s['intents']} order(s) on record"] if s["intents"] else []
    spent += [f"{seen} witness line(s) (each written before a reservation)"] if seen else []
    spent += [f"the witness names order(s) the record does not hold, or cannot be read ({', '.join(s['lost'])})"] if s["lost"] else []
    spent += [f"{fills} fill(s)"] if fills else []
    spent += [f"{settlements} settlement(s)"] if settlements else []
    spent += ["a Stage B proof"] if proof["proof"] else []
    spent += ["an invalidated Stage B proof"] if proof["invalidated"] else []
    spent += [f"a reservation of {s['charged']}"] if dec(s["charged"]) > ZERO else []
    if spent:
        out.append("Stage B was attempted on this record (" + "; ".join(spent) + "): no second attempt is authorized and there is "
                   "nothing to review. `sudo kt-exec-run prodcheck recover` reads it")
    if s["unresolved"]:
        out.append(f"{s['unresolved']} unresolved order(s) on the record")
    if s["halted"]:
        out.append(f"the record is halted ({s['halted']})")
    if s["armed"]:
        out.append(f"{s['armed']} approval(s) armed on the record: `sudo kt-exec-run disarm` revokes them")
    st = _ledgers_status(folder)
    for name, why in sorted(st["unreadable"].items()):
        out.append(f"{name} in the sender's folder cannot be read ({why})")
    for name, v in sorted(st["ledgers"].items()):
        if name == stage_b_record.NAME:
            continue
        if v["armed_authorizations"] or (v["pilot_armed"] and not v["pilot_stopped"]) or v["shadow_run"] or v.get("backfill_run"):
            out.append(f"{name} in the sender's folder has an approval or a run armed: `sudo kt-exec-run disarm`")
    return out


class _HeldByAnother(Exception):
    pass


def _record_read_lock(record: str, what: str = "review", whose: str = "Stage B's record"):
    """A ledger's (Stage B's record's) writer lock, held SHARED for `what`, a command that only reads it: no command that writes it (a preview, an execute,
    either key's Stage A, a recovery, a migration step) can start while it is held, and none is under way when it is
    taken. `kt disarm` and the emergency stop take no lock and are never held up. The lock file is opened read-only and
    never made here: without one, it does not run. Returns the open descriptor; closing it releases the lock."""
    import fcntl
    try:
        fd = os.open(record + ".lock", os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    except FileNotFoundError:
        raise _HeldByAnother(f"{whose} has no writer lock file ({record}.lock): a {what} makes none" +
                             (". Both keys' Stage A make it; run them first" if whose == "Stage B's record" else "")) from None
    try:
        fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
    except OSError:
        os.close(fd)
        raise _HeldByAnother(f"another kt command holds {whose} (its writer lock): run the {what} again once it has ended") from None
    return fd


def _redactor(api=None, led=None):
    """For everything a review prints: the two keys' ids, their fingerprints, the account bindings, the pinned exchange
    user id, and any run id or approval phrase, replaced by [redacted]."""
    from . import keyscope
    secret = set()
    for v in (getattr(api, "key_id", None), getattr(api, "data_key_id", None)):
        if v:
            secret |= {str(v), keyscope.fingerprint(v)}
    for v in (getattr(api, "account", None), getattr(api, "data_account", None)):
        if v:
            secret.add(str(v))
    try:
        uid = led.get_meta("exchange_user_id") if led is not None else None
    except Exception:  # noqa: BLE001
        uid = None
    if uid:
        secret.add(str(uid))
    pats = (re.compile(r"\bpc-[0-9a-f]{16}\b"), re.compile(r"APPROVE\s+\S+(\s+\S+)?"))

    def redact(text) -> str:
        text = str(text)
        for s in sorted(secret, key=len, reverse=True):
            text = text.replace(s, "[redacted]")
        for p in pats:
            text = p.sub("[redacted]", text)
        return text
    return redact


def _prodcheck_review(a, cfg) -> int:
    """`kt prodcheck review` (`sudo kt-exec-run prodcheck review ...`): the terms a preview would show, after every check a
    preview makes, with Stage B switched OFF and both STOP switches set, on the migrated sender's record opened read-only
    and a client that cannot write. Nothing is stored: no approval, phrase or run id, so nothing can be executed from it
    (`modes/prodcheck.review`). Its one bookkeeping write is the machine's balance limit (balance.stamp: a boot id and a
    clock reading, no account data), at each of its two balance reads: the execution key's own, then the data key's
    read of the market's exchange shard, asked no sooner than `OWNER_BALANCE_SPACING_MS` after the first was answered."""
    from . import kalshi_client
    from .modes import prodcheck
    redact = _redactor()

    def refuse(reasons, note="Nothing was stored. Nothing to execute: a review makes no approval.") -> int:
        print("REVIEW ONLY: REFUSED\n  - " + "\n  - ".join(redact(r) for r in reasons) + f"\n{note}")
        return 2
    first = _review_blockers(a.config)
    if first:
        return refuse(first, "Nothing was read from the exchange and nothing was stored.")
    record = os.path.join(str(cfg["pilot"]["sender_state_dir"]), stage_b_record.NAME)
    try:
        fd = _record_read_lock(record)
    except _HeldByAnother as e:
        return refuse([str(e)], "Nothing was read from the exchange and nothing was stored.")
    led = None
    try:
        again = _review_blockers(a.config)           # the lock is held now: nothing that writes the record is running
        if again:
            return refuse(again, "Nothing was read from the exchange and nothing was stored.")
        led = Ledger(record, readonly=True)
        try:
            api = kalshi_client.connect_review("prod", subaccount=int(cfg["account"].get("subaccount", 0)))
        except Exception as e:  # noqa: BLE001 - message only; no request was made
            return refuse([f"{type(e).__name__}: {e}"], "Nothing was read from the exchange and nothing was stored.")
        redact = _redactor(api, led)
        spacing = kalshi_client.owner_balance_spacing(os.path.join(os.path.dirname(record), BALANCE_STAMP))
        try:
            r = prodcheck.review(api, led, _fees(cfg), ticker=a.ticker, side=a.side, count=a.count, limit=a.limit,
                                 account=api.account, guard=lambda: _review_blockers(a.config), spacing=spacing)
        except Exception as e:  # noqa: BLE001 - every failure refuses; nothing was stored either way
            reqs = api.signed()
            return refuse([f"{type(e).__name__}: {e}"], f"Nothing was stored (requests signed: data key {reqs['data']}, execution "
                          f"key {reqs['execution']}, every one a read). Nothing to execute: a review makes no approval.")
    finally:
        if led is not None:
            led.close()
        os.close(fd)
    t = r["terms"]
    print(redact(json.dumps(r, indent=2, default=str, sort_keys=True)))
    print(redact(f"\nREVIEW ONLY: {t['order']}, {t['count']} contract(s) of {t['ticker']}\n"
                 f"  maximum purchase cost  {t['max_purchase_cost']}\n"
                 f"  expected fee           {t['expected_fee_at_limit']}   (what the fee rule expects if it fills at the limit)\n"
                 f"  fee reservation        {t['fee_bound']}   (the conservative bound a real order would reserve; not a cost)\n"
                 f"  maximum all-in         {t['max_total_cost']}   (purchase plus reservation; the ceiling is 5.00)\n"
                 "Nothing was stored: no approval, phrase or run id. It locks no price and does not qualify Stage B.\n"
                 "Every request it made was a read; nothing was sent to the exchange."))
    return 0


def _prodcheck_switch(a, cfg):
    """`prodcheck on` and `prodcheck off`: Stage B's recorded switch (`stage_b_switch`). Local only: no key is loaded
    and no request is made. `off` always records (every open approval revoked, a new generation); `on` refuses
    unless the configuration says `enabled = true`, every STOP switch is set and the record is usable."""
    from .modes import prodcheck
    if a.pc_cmd == "off":
        try:
            led = _db(cfg, stage_b_record.NAME)        # no writer lock, as `disarm`: it works while a preview or an execute runs
        except Exception as e:  # noqa: BLE001 - nothing is known to be recorded: said so
            print(f"OFF FAILED: Stage B's record cannot be opened ({type(e).__name__}: {e}). Nothing was recorded and no "
                  "approval is known to be revoked. `enabled = false` in the configuration also stops Stage B and voids "
                  "every approval (it changes the file); then look at the record")
            return 1
        try:
            sw, n = stage_b_switch.switch_off(led, by="prodcheck off")
        except Exception as e:  # noqa: BLE001 - the transaction did not commit: nothing changed
            print(f"OFF FAILED: {type(e).__name__}: {e}. Nothing was recorded and no approval is known to be revoked. "
                  "`enabled = false` in the configuration also stops Stage B and voids every approval; then run this again")
            return 1
        finally:
            led.close()
        print(f"Stage B switched OFF in its record (generation {sw['generation']}); {n} open approval(s) revoked, for good. "
              "Every approval made before is void, whatever the configuration says later; Stage B stays off until "
              "`prodcheck on`. Set `enabled = false` in the configuration as well.")
        return 0
    loaded = cfg.get(CONFIG_FILE)
    if loaded is None:
        print("REFUSED: no configuration file was given: Stage B's switch is recorded for one configuration file")
        return 2
    if cfg["prodcheck"].get("enabled") is not True:
        print("REFUSED: the configuration does not say `[prodcheck] enabled = true`: switch it on there first")
        return 2
    try:
        led = _db(cfg, stage_b_record.NAME, writer=True)
    except SingleWriterError:
        print("REFUSED: another kt command holds Stage B's record (its writer lock): nothing was switched on; run this "
              "again once it has ended")
        return 2
    try:
        prodcheck._local_record(led)                    # halted, superseded, or missing an order its witness saw: refused
        if led.intents():
            raise prodcheck.CheckRefused("Stage B's one attempt is on this record: nothing is switched on (no second attempt "
                                         "is authorized; the owner reviews it: `prodcheck recover`, then `prodcheck status`)")
        sw, n = stage_b_switch.switch_on(led, loaded["path"], loaded, stop_files=_stop_files(cfg))
    except (prodcheck.CheckRefused, stage_b_switch.SwitchError) as e:
        print(f"REFUSED: {e}")
        return 2
    finally:
        led.close()
    print(f"Stage B switched ON in its record (generation {sw['generation']}), for this configuration file exactly as it "
          f"is now and for this boot; {n} earlier approval(s) revoked. Every STOP switch is still set: this sends "
          "nothing and removes no switch. Any change to the configuration file, `prodcheck off`, `disarm`, an "
          "emergency stop or a restart of the machine switches it off again.")
    return 0


def _switch_refusal(cfg) -> str | None:
    """Before a preview or an execute loads a key: Stage B switched on in its record, for the configuration file this
    command read (the same instance). Files only."""
    path = os.path.join(_check_state(cfg), stage_b_record.NAME)
    try:
        led = Ledger(path, readonly=True)
    except Exception as e:  # noqa: BLE001 - nothing is assumed about a record that cannot be read
        return f"Stage B's record cannot be read ({type(e).__name__}): its switch is not known to be on"
    try:
        st = stage_b_switch.require(led)
    except stage_b_switch.SwitchError as e:
        return str(e)
    finally:
        led.close()
    if not stage_b_switch.same_file(cfg.get(CONFIG_FILE), st):
        return ("this command read another configuration file, or another instance of it, than the one Stage B was "
                "switched on with: nothing was loaded or sent; `prodcheck on` again if that change was meant")
    return None


# ---- Stage B's phrases: shown on the owner's terminal only, typed back with echo off (owner_terminal; Prompt 21) -------
APPROVAL = re.compile(r"APPROVE (pc-[0-9a-f]{16}) ([0-9a-f]{16})")     # prodcheck.phrase: the preview's run id and code
REINSTATEMENT = re.compile(r"REINSTATE ([0-9a-f]{12}) ([0-9a-f]{16})")  # stage_b_recovery.review: the invalidation and code
NO_ARGUMENTS = {
    "execute": "If it was an approval phrase, it may now be in your shell's history and sudo's log: void it with `disarm` "
               "(after the migration: sudo kt-exec-run disarm) and run a new preview.",
    "reinstate-proof": "If it was the reinstatement phrase, it may now be in your shell's history and sudo's log; it "
                       "reinstates only what a fresh read shows, exactly as the review did.",
}


def _terminal(what: str):
    """The owner's own terminal for this command (`owner_terminal.Terminal.open`: interactive only). The tests put a
    scripted one in its place; tests/test_owner_terminal.py and tests/systemd/ run the real one on real terminals."""
    return owner_terminal.Terminal.open(what)


def _phrase_arguments(a) -> bool:
    """Anything given to `prodcheck execute` or `reinstate-proof`, as a phrase was given before Prompt 21 (--approve,
    --run-id or a bare word): refused, and never repeated in what is printed."""
    return (getattr(a, "legacy_approve", None) is not None or getattr(a, "legacy_run_id", None) is not None
            or bool(getattr(a, "legacy_words", None)))


def _hhmmss(ms: int) -> str:
    from datetime import datetime, timezone
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).strftime("%H:%M:%S UTC")


def _armed_terms(led) -> list[str]:
    """What each armed Stage B approval of this record would send, from its stored preview: its terms and time, never
    its run id or code."""
    from .modes import prodcheck
    rows = led.db.execute("SELECT preview, expires_ts FROM authorizations WHERE kind=? AND consumed_ts IS NULL AND "
                          "revoked_ts IS NULL AND expires_ts > ? ORDER BY created_ts", (prodcheck.KIND, led.now())).fetchall()
    out = []
    for r in rows:
        t = json.loads(r["preview"])
        out.append(f"{t.get('order')}, {t.get('count')} contract(s) of {t.get('ticker')}, at most {t.get('max_total_cost')} "
                   f"all-in, until {_hhmmss(r['expires_ts'])}")
    return out


def _ask_approval(led, term) -> tuple[str, str]:
    """`prodcheck execute`: the armed approvals' terms shown, then their phrase asked for with echo off. Returns (the
    run id the phrase names, the phrase); the phrase itself is checked by `prodcheck.execute`."""
    from .modes import prodcheck
    armed = _armed_terms(led)
    if not armed:
        raise prodcheck.CheckRefused("no Stage B approval is armed in its record (none was made, or each was used, revoked or "
                                     "has expired): nothing was asked for or used; a new preview makes one")
    term.show("Stage B approvals armed in its record (each good for its one order, once, until its time):\n"
              + "".join(f"  {t}\n" for t in armed)
              + "THIS SENDS REAL MONEY. Type the approval phrase its preview showed, then Enter. It is not shown as you "
                "type; Ctrl-C stops and uses nothing.\n")
    typed = term.ask_hidden("Approval phrase: ")
    m = APPROVAL.fullmatch(typed)
    if m is None:
        raise prodcheck.CheckRefused("what was typed is not a Stage B approval phrase (APPROVE, then its run id and its code, as "
                                     "its preview showed them): nothing was used")
    return m.group(1), typed


def _show_approval(term, p: dict) -> None:
    term.show("\nAPPROVAL PHRASE, shown on this terminal only (it is not in this command's other output): good for "
              f"this one order, once, until {_hhmmss(p['expires_ts'])}\n\n    {p['approval_phrase']}\n\n"
              "THE NEXT STEP MOVES REAL MONEY. To send exactly this order, run `prodcheck execute` (after the migration: "
              "sudo kt-exec-run prodcheck execute) and type this phrase at its prompt; it is not shown as you type. To "
              "void it now: `prodcheck off`, or `disarm`.\n")


def _attempt_since(led, before: int) -> str | None:
    """After an execute that stopped: None where the record holds no attempt but those of `before`, so that nothing was sent;
    else the client order id of the one it put there, or "" where the record cannot be read now."""
    try:
        rows = led.intents()
    except Exception:  # noqa: BLE001 - it cannot say, so an order may be on it
        return ""
    return rows[-1]["client_order_id"] if len(rows) > before else None


def _approval_after(led, run_id: str) -> str:
    """For an execute that put no order on record: what became of the approval typed for it. "" where the record cannot say."""
    try:
        row = led.db.execute("SELECT consumed_ts, revoked_ts FROM authorizations WHERE run_id=?", (run_id,)).fetchone()
    except Exception:  # noqa: BLE001 - it cannot say: nothing is claimed of it
        return ""
    if row is None:
        return ""
    if row["consumed_ts"] is not None:
        return "The approval you typed is used up: nothing can be sent with it any more."
    return ("The approval you typed is revoked: nothing can be sent with it any more." if row["revoked_ts"] is not None else
            "The approval you typed was not used.")


def _witnessed(led) -> bool:
    """Whether Stage B's witness holds an attempt that this record does not: one that stopped between the two."""
    try:
        return bool(stage_b_record.lost(led))
    except Exception:  # noqa: BLE001 - it cannot say; the next preview refuses, and says why
        return False


LAST_WORDS_S = stopping.LAST_WORDS_S


@contextmanager
def _one_interrupt(seen: list, code, *, to_the_end: bool):
    """Inside it the first Ctrl-C, SIGTERM (`kt-emergency-stop`) or SIGHUP (the terminal went away) is put in `seen` and is a
    KeyboardInterrupt, and any later one is ignored, so that nothing cuts short what is done about the first. (Killed by one
    of them, the command would leave no exit code of its own, and systemd, under `kt-exec-run`, calls that a clean end: 0.)
    What is not done `LAST_WORDS_S` later (a terminal held by Ctrl-S takes no more text) is left, and the process ends with
    `code()`. Once the caller puts anything in `seen`, every signal is ignored; with `to_the_end` they stay ignored: the
    process ends with this command, and Python takes a moment to end."""
    old = {}

    def first(signum, _frame):
        if not seen:
            seen.append(signum)
            signal.setitimer(signal.ITIMER_REAL, LAST_WORDS_S)
            raise KeyboardInterrupt(signal.Signals(signum).name)
    if threading.current_thread() is threading.main_thread():
        old[signal.SIGALRM] = signal.signal(signal.SIGALRM, lambda *_: os._exit(code()))
        for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
            old[sig] = signal.signal(sig, first)
    try:
        yield
    finally:
        if old:
            signal.setitimer(signal.ITIMER_REAL, 0)
        for sig, h in old.items():
            signal.signal(sig, signal.SIG_IGN if to_the_end else signal.SIG_DFL if h is None else h)


def _say(text: str = "", stream: str = "stdout") -> None:
    """Printed, with what its buffer still held, if that still can be: the exit code must not depend on it."""
    try:
        print(text, file=getattr(sys, stream), flush=True, end="\n" if text else "")
    except (OSError, ValueError):
        setattr(sys, stream, open(os.devnull, "w"))         # what is still in its buffer would fail once more at the end, and change the code


def _prodcheck_execute(a, cfg) -> int:
    """`prodcheck execute`, whose exit code holds however it ends. 2 is only for an order never put on record: nothing was
    sent. Whatever stops the command once one was (a fault, a signal, a result that cannot be printed): 3, never the 2 of a
    refusal, nor a 0."""
    attempt = {"seen": []}                         # the first signal; and, set as the order is about to be made, its record and how many that holds

    def on_record() -> str | None:
        return _attempt_since(attempt["led"], attempt["before"]) if "led" in attempt else None

    def stopped(e) -> int:
        if getattr(e, "signum", 0):                # the prompt took the signal itself: what is said from here on has its five seconds too
            signal.setitimer(signal.ITIMER_REAL, LAST_WORDS_S)
        kept = on_record()
        if kept is None:
            if isinstance(e, KeyboardInterrupt):
                _say(f"\nStopped ({e}) before any order was put on record: no order was sent.")
            else:                                  # as `main` says it, but here, where a signal can still end a terminal that takes no text
                _say(f"REFUSED/ERROR: {type(e).__name__}: {e}", "stderr")
            if "led" in attempt:
                if (became := _approval_after(attempt["led"], attempt["run_id"])):
                    _say("\n" + became)
                if _witnessed(attempt["led"]):
                    _say("\nThe one attempt is spent all the same: its line in the witness file, which is written first, stays.")
            _say()
            return 2
        _say(f"\nTHIS COMMAND STOPPED AFTER ITS ORDER WAS PUT ON RECORD ({type(e).__name__}: {e}). It may have been sent, and nothing shown here "
             "proves how it ended. The one attempt is spent, and nothing is sent again."
             + (f" Keep the attempt's client order id: {kept}." if kept else "") + " Look, read-only: this same command with "
             "`prodcheck recover`. Read docs/RUNBOOK.md, \"An order whose outcome is not proven\".")
        return 3
    with _one_interrupt(attempt["seen"], lambda: 2 if on_record() is None else 3, to_the_end=getattr(a, "whole_process", False)):
        try:
            try:
                code = _prodcheck(a, cfg, attempt)
                sys.stdout.flush()                 # a result that did not reach its reader is no result
            except (Exception, SystemExit) as e:
                code = stopped(e)
            attempt["seen"].append(0)              # a signal that comes later has nothing left to stop
        except KeyboardInterrupt as e:             # raised once at most, wherever in the above it came
            code = stopped(e)
        return code


def _refuse_phrase_arguments(a) -> bool:
    """`prodcheck execute` or `reinstate-proof` given anything at all: refused before the configuration, a ledger or a
    key is read (`main`), and what was given is never repeated (it may be a phrase)."""
    if not (getattr(a, "cmd", None) == "prodcheck" and getattr(a, "pc_cmd", None) in NO_ARGUMENTS and _phrase_arguments(a)):
        return False
    print(f"REFUSED: `prodcheck {a.pc_cmd}` takes no arguments: it asks for its phrase on your terminal, with echo off, "
          "so that a phrase is never on a command line (your shell's history, the process list, sudo's log). Nothing "
          f"was read, used or sent, and what was given is not repeated here. {NO_ARGUMENTS[a.pc_cmd]}")
    return True


def cmd_prodcheck(a, cfg):
    if _refuse_phrase_arguments(a):                    # (main refuses it first; here for a caller that skips main)
        return 2
    return _prodcheck_execute(a, cfg) if a.pc_cmd == "execute" else _prodcheck(a, cfg)


def _prodcheck(a, cfg, attempt: dict | None = None):
    from .modes import prodcheck
    if a.pc_cmd in ("on", "off"):
        return _prodcheck_switch(a, cfg)
    if a.pc_cmd == "review":
        return _prodcheck_review(a, cfg)
    if a.pc_cmd == "recover":
        return _prodcheck_recover(a, cfg)
    if a.pc_cmd in ("recheck", "review-proof", "reinstate-proof"):
        return _prodcheck_proof(a, cfg)
    if a.pc_cmd == "status" and (not os.path.exists(os.path.join(_check_state(cfg), stage_b_record.NAME)) or not cfg["prodcheck"].get("enabled")
                                 or not _reads_as_the_record(cfg)):
        if not cfg["production"].get("read_enabled") and not cfg["prodcheck"].get("enabled"):
            print("REFUSED: production access is disabled in config.")
            return 2
        with _or_says_what_keeps_it(cfg):
            r = prodcheck.follow_up_exchange_only(_connect(cfg, "prod"), a.order_id)     # read-only, on the data key
        _p(_nothing_kept(cfg, r))
        return 0
    if not cfg["prodcheck"].get("enabled"):
        print("REFUSED: the Stage B production order test is disabled (prodcheck.enabled is false in config).")
        return 2
    led = term = None
    if a.pc_cmd in ("preview", "execute"):
        # Files only, before any key is loaded: the record's own refusals first (not the record, halted, superseded, an
        # order its witness saw missing; for a preview, the one attempt already made), then Stage B's recorded switch
        # for the very file this command read; then the owner's own terminal, where a phrase is shown or typed, and
        # for execute the phrase, typed with echo off.
        led = _db(cfg, stage_b_record.NAME, writer=True)
        try:
            if a.pc_cmd == "preview":
                prodcheck._one_attempt(led)
            prodcheck._local_record(led)
            if (why := _switch_refusal(cfg)):
                raise prodcheck.CheckRefused(why)
            term = _terminal(f"prodcheck {a.pc_cmd}")
            if a.pc_cmd == "execute":
                run_id, typed = _ask_approval(led, term)
        except BaseException:
            if term is not None:
                term.close()
            led.close()
            raise
    # status only reads, on the data key; the preview and the one order need the execution key
    try:
        api = _connect(cfg, "prod", role="data" if a.pc_cmd == "status" else "execution")
        if led is not None:
            # A preview and an execute each ask the balance twice (the execution key's own read, then the data key's
            # read of the market's shard). Unspaced, the second comes inside the exchange's documented limit of one
            # balance request a second, which would refuse it if that limit counts the account and not each key.
            _space_balance_reads(api, led)
        fees = _fees(cfg)
    except BaseException:
        if term is not None:
            term.close()
        if led is not None:
            led.close()
        raise
    if a.pc_cmd == "preview":
        with term:
            p = prodcheck.preview(api, led, fees, ticker=a.ticker, side=a.side, count=a.count, limit=a.limit,
                                  account=api.account)
            _p({k: v for k, v in p.items() if k not in ("approval_phrase", "preview_hash")})   # its phrase: the terminal only
            print("\nThis was READ-ONLY: nothing was sent.", flush=True)
            try:
                _show_approval(term, p)
            except OSError:
                led.revoke_authorization(p["run_id"], "its phrase could not be shown on the owner's terminal")
                raise prodcheck.CheckRefused("its approval phrase could not be shown on your terminal, so the approval was "
                                             "revoked at once: nothing can be sent with it; run a new preview") from None
    elif a.pc_cmd == "execute":
        attempt.update(led=led, before=len(led.intents()), run_id=run_id)
        with term:
            r = prodcheck.execute(api, led, fees, run_id=run_id, approval=typed, account=api.account, stop_file=_stop_file(cfg),
                                  stop_files=_stop_files(cfg), interrupted=lambda: bool(attempt["seen"]))
        del typed
        _p(r)
        if r.get("order_id"):
            print("\nRECEIPT: keep this order id. If this machine is lost, settlement can still be read with\n"
                  f"  kt --config <cfg> prodcheck status --order-id {r['order_id']}")
        elif r.get("status") == UNSENT:
            print(f"\nNo order was sent ({r.get('reason')}). It was already on record by then, so the one attempt is spent. There is nothing to keep.")
        elif r.get("client_order_id"):
            print(f"\nRECEIPT: no order id came back. Keep the attempt's client order id: {r['client_order_id']}. What became of it is read\n"
                  "from the exchange's records, read-only: kt --config <cfg> prodcheck recover. It is never sent again.")
        else:
            print(f"\nNo order was sent ({r.get('reason')}): there is nothing to keep, and this approval is used up.")
        if r.get("status") == REJECTED:
            print(f"\nTHE EXCHANGE REFUSED THIS ORDER: {r.get('reason')}\nNothing was bought. The order was on record by then, so the one "
                  "attempt is spent, and no second attempt is authorized.")
        if (kept := r.get("exchange_answers")):
            print(f"\nWhat the exchange answered is kept as it came, for this record's owner alone: {kept['file']}"
                  + ("" if not kept.get("could_not_be_kept") else "\n(one answer could not be written there; the order's own record above is complete all the same)"))
        if r.get("status") in NON_TERMINAL:
            print("\nHOW THIS ORDER ENDED IS NOT PROVEN YET. Its whole reservation stays held, the record is halted and the one attempt is spent. "
                  "Nothing is sent again. Read docs/RUNBOOK.md, \"An order whose outcome is not proven\".")
            return 3
        if (halt := led.halted()):
            print(f"\nSTAGE B'S RECORD IS HALTED: {halt}\nThis is no finished check, whatever the order's own status above says, and Stage B is not "
                  "passed. Nothing is sent again. Look first, read-only: this same command with `prodcheck recover`")
            return 1
        if r.get("status") == UNSENT or not r.get("client_order_id"):          # nothing was sent
            return 2
        if r.get("position_reconciled") is False:
            print("\nSTAGE B IS NOT PROVEN: the position does not match this record's fills, or could not be read (\"position_note\" or "
                  "\"stage_b_proof\" above says which). Nothing is sent again. Look again, read-only: this same command with `prodcheck recover`")
            return 3
    else:
        with _or_says_what_keeps_it(cfg):
            try:
                led = _db(cfg, "prodcheck.db", writer=True)      # its check of the proof may record an invalidation
                r = prodcheck.follow_up(api, led, a.order_id)
            except SingleWriterError:
                print("REFUSED: another kt command holds Stage B's record (its writer lock): run this again once it has ended")
                return 2
            except ExchangeError:
                raise                                            # nothing more is asked after a read that failed or was refused
            except prodcheck.CheckRefused:                       # another order of the account: the exchange alone knows of it
                r = prodcheck.follow_up_exchange_only(api, a.order_id)
            except Exception as e:  # noqa: BLE001 - a record that is damaged inside: what the exchange shows is the answer all the same
                damaged = _unusable(e)
                try:
                    r = dict(prodcheck.follow_up_exchange_only(api, a.order_id), RECORD=damaged)
                except Exception:                                    # no answer to say it beside: it is said all the same
                    print("RECORD: " + damaged)
                    raise
        _p(r if "proof_recheck" in r else _nothing_kept(cfg, r))      # not proven: nothing was held against the record, and nothing was kept
    return 0


def _utc_ms(text: str) -> int:
    """A time the operator typed, in milliseconds: UTC when it names no offset, and its own offset when it does."""
    from datetime import datetime, timezone
    t = datetime.fromisoformat(text)
    t = t.replace(tzinfo=timezone.utc) if t.tzinfo is None else t.astimezone(timezone.utc)
    return int(t.timestamp() * 1000)


def cmd_shadow(a, cfg):
    """Shadow is READ-ONLY: observation, and paper trading on an in-process mock. `preview`, `arm` and `run` are
    refused until every gate of their phase is met; neither they nor anything they lead to can send an order.
    `rehearse` is offline, on made-up input; `status` and `report` read files only."""
    import time
    from .modes import shadow, shadow_run
    if a.sh_cmd == "rehearse":
        from .modes import series_rehearsal
        state = os.path.join(cfg["state_dir"], "rehearsal", "series")
        r = (series_rehearsal.rehearse_standin(state, phase=a.phase) if a.stand_in
             else series_rehearsal.rehearse(cfg["artifacts_dir"], state, phase=a.phase))
        print(series_rehearsal.render(r))
        return 1 if r["problems"] else 0
    if a.sh_cmd == "status":
        _p(shadow_run.status(cfg["state_dir"], int(time.time())))
        return 0
    if a.sh_cmd == "report":
        _p(shadow_run.report(cfg["state_dir"], a.run_id, markets=a.markets))
        return 0
    if a.sh_cmd == "run":
        if not cfg["production"].get("read_enabled"):
            print("REFUSED: production read access is disabled (production.read_enabled is false in config).")
            return 2
        from .engine import PermitError
        try:
            st = shadow_run.start(state_dir=cfg["state_dir"], artifacts_dir=cfg["artifacts_dir"], connect_api=lambda: _connect(cfg, "prod"),
                                  fees=_fees(cfg), stop_file=_stop_file(cfg), notify=_sd_notify, evaluator=_evaluator(cfg),
                                  seal_key=cfg["blind"].get("seal_public_key"))
        except (guards.IsolationError, PermitError):             # a refusal: exit 2, which the unit never retries
            raise
        except Exception as e:  # noqa: BLE001 - a fault of the run: exit 3; a restart goes on only if the authorization allows resuming
            print(f"SHADOW RUN FAILED: {type(e).__name__}: {e}", file=sys.stderr)
            return 3
        _p(st if st.get("blind") else {k: st.get(k) for k in ("run_id", "phase", "ended", "restart", "counts", "feed", "markets_left_unreported", "paper",
                                                              "what_this_is") if k in st})
        print(f"shadow run ended: {st['ended']}   (read-only: no order was sent, and none could be)")
        return 0
    blind, seal_key = getattr(a, "blind", False), cfg["blind"].get("seal_public_key")
    def sealable(phase):                                         # what a blind observation needs before anything else is looked at
        from .modes import blind as blinded
        shadow.permits_for(phase, blind=True)
        blinded.usable(seal_key)
    if blind:
        sealable(a.phase)
    control = _db(cfg, "control.db")
    def observed(phase):                                         # the paper phase reads what the observe phase's own record shows
        if phase != "paper":
            return None
        from .modes import pilot_live
        return pilot_live.entry_inputs(cfg["state_dir"], int(time.time()))
    with_evaluator = _evaluator(cfg) is not None                  # then a paper run needs the pilot's permission as well
    if a.sh_cmd == "check":
        fs = observed(a.phase)
        r = shadow.readiness(control, cfg["artifacts_dir"], fs, phase=a.phase,
                             permits=shadow.permits_for(a.phase, evaluator=with_evaluator and a.phase == "paper", blind=blind))
        _p(r)
        say = "BLOCKED, model unarmed" if not r["ready"] else "ready" if shadow.waits_for(fs) is None else "ready to start WAITING, and for nothing else"
        print(f"SHADOW ({a.phase} phase{', blind' if blind else ''}): {say}   (shadow can never send an order)")
        return 0 if r["ready"] else 1
    # Every gate is checked BEFORE anything connects: while the window is sealed nothing here touches a network. The
    # paper phase reads each input's readiness from the observe phase's own record and the spot record, files only
    # (`pilot_live.entry_inputs`): the options input is never ready in this build, so the paper phase refuses; the
    # observe phase does not need ready inputs (finding out whether they are is what it is for).
    phase, path = getattr(a, "phase", "paper"), os.path.join(cfg["state_dir"], "shadow.db")
    if a.sh_cmd == "arm" and os.path.exists(path):               # the phase is the stored preview's; an unknown id is refused by `arm` itself
        ro = Ledger(path, readonly=True)
        row = ro.db.execute("SELECT preview FROM authorizations WHERE run_id=? AND kind=?", (a.run_id, shadow.KIND)).fetchone()
        ro.close()
        if row is not None:
            stored = json.loads(row["preview"])
            phase, with_evaluator = stored.get("phase", "paper"), bool((stored.get("pilot_evaluator") or {}).get("configured"))
            blind = bool(stored.get("blind"))
            if blind:
                sealable(phase)
    fs = observed(phase)
    shadow.require_ready(control, cfg["artifacts_dir"], fs, phase=phase,
                         permits=shadow.permits_for(phase, evaluator=with_evaluator and phase == "paper", blind=blind))
    if not cfg["production"].get("read_enabled"):
        print("REFUSED: production read access is disabled (production.read_enabled is false in config).")
        return 2
    api = _connect(cfg, "prod")                                  # read-only: no write permit is ever bound for shadow
    led = _db(cfg, "shadow.db")
    if a.sh_cmd == "preview":
        if a.history_from and phase != "observe":
            raise shadow.ShadowBlocked("--history-from belongs to the observe phase")
        p = shadow.preview(control, led, cfg["artifacts_dir"], env=api.env, account=api.account, end_ts=_utc_ms(a.until),
                           resume_after_restart=a.resume_after_restart, phase=phase, feed_status=fs,
                           history_from_s=_utc_ms(a.history_from) // 1000 if a.history_from else None, evaluator=with_evaluator, blind=blind, seal_key=seal_key,
                           spot_record=os.path.join(cfg["state_dir"], "spot-minutes.db"))
        _p(p)
        what = ("A BLIND OBSERVATION ONLY (what the rule answers is sealed; you see the health of the feeds)" if blind else
                "OBSERVATION ONLY (no decision, no paper order, no profit and loss)" if phase == "observe" else "OBSERVATION AND PAPER TRADING ONLY")
        print(f"\nThis authorizes {what}. To arm it, run within five minutes:\n"
              f"  kt --config <cfg> shadow arm --run-id {p['run_id']} --approve \"{p['approval_phrase']}\"\n"
              "and then start the run itself with:  kt --config <cfg> shadow run")
        lacks = p.get("spot_minutes_nobody_asks_for")
        if lacks:                                                # last, just above the prompt
            never = [(lacks.get("of_those_in_the_protected_window", 0), "the protected window"), (lacks.get("of_those_in_a_closed_interval", 0), "a closed interval")]
            print(f"\nNOTE, before you arm this: {lacks['minutes']} minutes of the rule's last seven days ({lacks['first']} to {lacks['last']}) are\n"
                  f"on no record, and this run never asks for them: the rule would have no value before {lacks['the_rule_has_no_value_before']}.")
            if lacks["minutes"] > sum(n for n, _where in never):
                print("Only  kt backfill  asks for them, from an hour and two minutes after this run's permission began. Run it first, then preview this again.")
            for n, where in never:
                if n:
                    print(f"{n} of them lie in {where}: nothing ever asks for those, and the rule waits until seven days after its end.")
    else:
        permit = shadow.arm(control, led, cfg["artifacts_dir"], run_id=a.run_id, approval=a.approve, env=api.env, account=api.account,
                            feed_status=fs, seal_key=seal_key)
        _p(dict(armed=permit.run_id, phase=permit.phase, until_ts=permit.end_ts, can_send_orders=False, **({"blind": True} if permit.blind else {})))
    return 0


def cmd_backfill(a, cfg):
    """Historical spot minutes for the variance clock: a separate mode with its own permission and its own authorization.
    `plan` and `status` read this engine's own files and nothing else; `demo` is offline, on made-up minutes and a
    made-up venue. `preview` and `arm` ask nothing of any host. `run` is the only command here that makes a request:
    to one public host, for the minutes the armed authorization names. No command here can send an order."""
    import time
    from .modes import backfill
    spot = os.path.join(cfg["state_dir"], "spot-minutes.db")
    enabled = cfg["backfill"].get("enabled") is True
    if a.bf_cmd == "demo":
        from .modes import backfill_demo
        out = a.out or os.path.join(cfg["state_dir"], "rehearsal", "backfill-demo.json")
        rep = backfill_demo.run(os.path.join(cfg["state_dir"], "rehearsal", "backfill-demo"), artifacts_dir=cfg["artifacts_dir"], out_path=out, clock_part=not a.no_clock)
        print(backfill_demo.render(rep))
        print(f"report: {out}")
        return 0 if rep["result"] == "PASS" else 1
    if a.bf_cmd == "status":
        st = backfill.status(cfg["state_dir"], int(time.time()))
        if a.json:
            _p(st)
        else:
            print(backfill.render(st))
        return 0
    span = dict(days=store_days(a.days), from_s=_utc_ms(a.since) // 1000 if a.since else None, until_s=_utc_ms(a.until) // 1000 if a.until else None,
                check_days=a.check_days) if a.bf_cmd in ("plan", "preview") else {}
    under = a.bf_cmd in ("plan", "preview") and a.warmup_exception
    if under and (a.days is not None or a.since or a.until):
        raise backfill.BackfillBlocked("under the warm-up exception no range is named: it is the one its forward start needs (kt warmup plan)")
    if a.bf_cmd == "plan":
        if under:
            from .modes import warmup
            control = _db(cfg, "control.db", readonly=True)
            try:
                lift = warmup.current(control)
                if lift is None:
                    raise backfill.BackfillBlocked(f"no warm-up exception is in force ({warmup.why_not(control)})")
            finally:
                control.close()
            _p(backfill.plan(os.path.join(cfg["state_dir"], warmup.STORE), int(time.time()), check_days=a.check_days, lift=lift))
        else:
            control = _db(cfg, "control.db", readonly=True) if os.path.exists(os.path.join(cfg["state_dir"], "control.db")) else None
            try:
                closed = permissions.closed_spans(control)
            finally:
                if control is not None:
                    control.close()
            if closed is None:
                raise backfill.BackfillBlocked("the list of closed intervals on record cannot be read (kt permit status), and no request is planned without it")
            _p(backfill.plan(spot, int(time.time()), closed=closed, **span))
        print("A plan only: nothing was asked of any host, and nothing can be before the owner's permission for history (kt permit status).")
        return 0
    if a.bf_cmd == "run":
        rep = backfill.run(state_dir=cfg["state_dir"], enabled=lambda: _switch(a.config, "backfill", "enabled"), stop_file=_stop_file(cfg))
        _p({k: rep[k] for k in ("run_id", "ended", "why", "requests_sent", "requests_at_most", "authorization_still_open", "counts")})
        print(backfill.render(backfill.status(cfg["state_dir"], int(time.time()))))
        return 0 if rep["ended"] == "complete" else 3
    control, led = _db(cfg, "control.db"), _db(cfg, "backfill.db")
    if a.bf_cmd == "preview":
        p = backfill.preview(control, led, spot, enabled=enabled, permission=a.permission, pace_ms=a.pace_ms, open_hours=a.open_hours,
                             warmup_exception=bool(under), **({"check_days": a.check_days} if under else span))
        _p(p)
        print("\nThis authorizes requests to ONE public host for one-minute spot candles, and nothing else. It cannot send an order.\n"
              "Read `data_permission_stated_by_the_owner` above: it is your statement, recorded with the authorization.\n"
              f"To arm it, run within five minutes:\n  kt --config <cfg> backfill arm --run-id {p['run_id']} --approve \"{p['approval_phrase']}\"\n"
              "and then start the run itself with:  kt --config <cfg> backfill run")
    else:
        permit = backfill.arm(control, led, enabled=enabled, run_id=a.run_id, approval=a.approve)
        _p(dict(armed=permit.run_id, first_minute_s=permit.first_s, end_minute_s=permit.end_s, open_until_ts=permit.end_ts, can_send_orders=False))
    return 0


def store_days(days):
    from .strategy_a import store
    return store.LOAD_DAYS if days is None else days


def cmd_warmup(a, cfg):
    """The Coinbase warm-up exception: PROPOSED, NOT ADOPTED in this build (`modes/warmup.py`). `plan` and `status` are
    arithmetic and files only and work while it is not adopted; `preview`, `approve` and `revoke` write the owner's
    approval to the control ledger and ask nothing of any host. Fetching is the separate `kt backfill` authorization.
    Nothing here can send an order."""
    import time
    from .modes import warmup
    if a.wu_cmd == "plan":
        iv = warmup.interval(_utc_ms(a.forward_start) // 1000)
        _p(dict(iv, adopted_in_this_build=warmup.ADOPTED is True))
        print("Arithmetic only: nothing was asked of any host and nothing was recorded." + (
            "" if warmup.ADOPTED is True else " The exception is NOT adopted in this build: the owner's date policy is in force."))
        return 0
    if a.wu_cmd == "status":
        st = warmup.status(cfg["state_dir"], int(time.time()))
        _p(st) if a.json else print(warmup.render(st))
        return 0
    control = _db(cfg, "control.db")
    try:
        if a.wu_cmd == "preview":
            p = warmup.preview(control, forward_start_s=_utc_ms(a.forward_start) // 1000, evaluation_archived=a.evaluation_archived,
                               permission_scope=a.permission_scope)
            _p(p)
            print("\nThis approves HOLDING the minutes listed under `interval.held_under_the_exception`, for this one forward start, and nothing\n"
                  "else. It asks nothing of any host: fetching them takes a separate authorization (kt backfill preview --warmup-exception).\n"
                  f"To approve it, run within five minutes:\n  kt --config <cfg> warmup approve --run-id {p['run_id']} --approve \"{p['approval_phrase']}\"")
        elif a.wu_cmd == "approve":
            lift = warmup.approve(control, run_id=a.run_id, approval=a.approve)
            _p(dict(approved=lift.run_id, forward_start_s=lift.forward_start_s, first_s=lift.first_s, end_s=lift.end_s, can_send_orders=False))
        else:
            rid = warmup.revoke(control, a.why)
            _p(dict(revoked=rid))
    finally:
        control.close()
    return 0


def cmd_ladder(a, cfg):
    """The hourly ladder: this engine's reads of the books against what the exchange published, and what the
    difference does to the rule. `report` and `export` read the shadow run's own record, files only. `revalue` and
    `sensitivity` run the frozen code in the strategy environment WITHOUT A NETWORK (on the server: `sudo kt-offline
    ladder ...`); `sensitivity` is development-only, on the handoff's SYNTHETIC scenario. No command here connects
    to anything, decides an order or changes the rule; none of their numbers reaches a registered test."""
    from .strategy_a import client, ladder
    shadow_dir = os.path.join(cfg["state_dir"], "shadow")
    if a.ld_cmd == "sensitivity":
        out = a.out or os.path.join(cfg["state_dir"], "rehearsal", "ladder-sensitivity.json")
        os.makedirs(os.path.dirname(os.path.abspath(out)), exist_ok=True)
        rep = client.run_ladder_study("sensitivity", cfg["artifacts_dir"], out, delays=tuple(int(x) for x in a.delays.split(",")))
        print(ladder.render_sensitivity(rep))
        print(f"report: {out}")
        return 0 if rep["self_checks"] == "PASS" else 1
    path = os.path.join(shadow_dir, "ladder.db")
    if not os.path.exists(path):
        print(f"NO RECORD: {path} is not there. The hourly ladder's record is written by a shadow run.")
        return 1
    span = dict(from_s=_utc_ms(a.since) // 1000 if a.since else None, to_s=_utc_ms(a.until) // 1000 if a.until else None)
    store = ladder.QuoteStore(path, readonly=True)
    try:
        if a.ld_cmd == "report":
            rep = ladder.reconcile(store, examples=a.examples, **span)
            if a.json:
                _p(rep)
            else:
                print(ladder.render(rep))
            return 0
        export = a.out if a.ld_cmd == "export" else (a.export or os.path.join(shadow_dir, "ladder-export.json"))
        if a.ld_cmd == "export" or not a.export:
            ex = ladder.export(store, **span)
            with open(export, "w") as fh:
                json.dump(ex, fh)
            print(f"export: {export}   markets with fetched candles {len(ex['markets'])}; hours {len(ex['hours'])}; "
                  f"seconds {sum(len(m['seconds']) for m in ex['markets'].values())}")
            if a.ld_cmd == "export":
                return 0
            if not ex["markets"]:
                print("NOTHING TO RE-PRICE: no market on record has had its published candles fetched yet.")
                return 1
    finally:
        store.close()
    out = a.out or os.path.join(shadow_dir, "ladder-revalue.json")
    rep = client.run_ladder_study("revalue", cfg["artifacts_dir"], out, export=export)
    print(ladder.render_revalue(rep))
    print(f"report: {out}")
    return 0 if rep["reproduced"]["result"] == "PASS" else 1


def _pilot_rehearsal_through_the_runner(cfg) -> int:
    from . import measure
    from .modes import pilot_live
    r = pilot_live.rehearse_standin(os.path.join(cfg["state_dir"], "rehearsal", "pilot-live"))
    res, m = r["result"], r["market"] or {}
    print(f"MODE: {r['label']}\nMODEL PIN: {r['model_pin']}\nrun {r['run_id']}   market {r['ticker']}   ledger {r['ledger_path']}")
    print(f"how it was played: {r['how_it_was_played']}")
    if res is not None:
        print(f"seconds decided {res['seconds_decided']}; orders decided by the rule {res['orders_decided_by_the_rule']}; "
              f"sent to the MOCK exchange {r['orders_sent_to_the_mock_exchange']}; blocked by execution safeguards {len(res['safeguard_blocks'])}")
        print(f"frozen ledger: {res['frozen_ledger']}   paper against frozen on the same orders: {res['paper_vs_frozen_on_the_same_orders']}")
    print(f"pilot stopped: {r['pilot_stopped']}   result seen: {m.get('result')}   unresolved: {r['unresolved']}")
    print("other markets of the series (no pilot, no order, no roll): " + (", ".join(f"{o['ticker']} ({o['note']})" for o in r["other_markets"]) or "none"))
    print(reconcile.render(r["reconciliation"]))
    if res is not None:
        print(measure.render(res["measurement"]))
    for line in r["problems"]:
        print("REHEARSAL FAILED: " + line)
    return 1 if r["problems"] else 0


def _pilot_recover(a, cfg, state_dir) -> int:
    """`kt pilot recover`: read-only on the exchange, with the DATA key alone; both STOP switches may be set and the
    pilot switched off. Without `--apply` it writes nothing anywhere; with it, exactly the plan whose code is given goes
    into the sender's own ledger, in one transaction (`modes/pilot_recovery.py`)."""
    from . import kalshi_client
    from .modes import pilot_recovery
    if not cfg["production"].get("read_enabled"):
        print("REFUSED: production reads are disabled in config (production.read_enabled is false); recovery reads the exchange with the data key")
        return 2
    if not _apply_options(a, "pilot recover"):
        return 2
    isolated = bool(cfg["pilot"].get("sender_state_dir"))
    if isolated and not _sender_side(cfg):
        print("REFUSED: on this server the pilot's ledger is the isolated sender's, and this user cannot read it: sudo kt-exec-run pilot recover")
        return 2
    command = "sudo kt-exec-run pilot recover" if isolated else "kt pilot recover"
    clock, client_clock = _clocks()
    connect = (lambda: kalshi_client.connect_recovery("prod", subaccount=int(cfg["account"].get("subaccount", 0)), clock=client_clock))
    try:
        if a.apply:
            done, p = pilot_recovery.apply(connect, state_dir, plan=a.plan, by=a.by, clock=clock)
            print(pilot_recovery.render(p, applied=done.code, command=command))
        else:
            p = pilot_recovery.inspect(connect, state_dir, clock=clock)
            print(pilot_recovery.render(p, command=command))
    except pilot_recovery.Refused as e:
        print(f"REFUSED: {e}")
        return 2
    except SingleWriterError:
        print("REFUSED: another kt command holds the pilot's ledger (its writer lock): run this again once it has ended. Nothing was changed")
        return 2
    return pilot_recovery.exit_code(p)


def _pilot_live(a, cfg) -> int:
    """`preview`, `run`, `report`, `recover`: the isolated sender (`modes/sender.py`) and its records. The first two are
    refused while `pilot.enabled` is false and while any gate is unmet, before anything connects; `run` is the only
    command of this engine that arms Strategy A, and on the server only `sudo kt-pilot-start <run>` starts it. `report`
    reads files; `recover` reads the exchange with the data key (`_pilot_recover`)."""
    import time
    from .engine import PermitError
    from .modes import pilot, pilot_live, sender
    where = _sender_link(cfg)
    if a.pl_cmd == "report":
        _p(pilot_live.report(where["state_dir"], a.run_id))
        return 0
    if a.pl_cmd == "recover":
        return _pilot_recover(a, cfg, where["state_dir"])
    enabled = bool(cfg["pilot"].get("enabled"))
    clock, client_clock = _clocks()
    # Both keys: the read-only data key for every read, the execution key for its own balance read and the order alone
    # (`modes/pilot_keys.py`), each over its own pool of connections. Loaded only after every offline gate has passed.
    common = dict(state_dir=where["state_dir"], feed_state_dir=where["feed_state_dir"], published_dir=where["published_dir"],
                  artifacts_dir=cfg["artifacts_dir"], connect_api=lambda: _connect(cfg, "prod", role="execution", pooled=True, clock=client_clock),
                  fees=_fees(cfg), enabled=enabled, socket_path=where["socket_path"], clock=clock)
    if a.pl_cmd == "preview":
        # Its phrase is shown on the owner's own terminal only, never in this command's output, as Stage B's is (Prompt
        # 21): the gates first (their refusals need no terminal), then the terminal; a preview whose phrase cannot be
        # shown there is revoked at once, so no approval exists that nobody saw.
        p = sender.preview(ticker=a.ticker, **common)
        try:
            term = _terminal("`pilot preview`")
        except BaseException:
            sender.revoke_preview(where["state_dir"], p["run_id"], "its phrase could not be shown on the owner's terminal")
            raise
        with term:
            _p({k: v for k, v in p.items() if k not in ("approval_phrase", "preview_hash")})
            print("\nThis is a preview; nothing was sent.", flush=True)
            try:
                term.show("\nARM PHRASE, shown on this terminal only (it is not in this command's other output): good once, for this run "
                          f"alone, within five minutes and before the market opens\n\n    {p['approval_phrase']}\n\n"
                          "THE NEXT STEP MOVES MONEY: it arms the rule on this one market, with at most "
                          f"${pilot.PER_MARKET_CAP} of gross purchases including fees. To run it, as root:\n"
                          f"  sudo kt-pilot-start {p['run_id']}\nwhich asks for this phrase with echo off. To void it now: sudo kt-exec-run disarm\n")
            except OSError:
                sender.revoke_preview(where["state_dir"], p["run_id"], "its phrase could not be shown on the owner's terminal")
                raise pilot.PilotBlocked("its arm phrase could not be shown on your terminal, so the preview was revoked at once: "
                                         "nothing can be armed with it; run a new preview") from None
        return 0
    try:
        out = sender.run(run_id=a.run_id, approval_file=a.approval_file, notify=_sd_notify, peer_uid=where["peer_uid"],
                         peer_unit=where["peer_unit"], **common)
    except (pilot.PilotBlocked, guards.IsolationError, PermitError):   # a refusal: nothing was armed
        raise
    _p({k: out.get(k) for k in ("run_id", "ticker", "ended", "pilot_stopped", "halted", "orders_sent", "blocked_signals", "budgets",
                               "reconciled", "unresolved", "notes", "ledger")})
    print(out["reconciliation"])
    print(f"pilot ended: {out['ended']}. It is stopped for good; nothing is armed. Report: kt --config <cfg> pilot report   (at {int(time.time())})")
    return 0 if out["reconciled"] and out["unresolved"] == [] else 1            # None: they could not be listed


def cmd_pilot(a, cfg):
    from .modes import pilot
    if a.pl_cmd in ("preview", "run", "report", "recover"):
        return _pilot_live(a, cfg)
    if a.pl_cmd == "rehearse" and a.through_runner:
        return _pilot_rehearsal_through_the_runner(cfg)
    if a.pl_cmd == "rehearse":
        from . import measure
        from .modes import pilot_run
        state = os.path.join(cfg["state_dir"], "rehearsal")
        r = pilot_run.rehearse_standin(state) if a.stand_in else pilot_run.rehearse(cfg["artifacts_dir"], state, ticker=a.ticker)
        print(f"MODE: {r['label']}\nMODEL PIN: {r['model_pin']}\nrun {r['run_id']}   market {r['ticker']}   ledger {r['ledger_path']}")
        print(f"seconds decided {r['seconds_decided']}; orders decided by the rule {r['orders_decided_by_the_rule']}; "
              f"sent to the MOCK exchange {r['orders_sent_to_the_mock_exchange']}; blocked by execution safeguards {len(r['safeguard_blocks'])}")
        print(f"pilot stopped: {r['actual_stopped']}   paper pilot stopped: {r['paper_stopped']}   unresolved: {r['unresolved']}")
        print(f"frozen ledger: {r['frozen_ledger']}   paper against frozen on the same orders: {r['paper_vs_frozen_on_the_same_orders']}")
        print(reconcile.render(r["reconciliation"]))
        print(measure.render(r["measurement"]))
        problems = ([] if r["reconciliation"]["reconciled"] else ["the account did not reconcile"]) + (["unresolved orders"] if r["unresolved"] else [])
        # a live run goes on without the frozen ledger; a rehearsal exists to compare all three (from the structured record)
        problems += qualify.frozen_ledger_problems(r.get("frozen_available"), (r.get("qualification_evidence") or {}).get("orders"))
        for line in problems:
            print("REHEARSAL FAILED: " + line)
        return 1 if problems else 0
    control = _db(cfg, "control.db", clock=_clocks()[0])          # the wall clock (moved only by an offline test's offset)
    try:
        blockers = _pilot_gates(cfg, control)
    finally:
        control.close()
    files = [b for b in blockers if not b.startswith("account:") and b != STAGE_B_NOT_JUDGED_HERE]   # judged at the preview
    print("PILOT: BLOCKED, disarmed" if files else "PILOT: every gate that can be read from files is met. Nothing is armed: the account is "
          "judged from the exchange at `kt pilot preview`, and only `kt pilot run` with a fresh preview's exact phrase arms")
    for b in blockers:
        print("  - " + b + ("   (judged from the exchange at `kt pilot preview`)" if b.startswith("account:") else ""))
    return 1 if files else 0


def cmd_exposure(a, cfg):
    """Every interval recorded as exposed for future research: the control ledger's and, for the user who owns it,
    the isolated sender's (its pilot's market is recorded in its own ledger). Each user sees its own records:
    `kt exposure` and, after the migration, `sudo kt-exec-run exposure`."""
    rows = []
    control = os.path.join(cfg["state_dir"], "control.db")
    if os.access(control, os.R_OK):
        rows += [dict(r) for r in _db(cfg, "control.db").exposures()]
    sender = _check_state(cfg)
    pilot_db = os.path.join(sender, "pilot.db")
    if os.path.realpath(sender) != os.path.realpath(cfg["state_dir"]) and os.path.exists(pilot_db):
        led = Ledger(pilot_db, readonly=True)
        try:
            rows += [dict(r, recorded_in="the isolated sender's pilot ledger") for r in led.exposures()]
        finally:
            led.close()
    _p(rows)
    return 0


def parser() -> argparse.ArgumentParser:
    """Every command and option. Kept apart from main() so that the documents' commands can be checked against it."""
    ap = argparse.ArgumentParser(prog="kt", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--config", help="TOML config (see config/example.toml)")
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("replay", help="offline end-to-end run on a synthetic fixture (default mode)")
    s.add_argument("--fixture", default=DEFAULT_FIXTURE)
    s.add_argument("--simulate-actual", action="store_true", help="add a SIMULATED third ledger")
    s.set_defaults(fn=cmd_replay)
    s = sub.add_parser("import-model", help="verify digest, safely extract and manifest-check the private handoff")
    s.add_argument("--zip", default="incoming/strategy-a-v1.zip")
    s.add_argument("--expected-file", default="incoming/EXPECTED_SHA256")
    s.add_argument("--expected", help="the EXPECTED_SHA256 line from the research session")
    s.set_defaults(fn=cmd_import)
    s = sub.add_parser("import-handoff", help="verify digest and write an OPERATIONAL handoff's documents with every numeral masked (never run, never a model)")
    s.add_argument("--zip", required=True)
    s.add_argument("--expected", help="the EXPECTED_SHA256 line supplied separately by the owner")
    s.add_argument("--expected-file", help="a file holding that line")
    s.add_argument("--outer-digest-only", action="store_true",
                   help="accept an archive that has no MANIFEST.json on its outer digest alone; the record says so")
    s.set_defaults(fn=cmd_import_handoff)
    s = sub.add_parser("handoff-open", help="open ONE file of an imported handoff with its numbers, after reading its masked copy")
    s.add_argument("--zip", required=True)
    s.add_argument("--expected", help="the EXPECTED_SHA256 line supplied separately by the owner")
    s.add_argument("--expected-file", help="a file holding that line")
    s.add_argument("--path", required=True, help="the file's path inside the archive, as the record lists it")
    s.add_argument("--reason", required=True, help="what its masked copy showed (documentation, code, configuration)")
    s.set_defaults(fn=cmd_handoff_open)
    s = sub.add_parser("approve-model", help="owner: pin an imported artifact for development, offline replay and paper trading")
    s.add_argument("--digest", required=True)
    s.add_argument("--reviewed-by", required=True, help="the owner (who reviewed `kt model-summary`)")
    s.add_argument("--statement", default="", help="the owner's own words, recorded verbatim")
    s.add_argument("--recorded-by", default="", help="who typed the command, if not the owner")
    s.add_argument("--real-money", action="store_true",
                   help="a SEPARATE later record extending the approval to real-money trading; needs its exact statement")
    s.set_defaults(fn=cmd_approve)
    s = sub.add_parser("model-summary", help="what the owner is asked to approve: digests, review findings, parity")
    s.add_argument("--digest", default=None)
    s.set_defaults(fn=cmd_model_summary)
    sub.add_parser("model-check", help="read-only: the approved model, its files, its import record and its verified parity as they are now; "
                   "the model pin each run records").set_defaults(fn=cmd_model_check)
    s = sub.add_parser("parity", help="offline: the live wrapper against the handoff's synthetic scenario, second by second")
    s.add_argument("--digest", default=None)
    s.add_argument("--quick", action="store_true", help="skip the later-change replays (never counts as verified)")
    s.set_defaults(fn=cmd_parity)
    sub.add_parser("status", help="read-only overview of switches, halts, gates").set_defaults(fn=cmd_status)
    sub.add_parser("stop", help="set the independent stop switch").set_defaults(fn=cmd_stop)
    sub.add_parser("disarm", help="stop switch + revoke every outstanding authorization").set_defaults(fn=cmd_disarm)
    s = sub.add_parser("resume", help="remove the stop switch (arms nothing)")
    s.add_argument("--confirm", default="")
    s.set_defaults(fn=cmd_resume)
    s = sub.add_parser("clear-halt", help="clear a durable halt once nothing is unresolved")
    s.add_argument("--db", required=True)
    s.add_argument("--by", required=True)
    s.set_defaults(fn=cmd_clear_halt)
    s = sub.add_parser("rebind", help="deliberately re-authorize a ledger after rotating credentials")
    s.add_argument("--db", required=True)
    s.add_argument("--env", required=True, choices=["demo", "prod"])
    s.add_argument("--key", choices=("data", "execution"), default="data",
                   help="the key whose account the ledger is bound to: execution for prodcheck.db (Stage B) and pilot.db (the BTC pilot), data otherwise")
    s.add_argument("--by", required=True)
    s.add_argument("--confirm", default="")
    s.set_defaults(fn=cmd_rebind)
    s = sub.add_parser("resolve-unknown", help="put Kalshi's own written statement about one order on record, where nothing else proves how it "
                                               "ended (settles nothing itself; never resends; writes nothing unless --apply is given)")
    s.add_argument("--db", required=True)
    s.add_argument("--intent", required=True)
    s.add_argument("--filled", required=True, help="how many contracts Kalshi says were filled (0 only where it said that none was)")
    s.add_argument("--answered-at", required=True, help="when Kalshi said so, with its time zone, e.g. 2027-01-05T14:30:00-05:00")
    s.add_argument("--statement", required=True, help="its reference and its words, naming the order's client id or order id")
    s.add_argument("--key", choices=("data", "execution"), default="data",
                   help="the key whose account the ledger is bound to: execution for prodcheck.db (Stage B) and pilot.db (the BTC pilot). Every read is signed by the read-only data key either way; the execution key signs nothing here")
    _apply_arguments(s, "record exactly the statement an earlier run showed")
    s.set_defaults(fn=cmd_resolve_unknown)
    s = sub.add_parser("stage-b-record", help="ADMIN, run by kt-exec-migrate only: which Stage B ledger is the record (inspect, or move it)")
    d = s.add_subparsers(dest="sbr_cmd", required=True)
    o = d.add_parser("inspect", help="read-only: what the ledger holds, and what keeps it from moving")
    o.add_argument("--db", required=True)
    o.add_argument("--as", dest="side", choices=("source", "destination", "other"), required=True)
    o.add_argument("--other", default="", help="source: the ledger that would become the record")
    o.add_argument("--source-id", default="", help="destination: the id the source was superseded with, on a re-run")
    for name, other in (("supersede", "the ledger that becomes the record"), ("claim", "the ledger it takes over from"),
                        ("release", "the ledger that becomes the record again"), ("reclaim", "the ledger it takes back from")):
        o = d.add_parser(name)
        o.add_argument("--db", required=True)
        o.add_argument("--id", required=True)
        o.add_argument("--other", required=True, help=other)
        o.add_argument("--by", required=True)
        if name in ("claim", "reclaim"):
            o.add_argument("--digest", required=True, help="the other ledger's digest, as its supersede/release printed it")
    s.set_defaults(fn=cmd_stage_b_record)
    s = sub.add_parser("fees", help="show expected fee vs worst case vs reservation for an order (offline)")
    for n in ("ticker", "count", "limit"):
        s.add_argument("--" + n, required=True)
    s.add_argument("--date", help="YYYY-MM-DD for effective-dated rules")
    s.set_defaults(fn=cmd_fees)
    s = sub.add_parser("ack-release", help="CLOSED in this build: it states that the December read was an eligible one (see `kt permit`). Only an "
                                           "offline rehearsal writes it, into records of its own")
    s.add_argument("--statement", required=True)
    s.add_argument("--by", required=True)
    s.add_argument("--read-completed-at", required=True, help="when the read completed, UTC, as 2026-12-30T00:52:00Z")
    s.add_argument("--evidence", required=True, help="what you checked to confirm the read is complete, eligible and archived, where and when")
    s.set_defaults(fn=cmd_ack_release)
    s = sub.add_parser("permit", help="one separate permission for each BTC activity, each closed until you give it: status, give, revoke")
    d = s.add_subparsers(dest="pm_cmd", required=True)
    d.add_parser("status", help="which are open, and why each other one is not (files only)")
    o = d.add_parser("give", help="show the exact terms on your terminal and ask for the line shown there; starts, arms and sends nothing")
    o.add_argument("use", choices=permissions.USES)
    o.add_argument("--until", required=True, help="when it ends, UTC, as 2027-01-05T00:00Z (diagnostic, history, pilot: 7 days at most; "
                                                  "blind, paper: 31). A restart of this machine ends it too")
    o.add_argument("--from", dest="begin", help="when it begins, UTC (default: the moment its terms are shown)")
    o.add_argument("--closed", nargs=2, action="append", metavar=("FROM", "TO"),
                   help="a time in which nothing of BTC runs on this machine and whose candles and markets are not asked for, then or later, UTC; repeat "
                        "for more. PERMANENT: every later permission keeps it and no command takes it back. The rule has no value until seven days "
                        "after it. Name it before its data comes in: what is on record already stays and goes on being read")
    o.add_argument("--basis", required=True, help="why you give it, in your own words: what you read or were told, by whom and when")
    o.add_argument("--by", required=True)
    o.add_argument("--research-file", help="blind, paper, pilot: the name of research's statement this rests on (this engine does not read it)")
    o.add_argument("--research-sha256", help="blind, paper, pilot: that statement's SHA-256, as research sent it to you")
    o = d.add_parser("revoke", help="close one now: every new connection and request is refused, a run under it ends at its next second (one whose "
                                    "process is down cannot go on) and an armed pilot ends (exit 0 only when that is so and it is in the ledger)")
    o.add_argument("use", choices=permissions.USES)
    o.add_argument("--by", required=True)
    o.add_argument("--why", required=True)
    s.set_defaults(fn=cmd_permit)
    s = sub.add_parser("data-grant", help="owner record that one source's data may be used for the named uses, with the basis checked")
    s.add_argument("source", choices=list(guards.DATA_SUBJECTS))
    s.add_argument("--use", action="append", required=True, choices=[*guards.DATA_USES, guards.HEALTH_USE],
                   help="one use; repeat for more (no wildcard). health: deribit alone, for feed-check --options-health and nothing else")
    s.add_argument("--basis", required=True, help="the agreement or written answer you checked: which, its date and what it covers")
    s.add_argument("--by", required=True)
    s.add_argument("--region", action="append", help="a route's grant only (deribit): an ISO 3166 code the basis covers, as US-OH or US; "
                                                     "repeat for more")
    s.add_argument("--expires", help="when the grant ends, UTC, as 2027-01-05T00:00Z (a route's grant needs one, 7 days at most)")
    s.set_defaults(fn=cmd_data_grant)
    s = sub.add_parser("data-withdraw", help="withdraw one source's data grant: its next connection or request is refused")
    s.add_argument("source", choices=list(guards.DATA_SUBJECTS))
    s.add_argument("--by", required=True)
    s.add_argument("--why", required=True)
    s.set_defaults(fn=cmd_data_withdraw)
    s = sub.add_parser("reconcile", help="read-only reconciliation report for a ledger file")
    s.add_argument("--db", required=True)
    s.set_defaults(fn=cmd_reconcile)
    s = sub.add_parser("demo", help="demo host / mock funds")
    d = s.add_subparsers(dest="demo_cmd", required=True)
    d.add_parser("scenarios", help="SIMULATED lifecycle scenarios on the in-process mock")
    o = d.add_parser("order", help="one IOC on the Kalshi DEMO host (mock funds)")
    for n in ("ticker", "side", "count", "limit"):
        o.add_argument("--" + n, required=True)
    d.add_parser("reconcile", help="read-only reconcile against the demo host")
    s.set_defaults(fn=cmd_demo)
    s = sub.add_parser("prod", help="Stage A: authenticated READ-ONLY production connectivity check")
    d = s.add_subparsers(dest="prod_cmd", required=True)
    o = d.add_parser("read-check", help="READ-ONLY: the key's scopes, auth, balance, one unrelated market's metadata, latency")
    o.add_argument("--ticker", required=True, help="one unrelated, non-crypto market you chose")
    o.add_argument("--key", choices=("data", "execution"), default="data",
                   help="data: the read-only key (the default); execution: the read + write::trade key Stage B needs")
    s.set_defaults(fn=cmd_prod)
    s = sub.add_parser("feed-check", help="READ-ONLY, BOUNDED, data key only, under your permission for diagnostics: the BTC feeds through the actual adapters for "
                                          "10 to 900 s, counted, and Kalshi's book text as received read by the frozen reader (no order, "
                                          "approval, record or qualification; runs ONLY while every STOP switch is set and changes none). "
                                          "Exit 0: the diagnostic succeeded, which is not eligibility; 3: it did not; 2: refused or failed")
    s.add_argument("--seconds", type=int, default=120, help="10 to 900 (default 120); a run that received too little to judge an input says "
                                                            "so, and a longer run is the remedy")
    s.add_argument("--permission", required=True, help="your statement of the basis on which this use of the sources' data is permitted "
                                                       "(shown in the report, never stored)")
    s.add_argument("--options-health", action="store_true", help="the options venue's two public routes ALONE, and only while its own switch "
                                                                 "([options_health]), your permission and your grant for health use hold: counts "
                                                                 "and one outcome for each route; no key, strategy or model (give --seconds 900)")
    s.set_defaults(fn=cmd_feed_check)
    s = sub.add_parser("timing-diagnostic", help="OPT-IN, READ-ONLY, data key only: time the pilot's six pre-order reads on its connection "
                                                 "pool, on one unrelated market (no order, no record; off in config by default)")
    s.add_argument("--ticker", required=True, help="one unrelated, non-crypto market you chose")
    s.add_argument("--samples", type=int, default=20, help="1 to 30 (default 20)")
    s.add_argument("--interval", type=float, default=2.0, help="seconds between samples, 1 to 10 (default 2)")
    s.add_argument("--balance-once", action="store_true", help="also read the balance once, with the data key (its value is not shown)")
    s.set_defaults(fn=cmd_timing_diagnostic)
    s = sub.add_parser("prodcheck", help="Stage B: one real IOC on an unrelated market, $5 ceiling incl. fees")
    d = s.add_subparsers(dest="pc_cmd", required=True)
    o = d.add_parser("preview", help="READ-ONLY preview of the exact order (loads the execution key; sends nothing)")
    for n in ("ticker", "side", "count", "limit"):
        o.add_argument("--" + n, required=True)
    o = d.add_parser("review", help="READ-ONLY, REVIEW ONLY: a preview's checks and terms with Stage B switched off and both STOP "
                                    "switches set; stores nothing (no approval: nothing to execute); the migrated sender only")
    for n in ("ticker", "side", "count", "limit"):
        o.add_argument("--" + n, required=True)
    d.add_parser("on", help="record Stage B switched ON for this configuration file and boot (needs enabled = true and every "
                            "STOP switch set; sends nothing; revokes every earlier approval)")
    d.add_parser("off", help="record Stage B switched OFF and revoke every open approval for good (no writer lock needed; "
                             "works while a preview or an execute runs)")
    o = d.add_parser("execute", help="REAL MONEY: send the previewed order once, on the execution key. No arguments: it asks "
                                     "for the preview's approval phrase on your terminal, with echo off")
    _no_phrase_arguments(o)
    o = d.add_parser("status", help="READ-ONLY follow-up by order id")
    o.add_argument("--order-id", required=True)
    o = d.add_parser("recover", help="READ-ONLY on the exchange (data key): what became of Stage B's order; writes nothing unless --apply is given; "
                                     "never resends, arms or clears a halt; works with STOP set and Stage B off")
    _apply_arguments(o, "store exactly the plan an inspection showed in Stage B's record (never an order)")
    d.add_parser("recheck", help="READ-ONLY on the exchange (data key): check Stage B's proof against the exchange's records now; "
                                 "a contradiction invalidates it and halts the record; works with STOP set and Stage B off")
    d.add_parser("review-proof", help="READ-ONLY: what reinstating an invalidated Stage B proof would write, and its phrase")
    o = d.add_parser("reinstate-proof", help="write the reviewed records into Stage B's record (nothing is sent; the halt stays). "
                                             "No arguments: it asks for the review's phrase on your terminal, with echo off")
    _no_phrase_arguments(o)
    s.set_defaults(fn=cmd_prodcheck)
    s = sub.add_parser("shadow", help="BTC shadow: READ-ONLY observation and paper trading; its authorization cannot send orders")
    d = s.add_subparsers(dest="sh_cmd", required=True)
    o = d.add_parser("check", help="every blocker of a phase (read-only, no network)")
    o.add_argument("--phase", choices=("paper", "observe"), default="paper")
    o.add_argument("--blind", action="store_true", help="observe phase: check a blind observation, whose results are sealed. Under the "
                                                        "permission named blind no other observe run is accepted: it would show its results")
    d.add_parser("status", help="the run on record, the last status it wrote, the spot record's coverage (files only)")
    o = d.add_parser("preview", help="what the shadow authorization would cover (refused until every gate of the phase is met)")
    o.add_argument("--until", required=True, help="end of the window, UTC, e.g. 2027-01-15T00:00 (at most 31 days)")
    o.add_argument("--phase", choices=("paper", "observe"), default="paper", help="observe: inputs only, the model stays unarmed")
    o.add_argument("--history-from", help="observe phase: the earliest UTC minute the spot record's candle history may be asked for "
                                          "(default, and the earliest: when the run's permission began; never inside the protected window)")
    o.add_argument("--resume-after-restart", action="store_true", help="let THIS authorization survive a restart within its window")
    o.add_argument("--blind", action="store_true", help="observe phase: seal what the rule answers to the configuration's public key "
                                                        "([blind] seal_public_key); you see the health of the feeds and nothing else. Under "
                                                        "the permission named blind no other observe run is accepted")
    o = d.add_parser("arm", help="single-use: consume a fresh shadow preview with its exact phrase")
    o.add_argument("--run-id", required=True)
    o.add_argument("--approve", required=True)
    d.add_parser("run", help="READ-ONLY: the process that holds the armed shadow run, until its window ends or it is stopped")
    o = d.add_parser("report", help="the markets a shadow run reported, summed by day (files only)")
    o.add_argument("--run-id", help="default: the run on record")
    o.add_argument("--markets", action="store_true", help="also list every market's own report")
    o = d.add_parser("rehearse", help="OFFLINE: the whole read-only run over a series, market after market, on made-up input")
    o.add_argument("--stand-in", action="store_true", help="use the scripted stand-in (no private handoff needed); NOT Strategy A")
    o.add_argument("--phase", choices=("paper", "observe"), default="paper")
    s.set_defaults(fn=cmd_shadow)
    s = sub.add_parser("pilot", help="BTC micro-pilot: gates, offline rehearsals, and (DISABLED in config) preview / run / report / recover")
    d = s.add_subparsers(dest="pl_cmd", required=True)
    d.add_parser("gates", help="every unmet precondition of the real pilot (files only)")
    o = d.add_parser("rehearse", help="OFFLINE: the whole pilot path on the in-process MOCK exchange with synthetic input")
    o.add_argument("--ticker", default="SYN15M-A", help="a market of the handoff's synthetic scenario")
    o.add_argument("--stand-in", action="store_true", help="use the scripted stand-in (no private handoff needed); NOT Strategy A")
    o.add_argument("--through-runner", action="store_true",
                   help="the pilot's LIVE run as its process makes it (listing, subscriptions, report at the result), stand-in and mock exchange")
    o = d.add_parser("preview", help="READ-ONLY preview of the pilot on one listed, not-yet-open market (refused until every gate is met)")
    o.add_argument("--ticker", required=True, help="the one KXBTC15M market you approve; it must be listed and not yet open")
    o = d.add_parser("run", help="REAL MONEY: the isolated sender; arms the previewed pilot for its one market (single use; `sudo kt-pilot-start`)")
    o.add_argument("--run-id", required=True)
    o.add_argument("--approval-file", required=True, help="the one-time file holding the preview's exact phrase (read, then removed)")
    o = d.add_parser("report", help="the report a pilot process wrote, and what its ledger says (files only)")
    o.add_argument("--run-id", default=None)
    o = d.add_parser("recover", help="READ-ONLY on the exchange (data key): what became of the pilot's orders; writes nothing unless --apply is given")
    _apply_arguments(o, "store exactly the plan an inspection showed in the sender's own ledger (never an order)")
    s.set_defaults(fn=cmd_pilot)
    s = sub.add_parser("ladder", help="the hourly ladder: live reads against published candles, re-pricing, delay study (files and offline only)")
    d = s.add_subparsers(dest="ld_cmd", required=True)
    o = d.add_parser("report", help="live minute-end quotes against the exchange's published candles: how often, where and when they differ (files only)")
    o.add_argument("--json", action="store_true", help="the whole report as JSON")
    o.add_argument("--examples", type=int, default=10)
    e = d.add_parser("export", help="what the strategy environment needs to re-price the ladder from the published candles (files only)")
    e.add_argument("--out", required=True)
    v = d.add_parser("revalue", help="OFFLINE, strategy environment: ladder values, decisions and modelled edge on the handed rows against the published candles")
    v.add_argument("--export", help="an export made earlier (default: made now from the record)")
    v.add_argument("--out", help="default: <state>/shadow/ladder-revalue.json")
    for x in (o, e, v):
        x.add_argument("--since", help="UTC, e.g. 2027-01-15T00:00: only minute ends from then on")
        x.add_argument("--until", help="UTC: only minute ends up to then")
    o = d.add_parser("sensitivity", help="DEVELOPMENT ONLY, OFFLINE: the rule with the ladder 1 to 30 s late or stale, on the handoff's SYNTHETIC scenario")
    o.add_argument("--delays", default="1,2,5,10,20,30", help="seconds, comma-separated")
    o.add_argument("--out", help="default: <state>/rehearsal/ladder-sensitivity.json")
    s.set_defaults(fn=cmd_ladder)
    s = sub.add_parser("backfill", help="spot-minute history for the variance clock: its own permission and authorization; cannot send orders")
    d = s.add_subparsers(dest="bf_cmd", required=True)
    o = d.add_parser("plan", help="what a backfill would ask for now, and how much of the 63 days is on hand (files only; no request)")
    v = d.add_parser("preview", help="create the single-use authorization (asks nothing of any host)")
    v.add_argument("--permission", required=True, help="your statement of why this use of the venue's market data is permitted (terms read, or a written answer, and when)")
    v.add_argument("--pace-ms", type=int, default=2000, help="between two requests")
    v.add_argument("--open-hours", type=int, default=24, help="how long the armed authorization stays open")
    for x in (o, v):
        x.add_argument("--days", type=int, default=None, help="whole days before today (default 64: what a strategy process is handed, the 63 days "
                                                               "the frozen clock reads and the day whose last minute comes before them)")
        x.add_argument("--warmup-exception", action="store_true", help="the protected window's minutes held under the owner's warm-up exception "
                                                                       "(NOT ADOPTED in this build: refused); no range can then be named")
        x.add_argument("--since", help="UTC, e.g. 2027-01-15T00:00: the first minute, in place of --days")
        x.add_argument("--until", help="UTC: the end of the last minute (default: an hour ago)")
        x.add_argument("--check-days", type=int, default=0, help="ask the newest N days a second time, to find candles the venue revised")
    o = d.add_parser("arm", help="consume the authorization with the exact phrase of its preview")
    o.add_argument("--run-id", required=True)
    o.add_argument("--approve", required=True)
    d.add_parser("run", help="ARMED, under your permission for history: ask the venue's candle history for the authorized minutes and store them")
    o = d.add_parser("status", help="the authorization, the last run and the 63 days on hand (files only)")
    o.add_argument("--json", action="store_true")
    o = d.add_parser("demo", help="DEVELOPMENT ONLY, OFFLINE: the whole mode on MADE-UP minutes and a made-up venue, then the frozen clock on the result")
    o.add_argument("--out", help="default: <state>/rehearsal/backfill-demo.json")
    o.add_argument("--no-clock", action="store_true", help="leave out the part that runs the frozen clock in the strategy environment")
    s.set_defaults(fn=cmd_backfill)
    s = sub.add_parser("warmup", help="the Coinbase warm-up exception: PROPOSED, NOT ADOPTED in this build; cannot send orders")
    d = s.add_subparsers(dest="wu_cmd", required=True)
    o = d.add_parser("plan", help="the exact interval and count one forward start needs (arithmetic only; works while not adopted)")
    o.add_argument("--forward-start", required=True, help="UTC, e.g. 2027-01-04T15:00")
    o = d.add_parser("preview", help="the owner's approval for one forward start, step 1 (refused while not adopted; asks nothing of any host)")
    o.add_argument("--forward-start", required=True, help="UTC; at most seven days ahead, never in the past")
    o.add_argument("--evaluation-archived", required=True, help="your statement that the official evaluation is complete and archived, and where")
    o.add_argument("--permission-scope", required=True, help="your statement of the data permission's scope, covering these dates and this use")
    o = d.add_parser("approve", help="step 2: the exact phrase of the preview, within five minutes, once")
    o.add_argument("--run-id", required=True)
    o.add_argument("--approve", required=True)
    o = d.add_parser("revoke", help="end the approval on record; its minutes are then read by nothing")
    o.add_argument("--why", required=True)
    o = d.add_parser("status", help="adopted or not, in force or not, and at the forward start how much is on hand (files only)")
    o.add_argument("--json", action="store_true")
    s.set_defaults(fn=cmd_warmup)
    sub.add_parser("safety-check", help="OFFLINE: run the failure-injection tests for the code on disk and record the outcome").set_defaults(fn=cmd_safety_check)
    sub.add_parser("recover", help="start-up recovery: leave nothing armed (no network)").set_defaults(fn=cmd_recover)
    s = sub.add_parser("service", help="long-running service: recovery, single instance, heartbeat (no feed, no order)")
    s.add_argument("--interval", type=int, default=30, help="seconds between heartbeats")
    s.set_defaults(fn=cmd_service)
    s = sub.add_parser("watch", help="the independent watcher: looks, alerts, and can ask for the STOP switches; it clears nothing and sends no order")
    d = s.add_subparsers(dest="w_cmd", required=True)
    d.add_parser("status", help="what the watcher last saw (0: nothing open, 1: something is open, 2: no sign of a running watcher)")
    o = d.add_parser("run", help="the watcher itself (kt-watch.service runs it)")
    o.add_argument("--fake-recipient", metavar="FOLDER", help="OFFLINE only (KT_OFFLINE=1): a folder on this machine plays the recipient; there is no other")
    o = d.add_parser("facts", help="what one engine user's side tells the watcher (kt-watch-facts@.service runs it, as that user)")
    o.add_argument("--side", required=True, choices=("kt", "kt-exec"))
    s.set_defaults(fn=cmd_watch)
    sub.add_parser("exposure", help="list intervals recorded as exposed").set_defaults(fn=cmd_exposure)
    return ap


# ----------------------------------------------------------------------------------- the execution key's settings
EXEC_SETTINGS_FILE = "KT_EXEC_ENV_FILE"   # set by deploy/bin/kt: the PATH of /etc/kt/exec/env, never what it holds
EXEC_SETTING = {"KALSHI_PROD_EXEC_KEY_ID": re.compile(r"[A-Za-z0-9-]{1,64}"),
                "KALSHI_PROD_EXEC_PRIVATE_KEY_FILE": re.compile(r"/[A-Za-z0-9._/-]{1,255}")}


def _no_phrase_arguments(o) -> None:
    """How a phrase was given before Prompt 21 (--approve "<phrase>", --run-id <id>, or any bare word): still parsed,
    so that `cmd_prodcheck` refuses it without argparse printing it back, and hidden from the help."""
    o.add_argument("--approve", dest="legacy_approve", nargs="*", help=argparse.SUPPRESS)
    o.add_argument("--run-id", dest="legacy_run_id", nargs="*", help=argparse.SUPPRESS)
    o.add_argument("legacy_words", nargs="*", help=argparse.SUPPRESS)


def _apply_arguments(o, what: str) -> None:
    o.add_argument("--apply", action="store_true", help=what)
    o.add_argument("--plan", default=None, help="with --apply: the code you read")
    o.add_argument("--by", default=None, help="with --apply: your name, kept in the ledger's journal")


def needs_execution_settings(a) -> bool:
    """The commands that use the execution key, and only they, are given its two settings (its id and the path of its
    file, never the key): Stage A of that key, Stage B's preview, review and execute, the pilot's preview and run, and
    the two owner commands that name a ledger bound to its account (they load no key material: `execution_signs=False`)."""
    if a.cmd == "prod":
        return getattr(a, "key", "data") == "execution"
    if a.cmd == "prodcheck":                                     # (a phrase given as an argument is refused: nothing loaded)
        return a.pc_cmd in ("preview", "review", "execute") and not _phrase_arguments(a)
    if a.cmd == "pilot":
        return a.pl_cmd in ("preview", "run")
    if a.cmd in ("rebind", "resolve-unknown"):
        return getattr(a, "key", "data") == "execution"
    return False


def execution_settings(a, environ=os.environ) -> list[str]:
    """Before anything else runs. Every other command runs with the two settings taken out of its environment, so
    nothing it calls can find the execution key. The commands that use it read them, on the server, from the file the
    wrapper names (and never reads itself): exactly the two lines `kt-exec-key` writes, or nothing at all. Returns
    the names set."""
    names = tuple(EXEC_SETTING)
    path = environ.pop(EXEC_SETTINGS_FILE, None)
    if not needs_execution_settings(a):
        for n in names + ("KALSHI_PROD_EXEC_PRIVATE_KEY_CREDENTIAL",):
            environ.pop(n, None)
        return []
    if path is None:                                             # not the server: the environment as given
        return []
    try:
        with open(path, encoding="utf-8") as fh:
            text = fh.read(4096)
    except FileNotFoundError:                                    # no execution key installed: the command says so
        return []
    except OSError as e:
        raise PermitError(f"the execution key's settings ({path}) cannot be read: {type(e).__name__}")
    got: dict[str, str] = {}
    for line in text.splitlines():
        if not line.strip():
            continue
        name, eq, value = line.partition("=")
        if not eq or name not in EXEC_SETTING or not EXEC_SETTING[name].fullmatch(value) or name in got:
            raise PermitError(f"{path} holds a line that is not one of the execution key's two settings, written as kt-exec-key "
                              "writes them: nothing of it is used (sudo kt-exec-key status)")
        got[name] = value
    if set(got) != set(names):
        raise PermitError(f"{path} does not hold both of the execution key's settings: nothing of it is used (sudo kt-exec-key status)")
    environ.update(got)
    return sorted(got)


def main(argv=None):
    p = parser()
    a, extra = p.parse_known_args(argv)
    if extra and getattr(a, "cmd", None) == "prodcheck" and getattr(a, "pc_cmd", None) in NO_ARGUMENTS:
        a.legacy_words = [*(getattr(a, "legacy_words", None) or ()), *extra]     # refused below, never repeated
    elif extra:
        p.error("unrecognized arguments: " + " ".join(extra))               # as parse_args says it, for every other command
    if _refuse_phrase_arguments(a):
        return 2
    try:
        execution_settings(a)
        if a.cmd in ("stage-b-record", "watch"):      # kt-exec-migrate's, as a ledger's owner; the watcher's: no configuration, no folder made
            return a.fn(a, None)
        cfg = _cfg(a.config)
        stage_b_record.POINTER = str(cfg.get("record_pointer") or stage_b_record.DEFAULT_POINTER)
        if cfg.get("strategy_socket"):                 # the server: the strategy runs in its own sandboxed unit
            from .strategy_a import client
            client.STRATEGY_SOCKET = str(cfg["strategy_socket"])
        a.whole_process = argv is None                 # `kt` itself: the process ends with this command
        return a.fn(a, cfg)
    except Exception as e:  # noqa: BLE001 - operator-facing: message only, never a secret-bearing traceback
        _say(f"REFUSED/ERROR: {type(e).__name__}: {e}", "stderr")
        return 2


if __name__ == "__main__":
    sys.exit(main())
