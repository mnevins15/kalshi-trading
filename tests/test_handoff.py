"""The BTC pilot's last check of an order, at the transport (`modes/handoff.py`): after every read, the reservation,
the durable SENT marker and the signature, with the connection open and nothing written. Everything here is made up:
the engine runs on the in-process mock exchange, whose reads take time on a test clock, and the HTTPS transport is
shown a fake connection object. Nothing opens a socket (conftest blocks every one)."""
import http.client
import os
import threading
from decimal import Decimal as D
from types import SimpleNamespace

import pytest

from conftest import Rig, T
from kalshi_trading import kalshi_client as kc
from kalshi_trading import ledger as L
from kalshi_trading.engine import Health, Signal
from kalshi_trading.exchange import AmbiguousSubmit, NotSent
from kalshi_trading.modes import handoff
from kalshi_trading.strategy_a import live

# What the engine asks before every order, and how many requests each is on the real two-key client: the market, its
# event and its series; the position; the resting orders of the subaccount and account-wide. Six reads.
READS = {"get_market": 3, "get_position": 1, "resting_orders": 2}


class Timed:
    """The mock exchange, each of its requests taking `ms` on the test clock (a call costs its requests' time);
    `slow` gives one call its own time, and `during` runs something in the middle of the order's reads (another
    thread's STOP, a feed failing)."""

    def __init__(self, ex, clock, *, ms=10, slow=None, during=None):
        self._ex, self._clock, self.ms, self.slow, self.during = ex, clock, ms, dict(slow or {}), during
        self.reads = 0

    def __getattr__(self, name):
        attr = getattr(self._ex, name)
        if name not in READS:
            return attr

        def timed(*a, **k):
            self.reads += 1
            self._clock.t += self.slow.pop(name, self.ms * READS[name])
            if self.during is not None and self.reads == 2:
                self.during()
            return attr(*a, **k)
        return timed


class World:
    """One market's engine with its last check. The decision second is `self.second`; `decide(after_ms)` is the
    market run telling the check when that second was decided (its 300 ms check passed)."""

    def __init__(self, tmp_path, **timed):
        self.rig = Rig(tmp_path)
        self.clock = self.rig.clock
        self.health = Health(True)
        self.latch = live.BreakLatch()
        self.api = Timed(self.rig.ex, self.clock, **timed)
        self.rig.engine.api = self.api
        now = self.clock.t
        self.open_ms, self.close_ms = now - 60_000, now + 600_000
        self.h = handoff.Handoff(clock=self.clock, stop_file=self.rig.stop_file, ledger=self.rig.ledger, permit=self.rig.permit,
                                 env="mock", account="acct", ticker=T, open_ms=self.open_ms, close_ms=self.close_ms,
                                 health=lambda now_ms: self.health, latch=self.latch)
        self.rig.engine.handoff = self.h
        self.second = now - now % 1000

    def order(self, decided_after_ms: int, *, limit="0.40"):
        """The next second's order, decided `decided_after_ms` after that second began."""
        self.second += 1000
        self.clock.t = self.second + decided_after_ms
        self.h.note_decided(self.second, self.clock.t)
        return self.rig.engine.submit(Signal(T, "yes", D("1"), D(limit), self.second))

    def journal(self, kind):
        import json
        return [json.loads(r["body"]) for r in self.rig.ledger.db.execute("SELECT body FROM journal WHERE kind=? ORDER BY id", (kind,))]


def test_an_order_on_time_at_its_handoff_is_written_and_its_timing_is_kept(tmp_path):
    w = World(tmp_path, ms=10)
    out = w.order(40)                                           # six reads of 10 ms: handed over 100 ms after its second
    assert out.status == L.FILLED and w.rig.ex.create_calls == 1
    rec = w.journal("handoff")[0]
    assert (rec["decided_after_ms"], rec["handoff_after_ms"], rec["result"], rec["outcome"]) == (40, 100, "handed_over", "acknowledged")
    assert rec["ceiling_ms"] == handoff.HANDOFF_CEILING_MS == 300
    assert w.h.counts["handed_over"] == 1 and w.h.counts["refused"] == 0 and w.h.worst_handoff_ms == 100


