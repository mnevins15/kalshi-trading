"""The pilot's evaluator (`modes/evaluator.py`) on the feed owner: the series rehearsal's made-up messages through the
connection runner, two independent copies of the scripted stand-in (the shadow consumer's and the evaluator's), and
the sender's half of the link played by the test on a real Unix socket in this process.

PURE IN-PROCESS: no venue, no key, no second process. What the isolated sender itself checks is in
tests/test_sender.py; the two across real processes, over TLS to a local fake venue, in tests/test_sender_e2e.py; the
frozen strategy through the hand-over in the private test below."""
import glob
import json
import os
from decimal import Decimal

import pytest

from kalshi_trading import guards
from kalshi_trading.engine import Health
from kalshi_trading.modes import evaluator as ev
from kalshi_trading.modes import link, standin
from kalshi_trading.modes import series_rehearsal as sr
from kalshi_trading.money import TickTable
from kalshi_trading.strategy_a import live, pump

NS, MS = pump.NS, pump.MS
T0 = standin.T0_S
A, B, C = (f"{standin.SERIES}-{x}" for x in "ABC")
B_OPEN, B_CLOSE = T0 + 900, T0 + 1800
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
HAVE = (bool(glob.glob(os.path.join(ROOT, "artifacts", "IMPORT_RECORD-*.json")))
        and os.path.exists(os.path.join(ROOT, "artifacts", "PARITY_VERIFIED.json"))
        and os.path.exists(os.path.join(ROOT, ".venv-strategy", "bin", "python")))
private = pytest.mark.skipif(not HAVE, reason="the private handoff, its approval or the strategy environment is not present")


def world(tmp_path, n=3, *, required=None, script=None, scenario=None):
    """The shadow consumer of a rehearsal with the pilot's evaluator attached as the feed owner attaches it: its own
    strategy copy and views, handed the same drained events first; the shadow's paper path closed on a hand-over."""
    core = standin.ScriptedCore(script)
    r = sr.Rehearsal(scenario or standin.series_scenario(n), core=core, view=lambda m: standin.ScriptedView(m, core), series=standin.SERIES,
                     label="TEST", phase="paper", state_dir=str(tmp_path / "state"), sim=sr.InlineSim(core.worker),
                     fees=sr._rehearsal_fees(standin.SERIES), ticks=TickTable.linear_cent())
    ecore = standin.ScriptedCore(script)
    sr.hand_whole(ecore, r.sc)                           # the rehearsal hands its files to the shadow's copy itself; the same to this one
    e = ev.Evaluator(core=ecore, view=lambda m: standin.ScriptedView(m, ecore), hub=r.run.hub, clock=r.clock, series=r.run.series, permit=None,
                     control_ledger=None, parity_verified=False, state_dir=str(tmp_path / "state" / "evaluator"), fees=r.run.fees,
                     ticks_of=lambda listed: TickTable.linear_cent(), socket_path=str(tmp_path / "pilot.sock"), mono_of=lambda ts_ms: ts_ms * MS,
                     mono_now=lambda: r.clock.t, result_wait_s=60, required={} if required is None else required)
    e.on_handover = r.run.close_paper
    r.run.evaluator = e
    return r, core, ecore, e


