"""From one market to the next on a live connection (`strategy_a/roll.py`): what is subscribed, when, and what the
exchange said about it. Scripted connections and made-up listings only; no test here opens a network connection.
"""
import json
from decimal import Decimal

import pytest
from kit import BASE, MS, NS, T0, Hand, Recorder, down, kmsg, listing, put, sent, up

from kalshi_trading.exchange import ExchangeError
from kalshi_trading.strategy_a import live, pump, roll, sources

D = Decimal
A, B, C, E = "SYN15M-A", "SYN15M-B", "SYN15M-C", "SYN15M-E"
BOOK, TRADE = sources.KALSHI_MARKET_CHANNELS


def rig(source="kalshi", channels=sources.KALSHI_MARKET_CHANNELS, stream="kalshi", **kw):
    """A pump on a hand clock with one Kalshi reader whose subscriptions a Subscriber keeps."""
    clock, run = Hand(), Recorder()
    p = pump.Pump(run, clock)
    sub = roll.Subscriber(p, source, channels, **kw)
    p.add_reader(source, None, stream=stream, handler=sub.on_message)
    run.hub.checks.append(sub.check)
    p.before_tick.append(lambda s: sub.service(s * 1000))
    assert p.round() == 0 and p.next_s == T0 + 1
    return p, run, clock, sub


def go(p, clock, s):
    clock.at(s, 10)
    return p.round()


def subscribed(cmd_id, channel, sid):
    return json.dumps({"id": cmd_id, "type": "subscribed", "msg": {"channel": channel, "sid": sid}})


def ok(cmd_id, sid, seq, tickers):
    return json.dumps({"id": cmd_id, "sid": sid, "seq": seq, "type": "ok", "msg": {"market_tickers": list(tickers)}})


def error(cmd_id, code, text):
    return json.dumps({**({"id": cmd_id} if cmd_id is not None else {}), "type": "error", "msg": {"code": code, "msg": text}})


def opened_with(p, clock, sub, tickers, *, at=1):
    """A connection that opened naming `tickers`, and the exchange's answers to its three opening commands."""
    sub.want(tickers)
    up(p, "kalshi", BASE + at, tickers=sub.tickers())
    put(p, "kalshi", BASE + at + 1, payload=subscribed(1, "cfbenchmarks_value", 4))
    put(p, "kalshi", BASE + at + 2, payload=subscribed(2, BOOK, 5))
    put(p, "kalshi", BASE + at + 3, payload=subscribed(3, TRADE, 6))
    go(p, clock, T0 + 1)


# ------------------------------------------------------------------------------------------ the subscriber
def test_a_market_counts_as_carried_only_when_the_exchange_has_answered_the_opening_commands():
    p, run, clock, sub = rig()
    sub.want([A])
    assert sent(p, "kalshi") == [] and sub.tickers() == [A]                # no connection yet: nothing can be sent, the opener will name it
    up(p, "kalshi", BASE + 1, tickers=sub.tickers())
    put(p, "kalshi", BASE + 2, payload=subscribed(1, "cfbenchmarks_value", 4))
    go(p, clock, T0 + 1)
    assert sub.gen == 1 and sub.missing() == [A] and sorted(sub.flying) == [2, 3]          # the opening commands, as sources numbers them
    assert sent(p, "kalshi") == []                                           # they were sent by the opener; nothing is sent twice
    put(p, "kalshi", (T0 + 1) * NS + 1, payload=subscribed(2, BOOK, 5))
    go(p, clock, T0 + 2)
    assert sub.missing() == [A] and sub.sids == {BOOK: 5}                    # the book alone is not the market: trades are read too
    put(p, "kalshi", (T0 + 2) * NS + 1, payload=subscribed(3, TRADE, 6))
    go(p, clock, T0 + 3)
    assert sub.missing() == [] and sub.sids == {BOOK: 5, TRADE: 6} and sub.flying == {} and sub.check((T0 + 3) * 1000).ok
    assert sent(p, "kalshi") == [] and sub.sent == 0