def test_a_decision_on_time_made_late_by_one_slow_read_is_never_sent_and_leaves_its_budget_whole(tmp_path):
    """Decided 120 ms into its second (inside the 300 ms decision check), then the market's three reads take 250 ms
    and the other three 30 ms: at the handoff it is 400 ms old. Not one byte is written; the intent is UNSENT with nothing charged, the signal is recorded as
    blocked, nothing halts (lateness is not a fault), and the next second's order goes as usual."""
    w = World(tmp_path, ms=10, slow={"get_market": 250})
    before = w.rig.ledger.charged("total")
    out = w.order(120)
    assert out.status == L.UNSENT and not out.sent and w.rig.ex.create_calls == 0
    i = w.rig.ledger.intent(out.intent_id)
    assert i["status"] == L.UNSENT and D(i["charged"]) == 0 and i["send_ts"] is not None   # it was marked SENT, then proven unsent
    assert w.rig.ledger.charged("total") == before == 0 and w.rig.ledger.unresolved() == [] and w.rig.ledger.halted() is None
    assert [(b["reason"], b["detail"].split(":")[0]) for b in w.rig.ledger.blocked()] == [("handoff_late", "refused at the handoff")]
    assert w.h.counts["refused_late"] == 1 and w.h.counts["on_time_decision_late_handoff"] == 1
    rec = w.journal("handoff")[0]
    assert (rec["decided_after_ms"], rec["handoff_after_ms"], rec["result"], rec["outcome"]) == (120, 400, "refused_late", "unsent")
    again = w.order(20)                                         # the next second: six ordinary reads
    assert again.status == L.FILLED and w.rig.ex.create_calls == 1 and w.h.counts["handed_over"] == 1


def test_the_first_orders_proof_can_make_it_late_and_the_next_first_order_is_proven_again(tmp_path):
    """The market's first order carries two more requests (the key list and the execution key's balance read). Here
    they take 100 ms each: decided at 50 ms, six reads of 10 ms, handed over at 310 ms, refused. Nothing was sent, so
    the next order is again the market's first, and it is proven again in full (never skipped); once one may have
    left, later orders carry only the local checks."""
    w = World(tmp_path, ms=10)

    class Proof:                                                # stands where `pilot_keys.Guard` stands (its own tests are in test_pilot_keys)
        proofs, sent = 0, False

        def __call__(self, sig):
            if not self.sent:
                self.proofs += 1
                w.clock.t += 200

        def written(self):
            self.sent = True
    proof = w.rig.engine.pre_send = Proof()
    first = w.order(50)                                         # 50 + 200 + 6 x 10 = 310
    assert first.status == L.UNSENT and w.rig.ex.create_calls == 0 and proof.proofs == 1 and not proof.sent
    second = w.order(20)                                        # proven again: 20 + 200 + 60 = 280
    assert second.status == L.FILLED and proof.proofs == 2 and proof.sent
    third = w.order(20)                                         # no proof: 20 + 60 = 80
    assert third.status == L.FILLED and proof.proofs == 2
    assert [r["handoff_after_ms"] for r in w.journal("handoff")] == [310, 280, 80]
    assert w.h.counts["on_time_decision_late_handoff"] == 1


def test_scheduled_work_in_the_same_thread_before_the_decision_counts_against_the_ceiling(tmp_path):
    """The pump handles a poll's result, the watchdog or the previous order's reconciliation in its one thread before
    it decides the next second: 210 ms of that leaves a decision still on time (decided at 210 ms), and six reads of
    25 ms then take the order past 300 ms. Refused, and counted as on time at its decision but late at its handoff."""
    w = World(tmp_path, ms=25)
    out = w.order(210)
    assert out.status == L.UNSENT and w.rig.ex.create_calls == 0 and w.h.counts["on_time_decision_late_handoff"] == 1


def test_a_decision_late_already_at_its_second_is_counted_apart(tmp_path):
    """A decision the 300 ms decision check would refuse never reaches the engine in the pilot (`pilot_run`); handed
    straight to the engine here, it is refused at the handoff too, and not counted among the on-time decisions."""
    w = World(tmp_path, ms=10)
    out = w.order(320)
    assert out.status == L.UNSENT and w.h.counts["refused_late"] == 1 and w.h.counts["on_time_decision_late_handoff"] == 0


