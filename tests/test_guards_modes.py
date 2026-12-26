"""Release gate, protected window, shadow/pilot gates, production check, demo."""
import ast
import json
import os
import subprocess
import sys
from datetime import datetime, timezone
from decimal import Decimal as D

import pytest

from conftest import Clock, T, stage_b_on, grant_all
from kalshi_trading import guards
from kalshi_trading import ledger as L
from kalshi_trading.engine import Health
from kalshi_trading.exchange import MockExchange
from kalshi_trading.fees import FeeBook, FeeSchedule, FeeScheduleMissing
from kalshi_trading.health import FeedMonitor, combined
from kalshi_trading.modes import demo, pilot, prodcheck, prodread, shadow
from kalshi_trading.modes.pilot_core import PilotSession
from kalshi_trading.strategy import Decision, ModelNotAvailable, load_strategy


def ms(*a):
    return int(datetime(*a, tzinfo=timezone.utc).timestamp() * 1000)


# ---- protected window & release ----------------------------------------------------------------
def test_protected_window_timestamps_and_tickers():
    assert guards.is_protected_ts(ms(2026, 12, 8)) and guards.is_protected_ts(ms(2026, 12, 28, 23, 59))
    assert guards.is_protected_ts(ms(2026, 12, 20, 12)) and guards.is_protected_ts(ms(2026, 12, 29, 4))
    assert not guards.is_protected_ts(ms(2026, 12, 6, 23)) and not guards.is_protected_ts(ms(2027, 1, 5))
    for t in ("KXBTC15M-26DEC081500-00", "KXBTC15M-26DEC281945-45", "KXBTCD-26DEC2017-T100000"):
        with pytest.raises(guards.IsolationError):
            guards.assert_ticker_allowed(t)
    guards.assert_ticker_allowed("KXBTC15M-27JAN051500-00")
    guards.assert_ticker_allowed("KXBTC15M-25DEC201500-00")      # a different year


def test_calendar_date_alone_never_releases(tmp_path):
    clock = Clock(ms(2027, 6, 1))                 # long after the scheduled read
    control = L.Ledger(str(tmp_path / "control.db"), clock=clock)
    with pytest.raises(guards.NotReleased):
        guards.require_release(control)
    assert any(b.startswith("release") for b in shadow.readiness(control, str(tmp_path))["blockers"])
    with pytest.raises(guards.NotReleased):
        guards.ack_release(control, "yes it happened", "owner")              # wrong statement
    with pytest.raises(guards.NotReleased):
        guards.ack_release(control, guards.RELEASE_STATEMENT, " ")
    guards.ack_release(control, guards.RELEASE_STATEMENT, "owner", read_completed_ms=guards.READ_SCHEDULED_MS, evidence="made up, in a test")
    assert guards.require_release(control)["by"] == "owner"


def test_acknowledgment_refused_before_the_scheduled_read(tmp_path):
    control = L.Ledger(str(tmp_path / "control.db"), clock=Clock(ms(2026, 12, 29, 23)))
    with pytest.raises(guards.NotReleased):
        guards.ack_release(control, guards.RELEASE_STATEMENT, "owner", read_completed_ms=guards.READ_SCHEDULED_MS, evidence="made up, in a test")
    assert control.get_meta("release_ack") is None


def test_unreleased_btc_strategy_is_rejected_everywhere(tmp_path):
    control = L.Ledger(str(tmp_path / "control.db"))
    art = str(tmp_path / "artifacts")
    with pytest.raises(ModelNotAvailable):
        load_strategy("strategy-a", {}, art)
    with pytest.raises(guards.IsolationError):
        shadow.require_ready(control, art)
    ex = MockExchange()
    ex.add_market("KXBTC15M-27JAN051500-00", close_ts=10**15)
    led = L.Ledger(str(tmp_path / "pilot.db"), writer=True)
    with pytest.raises(pilot.PilotBlocked, match="release"):
        pilot.preview(ex, control, led, art, ticker="KXBTC15M-27JAN051500-00", account="a", end_ts=10**15)
    assert led.armed() == [] and ex.create_calls == 0
    led.close()