def test_a_market_listed_later_is_added_as_the_research_collector_added_it_one_command_at_a_time_per_channel():
    p, run, clock, sub = rig()
    opened_with(p, clock, sub, [A])
    sub.want([A, B])
    cmds = sent(p, "kalshi")
    assert cmds == [{"id": 100, "cmd": "subscribe", "params": {"channels": [BOOK], "market_tickers": [B], "use_yes_price": False}, "_connection": 1},
                    {"id": 101, "cmd": "subscribe", "params": {"channels": [TRADE], "market_tickers": [B]}, "_connection": 1}]
    assert sub.missing() == [B]
    sub.want([A, B, C])                                                      # a third while those are unanswered: nothing more goes out yet
    assert sent(p, "kalshi") == []
    put(p, "kalshi", (T0 + 1) * NS + 1, payload=ok(100, 5, 1, [A, B]))
    go(p, clock, T0 + 2)
    assert sent(p, "kalshi") == [{"id": 102, "cmd": "subscribe", "params": {"channels": [BOOK], "market_tickers": [C], "use_yes_price": False}, "_connection": 1}]
    assert sub.missing() == [B, C]                                           # B's trades are not answered yet
    put(p, "kalshi", (T0 + 2) * NS + 1, payload=ok(101, 6, 1, [A, B]))
    put(p, "kalshi", (T0 + 2) * NS + 2, payload=ok(102, 5, 2, [A, B, C]))
    go(p, clock, T0 + 3)
    assert sent(p, "kalshi") == [{"id": 103, "cmd": "subscribe", "params": {"channels": [TRADE], "market_tickers": [C]}, "_connection": 1}]
    put(p, "kalshi", (T0 + 3) * NS + 1, payload=ok(103, 6, 2, [A, B, C]))
    go(p, clock, T0 + 4)
    assert sub.missing() == [] and sub.flying == {} and sub.sent == 4 and run.hub.status((T0 + 4) * 1000).reason != "kalshi: numbering broke"
    assert run.hub.gaps == []                                                # the answers carry their subscription's numbering, as the frozen code reads them
    # The exchange drops a determined market from the subscription itself. A later answer no longer lists it; it is
    # not asked for again (that could only be refused), though the listing still shows it for three minutes.
    sub.want([A, B, C, E])
    assert [c["params"]["market_tickers"] for c in sent(p, "kalshi")] == [[E], [E]]
    put(p, "kalshi", (T0 + 4) * NS + 1, payload=ok(104, 5, 3, [B, C, E]))
    put(p, "kalshi", (T0 + 4) * NS + 2, payload=ok(105, 6, 3, [B, C, E]))
    go(p, clock, T0 + 5)
    assert sent(p, "kalshi") == [] and sub.missing() == [] and sub.listed[BOOK] == {B, C, E} and A in sub.ever[BOOK]
    assert sub.faults == [] and sub.check((T0 + 5) * 1000).ok


def test_a_connection_that_opened_before_any_market_was_listed_gets_its_subscriptions_when_one_is():
    p, run, clock, sub = rig()
    up(p, "kalshi", BASE + 1, tickers=())                                    # the index alone
    go(p, clock, T0 + 1)
    assert sub.flying == {} and sent(p, "kalshi") == []
    sub.want([A])
    cmds = sent(p, "kalshi")
    assert [(c["cmd"], c["params"]["channels"], c["params"]["market_tickers"]) for c in cmds] == [("subscribe", [BOOK], [A]), ("subscribe", [TRADE], [A])]
    put(p, "kalshi", (T0 + 1) * NS + 1, payload=subscribed(100, BOOK, 2))      # the first one on a connection creates the subscription
    put(p, "kalshi", (T0 + 1) * NS + 2, payload=subscribed(101, TRADE, 3))
    go(p, clock, T0 + 2)
    assert sub.missing() == [] and sub.sids == {BOOK: 2, TRADE: 3}