class Sender:
    """The sender's half of the link, played by the test: a real listener, its hello, an outcome for each order."""

    def __init__(self, path, ticker=B, *, open_s=B_OPEN, close_s=B_CLOSE, run_id="pilot-1"):
        self.lis = link.Listener(path, allowed_uid=os.getuid())
        self.ep, self.got = None, []
        self.hello = {"v": 1, "type": "hello", "run_id": run_id, "ticker": ticker, "open_ts": open_s * 1000, "close_ts": close_s * 1000,
                      "session": link.token(), "armed_ms": 0, "ceiling_ms": 300, "env": "prod", "account": "acct-1"}

    def take(self):
        got = self.lis.accept(1.0)
        assert got is not None, "the evaluator did not connect"
        self.ep = got[0]
        self.lis.refuse_more()
        self.lis.close()                                 # one connection: nothing else can reach this run
        assert self.ep.send(self.hello)

    def read(self):
        if self.ep is not None:
            self.got += self.ep.poll()
        return self.got

    def of(self, kind):
        return [m for m in self.read() if m["type"] == kind]

    def answer_orders(self):
        done = {m["decision_ts"] for m in self.got if m["type"] == "_answered"}
        for m in self.of("order"):
            if m["decision_ts"] in done:
                continue
            self.ep.send({"v": 1, "type": "outcome", "decision_ts": m["decision_ts"], "status": "FILLED", "reason": None,
                          "intent_id": f"i-{m['decision_ts']}", "filled": "1", "avg_price": m["limit"], "fee": "0.02", "timing": None})
            self.got.append({"type": "_answered", "decision_ts": m["decision_ts"]})


def hand_over_at(sender_box, path, s_listen, *, ticker=B, open_s=B_OPEN, close_s=B_CLOSE, also=None):
    """A rehearsal hook: the sender listens at `s_listen`, takes the evaluator's connection the next second, and then
    answers every order the second after it came."""
    def hook(r, s):
        if s == s_listen:
            sender_box.append(Sender(path, ticker, open_s=open_s, close_s=close_s))
        elif sender_box and s == s_listen + 1:
            sender_box[-1].take()
        elif sender_box and s > s_listen + 1 and sender_box[-1].ep is not None:
            sender_box[-1].answer_orders()
        if also is not None:
            also(r, s)
    return hook


def decisions_of(r, ticker):
    return [(d.as_dict(), h.ok) for d, h in r.details[ticker]["record"]]


# ------------------------------------------------------------------------------------------ the hand-over
def test_the_evaluator_decides_what_the_shadow_consumer_decides_and_only_it_gives_instructions_for_the_market_handed_over(tmp_path):
    r, core, ecore, e = world(tmp_path)
    box = []
    rep = r.run_all(hand_over_at(box, str(tmp_path / "pilot.sock"), B_OPEN - 300))
    s = box[-1]
    # The same input, in the same order, to two independent copies; every second stepped in both.
    assert ecore.streams == core.streams and ecore.steps == core.steps and ecore.slow == core.slow
    # The hand-over: the evaluator answered the hello before the market opened ...
    acc = s.of("accept")
    assert len(acc) == 1 and acc[0]["session"] == s.hello["session"] and acc[0]["evaluator"]["received_unbroken_from_ms"] == {}
    assert e.counts["handovers"] == 1 and e.counts["hellos_refused"] == 0
    # ... and decided every second of the market exactly as the shadow consumer did.
    ticker, mine = e.decided[-1]
    assert ticker == B and mine == decisions_of(r, B) and len(mine) == 900
    # One instruction a second, each from a fresh eligible decision of that market, its deadline 300 ms after its own second.
    orders = s.of("order")
    script = {B_OPEN * 1000 + k * 1000: v for k, v in standin.SCRIPT.items()}
    assert [(o["decision_ts"], o["side"], o["count"], o["limit"], o["fair_value"]) for o in orders] == [
        (ts, side, "1", limit, fair) for ts, (side, limit, fair) in sorted(script.items())]
    assert all(o["deadline_mono_ns"] == o["decision_ts"] * MS + 300 * MS and o["decision_ts"] <= o["decided_ms"] <= o["decision_ts"] + 300
               and o["session"] == s.hello["session"] and o["ticker"] == B and o["run_id"] == "pilot-1" for o in orders)
    assert len({o["decision_ts"] for o in orders}) == len(orders)               # never repeated
    # A heartbeat every second of the market, all healthy; then `done` with the result.
    health = s.of("health")
    assert len(health) >= 900 and all(h["ok"] for h in health) and [m["result"] for m in s.of("done")] == ["no"]
    # Mutual exclusion: the shadow consumer's paper path for B closed at the hand-over and bought nothing; A and C as before.
    by = {m["ticker"]: m for m in rep["markets"]}
    assert by[B]["paper_stopped"] == "pilot_live" and by[A]["paper_stopped"] is None and by[C]["paper_stopped"] is None
    assert by[B]["orders_decided_by_the_rule"] == by[A]["orders_decided_by_the_rule"] == 6
    paper_b = glob.glob(str(tmp_path / "state" / "paper" / f"*-{B}-paper.db"))
    from kalshi_trading import ledger as L
    led = L.Ledger(paper_b[0], readonly=True)
    assert led.intents() == [] and len(led.blocked()) == 6                      # every one of its decisions recorded as blocked
    led.close()
    # The evaluator's own report: the simulated pilot ledger, the instructions and their outcomes as the sender told them.
    out = e.reports[-1]
    assert out["ticker"] == B and out["result"] == "no" and out["live"]["sent"] == 6 and out["live"]["outcomes"] == 6
    assert out["live"]["not_sent"] == [] and out["live"]["stopped"] is None and out["paper_stopped"] is None
    with open(tmp_path / "state" / "evaluator" / "pilot-1.report.json") as fh:
        assert json.load(fh)["live"]["sent"] == 6
    assert e.run is None and e.session is None and e.ep is None                 # ready for no one: a new pilot is a new sender