def test_release_alone_is_not_enough_for_shadow_or_pilot(tmp_path):
    control = L.Ledger(str(tmp_path / "control.db"), clock=Clock(ms(2027, 1, 2)))
    guards.ack_release(control, guards.RELEASE_STATEMENT, "owner", read_completed_ms=guards.READ_SCHEDULED_MS, evidence="made up, in a test")
    grant_all(control)
    r = shadow.readiness(control, str(tmp_path))
    assert not r["ready"] and not any(b.startswith("release") for b in r["blockers"])
    assert any(b.startswith("input options:") and "fall back silently" in b for b in r["blockers"])   # no silent fallback
    assert any(b.startswith("input warmup:") for b in r["blockers"])        # a new start is never assumed to be warm
    assert r["can_send_orders"] is False
    assert any(b.startswith("model") for b in r["blockers"]) and any(b.startswith("parity") for b in r["blockers"])
    g = pilot.gates(control, str(tmp_path))
    assert any(b.startswith("shadow:") for b in g) and any(b.startswith("safety:") for b in g)
    assert any(b.startswith("account:") for b in g)


def test_pilot_refuses_multi_market_protected_and_non_series_tickers(tmp_path):
    led = L.Ledger(str(tmp_path / "pilot.db"), writer=True)
    kw = dict(account="a", end_ts=10**15)
    with pytest.raises(pilot.PilotBlocked, match="multi-market"):
        pilot.preview(MockExchange(), None, led, str(tmp_path), ticker="KXBTC15M-27JAN051500-00", market_count=2, **kw)
    with pytest.raises(pilot.PilotBlocked, match="KXBTC15M"):
        pilot.preview(MockExchange(), None, led, str(tmp_path), ticker="KXWEATHER-1", **kw)
    with pytest.raises(guards.IsolationError):
        pilot.preview(MockExchange(), None, led, str(tmp_path), ticker="KXBTC15M-26DEC201500-00", **kw)
    assert pilot.PER_MARKET_CAP == D("5.00") and pilot.PILOT_TOTAL_CAP == D("5.00")
    led.close()


# ---- pilot session caps ------------------------------------------------------------------------
def _session(tmp_path, cap="5", expiry=None):
    from conftest import Rig
    rig = Rig(tmp_path, cap=cap, mode="pilot")
    return rig, PilotSession(rig.engine, T, expiry_ts=expiry or rig.clock.t + 10**6)


def _d(ts, side="yes", count="1", limit="0.40", ticker=T):
    return Decision(ts, ticker, {}, None, side, D(count), D(limit), D("0.5"))


def test_pilot_one_contract_per_second_stops_at_first_cap_and_stays_stopped(tmp_path):
    rig, s = _session(tmp_path, cap="1.00")
    rig.ex.set_book(T, yes_asks=[(D("0.39"), D("100"))])
    assert s.on_decision(Decision(1000, T, {}, "no_edge")) is None
    out = s.on_decision(_d(1000, count="7"))
    assert out.status == L.FILLED and D(rig.ledger.intents()[0]["count"]) == 1      # never more than one contract
    assert s.on_decision(_d(1500)).reason == "one_order_per_second"
    assert s.on_decision(_d(2000, ticker="SYNTH-OTHER-9")).reason == "other_market"
    assert s.on_decision(_d(3000)).status == L.FILLED                             # 0.41 + 0.41 = 0.82 charged
    assert s.on_decision(_d(4000)).reason.startswith("cap") and s.stopped == "cap"
    assert s.on_decision(_d(5000, limit="0.05")).reason == "pilot_stopped:cap"     # no shrinking to fit the budget
    rig.restart()
    s2 = PilotSession(rig.engine, T, expiry_ts=rig.clock.t + 10**6)
    assert s2.on_decision(_d(6000)).reason == "pilot_stopped:cap" and rig.ex.create_calls == 2
    assert rig.ledger.charged("total") <= D("1.00")
    assert [b["reason"] for b in rig.ledger.blocked()][-1] == "pilot_stopped:cap"   # every blocked signal recorded
    rig.ledger.close()


