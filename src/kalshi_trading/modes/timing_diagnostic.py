"""The read-only timing diagnostic (Prompt 16): the six reads the order engine makes before every order, made as the
isolated sender's connection pool makes them (`https_pool`), timed on this machine against the exchange, with the
DATA key alone, on one owner-named market that has nothing to do with crypto.

OPT-IN AND ON DEMAND: `[timing_diagnostic] enabled = true` and `[production] read_enabled = true` in the configuration,
then `kt timing-diagnostic --ticker <market>` typed by the owner. Nothing installs, schedules or repeats it.

WHAT IT CANNOT DO. Send an order: it holds the data key alone, never asks for the execution key, calls no order
method, and its pool refuses any order that does not carry the isolated sender's last check. Write: it opens no
ledger, makes no Stage A record (it qualifies nothing), and neither needs nor changes either STOP switch; it works
with STOP set and Stage B switched off. Read the execution key: it refuses to start while this process could read
that key or its settings file, or holds either setting, or runs as root (who can read everything). Before the
migration the engine's own user owns the execution key, so it stays blocked until then (docs/EXECUTION_KEY.md
section 9).

NEVER BESIDE THE SENDER, NEVER TWICE AT ONCE. It does not start while a kt-exec unit (the pilot's sender, a
`kt-exec-run` command) is running, or when that cannot be told: its reads would share the account's buckets with the
sender's proof reads, and a 429 halts the pilot. One run at a time on the machine (an abstract socket name held for the
run: no file is written).

BOUNDS, checked before the first request: at most 30 samples, 1 to 10 seconds apart, 90 seconds in all; one request
at a time (it adds one sequential reader to the account's other reads, never a concurrent one); its six reads a
sample are counted at Kalshi's documented default of 10 tokens a request (an ASSUMPTION: the authoritative list of other
costs, `GET /account/endpoint_costs`, is not read, and its format is not in this repository's notes), 60 tokens a
sample, 30 a second at the default 2 seconds and never more than 60, of the 200 a second Basic's Read bucket refills,
so that at least 140 a second stay for the feed owner and every other read; then the data key's key list once, and
the balance at most once (`--balance-once`: its own bucket, one request a second; read only when no kt-exec unit is
running, after a pause of more than a second, its value never kept). The first 429 stops it, and so does any other
failed request: nothing is retried beyond the pool's own single new connection for a read whose kept connection had
closed. It never waits past its 90 seconds: it checks the time before every sample and before the last two reads.

WHAT IT REPORTS, MEASURED in this process on CLOCK_MONOTONIC: each new connection's setup (TCP and TLS together), the
wait for a pooled connection, each request on a new and on a kept connection, reconnections, the client's own work
(signing, parsing; per sample, the six reads' time less their requests'), and each sample's six reads one after
another, as n, median, 95th percentile (nearest rank) and maximum, with the errors. A request's time includes the
exchange's own work: it is not a network round trip, and none is derived from it. Nothing the exchange answered is
kept or shown: no balance, position, order, fill, key or account detail."""
from __future__ import annotations

import math
import os
import shutil
import socket
import statistics
import subprocess
import time

from .. import guards, keyscope
from ..exchange import ExchangeError, RateLimited

#: The execution key's folder and files on the server (deploy/bin/kt-exec-key, deploy/admin/kt-exec-migrate).
EXEC_DIR = "/etc/kt/exec"
EXEC_FILES = ("/etc/kt/exec/kalshi-exec.key", "/etc/kt/exec/env")
EXEC_SETTINGS = ("KALSHI_PROD_EXEC_KEY_ID", "KALSHI_PROD_EXEC_PRIVATE_KEY_FILE", "KALSHI_PROD_EXEC_PRIVATE_KEY_CREDENTIAL")
MAX_SAMPLES = 30
MIN_INTERVAL_S, MAX_INTERVAL_S = 1.0, 10.0
MAX_SECONDS = 90.0
TOKENS_PER_REQUEST = 10            # Kalshi's documented default cost (getting_started/rate_limits): ASSUMED for every read here
BASIC_READ_TOKENS_PER_S = 200
MAX_TOKENS_PER_S = 60              # its own ceiling: 140 a second of Basic's Read left to everything else at the least
READS_PER_SAMPLE = 6               # `request_budget.BEFORE_EVERY_ORDER`: the market's terms (3), the position, two order lists
BALANCE_PAUSE_S = 1.1              # before the one balance read: its bucket allows one a second, no burst
ASSUMED_LOCAL_MS = 6.0             # the reservation and SENT commits (4 ms) and the order's signature (2 ms): `request_budget.Assumptions`
CEILING_MS = 300                   # from the scheduled second to the handoff (provisional, unchanged)


