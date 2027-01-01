"""Engine side of Strategy A: standard library only.

The engine never imports the handoff or numpy. It re-checks every file of the extracted handoff against its manifest,
starts the strategy process in the separate hash-locked environment with an empty environment (no credentials) and
WITHOUT A NETWORK, and talks to it one JSON line at a time. There is no un-isolated fallback: where the network cannot
be taken away the frozen code is not started (see `isolation` and `Worker`).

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
import select
import shutil
import subprocess
import time
from decimal import Decimal

from .. import CODE_ROOT, importer
from ..money import ONE, TickTable, ceil_to, to_wire
from ..strategy import Decision, ModelNotAvailable, approval_scope, approved_pin, require_scope

HERE = os.path.dirname(os.path.abspath(__file__))
WRAPPER_FILES = ("chain.py", "holes.py", "parity.py", "worker.py")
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


def strategy_python(repo_root: str | None = None) -> str:
    p = os.path.join(repo_root or CODE_ROOT, STRATEGY_VENV, "bin", "python")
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


STRATEGY_SOCKET: str | None = None    # `strategy_socket` in the configuration: the sandboxed systemd unit on the server
HELLO_TIMEOUT_S = 180                 # loading the model and the numeric libraries
REQUEST_TIMEOUT_S = 120               # one request; a second that takes this long is a fault, not a late decision


def network_interfaces() -> list[str]:
    """The interfaces THIS process could use: its own network namespace, asked of the kernel."""
    import socket
    return sorted(name for _, name in socket.if_nameindex())


def off_network(names) -> bool:
    return isinstance(names, list) and set(names) <= {"lo"}


def isolation() -> tuple[list[str], str]:
    """How frozen research code is kept off the network when the engine starts it itself: (command prefix, how).
      `unshare -n`      where the system allows it (a development container running as root);
      nothing extra     where this whole command already has no network (on the server: `sudo kt-offline ...`).
    Anywhere else it raises. An ordinary server user may not create a network namespace, so without this rule the
    process would quietly keep the network; it is refused instead."""
    exe = shutil.which("unshare")
    if exe:
        try:
            if subprocess.run([exe, "-n", "true"], capture_output=True, timeout=10).returncode == 0:
                return [exe, "-n"], "unshare -n: a new, empty network namespace for the strategy process"
        except (OSError, subprocess.SubprocessError):
            pass
    if off_network(network_interfaces()):
        return [], "the whole command runs without a network (loopback only)"
    raise ModelNotAvailable("the strategy code is not started where its network cannot be taken away: this user may not create a network namespace and this "
                            "command can reach a network. On the server run it as `sudo kt-offline <command>`, or configure the sandboxed `strategy_socket`")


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
def run_parity(artifacts_dir: str, outer_sha256: str | None = None, *, repo_root: str | None = None, quick: bool = False, timeout: int = 1800) -> dict:
    """Run `parity.py` in the strategy environment. Writes PARITY_REPORT-<digest>.json always, and PARITY_VERIFIED.json
    only when the run is complete, passes, and the owner has already approved this exact artifact."""
    outer = outer_sha256 or only_import(artifacts_dir)
    rec = import_record(artifacts_dir, outer)
    artifact = rec["extracted_to"]
    payload = verify_payload(artifact)
    out_path = os.path.join(artifacts_dir, f"PARITY_REPORT-{outer[:16]}.json")
    iso, how = isolation()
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
                  network_removed_for_the_run=True, network_removed_how=how, at=int(time.time()))
    verify_payload(artifact)                                   # nothing was written into the artifact
    passed = report["result"] == "PASS" and report["engine_checks"]["result"] == "PASS"
    pin = approved_pin(artifacts_dir)
    approved = pin is not None and pin.get("outer_sha256") == outer and "offline-replay" in approval_scope(artifacts_dir)
    report["approval_scope"] = list(approval_scope(artifacts_dir)) if approved else []
    report["btc_parity_verified"] = bool(passed and report.get("complete") and approved)
    report["why_not_verified"] = [w for w, bad in (("a comparison failed", not passed), ("the run was the quick one", not report.get("complete")),
                                                   ("the owner has not approved this artifact", not approved)) if bad]
    with open(out_path, "w") as fh:
        json.dump(report, fh, indent=1)
    ver = os.path.join(artifacts_dir, "PARITY_VERIFIED.json")
    if report["btc_parity_verified"]:
        with open(ver, "w") as fh:
            json.dump({k: report[k] for k in ("outer_sha256", "manifest_sha256", "wrapper", "wrapper_sha256", "policy", "config_digest", "model_digest",
                                              "btc_parity_verified", "approval_scope", "at")}, fh, indent=1)
    elif os.path.exists(ver):
        # A failed or incomplete run withdraws this artifact's own earlier pass. Another artifact's run (a candidate,
        # imported beside the approved one and not approved) leaves the approved one's record as it is: evaluating a
        # later version never changes the release under test. A record that cannot be read is withdrawn either way.
        try:
            with open(ver) as fh:
                held = json.load(fh).get("outer_sha256")
        except (OSError, ValueError, AttributeError):
            held = None
        if held is None or held == outer:
            os.remove(ver)
    return report


def parity_record(artifacts_dir: str) -> dict | None:
    p = os.path.join(artifacts_dir, "PARITY_VERIFIED.json")
    if not os.path.exists(p):
        return None
    with open(p) as fh:
        return json.load(fh)


def _imported(artifacts_dir: str) -> list:
    """The outer digest of every import record here (None for one that cannot be read)."""
    out = []
    for f in sorted(os.listdir(artifacts_dir)) if os.path.isdir(artifacts_dir) else []:
        if f.startswith("IMPORT_RECORD-") and f.endswith(".json"):
            try:
                with open(os.path.join(artifacts_dir, f)) as fh:
                    out.append(str(json.load(fh)["outer_sha256"]))
            except (OSError, ValueError, KeyError, TypeError):
                out.append(None)
    return out


def model_check(artifacts_dir: str) -> dict:
    """`kt model-check`, from files alone: no network, no strategy process, nothing written. Is the approved artifact the
    one parity verified, every file of it as imported, with the wrapper as it is now? It also gives the model pin every
    run records (`Core.MODEL_PIN`): the strategy process reports its digests at each start and is refused when they
    differ from parity's (`start_verified`). Another imported artifact is listed as a candidate that unlocks nothing.
    Returns {"passed", "problems", "lines"}."""
    from ..importer import REAL_MONEY
    problems, lines = [], []
    try:
        pin = approved_pin(artifacts_dir)
    except (OSError, ValueError) as e:
        pin = None
        problems.append(f"the approval record cannot be read ({e.__class__.__name__})")
    if pin is None and not problems:
        problems.append("no approved model: `kt import-model`, `kt model-summary`, then `kt approve-model`")
    outer = str((pin or {}).get("outer_sha256") or "")
    if pin is not None:
        scope = approval_scope(artifacts_dir)
        lines.append(f"approved: {pin.get('version')} outer={outer[:16]} for {', '.join(s for s in scope if s != REAL_MONEY) or 'nothing'}")
        lines.append("real money: in the approval's scope (REAL_MONEY_APPROVAL.json)" if REAL_MONEY in scope else "real money: NOT in the approval's scope")
        try:
            rec = import_record(artifacts_dir, outer)
            if os.path.realpath(rec["extracted_to"]) != os.path.realpath(pin.get("path") or ""):
                problems.append("the approval names another folder than its import record")
            else:
                lines.append("import record: matches the approval")
        except ModelNotAvailable as e:
            problems.append(str(e))
        payload = None
        try:
            payload = verify_payload(pin.get("path") or "")
            lines.append(f"{payload['files']} file(s) re-hashed against the manifest: unchanged (manifest {payload['manifest_sha256'][:16]})")
        except (ModelNotAvailable, OSError) as e:
            problems.append(str(e))
        try:
            par = parity_record(artifacts_dir)
        except (OSError, ValueError):
            par, _ = None, problems.append("the parity record cannot be read: run `kt parity`")
        if par is None:
            if not any(p.startswith("the parity record") for p in problems):
                problems.append("parity is not verified for the approved artifact: run `kt parity`")
        elif par.get("outer_sha256") != outer:
            problems.append("parity was verified for another artifact, not the approved one: run `kt parity`")
        elif not par.get("btc_parity_verified"):
            problems.append("parity is not verified for the approved artifact: run `kt parity`")
        else:
            if payload is not None and par.get("manifest_sha256") != payload["manifest_sha256"]:
                problems.append("the manifest changed since parity was verified")
            if par.get("wrapper_sha256") != wrapper_sha256():
                problems.append("the wrapper changed since parity was verified: run `kt parity` again")
            else:
                lines.append(f"parity: verified for this artifact, this manifest and this wrapper ({par.get('wrapper')}:{wrapper_sha256()[:12]})")
            lines.append(f"model pin: {pin.get('version')} outer={outer[:16]} config={str(par.get('config_digest'))[:16]} "
                         f"model={str(par.get('model_digest'))[:16]} {par.get('wrapper')}:{wrapper_sha256()[:12]}")
    others = [o for o in _imported(artifacts_dir) if o is None or o != outer]
    lines.append("other imported artifacts: " + ("none" if not others else f"{len(others)}"))
    for o in others:
        if o is None:
            lines.append("  an import record that cannot be read")
            continue
        seen, rep = "no parity report", os.path.join(artifacts_dir, f"PARITY_REPORT-{o[:16]}.json")
        if os.path.exists(rep):
            try:
                with open(rep) as fh:
                    seen = f"its parity report: {json.load(fh).get('result')}, offline evaluation only"
            except (OSError, ValueError, AttributeError):
                seen = "its parity report cannot be read"
        lines.append(f"  {o[:16]}: imported, NOT approved: it unlocks nothing ({seen})")
    return {"passed": not problems, "problems": problems, "lines": lines}


# --------------------------------------------------------------------------- the hourly ladder's study
LADDER_STUDIES = ("sensitivity", "revalue", "windows")


def run_ladder_study(what: str, artifacts_dir: str, out_path: str, *, repo_root: str | None = None, export: str | None = None, cases: str | None = None,
                     delays=None, timeout: int = 1800) -> dict:
    """Run `ladder_study.py` in the strategy environment, on the artifact the owner approved for offline replay, with
    the network taken away and the handoff's files verified before and after. `sensitivity` is development-only and
    reads the handoff's synthetic scenario; `revalue` reads the engine's own `kt ladder export` file; `windows` answers
    a test's cases with the frozen code. The report is written to `out_path` and carries the model pin."""
    if what not in LADDER_STUDIES:
        raise ValueError(f"not a ladder study: {what!r}")
    pin = require_scope(artifacts_dir, "offline-replay")
    payload = verify_payload(pin["path"])
    iso, how = isolation()
    cmd = iso + [strategy_python(repo_root), "-I", "-B", os.path.join(HERE, "ladder_study.py"), what, "--artifact", pin["path"], "--out", out_path]
    for flag, value in (("--export", export), ("--cases", cases), ("--delays", ",".join(str(int(d)) for d in delays) if delays else None)):
        if value:
            cmd += [flag, value]
    if os.path.exists(out_path):
        os.remove(out_path)
    run = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, env=clean_env())
    if not os.path.exists(out_path):
        raise ModelNotAvailable(f"the ladder study did not finish: {run.stderr.strip()[-600:]}")
    with open(out_path) as fh:
        report = json.load(fh)
    verify_payload(pin["path"])                                # nothing was written into the artifact
    report.update(model_pin=f"{pin['version']} outer={pin['outer_sha256'][:16]}", manifest_sha256=payload["manifest_sha256"],
                  network_removed_for_the_run=True, network_removed_how=how, at=int(time.time()))
    with open(out_path, "w") as fh:
        json.dump(report, fh, indent=1)
    return report


