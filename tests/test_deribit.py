"""The DISABLED Deribit adapter (`strategy_a/deribit.py`), on fake connections and a fake history only. No test here
opens a connection (conftest forbids every socket) and every trade is made up, stamped in 2027.
"""
import json
import math
from datetime import datetime, timezone

import pytest

from kalshi_trading import guards
from kalshi_trading import option_record as orec
from kalshi_trading.exchange import RateLimited
from kalshi_trading.strategy_a import deribit, live, pump, sources

MIN = 60_000
G = int(datetime(2027, 2, 2, 12, tzinfo=timezone.utc).timestamp()) * 1000     # a grid time; every stamp is in 2027
START = G - 24 * 60 * MIN - 10 * MIN                                            # the record starts 24 h 10 min before G: it serves G - 10 min on
NS = 1_000_000                                                                  # ns per ms
NEAR, FAR = "26FEB27", "26MAR27"


def trade(ts, n, *, seq=None, exp=NEAR, strike=90000, cp="C", **more):
    return dict({"timestamp": ts, "trade_seq": n if seq is None else seq, "trade_id": str(30_000_000 + n),
                 "instrument_name": f"BTC-{exp}-{strike}-{cp}", "iv": 52.5, "index_price": 97012.5, "amount": 0.1,
                 "direction": "buy", "price": 0.0525}, **more)


def steady(lo, hi, every=20 * MIN, first=1):
    """One screen trade every `every` ms in [lo, hi], numbered from `first`: no hour is empty."""
    return [trade(t, first + i) for i, t in enumerate(range(lo, hi + 1, every))]


class Venue:
    """A made-up history: pages of at most `count` trades, ascending, `has_more` when more remain. `script` is played
    first, one outcome per request: an exception, a (status, body) pair, or None for a normal answer."""

    def __init__(self, trades=(), *, script=(), listed=None):
        self.trades, self.script, self.asked, self.listed_asked = list(trades), list(script), [], 0
        self.listed = listed if listed is not None else {f"BTC-{NEAR}-90000-C": START + 1, f"BTC-{FAR}-90000-C": START + 1}

    def add(self, *rows):
        self.trades += rows

    def __call__(self, params):
        self.asked.append((params["start_timestamp"], params["end_timestamp"]))
        if self.script:
            x = self.script.pop(0)
            if isinstance(x, BaseException):
                raise x
            if x is not None:
                return x
        a, b, n = params["start_timestamp"], params["end_timestamp"], params["count"]
        rows = sorted((t for t in self.trades if a <= t["timestamp"] <= b), key=lambda t: (t["timestamp"], t["trade_seq"]))
        return 200, json.dumps({"jsonrpc": "2.0", "result": {"trades": rows[:n], "has_more": len(rows) > n}})

    def instruments(self, params):
        self.listed_asked += 1
        return 200, json.dumps({"result": [{"instrument_name": k, "creation_timestamp": v} for k, v in self.listed.items()]})