def test_stop_set_during_the_orders_reads_refuses_it_before_anything_is_reserved(tmp_path):
    """Round 15R: the engine asks every STOP switch again once its reads are done and before it reserves (it used to
    be first caught at the handoff, after the reservation). Nothing is reserved, journalled as sent or halted."""
    w = World(tmp_path, ms=10, during=lambda: open(w.rig.stop_file, "w").close())
    out = w.order(30)
    assert out.status == "BLOCKED" and w.rig.ex.create_calls == 0 and w.rig.ledger.halted() is None
    assert [b["reason"] for b in w.rig.ledger.blocked()] == ["stop_switch"] and w.rig.ledger.intents() == []
    os.remove(w.rig.stop_file)


def test_stop_set_after_the_reservation_refuses_it_at_the_handoff_without_a_fault(tmp_path):
    w = World(tmp_path, ms=10)
    w.rig.engine.on_reserved = lambda intent: open(w.rig.stop_file, "w").close()
    out = w.order(30)
    assert out.status == L.UNSENT and w.rig.ex.create_calls == 0 and w.rig.ledger.halted() is None
    assert [b["reason"] for b in w.rig.ledger.blocked()] == ["handoff_stop"] and w.rig.ledger.charged("total") == 0
    os.remove(w.rig.stop_file)


@pytest.mark.parametrize("what", ["feed", "break", "stopped"])
def test_a_feed_failure_a_connection_break_or_a_stopped_pilot_during_the_checks_halts_before_any_byte(tmp_path, what):
    def fail():
        if what == "feed":
            w.health = Health(False, "kraken: silent for 21000 ms")
        elif what == "break":
            w.latch.trip("coinbase", w.clock.t * 1_000_000, "closed", "OSError: connection reset")
        else:
            w.rig.ledger.set_meta("pilot_stopped", "disarm")      # `kt disarm` from another process
    w = World(tmp_path, ms=10, during=fail)
    out = w.order(30)
    kind = {"feed": "feed", "break": "break", "stopped": "authorization"}[what]
    assert out.status == L.UNSENT and w.rig.ex.create_calls == 0
    assert (w.rig.ledger.halted() or "").startswith(f"handoff_{kind}: ") and [b["reason"] for b in w.rig.ledger.blocked()] == [f"handoff_{kind}"]
    assert w.rig.ledger.charged("total") == 0 and w.rig.ledger.unresolved() == []


def test_a_break_latched_inside_the_market_refuses_every_later_order_however_healthy_the_feed_looks(tmp_path):
    """A disconnect mended between two decision ticks is still a break: the reader noted it on the latch at once. The
    hub's health is good again; the order is refused all the same, and so would every later one be."""
    w = World(tmp_path, ms=10)
    w.latch.trip("kalshi", (w.clock.t + 300) * 1_000_000, "closed", "OSError: connection reset")    # mended at once (healthy)
    out = w.order(30)
    assert out.status == L.UNSENT and w.rig.ex.create_calls == 0 and w.health.ok
    assert (w.rig.ledger.halted() or "").startswith("handoff_break: ") and "break: kalshi connection ended" in w.rig.ledger.halted()
    assert w.latch.first_within(w.open_ms, w.close_ms)["source"] == "kalshi"
    assert w.latch.first_within(w.close_ms, w.close_ms + 1) is None       # outside the market's life: not this market's


def test_outside_the_market_or_under_the_five_pm_policy_the_order_is_refused_at_the_handoff(tmp_path):
    w = World(tmp_path, ms=10)
    w.h.close_ms = w.clock.t + 1000 + 70                         # the market closes while the order's reads are made
    out = w.order(30)
    assert out.status == L.UNSENT and (w.rig.ledger.halted() or "").startswith("handoff_market: ")


def test_an_uncertain_delivery_after_the_handoff_stays_unknown_and_is_never_resent(tmp_path):
    w = World(tmp_path, ms=10)
    w.rig.ex.inject.append("lost_ack")                          # handed over, written, filled, and the answer lost
    out = w.order(30)
    assert out.status == L.UNKNOWN and w.rig.ex.create_calls == 1
    assert "ambiguous submit" in (w.rig.ledger.halted() or "")
    assert w.journal("handoff")[0]["outcome"] == "ambiguous"
    later = w.order(20)                                         # halted: nothing more is sent, and the first is never resent
    assert later.status == "BLOCKED" and w.rig.ex.create_calls == 1
    assert w.rig.engine.unsettled() == [out.intent_id] and w.rig.ledger.intent(out.intent_id)["status"] == L.UNKNOWN and w.rig.ex.create_calls == 1


