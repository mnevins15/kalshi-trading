"""Phase 2: exchange fee model, margin vs reservation, account binding, UNKNOWN resolution, sizing, feeds, live loop."""
import datetime as dt
import random
from decimal import Decimal as D

import pytest

from conftest import Clock, Rig, T, grant_all
from kalshi_trading import feeds, guards, resolution, sizing
from kalshi_trading import kalshi_client as kc
from kalshi_trading import ledger as L
from kalshi_trading.engine import Engine, Health, PermitError, WritePermit
from kalshi_trading.exchange import MarketInfo, MockExchange
from kalshi_trading.fees import (PRECISION, FeeBook, FeeSchedule, FeeScheduleMissing, OrderFeeTracker)
from kalshi_trading.live_loop import LiveLoop, LoopBlocked
from kalshi_trading.modes import replay
from kalshi_trading.money import TickTable
from kalshi_trading.strategy import SyntheticTestAdapter


# ---- documented fee mechanics --------------------------------------------------------------------
def test_fee_rounding_matches_documented_examples():
    t = OrderFeeTracker(D("0.01"))                                  # FCM-cleared example from the fee rounding page
    r = t.fill(D("1"), D("0.055"), D("0.00363825"))
    assert (r["trade_fee"], r["rounding_fee"], r["balance_change"]) == (D("0.003639"), D("0.001361"), D("-0.06"))
    assert r["trade_fee"] + r["rounding_fee"] == D("0.005")
    t = OrderFeeTracker(D("0.01"))                                  # accumulator example: 0.004 per fill
    rebates = []
    for _ in range(3):
        t.accumulator += D("0.004")
        rb = (t.accumulator // D("0.01")) * D("0.01")
        t.accumulator -= rb
        rebates.append(rb)
    assert rebates == [0, 0, D("0.01")] and t.accumulator == D("0.002")


def test_reservation_is_separate_from_and_never_below_the_expected_fee():
    for frac in (True, False):
        rule = FeeSchedule("SYNTH", D("0.07"), "t", "n/a", fractional_fills=frac)
        for cents in range(1, 100):
            p = D(cents) / 100
            assert rule.expected(D("1"), p) <= rule.worst_case(D("1"), p) <= rule.ceiling(D("1"), p)
    whole = FeeSchedule("SYNTH", D("0.07"), "t", "n/a", fractional_fills=False)
    frac = FeeSchedule("SYNTH", D("0.07"), "t", "n/a")
    assert (whole.expected(D("1"), D("0.40")), whole.ceiling(D("1"), D("0.40")), frac.ceiling(D("1"), D("0.40"))) == \
        (D("0.0168"), D("0.03"), D("0.04"))
    assert whole.expected(D("1"), D("0.40")) == frac.expected(D("1"), D("0.40"))    # economics unaffected


def test_direct_and_non_direct_members_pay_different_expected_fees():
    rule = FeeSchedule("SYNTH", D("0.07"), "t", "n/a")
    direct = FeeBook([rule], membership="direct").for_ticker("SYNTH-1")
    fcm = FeeBook([rule], membership="non_direct").for_ticker("SYNTH-1")
    assert direct.expected(D("1"), D("0.40")) == D("0.0168")        # 0.07*0.4*0.6, aligned to $0.0001
    assert fcm.expected(D("1"), D("0.40")) == D("0.02")             # aligned to $0.01
    assert direct.expected(D("0.5"), D("0.333")) == D("0.0078")     # fractional fill: cost+fee floor to $0.0001
    with pytest.raises(ValueError):
        FeeBook([rule], membership="vip")


@pytest.mark.parametrize("membership", ["direct", "non_direct"])
@pytest.mark.parametrize("fractional", [True, False])
def test_reservation_covers_every_fragmentation_at_or_better_than_the_limit(membership, fractional):
    """Brute force: random and adversarial splits at any better price never exceed the reservation."""
    rng = random.Random(7)
    rule = FeeBook([FeeSchedule("SYNTH", D("0.07"), "t", "n/a", multiplier=D("1.5"), fractional_fills=fractional)],
                   membership=membership).for_ticker("SYNTH-1")
    worst_gap = D("9")
    for n in range(3000):
        count = D(rng.choice([1, 1, 2, 3, 7, 20]))
        limit = D(rng.randint(1, 99)) / 100
        tracker, left, paid = rule.tracker(), count, D(0)
        dust = n % 3 == 0                              # adversarial: the smallest possible fills throughout
        while left > 0:
            if fractional:
                take = min(left, D("0.01") if dust else D(rng.choice([1, 50, 100])) / 100 * D(rng.randint(1, 3)))
            else:
                take = min(left, D(1) if dust else D(rng.randint(1, 3)))
            price = D(rng.randint(1, int(limit * 10000))) / 10000   # any price at or better than the limit, 4 dp
            paid += -tracker.fill(take, price, rule.model_fee(take, price))["balance_change"]
            left -= take
        budget = count * limit + rule.ceiling(count, limit)
        assert paid <= budget
        assert paid <= count * limit + rule.worst_case(count, limit)   # the analytic bound itself holds, before slack
        worst_gap = min(worst_gap, budget - paid)
    assert worst_gap >= 0


def test_versioned_rules_event_override_and_effective_dates():
    book = FeeBook.from_config([
        dict(series="KXFOO", taker_rate="0.07", source="s", as_of="2026-01-01", effective_to="2026-06-30"),
        dict(series="KXFOO", taker_rate="0.07", multiplier="2", source="s", as_of="2026-07-01", effective_from="2026-07-01"),
        dict(event="KXFOO-27JAN01", taker_rate="0.07", multiplier="0", source="s", as_of="2026-07-01", verified=True),
    ], dict(version="v3", membership="direct", membership_confirmed=True))
    assert book.version == "v3"
    assert book.for_ticker("KXFOO-26MAR01-A", on_date="2026-03-01").multiplier == 1
    assert book.for_ticker("KXFOO-26AUG01-A", on_date="2026-08-01").multiplier == 2
    ev = book.for_ticker("KXFOO-27JAN01-B", on_date="2027-01-01")
    assert ev.scope == "event" and ev.multiplier == 0 and ev.expected(D("1"), D("0.5")) == 0
    with pytest.raises(FeeScheduleMissing):
        book.for_ticker("KXBAR-1")
    with pytest.raises(FeeScheduleMissing):
        FeeBook.from_config([dict(series="KXFOO", taker_rate="0.07", source="s", as_of="2026-07-01", effective_from="2026-07-01")]
                            ).for_ticker("KXFOO-1", on_date="2026-01-01")


def _market(fee_type="quadratic", mult="1"):
    return MarketInfo("KXFOO-1", "active", "Weather", "KXFOO", "t", TickTable.linear_cent(), None, None, fee_type, mult)


def test_rule_must_agree_with_exchange_and_be_verified_for_production():
    rule = dict(series="KXFOO", taker_rate="0.07", source="s", as_of="2026-01-01")
    book = FeeBook.from_config([rule], dict(membership_confirmed=True))
    assert book.rule_for_market(_market(), env="demo").series == "KXFOO"
    with pytest.raises(FeeScheduleMissing, match="multiplier"):
        book.rule_for_market(_market(mult="2"), env="demo")          # e.g. a series with a non-standard multiplier
    with pytest.raises(FeeScheduleMissing, match="not implemented"):
        book.rule_for_market(_market(fee_type="flat"), env="demo")
    with pytest.raises(FeeScheduleMissing, match="verified"):
        book.rule_for_market(_market(), env="prod")
    unconfirmed = FeeBook.from_config([dict(rule, verified=True)], dict(membership_confirmed=False))
    with pytest.raises(FeeScheduleMissing, match="membership"):
        unconfirmed.rule_for_market(_market(), env="prod")
    ok = FeeBook.from_config([dict(rule, verified=True)], dict(membership_confirmed=True))
    assert ok.rule_for_market(_market(), env="prod").verified
    for confirmed in (True, False):                 # the rules on a missing fee hold at a direct member's unit alone (`finality.fee_missing`)
        other = FeeBook.from_config([dict(rule, verified=True)], dict(membership="non_direct", membership_confirmed=confirmed))
        assert other.rule_for_market(_market(), env="demo").precision == D("0.01")
        with pytest.raises(FeeScheduleMissing, match="non-direct"):
            other.rule_for_market(_market(), env="prod")


def test_no_fee_rule_is_built_in_for_kxbtc15m():
    with pytest.raises(FeeScheduleMissing):
        FeeBook.from_config([]).for_ticker("KXBTC15M-27JAN051500-00")


def test_reservation_never_changes_economic_eligibility(tmp_path):
    """Same signals, wildly different reservation slack: identical margin decisions."""
    outcomes = []
    for i, slack in enumerate(("0", "0.01", "0.25")):
        rig = Rig(tmp_path / str(i))
        rig.fees = FeeBook([FeeSchedule("SYNTH", D("0.07"), "t", "n/a", rounding_slack=D(slack))])
        rig.restart()
        res = []
        for j, fv in enumerate(("0.425", "0.43", "0.436", "0.4368", "0.44", "0.50")):
            o = rig.buy(limit="0.40", fair_value=D(fv), required_margin=D("0.02"), ts=j + 1)
            res.append(o.reason.startswith("margin_erased"))
        outcomes.append(res)
        rig.ledger.close()
    assert outcomes[0] == outcomes[1] == outcomes[2] == [True, True, True, False, False, False]


# ---- account binding -----------------------------------------------------------------------------
def test_binding_includes_environment_key_fingerprint_and_subaccount():
    a = kc.Credentials("demo", "key-A", "/x").account
    assert a != kc.Credentials("demo", "key-B", "/x").account            # rotated key
    assert a != kc.Credentials("demo", "key-A", "/x", subaccount=2).account
    assert a != kc.Credentials("prod", "key-A", "/x").account
    assert "key-A" not in a and a.endswith("-sub0")
    from kalshi_trading.exchange import OrderRequest
    assert kc.order_body(OrderRequest("X-1", "bid", D("0.15"), D("1"), "c"), subaccount=3)["subaccount"] == 3


def test_credential_rotation_requires_deliberate_rebind_and_revokes_authorizations(tmp_path):
    rig = Rig(tmp_path)
    rig.buy()
    rig.ledger.create_authorization(run_id="r", kind="k", preview_hash="h", account="acct", env="mock",
                                    expires_ts=rig.clock.t + 10**6, preview={})
    rig.ledger.close()
    led = L.Ledger(rig.path, writer=True, clock=rig.clock)
    new = dict(ledger=led, api=rig.ex, mode="replay", account="rotated", fees=rig.fees, scopes={"total": D("5")},
               permit=WritePermit("mock", "rotated", "replay", frozenset([T])), stop_file=rig.stop_file, run_id="r2",
               model_pin="m")
    with pytest.raises(PermitError, match="rebind"):
        Engine(**new)                                                     # new credentials are refused by default
    with pytest.raises(L.LedgerError):
        led.rebind("prod|rotated", "owner")                               # never across environments
    with pytest.raises(L.LedgerError):
        led.rebind("mock|rotated", " ")
    assert led.rebind("mock|rotated", "owner") == "mock|acct" and led.armed() == []
    eng = Engine(**new)
    assert rig.ledger is not led and eng.ledger.charged("total") == D("0.32")   # spent budget survives the rebind
    led.close()


def test_rebind_refused_while_an_order_is_unresolved(rig):
    rig.ex.inject.append("lost_ack")
    rig.buy()
    with pytest.raises(L.LedgerError, match="unresolved"):
        rig.ledger.rebind("mock|other", "owner")


def test_exchange_confirmed_identity_is_pinned_and_a_different_account_halts(tmp_path):
    rig = Rig(tmp_path)
    assert rig.buy().status == L.FILLED and rig.ledger.get_meta("exchange_user_id") == "mock-user"
    rig.ex.user_id = "someone-else"                                       # same key hash, different exchange account
    rig.ex.set_book(T, yes_asks=[(D("0.30"), D("5"))])
    o = rig.buy(ts=2)
    assert o.status == L.ACKED and "identity" in rig.ledger.halted()
    assert rig.ledger.charged("total") == D("0.32") + D("0.43")           # unconfirmed order keeps its reservation
    rig.ledger.close()
    rig2 = Rig(tmp_path / "b")
    rig2.engine.expected_user_id = "configured-user"                      # owner-configured identity must match too
    assert rig2.buy().status == L.ACKED and "identity" in rig2.ledger.halted()
    rig2.ledger.close()


def test_client_reports_identity_from_order_objects():
    """The identity read is account-wide, whatever subaccount the client uses: an older order made on the website, or
    in another subaccount, identifies the account too (docs/EXECUTION_KEY.md, section 3)."""
    import json

    def tr(method, host, path, headers, body):
        assert path == "/trade-api/v2/portfolio/orders?limit=1"          # no subaccount: every subaccount
        return 200, json.dumps({"orders": [{"order_id": "O", "user_id": "u-123"}], "cursor": ""}).encode()
    c = kc.KalshiClient("demo", "a", "k", lambda m: "s", transport=tr, subaccount=4)
    assert c.account_identity() == "u-123"


# ---- an UNKNOWN order and Kalshi's written statement about it (`resolution`; the recoveries that judge with it:
#      test_pilot_recovery.py, test_stage_b_recovery.py)
def _unknown(tmp_path, fault="disconnect_before"):
    rig = Rig(tmp_path)
    rig.ex.inject.append(fault)
    o = rig.buy()
    assert o.status == L.UNKNOWN
    rig.clock.t += 60_000
    return rig, o.intent_id


def _given(rig, iid, filled="0", **change):
    order = rig.ledger.intent(iid)["client_order_id"]
    return dict(filled=filled, answered_at=dt.datetime.fromtimestamp(rig.clock.t / 1000, dt.timezone.utc).isoformat(), account="acct",
                statement=f"Kalshi support, made-up ticket 4711, on order {order}: {filled} contracts of it were filled.") | change


def test_a_recorded_statement_releases_nothing_clears_nothing_and_sends_nothing(tmp_path):
    rig, iid = _unknown(tmp_path)
    given = _given(rig, iid)
    plan = resolution.propose(rig.ledger, rig.ex, iid, **given)["plan"]
    assert rig.ledger.statement(iid) is None                                                    # shown, not recorded
    resolution.record(rig.ledger, rig.ex, iid, plan=plan, by="owner", **given)
    kept = rig.ledger.statement(iid)
    assert (kept["filled"], kept["by"], kept["text"]) == ("0", "owner", given["statement"]) and kept["answered_ts"] == rig.clock.t
    assert rig.ledger.answered(iid) == (D(0), L.STATEMENT)
    assert rig.ledger.intent(iid)["status"] == L.UNKNOWN and rig.ledger.charged("total") == D("0.43") and rig.ledger.halted()
    assert rig.engine.unsettled() == [iid] and rig.buy(ts=9).status == "BLOCKED" and rig.ex.create_calls == 1
    with pytest.raises(L.LedgerError):
        rig.ledger.clear_halt("owner")
    rig.ledger.close()


def test_a_statement_is_refused_where_the_exchange_shows_more_or_the_orders_own_answer_is_on_record(tmp_path):
    R = resolution.ResolutionRefused
    rig, iid = _unknown(tmp_path, "lost_ack")                             # the order DID execute
    with pytest.raises(R, match="show 1 of this order filled, more than the 0 of the statement"):
        resolution.propose(rig.ledger, rig.ex, iid, **_given(rig, iid))
    with pytest.raises(R, match="is not the environment/account"):
        resolution.propose(rig.ledger, rig.ex, iid, **_given(rig, iid, "1", account="other"))
    rig.ex.read_faults = ["rate_limit"]
    with pytest.raises(R, match="could not be read whole beside the statement"):
        resolution.propose(rig.ledger, rig.ex, iid, **_given(rig, iid, "1"))
    assert rig.ledger.statement(iid) is None and rig.ledger.charged("total") == D("0.43")
    rig.ledger.close()
    rig = Rig(tmp_path, name="answered.db")
    rig.ex.hide_fills_for = 99                                            # its own answer said 1 filled; the fills are not listed yet
    iid = rig.buy().intent_id
    rig.clock.t += 60_000
    assert rig.ledger.intent(iid)["status"] == L.ACKED
    with pytest.raises(R, match="own answer to this order is on record \\(1 filled\\): no statement stands above it"):
        resolution.propose(rig.ledger, rig.ex, iid, **_given(rig, iid))
    rig.ledger.update_intent(iid, status=L.SENT)                          # killed before ACKED was stored: its own answer stands all the same
    with pytest.raises(R, match="own answer to this order is on record \\(1 filled\\): no statement stands above it"):
        resolution.propose(rig.ledger, rig.ex, iid, **_given(rig, iid))
    for status, more in ((L.RESERVED, ". Run the read-only recovery first"), (L.ZERO_FILL, "$")):       # never sent, or closed
        rig.ledger.update_intent(iid, status=status)
        with pytest.raises(R, match=f"intent is {status}: a statement is for an order that was sent and whose outcome is still open{more}"):
            resolution.propose(rig.ledger, rig.ex, iid, **_given(rig, iid))
    rig.ledger.close()


# ---- more operational faults ---------------------------------------------------------------------
def test_exchange_outage_on_reads_blocks_and_halts(rig):
    def down(ticker):
        raise ConnectionError("exchange unreachable")
    rig.ex.get_market = down
    o = rig.buy()
    assert o.status == "BLOCKED" and "market_unavailable" in rig.ledger.halted() and rig.ex.create_calls == 0


def test_outage_during_reconciliation_leaves_order_unresolved_not_assumed(rig):
    calls = {"n": 0}
    real = rig.ex.get_order

    def flaky(order_id):
        calls["n"] += 1
        return None                                                        # reads lag / 404 after the ack
    rig.ex.get_order = flaky
    o = rig.buy()
    assert o.status == L.ACKED and calls["n"] == 3 and rig.ledger.halted()
    rig.ex.get_order = real                                                # readable again: still open, for the owner's recovery
    assert rig.engine.unsettled() == [o.intent_id] and rig.ledger.intent(o.intent_id)["status"] == L.ACKED
    assert rig.ledger.charged("total") == D("0.43") and rig.ex.create_calls == 1


def test_process_crash_between_ack_and_its_records_leaves_the_order_open_and_never_resends(tmp_path):
    rig = Rig(tmp_path)
    rig.engine.reconcile_attempts = 0                                      # "crash" right after the ack is journaled
    o = rig.buy()
    assert o.status == L.ACKED
    rig.restart()
    assert rig.buy(ts=2).status == "BLOCKED"
    row = rig.ledger.intents()[0]
    assert rig.engine.unsettled() == [o.intent_id] and row["status"] == L.ACKED and rig.ledger.acknowledged_fill(o.intent_id) == 1
    assert D(row["charged"]) == D(row["reserved"]) and rig.ex.create_calls == 1
    rig.ledger.close()


# ---- sizing (synthetic only) ---------------------------------------------------------------------
def test_kelly_math_and_fractions():
    r = sizing.SizeRequest(p_win=D("0.60"), cost=D("0.50"), bankroll=D("1000"))
    assert sizing.kelly_fraction(D("0.60"), D("0.50")) == D("0.2")
    assert sizing.kelly_fraction(D("0.40"), D("0.50")) == 0                # no edge, no bet
    sizes = {n: sizing.sizer_for({"method": n}, live=False).size(r) for n in ("eighth_kelly", "quarter_kelly", "half_kelly")}
    assert sizes == {"eighth_kelly": 50, "quarter_kelly": 100, "half_kelly": 200}
    assert sizing.FixedContracts("3").size(r) == 3 and sizing.FixedDollar("26").size(r) == 52


def test_sizers_net_out_existing_inventory_and_pending_orders():
    exp = sizing.Exposure(inventory_cost=D("30"), pending_reserved=D("15"))
    r = sizing.SizeRequest(p_win=D("0.60"), cost=D("0.50"), bankroll=D("1000"), exposure=exp)
    assert sizing.FractionalKelly("0.25").size(r) == 10                    # target $50, $45 already at risk
    assert sizing.FixedDollar("40").size(r) == 0                           # already over target: never negative
    full = sizing.SizeRequest(p_win=D("0.60"), cost=D("0.50"), bankroll=D("1000"), exposure=sizing.Exposure(D("60")))
    assert sizing.FractionalKelly("0.25").size(full) == 0


def test_confidence_adjusted_kelly_shrinks_toward_no_bet():
    mk = lambda c: sizing.SizeRequest(D("0.60"), D("0.50"), D("1000"), confidence=D(c))  # noqa: E731
    s = sizing.ConfidenceAdjustedKelly("0.25")
    assert [s.size(mk(c)) for c in ("1", "0.5", "0")] == [100, 50, 0]
    with pytest.raises(ValueError):
        s.size(mk("1.5"))


def test_kelly_and_dollar_sizing_are_disabled_in_live_configurations():
    assert sizing.sizer_for(None, live=True).size(sizing.SizeRequest(D("0.6"), D("0.5"), D("5"))) == 1
    for cfg in ({"method": "quarter_kelly"}, {"method": "eighth_kelly"}, {"method": "half_kelly"},
                {"method": "confidence_adjusted_kelly"}, {"method": "fixed_dollar", "dollars": "5"},
                {"method": "fixed_contracts", "contracts": "2"}, {"method": "martingale"}):
        with pytest.raises(sizing.SizingDisabled):
            sizing.sizer_for(cfg, live=True)


# ---- feed infrastructure (synthetic input only) -------------------------------------------------
def test_backoff_and_reconnect_cycle():
    b = feeds.Backoff(base_ms=500, cap_ms=4000)
    assert [b.delay(i) for i in range(1, 6)] == [500, 1000, 2000, 4000, 4000]
    a = feeds.FeedAdapter("spot", max_age_ms=3000, warmup_ms=2000, sequenced=True)
    assert a.connecting() == 0 and not a.status(0).ok
    a.connected(1000)
    for i in range(4):
        a.message(i, {"price": "1"}, 1000 + i * 1000)
    assert a.status(4000).ok and len(a.drain()) == 4
    a.disconnected(4500, "socket closed")
    assert "socket closed" in a.status(4500).reason and a.reconnects == 1
    assert (a.connecting(), a.connecting(), a.connecting()) == (0, 500, 1000)
    a.connected(9000)
    a.message(0, {"price": "1"}, 9000)
    assert "warm-up" in a.status(9500).reason                              # warm-up restarts after a reconnect
    assert a.status(11_000).reason.startswith("spot: stale") or a.status(11_000).ok


def test_sequence_gap_drops_data_and_forces_resync_before_live_again():
    a = feeds.BookAdapter("book", max_age_ms=3000)
    a.connected(0)
    a.message(1, dict(side="yes", price="0.40", size="5"), 10)             # before the snapshot: unusable
    assert a.dropped == 1 and a.status(10).reason == "book: syncing"
    a.snapshot(10, dict(yes=[("0.40", "5"), ("0.42", "9")], no=[("0.61", "3")]), 100)
    a.message(11, dict(side="yes", price="0.40", size="0"), 200)           # level removed
    a.message(11, dict(side="yes", price="0.39", size="1"), 250)           # duplicate seq: ignored
    ev = a.drain()
    assert (ev[-1]["yes_ask"], ev[-1]["yes_size"], ev[-1]["no_ask"]) == ("0.42", "9", "0.61") and len(ev) == 2
    a.message(13, dict(side="yes", price="0.30", size="1"), 300)           # gap 11 -> 13
    assert "sequence gap" in a.status(300).reason and a.state == feeds.SYNCING and a.resyncs == 1
    a.message(14, dict(side="yes", price="0.20", size="1"), 350)
    assert a.drain() == [] and min(a.levels["yes"]) == D("0.42")           # nothing applied while broken
    a.snapshot(20, dict(yes=[("0.35", "2")], no=[]), 400)
    assert a.status(400).ok and a.drain()[0]["yes_ask"] == "0.35"


def test_unsequenced_stream_must_reconnect_after_out_of_order_data():
    a = feeds.FeedAdapter("hourly", max_age_ms=10_000, sequenced=False)
    a.connected(0)
    a.message(None, {"prob": "0.5"}, 1000)
    a.message(None, {"prob": "0.6"}, 900)
    assert a.state == feeds.DISCONNECTED and "out-of-order" in a.status(1000).reason


def test_signed_trades_and_unsigned_prints():
    a = feeds.SignedTradeAdapter("coinbase", max_age_ms=5000)
    a.connected(0)
    a.message(1, dict(price="100", size="0.5", taker_side="sell"), 10)
    a.message(2, dict(price="100", size="0.25", taker_side="buy"), 20)
    assert [e["signed_size"] for e in a.drain()] == ["-0.5", "0.25"]
    with pytest.raises(ValueError, match="signed"):
        a.message(3, dict(price="100", size="1"), 30)


def test_clock_drift_and_cross_feed_sync():
    d = feeds.ClockDriftMonitor(max_drift_ms=250)
    assert not d.status().ok
    for off in (10, 40, -20, 900, 15):                                     # one outlier does not trip the median
        d.observe(1_000_000 + off, 1_000_000)
    assert d.status().ok and d.offset_ms == 15
    for _ in range(11):
        d.observe(1_000_400, 1_000_000)
    assert "drift" in d.status().reason
    a, b = feeds.FeedAdapter("a", max_age_ms=60_000), feeds.FeedAdapter("b", max_age_ms=60_000)
    s = feeds.Synchronizer([a, b], feeds.ClockDriftMonitor(), max_skew_ms=5000)
    a.connected(0), b.connected(0)
    b.message(1, {"v": 1}, 2000)
    a.message(1, {"v": 2}, 1000)
    assert "no offset" in s.status(2000).reason
    s.drift.observe(5, 0)
    assert s.status(2000).ok and [e["source"] for e in s.drain()] == ["a", "b"]    # receive order across feeds
    a.message(2, {"v": 3}, 9000)
    assert "out of sync" in s.status(9000).reason


def test_rolling_window_is_never_assumed_warm():
    w = feeds.RollingWindow(window_ms=5000, max_gap_ms=1500)
    for i in range(4):
        w.add(i * 1000, D(100 + i))
    assert not w.complete(3000) and w.realized_variance(3000) is None
    for i in range(4, 7):
        w.add(i * 1000, D(100 + i))
    assert w.complete(6000) and w.realized_variance(6000) > 0
    w.add(12_000, D(110))                                                  # hole: warm-up starts again
    assert not w.complete(12_000)
    assert all("BLOCKED" in v["status"] for v in feeds.VENUES.values())


# ---- live loop -----------------------------------------------------------------------------------
def _loop(fx, sink, **kw):
    m = fx["market"]
    adapters = {s: feeds.FeedAdapter(s, max_age_ms=10**9) for s in ("spot", "hourly", "book")}
    for a in adapters.values():
        a.connected(m["open_ts"])
    drift = feeds.ClockDriftMonitor()
    drift.observe(0, 0)
    sync = feeds.Synchronizer(list(adapters.values()), drift, max_skew_ms=10**9)
    return LiveLoop(strategy=SyntheticTestAdapter(m), sync=sync, ticker=m["ticker"], sink=sink, **kw), adapters


def test_live_loop_reproduces_replay_decisions_event_for_event():
    fx = replay.load_fixture("fixtures/synthetic/basic.json")
    m = fx["market"]
    events = sorted(fx["events"], key=lambda e: (e["recv_ts"], e["seq"]))
    sunk = []
    loop, adapters = _loop(fx, lambda d, h: sunk.append(d))
    i = 0
    for t in range(m["open_ts"], m["close_ts"], 1000):
        while i < len(events) and events[i]["recv_ts"] <= t:
            e = events[i]
            payload = {k: v for k, v in e.items() if k not in ("recv_ts", "source_ts", "source", "seq")}
            adapters[e["source"]].message(e["seq"], payload, e["recv_ts"], e["source_ts"])
            i += 1
        loop.tick(t + 7)                                                   # ticks arrive a little after the second
        assert loop.tick(t + 400) is None                                  # at most one decision per second
    got = [d.as_dict() for d, _ in loop.record]
    want = [d.as_dict() for d in replay.decisions_for(fx)]
    assert replay.compare_decisions(got, want) == {"match": True, "compared": 900}
    assert len(sunk) == sum(1 for d in want if d["skip"] is None)


def test_live_loop_passes_feed_faults_to_the_sink_and_pilot_stops(tmp_path):
    from kalshi_trading.modes.pilot_core import PilotSession
    from kalshi_trading.strategy import Decision
    rig = Rig(tmp_path, mode="pilot")
    pilot = PilotSession(rig.engine, T, expiry_ts=rig.clock.t + 10**7)

    class Always:
        def on_event(self, ev):
            pass

        def decide(self, ts):
            return Decision(ts, T, {}, None, "yes", D("1"), D("0.40"), D("0.5"))
    book = feeds.BookAdapter("book", max_age_ms=3000)
    book.connected(0)
    book.snapshot(1, dict(yes=[("0.30", "5")], no=[]), 1000)
    drift = feeds.ClockDriftMonitor()
    drift.observe(0, 0)
    loop = LiveLoop(strategy=Always(), sync=feeds.Synchronizer([book], drift), ticker=T, sink=pilot.on_decision)
    loop.tick(1000)
    assert rig.ex.create_calls == 1
    book.message(5, dict(side="yes", price="0.30", size="1"), 2000)        # sequence gap on the book
    loop.tick(2000)
    assert rig.ex.create_calls == 1 and pilot.stopped == "fault" and "sequence gap" in rig.ledger.halted()
    rig.ledger.close()


def test_live_loop_refuses_btc_market_while_sealed_or_with_synthetic_strategy(tmp_path):
    fx = replay.load_fixture("fixtures/synthetic/basic.json")
    sync = feeds.Synchronizer([feeds.FeedAdapter("x", max_age_ms=1)])
    kw = dict(strategy=SyntheticTestAdapter(fx["market"]), sync=sync, sink=lambda d, h: None)
    control = L.Ledger(str(tmp_path / "c.db"), clock=Clock(1_830_000_000_000))
    with pytest.raises(guards.NotReleased):
        LiveLoop(ticker="KXBTC15M-27JAN051500-00", control_ledger=control, **kw)
    with pytest.raises(guards.IsolationError):
        LiveLoop(ticker="KXBTC15M-26DEC201500-00", control_ledger=control, **kw)
    guards.ack_release(control, guards.RELEASE_STATEMENT, "owner", read_completed_ms=guards.READ_SCHEDULED_MS, evidence="made up, in a test")
    grant_all(control)
    with pytest.raises(LoopBlocked, match="synthetic"):
        LiveLoop(ticker="KXBTC15M-27JAN051500-00", control_ledger=control, **kw)

    class Real(SyntheticTestAdapter):
        IS_REAL = True
    with pytest.raises(LoopBlocked, match="parity"):
        LiveLoop(ticker="KXBTC15M-27JAN051500-00", control_ledger=control, **dict(kw, strategy=Real(fx["market"])))
