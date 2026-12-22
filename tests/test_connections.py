"""Connection handling before any observation (D5-D8, D13), on scripted connections only: each venue's keep-alive and
what counts as fresh data, Bitstamp's request for a new connection, jittered and bounded reconnection, a break in
Kalshi's numbering recovered on the same connection (or the connection ended when it is not), and a refused market
that does not cost the others. No test here opens a network connection (conftest forbids it); every message is made up.
"""
import json
import queue

import pytest
from kit import BASE, MS, NS, T0, Hand, Recorder, down, kmsg, put, sent, up
from test_pump import FakeWs, said
from test_roll import error, ok, subscribed

from kalshi_trading import fivepm
from kalshi_trading.engine import Health
from kalshi_trading.strategy_a import live, pump, roll, sources

BOOK, TRADE = sources.KALSHI_MARKET_CHANNELS
A, B, C, D_ = "SYN15M-A", "SYN15M-B", "SYN15M-C", "SYN15M-D"
CLOSES = {A: T0 + 900, B: T0 + 1800, C: T0 + 2700, D_: T0 + 3600}

DATA = {
    "coinbase": '{"type":"match","trade_id":1,"product_id":"BTC-USD","price":"50000.00","size":"0.01","side":"sell","time":"2026-11-18T00:00:00Z"}',
    "kraken": '{"channel":"trade","type":"update","data":[{"symbol":"BTC/USD","side":"buy","price":50000.0,"qty":0.01,"trade_id":1}]}',
    "bitstamp": '{"event":"trade","channel":"live_trades_btcusd","data":{"id":1,"price":50000,"amount":0.01,"type":0}}',
    "kalshi": kmsg(1),
}
QUIET = {                                                 # what keeps a connection open and says nothing of the market
    "coinbase": '{"type":"heartbeat","sequence":1,"last_trade_id":1,"product_id":"BTC-USD","time":"2026-11-18T00:00:00Z"}',
    "kraken": '{"channel":"heartbeat"}',
    "bitstamp": '{"event":"bts:heartbeat","channel":"","data":{"status":"success"}}',
    "kalshi": '{"id":7,"type":"ok","msg":{"market_tickers":["SYN15M-A"]}}',
}


def keep(name, **more):
    """The keep-alive of source `name` as the engine runs it, with the protocol's own ping on."""
    k = sources.keepalive(name)
    return dict(stale_after_ms=k["stale_after_ms"], app_ping=k["ping"], reconnect_marker=k["reconnect_marker"],
                ping_every_ms=sources.PROTOCOL_PING_EVERY_MS, **more)


def play(name, *connections, clock, **kw):
    """Source `name` run over `connections` (then refused once more, which ends the test's run)."""
    inbox, waits, outcomes = queue.Queue(), [], [*connections, OSError("no more")]

    def opener():
        x = outcomes.pop(0)
        if isinstance(x, BaseException):
            raise x
        return x
    r = pump.Reader(name, 0, inbox, clock, opener, wait=lambda s: waits.append(s) or not outcomes, rand=lambda: 0.5, **kw)
    r._loop()
    return r, said(inbox), waits


def every_second(clock, upto_s, text, *, first=None):
    """A script: `first` at once, then `text` once a second until `upto_s` seconds after T0."""
    out = [] if first is None else [first]
    for k in range(1, upto_s + 1):
        out += [lambda k=k: clock.at(T0 + k), text]
    return out


# ------------------------------------------------------------------------------------------ D6, D7: keep-alive and silence
def test_each_venue_keeps_the_research_silence_threshold_and_its_own_keepalive_text():
    assert {n: sources.keepalive(n)["stale_after_ms"] for n in ("coinbase", "kraken", "bitstamp", "kalshi")} == {
        "coinbase": 15_000, "kraken": 20_000, "bitstamp": 30_000, "kalshi": 20_000}
    assert sources.keepalive("kraken")["ping"] == '{"method":"ping"}'                     # the collector's own texts, byte for byte
    assert sources.keepalive("bitstamp")["ping"] == '{"event":"bts:heartbeat"}' and sources.keepalive("bitstamp")["reconnect_marker"] == "bts:request_reconnect"
    assert sources.keepalive("coinbase")["ping"] is None and sources.keepalive("kalshi")["ping"] is None
    assert sources.keepalive("kalshi_hourly")["stale_after_ms"] is None                    # a quiet book is not staleness
    assert (sources.PROTOCOL_PING_EVERY_MS, sources.PROTOCOL_PONG_WITHIN_MS, sources.APP_PING_EVERY_MS, sources.SETTLED_AFTER_MS) == (20_000, 20_000, 30_000, 60_000)
    for name in ("coinbase", "kraken", "bitstamp", "kalshi"):
        assert sources.is_data(name, DATA[name]) and not sources.is_data(name, QUIET[name])
    assert not sources.is_data("kraken", '{"method":"pong","req_id":1,"time_in":"x","time_out":"y"}')
    assert not sources.is_data("kraken", '{"channel":"trade","type":"snapshot","data":[]}')         # history sent on subscribing
    assert not sources.is_data("coinbase", '{"type":"last_match","trade_id":0}')