def test_pilot_stops_on_expiry_and_fault(tmp_path):
    rig, s = _session(tmp_path)
    rig.clock.t = s.expiry_ts
    assert s.on_decision(_d(1000)).reason == "pilot_stopped:expiry" and rig.ex.create_calls == 0
    rig.ledger.close()
    rig, s = _session(tmp_path / "f")
    assert s.on_decision(_d(1000), Health(False, "book stale")).status == "BLOCKED" and s.stopped == "fault"
    rig.ledger.close()


def test_pilot_opposing_signals_net_on_exchange_but_budget_counts_gross(tmp_path):
    rig, s = _session(tmp_path)
    s.on_decision(_d(1000))
    s.on_decision(_d(2000, side="no", limit="0.75"))
    assert rig.ex.get_position(T) == 0
    assert rig.ledger.charged("total") == D("0.32") + D("0.74")
    assert rig.engine.expected_position(T) == 0 and s.on_decision(_d(3000)).status == L.FILLED   # no false drift halt
    rig.ledger.close()


# ---- feed health -------------------------------------------------------------------------------
def test_feed_monitor_staleness_gaps_order_and_warmup():
    m = FeedMonitor("book", max_age_ms=3000, warmup_ms=10_000)
    assert not m.status(0).ok
    for i in range(12):
        m.observe(i * 1000, i)
    assert not FeedMonitor("x", max_age_ms=1, warmup_ms=5).status(0).ok
    assert m.status(11_000).ok and not m.status(15_000).ok                    # stale
    m.observe(12_000, 13)                                                     # sequence gap
    assert "sequence gap" in m.status(12_000).reason and "gap" in combined([m], 12_000).reason
    w = FeedMonitor("hist", max_age_ms=3000, warmup_ms=10_000)
    w.observe(0, 0)
    w.observe(5000, 1)
    assert "warm-up" in w.status(5000).reason                                 # no assumption of a full window on day one
    o = FeedMonitor("spot", max_age_ms=3000)
    o.observe(5000, 0)
    o.observe(4000, 1)
    assert "out-of-order" in o.status(5000).reason


# ---- production connectivity check (exercised on the mock only) -------------------------------
PC = "KXHIGHNY-TEST-1"


def _pc(tmp_path, clock=None, fees=True, stage_a=True):
    clock = clock or Clock()
    ex = MockExchange(clock=clock)
    ex.add_market(PC, category="Climate and Weather", title="Highest temperature in NYC today?")
    ex.set_book(PC, yes_asks=[(D("0.10"), D("5"))])
    led = L.Ledger(str(tmp_path / "prodcheck.db"), writer=True, clock=clock)
    book = FeeBook([FeeSchedule("KXHIGHNY", D("0.07"), "t", "n/a")] if fees else [])
    if stage_a:
        assert _stage_a(ex, led, book)["passed"]
    stage_b_on(led, tmp_path)
    return ex, led, book, clock


def _stage_a(ex, led, book, account="acct", ticker=PC, **kw):
    return prodread.read_check(ex, led, book, account=account, ticker=ticker, sleep=lambda s: None, **kw)


