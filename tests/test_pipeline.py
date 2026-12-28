"""The whole pilot path under faults: authorization -> raw messages -> strategy -> safeguards -> order engine -> exchange
-> reconciliation -> three ledgers.

Everything here is SIMULATED: the exchange is the in-process mock and the messages are made up. The first part uses the
scripted stand-in (not Strategy A) and runs in CI. The last part runs the approved Strategy A in its isolated
environment on the handoff's synthetic scenario and skips where the private handoff is absent.
"""
import glob
import json
import os
import sqlite3
from decimal import Decimal

import pytest

from kalshi_trading import ledger as L
from kalshi_trading import resolution
from kalshi_trading.engine import WritePermit
from kalshi_trading.exchange import ExchangeError
from kalshi_trading.modes import pilot, pilot_run, standin
from kalshi_trading.modes.pilot_run import Rehearsal
from kalshi_trading.strategy_a import live

D = Decimal
T0 = standin.T0_S
TK = standin.TICKER
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
HAVE = (bool(glob.glob(os.path.join(ROOT, "artifacts", "IMPORT_RECORD-*.json")))
        and os.path.exists(os.path.join(ROOT, "artifacts", "PARITY_VERIFIED.json"))
        and os.path.exists(os.path.join(ROOT, ".venv-strategy", "bin", "python")))
private = pytest.mark.skipif(not HAVE, reason="the private handoff, its approval or the strategy environment is not present")
ALL_SIX = [(60, "yes"), (61, "yes"), (62, "yes"), (200, "no"), (201, "no"), (202, "no")]
YES_COST, NO_COST = D("0.5574"), D("0.4975")          # 0.54 + fee 0.0174 ; 0.48 + fee 0.0175 (mock schedule, 7%)


@pytest.fixture
def make(tmp_path):
    made = []

    def _make(*, script=None, scenario=None, sub="state", **kw):
        factory = standin.ScriptedStrategy if script is None else (lambda market: standin.ScriptedStrategy(market, script))
        r = Rehearsal(scenario or standin.scenario(), str(tmp_path / sub), factory, ticker=TK, label=pilot_run.STANDIN_LABEL, **kw)
        made.append(r)
        return r
    yield _make
    for r in made:
        r.close()


def at(second, fn):
    """A hook that runs `fn(rehearsal)` once, just before that second of the market is handed in."""
    def hook(r, t_s):
        if t_s == T0 + second:
            fn(r)
    return hook


