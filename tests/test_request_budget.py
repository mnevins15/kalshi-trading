"""The pilot's requests against Kalshi's Basic-tier limits (`modes/request_budget.py`): the documented numbers and
what is assumed, the requests the real pilot makes from its preview to its end, one market on a fake Basic account
whose buckets both keys share, a rapid arm followed by the market's first order, a too-late arm, and the timing model
of an order's way to its last check. Everything is made up; nothing leaves the process."""
import os
from decimal import Decimal as D

import pytest

import test_pilot_keys as tk
from test_pilot_live import PilotWorld, gates_open  # noqa: F401 - the fixture
from test_pilot_live import _options_route_stood_in  # noqa: F401 - autouse here too: the options route stood in, as there
from kalshi_trading import kalshi_client as kc
from kalshi_trading import ledger as L
from kalshi_trading.modes import pilot, pilot_keys, pilot_live
from kalshi_trading.modes import request_budget as rb
from kalshi_trading.strategy import Decision
from kalshi_trading.strategy_a import lookback



@pytest.fixture(autouse=True)
def _lookback_lifted(monkeypatch):
    """These made-up worlds open the pilot's sources seconds before its market, so no look-back of the frozen rule could
    be covered there (`strategy_a/lookback.py`, tested on its own in `test_lookback.py`). It is lifted here, and nothing
    else, so that the rest of the pilot's path is exercised."""
    monkeypatch.setattr(lookback, "REQUIRED", {})

def test_the_documented_basic_limits_and_what_is_assumed():
    assert rb.SOURCE == "https://docs.kalshi.com/getting_started/rate_limits"
    b = rb.BASIC
    assert (b.read_per_s, b.read_bucket, b.write_per_s, b.write_bucket, b.balance_per_s, b.balance_bucket) == (200, 600, 100, 100, 1, 1)
    assert rb.DEFAULT_COST == 10                                                   # documented for most requests
    assert rb.CANDLES_COST == 50 and rb.SHARED_ACROSS_KEYS is True                 # ASSUMED, both
    assert pilot_keys.BALANCE_SPACING_MS == 1000 and rb.BALANCE_SHARED_ACROSS_KEYS
    assert rb.bucket_of("GET", "/trade-api/v2/portfolio/balance?subaccount=0") == ("balance", 1.0)
    assert rb.bucket_of("POST", "/trade-api/v2/portfolio/events/orders") == ("write", 10.0)
    assert rb.bucket_of("GET", "/trade-api/v2/markets/candlesticks?tickers=A") == ("read", 50.0)
    assert rb.bucket_of("GET", "/trade-api/v2/api_keys") == ("read", 10.0)


def test_a_bucket_refills_continuously_and_the_balance_has_no_burst():
    read = rb.Bucket(200, 600, 0.0)
    assert all(read.take(10, 0.0) for _ in range(60)) and not read.take(10, 0.0)    # three seconds of budget at once, then empty
    assert read.take(10, 0.05) and not read.take(10, 0.05)                          # 200 a second: 10 tokens every 50 ms
    bal = rb.Bucket(1, 1, 0.0)
    assert bal.take(1, 0.0) and not bal.take(1, 0.5) and bal.take(1, 1.0) and not bal.take(1, 1.999)


def _http(calls):
    """The fake pair's calls as the real client's requests: the market's terms are three requests, the rest one each;
    signing a WebSocket opening, binding the permit and opening the write gate are none."""
    out = []
    for role, name in calls:
        if name == "get_market":
            out += [(role, "GET", r) for _k, _m, r in rb.TERMS]
        elif name == "fee_changes":                                       # the series' list, then the event's (one page)
            out += [(role, "GET", r) for _k, _m, r in rb.FEE_CHANGES]
        elif name in ("ws_headers", "bind_permit", "open_write_gate", "markets_text"):
            continue
        else:
            out.append((role, name))
    return out


