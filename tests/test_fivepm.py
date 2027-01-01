"""The 5 pm exclusion (S1, the owner's option 4A of 22 December 2026), offline, on MADE-UP messages only.

Research's daily 5 pm study protects, on each New York close date from 2026-12-16 to 2027-03-09, the KXBTCD event
that closes at 17:00 New York (22:00 UTC), from its discovery on. Strategy A reads that event for its markets closing
at 21:15, 21:30, 21:45 and 22:00 UTC, and those four are excluded whole. Shown here: the instants and both ends of the
block; requests built around them; answers filtered before anything reads them (early discovery included); no
subscription, reconnection, resubscription or snapshot that names one; nothing of one in a record, a log, an exception
or a report; the first permitted market after the gap read whole; a cold start inside the gap; the eight-consecutive-
market gate broken by the excluded hour and met again only by eight consecutive markets after it; and the previews and
authorizations that show and bind the policy. Every market, event and strike named here is made up.
"""
import json
import os
import sqlite3
import zoneinfo
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal as D

import pytest
from kit import MS, NS
from test_pump import FakeWs, Hand, reader, said
from test_reads import client, control

from kalshi_trading import fivepm, guards, permissions
from kalshi_trading import ledger as L
from kalshi_trading.exchange import ExchangeError
from kalshi_trading.modes import pilot, pilot_live, series, shadow, standin
from kalshi_trading.modes import series_rehearsal as sr
from kalshi_trading.money import TickTable
from kalshi_trading.strategy_a import ladder, live, pump, roll, sources
from kalshi_trading.strategy_a import lookback



@pytest.fixture(autouse=True)
def _lookback_lifted(monkeypatch):
    """These made-up worlds open the pilot's sources seconds before its market, so no look-back of the frozen rule could
    be covered there (`strategy_a/lookback.py`, tested on its own in `test_lookback.py`). It is lifted here, and nothing
    else, so that the rest of the pilot's path is exercised."""
    monkeypatch.setattr(lookback, "REQUIRED", {})

def utc(y, mo, d, h=0, mi=0, s=0) -> int:
    return int(datetime(y, mo, d, h, mi, s, tzinfo=timezone.utc).timestamp())