def test_a_refused_subscription_is_a_fault_of_that_connection_and_is_not_asked_again_on_it():
    p, run, clock, sub = rig()
    opened_with(p, clock, sub, [A])
    sub.want([A, B])
    assert len(sent(p, "kalshi")) == 2
    put(p, "kalshi", (T0 + 1) * NS + 1, payload=error(100, 11, "Invalid parameter"))
    put(p, "kalshi", (T0 + 1) * NS + 2, payload=ok(101, 6, 1, [A, B]))
    go(p, clock, T0 + 2)
    h = sub.check((T0 + 2) * 1000)
    assert not h.ok and h.reason == "kalshi: a subscription command was refused (code 11: Invalid parameter)"
    assert sub.missing() == [B] and sub.faults[0]["tickers"] == [B] and sub.faults[0]["channel"] == BOOK
    sub.want([A, B])
    go(p, clock, T0 + 3)
    assert sent(p, "kalshi") == []                                           # never again on this connection
    assert not run.hub.status((T0 + 3) * 1000).ok                            # and the feed is unhealthy: the engine would send nothing
    assert p.sources["kalshi"]._why is None                                  # no new connection either: the same request would be refused again
    # an operator's restart, or the exchange closing the connection, gives a new one, which asks afresh
    down(p, "kalshi", (T0 + 3) * NS + 1)
    go(p, clock, T0 + 4)
    assert sub.gen is None and sub.check((T0 + 4) * 1000).ok                 # a missing connection is the silence rule's to report
    up(p, "kalshi", (T0 + 4) * NS + 1, tickers=sub.tickers(), gen=2)
    go(p, clock, T0 + 5)
    assert sub.gen == 2 and sorted(sub.flying) == [2, 3] and sub.fault is None and len(sub.faults) == 1 and sub.missing() == [A, B]


def test_an_error_that_says_the_connection_broke_gets_a_new_connection_and_any_other_does_not():
    p, run, clock, sub = rig()
    opened_with(p, clock, sub, [A])
    sub.want([A, B])
    sent(p, "kalshi")
    put(p, "kalshi", (T0 + 1) * NS + 1, payload=error(100, 27, "Too many requests"))
    go(p, clock, T0 + 2)
    assert p.sources["kalshi"]._why == "error 27 from the exchange: reconnecting for a fresh snapshot"
    assert [e["what"] for e in p.log][-1] == "dropped" and p.counts["reconnections_asked"] == 1


def test_an_answer_that_does_not_list_the_market_asked_for_is_a_fault():
    p, run, clock, sub = rig()
    opened_with(p, clock, sub, [A])
    sub.want([A, B])
    sent(p, "kalshi")
    put(p, "kalshi", (T0 + 1) * NS + 1, payload=ok(100, 5, 1, [A]))
    put(p, "kalshi", (T0 + 1) * NS + 2, payload=ok(101, 6, 1, [A, B]))
    go(p, clock, T0 + 2)
    h = sub.check((T0 + 2) * 1000)
    assert not h.ok and h.reason == "kalshi: the exchange's answer does not list a market that was asked for"
    assert sub.missing() == [B] and sent(p, "kalshi") == []


def test_a_command_the_exchange_does_not_answer_is_a_fault_and_gets_one_new_connection():
    p, run, clock, sub = rig()
    opened_with(p, clock, sub, [A])
    sub.want([A, B])
    sent(p, "kalshi")
    for s in range(T0 + 2, T0 + 11):
        go(p, clock, s)
    assert sub.check((T0 + 10) * 1000).ok and p.sources["kalshi"]._why is None                 # ten seconds are allowed
    go(p, clock, T0 + 12)
    h = sub.check((T0 + 12) * 1000)
    assert not h.ok and h.reason.startswith("kalshi: no answer to a subscription command for ")
    assert p.sources["kalshi"]._why.startswith("no answer to subscription command 100")
    asked = p.counts["reconnections_asked"]
    go(p, clock, T0 + 13)
    assert p.counts["reconnections_asked"] == asked == 1                     # once: the runner's own limits take over from here


def test_the_exchange_ending_a_subscription_is_a_fault_and_nothing_more_is_asked_on_that_connection():
    p, run, clock, sub = rig()
    opened_with(p, clock, sub, [A])
    put(p, "kalshi", (T0 + 1) * NS + 1, payload=json.dumps({"sid": 5, "type": "error", "msg": {"code": 25, "msg": "Subscription buffer overflow"}}))
    put(p, "kalshi", (T0 + 1) * NS + 2, payload=json.dumps({"sid": 5, "type": "unsubscribed"}))
    go(p, clock, T0 + 2)
    assert [f["what"] for f in sub.faults] == ["error from the exchange", "the exchange ended a subscription"] and BOOK not in sub.sids
    assert p.sources["kalshi"]._why == "error 25 from the exchange: reconnecting for a fresh snapshot"      # the runner replaces the connection