def run_clock_study(artifacts_dir: str, out_path: str, *, venue: str, record: str, instants, load_days: int, repo_root: str | None = None,
                    timeout: int = 900) -> dict:
    """Run `clock_study.py` in the strategy environment, with the network taken away and the handoff's files verified
    before and after: the frozen variance clock on what the spot-minute record hands a process, against the frozen
    clock on a made-up venue's complete history. DEVELOPMENT ONLY: `venue` and `record` hold made-up minutes
    (`modes/backfill_demo.py`); nothing here reads a market."""
    pin = require_scope(artifacts_dir, "offline-replay")
    payload = verify_payload(pin["path"])
    iso, how = isolation()
    cmd = iso + [strategy_python(repo_root), "-I", "-B", os.path.join(HERE, "clock_study.py"), "--artifact", pin["path"], "--venue", venue, "--record", record,
                 "--instants", ",".join(str(int(x)) for x in instants), "--load-days", str(int(load_days)), "--out", out_path]
    if os.path.exists(out_path):
        os.remove(out_path)
    run = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, env=clean_env())
    if not os.path.exists(out_path):
        raise ModelNotAvailable(f"the clock study did not finish: {run.stderr.strip()[-600:]}")
    with open(out_path) as fh:
        report = json.load(fh)
    verify_payload(pin["path"])                                # nothing was written into the artifact
    report.update(model_pin=f"{pin['version']} outer={pin['outer_sha256'][:16]}", manifest_sha256=payload["manifest_sha256"],
                  network_removed_for_the_run=True, network_removed_how=how, at=int(time.time()))
    with open(out_path, "w") as fh:
        json.dump(report, fh, indent=1)
    return report