def iso(s: int) -> str:
    return datetime.fromtimestamp(s, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


DAY = utc(2027, 1, 5)                                   # an affected New York close date, after the protected December window
P = DAY + 22 * 3600                                     # its protected instant: 17:00 New York, 22:00 UTC


# ------------------------------------------------------------------------------------------ the instants
def test_the_protected_instants_are_17_new_york_on_each_close_date_of_the_block_and_no_other():
    ny = zoneinfo.ZoneInfo("America/New_York")
    d, n = date(2026, 12, 16), 0
    while d <= date(2027, 3, 9):
        p = int(datetime(d.year, d.month, d.day, 17, tzinfo=ny).timestamp())
        assert p in fivepm.CLOSES and datetime.fromtimestamp(p, timezone.utc).hour == 22 and fivepm.protected_close(p)
        d, n = d + timedelta(days=1), n + 1
    assert n == len(fivepm.CLOSES) == 84
    # both ends of the block, and the days just outside it
    assert fivepm.protected_close(utc(2026, 12, 16, 22)) and fivepm.protected_close(utc(2027, 3, 9, 22))
    assert not fivepm.protected_close(utc(2026, 12, 15, 22)) and not fivepm.protected_close(utc(2027, 3, 10, 22))
    assert (fivepm.BLOCK_START_S, fivepm.BLOCK_END_S) == (utc(2026, 12, 16), utc(2027, 3, 10))
    assert all(fivepm.BLOCK_START_S <= p < fivepm.BLOCK_END_S for p in fivepm.CLOSES)
    # every other hour of an affected day is free; daylight time begins on 14 March 2027, after the block
    assert [h for h in range(24) if fivepm.protected_close(DAY + 3600 * h)] == [22]
    assert int(datetime(2027, 3, 14, 17, tzinfo=ny).timestamp()) == utc(2027, 3, 14, 21) and not fivepm.protected_close(utc(2027, 3, 14, 21))
    # whether an instant is protected never depends on today's date: the end of the block gives no right to look back
    assert fivepm.protected_close(utc(2026, 12, 16, 22)) is True
    assert "not opened by the end of the block" in fivepm.statement()["never"]


@pytest.mark.parametrize("day", [utc(2026, 12, 16), DAY, utc(2027, 3, 9)])
def test_strategy_a_loses_exactly_the_four_markets_that_read_a_protected_event(day):
    excluded = [c for c in range(day, day + 86_400 + 1, 900) if fivepm.market_excluded(c)]
    assert excluded == [day + 21 * 3600 + 900 * i for i in (1, 2, 3, 4)]             # 21:15, 21:30, 21:45 and 22:00 UTC
    assert {fivepm.ladder_hour(c) for c in excluded} == {day + 22 * 3600}
    assert not fivepm.market_excluded(day + 21 * 3600) and not fivepm.market_excluded(day + 22 * 3600 + 900)   # 21:00 and 22:15 are not
    for free in (utc(2026, 12, 15), utc(2027, 3, 10)):
        assert not any(fivepm.market_excluded(c) for c in range(free, free + 86_400, 900))
    assert len(fivepm.excluded_closes(fivepm.BLOCK_START_S, fivepm.BLOCK_END_S)) == 4 * 84


# ------------------------------------------------------------------------------------------ requests
def test_a_listing_is_asked_around_each_protected_instant_and_the_client_refuses_one_that_is_not(tmp_path):
    p = fivepm.Policy()
    q = {"series_ticker": "KXBTCD", "min_close_ts": P - 7200, "max_close_ts": P + 3600, "limit": 1000}
    asks = p.narrow(q)
    assert asks == [dict(q, max_close_ts=P - 1), dict(q, min_close_ts=P + 1)]
    assert not any(fivepm.protected_closes(a["min_close_ts"], a["max_close_ts"]) for a in asks)   # neither reading of a bound reaches P
    assert p.narrow(dict(q, min_close_ts=P, max_close_ts=P)) == []                                  # [P, P]: nothing at all is asked
    assert p.narrow(dict(q, min_close_ts=P, max_close_ts=P + 7200)) == [dict(q, min_close_ts=P + 1, max_close_ts=P + 7200)]
    two = p.narrow(dict(q, min_close_ts=P - 3600, max_close_ts=P + 86_400 + 3600))                  # two days: cut at each instant
    assert [(a["min_close_ts"], a["max_close_ts"]) for a in two] == [(P - 3600, P - 1), (P + 1, P + 86_399), (P + 86_401, P + 86_400 + 3600)]
    free = dict(q, min_close_ts=P - 7200, max_close_ts=P - 3600)
    assert p.narrow(free) == [free] and p.narrow({"series_ticker": "KXBTC15M", "min_close_ts": P - 900}) == [{"series_ticker": "KXBTC15M", "min_close_ts": P - 900}]
    with pytest.raises(fivepm.Excluded, match="must bound its close times"):
        p.narrow({"series_ticker": "KXBTCD", "min_close_ts": P - 7200})
    with pytest.raises(fivepm.Excluded, match="names a protected event"):
        p.narrow({"event_ticker": "KXBTCD-27JAN0517"})
    assert p.report()["counts"]["listing_requests_narrowed"] == 4
    # however the series or the event is written: another case, or among other series
    assert p.narrow(dict(q, series_ticker="kxbtcd")) == [dict(q, series_ticker="kxbtcd", max_close_ts=P - 1), dict(q, series_ticker="kxbtcd", min_close_ts=P + 1)]
    with pytest.raises(fivepm.Excluded, match="must bound"):
        p.narrow({"series_ticker": "KXBTC15M,KXBTCD"})
    for name in ("kxbtcd-27jan0517", "KXBTCD-27Jan0517-T96000"):
        with pytest.raises(fivepm.Excluded):
            p.narrow({"tickers": name})
    assert fivepm.DEFAULT.market_named_excluded("kxbtc15m-27jan051630-30")
    # The client, the last step before the host: none of these leaves the machine; the narrowed requests would.
    c, tr = client((200, b'{"markets":[],"cursor":""}'), (200, b'{"markets":[],"cursor":""}'))
    released = L.Ledger(control(tmp_path), readonly=True)
    for bad in (q, dict(q, min_close_ts=P), dict(q, max_close_ts=P), {"series_ticker": "KXBTCD"}, {"event_ticker": "KXBTCD-27JAN0517"},
                {"tickers": "KXBTCD-27JAN0617-T97000"}, {"tickers": "KXBTCD-27MAR0917-T97000"}):
        with pytest.raises(fivepm.Excluded):
            c.markets_text(bad, control_ledger=released)
    for name in ("KXBTCD-27JAN0517-T97000", "KXBTCD-27MAR0917-T97000"):
        with pytest.raises(fivepm.Excluded):
            c.candles_text([name], P - 3600, P - 60, control_ledger=released)      # never a later candle request for a protected strike
        with pytest.raises(fivepm.Excluded):
            c.get_market(name)
        with pytest.raises(fivepm.Excluded):
            sources.market_subscribe("orderbook_delta", ["KXBTCD-27JAN0516-T97000", name], 2)
    assert tr.calls == []
    for a in asks:
        c.markets_text(a, control_ledger=released)
    assert len(tr.calls) == 2 and all("max_close_ts=" in path for _, _, path, _ in tr.calls)
    # the names of the next and the previous day's events, and 16:00 New York, are not protected
    sources.market_subscribe("orderbook_delta", ["KXBTCD-27JAN0516-T97000", "KXBTCD-27MAR1017-T1", "KXBTCD-26DEC1517-T1"], 2)
    released.close()


# ------------------------------------------------------------------------------------------ answers
def ladder_rows(*events, strikes=(96000, 96250)):
    return [{"ticker": f"{ev}-T{k}", "event_ticker": ev, "floor_strike": k, "open_time": iso(close - 7200), "close_time": iso(close),
             "yes_bid_dollars": "0.4200", "last_price_dollars": "0.4300"} for ev, close in events for k in strikes]


def test_a_ladder_answer_loses_the_protected_event_before_anything_reads_it_and_one_that_cannot_be_told_is_refused():
    p = fivepm.Policy()
    plain = json.dumps({"markets": ladder_rows(("KXBTCD-27JAN0516", P - 3600), ("KXBTCD-27JAN0518", P + 3600)), "cursor": "c1"})
    assert p.ladder_listing(plain) is plain                                       # nothing protected: the exchange's own text, untouched
    # Early discovery: the event is listed hours ahead, priced; its records go, the rest stays, the cursor stays.
    early = json.dumps({"markets": ladder_rows(("KXBTCD-27JAN0516", P - 3600), ("KXBTCD-27JAN0517", P), ("KXBTCD-27JAN0518", P + 3600)), "cursor": "c1"})
    kept = json.loads(p.ladder_listing(early))
    assert kept["cursor"] == "c1" and [m["event_ticker"] for m in kept["markets"]] == ["KXBTCD-27JAN0516"] * 2 + ["KXBTCD-27JAN0518"] * 2
    # by its close time alone (a name in another form), and by its name alone: either sign excludes, and a disagreement is counted
    odd = json.dumps({"markets": ladder_rows(("KXBTCD-ODDNAME", P)) + ladder_rows(("KXBTCD-27JAN0517", P + 60)), "cursor": ""})
    assert json.loads(p.ladder_listing(odd))["markets"] == []
    assert p.counts["names_and_close_times_that_disagree"] == 4
    # the event learned from its close time is recognized in a later stream message, which never names its date
    assert p.message('{"type":"orderbook_delta","msg":{"market_ticker":"KXBTCD-ODDNAME-T96000"}}') is None
    assert p.message('{"type":"orderbook_delta","msg":{"market_ticker":"KXBTCD-27JAN0516-T96000"}}') is not None
    # No safe determination: an answer that is not one, or a record of the series with no close time to read, is refused whole.
    for bad in ("not json", "[]", '{"markets": {}}', json.dumps({"markets": [dict(ladder_rows(("KXBTCD-27JAN0516", P - 3600))[0], close_time=None)]}),
                json.dumps({"markets": ["KXBTCD-27JAN0516-T1"]})):
        assert p.ladder_listing(bad) is None
    c = p.report()["counts"]
    assert c["listing_records_discarded"] == 2 + 4 and c["listing_answers_refused"] == 5 and c["messages_discarded"] == 1
    text = json.dumps(p.report())                                                 # counts only: no event, strike or value named
    assert "KXBTCD-" not in text and "96000" not in text and "0.42" not in text


def test_strategy_a_s_listing_loses_its_four_excluded_markets_and_their_messages_and_names_are_screened_too():
    p = fivepm.Policy()
    closes = [DAY + 21 * 3600 + 900 * i for i in range(6)]                      # 21:00 ... 22:15
    rows = [{"ticker": f"SYNPIPE-Q{i}", "event_ticker": f"SYNPIPE-Q{i}", "open_time": iso(c - 900), "close_time": iso(c), "floor_strike": 50000.5}
            for i, c in enumerate(closes)]
    out = json.loads(p.series_listing(json.dumps({"markets": rows, "cursor": ""})))
    assert [m["ticker"] for m in out["markets"]] == ["SYNPIPE-Q0", "SYNPIPE-Q5"]
    assert p.counts["fifteen_minute_markets_excluded"] == 4
    p.series_listing(json.dumps({"markets": rows, "cursor": ""}))                 # seen again: counted once
    assert p.counts["fifteen_minute_markets_excluded"] == 4
    assert p.message('{"type":"orderbook_snapshot","msg":{"market_ticker":"SYNPIPE-Q2"}}') is None
    assert p.message('{"type":"orderbook_snapshot","msg":{"market_ticker":"SYNPIPE-Q5"}}') is not None
    assert p.names(["SYNPIPE-Q1", "SYNPIPE-Q5", "KXBTCD-27JAN0517-T1"]) == ["SYNPIPE-Q5"] and p.counts["subscription_names_withheld"] == 2
    assert p.series_listing(json.dumps({"markets": [dict(rows[0], close_time="")]})) is None                 # no close time: refused whole
    # The series itself never takes one in, whatever reaches it: defense in depth behind the screen.
    s = roll.Series("SYNPIPE")
    s.on_listing(json.dumps({"markets": rows, "cursor": ""}), (closes[0] - 1000) * NS)
    assert sorted(s.markets) == ["SYNPIPE-Q0", "SYNPIPE-Q5"] and s.excluded == 4
    assert [m["ticker"] for m in s.coming(closes[0] - 1000, 9)] == ["SYNPIPE-Q0", "SYNPIPE-Q5"]
    # the published-candle poller's answers: a protected strike's candles go, and an answer to a request naming one is refused
    ans = json.dumps({"asked": {"market": "SYNPIPE-Q0", "tickers": ["KXBTCD-27JAN0516-T1"]},
                      "answer": {"markets": [{"market_ticker": "KXBTCD-27JAN0516-T1", "candlesticks": []},
                                             {"market_ticker": "KXBTCD-27JAN0517-T1", "candlesticks": [{"yes_bid": {"close_dollars": "0.42"}}]}]}})
    assert [m["market_ticker"] for m in json.loads(p.candles(ans))["answer"]["markets"]] == ["KXBTCD-27JAN0516-T1"]
    assert p.candles(json.dumps({"asked": {"tickers": ["KXBTCD-27JAN0517-T1"]}, "answer": {"markets": []}})) is None
    assert p.candles("{}") == "{}"


def test_the_listing_poll_asks_around_the_instant_and_filters_every_page_before_the_pager_reads_it(tmp_path, monkeypatch):
    monkeypatch.delenv("KT_OFFLINE")                                              # sockets stay forbidden by conftest; the exchange here is a fake
    monkeypatch.setattr(roll, "paged", roll.paged)                                # restored after the test whatever happens

    class Api:
        def __init__(self, rows):
            self.rows, self.calls = rows, []

        def markets_text(self, query, *, control_ledger=None):
            permissions.shown(control_ledger)
            fivepm.refuse_request(query)                                          # as the client does
            self.calls.append(dict(query))
            # an exchange that answers with everything it lists, the protected event included (as if a bound were read loosely)
            page = 1 if query.get("cursor") else 0
            return json.dumps({"markets": self.rows[page::2], "cursor": "" if page else "next"})
    path = control(tmp_path)
    p = fivepm.Policy()
    api = Api(ladder_rows(("KXBTCD-27JAN0521", P - 3600), ("KXBTCD-27JAN0517", P), ("KXBTCD-27JAN0523", P + 3600)))
    fetch = live.listing_fetch(path, api, lambda: roll.Ladder("KXBTCD").query(P - 3600 + 5), pages=True, policy=p)
    seen = []
    real = roll.paged
    roll.paged = lambda f, q, **kw: real(lambda one: seen.append(f(one)) or seen[-1], q, **kw)     # what the pager reads
    try:
        text = fetch()
    finally:
        roll.paged = real
    assert [(q["min_close_ts"], q["max_close_ts"]) for q in api.calls if not q.get("cursor")] == [(P - 3600, P - 1), (P + 1, P + 3600)]
    assert "KXBTCD-27JAN0517" not in text and all("KXBTCD-27JAN0517" not in t for t in seen)
    assert sorted({m["event_ticker"] for m in json.loads(text)["markets"]}) == ["KXBTCD-27JAN0521", "KXBTCD-27JAN0523"]
    # an answer that cannot be told apart is a failed read, discarded unread; its error names nothing
    api.rows = [dict(r, close_time=None) for r in api.rows]
    with pytest.raises(ExchangeError, match="could not be classified safely") as e:
        fetch()
    assert "KXBTCD-" not in str(e.value)
    # the 15-minute series' listing on the same poller loses its excluded markets
    rows = [{"ticker": f"KXBTC15M-Q{i}", "open_time": iso(P - 900 * (i + 1)), "close_time": iso(P - 900 * i)} for i in range(6)]

    class One:
        def markets_text(self, query, *, control_ledger=None):
            return json.dumps({"markets": rows, "cursor": ""})
    got = live.listing_fetch(path, One(), lambda: {"series_ticker": "KXBTC15M", "min_close_ts": P - 6000, "max_close_ts": P}, policy=p)()
    assert [m["ticker"] for m in json.loads(got)["markets"]] == ["KXBTC15M-Q4", "KXBTC15M-Q5"]      # 21:00 and 20:45 kept; 21:15-22:00 gone
    # and the published-candle poller never asks for a protected strike
    asked = {"market": "M", "tickers": ["KXBTCD-27JAN0517-T96000"], "start_ts": P - 3600, "end_ts": P - 60, "round": 1}
    with pytest.raises(guards.IsolationError, match="never asked for"):
        live.ladder_candle_fetch(path, api, lambda: asked, policy=p)()


# ------------------------------------------------------------------------------------------ records
def test_the_ladder_record_never_holds_a_protected_strike_and_the_candle_check_never_asks_for_one(tmp_path):
    st = ladder.QuoteStore(str(tmp_path / "ladder.db"))
    prot = "KXBTCD-27JAN0517-T96000"
    with pytest.raises(fivepm.Excluded):
        st.put_quotes(P - 600, {prot: ("0.4000", "0.5000", "two-sided")}, 1)
    with pytest.raises(fivepm.Excluded):
        st.put_trail(prot, P - 600, [], 0)
    read = {"market": "SYNPIPE-Q1", "minute": P - 600, "hour": P, "strike": 96000.0, "event": "KXBTCD-27JAN0517", "read": [[prot, 96000.0]],
            "below": 1, "whole": True, "unknown": {}, "problem": None, "young": []}
    with pytest.raises(fivepm.Excluded, match="protected hour"):
        st.put_read(read)
    with pytest.raises(fivepm.Excluded):
        st.put_read(dict(read, hour=P + 3600))                                    # named, whatever hour it is filed under
    got = st.put_candles([{"ticker": prot, "end_period_ts": P - 600, "yes_bid": {"close_dollars": "0.40"}, "yes_ask": {"close_dollars": "0.50"}}], P)
    assert got["refused_as_protected"] == 1 and got["stored"] == 0
    st.flush()
    for table in [r[0] for r in st.db.execute("SELECT name FROM sqlite_master WHERE type='table'")]:
        assert st.db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] == 0, table
    st.close()
    # Coverage never reads a row that looks to a protected hour (no such row is expected: its market is excluded).
    cov = ladder.Coverage(roll.Ladder("KXBTCD"), None)
    assert cov.on_row({"ticker": "SYNPIPE-Q1", "t_s": P - 600, "hourly_close_s": P, "minute_read_end_s": P - 600, "strike_from_the_frame": 96000.0}) is None
    assert cov.counts["rows_of_a_protected_hour_not_read"] == 1
    # The ladder holds none of its records, and never wants its hour, whatever closes it is given.
    lad = roll.Ladder("KXBTCD")
    lad.on_listing(json.dumps({"markets": ladder_rows(("KXBTCD-27JAN0517", P), ("KXBTCD-27JAN0518", P + 3600))}), (P - 3000) * NS)
    assert {m["event"] for m in lad.strikes.values()} == {"KXBTCD-27JAN0518"} and lad.protected_records == 2
    assert lad.wanted(P - 3000, [P - 2700, P - 1800, P + 900], [96100.0]) == sorted(t for t in lad.strikes)
    assert lad.wanted(P - 3000, [P - 2700, P], [96100.0]) == []
    assert lad.queries(P - 3000) == [{"series_ticker": "KXBTCD", "min_close_ts": P - 3600, "max_close_ts": P - 1, "limit": 1000},
                                     {"series_ticker": "KXBTCD", "min_close_ts": P + 1, "max_close_ts": P + 3600, "limit": 1000}]