class Rig:
    """The adapter on its own: a real hub, the venue above, and the commands it sends, recorded."""

    def __init__(self, venue=None, *, start=START, gate=None):
        self.hub = live.RawHub()
        self.venue = venue or Venue()
        self.feed = deribit.OptionFeed(self.hub, start_ms=start)
        self.sent = []
        self.feed.send = lambda conn, text: self.sent.append((conn, json.loads(text))) or True
        self.gates = 0

        def gate_():
            self.gates += 1
            if gate is not None:
                gate(self.gates)
        self.fetch = self.feed.fetch_with(self.venue, self.venue.instruments, gate_, sleep=lambda s: None, now=lambda: 0.0)

    def connect(self, conn, at):
        self.feed.on_connection("connected", conn, None, at * NS)
        sub = [m for c, m in self.sent if c == conn and m["method"] == "public/subscribe"][-1]
        return sub["id"]

    def subscribed(self, conn, at, ok=True):
        sub = self.connect(conn, at)
        answer = {"jsonrpc": "2.0", "id": sub, "result": [deribit.CHANNEL]} if ok else {"jsonrpc": "2.0", "id": sub, "error": {"code": 13021, "message": "forbidden"}}
        self.feed.on_stream(json.dumps(answer), (at + 50) * NS, conn)

    def stream(self, conn, rows, at):
        self.feed.on_stream(json.dumps({"jsonrpc": "2.0", "method": "subscription", "params": {"channel": deribit.CHANNEL, "data": rows}}), at * NS, conn)

    def cycle(self, at_ms, answer_after_ms=1_000):
        """One pass of the poller: plan at `at_ms` (a whole second), fetch, and hand the answer over `answer_after_ms` later.
        Returns the answer's text, or None when nothing was asked."""
        self.feed.plan(at_ms // 1000)
        text = self.fetch()
        if text == "{}":
            return None
        self.feed.on_answer(text, (at_ms + answer_after_ms) * NS)
        return json.loads(text)

    def start(self, at_ms, conn=1):
        """Subscribe, read the instrument list and the start-up load."""
        self.subscribed(conn, at_ms - 2_000)
        assert self.cycle(at_ms)["purpose"] == "instruments"
        got = self.cycle(at_ms + 2_000)
        assert got["purpose"] == "start-up"
        return got

    def handed(self):
        """What reached the hub: (trade ids... as stamps, received_s) per batch."""
        return [(tuple(r[0] for r in e["rows"]), e["received_s"]) for e in self.hub.drain() if e["source"] == "option_trades"]


# --------------------------------------------------------------------------------------------- disabled controls
def test_the_adapter_is_disabled_and_refuses_before_anything_is_opened_attached_or_asked(monkeypatch):
    assert deribit.ENABLED is False
    assert sources.SOURCES["deribit"]["rights"].startswith("BLOCKED") and "www.deribit.com" in sources.BLOCKED_HOSTS
    assert "www.deribit.com" not in sources.STAGE_C_HOSTS

    class Nothing:
        def __getattr__(self, name):
            raise AssertionError(f"the pump was touched: {name}")
    asked = []
    with pytest.raises(deribit.AdapterDisabled, match="disabled"):
        deribit.attach(Nothing(), Nothing(), opener=None, ask=asked.append, ask_instruments=asked.append, gate=lambda: None, start_ms=START)
    with pytest.raises(deribit.AdapterDisabled):
        deribit.opener()
    assert asked == []
    # enabled by a change, but the host still blocked: still refused
    monkeypatch.setattr(deribit, "ENABLED", True)
    with pytest.raises(deribit.AdapterDisabled, match="BLOCKED"):
        deribit.attach(Nothing(), Nothing(), opener=None, ask=asked.append, ask_instruments=asked.append, gate=lambda: None, start_ms=START)
    # and there is no network opener at all
    monkeypatch.delitem(sources.BLOCKED_HOSTS, "www.deribit.com")
    with pytest.raises(deribit.AdapterDisabled, match="no network opener"):
        deribit.opener()
    assert issubclass(deribit.AdapterDisabled, guards.IsolationError)


def test_the_run_assembly_refuses_the_options_input_before_attaching_anything():
    from kalshi_trading.modes import series
    assert "options" in series.assemble.__code__.co_varnames

    class Run:
        hub = live.RawHub()
    with pytest.raises(deribit.AdapterDisabled):
        series.assemble(Run(), None, openers={}, fetchers={}, options=dict(opener=None, ask=None, ask_instruments=None, gate=lambda: None,
                                                                          start_ms=START))


def test_nothing_outside_the_adapter_and_its_tests_attaches_or_imports_it():
    import os
    import re
    root = os.path.dirname(os.path.dirname(deribit.__file__))
    pat = re.compile(r"^\s*(from\s+[\w.]*\s+import\s+[^\n]*\bderibit\b|import\s+[\w.]*\bderibit\b|from\s+[\w.]*\bderibit\b\s+import)", re.M)
    users = [os.path.relpath(os.path.join(d, f), root) for d, _, fs in os.walk(root) for f in fs
             if f.endswith(".py") and f != "deribit.py" and pat.search(open(os.path.join(d, f)).read())]
    assert users == [os.path.join("modes", "series.py")]                   # the run's assembly, which hands it `options`
    callers = [os.path.relpath(os.path.join(d, f), root) for d, _, fs in os.walk(root) for f in fs
               if f.endswith(".py") and re.search(r"assemble\([^)]*\boptions\s*=", open(os.path.join(d, f)).read(), re.S)]
    assert callers == []                                                    # and no caller hands it any
    src = open(deribit.__file__).read()
    assert not re.search(r"^\s*(import|from)\s+(socket|ssl|http|urllib|requests|asyncio|websockets)\b", src, re.M)
    assert "ENABLED = False" in src and not re.search(r"\bos\.environ\b|getenv\(|^import os|^from os", src, re.M)   # no setting turns it on


# --------------------------------------------------------------------------------------------- the lookback
def test_the_lookback_is_the_frozen_code_s_and_no_value_is_served_before_the_record_holds_a_full_day():
    assert (deribit.GRID_MS, deribit.MARGIN_MS, deribit.WINDOWS_MIN, deribit.AHEAD_MS) == (300_000, 60_000, (90, 360, 1440), 3_600_000)
    lb = deribit.lookback(G // 1000 + 299)                         # the last second served by grid time G
    assert lb["grid_ms"] == G and lb["first_ms"] == G - 24 * 60 * MIN + 1 and lb["last_ms"] == G - MIN
    assert deribit.first_grid(lb["first_ms"]) == G and deribit.first_grid(lb["first_ms"] + 1) == G + 5 * MIN
    # every second of a grid interval reads trades at least 60 s old, and at most 360 s old at the grid's last second
    lags = [deribit.lookback(s)["newest_trade_lag_ms"] for s in range(G // 1000, G // 1000 + 300)]
    assert min(lags) == 60_000 and max(lags) == 359_000
    trades = [trade(G - MIN, 1), trade(G - MIN + 1, 2), trade(G - 24 * 60 * MIN, 3), trade(G - 24 * 60 * MIN + 1, 4)]
    assert [t["trade_seq"] for t in deribit.available(trades, G)] == [1, 4]
    # the adapter refuses to serve a grid time whose widest window reaches before its record
    r = Rig(Venue(steady(G - 26 * 60 * MIN, G)), start=G - 24 * 60 * MIN + 2)
    r.start(G - 40_000)
    h = r.feed.health(G)
    assert not h.ok and "the first grid time it serves is" in h.reason and str(G + 5 * MIN) in h.reason


# --------------------------------------------------------------------------------------------- start-up
def test_start_up_subscribes_first_holds_what_the_stream_brings_and_hands_each_execution_over_once():
    v = Venue(steady(START, G - 2 * MIN))
    r = Rig(v)
    at = G - 90_000                                                # a minute and a half before G
    sub = r.connect(1, at - 3_000)
    assert [m["method"] for _, m in r.sent] == ["public/set_heartbeat", "public/subscribe"]
    assert r.sent[1][1]["params"] == {"channels": ["trades.option.BTC.100ms"]} and r.sent[0][1]["params"] == {"interval": deribit.HEARTBEAT_S}
    r.feed.plan(at // 1000 - 2)
    assert r.feed.want is None and v.asked == []                   # nothing is asked before the subscription is confirmed
    r.feed.on_stream(json.dumps({"jsonrpc": "2.0", "id": sub, "result": [deribit.CHANNEL]}), (at - 2_500) * NS, 1)
    # the stream brings, during the load, a trade the load also holds and two newer ones, stamped after the load's end
    old = v.trades[-1]
    r.stream(1, [dict(old)], at - 2_000)
    new1, new2 = trade(at - 1_500, 900), trade(at - 500, 901)
    v.add(new1, new2)
    r.stream(1, [new1], at - 1_400)
    assert r.cycle(at)["purpose"] == "instruments" and v.listed_asked == 1
    got = r.cycle(at + 1_000, answer_after_ms=1_500)               # the start-up load: [START, 30 s before it was asked]
    assert got["purpose"] == "start-up" and got["asked"] == [[START, at + 1_000 - deribit.SETTLE_MS]]
    assert old["timestamp"] <= at + 1_000 - deribit.SETTLE_MS < new1["timestamp"]
    batches = r.handed()
    assert len(batches) == 1 and len(batches[0][0]) == len(v.trades) - 2          # all but the two stamped after the load's end
    assert batches[0][1] == math.ceil((at + 2_500) / 1000)                        # the answer's receipt, not the stream's
    assert ("BTC", old["trade_id"]) in r.feed.record.handed and ("BTC", new1["trade_id"]) in r.feed.record.pending
    r.stream(1, [new2, dict(old)], at + 3_000)                     # and the stream repeats old: one execution, never handed again
    assert r.feed.record.counts["repeated copies (stream)"] == 1 and r.feed.bootstrapped
    # the next read holds new1 and new2: each handed over once, in one batch
    r.cycle(G - 30_000)
    assert [b[0] for b in r.handed()] == [(new1["timestamp"], new2["timestamp"])]
    assert r.feed.record.handed >= {("BTC", old["trade_id"]), ("BTC", new1["trade_id"]), ("BTC", new2["trade_id"])}
    assert r.feed.health(G).ok


def test_a_start_up_that_fails_part_way_resumes_from_the_record_s_edge_and_is_not_complete_until_it_reaches_its_end():
    v = Venue(steady(START, G - 2 * MIN), script=[None] * 5 + [(503, "{}")])
    r = Rig(v)
    r.subscribed(1, G - 60_000)
    r.cycle(G - 58_000)
    got = r.cycle(G - 56_000)
    assert got["failed"] and not r.feed.bootstrapped and "start-up load from the history is not complete" in r.feed.health(G).reason
    edge = r.feed.record.edge()
    assert edge is not None and START < edge < G - 2 * MIN
    r.cycle(G - 50_000)                                            # within the wait after a failure: nothing is asked
    assert len(v.asked) == 6
    got = r.cycle(G - 56_000 + 1_000 + deribit.REREAD_AFTER_MS)
    assert got["purpose"] == "start-up" and got["asked"][0][0] == edge + 1 and r.feed.bootstrapped


# --------------------------------------------------------------------------------------------- each grid time
def test_the_value_at_g_holds_every_trade_to_g_minus_60_s_and_none_after_and_all_of_it_is_received_by_g():
    v = Venue(steady(START, G - 10 * MIN))
    r = Rig(v)
    r.start(G - 8 * MIN)
    assert r.cycle(G - 5 * MIN - 30_000)["asked"][-1][1] == G - 6 * MIN       # the grid time before G: its read, 30 s ahead
    r.handed()
    at, after = trade(G - MIN, 500), trade(G - MIN + 1, 501)       # stamped exactly at the cut-off, and one millisecond after it
    v.add(at, after)
    r.stream(1, [at, after], G - MIN + 300)
    assert r.cycle(G - 35_000) is None                             # 35 s before G: the lead has not begun, nothing is due
    got = r.cycle(G - 30_000, answer_after_ms=800)                 # 30 s before G: the history to G - 60 s
    assert got["asked"][-1][1] == G - MIN
    batch = r.handed()
    assert [b[0] for b in batch] == [(at["timestamp"],)] and batch[0][1] <= G // 1000
    assert r.feed.health(G).ok and r.feed.health(G + 5 * MIN - 1).ok
    assert not r.feed.health(G + 5 * MIN).ok                       # the next grid time needs the next read
    # the trade a millisecond after the cut-off reaches the rule only with the next read, before G + 5 min
    r.cycle(G + 5 * MIN - 30_000)
    assert [b[0] for b in r.handed()] == [(after["timestamp"],)]


def test_an_answer_after_g_blocks_the_seconds_before_it_and_no_second_is_decided_again():
    v = Venue(steady(START, G - 10 * MIN))
    r = Rig(v)
    r.start(G - 8 * MIN)
    r.handed()
    v.add(trade(G - 2 * MIN, 600))
    r.feed.plan((G - 30_000) // 1000)
    text = r.fetch()
    for t in (G, G + 1_000, G + 2_000):                            # the answer has not come: blocked, not decided on less
        h = r.feed.health(t)
        assert not h.ok and "confirmed only to" in h.reason
    r.feed.on_answer(text, (G + 2_500) * NS)
    (rows, received_s), = r.handed()
    assert received_s == G // 1000 + 3                             # received after G: no second before it can read the trade
    assert r.feed.health(G + 3_000).ok


def test_a_screen_trade_published_late_blocks_until_held_and_reaches_only_later_seconds():
    v = Venue(steady(START, G - 10 * MIN))
    r = Rig(v)
    r.start(G - 8 * MIN)
    r.cycle(G - 30_000)
    r.handed()
    late = trade(G - 3 * MIN, 700)                                 # stamped before the confirmed edge, published after G
    r.stream(1, [late], G + 20_000)
    h = r.feed.health(G + 20_100)
    assert not h.ok and "already confirmed" in h.reason
    v.add(late)
    got = r.cycle(G + 23_000)                                      # the record's doubt is read again at once (its stamp has long settled)
    assert [late["timestamp"]] * 2 in got["asked"] or any(a <= late["timestamp"] <= b for a, b in got["asked"])
    (rows, received_s), = r.handed()
    assert rows == (late["timestamp"],) and received_s > G // 1000 + 20
    assert r.feed.record.counts["screen trades added after their window was confirmed (late)"] == 1 and r.feed.health(G + 25_000).ok


def test_a_block_trade_published_hours_late_with_an_old_sequence_changes_nothing_and_is_not_a_fault():
    v = Venue(steady(START, G - 10 * MIN))
    r = Rig(v)
    r.start(G - 8 * MIN)
    r.cycle(G - 30_000)
    r.handed()
    rfq = trade(G - 4 * 60 * MIN + 7, 800, seq=3, strike=100000, block_rfq_id=77)
    r.stream(1, [rfq], G + 10_000)
    assert r.feed.health(G + 10_100).ok and r.feed.record.counts["block trades published after their window was confirmed"] == 1
    assert orec.invalid(rfq) is None and sources.deribit_trade_row(rfq)[9] == 77   # an integer Block RFQ id, as research stored it


# --------------------------------------------------------------------------------------------- reconnection
def test_a_reconnection_alone_is_never_enough_what_the_stream_may_have_missed_is_read_again():
    v = Venue(steady(START, G - 10 * MIN))
    r = Rig(v)
    r.start(G - 8 * MIN)
    r.cycle(G - 30_000)
    assert r.feed.health(G + 10_000).ok
    r.feed.on_connection("closed", 1, "reset", (G + 20_000) * NS)
    assert "not subscribed" in r.feed.health(G + 20_100).reason
    r.subscribed(2, G + 25_000)                                    # connection 2: subscribed again
    h = r.feed.health(G + 26_000)
    assert not h.ok and "a reconnection is not enough" in h.reason and str(G + 20_000 - deribit.STREAM_LAG_MS) in h.reason
    asked = v.asked[:]
    assert r.cycle(G + 25_050 + deribit.SETTLE_MS - 1_050) is None    # not before the gap's end has settled
    got = r.cycle(G + 25_050 + deribit.SETTLE_MS + 950)
    assert got["asked"] == [[G + 20_000 - deribit.STREAM_LAG_MS, G + 25_050]] and v.asked[len(asked):] == [tuple(got["asked"][0])]
    assert r.feed.health(G + 60_000).ok
    # an answer received BEFORE the new subscription covers nothing of the gap
    r.feed.on_connection("closed", 2, "reset", (G + 60_000) * NS)
    r.subscribed(3, G + 70_000)
    gap = r.feed._open_gaps()
    assert gap and gap[0][1] == G + 70_050


def test_an_unreadable_stream_message_puts_the_last_minute_in_doubt_until_it_is_read_again():
    v = Venue(steady(START, G - 10 * MIN))
    r = Rig(v)
    r.start(G - 8 * MIN)
    r.cycle(G - 30_000)
    r.feed.on_stream("{not json", (G + 5_000) * NS, 1)
    assert "may have been missed" in r.feed.health(G + 5_100).reason
    got = r.cycle(G + 5_000 + deribit.SETTLE_MS)
    assert [G + 5_000 - deribit.STREAM_LAG_MS, G + 5_000] in got["asked"] and r.feed.health(G + 6_500 + deribit.SETTLE_MS).ok


def test_the_heartbeat_is_answered_and_a_refused_subscription_blocks():
    r = Rig()
    r.subscribed(1, G)
    r.feed.on_stream(json.dumps({"jsonrpc": "2.0", "method": "heartbeat", "params": {"type": "test_request"}}), (G + 10) * NS, 1)
    assert r.sent[-1] == (1, {"jsonrpc": "2.0", "id": r.sent[-1][1]["id"], "method": "public/test", "params": {}})
    r.feed.on_stream(json.dumps({"jsonrpc": "2.0", "method": "heartbeat", "params": {"type": "heartbeat"}}), (G + 20) * NS, 1)
    assert r.feed.counts["heartbeats answered"] == 1
    r = Rig()
    r.subscribed(1, G, ok=False)
    h = r.feed.health(G + 100)
    assert not h.ok and "did not subscribe trades.option.BTC.100ms" in h.reason and "13021" in h.reason


# --------------------------------------------------------------------------------------------- the history
def test_http_200_with_no_rows_is_never_coverage_of_an_empty_market():
    r = Rig(Venue())
    r.start(G - 8 * MIN)
    r.cycle(G - 30_000)
    h = r.feed.health(G)
    assert not h.ok and "hold no trade" in h.reason and "never as an empty market" in h.reason


def test_a_restriction_is_a_fault_at_once_and_is_asked_again_only_after_a_growing_wait():
    v = Venue(steady(START, G - 10 * MIN))
    r = Rig(v)
    r.start(G - 8 * MIN)
    v.script = [(403, json.dumps({"error": {"code": 13021, "message": "forbidden"}}))]
    got = r.cycle(G - 30_000)
    assert got["failed"] and "HTTP 403 (error 13021: forbidden)" in got["failed"][0][2]
    assert "failed (HTTP 403" in r.feed.health(G - 28_000).reason
    n = len(v.asked)
    assert r.cycle(G - 28_000 + deribit.REREAD_AFTER_MS - 2_000) is None and len(v.asked) == n
    v.script = [(403, "{}")]
    r.cycle(G - 28_000 + deribit.REREAD_AFTER_MS)
    assert r.feed.retry_ms - (G - 28_000 + deribit.REREAD_AFTER_MS + 1_000) == 2 * deribit.REREAD_AFTER_MS      # doubling
    r.cycle(r.feed.retry_ms)
    assert r.feed.health(G + 10_000).ok                            # a clean read covering the failed window resolves it


def test_a_429_ends_the_history_poller_and_any_other_transport_failure_fails_the_window():
    v = Venue(steady(START, G - 10 * MIN))
    r = Rig(v)
    r.start(G - 8 * MIN)
    v.script = [(429, "{}")]
    r.feed.plan((G - 30_000) // 1000)
    with pytest.raises(RateLimited):
        r.fetch()
    v2 = Venue(steady(START, G - 10 * MIN))
    r2 = Rig(v2)
    r2.start(G - 8 * MIN)
    v2.script = [TimeoutError("read")]
    got = r2.cycle(G - 30_000)
    assert "the request failed (TimeoutError)" in got["failed"][0][2] and not r2.feed.health(G).ok


def test_the_gate_runs_before_every_request_and_a_refusal_stops_the_read_at_once():
    def gate(n):
        if n == 4:
            raise guards.NotReleased("the release was withdrawn")
    v = Venue(steady(START, G - 10 * MIN))
    r = Rig(v, gate=gate)
    r.subscribed(1, G - 60_000)
    r.cycle(G - 58_000)                                            # gate 1: the instrument list
    r.feed.plan((G - 56_000) // 1000)
    with pytest.raises(guards.NotReleased):
        r.fetch()
    assert r.gates == 4 and len(v.asked) == 2                      # two requests made, the third refused before it went


def test_no_window_that_touches_the_protected_window_is_ever_asked():
    v = Venue()
    h = deribit.History(v, lambda: None, sleep=lambda s: None, now=lambda: 0.0)
    for a, b in ((guards.PROTECTED_START_MS - 10, guards.PROTECTED_START_MS), (guards.PROTECTED_END_MS - 1, guards.PROTECTED_END_MS + 5),
                 (guards.PROTECTED_START_MS - 10 * MIN, guards.PROTECTED_END_MS + 10 * MIN)):
        with pytest.raises(guards.IsolationError):
            h.read(a, b, {"answers": [], "failed": []})
    assert v.asked == []
    # a record started before the window: its start-up load would touch it, so nothing is asked and the poller ends
    early = int(datetime(2026, 11, 20, tzinfo=timezone.utc).timestamp()) * 1000
    r = Rig(v, start=early)
    r.subscribed(1, G)
    r.cycle(G + 2_000)
    r.feed.plan((G + 4_000) // 1000)
    with pytest.raises(guards.IsolationError):
        r.fetch()
    assert v.asked == []


def test_a_planned_read_is_asked_once_however_often_the_poller_wakes_and_windows_are_bounded():
    v = Venue(steady(START, G - 10 * MIN, every=2 * MIN))
    r = Rig(v)
    r.subscribed(1, G - 60_000)
    r.cycle(G - 58_000)
    r.feed.plan((G - 56_000) // 1000)
    text = r.fetch()
    assert r.fetch() == "{}" and r.fetch() == "{}"                 # the same planned read is not asked again
    n = len(v.asked)
    assert all(b - a + 1 <= deribit.MAX_WINDOW_MS for a, b in v.asked) and n >= 24
    r.feed.on_answer(text, (G - 50_000) * NS)
    assert r.feed.want is None and r.feed.bootstrapped
    # a read that would need more than its bound of requests fails, it is not cut short silently
    h = deribit.History(Venue([trade(G - MIN + i % 7, i) for i in range(3_000)]), lambda: None, sleep=lambda s: None, now=lambda: 0.0,
                        max_requests=3)
    out = {"answers": [], "failed": []}
    h.read(G - 2 * MIN, G, out)
    assert out["failed"] and "more than 3 requests" in out["failed"][0][2] and h.requests == 3


def test_request_starts_are_a_quarter_second_apart():
    t, slept = [0.0], []

    def sleep(s):
        slept.append(round(s, 6))
        t[0] += s
    h = deribit.History(Venue(steady(G - 3 * 60 * MIN, G)), lambda: None, sleep=sleep, now=lambda: t[0])
    out = {"answers": [], "failed": []}
    h.read(G - 3 * 60 * MIN, G, out)
    assert slept == [0.25] * (h.requests - 1) and len(out["answers"]) == h.requests


# --------------------------------------------------------------------------------------------- expiries
def test_an_expiry_older_than_the_record_and_never_seen_in_it_blocks_and_a_new_one_does_not():
    e = {name: int(sources.deribit_trade_row({"instrument_name": f"BTC-{name}-90000-C", "timestamp": 0})[7])
         for name in ("05FEB27", "12FEB27", "26FEB27", "26MAR27")}
    held = [trade(G - 30 * MIN, 1, exp="12FEB27"), trade(G - 20 * MIN, 2, exp="26MAR27")]
    # 05FEB27 was listed before the record began, has no trade in it, and is nearer than the record's second pick
    listed = {e["05FEB27"]: START - 1, e["12FEB27"]: START - 1, e["26MAR27"]: START - 1}
    assert deribit.expiry_gap(G, listed, held, START) == [e["05FEB27"]]
    # listed only after the record began: it cannot have traded before it, and the record settles it
    assert deribit.expiry_gap(G, {**listed, e["05FEB27"]: START + 1}, held, START) == []
    # beyond the record's second pick: it cannot change the two the rule reads
    held2 = held + [trade(G - 10 * MIN, 3, exp="26FEB27")]
    assert deribit.expiry_gap(G, {**listed, e["26MAR27"]: START - 1}, held2, START) == [e["05FEB27"]]
    assert deribit.expiry_gap(G, {e["26MAR27"]: START - 1, e["12FEB27"]: START - 1, e["26FEB27"]: START - 1}, held2[:1] + held2[2:], START) == []
    # a block trade, or a trade stamped after g - 60 s, does not show the frozen code an expiry
    assert deribit.expiry_gap(G, {e["12FEB27"]: START - 1}, [trade(G - 30 * MIN, 1, exp="12FEB27", block_trade_id="B-1")], START) == [e["12FEB27"]]
    assert deribit.expiry_gap(G, {e["12FEB27"]: START - 1}, [trade(G - MIN + 1, 1, exp="12FEB27")], START) == [e["12FEB27"]]
    # through the adapter: its health names the expiry, and the instrument list is a check, never an input
    v = Venue(steady(START, G - 10 * MIN), listed={f"BTC-{NEAR}-90000-C": START - 5, "BTC-05FEB27-90000-C": START - 5})
    r = Rig(v)
    r.start(G - 8 * MIN)
    r.cycle(G - 30_000)
    h = r.feed.health(G)
    assert not h.ok and f"expiry {e['05FEB27']} was listed before the record began" in h.reason
    assert all(rows for rows, _ in r.handed())                     # the trades still went over; the list added none


def test_an_instrument_list_that_cannot_be_read_blocks_and_is_asked_again():
    v = Venue(steady(START, G - 10 * MIN))
    r = Rig(v)
    r.subscribed(1, G - 60_000)
    v.instruments = lambda params: (200, json.dumps({"result": [{"instrument_name": "BTC-26FEB27-90000-C"}]}))   # no creation stamp
    r.fetch = r.feed.fetch_with(v, v.instruments, lambda: None, sleep=lambda s: None, now=lambda: 0.0)
    got = r.cycle(G - 58_000)
    assert got["failed"] and "instrument list" in got["failed"][0][2]
    assert "instrument list has not been read" in r.feed.health(G).reason


# --------------------------------------------------------------------------------------------- what reaches the rule
def test_only_the_ten_columns_reach_the_rule_unaltered_and_no_quote_mark_or_vendor_volatility_is_read():
    v = Venue(steady(START, G - 10 * MIN))
    x = trade(G - 9 * MIN, 950, iv=61.25, index_price=97100.5, mark_price=0.06, mark_iv=58.0, block_trade_id="B-7", block_rfq_id=12)
    v.add(x)
    r = Rig(v)
    r.start(G - 8 * MIN)
    rows = [row for e in r.hub.drain() for row in e["rows"]]
    got = [row for row in rows if row[0] == x["timestamp"]]
    assert got == [[x["timestamp"], 61.25, 97100.5, 0.1, 90000.0, True, "buy", got[0][7], "B-7", 12]]
    assert len(got[0]) == 10 and 58.0 not in got[0] and 0.06 not in got[0]
    src = open(deribit.__file__).read()
    assert "mark_iv" not in src.split('"""', 2)[2] and "mark_price" not in src.split('"""', 2)[2]


def test_a_fault_blocks_every_signal_through_the_hub_and_the_realized_value_is_never_put_in_its_place():
    v = Venue(steady(START, G - 10 * MIN))
    r = Rig(v)
    r.start(G - 8 * MIN)
    r.cycle(G - 30_000)
    x = v.trades[-1]
    r.stream(1, [dict(x, iv=99.0)], G + 1_000)                     # a copy that differs from the record
    h = r.feed.health(G + 1_100)
    assert not h.ok and "realized-variance value is never used in its place" in h.reason
    assert r.feed.health in r.hub.checks


def test_missing_fits_are_the_frozen_rule_s_own_case_and_an_incomplete_record_is_not():
    # a complete record with too few trades of the nearest expiry: healthy (the frozen rule's own branch decides,
    # reported in every row); a record that is not complete: blocked
    sparse = steady(START, G - 10 * MIN, every=40 * MIN)
    for i, tr in enumerate(sparse):
        tr["instrument_name"] = f"BTC-{FAR}-90000-C"
    near = [trade(G - 50 * MIN + i * MIN, 2_000 + i) for i in range(3)]      # three trades of the nearest expiry: fewer than 8
    r = Rig(Venue(sparse + near))
    r.start(G - 8 * MIN)
    r.cycle(G - 30_000)
    assert r.feed.health(G).ok
    r2 = Rig(Venue(sparse + near))
    r2.start(G - 8 * MIN)                                          # no read for G: the record stops short of G - 60 s
    assert r2.feed.record.edge() < G - MIN and not r2.feed.health(G).ok


# --------------------------------------------------------------------------------------------- on a pump
def test_attached_to_a_pump_its_stream_goes_to_the_adapter_alone_and_its_history_through_the_poller(monkeypatch):
    monkeypatch.setattr(deribit, "ENABLED", True)
    monkeypatch.delitem(sources.BLOCKED_HOSTS, "www.deribit.com")

    class Clock:
        t = (G - 60_000) * NS

        def now_ns(self):
            return self.t

        def wall_ns(self):
            return self.t

        def stepped_ms(self):
            return 0

    class Run:
        def __init__(self):
            self.hub, self.raw, self.ticks = live.RawHub(), [], []

        def on_raw(self, stream, raw, recv_ns, *, conn=None, wall_ns=None):
            self.raw.append(stream)

        def tick(self, now_ms):
            self.ticks.append(now_ms)
    run, clock = Run(), Clock()
    p = pump.Pump(run, clock)
    v = Venue(steady(START, G - 2 * MIN))
    feed = deribit.attach(p, run.hub, opener=None, ask=v, ask_instruments=v.instruments, gate=lambda: None, start_ms=START,
                          sleep=lambda s: None, now=lambda: 0.0)
    assert p.routes["deribit"][0] is None and p.routes["deribit"][1] == feed.on_stream and p.routes["deribit_history"][1] == feed.on_answer
    assert feed.plan in p.before_tick and feed.health in run.hub.checks
    src = p.sources["deribit"]
    assert src.stale_ns is None and src.app_ping is None and src.reconnect_marker is None   # its silence is not staleness; the history is
    src._live, src.gen = True, 1                                   # as if its thread had connected

    def put(name, stamp_ms, kind, payload=None, gen=1):
        s = p.sources[name]
        s._count += 1
        p.inbox.put((stamp_ms * NS, s.index, s._count, kind, name, gen, payload, stamp_ms * NS))

    def run_to(ms):
        clock.t = ms * NS
        p.round()
    run_to(G - 59_000)
    put("deribit", G - 58_500, "connected")
    run_to(G - 57_000)
    sent = []
    while not src._out.empty():
        sent.append(json.loads(src._out.get_nowait()[1]))
    assert [m["method"] for m in sent] == ["public/set_heartbeat", "public/subscribe"]
    put("deribit", G - 56_800, "raw", json.dumps({"jsonrpc": "2.0", "id": sent[1]["id"], "result": [deribit.CHANNEL]}))
    hist = p.sources["deribit_history"]
    for ms in range(G - 56_000, G + 3_000, 1_000):
        run_to(ms)
        text = hist.fetch()
        if text != "{}":
            put("deribit_history", ms + 400, "raw", text)
    assert run.raw == []                                           # nothing of Deribit went to the frozen passes' streams
    assert feed.bootstrapped and feed.health(G + 2_000).ok
    rows = [e for e in run.hub.queue if e["source"] == "option_trades"]
    assert sum(len(e["rows"]) for e in rows) == len(v.trades) and all(e["received_s"] <= G // 1000 for e in rows)


# --------------------------------------------------------------------------------------------- the Ohio check (not run)
@pytest.mark.parametrize("obs,state", [
    ({"connected": False}, "unreachable"),
    ({"connected": True, "history": [(403, "{}")]}, "restricted"),
    ({"connected": True, "history": [(400, json.dumps({"error": {"code": 11050, "message": "not available in your country"}}))]}, "restricted"),
    ({"connected": True, "history": [(200, json.dumps({"result": {"trades": [], "has_more": False}}))], "subscribed": False}, "restricted"),
    ({"connected": True, "history": [(400, json.dumps({"error": {"code": -32602, "message": "Invalid params"}}))]}, "reachable"),
    ({"connected": True, "history": [(200, "<html>")]}, "reachable"),
    ({"connected": True, "history": [(200, json.dumps({"result": {"trades": [], "has_more": False}}))]}, "empty"),
    ({"connected": True, "history": [(200, json.dumps({"result": {"trades": [trade(G, 1)], "has_more": False}}))], "covered": False}, "incomplete"),
    ({"connected": True, "history": [(200, json.dumps({"result": {"trades": [trade(G, 1)], "has_more": False}}))], "covered": True,
      "record_faults": ["two different copies"], "lags_ms": [200]}, "incomplete"),
    ({"connected": True, "history": [(200, json.dumps({"result": {"trades": [trade(G, 1)], "has_more": False}}))], "covered": True,
      "lags_ms": [200, 61_000]}, "incomplete"),
    ({"connected": True, "history": [(200, json.dumps({"result": {"trades": [trade(G, 1)], "has_more": False}}))], "covered": True,
      "lags_ms": []}, "incomplete"),
    ({"connected": True, "history": [(200, json.dumps({"result": {"trades": [trade(G, 1)], "has_more": False}}))], "covered": True,
      "subscribed": True, "lags_ms": [150, 900]}, "usable"),
])
def test_the_ohio_check_s_verdict_is_exactly_one_state(obs, state):
    got, why = deribit.ohio_verdict(obs)
    assert got == state and got in deribit.OHIO_STATES and why
    if state == "empty":
        assert "nothing about coverage or permission" in why
    if state == "usable":
        assert "not a permission" in why