def test_a_hello_the_evaluator_cannot_take_is_refused_and_it_waits_for_another_sender(tmp_path):
    """B's first decision reads the listing from 1000 s before its open, 70.040 s before the evaluator first received it
    (T0 - 30 s, and the rehearsal's 40 ms receipt delay): refused, and the link closed. C's look-back is covered: a new
    sender for C is taken, and only C's decisions become instructions."""
    r, core, ecore, e = world(tmp_path, required={"kalshi_rest": 1000})
    c_open = B_CLOSE
    box = []
    path = str(tmp_path / "pilot.sock")

    def hook(r, s):
        if s == B_OPEN - 300:
            box.append(Sender(path, B))
        elif s == c_open - 300:
            box.append(Sender(path, C, open_s=c_open, close_s=c_open + 900))
        elif s in (B_OPEN - 299, c_open - 299):
            box[-1].take()
        elif box and box[-1].ep is not None:
            box[-1].answer_orders()
    r.run_all(hook, until_s=c_open + 70)
    first, second = box
    why = first.of("refuse")[0]["why"]
    assert why.startswith("input coverage: kalshi_rest:") and "70.040 s short" in why and "(the 71 s before are not)" in why
    assert first.of("order") == [] and first.ep.wait(0.2) == [] and first.ep.closed == "the other end closed the link"
    assert second.of("accept") and e.counts["hellos"] == 2 and e.counts["hellos_refused"] == 1 and e.counts["handovers"] == 1
    assert [o["decision_ts"] for o in second.of("order")] == [(c_open + k) * 1000 for k in (60, 61, 62)]
    r.close()


@pytest.mark.parametrize("what", ["opened", "not_listed", "other_times", "fault", "second_market"])
def test_each_reason_to_refuse_a_hand_over(tmp_path, what):
    r, core, ecore, e = world(tmp_path)
    r.run_all(until_s=B_OPEN - 100)
    hello = dict(v=1, type="hello", run_id="p", ticker=B, open_ts=B_OPEN * 1000, close_ts=B_CLOSE * 1000, session=link.token(), armed_ms=0,
                 ceiling_ms=300, env="prod", account="acct-1")
    now = r.clock()
    assert e.handover_blockers(hello, now) == []
    if what == "opened":
        assert "the market has opened" in " ".join(e.handover_blockers(hello, B_OPEN * 1000))
    elif what == "not_listed":
        assert e.handover_blockers(dict(hello, ticker=f"{standin.SERIES}-Z"), now) == ["the listing does not show this market"]
    elif what == "other_times":
        assert e.handover_blockers(dict(hello, close_ts=B_CLOSE * 1000 + 1000), now) == ["the sender's open and close are not the listing's"]
    elif what == "fault":
        ecore.fault = "made up"
        r.step(B_OPEN - 99)
        assert e.fault and e.handover_blockers(hello, r.clock())[0].startswith("the evaluator's strategy process failed")
        return
    elif what == "second_market":
        e.run = object()
        assert e.handover_blockers(hello, now) == ["another market is handed over to this evaluator"]
        e.run = None
    r.close()