def statuses(out, which="actual"):
    return {(k[1] // 1000 - T0, k[2]): o["status"] + (":" + o["reason"] if o.get("reason") else "") for k, o in out[which].items()}


def only_the_halt(out):
    """A halt is always reported as a problem. True when it is the only one: cash, positions, fills and fees all agree."""
    rep = out["reconciliation"]
    return (bool(rep["problems"]) and all(p.startswith("HALTED: ") for p in rep["problems"])
            and rep["cash"]["expected"] == rep["cash"]["exchange"])


def budgets(out):
    b, market = out["budgets"], f"market:{out['ticker']}"
    assert set(b) == {market, f"pilot:{out['run_id']}"} and all(v["cap"] == D("5.00") for v in b.values())
    assert b[market]["charged"] == b[f"pilot:{out['run_id']}"]["charged"]
    return b[market]["charged"]


# ------------------------------------------------------------------------------------------ the clean path
def test_clean_run_three_ledgers_agree_and_netting_never_returns_budget(make):
    r = make()
    preview = r.start()
    assert preview["rehearsal"] is True and preview["env"] == "mock" and preview["per_market_cap"] == preview["pilot_total_cap"] == "5.00"
    out = r.run_all()
    assert out["label"] == pilot_run.STANDIN_LABEL and "not Strategy A" in out["label"] and "MOCK" in out["label"]
    assert out["orders_decided_by_the_rule"] == 6 == out["orders_sent_to_the_mock_exchange"]
    for which in ("frozen", "paper", "actual"):
        assert statuses(out, which) == {k: "filled" for k in ALL_SIX}, which
    assert out["paper_vs_frozen_on_the_same_orders"] == {"orders_given_to_both": 6, "identical_fill_and_price": 6, "first_difference": None,
                                                         "orders_the_frozen_code_could_not_read": 0}
    assert out["unresolved"] == [] and out["reconciliation"]["reconciled"] and r.ledger.halted() is None
    assert out["actual_stopped"] is None and out["feed_faults"] == [] and out["safeguard_blocks"] == [] and out["numbering_breaks"] == []
    # Three YES and three NO net out on the exchange and pay a dollar a pair; the budget is charged the gross purchases all the same.
    mk = out["reconciliation"]["markets"][0]
    assert mk["netting_payout"] == 3 and mk["open_yes"] == mk["open_no"] == 0 and mk["settlement_payout"] == 0
    assert out["reconciliation"]["cash"]["exchange"] == out["reconciliation"]["cash"]["expected"] == D("100") + 3 - D("3.1647")
    assert budgets(out) == 3 * YES_COST + 3 * NO_COST == D("3.1647")
    m = out["measurement"]
    assert m["frozen"]["net_pnl"] == m["pilot"]["net_pnl"] == m["actual"]["net_pnl"] == D("-0.1647")      # made-up prices: a plumbing figure
    assert m["frozen_minus_pilot_total"] == 0 == m["execution_drag_total"] and "MOCK" in m["actual_label"]
    assert m["cap_effect"]["decisions_blocked_by_the_caps"] == 0 == m["cap_effect"]["dollars"] and "cap_effect_total" not in m
    rows = {(x["decision_ts"] // 1000 - T0): x for x in m["rows"]}
    assert rows[60]["decision_to_send_ms"] == 40 and rows[61]["own_orders_may_have_moved_book"] is True and rows[200]["own_orders_may_have_moved_book"] is False
    # every decision of every second is on record, skips included
    assert len(r.paper.ledger.opportunities("decision")) == out["seconds_decided"] == 925
    assert len(r.paper.ledger.opportunities("frozen_sim")) == 6 == len(r.paper.ledger.opportunities("sim_pilot"))


def test_the_rehearsal_cannot_be_pointed_at_a_real_exchange_or_a_crypto_market(make, tmp_path):
    from kalshi_trading import guards
    with pytest.raises(guards.IsolationError, match="non-crypto"):
        Rehearsal(standin.scenario(), str(tmp_path / "x"), standin.ScriptedStrategy, ticker="KXBTC15M-27JAN051500-00")
    r = make()
    r.start()

    class Prod:
        env = "prod"
    led = L.Ledger(str(tmp_path / "other.db"), writer=True, clock=r.clock)
    with pytest.raises(pilot.PilotBlocked, match="mock exchange only"):
        pilot.preview(Prod(), None, led, "artifacts", ticker=TK, account="a", end_ts=r.market["close_ts"], rehearsal=True)
    # a rehearsal authorization presented to anything but the mock is refused before it is consumed
    with pytest.raises(pilot.PilotBlocked, match="never arm a real exchange"):
        pilot.arm(Prod(), None, r.ledger, "artifacts", run_id=r.preview["run_id"], approval=r.preview["approval_phrase"], account=r.ACCOUNT)
    # and the real pilot's preview still needs every BTC gate, whatever a rehearsal did
    with pytest.raises(pilot.PilotBlocked, match="release"):
        pilot.preview(r.ex, None, led, "artifacts", ticker="KXBTC15M-27JAN051500-00", account="a", end_ts=10**15)
    led.close()


# ------------------------------------------------------------------------------------------ process restarts
def test_a_restart_inside_the_market_ends_the_pilot_and_never_resets_a_budget(make):
    r = make()
    preview = r.start()
    for t in range(r.first_s, T0 + 62):                     # seconds 60 and 61 are decided and sent
        r.step(t)
    assert r.ex.create_calls == 2
    r.crash()
    rec = r.restart()
    assert rec["pilot_stopped"] == "restart" and rec["unresolved"] == [] and rec["armed"]["run_id"] == preview["run_id"]
    # the dead process's authorization arms nothing again, and the ledger cannot be previewed again
    with pytest.raises(pilot.PilotBlocked, match="already been used"):
        pilot.arm(r.ex, None, r.ledger, "artifacts", run_id=preview["run_id"], approval=preview["approval_phrase"], account=r.ACCOUNT)
    with pytest.raises(pilot.PilotBlocked, match="already been used"):
        pilot.preview(r.ex, None, r.ledger, "artifacts", ticker=TK, account=r.ACCOUNT, end_ts=r.market["close_ts"], rehearsal=True, model_pin="x")
    # the engine a recovery returns covers no market: it can read and reconcile, and nothing else
    from kalshi_trading.engine import Signal
    probe = r.actual.engine.submit(Signal(TK, "yes", D(1), D("0.55"), (T0 + 300) * 1000))
    assert probe.status == "BLOCKED" and probe.reason.startswith("not_permitted")
    for t in range(T0 + 62, r.last_s + 1):
        r.step(t)
    out = r.finish()
    assert r.ex.create_calls == 2 and out["restarts"] == 1 and out["actual_stopped"] == "restart" == out["paper_stopped"]
    assert out["frozen_ledger"].startswith("unavailable: the process restarted") and out["frozen_available"] is False
    assert out["measurement"]["frozen_minus_pilot_total"] is None and out["measurement"]["cap_effect"] is None      # no frozen ledger: no figure, not a zero
    s = statuses(out)
    assert s[(60, "yes")] == s[(61, "yes")] == "filled"
    # every later signal is on record as blocked: the new process did not see the market from its open
    assert [s[k] for k in ALL_SIX[2:]] == ["blocked:safeguard"] * 4 and len(out["safeguard_blocks"]) == 4
    assert "not observed from its open" in out["safeguard_blocks"][0]["why"]
    assert budgets(out) == 2 * YES_COST                     # what was spent stays spent; the caps are the same $5.00
    assert out["unresolved"] == [] and out["reconciliation"]["reconciled"]


def test_a_restart_before_the_open_still_ends_the_run(make):
    r = make()
    r.start()
    for t in range(r.first_s, T0 - 5):
        r.step(t)
    r.crash()
    r.restart()
    for t in range(T0 - 5, r.last_s + 1):
        r.step(t)
    out = r.finish()
    # the new process saw the whole market, so no safeguard fired: the durable stop alone refused all six
    assert r.ex.create_calls == 0 and out["safeguard_blocks"] == []
    assert statuses(out) == {k: "blocked:pilot_stopped:restart" for k in ALL_SIX} == statuses(out, "paper")
    assert budgets(out) == 0 and out["reconciliation"]["reconciled"]


def test_a_crash_between_reserve_and_send_keeps_the_reservation_and_sends_nothing(make):
    r = make()
    r.start()
    for t in range(r.first_s, T0 + 60):
        r.step(t)
    # the process dies after the intent and its reservation were journaled and before anything reached the exchange
    eng = r.actual.engine
    intent = dict(intent_id="i-crash", client_order_id="kt-crash", run_id=eng.run_id, mode="pilot", env="mock", account=r.ACCOUNT,
                  model_pin=eng.model_pin, ticker=TK, side="yes", count=D(1), economic_limit=D("0.55"), book_side="bid", wire_price="0.5500",
                  max_cost=D("0.55"), expected_fee=D("0.0174"), fee_ceiling=D("0.04"), reserved=D("0.59"), decision_ts=(T0 + 60) * 1000)
    r.ledger.reserve(intent, list(eng.scopes))
    r.crash()
    rec = r.restart()
    assert rec["unresolved"] == ["i-crash"] and r.ex.create_calls == 0
    row = r.ledger.intent("i-crash")                         # no SENT mark: never sent. The owner's recovery says and records so, not a restart
    assert row["status"] == L.RESERVED and D(row["charged"]) == D("0.59") and "without a final outcome: ['i-crash']" in r.ledger.halted()
    assert rec["pilot_stopped"] == "restart"


def test_a_crash_after_the_send_marker_leaves_the_order_open_and_it_is_never_sent_again(make):
    from kalshi_trading.exchange import OrderRequest
    r = make()
    r.start()
    for t in range(r.first_s, T0 + 60):
        r.step(t)
    eng = r.actual.engine
    intent = dict(intent_id="i-sent", client_order_id="kt-sent", run_id=eng.run_id, mode="pilot", env="mock", account=r.ACCOUNT,
                  model_pin=eng.model_pin, ticker=TK, side="yes", count=D(1), economic_limit=D("0.55"), book_side="bid", wire_price="0.5500",
                  max_cost=D("0.55"), expected_fee=D("0.0174"), fee_ceiling=D("0.04"), reserved=D("0.59"), decision_ts=(T0 + 60) * 1000)
    r.ledger.reserve(intent, list(eng.scopes))
    r.ledger.update_intent("i-sent", status=L.SENT, send_ts=r.clock.t)
    r.run._show_book(r.actual, r.clock.t * 10**6, "actual")
    r.ex.create_order(OrderRequest(TK, "bid", D("0.55"), D(1), "kt-sent"))        # it reached the exchange; the process died before the answer
    assert r.ex.create_calls == 1
    r.crash()
    rec = r.restart()
    row = r.ledger.intent("i-sent")
    assert rec["unresolved"] == ["i-sent"] and row["status"] == L.SENT and D(row["charged"]) == D("0.59") and r.ledger.halted()
    for t in range(T0 + 60, r.last_s + 1):
        r.step(t)
    out = r.finish()                                         # filled at the exchange, and no process but the owner's recovery says so
    assert r.ex.create_calls == 1 and out["unresolved"] == ["i-sent"] and budgets(out) == D("0.59") and not out["reconciliation"]["reconciled"]
    assert r.ledger.fills() == [] and r.ledger.intent("i-sent")["status"] == L.SENT


# ------------------------------------------------------------------------------------------ duplicate processes
def test_a_second_process_cannot_write_the_ledger_run_an_engine_or_reuse_the_authorization(make):
    r = make(name="shared")
    preview = r.start()
    with pytest.raises(L.SingleWriterError):
        L.Ledger(r.ledger.path, writer=True)
    twin = make(name="shared")                               # the same state directory and ledger name
    with pytest.raises(L.SingleWriterError):
        twin.start()
    other = L.Ledger(r.ledger.path)                          # the handle `kt status` and `kt disarm` use: no writer lock
    with pytest.raises(L.SingleWriterError, match="single-writer"):
        pilot.session(r.ex, other, r.fees, WritePermit("mock", r.ACCOUNT, "pilot", frozenset([TK])), dict(preview, account=r.ACCOUNT),
                      stop_file=r.stop_file, model_pin="x", required_margin=D("0.02"))
    with pytest.raises(pilot.PilotBlocked):                  # the phrase was consumed by the first process
        pilot.arm(r.ex, None, other, "artifacts", run_id=preview["run_id"], approval=preview["approval_phrase"], account=r.ACCOUNT)
    with pytest.raises(L.AuthorizationError, match="already used"):
        other.consume_authorization(run_id=preview["run_id"], kind=pilot.KIND, preview_hash=preview["preview_hash"], account=r.ACCOUNT, env="mock")
    other.close()
    assert r.ex.create_calls == 0


def test_a_wrong_or_expired_phrase_arms_nothing(make, tmp_path):
    r = make()
    r.strategy = r._strategy()
    led = L.Ledger(str(tmp_path / "p.db"), writer=True, clock=r.clock)
    p = pilot.preview(r.ex, None, led, "artifacts", ticker=TK, account="a", end_ts=r.market["close_ts"], rehearsal=True, model_pin="x")
    with pytest.raises(pilot.PilotBlocked, match="does not match"):
        pilot.arm(r.ex, None, led, "artifacts", run_id=p["run_id"], approval="ARM " + p["run_id"] + " 0000000000000000", account="a")
    with pytest.raises(pilot.PilotBlocked, match="does not match"):   # another account cannot use it
        pilot.arm(r.ex, None, led, "artifacts", run_id=p["run_id"], approval=p["approval_phrase"], account="b")
    r.clock.t += pilot.ARM_WITHIN_MS
    with pytest.raises(pilot.PilotBlocked, match="expired"):
        pilot.arm(r.ex, None, led, "artifacts", run_id=p["run_id"], approval=p["approval_phrase"], account="a")
    assert led.get_meta("pilot_armed") is None and r.ex.create_calls == 0
    led.close()


# ------------------------------------------------------------------------------------------ feed interruptions
def test_one_lost_message_breaks_the_numbering_and_stops_the_pilot_before_any_order(make):
    r = make()
    r.start()
    r.drop = {"kalshi": [(T0 + 30.3, T0 + 30.5)]}            # the change received at second 30.4 never arrives
    out = r.run_all()
    assert len(out["numbering_breaks"]) == 1
    g = out["numbering_breaks"][0]
    assert g["got"] == g["expected"] + 1 and g["recv_ms"] == (T0 + 31) * 1000 + 400
    f = out["feed_faults"][0]
    assert f["reason"].startswith("kalshi: numbering broke on subscription 1") and f["stopped"] == ["paper", "actual"]
    assert r.ledger.halted().startswith("feed_unhealthy: kalshi: numbering broke")
    assert r.ex.create_calls == 0 and out["actual_stopped"] == "fault" == out["paper_stopped"]
    assert out["orders_decided_by_the_rule"] == 6            # every signal is still on record, and in the uncapped frozen ledger
    assert statuses(out) == {k: "blocked:pilot_stopped:fault" for k in ALL_SIX} and len(out["frozen"]) == 6


def test_a_silent_feed_inside_the_market_is_a_fault_even_when_no_signal_is_due(make):
    r = make()
    r.start()
    r.drop = {"kalshi": [(T0 + 30, T0 + 50)]}
    out = r.run_all()
    f = out["feed_faults"][0]
    assert f == {"ts": (T0 + 35) * 1000 + 40, "reason": "kalshi: silent for 5640 ms", "stopped": ["paper", "actual"]}
    assert r.ledger.halted() == "feed_unhealthy: kalshi: silent for 5640 ms"
    # the feed came back at second 50 and the signals of seconds 60 to 62 were decided on a healthy feed: the pilot stays stopped
    assert r.ex.create_calls == 0 and statuses(out) == {k: "blocked:pilot_stopped:fault" for k in ALL_SIX}
    assert out["unresolved"] == [] and budgets(out) == 0


def test_an_index_that_stops_while_the_books_go_on_is_a_fault(make):
    """A subscription the key is not entitled to, or an index channel that dies, leaves Kalshi's stream busy with
    books. The pilot watches the index by itself."""
    sc = standin.scenario()
    first, last = sc["kalshi_ws"][0][0], sc["kalshi_ws"][-1][0]
    tick = lambda n, at: [at, 1, json.dumps({"type": "cfbenchmarks_value", "sid": 2, "seq": n, "msg": {"index_id": "SYNIDX"}})]     # noqa: E731
    seconds = [s for s in range(int(first) + 1, int(last)) if not 100 <= s < 400]          # the index is silent from second 100 of the market
    sc["kalshi_ws"] = sorted(sc["kalshi_ws"] + [tick(n, s + 0.5) for n, s in enumerate(seconds, start=1)], key=lambda r: r[0])
    r = make(scenario=sc)
    assert r.watch == {"kalshi": 5_000, "kalshi_index": 5_000}
    r.start()
    out = r.run_all()
    assert out["feed_faults"][0]["stopped"] == ["paper", "actual"] and out["feed_faults"][0]["reason"].startswith("kalshi_index: silent for 5")
    assert (out["feed_faults"][0]["ts"] // 1000 - T0) in (105, 106) and out["actual_stopped"] == "fault" == out["paper_stopped"]
    assert {s for s, _ in statuses(out) if statuses(out)[(s, _)] == "filled"} == {60, 61, 62}      # nothing after the index stopped
    assert out["unresolved"] == [] and only_the_halt(out)
    plain = make(sub="plain")                                    # the stand-in's own scenario has no index, and is not asked for one
    assert plain.watch == {"kalshi": 5_000}


def test_a_signal_decided_on_a_stale_feed_is_refused_by_the_engine_itself(make):
    r = make()
    r.start()
    r.drop = {"kalshi": [(T0 + 55, T0 + 70)]}                # second 60 is the first second the feed counts as stale
    out = r.run_all()
    s = statuses(out)
    assert s[(60, "yes")] == "blocked:feed_unhealthy" and s[(61, "yes")] == "blocked:pilot_stopped:fault"
    assert r.ledger.halted() == "feed_unhealthy: kalshi: silent for 5640 ms" and r.ex.create_calls == 0
    assert statuses(out, "paper")[(60, "yes")].startswith("blocked:")


def reconnected(lost=(-15.0, -8.0)):
    """The stand-in's stream with a connection lost before the market opens and replaced: a new connection number, a
    snapshot first, numbering from 1."""
    sc = standin.scenario()
    snap = json.loads(sc["kalshi_ws"][0][2])
    rows, n = [], 1
    for at_s, conn, raw in sc["kalshi_ws"]:
        if at_s < lost[0]:
            rows.append([at_s, conn, raw])
        elif at_s >= lost[1]:
            if n == 1:
                rows.append([lost[1], 2, json.dumps(dict(snap, seq=1, sending_ts_ms=round((T0 + lost[1]) * 1000)))])
            n += 1
            rows.append([at_s, 2, json.dumps(dict(json.loads(raw), seq=n))])
    return dict(sc, kalshi_ws=rows)


def test_a_connection_replaced_before_the_open_is_recovered_and_the_market_is_traded(make):
    r = make(scenario=reconnected())
    r.start()
    out = r.run_all()
    assert out["feed_faults"] == [] and out["numbering_breaks"] == [] and out["unhealthy_seconds_in_market"] == 0
    for which in ("frozen", "paper", "actual"):
        assert statuses(out, which) == {k: "filled" for k in ALL_SIX}, which
    assert out["reconciliation"]["reconciled"]


def test_a_stale_options_input_stops_the_pilot_there_is_no_silent_fallback(make):
    r = make()
    r.options_down = True
    r.start()
    out = r.run_all()
    f = out["feed_faults"][0]
    assert f["ts"] == T0 * 1000 + 40 and f["reason"].startswith("options input not current") and "fall back silently" in f["reason"]
    assert r.ex.create_calls == 0 and out["actual_stopped"] == "fault"


def test_a_drifting_clock_stops_the_pilot(make):
    r = make()
    r.wall_ahead_ms = 2000
    r.start()
    out = r.run_all()
    assert out["feed_faults"][0]["reason"] == "clock: drift 2020ms exceeds 250ms" and out["feed_faults"][0]["ts"] == T0 * 1000 + 40
    assert r.ex.create_calls == 0 and out["actual_stopped"] == "fault"


def test_the_hub_reports_a_break_in_the_numbering_until_a_snapshot_on_a_later_connection():
    hub = live.RawHub()

    def put(kind, seq, ms, conn, sid=1):
        hub.on_raw("kalshi", json.dumps({"type": kind, "sid": sid, "seq": seq, "sending_ts_ms": ms - 10, "msg": {}}), ms * 10**6, conn=conn)
    put("orderbook_snapshot", 1, 5000, 1)
    put("orderbook_delta", 2, 5100, 1)
    put("cfbenchmarks_value", 1, 5150, 1, sid=2)             # each subscription has its own numbering
    hub.options_polled(5_000)
    assert hub.status(5_200).ok and hub.gaps == []
    put("orderbook_delta", 4, 5300, 1)                       # 3 never came
    assert hub.gaps == [{"recv_ms": 5300, "conn": 1, "sid": 1, "expected": 3, "got": 4}]
    assert hub.status(5_400).reason.startswith("kalshi: numbering broke on subscription 1 (expected 3, got 4)")
    put("orderbook_snapshot", 5, 5500, 1)                    # a snapshot on the SAME connection mends nothing
    assert not hub.status(5_600).ok
    put("orderbook_delta", 1, 5700, 2)                       # a new connection, no snapshot yet
    assert not hub.status(5_800).ok
    put("orderbook_snapshot", 2, 5900, 2)
    assert hub.status(6_000).ok and len(hub.gaps) == 1       # mended; the break stays on record
    put("orderbook_delta", 2, 6100, 2)                       # a repeated number is a break too
    assert len(hub.gaps) == 2 and not hub.status(6_200).ok
    hub.on_raw("kalshi", "not json", 6_300_000_000, conn=2)  # unreadable text changes nothing
    assert len(hub.gaps) == 2


def test_only_order_book_messages_measure_the_clock_offset():
    hub = live.RawHub()
    hub.options_polled(10_000)
    hub.on_raw("kalshi", json.dumps({"type": "cfbenchmarks_value", "sid": 2, "seq": 1, "sending_ts_ms": 8_650}), 10_000_000_000)
    assert hub.status(10_000).reason == "clock: no offset samples"                         # an index stamp is the index's own second
    hub.on_raw("kalshi", json.dumps({"type": "orderbook_delta", "sid": 1, "seq": 1, "sending_ts_ms": 9_990}), 10_000_000_100)
    assert hub.status(10_000).ok and hub.drift.offset_ms == 10


def test_the_book_mirror_follows_snapshots_and_changes_and_forgets_on_a_new_connection():
    m = live.BookMirror([TK])
    snap = {"type": "orderbook_snapshot", "msg": {"market_ticker": TK, "yes_dollars_fp": [["0.5200", "50.00"], ["0.0200", "9.00"]], "no_dollars_fp": [["0.4600", "50.00"]]}}
    delta = lambda side, px, q: json.dumps({"type": "orderbook_delta", "msg": {"market_ticker": TK, "price_dollars": px, "delta_fp": q, "side": side}})   # noqa: E731
    m.hold(100, 1, json.dumps(snap))
    m.hold(200, 1, delta("no", "0.4700", "3.00"))
    m.hold(300, 1, delta("yes", "0.5200", "-50.00"))
    assert m.asks(TK) is None                                # nothing applied yet: the book is not known
    m.advance(150)
    assert m.asks(TK) == ([(D("0.54"), D("50.00"))], [(D("0.48"), D("50.00")), (D("0.98"), D("9.00"))])
    m.advance(250)                                           # a better NO bid is a cheaper YES ask
    assert m.asks(TK)[0] == [(D("0.53"), D("3.00")), (D("0.54"), D("50.00"))]
    # what our own earlier orders took is taken off the level they took it from
    assert m.asks(TK, {("yes", D("0.53")): D("3.00"), ("yes", D("0.54")): D("1.00")})[0] == [(D("0.54"), D("49.00"))]
    m.advance(350)
    assert m.asks(TK)[1] == [(D("0.98"), D("9.00"))]
    m.hold(400, 2, delta("yes", "0.5000", "1.00"))           # a new connection knows no book until its snapshot
    m.advance(450)
    assert m.asks(TK) is None
    m.hold(500, 2, json.dumps(snap))
    m.hold(600, 2, json.dumps({"type": "orderbook_delta", "msg": {"market_ticker": "OTHER", "price_dollars": "0.5", "delta_fp": "1", "side": "yes"}}))
    m.advance(10**9)
    assert m.asks(TK)[0] == [(D("0.54"), D("50.00"))] and m.asks("OTHER") is None


# ------------------------------------------------------------------------------------------ fills and exchange errors
def test_a_partial_fill_is_booked_at_its_actual_cost_and_the_rest_is_never_chased(make):
    r = make()
    r.start()
    out = r.run_all(at(60, lambda r: r.ex.inject.append("partial")))
    s = statuses(out)
    assert s[(60, "yes")] == "partial" and [s[k] for k in ALL_SIX[1:]] == ["filled"] * 5
    assert r.ex.create_calls == 6                            # one order a signal: the unfilled half was cancelled by the exchange and left
    row = r.ledger.intents("decision_ts=?", ((T0 + 60) * 1000,))
    assert len(row) == 1 and D(row[0]["filled_count"]) == D("0.5")
    assert D(row[0]["charged"]) == D(row[0]["actual_cost"]) + D(row[0]["actual_fee"]) == D("0.27") + D("0.0087") < D(row[0]["reserved"])
    assert budgets(out) == D("0.2787") + 2 * YES_COST + 3 * NO_COST
    mk = out["reconciliation"]["markets"][0]                 # 2.5 pairs netted; half a NO contract was held to settlement and lost
    assert mk["netting_payout"] == D("2.5") and mk["open_yes"] == 0 and mk["open_no"] == D("0.5") and mk["settlement_payout"] == 0
    assert out["unresolved"] == [] and out["reconciliation"]["reconciled"] and out["actual_stopped"] is None
    m = out["measurement"]                                   # paper filled the whole contract: the difference is execution, not a cap
    assert m["frozen_minus_pilot_total"] == 0 == m["cap_effect"]["dollars"] and m["execution_drag_total"] == (D("0.46") - D("0.0174")) - (D("0.23") - D("0.0087"))


def test_a_rejected_order_releases_its_reservation_and_the_run_goes_on(make):
    r = make()
    r.start()
    out = r.run_all(at(60, lambda r: r.ex.inject.append("reject")))
    s = statuses(out)
    assert s[(60, "yes")] == "rejected" and [s[k] for k in ALL_SIX[1:]] == ["filled"] * 5
    row = r.ledger.intents("decision_ts=?", ((T0 + 60) * 1000,))
    assert len(row) == 1 and D(row[0]["charged"]) == 0 and r.ex.create_calls == 6
    assert r.ledger.halted() is None and out["actual_stopped"] is None and out["reconciliation"]["reconciled"]
    assert out["measurement"]["missed_wins"]["n"] == 1       # the paper pilot filled it; the gap is reported, not hidden


def test_a_rate_limit_halts_and_ends_the_pilot(make):
    r = make()
    r.start()
    out = r.run_all(at(60, lambda r: r.ex.inject.append("rate_limit")))
    s = statuses(out)
    assert s[(60, "yes")] == "rejected" and [s[k] for k in ALL_SIX[1:]] == ["blocked:pilot_stopped:fault"] * 5
    assert r.ledger.halted() == "rate_limited" and r.ex.create_calls == 1 and out["actual_stopped"] == "fault" and budgets(out) == 0
    assert statuses(out, "paper") == {k: "filled" for k in ALL_SIX}        # the paper pilot met no rate limit


def test_a_lost_acknowledgement_after_a_fill_stays_open_with_its_whole_reservation_and_is_never_sent_again(make):
    r = make()
    r.start()
    r.ex.inject.append("lost_ack")                           # the first order is processed by the exchange; its answer never arrives
    for t in range(r.first_s, T0 + 61):
        r.step(t)
    row = r.ledger.intents()[0]
    assert row["status"] == L.UNKNOWN and D(row["charged"]) == D(row["reserved"]) == D("0.59")
    assert r.ledger.halted().startswith("ambiguous submit") and r.actual.stopped == "fault" and r.ex.create_calls == 1
    assert r.ex.pos[TK]["yes"] == 1                          # the exchange did fill it
    for t in range(T0 + 61, r.last_s + 1):
        r.step(t)
    out = r.finish()
    row = r.ledger.intents()[0]
    assert r.ex.create_calls == 1 and len(r.ledger.intents()) == 1          # nothing was sent again, by anything
    assert row["status"] == L.UNKNOWN and r.ledger.fills() == []             # the run's end settles nothing: `kt pilot recover` is the owner's
    assert out["unresolved"] == [row["intent_id"]] and budgets(out) == D("0.59") and not out["reconciliation"]["reconciled"]
    assert out["measurement"]["actual"]["net_pnl"] is None                   # unknown, not zero
    assert r.ledger.halted() and out["actual_stopped"] == "fault"           # the halt and the stop stay until the owner acts


def test_an_order_that_may_not_have_arrived_stays_unknown_and_a_look_around_releases_nothing(make):
    r = make()
    r.start()
    r.ex.inject.append("disconnect_before")                  # the connection dropped: the order never reached the exchange
    out = r.run_all()
    row = r.ledger.intents()[0]
    assert row["status"] == L.UNKNOWN and out["unresolved"] == [row["intent_id"]] and r.ex.create_calls == 1
    assert budgets(out) == D("0.59") and not out["reconciliation"]["reconciled"]         # the whole reservation stays locked
    with pytest.raises(resolution.ResolutionRefused, match="naming the order"):
        resolution.propose(r.ledger, r.ex, row["intent_id"], filled="0", answered_at="2027-01-05T12:40:00Z",
                           statement="Order list and fills for the market checked in the web app at 12:40 UTC: no such order.",
                           account=r.ACCOUNT)
    assert r.ledger.intent(row["intent_id"])["status"] == L.UNKNOWN and r.ledger.charged(f"market:{TK}") == D("0.59")
    assert r.ledger.halted() and r.ledger.get_meta("pilot_stopped") == "fault" and r.ex.create_calls == 1


def test_an_exchange_outage_blocks_the_signal_halts_and_ends_the_pilot(make):
    r = make()
    r.start()

    def outage(r):
        def down(ticker):
            raise ExchangeError("503 service unavailable")
        r.ex.get_market = down

    def hook(r, t_s):
        if t_s == T0 + 60:
            outage(r)
        if t_s == T0 + 100:
            del r.ex.get_market                              # the exchange is back; nothing resumes by itself
    out = r.run_all(hook)
    s = statuses(out)
    assert s[(60, "yes")] == "blocked:market_unavailable" and [s[k] for k in ALL_SIX[1:]] == ["blocked:pilot_stopped:fault"] * 5
    assert r.ledger.halted() == "market_unavailable: 503 service unavailable" and r.ex.create_calls == 0 and out["actual_stopped"] == "fault"


def test_an_exchange_pause_and_an_unreadable_account_each_halt(make):
    r = make(sub="a")
    r.start()
    out = r.run_all(at(60, lambda r: r.ex.set_status(TK, "paused")))
    assert statuses(out)[(60, "yes")] == "blocked:market_not_active" and r.ledger.halted() == "market_not_active: paused" and r.ex.create_calls == 0
    r2 = make(sub="b")
    r2.start()

    def unreadable(r):
        def down(ticker):
            raise ExchangeError("timeout")
        r.ex.get_position = down
    out = r2.run_all(lambda r, t: (unreadable(r) if t == T0 + 60 else None, r.ex.__dict__.pop("get_position", None) if t == T0 + 100 else None))
    assert statuses(out)[(60, "yes")] == "blocked:external_activity_or_drift" and "cannot read account state" in r2.ledger.halted()
    assert r2.ex.create_calls == 0 and out["actual_stopped"] == "fault"


def test_activity_on_the_account_that_the_engine_did_not_cause_halts_it(make):
    r = make()
    r.start()
    out = r.run_all(at(61, lambda r: r.ex.external_fill(TK, "yes", D(1), D("0.50"))))
    s = statuses(out)
    assert s[(60, "yes")] == "filled" and s[(61, "yes")] == "blocked:external_activity_or_drift"
    assert "ledger expects 1" in r.ledger.halted() and r.ex.create_calls == 1 and out["actual_stopped"] == "fault"


def test_loss_of_durable_storage_takes_the_run_down_and_nothing_more_is_sent(make):
    r = make()
    r.start()
    for t in range(r.first_s, T0 + 61):
        r.step(t)
    assert r.ex.create_calls == 1
    r.ledger.db.close()                                      # the disk under the pilot ledger is gone
    with pytest.raises((sqlite3.Error, Exception)) as e:
        r.step(T0 + 61)
    assert isinstance(e.value, sqlite3.Error) or "storage" in str(e.value).lower()
    assert r.ex.create_calls == 1
    r.ledger = None                                          # (closed above; nothing left for the fixture to close)


# ------------------------------------------------------------------------------------------ stale signals, switches, caps, margin
def test_a_decision_made_late_is_blocked_and_recorded_and_is_not_a_fault(make):
    r = make()
    r.start()

    def hook(r, t_s):
        r.lag_ms = 900 if t_s == T0 + 61 else 40
    out = r.run_all(hook)
    s = statuses(out)
    assert s[(60, "yes")] == s[(62, "yes")] == "filled" and s[(61, "yes")] == "blocked:safeguard"
    assert out["safeguard_blocks"] == [{"ts": (T0 + 61) * 1000, "ticker": TK, "side": "yes", "limit": "0.55", "count": "1",
                                        "why": "decided 900 ms after its second", "kind": "decided too long after its second"}]
    # ... and its effect is measured apart from the caps': what the frozen ledger says the blocked decision made, by cause
    causes = out["measurement"]["frozen_minus_pilot_by_cause"]
    late = causes["safeguard: decided too long after its second"]
    assert late["decisions"] == 1 == late["in_the_frozen_ledger"] and late["pilot_pnl"] == 0 and late["frozen_minus_pilot"] == late["frozen_pnl"]
    assert causes["sent by the pilot"]["decisions"] == 5 and set(causes) == {"safeguard: decided too long after its second", "sent by the pilot"}
    assert sum(c["frozen_minus_pilot"] for c in causes.values()) == out["measurement"]["frozen_minus_pilot_total"] == late["frozen_pnl"]
    # a safeguard's block is not the caps': the all-cause difference is the safeguard's, and the cap effect is nothing
    assert out["measurement"]["cap_effect"]["decisions_blocked_by_the_caps"] == 0 == out["measurement"]["cap_effect"]["dollars"]
    assert r.ex.create_calls == 5 and out["actual_stopped"] is None and r.ledger.halted() is None
    detail = [b["detail"] for b in r.ledger.blocked() if b["reason"] == "safeguard"]
    assert detail == ["decided 900 ms after its second"]
    # the same block is in the paper ledger, and the uncapped frozen ledger still has all six
    assert statuses(out, "paper")[(61, "yes")] == "blocked:safeguard" and len(out["frozen"]) == 6


def test_the_stop_switch_blocks_every_later_signal(make):
    r = make()
    r.start()
    out = r.run_all(at(61, lambda r: open(r.stop_file, "w").close()))
    s = statuses(out)
    assert s[(60, "yes")] == "filled" and [s[k] for k in ALL_SIX[1:]] == ["blocked:stop_switch"] * 5 and r.ex.create_calls == 1
    # the paper order of second 60 would have arrived a second later, after the switch: it is blocked as well
    assert statuses(out, "paper") == {k: "blocked:stop_switch" for k in ALL_SIX}
    assert out["reconciliation"]["reconciled"]


def test_the_five_dollar_cap_ends_the_pilot_and_the_frozen_ledger_is_not_capped(make):
    r = make(script={s: ("yes", "0.55", "0.60") for s in range(60, 72)})
    r.start()
    out = r.run_all()
    s = statuses(out)
    assert [s[(k, "yes")] for k in range(60, 72)] == ["filled"] * 8 + ["blocked:cap"] + ["blocked:pilot_stopped:cap"] * 3
    assert r.ex.create_calls == 8 and out["actual_stopped"] == "cap" == out["paper_stopped"]
    assert budgets(out) == 8 * YES_COST == D("4.4592")       # the ninth would reserve 0.59 more: 5.0492 > 5.00
    assert statuses(out, "frozen") == {(k, "yes"): "filled" for k in range(60, 72)}
    cap = out["measurement"]["cap_effect"]                   # the four decisions the cap blocked, at the frozen ledger's fills and fees
    assert cap["decisions_blocked_by_the_caps"] == 4 and cap["of_those_with_an_unknown_frozen_outcome"] == 0 and cap["covers"] == "every decision the caps blocked"
    assert out["measurement"]["frozen_minus_pilot_total"] == cap["dollars"] == 4 * (D("0.46") - D("0.0174")) and out["measurement"]["execution_drag_total"] == 0


def test_the_margin_is_judged_on_the_expected_fee_of_the_account_not_on_the_reservation(make):
    script = {60: ("yes", "0.55", "0.589"), 61: ("yes", "0.55", "0.58")}
    r = make(script=script, sub="direct")
    r.start()
    s = statuses(r.run_all())
    # direct member: fee 0.0174 at the limit, edge 0.0216 >= 0.02 -> sent. The 0.04 reservation plays no part.
    assert s[(60, "yes")] == "filled" and s[(61, "yes")] == "blocked:margin_erased_by_costs"
    r2 = make(script=script, sub="nondirect", membership="non_direct")
    r2.start()
    out = r2.run_all()
    # whole-cent account: fee 0.02 at the limit, edge 0.019 < 0.02 -> blocked and recorded
    assert statuses(out) == {(60, "yes"): "blocked:margin_erased_by_costs", (61, "yes"): "blocked:margin_erased_by_costs"}
    assert r2.ex.create_calls == 0 and out["actual_stopped"] is None and r2.ledger.halted() is None
    assert [b["reason"] for b in r2.ledger.blocked()] == ["margin_erased_by_costs"] * 2


def test_a_strategy_reporting_another_margin_is_refused(make):
    class Other(standin.ScriptedStrategy):
        required_margin = D("0.01")
    r = Rehearsal(standin.scenario(), os.path.join(make().state_dir, "m"), Other, ticker=TK)
    with pytest.raises(pilot.PilotBlocked, match="refusing to guess"):
        r.start()
    r.close()


# ------------------------------------------------------------------------------------------ the approved Strategy A (private)
def _real(tmp_path, **kw):
    from kalshi_trading.strategy import require_scope
    from kalshi_trading.strategy_a.client import StrategyA
    art = os.path.join(ROOT, "artifacts")
    pin = require_scope(art, "offline-replay")
    path = pin["path"] if os.path.isabs(pin["path"]) else os.path.join(ROOT, pin["path"])
    return Rehearsal(pilot_run.handoff_scenario(path), str(tmp_path / "state"),
                     lambda market: StrategyA(market, art, repo_root=ROOT, use="offline-replay"), ticker="SYN15M-A", artifacts_dir=art, **kw)


@private
def test_private_strategy_a_end_to_end_on_the_mock_exchange(tmp_path):
    r = _real(tmp_path)
    try:
        r.start()
        out = r.run_all()
        t0 = r.market["open_ts"]
        assert "SYNTHETIC" in out["label"] and "MOCK" in out["label"] and out["model_pin"].startswith("strategy-a-v1 outer=43df7dbed5b592de")
        assert out["orders_decided_by_the_rule"] == 192 and out["frozen_ledger"] == "192 orders through the frozen one-second code"
        # The frozen ledger that came out of the LIVE path (hub -> isolated process -> decisions -> frozen one-second code) is the
        # handoff's own expected primary ledger for this market, order for order: time, side, limit, fill, cost, fee, arrival.
        with open(os.path.join(r.artifacts_dir, "strategy-a-43df7dbed5b592de", "fixtures", "scenario", "expected.json")) as fh:
            exp = json.load(fh)["ledgers"]["S3, one second (the registered primary accounting)"]
        rows = [i for i, tk in enumerate(exp["ticker"]) if tk == "SYN15M-A"]
        assert len(rows) == 192 == len(out["frozen"])
        for i in rows:
            o = out["frozen"][("SYN15M-A", exp["t_ms"][i], ("yes", "no")[exp["side"][i]])]
            filled = D(exp["got_hundredths"][i]) / 100
            assert D(o["filled"]) == filled and D(o["limit"]) == D(exp["limit_px"][i]) / 10000 and D(o["fee"]) == D(exp["fee_direct_micro"][i]) / 10**6
            assert (D(o["avg_price"]) * filled if filled else 0) == D(exp["cost_micro"][i]) / 10**6
            assert (o["arrival_ms"], o["frozen_status"], o["flagged"]) == (exp["a_ms"][i], exp["status"][i], exp["flagged"][i])
        sent = sorted(k for k, o in out["actual"].items() if o["status"] == "filled")
        assert [(k[1] - t0) // 1000 for k in sent] == list(range(70, 78)) and out["orders_sent_to_the_mock_exchange"] == 8
        assert out["actual_stopped"] == "cap" == out["paper_stopped"] and budgets(out) == D("4.4592")
        assert out["paper_vs_frozen_on_the_same_orders"] == {"orders_given_to_both": 8, "identical_fill_and_price": 8, "first_difference": None,
                                                             "orders_the_frozen_code_could_not_read": 0}
        blocked = [o for o in out["actual"].values() if o["status"] == "blocked"]
        assert len(blocked) == 184 and {o["reason"] for o in blocked} == {"cap", "pilot_stopped:cap"}
        assert out["feed_faults"] == [] and out["numbering_breaks"] == [] and out["safeguard_blocks"] == []
        assert out["unresolved"] == [] and out["reconciliation"]["reconciled"]
        assert out["measurement"]["execution_drag_total"] == 0
    finally:
        r.close()


@private
def test_private_strategy_a_restart_and_feed_faults(tmp_path):
    r = _real(tmp_path)
    try:
        r.start()
        t0 = r.market["open_ts"] // 1000
        for t in range(r.first_s, t0 + 73):                  # the rule's first orders are at seconds 70, 71 and 72
            r.step(t)
        assert r.ex.create_calls == 3
        r.crash()
        rec = r.restart()                                    # a new isolated strategy process, warmed up again
        assert rec["pilot_stopped"] == "restart" and rec["unresolved"] == []
        for t in range(t0 + 73, t0 + 200):
            r.step(t)
        out = r.finish()
        assert r.ex.create_calls == 3 and out["actual_stopped"] == "restart" and out["frozen_ledger"].startswith("unavailable")
        # The new process was never given this market's listing or a book snapshot (a real restart would fetch both),
        # so the frozen rule has no row for it and decides nothing: the safe outcome, with the pilot stopped on top.
        assert out["orders_decided_by_the_rule"] == 0 and list(out["skips_by_reason"]) == ["no row: the market is not open at this second or was not listed"]
        assert budgets(out) == 3 * YES_COST and out["reconciliation"]["reconciled"]
    finally:
        r.close()
    r = _real(tmp_path / "silent")
    try:
        r.start()
        t0 = r.market["open_ts"] // 1000
        r.drop = {"coinbase": [(t0 + 20, t0 + 40)]}          # one venue silent for 20 s before the rule's first order
        for t in range(r.first_s, t0 + 120):
            r.step(t)
        out = r.finish()
        f = out["feed_faults"][0]
        assert f["reason"].startswith("coinbase: silent for") and f["stopped"] == ["paper", "actual"] and r.ex.create_calls == 0
        assert out["actual_stopped"] == "fault" and out["orders_decided_by_the_rule"] > 0       # the rule itself went on with two venues
        assert {o["reason"] for o in out["actual"].values()} == {"pilot_stopped:fault"}
    finally:
        r.close()