# --------------------------------------------------------------------------- the process
def text_digest(texts) -> dict:
    """How many message texts, and the SHA-256 of them in order, each as its length in bytes (eight bytes, big-endian)
    and then its bytes, so that no two different sequences of texts give the same input: the same reckoning as the
    strategy process's own (`worker.text_digest`). The engine compares the two after every frozen simulation
    (`pilot_run.frozen_simulation`): equal digests say that what the frozen reader read is, character for character
    and message for message, what the engine received."""
    h, n = hashlib.sha256(), 0
    for raw in texts:
        b = raw.encode("utf-8", "surrogatepass")
        h.update(len(b).to_bytes(8, "big") + b)
        n += 1
    return {"messages": n, "sha256": h.hexdigest()}


class WorkerFault(RuntimeError):
    pass


class Worker:
    """The strategy process, reached one of two ways with the same line protocol:
      started here    `[unshare -n] .venv-strategy/bin/python -I -B worker.py --artifact DIR` with an empty environment;
      a socket        systemd starts one sandboxed process per connection, as another user, with no network and no
                      sight of the credentials (deploy/systemd/kt-strategy@.service). Used whenever `strategy_socket`
                      is configured, which is how a server process that itself needs the network runs the strategy.
    Either way the process reports the interfaces it can see and the folder it loaded, and is refused on anything but
    loopback or another folder. That report is a check against a mis-set machine, not against hostile code."""

    def __init__(self, artifact_dir: str, *, repo_root: str | None = None, socket_path: str | None = None):
        self.proc = self.sock = None
        self._buf = b""
        socket_path = socket_path or STRATEGY_SOCKET
        if socket_path:
            import socket
            self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            try:
                self.sock.connect(socket_path)
            except OSError as e:
                self.sock.close()
                raise ModelNotAvailable(f"the strategy socket {socket_path} is not accepting connections ({e.strerror}): is kt-strategy.socket active?") from None
            self._rfd = self._wfd = self.sock.fileno()
            self.how = f"sandboxed unit behind {socket_path}"
        else:
            prefix, self.how = isolation()
            cmd = prefix + [strategy_python(repo_root), "-I", "-B", os.path.join(HERE, "worker.py"), "--artifact", artifact_dir]
            self.proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=clean_env())
            self._rfd, self._wfd = self.proc.stdout.fileno(), self.proc.stdin.fileno()
        try:
            self.hello = self._read(HELLO_TIMEOUT_S)["hello"]
            h = self.hello
            if not off_network(h.get("net")):
                raise ModelNotAvailable(f"the strategy process can see a network ({h.get('net')}): refused")
            if not h.get("artifact") or os.path.realpath(h["artifact"]) != os.path.realpath(artifact_dir):
                raise ModelNotAvailable("the strategy process loaded a different folder from the approved one")
            if self.sock is not None and h.get("uid") == os.getuid():
                raise ModelNotAvailable("the strategy socket runs the process as this same user: it must be a separate user with no access to credentials")
        except BaseException:
            self._drop()
            raise

    def _read(self, timeout: float) -> dict:
        deadline = time.monotonic() + timeout
        while b"\n" not in self._buf:
            left = deadline - time.monotonic()
            if left <= 0 or not select.select([self._rfd], [], [], left)[0]:
                raise WorkerFault(f"the strategy process did not answer within {timeout:g} s")
            chunk = os.read(self._rfd, 1 << 16)
            if not chunk:
                raise WorkerFault("the strategy process ended")
            self._buf += chunk
        line, self._buf = self._buf.split(b"\n", 1)
        msg = json.loads(line)
        if "error" in msg:
            raise WorkerFault(msg["error"])
        return msg

    def request(self, obj: dict, timeout: float | None = None) -> dict:
        data = (json.dumps(obj) + "\n").encode()
        try:
            while data:
                data = data[os.write(self._wfd, data):]
        except OSError as e:
            raise WorkerFault(f"the strategy process is gone: {e}") from None
        return self._read(REQUEST_TIMEOUT_S if timeout is None else timeout)

    def _drop(self) -> None:
        if self.proc is not None:
            if self.proc.poll() is None:
                self.proc.kill()
            self.proc.wait()
            self.proc.stdin.close()
            self.proc.stdout.close()
        if self.sock is not None:
            self.sock.close()
        self.proc = self.sock = None

    def close(self) -> None:
        if self.proc is None and self.sock is None:
            return
        try:
            self.request({"op": "close"}, timeout=5)
        except (WorkerFault, OSError, ValueError):
            pass
        if self.proc is not None:
            try:
                self.proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                pass
        self._drop()


