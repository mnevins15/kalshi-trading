"""The isolated sender (`modes/sender.py`) in this process: the REAL sender over a REAL Unix socket, its peer (the
evaluator's half of the link) played by the test, the two keys' clients over the in-process mock exchange
(`twokeys.pair`). What reaches the exchange is counted at the exchange (`MockExchange.create_calls`).

These are mocks of the transports, not of the sender: every refusal here is the sender's own code. The process
boundaries, the TLS stand-in of the exchange and the disposable keys are in `test_sender_e2e.py`."""
from __future__ import annotations

import json
import os
import queue
import signal
import threading
import time
from decimal import Decimal as D

import pytest
import test_pilot_live as tpl
from kit import MS, Interrupted, signal_that_can_start_no_thread

from kalshi_trading import engine as E
from kalshi_trading import guards, stopping
from kalshi_trading import ledger as L
from kalshi_trading.engine import NotYet
from kalshi_trading.kalshi_client import BalanceSpacing
from kalshi_trading.modes import evaluator as evm
from kalshi_trading.modes import handoff, link, pilot, pilot_keys, pilot_live, prodcheck, sender, shadow
from kalshi_trading.strategy_a import lookback

BTC = tpl.BTC
PIN = f"strategy-a-v1 outer={tpl.DIGEST[:16]} config=made-up model=made-up"


@pytest.fixture
def gates(monkeypatch):
    """The gates whose own tests are elsewhere, met by stand-ins: parity (none of it exists in CI) and Stage B
    (test_stages). The process stays offline (KT_OFFLINE=1): the sender needs no network here, and the transports are
    fakes. The look-backs are the frozen ones: the published coverage below meets them, or the test says otherwise."""
    monkeypatch.setattr(shadow, "parity_blocker", lambda artifacts_dir, pin: None)
    monkeypatch.setattr(prodcheck, "stage_b_passed", lambda led: True)
    # Stage B's proof checked against the exchange (its own tests: test_stage_b_proof.py, which runs it in the sender)
    monkeypatch.setattr(prodcheck, "recheck_before_pilot", lambda api, state_dir, *, moment, clock=None: {"verdict": "valid", "stand_in": moment})


@pytest.fixture(autouse=True)
def undumpable_calls(monkeypatch):
    """The sender makes its process non-dumpable before it reads anything but its approval (`guards.undumpable`,
    Prompt 22). Here the sender runs in the test's own process, which stays as it is: the call is recorded instead.
    The real call, in a process of its own, is tested by test_undumpable.py and made by every sender of
    test_sender_e2e.py."""
    calls = []
    monkeypatch.setattr(guards, "undumpable", lambda: calls.append("undumpable"))
    return calls


