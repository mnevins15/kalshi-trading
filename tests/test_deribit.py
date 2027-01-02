"""The DISABLED Deribit adapter (`strategy_a/deribit.py`), on fake connections and a fake history only. No test here
opens a connection (conftest forbids every socket) and every trade is made up, stamped in 2027 (one test's from
30 December 2026 on, after the protected window, to show a read-back stopping at its end).
"""
import json
import math
from datetime import datetime, timezone

import pytest

from kalshi_trading import guards, permissions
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


def test_the_run_assembly_refuses_the_options_input_before_attaching_anything(monkeypatch):
    from kalshi_trading.modes import series
    assert "options" in series.assemble.__code__.co_varnames
    monkeypatch.setattr(pump.Pump, "_add", lambda *a, **kw: pytest.fail("a source was attached"))

    class Run:
        hub, after = live.RawHub(), []
        clock = staticmethod(lambda: START)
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
    # the run's assembly, which hands it `options`, and the options diagnostic, which takes its route from that same
    # module's check and inputs (test_options_diagnostic.py) and never touches the lock
    assert sorted(users) == [os.path.join("modes", "options_diagnostic.py"), os.path.join("modes", "series.py")]
    callers = [os.path.relpath(os.path.join(d, f), root) for d, _, fs in os.walk(root) for f in fs
               if f.endswith(".py") and re.search(r"assemble\([^)]*\boptions\s*=", open(os.path.join(d, f)).read(), re.S)]
    assert callers == [os.path.join("modes", "series.py")]                 # one caller: the live run (Prompt 22), ...
    ser = open(os.path.join(root, "modes", "series.py")).read()
    assert ser.count("options=options") == 1 and ser.count("options_inputs(control_path, check=check") == 1      # ... with what `options_inputs` built,
    body = ser[ser.index("def options_inputs("):ser.index("def live_run(")]
    assert body.index("deribit.refuse_unless_enabled()") < body.index("def gate():")                 # refused before anything is built
    assert body.count("gate()") >= 3 and "live.gates_open(control_path, check, permits)" in body     # and at every connection and request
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


def test_a_start_up_load_that_holds_a_block_rfq_trade_with_its_documented_publication_time_completes():
    """The venue documents `block_delayed` as the time, in milliseconds, at which a Block RFQ trade is published. While
    the record took only true or false, one such trade in the day before made the load's answer not clean at every
    attempt: the start-up could never complete."""
    stamp = G - 9 * 60 * MIN + 3
    rfq = trade(stamp, 800, seq=3, strike=100000, block_rfq_id=77, block_trade_id="154", block_delayed=stamp + 8 * 60 * MIN)
    r = Rig(Venue(steady(START, G - 10 * MIN) + [rfq]))
    r.start(G - 8 * MIN)
    c = r.feed.record.counts
    assert r.feed.bootstrapped and "history answers not clean" not in c and r.feed.record.open_faults() == []
    r.cycle(G - 30_000)
    assert r.feed.health(G).ok
    row, = [x for e in r.hub.drain() if e["source"] == "option_trades" for x in e["rows"] if x[0] == stamp]
    assert row[8:] == ["154", 77] and deribit.usable_screen(rfq) is None       # handed over with its ids: the frozen screen leaves it out
    # one published while the stream is up: its original stamp and number, hours late; counted, and nothing else changes
    later = trade(G - 8 * 60 * MIN + 40_000, 801, seq=4, strike=100000, block_rfq_id=78, block_delayed=G + 40_000)
    r.stream(1, [later], G + 40_200)
    assert r.feed.counts["block trades published late (stream)"] == 1 and r.feed.health(G + 41_000).ok
    assert r.feed.counts["screen trades later than the stream-lag check"] == 0 and r.feed.recovery_lag_ms() == deribit.STREAM_LAG_MS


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
    assert [m["method"] for _c, m in r.sent[:2]] == ["public/set_heartbeat", "public/subscribe"]
    assert r.sent[0][1]["params"] == {"interval": deribit.HEARTBEAT_S} == {"interval": 30}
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
    assert got["failed"] and got["failed"][0][2] == "HTTP 403 (error 13021)"                 # the code alone, never the venue's text
    assert "failed (HTTP 403" in r.feed.health(G - 28_000).reason
    n = len(v.asked)
    assert r.cycle(G - 28_000 + deribit.REREAD_AFTER_MS - 2_000) is None and len(v.asked) == n
    v.script = [(403, "{}")]
    r.cycle(G - 28_000 + deribit.REREAD_AFTER_MS)
    assert r.feed.retry_ms - (G - 28_000 + deribit.REREAD_AFTER_MS + 1_000) == 2 * deribit.REREAD_AFTER_MS      # doubling
    r.cycle(r.feed.retry_ms)
    assert r.feed.health(G + 10_000).ok                            # a clean read covering the failed window resolves it