def start_verified(artifacts_dir: str, *, repo_root: str | None = None, candidate: str | None = None, use: str = "offline-replay") -> tuple[Worker, dict]:
    """Start the process for the artifact the owner APPROVED FOR `use`, parity-verified (or, with `candidate`, for an
    imported artifact that is not approved yet: offline evaluation of fixtures only, which unlocks nothing)."""
    if candidate:
        rec = import_record(artifacts_dir, candidate)
        pin = {"outer_sha256": candidate, "path": rec["extracted_to"], "version": "candidate (not approved)"}
        par = None
    else:
        pin = require_scope(artifacts_dir, use)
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


class Core:
    """One strategy process for a whole run, however many markets it prices. The raw messages of every stream are
    handed in once, untouched, with the receipt stamps the engine took; each second is priced once (`step`), and
    each market's `StrategyA` reads its own row from that answer."""

    STREAMS = ("kalshi", "kalshi_rest", "coinbase", "kraken", "bitstamp")
    SLOW = ("minutes", "option_trades", "ladder_listing", "ladder_candles")

    def __init__(self, artifacts_dir: str = "artifacts", *, repo_root: str | None = None, candidate: str | None = None, worker: Worker | None = None,
                 pin: dict | None = None, use: str = "offline-replay"):
        if worker is None:                                     # every gate comes before anything else
            worker, pin = start_verified(artifacts_dir, repo_root=repo_root, candidate=candidate, use=use)
        self.use = "candidate (offline fixtures only)" if candidate else use
        self.scope = () if candidate else approval_scope(artifacts_dir)
        self.worker, self.pin = worker, pin
        h = worker.hello
        self.MODEL_PIN = (f"{pin['version']} outer={pin['outer_sha256'][:16]} config={h['config_digest'][:16]} model={h['model_digest'][:16]} "
                          f"{h['wrapper']}:{wrapper_sha256()[:12]}")
        self.APPROVED = candidate is None
        self.required_margin = Decimal(str(h["margin"]))
        self.pending: list = []
        self.rows: dict[str, dict] = {}
        self.fault: str | None = None
        self.refusals: list = []                               # requests the process declined, changing nothing
        self.stepped: int | None = None                        # the last second priced

    def on_event(self, ev: dict) -> dict | None:
        """{"source": one of STREAMS, "recv_ns", "wall_ns", "conn", "raw"} or a slow input
        {"source": "minutes" | "option_trades" | "ladder_listing" | "ladder_candles", ..., "received_s"}."""
        src = ev["source"]
        if src in self.STREAMS:
            self.pending.append([src, int(ev["recv_ns"]), int(ev.get("wall_ns", ev["recv_ns"])), int(ev.get("conn", 1)), ev["raw"]])
            return None
        if src not in self.SLOW:
            raise ValueError(f"Strategy A does not read {src!r}")
        got = self.ask({"op": src, **{k: v for k, v in ev.items() if k != "source"}})
        if got is not None and "refused" in got:               # e.g. a ladder listing the frozen table cannot read: the one before stays
            self.refusals.append({"what": src, "why": got["refused"]})
        return got

    def ask(self, req: dict, timeout: float | None = None) -> dict | None:
        if self.fault:
            return None
        try:
            return self.worker.request(req, timeout)
        except WorkerFault as e:
            self.fault = str(e)                # durable for this process: no decision after a fault
            return None

    def step(self, ts: int) -> dict | None:
        """Price the whole second `ts` (milliseconds) once: {ticker: row} for every market with a row at it, or None
        after a fault. Messages stamped after the second stay queued for the next one. Asked again for the same
        second it gives the same answer; an earlier second is a fault."""
        t = ts // 1000
        if self.stepped is not None and t <= self.stepped:
            if t < self.stepped and not self.fault:
                self.fault = f"second {t} asked for after second {self.stepped}"
            return None if self.fault else self.rows
        now = [e for e in self.pending if e[1] <= t * 1_000_000_000]
        self.pending = [e for e in self.pending if e[1] > t * 1_000_000_000]
        got = self.ask({"op": "step", "t": t, "events": sorted(now, key=lambda e: e[1])})
        self.stepped = t
        self.rows = {} if got is None else {r["ticker"]: r for r in got["rows"]}
        return None if got is None else self.rows

    def close(self) -> None:
        self.worker.close()