def test_a_message_naming_a_protected_event_is_discarded_in_the_reader_s_own_thread_before_the_inbox():
    p = fivepm.Policy()
    clock = Hand()
    ws = FakeWs('{"type":"orderbook_delta","sid":1,"seq":1,"msg":{"market_ticker":"KXBTCD-27JAN0516-T1"}}',
                '{"type":"orderbook_delta","sid":1,"seq":2,"msg":{"market_ticker":"KXBTCD-27JAN0517-T1","price_dollars":"0.42"}}',
                '{"type":"orderbook_delta","sid":1,"seq":3,"msg":{"market_ticker":"KXBTCD-27JAN0516-T2"}}')
    r, inbox, waits, opened = reader([ws], clock=clock)
    r.screen = p.message
    r._loop()
    got = said(inbox)
    assert [x[0] for x in got] == ["connected", "raw", "raw", "closed"] and all("27JAN0517" not in str(x) for x in got)
    assert r.screened_out == 1 and p.counts["messages_discarded"] == 1
    # The discarded message leaves a gap in the numbering (seq 1, then 3): the connection's books are distrusted as at any gap.
    assert [json.loads(x[2])["seq"] for x in got if x[0] == "raw"] == [1, 3]


# ------------------------------------------------------------------------------------------ a whole evening through the runner
OPEN = DAY + 20 * 3600                                  # 20:00 UTC: the first of ten markets opens; they close 20:15 ... 22:30
EVENTS = {"SYNLAD-X21": (DAY + 21 * 3600, DAY + 19 * 3600), "SYNLAD-X22": (P, DAY + 20 * 3600), "SYNLAD-X23": (DAY + 23 * 3600, DAY + 21 * 3600)}
GRID = [47500 + 250 * i for i in range(21)]
MARKETS = [f"{standin.SERIES}-{chr(65 + i)}" for i in range(10)]
EXCLUDED = MARKETS[4:8]                                 # closing 21:15, 21:30, 21:45 and 22:00
SCRIPT = {60: ("yes", "0.55", "0.60")}                  # each market's rule decides once, a minute in