def test_the_wait_for_an_added_markets_book_snapshot_is_measured_not_assumed():
    p, run, clock, sub = rig()
    opened_with(p, clock, sub, [A])
    snap = lambda seq, ticker: kmsg(seq, "orderbook_snapshot", sid=5, ticker=ticker, yes_dollars_fp=[["0.4000", "10.00"]], no_dollars_fp=[])      # noqa: E731
    put(p, "kalshi", (T0 + 1) * NS + 1, payload=snap(1, A))
    go(p, clock, T0 + 2)
    clock.at(T0 + 2, 500)
    sub.want([A, B, C])
    sent(p, "kalshi")
    put(p, "kalshi", (T0 + 2) * NS + 600 * MS, payload=ok(100, 5, 2, [A, B, C]))
    put(p, "kalshi", (T0 + 2) * NS + 601 * MS, payload=ok(101, 6, 1, [A, B, C]))
    put(p, "kalshi", (T0 + 2) * NS + 750 * MS, payload=snap(3, B))                              # B's book 250 ms after it was asked for; none for C
    put(p, "kalshi", (T0 + 2) * NS + 760 * MS, payload=snap(4, B))                              # a second snapshot of the same market changes nothing
    go(p, clock, T0 + 3)
    r = sub.report()["book_snapshots"]
    assert r["without_one_now"] == [C] and r["markets_with_one"] == 2
    assert sorted(sub.first_snapshot_ms) == [250, 1000]                      # B: asked at .500, book at .750; A: named at the opening, book a second later
    assert r["ms_from_asking_to_the_first"] == {"median": 1000, "worst": 1000}
    down(p, "kalshi", (T0 + 3) * NS + 1)
    go(p, clock, T0 + 4)
    assert sub.report()["book_snapshots"]["carried_to_the_end_without_one"] == 1                # C never had a book on that connection


def test_the_ladders_connection_keeps_books_only_and_may_open_with_nothing():
    p, run, clock, sub = rig("kalshi_hourly", (BOOK,), stream=None)
    up(p, "kalshi_hourly", BASE + 1, tickers=())
    go(p, clock, T0 + 1)
    sub.want(["H-T1", "H-T2"])
    assert sent(p, "kalshi_hourly") == [{"id": 100, "cmd": "subscribe", "params": {"channels": [BOOK], "market_tickers": ["H-T1", "H-T2"], "use_yes_price": False},
                                         "_connection": 1}]
    put(p, "kalshi_hourly", (T0 + 1) * NS + 1, payload=subscribed(100, BOOK, 1))
    go(p, clock, T0 + 2)
    assert sub.missing() == []
    # reconnected with strikes known: the opening command is the one `sources.subscriptions` builds, id 1
    down(p, "kalshi_hourly", (T0 + 2) * NS + 1)
    up(p, "kalshi_hourly", (T0 + 2) * NS + 2, tickers=sub.tickers(), gen=2)
    go(p, clock, T0 + 3)
    assert sorted(sub.flying) == [1] and sub.flying[1][:2] == (BOOK, ("H-T1", "H-T2"))


