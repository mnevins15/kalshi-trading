"""The pilot's hand-over from the shadow run: at most one quarter-hour between the eight markets and the pilot's, and
every look-back of the pilot's decisions received unbroken by the pilot's own process (`strategy_a/lookback.py`,
`modes/pilot_live.py`). Made-up times in 2027; nothing is opened."""
import json
from datetime import datetime, timezone

import pytest

from kalshi_trading.engine import Health
from kalshi_trading.modes import pilot, pilot_live, series
from kalshi_trading.strategy_a import ladder, live, lookback

Q = 900
EIGHTH = int(datetime(2027, 4, 6, 0, 0, tzinfo=timezone.utc).timestamp())      # the eighth market closes at 00:00 UTC
CHECKED = EIGHTH + 130                                                          # and its checks are done at 00:02:10
NS = 1_000_000_000


def ev(last_close_s):
    return {"last_close_ts": last_close_s * 1000}


def opening(open_s):
    return (open_s + Q) * 1000                                                  # the close of the market opening at open_s


# --------------------------------------------------------------------------------------------- the owner's timeline
def test_with_the_eighth_closing_at_midnight_and_checked_at_00_02_10_only_the_00_15_opening_can_use_the_eight():
    # 00:00 opening: no quarter-hour between, but it opened before the checks were done; too late to arm
    assert pilot_live.intervening_since_the_eight(ev(EIGHTH), opening(EIGHTH)) == []
    with pytest.raises(pilot.PilotBlocked, match="too late to arm: the market opens in 0 ms"):
        pilot_live._refuse_late_arm({"end_ts": opening(EIGHTH)}, CHECKED * 1000)
    # 00:15 opening: one quarter-hour between (00:00-00:15), and 12 min 50 s to arm
    assert pilot_live.intervening_since_the_eight(ev(EIGHTH), opening(EIGHTH + Q)) == []
    pilot_live._refuse_late_arm({"end_ts": opening(EIGHTH + Q)}, CHECKED * 1000)
    # 00:30 opening and later: two or more between: refused, whatever the time
    for k in (2, 3, 8):
        why = pilot_live.intervening_since_the_eight(ev(EIGHTH), opening(EIGHTH + k * Q))
        assert len(why) == 1 and why[0].startswith(f"{k} scheduled quarter-hour market(s) lie between")
        assert f"only a market opening by {EIGHTH + Q} can use them" in why[0]
    assert pilot_live.INTERVENING_MAX == 1


def test_the_00_15_opening_cannot_be_covered_the_index_s_hour_is_the_exact_blocker():
    why = pilot_live.coverage_blockers(opening(EIGHTH + Q), CHECKED * 1000)
    first = EIGHTH + Q
    need = (first - 3600) * 1000 - 5001                                          # 00:15 reads the index from 23:15, and its boundary sample before
    assert lookback.needed_from_ms("kalshi", first) == need                      # received in (23:14:54.999, 23:15:00]: no older than 5000 ms
    assert why[0].startswith("input coverage: the index") and f"reads it from {need // 1000}.{need % 1000:03d} s, 2835.001 s before" in why[0]
    assert CHECKED * 1000 - need == (47 * 60 + 15) * 1000 + 1 and "it could cover no second of this market" in why[0]
    assert len(why) == 2 and "missing hand-over capability in this route" in why[1] and "candle fallback is never used" in why[1]
    assert "the feed owner's own evaluator, with the isolated sender" in why[1]
    # everything else the market reads, the pilot's own process can receive in time: the ladder's minute and the 30-second flows
    others = {s: v for s, v in lookback.REQUIRED.items() if s != "kalshi"}
    assert lookback.handover_blockers(first, first + Q, CHECKED, required=others) == []
    # the latest it may start for those: the ladder's preceding minute begins at 00:14:00
    assert lookback.handover_blockers(first, first + Q, first - 60, required=others) == []
    late = lookback.handover_blockers(first, first + Q, first - 59, required=others)
    assert [line.split(":")[1].strip() for line in late[:-1]] == ["the hourly ladder's books (the quote at the end of the last whole minute)"]
    assert f"it could cover its seconds from {first + 60} on (the 60 s before are not)" in late[0]
    # with the index received unbroken from 23:14, as the feed owner's own evaluator receives it (the 00:15 timeline below), it is covered
    assert lookback.handover_blockers(first, first + Q, first - 3660) == []


