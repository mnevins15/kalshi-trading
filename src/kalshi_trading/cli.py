"""Operator CLI. `kt --help`.

Nothing here trades by default. Production is reached in stages:
  Stage A  `prod read-check`      authenticated, READ-ONLY (needs production.read_enabled)
  Stage B  `prodcheck execute`    the only command that can move real money: needs prodcheck.enabled,
                                  a passing Stage A within 24h, a fresh preview and the exact approval phrase
  Stage C  the BTC pilot          blocked until release, import, parity, shadow and a reconciled Stage B
"""
from __future__ import annotations

import argparse
import glob
import json
import os
import sys
import tomllib
from decimal import Decimal

from . import guards, importer, reconcile
from .fees import FeeBook
from .ledger import Ledger

DEFAULT_FIXTURE = os.path.join(os.path.dirname(__file__), "..", "..", "fixtures", "synthetic", "basic.json")


def _cfg(path):
    cfg = {"state_dir": "state", "artifacts_dir": "artifacts", "fees": [], "fee_schedule": {}, "account": {},
           "prodcheck": {"enabled": False}, "production": {"read_enabled": False}}
    if path:
        with open(path, "rb") as fh:
            cfg.update(tomllib.load(fh, parse_float=Decimal))
    os.makedirs(cfg["state_dir"], exist_ok=True)
    return cfg


def _p(obj):
    print(json.dumps(obj, indent=2, default=str, sort_keys=True))


def _db(cfg, name, **kw):
    return Ledger(os.path.join(cfg["state_dir"], name), **kw)


def _fees(cfg):
    return FeeBook.from_config(cfg["fees"], cfg["fee_schedule"])


def _connect(cfg, env):
    from . import kalshi_client
    return kalshi_client.connect(env, subaccount=int(cfg["account"].get("subaccount", 0)))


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


def cmd_approve(a, cfg):
    _p(importer.approve(cfg["artifacts_dir"], a.digest, a.reviewed_by))
    return 0


def cmd_model_summary(a, cfg):
    from .strategy_a import client
    text = client.approval_summary(cfg["artifacts_dir"], a.digest)
    with open(os.path.join(cfg["artifacts_dir"], "MODEL_APPROVAL_SUMMARY.txt"), "w") as fh:
        fh.write(text + "\n")
    print(text)
    return 0


def cmd_parity(a, cfg):
    from .strategy_a import client
    r = client.run_parity(cfg["artifacts_dir"], a.digest, quick=a.quick)
    ps = r["per_second"]
    print(f"MODE: parity (offline, SYNTHETIC scenario of the handoff)   artifact {r['outer_sha256'][:16]}   {r['wrapper']}")
    print(f"network removed for the run: {r['network_removed_for_the_run']}   files re-verified: {r['files_verified']}")
    print(f"per-second records {ps['rows_from_the_chain']}/{ps['rows_expected']}, {len(ps['columns'])} columns; earliest divergence: {ps['earliest_divergence']}")
    print(f"decisions {r['decisions']['orders_from_the_chain']}/{r['decisions']['orders_expected']}")
    for name, f in r["fills"].items():
        print(f"fills [{name}] {f['orders_from_the_chain']}/{f['orders_expected']} orders; earliest divergence: {f['earliest_divergence']}")
    for x in r["later_changes"] + r["late_hourly_updates"]:
        print(f"later data: {x['result']}  {x['name']}")
    print(f"engine arithmetic: {r['engine_checks']['result']} {r['engine_checks']['wire_price_problems'] + r['engine_checks']['fee_problems']}")
    print(f"RESULT: {r['result']}   BTC PARITY VERIFIED: {r['btc_parity_verified']} {r['why_not_verified'] or ''}")
    return 0 if r["result"] == "PASS" and r["engine_checks"]["result"] == "PASS" else 1