class Blocked(Exception):
    """The diagnostic did not start, or stopped: nothing more is requested."""


def isolation_problems(files=EXEC_FILES, folder=EXEC_DIR, environ=None, euid=None, can=None) -> list[str]:
    """Why this process is NOT kept from the execution key; empty when it is. Asked of the kernel with this process's
    effective ids (faccessat): nothing is opened. Before the migration the engine's own user owns the key and enters
    its folder, so this stays blocked until then (docs/EXECUTION_KEY.md section 9); after it the folder is
    root:kt-exec 0750 and the key root:root 0600. With no execution key on the machine at all there is nothing to be
    kept from."""
    environ = os.environ if environ is None else environ
    euid = os.geteuid() if euid is None else euid
    can = _can if can is None else can
    out = []
    if euid == 0:
        out.append("it runs as root, who can read every file: run it as the engine's user, through `kt`")
    for name in EXEC_SETTINGS:
        if environ.get(name):
            out.append(f"the execution key's setting {name} is in its environment")
    if os.path.lexists(folder) and can(folder, os.X_OK):
        out.append(f"it can enter {folder}, where the execution key and its settings are kept (before the migration the engine's "
                   "own user owns them)")
    for path in files:
        if can(path, os.R_OK):
            out.append(f"it can read {path}")
    return out


def _can(path: str, mode: int) -> bool:
    try:
        if os.access in os.supports_effective_ids:
            return os.access(path, mode, effective_ids=True)
        return os.access(path, mode)
    except (OSError, ValueError):
        return False


def kt_exec_active(run=subprocess.run) -> bool | None:
    """Whether a kt-exec unit (the pilot's sender, a `kt-exec-run` command) is running; None if that cannot be told."""
    if shutil.which("systemctl") is None:
        return None
    try:
        r = run(["systemctl", "list-units", "--no-legend", "--plain", "--state=active,activating", "kt-exec-*"],
                capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.SubprocessError):
        return None
    return None if r.returncode != 0 else bool(r.stdout.strip())


def bounds(samples: int, interval_s: float, balance_once: bool) -> dict:
    """The run's bounds, or `Blocked` before any request."""
    samples, interval_s = int(samples), float(interval_s)
    if not 1 <= samples <= MAX_SAMPLES:
        raise Blocked(f"samples must be 1 to {MAX_SAMPLES}; nothing was requested")
    if not MIN_INTERVAL_S <= interval_s <= MAX_INTERVAL_S:
        raise Blocked(f"the interval must be {MIN_INTERVAL_S:g} to {MAX_INTERVAL_S:g} seconds; nothing was requested")
    planned = (samples - 1) * interval_s + BALANCE_PAUSE_S * balance_once
    if planned > MAX_SECONDS - 5:
        raise Blocked(f"{samples} samples {interval_s:g} s apart take longer than {MAX_SECONDS:g} s; nothing was requested")
    rate = READS_PER_SAMPLE * TOKENS_PER_REQUEST / interval_s
    if rate > MAX_TOKENS_PER_S:
        raise Blocked(f"{rate:g} tokens a second is above this diagnostic's ceiling of {MAX_TOKENS_PER_S}; nothing was requested")
    requests = READS_PER_SAMPLE * samples + 1 + int(balance_once)
    return dict(samples=samples, interval_s=interval_s, requests_at_most=requests, one_at_a_time=True,
                assumed_tokens=dict(per_request=TOKENS_PER_REQUEST, read_bucket_in_all=(requests - int(balance_once)) * TOKENS_PER_REQUEST,
                                    read_bucket_per_s=round(rate, 1), of_basic_read_per_s=BASIC_READ_TOKENS_PER_S,
                                    balance_requests=int(balance_once), source="the documented default cost; endpoint_costs not read"),
                max_seconds=MAX_SECONDS)


LOCK_NAME = b"\0kt-timing-diagnostic"        # an abstract Unix socket name (Linux): held while a run lasts, gone with it


def single_instance(name: bytes = LOCK_NAME) -> socket.socket:
    """Held for the run: a second run on this machine is `Blocked`. No file is made; the kernel frees the name when
    the process ends, however it ends."""
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        s.bind(name)
    except OSError as e:
        s.close()
        raise Blocked("another timing diagnostic is running on this machine; nothing was requested") from e
    return s