def test_the_coverage_gate_refuses_the_preview_and_the_run_before_anything_is_asked_or_connected(tmp_path, monkeypatch):
    from test_pilot_live import PilotWorld, whole_history

    from kalshi_trading.modes import prodcheck, shadow
    monkeypatch.delenv("KT_OFFLINE")                                            # sockets stay forbidden by conftest; the transports are fakes
    monkeypatch.setattr(shadow, "parity_blocker", lambda artifacts_dir, pin: None)
    monkeypatch.setattr(prodcheck, "stage_b_passed", lambda led: True)
    whole_history(monkeypatch)
    w = PilotWorld(tmp_path / "w")
    with pytest.raises(pilot.PilotBlocked, match="missing hand-over capability") as e:
        w.preview()
    assert "input coverage: the index" in str(e.value) and w.ex.create_calls == 0
    assert w.connected == 1 and not [c for c in w.calls if c[0] == "execution"]  # the market's one read; the execution key signed nothing
    import os
    assert not os.path.exists(os.path.join(w.state, "pilot.db"))               # nothing authorized
    # a preview made without the gate (as an older build would have): the run refuses it before anything connects
    real = lookback.REQUIRED
    monkeypatch.setattr(lookback, "REQUIRED", {})
    p = w.preview()
    monkeypatch.setattr(lookback, "REQUIRED", real)
    connected = w.connected
    with pytest.raises(pilot.PilotBlocked, match="input coverage: the index"):
        w.start(p, until=lambda a: True)
    assert w.connected == connected and w.ex.create_calls == 0
    led = w.ledger()
    assert led.get_meta("pilot_armed") is None and not led.intents()
    led.close()


# --------------------------------------------------------------------------------------------- the check in the process
class Hub(live.RawHub):
    pass


SEQ = {"n": 0}


def index(at_s):
    SEQ["n"] += 1                                                               # Kalshi's numbering, unbroken
    return json.dumps({"type": live.INDEX_TYPE, "sid": 9, "seq": SEQ["n"], "msg": {"value": 97000.0, "ts": at_s}})


def trade(venue):
    return {"coinbase": json.dumps({"type": "match", "trade_id": 1, "price": "97000", "size": "0.1", "side": "buy"}),
            "kraken": json.dumps({"channel": "trade", "type": "update", "data": [{"price": 97000, "qty": 0.1, "side": "buy"}]}),
            "bitstamp": json.dumps({"event": "trade", "channel": "live_trades_btcusd", "data": {"price": 97000, "amount": 0.1}})}[venue]


class Ladder:
    def __init__(self):
        self.heard_ns, self.breaks = None, 0


