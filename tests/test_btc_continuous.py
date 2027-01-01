"""ONE continuous offline rehearsal of the BTC path, from the model check to a capped pilot on a stand-in exchange,
through the production entry points, with the state of each phase carried to the next (Prompt 24, section 2).

PRIVATE: it reads the approved model (`artifacts/`, read only: a disposable copy of its records is used, and the test
fails if anything under the real folder changes) and is skipped where the handoff is absent; CI has none. It takes
about twenty minutes of this machine's time for some thirty hours of made-up time.

WHAT RUNS AS IT RUNS ON A HOST
- Every command the owner types, through `cli.main` with this test's configuration: model-check, data-grant, resume,
  backfill preview / arm, shadow check / preview / arm / report, safety-check (the real safety tests, in a process of
  their own), approve-model --real-money, pilot gates. `kt permit give` and `kt pilot preview` (each on a terminal of
  its own, where the line shown is typed back) and `kt pilot run` (the isolated sender, given both keys' settings) are
  processes of their own, as on the host.
- The owner's permissions (`permissions.py`, 31T): this process accepts the release acknowledgment as little as the
  server does, and every gate from the feed check to the sender's arm opens under `diagnostic`, `history`, `paper` and
  `pilot` alone, each given once. `blind` is never given.
- The 63 days of minutes before the run: `backfill.run`, with the arguments `kt backfill run` gives it, under the
  permission for history. A run itself asks for no minute from before its own permission began.
- The feed check (`feed_check.run`), the observe run and the paper run with the pilot's evaluator
  (`shadow_run.start`, called with the arguments `kt shadow run` gives it from the same configuration), each with the
  real frozen strategy process. The paper run is a new process after the observe run, as on the host: no input it
  received carries over, so its look-backs are met again (the reuse of warm-up is deferred, Prompt 24).
- Both keys' Stage A and Stage B through the engine's own functions (as tests/test_sender_e2e.py runs them; the
  terminal path of Stage B's commands is tests/test_owner_terminal.py's): one IOC on an unrelated market, filled at
  the stand-in. Nothing is written in advance: every record a gate reads is made by the step that makes it on a host.

WHAT IS MADE UP, AT ITS BOUNDARY ONLY
- The venues: tests/btc_world.py (WebSocket messages and REST answers in their documented shapes) for the feed
  owner, tests/strict_kalshi.py over TLS on 127.0.0.1 for the sender's requests and both keys' checks. Both stand in
  for one exchange: the pilot's market is the same in each.
- The clock: tests/vtime.py. Stepped through the feed check, the observe run and the paper run (a stepped run
  measures no durations); flowing at the machine's rate from two minutes before the pilot's market opens until the
  sender has ended, so that the preview and the sender, separate processes, read the same clock as the feed owner
  (`KT_TEST_CLOCK_OFFSET_MS`).
- The calendar: 14-15 June 2027, after the 5 pm block ends (10 March 2027), so that every look-back, the 63 days of
  spot minutes and the option windows are met from dates nothing protects.

HYPOTHETICAL, TEST-ONLY, LABELLED WHERE IT HAPPENS
- The options input. This build disables the adapter and blocks its host; no grant can open it (the stock refusals
  are shown first). The scenario then assumes an expressly permitted route with the same payloads (Prompt 24: none is
  known today) by enabling the adapter and unblocking its host for this test's process only.
- The owner's decisions: the four permissions and every grant with made-up bases; lifting the engine's STOP switch for
  the downloads and the observe and paper runs (Prompt 23 decision 4) while the sender's stays set; the real-money approval;
  Stage B's switch; the pilot's settings, the lifting of the sender's STOP and its arm.
- One market priced low (the pilot's), so that the frozen rule decides orders in it.

The test runs as one user. On the host the sender's folder belongs to kt-exec and the feed owner's commands cannot
remove its STOP switch; here the feed owner's commands are given the configuration without the sender's folder until
the pilot's step, which has the same effect on them (`cli._owned_state_dirs`)."""
from __future__ import annotations

import contextlib
import glob
import hashlib
import io
import json
import os
import re
import select
import shutil
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone
from decimal import Decimal as D

import pytest
from btc_world import Q, World, btc15, window_average
from conftest import stage_b_on
from local_venue import host_of
from vtime import NS, Halt, VTime, attach

from kalshi_trading import cli, guards, importer, permissions, qualify
from kalshi_trading import ledger as L
from kalshi_trading.modes import backfill, feed_check, pilot_live, prodcheck, prodread, shadow, shadow_run
from kalshi_trading.strategy_a import deribit, sources

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ART = os.path.join(ROOT, "artifacts")
HAVE = (bool(glob.glob(os.path.join(ART, "IMPORT_RECORD-*.json"))) and os.path.exists(os.path.join(ART, "PARITY_VERIFIED.json")))
pytestmark = pytest.mark.skipif(not HAVE, reason="the private handoff or its parity record is not present")

DATA, EXEC = "continuous-data-key", "continuous-exec-key"
BASIS = "made up for an offline test: no agreement was read"
SAID = "MADE UP FOR A TEST: no agreement was read; the candles are a stand-in's"
GRANTED = ("kalshi", "brti", "coinbase", "coinbase_candles", "kraken", "bitstamp")
USES = ("diagnostic", "observe", "paper", "pilot", "history")
UTC = timezone.utc
CTTY = "import fcntl, os, sys, termios; fcntl.ioctl(0, termios.TIOCSCTTY, 0); os.execv(sys.executable, [sys.executable] + sys.argv[1:])"
RESEARCH_SAID = ("--research-file", "a made-up statement, in a test.pdf", "--research-sha256", "5e" * 32)
ANSWER_MS = 300                             # made up: how long the stand-in venue takes to answer one candle request


def utc(*a) -> int:
    return int(datetime(*a, tzinfo=UTC).timestamp())


# ------------------------------------------------------------------------------------------- the calendar (made up)
EARLY = utc(2027, 6, 14, 17, 10)            # no permission is on record: nothing BTC may begin
PERMIT = utc(2027, 6, 14, 17, 20)           # the owner's permissions: more than an hour before the run, so that the downloads reach them
CHECK = utc(2027, 6, 14, 18, 30)            # the grants and the feed check (14:30 New York, a Monday)
DOWNLOAD = utc(2027, 6, 14, 18, 35)         # the 63 days of minutes before the run, up to an hour before this
OBSERVE = utc(2027, 6, 14, 18, 58)          # the observe run starts; its first whole hour of input ends at 19:58
PILOT_OPEN = utc(2027, 6, 15, 1, 30)        # the pilot's market: 01:30 to 01:45 UTC (21:30 to 21:45 New York, 14 June)
PILOT = btc15(PILOT_OPEN + Q)
LIVE_FROM = PILOT_OPEN - 120                # the timeline flows at the machine's rate from here until the sender has ended


def real_tree(top: str) -> dict:
    """Every file under the real artifacts folder: its size and modification time (the test fails if one changes)."""
    out = {}
    for d, dirs, files in os.walk(top, followlinks=True):
        for f in files:
            p = os.path.join(d, f)
            st = os.lstat(p)
            out[os.path.relpath(p, top)] = (st.st_size, st.st_mtime_ns)
    return out