def preflight(ticker: str, samples: int, interval_s: float, balance_once: bool, *, isolation=None, exec_active=None) -> dict:
    """Every check that needs no request, before the data key is even loaded: `Blocked`, or the run's bounds."""
    isolation = isolation_problems if isolation is None else isolation
    exec_active = kt_exec_active if exec_active is None else exec_active
    problems = isolation()
    if problems:
        raise Blocked("this process is not kept from the execution key: " + "; ".join(problems) + ". Nothing was requested")
    if guards.is_crypto_ticker(ticker):
        raise Blocked(f"{ticker} looks crypto-related; name an unrelated, non-crypto market. Nothing was requested")
    plan = bounds(samples, interval_s, balance_once)
    running = exec_active()
    if running is not False:
        raise Blocked("a kt-exec unit (the pilot's sender or a kt-exec-run command) is running; its reads would share the account's "
                      "buckets. Nothing was requested" if running else
                      "could not tell whether a kt-exec unit is running (systemctl); nothing was requested")
    return plan


def summary(values) -> dict:
    xs = sorted(float(v) for v in values if v is not None)
    if not xs:
        return dict(n=0, median=None, p95=None, max=None)
    p95 = xs[max(0, math.ceil(0.95 * len(xs)) - 1)]
    return dict(n=len(xs), median=round(statistics.median(xs), 3), p95=round(p95, 3), max=round(xs[-1], 3))


def _template(path: str) -> str:
    """A request's path without what names the market, so nothing but its shape is reported."""
    p = path.split("?", 1)[0]
    for prefix, name in (("/markets/", "/markets/{ticker}"), ("/events/", "/events/{event}"), ("/series/", "/series/{series}")):
        if prefix in p:
            return name
    for tail in ("/portfolio/positions", "/portfolio/orders", "/portfolio/balance", "/api_keys"):
        if p.endswith(tail):
            return tail
    return "other"