# ------------------------------------------------------------------------------------------ the listing
def test_the_engines_reading_of_a_listing_keeps_what_it_needs_and_leaves_out_what_it_cannot_use():
    raw = json.dumps({"markets": [
        {"ticker": A, "event_ticker": "EV-A", "open_time": "2026-11-29T10:30:00Z", "close_time": "2026-11-29T10:45:00Z", "status": "finalized",
         "floor_strike": 49995.97, "result": "yes", "expiration_value": "50000.59", "price_ranges": [{"start": "0.0000", "end": "1.0000", "step": "0.0100"}]},
        {"ticker": B, "open_time": "2026-11-29T10:45:00Z", "close_time": "2026-11-29T11:00:00Z", "status": "active", "floor_strike": None, "result": "", "expiration_value": ""},
        {"ticker": "", "open_time": "2026-11-29T10:45:00Z", "close_time": "2026-11-29T11:00:00Z"},
        {"ticker": "NO-TIMES"}, {"ticker": "BACKWARDS", "open_time": "2026-11-29T11:00:00Z", "close_time": "2026-11-29T10:45:00Z"}, "junk"],
        "cursor": "next-page"})
    markets, cursor = roll.parse_markets(raw)
    assert cursor == "next-page" and [m["ticker"] for m in markets] == [A, B]
    a, b = markets
    assert a == {"ticker": A, "event": "EV-A", "open_s": 1795948200, "close_s": 1795949100, "status": "finalized", "result": "yes",
                 "floor_strike": D("49995.97"), "expiration_value": D("50000.59"), "price_ranges": [{"start": "0.0000", "end": "1.0000", "step": "0.0100"}]}
    assert (b["result"], b["floor_strike"], b["expiration_value"], b["price_ranges"]) == (None, None, None, None)
    assert roll.parse_markets('{"markets": null}') == ([], "")
    with pytest.raises(ValueError):
        roll.parse_markets("[]")


def test_a_listing_of_several_pages_is_read_to_its_end_or_not_at_all():
    pages = {None: {"markets": [{"ticker": "T1"}, {"ticker": "T2"}], "cursor": "c1"}, "c1": {"markets": [{"ticker": "T2"}, {"ticker": "T3"}], "cursor": "c2"},
             "c2": {"markets": [{"ticker": "T4"}], "cursor": ""}}
    asked = []

    def fetch(query):
        asked.append(dict(query))
        return json.dumps(pages[query.get("cursor")])
    text = roll.paged(fetch, {"series_ticker": "S", "limit": 2})
    assert [m["ticker"] for m in json.loads(text)["markets"]] == ["T1", "T2", "T3", "T4"]                 # a market on two pages is kept once
    assert asked == [{"series_ticker": "S", "limit": 2}, {"series_ticker": "S", "limit": 2, "cursor": "c1"}, {"series_ticker": "S", "limit": 2, "cursor": "c2"}]
    with pytest.raises(ExchangeError, match="did not end within 3 pages"):
        roll.paged(lambda q: json.dumps({"markets": [], "cursor": "again"}), {}, max_pages=3)
    with pytest.raises(ExchangeError):
        roll.paged(lambda q: "[]", {})


def test_the_series_follows_a_market_from_its_listing_until_three_minutes_after_its_close():
    T = T0 // 900 * 900 + 900
    s = roll.Series("SYN15M")
    assert s.query(T + 30) == {"series_ticker": "SYN15M", "min_close_ts": T - 900, "max_close_ts": T + 30 + 3600, "limit": 200}   # both bounds: the collector's
    s.on_listing(listing((A, T, T + 900), (B, T + 900, T + 1800)), (T - 120) * NS)
    assert [m["ticker"] for m in s.take_fresh()] == [A, B] and s.take_fresh() == []
    assert s.following(T) == [A, B] and s.following(T + 900 + 179) == [A, B] and s.following(T + 900 + 180) == [B]
    assert s.open_at(T - 1) is None and s.open_at(T)["ticker"] == A and s.open_at(T + 899)["ticker"] == A and s.open_at(T + 900)["ticker"] == B
    assert [m["ticker"] for m in s.coming(T + 10)] == [A, B] and [m["ticker"] for m in s.coming(T + 900)] == [B]
    assert s.markets[A]["first_listed_ms"] == (T - 120) * 1000 and s.markets[A]["result"] is None and s.markets[A]["result_ms"] is None
    # the strike appears after the open, the result after the close: each known from the listing that shows it
    s.on_listing(listing((A, T, T + 900, {"floor_strike": 49995.97}), (B, T + 900, T + 1800)), (T + 10) * NS)
    assert s.markets[A]["floor_strike"] == D("49995.97") and s.take_fresh() == []
    s.on_listing(listing((A, T, T + 900, {"floor_strike": 49995.97, "status": "finalized", "result": "yes", "expiration_value": "50000.59"})), (T + 960) * NS)
    m = s.markets[A]
    assert (m["result"], m["result_ms"], m["expiration_value"], m["status"]) == ("yes", (T + 960) * 1000, D("50000.59"), "finalized")
    assert B in s.markets                                                    # a listing that leaves a market out does not unlist it
    s.on_listing(listing((A, T, T + 900, {"result": "yes"})), (T + 975) * NS)
    assert s.markets[A]["result_ms"] == (T + 960) * 1000                     # first known then, not later
    # what is not this series, or not a listing, is counted and changes nothing
    s.on_listing(listing(("OTHER-X", T, T + 900)), (T + 990) * NS)
    s.on_listing("<html>bad gateway</html>", (T + 1005) * NS)
    s.on_listing(json.dumps({"markets": [], "cursor": "more"}), (T + 1020) * NS)
    assert (s.other_series, s.unparsed, s.more_pages, s.listings) == (1, 1, 1, 7) and sorted(s.markets) == [A, B]
    s.on_listing(listing((C, T + 15000, T + 15900)), (T + 900 + 4 * 3600 + 1) * NS)
    assert sorted(s.markets) == [B, C]                                       # long over: forgotten