def test_the_pilots_requests_from_its_preview_to_its_end_are_the_listed_ones(tmp_path, gates_open):
    w = PilotWorld(tmp_path)
    p = w.preview()
    preview = _http(w.calls)
    mark = len(w.calls)
    out = w.start(p, lambda a: a.run.counts["seconds"] >= 9)
    run = _http(w.calls[mark:])
    named = {("data", "list_api_keys"): ("data", "GET", "/api_keys"), ("execution", "get_balance"): ("execution", "GET", "/portfolio/balance"),
             ("data", "account_identity"): ("data", "GET", "/portfolio/orders"), ("data", "get_position"): ("data", "GET", "/portfolio/positions"),
             ("data", "resting_orders"): ("data", "GET", "/portfolio/orders"), ("execution", "create_order"): ("execution", "POST", "/portfolio/events/orders"),
             ("data", "get_order"): ("data", "GET", "/portfolio/orders/{id}"), ("data", "get_fills"): ("data", "GET", "/portfolio/fills"),
             ("data", "exchange_status"): ("data", "GET", "/exchange/status"), ("data", "get_balance"): ("data", "GET", "/portfolio/balance")}
    as_routes = lambda seq: [x if len(x) == 3 else named[x] for x in seq]   # noqa: E731
    assert as_routes(preview) == rb.PREVIEW and len(rb.PREVIEW) == 16
    first = rb.BEFORE_EVERY_ORDER + rb.FIRST_ORDER_PROOF + rb.ORDER + rb.AFTER_EVERY_ORDER
    later = rb.BEFORE_EVERY_ORDER + rb.ORDER + rb.AFTER_EVERY_ORDER
    assert out["orders_sent"] == 2
    assert as_routes(run) == rb.SENDER_START + rb.ARM + rb.ENGINE_START + first + later + rb.AT_THE_END[1:]   # the market had not ended: no settlement read
    assert (len(rb.ARM), len(rb.BEFORE_EVERY_ORDER), len(rb.FIRST_ORDER_PROOF), len(rb.AFTER_EVERY_ORDER)) == (11, 6, 2, 2)
    # The sender's (the production path): Stage B's proof checked again first, at its preview and at its arm, never at
    # a decision (tests/test_stage_b_proof.py, request by request)
    assert (len(rb.STAGE_B_RECHECK), len(rb.SENDER_PREVIEW), len(rb.SENDER_ARM), rb.STAGE_B_RECHECK_AT_MOST) == (6, 22, 17, 11)
    assert rb.SENDER_START == rb.SHARD_READY == [("data", "GET", "/exchange/status"), ("data", "GET", "/portfolio/balance")] and rb.PREVIEW[-2:] == rb.SHARD_READY
    assert all(k == "data" and m == "GET" for k, m, _r in rb.STAGE_B_RECHECK)
    # The two listings asked once each at the start (every 15 s and 60 s after): the market data, signed by the data key.
    assert [c for c in w.calls[mark:] if c[1] == "markets_text"] == [("data", "markets_text")] * 2


def test_one_market_fits_the_basic_buckets_even_with_an_order_every_second():
    """900 orders, one a second, with every poll and the candles: the Read bucket never empties (80 tokens a second
    for the orders against 200 refilled), nor does Write; the balance is asked three times (the money on the market's
    shard, then the arm 1.25 s later, then the first order two seconds after that). The token budget is not the
    bottleneck; the time is (below)."""
    r = rb.simulate_market(range(900))
    assert r["refused"] == [] and r["requests"]["balance"] == 3 and r["requests"]["write"] == 900
    # Without waiting the shard's second out, the arm's own proof would be the one refused.
    hurried = rb.simulate_market(range(900), money_before_arm_s=0.3)
    assert [(x["what"], x["route"]) for x in hurried["refused"]] == [("arm", "/portfolio/balance")]
    assert r["lowest"]["read"] > 400 and r["lowest"]["write"] >= 89
    # On limits a tenth of Basic's, the same market would be refused: each refusal a 429, which halts the pilot.
    tight = rb.simulate_market(range(900), limits=rb.Limits(read_per_s=20, read_bucket=60, write_per_s=10, write_bucket=10))
    assert tight["refused"] and tight["refused"][0]["bucket"] == "read"
    # An arm less than a second before the first order: its balance request would be refused (one a second, no burst).
    rapid = rb.simulate_market([0], arm_lead_s=0.5)
    assert [x["route"] for x in rapid["refused"]] == ["/portfolio/balance"]


def _fake_basic_world(tmp_path, latency_ms=0.0):
    """The strict stand-in behind a fake Basic account, both keys' clients on it (the account's buckets, shared)."""
    w = tk.ready(tmp_path)
    w.basic = rb.FakeBasicAccount(w.k, w.clock, latency_ms=latency_ms)

    def client(data=tk.DATA, ex=tk.EXEC, subaccount=0):
        clock = lambda: w.clock.t / 1000  # noqa: E731
        d = kc.KalshiClient("prod", f"prod-key-{tk.keyscope.fingerprint(data)}-sub{subaccount}", data, w.signers[data], transport=w.basic,
                            clock=clock, subaccount=subaccount)
        e = kc.KalshiClient("prod", f"prod-key-{tk.keyscope.fingerprint(ex)}-sub{subaccount}", ex, w.signers[ex], transport=w.basic,
                            clock=clock, subaccount=subaccount, key_role="execution", data_key_id=data)
        return kc.TwoKeyClient(d, e)
    w.api = client()
    return w