def run(api, *, ticker: str, samples: int = 20, interval_s: float = 2.0, balance_once: bool = False,
        isolation=None, exec_active=None, mono=None, sleep=None, wall=None) -> dict:
    """One diagnostic run (MEASURED). `api`: the data key's client on a connection pool (`kalshi_client.connect(...,
    role="data", pooled=True)`). Raises `Blocked` before any request when a precondition fails. The caller holds
    `single_instance()` for the run."""
    exec_active = kt_exec_active if exec_active is None else exec_active
    mono, sleep, wall = (time.monotonic if mono is None else mono), (time.sleep if sleep is None else sleep), (time.time if wall is None else wall)
    plan = preflight(ticker, samples, interval_s, balance_once, isolation=isolation, exec_active=exec_active)
    if getattr(api, "key_role", None) != keyscope.DATA or hasattr(api, "execution"):
        raise Blocked("the diagnostic reads with the data key alone; nothing was requested")
    pool = getattr(api, "_transport", None)
    if not (hasattr(pool, "stats") and isinstance(getattr(pool, "counts", None), dict)):
        raise Blocked("the diagnostic runs on the pilot's connection pool only (https_pool); nothing was requested")
    base = dict(pool.counts)                                # the pool's own records are read, never cleared
    started_wall, started = wall(), mono()
    rows, error = [], None

    def answered() -> int:
        return pool.counts["requests"] - base["requests"]

    def newest(k: int) -> list:
        return list(pool.stats)[-k:] if k > 0 else []

    def stop(kind, e):
        return dict(kind=kind, message=str(e)[:200], after_requests=answered())

    for i in range(plan["samples"]):
        if i:
            wake = started + i * plan["interval_s"]
            sleep(max(0.0, wake - mono()))
        if mono() - started > MAX_SECONDS - 5:
            error = dict(kind="duration", message=f"{MAX_SECONDS - 5:g} s had passed before sample {i + 1}", after_requests=answered())
            break
        n0, t0 = answered(), mono()
        try:
            m = api.get_market(ticker)
            if i == 0:
                guards.assert_unrelated_market(m.ticker, series=m.series, category=m.category, title=m.title)
            api.get_position(ticker)
            api.resting_orders(ticker)
            api.resting_orders(ticker, account_wide=True)
        except RateLimited as e:
            error = stop("rate_limited", e)
            break
        except guards.IsolationError as e:
            error = stop("not_an_unrelated_market", e)
            break
        except (ExchangeError, OSError, ValueError, KeyError, TypeError) as e:
            error = stop(type(e).__name__, e)
            break
        took = (mono() - t0) * 1000
        recs = newest(answered() - n0)
        in_requests = sum(r["waited_ms"] + r["connect_ms"] + r["request_ms"] for r in recs)
        rows.append(dict(six_reads_ms=took, requests=len(recs), local_ms=max(0.0, took - in_requests)))
        if len(recs) > READS_PER_SAMPLE:                # an order list answered in pages: more than the bounds counted
            error = dict(kind="more_requests_than_planned", message=f"sample {i + 1} took {len(recs)} requests, not {READS_PER_SAMPLE} "
                         "(an order list in pages); the run stops so its bounds hold", after_requests=answered())
            break
    proof = {}
    if error is None:
        for name, fn in (("api_keys", api.list_api_keys), ("balance", api.get_balance)):
            if name == "balance":
                if not balance_once:
                    proof[name] = "not read (no --balance-once)"
                    continue
                running = exec_active()
                if running is not False:
                    proof[name] = ("not read: a kt-exec unit is running" if running else
                                   "not read: could not tell whether a kt-exec unit is running")
                    continue
                sleep(BALANCE_PAUSE_S)
            if mono() - started > MAX_SECONDS - 3:
                proof[name] = f"not read: {MAX_SECONDS - 3:g} s had passed"
                continue
            n0, t0 = answered(), mono()
            try:
                fn()                                        # what it answered is not kept
            except RateLimited as e:
                error = stop("rate_limited", e)
                break
            except (ExchangeError, OSError, ValueError, KeyError, TypeError) as e:
                error = stop(type(e).__name__, e)
                break
            recs = newest(answered() - n0)
            proof[name] = dict(total_ms=round((mono() - t0) * 1000, 3), request_ms=[r["request_ms"] for r in recs],
                               new_connection=any(not r["reused"] for r in recs))
    stats = newest(answered())
    counts = {k: v - base.get(k, 0) for k, v in pool.counts.items()}
    first_cold = bool(stats) and not stats[0]["reused"]
    six = summary(r["six_reads_ms"] for r in rows)
    first_extra = sum(v["total_ms"] for v in proof.values() if isinstance(v, dict))
    out = dict(
        tool="timing-diagnostic", measured=True, env=getattr(api, "env", None), host=getattr(api, "host", None),
        started_utc=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(started_wall)), seconds=round(mono() - started, 3),
        ticker=ticker, plan=plan, samples=len(rows), requests=len(stats), stopped=error,
        connections=dict(opened=counts.get("opened", 0), reused=counts.get("reused", 0),
                         reconnections=max(0, counts.get("opened", 0) - int(first_cold)), read_retried=counts.get("read_retried", 0),
                         retired=counts.get("retired", 0)),
        cold_setup_ms=summary(r["connect_ms"] for r in stats if not r["reused"]),
        pool_wait_ms=summary(r["waited_ms"] for r in stats),
        cold_request_ms=summary(r["request_ms"] for r in stats if not r["reused"]),
        warm_request_ms=summary(r["request_ms"] for r in stats if r["reused"]),
        local_ms_per_sample=summary(r["local_ms"] for r in rows),
        six_reads_ms=six,
        by_path={p: summary(r["request_ms"] for r in stats if _template(r["path"]) == p)
                 for p in sorted({_template(r["path"]) for r in stats})},
        statuses=sorted({r["status"] for r in stats}),
        first_order_reads=proof,
        writes_attempted=0, records_written=0,
        notes=["MEASURED on this machine, in this process (CLOCK_MONOTONIC). A request's time includes the exchange's own "
               "work: it is not a network round trip, and no round trip is derived from it.",
               "The balance read here is the DATA key's, standing in for the execution key's own proof read, which this "
               "diagnostic never makes; the order itself is not timed (it has no order capability)."])
    if six["n"]:
        later = round(six["p95"] + ASSUMED_LOCAL_MS, 3)
        out["derived"] = dict(
            label="DERIVED from this run's 95th percentile and ASSUMED local work (4 ms commits, 2 ms signature)",
            later_order_reads_to_handoff_ms=later, later_order_decision_must_come_within_ms=round(CEILING_MS - later, 3),
            first_order_reads_to_handoff_ms=round(later + first_extra, 3) if first_extra else None,
            first_order_decision_must_come_within_ms=round(CEILING_MS - later - first_extra, 3) if first_extra else None,
            ceiling_ms=CEILING_MS)
    return out