def evening(t0=OPEN, n=10):
    """The stand-in's markets from `t0`, with the stream an exchange sends to a connection that never subscribed to
    an excluded market: none of theirs, numbered without a gap. The listing still shows them, as the exchange does."""
    sc = standin.series_scenario(n, t0_s=t0)
    ws, seq = [], 0
    for at, conn, raw in sc["kalshi_ws"]:
        if any(f'"{t}"' in raw for t in EXCLUDED):
            continue
        seq += 1
        d = json.loads(raw)
        d["seq"] = seq
        ws.append([at, conn, json.dumps(d)])
    first, last = int(min(e[0] for e in ws)), int(max(e[0] for e in ws))
    for n, at in enumerate(range(first, last + 1), start=1):                      # the index, once a second, as on the live stream
        ws.append([at + 0.1, 1, json.dumps({"type": live.INDEX_TYPE, "sid": 7, "seq": n, "msg": {"index_id": "SYNIDX", "data": {"value": "50000.75"}}})])
    sc["kalshi_ws"] = sorted(ws, key=lambda e: e[0])
    return sc


class EveningCore(standin.ScriptedCore):
    """The stand-in, saying of each second which hour of the ladder it looks to and the strike its window is taken around."""

    def step(self, ts):
        fresh = self.stepped is None or ts // 1000 > self.stepped
        rows = super().step(ts)
        if rows and fresh:
            for ticker, r in rows.items():
                r.update(hourly_close_s=fivepm.ladder_hour(self.markets[ticker][1]), minute_read_end_s=ts // 1000 // 60 * 60,
                         strike_from_the_frame=None if r["second"] < 3 else 50000.0, has_ladder=True)
        return rows


class Ladder:
    """The exchange's side of the hourly ladder, made up: three events (closing 21:00, 22:00 and 23:00 UTC), whose
    names carry no date; the listing answers EVERY event whatever was asked, the protected one included and priced
    (an exchange that shows it ahead of time); a snapshot of every strike a connection has just been told it carries.
    With `unasked_at`, the exchange also sends, once, a change of a protected strike no one asked for. A request for
    fresh books (`get_snapshot`) is answered with a snapshot of each strike it names, unless `resnap` is off; a new
    connection is made when the engine asks for one."""

    def __init__(self, r, *, unasked_at=None, resnap=True):
        self.r, self.play, self.a, self.unasked_at, self.resnap = r, r.play, r.a, unasked_at, resnap
        self.strikes = {f"{ev}-T{k}": {"event": ev, "strike": k, "close_s": c, "open_s": o} for ev, (c, o) in EVENTS.items() for k in GRID}
        self.gen, self.seq, self.snapped = 0, 0, set()
        self.listings = 0
        self.seen, self.drops = 0, 0                     # commands already answered; reconnections the engine asked for
        self.asked: list = []                            # the markets each request for fresh books named
        self.resnapped = 0

    def book(self, t):
        bid = D("0.90") - D("0.04") * GRID.index(self.strikes[t]["strike"])
        return {"market_ticker": t, "yes_dollars_fp": [[f"{bid:.4f}", "10.00"]], "no_dollars_fp": [[f"{D(1) - bid - D('0.04'):.4f}", "10.00"]]}

    def listing(self):
        return json.dumps({"markets": [{"ticker": t, "event_ticker": m["event"], "floor_strike": m["strike"], "open_time": iso(m["open_s"]),
                                        "close_time": iso(m["close_s"]), "yes_bid_dollars": "0.4200"} for t, m in self.strikes.items()], "cursor": ""})

    def __call__(self, r, s):
        base, play, out = s * NS, self.play, []
        if s == r.first_s:
            self.gen = 1
            play.up("kalshi_hourly", base - 900 * MS, 1)
            play.up("kalshi_hourly_rest", base - 899 * MS)
            play.up("kalshi_hourly_candles", base - 898 * MS)
        if s == r.first_s or s % 60 == 10:
            play.put("kalshi_hourly_rest", base - 850 * MS, self.listing())
            self.listings += 1
        drops = sum(1 for e in self.a.pump.log if e["source"] == "kalshi_hourly" and e["what"] == "dropped")
        if drops > self.drops:                                                  # the engine asked for a new connection
            self.drops = drops
            play.down("kalshi_hourly", base - 501 * MS, self.gen, "dropped by the engine")
            self.gen, self.seq, self.snapped = self.gen + 1, 0, set()
            play.up("kalshi_hourly", base - 500 * MS, self.gen)
        sub = self.a.subs["kalshi_hourly"]
        fresh = []
        for c in play.commands[self.seen:]:
            if c["source"] == "kalshi_hourly" and c["cmd"].get("cmd") == "update_subscription" and c["connection"] == self.gen:
                self.asked.append(list(c["cmd"]["params"]["market_tickers"]))
                fresh += c["cmd"]["params"]["market_tickers"] if self.resnap else []
        self.seen = len(play.commands)
        if sub.gen == self.gen:
            for n, t in enumerate(sorted(sub.ever["orderbook_delta"] - self.snapped) + fresh):
                out.append((base - 550 * MS + n, self.book(t), "orderbook_snapshot"))
                self.snapped.add(t)
            self.resnapped += len(fresh)
        if s == self.unasked_at:
            out.append((base - 400 * MS, {"market_ticker": "SYNLAD-X22-T50000", "side": "yes", "price_dollars": "0.5000", "delta_fp": "1.00"}, "orderbook_delta"))
        if self.unasked_at is not None and s == self.unasked_at + 1 and self.snapped:   # the next message on that connection shows the gap
            t = sorted(self.snapped)[0]
            bid = D("0.90") - D("0.04") * GRID.index(self.strikes[t]["strike"])
            out.append((base - 400 * MS, {"market_ticker": t, "side": "yes", "price_dollars": f"{bid:.4f}", "delta_fp": "1.00"}, "orderbook_delta"))
        for stamp, msg, kind in sorted(out, key=lambda x: x[0]):
            self.seq += 1
            play.put("kalshi_hourly", stamp, json.dumps({"type": kind, "sid": 1, "seq": self.seq, "msg": msg}), gen=self.gen)