def test_the_5_pm_policy_and_a_btc_market_without_the_feed_owners_authorization_refuse_a_hand_over(tmp_path):
    from datetime import datetime, timezone

    class Listed:
        markets = {}
    close = int(datetime(2027, 1, 6, 21, 15, tzinfo=timezone.utc).timestamp())   # a 15-minute market the 5 pm policy removes
    t = "KXBTC15M-27JAN061615-15"
    Listed.markets[t] = {"open_s": close - 900, "close_s": close}
    hub = live.RawHub()
    e = ev.Evaluator(core=standin.ScriptedCore(), view=None, hub=hub, clock=lambda: (close - 1200) * 1000, series=Listed, permit=None,
                     control_ledger=None, parity_verified=False, state_dir=str(tmp_path / "e"), fees=None, ticks_of=None,
                     socket_path=str(tmp_path / "s"), required={})
    hello = dict(v=1, type="hello", run_id="p", ticker=t, open_ts=(close - 900) * 1000, close_ts=close * 1000, session="x", armed_ms=0,
                 ceiling_ms=300, env="prod", account="acct-1")
    why = e.handover_blockers(hello, (close - 1200) * 1000)
    assert "the 5 pm policy excludes this market" in why and any("authorization does not cover this market" in w for w in why)


def test_a_hand_over_needs_the_options_input_shown_ready_now_and_refuses_it_stale_or_failing(tmp_path):
    from datetime import datetime, timezone

    class Listed:
        markets = {}
    close = int(datetime(2027, 3, 12, 0, 30, tzinfo=timezone.utc).timestamp())   # after the 5 pm block
    t = "KXBTC15M-27MAR111930-30"
    Listed.markets[t] = {"open_s": close - 900, "close_s": close}
    hub = live.RawHub()                                                          # the paper phase's hub: it asks the options input
    now = (close - 1200) * 1000
    e = ev.Evaluator(core=standin.ScriptedCore(), view=None, hub=hub, clock=lambda: now, series=Listed, permit=None,
                     control_ledger=None, parity_verified=False, state_dir=str(tmp_path / "e"), fees=None, ticks_of=None,
                     socket_path=str(tmp_path / "s"), required={})
    hello = dict(v=1, type="hello", run_id="p", ticker=t, open_ts=(close - 900) * 1000, close_ts=close * 1000, session="x", armed_ms=0,
                 ceiling_ms=300, env="prod", account="acct-1")

    def options(why):
        return [w for w in why if w.startswith("the options input")]
    assert options(e.handover_blockers(hello, now)) == ["the options input is not shown ready (options input: never shown ready)"]
    hub.options_polled(now - hub.options_max_age_ms - 1)                       # shown once, too long ago
    assert options(e.handover_blockers(hello, now)) == [f"the options input is not shown ready (options input: last shown ready "
                                                        f"{hub.options_max_age_ms + 1} ms ago)"]
    hub.options_polled(now - 1_000)
    assert options(e.handover_blockers(hello, now)) == []
    now_health = [Health(False, "options: expiry 1801814400000: its read-back reached the request ceiling")]
    hub.option_checks.append(lambda at: now_health[0])                         # the adapter's own health, read at the hand-over
    assert options(e.handover_blockers(hello, now)) == ["the options input is not shown ready (options: expiry 1801814400000: its "
                                                        "read-back reached the request ceiling)"]
    now_health[0] = Health(True, "")
    assert options(e.handover_blockers(hello, now)) == []


