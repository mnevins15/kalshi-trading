"""`kt prodcheck review` (Prompt 20): the terms a Stage B preview would show, after every check a preview makes, while
Stage B is switched OFF and both STOP switches are set, on the migrated sender's record opened read-only and with a
client that cannot write. NOTHING is stored: no approval, phrase, run id or hash, so there is nothing an execute could use.

The real CLI, Stage A and Stage B code and the real clients, signed by made-up keys, against the strict stand-in for
Kalshi (strict_kalshi.py), on the migrated layout of test_stage_b_record (kt-exec-migrate, dry run). Who a command runs
as on a server is set by hand (`Server.run`). Offline: no credential is real and no request leaves the process. The same
command under real systemd, through the installed wrapper and a fake venue: tests/systemd/stage_b_review.sh."""
import gc
import hashlib
import json
import os
import re
import time
from decimal import Decimal as D

import pytest

import test_stage_b_record as tsr
from strict_kalshi import ABSENT, StrictKalshi
from test_execution_binding import PREVIEW
from kalshi_trading import cli, kalshi_client as kc, keyscope, ledger as L, stage_b_record as sbr
from kalshi_trading.engine import PermitError
from kalshi_trading.exchange import OrderRequest
from kalshi_trading.modes import prodcheck, prodread

DATA, EXEC = "data-key-0001", "exec-key-0001"                    # made-up key ids
EXEC_NAME = "kt-execution-20261221T1800Z-ab12"
WHO = {DATA: "data", EXEC: "execution"}
SECRET = re.compile(r"APPROVE\s|\bpc-[0-9a-f]{16}\b")             # an approval phrase or a run id: never in a review's output


def expect(table, ticker):
    return [(w, m, p.replace("{T}", ticker), {k: v.replace("{T}", ticker) for k, v in q.items()}) for w, m, p, q in table]


def signed(log):
    return [(WHO.get(kid, kid), m, p, q) for kid, m, p, q, _b, _s in log]


def shown(out: str) -> dict:
    return json.loads(out[out.index("{"):out.rindex("}") + 1])


class During:
    """The stand-in's transport, with one thing done just before the first request whose path holds `part`."""

    takes_handoff = True                     # it hands the order's last look on to the stand-in, which holds it

    def __init__(self, k, part, action):
        self.k, self.part, self.action, self.done = k, part, action, False

    def __call__(self, method, host, path, headers, body, handoff=None):
        if self.part in path and not self.done:
            self.done = True
            self.action()
        return self.k(method, host, path, headers, body, handoff)