def rehearse(tmp_path, *, from_s=None, unasked_at=None, until_s=OPEN + 9000 + 200):
    state = tmp_path / "state"
    store = ladder.QuoteStore(str(state / "shadow" / "ladder.db"))
    core = EveningCore(SCRIPT)
    status = str(tmp_path / "status.json")
    r = sr.Rehearsal(evening(), core=core, view=lambda market: standin.ScriptedView(market, core), series=standin.SERIES, label="TEST", phase="paper",
                     state_dir=str(state), sim=sr.InlineSim(core.worker), fees=sr._rehearsal_fees(standin.SERIES), ticks=TickTable.linear_cent(),
                     also_readers=("kalshi_hourly",), also_pollers=("kalshi_hourly_rest", "kalshi_hourly_candles"), ladder_series="SYNLAD",
                     ladder_store=store, from_s=from_s, status_path=status)
    world = Ladder(r, unasked_at=unasked_at)
    out = r.run_all(world, until_s=until_s)
    r.a.write_status(until_s + 10_000)
    store.flush()
    return out, r, core, world, store, status


def nothing_protected_anywhere(r, core, store, status_path, out, *, names=("SYNLAD-X22", *EXCLUDED)):
    """No record, status, log or report of the run names the protected event or an excluded market."""
    texts = {"status": open(status_path).read(), "out": json.dumps(out, default=str), "pump_log": json.dumps(list(r.a.pump.log), default=str),
             "core_slow": json.dumps(core.slow, default=str), "commands": json.dumps(r.play.commands, default=str)}
    for table in [x[0] for x in store.db.execute("SELECT name FROM sqlite_master WHERE type='table'")]:
        texts[f"ladder.db:{table}"] = json.dumps([list(row) for row in store.db.execute(f"SELECT * FROM {table}")], default=str)
    for name, text in texts.items():
        for n in names:
            assert n not in text, (name, n)
    assert all(t not in core.markets for t in EXCLUDED)                            # the strategy process never learned of them
    # every file the run wrote: records, journals, the status, the ladder's database and its write-ahead log
    root = os.path.dirname(status_path)
    files = [os.path.join(d, f) for d, _, fs in os.walk(root) for f in fs]
    assert any(f.endswith("ladder.db") for f in files) and len(files) > 3
    for f in files:
        data = open(f, "rb").read()
        for n in names:
            assert n.encode() not in data, (f, n)


def test_an_affected_evening_runs_every_permitted_market_and_nothing_of_the_protected_event(tmp_path):
    out, r, core, world, store, status = rehearse(tmp_path)
    # The four excluded markets: never begun, never subscribed, never handed to the strategy process; nothing in their place.
    assert [m["ticker"] for m in out["markets"]] == MARKETS[:4] + MARKETS[8:] and out["counts"]["markets_begun"] == 6
    five = out["five_pm_exclusion"]["counts"]
    assert five["fifteen_minute_markets_excluded"] == 4 and five["listing_records_discarded"] > 0 and five["messages_discarded"] == 0
    assert five["subscription_names_withheld"] == 0                                # nothing ever had to be withheld: it was never wanted
    assert out["five_pm_exclusion"]["ladder_records_not_held"] == 0                 # nothing reached the ladder: the screen had it first
    assert all(set(json.dumps(c)).isdisjoint(set()) or all(t not in json.dumps(c) for t in EXCLUDED) for c in out["subscription_commands"])
    # The ladder handed to the rule never held the protected event, at any listing; the 21:00 and 23:00 events were held whole.
    handed = [m["markets"] for kind, m in core.slow if kind == "ladder_listing"]
    assert handed and all(row["event_ticker"] != "SYNLAD-X22" for markets in handed for row in markets)
    assert {row["event_ticker"] for markets in handed for row in markets} == {"SYNLAD-X21", "SYNLAD-X23"}
    # Reads only of the free hours; the first market after the gap (22:15) was read whole from its first minute and decided.
    reads = store.reads()
    assert {x["hour_s"] for x in reads} == {DAY + 21 * 3600, DAY + 23 * 3600}
    first_after = {m["ticker"]: m for m in out["markets"]}[MARKETS[8]]
    assert first_after["inputs"]["seen_from_open"] is True and first_after["first_listed_after_its_open"] is False
    assert first_after["inputs"]["seconds_the_ladder_read_was_judged"] == first_after["inputs"]["seconds_the_ladder_read_was_whole"] == 897
    assert first_after["orders_decided_by_the_rule"] == 1 and first_after["inputs"]["seconds_the_feed_was_unhealthy"] == 0
    assert all(x["whole"] for x in reads if x["market"] == MARKETS[8])
    # The markets before the gap are untouched by it.
    for m in out["markets"][:4]:
        assert m["orders_decided_by_the_rule"] == 1 and m["inputs"]["seconds_the_ladder_read_was_whole"] == 897
    nothing_protected_anywhere(r, core, store, status, out)
    store.close()