@pytest.mark.parametrize("name", ["coinbase", "kraken", "bitstamp", "kalshi"])
def test_a_connection_without_market_data_is_closed_at_its_threshold_however_busy_its_keepalive(name):
    """Heartbeats, answers, answered protocol pings and the venue's own pings keep arriving: none of them is data."""
    clock = Hand()
    limit_s = sources.keepalive(name)["stale_after_ms"] // 1000
    ws = FakeWs(*every_second(clock, limit_s + 10, QUIET[name], first=DATA[name]))
    r, events, waits = play(name, ws, clock=clock, **keep(name))
    closed = [e for e in events if e[0] == "closed"]
    assert closed[0] == ("closed", 1, f"no market data for {limit_s:g} s: the connection is closed as stale")
    assert clock.t == (T0 + limit_s + 1) * NS                    # at the first read past the threshold, not before
    assert r.kept["closed_for_silence"] == 1 and r.kept["protocol_pings"] == limit_s // 20 and r.kept["pongs_missed"] == 0
    assert r.kept["app_pings"] == (limit_s // 30 if sources.keepalive(name)["ping"] else 0)
    assert waits[0] == 2.0                                       # it had not settled: the doubling wait begins


@pytest.mark.parametrize("name", ["coinbase", "kraken", "bitstamp", "kalshi"])
def test_a_connection_with_data_stays_up_and_the_venues_own_ping_goes_every_30_s(name):
    clock = Hand()
    ws = FakeWs(*every_second(clock, 59, DATA[name], first=DATA[name]))
    r, events, waits = play(name, ws, clock=clock, **keep(name))
    assert [e[2] for e in events if e[0] == "closed"][0] == "WsClosed: the connection ended"          # the script's end, nothing else
    ping = sources.keepalive(name)["ping"]
    assert ws.sent == ([ping] if ping else []) and ws.pings == 2 and r.kept["closed_for_silence"] == 0


def test_an_unanswered_protocol_ping_ends_the_connection_within_its_bound_even_while_data_flows():
    clock = Hand()
    ws = FakeWs(*every_second(clock, 59, DATA["coinbase"], first=DATA["coinbase"]), answers=False)
    r, events, waits = play("coinbase", ws, clock=clock, **keep("coinbase"))
    assert [e for e in events if e[0] == "closed"][0] == ("closed", 1, "no answer to a ping within 20 s")
    assert clock.t == (T0 + 41) * NS and r.kept["pongs_missed"] == 1 and r.kept["protocol_pings"] == 1


def test_the_hub_counts_only_market_data_as_fresh():
    hub = live.RawHub(max_silence_ms={"coinbase": 5_000}, options_required=False)
    hub.on_raw("kalshi", kmsg(1, "orderbook_snapshot"), BASE)
    hub.on_raw("coinbase", DATA["coinbase"], BASE + 1)
    for k in range(1, 9):                                        # heartbeats only, for eight seconds
        hub.on_raw("coinbase", QUIET["coinbase"], BASE + k * NS)
        hub.on_raw("kalshi", QUIET["kalshi"], BASE + k * NS + 1)
    h = hub.status((T0 + 8) * 1000)
    assert not h.ok and h.reason.startswith("kalshi: silent for 8000 ms")
    hub.on_raw("kalshi", kmsg(2), BASE + 8 * NS + 2)
    assert hub.status((T0 + 8) * 1000).reason.startswith("coinbase: silent for 8000 ms")


def test_the_four_provisional_limits_are_recorded_as_unverified_with_the_values_in_force():
    """(a) to (d), kept provisionally by the owner on 22 December 2026: recorded where they are set and in the
    comparison, each as unverified on real feeds, with the values the code uses."""
    import pathlib
    lim = sources.PROVISIONAL_CONNECTION_LIMITS
    assert list(lim) == ["(a) market-data-only freshness", "(b) fresh books after a break", "(c) the failure cutoff", "(d) refused ticker additions"]
    assert (roll.RESNAP_WITHIN_MS, roll.MAX_RESNAPS, pump.MAX_FAILURES) == (10_000, 3, 30)
    assert "within 10 s" in lim["(b) fresh books after a break"] and "at most 3 requests" in lim["(b) fresh books after a break"]
    assert "30 attempts in a row" in lim["(c) the failure cutoff"] and "one market at a time" in lim["(d) refused ticker additions"]
    assert sources.UNVERIFIED.startswith("unverified on real feeds")
    doc = (pathlib.Path(__file__).parents[1] / "docs" / "OPS_HANDOFF_COMPARISON.md").read_text()
    assert "kept provisionally" in doc and "**unverified on real\nfeeds**" in doc
    for key in ("(a) What shows a connection is current", "(b) Fresh books after a break", "(c) Failure cutoff", "(d) Refused ticker additions"):
        assert f"| {key} |" in doc


# ------------------------------------------------------------------------------------------ D8: reconnection
def test_bitstamp_asking_for_a_new_connection_ends_this_one_and_a_settled_one_is_replaced_at_once():
    clock = Hand()
    ask = '{"event":"bts:request_reconnect","channel":"","data":""}'
    young = FakeWs(DATA["bitstamp"], lambda: clock.at(T0 + 5), ask, DATA["bitstamp"])
    settled = FakeWs(DATA["bitstamp"], *[x for k in range(6, 76) for x in (lambda k=k: clock.at(T0 + k), DATA["bitstamp"])], ask)
    r, events, waits = play("bitstamp", young, settled, clock=clock, **keep("bitstamp"))
    closed = [e for e in events if e[0] == "closed"]
    assert closed[:2] == [("closed", 1, "the venue asked for a new connection"), ("closed", 2, "the venue asked for a new connection")]
    assert young.script == [DATA["bitstamp"]]                    # nothing after the request was read on it
    assert r.kept["reconnections_asked_by_the_venue"] == 2 and r.kept["replaced_at_once"] == 1
    assert waits[0] == 2.0 and len(waits) == 2                   # 5 s old: the doubling wait; 70 s old: none (the last wait is the script's end)
    marker_late = FakeWs(DATA["bitstamp"][:-1] + ',"note":"' + "x" * 300 + ' bts:request_reconnect"}')
    r, events, _ = play("bitstamp", marker_late, clock=Hand(), **keep("bitstamp"))
    assert r.kept["reconnections_asked_by_the_venue"] == 0       # only where the collector looked for it: the first 300 characters


def test_reconnection_waits_are_jittered_doubling_and_bounded():
    def refuse():
        raise OSError("down")
    for rand, factor in ((0.0, 0.7), (0.5, 1.0), (0.999999, 1.3)):
        waits = []
        inbox = queue.Queue()
        r = pump.Reader("kraken", 0, inbox, Hand(), refuse, rand=lambda rand=rand: rand, max_failures=7, wait=lambda s: waits.append(s) and False)
        r._loop()
        assert waits == pytest.approx([2 * factor, 4 * factor, 8 * factor, 16 * factor, 30 * factor, 30 * factor], rel=1e-5)
        assert said(inbox)[-1] == ("gave_up", 0, "7 attempts in a row without a lasting connection")       # then it stops: nothing rearms it
    assert pump.MAX_FAILURES == 30 and pump.RECONNECT.cap_ms == 30_000 and pump.JITTER == (0.7, 0.6)


# ------------------------------------------------------------------------------------------ D5: a break in Kalshi's numbering
def rig(**kw):
    """A pump on a hand clock with one Kalshi reader whose subscriptions a Subscriber keeps, and the hub's health."""
    clock, run = Hand(), Recorder()
    run.hub.max_silence_ms, run.hub.options_required = {}, False         # silence, the options input and the clock are tested elsewhere
    run.hub.drift.status = lambda: Health(True)
    p = pump.Pump(run, clock)
    sub = roll.Subscriber(p, "kalshi", sources.KALSHI_MARKET_CHANNELS, **kw)
    sub.close_of = CLOSES.get
    p.add_reader("kalshi", None, stream="kalshi", handler=sub.on_message)
    run.hub.checks.append(sub.check)
    p.before_tick.append(lambda s: sub.service(s * 1000))
    assert p.round() == 0 and p.next_s == T0 + 1 and p.recovers == {"kalshi": sub}
    return p, run, clock, sub


def go(p, clock, s, ms=10):
    clock.at(s, ms)
    return p.round()


def snap(seq, ticker, sid=5):
    return kmsg(seq, "orderbook_snapshot", sid=sid, ticker=ticker, yes_dollars_fp=[["0.4000", "10.00"]], no_dollars_fp=[["0.5000", "10.00"]])


def change(seq, ticker=A, sid=5):
    return kmsg(seq, sid=sid, ticker=ticker, side="yes", price_dollars="0.4100", delta_fp="1.00")


def booked(p, clock, sub, tickers, *, gen=1, at_s=T0):
    """A connection that opened naming `tickers`, its three subscriptions answered, a snapshot of each book (sid 5,
    numbered from 1) and one index value (sid 4)."""
    sub.want(tickers)
    stamp = at_s * NS + 1
    up(p, "kalshi", stamp, tickers=sub.tickers(), gen=gen)
    for n, (cmd, channel, sid) in enumerate(((1, "cfbenchmarks_value", 4), (2, BOOK, 5), (3, TRADE, 6))):
        put(p, "kalshi", stamp + 1 + n, payload=subscribed(cmd, channel, sid), gen=gen)
    for n, t in enumerate(tickers):
        put(p, "kalshi", stamp + 10 + n, payload=snap(n + 1, t), gen=gen)
    put(p, "kalshi", stamp + 50, payload=kmsg(1, live.INDEX_TYPE, sid=4, ticker=None), gen=gen)
    go(p, clock, at_s + 1)
    return len(tickers)


def test_a_break_asks_for_fresh_books_of_every_open_allowed_market_on_the_same_connection_and_health_returns_with_them():
    p, run, clock, sub = rig()
    n = booked(p, clock, sub, [A, B])
    assert run.health.ok and sent(p, "kalshi") == []
    put(p, "kalshi", (T0 + 1) * NS + 100 * MS, payload=change(n + 2))          # number n + 1 never came
    go(p, clock, T0 + 2)
    assert not run.health.ok and run.health.reason == "kalshi: numbering broke on subscription 5 (expected 3, got 4); waiting for fresh snapshots"
    assert sent(p, "kalshi") == [{"id": 100, "cmd": "update_subscription", "params": {"sids": [5], "action": "get_snapshot", "market_tickers": [A, B]},
                                  "_connection": 1}]
    assert p.counts["reconnections_asked"] == 0 and [e for e in p.log if e["what"] == "dropped"] == []
    put(p, "kalshi", (T0 + 2) * NS + 100 * MS, payload=json.dumps({"id": 100, "type": "ok", "msg": {}}))
    put(p, "kalshi", (T0 + 2) * NS + 200 * MS, payload=snap(n + 3, A))
    go(p, clock, T0 + 3)
    assert not run.health.ok                                     # B's book is still in doubt
    put(p, "kalshi", (T0 + 3) * NS + 100 * MS, payload=snap(n + 4, B))
    go(p, clock, T0 + 4)
    assert run.health.ok and sub.recoveries[-1]["result"] == "fresh books on the same connection" and sub.recoveries[-1]["ms"] == 2000
    assert len(run.hub.gaps) == 1 and sub.breaks == 1             # the break stays on record
    rep = sub.report()
    assert rep["numbering_breaks_on_this_connection"] == 1 and rep["recoveries"][0]["markets_asked"] == 2


def test_a_snapshot_from_before_the_break_does_not_count_and_a_second_break_asks_again():
    p, run, clock, sub = rig()
    n = booked(p, clock, sub, [A, B])
    put(p, "kalshi", (T0 + 1) * NS + 100 * MS, payload=change(n + 2))
    go(p, clock, T0 + 2)
    assert len(sent(p, "kalshi")) == 1
    put(p, "kalshi", (T0 + 2) * NS + 100 * MS, payload=snap(n + 3, A))
    put(p, "kalshi", (T0 + 2) * NS + 200 * MS, payload=change(n + 5, B))      # another message lost before B's book came
    go(p, clock, T0 + 3)
    again = sent(p, "kalshi")
    assert [c["params"]["market_tickers"] for c in again] == [[A, B]] and again[0]["id"] == 101       # A's book is in doubt again too
    put(p, "kalshi", (T0 + 3) * NS + 100 * MS, payload=snap(n + 6, B))
    go(p, clock, T0 + 4)
    assert not run.health.ok                                     # A's fresh book came before the second break
    put(p, "kalshi", (T0 + 4) * NS + 100 * MS, payload=snap(n + 7, A))
    go(p, clock, T0 + 5)
    assert run.health.ok and sub.recoveries[-1]["breaks"] == 2 and sub.recoveries[-1]["requests"] == 2


def test_a_closed_market_and_one_the_5_pm_policy_protects_are_never_named_in_a_request_for_fresh_books():
    p, run, clock, sub = rig()
    protected = "KXBTCD-27JAN0517-T50000"                        # 17:00 New York on 5 January 2027: a protected event's strike
    excluded = "KXBTC15M-27JAN051630-30"                         # a 15-minute market closing 21:30 UTC that day: excluded
    closes = dict(CLOSES, **{A: T0 - 10, protected: fivepm.protected_closes(1_799_000_000, 1_800_000_000)[0], excluded: 1_799_184_600})
    assert fivepm.market_excluded(closes[excluded]) and fivepm.protected_close(closes[protected])
    sub.close_of = closes.get
    sub.policy = fivepm.Policy()
    booked(p, clock, sub, [A, B, C])
    sub.ever[BOOK] |= {protected, excluded}                      # as if they were in the subscription (they never are: see `want`)
    sub.snapshot_ms.update({protected: 1, excluded: 1})
    assert sub.in_doubt(T0 + 1) == [B, C]                        # A closed more than 5 s ago; the other two are never asked about
    put(p, "kalshi", (T0 + 1) * NS + 100 * MS, payload=change(9, B))
    go(p, clock, T0 + 2)
    asked = sent(p, "kalshi")
    assert [c["params"]["market_tickers"] for c in asked] == [[B, C]] and protected not in json.dumps(asked) and excluded not in json.dumps(asked)
    with pytest.raises(fivepm.Excluded):
        sources.market_snapshot(5, [B, protected], 1)            # and the command itself refuses one, whoever asks


def test_every_recovery_path_names_each_affected_permitted_market_and_never_a_protected_or_excluded_one():
    """The 15-minute connection under the 5 pm policy, through every recovery path in turn: a break and the request
    for fresh books on the same connection; that request not answered in full within 10 s, so a new connection; and a
    second break on the new one. Each request names exactly the permitted open markets whose books are in doubt, and
    no command on any path names a protected event's market or an excluded market, though both are wanted."""
    protected = "KXBTCD-27JAN0517-T50000"                        # 17:00 New York on 5 January 2027: a protected event's strike
    excluded = "KXBTC15M-27JAN051630-30"                         # a 15-minute market closing 21:30 UTC that day: excluded
    pol = fivepm.Policy()
    pol.series_listing(json.dumps({"markets": [{"ticker": excluded, "close_time": "2027-01-05T21:30:00Z"}]}))   # learned from the listing
    p, run, clock, sub = rig()
    sub.policy = pol
    every = []                                                   # every command sent, on every connection

    def took():
        out = sent(p, "kalshi")
        every.extend(out)
        return out
    booked(p, clock, sub, [A, B, C])
    sub.want([A, B, C, protected, excluded])                     # the listing shows them; the policy withholds them
    assert sub.tickers() == [A, B, C] and pol.counts["subscription_names_withheld"] == 2
    go(p, clock, T0 + 2)
    assert took() == []
    # 1. a break: fresh books of every permitted open market, on the same connection
    put(p, "kalshi", (T0 + 2) * NS + 100 * MS, payload=change(5))              # number 4 never came
    go(p, clock, T0 + 3)
    (first,) = took()
    assert first["params"] == {"sids": [5], "action": "get_snapshot", "market_tickers": [A, B, C]} and sub.in_doubt(T0 + 3) == [A, B, C]
    put(p, "kalshi", (T0 + 3) * NS + 100 * MS, payload=snap(6, A))            # only A's comes back
    for s_ in range(T0 + 4, T0 + 13):
        go(p, clock, s_)
        assert [e for e in p.log if e["what"] == "dropped"] == [], s_          # not before 10 s
    go(p, clock, T0 + 13)
    # 2. not all within 10 s: the connection is ended, and the new one names only what the policy allows
    dropped = [e for e in p.log if e["what"] == "dropped"]
    assert len(dropped) == 1 and dropped[0]["detail"].startswith("2 of 3 books had no fresh snapshot 10000 ms after a break")
    down(p, "kalshi", (T0 + 13) * NS + 100 * MS)
    go(p, clock, T0 + 14)
    sub.want([A, B, C, protected, excluded])
    opening = sources.subscriptions("kalshi", tickers=sub.tickers())          # what `live.open_source` sends as the connection opens
    assert [c["params"].get("market_tickers") for c in opening] == [None, [A, B, C], [A, B, C]]
    with pytest.raises(fivepm.Excluded):
        sources.subscriptions("kalshi", tickers=[A, protected])                # and the command itself refuses a protected name
    every.extend(opening)
    booked(p, clock, sub, [A, B, C], gen=2, at_s=T0 + 15)
    sub.want([A, B, C, protected, excluded])
    go(p, clock, T0 + 17)
    assert run.health.ok and took() == []
    # 3. a second break, on the new connection: the same permitted markets, once more
    put(p, "kalshi", (T0 + 17) * NS + 100 * MS, payload=change(5), gen=2)
    go(p, clock, T0 + 18)
    (second,) = took()
    assert second["params"]["market_tickers"] == [A, B, C] and second["_connection"] == 2
    for n, t in enumerate([A, B, C]):
        put(p, "kalshi", (T0 + 18) * NS + (100 + n) * MS, payload=snap(6 + n, t), gen=2)
    go(p, clock, T0 + 19)
    assert run.health.ok and [r["result"] for r in sub.recoveries] == [
        "the connection was ended: 2 of 3 books had no fresh snapshot 10000 ms after a break in the numbering", "fresh books on the same connection"]
    text = json.dumps(every)
    assert protected not in text and excluded not in text and "KXBTCD" not in text
    assert {t for c in every for t in c["params"].get("market_tickers") or []} == {A, B, C}


def test_fresh_books_that_do_not_come_within_10_s_end_the_connection_once_and_a_new_one_mends_the_feed():
    p, run, clock, sub = rig()
    n = booked(p, clock, sub, [A, B])
    put(p, "kalshi", (T0 + 1) * NS + 100 * MS, payload=change(n + 2))
    go(p, clock, T0 + 2)
    assert len(sent(p, "kalshi")) == 1
    for s in range(T0 + 3, T0 + 12):
        put(p, "kalshi", (s - 1) * NS + 500 * MS, payload=change(n + 2 + s - T0 - 2))     # the connection goes on, numbered whole
        go(p, clock, s)
        assert not run.health.ok and [e for e in p.log if e["what"] == "dropped"] == [], s
    go(p, clock, T0 + 12)
    dropped = [e for e in p.log if e["what"] == "dropped"]
    assert len(dropped) == 1 and dropped[0]["detail"] == ("2 of 2 books had no fresh snapshot 10000 ms after a break in the numbering: "
                                                          "reconnecting for fresh snapshots") and p.counts["reconnections_asked"] == 1
    go(p, clock, T0 + 13)
    assert len([e for e in p.log if e["what"] == "dropped"]) == 1             # asked once
    down(p, "kalshi", (T0 + 13) * NS + 100 * MS)
    booked(p, clock, sub, [A, B], gen=2, at_s=T0 + 14)
    assert run.health.ok and sub.recoveries[-1]["result"].startswith("the connection was ended: 2 of 2 books")


def test_a_refused_request_for_fresh_books_ends_the_connection():
    p, run, clock, sub = rig()
    n = booked(p, clock, sub, [A])
    put(p, "kalshi", (T0 + 1) * NS + 100 * MS, payload=change(n + 2))
    go(p, clock, T0 + 2)
    cmd = sent(p, "kalshi")[0]
    put(p, "kalshi", (T0 + 2) * NS + 100 * MS, payload=error(cmd["id"], 8, "Unknown command"))
    go(p, clock, T0 + 3)
    dropped = [e for e in p.log if e["what"] == "dropped"]
    assert len(dropped) == 1 and dropped[0]["detail"] == "the request for fresh books was refused (code 8: Unknown command): reconnecting for fresh snapshots"
    assert (1, cmd["id"]) in run.hub.accounted and not run.health.ok          # the break still stands until the new connection's books


def test_breaks_beyond_the_bound_end_the_connection():
    p, run, clock, sub = rig(max_resnaps=2)
    n = booked(p, clock, sub, [A])
    seq = n
    for s in range(T0 + 2, T0 + 5):
        seq += 2                                                 # one message lost each second, no book in between
        put(p, "kalshi", (s - 1) * NS + 100 * MS, payload=change(seq))
        go(p, clock, s)
    assert [c["id"] for c in sent(p, "kalshi")] == [100, 101]
    dropped = [e for e in p.log if e["what"] == "dropped"]
    assert len(dropped) == 1 and dropped[0]["detail"].startswith("numbering broke on subscription 5 after 2 requests for fresh books on this connection")


def test_a_break_on_the_trade_or_index_subscription_puts_every_book_in_doubt():
    p, run, clock, sub = rig()
    booked(p, clock, sub, [A, B])
    put(p, "kalshi", (T0 + 1) * NS + 100 * MS, payload=kmsg(3, live.INDEX_TYPE, sid=4, ticker=None))      # index number 2 lost
    go(p, clock, T0 + 2)
    assert [c["params"] for c in sent(p, "kalshi")] == [{"sids": [5], "action": "get_snapshot", "market_tickers": [A, B]}]
    mirror = live.BookMirror()
    for k, raw in enumerate([snap(1, A), snap(2, B), kmsg(1, "trade", sid=6, ticker=A), kmsg(3, "trade", sid=6, ticker=A), snap(3, A)]):
        mirror.on_raw(raw)
        if k == 3:
            assert mirror.books == {} and mirror.breaks == 1     # the frozen causal rule: every book unknown until its own snapshot
    assert set(mirror.books) == {A}


def test_a_market_never_known_on_the_connection_is_asked_for_but_not_waited_for():
    p, run, clock, sub = rig()
    booked(p, clock, sub, [A])
    sub.want([A, B])
    go(p, clock, T0 + 2)
    cmds = sent(p, "kalshi")
    put(p, "kalshi", (T0 + 2) * NS + 100 * MS, payload=ok(cmds[0]["id"], 5, 2, [A, B]))      # an answer numbered in its subscription
    put(p, "kalshi", (T0 + 2) * NS + 200 * MS, payload=ok(cmds[1]["id"], 6, 1, [A, B]))
    go(p, clock, T0 + 3)
    assert run.health.ok
    put(p, "kalshi", (T0 + 3) * NS + 100 * MS, payload=change(4))                # 3 lost; B's first book had not come yet
    go(p, clock, T0 + 4)
    assert [c["params"]["market_tickers"] for c in sent(p, "kalshi")] == [[A, B]]
    put(p, "kalshi", (T0 + 4) * NS + 100 * MS, payload=snap(4, A))
    go(p, clock, T0 + 5)
    assert run.health.ok and sub.recoveries[-1]["books_awaited_at_the_end"] == 0


def test_the_ladder_keeps_its_connection_on_a_break_and_its_books_return_with_their_fresh_snapshots():
    clock, run = Hand(), Recorder()
    p = pump.Pump(run, clock)
    sub = roll.Subscriber(p, "kalshi_hourly", ("orderbook_delta",), first_id=1000)
    quotes = live.HourlyQuotes()
    feed = pump.LadderFeed(p, "kalshi_hourly", quotes)
    feed.recovery = sub
    sub.close_of = {"SYNLAD-H1-T1": T0 + 3600, "SYNLAD-H1-T2": T0 + 3600}.get

    def on_hourly(raw, stamp, number):
        sub.on_message(raw, stamp, number)
        feed(raw, stamp, number)
    p.add_reader("kalshi_hourly", None, handler=on_hourly)
    p.before_tick.append(lambda s: sub.service(s * 1000))
    assert p.round() == 0
    sub.want(["SYNLAD-H1-T1", "SYNLAD-H1-T2"])
    up(p, "kalshi_hourly", BASE + 1, tickers=sub.tickers())
    put(p, "kalshi_hourly", BASE + 2, payload=subscribed(1, BOOK, 1))
    put(p, "kalshi_hourly", BASE + 3, payload=snap(1, "SYNLAD-H1-T1", sid=1))
    put(p, "kalshi_hourly", BASE + 4, payload=snap(2, "SYNLAD-H1-T2", sid=1))
    go(p, clock, T0 + 1)
    quotes.advance((T0 + 1) * NS)
    assert set(quotes.books) == {"SYNLAD-H1-T1", "SYNLAD-H1-T2"}
    put(p, "kalshi_hourly", (T0 + 1) * NS + 100 * MS, payload=change(4, "SYNLAD-H1-T1", sid=1))
    go(p, clock, T0 + 2)
    quotes.advance((T0 + 2) * NS)
    assert quotes.books == {} and feed.breaks == 1 and [e for e in p.log if e["what"] == "dropped"] == []
    asked = sent(p, "kalshi_hourly")
    assert [c["params"] for c in asked] == [{"sids": [1], "action": "get_snapshot", "market_tickers": ["SYNLAD-H1-T1", "SYNLAD-H1-T2"]}]
    put(p, "kalshi_hourly", (T0 + 2) * NS + 100 * MS, payload=snap(5, "SYNLAD-H1-T2", sid=1))
    go(p, clock, T0 + 3)
    quotes.advance((T0 + 3) * NS)
    assert set(quotes.books) == {"SYNLAD-H1-T2"} and quotes.quote("SYNLAD-H1-T1") is None        # a missing book is never an empty one


def test_the_ladders_recovery_on_every_path_names_only_its_permitted_strikes():
    """The same three paths on the hourly ladder's connection: a break, its request unanswered for 10 s, a new
    connection, and a second break on it. The protected event's strike is wanted (the listing shows it) and is never
    named, and the books in doubt are never shown as empty ones."""
    protected = "KXBTCD-27JAN0517-T50000"
    strikes = ["SYNLAD-H1-T1", "SYNLAD-H1-T2"]
    clock, run = Hand(), Recorder()
    p = pump.Pump(run, clock)
    sub = roll.Subscriber(p, "kalshi_hourly", ("orderbook_delta",), first_id=1000)
    sub.policy = fivepm.Policy()
    sub.close_of = {**dict.fromkeys(strikes, T0 + 3600), protected: fivepm.protected_closes(1_799_000_000, 1_800_000_000)[0]}.get
    quotes = live.HourlyQuotes()
    feed = pump.LadderFeed(p, "kalshi_hourly", quotes)
    feed.recovery = sub

    def on_hourly(raw, stamp, number):
        sub.on_message(raw, stamp, number)
        feed(raw, stamp, number)
    p.add_reader("kalshi_hourly", None, handler=on_hourly)
    p.before_tick.append(lambda s: sub.service(s * 1000))
    assert p.round() == 0
    every = []

    def took():
        out = sent(p, "kalshi_hourly")
        every.extend(out)
        return out

    def opened(gen, at_s):
        sub.want([*strikes, protected])
        assert sub.tickers() == strikes
        every.extend(sources.subscriptions("kalshi_hourly", tickers=sub.tickers()))   # the opening command, as `live.open_source` sends it
        up(p, "kalshi_hourly", at_s * NS + 1, tickers=sub.tickers(), gen=gen)
        put(p, "kalshi_hourly", at_s * NS + 2, payload=subscribed(1, BOOK, 1), gen=gen)
        for n, t in enumerate(strikes):
            put(p, "kalshi_hourly", at_s * NS + 3 + n, payload=snap(n + 1, t, sid=1), gen=gen)
        go(p, clock, at_s + 1)
        quotes.advance((at_s + 1) * NS)
        assert set(quotes.books) == set(strikes)
    opened(1, T0)
    put(p, "kalshi_hourly", (T0 + 1) * NS + 100 * MS, payload=change(4, "SYNLAD-H1-T1", sid=1))          # number 3 lost
    go(p, clock, T0 + 2)
    (first,) = took()
    assert first["params"] == {"sids": [1], "action": "get_snapshot", "market_tickers": strikes}
    quotes.advance((T0 + 2) * NS)
    assert quotes.books == {} and quotes.quote("SYNLAD-H1-T1") is None        # in doubt: no book at all, never an empty one
    for s_ in range(T0 + 3, T0 + 13):
        go(p, clock, s_)
    assert len([e for e in p.log if e["what"] == "dropped"]) == 1             # unanswered for 10 s: a new connection
    down(p, "kalshi_hourly", (T0 + 12) * NS + 100 * MS)
    go(p, clock, T0 + 13)
    opened(2, T0 + 14)
    put(p, "kalshi_hourly", (T0 + 15) * NS + 100 * MS, payload=change(4, "SYNLAD-H1-T2", sid=1), gen=2)
    go(p, clock, T0 + 16)
    (second,) = took()
    assert second["params"]["market_tickers"] == strikes and second["_connection"] == 2
    text = json.dumps(every)
    assert protected not in text and "KXBTCD" not in text and every[0]["params"]["market_tickers"] == strikes
    assert sub.policy.counts["subscription_names_withheld"] >= 2


# ------------------------------------------------------------------------------------------ D13: one refusal does not cost the rest
def test_a_refused_addition_of_several_markets_is_asked_again_one_by_one_and_only_the_refused_one_counts():
    p, run, clock, sub = rig()
    booked(p, clock, sub, [A])
    sub.want([A, B, C])
    go(p, clock, T0 + 2)
    first = sent(p, "kalshi")
    assert [(c["id"], c["params"]["channels"], c["params"]["market_tickers"]) for c in first] == [(100, [BOOK], [B, C]), (101, [TRADE], [B, C])]
    put(p, "kalshi", (T0 + 2) * NS + 100 * MS, payload=error(100, 11, "Invalid parameter"))       # the book addition refused whole
    put(p, "kalshi", (T0 + 2) * NS + 200 * MS, payload=ok(101, 6, 1, [A, B, C]))
    go(p, clock, T0 + 3)
    again = sent(p, "kalshi")
    assert [(c["id"], c["params"]["channels"], c["params"]["market_tickers"]) for c in again] == [(102, [BOOK], [B])]
    assert run.health.ok and run.hub.error_conn is None          # the refusal is the subscriber's to judge: A, carried, is not touched by it
    put(p, "kalshi", (T0 + 3) * NS + 100 * MS, payload=ok(102, 5, 2, [A, B]))
    go(p, clock, T0 + 4)
    assert [(c["id"], c["params"]["market_tickers"]) for c in sent(p, "kalshi")] == [(103, [C])]
    put(p, "kalshi", (T0 + 4) * NS + 100 * MS, payload=error(103, 11, "Invalid parameter"))
    go(p, clock, T0 + 5)
    assert sub.refused[BOOK] == {C} and B in sub.ever[BOOK] and sub.sids[BOOK] == 5    # one book subscription, the same sid throughout
    assert not run.health.ok and run.health.reason == "kalshi: a subscription command was refused (code 11: Invalid parameter)"
    assert [f["tickers"] for f in sub.faults] == [[C]] and sub.isolations[0]["markets"] == 2
    assert [cmd for cmd in sent(p, "kalshi")] == []              # C is not asked again on this connection
    sub.want([A, B])                                             # C no longer wanted: what is carried is whole again
    go(p, clock, T0 + 6)
    assert run.health.ok
    assert all(c["cmd"] == "subscribe" and len(c["params"]["channels"]) == 1 for c in first + again)


def test_a_required_market_refused_alone_blocks_every_decision_while_it_is_wanted_and_is_asked_again_only_on_a_new_connection():
    """(d), kept provisionally on 22 December 2026: a required market that the exchange will not carry is never read
    as an empty book. While it is wanted the feed is unhealthy, so the feed safeguard blocks the decisions that read
    it (and, the hub's check being one for the whole strategy process, every other decision too)."""
    from decimal import Decimal

    from kalshi_trading.strategy import Decision
    p, run, clock, sub = rig()
    booked(p, clock, sub, [A])
    sub.want([A, B])
    go(p, clock, T0 + 2)
    book_cmd, trade_cmd = sent(p, "kalshi")
    assert book_cmd["params"]["market_tickers"] == [B]                          # B alone: its refusal is its own
    put(p, "kalshi", (T0 + 2) * NS + 100 * MS, payload=error(book_cmd["id"], 11, "Invalid parameter"))
    put(p, "kalshi", (T0 + 2) * NS + 200 * MS, payload=ok(trade_cmd["id"], 6, 1, [A, B]))
    go(p, clock, T0 + 3)
    assert sub.refused[BOOK] == {B} and not run.health.ok
    assert run.health.reason == "kalshi: a subscription command was refused (code 11: Invalid parameter)"
    for ticker in (B, A):                                                       # B's own decision, and one of a market carried whole
        d = Decision((T0 + 3) * 1000, ticker, {}, None, "yes", Decimal(1), Decimal("0.55"), Decimal("0.60"), {"seen_from_open": True})
        out, blocked = live.safeguards(d, now_ms=d.ts + 10, health=run.health)
        assert out.side is None and out.count is None and blocked["kind"] == live.SAFEGUARD_KINDS["feed"] and "was refused (code 11" in blocked["why"]
    mirror = live.BookMirror()                                                  # what the frozen pass would rebuild from what arrived
    for raw in run.raws():
        mirror.on_raw(raw)
    assert A in mirror.books and B not in mirror.books                          # no book of B at all: never an empty one
    sub.want([A])
    go(p, clock, T0 + 4)
    assert run.health.ok
    sub.want([A, B])                                                            # wanted again on the same connection
    go(p, clock, T0 + 5)
    assert sent(p, "kalshi") == [] and not run.health.ok                        # not asked again on it, and unhealthy again
    down(p, "kalshi", (T0 + 5) * NS + 100 * MS)
    go(p, clock, T0 + 6)
    assert sources.subscriptions("kalshi", tickers=sub.tickers())[1]["params"]["market_tickers"] == [A, B]   # a new connection asks again
    booked(p, clock, sub, [A, B], gen=2, at_s=T0 + 7)
    assert run.health.ok and sub.refused[BOOK] == set()


def test_a_required_strike_refused_alone_keeps_the_ladder_unhealthy_and_has_no_quote_while_the_others_keep_theirs():
    clock, run = Hand(), Recorder()
    p = pump.Pump(run, clock)
    sub = roll.Subscriber(p, "kalshi_hourly", ("orderbook_delta",), first_id=1000)
    quotes = live.HourlyQuotes()
    feed = pump.LadderFeed(p, "kalshi_hourly", quotes)
    feed.recovery = sub
    strikes = ["SYNLAD-H1-T1", "SYNLAD-H1-T2", "SYNLAD-H1-T3"]
    sub.close_of = dict.fromkeys(strikes, T0 + 3600).get

    def on_hourly(raw, stamp, number):
        sub.on_message(raw, stamp, number)
        feed(raw, stamp, number)
    p.add_reader("kalshi_hourly", None, handler=on_hourly)
    p.before_tick.append(lambda s: sub.service(s * 1000))
    assert p.round() == 0
    sub.want(strikes)
    up(p, "kalshi_hourly", BASE + 1, tickers=sub.tickers())
    put(p, "kalshi_hourly", BASE + 2, payload=error(1, 11, "Invalid parameter"))          # the opening command, naming all three, refused whole
    go(p, clock, T0 + 1)
    seq = 0                                                                     # the book subscription's own numbering (sid 1)
    for n, t in enumerate(strikes):                                             # asked again one at a time; T2 refused alone
        (cmd,) = sent(p, "kalshi_hourly")
        assert cmd["params"]["market_tickers"] == [t]
        at = (T0 + 1 + n) * NS
        if t == "SYNLAD-H1-T2":
            put(p, "kalshi_hourly", at + 100 * MS, payload=error(cmd["id"], 11, "Invalid parameter"))
        elif seq == 0:
            put(p, "kalshi_hourly", at + 100 * MS, payload=subscribed(cmd["id"], BOOK, 1))
        else:
            seq += 1
            put(p, "kalshi_hourly", at + 100 * MS, payload=ok(cmd["id"], 1, seq, [t]))     # an answer numbered in its subscription
        if t != "SYNLAD-H1-T2":
            seq += 1
            put(p, "kalshi_hourly", at + 200 * MS, payload=snap(seq, t, sid=1))
        go(p, clock, T0 + 2 + n)
    assert feed.breaks == 0 and sub.breaks == 0                                 # numbered whole: no book was in doubt
    quotes.advance((T0 + 4) * NS)
    assert sub.refused[BOOK] == {"SYNLAD-H1-T2"} and sub.ever[BOOK] == {"SYNLAD-H1-T1", "SYNLAD-H1-T3"}
    assert set(quotes.books) == {"SYNLAD-H1-T1", "SYNLAD-H1-T3"} and quotes.quote("SYNLAD-H1-T2") is None
    h = sub.check((T0 + 4) * 1000)
    assert not h.ok and h.reason == "kalshi_hourly: a subscription command was refused (code 11: Invalid parameter)"
    assert sent(p, "kalshi_hourly") == []                                       # not asked again on this connection
    assert "SYNLAD-H1-T2" in sub.wanted                                         # and what `ladder.Coverage` reads names it refused
    sub.want(["SYNLAD-H1-T1", "SYNLAD-H1-T3"])
    assert sub.check((T0 + 4) * 1000).ok


def test_an_error_that_answers_no_command_of_the_subscriber_keeps_the_connection_unhealthy():
    p, run, clock, sub = rig()
    booked(p, clock, sub, [A])
    put(p, "kalshi", (T0 + 1) * NS + 100 * MS, payload=error(None, 9, "Something went wrong"))
    go(p, clock, T0 + 2)
    assert not run.health.ok and run.health.reason == "kalshi: the exchange answered a command with an error (code 9: Something went wrong)"
    go(p, clock, T0 + 3)
    assert not run.health.ok


def test_the_ladder_keeps_its_books_when_the_addition_of_a_strike_is_refused():
    clock, run = Hand(), Recorder()
    p = pump.Pump(run, clock)
    quotes = live.HourlyQuotes()
    feed = pump.LadderFeed(p, "kalshi_hourly", quotes)
    feed.recovery = object()
    p.add_reader("kalshi_hourly", None, handler=feed)
    assert p.round() == 0
    up(p, "kalshi_hourly", BASE + 1)
    put(p, "kalshi_hourly", BASE + 2, payload=snap(1, "SYNLAD-H1-T1", sid=1))
    put(p, "kalshi_hourly", BASE + 3, payload=error(1001, 11, "Invalid parameter"))
    go(p, clock, T0 + 1)
    quotes.advance((T0 + 1) * NS)
    assert set(quotes.books) == {"SYNLAD-H1-T1"} and [e for e in p.log if e["what"] == "dropped"] == []
    assert p.log[-1]["detail"] == "code 11: Invalid parameter (answer to command 1001)"
    put(p, "kalshi_hourly", (T0 + 1) * NS + 100 * MS, payload=error(None, 9, "Something went wrong"))
    go(p, clock, T0 + 2)
    quotes.advance((T0 + 2) * NS)
    assert quotes.books == {}                                    # an error of the connection's own: nothing of it is believed


def test_passing_codes_are_the_same_for_the_runner_and_the_subscriber():
    assert roll.PASSING_CODES == pump.PASSING_ERRORS


def test_once_the_connection_is_to_be_ended_further_breaks_on_it_ask_for_nothing_more():
    p, run, clock, sub = rig(max_resnaps=1)
    n = booked(p, clock, sub, [A])
    seq = n
    for s in range(T0 + 2, T0 + 6):                              # one message lost each second on a connection that is not replaced
        seq += 2
        put(p, "kalshi", (s - 1) * NS + 100 * MS, payload=change(seq))
        go(p, clock, s)
    assert [c["id"] for c in sent(p, "kalshi")] == [100] and sub.breaks == 4
    assert [e["what"] for e in p.log if e["what"] in ("dropped", "drop not needed")] == ["dropped"] and p.counts["reconnections_asked"] == 1