# ------------------------------------------------------------------------------------------ faults in the market
def _handed(tmp_path, also, **kw):
    r, core, ecore, e = world(tmp_path, **kw)
    box = []
    rep = r.run_all(hand_over_at(box, str(tmp_path / "pilot.sock"), B_OPEN - 300, also=also), until_s=B_CLOSE + 70)
    return r, e, box[-1], rep


def test_a_break_noted_on_the_latch_is_told_to_the_sender_at_once_and_no_later_instruction_is_sent(tmp_path):
    def brk(r, s):
        if s == B_OPEN + 61:                     # the reader's thread notes a break mid-second, after the order of second 60 and before 61's
            r.run.hub.latch.trip("kalshi", (B_OPEN + 60) * NS + 500 * MS, "closed", "closed by the server")
    r, e, s, rep = _handed(tmp_path, brk)
    told = [h for h in s.of("health") if h["break"] is not None]
    assert told and told[0]["ok"] is False and told[0]["break"]["kind"] == "closed" and told[0]["second"] == (B_OPEN + 60) * 1000
    assert [m["why"] for m in s.of("fault")][:1] and "connection ended inside the market" in s.of("fault")[0]["why"]
    assert [o["decision_ts"] for o in s.of("order")] == [(B_OPEN + 60) * 1000]            # nothing after the break
    assert all(h["ok"] is False for h in s.of("health") if h["second"] >= (B_OPEN + 61) * 1000)   # and later healthy seconds never say ok
    out = e.reports[-1]["live"]
    assert out["stopped"] == "fault" and out["not_sent_stopped"] == 5 and out["sent"] == 1
    r.close()


@pytest.mark.parametrize("fault", ["loss", "duplicate", "overflow", "reconnect"])
def test_message_loss_a_repeat_an_overflow_or_a_reconnection_in_the_market_stops_the_instructions_for_good(tmp_path, fault):
    """Each is a break of Kalshi's stream inside the market's life: a gap in the numbering (loss, a repeated message),
    the pump's inbox full (a lost message), a new connection. The evaluator's market run sees it as the shadow's does;
    the sender is told; no instruction follows, however healthy later seconds look."""
    def hook(r, s):
        if s != B_OPEN + 100:
            return
        if fault == "loss":
            r.drop["kalshi"] = [(B_OPEN + 100, B_OPEN + 103)]
        elif fault == "duplicate":
            last = next(raw for at, conn, raw in reversed(r.sc["kalshi_ws"]) if T0 + at < B_OPEN + 100)
            r.play.put("kalshi", (B_OPEN + 99) * NS + 900 * MS, last, gen=r.gen["kalshi"])
        elif fault == "overflow":
            r.a.pump.sources["kalshi"].overflow()                    # what `_emit` does when the inbox has no room
        elif fault == "reconnect":                                   # as the reader's thread does at the end of a connection: noted, then a new one
            r.run.hub.latch.trip("kalshi", (B_OPEN + 99) * NS + 950 * MS, "closed", "closed by the server")
            r.conn["kalshi"] = None
    script = dict(standin.SCRIPT)
    script.update({150: ("yes", "0.55", "0.60")})
    r, e, s, rep = _handed(tmp_path, hook, script=script)
    sent = [o["decision_ts"] for o in s.of("order")]
    assert sent == [(B_OPEN + k) * 1000 for k in (60, 61, 62)]        # 150, 200, 201, 202 are never sent
    assert s.of("fault") and e.reports[-1]["live"]["stopped"] == "fault" and e.reports[-1]["feed_faults"]
    by = {m["ticker"]: m for m in rep["markets"]}
    assert by[B]["paper_stopped"] == "pilot_live"                     # closed at the hand-over, whatever happened later
    r.close()