def polled(r, v, lo, hi, every=1_000):
    """The poller woken every second of [lo, hi): when it asked (seconds from `lo`)."""
    out = []
    for at in range(lo, hi, every):
        n = len(v.asked)
        r.cycle(at, answer_after_ms=500)
        out += [(at - lo) // 1000] * (len(v.asked) > n)
    return out


def waits_over(feed) -> int:
    """The first whole second (ms) at which no window that was read and left open waits any more."""
    return (max(until for _n, until in feed.holds.values()) // 1000 + 1) * 1000


def test_a_start_up_answer_that_is_not_clean_is_asked_again_only_after_the_growing_wait():
    """One unreadable row in the first hour: the same 24 hours (25 requests) asked again at once, round after round,
    would spend the warm-up's 600 requests in two and a half minutes and change nothing."""
    rows = steady(START, G)
    v = Venue([{**t, "iv": 0.525} if i == 1 else t for i, t in enumerate(rows)])        # a fraction among percents
    r = Rig(v)
    r.subscribed(1, G - 30_000)
    assert polled(r, v, G - 28_000, G - 28_000 + 10 * MIN) == [1, 17, 48, 109, 230, 471]                # 15, 30, 60, 120, 240 s apart
    assert r.feed.bootstrapped is False and not r.feed.health(G).ok and len(v.asked) == 6 * 25 and r.feed.spent is None
    assert r.feed.warmup["reads asked again after a failure"] == 5
    v.trades[1]["iv"] = 52.5                                                         # answered cleanly at last: the wait is over at once
    assert r.cycle(waits_over(r.feed))["purpose"] == "start-up" and r.feed.bootstrapped is True and r.feed.failures == 0 and r.feed.holds == {}


def test_a_screen_trade_the_history_never_shows_is_asked_for_again_only_after_the_growing_wait():
    v = Venue(steady(START, G + 20 * MIN))
    r = Rig(v)
    r.start(G - 28_000)
    r.cycle(G - 27_000)
    lost = trade(G + 3_000, 9_000)
    r.stream(1, [lost], G + 3_100)                                                   # on the stream, and never in the history
    first = G + 270_000                                                              # the grid read of G + 5 min covers its stamp
    assert polled(r, v, G + 5_000, first) == []
    assert polled(r, v, first, first + 8 * MIN) == [0, 16, 47, 108, 229, 300, 470]  # and at 300 the next grid time's own read, in time
    assert not r.feed.health(first + 8 * MIN).ok and "does not hold" in r.feed.health(first + 8 * MIN).reason
    v.add(lost)                                                                      # published at last
    assert r.cycle(waits_over(r.feed)) is not None and r.feed.failures == 0 and r.feed.record.open_faults() == []


def test_one_open_trade_holds_up_neither_the_next_grid_times_nor_a_recovery_after_a_reconnection():
    """Only what was read and is still open waits. A wait for everything let one trade that the history does not show keep the
    regular five-minute read, and with it every later trade, out of the record for up to five minutes."""
    v = Venue(steady(START, G + 40 * MIN))
    r = Rig(v)
    r.start(G - 28_000)
    r.cycle(G - 27_000)
    lost = trade(G + 3_000, 9_000)
    r.stream(1, [lost], G + 3_100)
    late = []                                                                        # grid times whose trades were not all in hand at g
    at = G + 5_000
    for k in range(1, 6):
        g = G + k * deribit.GRID_MS
        while at < g:
            r.cycle(at, answer_after_ms=500)
            at += 1_000
        late += [k] * (r.feed.record.edge() < g - deribit.MARGIN_MS)
    assert late == [] and [f.trade for f in r.feed.record.open_faults()] == [("BTC", lost["trade_id"])]
    ends = at                                                                        # the connection is lost while the trade still waits
    assert all(until > ends + 40_000 for _n, until in r.feed.holds.values())
    r.feed.on_connection("closed", 1, None, ends * NS)
    r.subscribed(2, ends + 1_000)
    (lo, hi, _n), = r.feed._open_gaps()
    asked = [i for i in range(60) if (r.cycle(ends + 2_000 + i * 1_000, answer_after_ms=500) or {}).get("asked") == [[lo, hi]]]
    assert asked == [30] and r.feed._open_gaps() == [] and len(r.feed.record.open_faults()) == 1      # asked once, when it was due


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


@pytest.mark.parametrize("status", [200, 400, 429, 503])
@pytest.mark.parametrize("code, message", [(10028, "too_many_requests"), (10066, "too_many_concurrent_requests")])
def test_the_venue_s_own_rate_limit_codes_end_the_poller_under_any_http_status(status, code, message):
    """The venue documents a rate limit as an error code, and no page read says which HTTP status carries it. Only HTTP
    429 was recognized before: an answer with the code under another status was asked again 15 seconds later."""
    answer = (status, json.dumps({"jsonrpc": "2.0", "error": {"code": code, "message": message}}))
    v = Venue(steady(START, G - 10 * MIN))
    r = Rig(v)
    r.start(G - 8 * MIN)
    n, v.script = len(v.asked), [answer]
    r.feed.plan((G - 30_000) // 1000)
    with pytest.raises(RateLimited, match=rf"HTTP {status} \(error {code}\)"):
        r.fetch()
    assert len(v.asked) == n + 1 and r.fetch() == "{}"                         # asked once; the pump ends a poller on this error
    r = Rig(Venue())                                                           # the instrument list, the same way
    r.venue.instruments = lambda params: answer
    r.fetch = r.feed.fetch_with(r.venue, r.venue.instruments, lambda: None, sleep=lambda s: None, now=lambda: 0.0)
    r.subscribed(1, G - 60_000)
    r.feed.plan((G - 58_000) // 1000)
    with pytest.raises(RateLimited):
        r.fetch()
    # the Ohio check's old verdict, which this does not change: a 200 answer that cannot be read
    if status == 200:
        assert deribit.ohio_verdict({"connected": True, "history": [answer]})[0] == "reachable"


def test_an_error_under_http_200_is_named_by_its_code_and_asked_again_later():
    v = Venue(steady(START, G - 10 * MIN))
    r = Rig(v)
    r.start(G - 8 * MIN)
    v.script = [(200, json.dumps({"jsonrpc": "2.0", "error": {"code": 10040, "message": "retry"}}))]
    got = r.cycle(G - 30_000)
    assert got["failed"][0][2] == "HTTP 200 (error 10040)" and not r.feed.health(G).ok
    assert r.feed.report()["failed_reads"] == {"HTTP 200 (error 10040)": 1}
    v.script = [(403, json.dumps({"error": {"code": 13021, "message": "forbidden"}}))]
    r.cycle(r.feed.retry_ms)
    assert r.feed.report()["failed_reads"] == {"HTTP 200 (error 10040)": 1, "HTTP 403": 1}
    for body, why in (("null", "without a list of trades"), ("<html>", "not JSON"), ('{"result": {"trades": []}}', "without a list of trades")):
        with pytest.raises(ValueError, match=why):
            deribit._page(200, body)


EMPTY = {"trades": [], "has_more": False}


@pytest.mark.parametrize("error", [{"code": "10028", "message": "x"}, {"code": " 10066 "}, {"code": 10028.0}, {"message": "too_many_requests"},
                                   {"code": 1, "message": "Too many concurrent requests"}, "too_many_requests", "10028", 10066])
@pytest.mark.parametrize("status", [200, 400])
def test_a_rate_limit_told_in_another_form_is_one_all_the_same(error, status):
    with pytest.raises(RateLimited):
        deribit._page(status, json.dumps({"error": error, "result": EMPTY}))
    with pytest.raises(RateLimited):
        deribit.listed_expiries(status, json.dumps({"error": error, "result": []}))


@pytest.mark.parametrize("error, why", [("busy", "an error without a number"), ({}, "an error without a number"), (False, "an error without a number"),
                                        (0, "error 0"), ({"code": 13009, "message": "x"}, "error 13009"), ({"code": "13009"}, "error 13009"),
                                        ({"code": 10 ** 30}, "an error without a number"), ({"code": "13009; x"}, "an error without a number"),
                                        ({"code": float("inf")}, "an error without a number"), ({"code": True}, "an error without a number")])
def test_an_error_of_any_form_is_an_error_whatever_stands_beside_it(error, why):
    """Beside an empty page it was read past when it was not an object, and the page counted as a clean answer."""
    with pytest.raises(deribit.Unusable) as e:
        deribit._page(200, json.dumps({"error": error, "result": EMPTY}))
    assert str(e.value) == f"HTTP 200 ({why})"
    assert deribit._page(200, json.dumps({"error": None, "result": EMPTY})) == ([], False)                # null is no error


def test_no_word_of_the_venue_reaches_a_fault_a_reason_or_a_report():
    """Its error texts did, up to 80 characters of each, and with them whatever the venue writes there."""
    words = "WORDS OF THE VENUE, BTC-26FEB27-90000-C at 52.5 "
    error = {"error": {"code": 13009, "message": words * 3}}

    def told(r, at):
        return " ".join([r.feed.health(at).reason, json.dumps(r.feed.report(), default=str), *(f.why for f in r.feed.record.faults)])
    v = Venue(steady(START, G - 10 * MIN))
    r = Rig(v)                                                                 # the history
    r.start(G - 8 * MIN)
    v.script = [(200, json.dumps(error)), (500, json.dumps(error)), ConnectionError(words)]
    for _ in range(3):
        r.cycle(max(G - 30_000, r.feed.retry_ms))
    assert r.feed.report()["failed_reads"] == {"HTTP 200 (error 13009)": 1, "HTTP 500": 1, "the request failed": 1}
    assert "WORDS" not in told(r, G) and "BTC-" not in told(r, G)
    r = Rig()                                                                  # the subscription
    r.connect(1, G)
    r.feed.on_stream(json.dumps({"id": r.sent[-1][1]["id"], **error}), G * NS, 1)
    assert "(error 13009)" in r.feed.refused and "WORDS" not in told(r, G)
    unreadable = {"result": [{"instrument_name": words, "creation_timestamp": 1}]}
    for answer, why in (((200, json.dumps(error)), "HTTP 200 (error 13009)"), ((200, json.dumps(unreadable)), "an instrument whose name or creation time"),
                        (ConnectionError(words), "the request failed: ConnectionError")):       # the instrument list
        r = Rig()

        def listed(params, answer=answer):
            if isinstance(answer, Exception):
                raise answer
            return answer
        r.fetch = r.feed.fetch_with(r.venue, listed, lambda: None, sleep=lambda s: None, now=lambda: 0.0)
        r.subscribed(1, G - 60_000)
        got = r.cycle(G - 58_000)
        assert why in got["failed"][0][2] and "WORDS" not in json.dumps(got) + told(r, G)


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


@pytest.mark.parametrize("look", ["the adapter's", "the transport's"])
def test_a_gate_that_cannot_be_read_costs_its_own_request_and_not_the_history(look):
    """`permissions.CannotTell` says nothing of the permission: nothing is asked at that moment, and the poller asks again after its
    usual wait, as after any read that failed. (It is no fault of the venue's, and is counted under a name of its own.) Each request
    passes its gates twice: the adapter asks them, and the transport does once more, right before it asks the venue."""
    v, n, unread = Venue(steady(START, G - 10 * MIN)), [], {1, 5}

    def gate(*_):
        n.append(1)
        if len(n) in unread:
            raise permissions.CannotTell("made up: too many open files")
    r = Rig(v, gate=gate if look == "the adapter's" else None)
    if look == "the transport's":
        r.fetch = r.feed.fetch_with(lambda params: (gate(), v(params))[1], lambda params: (gate(), v.instruments(params))[1], lambda: None,
                                    sleep=lambda s: None, now=lambda: 0.0)
    counted = int(look == "the transport's")                       # that one had begun: it counts under the ceiling, and was not asked
    r.subscribed(1, G - 10 * MIN)
    got = r.cycle(G - 9 * MIN)                                     # look 1: the instrument list
    assert got["failed"] == [[None, None, f"{deribit.GATE_UNREAD} (the instrument list)"]] and (got["requests"], v.listed_asked, v.asked) == (counted, 0, [])
    assert r.cycle(r.feed.retry_ms - 1_000) is None                # not before the wait is over
    assert r.cycle(r.feed.retry_ms)["purpose"] == "instruments" and v.listed_asked == 1                 # look 2
    got = r.cycle(G - 8 * MIN)                                     # looks 3 and 4: two windows; look 5: none
    assert got["purpose"] == "start-up" and [why for _a, _b, why in got["failed"]] == [deribit.GATE_UNREAD]
    assert (got["requests"], len(got["answers"]), len(v.asked)) == (2 + counted, 2, 2)
    assert r.feed.report()["failed_reads"] == {deribit.GATE_UNREAD: 2} and r.feed.report()["history requests"] == 3 + 2 * counted
    edge = v.asked[-1][1]
    got = r.cycle(r.feed.retry_ms)
    assert got["failed"] == [] and v.asked[2][0] <= edge + 1       # it goes on from what it had, with no hole
    r.cycle(G - 29_000)
    assert r.feed.health(G).ok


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
    # through the adapter: in doubt until it is read back (the record's start back to its instruments' creation), and
    # the instrument list is a check, never an input
    v = Venue(steady(START, G - 10 * MIN), listed={f"BTC-{NEAR}-90000-C": START - 5, "BTC-05FEB27-90000-C": START - 5})
    r = Rig(v)
    r.start(G - 8 * MIN)
    h = r.feed.health(G - 8 * MIN + 2_000)
    assert not h.ok and f"expiry {e['05FEB27']} was listed before the record began" in h.reason and "being read back" in h.reason
    got = r.cycle(G - 30_000)
    assert got["purpose"] == "read-back" and got["asked"] == [[START - 5, START - 1]] and got["complete"]
    assert r.feed.before == {e["05FEB27"]: None}                  # none back to its creation: the record settles it
    r.cycle(G - 29_000)
    assert r.feed.health(G).ok
    assert all(rows for rows, _ in r.handed()) and all(t >= START for rows, _ in r.handed() for t in rows)   # the list added none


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


# --------------------------------------------------------------------------------------------- read-back, warm-up, stream lag
def exp_ms(name):
    return int(sources.deribit_trade_row({"instrument_name": f"BTC-{name}-90000-C", "timestamp": 0})[7])


def test_a_read_back_reads_newest_first_stops_at_the_first_usable_screen_trade_and_hands_that_one_over():
    e = exp_ms("05FEB27")
    old = trade(START - 30 * 60 * MIN, 900, exp="05FEB27")                     # 30 hours before the record: the newest usable one
    older = trade(START - 48 * 60 * MIN, 899, exp="05FEB27")                   # its window is never asked: the read stops first
    blk = trade(START - 20 * MIN, 901, exp="05FEB27", block_trade_id="B-5")    # a block trade shows the frozen code no expiry
    dead = trade(START - 90 * MIN, 902, exp="05FEB27", iv=0)                   # nor does one its screen leaves out
    v = Venue(steady(START, G - 10 * MIN) + [old, older, blk, dead],
              listed={f"BTC-{NEAR}-90000-C": START + 1, "BTC-05FEB27-90000-C": START - 3 * 24 * 60 * MIN})
    r = Rig(v)
    r.start(G - 8 * MIN)
    r.handed()
    got = r.cycle(G - 30_000)
    assert got["purpose"] == "read-back" and not got["complete"] and got["asked"][:2] == [[START - 60 * MIN, START - 1],
                                                                                          [START - 120 * MIN, START - 60 * MIN - 1]]
    back = [w for w in v.asked if w[1] < START]
    assert len(back) == 30 and back[-1][0] <= old["timestamp"] <= back[-1][1]              # stopped at the window that holds it
    assert not any(a <= older["timestamp"] <= b for a, b in back) and all(a >= guards.PROTECTED_END_MS for a, b in back)
    assert r.feed.before == {e: old["timestamp"]} and r.feed.warmup["by purpose"]["read-back"] == 30
    assert r.handed() == [((old["timestamp"],), (G - 29_000) // 1000)]                     # that one trade, with the answer's receipt
    assert deribit.expiry_gap(G, {e: START - 1}, (), START, r.feed.before, seen=r.feed._seen) == []
    r.cycle(G - 29_000)
    assert r.feed.health(G).ok and r.feed.counts["expiries read back: traded before the record"] == 1


def test_a_read_back_never_asks_into_the_protected_window_and_an_expiry_it_cannot_settle_stays_blocked():
    start = guards.PROTECTED_END_MS + 3 * 60 * MIN                             # a record from 03:00 UTC on 30 December 2026
    g = deribit.first_grid(start) + 10 * MIN
    made = guards.PROTECTED_END_MS - 5 * 24 * 60 * MIN                          # its instruments were created inside the window
    v = Venue(steady(start, g - 10 * MIN), listed={f"BTC-{NEAR}-90000-C": start + 1, "BTC-08JAN27-90000-C": made})
    r = Rig(v, start=start)
    r.start(g - 8 * MIN)
    got = r.cycle(g - 30_000)
    assert got["purpose"] == "read-back" and got["complete"] and got["cut"] and len(got["asked"]) == 3
    assert all(a >= guards.PROTECTED_END_MS for a, b in v.asked)               # nothing inside or before the window is ever asked
    r.cycle(g - 29_000)
    h = r.feed.health(g)
    assert not h.ok and "before the end of the protected window" in h.reason and "cannot be known" in h.reason
    assert deribit.read_back_span(guards.PROTECTED_START_MS + 1, guards.PROTECTED_END_MS) == ((None, None), True)
    assert deribit.read_back_span(made, start) == ((guards.PROTECTED_END_MS, start - 1), True)
    assert deribit.read_back_span(START - 5, START) == ((START - 5, START - 1), False)
    assert deribit.read_back_windows(0, 2 * deribit.MAX_WINDOW_MS + 9) == [(deribit.MAX_WINDOW_MS + 10, 2 * deribit.MAX_WINDOW_MS + 9),
                                                                          (10, deribit.MAX_WINDOW_MS + 9), (0, 9)]


def test_one_ceiling_counts_every_warm_up_request_splits_and_retries_included(monkeypatch):
    monkeypatch.setattr(deribit, "PAGE", 2)                                     # three trades an hour: every hour is split once
    v = Venue(steady(START, G - 10 * MIN), script=[None] * 9 + [ConnectionError("reset")])
    r = Rig(v)
    r.subscribed(1, G - 10 * MIN)
    assert r.cycle(G - 10 * MIN + 1_000)["purpose"] == "instruments"
    got = r.cycle(G - 10 * MIN + 3_000)
    assert got["purpose"] == "start-up" and got["failed"] and not r.feed.bootstrapped        # the tenth request failed
    r.feed.on_connection("closed", 1, None, (G - 10 * MIN + 5_000) * NS)                    # and the stream reconnects meanwhile
    r.subscribed(2, G - 10 * MIN + 6_000)
    at_ready = None
    for at in range(G - 10 * MIN + 20_000, G, 5_000):                         # the load again from its edge, then the recovery read
        r.cycle(at)
        if r.feed.ready_ms is not None and at_ready is None:
            at_ready = (len(v.asked) + v.listed_asked, r.feed.counts["history splits"])
    assert r.feed.health(G).ok and at_ready is not None
    w = r.feed.warmup
    assert w["requests"] == at_ready[0] and w["splits"] == at_ready[1] and w["ready at"] == r.feed.ready_ms
    assert sum(w["by purpose"].values()) == w["requests"] <= deribit.MAX_REQUESTS
    assert set(w["by purpose"]) == {"instruments", "start-up", "read"} and w["reads asked again after a failure"] == 1
    assert w["by purpose"]["start-up"] == len([a for a in v.asked if a[1] < G - 10 * MIN - 9_000])   # the failed load's ten count too
    assert w["splits"] >= 24                                                   # every hour of the record was split once


def test_when_the_warm_up_s_ceiling_is_spent_nothing_more_is_asked_and_the_input_stays_blocked(monkeypatch):
    monkeypatch.setattr(deribit, "PAGE", 2)
    monkeypatch.setattr(deribit, "MAX_REQUESTS", 40)
    v = Venue(steady(START, G - 10 * MIN))
    r = Rig(v)
    r.subscribed(1, G - 10 * MIN)
    r.cycle(G - 10 * MIN + 1_000)                                              # the instrument list: one request
    got = r.cycle(G - 10 * MIN + 3_000)
    assert got["failed"] and "more than 39 requests" in got["failed"][0][2] and len(v.asked) == 39
    for at in range(G - 10 * MIN + 30_000, G, 10_000):
        assert r.cycle(at) is None                                             # nothing more is ever planned
    h = r.feed.health(G)
    assert not h.ok and "made its 40 requests" in h.reason and "a person restarts it" in h.reason
    assert r.feed.warmup["requests"] == 40 == len(v.asked) + v.listed_asked and r.feed.ready_ms is None


def test_600_requests_take_at_least_149_75_s_and_the_input_is_ready_only_when_its_health_is_first_good():
    clock = [1_000.0]
    h = deribit.History(lambda p: (200, json.dumps({"result": {"trades": [], "has_more": False}})), lambda: None,
                        sleep=lambda dt: clock.__setitem__(0, clock[0] + dt), now=lambda: clock[0])
    out = {"answers": [], "failed": []}
    h.read(G, G + 600 * deribit.MAX_WINDOW_MS - 1, out)
    assert h.requests == 600 and not out["failed"] and h.starts[-1] - h.starts[0] >= deribit.MIN_WARMUP_S == 149.75
    more = {"answers": [], "failed": []}
    h.read(G, G + deribit.MAX_WINDOW_MS - 1, more)
    assert more["failed"] and "more than 600 requests" in more["failed"][0][2] and h.requests == 600
    # readiness is shown by the input's health, never by time: subscribed, then minutes pass with nothing answered
    r = Rig(Venue(steady(START, G - 10 * MIN)))
    r.subscribed(1, G - 20 * MIN)
    for dt in (30_000, 150_000, 600_000):
        assert not r.feed.health(G - 20 * MIN + dt).ok and r.feed.ready_ms is None
    got = r.start(G - 8 * MIN, conn=2)
    assert r.feed.ready_ms == (G - 8 * MIN + 3_000) == r.feed.warmup["ready at"]   # the start-up load's answer: health first good
    assert r.feed.warmup["requests"] == 1 + got["requests"]
    r.cycle(G - 30_000)
    assert r.feed.health(G).ok and r.feed.ready_ms == G - 8 * MIN + 3_000      # set once, never moved


def test_the_stream_lag_check_is_this_engine_s_and_the_60_s_cutoff_the_frozen_code_s(monkeypatch):
    assert deribit.MARGIN_MS == 60_000 == deribit.STREAM_LAG_MS                # equal values, read for different things
    trades = steady(G - 3 * 60 * MIN, G)
    want = (deribit.available(trades, G), deribit.lookback(G // 1000), deribit.first_grid(START))
    monkeypatch.setattr(deribit, "STREAM_LAG_MS", 120_000)
    assert (deribit.available(trades, G), deribit.lookback(G // 1000), deribit.first_grid(START)) == want   # moves no input of the rule
    monkeypatch.setattr(deribit, "STREAM_LAG_MS", 60_000)
    r = Rig(Venue(steady(START, G - 10 * MIN)))
    r.start(G - 8 * MIN)
    r.cycle(G - 30_000)
    assert r.feed.health(G).ok and r.feed.recovery_lag_ms() == 60_000
    r.stream(1, [trade(G - 50_000, 800)], G + 40_000)                          # a screen trade 90 s after its stamp
    r.stream(1, [trade(G - 3 * 60 * MIN, 801, exp=FAR, block_trade_id="B-8", block_delayed=True)], G + 45_000)   # a late block publication
    c = r.feed.counts
    assert c["screen trades later than the stream-lag check"] == 1 and c["block trades published late (stream)"] == 1
    assert r.feed.recovery_lag_ms() == 90_000 and r.feed.health(G + 45_000).ok            # the block trade widened nothing
    r.feed.on_connection("closed", 1, None, (G + 50_000) * NS)
    assert r.feed.gaps[-1][:2] == [G + 50_000 - 90_000, None]                  # the next recovery reaches back as far as the lag seen


@pytest.mark.parametrize("obs,state", [
    ({"connected": False}, "unreachable"),
    ({"connected": True, "history": [(403, "{}")]}, "restricted"),
    ({"connected": True, "history": [(200, json.dumps({"result": {"trades": [], "has_more": False}}))]}, "empty"),
    ({"connected": True, "history": [(200, json.dumps({"result": {"trades": [], "has_more": False}}))], "subscribed": False}, "empty"),
    ({"connected": True, "history": [(503, "{}")]}, "reachable"),
    ({"connected": True, "history": [(200, json.dumps({"result": {"trades": [trade(G, 1)], "has_more": False}}))], "covered": False}, "incomplete"),
    ({"connected": True, "history": [(200, json.dumps({"result": {"trades": [trade(G, 1)], "has_more": False}}))], "covered": True,
      "record_faults": ["two different copies"]}, "incomplete"),
    ({"connected": True, "history": [(200, json.dumps({"result": {"trades": [trade(G, 1)], "has_more": False}}))], "covered": True}, "usable"),
])
def test_the_development_only_history_check_has_no_stream_part_and_its_usable_is_for_development_only(obs, state):
    day = int(datetime(2027, 2, 1, tzinfo=timezone.utc).timestamp()) * 1000
    got, why = deribit.ohio_verdict(dict(obs, day=[day, day + 86_399_999]), kind="history")
    assert got == state and got in deribit.OHIO_STATES and why
    if state == "usable":
        assert "for development only" in why and "never a strategy input" in why
    if state == "empty":
        assert "nothing about coverage or permission" in why


def test_the_history_check_never_gives_a_verdict_on_a_protected_day_and_names_its_kind():
    ok = {"connected": True, "history": [(200, json.dumps({"result": {"trades": [], "has_more": False}}))]}
    dec1 = int(datetime(2026, 12, 1, tzinfo=timezone.utc).timestamp()) * 1000          # the owner's earlier sample day
    assert deribit.ohio_verdict(dict(ok, day=[dec1, dec1 + 86_399_999]), kind="history")[0] == "empty"
    for first in (guards.PROTECTED_START_MS - 86_400_000 + 1, guards.PROTECTED_START_MS, guards.PROTECTED_END_MS - 1):
        with pytest.raises(guards.IsolationError):
            deribit.ohio_verdict(dict(ok, day=[first, first + 86_399_999]), kind="history")
    assert deribit.ohio_verdict(dict(ok, day=[guards.PROTECTED_END_MS, guards.PROTECTED_END_MS + 86_399_999]), kind="history")[0] == "empty"
    for bad in (None, [1], [5, 4], [1.0, 2], [True, 5]):
        with pytest.raises(ValueError):
            deribit.ohio_verdict(dict(ok, day=bad), kind="history")
    with pytest.raises(ValueError):
        deribit.ohio_verdict(ok, kind="stream")
    assert deribit.ohio_verdict(dict(ok, subscribed=False))[0] == "restricted"                # the live kind keeps its stream part