class World(tpl.PilotWorld):
    """`PilotWorld`'s records, and what the feed owner publishes for the sender: the eight markets, the history and
    the evaluator's own coverage of every look-back from hours before the market."""

    def __init__(self, tmp_path, **kw):
        super().__init__(tmp_path, **kw)
        self.published = os.path.join(self.state, "published")
        self.sock = str(tmp_path / "p.sock")
        self.approval = str(tmp_path / "approval")
        self.publish()

    def coverage(self, **over):
        since = {s: (self.open_s - 4 * 3600) * 1000 for s in lookback.REQUIRED}
        since.update(over)
        return since

    def publish(self, *, evaluator=None, at_ms=None, **cov):
        snap = dict(started_ms=self.clock() - 5 * 3600 * 1000, pid=os.getpid(), fault=None, model_pin=PIN, received_unbroken_from_ms=self.coverage(**cov),
                    latest_break_ms={}, restarts={}, handed_over=None)
        if evaluator is not None:
            snap.update(evaluator)
        evm.publish(self.published, now_ms=self.clock() if at_ms is None else at_ms, owner={"pid": os.getpid(), "run_id": "shadow-x"},
                    evaluator=snap, shadow_ev=pilot_live.shadow_evidence(self.state, self.clock() // 1000),
                    history=dict(blockers=[], history=dict(tpl.WHOLE_HISTORY)), control_path=self.control)

    def where(self, **kw):
        return dict(state_dir=self.state, feed_state_dir=self.state, published_dir=self.published, artifacts_dir=self.art,
                    connect_api=self.connect_api, fees=self.fees, enabled=True, socket_path=self.sock, clock=self.clock, **kw)

    def preview(self, **kw):
        return sender.preview(ticker=BTC, **self.where(**kw))

    def approve(self, phrase: str) -> str:
        fd = os.open(self.approval, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as fh:
            fh.write(phrase + "\n")
        return self.approval

    def run(self, p, *, phrase=None, **kw):
        kw.setdefault("handover_within_s", 10.0)
        kw.setdefault("mono", self.mono)
        kw.setdefault("signals", False)
        self.mono.go_on()                          # the made-up timeline begins with the sender (`kit.HeldMono`)
        return sender.run(run_id=p["run_id"], approval_file=self.approve(phrase or p["approval_phrase"]), peer_uid=os.getuid(),
                          say=lambda line: None, **self.where(**kw))

    def open_market(self):
        self.ex.set_status(BTC, "active")
        self.ex.set_book(BTC, yes_asks=[(D("0.50"), D("10"))])


class Peer(threading.Thread):
    """The evaluator's half of the link, played by the test: it connects, answers the hello, sends a health line every
    quarter-second, and sends the instructions put in `todo` (each a dict of fields over a valid order for a second,
    or a callable given this peer). It records every message the sender sends.

    `hold=True`: each instruction is sent at the moment its `decided_ms` names, as the evaluator sends it, and the
    world's clock is held still from then until the sender's outcome for it (`kit.HeldMono`); nothing else is taken from
    `todo` meanwhile. Every instruction gets an outcome (`_Armed._act`, `_record`); a hold ends after 10 s regardless."""

    def __init__(self, w: World, *, accept=True, answer=None, health=True, opens=True, hold=False):
        super().__init__(daemon=True)
        self.w, self.accept, self.answer, self.healthy, self.opens = w, accept, answer, health, opens
        self.hold, self.holding, self.hold_until = hold, None, 0.0
        self.todo: queue.Queue = queue.Queue()
        self.got: list = []
        self.hello = None
        self.ep = None
        self.quit = threading.Event()
        self.error = None

    def order(self, second_s: int, **over) -> dict:
        ts = second_s * 1000
        m = {"v": link.VERSION, "type": "order", "session": self.hello["session"], "run_id": self.hello["run_id"], "ticker": self.hello["ticker"],
             "decision_ts": ts, "decided_ms": ts + 20, "deadline_mono_ns": ts * MS - self.w.clock.offset_ns + handoff.HANDOFF_CEILING_MS * MS,
             "side": "yes", "count": "1", "limit": "0.60", "fair_value": "0.66"}
        m.update(over)
        return m

    def health(self, ok=True, why=None, brk=None) -> dict:
        s = self.w.clock() // 1000 * 1000
        return {"v": link.VERSION, "type": "health", "session": self.hello["session"], "second": s, "ok": ok, "why": why, "break": brk,
                "mono_ns": self.w.mono()}

    def outcomes(self) -> list:
        return [m for m in self.got if m["type"] == "outcome"]

    def run(self):
        try:
            end = time.monotonic() + 20
            while self.ep is None:
                while not os.path.exists(self.w.sock) and time.monotonic() < end and not self.quit.is_set():
                    time.sleep(0.01)
                try:
                    self.ep = link.connect(self.w.sock, timeout_s=2.0)
                except OSError:                # its file is there a moment before the sender listens on it: asked again, as the evaluator does
                    if time.monotonic() >= end or self.quit.is_set():
                        raise
                    time.sleep(0.01)
            while self.hello is None and time.monotonic() < end:
                for m in self.ep.wait(0.1):
                    self.got.append(m)
                    self.hello = m if m["type"] == "hello" else self.hello
            if self.answer is not None:
                self.ep.send(self.answer(self))
            elif self.accept:
                self.ep.send({"v": link.VERSION, "type": "accept", "session": self.hello["session"],
                              "evaluator": {"started_ms": 0, "pid": os.getpid(), "model_pin": PIN, "received_unbroken_from_ms": self.w.coverage()}})
            else:
                self.ep.send({"v": link.VERSION, "type": "refuse", "why": "input coverage: test"})
            opened, beat = False, 0.0
            while not self.quit.is_set() and self.ep.closed is None:
                if self.opens and not opened and self.w.clock() >= self.w.open_s * 1000:
                    self.w.open_market()
                    opened = True
                if self.healthy and time.monotonic() >= beat:
                    self.ep.send(self.health())
                    beat = time.monotonic() + 0.25
                try:
                    item = self.todo.get_nowait() if self.holding is None else None
                except queue.Empty:
                    item = None
                if item is not None:
                    msg = item(self) if callable(item) else self.order(**item)
                    if msg is not None:
                        if self.hold and msg.get("type") == "order":
                            while self.w.clock() < msg["decided_ms"] and not self.quit.is_set():
                                time.sleep(0.001)                 # sent when its evaluator would send it
                            self.w.mono.hold()
                            self.holding, self.hold_until = msg["decision_ts"], time.monotonic() + 10
                        self.ep.send(msg)
                got = self.ep.wait(0.02)
                self.got += got
                if self.holding is not None and (time.monotonic() > self.hold_until or
                                                 any(m["type"] == "outcome" and m["decision_ts"] == self.holding for m in got)):
                    self.w.mono.release()
                    self.holding = None
        except Exception as e:  # noqa: BLE001
            self.error = e
        finally:
            if self.holding is not None:
                self.w.mono.release()
                self.holding = None


class Box(dict):
    """What the sender's thread came back with: `out`, or the `error` it raised. A test that reads `out` where the sender
    refused is told why."""

    def __missing__(self, key):
        raise AssertionError(f"the sender refused or failed: {self.get('error')!r}") from self.get("error")


def start(w: World, p, peer: Peer, **kw):
    """The sender in a thread (`sender.run`, everything as on the server but the transports), its peer in another."""
    box = Box()

    def go():
        try:
            box["out"] = w.run(p, **kw)
        except BaseException as e:  # noqa: BLE001
            box["error"] = e
    t = threading.Thread(target=go, daemon=True)
    t.start()
    peer.start()
    return t, box


def at_open(w: World, plus_s: float = 0.0):
    while w.clock() < w.open_s * 1000 + plus_s * 1000:
        time.sleep(0.01)


def finish(w, t, box, peer, *, within_s=15.0):
    t.join(within_s)
    peer.quit.set()
    peer.join(2)
    assert not t.is_alive(), "the sender did not end"
    assert peer.ep is not None or not isinstance(peer.error, ConnectionError), f"the test's own evaluator never connected: {peer.error!r}"
    return box


def in_the_main_thread(w: World, p, peer: Peer, *, second_s: int) -> dict:
    """The sender where its signal handlers are set, with one instruction, for `second_s`."""
    threading.Thread(target=lambda: at_open(w, second_s - w.open_s) or peer.todo.put(dict(second_s=second_s)), daemon=True).start()
    peer.start()
    try:
        return w.run(p, signals=True)
    finally:
        peer.quit.set()
        peer.join(2)


def blocks(w) -> list:
    led = L.Ledger(os.path.join(w.state, "pilot.db"), readonly=True)
    try:
        return [(r["reason"], r["detail"]) for r in led.blocked()]
    finally:
        led.close()


def journal(w, kind) -> list:
    led = L.Ledger(os.path.join(w.state, "pilot.db"), readonly=True)
    try:
        return [json.loads(r["body"]) for r in led.db.execute("SELECT body FROM journal WHERE kind=? ORDER BY id", (kind,))]
    finally:
        led.close()


# ------------------------------------------------------------------------------------------ the positive path
def test_one_valid_instruction_is_sent_once_by_the_sender_itself_and_the_market_is_reconciled(tmp_path, gates):
    w = World(tmp_path)
    p = w.preview()
    assert p["isolated_sender"]["decides"] is False and p["isolated_sender"]["signs_for_others"] is False
    assert w.open_s * 1000 - w.clock() == 5_000                                   # however long the preparation took (`kit.HeldMono.go_on`)
    peer = Peer(w, hold=True)                                                     # sent at its decision, the clock held (`HeldMono`)
    t, box = start(w, p, peer)
    at_open(w, 1.0)
    peer.todo.put(dict(second_s=w.open_s + 1))
    end = time.monotonic() + 10
    while not peer.outcomes() and time.monotonic() < end:
        time.sleep(0.02)
    peer.todo.put(lambda pr: {"v": link.VERSION, "type": "done", "session": pr.hello["session"], "result": None})
    box = finish(w, t, box, peer)
    assert "error" not in box, box.get("error")
    out = box["out"]
    assert w.ex.create_calls == 1 and out["orders_sent"] == 1, json.dumps(dict(out=out, blocked=blocks(w)), default=str)[:6000]
    o = peer.outcomes()[0]
    assert o["status"] == L.FILLED and D(o["filled"]) == 1 and o["intent_id"]
    assert o["timing"]["received_after_ms"] >= 0 and o["timing"]["margin_at_receipt_ms"] > 0
    assert out["reconciled"] and not out["unresolved"] and out["pilot_stopped"] == "process_ended"
    assert out["sender"]["submitted_to_the_engine"] == 1 and out["sender"]["late_at_the_sender"] == 0
    # the order: the rule's own limit, one contract, immediate-or-cancel, signed by the execution key alone
    assert [c for r, c in w.calls if c == "create_order"] == ["create_order"] and all(r == "execution" for r, c in w.calls if c == "create_order")
    hand = out["handoff"]
    assert hand["handed_over"] == 1 and hand["refused"] == 0
    # nothing re-arms: the ledger is used, the authorization revoked, a second process refused
    with pytest.raises(pilot.PilotBlocked, match="already been used"):
        w.run(p)
    assert not os.path.exists(w.approval)                                       # the one-time approval file is gone each time


def test_the_sender_reports_the_fill_price_so_the_evaluator_can_account_for_a_market_whose_result_is_listed(tmp_path, gates):
    """Found by the continuous rehearsal (tests/test_btc_continuous.py): the sender's outcome carried no price, so the
    evaluator's account of the pilot's market, once the market's result was listed, failed on the first filled order
    (`measure.opp_pnl`) and ended the feed owner, after the pilot itself had stopped and been reconciled. The outcome
    now carries the average price of the order's fills, read from the sender's own ledger."""
    from kalshi_trading import measure
    w = World(tmp_path)
    p = w.preview()
    peer = Peer(w, hold=True)
    t, box = start(w, p, peer)
    at_open(w, 1.0)
    peer.todo.put(dict(second_s=w.open_s + 1))
    end = time.monotonic() + 10
    while not peer.outcomes() and time.monotonic() < end:
        time.sleep(0.02)
    peer.todo.put(lambda pr: {"v": link.VERSION, "type": "done", "session": pr.hello["session"], "result": None})
    box = finish(w, t, box, peer)
    assert "error" not in box, box.get("error")
    o = peer.outcomes()[0]
    led = L.Ledger(os.path.join(w.state, "pilot.db"), readonly=True)
    try:
        row = led.intent(o["intent_id"])
    finally:
        led.close()
    filled = D(row["filled_count"])
    assert o["status"] == L.FILLED and filled == 1 and D(o["filled"]) == filled
    assert o["avg_price"] is not None and D(o["avg_price"]) == D(row["actual_cost"]) / filled, o
    # the evaluator's account of the market once its result is listed (what ended the feed owner before)
    live = evm.LiveSession(peer.ep, peer.hello, mono_of=lambda ts: 0)
    order = peer.order(second_s=w.open_s + 1)
    assert o["decision_ts"] == order["decision_ts"]
    live.sent[order["decision_ts"]] = order
    live.on_message(o)
    for result, payoff in (("yes", 1), ("no", 0)):
        m = measure.compare({}, {}, live.opportunities(), {order["ticker"]: result})
        assert m["actual"]["net_pnl"] == filled * (payoff - D(o["avg_price"])) - D(o["fee"]), (result, m["actual"])


def test_the_sender_s_preview_and_arm_prove_the_binding_and_the_hand_over_needs_the_evaluator_s_acceptance(tmp_path, gates):
    w = World(tmp_path)
    p = w.preview()
    peer = Peer(w, accept=False)                                                 # the evaluator refuses: its own coverage, say
    t, box = start(w, p, peer)
    box = finish(w, t, box, peer)
    assert isinstance(box.get("error"), pilot.PilotBlocked) and "the evaluator refused the hand-over" in str(box["error"])
    assert w.ex.create_calls == 0 and journal(w, "handover_refused")
    led = L.Ledger(os.path.join(w.state, "pilot.db"), readonly=True)
    try:
        assert led.get_meta("pilot_armed") is None                               # nothing was armed
        row = led.db.execute("SELECT * FROM authorizations WHERE run_id=?", (p["run_id"],)).fetchone()
        assert row["revoked_ts"] is not None and row["consumed_ts"] is None
    finally:
        led.close()
    with pytest.raises(pilot.PilotBlocked):                                     # revoked: a new preview proves everything again
        w.run(p)


def test_an_arm_that_became_too_late_in_the_hand_over_says_that_its_authorization_is_ended_and_ends_it(tmp_path, gates, monkeypatch):
    """In time when the sender starts, too late once the evaluator has accepted: the owner is not told that it stays unused."""
    w, real, asked = World(tmp_path), pilot_live._refuse_late_arm, []
    p = w.preview()

    def at_the_arm(stored, now_ms, *then):
        asked.append(then)
        return real(stored, stored["end_ts"] - pilot.MARKET_LIFE_MS - 1 if len(asked) == 2 else now_ms, *then)
    monkeypatch.setattr(pilot_live, "_refuse_late_arm", at_the_arm)
    peer = Peer(w)
    t, box = start(w, p, peer)
    box = finish(w, t, box, peer)
    said = str(box.get("error"))
    assert said.startswith("arm refused: too late to arm: the market opens in 1 ms") and said.endswith(pilot_live.ENDED) and asked == [(), (pilot_live.ENDED,)]
    led = L.Ledger(os.path.join(w.state, "pilot.db"), readonly=True)
    try:
        row = led.db.execute("SELECT * FROM authorizations WHERE run_id=?", (p["run_id"],)).fetchone()
        assert row["revoked_ts"] is not None and row["consumed_ts"] is None and led.get_meta("pilot_armed") is None and w.ex.create_calls == 0
    finally:
        led.close()


def test_a_fee_change_listed_after_the_preview_refuses_the_arm_and_nothing_is_armed(tmp_path, gates):
    """The market's scheduled fee changes are read at the preview and again at the arm, with the data key
    (`pilot.fee_terms`; tests/test_fee_evidence.py from the documented JSON). One after the close is shown and allowed;
    one listed after the preview, inside the market's life, refuses the arm: nothing armed, nothing sent, the
    authorization revoked."""
    import datetime as dt

    def iso(s):
        return dt.datetime.fromtimestamp(s, tz=dt.timezone.utc).isoformat().replace("+00:00", "Z")
    w = World(tmp_path)
    event = w.ex.get_market(BTC).event
    later = {"id": "s-after", "series_ticker": "KXBTC15M", "fee_type": "quadratic", "fee_multiplier": 2, "scheduled_ts": iso(w.close_s + 3600)}
    w.ex.series_fee_changes.append(later)
    p = w.preview()
    ev = p["fee_evidence"]
    assert ev["terms"] == {"fee_type": "quadratic", "fee_multiplier": "1", "source": "series"} and ev["fee_waiver"] == "none shown"
    assert ev["scheduled_changes"]["before_close"] == "none" and [g["id"] for g in ev["scheduled_changes"]["after_close"]] == ["s-after"]
    assert [c for c in w.calls if c[1] == "fee_changes"] == [("data", "fee_changes")]          # the data key, once at the preview
    w.ex.event_fee_changes.append({"id": "e-inside", "event_ticker": event, "series_ticker": "KXBTC15M", "fee_type_override": "quadratic",
                                   "fee_multiplier_override": D("0.5"), "scheduled_ts": iso(w.close_s - 60)})
    peer = Peer(w)
    t, box = start(w, p, peer)
    box = finish(w, t, box, peer)
    err = box.get("error")
    assert isinstance(err, pilot.PilotBlocked) and "arm refused: fee changes: a event fee change (e-inside) is scheduled before this market closes" in str(err)
    assert w.ex.create_calls == 0 and [c for c in w.calls if c[1] == "fee_changes"] == [("data", "fee_changes")] * 2
    assert any("fee changes" in j["why"] for j in journal(w, "arm_refused"))
    led = L.Ledger(os.path.join(w.state, "pilot.db"), readonly=True)
    try:
        assert led.get_meta("pilot_armed") is None and led.intents() == []
        row = led.db.execute("SELECT * FROM authorizations WHERE run_id=?", (p["run_id"],)).fetchone()
        assert row["revoked_ts"] is not None and row["consumed_ts"] is None
    finally:
        led.close()


# ------------------------------------------------------------------------------------------ refusals before anything connects
def test_nothing_connects_while_the_published_evidence_or_the_evaluator_s_coverage_is_missing(tmp_path, gates):
    w = World(tmp_path)
    p = w.preview()
    n = w.connected
    w.publish(kalshi=(w.open_s - 600) * 1000)                                    # the index received unbroken for ten minutes only
    with pytest.raises(pilot.PilotBlocked, match="input coverage: the index"):
        w.run(p)
    os.remove(os.path.join(w.published, evm.EVIDENCE))
    with pytest.raises(pilot.PilotBlocked, match="published"):
        w.run(p)
    w.publish(at_ms=w.clock() - 91_000)                                          # older than 90 s
    with pytest.raises(pilot.PilotBlocked, match="not current"):
        w.run(p)
    w.publish(evaluator={"fault": "the strategy process failed"})
    with pytest.raises(pilot.PilotBlocked, match="faulted"):
        w.run(p)
    w.publish(evaluator={"handed_over": "KXBTC15M-OTHER"})
    with pytest.raises(pilot.PilotBlocked, match=r"already holds a market \(KXBTC15M-OTHER\)"):
        w.run(p)
    w.publish()
    with open(os.path.join(w.published, evm.CONTROL_SNAPSHOT), "ab") as fh:     # the control copy is not the one the evidence names
        fh.write(b"x")
    with pytest.raises(pilot.PilotBlocked, match="not the one its evidence names"):
        w.run(p)
    assert w.connected == n and w.ex.create_calls == 0                          # not one request, not one key loaded for any of them


def test_a_shadow_only_authority_or_a_rehearsal_preview_can_never_arm_the_sender(tmp_path, gates, monkeypatch):
    tpl.whole_history(monkeypatch)                                               # the in-process path's own preview reads the history itself
    w = World(tmp_path)
    n = w.connected
    with pytest.raises(pilot.PilotBlocked, match="unknown pilot run id|no preview"):
        sender.run(run_id="shadow-x", approval_file=w.approve("SHADOW shadow-x 0000"), peer_uid=os.getuid(), signals=False, **w.where())
    with monkeypatch.context() as m:                                             # the in-process path's own coverage refuses it (its process
        m.setattr(lookback, "REQUIRED", {})                                     # starts with the pilot): lifted for its preview alone
        old = tpl.PilotWorld.preview(w)                                          # a preview of the in-process path: not the sender's
    with pytest.raises(pilot.PilotBlocked, match="does not match this exact preview"):
        w.run(old)
    with pytest.raises(pilot.PilotBlocked, match="does not match this exact preview"):
        w.run(w.preview(), phrase="ARM wrong 0000")
    p = w.preview()
    with pytest.raises(pilot.PilotBlocked, match="in-process pilot"):            # and the in-process path refuses outside a test's stand-in feeds
        pilot_live.start(stop_file=os.path.join(w.state, "STOP"), run_id=p["run_id"], approval=p["approval_phrase"], state_dir=w.state,
                         artifacts_dir=w.art, connect_api=w.connect_api, fees=w.fees, enabled=True)
    assert w.ex.create_calls == 0
    assert w.connected - n == 3                                                  # the three previews; no run connected


def test_the_approval_file_is_read_once_removed_and_must_be_this_user_s_alone(tmp_path):
    path = str(tmp_path / "a")
    for mode, why in ((0o644, "readable by it alone"), (0o600, None)):
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
        os.write(fd, b"ARM pilot-x 0123456789abcdef\n")
        os.close(fd)
        os.chmod(path, mode)
        if why:
            with pytest.raises(pilot.PilotBlocked, match=why):
                sender.read_approval(path)
        else:
            assert sender.read_approval(path) == "ARM pilot-x 0123456789abcdef"
        assert not os.path.exists(path)                                          # removed, whatever followed
    os.symlink(str(tmp_path / "elsewhere"), path)
    with pytest.raises(pilot.PilotBlocked, match="cannot be read"):
        sender.read_approval(path)
    with open(path + "big", "w") as fh:
        fh.write("x" * 500)
    os.chmod(path + "big", 0o600)
    with pytest.raises(pilot.PilotBlocked, match="small regular file"):
        sender.read_approval(path + "big")


def test_in_production_the_sender_refuses_to_run_as_the_feed_owner_s_user(tmp_path, gates, monkeypatch):
    w = World(tmp_path)
    p = w.preview()
    monkeypatch.delenv("KT_OFFLINE")
    n = w.connected
    with pytest.raises(pilot.PilotBlocked, match="its own user"):
        w.run(p)
    assert w.connected == n


def test_one_sender_at_a_time_and_a_stop_switch_of_either_process_refuses_the_start(tmp_path, gates):
    w = World(tmp_path)
    p = w.preview()
    import fcntl
    with open(os.path.join(w.state, "sender.lock"), "a+") as held:
        fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with pytest.raises(pilot.PilotBlocked, match="another sender"):
            w.run(p)
    other = tmp_path / "feed"
    other.mkdir()
    (other / "STOP").write_text("stop\n")
    kw = w.where()
    kw["feed_state_dir"] = str(other)
    with pytest.raises(pilot.PilotBlocked, match="STOP"):
        sender.run(run_id=p["run_id"], approval_file=w.approve(p["approval_phrase"]), peer_uid=os.getuid(), signals=False, **kw)
    assert w.ex.create_calls == 0


# ------------------------------------------------------------------------------------------ instructions that never reach the exchange
@pytest.mark.parametrize("case", ["token", "market", "before_open", "not_whole", "limit", "count", "deadline_disagrees", "decided_late"])
def test_a_forged_replayed_or_malformed_instruction_ends_the_pilot_and_reaches_nothing(tmp_path, gates, case):
    w = World(tmp_path)
    p = w.preview()
    peer = Peer(w)
    t, box = start(w, p, peer)
    at_open(w, 1.2)
    s = w.open_s + 1
    bad = {"token": dict(session="f" * 32), "market": dict(ticker="KXBTC15M-27JAN051530-00"), "before_open": dict(second_s=w.open_s - 1),
           "not_whole": None, "limit": dict(limit="1.20"), "count": dict(count="-1"), "deadline_disagrees": None, "decided_late": None}[case]
    if case == "not_whole":
        peer.todo.put(lambda pr: dict(pr.order(s), decision_ts=s * 1000 + 500))
    elif case == "deadline_disagrees":
        peer.todo.put(lambda pr: dict(pr.order(s), deadline_mono_ns=pr.order(s)["deadline_mono_ns"] + 200 * MS))
    elif case == "decided_late":
        peer.todo.put(lambda pr: dict(pr.order(s), decided_ms=s * 1000 + 900))
    else:
        peer.todo.put(dict(second_s=bad.pop("second_s", s), **bad))
    box = finish(w, t, box, peer)
    out = box["out"]
    assert w.ex.create_calls == 0 and out["orders_sent"] == 0
    assert out["ended"].startswith("violation:") and journal(w, "instruction_refused")
    assert ("instruction_refused" in [r for r, _ in blocks(w)])


def test_a_replayed_or_earlier_instruction_is_refused_after_a_valid_one_and_nothing_is_sent_twice(tmp_path, gates):
    w = World(tmp_path)
    p = w.preview()
    peer = Peer(w, hold=True)
    t, box = start(w, p, peer)
    at_open(w, 1.0)
    peer.todo.put(dict(second_s=w.open_s + 1))
    end = time.monotonic() + 10
    while not peer.outcomes() and time.monotonic() < end:
        time.sleep(0.02)
    peer.todo.put(dict(second_s=w.open_s + 1))                                    # the same instruction again
    box = finish(w, t, box, peer)
    out = box["out"]
    assert w.ex.create_calls == 1 and out["orders_sent"] == 1
    assert "not later than the last instruction" in out["ended"]


# ------------------------------------------------------------------------------------------ the feed, the switch, the deadline
def test_a_brief_break_reported_after_the_hand_over_latches_and_no_later_healthy_line_undoes_it(tmp_path, gates):
    w = World(tmp_path)
    p = w.preview()
    peer = Peer(w)
    t, box = start(w, p, peer)
    at_open(w, 1.1)
    brk = {"source": "coinbase", "ts_ms": w.clock(), "kind": "down", "why": "a brief disconnect"}
    peer.todo.put(lambda pr: pr.health(ok=False, why="coinbase connection ended (down)", brk=brk))
    peer.todo.put(lambda pr: pr.health())                                          # healthy again at once
    peer.todo.put(dict(second_s=w.open_s + 2))
    box = finish(w, t, box, peer)
    out = box["out"]
    assert w.ex.create_calls == 0 and out["ended"].startswith("feed:") and "coinbase" in out["ended"]
    assert out["pilot_stopped"] == "process_ended" and out["reconciled"]


def test_no_health_line_for_two_and_a_half_seconds_ends_the_pilot(tmp_path, gates):
    w = World(tmp_path)
    p = w.preview()
    peer = Peer(w, health=False)
    t, box = start(w, p, peer)
    box = finish(w, t, box, peer, within_s=20)
    assert "error" not in box, repr(box.get("error"))
    assert box["out"]["ended"].startswith("feed: the evaluator's last health line came") and w.ex.create_calls == 0


def test_stop_set_while_an_order_s_checks_run_leaves_it_unsent_and_the_ledger_consistent(tmp_path, gates):
    w = World(tmp_path)
    p = w.preview()
    peer = Peer(w)
    real = w.ex.get_market

    def market_then_stop(ticker):
        if w.clock() >= w.open_s * 1000:
            open(os.path.join(w.state, "STOP"), "a").close()                      # set in the middle of the engine's checks
        return real(ticker)
    w.ex.get_market = market_then_stop
    t, box = start(w, p, peer)
    at_open(w, 1.2)
    peer.todo.put(dict(second_s=w.open_s + 1))
    box = finish(w, t, box, peer)
    out = box["out"]
    assert w.ex.create_calls == 0 and out["orders_sent"] == 0 and not out["unresolved"]
    led = L.Ledger(os.path.join(w.state, "pilot.db"), readonly=True)
    try:
        # Round 15R: STOP is asked again once the engine's reads are done, before anything is reserved: no intent at
        # all (it used to be refused at the handoff, after the reservation, as a proven unsent order).
        assert led.intents() == [] and "stop_switch" in [b["reason"] for b in led.blocked()]
    finally:
        led.close()
    assert all(D(b["charged"]) == 0 for b in out["budgets"].values())          # nothing of either budget is spent


def test_an_instruction_past_its_deadline_is_recorded_and_never_sent_and_a_slow_check_is_refused_at_the_hand_over(tmp_path, gates):
    w = World(tmp_path)
    p = w.preview()
    peer = Peer(w)
    real = w.ex.get_market
    slow = {"on": False}

    def maybe_slow(ticker):
        if slow["on"]:
            time.sleep(0.35)                                                     # one slow read: the order's checks pass its deadline
        return real(ticker)
    w.ex.get_market = maybe_slow
    t, box = start(w, p, peer)
    at_open(w, 2.5)
    peer.todo.put(dict(second_s=w.open_s + 1))                                    # arrives 1.5 s after its second: past its deadline
    time.sleep(0.5)
    slow["on"] = True
    peer.todo.put(lambda pr: pr.order(w.clock() // 1000))                         # on time at receipt; the slow read makes it late
    time.sleep(1.5)
    peer.todo.put(lambda pr: {"v": link.VERSION, "type": "done", "session": pr.hello["session"], "result": None})
    box = finish(w, t, box, peer)
    out = box["out"]
    assert w.ex.create_calls == 0
    reasons = [r for r, _ in blocks(w)]
    assert "late_at_the_sender" in reasons and "handoff_late" in reasons
    assert out["sender"]["late_at_the_sender"] == 1 and out["handoff"]["refused_late"] == 1


def test_a_lost_acknowledgment_is_one_submission_left_unknown_and_never_resent(tmp_path, gates):
    w = World(tmp_path)
    p = w.preview()
    peer = Peer(w, hold=True)
    w.ex.inject.append("lost_ack")                                                # the order is made; its answer never arrives
    t, box = start(w, p, peer)
    at_open(w, 1.0)
    peer.todo.put(dict(second_s=w.open_s + 1))
    peer.todo.put(dict(second_s=w.open_s + 2))
    peer.todo.put(dict(second_s=w.open_s + 3))
    box = finish(w, t, box, peer)
    out = box["out"]
    assert w.ex.create_calls == 1                                                # one submission; nothing was resent, later ones never sent
    led = L.Ledger(os.path.join(w.state, "pilot.db"), readonly=True)
    try:
        statuses = [r["status"] for r in led.intents()]
        assert statuses.count(L.UNKNOWN) + statuses.count(L.FILLED) == 1 and len([s for s in statuses if s != L.UNSENT]) == 1
        assert led.halted()
    finally:
        led.close()
    assert out["pilot_stopped"] in ("fault", "process_ended")


def test_disarm_from_outside_ends_the_pilot_within_the_watch_interval(tmp_path, gates):
    w = World(tmp_path)
    p = w.preview()
    peer = Peer(w)
    t, box = start(w, p, peer)
    end = time.monotonic() + 5
    while not peer.got[1:] and time.monotonic() < end:
        time.sleep(0.02)
    time.sleep(0.3)
    led = L.Ledger(os.path.join(w.state, "pilot.db"))
    pilot_live._stop(led, "disarm")
    led.close()
    box = finish(w, t, box, peer)
    assert "stopped from outside (disarm)" in box["out"]["ended"] and w.ex.create_calls == 0


# ------------------------------------------------------------------------------------------ the parts
@pytest.mark.parametrize("sig", [signal.SIGTERM, signal.SIGINT, signal.SIGHUP], ids=lambda s: s.name)
def test_a_signal_waits_for_no_lock_that_the_thread_it_interrupts_may_hold(tmp_path, gates, handlers, sig):
    """`kt-emergency-stop` and systemd end the sender with a signal, and a second may follow. Handled inside the lock of the
    first, the armed sender waited for itself: it sent nothing more, but neither disarmed, reconciled nor reported until systemd
    killed it. It ends stopped for good, and says so."""
    w = World(tmp_path)
    p = w.preview()
    peer, halt = Peer(w), Interrupted(sig, lambda: True)                          # the event is first looked at once the sender is armed
    peer.start()
    try:
        out = w.run(p, signals=True, halt=halt)
    finally:
        peer.quit.set()
        peer.join(2)
    assert halt.returned and out["ended"] == "stopped by a signal" and out["orders_sent"] == 0 and w.ex.create_calls == 0 and not out["unresolved"]
    led = L.Ledger(os.path.join(w.state, "pilot.db"), readonly=True)
    try:
        assert led.get_meta("pilot_armed") and led.get_meta("pilot_stopped") and led.armed() == []
    finally:
        led.close()


@pytest.mark.parametrize("thread", ["started", "none can be started"])
def test_a_signal_stops_the_order_that_was_read_in_the_same_turn(tmp_path, gates, handlers, monkeypatch, thread):
    """The sender has the order's line in its hand when the signal comes. The event of its end is set by another thread, a few
    milliseconds later or, where none can be started, never: the order of that very turn is not sent all the same."""
    w = World(tmp_path)
    p = w.preview()
    peer, real, sent, turns = Peer(w, hold=True), link.Endpoint.wait, [], []
    monkeypatch.setattr(stopping._thread, "start_new_thread", (lambda *a: None) if thread == "started" else (lambda *a: (_ for _ in ()).throw(RuntimeError("can't start new thread"))))

    def wait(self, timeout_s):
        got = real(self, timeout_s)
        if threading.current_thread() is not threading.main_thread():
            return got
        if sent:
            turns.append(timeout_s)
            assert len(turns) < 100, "the sender goes on after the signal"
        elif any(m.get("type") == "order" for m in got):
            sent.append(w.ex.create_calls)
            signal.raise_signal(signal.SIGTERM)
        return got
    monkeypatch.setattr(link.Endpoint, "wait", wait)
    out = in_the_main_thread(w, p, peer, second_s=w.open_s + 1)
    assert sent == [0] and out["ended"] == "stopped by a signal" and out["orders_sent"] == 0 and w.ex.create_calls == 0 and not out["unresolved"]
    assert blocks(w) == [("pilot_stopped:sender", "stopped by a signal")]


@pytest.mark.parametrize("sig", [signal.SIGTERM, signal.SIGINT, signal.SIGHUP], ids=lambda s: s.name)
@pytest.mark.parametrize("where", ["before the reservation", "once it is reserved", "as the order's last check begins", "as that check reads the keys' records"])
def test_a_signal_that_comes_after_the_sender_s_look_at_it_stops_that_order_too(tmp_path, gates, handlers, monkeypatch, where, sig):
    """The loop looked before it came, and the order is under way: its last check, with nothing written yet, asks again, first and
    last."""
    w = World(tmp_path)
    p, came, checking = w.preview(), [], []

    def fire():
        if not came and threading.current_thread() is threading.main_thread():
            came.append(w.ex.create_calls)
            signal.raise_signal(sig)
    check = handoff.Handoff._check
    monkeypatch.setattr(handoff.Handoff, "_check", lambda self, sig: (checking.append(sig), check(self, sig))[1])
    cls, name, here = {"before the reservation": (L.Ledger, "reserve", lambda *a: True), "once it is reserved": (E.Engine, "_stage", lambda *a: a[1:] == ("reserved",)),
                       "as the order's last check begins": (handoff.Handoff, "_check", lambda *a: True),
                       "as that check reads the keys' records": (pilot_keys, "records", lambda *a: bool(checking))}[where]
    real = getattr(cls, name)
    monkeypatch.setattr(cls, name, lambda *a, **k: (fire() if here(*a) else None, real(*a, **k))[1])
    out = in_the_main_thread(w, p, Peer(w, hold=True), second_s=w.open_s + 1)
    assert came == [0] and w.ex.create_calls == 0 and out["orders_sent"] == 0 and out["ended"] == "stopped by a signal" and not out["unresolved"]
    led = L.Ledger(os.path.join(w.state, "pilot.db"), readonly=True)
    try:
        assert [i["status"] for i in led.intents()] == [L.UNSENT] and not led.halted() and "handoff_stop" in [b["reason"] for b in led.blocked()]
    finally:
        led.close()
    assert all(D(b["charged"]) == 0 for b in out["budgets"].values())          # nothing of either budget is spent


def test_a_signal_during_the_order_s_answer_costs_neither_the_answer_nor_its_booking(tmp_path, gates, handlers):
    """Even where the handler can start no thread: what it raised there was booked as an order of unknown outcome."""
    w = World(tmp_path)
    p = w.preview()
    peer, real = Peer(w, hold=True), w.ex.create_order

    def create(*a, **kw):
        answer = real(*a, **kw)
        signal_that_can_start_no_thread(signal.SIGTERM)
        return answer
    w.ex.create_order = create
    out = in_the_main_thread(w, p, peer, second_s=w.open_s + 1)
    assert out["ended"] == "stopped by a signal" and out["orders_sent"] == 1 and w.ex.create_calls == 1 and not out["unresolved"]
    led = L.Ledger(os.path.join(w.state, "pilot.db"), readonly=True)
    try:
        assert [i["status"] for i in led.intents()] == [L.FILLED] and not led.halted() and led.get_meta("pilot_stopped")
    finally:
        led.close()


def test_feed_view_latches_and_goes_stale():
    now = {"t": 0}
    v = sender.FeedView(lambda: now["t"], stale_ms=2500)
    assert v.status().ok is False                                                # nothing heard: not healthy
    v.on_health({"ok": True, "second": 0, "why": None, "break": None})
    assert v.status().ok
    v.on_health({"ok": False, "second": 1000, "why": "coinbase", "break": {"source": "coinbase", "ts_ms": 1500, "kind": "down", "why": "x"}})
    v.on_health({"ok": True, "second": 2000, "why": None, "break": None})
    assert v.status().ok is False and "coinbase" in v.status().reason             # latched
    assert v.first_within(1000, 2000)["source"] == "coinbase" and v.first_within(0, 1000) is None
    w = sender.FeedView(lambda: now["t"], stale_ms=2500)
    w.on_health({"ok": True, "second": 0, "why": None, "break": None})
    now["t"] = 2_600 * MS
    assert w.stale() and w.status().ok is False


def test_stop_set_fails_closed(tmp_path):
    f = tmp_path / "file"
    f.write_text("")
    assert handoff.stop_set(str(tmp_path / "STOP")) is False
    (tmp_path / "STOP").write_text("")
    assert handoff.stop_set(str(tmp_path / "STOP")) is True
    assert handoff.stop_set(str(f / "STOP")) is True                              # cannot be examined (its folder is a file): set


def test_the_balance_limit_is_one_request_a_second_across_processes(tmp_path):
    import subprocess
    import sys
    path = str(tmp_path / "balance.stamp")
    code = ("import sys; sys.path.insert(0, %r); from kalshi_trading.kalshi_client import BalanceSpacing; BalanceSpacing(%r).take()"
            % (os.path.join(os.path.dirname(__file__), "..", "src"), path))
    subprocess.run([sys.executable, "-c", code], check=True, env=dict(os.environ, PYTHONPATH=os.path.join(os.path.dirname(__file__), "..", "src")))
    s = BalanceSpacing(path, wait_s=0.0)
    gap = s.since_s()
    assert gap is not None and gap < 1.0                                         # another process's request is seen here
    with pytest.raises(NotYet):
        s.take()                                                                 # never waited for: refused, and counted
    assert s.refused == 1
    w = BalanceSpacing(path, wait_s=1.5)
    w.take()                                                                     # before the arm: waited for, at most once
    assert 0 < w.waited_s <= 1.1
    other = BalanceSpacing(path, boot_id="another-boot")
    assert other.since_s() is None                                               # a stamp of another boot says nothing


def test_order_violation_reasons():
    base = dict(session="a" * 32, run_id="r", ticker="T", decision_ts=10_000, decided_ms=10_020, side="yes", count="1", limit="0.60", fair_value="0.66")
    kw = dict(session="a" * 32, run_id="r", ticker="T", open_ms=5_000, close_ms=905_000, armed_ms=3_000, last_ts=None, ceiling_ms=300)
    assert sender.order_violation(base, **kw) is None
    for over, why in ((dict(limit="0"), "limit"), (dict(limit="NaN"), "limit"), (dict(count="1.005"), "count"), (dict(fair_value="2"), "fair"),
                      (dict(side="buy"), "side"), (dict(decision_ts=4_000), "open life"), (dict(decided_ms=10_400), "window")):
        assert why in sender.order_violation(dict(base, **over), **kw), over
    assert "not later" in sender.order_violation(base, **dict(kw, last_ts=10_000))
    assert "before the arm" in sender.order_violation(base, **dict(kw, armed_ms=11_000))


def test_the_sender_is_non_dumpable_before_it_loads_a_key_and_refuses_when_it_cannot_be(tmp_path, gates, monkeypatch):
    """Prompt 22: the first thing the sender does after taking its approval is to make itself non-dumpable; every key
    is loaded after that (here it ends at the hand-over, no evaluator connecting, with both keys loaded). When the
    kernel does not take it, the sender refuses before a key is loaded or the exchange is asked anything, and the
    approval is spent as on every other refusal."""
    w = World(tmp_path / "a")
    p = w.preview()
    order, real = [], w.connect_api

    def connect():
        order.append("connect")
        return real()
    monkeypatch.setattr(guards, "undumpable", lambda: order.append("undumpable"))
    kw = w.where(handover_within_s=0.2)
    kw["connect_api"] = connect
    with pytest.raises(pilot.PilotBlocked, match="did not connect within"):
        sender.run(run_id=p["run_id"], approval_file=w.approve(p["approval_phrase"]), peer_uid=os.getuid(), signals=False,
                   say=lambda line: None, **kw)
    assert order[0] == "undumpable" and order.count("undumpable") == 1 and "connect" in order
    assert w.ex.create_calls == 0

    w2 = World(tmp_path / "b")
    p2 = w2.preview()
    n = w2.connected

    def refused():
        raise OSError("prctl(PR_SET_DUMPABLE, 0) was refused")
    monkeypatch.setattr(guards, "undumpable", refused)
    with pytest.raises(pilot.PilotBlocked, match=r"could not make itself non-dumpable \(prctl\(PR_SET_DUMPABLE, 0\) was refused\)"):
        w2.run(p2)
    assert w2.connected == n and w2.ex.create_calls == 0 and not os.path.exists(w2.approval)