def _decide(w, at_ms):
    w.clock.t = at_ms
    return w.session.on_decision(Decision(at_ms - at_ms % 1000, tk.BTC, {}, None, side="yes", count=D("1"), limit=D("0.55"), fair_value=D("0.70")))


def test_a_rapid_arm_then_the_first_order_never_breaks_the_balance_limit_and_never_skips_the_proof(tmp_path):
    """The arm's proof asks the balance; a signal 400 ms later would need it again. Asked within the second, Kalshi
    would answer 429 (the fake account does), which halts the pilot. The guard does not ask: that signal is blocked
    and recorded (`not_yet`), nothing is reserved, sent or halted; the next second's signal makes the proof in full
    and its order goes. No proof is skipped."""
    w = _fake_basic_world(tmp_path)
    w.clock.t += 5_000                                                             # Stage A's balance reads are seconds old
    w.arm()
    armed_at = w.clock.t
    n = len(w.basic.log)
    early = _decide(w, armed_at + 400)
    assert early.status == "BLOCKED" and early.reason.startswith("not_yet: ") and w.led.halted() is None and w.led.intents() == []
    assert [x["route"] for x in w.basic.log[n:]] == [f"/markets/{tk.BTC}", f"/events/{tk.EVENT}", "/series/KXBTC15M", "/portfolio/positions",
                                                     "/portfolio/orders", "/portfolio/orders"]   # the six reads; no proof was asked
    assert w.guard.not_yet == 1 and w.guard.proofs == 0 and all(x["ok"] for x in w.basic.log)
    then = _decide(w, armed_at + 1_400)
    assert then.status == L.FILLED and w.guard.proofs == 1 and all(x["ok"] for x in w.basic.log)
    assert [(b["reason"], "balance" in b["detail"]) for b in w.led.blocked()] == [("not_yet", True)]
    assert w.by_exec()[-2:] == [("GET", "/portfolio/balance"), ("POST", "/portfolio/events/orders")]


def test_inside_the_senders_own_spacing_the_first_order_waits_for_a_later_signal_and_the_arm_is_not_void(tmp_path):
    """The sender keeps 1.25 s between its balance requests, a quarter of a second more than Kalshi asks, and its own file
    refuses a request that comes sooner (`kalshi_client.owner_balance_spacing`). Refused inside the proof, that would end the
    pilot for good. So the guard keeps the file's spacing, not Kalshi's second alone: a signal 1.1 s after the arm's proof is
    blocked and recorded, and the next one makes the proof."""
    w = _fake_basic_world(tmp_path)
    w.clock.t += 5_000
    w.api.share_balance_limit(kc.BalanceSpacing(str(tmp_path / "stamp"), spacing_ms=kc.OWNER_BALANCE_SPACING_MS, wait_s=0.0, from_answer=True,
                                                mono=lambda: int(w.clock.t * 1_000_000), boot_id="b"))
    w.arm()
    armed_at = w.clock.t
    early = _decide(w, armed_at + 1_100)
    assert early.status == "BLOCKED" and early.reason.startswith("not_yet: "), early
    assert w.led.halted() is None and w.led.intents() == [] and w.guard.void is None and (w.guard.not_yet, w.guard.proofs) == (1, 0)
    then = _decide(w, armed_at + 2_100)
    assert then.status == L.FILLED and w.guard.proofs == 1 and all(x["ok"] for x in w.basic.log)


def test_without_the_spacing_the_account_would_answer_429_and_the_pilot_halts_on_it(tmp_path, monkeypatch):
    monkeypatch.setattr(pilot_keys, "BALANCE_SPACING_MS", 0)                      # what the guard prevents, shown
    w = _fake_basic_world(tmp_path)
    w.clock.t += 5_000
    w.arm()
    out = _decide(w, w.clock.t + 400)
    refused = [x for x in w.basic.log if not x["ok"]]
    assert [x["route"] for x in refused] == ["/portfolio/balance"] and out.status == "BLOCKED"
    assert w.led.halted() and w.led.intents() == [] and w.k.log[-1][1] != "POST"   # halted on the 429; nothing reserved or sent
    assert _decide(w, w.clock.t + 2_000).status == "BLOCKED" and not any(m == "POST" for _k, m, *_ in w.k.log)