class StrategyA:
    """The engine's strategy interface for ONE 15-minute market. On its own it owns the strategy process; in a run
    over several markets every instance is a view of one shared `Core`."""

    NAME = "strategy-a"
    IS_REAL = True
    STREAMS, SLOW = Core.STREAMS, Core.SLOW

    def __init__(self, market: dict, artifacts_dir: str = "artifacts", *, repo_root: str | None = None, candidate: str | None = None, worker: Worker | None = None,
                 pin: dict | None = None, use: str = "offline-replay", core: Core | None = None):
        self._own = core is None
        self.core = core if core is not None else Core(artifacts_dir, repo_root=repo_root, candidate=candidate, worker=worker, pin=pin, use=use)
        self.ticker = market["ticker"]
        c = self.core
        self.use, self.scope, self.worker, self.pin = c.use, c.scope, c.worker, c.pin
        self.MODEL_PIN, self.APPROVED, self.required_margin = c.MODEL_PIN, c.APPROVED, c.required_margin

    pending = property(lambda self: self.core.pending)
    rows = property(lambda self: self.core.rows)
    fault = property(lambda self: self.core.fault)

    def on_event(self, ev: dict):
        return self.core.on_event(ev)

    def decide(self, ts: int) -> Decision:
        """`ts` in milliseconds, a whole second."""
        rows = self.core.step(ts)
        if rows is None:
            return Decision(ts, self.ticker, {"strategy_process": False}, f"fault: {self.core.fault}")
        r = rows.get(self.ticker)
        if r is None:
            return Decision(ts, self.ticker, {"row": False}, "no row: the market is not open at this second or was not listed")
        gates = {"eligible": r["eligible"], **{k[5:]: r[k] for k in r if k.startswith("gate_")}}
        feats = {k: r[k] for k in ("second", "mid", "S3", "S0", "ladder_value", "ladder_gap", "flow_30", "need_bp", "edge_yes", "edge_no", "difference",
                                   "S3_took_the_realized_value", "seen_from_open", "kalshi_hole_in_market", "kalshi_reconnections", "strike_source",
                                   "value_blocker") if r.get(k) is not None}
        if r["side"] is None:
            return Decision(ts, self.ticker, gates, r["reason"], features=feats)
        value = Decimal(repr(r["S3"]))
        return Decision(ts, self.ticker, gates, None, r["side"], Decimal(r["quantity"]), Decimal(r["limit_px"]) * PRICE_UNIT,
                        value if r["side"] == "yes" else ONE - value, feats)

    @staticmethod
    def reference_fee(count: Decimal, price: Decimal) -> Decimal:
        return reference_order_fee([(price, count)])

    def close(self):
        if self._own:
            self.core.close()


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
    lines += ["  reading of the findings: `pickle` is used only by the per-second passes to save their own state at the end of a day and resume it",
              "  on the next. The process that prices seconds never calls it (the wrapper applies the same carry rule in memory, R9). The parity",
              "  run calls it once, in its network-less process, to carry the frozen passes over a made-up midnight: it reads back only the file",
              "  it wrote a moment before into its own scratch folder. The model is JSON. `open()` and `subprocess` appear only in recorder code",
              "  and research-side tools that are not run; the network client is replaced by a stand-in that raises if used.", "",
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
        holes = rep.get("feed_holes")
        if holes:
            fc = holes["frozen_clock"]
            lines.append(f"  feed holes (R8)       {holes['result']}{'' if holes.get('complete') else '  (QUICK RUN: the clock check only)'}; the hole clock against the frozen passes: "
                         f"{fc['messages']} made-up message times, {fc['holes_longer_than_the_frozen_hour']} holes over the frozen hour, {fc['sequences_that_differ']} sequences differ")
            for x in holes["records"]:
                h, v = x["explained_rows_inside_a_hole"], x["explained_a_venue_still_counted_as_fresh"]
                lines.append(f"    {x['result']}  {x['name']}: {x['values_compared']} values against the frozen batch code, {x['unexplained']['values']} unexplained")
                lines.append(f"          hindsight only: {h['rows']} rows inside the hole ({h['eligible']} eligible, {h['orders_the_chain_decided_there']} orders decided there); "
                             f"{len(v['decisions_that_differ'])} decisions differ in the {len(v['seconds_of_the_record'])} s a silent venue still counted as fresh")
            nc = holes.get("negative_control")
            if nc:
                lines.append(f"    negative control: the earlier (wrong) hole rule on one record {nc['did']}S, as it must ({nc['unexplained_values']} values differ)")
            lr = holes.get("ladder_hour_rollover")
            if lr:
                lnc = lr["negative_control"]
                lines.append(f"  ladder-hour rollover  {lr['result']}; four markets on two hourly events, no hole: {lr['rows_from_the_chain']} of "
                             f"{lr['rows_from_the_frozen_batch_code']} rows, {lr['values_compared']} values against the frozen batch code, {lr['unexplained']['values']} unexplained")
                lines.append(f"    negative control: the chain holding one hourly event's candles at a time {lnc['did']}S"
                             + (", as it must" if lnc["did"] == "FAIL" else ": the record no longer tests two events held at once")
                             + f" ({lnc['unexplained_values']} values differ)")
        day = rep.get("day_boundary")
        if day:
            k, st = day["kalshi"], day["state"]
            lines.append(f"  day boundary (R9)     {day['result']}; a record carried through a UTC midnight against the frozen passes saved and resumed between the days:")
            venues = ", ".join("{} {} of {} s differ".format(n, v["seconds_that_differ"], v["seconds_from_the_frozen_two_day_carry"]) for n, v in day["venues"].items())
            lines.append(f"    {k['rows_from_the_chain']} of {k['rows_from_the_frozen_two_day_carry']} per-second rows ({k['rows_after_midnight']} after midnight), {k['columns_in_a_row']} columns, "
                         f"{k['values_that_differ']} values differ; venues: {venues}")
            lines.append(f"    what is carried is the same ({', '.join(n for n, same in st['identical'].items() if same)}); left behind as the frozen rule leaves it: {', '.join(st['left_behind']) or '-'}")
            lines.append(f"    negative control: the same record without the rule {day['negative_control']['did']}S, as it must")
        elif not rep.get("complete"):
            lines.append("  day boundary (R9)     NOT RUN (quick run)")
        ec = rep["engine_checks"]
        lines.append(f"  engine arithmetic     {ec['result']}: {ec['wire_prices_checked']} limits as wire prices, {ec['fee_cases_checked']} research fee cases")
        lines.append(f"  parity recorded as verified   {rep['btc_parity_verified']}  {rep['why_not_verified'] or ''}")
        lines.append("    (one gate of several: every BTC mode also needs the owner's permission for it, ready inputs and its own authorization)")
    lines += ["", "what approval does and does not do",
              "  `kt approve-model` pins this digest so that `kt parity` can record a verified result for it. It does not release the",
              "  protected window, start any feed, or arm anything: BTC shadow and the pilot keep their own gates.",
              "  Parity here is on the handoff's SYNTHETIC scenario. It shows the wrapper computes what the reference computes; it says nothing",
              "  about any market, and it cannot show that live inputs will arrive as the research assumed (docs/MAPPING.md, timing).", "",
              "  Approval covers infrastructure development, offline replay and paper trading only. Real-money trading of the strategy needs",
              "  a separate record (`kt approve-model --real-money` with its exact statement) and is not implied by it.", ""]
    if pin and pin.get("outer_sha256") == outer:
        lines += [f"current status         APPROVED by {pin['reviewed_by']} for: {', '.join(approval_scope(artifacts_dir)) or 'nothing (no scope recorded)'}",
                  f"not authorized         {'; '.join(pin.get('not_authorized', [])) or '-'}"]
    else:
        lines += ["current status         NOT APPROVED", f"to approve             kt approve-model --digest {outer} --reviewed-by <your name>"]
    return "\n".join(lines)