def cmd_status(a, cfg):
    from .modes import pilot, shadow
    from . import kalshi_client
    out = {"stop_switch": os.path.exists(_stop_file(cfg)), "ledgers": {}}
    for path in sorted(glob.glob(os.path.join(cfg["state_dir"], "*.db"))):
        led = Ledger(path, readonly=True)
        out["ledgers"][os.path.basename(path)] = dict(
            binding=led.get_meta("binding"), halted=led.halted(), unresolved=len(led.unresolved()),
            armed_authorizations=[dict(r) for r in led.armed()])
        led.close()
    control = _db(cfg, "control.db")
    out["release_acknowledged"] = bool(control.get_meta("release_ack"))
    out["shadow"] = shadow.readiness(control, cfg["artifacts_dir"])["blockers"]
    out["pilot_blockers"] = pilot.gates(control, cfg["artifacts_dir"], stage_b_passed=_stage_b(cfg))
    out["stage_a_read_enabled_in_config"] = bool(cfg["production"].get("read_enabled"))
    out["stage_b_order_enabled_in_config"] = bool(cfg["prodcheck"].get("enabled"))
    out["stage_a_last_result"] = _stage_a(cfg)
    out["stage_b_reconciled_execution_on_record"] = _stage_b(cfg)
    out["order_schema_docs_read_on"] = kalshi_client.SCHEMA_CHECKED_ON
    out["fee_schedule"] = dict(version=cfg["fee_schedule"].get("version", "unversioned"),
                               membership=cfg["fee_schedule"].get("membership", "direct"),
                               membership_confirmed=bool(cfg["fee_schedule"].get("membership_confirmed", False)),
                               rules=[f.get("event") or f.get("series") for f in cfg["fees"]])
    _p(out)
    return 0


def cmd_stop(a, cfg):
    with open(_stop_file(cfg), "a") as fh:
        fh.write("stop\n")
    print(f"STOP switch set at {_stop_file(cfg)}. No engine will send a new order while it exists.")
    return 0


def cmd_disarm(a, cfg):
    cmd_stop(a, cfg)
    for path in sorted(glob.glob(os.path.join(cfg["state_dir"], "*.db"))):
        led = Ledger(path)
        print(f"{os.path.basename(path)}: revoked {led.revoke_authorizations()} outstanding authorization(s)")
        led.close()
    return 0


def cmd_resume(a, cfg):
    if a.confirm != "REMOVE-STOP":
        print("refused: pass --confirm REMOVE-STOP")
        return 2
    if os.path.exists(_stop_file(cfg)):
        os.remove(_stop_file(cfg))
    print("STOP switch removed. Nothing is armed by this; authorizations stay revoked.")
    return 0


def cmd_clear_halt(a, cfg):
    led = Ledger(a.db, writer=True)
    led.clear_halt(a.by)
    print("halt cleared")
    return 0


def cmd_rebind(a, cfg):
    if a.confirm != "REBIND":
        print("refused: pass --confirm REBIND. This revokes every outstanding authorization on the ledger.")
        return 2
    api = _connect(cfg, a.env)
    led = Ledger(a.db, writer=True)
    old = led.rebind(f"{a.env}|{api.account}", a.by)
    print(f"ledger re-bound from {old} to {a.env}|{api.account}; all authorizations revoked; nothing is armed")
    return 0


def cmd_resolve_unknown(a, cfg):
    from . import resolution
    led = Ledger(a.db, writer=True)
    env = (led.get_meta("binding") or "").split("|")[0]
    if env not in ("demo", "prod"):
        print(f"refused: ledger is bound to {env!r}; only demo/production ledgers can be resolved against an exchange")
        return 2
    api = _connect(cfg, env)            # read-only use: no permit is bound, so no write is possible
    _p(resolution.resolve_unknown_absent(led, api, a.intent, evidence=a.evidence, by=a.by, account=api.account))
    print("reservation released. The halt is still in place; clear it separately with `kt clear-halt`.")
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
    guards.ack_release(_db(cfg, "control.db"), a.statement, a.by)
    print("release acknowledgment recorded. BTC modes still need import, parity, feeds and a separate arm.")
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
    path = os.path.join(cfg["state_dir"], "prodcheck.db")
    return Ledger(path, readonly=True) if os.path.exists(path) else None