def test_an_unasked_message_of_the_protected_event_is_discarded_and_the_gap_it_leaves_is_mended_with_fresh_permitted_books(tmp_path):
    """D5 under the 5 pm policy: the discarded message leaves a break in the numbering; the engine asks for fresh books
    on the same connection, naming only strikes it carries and the policy allows, and the books return with them."""
    at = OPEN + 9000 - 2400                                                       # 21:50, inside the gap: the 23:00 strikes are carried
    out, r, core, world, store, status = rehearse(tmp_path, unasked_at=at)
    five = out["five_pm_exclusion"]["counts"]
    assert five["messages_discarded"] == 1 and out["pump"]["messages_screened_out"] == 1
    assert out["hourly_ladder"]["numbering_breaks"] == 1                          # the gap was seen, as every gap is
    assert not any(e["source"] == "kalshi_hourly" and e["what"] == "dropped" for e in r.a.pump.log) and world.gen == 1   # no new connection
    assert len(world.asked) == 1 and world.asked[0] and world.resnapped == len(world.asked[0])
    carried = set(r.play.named[("kalshi_hourly", 1)]) | {t for c in r.play.commands if c["source"] == "kalshi_hourly" and c["cmd"]["cmd"] == "subscribe"
                                                         for t in c["cmd"]["params"].get("market_tickers") or []}
    assert set(world.asked[0]) <= carried and all("SYNLAD-X22" not in t for t in world.asked[0])
    rec = out["subscriptions"]["kalshi_hourly"]["recoveries"]
    assert [(x["connection"], x["result"]) for x in rec] == [(1, "fresh books on the same connection")]
    first_after = {m["ticker"]: m for m in out["markets"]}[MARKETS[8]]
    assert first_after["inputs"]["seconds_the_ladder_read_was_whole"] == 897 and first_after["orders_decided_by_the_rule"] == 1
    nothing_protected_anywhere(r, core, store, status, out)
    store.close()


def test_when_fresh_books_do_not_come_the_engine_asks_for_a_new_connection_that_names_only_permitted_strikes(tmp_path):
    """D5's bound: the request is not answered, so the engine ends the connection 10 s after the break; the new one
    opens naming only permitted strikes, and every snapshot after it is of one."""
    at = OPEN + 9000 - 2400
    state = tmp_path / "state"
    store = ladder.QuoteStore(str(state / "shadow" / "ladder.db"))
    core = EveningCore(SCRIPT)
    status = str(tmp_path / "status.json")
    r = sr.Rehearsal(evening(), core=core, view=lambda market: standin.ScriptedView(market, core), series=standin.SERIES, label="TEST", phase="paper",
                     state_dir=str(state), sim=sr.InlineSim(core.worker), fees=sr._rehearsal_fees(standin.SERIES), ticks=TickTable.linear_cent(),
                     also_readers=("kalshi_hourly",), also_pollers=("kalshi_hourly_rest", "kalshi_hourly_candles"), ladder_series="SYNLAD",
                     ladder_store=store, status_path=status)
    world = Ladder(r, unasked_at=at, resnap=False)
    out = r.run_all(world, until_s=OPEN + 9000 + 200)
    r.a.write_status(OPEN + 9000 + 200 + 10_000)
    store.flush()
    dropped = [e for e in r.a.pump.log if e["source"] == "kalshi_hourly" and e["what"] == "dropped"]
    assert len(dropped) == 1 and "had no fresh snapshot 10000 ms after a break in the numbering" in dropped[0]["detail"]
    assert 10_000 < dropped[0]["ts"] - (at + 1) * 1000 < 12_000                    # bounded: ten seconds after the break, not before
    assert world.gen == 2 and world.resnapped == 0 and len(world.asked) == 1 and all("SYNLAD-X22" not in t for t in world.asked[0])
    assert all("SYNLAD-X22" not in t for t in r.play.named[("kalshi_hourly", 2)])
    rec = out["subscriptions"]["kalshi_hourly"]["recoveries"]
    assert len(rec) == 1 and rec[0]["result"].startswith("the connection was ended: ")
    first_after = {m["ticker"]: m for m in out["markets"]}[MARKETS[8]]
    assert first_after["inputs"]["seconds_the_ladder_read_was_whole"] == 897 and first_after["orders_decided_by_the_rule"] == 1
    nothing_protected_anywhere(r, core, store, status, out)
    store.close()


def test_a_cold_start_inside_the_gap_begins_with_the_first_permitted_market(tmp_path):
    start = DAY + 21 * 3600 + 20 * 60                                             # 21:20 UTC: a process that began inside the gap
    out, r, core, world, store, status = rehearse(tmp_path, from_s=start)
    assert [m["ticker"] for m in out["markets"]] == MARKETS[8:]
    first = out["markets"][0]
    assert first["inputs"]["seen_from_open"] is True and first["inputs"]["seconds_the_ladder_read_was_whole"] == 897
    assert out["five_pm_exclusion"]["counts"]["fifteen_minute_markets_excluded"] >= 3
    nothing_protected_anywhere(r, core, store, status, out)
    store.close()