def test_a_listing_drives_the_subscription_of_the_next_market_on_the_connection_that_is_up():
    T = T0 // 900 * 900 + 900
    p, run, clock, sub = rig()
    series = roll.Series("SYN15M", sub)
    p.add_poller("kalshi_rest", None, 15_000, stream="kalshi_rest", handler=series.on_listing)
    put(p, "kalshi_rest", BASE + 1, "connected")
    put(p, "kalshi_rest", BASE + 2, payload=listing((A, T, T + 900)))
    go(p, clock, T0 + 1)
    assert sub.tickers() == [A] and sent(p, "kalshi") == []                  # no connection yet: its opener will name A
    assert [c[1] for c in run.calls if c[0] == "raw"] == ["kalshi_rest"]      # the same text went to the strategy's stream, untouched
    opened_with(p, clock, sub, [A], at=(T0 + 1) * NS - BASE + 1)
    go(p, clock, T0 + 2)
    assert sub.missing() == []
    put(p, "kalshi_rest", (T0 + 2) * NS + 1, payload=listing((A, T, T + 900), (B, T + 900, T + 1800)))
    go(p, clock, T0 + 3)
    assert [(c["params"]["channels"], c["params"]["market_tickers"], c["_connection"]) for c in sent(p, "kalshi")] == [([BOOK], [B], 1), ([TRADE], [B], 1)]
    put(p, "kalshi", (T0 + 3) * NS + 1, payload=ok(100, 5, 1, [A, B]))
    put(p, "kalshi", (T0 + 3) * NS + 2, payload=ok(101, 6, 1, [A, B]))
    put(p, "kalshi", (T0 + 3) * NS + 3, payload=kmsg(2, "orderbook_snapshot", sid=5, ticker=B, yes_dollars_fp=[], no_dollars_fp=[]))
    go(p, clock, T0 + 4)
    assert sub.missing() == [] and sub.report()["book_snapshots"]["without_one_now"] == [A] and run.hub.gaps == []
    # three minutes after A's close the listing no longer makes it wanted; nothing is sent to take it off
    put(p, "kalshi_rest", (T0 + 4) * NS + 1, payload=listing((A, T, T + 900), (B, T + 900, T + 1800)))
    go(p, clock, T0 + 5)
    series.on_listing(listing((B, T + 900, T + 1800)), (T + 900 + 181) * NS)
    assert sub.wanted == (B,) and sent(p, "kalshi") == []


# ------------------------------------------------------------------------------------------ the hourly ladder
def ladder_rows(event, close_s, open_s, strikes, series="SYNBTCD"):
    from kit import iso
    return [{"event_ticker": f"{series}-{event}", "ticker": f"{series}-{event}-T{k:.2f}", "floor_strike": float(k), "open_time": iso(open_s),
             "close_time": iso(close_s), "status": "active", "yes_bid_dollars": "0.5000"} for k in strikes]