def _stage_a(cfg):
    from .modes import prodread
    led = _check_ledger(cfg)
    if led is None:
        return None
    try:
        rec = prodread.latest(led)
        return rec and dict(passed=rec["passed"], ts=rec["ts"], account=rec["account"], latency_ms=rec.get("latency_ms"))
    finally:
        led.close()


def _stage_b(cfg):
    from .modes import prodcheck
    led = _check_ledger(cfg)
    if led is None:
        return False
    try:
        return prodcheck.stage_b_passed(led)
    finally:
        led.close()


def cmd_prod(a, cfg):
    """Stage A. Read-only: no write permit is ever bound to this client."""
    from .modes import prodread
    if not cfg["production"].get("read_enabled"):
        print("REFUSED: production read access is disabled (production.read_enabled is false in config).")
        return 2
    api = _connect(cfg, "prod")
    led = _db(cfg, "prodcheck.db", writer=True)
    r = prodread.read_check(api, led, _fees(cfg), account=api.account, ticker=a.ticker,
                            expected_user_id=cfg["account"].get("expected_user_id"))
    for c in r["checks"]:
        print(f"[{'ok' if c['ok'] else 'FAIL'}] {c['check']}: {c['detail']}")
    print(f"balance: ${r['info'].get('balance', 'not read')}   (shown here only; not stored or logged)")
    print(f"account binding: {r['account']}\n{r['note']}")
    print("STAGE A: " + ("PASSED (read-only; 0 writes attempted; valid 24h for Stage B)" if r["passed"] else "FAILED"))
    return 0 if r["passed"] else 1


def cmd_prodcheck(a, cfg):
    from .modes import prodcheck
    if a.pc_cmd == "status" and (_check_ledger(cfg) is None or not cfg["prodcheck"].get("enabled")):
        if not cfg["production"].get("read_enabled") and not cfg["prodcheck"].get("enabled"):
            print("REFUSED: production access is disabled in config.")
            return 2
        _p(prodcheck.follow_up_exchange_only(_connect(cfg, "prod"), a.order_id))     # read-only
        return 0
    if not cfg["prodcheck"].get("enabled"):
        print("REFUSED: the Stage B production order test is disabled (prodcheck.enabled is false in config).")
        return 2
    api = _connect(cfg, "prod")
    fees = _fees(cfg)
    if a.pc_cmd == "preview":
        led = _db(cfg, "prodcheck.db", writer=True)
        p = prodcheck.preview(api, led, fees, ticker=a.ticker, side=a.side, count=a.count, limit=a.limit,
                              account=api.account)
        _p(p)
        print("\nThis was READ-ONLY. To send this exact order with REAL MONEY, run:\n"
              f"  kt --config <cfg> prodcheck execute --run-id {p['run_id']} --approve \"{p['approval_phrase']}\"")
    elif a.pc_cmd == "execute":
        led = _db(cfg, "prodcheck.db", writer=True)
        r = prodcheck.execute(api, led, fees, run_id=a.run_id, approval=a.approve, account=api.account,
                              stop_file=_stop_file(cfg))
        _p(r)
        print("\nRECEIPT: keep this order id. If this machine is lost, settlement can still be read with\n"
              f"  kt --config <cfg> prodcheck status --order-id {r.get('order_id')}")
    else:
        led = _db(cfg, "prodcheck.db")
        try:
            _p(prodcheck.follow_up(api, led, a.order_id))
        except prodcheck.CheckRefused:
            _p(prodcheck.follow_up_exchange_only(api, a.order_id))
    return 0


def cmd_shadow(a, cfg):
    from .modes import shadow
    r = shadow.readiness(_db(cfg, "control.db"), cfg["artifacts_dir"])
    _p(r)
    print("SHADOW: " + ("ready" if r["ready"] else "BLOCKED, model unarmed"))
    return 0 if r["ready"] else 1