# ------------------------------------------------------------------------------------------ the gate, previews, authorizations
def test_the_excluded_hour_breaks_the_eight_consecutive_market_gate_and_eight_consecutive_markets_after_it_meet_it(tmp_path):
    from test_pilot_live import clean, shadow_record
    state = str(tmp_path)
    before = [clean(i, DAY + 19 * 3600 + 900 * (i + 1)) for i in range(8)]        # 19:15 ... 21:00
    after = [clean(10 + i, DAY + 22 * 3600 + 900 * (i + 1)) for i in range(8)]    # 22:15 ... 00:00
    rows = before[-4:] + after[:4]                                                # eight clean markets around the gap, the last at 23:00
    shadow_record(state, rows)
    ev = pilot_live.shadow_evidence(state, rows[-1]["close_ts"] // 1000 + 60)
    assert not ev["healthy"] and any("not consecutive quarter-hours" in b and "5 pm policy" in b for b in ev["blockers"])
    shadow_record(state, before + after[:7])                                      # seven after the gap: still not enough
    assert not pilot_live.shadow_evidence(state, after[6]["close_ts"] // 1000 + 60)["healthy"]
    shadow_record(state, before + after)                                          # the recovery: eight in a row, 22:15 to 00:00
    ev = pilot_live.shadow_evidence(state, after[-1]["close_ts"] // 1000 + 60)
    assert ev["healthy"] and ev["blockers"] == [] and ev["markets_read"] == 8 and ev["last_market"] == after[-1]["ticker"]
    # the reports' own order does not matter: the run is judged by close time
    shadow_record(state, list(reversed(before + after)))
    assert pilot_live.shadow_evidence(state, after[-1]["close_ts"] // 1000 + 60)["healthy"]


def test_a_synthetic_timeline_of_the_first_eligible_pilot_after_an_excluded_hour(tmp_path):
    """An affected evening (5 January 2027) on the gate's own functions, with made-up delays: each paper market's
    result is seen 60 s after its close, when it is reported, and its published candles are answered 130 s after it,
    when its ladder comparison exists. The four excluded markets; the eight paper markets that rebuild the run; the
    wait for the eighth's result and comparison; the pilot's market, armed while not yet open, within five minutes of
    its preview. Nothing here is a measurement: on real feeds every delay is unknown."""
    from test_pilot_live import clean, shadow_record
    state, Q, SEEN_S, COMPARED_S = str(tmp_path), 900, 60, 130
    before = [clean(i, DAY + 19 * 3600 + Q * (i + 1)) for i in range(8)]          # 19:15 ... 21:00 UTC
    after = [clean(10 + i, DAY + 22 * 3600 + Q * (i + 1)) for i in range(8)]      # 22:15 ... 00:00 UTC
    gap = [DAY + 21 * 3600 + Q * (i + 1) for i in range(4)]                       # 21:15, 21:30, 21:45, 22:00: excluded, never reported
    at = lambda h, m=0, sec=0: DAY + h * 3600 + m * 60 + sec                      # noqa: E731 - a time of the evening, UTC

    def on_record(now, rows=before + after):
        """The gate as it reads at `now`: what had been reported by then, and the comparisons answered by then."""
        done = [m for m in rows if m["close_ts"] // 1000 + SEEN_S <= now]
        shadow_record(state, done, not_fetched=tuple(m["ticker"] for m in done if m["close_ts"] // 1000 + COMPARED_S > now))
        return pilot_live.shadow_evidence(state, now)

    def pilot_market(close_s):
        """The pilot's own market (closing `close_s`): may it follow the eight the gate read?"""
        return pilot_live.excluded_since_the_eight(ev, close_s * 1000)

    # Before the gap: the run is whole at 21:00 once its comparison is in (21:02:10), and the shadow gate alone stays met
    # until 22:00 (the last closed within the hour) -- but no pilot market may follow those eight across the excluded hour.
    ev = on_record(at(21, 1))
    assert not ev["healthy"] and ev["blockers"] == [f"{before[-1]['ticker']}: its hourly ladder has not been compared with the exchange's published candles"]
    for now in (at(21, 2, 10), at(21, 59, 59)):
        ev = on_record(now)
        assert ev["healthy"] and ev["last_close_ts"] == at(21) * 1000
        assert all(fivepm.market_excluded(c) for c in gap)                         # the four are refused as pilot markets whatever the gate says
        assert pilot_market(at(22, 15)) == [
            "the 5 pm policy excludes 4 quarter-hour market(s) between the last of the 8 markets the gate read and this one: the excluded "
            "hour breaks the run, and 8 consecutive clean markets after it are asked for"]
        assert pilot_market(at(21)) == []                                         # a market before the gap is not concerned
    assert not on_record(at(22, 0, 1))["healthy"]                                 # an hour after 21:00 the gate has closed anyway
    # Rebuilding: after each of the first seven markets after the gap the run is broken (the gap is among the last eight).
    for k, m in enumerate(after[:7], start=1):
        ev = on_record(m["close_ts"] // 1000 + COMPARED_S)
        assert not ev["healthy"] and any("not consecutive quarter-hours" in b for b in ev["blockers"]), k
    # The eighth (closing 00:00): its result first, then its comparison. The gate opens at 00:02:10.
    eighth = after[-1]["close_ts"] // 1000
    assert eighth == at(24)
    assert not on_record(eighth + SEEN_S - 1)["healthy"]                          # no result seen yet: the eighth is not reported
    ev = on_record(eighth + SEEN_S)
    assert ev["blockers"] == [f"{after[-1]['ticker']}: its hourly ladder has not been compared with the exchange's published candles"]
    ev = on_record(eighth + COMPARED_S)
    assert ev["healthy"] and ev["blockers"] == [] and ev["last_market"] == after[-1]["ticker"] and ev["markets_read"] == 8
    # The pilot's market. The one opening at 00:00 (closing 00:15) opened before the gate did; the first that can be
    # armed while not yet open opens at 00:15 (closing 00:30): preview and arm between 00:02:10 and 00:15:00.
    assert at(24) < eighth + COMPARED_S and pilot_market(at(24, 30)) == []

    class Market:
        def __init__(self, close_s, status):
            self.close_ts, self.status = close_s * 1000, status

    class Api:
        env = "mock"

        def __init__(self, close_s, status):
            self.m = Market(close_s, status)

        def get_market(self, ticker):
            return self.m

        def get_position(self, ticker):
            from kalshi_trading.money import ZERO
            return ZERO

        def resting_orders(self, ticker):
            return []
    led = L.Ledger(str(tmp_path / "pilot.db"), clock=lambda: (eighth + COMPARED_S + 60) * 1000)
    with pytest.raises(pilot.PilotBlocked, match="listed and not yet open"):
        pilot._check_market(Api(at(24, 15), "active"), led, "KXBTC15M-ANYNAME", not_yet_open=True)
    assert pilot._check_market(Api(at(24, 30), pilot.NOT_YET_OPEN), led, "KXBTC15M-ANYNAME", not_yet_open=True).close_ts == at(24, 30) * 1000
    led.close()
    assert pilot.ARM_WITHIN_MS == 300_000                                         # an authorization lives five minutes after its preview
    # Missed: the shadow run stopped for the pilot (one process reads the feeds) reports nothing more; the last of the
    # eight then keeps the gate met for an hour, to 01:00:00, so the markets opening 00:30, 00:45 and 01:00 remain.
    ev = on_record(at(25))
    assert ev["healthy"] and all(pilot_market(at(24, 15 * k)) == [] for k in (3, 4, 5))
    ev = on_record(at(25, 0, 1))
    assert ev["blockers"] == ["the last market the paper-phase run reported closed 3601 s ago (more than 3600)"]
    # Not loosened anywhere: eight markets, consecutive, the latest within the hour, zero ladder differences.
    assert (pilot_live.HEALTHY_MARKETS, pilot_live.HEALTHY_WITHIN_S, pilot_live.LADDER_DIFFERENCES_ACCEPTED, pilot_live.QUARTER_MS) == (8, 3600, 0, 900_000)


def test_the_excluded_hour_between_the_eight_and_the_pilots_market_refuses_the_preview_and_the_run(tmp_path, monkeypatch):
    """The same rule through the commands, on the mock exchange and the two keys' clients. At 21:50 UTC the eight
    markets before the gap still meet the shadow gate (the last closed within the hour); the preview of the first
    market after the gap (closing 22:15) is refused once its close is read, and nothing is authorized. A preview made
    without the check is refused by the run itself, before anything connects. At 00:05 UTC, with eight markets after
    the gap, the market closing 00:30 is previewed."""
    import time

    from test_pilot_live import PilotWorld, clean, shadow_record, whole_history

    from kalshi_trading.modes import prodcheck
    monkeypatch.delenv("KT_OFFLINE")                                              # sockets stay forbidden by conftest; the transports are fakes
    monkeypatch.setattr(shadow, "parity_blocker", lambda artifacts_dir, pin: None)
    monkeypatch.setattr(prodcheck, "stage_b_passed", lambda led: True)
    whole_history(monkeypatch)
    w = PilotWorld(tmp_path / "w")
    before = [clean(i, DAY + 19 * 3600 + 900 * (i + 1)) for i in range(8)]       # 19:15 ... 21:00 UTC
    after = [clean(10 + i, DAY + 22 * 3600 + 900 * (i + 1)) for i in range(8)]   # 22:15 ... 00:00 UTC

    def at(now_s):
        shift = now_s * NS - time.time_ns()
        w.clock = pump.SteadyClock(wall_ns=lambda: time.time_ns() + shift)
    # 21:50: the first market after the gap. The time in its name, 17:15, is 22:15 UTC read as New York time or 17:15
    # UTC read as UTC: neither is excluded, so the name check lets it through and the market's close decides.
    first_after = "KXBTC15M-27JAN051715-15"
    w.ex.add_market(first_after, series="KXBTC15M", ticks=TickTable.linear_cent(), close_ts=(DAY + 22 * 3600 + 900) * 1000, status=pilot.NOT_YET_OPEN,
                    fee_type="quadratic", fee_multiplier="1")
    shadow_record(w.state, before)
    at(DAY + 21 * 3600 + 3000)
    assert pilot_live.shadow_evidence(w.state, w.clock() // 1000)["healthy"]      # the shadow gate alone is met
    with pytest.raises(pilot.PilotBlocked, match="the 5 pm policy excludes 4 quarter-hour market"):
        pilot_live.preview(ticker=first_after, clock=w.clock, **w.common())
    assert not os.path.exists(os.path.join(w.state, "pilot.db")) and w.ex.create_calls == 0
    # A preview made without this check (as a build before it would have made one): the run refuses it on its own,
    # from the record and the market's close as previewed, before anything connects; the authorization is not used.
    real, real_between = pilot_live.excluded_since_the_eight, pilot_live.intervening_since_the_eight
    monkeypatch.setattr(pilot_live, "excluded_since_the_eight", lambda shadow_ev, close_ms: [])
    monkeypatch.setattr(pilot_live, "intervening_since_the_eight", lambda shadow_ev, close_ms: [])   # nor this later one
    p = pilot_live.preview(ticker=first_after, clock=w.clock, **w.common())
    monkeypatch.setattr(pilot_live, "excluded_since_the_eight", real)
    monkeypatch.setattr(pilot_live, "intervening_since_the_eight", real_between)
    at(DAY + 21 * 3600 + 3060)
    assert pilot_live.shadow_evidence(w.state, w.clock() // 1000)["healthy"]
    connected = w.connected
    with pytest.raises(pilot.PilotBlocked, match="the 5 pm policy excludes 4 quarter-hour market"):
        w.start(p, until=lambda a: True)
    assert w.connected == connected and w.ex.create_calls == 0
    led = w.ledger()
    assert led.get_meta("pilot_armed") is None and not led.intents()
    led.close()
    # 00:05: eight markets after the gap; the market closing 00:30 (opening 00:15) is previewed.
    later = "KXBTC15M-27JAN051930-30"                                             # 19:30 New York, 00:30 UTC on the 6th
    w2 = PilotWorld(tmp_path / "w2")
    w2.ex.add_market(later, series="KXBTC15M", ticks=TickTable.linear_cent(), close_ts=(DAY + 24 * 3600 + 1800) * 1000, status=pilot.NOT_YET_OPEN,
                     fee_type="quadratic", fee_multiplier="1")
    shadow_record(w2.state, before + after)
    shift = (DAY + 24 * 3600 + 300) * NS - time.time_ns()
    w2.clock = pump.SteadyClock(wall_ns=lambda: time.time_ns() + shift)
    p = pilot_live.preview(ticker=later, clock=w2.clock, **w2.common())
    assert p["ticker"] == later and p["end_ts"] == (DAY + 24 * 3600 + 1800) * 1000


def test_the_shadow_preview_shows_the_policy_and_an_authorization_without_it_neither_arms_nor_resumes(tmp_path):
    from test_shadow_auth import World
    w = World(tmp_path / "w")
    p = w.preview(phase="observe")
    five = p["five_pm_exclusion"]
    assert five["policy"] == fivepm.POLICY and five["registered_block_utc"] == ["2026-12-16T00:00:00Z", "2027-03-10T00:00:00Z"]
    assert "21:15, 21:30, 21:45 and 22:00 UTC" in five["strategy_a_markets_excluded"] and "counts only" in five["recorded"]
    permit = w.arm(p)
    assert permit.five_pm_policy == fivepm.POLICY
    # a stored preview made before the policy (none was ever armed on the server): refused, preview again
    old = {k: v for k, v in p.items() if k not in ("preview_hash", "approval_phrase", "five_pm_exclusion")}
    old["run_id"] = "shadow-old"
    h = shadow._hash(old)
    w.led.create_authorization(run_id="shadow-old", kind=shadow.KIND, preview_hash=h, account=old["account"], env=old["env"], expires_ts=old["expires_ts"],
                               preview=old)
    with pytest.raises(shadow.ShadowBlocked, match="did not show the 5 pm policy"):
        shadow.arm(w.control, w.led, w.art, run_id="shadow-old", approval=shadow.phrase("shadow-old", h), env=old["env"], account=old["account"])
    # a permit on record from before the policy, allowed to resume: it is ended, not resumed
    raw = json.loads(w.led.get_meta("shadow_run"))
    raw.pop("five_pm_policy")
    raw["resume_after_restart"] = True
    w.led.set_meta("shadow_run", json.dumps(raw))
    with pytest.raises(shadow.ShadowBlocked, match="not previewed with the 5 pm policy"):
        shadow.resume(w.control, w.led, w.art)
    assert shadow.active(w.led) is None


def test_the_pilot_refuses_an_excluded_market_before_anything_is_asked_and_again_from_its_close_time(tmp_path):
    for name in ("KXBTC15M-27JAN051615-15", "KXBTC15M-27JAN051700-00", "KXBTC15M-27JAN052130-30", "KXBTC15M-27JAN062200-00", "KXBTC15M-27MAR092145-45"):
        with pytest.raises(pilot.PilotBlocked, match="5 pm policy"):
            pilot.refuse_excluded_name(name)
        with pytest.raises(pilot.PilotBlocked, match="5 pm policy"):
            pilot_live.preview(state_dir=str(tmp_path), artifacts_dir=str(tmp_path), connect_api=lambda: pytest.fail("asked"), fees=None,
                               ticker=name, enabled=True)
    for name in ("KXBTC15M-27JAN051545-45", "KXBTC15M-27JAN052215-15", "KXBTC15M-27MAR102130-30", "KXBTC15M-26DEC152145-45"):
        pilot.refuse_excluded_name(name)                                          # free by either reading of the time in its name

    class Market:
        def __init__(self, close_s):
            self.close_ts, self.status = close_s * 1000, "initialized"

    class Api:
        env = "mock"

        def __init__(self, close_s):
            self.close_s = close_s

        def get_market(self, ticker):
            return Market(self.close_s)

        def get_position(self, ticker):
            from kalshi_trading.money import ZERO
            return ZERO

        def resting_orders(self, ticker):
            return []
    led = L.Ledger(str(tmp_path / "pilot.db"), clock=lambda: (DAY + 12 * 3600) * 1000)
    with pytest.raises(pilot.PilotBlocked, match="5 pm policy"):                  # a name that says nothing, a close time that does
        pilot._check_market(Api(DAY + 21 * 3600 + 1800), led, "KXBTC15M-ANYNAME", not_yet_open=True)
    assert pilot._check_market(Api(DAY + 22 * 3600 + 900), led, "KXBTC15M-ANYNAME", not_yet_open=True).close_ts == (DAY + 22 * 3600 + 900) * 1000
    led.close()


def test_a_refusal_never_names_a_protected_event_or_strike():
    p = fivepm.Policy()
    for call in (lambda: p.narrow({"event_ticker": "KXBTCD-27JAN0517"}), lambda: fivepm.refuse_tickers(["KXBTCD-27JAN0517-T96000"]),
                 lambda: fivepm.refuse_request({"series_ticker": "KXBTCD", "min_close_ts": P - 60, "max_close_ts": P + 60})):
        with pytest.raises(fivepm.Excluded) as e:
            call()
        assert "KXBTCD-" not in str(e.value) and "96000" not in str(e.value) and str(P) not in str(e.value)
    assert issubclass(fivepm.Excluded, guards.IsolationError)                     # every source that meets one stops asking