def test_the_counts_of_a_run_of_synthetic_decisions(tmp_path):
    """Forty synthetic seconds, every decision on time at its second (10 to 280 ms), six reads of 10 ms, the market's
    three taking 200 ms every fifth second: how many were on time at the decision and late at the handoff is counted."""
    w = World(tmp_path, ms=10)
    w.rig.ledger.ensure_budget("total", D("5"))
    late = 0
    for i in range(40):
        decided = 10 + (i * 37) % 271
        if i % 5 == 4:
            w.api.slow["get_market"] = 200
        w.order(decided, limit="0.01")                          # one-cent orders: the budget lasts the forty seconds
        late += decided + (200 + 30 if i % 5 == 4 else 60) > 300
    c = w.h.summary()
    assert c["on_time_decision_late_handoff"] == late == c["refused_late"] and c["handed_over"] + c["refused"] == 40
    assert c["provisional"] is True and c["worst_handoff_after_ms"] > 300


# ------------------------------------------------------------------------------------------- the transport itself
class FakeConnection:
    """Stands for `http.client.HTTPSConnection`: records what was done to it, opens nothing."""

    made: list = []
    fail_connect = fail_response = False

    lose_socket_at_check = False

    def __init__(self, host, timeout=None):
        self.calls, self.sock, self.auto_open = [], None, 1
        FakeConnection.made.append(self)

    def connect(self):
        self.calls.append("connect")
        if FakeConnection.fail_connect:
            raise ConnectionRefusedError("refused (made up)")
        self.sock = object()

    def request(self, method, path, body=None, headers=None):
        if self.sock is None:                    # what http.client does: open a connection, unless auto_open is 0
            if not self.auto_open:
                raise http.client.NotConnected()
            self.calls.append("connect")
        self.calls.append("request")

    def getresponse(self):
        self.calls.append("getresponse")
        if FakeConnection.fail_response:
            raise TimeoutError("timed out (made up)")

        class R:
            status = 201

            @staticmethod
            def read():
                return b"{}"
        return R()

    def close(self):
        self.calls.append("close")


@pytest.fixture
def fake_https(monkeypatch):
    monkeypatch.delenv("KT_OFFLINE")
    monkeypatch.setattr(http.client, "HTTPSConnection", FakeConnection)
    FakeConnection.made, FakeConnection.fail_connect, FakeConnection.fail_response = [], False, False
    return FakeConnection


def test_nothing_can_open_a_connection_after_the_last_check(fake_https):
    """The gap the owner asked about: http.client opens a new connection by itself when it finds none (`auto_open`).
    After the last check that is switched off: a connection gone by then is NotSent, never re-opened and written."""
    def check_then_lose_the_socket():
        fake_https.made[-1].sock = None          # as if it had been closed between the check and the write
    with pytest.raises(NotSent, match="closed after the last check"):
        kc.https_transport("POST", "external-api.kalshi.com", kc.ORDERS_PATH, {}, b"{}", handoff=check_then_lose_the_socket)
    c = fake_https.made[-1]
    assert c.calls == ["connect", "close"] and c.auto_open == 0


def test_the_transport_connects_then_checks_then_writes(fake_https):
    order = []
    status, _ = kc.https_transport("POST", "external-api.kalshi.com", kc.ORDERS_PATH, {}, b"{}", handoff=lambda: order.append("check"))
    assert status == 201 and fake_https.made[0].calls == ["connect", "request", "getresponse", "close"] and order == ["check"]