def disposable_artifacts(dst: str) -> None:
    """The approved model's records copied, its files linked (read only): what the steps write (the real-money
    approval) goes here, never into the real folder. The pin's path is relative to the repository: the steps run there."""
    os.makedirs(dst)
    for name in sorted(os.listdir(ART)):
        src = os.path.join(ART, name)
        if name.startswith("REAL_MONEY_APPROVAL"):
            continue
        if os.path.isdir(src):
            os.symlink(os.path.realpath(src), os.path.join(dst, name))
        else:
            shutil.copy2(src, os.path.join(dst, name))


def account_of(key_id: str) -> str:
    """The account name the client gives a key (`kalshi_client.KalshiClient.account`)."""
    return f"prod-key-{hashlib.sha256(key_id.encode()).hexdigest()[:12]}-sub0"


class Scenario:
    """The state of one rehearsal and the owner's steps on it. The calendar is the scenario's own: these are the June
    dates above; tests/test_december_continuous.py runs the same steps on 30 and 31 December 2026."""
    EARLY, PERMIT, PERMITTED_UNTIL = EARLY, PERMIT, "2027-06-20T00:00Z"
    CHECK, DOWNLOAD, OBSERVE, PILOT_OPEN, PILOT, LIVE_FROM = CHECK, DOWNLOAD, OBSERVE, PILOT_OPEN, PILOT, LIVE_FROM
    OBSERVE_UNTIL, PAPER_UNTIL = "2027-06-15T00:00", "2027-06-15T03:00"      # the windows of the two authorizations
    LOOK_FROM_S, LOOK_EVERY_S, LOOK_TO_S = 3 * 3600, 30, 4 * 3600   # when the observe record is looked at for every input being ready
    BACKFILL = True                                                 # the candle backfill's switch in the configuration
    FEES_READ_ON = "2027-06-01"                                     # the made-up fee rules' `as_of`
    OWNER_STEP_S = 0                                                # made-up time each of the owner's steps before a run takes
    # the same before each of the five steps from the observe run to the paper run: its end (`kt disarm`), the paper preview, its arm,
    # the engine's STOP lifted again, the paper run's start. None here: every one of them meets the paper phase's gate itself, and the
    # run waits for nothing. tests/test_december_continuous.py gives them a person's time.
    HAND_OVER_S = (0, 0, 0, 0, 0)
    STOP_LIFTED_EARLIER = False                                     # the engine's STOP was lifted before the observe run's own step

    def __init__(self, tmp, mp):
        self.tmp, self.mp = str(tmp), mp
        self.state, self.sender_state = os.path.join(self.tmp, "state"), os.path.join(self.tmp, "sender")
        self.art, self.published = os.path.join(self.tmp, "artifacts"), os.path.join(self.tmp, "state", "published")
        self.sock = os.path.join(self.tmp, "pilot.sock")
        self.cfg = os.path.join(self.tmp, "local.toml")
        for d in (self.state, self.sender_state, os.path.join(self.tmp, "keys"), os.path.join(self.tmp, "tls")):
            os.makedirs(d, exist_ok=True)
        disposable_artifacts(self.art)
        self.real_before = real_tree(ART)
        # As on the server: the release acknowledgment opens nothing in this process, and what the owner permits is recorded in
        # the ledger and in this boot's own folder. The offline processes this test starts are given that folder by name.
        self.permit_dir = os.path.join(self.tmp, "run-kt-permit")
        os.mkdir(self.permit_dir, 0o750)
        mp.setattr(guards, "STARTED_OFFLINE", False)
        mp.setattr(permissions, "RUN_DIR", self.permit_dir)
        self.vt = VTime(self.EARLY * NS)
        mp.setattr(time, "time", self.vt.time)
        mp.chdir(ROOT)
        mp.delenv("KT_OFFLINE", raising=False)                      # the runs refuse an offline process; every transport here is a fake
        mp.setattr(shadow_run, "WATCH_EVERY_S", 5)
        self.world = World(self.vt, cheap={self.PILOT_OPEN})
        self.world.account = account_of(DATA)                       # the data key's account, as `kt shadow run` names it
        mp.setattr(cli, "_connect", lambda cfg, env, *a, **kw: self.world)   # in-process commands only: preview and arm name the account
        self.procs: list = []
        self.trace: list = []                                       # (UTC instant, what): the report's timeline
        with open(os.path.join(self.state, "STOP"), "w") as fh:      # as on the host: both STOP switches set
            fh.write("set by the owner\n")
        with open(os.path.join(self.sender_state, "STOP"), "w") as fh:
            fh.write("set by the owner\n")
        self.write_config(evaluator=False, pilot=False)

    # ---- the owner's configuration
    def write_config(self, *, evaluator: bool, pilot: bool) -> None:
        sender = f'sender_state_dir = "{self.sender_state}"\n' if pilot else ""
        with open(self.cfg, "w") as fh:
            fh.write(f"""state_dir = "{self.state}"
artifacts_dir = "{self.art}"
[account]
subaccount = 0
[production]
read_enabled = true
[prodcheck]
enabled = false
[pilot]
enabled = {"true" if pilot else "false"}
evaluator = {"true" if evaluator else "false"}
{sender}socket = "{self.sock}"
publish_dir = "{self.published}"
[fee_schedule]
version = "continuous-made-up"
membership = "direct"
membership_confirmed = true
[[fees]]
series = "KXBTC15M"
taker_rate = "0.07"
multiplier = "1"
source = "made up for this offline test"
as_of = "{self.FEES_READ_ON}"
verified = true
[[fees]]
series = "KXHIGHNY"
taker_rate = "0.07"
multiplier = "1"
source = "made up for this offline test"
as_of = "{self.FEES_READ_ON}"
verified = true
""" + ("[backfill]\nenabled = true\n" if self.BACKFILL else ""))

    def conf(self) -> dict:
        return cli._read_cfg(self.cfg)

    # ---- the owner at the keyboard (in this process: the timeline is this process's clock)
    def kt(self, *args) -> tuple[int, str]:
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(["--config", self.cfg, *args])
        return code, out.getvalue() + err.getvalue()

    def kt_process(self, *args, timeout=90) -> subprocess.CompletedProcess:
        """`kt` as a process of its own, with the sender's settings (as `sudo kt-exec-run` starts it)."""
        return subprocess.run([sys.executable, "-B", "-m", "kalshi_trading.cli", "--config", self.cfg, *args], env=self.env(),
                              capture_output=True, text=True, timeout=timeout, cwd=ROOT)

    def at(self, s: int, what: str) -> None:
        self.vt.set(s * NS)
        self.note(what)

    def owner(self, what: str, step_s: int | None = None) -> None:
        """A step of the owner's: it takes the calendar's own allowance of made-up time."""
        step_s = self.OWNER_STEP_S if step_s is None else step_s
        if step_s:
            self.vt.set(self.vt.now_ns() + step_s * NS)
        self.note(what)

    def note(self, what: str) -> None:
        self.trace.append((datetime.fromtimestamp(self.vt.now_ns() / NS, UTC).strftime("%Y-%m-%d %H:%M:%S"), what))

    # ---- the venue for the sender and both keys' checks (TLS on 127.0.0.1) ---------------------------------
    def make_venue(self) -> None:
        pytest.importorskip("cryptography")
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric import ed25519
        from local_venue import LocalServer, tls_material
        from strict_kalshi import StrictKalshi
        self.venue = StrictKalshi(lambda: self.vt())
        self.venue.asks[self.venue.ticker] = [(D("0.10"), D("5"))]           # Stage B's unrelated market
        m = self.world.market(self.PILOT_OPEN, self.PILOT_OPEN - 3600)                  # the pilot's market as listed ahead of its open
        self.btc = {k: m[k] for k in ("ticker", "event_ticker", "open_time", "close_time", "price_ranges")}
        # the market's own exchange shard, another than Stage B's (`Get Market` and `Get Event` give it: docs/KALSHI_API_NOTES.md)
        self.btc.update(status="initialized", title="Bitcoin price up in 15 minutes?", exchange_index=2)
        self.venue.shard_money = {0: D("60"), 2: D("40")}
        self.venue.add_market(self.btc, {"event_ticker": self.btc["event_ticker"], "series_ticker": "KXBTC15M", "title": "Bitcoin in 15 minutes",
                                         "exchange_index": 2},
                              {"ticker": "KXBTC15M", "category": "Crypto", "fee_type": "quadratic", "fee_multiplier": 1})
        self.opened = False
        self.key_file = {}
        for kid, name, scopes, lock in ((DATA, "kt-data", ("read",), None), (EXEC, "kt-exec", ("read", "write::trade"), 0)):
            priv = ed25519.Ed25519PrivateKey.generate()
            path = os.path.join(self.tmp, "keys", f"{kid}.pem")
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "wb") as fh:
                fh.write(priv.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
            self.key_file[kid] = path
            self.venue.add_key(kid, name=name, scopes=scopes, public_key=priv.public_key(), **({} if lock is None else {"lock": lock}))
        self.tls = tls_material(os.path.join(self.tmp, "tls"))
        self.server = LocalServer(self._serve, tls=self.tls)
        for k, v in (("KALSHI_PROD_KEY_ID", DATA), ("KALSHI_PROD_PRIVATE_KEY_FILE", self.key_file[DATA]),
                     ("KALSHI_PROD_EXEC_KEY_ID", EXEC), ("KALSHI_PROD_EXEC_PRIVATE_KEY_FILE", self.key_file[EXEC])):
            self.mp.setenv(k, v)
        for v in ("KALSHI_PROD_PRIVATE_KEY_PEM", "KALSHI_PROD_PRIVATE_KEY_CREDENTIAL", "KALSHI_PROD_EXEC_PRIVATE_KEY_CREDENTIAL", "KT_EXEC_ENV_FILE"):
            self.mp.delenv(v, raising=False)

    def _serve(self, method, path, headers, body, conn_no):
        h = {k.upper(): v for k, v in headers.items()}
        if not self.opened and self.vt() >= self.PILOT_OPEN * 1000:             # the market opens on the exchange's clock
            self.btc.update(status="active", floor_strike=str(window_average(self.PILOT_OPEN)))
            self.venue.asks[self.PILOT] = [(D("0.30"), D("100")), (D("0.32"), D("40"))]   # the book the feed owner sees (btc_world `cheap`)
            self.opened = True
        try:
            status, data = self.venue(method, host_of(headers), path, h, body or None)   # the host the request named
        except TimeoutError:
            return None
        return status, data, {}

    def offline_env(self) -> dict:
        """An offline process of its own, on this timeline and this boot, without a key."""
        e = {k: v for k, v in os.environ.items() if not k.startswith(("KALSHI_", "KT_", "CREDENTIALS_DIRECTORY"))}
        off = (self.vt.now_ns() - time.time_ns()) // 1_000_000                  # the timeline, for a process of its own
        e.update(KT_OFFLINE="1", KT_TEST_CLOCK_OFFSET_MS=str(off), KT_TEST_PERMIT_DIR=self.permit_dir, PYTHONPATH=os.path.join(ROOT, "src"),
                 PYTHONDONTWRITEBYTECODE="1")
        return e

    def env(self) -> dict:
        """The settings `kt pilot preview` and `kt pilot run` are started with (as `sudo kt-exec-run` gives them)."""
        return dict(self.offline_env(), KALSHI_PROD_KEY_ID=DATA, KALSHI_PROD_PRIVATE_KEY_FILE=self.key_file[DATA], KALSHI_PROD_EXEC_KEY_ID=EXEC,
                    KALSHI_PROD_EXEC_PRIVATE_KEY_FILE=self.key_file[EXEC], KT_TEST_VENUE=f"127.0.0.1:{self.server.port}", KT_TEST_VENUE_CA=self.tls["ca"])

    def close(self) -> None:
        for p in self.procs:
            if p.poll() is None:
                p.kill()
                p.wait(10)
        if getattr(self, "server", None) is not None:
            self.server.close()

    # ==================================================================================================== the steps
    def model_and_permissions(self) -> None:
        """The approved model checked; the release acknowledgment refused, whatever is stated; every gate closed; then the
        owner's four permissions, each given on a terminal of its own."""
        self.note("model check")
        code, out = self.kt("model-check")
        assert code == 0 and "MODEL CHECK: PASS" in out and "outer=43df7dbed5b592de" in out, out
        code, out = self.kt("ack-release", "--statement", guards.RELEASE_STATEMENT, "--by", "owner", "--read-completed-at", "2026-12-30T00:48:00Z",
                            "--evidence", "made up for an offline test: no read was checked")
        assert code == 2 and "the release acknowledgment is closed in this build" in out, out
        code, out = self.kt("shadow", "check", "--phase", "observe")
        assert code == 1 and "no permission is in force for it (kt permit status): visible paper: none is on record" in out, out
        self.at(self.PERMIT, "the owner's permissions: diagnostic, history, paper, pilot")
        for use in ("diagnostic", "history", "paper", "pilot"):
            self.permit(use)
        code, out = self.kt("permit", "status")
        said = json.loads(out)
        assert code == 0 and said.pop("closed_intervals_every_permission_keeps") == [], out
        assert {u: v["open"] for u, v in said.items()} == {u: u != "blind" for u in permissions.USES}, out

    def permit(self, use: str) -> None:
        """`kt permit give`: the terms are shown on the owner's terminal, and the line shown there is typed back. Its process
        has a clock that flows; the timeline moves on past what it took."""
        began = time.monotonic()
        text = self.on_a_terminal(self.offline_env(), "permit", "give", use, "--until", self.PERMITTED_UNTIL, "--basis", BASIS, "--by", "owner",
                                  *(RESEARCH_SAID if use in permissions.NEEDS_RESEARCH else ()), typed=rb"^    (PERMIT [a-z]+ [0-9a-f]{16})\r?$")
        assert f"given: {permissions.NAMES[use]}" in text, text
        self.vt.set(self.vt.now_ns() + (10 + int(time.monotonic() - began)) * NS)

    def grants(self) -> dict:
        """A grant per source; the options venue's stock refusal; then the HYPOTHETICAL permitted route."""
        self.at(self.CHECK, "data grants")
        for s in GRANTED:
            code, out = self.kt("data-grant", s, *[x for u in USES for x in ("--use", u)], "--basis", BASIS, "--by", "owner")
            assert code == 0 and "data grant recorded" in out, (s, out)
        refused = {}
        code, out = self.kt("data-grant", "deribit", "--use", "observe", "--basis", BASIS, "--by", "owner", "--region", "US-OH")
        refused["observe"] = (code, out.strip().splitlines()[-1] if out.strip() else "")
        assert code != 0 and "its host is blocked in this build" in out and "a grant cannot lift it" in out, out   # stock refusal
        assert deribit.ENABLED is False and deribit.HOST in sources.BLOCKED_HOSTS
        return refused

    def feed_check(self) -> dict:
        """The read-only diagnostic through the real adapters, on the made-up venues, for two minutes: it earns
        nothing (no observe record, no qualification), with both STOP switches set."""
        self.note("feed check (diagnostic, both STOP switches set)")
        assert os.path.exists(os.path.join(self.state, "STOP")) and os.path.exists(os.path.join(self.sender_state, "STOP"))
        halt = Halt(self.vt)
        rep = feed_check.run(state_dir=self.state, artifacts_dir=self.art, connect_api=lambda: self.world, seconds=120, permission=BASIS,
                             stop_files=[os.path.join(self.state, "STOP"), os.path.join(self.sender_state, "STOP")],
                             clock=self.vt, halt=halt, signals=False, connect=self.world.connect, get=self.world.get,
                             on_ready_extra=lambda a: attach(self.vt, a))
        self.vt.threads.clear()
        self.vt.busy_checks.clear()
        return rep

    # ---- the days before the run, by `kt backfill`
    def json_of(self, out: str) -> dict:
        return json.JSONDecoder().raw_decode(out[out.index("{"):])[0]

    def now_s(self) -> int:
        return self.vt.now_ns() // NS

    def download(self, *under: str) -> dict:
        """One round of the candle download, as `kt backfill` makes it, on the timeline: preview, arm and run. The run is
        `backfill.run` with the arguments the command gives it; its transport, clock and sleep are the test's, and an answer
        takes `ANSWER_MS`."""
        code, out = self.kt("backfill", "preview", "--permission", SAID, *under)
        assert code == 0, out
        p = self.json_of(out)
        code, out = self.kt("backfill", "arm", "--run-id", p["run_id"], "--approve", p["approval_phrase"])
        assert code == 0, out

        def sleep(s: float) -> None:
            self.vt.set(self.vt.now_ns() + round(s * NS))

        def get(host, path, timeout):
            self.vt.set(self.vt.now_ns() + ANSWER_MS * 1_000_000)
            return self.world.get(host, path, timeout)
        began = self.vt.now_ns()
        rep = backfill.run(state_dir=self.state, enabled=lambda: cli._switch(self.cfg, "backfill", "enabled"), stop_file=cli._stop_file(self.conf()),
                           get=get, clock=self.vt, sleep=sleep)
        took = (self.vt.now_ns() - began) / NS
        self.note(f"candle download {' '.join(under) or '(the permitted dates)'}: {rep['ended']}, {rep['requests_sent']} requests, {took:.0f} s of made-up time")
        return dict(preview=p, report=rep, took_s=took, ended_at=self.now_s())

    def history_first(self) -> dict:
        """The 63 days before the run, under the permission for history, with the engine's STOP lifted for the download and set
        again after it (`kt disarm`): the observe run meets it set, as on a host where nothing was downloaded."""
        self.at(self.DOWNLOAD, "the candle history before the run")
        self.lift_the_engine_s_stop()
        d = self.download()
        assert d["report"]["ended"] == "complete" and d["preview"]["minutes_of_the_protected_window_stepped_around"] == 0, d["report"]
        assert d["ended_at"] < self.OBSERVE, d["ended_at"]
        code, out = self.kt("disarm")
        assert code == 0 and os.path.exists(os.path.join(self.state, "STOP")), out
        return d

    def hypothetical_options_route(self) -> None:
        """TEST-ONLY HYPOTHESIS: an expressly permitted options route with the documented payloads (none is known)."""
        self.note("HYPOTHETICAL: options route permitted (adapter enabled and host unblocked in this process only)")
        self.mp.setattr(deribit, "ENABLED", True)
        blocked = sources.BLOCKED_HOSTS
        self.mp.setattr(sources, "BLOCKED_HOSTS", type(blocked)(h for h in blocked if h != deribit.HOST))
        code, out = self.kt("data-grant", "deribit", *[x for u in ("observe", "paper", "pilot") for x in ("--use", u)], "--basis", BASIS,
                            "--by", "owner", "--region", "US-OH")
        assert code == 0 and "data grant recorded: deribit" in out, out

    def shadow_arm(self, phase: str, until: str, *, step_s: int = 0) -> str:
        code, out = self.kt("shadow", "preview", "--phase", phase, "--until", until)
        assert code == 0, out
        p, _ = json.JSONDecoder().raw_decode(out[out.index("{"):])
        self.previewed = p
        if phase == "paper":
            self.hand_over_step("paper run armed: its phrase typed", step_s)
        code, out = self.kt("shadow", "arm", "--run-id", p["run_id"], "--approve", p["approval_phrase"])
        assert code == 0 and '"can_send_orders": false' in out, out
        return p["run_id"]

    def run_feed_owner(self, *, until_s: int, ready=None, extra=None) -> dict:
        """`kt shadow run` on the timeline: `shadow_run.start` with the arguments the command gives it from this
        configuration, the transports and the clock alone being the test's."""
        cfg = self.conf()
        halt, seen, began = Halt(self.vt), {}, time.monotonic()

        def on_ready(a):
            attach(self.vt, a)
            seen["a"], seen["start_up_s"] = a, round(time.monotonic() - began, 1)   # measured on this machine: processes started, history handed over

            def each(second: int) -> None:
                if second >= until_s or (ready is not None and ready(second)):
                    halt.set()
            a.run.after.append(each)
            if extra is not None:
                extra(a, halt)
        st = shadow_run.start(state_dir=cfg["state_dir"], artifacts_dir=cfg["artifacts_dir"], connect_api=lambda: self.world, fees=cli._fees(cfg),
                              stop_file=cli._stop_file(cfg), notify=None, evaluator=cli._evaluator(cfg), halt=halt, signals=False,
                              say=lambda line: None, clock=self.vt, connect=self.world.connect, get=self.world.get, on_ready=on_ready)
        self.vt.threads.clear()
        self.vt.busy_checks.clear()
        st["_a"], st["_start_up_s"] = seen.get("a"), seen.get("start_up_s")
        return st

    def lift_the_engine_s_stop(self) -> None:
        """The owner's decision: observing, and the candle downloads, need the engine's STOP lifted. The sender's stays."""
        code, out = self.kt("resume", "--confirm", "REMOVE-STOP")
        assert code == 0 and not os.path.exists(os.path.join(self.state, "STOP")), out
        assert os.path.exists(os.path.join(self.sender_state, "STOP"))

    def observe(self) -> dict:
        self.at(self.OBSERVE, "observe preview and arm")
        run_id = self.shadow_arm("observe", self.OBSERVE_UNTIL)
        assert os.path.exists(os.path.join(self.state, "STOP")) is not self.STOP_LIFTED_EARLIER
        if not self.STOP_LIFTED_EARLIER:
            code, out = self.kt("shadow", "run")                          # the engine's STOP switch is still set
            assert code != 0 and "STOP switch is set" in out, out
            self.write_config(evaluator=False, pilot=False)
            self.lift_the_engine_s_stop()
        assert os.path.exists(os.path.join(self.sender_state, "STOP"))     # the sender's stays set
        self.owner("observe run starts (engine STOP lifted; the sender's set)")
        first_ready = {}

        def ready(second: int) -> bool:
            if second < self.OBSERVE + self.LOOK_FROM_S or second % self.LOOK_EVERY_S:
                return False
            ob = pilot_live.observed_inputs(self.state, second)
            if all(v[0] for v in ob.values()):
                first_ready["s"] = second
                return True
            return False
        st = self.run_feed_owner(until_s=self.OBSERVE + self.LOOK_TO_S, ready=ready)
        assert st["ended"] == "stopped" and st["phase"] == "observe" and st["can_send_orders"] is False, st
        assert "s" in first_ready, pilot_live.observed_inputs(self.state, self.vt.now_ns() // NS)
        self.observe_ready_s = first_ready["s"]
        self.note("observe record shows every input ready")
        return dict(run_id=run_id, status=st)

    def paper_ready(self) -> dict:
        code, out = self.kt("shadow", "check", "--phase", "paper")
        assert code == 0 and "SHADOW (paper phase): ready" in out, out
        return json.loads(out[out.index("{"):out.rindex("}") + 1])

    def safety_and_approval(self) -> None:
        self.note("safety check (the real safety tests) and the real-money approval")
        code, out = self.kt("safety-check")
        assert code == 0, out
        pin = json.load(open(os.path.join(self.art, "APPROVED_MODEL.json")))
        code, out = self.kt("approve-model", "--digest", pin["outer_sha256"], "--reviewed-by", "owner", "--real-money", "--statement",
                            importer.REAL_MONEY_STATEMENT.format(d16=pin["outer_sha256"][:16]))
        assert code == 0, out
        assert os.path.exists(os.path.join(self.art, "REAL_MONEY_APPROVAL.json")) and not os.path.exists(os.path.join(ART, "REAL_MONEY_APPROVAL.json"))

    def stage_a_and_b(self) -> dict:
        """Both keys' Stage A, then Stage B: one IOC on the unrelated market, filled, reconciled; into the sender's
        own check ledger (the engine's own code, as tests/test_sender_e2e.py runs it)."""
        from kalshi_trading import kalshi_client as kc
        from kalshi_trading import keyscope
        self.note("Stage A (both keys) and Stage B (one IOC on an unrelated market)")
        dc = kc.Credentials.from_environment("prod", role=keyscope.DATA)
        ec = kc.Credentials.from_environment("prod", role=keyscope.EXECUTION)
        clock = lambda: self.vt() / 1000  # noqa: E731
        data = kc.KalshiClient("prod", dc.account, dc.key_id, dc.signer(), subaccount=0, key_role=keyscope.DATA, transport=self.venue, clock=clock)
        ex = kc.KalshiClient("prod", ec.account, ec.key_id, ec.signer(), subaccount=0, key_role=keyscope.EXECUTION, data_key_id=dc.key_id,
                             transport=self.venue, clock=clock)
        api = kc.TwoKeyClient(data, ex)
        fees = cli._fees(self.conf())
        led = L.Ledger(os.path.join(self.sender_state, "prodcheck.db"), writer=True, clock=lambda: self.vt())
        try:
            for client_, role in ((api.data, "data"), (api, "execution")):
                r = prodread.read_check(client_, led, fees, account=client_.account, ticker=self.venue.ticker, sleep=lambda s: None)
                assert r["passed"], (role, [c for c in r["checks"] if not c["ok"]])
            stage_b_on(led, self.tmp)
            p = prodcheck.preview(api, led, fees, ticker=self.venue.ticker, side="yes", count="1", limit="0.15", account=api.account)
            r = prodcheck.execute(api, led, fees, run_id=p["run_id"], approval=p["approval_phrase"], account=api.account,
                                  stop_file=os.path.join(self.sender_state, "stage-b.STOP"))
            assert r["fill_confirmed"] and prodcheck.stage_b_passed(led)
            return dict(fill_confirmed=r["fill_confirmed"], passed=prodcheck.stage_b_passed(led))
        finally:
            led.close()

    # ---- from the observe run to the paper run -----------------------------------------------------------------
    def hand_over_step(self, what: str, step_s: int) -> None:
        """One of the owner's steps, after its allowance of made-up time: whether the paper phase's gate is met at that
        instant, and whether the process may be let in to wait for the newest spot minutes."""
        self.owner(what, step_s)
        now = self.vt.now_ns() // NS
        asked = [pilot_live.observed_inputs(self.state, now), pilot_live.entry_inputs(self.state, now)]
        self.hand_over_steps.append((what.split(":")[0], now, *(sorted(n for n, v in a.items() if not v[0]) for a in asked)))

    def hand_over(self, *, evaluator: bool = True) -> str:
        """The first four of the five steps, as commands. The fifth is the run's start."""
        disarm_s, preview_s, arm_s, lift_s, _ = self.HAND_OVER_S
        self.hand_over_steps: list = []                                    # (step, second, inputs its gate lacks, inputs that refuse the process)
        self.write_config(evaluator=evaluator, pilot=False)                # the owner turns on the pilot's evaluator for the paper run
        code, out = self.kt("shadow", "preview", "--phase", "paper", "--until", self.PAPER_UNTIL)
        assert code != 0 and "already authorized" in out, out             # the observe run's authorization first ends
        self.hand_over_step("kt disarm: the observe run's authorization revoked, the engine's STOP set again", disarm_s)
        code, out = self.kt("disarm")
        assert code == 0 and os.path.exists(os.path.join(self.state, "STOP")) and os.path.exists(os.path.join(self.sender_state, "STOP")), out
        self.disarm_lines = out.strip().splitlines()
        self.hand_over_step("paper preview read", preview_s)
        run_id = self.shadow_arm("paper", self.PAPER_UNTIL, step_s=arm_s)
        self.hand_over_step("engine's STOP lifted again: the sender's stays set", lift_s)
        code, out = self.kt("resume", "--confirm", "REMOVE-STOP")
        assert code == 0 and not os.path.exists(os.path.join(self.state, "STOP")) and os.path.exists(os.path.join(self.sender_state, "STOP")), out
        return run_id

    def shadow_journal(self, kind: str) -> list[dict]:
        led = L.Ledger(os.path.join(self.state, "shadow.db"), readonly=True)
        try:
            return [json.loads(r["body"]) for r in led.db.execute("SELECT body FROM journal WHERE kind=? ORDER BY id", (kind,))]
        finally:
            led.close()

    # ---- the paper run, and the pilot inside it ----------------------------------------------------------------
    def paper_and_pilot(self) -> dict:
        run_id = self.hand_over()
        r = self.kt_process("pilot", "preview", "--ticker", self.PILOT)          # as the sender's user would run it: refused, nothing asked
        assert r.returncode != 0 and "disabled" in (r.stdout + r.stderr).lower(), r.stdout + r.stderr
        out_of_pilot: dict = {}

        def extra(a, halt):
            def each(second: int) -> None:
                if second == self.LIVE_FROM and "thread" not in out_of_pilot:
                    self.vt.go_live()                                      # from here the clock flows; the owner acts in another thread
                    t = threading.Thread(target=self._owner_pilot, args=(out_of_pilot, halt), name="owner", daemon=True)
                    out_of_pilot["thread"] = t
                    t.start()
            a.run.after.append(each)
        self.hand_over_step("paper run starts", self.HAND_OVER_S[4])
        st = self.run_feed_owner(until_s=self.PILOT_OPEN + Q + 300, extra=extra)
        t = out_of_pilot.get("thread")
        if t is not None:
            t.join(60)
        if out_of_pilot.get("error"):
            raise out_of_pilot["error"]
        return dict(run_id=run_id, status=st, pilot=out_of_pilot)

    def _owner_pilot(self, out: dict, halt) -> None:
        """The owner, two minutes before the pilot's market opens: the pilot's settings, the sender's STOP lifted,
        the preview on its terminal, the sender started with the phrase. Then the market, the cap, the report."""
        try:
            self.note("timeline flows at the machine's rate (two minutes before the pilot's market opens)")
            self.write_config(evaluator=True, pilot=True)
            env = self.env()
            r = self.kt_process("pilot", "preview", "--ticker", self.PILOT)
            out["preview_with_the_sender_stop_set"] = (r.returncode, (r.stdout + r.stderr).strip().splitlines()[-1:])
            r = self.kt_process("resume", "--confirm", "REMOVE-STOP")      # the owner lifts the sender's STOP (the engine's is already off)
            out["resume"] = (r.returncode, not os.path.exists(os.path.join(self.sender_state, "STOP")))
            r = self.kt_process("pilot", "gates")
            out["gates"] = (r.returncode, r.stdout.strip().splitlines())
            self.note("pilot preview on the owner's terminal")
            p = self.preview_on_terminal(env)
            out["preview"] = {k: p[k] for k in ("run_id", "ticker") if k in p}
            self.note("pilot run (the isolated sender) started with the phrase")
            sender = self.start_sender(env, p["run_id"], p["approval_phrase"])
            try:
                sender.wait(600)
            except subprocess.TimeoutExpired:
                sender.kill()
                raise AssertionError("the sender did not end:\n" + open(sender.log).read()[-4000:]) from None
            out["sender_exit"], out["sender_log"] = sender.returncode, open(sender.log).read()
            self.note("the sender ended")
            again = self.kt_process("pilot", "run", "--run-id", p["run_id"], "--approval-file", self.approval_file(p["approval_phrase"], "again"))
            out["second_start"] = (again.returncode, (again.stdout + again.stderr).strip().splitlines()[-1:])
            self.vt.go_stepped()                                           # the rest of the market on the stepped timeline
            self.note("timeline stepped again: the pilot's market runs to its close and result")
        except BaseException as e:  # noqa: BLE001 - the test's main thread raises it
            out["error"] = e
            halt.set()

    def on_a_terminal(self, env: dict, *args, typed: bytes | None = None) -> str:
        """`kt` on a terminal of its own; all that it showed there. `typed`: the line of it the owner types back, and Enter."""
        argv = [sys.executable, "-B", "-c", CTTY, "-B", "-m", "kalshi_trading.cli", "--config", self.cfg, *args]
        master, slave = os.openpty()
        try:
            p = subprocess.Popen(argv, stdin=slave, stdout=slave, stderr=slave, env=env, cwd=ROOT, start_new_session=True, close_fds=True)
        finally:
            os.close(slave)
        shown, deadline = bytearray(), time.monotonic() + 90
        try:
            while time.monotonic() < deadline:
                r, _, _ = select.select([master], [], [], 0.2)
                if not r:
                    if p.poll() is not None:
                        break
                    continue
                try:
                    b = os.read(master, 65536)
                except OSError:
                    b = b""
                if not b:
                    break
                shown.extend(b)
                line = re.search(typed, bytes(shown), re.M) if typed is not None and shown.endswith(b"): ") else None
                if line is not None:                                       # the prompt has come, after the line
                    os.write(master, line.group(1) + b"\r")
                    typed = None
            else:
                p.kill()
            code = p.wait(timeout=30)
        finally:
            os.close(master)
        text = shown.decode("utf-8", "replace").replace("\r\n", "\n")
        assert code == 0, text
        return text

    def preview_on_terminal(self, env: dict) -> dict:
        text = self.on_a_terminal(env, "pilot", "preview", "--ticker", self.PILOT)
        doc, _ = json.JSONDecoder().raw_decode(text[text.index("{"):])
        assert "approval_phrase" not in doc and "preview_hash" not in doc
        phrase = re.findall(r"^    (ARM pilot-[0-9a-f]{16} [0-9a-f]{16})$", text, re.M)
        assert len(phrase) == 1 and phrase[0].split()[1] == doc["run_id"], text
        return dict(doc, approval_phrase=phrase[0])

    def approval_file(self, phrase: str, name: str) -> str:
        path = os.path.join(self.tmp, f"{name}.approval")
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as fh:
            fh.write(phrase + "\n")
        return path

    def start_sender(self, env: dict, run_id: str, phrase: str) -> subprocess.Popen:
        log = open(os.path.join(self.tmp, "sender.log"), "w")
        p = subprocess.Popen([sys.executable, "-B", "-m", "kalshi_trading.cli", "--config", self.cfg, "pilot", "run", "--run-id", run_id,
                              "--approval-file", self.approval_file(phrase, "sender")], env=env, stdout=log, stderr=subprocess.STDOUT, cwd=ROOT)
        p.log = log.name
        self.procs.append(p)
        return p

    # ---- what happened ---------------------------------------------------------------------------------------
    def judge_the_gates(self, code: int, lines: list[str]) -> None:
        """What `kt pilot gates`, a process of its own, said from the files two minutes before the pilot's market."""
        assert code == 0 and lines[0].startswith("PILOT: every gate that can be read from files is met"), lines
        assert lines[1:] == ["  - account: not reconciled   (judged from the exchange at `kt pilot preview`)"], lines

    def posts(self) -> list[tuple]:
        return [(kid, b, s) for kid, m, p, _q, b, s in self.venue.log if m == "POST"]

    def pilot_ledger(self) -> L.Ledger:
        return L.Ledger(os.path.join(self.sender_state, "pilot.db"), readonly=True)


# ================================================================================================== what counted, and why
SCHEDULED = 898                                 # the seconds of a market the frozen rule schedules for scoring (`qualify.schedule`)


def what_counted(state: str, *, live_from: int = LIVE_FROM, midnight_in: str = "paper") -> dict:
    """The evidence behind each run of eight, read from the shadow runs' own market reports and judged market by market
    by the gates' own functions: `pilot_live._observed_faults` and `_options_faults` for an observed market (what the
    paper phase's gate reads), `pilot_live._market_faults` for a paper market (what the pilot's gate reads). Both
    include the launch criteria (`qualify.faults`) and the earlier requirements beside them, the look-backs received
    unbroken among them. For every market that counted it asserts what docs/LAUNCH_CRITERIA.md names; for every
    reported paper market, that the decisions and the orders given to the frozen code are one population. Nothing here
    is a quota: how many orders the rule decided, and how many of them filled, is whatever the made-up books gave.
    `live_from`: the second from which the scenario's timeline flowed at the machine's rate. `midnight_in`: the phase
    in whose counted markets the UTC day must have rolled over: "paper" (with its neighbours counted too), or "observe"
    where the first market that can count at all opens at midnight (tests/test_december_continuous.py)."""
    faults = {"observe": lambda m: pilot_live._observed_faults(m) + pilot_live._options_faults(m), "paper": pilot_live._market_faults}
    by_phase: dict = {}
    for f in glob.glob(os.path.join(state, "shadow", "*.markets.jsonl")):
        with open(f) as fh:
            for line in fh:
                m = json.loads(line)
                by_phase.setdefault(m["phase"], []).append(m)
    out = {}
    for phase in ("observe", "paper"):
        rows = sorted(by_phase.get(phase, []), key=lambda m: m["open_ts"])
        assert rows, phase
        counted, best, run, prev = [], 0, 0, None
        for m in rows:
            if faults[phase](m):
                run, prev = 0, None
                continue
            assert qualify.faults(m, phase) == [], m["ticker"]         # a market the gate counts meets the launch criteria
            run = run + 1 if prev is not None and m["open_ts"] - prev == Q * 1000 else 1
            best, prev = max(best, run), m["open_ts"]
            counted.append(m)
        assert best >= pilot_live.HEALTHY_MARKETS, (phase, best, [faults[phase](m)[:1] for m in rows])
        by_the_criteria_alone = sum(1 for m in rows if not qualify.faults(m, phase))   # more: the look-backs are asked for beside them
        for m in counted:
            q = m["qualification"]
            book, model, hist, opts = q["frozen_book"], q["model"], q["history"], q["options"]
            assert q["rules"] == qualify.RULES and q["schedule"]["expected"] == SCHEDULED
            # the frozen reader could use the book at every scheduled second, on the very text that was received
            assert book["readable"] == book["expected"] == SCHEDULED and book["unavailable"] == book["closed"] == 0, book
            assert book["text"]["same_as_received"] is True and book["text"]["messages"] > 0, book
            tape = book["tape"]
            assert tape["snapshots"] >= 1 and tape["changes_without_a_stamp"] == tape["sequence_gaps"] == tape["stamps_running_backwards"] == 0, tape
            # a valid, finite, on-time value on every scheduled second, each on a whole history, with the options input current
            assert model["expected"] == SCHEDULED == model["covered"] == model["on_time"] == model["with_a_finite_value"] == model["on_a_whole_history"], model
            assert opts["current"] == opts["expected"] == SCHEDULED, opts
            minute_of_day = m["open_ts"] // 1000 % 86400 // 60
            assert hist["whole_days_before_the_day"] == 63 and hist["minutes_needed_at_open"] == 63 * 1440 + 1 + minute_of_day, hist
            assert hist["at_open"] == {"first_minute_missing_s": None, "minutes_held": hist["minutes_needed_at_open"],
                                       "minutes_needed": hist["minutes_needed_at_open"]}, hist
            assert hist["first_not_whole"] is None and hist["scheduled_seconds_on_a_whole_history"] == SCHEDULED, hist
        tot = dict(reported=len(rows), counted=len(counted), longest_run_of_consecutive_counted_markets=best,
                   meeting_the_launch_criteria_alone=by_the_criteria_alone,
                   opens_utc=[datetime.fromtimestamp(m["open_ts"] / 1000, UTC).strftime("%d %H:%M") for m in counted])
        if phase == "observe":                               # observation needs no order and no fill ledger
            assert all("frozen_orders" not in (m.get("qualification") or {}) for m in rows)
            if midnight_in == "observe":                     # the first market that counts opens at 00:00 UTC: exactly 63 days and the minute before
                assert counted[0]["open_ts"] // 1000 % 86400 == 0
                assert counted[0]["qualification"]["history"]["minutes_needed_at_open"] == 63 * 1440 + 1
            out[phase] = tot
            continue
        # ---- paper: one population. A decision with a side is given to the frozen code unless research would have had
        # no row for its market (here: the one market the run did not see from its open); the frozen ledger answers for
        # every order it was given; the paper ledger's own file holds the same decisions.
        sums: dict = {}
        for m in rows:
            q = m["qualification"]
            dec, fo = q["decisions"], q["frozen_orders"]
            given, not_given = dec["orders_given_to_the_frozen_code"], dec["not_given_because_research_would_have_had_no_row"]
            assert dec["with_a_side"] == given + not_given == m["orders_decided_by_the_rule"], dec
            assert (given == 0) if m["inputs"]["seen_from_open"] is False else (not_given == 0 or m["inputs"]["kalshi_hole_in_market"]), (dec, m["inputs"])
            assert m["frozen_available"] is True and fo["attempted"] == given, (fo, dec)
            assert fo["attempted"] == fo["readable"] + fo["unavailable"] + fo["closed"] and fo["readable"] == fo["filled"] + fo["partial"] + fo["readable_no_fill"], fo
            db = os.path.join(state, "shadow", "paper", f"{m['run_id']}-{m['ticker']}-paper.db")     # the run's own ledger of that market
            led = L.Ledger(db, readonly=True)
            try:
                (n,) = led.db.execute("SELECT count(*) FROM opportunities WHERE ledger_kind='decision' AND side != ''").fetchone()
            finally:
                led.close()
            assert n == dec["with_a_side"], (n, dec)
            same, fees = m["paper_vs_frozen_on_the_same_orders"], m["paper_vs_frozen_fees_on_the_same_orders"]
            assert 0 <= same["identical_fill_and_price"] <= same["orders_given_to_both"] <= fo["attempted"]
            assert (same["first_difference"] is None) == (same["identical_fill_and_price"] == same["orders_given_to_both"])
            assert fees["identical_fee"] <= fees["orders_filled_alike"] <= same["identical_fill_and_price"]
            for k, v in (("decisions_with_a_side", dec["with_a_side"]), ("given_to_the_frozen_code", given), ("not_given", not_given),
                         ("frozen_filled", fo["filled"]), ("frozen_partial", fo["partial"]), ("frozen_readable_no_fill", fo["readable_no_fill"]),
                         ("frozen_unavailable", fo["unavailable"]), ("frozen_closed", fo["closed"]),
                         ("orders_given_to_both", same["orders_given_to_both"]), ("identical_fill_and_price", same["identical_fill_and_price"]),
                         ("filled_alike", fees["orders_filled_alike"]), ("identical_fee", fees["identical_fee"])):
                sums[k] = sums.get(k, 0) + v
        for m in counted:
            q = m["qualification"]
            dec, fo, same = q["decisions"], q["frozen_orders"], m["paper_vs_frozen_on_the_same_orders"]
            assert dec["on_scheduled_seconds"] == SCHEDULED == dec["with_a_side"] + dec["abstained"], dec       # an abstention is a covered second
            assert fo["unavailable"] == fo["closed"] == fo["accepted_unavailable"] == 0 == m["frozen_orders_with_an_unknown_outcome"], fo
            assert fo["attempted"] == dec["with_a_side"] and same["orders_the_frozen_code_could_not_read"] == 0
            if m["close_ts"] <= live_from * 1000:
                # Wholly on the stepped timeline: the same order at the same second, on the same book (the stream's own
                # stamps equal its receipt times there), with nothing taken before it that the other did not take: fill and
                # price agree on every such order. (Fees are compared apart and reported: research's fee and the account's
                # are two conventions.) Past this point the timeline flows at the machine's rate; a difference there is
                # reported with its first case.
                assert same["first_difference"] is None, same
        if midnight_in == "paper":
            midnight = [m for m in counted if m["open_ts"] // 1000 % 86400 == 0]
            assert midnight and midnight[0]["qualification"]["history"]["minutes_needed_at_open"] == 63 * 1440 + 1     # the day rolled over in a counted market
            opens = {m["open_ts"] for m in counted}
            assert {midnight[0]["open_ts"] - Q * 1000, midnight[0]["open_ts"] + Q * 1000} <= opens                  # and its neighbours counted too
        out[phase] = dict(tot, **sums)
    return out


# ================================================================================================== what the pilot did
def judge_the_pilot(s: Scenario, paper: dict) -> dict:
    """The pilot of a finished paper run, from the venue's own log, the sender's ledger and output and the evaluator's
    report: one sender, one contract a second at most, under the cap, reconciled once, never started twice."""
    pilot = paper["pilot"]
    # ---- the pilot: refused while the sender's STOP was set; previewed; one sender; orders; the cap; reconciled
    assert pilot["preview_with_the_sender_stop_set"][0] != 0 and "STOP" in " ".join(pilot["preview_with_the_sender_stop_set"][1]), pilot
    s.judge_the_gates(*pilot["gates"])                                   # `kt pilot gates`, asked in a process of its own
    assert pilot["sender_exit"] == 0, pilot["sender_log"][-4000:]
    log = pilot["sender_log"]
    assert '"reconciled": true' in log and "It is stopped for good; nothing is armed" in log, log[-3000:]
    assert log.count("STATUS: RECONCILED") == 1, log[-3000:]                # reconciled once
    posts = s.posts()
    stage_b_posts = [b for kid, b, st in posts if b.get("ticker") == s.venue.ticker]
    pilot_posts = [(kid, b, st) for kid, b, st in posts if b.get("ticker") == s.PILOT]
    assert len(stage_b_posts) == 1                                       # Stage B's one IOC, and nothing else before the pilot
    assert pilot_posts, log[-3000:]
    for kid, body, st in pilot_posts:
        assert kid == EXEC and st == 201
        assert body["side"] == "bid" and body["time_in_force"] == "immediate_or_cancel" and D(body["count"]) == 1
        assert "post_only" not in body and "expiration_ts" not in body
    led = s.pilot_ledger()
    try:
        rows = [dict(r) for r in led.intents()]
        fills = [dict(r) for r in led.db.execute("SELECT * FROM fills ORDER BY ts")]
        timings = [json.loads(b) for (b,) in led.db.execute("SELECT body FROM journal WHERE kind='sender_timing' ORDER BY id")]
        assert led.unresolved() == [] and led.get_meta("pilot_stopped")
    finally:
        led.close()
    sent = [r for r in rows if r["order_id"]]
    assert len(sent) == len(pilot_posts), (len(sent), len(pilot_posts))
    decided = [r["decision_ts"] for r in sent]
    assert len(set(decided)) == len(decided)                             # at most one order a second
    assert all(s.PILOT_OPEN * 1000 < t < (s.PILOT_OPEN + Q) * 1000 for t in decided)
    assert all(D(r["count"]) == 1 for r in rows)
    spent = sum(D(r["actual_cost"] or 0) + D(r["actual_fee"] or 0) for r in rows)
    assert D(0) < spent <= D("5.00"), spent                              # the cap: cumulative gross purchases including fees
    assert len({f["fill_id"] for f in fills}) == len(fills)              # each fill once
    filled = sum(D(r["filled_count"] or 0) for r in rows)
    assert sum(D(f["count"]) for f in fills) == filled
    assert pilot["second_start"][0] != 0 and "already been used" in " ".join(pilot["second_start"][1]), pilot["second_start"]
    # ---- every instruction answered inside the 300 ms ceiling, measured on this machine (loopback venue, no real network)
    assert timings and all(t["answered_after_ms"] < 300 for t in timings), timings
    # ---- the feed owner went on after the pilot: its evaluator reported the market once its result was listed
    st = paper["status"]
    assert st["ended"] == "stopped" and st["phase"] == "paper" and st["can_send_orders"] is False, st
    reports = [json.load(open(f)) for f in glob.glob(os.path.join(s.state, "shadow", "evaluator", "*.report.json"))]
    mine = [r for r in reports if r.get("ticker") == s.PILOT]
    assert len(mine) == 1 and mine[0]["result"] in ("yes", "no"), reports
    actual = mine[0]["measurement"]["actual"]
    payoff = D(1) if mine[0]["result"] == "yes" else D(0)
    want = sum(D(r["filled_count"]) * payoff - D(r["actual_cost"]) - D(r["actual_fee"]) for r in rows if r["side"] == "yes" and r["filled_count"])
    want += sum(D(r["filled_count"]) * (1 - payoff) - D(r["actual_cost"]) - D(r["actual_fee"]) for r in rows if r["side"] == "no" and r["filled_count"])
    assert D(actual["contracts"]) == filled and D(actual["net_pnl"]) == want, (actual, want)
    return dict(pilot_orders=len(pilot_posts), spent=spent, gates=pilot.get("gates"), report=actual,
                answered_after_ms=sorted(t["answered_after_ms"] for t in timings))


# =============================================================================================================== the test
def test_one_continuous_run_from_the_model_check_to_a_capped_pilot_order_reconciled_once(tmp_path, monkeypatch):
    s = Scenario(tmp_path, monkeypatch)
    try:
        s.model_and_permissions()
        refused = s.grants()
        diag = s.feed_check()
        # the diagnostic earns nothing: no observe record, nothing qualifies, the paper phase still refuses
        assert diag["can_send_orders"] is False and diag["qualifies_nothing"] is True, diag
        states = {k: v["state"] for k, v in diag["source_states"].items()}
        assert states.pop("deribit") == states.pop("deribit_history") == "disabled", diag["source_states"]   # the stock build
        # no market of the hourly event closed early enough for its candles to be due: never asked, so never called usable
        assert states.pop("kalshi_hourly_candles") == "untested" and diag["sources"]["kalshi_hourly_candles"]["messages"] == 0, diag["source_states"]
        assert set(states.values()) == {"usable for diagnosis only"}, diag["source_states"]               # reachability and data, never a right
        assert diag["options_input"].startswith("not opened: the Deribit adapter is disabled"), diag["options_input"]
        assert diag["first_feed_fault"] is None and diag["first_blocking_reason"].startswith("input kalshi: not shown by the shadow runs' records")
        assert not glob.glob(os.path.join(s.state, "shadow", "*.markets.jsonl"))
        code, out = s.kt("shadow", "check", "--phase", "paper")
        assert code == 1, out
        s.hypothetical_options_route()
        downloaded = s.history_first()
        obs = s.observe()
        ready = s.paper_ready()
        s.safety_and_approval()
        s.make_venue()
        stage_b = s.stage_a_and_b()
        paper = s.paper_and_pilot()
        # every step met the paper phase's gate itself, so the run waited for nothing
        assert [x[2:] for x in s.hand_over_steps] == [([], [])] * 5, s.hand_over_steps
        assert "waiting_for" not in s.shadow_journal("shadow_process_started")[-1] and s.shadow_journal("shadow_wait_over") == []
        did = judge_the_pilot(s, paper)
        # ---- what counted towards each run of eight, and on what evidence (no count is injected, no verdict prewritten)
        counted = what_counted(s.state)
        # ---- the real artifacts folder: untouched
        assert real_tree(ART) == s.real_before
        print("\n" + json.dumps(dict(trace=s.trace, refused=refused, history=dict(requests=downloaded["report"]["requests_sent"], took_s=downloaded["took_s"]), feed_check={k: v["state"] for k, v in diag["source_states"].items()},
                                     observe_ready_at=datetime.fromtimestamp(s.observe_ready_s, UTC).isoformat(), paper_ready=ready.get("ready"),
                                     stage_b=stage_b, counted=counted, **did), default=str, indent=1)[:20000])
    finally:
        s.close()
