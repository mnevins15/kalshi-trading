"""The BTC pilot across real process boundaries, on a local fake exchange over TLS, with disposable keys.

FULL INTEGRATION, offline. What runs for real:
- The exchange's stand-in: `strict_kalshi.StrictKalshi`, served over HTTPS on 127.0.0.1 (`local_venue.LocalServer`)
  with a certificate a throw-away authority made for the exchange's own host name. It verifies every request's
  Ed25519 signature against the public key registered for the key id the request names: two disposable keys made
  here, the data key (read, no lock) and the execution key (read and write::trade, subaccount lock 0).
- Both keys' Stage A (`prodread.read_check`) and Stage B (`prodcheck`: one IOC on an unrelated market), in this
  process, through the engine's own credential loader and signer, against the same stand-in.
- Three processes, each as the server starts it (`kt --config ... pilot preview|run`, the feed owner's side):
  * tests/e2e_feed_owner.py, the feed owner: it publishes the evidence the sender reads and plays the evaluator's
    half of the link with the evaluator's own `LiveSession`. It is given no key setting at all.
  * `kt pilot preview` and `kt pilot run` (the isolated sender), given both keys' settings, reaching the stand-in
    through their pooled HTTPS connections (`KT_TEST_VENUE`, refused unless offline).
The timeline is the owner's: the first market after a 5 pm exclusion. The eight clean markets close 22:15 to 00:00
UTC on 4-5 March 2027 (right after the excluded hour), the last one's checks are done at 00:02:10, and the pilot's
market opens at 00:15 (the one quarter-hour 00:00-00:15 between). Every process reads that clock (a test offset).

NOT here: the operating system's users (one user runs everything; tests/systemd/sender_isolation.sh checks the
identities under real systemd), the feeds and the frozen strategy (the feed owner's side sends the instructions a
plan names; the evaluator's own tests decide them), the real exchange."""
from __future__ import annotations

import json
import math
import os
import re
import statistics
import select
import signal
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone
from decimal import Decimal as D

import pytest
import test_pilot_live as tpl
import test_series as ts
from conftest import stage_b_on
from local_venue import LocalServer, host_of, tls_material
from strict_kalshi import PREFIX, StrictKalshi

from kalshi_trading import importer as im
from kalshi_trading import kalshi_client as kc
from kalshi_trading import keyscope, safety
from kalshi_trading import ledger as L
from kalshi_trading.fees import FeeBook, FeeSchedule
from kalshi_trading.modes import link, pilot, prodcheck, prodread
from kalshi_trading.strategy_a import client, lookback

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DRIVER = os.path.join(ROOT, "tests", "e2e_feed_owner.py")
CTTY = "import fcntl, os, sys, termios; fcntl.ioctl(0, termios.TIOCSCTTY, 0); os.execv(sys.executable, [sys.executable] + sys.argv[1:])"
DATA, EXEC = "e2e-data-key", "e2e-exec-key"
DIGEST = tpl.DIGEST
PIN = f"strategy-a-v1 outer={DIGEST[:16]} config=made-up model=made-up"
UTC = timezone.utc
EIGHTH_CLOSE = int(datetime(2027, 3, 5, 0, 0, tzinfo=UTC).timestamp())        # the eighth clean market closes at 00:00 UTC
OPEN_S, CLOSE_S = EIGHTH_CLOSE + 900, EIGHTH_CLOSE + 1800                    # the pilot's market: 00:15 to 00:30 UTC
BTC = "KXBTC15M-27MAR041930-30"                                              # 19:30 in New York on 4 March is 00:30 UTC on the 5th
EXCLUDED = "KXBTC15M-27MAR041630-30"                                         # 16:30 in New York, 21:30 UTC: the 5 pm policy excludes it
FEED_START_MS = int(datetime(2027, 3, 4, 21, 30, tzinfo=UTC).timestamp()) * 1000   # the feed owner has run since 21:30 UTC
HISTORY = dict(blockers=[], history=dict(days_on_hand=63, days_the_clock_reads=63, first_day="2027-01-01", last_day="2027-03-04",
                                         minutes_the_venue_has_no_candle_for=0, complete=True))


@pytest.fixture
def rig(tmp_path, monkeypatch):
    pytest.importorskip("cryptography")
    r = Rig(tmp_path, monkeypatch)
    yield r
    r.close()


def coverage(**over) -> dict:
    """The evaluator's coverage as the feed owner publishes it: every source received unbroken since the feed owner's
    start, the hourly ladder since its books for the 01:00 event were taken (after the excluded event's hour)."""
    since = {s: FEED_START_MS + 250 for s in lookback.REQUIRED}
    since[lookback.LADDER] = int(datetime(2027, 3, 4, 22, 0, 1, tzinfo=UTC).timestamp()) * 1000
    since.update(over)
    return since


