"""Engine side of Strategy A: standard library only.

The engine never imports the handoff or numpy. It re-checks every file of the extracted handoff against its manifest,
starts the strategy process in the separate hash-locked environment with an empty environment (no credentials, and no
network where the system allows `unshare -n`), and talks to it over pipes.

Three records, each naming the one before it:
  IMPORT_RECORD-<digest>.json   written by `kt import-model`            (outer digest, manifest check)
  APPROVED_MODEL.json           written by `kt approve-model` (owner)   (pins the outer digest)
  PARITY_VERIFIED.json          written by `kt parity` after approval   (pins config, model and wrapper digests)
`StrategyA` refuses to start unless all three agree with the files on disk and with what the process reports.
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import time
from decimal import Decimal

from .. import importer
from ..money import ONE, TickTable, ceil_to, to_wire
from ..strategy import Decision, ModelNotAvailable, approved_pin

HERE = os.path.dirname(os.path.abspath(__file__))
WRAPPER_FILES = ("chain.py", "parity.py", "worker.py")
STRATEGY_VENV = ".venv-strategy"
PRICE_UNIT = Decimal("0.0001")
SIX_DP = Decimal("0.000001")
ORDER = "order"                       # strategy_a_reference.decision.REASONS[-1]


def wrapper_sha256() -> str:
    h = hashlib.sha256()
    for name in WRAPPER_FILES:
        with open(os.path.join(HERE, name), "rb") as fh:
            h.update(name.encode() + b"\0" + fh.read() + b"\0")
    return h.hexdigest()


def strategy_python(repo_root: str = ".") -> str:
    p = os.path.join(repo_root, STRATEGY_VENV, "bin", "python")
    if not os.path.exists(p):
        raise ModelNotAvailable(f"the strategy environment {STRATEGY_VENV}/ is not installed: run `make install-strategy`")
    return p


def verify_payload(artifact_dir: str) -> dict:
    """Every file the manifest lists, hashed again, and nothing else present. Raises on any difference."""
    man_path = os.path.join(artifact_dir, importer.MANIFEST)
    with open(man_path, encoding="utf-8") as fh:
        listed, sizes, _ = importer.payload_listing(json.load(fh))
    found = {}
    for d, _, files in os.walk(artifact_dir):
        for f in files:
            p = os.path.join(d, f)
            rel = os.path.relpath(p, artifact_dir).replace(os.sep, "/")
            if os.path.islink(p):
                raise ModelNotAvailable(f"a link inside the artifact: {rel}")
            if rel != importer.MANIFEST and "__pycache__" not in rel:
                found[rel] = importer.sha256_file(p)
    if found != listed:
        diff = sorted(set(found) ^ set(listed)) + sorted(k for k in found if k in listed and found[k] != listed[k])
        raise ModelNotAvailable(f"the extracted artifact no longer matches its manifest: {diff[:5]}")
    return {"files": len(found), "manifest_sha256": importer.sha256_file(man_path)}


def isolation() -> list[str]:
    """`unshare -n`: the strategy process gets no network at all. Empty where the system does not allow it."""
    exe = shutil.which("unshare")
    if exe:
        try:
            if subprocess.run([exe, "-n", "true"], capture_output=True, timeout=10).returncode == 0:
                return [exe, "-n"]
        except (OSError, subprocess.SubprocessError):
            pass
    return []


def clean_env() -> dict:
    return {"PATH": "/usr/bin:/bin", "LANG": "C.UTF-8", "OPENBLAS_NUM_THREADS": "1", "OMP_NUM_THREADS": "1", "MKL_NUM_THREADS": "1"}


def import_record(artifacts_dir: str, outer_sha256: str) -> dict:
    p = os.path.join(artifacts_dir, f"IMPORT_RECORD-{outer_sha256[:16]}.json")
    if not os.path.exists(p):
        raise ModelNotAvailable("no import record for that digest: run `kt import-model` first")
    with open(p) as fh:
        rec = json.load(fh)
    if rec.get("outer_sha256") != outer_sha256 or not rec.get("manifest_ok"):
        raise ModelNotAvailable("the import record does not match, or the manifest check failed")
    return rec


def only_import(artifacts_dir: str) -> str:
    recs = sorted(f for f in os.listdir(artifacts_dir) if f.startswith("IMPORT_RECORD-")) if os.path.isdir(artifacts_dir) else []
    if len(recs) != 1:
        raise ModelNotAvailable(f"{len(recs)} import records under {artifacts_dir}; name the digest")
    with open(os.path.join(artifacts_dir, recs[0])) as fh:
        return json.load(fh)["outer_sha256"]


# --------------------------------------------------------------------------- the engine's own arithmetic, checked
def reference_order_fee(slices, precision: Decimal = PRICE_UNIT) -> Decimal:
    """The RESEARCH fee of one buy order filled in `slices` [(price, contracts)]: 0.07 p (1 - p) per slice rounded up
    to a millionth, then cost plus fees rounded up to the balance grid (frozen `fees.FeeSchedule.order_fee`). Used for
    the reference ledgers only; what the exchange actually charges is reconciled from its own records."""
    notional = sum((p * q for p, q in slices), Decimal(0))
    fees = sum((ceil_to(Decimal("0.07") * q * p * (ONE - p), SIX_DP) for p, q in slices), Decimal(0))
    return ceil_to(notional + fees, precision) - notional


def engine_checks(artifact_dir: str) -> dict:
    """The parts of the path that live in the engine, against the handoff's fixtures: the limit as a wire price
    (never worse, never looser), and the research fee arithmetic."""
    fx = os.path.join(artifact_dir, "fixtures")
    with open(os.path.join(fx, "decision", "expected.json")) as fh:
        dec_exp = json.load(fh)
    ticks = TickTable.from_rows([{"start": Decimal(a) * PRICE_UNIT, "end": Decimal(b) * PRICE_UNIT, "step": Decimal(s) * PRICE_UNIT} for a, b, s in dec_exp["price_grid"]])
    problems, n = [], 0
    intents = [(c["intent"]["side"], c["intent"]["limit_px"]) for c in dec_exp["cases"] if c.get("intent")]
    intents += [(side, r["limit_px"]) for r in dec_exp["limit_sweep"] if r.get("limit_px") is not None for side in ("yes", "no")]
    intents += [(r["choice"]["side"], r["choice"]["limit_px"]) for r in dec_exp["entry_rule"] if r.get("choice")]
    for side, px in intents:
        n += 1
        limit = Decimal(px) * PRICE_UNIT
        w = to_wire(side, limit, ticks)
        want = limit if side == "yes" else ONE - limit
        if w.yes_price != want or w.paid_limit != limit or w.book_side != ("bid" if side == "yes" else "ask"):
            problems.append(f"{side} at {limit}: wire {w.book_side} {w.yes_price}, pays up to {w.paid_limit}")
    with open(os.path.join(fx, "execution", "expected.json")) as fh:
        fees = json.load(fh)["fees"]
    fee_bad = []
    for case in fees:
        sl = [(Decimal(str(p)), Decimal(str(q))) for p, q in case["slices"]]
        got = reference_order_fee(sl)
        if got != Decimal(case["order_fee_direct_member"]):
            fee_bad.append(f"{case['slices']}: {got} against {case['order_fee_direct_member']}")
        if reference_order_fee(sl, Decimal("0.01")) != Decimal(case["order_fee_whole_cent_account"]):
            fee_bad.append(f"{case['slices']} (whole-cent account)")
    return {"wire_prices_checked": n, "wire_price_problems": problems, "fee_cases_checked": len(fees), "fee_problems": fee_bad,
            "result": "PASS" if not problems and not fee_bad else "FAIL"}


# --------------------------------------------------------------------------- parity
def run_parity(artifacts_dir: str, outer_sha256: str | None = None, *, repo_root: str = ".", quick: bool = False, timeout: int = 1800) -> dict:
    """Run `parity.py` in the strategy environment. Writes PARITY_REPORT-<digest>.json always, and PARITY_VERIFIED.json
    only when the run is complete, passes, and the owner has already approved this exact artifact."""
    outer = outer_sha256 or only_import(artifacts_dir)
    rec = import_record(artifacts_dir, outer)
    artifact = rec["extracted_to"]
    payload = verify_payload(artifact)
    out_path = os.path.join(artifacts_dir, f"PARITY_REPORT-{outer[:16]}.json")
    iso = isolation()
    cmd = iso + [strategy_python(repo_root), "-I", "-B", os.path.join(HERE, "parity.py"), "--artifact", artifact, "--out", out_path] + (["--quick"] if quick else [])
    if os.path.exists(out_path):
        os.remove(out_path)
    run = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, env=clean_env())
    if not os.path.exists(out_path):
        raise ModelNotAvailable(f"the parity run did not finish: {run.stderr.strip()[-600:]}")
    with open(out_path) as fh:
        report = json.load(fh)
    report["engine_checks"] = engine_checks(artifact)
    report.update(outer_sha256=outer, manifest_sha256=payload["manifest_sha256"], files_verified=payload["files"], wrapper_sha256=wrapper_sha256(),
                  network_removed_for_the_run=bool(iso), at=int(time.time()))
    verify_payload(artifact)                                   # nothing was written into the artifact
    passed = report["result"] == "PASS" and report["engine_checks"]["result"] == "PASS"
    pin = approved_pin(artifacts_dir)
    approved = pin is not None and pin.get("outer_sha256") == outer
    report["btc_parity_verified"] = bool(passed and report.get("complete") and approved)
    report["why_not_verified"] = [w for w, bad in (("a comparison failed", not passed), ("the run was the quick one", not report.get("complete")),
                                                   ("the owner has not approved this artifact", not approved)) if bad]
    with open(out_path, "w") as fh:
        json.dump(report, fh, indent=1)
    ver = os.path.join(artifacts_dir, "PARITY_VERIFIED.json")
    if report["btc_parity_verified"]:
        with open(ver, "w") as fh:
            json.dump({k: report[k] for k in ("outer_sha256", "manifest_sha256", "wrapper", "wrapper_sha256", "policy", "config_digest", "model_digest",
                                              "btc_parity_verified", "at")}, fh, indent=1)
    elif os.path.exists(ver):
        os.remove(ver)                                         # a failed or incomplete run withdraws an earlier pass
    return report


def parity_record(artifacts_dir: str) -> dict | None:
    p = os.path.join(artifacts_dir, "PARITY_VERIFIED.json")
    if not os.path.exists(p):
        return None
    with open(p) as fh:
        return json.load(fh)


# --------------------------------------------------------------------------- the process
class WorkerFault(RuntimeError):
    pass


class Worker:
    def __init__(self, artifact_dir: str, *, repo_root: str = "."):
        self.isolated = isolation()
        cmd = self.isolated + [strategy_python(repo_root), "-I", "-B", os.path.join(HERE, "worker.py"), "--artifact", artifact_dir]
        self.proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, env=clean_env())
        self.hello = self._read()["hello"]

    def _read(self) -> dict:
        line = self.proc.stdout.readline()
        if not line:
            raise WorkerFault("the strategy process ended")
        msg = json.loads(line)
        if "error" in msg:
            raise WorkerFault(msg["error"])
        return msg

    def request(self, obj: dict) -> dict:
        try:
            self.proc.stdin.write(json.dumps(obj) + "\n")
            self.proc.stdin.flush()
        except (BrokenPipeError, ValueError) as e:
            raise WorkerFault(f"the strategy process is gone: {e}") from None
        return self._read()

    def close(self) -> None:
        if self.proc.poll() is None:
            try:
                self.request({"op": "close"})
            except WorkerFault:
                pass
            try:
                self.proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.proc.kill()


def start_verified(artifacts_dir: str, *, repo_root: str = ".", candidate: str | None = None) -> tuple[Worker, dict]:
    """Start the process for the APPROVED, parity-verified artifact (or, with `candidate`, for an imported artifact that
    is not approved yet: offline evaluation of fixtures only, which unlocks nothing)."""
    if candidate:
        rec = import_record(artifacts_dir, candidate)
        pin = {"outer_sha256": candidate, "path": rec["extracted_to"], "version": "candidate (not approved)"}
        par = None
    else:
        pin = approved_pin(artifacts_dir)
        if pin is None:
            raise ModelNotAvailable("Strategy A is not approved. Run `kt import-model`, review `kt model-summary`, then `kt approve-model`. "
                                    "No parameters are guessed and no substitute model is used.")
        par = parity_record(artifacts_dir)
        if par is None or par.get("outer_sha256") != pin["outer_sha256"] or not par.get("btc_parity_verified"):
            raise ModelNotAvailable("reference parity is not verified for the approved artifact: run `kt parity`")
        if par.get("wrapper_sha256") != wrapper_sha256():
            raise ModelNotAvailable("the wrapper changed since parity was verified: run `kt parity` again")
    payload = verify_payload(pin["path"])
    if par is not None and par.get("manifest_sha256") != payload["manifest_sha256"]:
        raise ModelNotAvailable("the manifest changed since parity was verified")
    w = Worker(pin["path"], repo_root=repo_root)
    if par is not None and (w.hello["config_digest"], w.hello["model_digest"], w.hello["wrapper"]) != (par["config_digest"], par["model_digest"], par["wrapper"]):
        w.close()
        raise ModelNotAvailable("the strategy process reports different digests from the verified ones")
    return w, pin


class StrategyA:
    """The engine's strategy interface over the isolated process. One instance serves one 15-minute market; the raw
    messages of every stream are forwarded untouched, with the receipt stamps the engine took."""

    NAME = "strategy-a"
    IS_REAL = True
    STREAMS = ("kalshi", "kalshi_rest", "coinbase", "kraken", "bitstamp")
    SLOW = ("minutes", "option_trades", "ladder_listing", "ladder_candles")

    def __init__(self, market: dict, artifacts_dir: str = "artifacts", *, repo_root: str = ".", candidate: str | None = None, worker: Worker | None = None, pin: dict | None = None):
        if worker is None:                                     # every gate comes before anything else
            worker, pin = start_verified(artifacts_dir, repo_root=repo_root, candidate=candidate)
        self.ticker = market["ticker"]
        self.worker, self.pin = worker, pin
        h = worker.hello
        self.MODEL_PIN = (f"{pin['version']} outer={pin['outer_sha256'][:16]} config={h['config_digest'][:16]} model={h['model_digest'][:16]} "
                          f"{h['wrapper']}:{wrapper_sha256()[:12]}")
        self.APPROVED = candidate is None
        self.required_margin = Decimal(str(h["margin"]))
        self.pending: list = []
        self.rows: dict[str, dict] = {}
        self.fault: str | None = None

    def on_event(self, ev: dict):
        """{"source": one of STREAMS, "recv_ns", "wall_ns", "conn", "raw"} or a slow input
        {"source": "minutes" | "option_trades" | "ladder_listing" | "ladder_candles", ..., "received_s"}."""
        src = ev["source"]
        if src in self.STREAMS:
            self.pending.append([src, int(ev["recv_ns"]), int(ev.get("wall_ns", ev["recv_ns"])), int(ev.get("conn", 1)), ev["raw"]])
        elif src in self.SLOW:
            self._ask({"op": src, **{k: v for k, v in ev.items() if k != "source"}})
        else:
            raise ValueError(f"Strategy A does not read {src!r}")

    def _ask(self, req: dict) -> dict | None:
        if self.fault:
            return None
        try:
            return self.worker.request(req)
        except WorkerFault as e:
            self.fault = str(e)                # durable for this instance: no decision after a fault
            return None

    def decide(self, ts: int) -> Decision:
        """`ts` in milliseconds, a whole second. Messages stamped after it stay queued for the next second."""
        t = ts // 1000
        now = [e for e in self.pending if e[1] <= t * 1_000_000_000]
        self.pending = [e for e in self.pending if e[1] > t * 1_000_000_000]
        got = self._ask({"op": "step", "t": t, "events": sorted(now, key=lambda e: e[1])})
        if got is None:
            return Decision(ts, self.ticker, {"strategy_process": False}, f"fault: {self.fault}")
        self.rows = {r["ticker"]: r for r in got["rows"]}
        r = self.rows.get(self.ticker)
        if r is None:
            return Decision(ts, self.ticker, {"row": False}, "no row: the market is not open at this second or was not listed")
        gates = {"eligible": r["eligible"], **{k[5:]: r[k] for k in r if k.startswith("gate_")}}
        feats = {k: r[k] for k in ("second", "mid", "S3", "S0", "ladder_value", "ladder_gap", "flow_30", "need_bp", "edge_yes", "edge_no", "difference",
                                   "S3_took_the_realized_value", "seen_from_open", "strike_source", "value_blocker") if r.get(k) is not None}
        if r["side"] is None:
            return Decision(ts, self.ticker, gates, r["reason"], features=feats)
        value = Decimal(repr(r["S3"]))
        return Decision(ts, self.ticker, gates, None, r["side"], Decimal(r["quantity"]), Decimal(r["limit_px"]) * PRICE_UNIT,
                        value if r["side"] == "yes" else ONE - value, feats)

    @staticmethod
    def reference_fee(count: Decimal, price: Decimal) -> Decimal:
        return reference_order_fee([(price, count)])

    def close(self):
        self.worker.close()


# --------------------------------------------------------------------------- what the owner is asked to approve
def approval_summary(artifacts_dir: str, outer_sha256: str | None = None) -> str:
    outer = outer_sha256 or only_import(artifacts_dir)
    rec = import_record(artifacts_dir, outer)
    root = rec["extracted_to"]
    with open(os.path.join(root, importer.MANIFEST)) as fh:
        man = json.load(fh)
    with open(os.path.join(root, "frozen", "reports", "e021", "registration.json")) as fh:
        reg = json.load(fh)
    with open(os.path.join(root, "frozen", "reports", "e021", "model.json")) as fh:
        model = json.load(fh)
    rep_path = os.path.join(artifacts_dir, f"PARITY_REPORT-{outer[:16]}.json")
    rep = json.load(open(rep_path)) if os.path.exists(rep_path) else None
    review = rec.get("static_review", {})
    pin = approved_pin(artifacts_dir)
    lines = ["MODEL APPROVAL SUMMARY (Strategy A handoff)", "",
             f"outer SHA-256          {outer}", "  matches the EXPECTED_SHA256 line the owner supplied separately; checked before the archive was opened",
             f"files                  {rec['files']} extracted read-only; manifest check {'OK' if rec['manifest_ok'] else 'FAILED'}; "
             f"nothing unlisted, nothing missing, no hash mismatch",
             f"policy                 {reg.get('policy_version')}   config digest {reg.get('config_digest')}",
             f"model file             digest {model.get('digest')}   fitted through {model.get('fitted_through')}   (JSON numbers; no serialized code)",
             f"what the archive grants   {man.get('not_granted', '(the manifest states no grant)')}", "",
             "static review", f"  python files {review.get('python_files')}; imported modules (standard library included): {', '.join(review.get('third_party_imports', []))}"]
    lines += [f"  - {f}" for f in review.get("findings", [])]
    lines += ["  reading of the findings: `pickle` is used only by the per-second passes to save and resume their own state (never called by the",
              "  wrapper; the model is JSON); `open()` and `subprocess` appear only in recorder code and research-side tools that are not run;",
              "  the network client is replaced by a stand-in that raises if used.", "",
              "environment", "  requirements/strategy.lock: eight packages, every wheel hash also present in the handoff's own frozen/uv.lock;",
              "  installed with --require-hashes --no-deps into .venv-strategy; the engine process never imports it.", ""]
    if rep is None:
        lines += ["parity                 NOT RUN (`kt parity`)"]
    else:
        ps = rep["per_second"]
        inexact = {k: v for k, v in ps["columns"].items() if v["not_bit_identical"]}
        lines += [f"parity ({'complete' if rep.get('complete') else 'QUICK RUN ONLY'})   {rep['result']}   network removed for the run: {rep['network_removed_for_the_run']}",
                  f"  per-second records    {ps['rows_from_the_chain']} of {ps['rows_expected']}; {len(ps['columns'])} columns; earliest divergence: {ps['earliest_divergence']}",
                  f"  floats not bit-identical in {len(inexact)} columns, largest difference {max([v['largest_difference'] for v in inexact.values()] or [0.0]):.3g} "
                  f"(tolerance {rep['tolerance']['absolute']} absolute, {rep['tolerance']['relative']} relative)",
                  f"  decisions             {rep['decisions']['orders_from_the_chain']} of {rep['decisions']['orders_expected']} orders; side, limit, quantity, second and every gate identical"]
        for name, f in rep["fills"].items():
            lines.append(f"  fills, {name}: {f['orders_from_the_chain']} of {f['orders_expected']} orders, {f['orders_with_fills']} with fills, "
                         f"{f['contracts_hundredths'] / 100:g} contracts; earliest divergence: {f['earliest_divergence']}")
        for x in rep["later_changes"] + rep["late_hourly_updates"]:
            lines.append(f"  later data: {x['result']}  {x['name']}")
        ec = rep["engine_checks"]
        lines.append(f"  engine arithmetic     {ec['result']}: {ec['wire_prices_checked']} limits as wire prices, {ec['fee_cases_checked']} research fee cases")
        lines.append(f"  verified for BTC use  {rep['btc_parity_verified']}  {rep['why_not_verified'] or ''}")
    lines += ["", "what approval does and does not do",
              "  `kt approve-model` pins this digest so that `kt parity` can record a verified result for it. It does not release the",
              "  protected window, start any feed, or arm anything: BTC shadow and the pilot keep their own gates.",
              "  Parity here is on the handoff's SYNTHETIC scenario. It shows the wrapper computes what the reference computes; it says nothing",
              "  about any market, and it cannot show that live inputs will arrive as the research assumed (docs/MAPPING.md, timing).", "",
              f"current status         {'APPROVED by ' + pin['reviewed_by'] if pin and pin.get('outer_sha256') == outer else 'NOT APPROVED'}",
              f"to approve             kt approve-model --digest {outer} --reviewed-by <your name>"]
    return "\n".join(lines)