def feed(hub, lad, at_ms, *, venues=("coinbase", "kraken", "bitstamp")):
    hub.on_raw("kalshi", index(at_ms // 1000), at_ms * 1_000_000, conn=1)
    for v in venues:
        hub.on_raw(v, trade(v), at_ms * 1_000_000 + 1, conn=1)
    lad.heard_ns = at_ms * 1_000_000


def test_a_process_is_covered_only_once_it_has_received_every_source_unbroken_over_each_look_back():
    hub, lad = Hub(), Ladder()
    cov = lookback.InputCoverage(hub, ladder=lad)
    t0 = 1_900_000_000
    assert not cov.check(t0 * 1000).ok and "nothing received unbroken" in cov.check(t0 * 1000).reason
    for s in range(t0, t0 + 3700):
        feed(hub, lad, s * 1000)
        h = cov.check(s * 1000)
        if s < t0 + 3606:                                                        # the hour, and the boundary sample 5.001 s before it
            assert not h.ok and "kalshi: received unbroken from" in h.reason, s
        else:
            assert h.ok, (s, h.reason)
    # the venues alone: covered 30 s after they were first noticed; the ladder at the second minute's start
    hub2, lad2 = Hub(), Ladder()
    cov2 = lookback.InputCoverage(hub2, ladder=lad2, required={k: v for k, v in lookback.REQUIRED.items() if k != "kalshi"})
    start = (t0 // 60) * 60 + 7
    for s in range(start, start + 200):
        feed(hub2, lad2, s * 1000)
        if cov2.check(s * 1000).ok:
            break
    assert s == max(start + 30, (-(-start // 60) + 1) * 60)                 # the ladder's preceding minute is the later of the two


def test_a_break_restarts_its_source_and_a_disconnect_mended_between_two_ticks_is_not_erased_by_healthy_ones():
    hub, lad = Hub(), Ladder()
    cov = lookback.InputCoverage(hub, ladder=lad)
    t0 = 1_900_000_000
    for s in range(t0, t0 + 3607):
        feed(hub, lad, s * 1000)
        cov.check(s * 1000)
    assert cov.check((t0 + 3606) * 1000).ok                                   # the hour and its boundary sample (5.001 s before it)
    # the index's connection ends at +3606.4 s and is mended at +3606.9 s, both between two ticks
    hub.latch.trip("kalshi", (t0 + 3606) * NS + 400_000_000, "closed", "reset by peer")
    feed(hub, lad, (t0 + 3606) * 1000 + 900)
    h = cov.check((t0 + 3607) * 1000)
    assert not h.ok and "kalshi: received unbroken from" in h.reason and cov.restarts["kalshi"] == 1
    for s in range(t0 + 3607, t0 + 3607 + 3606):                              # every later tick is healthy on the feed: still blocked
        feed(hub, lad, s * 1000)
        assert not cov.check(s * 1000).ok
    feed(hub, lad, (t0 + 7213) * 1000)
    assert cov.check((t0 + 7213) * 1000).ok                                   # an hour and 6 s after it was noticed again
    # a break in Kalshi's numbering, a venue's connection ending and a break in the ladder's numbering each restart theirs
    hub.gaps.append({"recv_ms": (t0 + 7213) * 1000 + 10, "conn": 1, "sid": 9, "expected": 5, "got": 7})
    hub.latch.trip("kraken", (t0 + 7213) * NS + 20_000_000, "failed", "timeout")
    lad.breaks += 1
    feed(hub, lad, (t0 + 7214) * 1000)
    out = cov.short((t0 + 7214) * 1000)
    assert {line.split(":")[0] for line in out} == {"kalshi", "kraken", "kalshi_hourly"}


def test_pings_never_count_and_the_first_message_is_counted_from_the_tick_that_noticed_it():
    hub, lad = Hub(), Ladder()
    cov = lookback.InputCoverage(hub, ladder=lad, required={"kalshi": 10})
    t0 = 1_900_000_000
    for s in range(t0, t0 + 30):
        hub.on_raw("kalshi", json.dumps({"type": "pong"}), s * 1_000_000_000, conn=1)
        assert not cov.check(s * 1000).ok
    hub.on_raw("kalshi", index(t0 + 30), (t0 + 30) * NS - 999_000_000, conn=1)  # received at +29.001 s, noticed at the +30 s tick
    for s in range(t0 + 30, t0 + 47):
        hub.on_raw("kalshi", index(s), s * NS, conn=1)
        assert cov.check(s * 1000).ok == (s >= t0 + 46), s                       # 10 s back, and the index's boundary 5.001 s before


def test_the_check_is_one_of_the_pilot_process_s_health_checks_and_blocks_its_decisions():
    import inspect
    src = inspect.getsource(pilot_live.start)
    assert "lookback.InputCoverage(a.run.hub, ladder=a.ladder_feed)" in src and "a.run.hub.checks.append(state[\"coverage\"].check)" in src
    assert src.index("_refuse(coverage_blockers(stored[\"end_ts\"], led.now()))") < src.index("api = connect_api()")
    assert "coverage_blockers(stored[\"end_ts\"], led.now()))       # and so did" in src
    # the hub: unhealthy, with the reason, while the check is
    hub = live.RawHub(options_required=False)
    hub.checks.append(lambda now: Health(False, "input coverage: kalshi: nothing received unbroken"))
    hub.last["kalshi"] = 0
    assert hub.status(1).reason.startswith("input coverage")


# --------------------------------------------------------------------------------------------- the refused-market stop, measured
def test_the_stop_on_a_refused_wanted_market_is_measured_against_the_reads_that_needed_it():
    w = series.Watch({"ticker": "KXBTC15M-X", "open_ts": 0, "close_ts": 900_000})
    refused = Health(False, "kalshi_hourly: a subscription command was refused (code 6: market not found)")
    other = Health(False, "kalshi: silent for 6000 ms")
    whole = {"whole": True, "unknown": {}, "young": [], "problem": None}
    needed = {"whole": False, "unknown": {"KXBTCD-X-T97000": ladder.REFUSED_HERE}, "young": [], "problem": None}
    for health, read in [(refused, whole)] * 7 + [(refused, needed)] * 2 + [(other, whole), (Health(True), whole)]:
        w.on_second(None, health, read)
    c = w.report()
    assert c["seconds_blocked_while_a_wanted_market_was_refused"] == 9 and c["of_which_the_rule_read_a_refused_strike"] == 2
    assert c["seconds_the_feed_was_unhealthy"] == 10
    tot = series.summarize([{"ticker": "KXBTC15M-X", "close_ts": 1_900_000_000_000, "inputs": c},
                            {"ticker": "KXBTC15M-Y", "close_ts": 1_900_000_900_000, "inputs": c}])["totals"]
    assert tot["seconds_blocked_while_a_wanted_market_was_refused"] == 18 and tot["of_which_the_rule_read_a_refused_strike"] == 4


# --------------------------------------------------------------------------------------------- the 00:15 pilot after a 5 pm exclusion
# The owner's timeline on a 5 pm day: the excluded hourly event closes at 22:00 UTC on 4 March 2027; the eight clean
# markets close 22:15 to 00:00; their checks end at 00:02:10; the pilot's market opens at 00:15 on 5 March (one
# quarter-hour between). The feed owner has run since 21:30: the index and the venues the whole time, the hourly
# ladder only from 22:00:01 (nothing of the excluded event is ever subscribed). Its published coverage is what the
# sender's arm reads (`sender.evaluator_blockers`).
FEED_START = int(datetime(2027, 3, 4, 21, 30, tzinfo=timezone.utc).timestamp())
LADDER_FROM = int(datetime(2027, 3, 4, 22, 0, 1, tzinfo=timezone.utc).timestamp())
PILOT_OPEN = int(datetime(2027, 3, 5, 0, 15, tzinfo=timezone.utc).timestamp())
PILOT_CLOSE_MS = (PILOT_OPEN + Q) * 1000


def owner_run(*, start=FEED_START, until=PILOT_OPEN - 1, ladder_from=LADDER_FROM, events=None):
    """One feed owner from `start` to `until` (a tick each second), `events[s](hub, lad)` run at second s."""
    SEQ["n"] = 0
    hub, lad = Hub(), Ladder()
    cov = lookback.InputCoverage(hub, ladder=lad)
    for s in range(start, until + 1):
        hub.on_raw("kalshi", index(s), s * NS, conn=1)
        for v in ("coinbase", "kraken", "bitstamp"):
            hub.on_raw(v, trade(v), s * NS + 1, conn=1)
        if s >= ladder_from:
            lad.heard_ns = s * NS
        if events and s in events:
            events[s](hub, lad)
        cov.update(s * 1000)
    return cov


def arm_check(cov):
    from kalshi_trading.modes import sender
    ev = {"evaluator": {"received_unbroken_from_ms": cov.report()["received_unbroken_from_ms"], "fault": None, "handed_over": None}}
    return sender.evaluator_blockers(ev, PILOT_CLOSE_MS)


def test_the_00_15_pilot_after_a_5_pm_exclusion_is_covered_by_a_feed_owner_running_since_21_30():
    need = {s: lookback.needed_from_ms(s, PILOT_OPEN) for s in lookback.REQUIRED}
    assert need["kalshi"] == int(datetime(2027, 3, 4, 23, 14, 54, 999000, tzinfo=timezone.utc).timestamp() * 1000)   # the hour and 5.001 s
    assert need[lookback.LADDER] == (PILOT_OPEN - 60) * 1000                    # the ladder's preceding whole minute: 00:14:00
    assert all(need[v] == (PILOT_OPEN - 30) * 1000 for v in ("coinbase", "kraken", "bitstamp"))
    cov = owner_run()
    since = cov.report()["received_unbroken_from_ms"]
    assert since["kalshi"] == FEED_START * 1000 and since[lookback.LADDER] == LADDER_FROM * 1000
    assert arm_check(cov) == [] and cov.check(PILOT_OPEN * 1000).ok
    # the eight, the one quarter-hour between, the checks at 00:02:10: the arm's own gate on the same timeline
    eighth = PILOT_OPEN - Q
    assert pilot_live.intervening_since_the_eight(ev(eighth), PILOT_CLOSE_MS) == []
    assert pilot_live.intervening_since_the_eight(ev(eighth), PILOT_CLOSE_MS + Q * 1000) != []   # 00:30 is two quarter-hours on: refused


def test_a_feed_owner_started_at_the_exact_boundary_covers_and_one_millisecond_later_does_not():
    assert arm_check(owner_run(start=PILOT_OPEN - 3606)) == []                 # 23:14:54.000 <= 23:14:54.999
    out = arm_check(owner_run(start=PILOT_OPEN - 3605))                         # 23:14:55.000: one millisecond short
    assert len(out) == 1 and out[0].startswith("input coverage: the index") and "0.001 s short" in out[0], out


@pytest.mark.parametrize("what, at, source", [
    ("reconnect of the index at 23:30", PILOT_OPEN - 2700, "kalshi"),
    ("a lost index message at 23:40", PILOT_OPEN - 2100, "kalshi"),
    ("a repeated index message at 23:50", PILOT_OPEN - 1500, "kalshi"),
    ("an index message delayed past the 20 s silence limit at 00:05", PILOT_OPEN - 600, "kalshi"),
    ("a queue overflow of Coinbase at 00:14:40", PILOT_OPEN - 20, "coinbase"),
    ("a ladder break at 00:14:30", PILOT_OPEN - 30, lookback.LADDER),
])
def test_each_disturbance_before_the_open_restarts_its_source_and_the_00_15_arm_is_refused_until_fresh_evidence(what, at, source):
    def disturb(hub, lad):
        if what.startswith("reconnect"):
            hub.latch.trip("kalshi", at * NS + 400_000_000, "closed", "reset by peer")
        elif what.startswith("a lost"):
            SEQ["n"] += 1                                                       # the next message's number is skipped
        elif what.startswith("a repeated"):
            hub.on_raw("kalshi", json.dumps({"type": live.INDEX_TYPE, "sid": 9, "seq": SEQ["n"], "msg": {"value": 97000.0, "ts": at}}),
                       at * NS + 500_000_000, conn=1)
        elif what.startswith("an index message delayed"):
            hub.latch.trip("kalshi", at * NS + 1, "closed", "no market data for 20 s: the connection is closed as stale")   # the pump's close
        elif what.startswith("a queue overflow"):
            hub.latch.trip("coinbase", at * NS + 1, "overflow", "the pump's inbox was full: a message was lost")
        else:
            lad.breaks += 1
    cov = owner_run(events={at: disturb})
    out = arm_check(cov)
    assert out and all(line.startswith("input coverage: ") for line in out), (what, out)
    assert cov.restarts[source] == 1 and cov.report()["received_unbroken_from_ms"][source] > lookback.needed_from_ms(source, PILOT_OPEN)
    # no later healthy second makes the 00:15 market covered again: only a fresh look-back would, too late for it
    assert arm_check(owner_run(events={at: disturb}, until=PILOT_OPEN + 60)) != []


def test_a_feed_owner_restart_starts_every_source_afresh_and_never_carries_coverage_over():
    first = owner_run(until=PILOT_OPEN - 1800)                                  # the first process ran until 23:45, then restarted
    assert arm_check(first) == []                                               # (its coverage would have served)
    second = owner_run(start=PILOT_OPEN - 1800 + 5)                             # the new process: no receipts relabelled, no bridge
    since = second.report()["received_unbroken_from_ms"]
    assert set(since.values()) == {(PILOT_OPEN - 1795) * 1000}
    out = arm_check(second)
    assert any(line.startswith("input coverage: the index") for line in out)