def test_the_ladder_holds_the_strikes_around_every_level_in_every_event_closing_at_the_hours_in_question():
    H = T0 // 3600 * 3600 + 3600
    now = H - 1500
    grid = [48000 + 250 * i for i in range(17)]
    rows = (ladder_rows("H1", H, H - 3600, grid) + ladder_rows("D1", H, H - 86400, grid[::2]) + ladder_rows("H2", H + 3600, H, grid)
            + ladder_rows("H0", H - 3600, H - 7200, grid))
    lad = roll.Ladder("SYNBTCD", around=2)
    assert lad.query(now) == {"series_ticker": "SYNBTCD", "min_close_ts": H - 3600, "max_close_ts": H + 3600, "limit": 1000}
    lad.on_listing(json.dumps({"markets": rows + [{"ticker": "OTHER-1"}, {"ticker": "SYNBTCD-X", "floor_strike": "n/a"}]}), now * NS)
    assert lad.version == 1 and lad.event_of("SYNBTCD-H1-T50000.00") == "SYNBTCD-H1" and lad.event_of("nope") is None
    short = lambda ts: sorted(t.replace("SYNBTCD-", "").replace(".00", "") for t in ts)      # noqa: E731
    # a market closing a quarter of an hour before the hour, and one closing on it: both are priced by the events closing at H
    for closes in ([H - 900], [H], [H - 900, H]):
        assert short(lad.wanted(now, closes, [50010.0])) == ["D1-T49500", "D1-T50000", "D1-T50500", "D1-T51000",
                                                             "H1-T49750", "H1-T50000", "H1-T50250", "H1-T50500"]
    # a level exactly on a strike counts that strike as "at or below", as the rule's own window does
    assert short(lad.wanted(now, [H], [50000.0])) == short(lad.wanted(now, [H], [50010.0]))
    assert short(lad.wanted(now, [H], [49999.99]))[4:] == ["H1-T49500", "H1-T49750", "H1-T50000", "H1-T50250"]
    # two levels (the open market's strike and the index): the union; a level that is not known yet is passed over
    both = short(lad.wanted(now, [H], [50010.0, None, 50600.0]))
    assert [t for t in both if t.startswith("H1")] == ["H1-T49750", "H1-T50000", "H1-T50250", "H1-T50500", "H1-T50750", "H1-T51000"]
    assert [t for t in both if t.startswith("D1")] == ["D1-T49500", "D1-T50000", "D1-T50500", "D1-T51000", "D1-T51500"]
    # the next hour's event is not open yet (it opens at H): held once it is within the lead time, for a market that needs it
    assert lad.wanted(now, [H + 900], [50010.0]) == []
    assert short(lad.wanted(H - 100, [H + 900], [50010.0])) == ["H2-T49750", "H2-T50000", "H2-T50250", "H2-T50500"]
    assert short(lad.wanted(H - 100, [H, H + 900], [50010.0]))[4:] == ["H1-T49750", "H1-T50000", "H1-T50250", "H1-T50500", "H2-T49750", "H2-T50000", "H2-T50250", "H2-T50500"]
    assert lad.wanted(H, [H], [50010.0]) == []                               # an event that has closed is no longer held
    assert lad.wanted(now, [], [50010.0]) == [] and lad.wanted(now, [H], []) == []
    # at the edge of the ladder there are fewer strikes to hold, never an error
    assert short(lad.wanted(now, [H], [10.0]))[2:] == ["H1-T48000", "H1-T48250"] and short(lad.wanted(now, [H], [99999.0]))[2:] == ["H1-T51750", "H1-T52000"]


def test_a_strike_about_to_open_is_held_ahead_of_the_minute_the_rule_first_counts_it():
    H = T0 // 3600 * 3600 + 3600
    now = H - 1500
    rows = ladder_rows("H1", H, H - 3600, [49500, 49750, 50000, 50250, 50500, 50750]) + ladder_rows("H1", H, now + 60, [50100]) + ladder_rows("H1", H, now + 600, [50050])
    lad = roll.Ladder("SYNBTCD", around=2)
    lad.on_listing(json.dumps({"markets": rows}), now * NS)
    short = lambda ts: [t.replace("SYNBTCD-H1-T", "").replace(".00", "") for t in ts]         # noqa: E731
    # among the strikes open now: 49750 50000 | 50250 50500. Among those open within two minutes: 49750 50000 | 50100 50250.
    # Both windows are held, so the rule's ten are there whichever minute it reads; a strike opening later is not asked for yet.
    assert short(lad.wanted(now, [H], [50010.0])) == ["49750", "50000", "50100", "50250", "50500"]
    assert short(lad.wanted(now + 500, [H], [50010.0])) == ["49750", "50000", "50050", "50100", "50250"]