def cmd_pilot(a, cfg):
    from .modes import pilot
    blockers = pilot.gates(_db(cfg, "control.db"), cfg["artifacts_dir"], stage_b_passed=_stage_b(cfg))
    print("PILOT: BLOCKED, disarmed" if blockers else "PILOT: gates met; live loop still requires the verified wrapper and a separate owner arm")
    for b in blockers:
        print("  - " + b)
    return 1


def cmd_exposure(a, cfg):
    _p([dict(r) for r in _db(cfg, "control.db").exposures()])
    return 0


def main(argv=None):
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
    s = sub.add_parser("approve-model", help="pin an imported artifact after human review")
    s.add_argument("--digest", required=True)
    s.add_argument("--reviewed-by", required=True)
    s.set_defaults(fn=cmd_approve)
    s = sub.add_parser("model-summary", help="what the owner is asked to approve: digests, review findings, parity")
    s.add_argument("--digest", default=None)
    s.set_defaults(fn=cmd_model_summary)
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
    s.add_argument("--by", required=True)
    s.add_argument("--confirm", default="")
    s.set_defaults(fn=cmd_rebind)
    s = sub.add_parser("resolve-unknown", help="owner resolution of an UNKNOWN intent as never-arrived (never resends)")
    s.add_argument("--db", required=True)
    s.add_argument("--intent", required=True)
    s.add_argument("--evidence", required=True, help="what you checked on the exchange, where and when")
    s.add_argument("--by", required=True)
    s.set_defaults(fn=cmd_resolve_unknown)
    s = sub.add_parser("fees", help="show expected fee vs worst case vs reservation for an order (offline)")
    for n in ("ticker", "count", "limit"):
        s.add_argument("--" + n, required=True)
    s.add_argument("--date", help="YYYY-MM-DD for effective-dated rules")
    s.set_defaults(fn=cmd_fees)
    s = sub.add_parser("ack-release", help="owner acknowledgment that the official read occurred")
    s.add_argument("--statement", required=True)
    s.add_argument("--by", required=True)
    s.set_defaults(fn=cmd_ack_release)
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
    o = d.add_parser("read-check", help="READ-ONLY: auth, balance, one unrelated market's metadata, latency")
    o.add_argument("--ticker", required=True, help="one unrelated, non-crypto market you chose")
    s.set_defaults(fn=cmd_prod)
    s = sub.add_parser("prodcheck", help="Stage B: one real IOC on an unrelated market, $5 ceiling incl. fees")
    d = s.add_subparsers(dest="pc_cmd", required=True)
    o = d.add_parser("preview", help="READ-ONLY preview of the exact order")
    for n in ("ticker", "side", "count", "limit"):
        o.add_argument("--" + n, required=True)
    o = d.add_parser("execute", help="REAL MONEY: send the previewed order once")
    o.add_argument("--run-id", required=True)
    o.add_argument("--approve", required=True)
    o = d.add_parser("status", help="READ-ONLY follow-up by order id")
    o.add_argument("--order-id", required=True)
    s.set_defaults(fn=cmd_prodcheck)
    s = sub.add_parser("shadow", help="BTC shadow readiness (read-only)")
    s.add_subparsers(dest="sh_cmd", required=True).add_parser("check")
    s.set_defaults(fn=cmd_shadow)
    s = sub.add_parser("pilot", help="BTC micro-pilot gates")
    s.add_subparsers(dest="pl_cmd", required=True).add_parser("gates")
    s.set_defaults(fn=cmd_pilot)
    sub.add_parser("exposure", help="list intervals recorded as exposed").set_defaults(fn=cmd_exposure)
    a = ap.parse_args(argv)
    try:
        return a.fn(a, _cfg(a.config))
    except Exception as e:  # noqa: BLE001 - operator-facing: message only, never a secret-bearing traceback
        print(f"REFUSED/ERROR: {type(e).__name__}: {e}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