def test_a_refused_check_or_a_failed_connection_is_proven_unsent(fake_https):
    def refuse():
        raise handoff.Refused("late", "handed over 340 ms after its second")
    with pytest.raises(NotSent) as e:
        kc.https_transport("POST", "external-api.kalshi.com", kc.ORDERS_PATH, {}, b"{}", handoff=refuse)
    assert fake_https.made[0].calls == ["connect", "close"] and e.value.refusal.kind == "late" and e.value.halt is False
    fake_https.fail_connect = True
    with pytest.raises(NotSent) as e:
        kc.https_transport("POST", "external-api.kalshi.com", kc.ORDERS_PATH, {}, b"{}", handoff=lambda: None)
    assert fake_https.made[1].calls == ["connect", "close"] and e.value.halt is True


@pytest.mark.parametrize("method, path, status, gives", [
    ("GET", "/trade-api/v2/portfolio/settlements", 429, (429, b"")), ("GET", "/trade-api/v2/portfolio/settlements", 200, None),
    ("GET", "/trade-api/v2/portfolio/settlements", 503, None), ("POST", kc.ORDERS_PATH, 429, None)])
def test_an_answer_whose_body_is_cut_off_is_a_failed_read_unless_it_says_429(fake_https, monkeypatch, method, path, status, gives):
    """A 429 to a read says all there is to act on: ask nothing more. To an order no cut-off answer is taken for anything."""
    class Cut:
        def __init__(self):
            self.status = status

        def read(self):
            raise http.client.IncompleteRead(b'{"err', 40)
    monkeypatch.setattr(fake_https, "getresponse", lambda self: Cut())
    order = method == "POST"
    send = lambda: kc.https_transport(method, (kc.HOSTS if order else kc.READ_HOSTS)["prod"], path, {}, b"{}" if order else None,  # noqa: E731
                                      **(dict(handoff=lambda: None) if order else {}))
    if gives is None:
        with pytest.raises(http.client.IncompleteRead):
            send()
    else:
        assert send() == gives
    assert fake_https.made[0].calls[-1] == "close" and len(fake_https.made) == 1


def test_a_failure_once_writing_began_is_never_called_unsent(fake_https):
    fake_https.fail_response = True
    with pytest.raises(TimeoutError):
        kc.https_transport("POST", "external-api.kalshi.com", kc.ORDERS_PATH, {}, b"{}", handoff=lambda: None)
    assert fake_https.made[0].calls == ["connect", "request", "getresponse", "close"]


def test_the_client_turns_a_write_failure_after_the_check_into_an_ambiguous_submit(fake_https):
    """Through the real execution client: a failure after the first byte is AmbiguousSubmit (the engine keeps it
    UNKNOWN and never resends); a refused check is NotSent and no request is counted."""
    c = kc.KalshiClient("prod", "acct", "k-exec", lambda m: "c2ln", key_role="execution", data_key_id="k-data")
    c._permit = type("P", (), {"check": lambda self, *a, **k: None})()
    c._write_gate = {"ok": True}
    req = kc.OrderRequest("KXHIGHNY-27JAN05-B40", "bid", D("0.40"), D("1"), "kt-x")

    def refuse():
        raise handoff.Refused("stop", "the STOP switch is set")
    with pytest.raises(NotSent):
        c.create_order(req, handoff=refuse)
    assert c.requests_made == 0
    fake_https.fail_response = True
    with pytest.raises(AmbiguousSubmit):
        c.create_order(req, handoff=lambda: None)
    assert c.requests_made == 1


def test_a_transport_that_cannot_hold_the_order_for_its_check_sends_nothing():
    seen = []
    c = kc.KalshiClient("prod", "acct", "k-exec", lambda m: "c2ln", key_role="execution", data_key_id="k-data",
                        transport=lambda *a, **k: seen.append(a) or (201, b"{}"))
    with pytest.raises(NotSent, match="cannot hold the order"):
        c._call("POST", kc.ORDERS_PATH, body={}, handoff=lambda: None)
    assert seen == [] and c.requests_made == 0