def test_a_late_decision_is_never_sent_and_an_unhealthy_one_is_recorded_not_sent():
    sent = []

    class Ep:
        closed = None

        def send(self, msg):
            sent.append(msg)
            return True
    t = {"now": 0}
    hello = dict(v=1, type="hello", run_id="p", ticker=B, open_ts=0, close_ts=900_000, session="s" * 32, armed_ms=0, ceiling_ms=300, env="prod",
                 account="acct-1")
    ls = ev.LiveSession(Ep(), hello, mono_of=lambda ts: ts * MS, mono_now=lambda: t["now"])

    class D:
        def __init__(self, ts):
            self.ts, self.ticker, self.side, self.count, self.limit, self.fair_value = ts, B, "yes", 1, Decimal("0.55"), Decimal("0.60")
    t["now"] = 1000 * MS + 300 * MS                       # exactly at the deadline: still sent
    ls.offer(D(1000), Health(True), 1000)
    t["now"] = 2000 * MS + 300 * MS + 1                   # one nanosecond past: never sent, never waited for
    ls.offer(D(2000), Health(True), 2000)
    t["now"] = 3000 * MS
    ls.offer(D(3000), Health(False, "stale"), 3000)
    ls.offer(D(1000), Health(True), 1000)                 # a second already sent: nothing
    assert [m["decision_ts"] for m in sent] == [1000]
    assert ls.counts == dict(ls.counts, offered=4, sent=1, late_at_the_evaluator=1, not_sent_unhealthy=1)
    ls.fault(3500, "made up")
    ls.offer(D(4000), Health(True), 4000)
    assert sent[-1]["type"] == "fault" and ls.counts["not_sent_stopped"] == 1 and len(sent) == 2


# ------------------------------------------------------------------------------------------ published evidence
def test_the_evidence_is_written_whole_readable_by_the_group_and_is_no_evidence_once_old(tmp_path):
    folder = str(tmp_path / "published")
    shadow_ev = {"healthy": True, "blockers": [], "feed_status": {"ok": True}, "run_id": "sh-1", "markets_read": 8, "secret": "never copied"}
    path = ev.publish(folder, now_ms=10_000_000, owner={"pid": 1}, evaluator={"started_ms": 1}, shadow_ev=shadow_ev, history={"blockers": []})
    assert os.stat(path).st_mode & 0o777 == 0o640 and not os.path.exists(path + ".tmp")
    doc, why = ev.read_evidence(folder, 10_000_000 + ev.FRESH_WITHIN_S * 1000)
    assert why == [] and doc["shadow"]["markets_read"] == 8 and "secret" not in doc["shadow"]
    assert ev.read_evidence(folder, 10_000_000 + ev.FRESH_WITHIN_S * 1000 + 1)[0] is None
    assert ev.read_evidence(folder, 10_000_000 - 1)[0] is None                       # from the future: not current either
    ev.publish(folder, now_ms=10_000_000, owner={}, evaluator=None, shadow_ev={}, history={})
    assert "runs no evaluator" in ev.read_evidence(folder, 10_000_000)[1][0]
    assert "published no evidence" in ev.read_evidence(str(tmp_path / "none"), 0)[1][0]


def test_the_feed_owner_runs_the_evaluator_in_a_paper_phase_run_only(tmp_path):
    from kalshi_trading.modes import series, shadow
    with pytest.raises(shadow.ShadowBlocked, match="paper-phase"):
        series.live_run(permit=type("P", (), {"phase": "observe", "require_live": lambda *a: None})(), control_path=str(tmp_path / "c.db"),
                        shadow_ledger=None, artifacts_dir=str(tmp_path), state_dir=str(tmp_path), api=None, fees=None, halt=None,
                        evaluator={"socket_path": "x", "publish_dir": "y"}, clock=lambda: 0)


def test_the_strategy_process_of_the_evaluator_is_started_for_real_money_use():
    import inspect

    from kalshi_trading.modes import series
    src = inspect.getsource(series.live_run)
    assert "evaluator_core = client.Core(artifacts_dir, repo_root=repo_root, use=REAL_MONEY)" in src
    assert guards.is_crypto_ticker("KXBTC15M-X")