class Rig:
    """One pilot's world: the stand-in exchange, the two keys, the feed owner's records, the sender's own folder."""

    def __init__(self, tmp_path, monkeypatch, *, lead_s: float = 16.0):
        self.tmp = tmp_path
        self.off = (OPEN_S * 1000 - int(lead_s * 1000)) - int(time.time() * 1000)     # every process's clock: `lead_s` before the open
        self.feed_state, self.sender_state = str(tmp_path / "feed"), str(tmp_path / "sender")
        self.art, self.published, self.sock = str(tmp_path / "artifacts"), str(tmp_path / "feed" / "published"), str(tmp_path / "pilot.sock")
        for d in (self.feed_state, self.sender_state, self.art, tmp_path / "keys", tmp_path / "tls"):
            os.makedirs(d, exist_ok=True)
        self.procs: list[subprocess.Popen] = []
        # ---- the exchange's stand-in, its two markets, and the two disposable keys
        self.venue = StrictKalshi(self.now_ms)
        self.venue.asks[self.venue.ticker] = [(D("0.10"), D("5"))]               # Stage B's unrelated market
        self.btc = {"ticker": BTC, "event_ticker": BTC.rsplit("-", 1)[0], "status": pilot.NOT_YET_OPEN, "title": "Bitcoin price up in 15 minutes?",
                    "open_time": iso(OPEN_S), "close_time": iso(CLOSE_S),
                    "price_ranges": [{"start": "0.0000", "end": "1.0000", "step": "0.0100"}], "exchange_index": 2}
        # The pilot's market is on another exchange shard than Stage B's, and that shard holds the pilot's cap to the cent
        # (documented: 2 is "Crypto and Commodities", 0 "all other categories"; which one KXBTC15M is on is not stated).
        self.venue.shard_money = {0: D("60"), 2: pilot.PILOT_TOTAL_CAP}
        self.venue.add_market(self.btc, {"event_ticker": self.btc["event_ticker"], "series_ticker": "KXBTC15M", "title": "Bitcoin in 15 minutes",
                                         "exchange_index": 2},
                              {"ticker": "KXBTC15M", "category": "Crypto", "fee_type": "quadratic", "fee_multiplier": 1, "exchange_index": 2})
        x = dict(self.btc, ticker=EXCLUDED, event_ticker=EXCLUDED.rsplit("-", 1)[0], open_time=iso(EIGHTH_CLOSE - 10800 + 6300), close_time=iso(EIGHTH_CLOSE - 9000))
        self.venue.add_market(x, {"event_ticker": x["event_ticker"], "series_ticker": "KXBTC15M", "title": "Bitcoin in 15 minutes"},
                              {"ticker": "KXBTC15M", "category": "Crypto", "fee_type": "quadratic", "fee_multiplier": 1})
        self.opened = False
        self.open_asks, self.open_bids = [(D("0.50"), D("10"))], []             # the market's book at its open (YES prices)
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric import ed25519
        self.key_file = {}
        for kid, name, scopes, lock in ((DATA, "kt-data", ("read",), None), (EXEC, "kt-exec", ("read", "write::trade"), 0)):
            priv = ed25519.Ed25519PrivateKey.generate()
            path = str(tmp_path / "keys" / f"{kid}.pem")
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "wb") as fh:
                fh.write(priv.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
            self.key_file[kid] = path
            kw = {} if lock is None else {"lock": lock}
            self.venue.add_key(kid, name=name, scopes=scopes, public_key=priv.public_key(), **kw)
        self.tls = tls_material(str(tmp_path / "tls"))
        self.hooks: list = []
        self.times: list[dict] = []                                               # every request at the stand-in: when, how long, which key, which connection
        self.server = LocalServer(self._serve, tls=self.tls)
        # ---- the gates' records: the release and the safety check (the feed owner's control ledger), the model's
        # approvals and parity (made up), the eight clean markets and their ladder comparison, both keys' Stage A
        # and a reconciled Stage B (the sender's own check ledger, made by the engine's own code here)
        control = ts.control_file(tmp_path / "feed", released=True)
        led = L.Ledger(control, clock=self.now_ms)
        safety.run(led, runner=lambda cmd, **kw: subprocess.CompletedProcess(cmd, 0, stdout="9 passed\n", stderr=""))
        led.close()
        write_json(os.path.join(self.art, "APPROVED_MODEL.json"),
                   {"version": "strategy-a-v1", "outer_sha256": DIGEST, "path": self.art, "reviewed_by": "owner", "scope": list(im.LIMITED_SCOPE)})
        im.approve_real_money(self.art, DIGEST, im.REAL_MONEY_STATEMENT.format(d16=DIGEST[:16]), "owner")
        write_json(os.path.join(self.art, "PARITY_VERIFIED.json"),
                   {"outer_sha256": DIGEST, "btc_parity_verified": True, "wrapper_sha256": client.wrapper_sha256(), "note": "made up for this test"})
        rows = [tpl.clean(i, EIGHTH_CLOSE - 900 * (7 - i)) for i in range(8)]
        tpl.shadow_record(self.feed_state, rows)
        for k, v in (("KALSHI_PROD_KEY_ID", DATA), ("KALSHI_PROD_PRIVATE_KEY_FILE", self.key_file[DATA]),
                     ("KALSHI_PROD_EXEC_KEY_ID", EXEC), ("KALSHI_PROD_EXEC_PRIVATE_KEY_FILE", self.key_file[EXEC])):
            monkeypatch.setenv(k, v)
        for v in ("KALSHI_PROD_PRIVATE_KEY_PEM", "KALSHI_PROD_PRIVATE_KEY_CREDENTIAL", "KALSHI_PROD_EXEC_PRIVATE_KEY_CREDENTIAL", "KT_EXEC_ENV_FILE"):
            monkeypatch.delenv(v, raising=False)
        self.stage_a_and_b()
        self.mark = len(self.venue.log)                                          # what the processes below ask starts here
        self.cash_at_mark = sum(self.venue.balances.values(), D(0))              # after Stage B's own order
        self.write_config()

    # ---- time and the stand-in ------------------------------------------------------------------------------
    def now_ms(self) -> int:
        return int(time.time() * 1000) + self.off

    def _serve(self, method, path, headers, body, conn_no):
        t0 = time.monotonic()
        try:
            return self._answer(method, path, headers, body, conn_no)
        finally:
            self.times.append(dict(at_ms=self.now_ms(), took_ms=round((time.monotonic() - t0) * 1000, 3), method=method, path=path.split("?")[0],
                                   key={DATA: "data", EXEC: "execution"}.get(headers.get("KALSHI-ACCESS-KEY") or headers.get("Kalshi-Access-Key")
                                                                             or {k.upper(): v for k, v in headers.items()}.get("KALSHI-ACCESS-KEY")),
                                   connection=conn_no))

    def _answer(self, method, path, headers, body, conn_no):
        h = {k.upper(): v for k, v in headers.items()}
        if not self.opened and self.now_ms() >= OPEN_S * 1000:                 # the market opens on the exchange's clock
            self.btc["status"] = "active"
            self.venue.asks[BTC], self.venue.bids[BTC] = list(self.open_asks), list(self.open_bids)
            self.opened = True
        for hook in self.hooks:
            hook(method, path, h)
        try:
            status, data = self.venue(method, host_of(headers), path, h, body or None)   # the host the request named
        except TimeoutError:                                                     # made, and its answer lost: closed unanswered
            return None
        return status, data, {}

    def stage_a_and_b(self):
        """`kt prod read-check --key data`, then `--key execution`, then Stage B (one IOC, unrelated market), with the
        engine's own code, credentials and signer, into the sender's own check ledger."""
        dc = kc.Credentials.from_environment("prod", role=keyscope.DATA)
        ec = kc.Credentials.from_environment("prod", role=keyscope.EXECUTION)
        clock = lambda: self.now_ms() / 1000  # noqa: E731
        data = kc.KalshiClient("prod", dc.account, dc.key_id, dc.signer(), subaccount=0, key_role=keyscope.DATA, transport=self.venue, clock=clock)
        ex = kc.KalshiClient("prod", ec.account, ec.key_id, ec.signer(), subaccount=0, key_role=keyscope.EXECUTION, data_key_id=dc.key_id,
                             transport=self.venue, clock=clock)
        api = kc.TwoKeyClient(data, ex)
        fees = FeeBook([FeeSchedule("KXHIGHNY", D("0.07"), "made up for this test", "2027-03-01", verified=True)], membership_confirmed=True)
        led = L.Ledger(os.path.join(self.sender_state, "prodcheck.db"), writer=True, clock=self.now_ms)
        try:
            for client_, role in ((api.data, "data"), (api, "execution")):
                r = prodread.read_check(client_, led, fees, account=client_.account, ticker=self.venue.ticker, sleep=lambda s: None)
                assert r["passed"], (role, [c for c in r["checks"] if not c["ok"]])
            stage_b_on(led, self.tmp)                     # `kt prodcheck on`: Stage B's switch recorded on for this record
            p = prodcheck.preview(api, led, fees, ticker=self.venue.ticker, side="yes", count="1", limit="0.15", account=api.account)
            r = prodcheck.execute(api, led, fees, run_id=p["run_id"], approval=p["approval_phrase"], account=api.account,
                                  stop_file=os.path.join(self.sender_state, "STOP"))
            assert r["fill_confirmed"] and prodcheck.stage_b_passed(led)
        finally:
            led.close()

    def write_config(self):
        self.cfg = str(self.tmp / "local.toml")
        with open(self.cfg, "w") as fh:
            fh.write(f"""state_dir = "{self.feed_state}"
state_must_exist = true
artifacts_dir = "{self.art}"
[account]
subaccount = 0
[production]
read_enabled = true
[prodcheck]
enabled = false
[pilot]
enabled = true
sender_state_dir = "{self.sender_state}"
socket = "{self.sock}"
publish_dir = "{self.published}"
[fee_schedule]
version = "e2e-made-up"
membership = "direct"
membership_confirmed = true
[[fees]]
series = "KXBTC15M"
taker_rate = "0.07"
multiplier = "1"
source = "made up for this offline test"
as_of = "2027-03-01"
verified = true
""")

    # ---- processes -----------------------------------------------------------------------------------------
    def env(self, *, keys: bool) -> dict:
        e = {k: v for k, v in os.environ.items() if not k.startswith(("KALSHI_", "KT_", "CREDENTIALS_DIRECTORY"))}
        e.update(KT_OFFLINE="1", KT_TEST_CLOCK_OFFSET_MS=str(self.off), PYTHONPATH=os.path.join(ROOT, "src"), PYTHONDONTWRITEBYTECODE="1")
        if keys:                                                                  # the sender's settings: both keys, the stand-in
            e.update(KALSHI_PROD_KEY_ID=DATA, KALSHI_PROD_PRIVATE_KEY_FILE=self.key_file[DATA], KALSHI_PROD_EXEC_KEY_ID=EXEC,
                     KALSHI_PROD_EXEC_PRIVATE_KEY_FILE=self.key_file[EXEC], KT_TEST_VENUE=f"127.0.0.1:{self.server.port}",
                     KT_TEST_VENUE_CA=self.tls["ca"])
        return e

    def feed_owner(self, plan: dict | None = None, *, cov: dict | None = None, name: str = "feed") -> dict:
        """Start the feed owner's process; returns its spec (its result file is `spec["result"]`)."""
        spec = dict(plan=plan or {}, open_ms=OPEN_S * 1000, close_ms=CLOSE_S * 1000, model_pin=PIN, coverage=cov or coverage(), history=HISTORY,
                    feed_state=self.feed_state, published=self.published, socket=self.sock, result=str(self.tmp / f"{name}.result.json"))
        path = str(self.tmp / f"{name}.spec.json")
        write_json(path, spec)
        out = open(str(self.tmp / f"{name}.log"), "w")
        p = subprocess.Popen([sys.executable, "-B", DRIVER, path], env=self.env(keys=False), stdout=out, stderr=subprocess.STDOUT, cwd=str(self.tmp))
        self.procs.append(p)
        spec["proc"], spec["log"] = p, out.name
        wait_for(lambda: os.path.exists(spec["result"] + ".ready") or p.poll() is not None, 30, "the feed owner's first evidence")
        assert p.poll() is None, read(out.name)
        return spec

    def kt(self, *args, timeout=90) -> subprocess.CompletedProcess:
        return subprocess.run([sys.executable, "-B", "-m", "kalshi_trading.cli", "--config", self.cfg, *args], env=self.env(keys=True),
                              capture_output=True, text=True, timeout=timeout, cwd=str(self.tmp))

    def kt_tty(self, *args, timeout=90) -> subprocess.CompletedProcess:
        """`kt` on a terminal of its own (a new pseudo-terminal, made its controlling terminal), as the owner runs `pilot
        preview`: it shows its phrase there only. All the terminal showed is both `stdout` and `stderr` of the result.
        Started by subprocess (fork and exec in C: no Python runs in a forked copy of this threaded process); the first
        program takes the terminal (TIOCSCTTY, as tests/test_owner_terminal.py does) and execs `kt`."""
        argv = [sys.executable, "-B", "-c", CTTY, "-B", "-m", "kalshi_trading.cli", "--config", self.cfg, *args]
        master, slave = os.openpty()
        try:
            p = subprocess.Popen(argv, stdin=slave, stdout=slave, stderr=slave, env=self.env(keys=True), cwd=str(self.tmp),
                                 start_new_session=True, close_fds=True)
        finally:
            os.close(slave)
        shown, deadline = bytearray(), time.monotonic() + timeout
        try:
            while time.monotonic() < deadline:
                r, _, _ = select.select([master], [], [], 0.2)
                if not r:
                    continue
                try:
                    b = os.read(master, 65536)
                except OSError:                                                   # EIO: every copy of the terminal's other end is closed
                    b = b""
                if not b:
                    break
                shown.extend(b)
            else:
                p.kill()
            code = p.wait(timeout=30)
        finally:
            os.close(master)
        text = shown.decode("utf-8", "replace").replace("\r\n", "\n")
        return subprocess.CompletedProcess(argv, code, text, text)

    def preview(self, ticker=BTC) -> dict:
        """The preview on its terminal: its JSON, which holds no phrase, and the phrase it shows there only."""
        r = self.kt_tty("pilot", "preview", "--ticker", ticker)
        assert r.returncode == 0, r.stdout
        doc, _ = json.JSONDecoder().raw_decode(r.stdout[r.stdout.index("{"):])
        assert "approval_phrase" not in doc and "preview_hash" not in doc
        shown = re.findall(r"^    (ARM pilot-[0-9a-f]{16} [0-9a-f]{16})$", r.stdout, re.M)
        assert len(shown) == 1 and shown[0].split()[1] == doc["run_id"], r.stdout
        return dict(doc, approval_phrase=shown[0])

    def approval(self, phrase: str, name="approval") -> str:
        """What `sudo kt-pilot-start <run>` writes for the sender: the phrase, in a file of the sender's user alone."""
        path = str(self.tmp / name)
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as fh:
            fh.write(phrase + "\n")
        return path

    def sender(self, run_id: str, phrase: str, *, name="sender") -> subprocess.Popen:
        out = open(str(self.tmp / f"{name}.log"), "w")
        p = subprocess.Popen([sys.executable, "-B", "-m", "kalshi_trading.cli", "--config", self.cfg, "pilot", "run", "--run-id", run_id,
                              "--approval-file", self.approval(phrase, f"{name}.approval")], env=self.env(keys=True), stdout=out,
                             stderr=subprocess.STDOUT, cwd=str(self.tmp))
        p.log = out.name
        self.procs.append(p)
        return p

    def close(self):
        for p in self.procs:
            if p.poll() is None:
                p.kill()
                p.wait(10)
        self.server.close()

    # ---- what happened -------------------------------------------------------------------------------------
    def asked(self, since=None) -> list[tuple]:
        """(key, method, path) of every request the processes made, in order; the order's body kept apart."""
        who = {DATA: "data", EXEC: "execution"}
        return [(who.get(kid, kid), m, p) for kid, m, p, _q, _b, _s in self.venue.log[self.mark if since is None else since:]]

    def posts(self) -> list[tuple]:
        return [(kid, b, s) for kid, m, p, _q, b, s in self.venue.log[self.mark:] if m == "POST"]

    def spent(self) -> D:
        """What the pilot's orders cost at the stand-in: its own balance, not anything the sender wrote down."""
        return self.cash_at_mark - sum(self.venue.balances.values(), D(0))

    def venue_fills(self) -> list[dict]:
        """The stand-in's fills on the pilot's market, whether or not a read lists them yet."""
        return [f for f in self.venue.fills if f["ticker"] == BTC]

    def ledger(self) -> L.Ledger:
        return L.Ledger(os.path.join(self.sender_state, "pilot.db"), readonly=True)

    def journal(self, kind: str) -> list[dict]:
        led = self.ledger()
        try:
            return [json.loads(r["body"]) for r in led.db.execute("SELECT body FROM journal WHERE kind=? ORDER BY id", (kind,))]
        finally:
            led.close()


def iso(s: int) -> str:
    return datetime.fromtimestamp(s, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def write_json(path, obj):
    with open(path, "w") as fh:
        json.dump(obj, fh)


def read(path) -> str:
    with open(path) as fh:
        return fh.read()


def wait_for(cond, within_s, what):
    end = time.monotonic() + within_s
    while time.monotonic() < end:
        if cond():
            return
        time.sleep(0.05)
    raise AssertionError(f"timed out waiting for {what}")


def ended(p: subprocess.Popen, within_s=60) -> str:
    try:
        p.wait(within_s)
    except subprocess.TimeoutExpired:
        p.kill()
        raise AssertionError("the sender did not end:\n" + read(p.log)) from None
    return read(p.log)


def result(spec: dict, within_s=60) -> dict:
    spec["proc"].wait(within_s)
    with open(spec["result"]) as fh:
        return json.load(fh)


# ------------------------------------------------------------------------------------------ the path that works
def test_one_fresh_instruction_is_sent_once_by_the_sender_itself_over_tls_and_reconciled(rig):
    """The clock is real: an instruction this machine is too slow for is refused, and a fresh one follows two seconds later
    (`until_sent`). `n` is how many were given; all but the last were late, sent nothing and charged nothing."""
    feed = rig.feed_owner({"orders": [{"at": 1, "until_sent": 5}]})
    p = rig.preview()
    assert p["run_id"].startswith("pilot-") and p["approval_phrase"].startswith(f"ARM {p['run_id']} ")
    assert p["isolated_sender"]["decides"] is False and p["isolated_sender"]["signs_for_others"] is False
    assert rig.posts() == []                                                      # the preview sends nothing
    s = rig.sender(p["run_id"], p["approval_phrase"])
    log = ended(s)
    got = result(feed)
    assert s.returncode == 0, log
    assert got["accepted"] and got["error"] is None
    # exactly one order, signed by the execution key, the exact payload, from the one fresh instruction
    posts = rig.posts()
    assert len(posts) == 1, log
    kid, body, status = posts[0]
    assert kid == EXEC and status == 201
    assert body["ticker"] == BTC and body["side"] == "bid" and body["time_in_force"] == "immediate_or_cancel"
    assert D(body["count"]) == 1 and D(body["price"]) == D("0.55") and "post_only" not in body and "expiration_ts" not in body
    outcome = [m for m in got["got"] if m["type"] == "outcome"]
    n = late_then_sent(rig, got, outcome)
    assert outcome[-1]["timing"]["received_after_ms"] < 300 and "signature" not in json.dumps(outcome)
    # which key signed what: the data key every read; the execution key its own balance proof and the one order
    asked = rig.asked()
    by_exec = [(m, path) for who, m, path in asked if who == "execution"]
    assert by_exec == [("GET", "/portfolio/balance")] * (2 + n) + [("POST", "/portfolio/events/orders")], by_exec   # preview, arm, each first order's proof
    assert {who for who, _m, _p in asked} == {"data", "execution"}
    assert all(m == "GET" for who, m, _p in asked if who == "data")
    assert any(path == "/portfolio/fills" for who, m, path in asked if who == "data")   # reconciled read-only, by the data key
    # Every balance request names what it asks. The execution key its own subaccount; the data key the pilot's market's own
    # exchange shard, at the preview and again before the hand-over, never at a decision. At the venue no two came within
    # its limit of one a second.
    own, there = (EXEC, {"subaccount": "0"}), (DATA, {"subaccount": "0", "exchange_index": "2"})
    assert [(kid, q) for kid, _m, path, q, *_ in rig.venue.log[rig.mark:] if path == "/portfolio/balance"] == [own, there] + [there, own] + [own] * n
    at = [t["at_ms"] for t in rig.times if t["path"].endswith("/portfolio/balance")]
    assert len(at) == 4 + n and min(b - a for a, b in zip(at, at[1:])) >= 1000, at
    # Stage B's proof checked against the venue's records twice, at the preview and at the arm, by the data key alone
    assert [(who, path) for who, m, path in asked if path.startswith("/historical/")] == [
        ("data", "/historical/orders"), ("data", "/historical/fills")] * 2, asked
    assert sum(1 for who, m, path in asked if who == "data" and path == "/portfolio/settlements") >= 2
    # the sender's own ledger: one filled intent, charged at the actual cost; reconciled; stopped for good
    led = rig.ledger()
    try:
        rows = led.intents()
        assert [(r["status"], D(r["filled_count"] or 0), D(r["charged"] or 0) > 0) for r in rows] == [(L.UNSENT, D(0), False)] * (n - 1) + [(L.FILLED, D(1), True)]
        assert led.unresolved() == [] and led.get_meta("pilot_stopped")
    finally:
        led.close()
    assert '"reconciled": true' in log and "It is stopped for good; nothing is armed" in log
    # a second start of the same run: refused before anything is asked
    n = len(rig.venue.log)
    again = rig.kt("pilot", "run", "--run-id", p["run_id"], "--approval-file", rig.approval(p["approval_phrase"], "again"))
    assert again.returncode != 0 and "already been used" in again.stderr and len(rig.venue.log) == n


# ------------------------------------------------------------------------------------------ refused before anything is armed
def test_shadow_only_authority_and_a_plausible_paper_signal_reach_no_exchange(rig):
    """The feed owner holds the shadow run's authority only, and no key. With no sender armed, its plausible signal
    has nowhere to go; the sender refuses the shadow run's id, and a phrase that is not this preview's."""
    feed = rig.feed_owner({"orders": [{"at": 1}]}, name="lonely")
    with open(f"/proc/{feed['proc'].pid}/environ", "rb") as fh:
        environ = fh.read().split(b"\0")
    assert not [v for v in environ if v.startswith((b"KALSHI_", b"KT_TEST_VENUE", b"CREDENTIALS_DIRECTORY"))]   # no key, no venue
    bad = rig.kt("pilot", "run", "--run-id", "shadow-x", "--approval-file", rig.approval("SHADOW shadow-x 0000", "shadow"))
    assert bad.returncode != 0 and ("no preview" in bad.stderr or "unknown pilot run id" in bad.stderr), bad.stderr
    p = rig.preview()
    n = len(rig.venue.log)
    wrong = rig.kt("pilot", "run", "--run-id", p["run_id"], "--approval-file", rig.approval(f"SHADOW {p['run_id']} 0000", "wrong"))
    assert wrong.returncode != 0 and "does not match this exact preview" in wrong.stderr, wrong.stderr
    assert len(rig.venue.log) == n and not os.path.exists(rig.sock)               # refused before connecting or listening
    open(feed["result"] + ".quit", "w").close()
    got = result(feed)
    assert got["error"] == "no sender to connect to" and got["orders"] == []
    assert rig.posts() == [] and not [a for a in rig.asked() if a[0] == "execution" and a[1] == "POST"]


def test_a_look_back_one_millisecond_short_refuses_the_preview_and_a_feed_restart_refuses_the_arm(rig):
    need = lookback.needed_from_ms("kalshi", OPEN_S)
    assert need == (OPEN_S - 3600) * 1000 - 5001                                 # 23:14:54.999 UTC: the index's hour and its boundary sample
    feed = rig.feed_owner(cov=coverage(kalshi=need + 1), name="short")
    r = rig.kt("pilot", "preview", "--ticker", BTC)
    assert r.returncode != 0 and "input coverage: the index" in r.stderr and "0.001 s short" in r.stderr, r.stderr
    feed["proc"].kill()
    feed = rig.feed_owner(cov=coverage(kalshi=need), name="exact")              # received unbroken from exactly then: covered
    p = rig.preview()
    feed["proc"].kill()                                                          # the feed owner restarts: its coverage starts again
    restart_ms = rig.now_ms()
    rig.feed_owner(cov={s: restart_ms for s in lookback.REQUIRED}, name="restarted")
    n = len(rig.venue.log)
    run = rig.kt("pilot", "run", "--run-id", p["run_id"], "--approval-file", rig.approval(p["approval_phrase"]))
    assert run.returncode != 0 and "input coverage: the index" in run.stderr, run.stderr
    assert len(rig.venue.log) == n and rig.posts() == [] and not os.path.exists(rig.sock)   # nothing asked, nothing listened


def test_a_market_the_5_pm_policy_excludes_is_refused_by_its_name_before_anything_is_asked(rig):
    rig.feed_owner(name="feed")
    r = rig.kt("pilot", "preview", "--ticker", EXCLUDED)
    assert r.returncode != 0 and pilot.FIVE_PM_REFUSAL[:40] in r.stderr, r.stderr
    assert rig.asked() == []                                                     # not even the market was asked for


# ------------------------------------------------------------------------------------------ refused after the arm
def armed(rig, plan, *, hooks=()):
    feed = rig.feed_owner(plan)
    p = rig.preview()
    rig.hooks.extend(hooks)
    s = rig.sender(p["run_id"], p["approval_phrase"])
    log = ended(s)
    return p, s, log, result(feed)


def test_a_forged_session_token_ends_the_pilot_and_reaches_nothing(rig):
    p, s, log, got = armed(rig, {"orders": [{"at": 1, "forge": "token"}], "until_stopped": True})
    assert rig.posts() == [], log
    assert any(j["why"] == "an instruction with another session token" for j in rig.journal("instruction_refused")), log
    assert any(m["type"] == "stopped" for m in got["got"])


def late_then_sent(rig, got, outcomes) -> int:
    """How many fresh instructions it took until one was sent: that one filled, and each before it was too late for its
    deadline on this machine, was never sent, and says so in the ledger and to the feed owner."""
    late, sent = outcomes[:-1], outcomes[-1]
    assert sent["status"] == "FILLED", (outcomes, rig.journal("handoff"))
    assert all(o["status"] in ("UNSENT", "BLOCKED") and o["reason"].startswith(("handoff_late", "late_at_the_sender")) for o in late), late
    at = [o["decision_ts"] for o in outcomes]
    assert at == sorted(set(at)) and at[0] == (OPEN_S + 1) * 1000 and at == [m["decision_ts"] for m in got["orders"]][:len(at)]
    assert [h["result"] for h in rig.journal("handoff")][-1:] == ["handed_over"]
    return len(outcomes)


def slowed_first_proof(rig):
    """(hook, state): the exchange answers the first order's key proof 400 ms late, so its checks end past its deadline."""
    state = {"slowed": False}

    def hook(method, path, h):
        if rig.opened and not state["slowed"] and h.get("KALSHI-ACCESS-KEY") == EXEC and path.startswith("/trade-api/v2/portfolio/balance"):
            state["slowed"] = True
            time.sleep(0.4)
    return hook, state


@pytest.mark.parametrize("first", ["at_this_machine_s_speed", "too_late"])
def test_a_replayed_instruction_is_refused_and_nothing_is_sent_twice(rig, first):
    """What is repeated is the instruction that was SENT. One that this machine was too slow for (in the second case the
    first of them, on purpose) was refused unsent, and a fresh one took its place."""
    hook, state = slowed_first_proof(rig)
    p, s, log, got = armed(rig, {"orders": [{"at": 1, "until_sent": 5}, {"at": 2, "repeat_of": 1}], "outcomes": 2}, hooks=[hook] if first == "too_late" else [])
    outcomes = [m for m in got["got"] if m["type"] == "outcome"]
    n = late_then_sent(rig, got, outcomes[:-1])
    assert state["slowed"] is (first == "too_late") and (n > 1 or first != "too_late"), outcomes
    assert len(rig.posts()) == 1, (log, outcomes)
    assert len(got["orders"]) == n + 1 and got["orders"][-1] == got["orders"][-2]    # the repeat: the very instruction that was sent
    assert outcomes[-1]["reason"].startswith("instruction_refused") and outcomes[-1]["decision_ts"] == outcomes[-2]["decision_ts"], outcomes
    assert any("not later than the last instruction" in j["why"] for j in rig.journal("instruction_refused")), log


def test_stop_set_while_the_first_order_s_checks_run_leaves_it_unsent_and_the_ledger_consistent(rig):
    def stop_at_the_proof(method, path, h):
        if rig.opened and h.get("KALSHI-ACCESS-KEY") == EXEC and path.startswith("/trade-api/v2/portfolio/balance"):
            open(os.path.join(rig.feed_state, "STOP"), "a").close()             # the feed owner's STOP, set during the order's checks
    p, s, log, got = armed(rig, {"orders": [{"at": 1}], "until_stopped": True}, hooks=[stop_at_the_proof])
    assert rig.posts() == [], log
    outcome = [m for m in got["got"] if m["type"] == "outcome"]
    assert [(o["status"], o["reason"].split(":")[0]) for o in outcome] == [("UNSENT", "handoff_stop")]
    assert [m["why"] for m in got["got"] if m["type"] == "stopped"] == ["the STOP switch was set"]
    led = rig.ledger()
    try:
        (row,) = led.intents()
        assert row["status"] == "UNSENT" and D(row["charged"]) == 0 and D(row["filled_count"]) == 0     # reserved, then released: unsent
        assert led.unresolved() == [] and led.halted() is None and led.get_meta("pilot_stopped") == "stop_switch"
    finally:
        led.close()
    (h,) = rig.journal("handoff")
    assert h["result"] == "refused_stop" and h["outcome"] == "unsent"


def test_a_brief_feed_break_after_the_hand_over_ends_the_pilot_at_once_and_no_later_instruction_is_acted_on(rig):
    p, s, log, got = armed(rig, {"break_at": [1], "orders": [{"at": 3}], "until_stopped": True})
    assert rig.posts() == [] and s.returncode == 0, log
    (why,) = [m["why"] for m in got["got"] if m["type"] == "stopped"]
    assert why == f"feed: the feed owner reported the feed not healthy at {OPEN_S + 1}: a break inside the market's life", why
    assert [m for m in got["got"] if m["type"] == "outcome"] == []                 # the later instruction never reached the engine
    led = rig.ledger()
    try:
        assert led.intents() == [] and led.get_meta("pilot_stopped")
    finally:
        led.close()


def test_a_first_order_whose_checks_end_past_its_deadline_is_never_sent_and_a_later_fresh_one_is(rig):
    slow_proof, state = slowed_first_proof(rig)
    p, s, log, got = armed(rig, {"orders": [{"at": 1}, {"at": 3, "until_sent": 5}], "outcomes": 2}, hooks=[slow_proof])
    assert state["slowed"], log
    outcomes = [o for o in got["got"] if o["type"] == "outcome"]
    first = outcomes[0]
    assert first["status"] == "UNSENT" and first["reason"].startswith("handoff_late: refused at the handoff: late: handed over "), first
    late_then_sent(rig, got, outcomes)
    posts = rig.posts()
    assert len(posts) == 1 and posts[0][0] == EXEC, log                         # the later, fresh one only
    late, *_, sent = rig.journal("handoff")
    assert late["result"] == "refused_late" and late["handoff_after_ms"] > 300 and late["outcome"] == "unsent"
    assert sent["result"] == "handed_over" and sent["handoff_after_ms"] <= 300
    proofs = [j for j in rig.journal("key_binding_proven") if j.get("moment") == "first_order"]
    assert len(proofs) >= 1                                                      # the later order was proven in full again


def test_a_lost_acknowledgment_is_one_submission_never_resent_and_settled_only_by_the_owner_s_recovery(rig):
    rig.venue.lose_ack_after_create = True
    p, s, log, got = armed(rig, {"orders": [{"at": 1}, {"at": 2}, {"at": 3}], "until_stopped": True, "wait_s": 15})
    posts = rig.posts()
    assert len(posts) == 1 and posts[0][2] == "lost", log                       # one submission; its answer never came
    outcome = [m for m in got["got"] if m["type"] == "outcome"]
    # Told UNKNOWN, and nothing after it is acted on. Before it, on a slow machine, an instruction may be refused unsent
    # (its handoff past the 300 ms deadline: UNSENT) or blocked: never sent either way (one CI run saw UNSENT, BLOCKED).
    statuses = [o["status"] for o in outcome]
    assert statuses[-1:] == ["UNKNOWN"] and set(statuses[:-1]) <= {"UNSENT", "BLOCKED"}, outcome
    assert [m["why"] for m in got["got"] if m["type"] == "stopped"] == ["the pilot stopped (fault)"]
    led = rig.ledger()
    try:
        sent = [r for r in led.intents() if r["status"] != L.UNSENT]
        assert all(D(r["charged"] or 0) == 0 for r in led.intents() if r["status"] == L.UNSENT)   # proven unsent: nothing charged
        (row,) = sent
        assert row["status"] == L.UNKNOWN and row["order_id"] is None and D(row["charged"]) == D(row["reserved"])    # the sender's end settled nothing
        assert led.fills() == [] and "ambiguous submit" in led.halted() and "never resend" in led.halted()
    finally:
        led.close()
    assert "STATUS: NOT RECONCILED" in log and "1 order(s) without a proven outcome" in log
    set_both_stops(rig)
    n = len(rig.venue.log)
    text, code = recover(rig)                                                    # found read-only by its client order id, by the data key
    assert code == 3 and "status UNKNOWN -> FILLED" in text, text
    text, code = recover(rig, "--apply", "--plan", plan_code(text), "--by", "The Owner")
    assert code == 0, text
    led = rig.ledger()
    try:
        (row,) = sent_rows(led)
        assert row["status"] == L.FILLED and row["order_id"] == "ord-2" and led.unresolved() == [] and "never resend" in led.halted()
    finally:
        led.close()
    assert {(kid, meth) for kid, meth, *_ in rig.venue.log[n:]} == {(DATA, "GET")} and len(rig.posts()) == 1


# ------------------------------------------------------------------- both sides, partial fills, reads behind the order
# The same path as above (the feed owner's process, the isolated sender, TLS, two keys, the sender's own ledger), with
# the stand-in's book and its reads varied. Three instructions a test, one a second: on a slow machine one may reach
# the sender past its 300 ms and is then never sent (UNSENT), so each test speaks of the orders that WERE sent.
NOT_SENT = ("UNSENT", "BLOCKED")


def outcomes(got) -> list[dict]:
    return [m for m in got["got"] if m["type"] == "outcome"]


def sent_rows(led) -> list:
    return [r for r in led.intents() if r["status"] != L.UNSENT]


def one_order_a_second_and_nothing_twice(rig, got, led):
    """Every order the stand-in received is one contract, immediate-or-cancel, under an id of its own, for a decision
    second of its own; the sender's ledger holds exactly those; every fill the stand-in made is in the ledger once."""
    posts = rig.posts()
    assert all(kid == EXEC for kid, _b, _s in posts)
    bodies = [b for _k, b, _s in posts]
    assert all(D(b["count"]) == 1 and b["time_in_force"] == "immediate_or_cancel" and "post_only" not in b for b in bodies)
    assert len({b["client_order_id"] for b in bodies}) == len(bodies)
    rows = sent_rows(led)
    assert sorted(r["client_order_id"] for r in rows) == sorted(b["client_order_id"] for b in bodies)
    assert len({r["decision_ts"] for r in rows}) == len(rows)
    assert len([o for o in outcomes(got) if o["status"] not in NOT_SENT]) == len(bodies)
    mine = [f["fill_id"] for f in led.fills()]
    assert sorted(mine) == sorted(f["fill_id"] for f in rig.venue_fills()) and len(set(mine)) == len(mine)
    return bodies, rows


def test_a_no_buy_is_one_ask_at_the_complement_and_is_charged_the_no_price_the_venue_s_records_show(rig):
    rig.open_asks, rig.open_bids = [], [(D("0.48"), D("10"))]                   # a YES bid of 0.48: NO is offered at 0.52
    p, s, log, got = armed(rig, {"orders": [{"at": k, "side": "no"} for k in (1, 2, 3)], "outcomes": 3})
    assert s.returncode == 0, log
    led = rig.ledger()
    try:
        bodies, rows = one_order_a_second_and_nothing_twice(rig, got, led)
        assert bodies, log
        assert all((b["ticker"], b["side"], D(b["price"])) == (BTC, "ask", D("0.45")) for b in bodies)   # a NO limit of 0.55 is a YES ask of 0.45
        for r in rows:
            assert (r["status"], r["side"], r["book_side"]) == (L.FILLED, "no", "ask")
            assert (D(r["filled_count"]), D(r["actual_cost"]), D(r["actual_fee"]), D(r["charged"])) == (D(1), D("0.52"), D("0.02"), D("0.54"))
            assert D(r["charged"]) <= D(r["reserved"])
        assert all((f["side"], D(f["price"])) == ("no", D("0.52")) for f in led.fills())                 # the NO price paid, never the YES price
        assert sum(D(r["charged"]) for r in rows) == rig.spent() == D("0.54") * len(rows)                 # what the venue's balance lost
        assert led.unresolved() == [] and not led.halted()
    finally:
        led.close()
    for o in [o for o in outcomes(got) if o["status"] not in NOT_SENT]:
        assert (o["status"], D(o["filled"]), D(o["avg_price"]), D(o["fee"])) == ("FILLED", D(1), D("0.52"), D("0.02"))
    held = sum(D(f["count_fp"]) * (1 if f["outcome_side"] == "yes" else -1) for f in rig.venue_fills())
    assert held == -len(rows)                                                    # NO held at the venue: a negative YES position
    assert '"reconciled": true' in log
    assert all(m == "GET" for who, m, _p in rig.asked() if who == "data")


@pytest.mark.parametrize("side,reads_as", [("yes", "canceled"), ("no", "executed")])
def test_a_partial_ioc_fill_is_charged_for_what_filled_and_the_rest_is_cancelled_not_sent_again(rig, side, reads_as):
    """0.60 of a contract is on offer inside the limit, at two prices. The first order sent takes it (two fills) and
    its rest is cancelled by the exchange: the sender charges what filled, at the prices and fees of the venue's own
    records, and releases the rest of the reservation. What a partly filled order reads as afterwards is not
    documented: both readings are run. Later orders are new decisions with ids of their own; they find nothing."""
    levels = [(D("0.50"), D("0.30")), (D("0.52"), D("0.30"))] if side == "yes" else [(D("0.50"), D("0.30")), (D("0.48"), D("0.30"))]
    rig.open_asks, rig.open_bids = (levels, []) if side == "yes" else ([], levels)
    rig.venue.consume_depth, rig.venue.fee_step, rig.venue.partial_status = True, D("0.0001"), reads_as
    p, s, log, got = armed(rig, {"orders": [{"at": k, "side": side} for k in (1, 2, 3)], "outcomes": 3})
    assert s.returncode == 0, log
    led = rig.ledger()
    try:
        bodies, rows = one_order_a_second_and_nothing_twice(rig, got, led)
        assert bodies, log
        assert [r["status"] for r in rows] == [L.PARTIAL] + [L.ZERO_FILL] * (len(rows) - 1)
        first = rows[0]
        assert (D(first["filled_count"]), D(first["actual_cost"]), D(first["actual_fee"])) == (D("0.60"), D("0.306"), D("0.0106"))
        assert D(first["charged"]) == D("0.3166") < D(first["reserved"])           # the unfilled part's reservation is released
        fills = [dict(f) for f in led.fills()]
        assert sorted((D(f["count"]), D(f["price"])) for f in fills) == [(D("0.30"), D("0.50")), (D("0.30"), D("0.52"))]
        assert {f["side"] for f in fills} == {side} and {f["order_id"] for f in fills} == {first["order_id"]}
        assert all(D(r["charged"]) == 0 for r in rows[1:])                         # a zero fill costs nothing
        assert sum(D(r["charged"]) for r in rows) == rig.spent() == D("0.3166")
        assert led.unresolved() == [] and not led.halted()
    finally:
        led.close()
    told = [o for o in outcomes(got) if o["status"] not in NOT_SENT]
    assert (told[0]["status"], D(told[0]["filled"]), D(told[0]["avg_price"]), D(told[0]["fee"])) == ("PARTIAL", D("0.60"), D("0.51"), D("0.0106"))
    at_venue = [o for o in rig.venue.orders if o["ticker"] == BTC]
    assert [o["status"] for o in at_venue] == [reads_as] + ["canceled"] * (len(at_venue) - 1)
    assert not [o for o in at_venue if o["status"] == "resting"] and '"reconciled": true' in log


def test_a_fill_the_first_reads_do_not_show_is_never_a_zero_fill_and_the_sender_s_end_leaves_it_open(rig):
    """The order fills, and its own answer says so. The three reads that follow it are behind: they show it terminal
    with nothing filled and list no fill. Nothing is concluded from them: the order stays acknowledged with its whole
    reservation, the pilot stops (fault), no later instruction is acted on. The next read would show the fill, and the
    sender's end does not settle it with that either: what became of it is for the owner's recovery to show and write."""
    rig.venue.lag_new_orders = {"order_stale": 3, "fills_hidden": 3}
    p, s, log, got = armed(rig, {"orders": [{"at": 1}, {"at": 2}, {"at": 3}], "until_stopped": True, "wait_s": 25})
    posts = rig.posts()
    assert len(posts) == 1 and posts[0][2] == 201, log
    statuses = [o["status"] for o in outcomes(got)]
    assert [x for x in statuses if x not in NOT_SENT] == ["ACKED"], statuses        # told unresolved; never ZERO_FILL
    told = next(o for o in outcomes(got) if o["status"] == "ACKED")
    assert D(told["filled"]) == 0 and told["avg_price"] is None                    # no figure was reported for it
    assert [m["why"] for m in got["got"] if m["type"] == "stopped"] == ["the pilot stopped (fault)"]
    led = rig.ledger()
    try:
        (row,) = sent_rows(led)
        assert row["client_order_id"] == posts[0][1]["client_order_id"]
        assert (row["status"], D(row["charged"])) == (L.ACKED, D(row["reserved"])) and led.fills() == []
        assert led.acknowledged_fill(row["intent_id"]) == 1                        # what the exchange's own answer said is kept beside it
        assert "acknowledged but not reconciled" in led.halted()                   # the halt stays for the owner
        assert [r["intent_id"] for r in led.unresolved()] == [row["intent_id"]] and rig.spent() == D("0.52")
    finally:
        led.close()
    behind = rig.journal("records_behind_the_acknowledgment")
    assert len(behind) == 3 and {(b["acknowledged"], b["recorded"]) for b in behind} == {("1.00", "0")}
    lookups = [(who, path) for who, m, path in rig.asked() if m == "GET" and path.startswith(("/portfolio/orders", "/portfolio/fills"))]
    assert lookups and all(who == "data" for who, _ in lookups)
    assert "STATUS: NOT RECONCILED" in log
    set_both_stops(rig)
    text, code = recover(rig)
    assert code == 3 and "status ACKED -> FILLED" in text and "filled 0 -> 1" in text, text


def recover(rig, *args, wait=True):
    """`kt pilot recover` as `sudo kt-exec-run` starts it: a new process, given the data key's settings alone."""
    env = {k: v for k, v in rig.env(keys=True).items() if "_EXEC_" not in k}
    p = subprocess.Popen([sys.executable, "-B", "-m", "kalshi_trading.cli", "--config", rig.cfg, "pilot", "recover", *args], env=env,
                         stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, cwd=str(rig.tmp))
    rig.procs.append(p)
    return (p.communicate(timeout=60)[0], p.returncode) if wait else p


def plan_code(text: str) -> str:
    [code] = re.findall(r"^  sudo kt-exec-run pilot recover --apply --plan ([0-9a-f]{12}) --by \"YOUR NAME\"$", text, re.M)
    return code


def everything_else(rig) -> dict:
    """Every file of the sender's folder but the pilot's ledger, as bytes: Stage B's record and witness, the pilot's own
    record and report, the STOP switch."""
    out = {}
    for d, _sub, names in os.walk(rig.sender_state):
        for f in names:
            if not f.startswith("pilot.db") and not f.endswith("-shm"):
                with open(os.path.join(d, f), "rb") as fh:
                    out[os.path.join(d, f)] = fh.read()
    return out


def stated(rig, row, filled: str, *more, say=None) -> subprocess.CompletedProcess:
    """`kt resolve-unknown`: Kalshi's written statement about this order, made up here."""
    at = datetime.fromtimestamp(rig.now_ms() / 1000, timezone.utc).isoformat()
    return rig.kt("resolve-unknown", "--db", os.path.join(rig.sender_state, "pilot.db"), "--intent", row["intent_id"], "--key", "execution",
                  "--filled", filled, "--answered-at", at if say is None else say[0], "--statement",
                  f"Kalshi support, made-up ticket 4711, on order {row['client_order_id']}: {filled} contracts of it were filled." if say is None else say[1],
                  *more)


def set_both_stops(rig) -> None:
    for d in (rig.feed_state, rig.sender_state):
        open(os.path.join(d, "STOP"), "w").close()


def test_a_fill_no_read_shows_by_the_sender_s_end_stays_unresolved_until_a_new_process_settles_it_from_the_records(rig):
    """As above, and the reads are still behind when the sender ends. The order is left acknowledged, its whole
    reservation charged against the pilot's budget, the ledger halted; the report says it is not reconciled. The run
    cannot be started again, and no statement stands above the exchange's own answer, which is on record.
    Later, with both STOP switches set, `kt pilot recover` (a new process, the data key alone) shows what became of it,
    and its separate apply settles it once, however many are started."""
    rig.venue.lag_new_orders = {"order_stale": True, "fills_hidden": True}
    p, s, log, got = armed(rig, {"orders": [{"at": 1}, {"at": 2}, {"at": 3}], "until_stopped": True, "wait_s": 25})
    assert len(rig.posts()) == 1, log
    assert [x for x in (o["status"] for o in outcomes(got)) if x not in NOT_SENT] == ["ACKED"]
    led = rig.ledger()
    try:
        (row,) = sent_rows(led)
        assert row["status"] == L.ACKED and D(row["charged"]) == D(row["reserved"]) > 0      # held whole; no zero fill concluded
        assert led.fills() == [] and [r["intent_id"] for r in led.unresolved()] == [row["intent_id"]]
        assert led.halted() and led.get_meta("pilot_stopped")
        assert led.charged(f"pilot:{p['run_id']}") == D(row["reserved"]) == led.charged(f"market:{BTC}")   # counted against both caps
    finally:
        led.close()
    assert rig.spent() == D("0.52") and len(rig.venue_fills()) == 1                # it did fill at the venue
    assert "STATUS: NOT RECONCILED" in log and '"reconciled": false' in log
    n = len(rig.venue.log)
    again = rig.kt("pilot", "run", "--run-id", p["run_id"], "--approval-file", rig.approval(p["approval_phrase"], "again"))
    assert again.returncode != 0 and "already been used" in again.stderr and len(rig.venue.log) == n
    zero = stated(rig, row, "0")
    assert zero.returncode == 2 and "own answer to this order is on record (1.00 filled): no statement stands above it" in zero.stdout + zero.stderr
    led = rig.ledger()
    try:
        (row,) = sent_rows(led)
        assert row["status"] == L.ACKED and D(row["charged"]) == D(row["reserved"])
    finally:
        led.close()
    assert not [a for a in rig.venue.log[n:] if a[1] == "POST"]
    # ---- the recovery
    set_both_stops(rig)
    others, m = everything_else(rig), len(rig.venue.log)
    text, code = recover(rig)
    assert code == 3 and "RESULT: STILL OPEN" in text and "its own answer reported 1.00 filled, and the exchange's records show 0" in text, text   # still behind
    rig.venue.caught_up()
    text, code = recover(rig)
    assert code == 3 and "status ACKED -> FILLED" in text and "filled 0 -> 1" in text and "net P&L NOT STATED: 1 order(s) unresolved" in text, text
    led = rig.ledger()
    try:
        assert sent_rows(led)[0]["status"] == L.ACKED and led.fills() == []         # an inspection changes nothing
    finally:
        led.close()
    three = [recover(rig, "--apply", "--plan", plan_code(text), "--by", "The Owner", wait=False) for _ in range(3)]
    said = {p.pid: p.communicate(timeout=60)[0] for p in three}
    assert sorted(p.returncode for p in three) == [0, 2, 2], said                    # one applied it; the others changed nothing
    led = rig.ledger()
    try:
        (row,) = sent_rows(led)
        assert (row["status"], D(row["filled_count"]), D(row["actual_cost"]), D(row["actual_fee"])) == (L.FILLED, D(1), D("0.50"), D("0.02"))
        assert D(row["charged"]) == D("0.52") == rig.spent() == led.charged(f"pilot:{p['run_id']}") == led.charged(f"market:{BTC}")
        assert [f["fill_id"] for f in led.fills()] == [f["fill_id"] for f in rig.venue_fills()] and led.unresolved() == []
        assert "acknowledged but not reconciled" in led.halted()                    # the halt is the owner's to clear
    finally:
        led.close()
    assert len(rig.journal("pilot_recover")) == 1 and everything_else(rig) == others
    asked = rig.venue.log[m:]
    assert asked and {(kid, meth) for kid, meth, *_ in asked} == {(DATA, "GET")} and not rig.venue.misrouted and len(rig.posts()) == 1
    text, code = recover(rig)
    assert code == 0 and "every order is final and agrees with the exchange" in text, text
    rep = json.loads(rig.kt("pilot", "report").stdout)["pilot_ledger"]
    assert (rep["unresolved"], rep["market"]["net_pnl"], len(rep["recoveries"])) == (0, None, 1)       # final, and not settled yet
    n = len(rig.venue.log)
    for why in ("a STOP switch is set", "already been used"):                       # over, recovered or not, and with the switches lifted too
        again = rig.kt("pilot", "run", "--run-id", p["run_id"], "--approval-file", rig.approval(p["approval_phrase"], "after"))
        assert again.returncode != 0 and why in again.stderr and len(rig.venue.log) == n, again.stderr
        for d in (rig.feed_state, rig.sender_state):
            if os.path.exists(os.path.join(d, "STOP")):
                os.remove(os.path.join(d, "STOP"))


def test_a_lost_acknowledgment_no_read_finds_by_the_end_is_settled_later_even_after_a_recovery_was_killed(rig):
    """A partly filled NO buy whose answer never came, and which no list shows before the sender ends: UNKNOWN. A
    recovery killed while it reads changes nothing. The next one finds the order by its client id: 0.40 of it filled,
    which nothing proves to be all of it until the market settles and its settlement counts and pays exactly that."""
    rig.open_asks, rig.open_bids = [], [(D("0.48"), D("0.40"))]
    rig.venue.consume_depth = rig.venue.lose_ack_after_create = True
    rig.venue.lag_new_orders = {"order_404": True, "fills_hidden": True}
    p, s, log, got = armed(rig, {"orders": [{"at": k, "side": "no"} for k in (1, 2, 3)], "until_stopped": True, "wait_s": 25})
    assert len(rig.posts()) == 1 and "STATUS: NOT RECONCILED" in log, log
    led = rig.ledger()
    try:
        (row,) = sent_rows(led)
        assert row["status"] == L.UNKNOWN and row["order_id"] is None and D(row["charged"]) == D(row["reserved"])
        kept = [tuple(r) for r in led.db.execute("SELECT * FROM intents")]
    finally:
        led.close()
    set_both_stops(rig)
    rig.venue.lose_ack_after_create = False
    text, code = recover(rig)
    assert code == 3 and "does not prove it was never delivered" in text and "each with its reservation held" in text, text
    rig.venue.caught_up()
    text, code = recover(rig)
    assert code == 3 and "show 0.40 of 1 filled, and its own answer to the order is not on record" in text and "plan" not in text, text
    rig.off += 11 * 60_000                                                         # eleven minutes on, for every process and the stand-in
    text, code = recover(rig)
    assert code == 3 and "this proves nothing yet" in text and "--apply" not in text, text       # time changes nothing
    rig.venue.settled[BTC] = "no"
    text, code = recover(rig)
    assert code == 3 and "status UNKNOWN -> PARTIAL" in text and "the market's settlement recorded: no, $0.4" in text, text
    victim = []

    def kill_it(method, path, _headers):
        if victim and "/historical/fills" in path:
            os.kill(victim.pop().pid, signal.SIGKILL)
    rig.hooks.append(kill_it)
    victim.append(recover(rig, "--apply", "--plan", plan_code(text), "--by", "The Owner", wait=False))
    q = victim[0]
    q.communicate(timeout=60)
    assert q.returncode == -signal.SIGKILL and not victim
    led = rig.ledger()
    try:
        assert [tuple(r) for r in led.db.execute("SELECT * FROM intents")] == kept and led.fills() == led.settlements() == []
    finally:
        led.close()
    done, code = recover(rig, "--apply", "--plan", plan_code(text), "--by", "The Owner")    # the same plan: the records have not moved
    assert code == 0 and "PILOT RECOVERY: APPLIED plan" in done and "net P&L $0.182" in done, done
    led = rig.ledger()
    try:
        (row,) = sent_rows(led)
        assert (row["status"], row["side"], D(row["filled_count"]), D(row["actual_cost"]), D(row["actual_fee"])) == (
            L.PARTIAL, "no", D("0.40"), D("0.208"), D("0.01"))
        assert D(row["charged"]) == D("0.218") == rig.spent() and len(led.fills()) == len(rig.venue_fills()) == 1
        [st] = led.settlements()
        assert (st["result"], D(st["payout"])) == ("no", D("0.40")) and led.halted()
    finally:
        led.close()
    assert len(rig.posts()) == 1


# ------------------------------------------------------------------- the market's status lags the exchange (tests/test_status_lag.py)
def test_a_market_that_still_reads_not_open_at_the_first_order_ends_the_pilot_and_nothing_is_sent(rig):
    """Get Market is a cached answer: four seconds after the open it still says `initialized` here. The actual sender
    blocks the first signal, halts its ledger and ends. It reads `active` when a later signal comes; nothing is left to
    act on it. The run cannot be started again."""
    reads = []

    def cached(method, path, _headers):
        if method == "GET" and path.split("?")[0].endswith("/markets/" + BTC) and rig.opened:
            rig.btc["status"] = "initialized" if rig.now_ms() < (OPEN_S + 4) * 1000 else "active"
            reads.append(rig.btc["status"])
    p, s, log, got = armed(rig, {"orders": [{"at": 1}, {"at": 2}, {"at": 6}], "until_stopped": True, "wait_s": 15}, hooks=[cached])
    assert rig.posts() == [] and reads and reads[0] == "initialized", (reads, log)
    told = outcomes(got)
    assert told and all(o["status"] in NOT_SENT for o in told) and any(o["reason"].startswith("market_not_active") for o in told), told
    assert [m["why"] for m in got["got"] if m["type"] == "stopped"] == ["the pilot stopped (fault)"]
    led = rig.ledger()
    try:
        assert led.halted() == "market_not_active: initialized" and sent_rows(led) == [] and led.fills() == [] and led.get_meta("pilot_stopped")
        assert led.charged(f"pilot:{p['run_id']}") == 0
    finally:
        led.close()
    n = len(rig.venue.log)
    again = rig.kt("pilot", "run", "--run-id", p["run_id"], "--approval-file", rig.approval(p["approval_phrase"], "again"))
    assert again.returncode != 0 and "already been used" in again.stderr and len(rig.venue.log) == n


def test_a_pause_behind_a_stale_active_costs_one_refused_submission_that_only_the_owner_s_recovery_calls_rejected(rig):
    """The opposite: trading is paused and the market still reads `active`. No check before the send can see that. One
    order leaves and is answered 409 `trading_is_paused`. The sender does not act on that: UNKNOWN, the whole reservation
    charged, halted, over. The code is one that Kalshi documents as a rejection, and it is on record beside the order:
    the recovery, with both STOP switches set, finds no such order in the exchange's records and shows it as REJECTED,
    which only the owner's apply writes. An answer without such a code would leave it open."""
    rig.venue.faults[("*", "POST", "/portfolio/events/orders")] = (409, "trading_is_paused")
    p, s, log, got = armed(rig, {"orders": [{"at": 1}, {"at": 2}, {"at": 3}], "until_stopped": True, "wait_s": 15})
    assert [(who, st) for who, _b, st in rig.posts()] == [(EXEC, 409)], log
    told = outcomes(got)
    assert told[-1]["status"] == "UNKNOWN" and {o["status"] for o in told[:-1]} <= set(NOT_SENT), told
    assert [m["why"] for m in got["got"] if m["type"] == "stopped"] == ["the pilot stopped (fault)"]
    led = rig.ledger()
    try:
        (row,) = sent_rows(led)
        assert row["status"] == L.UNKNOWN and row["order_id"] is None and D(row["charged"]) == D(row["reserved"]) > 0
        assert "ambiguous submit" in led.halted() and "never resend" in led.halted() and led.fills() == []
        assert led.charged(f"pilot:{p['run_id']}") == D(row["reserved"])
    finally:
        led.close()
    assert rig.spent() == 0 and rig.venue_fills() == [] and "STATUS: NOT RECONCILED" in log
    set_both_stops(rig)
    text, code = recover(rig)
    assert code == 3 and "status UNKNOWN -> REJECTED" in text and "refused it (trading_is_paused)" in text, text
    led = rig.ledger()
    try:
        assert sent_rows(led) == [row] and D(row["charged"]) == D(row["reserved"])      # shown, and nothing changed
    finally:
        led.close()
    text, code = recover(rig, "--apply", "--plan", plan_code(text), "--by", "The Owner")
    assert code == 0, text
    led = rig.ledger()
    try:
        (row,) = sent_rows(led)
        assert row["status"] == L.REJECTED and D(row["charged"]) == 0 and led.halted() and led.get_meta("pilot_stopped")
    finally:
        led.close()
    assert len(rig.posts()) == 1


def test_a_lost_acknowledgment_of_a_partly_filled_no_buy_waits_for_kalshi_s_own_statement_and_is_charged_once(rig):
    """The way out when nothing on record proves how much filled and the market has not settled (docs/RUNBOOK.md, "An
    order whose outcome is not proven"): Kalshi's written statement about this exact order, recorded in its own two
    steps, then judged by the recovery beside the records. Made up here, as every answer is."""
    rig.open_asks, rig.open_bids = [], [(D("0.48"), D("0.40"))]                 # 0.40 of a contract of NO on offer at 0.52
    rig.venue.consume_depth = rig.venue.lose_ack_after_create = True
    p, s, log, got = armed(rig, {"orders": [{"at": k, "side": "no"} for k in (1, 2, 3)], "until_stopped": True, "wait_s": 15})
    posts = rig.posts()
    assert len(posts) == 1 and posts[0][2] == "lost", log                       # one submission; its answer never came
    assert [x for x in (o["status"] for o in outcomes(got)) if x not in NOT_SENT] == ["UNKNOWN"]
    led = rig.ledger()
    try:
        (row,) = sent_rows(led)
        assert row["status"] == L.UNKNOWN and D(row["charged"]) == D(row["reserved"]) and led.acknowledged_fill(row["intent_id"]) is None
        assert led.fills() == [] and "ambiguous submit" in led.halted() and "never resend" in led.halted()
    finally:
        led.close()
    set_both_stops(rig)
    others, n = everything_else(rig), len(rig.venue.log)
    text, code = recover(rig)
    assert code == 3 and "show 0.40 of 1 filled, and its own answer to the order is not on record" in text and "--apply" not in text, text
    for filled, say, why in (("0", None, "show 0.40 of this order filled, more than the 0 of the statement"),
                             ("0.40", ("2020-01-01T00:00:00Z", "x" * 60 + row["client_order_id"]), "must be from after the order was sent"),
                             ("0.40", (datetime.fromtimestamp(rig.now_ms() / 1000, timezone.utc).isoformat(), "x" * 60), "naming the order")):
        no = stated(rig, row, filled, say=say)
        assert no.returncode == 2 and why in no.stdout + no.stderr, no.stdout + no.stderr
    at = datetime.fromtimestamp(rig.now_ms() / 1000, timezone.utc).isoformat()
    say = (at, f"Kalshi support, made-up ticket 4711, on order {row['client_order_id']}: 0.40 contracts of it were filled.")
    shown = stated(rig, row, "0.40", say=say)
    [statement] = re.findall(r"--apply --plan ([0-9a-f]{12}) --by", shown.stdout)
    assert shown.returncode == 0 and "NOTHING WAS RECORDED" in shown.stdout, shown.stdout + shown.stderr
    done = stated(rig, row, "0.40", "--apply", "--plan", statement, "--by", "The Owner", say=say)
    assert done.returncode == 0 and "The order itself is as it was" in done.stdout, done.stdout + done.stderr
    led = rig.ledger()
    try:
        assert sent_rows(led) == [row] and led.fills() == [] and led.statement(row["intent_id"])["filled"] == "0.40"
    finally:
        led.close()
    text, code = recover(rig)
    assert code == 3 and "status UNKNOWN -> PARTIAL" in text, text
    text, code = recover(rig, "--apply", "--plan", plan_code(text), "--by", "The Owner")
    assert code == 0, text
    led = rig.ledger()
    try:
        (row,) = sent_rows(led)
        assert (row["status"], row["side"], D(row["filled_count"]), D(row["actual_cost"]), D(row["actual_fee"])) == (
            L.PARTIAL, "no", D("0.40"), D("0.208"), D("0.01"))
        assert D(row["charged"]) == D("0.218") == rig.spent()
        assert [f["fill_id"] for f in led.fills()] == [f["fill_id"] for f in rig.venue_fills()] and len(led.fills()) == 1
        assert "never resend" in led.halted() and led.unresolved() == []           # the halt is the owner's to clear
    finally:
        led.close()
    assert {(kid, meth) for kid, meth, *_ in rig.venue.log[n:]} == {(DATA, "GET")} and everything_else(rig) == others


def test_a_sender_killed_after_the_arm_never_re_arms_and_its_budget_never_resets(rig):
    feed = rig.feed_owner({"orders": [{"at": 1}], "outcomes": 1, "wait_s": 20})
    p = rig.preview()
    s = rig.sender(p["run_id"], p["approval_phrase"])
    wait_for(lambda: '"armed": true' in read(s.log) or s.poll() is not None, 60, "the arm")
    s.send_signal(signal.SIGKILL)                                                # a crash: nothing of the process runs after this
    s.wait(10)
    n = len(rig.venue.log)
    # At once: the run is refused by its own ledger (armed once: budgets never reset, nothing re-arms); a new preview by
    # the evaluator, which still holds the market it was handed until that market is reported.
    again = rig.kt("pilot", "run", "--run-id", p["run_id"], "--approval-file", rig.approval(p["approval_phrase"], "restart"))
    assert again.returncode != 0 and "already been used" in again.stderr, again.stderr
    held = rig.kt("pilot", "preview", "--ticker", BTC)
    assert held.returncode != 0 and "already holds a market (" + BTC in held.stderr, held.stderr
    open(feed["result"] + ".quit", "w").close()
    got = result(feed)
    assert got["accepted"] and got["closed_by_sender"] is not None              # the link ended with the crash
    # With the evaluator free again (a fresh feed owner): the ledger is still spent; neither a run nor a preview.
    rig.feed_owner(name="fresh")
    later = rig.kt("pilot", "run", "--run-id", p["run_id"], "--approval-file", rig.approval(p["approval_phrase"], "later"))
    assert later.returncode != 0 and "already been used" in later.stderr, later.stderr
    preview_again = rig.kt("pilot", "preview", "--ticker", BTC)
    assert preview_again.returncode != 0 and "already been used" in preview_again.stderr, preview_again.stderr
    assert rig.posts() == [] and not [a for a in rig.venue.log[n:] if a[1] == "POST"]
    led = rig.ledger()
    try:
        assert led.intents() == [] and led.get_meta("pilot_armed")              # armed once, never again; nothing spent
    finally:
        led.close()


# ------------------------------------------------------------------------------------------ measured on this machine
def _stats(xs) -> dict:
    xs = sorted(float(x) for x in xs if isinstance(x, (int, float)) and not isinstance(x, bool))
    if not xs:
        return {"n": 0}
    return {"n": len(xs), "median": round(statistics.median(xs), 3), "p95": round(xs[max(0, math.ceil(0.95 * len(xs)) - 1)], 3),
            "max": round(xs[-1], 3)}


# Each instruction's stages, as the sender records them (`_Armed._act`, `Engine._stage`), in ms after its second.
STAGES = ("decided", "received", "market_read", "account_checked", "proof_checked", "reserved", "signed", "handed_over", "answered")
STEPS = (("the decision (the feed owner's own claim)", None, "decided"), ("the link to the sender", "decided", "received"),
         ("the market's read and the first checks", "received", "market_read"),
         ("terms, fees, edge and the account's read", "market_read", "account_checked"),
         ("the first order's proof", "account_checked", "proof_checked"), ("the STOP check, witness and reservation", "proof_checked", "reserved"),
         ("connection and signing", "reserved", "signed"), ("the last check", "signed", "handed_over"), ("written to answered", "handed_over", "answered"))


def stage_table(timings: list) -> dict:
    """MEASURED on this machine: each stage of each instruction the sender acted on, in ms after its scheduled second
    (CLOCK_MONOTONIC), and each step between two stages. The market's first-order attempts (every attempt until an
    order may have left: each is proven in full, or blocked by the balance limit) apart from every later order. A step
    is counted only where both its stages were reached."""
    groups: dict = {"first_order_attempts": [], "later": []}
    for t in timings:
        if t.get("status") == "late_at_the_sender":
            continue
        at = dict(t.get("stages_after_ms") or {}, decided=t.get("decided_after_ms"), received=t.get("received_after_ms"),
                  proof_made=bool(t.get("first_order_proof")))
        groups["first_order_attempts" if t.get("first_order_attempt") else "later"].append(at)
    out = {}
    for g, rows in groups.items():
        num = lambda r, k: isinstance(r.get(k), (int, float))   # noqa: E731
        out[g] = {"instructions": len(rows), "proofs_made": sum(1 for r in rows if r.get("proof_made")),
                  "after_the_second_ms": {k: _stats([r.get(k) for r in rows]) for k in STAGES},
                  "steps_ms": {name: _stats([r[b] - (r[a] if a else 0) for r in rows if num(r, b) and (a is None or num(r, a))])
                               for name, a, b in STEPS}}
    return out


def missed(outcomes: dict, sent: list) -> dict:
    """Every instruction that sent nothing, by its recorded reason (the part before the first colon)."""
    why: dict = {}
    for ts, o in outcomes.items():
        if ts not in sent:
            r = str(o.get("reason") or o.get("status")).split(":")[0]
            why[r] = why.get(r, 0) + 1
    return dict(sorted(why.items()))


def pool_orders(conns: dict) -> dict:
    """The execution key's pool, each POST: a new or a reused connection, and the times it measured (`https_pool`)."""
    rows = ((conns or {}).get("execution") or {}).get("orders") or []
    return {"orders": len(rows), "on_a_reused_connection": sum(1 for r in rows if r.get("reused")),
            **{k: _stats([r.get(k) for r in rows]) for k in ("connect_ms", "sign_ms", "last_check_ms", "checked_to_write_ms", "request_ms")}}


def test_forty_synthetic_seconds_through_the_actual_sender_measured_on_loopback(rig):
    """MEASURED, on this machine, over loopback TLS (no network round trip): the forty synthetic seconds the
    simulation uses (`request_budget.forty_cases`), through the real feed owner, link, sender, pools and stand-in.
    Each instruction leaves the feed owner `d` ms after its second; on every fifth second a hook makes the market's
    first read 200 ms slow. One-cent orders, so the budget lasts: each is a real IOC that does not fill. What is
    checked is what must hold on any machine: one outcome a second; nothing written after its deadline; what came
    to the last check late sent nothing; a slow second whose instruction was already 100 ms late never sent. The
    counts are written beside the test for the report (`KT_E2E_MEASURED` names a copy)."""
    from kalshi_trading.modes import request_budget as rb
    cases = rb.forty_cases()
    slow_seconds = {OPEN_S + 1 + i for i, (_d, slow) in enumerate(cases) if slow}
    slowed: set = set()

    def slow_market(method, path, h):
        sec = rig.now_ms() // 1000
        if rig.opened and sec in slow_seconds and sec not in slowed and path.startswith(f"/trade-api/v2/markets/{BTC}"):
            slowed.add(sec)
            time.sleep(0.2)
    plan = {"orders": [{"at": i + 1, "decided_after_ms": d, "limit": "0.01"} for i, (d, _s) in enumerate(cases)], "outcomes": 40, "wait_s": 20}
    p, s, log, got = armed(rig, plan, hooks=[slow_market])
    outcomes = {o["decision_ts"]: o for o in got["got"] if o["type"] == "outcome"}
    assert sorted(outcomes) == [(OPEN_S + 1 + i) * 1000 for i in range(40)], log
    handoffs = {h["decision_ts"]: h for h in rig.journal("handoff")}
    sent = [ts for ts, h in handoffs.items() if h["result"] == "handed_over"]
    late = [ts for ts, h in handoffs.items() if h["result"] == "refused_late"]
    assert len(rig.posts()) == len(sent) and len(sent) + len(late) == len(handoffs)
    assert all(handoffs[ts]["handoff_after_ms"] <= 300 for ts in sent)
    # The sender holds the EARLIER of two deadlines for each second: its own, on the run clock this record is kept on,
    # and the feed owner's, which crossed the link as CLOCK_MONOTONIC and must agree with it within
    # link.CLOCK_AGREEMENT_MS (100 ms, provisional). A refusal by the feed owner's earlier deadline can therefore read
    # 300 ms or less on the sender's own clock (seen once in CI, on c3e7a16). Its reason names that deadline, and it can
    # come at most CLOCK_AGREEMENT_MS before the sender's own.
    by_deadline = [ts for ts in late if handoffs[ts]["handoff_after_ms"] <= 300]
    assert all("after the deadline anchored to its second" in handoffs[ts]["why"] for ts in by_deadline), [handoffs[ts] for ts in by_deadline]
    assert all(handoffs[ts]["handoff_after_ms"] >= 300 - link.CLOCK_AGREEMENT_MS for ts in by_deadline), [handoffs[ts] for ts in by_deadline]
    assert all(outcomes[ts]["status"] == "UNSENT" for ts in late)
    for i, (d, slow) in enumerate(cases):
        ts = (OPEN_S + 1 + i) * 1000
        if slow and d >= 100:
            assert ts not in sent, (i, d, handoffs.get(ts))                   # 100 + 200 ms of reads: it cannot have made 300
    posts_at = [t["at_ms"] for t in rig.times if t["method"] == "POST" and t["at_ms"] >= OPEN_S * 1000]
    assert len(posts_at) == len(sent)
    with open(os.path.join(rig.sender_state, "pilot", f"{p['run_id']}.report.json")) as fh:
        report = json.load(fh)
    timings = report["sender"]["timings"]
    conns = report["sender"]["connections"]
    assert conns["execution"]["counts"]["requests"] >= len(sent) and conns["data"]["counts"]["opened"] >= 1
    measured = dict(
        measured_on="this machine, loopback TLS to the stand-in; no network round trip", cases=40, sent=len(sent), late=len(late),
        first_order=dict(decision_ts_offset_s=(min(sent) // 1000 - OPEN_S) if sent else None,
                         handoff_after_ms=handoffs[min(sent)]["handoff_after_ms"] if sent else None),
        later_sent=max(0, len(sent) - 1), late_slow=sum(1 for ts in late if ts // 1000 in slow_seconds), late_not_slow=sum(1 for ts in late if ts // 1000 not in slow_seconds),
        late_by_the_feed_owners_earlier_deadline=len(by_deadline),
        handoff_after_ms_worst_sent=max((handoffs[ts]["handoff_after_ms"] for ts in sent), default=None),
        in_the_sender_ms=sorted(t["in_the_sender_ms"] for t in timings if t.get("in_the_sender_ms") is not None),
        received_after_ms=sorted(t["received_after_ms"] for t in timings),
        connections={role: dict(opened=c["counts"]["opened"], reused=c["counts"]["reused"], requests=c["counts"]["requests"],
                                new_connection_setup_ms=c["new_connection_setup_ms"]) for role, c in conns.items() if c},
        decision_lateness_ms=[d for d, _s in cases],
        stages=stage_table(timings), missed=missed(outcomes, sent), execution_pool=pool_orders(conns))
    assert measured["stages"]["first_order_attempts"]["instructions"] + measured["stages"]["later"]["instructions"] == \
        sum(1 for t in timings if t.get("status") != "late_at_the_sender")
    write_json(str(rig.tmp / "measured.json"), measured)
    if os.environ.get("KT_E2E_MEASURED"):
        write_json(os.environ["KT_E2E_MEASURED"], measured)


def test_forty_synthetic_seconds_measured_beside_a_busy_feed_side_and_another_process_s_balance_read(rig):
    """MEASURED, as the forty seconds above, while two other processes load the machine as the feed side does
    (tests/e2e_load.py: busy for 150 ms from 5 ms past every second, the moment the sender works, and decoding
    made-up venue messages between). Another process of the machine asks the balance 200 ms before the first
    instruction (Kalshi allows one balance request a second, taken as shared: `kalshi_client.BalanceSpacing`). What
    is checked is what must hold on any machine: one outcome a second; nothing written after its deadline; the
    balance never asked again within the second; a proof the limit refuses sends nothing and is recorded, and a later
    instruction makes it. How many are sent is measured, not required (`KT_E2E_MEASURED_LOAD` names a copy)."""
    from kalshi_trading.kalshi_client import BalanceSpacing
    from kalshi_trading.modes import request_budget as rb
    from kalshi_trading.modes import sender as sender_mode
    cases = rb.forty_cases()
    slow_seconds = {OPEN_S + 1 + i for i, (_d, slow) in enumerate(cases) if slow}
    slowed: set = set()

    def slow_market(method, path, h):
        sec = rig.now_ms() // 1000
        if rig.opened and sec in slow_seconds and sec not in slowed and path.startswith(f"/trade-api/v2/markets/{BTC}"):
            slowed.add(sec)
            time.sleep(0.2)
    until = time.monotonic() + (OPEN_S + 60) - rig.now_ms() / 1000 + 30
    load = [subprocess.Popen([sys.executable, "-I", "-B", os.path.join(ROOT, "tests", "e2e_load.py"), f"{until:.3f}", str(rig.off), "150", "1000"],
                             stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True) for _ in range(2)]
    stamp_at = (OPEN_S * 1000) + 800
    took: dict = {}

    def elsewhere():
        while rig.now_ms() < stamp_at:
            time.sleep(0.001)
        BalanceSpacing(os.path.join(rig.sender_state, sender_mode.BALANCE_STAMP), wait_s=0.0).take()
        took["ms"] = rig.now_ms()
    other = threading.Thread(target=elsewhere, daemon=True)
    other.start()
    try:
        plan = {"orders": [{"at": i + 1, "decided_after_ms": d, "limit": "0.01"} for i, (d, _s) in enumerate(cases)], "outcomes": 40, "wait_s": 20}
        p, s, log, got = armed(rig, plan, hooks=[slow_market])
    finally:
        for proc in load:
            proc.terminate()                                                       # it prints what it did, then ends
        loaded = [proc.communicate(timeout=10)[0] for proc in load]
    other.join(5)
    assert "ms" in took, "the other process's balance request was not made"
    outcomes = {o["decision_ts"]: o for o in got["got"] if o["type"] == "outcome"}
    assert sorted(outcomes) == [(OPEN_S + 1 + i) * 1000 for i in range(40)], log
    handoffs = {h["decision_ts"]: h for h in rig.journal("handoff")}
    sent = [ts for ts, h in handoffs.items() if h["result"] == "handed_over"]
    late = [ts for ts, h in handoffs.items() if h["result"] == "refused_late"]
    assert len(rig.posts()) == len(sent) and len(sent) + len(late) == len(handoffs)
    assert all(handoffs[ts]["handoff_after_ms"] <= 300 for ts in sent)
    by_deadline = [ts for ts in late if handoffs[ts]["handoff_after_ms"] <= 300]          # as above: the feed owner's earlier deadline
    assert all("after the deadline anchored to its second" in handoffs[ts]["why"] for ts in by_deadline), [handoffs[ts] for ts in by_deadline]
    assert all(handoffs[ts]["handoff_after_ms"] >= 300 - link.CLOCK_AGREEMENT_MS for ts in by_deadline)
    assert all(outcomes[ts]["status"] == "UNSENT" for ts in late)
    # the balance: never asked by the execution key within the second after the other process asked it
    balance_at = [t["at_ms"] for t in rig.times if t["key"] == "execution" and t["path"].endswith("/portfolio/balance") and t["at_ms"] >= took["ms"]]
    assert all(t - took["ms"] >= 1000 for t in balance_at), (took, balance_at)
    waited = sorted(ts for ts, o in outcomes.items() if str(o.get("reason") or "").startswith("not_yet"))
    assert all(ts not in sent for ts in waited)
    proven = [pr for pr in rig.journal("key_binding_proven") if "decision_ts" in pr]       # the first order's proofs (the arm's has none)
    first_ts = (OPEN_S + 1) * 1000
    if not str(outcomes[first_ts].get("reason") or "").startswith("late_at_the_sender"):
        assert first_ts in waited, outcomes[first_ts]          # acted on before its deadline, its proof would ask the balance within the second
    if sent:
        assert proven and min(pr["decision_ts"] for pr in proven) > first_ts      # a later instruction made the proof
    with open(os.path.join(rig.sender_state, "pilot", f"{p['run_id']}.report.json")) as fh:
        report = json.load(fh)
    timings, conns = report["sender"]["timings"], report["sender"]["connections"]
    measured = dict(
        measured_on="this machine, loopback TLS to the stand-in; no network round trip; beside two load processes (tests/e2e_load.py)",
        load=[json.loads(x.strip().splitlines()[-1]) if x.strip() else None for x in loaded], cases=40, sent=len(sent), late=len(late),
        balance_asked_elsewhere_ms_after_open=took["ms"] - OPEN_S * 1000, blocked_by_the_balance_limit=len(waited),
        first_order=dict(decision_ts_offset_s=(min(sent) // 1000 - OPEN_S) if sent else None,
                         handoff_after_ms=handoffs[min(sent)]["handoff_after_ms"] if sent else None),
        handoff_after_ms_worst_sent=max((handoffs[ts]["handoff_after_ms"] for ts in sent), default=None),
        stages=stage_table(timings), missed=missed(outcomes, sent), execution_pool=pool_orders(conns))
    write_json(str(rig.tmp / "measured-load.json"), measured)
    if os.environ.get("KT_E2E_MEASURED_LOAD"):
        write_json(os.environ["KT_E2E_MEASURED_LOAD"], measured)