def test_a_too_late_arm_is_refused_before_any_request(tmp_path, gates_open, monkeypatch):
    w = PilotWorld(tmp_path)
    p = w.preview()
    mark, connected = len(w.calls), w.connected
    monkeypatch.setattr(pilot, "ARM_LEAD_MIN_MS", 60_000)                         # the market opens in about five seconds
    with pytest.raises(pilot.PilotBlocked, match="too late to arm"):
        w.start(p, lambda a: True)
    assert w.calls[mark:] == [] and w.connected == connected and w.sockets == []   # nothing asked, nothing connected
    led = w.ledger()
    assert led.get_meta("pilot_armed") is None and led.db.execute("SELECT consumed_ts, revoked_ts FROM authorizations").fetchone()[0] is None
    led.close()
    # The boundary: exactly the lead is enough; a millisecond less is not.
    stored = {"end_ts": 10_000_000}
    pilot_live._refuse_late_arm(stored, 10_000_000 - pilot.MARKET_LIFE_MS - 60_000)
    for then, ends in (((), "Nothing was asked; this authorization stays unused until it expires"),
                       ((pilot_live.ENDED,), "Nothing was armed or sent; this authorization is ended, and a new preview is needed")):
        with pytest.raises(pilot.PilotBlocked, match="too late to arm") as e:
            pilot_live._refuse_late_arm(stored, 10_000_000 - pilot.MARKET_LIFE_MS - 60_000 + 1, *then)
        assert str(e.value).endswith(ends)


def test_an_arm_that_became_too_late_while_the_process_started_asks_nothing_and_spends_its_authorization(tmp_path, gates_open, monkeypatch):
    w = PilotWorld(tmp_path)
    p = w.preview()
    mark = len(w.calls)
    seen = {"n": 0}
    real = pilot_live._refuse_late_arm

    def late_at_the_arm(stored, now_ms, *then):                                   # in time at the start, too late at the arm
        seen["n"] += 1
        if seen["n"] == 2:
            assert then == (pilot_live.ENDED,)                                    # its words say what happens to the authorization here
            raise pilot.PilotBlocked("too late to arm: made up by the test")
        return real(stored, now_ms, *then)
    monkeypatch.setattr(pilot_live, "_refuse_late_arm", late_at_the_arm)
    with pytest.raises(pilot.PilotBlocked, match="too late to arm"):
        w.start(p, lambda a: True)
    assert w.by("execution", since=mark) == [] and w.ex.create_calls == 0          # the execution key asked nothing; no proof, no order
    led = w.ledger()
    assert led.get_meta("pilot_armed") is None and led.db.execute("SELECT revoked_ts FROM authorizations").fetchone()[0] is not None
    led.close()


def test_the_timing_table_and_the_first_bottleneck():
    """The model of an order's way to its handoff, with every input an assumption until measured on the server. The
    six reads before every order (eight before the first), each on its own new HTTPS connection, in one thread, are
    most of it: they bound the round trip at which the 300 ms ceiling can be met."""
    rows = {r["rtt_ms"]: r for r in rb.table()}
    assert (rows[10]["later_order_ms"], rows[10]["first_order_ms"]) == (266, 336)    # 30 + 6 x (3 x 10 + 5) + 4 + 2 + 2 x 10; first: 8 reads
    assert rows[10]["later_within"] and not rows[10]["first_within"]
    assert (rows[2]["later_order_ms"], rows[2]["first_order_ms"], rows[25]["later_order_ms"]) == (106, 128, 566)
    assert rb.largest_rtt_within(first=False) == 11 and rb.largest_rtt_within(first=True) == 8
    assert rb.largest_rtt_within(first=False, keep_alive=True) == 39 and rb.largest_rtt_within(first=True, keep_alive=True) == 28
    a = rb.Assumptions(rtt_ms=10)
    reads = 6 * (3 * a.rtt_ms + a.server_ms)
    assert reads / rb.handoff_ms(a, first=False) > 0.75                           # the reads are three quarters of the time