def test_prodcheck_preview_then_single_execution(tmp_path):
    ex, led, fees, clock = _pc(tmp_path)
    p = prodcheck.preview(ex, led, fees, ticker=PC, side="yes", count="2", limit="0.15", account="acct")
    assert (p["book_side"], p["wire_price"], p["max_purchase_cost"]) == ("bid", "0.1500", "0.30")
    assert D(p["max_total_cost"]) == D("0.30") + D(p["fee_bound"]) == D(p["possible_loss"])
    assert "resolves YES" in p["payout"] and ex.create_calls == 0
    kw = dict(run_id=p["run_id"], account="acct", stop_file=str(tmp_path / "STOP"))
    with pytest.raises(prodcheck.CheckRefused):
        prodcheck.execute(ex, led, fees, approval="APPROVE", **kw)
    with pytest.raises(prodcheck.CheckRefused):
        prodcheck.execute(ex, led, fees, approval=p["approval_phrase"], **dict(kw, account="other"))
    assert ex.create_calls == 0
    r = prodcheck.execute(ex, led, fees, approval=p["approval_phrase"], **kw)
    assert r["submitted"] and r["fill_confirmed"] and not r["settlement_reconciled"] and r["excluded_from_strategy_metrics"]
    with pytest.raises(prodcheck.CheckRefused):                               # repeated approval
        prodcheck.execute(ex, led, fees, approval=p["approval_phrase"], **kw)
    with pytest.raises(prodcheck.CheckRefused):                               # no second check on this ledger
        prodcheck.preview(ex, led, fees, ticker=PC, side="yes", count="1", limit="0.15", account="acct")
    assert ex.create_calls == 1 and led.armed() == []
    ex.settle(PC, "no")
    f = prodcheck.follow_up(ex, led, r["order_id"])
    assert f["settlement_reconciled"] and D(f["net_pnl"]) == -(D(f["cost"]) + D(f["fee"])) and ex.create_calls == 1
    led.close()


def test_prodcheck_zero_fill_is_reported_as_submission_only(tmp_path):
    ex, led, fees, _ = _pc(tmp_path)
    p = prodcheck.preview(ex, led, fees, ticker=PC, side="yes", count="1", limit="0.05", account="acct")
    r = prodcheck.execute(ex, led, fees, run_id=p["run_id"], approval=p["approval_phrase"], account="acct",
                          stop_file=str(tmp_path / "STOP"))
    assert r["submitted"] and not r["fill_confirmed"] and "only submission and cancellation" in r["note"]
    led.close()


class Spy(MockExchange):
    reads = 0

    def get_market(self, ticker):
        Spy.reads += 1
        return super().get_market(ticker)


@pytest.mark.parametrize("ticker", ["KXBTC15M-27JAN051500-00", "KXBTCD-27JAN0517-T1", "KXETH-27JAN05", "KXSOLD-1"])
def test_prodcheck_rejects_crypto_ticker_before_any_request(tmp_path, ticker):
    ex, led, fees, _ = _pc(tmp_path)
    spy = Spy()
    Spy.reads = 0
    with pytest.raises(prodcheck.CheckRefused, match="crypto"):
        prodcheck.preview(spy, led, fees, ticker=ticker, side="yes", count="1", limit="0.10", account="acct")
    assert Spy.reads == 0 and led.armed() == []
    led.close()


def test_prodcheck_refusals(tmp_path):
    ex, led, fees, clock = _pc(tmp_path)
    kw = dict(side="yes", limit="0.15", account="acct")
    with pytest.raises(prodcheck.CheckRefused, match="ceiling"):
        prodcheck.preview(ex, led, fees, ticker=PC, count="33", **kw)          # 4.95 + fees > 5.00
    with pytest.raises(prodcheck.CheckRefused, match="whole"):
        prodcheck.preview(ex, led, fees, ticker=PC, count="0.5", **kw)
    with pytest.raises(FeeScheduleMissing):
        prodcheck.preview(ex, led, FeeBook([]), ticker=PC, count="1", **kw)
    ex.add_market("KXFED-TEST-1", category="Crypto")
    with pytest.raises(prodcheck.CheckRefused):
        prodcheck.preview(ex, led, fees, ticker="KXFED-TEST-1", count="1", **kw)
    ex.add_market("KXHIGHNY-TEST-2", category="Climate", title="Will bitcoin exceed 100k while NYC is hot?")
    with pytest.raises(prodcheck.CheckRefused):
        prodcheck.preview(ex, led, fees, ticker="KXHIGHNY-TEST-2", count="1", **kw)
    ex.add_market("KXHIGHNY-TEST-3", category="")
    with pytest.raises(prodcheck.CheckRefused, match="category"):
        prodcheck.preview(ex, led, fees, ticker="KXHIGHNY-TEST-3", count="1", **kw)
    p = prodcheck.preview(ex, led, fees, ticker=PC, count="1", **kw)
    ex.external_fill(PC, "yes", D("1"), D("0.1"))                              # position appears after preview
    with pytest.raises(prodcheck.CheckRefused, match="position"):
        prodcheck.execute(ex, led, fees, run_id=p["run_id"], approval=p["approval_phrase"], account="acct",
                          stop_file=str(tmp_path / "STOP"))
    with pytest.raises(prodcheck.CheckRefused, match="position"):
        prodcheck.preview(ex, led, fees, ticker=PC, count="1", **kw)
    assert ex.create_calls == 0
    led.close()