def test_the_listing_handed_to_the_rule_is_every_event_unfiltered_and_changes_only_when_the_listing_does():
    H = T0 // 3600 * 3600 + 3600
    now = H - 1500
    rows = ladder_rows("H1", H, H - 3600, [50000, 50250]) + ladder_rows("D1", H, H - 86400, [50000])
    lad = roll.Ladder("SYNBTCD")
    lad.on_listing(json.dumps({"markets": rows}), now * NS)
    got = lad.listing_rows()
    assert [sorted(r) for r in got] == [["close_time", "event_ticker", "floor_strike", "open_time", "ticker"]] * 3       # listing facts only: no price, no result
    assert {r["event_ticker"] for r in got} == {"SYNBTCD-H1", "SYNBTCD-D1"}                    # which event is the hour's ladder is the frozen code's to say
    lad.on_listing(json.dumps({"markets": rows}), (now + 60) * NS)
    assert lad.version == 1 and lad.listings == 2
    lad.on_listing(json.dumps({"markets": rows + ladder_rows("H1", H, now + 30, [50500])}), (now + 120) * NS)
    assert lad.version == 2 and len(lad.listing_rows()) == 4
    lad.on_listing("oops", (now + 180) * NS)
    assert lad.unparsed == 1 and lad.version == 2
    lad.on_listing(json.dumps({"markets": []}), (H + 3599) * NS)
    assert len(lad.strikes) == 4                                             # kept for an hour after the close ...
    lad.on_listing(json.dumps({"markets": []}), (H + 3601) * NS)
    assert lad.strikes == {} and lad.version == 3                            # ... then dropped


def test_the_ladders_wanted_strikes_follow_the_index_and_reach_the_connection():
    H = T0 // 3600 * 3600 + 3600
    now = H - 1500
    p, run, clock, sub = rig("kalshi_hourly", (BOOK,), stream=None)
    lad = roll.Ladder("SYNBTCD", sub, around=1)
    lad.on_listing(json.dumps({"markets": ladder_rows("H1", H, H - 3600, [49750, 50000, 50250, 50500])}), now * NS)
    lad.update(now, [H], [50010.0])
    assert sub.wanted == ("SYNBTCD-H1-T50000.00", "SYNBTCD-H1-T50250.00")
    up(p, "kalshi_hourly", BASE + 1, tickers=sub.tickers())
    put(p, "kalshi_hourly", BASE + 2, payload=subscribed(1, BOOK, 1))
    go(p, clock, T0 + 1)
    lad.update(now + 1, [H], [50260.0])                                      # the index moved up a strike
    assert [c["params"]["market_tickers"] for c in sent(p, "kalshi_hourly")] == [["SYNBTCD-H1-T50500.00"]]


def test_the_index_value_is_read_for_the_engines_own_use_only_from_an_index_message():
    raw = ('{"type":"cfbenchmarks_value","sid":1,"seq":1,"msg":{"index_id":"SYNIDX","received_at":1795948060000,'
           '"data":"{\\"type\\":\\"value\\",\\"id\\":\\"SYNIDX\\",\\"time\\":1795948060000,\\"value\\":49992.72}"},"sending_ts_ms":1795948060000}')
    assert roll.index_value(raw) == 49992.72
    assert roll.index_value('{"type":"cfbenchmarks_value","sid":1,"seq":2,"msg":{"data":{"value":"50001.5"}}}') == 50001.5
    for other in (kmsg(1), '{"type":"cfbenchmarks_value","msg":{"data":"{}"}}', '{"type":"cfbenchmarks_value","msg":{"data":{"value":0}}}', "junk",
                  '{"type":"cfbenchmarks_value_5hz","msg":{"value_usd":"50000"}}'):
        assert roll.index_value(other) is None
    assert live.INDEX_TYPE == "cfbenchmarks_value"