def test_the_11_late_of_tests_test_handoff_and_the_0_sent_of_the_earlier_path_reconciled_one_difference_at_a_time():
    """SIMULATED (no measurement). The same forty cases at the same 10 ms round trip, one primary outcome per decision
    (S sent, L late at the handoff, N not yet: its proof's balance read would break the one-a-second limit). Step A
    is tests/test_handoff.py's own trace and gives its 11 late; each later step adds one difference. The 0 sent of
    the earlier path comes almost wholly from its new connection per request (F): at 35 ms a read, the six reads and
    the order's own connection leave no case within 300 ms, so the market is never proven, every order is a first
    order with eight reads, and the balance's limit holds back one in four. The trace's other differences (the
    exchange's own 5 ms a read, the 6 ms of commits and signature) make five more cases late; the proof itself changes
    nothing while the connections are kept, because the first case is sent and proves the market at once."""
    steps = {s["step"]: s for s in rb.reconcile_forty()}
    counts = {k: (s["sent"], s["late"], s["not_yet"], s["first_order_attempts"]) for k, s in steps.items()}
    assert counts == {"A": (29, 11, 0, 0), "B": (25, 15, 0, 0), "C": (24, 16, 0, 0), "D": (24, 16, 0, 1), "E": (24, 16, 0, 1),
                      "F": (0, 30, 10, 40), "G": (24, 16, 0, 1)}
    # A is exactly test_handoff's count: late when decided + (230 if slow else 60) > 300
    expected = "".join("L" if d + (230 if slow else 60) > 300 else "S" for d, slow in rb.forty_cases())
    assert steps["A"]["outcomes"] == expected and expected.count("L") == 11
    assert steps["B"]["changed"] == [6, 13, 28, 35] and steps["C"]["changed"] == [20]               # +5 ms a read; +6 ms local work
    assert steps["D"]["changed"] == [] and steps["E"]["changed"] == []                              # the proof, then its spacing: no change
    assert steps["F"]["outcomes"].count("S") == 0 and len(steps["F"]["changed"]) == 26
    assert steps["G"]["outcomes"] == steps["E"]["outcomes"]                                         # pooling takes F's cost back, all of it
    assert all(s["simulated"] for s in steps.values()) and [s["step"] for s in rb.reconcile_forty()] == list("ABCDEFG")
    # the arithmetic of F, a later order that is no first order (it never happens on F: no order is ever sent)
    a = rb.Assumptions(rtt_ms=10)
    read = (1 + a.rtts_per_new_connection) * a.rtt_ms + a.server_ms
    assert read == 35 and 8 * read + a.commits_ms + a.sign_ms + a.rtts_per_new_connection * a.rtt_ms == 306   # > 300 before any decision time


def test_the_forty_synthetic_seconds_before_and_after_on_identical_assumptions():
    """SIMULATED (no measurement): the forty seconds of tests/test_handoff.py, each decided 10 to 270 ms after its
    second and every fifth with its market's reads 200 ms slow, through the old path (one new HTTPS connection a
    request, in the pilot's own process) and the new one (the instruction to the isolated sender, then pooled
    connections), on the same assumptions at three round trips. Pooling never makes an order later; at 10 ms the old
    path could not get the market's first order (with its proof) within 300 ms at all, the new one does at once."""
    cases = rb.forty_cases()
    assert len(cases) == 40 and sum(slow for _d, slow in cases) == 8 and min(d for d, _s in cases) == 10 and max(d for d, _s in cases) == 270
    rows = {}
    for rtt in (5, 10, 25):
        a = rb.Assumptions(rtt_ms=rtt)
        before, after = rb.run_cases(cases, a, pooled=False), rb.run_cases(cases, a, pooled=True)
        assert before["simulated"] and after["simulated"] and before["assumptions"]["rtt_ms"] == after["assumptions"]["rtt_ms"] == rtt
        assert after["sent"] >= before["sent"] and after["connection_setup_ms"] < before["connection_setup_ms"]
        for r in (before, after):
            assert r["sent"] + r["late"] + r["not_yet"] == 40
            assert all(x["at_handoff_ms"] <= 300 for x in r["rows"] if x["status"] == "sent")
            assert all(x["at_handoff_ms"] > 300 for x in r["rows"] if x["status"] == "late")
        rows[rtt] = (before, after)
    b10, a10 = rows[10]
    assert (b10["sent"], b10["first_order_sent_at_case"]) == (0, None)            # never: every first-order attempt late or not yet
    assert (a10["first_order_sent_at_case"], a10["sent"], a10["late"]) == (0, 24, 16)
    b5, a5 = rows[5]
    assert (b5["sent"], a5["sent"]) == (21, 29)
    assert rows[25][1]["first_order_sent_at_case"] == 23                          # at 25 ms even pooled, the first order waits for an early decision
    # the instruction's way to the sender is in the new path's time, and only there
    assert a10["assumptions"]["ipc_ms"] == 1.0 and b10["assumptions"]["ipc_ms"] == 0.0
    # a server that closed idle connections within half a second would take back part of the gain
    assert rb.run_cases(cases, rb.Assumptions(rtt_ms=10), pooled=True, idle_close_ms=500)["sent"] == 21