def test_prodcheck_expired_approval_and_demo_env_refused(tmp_path):
    ex, led, fees, clock = _pc(tmp_path)
    p = prodcheck.preview(ex, led, fees, ticker=PC, side="no", count="1", limit="0.95", account="acct")
    assert (p["book_side"], p["wire_price"]) == ("ask", "0.0500")
    clock.t += 300_000
    with pytest.raises(prodcheck.CheckRefused, match="expired"):
        prodcheck.execute(ex, led, fees, run_id=p["run_id"], approval=p["approval_phrase"], account="acct",
                          stop_file=str(tmp_path / "STOP"))
    ex.env = "demo"
    with pytest.raises(prodcheck.CheckRefused):
        prodcheck.preview(ex, led, fees, ticker=PC, side="yes", count="1", limit="0.1", account="acct")
    assert ex.create_calls == 0
    led.close()


def test_prodcheck_module_cannot_reach_strategy_or_research_code():
    forbidden = {"strategy", "replay", "shadow", "pilot", "pilot_core", "measure", "importer", "health", "demo"}
    src = open(os.path.join("src", "kalshi_trading", "modes", "prodcheck.py")).read()
    names = set()
    for node in ast.walk(ast.parse(src)):
        if isinstance(node, ast.ImportFrom):
            names |= {a.name for a in node.names} | set((node.module or "").split("."))
        elif isinstance(node, ast.Import):
            names |= {p for a in node.names for p in a.name.split(".")}
    assert not names & forbidden
    code = ("import sys, kalshi_trading.modes.prodcheck\n"
            "print([m for m in sys.modules if m.startswith('kalshi_trading')])")
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, env=dict(os.environ, PYTHONPATH="src"))
    loaded = {m.split(".")[-1] for m in eval(out.stdout)}
    assert loaded and not loaded & forbidden


# ---- demo ---------------------------------------------------------------------------------------
def test_demo_simulated_scenarios_all_pass_and_are_labeled(tmp_path):
    res = demo.run_scenarios(str(tmp_path))
    assert len(res) == 7 and all(r["passed"] for r in res) and all("SIMULATED" in r["label"] for r in res)


def test_demo_order_refuses_non_demo_host_and_crypto_while_sealed(tmp_path):
    led = L.Ledger(str(tmp_path / "d.db"), writer=True)
    ex = MockExchange()
    kw = dict(side="yes", count="1", limit="0.1", account="a", stop_file="x")
    with pytest.raises(guards.IsolationError):
        demo.demo_order(ex, led, FeeBook([]), ticker="KXHIGHNY-1", **kw)        # mock/prod env is not the demo host
    ex.env = "demo"
    with pytest.raises(guards.IsolationError, match="crypto"):
        demo.demo_order(ex, led, FeeBook([]), ticker="KXBTC15M-27JAN051500-00", **kw)
    assert ex.create_calls == 0
    led.close()