class Host(tsr.Server):
    """A migrated server as the owner reports theirs: both keys' Stage A passed after the migration, Stage B switched
    off, both STOP switches set, no approval, attempt, halt or proof. The strict stand-in is behind the real clients."""

    def __init__(self, tmp_path, monkeypatch, *, stage_a=("execution", "data")):
        super().__init__(tmp_path, monkeypatch)
        self.k = StrictKalshi(lambda: int(time.time() * 1000))
        self.transport = self.k
        self.T = self.k.ticker
        self.k.asks[self.T] = [(D("0.10"), D("5"))]
        self.k.website_order("KXOTHER-27JAN01-T1", status="executed")    # an older website order elsewhere: the identity
        self.sign = {DATA: self.k.add_key(DATA, name="kt-data", scopes=("read",), lock=ABSENT),
                     EXEC: self.k.add_key(EXEC, name=EXEC_NAME, scopes=("read", "write::trade"), lock=0)}
        monkeypatch.setattr(kc, "connect", self.connect)
        real = prodread.read_check
        monkeypatch.setattr(prodread, "read_check", lambda *a, **kw: real(*a, **dict(kw, sleep=lambda s: None)))
        self.waited: list = []
        spacing = kc.BalanceSpacing
        monkeypatch.setattr(kc, "BalanceSpacing", lambda path, **kw: spacing(path, sleep=self.waited.append, **kw))
        assert self.migrate("apply").returncode == 0
        self.configure_sender()
        (self.new_dir / "STOP").touch()
        for role in stage_a:
            rc, out, err = self.run("kt-exec", "prod", "read-check", "--key", role, "--ticker", self.T)
            assert rc == 0, out + err
        self.switch(False)

    def connect(self, env, repo_root=None, subaccount=0, role="data", **kw):
        def client(kid, **extra):
            return kc.KalshiClient("prod", f"prod-key-{keyscope.fingerprint(kid)}-sub{subaccount}", kid, self.sign[kid],
                                   transport=self.transport, subaccount=subaccount, **extra)
        data = client(DATA)
        return data if role == "data" else kc.TwoKeyClient(data, client(EXEC, key_role="execution", data_key_id=DATA))

    def switch(self, on: bool):
        text = self.cfg.read_text()
        new = re.sub(r"(?m)^(\[prodcheck\]\nenabled = )(true|false)$", lambda m: m.group(1) + ("true" if on else "false"), text)
        assert new.count("[prodcheck]\nenabled = ") == 1
        self.cfg.write_text(new)

    def on(self):
        """`sudo kt-exec-run prodcheck on`, as the owner runs it after the configuration edit (both STOPs set)."""
        rc, out, err = self.run("kt-exec", "prodcheck", "on")
        assert rc == 0, out + err

    def off(self):
        """`sudo kt-exec-run prodcheck off`: every open approval revoked, for good."""
        rc, out, err = self.run("kt-exec", "prodcheck", "off")
        assert rc == 0, out + err

    def review(self, ticker=None, side="yes", count="1", limit="0.05", user="kt-exec"):
        return self.run(user, "prodcheck", "review", "--ticker", ticker or self.T, "--side", side, "--count", count, "--limit", limit)

    def preview_now(self, limit="0.05", side="yes", count="1"):
        rc, out, err = self.run("kt-exec", "prodcheck", "preview", "--ticker", self.T, "--side", side, "--count", count, "--limit", limit)
        if rc != 0:
            return rc, out + err
        p = shown(out)
        assert "approval_phrase" not in p and "preview_hash" not in p and "APPROVE" not in out + err
        return rc, dict(p, approval_phrase=self.term.phrase(), preview_hash=self.stored_hash(p["run_id"]))

    def stops(self, on: bool):
        for d in (self.old_dir, self.new_dir):
            if on:
                (d / "STOP").touch()
            elif (d / "STOP").exists():
                (d / "STOP").unlink()

    def attempt(self, limit="0.15", count="1"):
        """A real Stage B on this disposable server (the stand-in fills it at its asks): switched on (the edit, then
        `prodcheck on` with both STOPs set), STOPs removed, preview and execute; then everything set back as the owner
        keeps it (both STOPs set, `prodcheck off`, the edit back)."""
        self.switch(True)
        self.on()
        self.stops(False)
        rc, p = self.preview_now(limit, count=count)
        assert rc == 0, p
        rc, out, err = self.execute("kt-exec", p["approval_phrase"])
        self.stops(True)
        self.off()
        self.switch(False)
        return rc, out + err

    def write(self, fn):
        """A test-only change to the record, as a writer would make it (nothing of the review's own)."""
        gc.collect()
        led = L.Ledger(str(self.new_db), writer=True)
        try:
            return fn(led)
        finally:
            led.close()

    def state(self):
        """Everything a review must leave as it was: every row of every table of the record, every file of the sender's
        folder (but the WAL index and the balance limit's stamp, and an empty WAL a reader may create), the
        configuration, the pointer and what the engine's folder holds."""
        gc.collect()                                                   # the in-process commands' connections, closed
        led = L.Ledger(str(self.new_db), readonly=True)
        try:
            tables = [r[0] for r in led.db.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")]
            rows = {t: [tuple(r) for r in led.db.execute(f"SELECT * FROM {t} ORDER BY rowid")] for t in tables}
        finally:
            led.close()
        files = {}
        for name in sorted(os.listdir(self.new_dir)):
            p = self.new_dir / name
            if name == "balance.stamp" or name.endswith("-shm") or (name.endswith("-wal") and p.is_file() and not p.stat().st_size):
                continue
            files[name] = hashlib.sha256(p.read_bytes()).hexdigest() if p.is_file() else "not a file"
        return dict(rows=rows, files=files, config=self.cfg.read_bytes(),
                    pointer=self.pointer.read_bytes() if self.pointer.exists() else None, engine=sorted(os.listdir(self.old_dir)))

    def armed(self):
        gc.collect()
        led = L.Ledger(str(self.new_db), readonly=True)
        try:
            return len(led.armed()), led.db.execute("SELECT COUNT(*) FROM authorizations").fetchone()[0]
        finally:
            led.close()


@pytest.fixture
def host(tmp_path, monkeypatch):
    return Host(tmp_path, monkeypatch)


def refused(host, *args, keep=("rows", "files", "config", "pointer", "engine"), **kw):
    """A review that refuses: (its output), with nothing stored and every request it made a read. `keep`: the parts of
    `Host.state` it must leave as they were (a test that changes one itself, during the review, leaves that one out)."""
    before, n = host.state(), len(host.k.log)
    rc, out, err = host.review(*args, **kw)
    assert rc == 2, out + err
    assert out.startswith("REVIEW ONLY: REFUSED") and "nothing was stored" in out.lower()
    after = host.state()
    assert {k: after[k] for k in keep} == {k: before[k] for k in keep} and not SECRET.search(out + err)
    assert not [x for x in host.k.log[n:] if x[1] != "GET"]
    return out


# ------------------------------------------------------------------------------------------------- what it shows
def test_a_review_shows_a_previews_terms_after_a_previews_checks_and_stores_nothing(host):
    before, n = host.state(), len(host.k.log)
    assert host.armed() == (0, 0)
    rc, out, err = host.review()
    assert rc == 0, out + err
    r = shown(out)
    t = r["terms"]
    assert (r["review"], r["stored"]) == ("REVIEW ONLY", "nothing")
    assert (t["ticker"], t["side"], t["count"], t["order"], t["wire_price"], t["book_side"]) == \
        (host.T, "yes", "1", "IOC bid (YES-perspective) at 0.0500", "0.0500", "bid")
    # The owner's example: the 7% quadratic rule, multiplier 1, direct membership, YES x1 at $0.05.
    assert (D(t["max_purchase_cost"]), D(t["expected_fee_at_limit"]), D(t["fee_bound"]), D(t["max_total_cost"])) == \
        (D("0.05"), D("0.0034"), D("0.03"), D("0.08"))
    assert t["exchange_fee_model"] == "quadratic x1" and D(t["possible_loss"]) == D("0.08")
    assert signed(host.k.log[n:]) == expect(PREVIEW, host.T)          # a preview's ten reads, in its order, no more
    assert r["requests_signed"] == {"data": 9, "execution": 1}
    assert t["exchange_shard"] == 0                                   # the shard whose balance was seen to cover $0.08
    assert host.state() == before and host.armed() == (0, 0)          # not a row, not a file: nothing stored
    assert out.rstrip().endswith("Every request it made was a read; nothing was sent to the exchange.")
    assert "REVIEW ONLY: IOC bid" in out and "locks no price and does not qualify Stage B" in out
    assert not SECRET.search(out + err)
    assert "run_id" not in t and "preview_hash" not in r and "approval_phrase" not in r
    stamp = (host.new_dir / "balance.stamp").read_text()             # the machine's balance limit: its one bookkeeping file
    assert re.fullmatch(r"\S+ \d+\n", stamp)


def test_a_reviews_terms_are_the_previews_terms_and_a_preview_still_stores_its_approval(host):
    rc, out, _ = host.review()
    reviewed = shown(out)["terms"]
    host.switch(True)                                                 # this disposable server only
    host.on()
    rc, p = host.preview_now()
    assert rc == 0, p
    assert {k: p[k] for k in reviewed} == reviewed                    # the same terms, field by field
    assert host.armed() == (1, 1)                                     # the preview stores its approval, as before
    refused_out = refused(host)                                       # switched on: refused
    assert "switched on" in refused_out
    host.switch(False)
    assert "approval(s) armed" in refused(host)                       # off again, but the approval is armed
    rc, out, _ = host.run("kt-exec", "disarm")
    assert rc == 0 and host.armed() == (0, 1)
    rc, out, err = host.review()
    assert rc == 0, out + err


def test_a_previews_approval_is_void_after_a_switch_cycle_and_disarm_still_revokes_it(host):
    """The approval-toggle finding (Prompt 19), closed in Prompt 21 (it was `..._survives_a_switch_cycle_...`, which
    asserted the approval stayed usable): `enabled = false` and back to the very same bytes by direct edits, with no
    command in between, voids the approval. The edits make the file another instance (its change time moved), so the
    record's switch no longer holds; `prodcheck on` again starts a new generation, which no earlier approval carries.
    Each execute refuses before any request, with both STOPs removed. `disarm` still revokes it; status and a review
    show zero."""
    host.switch(True)
    host.on()
    rc, p = host.preview_now()
    assert rc == 0
    before = host.cfg.read_bytes()
    host.switch(False)
    host.switch(True)
    assert host.cfg.read_bytes() == before                            # identical final settings
    host.stops(False)
    n = len(host.k.log)
    rc, out, err = host.execute("kt-exec", p["approval_phrase"])
    assert rc == 2 and "changed after Stage B was switched on" in out + err, out + err
    assert len(host.k.log) == n and host.armed() == (1, 1)            # nothing read or sent; the row is armed but void
    host.stops(True)
    host.on()                                                         # on again: a new generation, every older approval revoked
    host.stops(False)
    rc, out, err = host.execute("kt-exec", p["approval_phrase"])
    assert rc == 2 and len(host.k.log) == n and host.armed() == (0, 1), out + err
    host.stops(True)
    host.off()
    host.switch(False)
    gc.collect()
    led = L.Ledger(str(host.new_db), readonly=True)
    with pytest.raises(L.LedgerError):
        led.authorization_usable(run_id=p["run_id"], kind="prodcheck", preview_hash=p["preview_hash"], account=p["account"], env="prod")
    assert led.intents() == []
    led.close()
    assert host.run("kt-exec", "disarm")[0] == 0
    rc, out, _ = host.run("kt-exec", "status")
    assert rc == 0 and json.loads(out)["ledgers"]["prodcheck.db"]["armed_authorizations"] == []
    assert host.review()[0] == 0
    assert not [x for x in host.k.log if x[1] != "GET"]                 # no write at any point


# ------------------------------------------------------------------------------------------------- when it runs
def test_preview_and_execute_are_gated_as_before_while_the_review_runs(host):
    rc, out, _ = host.run("kt-exec", "prodcheck", "preview", "--ticker", host.T, "--side", "yes", "--count", "1", "--limit", "0.05")
    assert rc == 2 and out.strip() == "REFUSED: the Stage B production order test is disabled (prodcheck.enabled is false in config)."
    rc, out, err = host.execute("kt-exec", "x y z")
    assert rc == 2 and "prodcheck.enabled is false" in out and host.term.asked == [], out + err
    rc, out, err = host.run("kt-exec", "prodcheck", "execute", "--run-id", "pc-0000000000000000", "--approve", "x y z")
    assert rc == 2 and "takes no arguments" in out and "x y z" not in out + err and "pc-0000000000000000" not in out + err
    assert host.review()[0] == 0


def test_with_stage_b_switched_on_or_production_reads_off_a_review_refuses_before_any_request(host):
    host.switch(True)
    n = len(host.k.log)
    assert "Stage B is switched on" in refused(host) and len(host.k.log) == n
    host.switch(False)
    host.cfg.write_text(host.cfg.read_text().replace("[production]\nread_enabled = true", "[production]\nread_enabled = false"))
    assert "production reads are off" in refused(host) and len(host.k.log) == n


@pytest.mark.parametrize("which", ["feed owner's", "sender's"])
@pytest.mark.parametrize("how", ["removed", "unexaminable"])
def test_each_stop_switch_must_be_set_and_seen_to_be_set(host, which, how):
    stop = (host.old_dir if which == "feed owner's" else host.new_dir) / "STOP"
    stop.unlink()
    if how == "unexaminable":
        os.symlink(stop.name, stop)                                   # a link to itself: stat fails, and not with "absent"
    n = len(host.k.log)
    out = refused(host)
    assert f"{which} STOP switch" in out and ("is not set" if how == "removed" else "cannot be examined") in out
    assert len(host.k.log) == n


def _rolled_back(host):
    host.pointer.write_text(json.dumps(dict(authoritative=str(host.old_db), id="r-1", by="test", ts=1)) + "\n")


def _no_record(host):
    for suffix in ("", "-wal", "-shm"):
        p = str(host.new_db) + suffix
        if os.path.exists(p):
            os.remove(p)


def _marker(role):
    def change(host):
        def fn(led):
            mk = json.loads(led.get_meta(sbr.META))
            led.set_meta(sbr.META, json.dumps(dict(mk, role=role, id=mk["id"] + ("-other" if role == "authoritative" else ""))))
        host.write(fn)
    return change


def _garbage(name):
    def change(host):
        gc.collect()
        (host.new_dir / name).write_bytes(b"not a ledger at all\n" * 64)
    return change


def _other_armed(host):
    led = L.Ledger(str(host.new_dir / "other.db"), writer=True)
    led.create_authorization(run_id="pc-1111111111111111", kind="prodcheck", preview_hash="h", account="a", env="prod",
                             expires_ts=led.now() + 300_000, preview={})
    led.close()


OFF_RECORD = {
    "run as the engine's user": (lambda host: None, "kt", "runs as the isolated sender's user"),
    "no record pointer": (lambda host: host.pointer.unlink(), "kt-exec", "no migration has made"),
    "the pointer names the engine's ledger": (_rolled_back, "kt-exec", "Stage B's record is"),
    "the record is missing": (_no_record, "kt-exec", "lost state"),
    "the record carries another marker": (_marker("authoritative"), "kt-exec", "does not carry the record's marker"),
    "the record is marked superseded": (_marker("superseded"), "kt-exec", "does not carry the record's marker"),
    "the record is halted": (lambda host: host.write(lambda led: led.halt("a halt for this test")), "kt-exec", "halted"),
    "the record cannot be read": (_garbage("prodcheck.db"), "kt-exec", "not Stage B's record"),
    "a ledger beside it cannot be read": (_garbage("pilot.db"), "kt-exec", "cannot be read"),
    "a ledger beside it has an approval armed": (_other_armed, "kt-exec", "has an approval or a run armed"),
    "the record has no writer lock file": (lambda host: os.remove(str(host.new_db) + ".lock"), "kt-exec", "no writer lock file"),
}


@pytest.mark.parametrize("case", sorted(OFF_RECORD))
def test_off_the_migrated_eligible_record_a_review_refuses_and_reads_nothing(host, case):
    change, user, why = OFF_RECORD[case]
    change(host)
    n = len(host.k.log)
    before = None if case == "the record is missing" or "cannot be read" in case and "beside" not in case else host.state()
    rc, out, err = host.review(user=user)
    assert rc == 2 and why in out, out + err
    assert out.startswith("REVIEW ONLY: REFUSED") and "Nothing was read from the exchange and nothing was stored" in out
    assert len(host.k.log) == n and not SECRET.search(out + err)
    if before is not None:
        assert host.state() == before
    if case == "the record is missing":
        assert not host.new_db.exists()                               # never made again in its place


# ------------------------------------------------------------------------------------------------- Stage A
def _edit_stage_a(role, **changes):
    def change(host):
        def fn(led):
            rec = json.loads(led.get_meta(f"stage_a:{role}"))
            rec.update({k: (v(rec) if callable(v) else v) for k, v in changes.items()})
            led.set_meta(f"stage_a:{role}", json.dumps(rec))
        host.write(fn)
    return change


STAGE_A = {
    "execution key: none on record": (("data",), None, "Stage A (read-only production check) of the execution key"),
    "data key: none on record": (("execution",), None, "Stage A (read-only production check) of the data key"),
    "execution key: older than 24 hours": (None, _edit_stage_a("execution", ts=lambda r: r["ts"] - prodread.MAX_AGE_MS - 60_000), "older than 24 hours"),
    "data key: older than 24 hours": (None, _edit_stage_a("data", ts=lambda r: r["ts"] - prodread.MAX_AGE_MS - 60_000), "older than 24 hours"),
    "data key: before the record's claim": (None, _edit_stage_a("data", ts=lambda r: r["ts"] - 3_600_000), "before this ledger became"),
    "data key: failed": (None, _edit_stage_a("data", passed=False), "has not passed"),
    "data key: of another key": (None, _edit_stage_a("data", key_fingerprint="0123456789ab"), "checked another key"),
    "execution key: of another lock": (None, _edit_stage_a("execution", key_subaccount_lock=3), "checked another execution key"),
}


@pytest.mark.parametrize("case", sorted(STAGE_A))
def test_both_keys_stage_a_must_be_on_record_fresh_and_of_these_keys(tmp_path, monkeypatch, case):
    stage_a, change, why = STAGE_A[case]
    host = Host(tmp_path, monkeypatch, **({"stage_a": stage_a} if stage_a else {}))
    if case == "data key: before the record's claim":
        def fn(led):                                                  # the claim moved later than the data key's Stage A
            mk = json.loads(led.get_meta(sbr.META))
            led.set_meta(sbr.META, json.dumps(dict(mk, claimed_ts=json.loads(led.get_meta("stage_a:data"))["ts"] + 1)))
            rec = json.loads(led.get_meta("stage_a:execution"))
            led.set_meta("stage_a:execution", json.dumps(dict(rec, ts=rec["ts"] + 2)))
        host.write(fn)
    if change:
        change(host)
    n = len(host.k.log)
    out = refused(host)
    assert why in out, out
    local = case != "execution key: of another lock"                  # refused before the first request
    assert (len(host.k.log) == n) is local
    assert not [x for x in host.k.log[n:] if x[0] == EXEC and x[2] != "/portfolio/balance"]


# ------------------------------------------------------------------------------------------------- spent attempts
def test_after_a_filled_stage_b_the_review_refuses_and_reads_nothing(host):
    rc, out = host.attempt()
    assert rc == 0, out
    n = len(host.k.log)
    msg = refused(host)
    assert "Stage B was attempted on this record" in msg and "1 order(s) on record" in msg and "1 fill(s)" in msg
    assert "a Stage B proof" in msg and "1 witness line(s)" in msg and len(host.k.log) == n


def test_after_an_unfilled_stage_b_the_review_refuses_too(host):
    host.k.asks[host.T] = []                                          # nothing to buy: the IOC fills nothing
    rc, out = host.attempt()
    n = len(host.k.log)
    msg = refused(host)
    assert "Stage B was attempted on this record" in msg and "1 order(s) on record" in msg and len(host.k.log) == n


def test_after_an_order_whose_answer_was_lost_the_review_refuses(host):
    host.k.lose_ack_after_create = True
    host.attempt()
    msg = refused(host)
    assert "Stage B was attempted on this record" in msg and "unresolved order(s)" in msg


def test_a_witness_line_without_its_reservation_counts_as_an_attempt(host):
    sbr.witness(str(host.new_dir), run_id="pc-2222222222222222", intent_id="i-1", client_order_id="c-1", ts=1)
    msg = refused(host)
    assert "1 witness line(s)" in msg and "does not hold" in msg


def test_an_execute_stopped_before_its_reservation_spends_no_attempt_so_the_review_runs(host):
    host.switch(True)
    host.on()
    rc, p = host.preview_now()
    assert rc == 0
    rc, out, err = host.execute("kt-exec", p["approval_phrase"])
    assert '"reason": "stop_switch"' in out and '"submitted": false' in out, out + err   # both STOPs set: nothing reserved
    host.switch(False)
    assert host.armed() == (0, 1)                                     # the approval is used up; no attempt was made
    rc, out, err = host.review()
    assert rc == 0, out + err


def test_an_expired_approval_is_not_armed_and_the_review_runs(host):
    host.switch(True)
    host.on()
    assert host.preview_now()[0] == 0
    host.switch(False)
    host.write(lambda led: led.db.execute("UPDATE authorizations SET expires_ts = ?", (led.now() - 1,)))
    assert host.armed() == (0, 1)
    rc, out, err = host.review()
    assert rc == 0, out + err


# ------------------------------------------------------------------------------------------------- the terms
def _position(host):
    o = host.k._order(host.k.user, 0, host.T, "web-pos", "executed", D("1"), D("1"))
    host.k.fills.append(dict(fill_id="f-pos", order_id=o["order_id"], ticker=host.T, count_fp="1.00", outcome_side="yes"))


TERMS = {
    "a crypto ticker": (dict(ticker="KXBTC15M-27JAN010015-15"), None, "crypto"),
    "a fraction of a contract": (dict(count="0.5"), None, "whole"),
    "over the $5 ceiling": (dict(count="100"), None, "ceiling"),
    "a side that is neither yes nor no": (dict(side="maybe"), None, "side"),
    "a position on the market": ({}, _position, "position"),
    "a resting order on the market (made on the website)": ({}, lambda h: h.k.website_order(h.T, status="resting"), "resting"),
    "a market that is not active": ({}, lambda h: h.k.market.update(status="closed"), "not open for trading"),
    "a fee rule not marked verified": ({}, lambda h: h.cfg.write_text(h.cfg.read_text().replace(
        'series = "KXHIGHNY"\ntaker_rate = "0.07"\nsource = "test"\nas_of = "2026-12-01"\nverified = true',
        'series = "KXHIGHNY"\ntaker_rate = "0.07"\nsource = "test"\nas_of = "2026-12-01"\nverified = false')), "verified"),
}


@pytest.mark.parametrize("case", sorted(TERMS))
def test_terms_a_preview_would_refuse_the_review_refuses_and_nothing_is_written(host, case):
    kw, change, why = TERMS[case]
    if change:
        change(host)
    msg = refused(host, **kw)
    assert why in msg.lower(), msg


# ------------------------------------------------------------------------------------------------- the binding
BINDING = {
    "the execution key was revoked": (lambda h: h.k.delete_key(EXEC), "execution key refused"),
    "the execution key can do more than trade": (lambda h: setattr(h.k.keys[EXEC], "scopes", ["read", "write"]), "execution key refused"),
    "the execution key has no lock": (lambda h: setattr(h.k.keys[EXEC], "lock", ABSENT), "execution key refused"),
    "the key list is forbidden": (lambda h: h.k.faults.update({(DATA, "GET", "/api_keys"): 403}), "execution key refused"),
    "the execution key's own read is forbidden": (lambda h: h.k.faults.update({(EXEC, "GET", "/portfolio/balance"): 403}), "refused"),
    "the exchange is rate limiting": (lambda h: h.k.faults.update({("*", "GET", "/series/KXHIGHNY"): 429}), "rate"),
}


@pytest.mark.parametrize("case", sorted(BINDING))
def test_a_binding_or_read_that_cannot_be_proven_refuses_and_nothing_broader_is_tried(host, case):
    change, why = BINDING[case]
    change(host)
    n = len(host.k.log)
    msg = refused(host)
    assert why in msg.lower() or why in msg, msg
    made = signed(host.k.log[n:])
    assert made == expect(PREVIEW, host.T)[:len(made)]               # a prefix of the preview's reads, nothing else
    assert EXEC not in msg and keyscope.fingerprint(EXEC) not in msg and keyscope.fingerprint(DATA) not in msg


# ------------------------------------------------------------------------------------------------- during the review
def test_a_guard_that_changes_during_the_reads_refuses_at_the_recheck(host):
    def drop_stop():
        (host.new_dir / "STOP").unlink()
    host.transport = During(host.k, "/series/", drop_stop)
    msg = refused(host, keep=("rows", "config", "pointer", "engine"))
    assert "after the reads" in msg and "sender's STOP switch" in msg and len(host.k.log) >= 5


def test_stage_b_switched_on_during_the_reads_refuses_at_the_recheck(host):
    host.transport = During(host.k, "/portfolio/positions", lambda: host.switch(True))
    msg = refused(host, keep=("rows", "files", "pointer", "engine"))
    assert "after the reads" in msg and "Stage B is switched on" in msg


def test_while_a_review_runs_no_writer_can_open_the_record_but_disarm_still_runs(host):
    seen = {}

    def try_writers():
        try:
            L.Ledger(str(host.new_db), writer=True)
        except L.SingleWriterError as e:
            seen["writer"] = str(e)
        rc, out, err = host.run("kt-exec", "prod", "read-check", "--key", "data", "--ticker", host.T)
        seen["stage_a"] = (rc, err)
        seen["disarm"] = host.run("kt-exec", "disarm")[0]
    host.transport = During(host.k, "/series/", try_writers)
    rc, out, err = host.review()
    assert rc == 0, out + err
    assert "another writer" in seen["writer"] and seen["stage_a"][0] == 2 and seen["disarm"] == 0


def test_a_writer_holding_the_record_refuses_the_review_and_two_reviews_can_run_at_once(host):
    gc.collect()
    w = L.Ledger(str(host.new_db), writer=True)
    n = len(host.k.log)
    assert "another kt command holds" in refused(host) and len(host.k.log) == n
    w.close()
    fd = cli._record_read_lock(str(host.new_db))                       # another review, holding the record's lock shared
    try:
        rc, out, err = host.review()
        assert rc == 0, out + err
    finally:
        os.close(fd)


@pytest.mark.parametrize("fault", [TimeoutError("cut off"), KeyboardInterrupt()])
def test_an_interrupted_review_leaves_nothing_behind(host, fault):
    def interrupt():
        raise fault
    host.transport = During(host.k, "/portfolio/positions", interrupt)
    before = host.state()
    if isinstance(fault, KeyboardInterrupt):
        with pytest.raises(KeyboardInterrupt):
            host.review()
    else:
        rc, out, _ = host.review()
        assert rc == 2 and "Nothing was stored" in out and "every one a read" in out
    assert host.state() == before and host.armed() == (0, 0)
    gc.collect()
    L.Ledger(str(host.new_db), writer=True).close()                     # its lock was let go
    host.transport = host.k
    assert host.review()[0] == 0


# ------------------------------------------------------------------------------------------------- no way to an order
def test_nothing_in_a_review_can_be_executed_even_after_stage_b_is_switched_on(host):
    rc, out, err = host.review()
    assert rc == 0 and not SECRET.search(out + err)
    host.switch(True)
    host.on()                                                         # switched on in the record as well
    host.stops(False)
    for phrase in ("APPROVE pc-0000000000000000 0000000000000000", ""):
        rc, out, err = host.execute("kt-exec", phrase)
        assert rc == 2 and "no Stage B approval is armed" in out + err and host.term.asked == [], out + err
    assert not [x for x in host.k.log if x[1] != "GET"] and host.armed() == (0, 0)
    gc.collect()
    led = L.Ledger(str(host.new_db), readonly=True)
    assert led.intents() == [] and sbr.witness_entries(str(host.new_dir)) == []
    led.close()


def test_the_review_client_has_no_write_and_its_clients_refuse_anything_but_a_previews_reads():
    calls = []

    def transport(method, host, path, headers, body, handoff=None):
        calls.append((method, path))
        return 500, b"{}"
    data = kc.KalshiClient("prod", "prod-key-a-sub0", DATA, lambda m: "sig", transport=transport)
    ex = kc.KalshiClient("prod", "prod-key-b-sub0", EXEC, lambda m: "sig", transport=transport, key_role="execution", data_key_id=DATA)
    api = kc.ReviewClient(data, ex)
    assert not any(hasattr(api, n) for n in ("create_order", "bind_permit", "open_write_gate", "cancel_order"))
    req = OrderRequest(ticker="KXHIGHNY-27JAN01-T50", book_side="bid", yes_price=D("0.05"), count=D("1"), client_order_id="c-1")
    for c in (data, ex):
        with pytest.raises(PermitError):
            c.create_order(req)
        with pytest.raises(PermitError):
            c.open_write_gate({"passed": True})
        with pytest.raises(PermitError):
            c.bind_permit(object())
        with pytest.raises(PermitError):
            c._call("POST", kc.ORDERS_PATH, body={})
    for c, path in ((data, kc.API_PREFIX + "/portfolio/fills"), (data, kc.API_PREFIX + "/markets/X/orderbook"),
                    (data, kc.API_PREFIX + "/account/limits"), (data, kc.API_PREFIX + "/portfolio/settlements"),
                    (data, kc.API_PREFIX + "/portfolio/balance/x"), (data, kc.API_PREFIX + "/portfolio/subaccounts/balances"),
                    (ex, kc.API_PREFIX + "/api_keys"), (ex, kc.API_PREFIX + "/portfolio/orders"), (ex, kc.API_PREFIX + "/markets/X")):
        with pytest.raises(PermitError):
            c._call("GET", path)
    for c in (data, ex):                                                # no money is moved, by either key
        with pytest.raises(PermitError):
            c._call("POST", kc.API_PREFIX + "/portfolio/intra_exchange_instance_transfer", body={})
    assert calls == []                                                  # refused before signing: nothing reached the transport
    with pytest.raises(kc.ExchangeError):
        api.get_market("KXHIGHNY-27JAN01-T50")                         # a permitted read does reach it
    assert calls == [("GET", kc.API_PREFIX + "/markets/KXHIGHNY-27JAN01-T50")]
    # The data key's one balance read is a preview's read since the exchange-shard check: the available balance on the
    # market's shard, which alone pays an order sent through the API. It reaches the transport, as a GET, with the shard.
    del calls[:]
    with pytest.raises(kc.ExchangeError):
        api.get_balance(exchange_index=2)
    assert calls == [("GET", kc.BALANCE_PATH + "?subaccount=0&exchange_index=2")]


def test_the_review_refuses_a_ledger_opened_for_writing_or_a_client_that_can_write(tmp_path):
    led = L.Ledger(str(tmp_path / "prodcheck.db"), writer=True)
    with pytest.raises(prodcheck.CheckRefused, match="opened to be written"):
        prodcheck.review(object(), led, None, ticker="T", side="yes", count="1", limit="0.05", account="a", guard=lambda: [])
    led.close()
    ro = L.Ledger(str(tmp_path / "prodcheck.db"), readonly=True)

    class Writes:
        def create_order(self, req):
            raise AssertionError("never called")
    with pytest.raises(prodcheck.CheckRefused, match="cannot write"):
        prodcheck.review(Writes(), ro, None, ticker="T", side="yes", count="1", limit="0.05", account="a", guard=lambda: [])
    ro.close()


def test_the_review_needs_the_execution_settings_as_a_preview_does():
    a = cli.parser().parse_args(["prodcheck", "review", "--ticker", "T", "--side", "yes", "--count", "1", "--limit", "0.05"])
    assert cli.needs_execution_settings(a)
    a = cli.parser().parse_args(["prodcheck", "review-proof"])
    assert not cli.needs_execution_settings(a)                         # the proof's review stays as it was: no key


def test_a_reviews_output_names_no_key_account_or_user_of_the_exchange(host):
    gc.collect()
    led = L.Ledger(str(host.new_db), readonly=True)
    user = led.get_meta("exchange_user_id")
    led.close()
    secrets = [DATA, EXEC, keyscope.fingerprint(DATA), keyscope.fingerprint(EXEC), f"prod-key-{keyscope.fingerprint(DATA)}-sub0",
               f"prod-key-{keyscope.fingerprint(EXEC)}-sub0", "user-A"]
    assert user == "user-A"
    rc, out, err = host.review()
    assert rc == 0 and not [s for s in secrets if s in out + err]
    host.k.keys[EXEC].scopes = ["read", "write"]                        # a refusal that would name the key
    rc, out, err = host.review()
    assert rc == 2 and not [s for s in secrets if s in out + err]
    redact = cli._redactor()
    assert redact("APPROVE pc-0123456789abcdef 0123456789abcdef") == "[redacted]"