def test_the_latch_is_safe_across_threads_and_keeps_the_first_break_of_a_market():
    latch = live.BreakLatch()

    def trip(i):
        for j in range(200):
            latch.trip(f"s{i}", (1_000 + i * 1000 + j) * 1_000_000, "closed", "x")
    threads = [threading.Thread(target=trip, args=(i,)) for i in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert latch.count == 800 and latch.first_within(0, 10_000)["ts_ms"] == 1_000 and latch.first_within(5_000, 6_000) is None


# ------------------------------------------------------------------------------------------ the isolated sender's additions
def test_the_deadline_anchored_to_its_second_on_the_monotonic_clock_refuses_at_the_hand_over_and_is_never_reset(tmp_path):
    """The sender is told each second's deadline, made where the second was decided: the scheduled second on
    CLOCK_MONOTONIC plus the ceiling. Noted again (a later deadline for the same second), the earlier is kept."""
    w = World(tmp_path, ms=10)
    w.h.mono = lambda: w.clock.t * 1_000_000                                   # the test clock in milliseconds, as nanoseconds
    nxt = w.second + 1000
    w.h.note_deadline(nxt, (nxt + 60) * 1_000_000)                             # tighter than the 300 ms of the single process
    w.h.note_deadline(nxt, (nxt + 900) * 1_000_000)                            # never replaces the earlier
    assert w.h.deadlines[nxt] == (nxt + 60) * 1_000_000
    out = w.order(20)                                                           # decided 20 ms in; six reads of 10 ms each: handed over at 80
    assert out.status == L.UNSENT and w.rig.ex.create_calls == 0
    assert w.h.counts["refused_late"] == 1
    w.h.note_deadline(w.second + 1000, (w.second + 1000 + 300) * 1_000_000)
    ok = w.order(20)
    assert ok.status == L.FILLED and w.rig.ex.create_calls == 1


def test_a_signal_that_came_after_the_sender_s_own_look_is_seen_at_the_hand_over(tmp_path):
    """Nothing is written, nothing is reserved any more, and nothing is halted: being told to stop is no fault."""
    w = World(tmp_path, ms=10)
    told = []
    w.h.asked = lambda: told[-1] if told else None
    assert w.order(20).status == L.FILLED and w.rig.ex.create_calls == 1
    told.append("stopped by a signal")
    out = w.order(20)
    assert out.status == L.UNSENT and w.rig.ex.create_calls == 1 and not w.rig.ledger.halted() and not w.rig.ledger.unresolved()
    assert w.h.counts["refused_stop"] == 1 and "told to stop (stopped by a signal)" in str(out)


@pytest.mark.parametrize("what", ["a STOP switch", "a signal"])
@pytest.mark.parametrize("during", ["the permissions", "the connections", "the feed", "the ledger", "the permit", "the keys"])
def test_a_stop_that_comes_while_the_last_check_looks_at_the_rest_stops_that_order_too(tmp_path, monkeypatch, during, what):
    """That check takes about a millisecond, nearly all of it after its look at the switches and the signals: it looks at
    both once more at its end."""
    w = World(tmp_path, ms=10)
    looks, came = [], []

    def asked():
        looks.append(bool(came))
        return "stopped by a signal" if came and what == "a signal" else None

    def and_then_it_comes(look):
        def looked(*a, **k):
            got = look(*a, **k)
            if looks and not came:
                came.append(during)
                if what == "a STOP switch":
                    open(w.rig.stop_file, "w").close()
            return got
        return looked
    w.h.asked, w.h.ended, w.h.guard = asked, lambda now_ms: None, SimpleNamespace(check=lambda: None)
    of, name = {"the permissions": (w.h, "ended"), "the connections": (w.latch, "first_within"), "the feed": (w.h, "health"), "the ledger": (w.rig.ledger, "get_meta"),
                "the permit": (w.rig.permit, "check"), "the keys": (w.h.guard, "check")}[during]
    monkeypatch.setattr(of, name, and_then_it_comes(getattr(of, name)))
    out = w.order(20)
    assert came == [during] and looks[0] is False                               # nothing was there yet at the first look
    assert out.status == L.UNSENT and w.rig.ex.create_calls == 0 and w.h.counts["refused_stop"] == 1
    assert not w.rig.ledger.halted() and not w.rig.ledger.unresolved() and w.rig.ledger.charged("total") == 0


def test_every_stop_switch_named_is_checked_at_the_hand_over(tmp_path):
    w = World(tmp_path, ms=10)
    other = tmp_path / "feed-STOP"
    w.h.stop_files = (w.h.stop_files[0], str(other))
    other.write_text("stop\n")                                                  # the feed owner's switch, not the engine's own
    out = w.order(20)
    assert out.status == L.UNSENT and w.rig.ex.create_calls == 0