# ------------------------------------------------------------------------------------------ the frozen strategy
@private
def test_private_the_frozen_strategy_decides_every_second_the_same_in_the_evaluator_and_the_shadow_consumer(tmp_path):
    """The handoff's own two-market scenario, the approved strategy in two independent strategy processes: one the
    shadow consumer's, one the evaluator's. The second market is handed over five minutes before its open; every second
    of it is decided identically, features included, the shadow's decisions are the handoff's own expected output, and
    the instructions sent are exactly the eligible decisions."""
    from kalshi_trading.modes import pilot_run
    from kalshi_trading.strategy import require_scope
    from kalshi_trading.strategy_a import client
    art = os.path.join(ROOT, "artifacts")
    pin = require_scope(art, "offline-replay")
    path = pin["path"] if os.path.isabs(pin["path"]) else os.path.join(ROOT, pin["path"])
    sc = pilot_run.handoff_scenario(path)
    with open(os.path.join(path, "fixtures", "scenario", "expected.json")) as fh:
        expected = json.load(fh)
    ticks = TickTable.from_rows([{"start": Decimal(a) * sr.PRICE_UNIT, "end": Decimal(b) * sr.PRICE_UNIT, "step": Decimal(x) * sr.PRICE_UNIT}
                                 for a, b, x in sc["price_grid"]])
    first, second = sorted(sc["markets"])
    series_name = first.rsplit("-", 1)[0]
    o_s, c_s = sc["markets"][second]["open_ns"] // NS, sc["markets"][second]["close_ns"] // NS
    core = client.Core(art, repo_root=ROOT, use="offline-replay")
    ecore = client.Core(art, repo_root=ROOT, use="offline-replay")
    try:
        r = sr.Rehearsal(sc, core=core, view=lambda m: client.StrategyA(m, core=core), series=series_name, label=sr.REHEARSAL_LABEL, phase="paper",
                         state_dir=str(tmp_path / "state"), sim=sr.InlineSim(core.worker), fees=sr._rehearsal_fees(series_name), ticks=ticks)
        sr.hand_whole(ecore, sc)
        e = ev.Evaluator(core=ecore, view=lambda m: client.StrategyA(m, core=ecore), hub=r.run.hub, clock=r.clock, series=r.run.series, permit=None,
                         control_ledger=None, parity_verified=False, state_dir=str(tmp_path / "state" / "evaluator"), fees=r.run.fees,
                         ticks_of=lambda listed: ticks, socket_path=str(tmp_path / "pilot.sock"), mono_of=lambda ts: ts * MS,
                         mono_now=lambda: r.clock.t, result_wait_s=60, required={})
        e.on_handover = r.run.close_paper
        r.run.evaluator = e
        box = []
        out = r.run_all(hand_over_at(box, str(tmp_path / "pilot.sock"), o_s - 300, ticker=second, open_s=o_s, close_s=c_s))
        ticker, mine = e.decided[-1]
        theirs = decisions_of(r, second)
        assert ticker == second and len(mine) == 900 and mine == theirs
        check = sr.against_handoff(expected, r.details[second]["market"], r.details[second]["result"], r.details[second]["record"])
        assert check["result"] == "PASS" and check["seconds_identical"] == 900
        eligible = [d["ts"] for d, ok in mine if d["skip"] is None]
        sent = [o["decision_ts"] for o in box[-1].of("order")]
        blocked = {b["ts"] for b in e.reports[-1].get("safeguard_blocks_list", [])}
        assert sent and set(sent) <= set(eligible) and len(sent) == len(set(sent))
        assert set(eligible) - set(sent) - blocked == set() or e.reports[-1]["safeguard_blocks"] == len(set(eligible) - set(sent))
        by = {m["ticker"]: m for m in out["markets"]}
        assert by[second]["paper_stopped"] == "pilot_live" and by[first]["paper_stopped"] == "cap"
    finally:
        core.close()
        ecore.close()
