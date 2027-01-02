"""The hourly ladder, accounted for (`strategy_a/ladder.py`): the rule's window restated, what was known of each
strike at each minute's end, the record on disk, the published candles asked for afterwards, the comparison of the two
and what the pilot's gates read of it. Every message, listing and candle here is made up; no test opens a connection
(conftest forbids it). The tests that need the private handoff are in `test_ladder_private.py`.
"""
import json
import types
from decimal import Decimal

import pytest
from conftest import Clock, grant_all
from kit import NS, T0, iso

from kalshi_trading import guards, measure, permissions
from kalshi_trading import kalshi_client as kc
from kalshi_trading import ledger as L
from kalshi_trading.engine import PermitError
from kalshi_trading.exchange import ExchangeError, RateLimited
from kalshi_trading.modes import pilot_live, series
from kalshi_trading.strategy_a import ladder, live, roll

D = Decimal
HOUR = T0 + 3000                                     # 12:00:00 UTC on 18 November 2026: outside the protected window
CLOSE = HOUR + 3600                                  # the hourly event of these tests closes at 13:00:00
EVENT = "SYNLAD-H13"
STRIKES = [49000 + 250 * i for i in range(13)]       # 49000 ... 52000
E = HOUR + 600                                       # a minute end inside the hour
A, B = "SYN15M-A", "SYN15M-B"


def tk(strike, event=EVENT):
    return f"{event}-T{strike:.2f}"


def listing_rows(strikes=STRIKES, *, event=EVENT, open_s=HOUR - 3600, close_s=CLOSE, opens=None):
    return [{"ticker": tk(k, event), "event_ticker": event, "floor_strike": k, "open_time": iso((opens or {}).get(k, open_s)), "close_time": iso(close_s)}
            for k in strikes]


def text(rows):
    return json.dumps({"markets": rows, "cursor": ""})


def snap(ticker, bid="0.4000", ask="0.5000", *, seq=1, ts_ms=None):
    """A book snapshot showing a best YES bid of `bid` and a best YES ask of `ask` (a NO bid at one dollar less it).
    None leaves the side out, as the exchange leaves out a side with no order."""
    msg = {"market_ticker": ticker}
    if bid is not None:
        msg["yes_dollars_fp"] = [[bid, "10.00"]]
    if ask is not None:
        msg["no_dollars_fp"] = [[f"{1 - D(ask):.4f}", "10.00"]]
    if ts_ms is not None:
        msg["ts_ms"] = ts_ms
    return json.dumps({"type": "orderbook_snapshot", "sid": 1, "seq": seq, "msg": msg})


def delta(ticker, side, price, qty, *, seq=2, ts_ms=None):
    msg = {"market_ticker": ticker, "side": side, "price_dollars": price, "delta_fp": qty}
    if ts_ms is not None:
        msg["ts_ms"] = ts_ms
    return json.dumps({"type": "orderbook_delta", "sid": 1, "seq": seq, "msg": msg})


def candle(ticker, end_s, bid="0.4000", ask="0.5000"):
    """A published candle as the exchange's documentation shapes it; None for a quote it does not give."""
    return {"end_period_ts": end_s, "yes_bid": {"close_dollars": bid}, "yes_ask": {"close_dollars": ask}, "price": {"close_dollars": None}, "volume_fp": "0.00",
            "ticker": ticker}


class Hub:
    """Stands where the raw hub stands: the slow inputs it was handed."""

    def __init__(self):
        self.slow = []

    def on_slow(self, kind, ts_ms, **payload):
        self.slow.append((kind, ts_ms, payload))

    def rows(self, n=-1):
        return {x["ticker"]: x for x in self.slow[n][2]["rows"]}


class Rig:
    """The listing, the books, the coverage, the reader and (with a folder) the record, driven by hand."""

    def __init__(self, tmp_path=None, *, rows=None, sub=None):
        self.listing = roll.Ladder("SYNLAD")
        self.listing.on_listing(text(listing_rows() if rows is None else rows), (HOUR - 100) * NS)
        self.quotes, self.hub = live.HourlyQuotes(), Hub()
        self.store = ladder.QuoteStore(str(tmp_path / "ladder.db")) if tmp_path is not None else None
        self.cov = ladder.Coverage(self.listing, sub, store=self.store)
        self.reader = ladder.Reader(self.hub, self.quotes, self.listing, coverage=self.cov, store=self.store)

    def books(self, at_s, strikes=STRIKES, conn=1, **kw):
        for k in strikes:
            self.quotes.hold(at_s * NS, conn, snap(tk(k), **kw))

    def run(self, first_s, last_s):
        for s in range(first_s, last_s + 1):
            self.reader(s)

    def judge(self, market, t, k, **more):
        return self.cov.on_row(row(market, t, k, **more))


def row(market, t, k, **more):
    """One second's row as the strategy process returns it, with made-up numbers."""
    return {"ticker": market, "t_s": t, "second": t % 900, "hourly_close_s": CLOSE, "minute_read_end_s": t // 60 * 60, "strike_from_the_frame": k,
            "minutes_between_settlements": 0, "has_ladder": True, "ladder_value": 0.5, "ladder_gap": 0.1, "mid": 0.45, "eligible": True, "yes_bid_px": 4400,
            "no_bid_px": 5400, "S3": 0.5, "S3_took_the_realized_value": False, "flow_30": 0.3, "side": None, "limit_px": None, "quantity": None,
            "reason": "no order", **more}


# ------------------------------------------------------------------------------------------ the rule's window, restated
def test_the_window_is_five_at_or_below_the_strike_and_five_above_among_the_strikes_open_at_the_minute_read():
    rows = [(float(k), tk(k), HOUR - 3600) for k in STRIKES]
    got, below = ladder.window(rows, 50100.0, E)
    assert [r[0] for r in got] == [49000, 49250, 49500, 49750, 50000, 50250, 50500, 50750, 51000, 51250] and below == 5
    on, below = ladder.window(rows, 50000.0, E)                                    # exactly on a strike: that strike is "at or below"
    assert [r[0] for r in on] == [r[0] for r in got] and below == 5
    low, below = ladder.window(rows, 49100.0, E)                                   # one strike at or below: the window is not widened upwards
    assert [r[0] for r in low] == [49000, 49250, 49500, 49750, 50000, 50250] and below == 1
    under, below = ladder.window(rows, 48000.0, E)
    assert [r[0] for r in under] == [49000, 49250, 49500, 49750, 50000] and below == 0
    over, below = ladder.window(rows, 53000.0, E)
    assert [r[0] for r in over] == [51000, 51250, 51500, 51750, 52000] and below == 5
    # a strike listed later is not among them until it is open; it is open AT the minute it opens
    late = [(k, t, E + 60 if k == 50250 else o) for k, t, o in rows]
    before, _ = ladder.window(late, 50100.0, E)
    assert [r[0] for r in before] == [49000, 49250, 49500, 49750, 50000, 50500, 50750, 51000, 51250, 51500]
    at, _ = ladder.window(late, 50100.0, E + 60)
    assert [r[0] for r in at] == [r[0] for r in got]


def test_of_two_events_closing_together_the_one_listed_last_is_the_hours_ladder_and_a_tie_is_no_ladder():
    lad = roll.Ladder("SYNLAD")
    hourly = listing_rows([50000, 50250, 50500], opens={50500: HOUR + 300})            # one strike of it opened later still
    daily = listing_rows([40000, 60000], event="SYNLAD-D13", open_s=HOUR - 86_400)
    other = listing_rows([50000], event="SYNLAD-H14", close_s=CLOSE + 3600)
    lad.on_listing(text(hourly + daily + other), HOUR * NS)
    assert ladder.listing_problem(lad.strikes) is None
    event, rows = ladder.hour_ladder(lad.strikes, CLOSE)
    assert event == EVENT and [(k, o - HOUR) for k, _, o in rows] == [(50000.0, -3600), (50250.0, -3600), (50500.0, 300)]
    assert ladder.hour_ladder(lad.strikes, CLOSE + 3600)[0] == "SYNLAD-H14" and ladder.hour_ladder(lad.strikes, CLOSE + 7200) == (None, [])
    # two events that close together and opened together: the frozen code refuses the listing, and no read counts as whole
    tie = roll.Ladder("SYNLAD")
    tie.on_listing(text(listing_rows([50000, 50250]) + listing_rows([50000, 50250], event="SYNLAD-X13")), HOUR * NS)
    assert ladder.listing_problem(tie.strikes) == ladder.NOT_DEFINED
    cov = ladder.Coverage(tie)
    cov.at_minute_end(E, {t: ("0.4000", "0.5000", "two-sided") for t in tie.strikes})
    v = cov.on_row(row(A, E + 1, 50100.0))
    assert v["whole"] is False and v["problem"] == ladder.NOT_DEFINED and v["read"] == []
    assert ladder.Coverage.block(v) == ("hourly ladder not read whole", "the hourly ladder was not read whole at the minute's end: " + ladder.NOT_DEFINED)


# ------------------------------------------------------------------------------------------ what was known at the minute's end
def test_a_read_is_whole_only_when_every_strike_of_the_rules_window_had_a_known_book(tmp_path):
    r = Rig(tmp_path)
    r.books(E - 5, [k for k in STRIKES if k != 50500])                              # every strike but one has its snapshot
    r.run(E - 5, E)
    v = r.judge(A, E + 3, 50100.0)
    assert v["whole"] is False and v["unknown"] == {tk(50500): "no book snapshot on this connection yet"} and v["problem"] is None
    assert [k for _, k in v["read"]] == [49000, 49250, 49500, 49750, 50000, 50250, 50500, 50750, 51000, 51250] and v["below"] == 5
    assert v["states"] == {"two-sided": 9} and v["event"] == EVENT and (v["market"], v["minute"], v["hour"], v["strike"]) == (A, E, CLOSE, 50100.0)
    why = "the hourly ladder was not read whole at the minute's end: 1 of the rule's 10 strikes had no known book (no book snapshot on this connection yet)"
    assert ladder.Coverage.block(v) == (live.SAFEGUARD_KINDS["ladder"], why)
    # the rows handed to the rule are exactly the books that were known: the missing strike is not padded or guessed
    assert sorted(r.hub.rows()) == sorted(tk(k) for k in STRIKES if k != 50500)
    # each market has its own ten: one whose strike lies lower does not read the missing strike, and its read is whole
    w = r.judge(B, E + 3, 49100.0)
    assert w["whole"] is True and [k for _, k in w["read"]] == [49000, 49250, 49500, 49750, 50000, 50250] and ladder.Coverage.block(w) is None
    # the same second again, and later seconds of the minute, are the same verdict and are counted once
    assert r.judge(A, E + 3, 50100.0) is v and r.judge(A, E + 59, 50100.0) is v
    # the snapshot arrives: the next minute's read is whole
    r.quotes.hold((E + 20) * NS, 1, snap(tk(50500), seq=2))
    r.run(E + 1, E + 60)
    assert r.judge(A, E + 60, 50100.0)["whole"] is True                             # at t exactly on a minute, the minute ending at t is the one read
    c = r.cov.counts
    assert (c["minute_ends_read"], c["market_minutes_judged"], c["market_minutes_whole"], c["market_minutes_not_whole"]) == (2, 3, 2, 1)
    assert (c["strikes_read"], c["strikes_read_unknown"], c["books_known_at_a_minute_end"]) == (26, 1, 25)
    rep = r.cov.report()
    assert rep["why_not_whole"] == {"no book snapshot on this connection yet": 1} and rep["states_of_the_books_read"] == {"two-sided": 25}
    assert rep["last"]["whole"] is True and rep["last"]["strikes_read"] == 10
    # a row that names no hour or no strike (a stand-in; a market's first seconds) is not judged, and a minute nobody read is not whole
    assert r.cov.on_row(row(A, E + 61, None)) is None and r.cov.on_row(row(A, E + 61, 50100.0, hourly_close_s=None)) is None
    gone = r.judge(A, E + 200, 50100.0)
    assert gone["whole"] is False and gone["problem"] == ladder.NO_READ
    # on record: the verdicts, the seconds, the quotes, and the hour's whole listing
    reads = r.store.reads()
    assert [(x["market"], x["end_s"], x["whole"], len(x["tickers"])) for x in reads] == [(A, E, False, 10), (B, E, True, 6), (A, E + 60, True, 10), (A, E + 180, False, 10)]
    assert reads[0]["unknown"] == v["unknown"] and reads[0]["strike"] == 50100.0 and reads[3]["problem"] == ladder.NO_READ
    assert len(r.store.listed(CLOSE)) == 13 and r.store.listed(CLOSE)[tk(50000)]["row"]["floor_strike"] == 50000
    assert [s["t_s"] for s in r.store.seconds(A)] == [E + 3, E + 59, E + 60, E + 200] and r.store.seconds(A)[0]["ladder_gap"] == 0.1
    assert r.store.quote(tk(50500), E) is None and tuple(r.store.quote(tk(50500), E + 60)) == ("0.4000", "0.5000", "two-sided", 1)
    r.store.close()


def test_why_a_strike_had_no_book_is_named_from_the_subscription(tmp_path):
    sub = types.SimpleNamespace(wanted={tk(k) for k in STRIKES}, ever={roll.BOOK: {tk(k) for k in STRIKES if k != 50250}}, gen=1)
    r = Rig(sub=sub)
    r.books(E - 5, [k for k in STRIKES if k not in (50250, 50500, 50750)])
    sub.wanted.discard(tk(50750))
    r.run(E - 5, E)
    v = r.judge(A, E + 1, 50100.0)
    assert v["unknown"] == {tk(50250): "subscription not confirmed", tk(50500): "no book snapshot on this connection yet", tk(50750): "not among the strikes held"}
    assert ladder.Coverage.reason(v).endswith("3 of the rule's 10 strikes had no known book (no book snapshot on this connection yet; not among the strikes held; "
                                              "subscription not confirmed)")
    sub.gen = None                                                                  # the connection is down at the next minute's end
    r.quotes.reconnected(at_ns=(E + 30) * NS)
    r.run(E + 1, E + 60)
    v = r.judge(A, E + 61, 50100.0)
    assert len(v["unknown"]) == 10 and set(v["unknown"].values()) == {"no connection to the hourly ladder"} and r.hub.slow[-1][1] == E * 1000


def test_a_strike_the_exchange_refused_is_named_so_and_blocks_the_order_that_read_it(tmp_path):
    """A required strike that is unavailable: wanted, refused alone on this connection (D13), so it never has a book.
    It is never read as an empty book: the read is not whole, the reason says the exchange refused it, and the order
    decided on that read is blocked by the execution safeguard."""
    sub = types.SimpleNamespace(wanted={tk(k) for k in STRIKES}, ever={roll.BOOK: {tk(k) for k in STRIKES if k != 50000}},
                                refused={roll.BOOK: {tk(50000)}}, gen=1)
    r = Rig(sub=sub)
    r.books(E - 5, [k for k in STRIKES if k != 50000])
    r.run(E - 5, E)
    v = r.judge(A, E + 1, 50100.0)
    assert v["whole"] is False and v["unknown"] == {tk(50000): "refused by the exchange on this connection"}
    assert r.hub.slow[-1][1] == E * 1000 and tk(50000) not in r.hub.rows() and len(r.hub.rows()) == 12   # no row of it, empty or otherwise
    kind, why = ladder.Coverage.block(v)
    assert kind == live.SAFEGUARD_KINDS["ladder"] and why.endswith("1 of the rule's 10 strikes had no known book (refused by the exchange on this connection)")
    # 50000 carried at last and 52000 refused instead, a strike outside the rule's window: this read is whole and the
    # safeguard has nothing to say. (The subscriber's own health still blocks every decision while 52000 is wanted.)
    sub.refused[roll.BOOK], sub.ever[roll.BOOK] = {tk(52000)}, {tk(k) for k in STRIKES if k != 52000}
    r.books(E + 30, [50000])
    r.run(E + 1, E + 60)
    v = r.judge(A, E + 61, 50100.0)
    assert v["whole"] is True and v["unknown"] == {} and ladder.Coverage.block(v) is None


def test_an_empty_or_one_sided_book_is_known_and_is_written_as_the_candles_write_it():
    r = Rig()
    r.books(E - 5, STRIKES[:9])
    r.quotes.hold((E - 5) * NS, 1, snap(tk(51250), bid=None, ask="0.0100"))         # no bid: 0 bid, 1 cent ask
    r.quotes.hold((E - 5) * NS, 1, snap(tk(51500), bid="0.9900", ask=None))         # no ask: 99 cents bid, one dollar ask
    r.quotes.hold((E - 5) * NS, 1, snap(tk(51750), bid=None, ask=None))             # empty: 0 bid, one dollar ask (it COUNTS in the rule's curve)
    r.quotes.hold((E - 5) * NS, 1, snap(tk(52000), bid="0.6000", ask="0.5500"))     # crossed: handed as it is (the rule does not count it)
    r.run(E - 5, E)
    rows = r.hub.rows()
    quote = lambda k: (rows[tk(k)]["yes_bid"]["close_dollars"], rows[tk(k)]["yes_ask"]["close_dollars"])      # noqa: E731
    assert quote(51250) == ("0.0000", "0.0100") and quote(51500) == ("0.9900", "1.0000") and quote(51750) == ("0.0000", "1.0000") and quote(52000) == ("0.6000", "0.5500")
    v = r.judge(A, E + 1, 51600.0)
    assert [k for _, k in v["read"]] == [50500.0, 50750.0, 51000.0, 51250.0, 51500.0, 51750.0, 52000.0]     # five at or below 51600; only two are listed above
    assert v["whole"] is True and v["states"] == {"two-sided": 3, "no bid": 1, "no ask": 1, "empty": 1, "crossed": 1}
    quotes = r.cov.quotes_of(v)                                                     # what a blind run seals of this read: each strike of it, whatever its book was
    assert list(quotes) == [t for t, _ in v["read"]] and {k: quotes[tk(k)] for k in (51000, 51250, 51500, 51750, 52000)} == {
        51000: ["0.4000", "0.5000", "two-sided"], 51250: ["0.0000", "0.0100", "no bid"], 51500: ["0.9900", "1.0000", "no ask"],
        51750: ["0.0000", "1.0000", "empty"], 52000: ["0.6000", "0.5500", "crossed"]}


def test_the_minute_read_holds_what_had_been_received_by_its_last_instant_and_nothing_later(tmp_path):
    r = Rig(tmp_path)
    a, b = tk(50000), tk(50250)
    r.books(E - 20)
    r.quotes.hold(E * NS, 1, delta(a, "yes", "0.4100", "5.00", seq=2, ts_ms=E * 1000 - 3))        # received AT the minute's last instant: in the read
    r.quotes.hold(E * NS + 1, 1, delta(b, "yes", "0.4200", "5.00", seq=3, ts_ms=E * 1000 - 1))    # a nanosecond later: not in it, whatever the exchange's stamp says
    r.run(E - 20, E)
    kind, ts_ms, payload = r.hub.slow[-1]
    assert (kind, ts_ms, payload["event"], len(payload["rows"])) == ("ladder_candles", E * 1000, EVENT, 13)       # handed over AT the minute's end
    rows = r.hub.rows()
    assert rows[a] == {"ticker": a, "end_period_ts": E, "volume_fp": "0.00", "yes_bid": {"close_dollars": "0.4100"}, "yes_ask": {"close_dollars": "0.5000"}}
    assert rows[b]["yes_bid"] == {"close_dollars": "0.4000"}
    assert r.judge(A, E, 50100.0)["whole"] is True
    r.run(E + 1, E + 30)                                                            # half a minute on, the changes around the minute's end are written
    assert r.store.quote(a, E)["bid"] == "0.4100" and r.store.quote(b, E)["bid"] == "0.4000"
    assert r.store.trail(a, E) == ([[-20_000, None, "0.4000", "0.5000"], [0, -3, "0.4100", "0.5000"]], 0)
    assert r.store.trail(b, E) == ([[-20_000, None, "0.4000", "0.5000"], [1, -1, "0.4200", "0.5000"]], 0)       # a nanosecond late is on record as late
    assert r.store.trail(tk(49500), E) == ([[-20_000, None, "0.4000", "0.5000"]], 0) and r.store.trail(tk(52000), E) is None      # read by A / read by nobody
    # when the book showed a given quote, by this engine's stamps and by the exchange's
    trail = r.store.trail(b, E)[0]
    assert ladder.lag_of(trail, "0.4200", "0.5000") == 1 and ladder.lag_of(trail, "0.4000", "0.5000") == 0 and ladder.lag_of(trail, "0.3000", "0.5000") is None
    assert ladder.by_the_exchanges_stamps(trail) == ("0.4200", "0.5000", 1)         # stamped before the end by the exchange, received after it
    assert ladder.lag_of([[-9000, None, "0.30", "0.50"], [-400, None, "0.40", "0.50"]], "0.30", "0.50") == -400       # an older quote: it stopped standing 400 ms before
    r.store.close()


def test_a_strike_in_its_first_minute_is_kept_on_record_and_is_not_handed_to_the_rule(tmp_path):
    r = Rig(tmp_path, rows=listing_rows(opens={50250: E - 30, 50500: E - 60, 50750: E}))
    r.books(E - 20)
    r.run(E - 20, E)
    handed = r.hub.rows()
    assert tk(50250) not in handed and tk(50750) not in handed and tk(50500) in handed and len(handed) == 11      # open for the whole minute: handed
    assert r.store.quote(tk(50250), E)["bid"] == "0.4000" and r.store.quote(tk(50750), E)["state"] == "two-sided"         # on record all the same
    v = r.judge(A, E + 1, 50100.0)
    assert v["young"] == [tk(50250), tk(50750)] and v["whole"] is True and v["unknown"] == {} and v["states"] == {"two-sided": 8}
    # the rule's window holds them and it reads no row of theirs: its value comes from the other eight, which may not be
    # what research's data gave, so an order decided on this read is blocked (and nothing else about the read is wrong)
    assert len(v["read"]) == 10 and ladder.Coverage.block(v) == (live.SAFEGUARD_KINDS["young"], (
        "2 of the rule's 10 hourly strikes had opened within the minute read: no row of theirs was handed to the rule, and whether research's candles held one is not known"))
    r.run(E + 1, E + 60)
    assert tk(50250) in r.hub.rows() and tk(50750) in r.hub.rows() and len(r.hub.rows()) == 13
    w = r.judge(A, E + 61, 50100.0)
    assert w["young"] == [] and w["whole"] is True and w["states"] == {"two-sided": 10} and ladder.Coverage.block(w) is None
    assert r.reader.counts == {"minute_ends": 2, "rows_handed_to_the_rule": 24, "rows_kept_back_in_a_strikes_first_minute": 2, "books_held_ahead_of_their_open": 0}
    # a strike held ahead of its open is on record and gives no row; the rule does not read it before it is open
    ahead = Rig(rows=listing_rows(opens={50250: E + 45}))
    ahead.books(E - 20)
    ahead.run(E - 20, E)
    assert tk(50250) not in ahead.hub.rows() and ahead.reader.counts["books_held_ahead_of_their_open"] == 1 and ahead.reader.counts["rows_kept_back_in_a_strikes_first_minute"] == 0
    x = ahead.judge(A, E + 1, 50100.0)
    assert tk(50250) not in [t for t, _ in x["read"]] and x["young"] == [] and x["whole"] is True and ladder.Coverage.block(x) is None
    c = r.cov.counts
    assert c["market_minutes_with_a_strike_in_its_first_minute"] == 1 and c["strikes_read_in_their_first_minute"] == 2 and c["market_minutes_whole"] == 2
    assert r.store.reads()[0]["young"] == [tk(50250), tk(50750)] and r.store.reads()[1]["young"] == []
    r.store.close()


def test_after_a_reconnection_no_book_is_known_until_its_snapshot_and_a_closed_market_gives_no_quote(tmp_path):
    r = Rig(tmp_path)
    r.books(E - 100)
    r.run(E - 100, E - 60)
    assert r.judge(A, E - 59, 50100.0)["whole"] is True
    r.books(E - 10, [50000, 50250], conn=2)                                         # a new connection; two strikes have their snapshot by the minute's end
    r.run(E - 59, E)
    v = r.judge(A, E + 1, 50100.0)
    assert v["whole"] is False and len(v["unknown"]) == 8 and set(v["unknown"].values()) == {"no book snapshot on this connection yet"}
    assert sorted(r.hub.rows()) == [tk(50000), tk(50250)]
    r.run(E + 1, E + 30)
    assert r.store.trail(tk(49750), E) == ([[-100_000, None, "0.4000", "0.5000"], [-10_000, None, None, None]], 0)     # the trail says the book became unknown
    assert r.store.quote(tk(49750), E) is None and r.store.quote(tk(50000), E)["conn"] == 2
    # at and after the hourly event's close its strikes give no quote
    n = len(r.hub.slow)
    r.books(CLOSE - 30, conn=2)
    r.run(CLOSE - 30, CLOSE)
    assert len(r.hub.slow) == n and r.cov.minutes[CLOSE]["quotes"] == {}
    r.store.close()


# ------------------------------------------------------------------------------------------ the record on disk
def test_the_record_refuses_the_protected_window_keeps_the_latest_candle_and_prunes(tmp_path):
    st = ladder.QuoteStore(str(tmp_path / "ladder.db"), keep_days=2)
    q = {"X-T1": ("0.1000", "0.2000", "two-sided")}
    inside, edge = guards.PROTECTED_START_MS // 1000 + 3600, guards.PROTECTED_END_MS // 1000
    for end_s in (inside, guards.PROTECTED_START_MS // 1000, edge):                 # a minute that ends at the window's last instant lies inside it
        with pytest.raises(guards.IsolationError):
            st.put_quotes(end_s, q, 1)
    with pytest.raises(guards.IsolationError):
        st.put_trail("X-T1", inside, [], 0)
    with pytest.raises(guards.IsolationError):
        st.put_second(A, inside, row(A, inside, 1.0))
    with pytest.raises(guards.IsolationError):
        st.put_read({"market": A, "minute": inside, "hour": inside + 3600, "strike": 1.0, "event": "X", "read": [], "below": 0, "whole": True, "unknown": {},
                     "young": [], "problem": None})
    with pytest.raises(guards.IsolationError):
        st.put_market("KXBTC15M-26DEC101200-00", edge + 900, "yes")                # a market dated inside the window
    with pytest.raises(guards.IsolationError):
        st.put_market(A, inside, "yes")
    st.put_quotes(edge + 60, q, 1)
    assert st.sizes()["quotes"] == 1
    # candles: the latest copy is the one compared, the first is kept beside it, and a later copy that differs is counted
    got = st.put_candles([candle("X-T1", E), candle("X-T2", E, None, None), candle("X-T1", inside), candle("KXBTCD-26DEC1017-T1", E),
                          {"ticker": "X-T3"}, candle("X-T1", edge)], E + 200)
    assert got == {"stored": 2, "seen_again": 0, "seen_again_and_different": 0, "refused_as_protected": 3, "unreadable": 1}
    assert st.put_candles([candle("X-T1", E, "0.40", "0.5")], E + 3600)["seen_again_and_different"] == 0           # the same numbers written otherwise
    again = st.put_candles([candle("X-T1", E, "0.4100", "0.5000"), candle("X-T2", E, None, None)], E + 7200)
    assert again == {"stored": 0, "seen_again": 2, "seen_again_and_different": 1, "refused_as_protected": 0, "unreadable": 0}
    c = st.candle("X-T1", E)
    assert (c["bid"], c["ask"], c["first_bid"], c["first_ask"], c["copies"], c["copies_that_differed"], c["fetched_s"]) == ("0.4100", "0.5000", "0.4000", "0.5000", 3, 1, E + 7200)
    assert json.loads(c["raw"])["yes_bid"] == {"close_dollars": "0.4100"} and st.candle("X-T2", E)["bid"] is None and st.candle("X-T2", E)["copies_that_differed"] == 0
    # rows older than the days kept are dropped, an hour apart at most
    st.put_quotes(E, q, 1)
    st.flush(E + 2 * 86_400 - 10)
    assert st.quote("X-T1", E) is not None
    st.flush(E + 2 * 86_400 + 10)                                                   # within the hour of the last look: nothing is dropped yet
    assert st.quote("X-T1", E) is not None
    st.flush(E + 2 * 86_400 + 3700)
    assert st.quote("X-T1", E) is None and st.candle("X-T1", E) is None and st.sizes()["bytes_on_disk"] > 0
    st.close()
    ro = ladder.QuoteStore(str(tmp_path / "ladder.db"), readonly=True)             # a report reads it without being able to change it
    with pytest.raises(Exception, match="readonly"):
        ro.put_quotes(E, q, 1)
    ro.close()


# ------------------------------------------------------------------------------------------ the published candles, asked for later
def recorded(tmp_path, *, minutes=3, strike=50100.0, market=A, close_after_s=0, **rig):
    """A rig whose market `market` read `minutes` minute ends from E on, every strike two-sided at 0.40 / 0.50."""
    r = Rig(tmp_path, **rig)
    r.books(E - 20)
    for i in range(minutes):
        r.run(E - 20 if i == 0 else E + 60 * i - 59, E + 60 * i)
        r.judge(market, E + 60 * i + 1, strike)
    r.run(E + 60 * (minutes - 1) + 1, E + 60 * (minutes - 1) + 30)
    r.close_s = E + 60 * minutes + close_after_s
    return r


def answer(asked, rows):
    by: dict = {}
    for c in rows:
        by.setdefault(c["ticker"], []).append({k: v for k, v in c.items() if k != "ticker"})
    return json.dumps({"asked": asked, "answer": {"markets": [{"market_ticker": t, "candlesticks": cs} for t, cs in by.items()]}})


def test_published_candles_are_asked_for_after_a_markets_close_once_more_an_hour_later_and_never_for_the_window(tmp_path):
    r = recorded(tmp_path)
    back = ladder.Backcheck(r.store)
    back.closed(A, r.close_s, "yes")
    back.plan(r.close_s + 115)
    assert back.request() is None                                                   # not before two minutes after the close
    back.plan(r.close_s + 121)
    assert back.request() is None                                                   # looked at every five seconds only
    back.plan(r.close_s + 125)
    asked = back.request()
    read = sorted(tk(k) for k in STRIKES[:10])
    assert asked == {"market": A, "tickers": read, "start_ts": E - 60, "end_ts": E + 180, "first": E, "last": E + 120, "round": 1}
    back.plan(r.close_s + 130)
    assert back.request() is asked and back.counts["requests_planned"] == 1          # one request at a time
    # the answer: only the strikes and minutes that were asked for are stored
    rows = [candle(t, E + 60 * i) for t in read for i in range(3)] + [candle(read[0], E - 60), candle(read[0], E + 180), candle("SYNLAD-H13-T99999.00", E)]
    back.on_answer(answer(asked, rows), (r.close_s + 131) * NS)
    assert back.request() is None and back.counts["candles_stored"] == 30 and r.store.sizes()["candles"] == 30
    assert r.store.markets()[A]["answered"] == 1 and r.store.markets()[A]["last_answered_s"] == r.close_s + 131
    # once more an hour after the close: that is how a revised candle would be noticed
    back.plan(r.close_s + 3595)
    assert back.request() is None
    back.plan(r.close_s + 3600)
    second = back.request()
    assert second == dict(asked, round=2)
    rows[0] = candle(read[0], E, "0.4100", "0.5000")
    back.on_answer(answer(second, rows), (r.close_s + 3601) * NS)
    assert back.counts["candles_seen_again"] == 30 and back.counts["candles_seen_again_and_different"] == 1 and r.store.markets()[A]["answered"] == 2
    back.plan(r.close_s + 7200)
    assert back.request() is None                                                   # twice, and no more
    # an answer that cannot be read is asked for again a minute later; one never answered is given up after six hours
    r.judge(B, E + 121, 50100.0)
    back.closed(B, r.close_s, None)
    back.plan(r.close_s + 7205)
    assert back.request()["market"] == B
    back.on_answer("not json", (r.close_s + 7206) * NS)
    assert back.request() is None and back.counts["unreadable_answers"] == 1
    back.plan(r.close_s + 7210)
    assert back.request() is None                                                   # not within a minute of the last asking
    back.plan(r.close_s + 7270)
    assert back.request()["market"] == B and back.request()["round"] == 1
    back.want = None                                                                # the poller never came back with it
    back.plan(r.close_s + 6 * 3600 + 5)
    assert back.request() is None and r.store.markets()[B]["note"] == "not answered in time" and back.counts["markets_given_up"] == 1
    # a market with no read on record is not asked for
    back.closed("SYN15M-C", r.close_s + 6 * 3600, "no")
    back.plan(r.close_s + 6 * 3600 + 125)
    assert back.request() is None and r.store.markets()["SYN15M-C"]["note"] == "no read on record" and back.counts["markets_without_a_read"] == 1
    assert back.report()["waiting_for_an_answer"] is False
    r.store.close()


def test_a_request_never_names_the_protected_window(tmp_path):
    """Two markets just before the window. The first one's reads end two minutes before it: its request (one minute
    more on each side) ends a minute short of the window and is made. The second read one minute later: the minute
    more would be the window's first stamp, and it is never asked. The same on the far side of the window."""
    st = ladder.QuoteStore(str(tmp_path / "ladder.db"))
    start, end = guards.PROTECTED_START_MS // 1000, guards.PROTECTED_END_MS // 1000

    def read(market, e, hour):
        st.put_read({"market": market, "minute": e, "hour": hour, "strike": 50100.0, "event": "E", "read": [["E-T1", 50000.0]], "below": 1, "whole": True, "unknown": {},
                     "young": [], "problem": None})
    for e in (start - 240, start - 180, start - 120):
        read(A, e, start)
    read(B, start - 60, start)
    with pytest.raises(guards.IsolationError):
        read(B, start, start)                                                       # a read of the window itself is not even kept
    with pytest.raises(guards.IsolationError):
        read(B, end + 30, end + 3600)                                               # nor one whose minute began inside it
    back = ladder.Backcheck(st)
    back.closed(A, start - 60, "yes")
    back.closed(B, start - 30, "yes")
    back.plan(start + 120)
    asked = back.request()
    assert asked["market"] == A and (asked["start_ts"], asked["end_ts"]) == (start - 300, start - 60) and asked["end_ts"] < start
    back.on_answer(answer(asked, [candle("E-T1", start - 120), dict(candle("E-T1", start - 60), end_period_ts=start)]), (start + 121) * NS)
    assert back.counts["candles_stored"] == 1                                       # a candle outside what was asked is not stored, whatever the answer holds
    back.plan(start + 125)
    assert back.request() is None and st.markets()[B]["note"] == "the protected window: never asked" and back.counts["markets_never_asked_as_protected"] == 1
    # the far side: a market whose first read is the first minute after the window would ask for a candle that began inside it
    read("SYN15M-C", end + 60, end + 3600)
    read("SYN15M-D", end + 120, end + 3600)
    back.closed("SYN15M-C", end + 900, "no")
    back.closed("SYN15M-D", end + 900, "no")
    back.plan(end + 900 + 125)
    asked = back.request()
    assert asked["market"] == "SYN15M-D" and asked["start_ts"] == end + 60 and st.markets()["SYN15M-C"]["note"] == "the protected window: never asked"
    assert st.put_candles([candle("E-T1", end), candle("E-T1", start), candle("E-T1", end + 59), candle("KXBTCD-26DEC1017-T90000", end + 600)], end + 1000) == {
        "stored": 0, "seen_again": 0, "seen_again_and_different": 0, "refused_as_protected": 4, "unreadable": 0}     # and the record refuses such a candle itself
    st.close()


def test_a_market_read_beside_a_closed_interval_is_settled_and_never_asked_for(tmp_path):
    """`withheld` says of which seconds nothing is ever asked (the owner's closed intervals). It is asked for the same range
    as the request's own check reads, so that no request is planned that would then be refused: a refused one ends its
    source, and the run's health with it."""
    st = ladder.QuoteStore(str(tmp_path / "ladder.db"))
    hour, asked_of = E + 3600, []

    def read(market, e):
        st.put_read({"market": market, "minute": e, "hour": hour, "strike": 50100.0, "event": "E", "read": [["E-T1", 50000.0]], "below": 1, "whole": True, "unknown": {},
                     "young": [], "problem": None})
    for e in (E, E + 60):
        read(A, e)
    read(B, E + 600)

    def withheld(first, end):
        asked_of.append((first, end))
        return first < E - 60 and E - 120 < end                                   # the interval ended 60 s before the first read
    back = ladder.Backcheck(st, withheld=withheld)
    back.closed(A, E + 120, "yes")
    back.closed(B, E + 660, "no")
    back.plan(E + 900)
    assert asked_of == [(E - 120, E + 120), (E + 480, E + 660)]                   # from the start of the minute before the first read to a minute after the last
    assert st.markets()[A]["note"] == "a closed interval: never asked" and back.counts["markets_never_asked_as_a_closed_interval"] == 1
    assert back.request()["market"] == B and back.counts["requests_planned"] == 1 and back.counts["markets_never_asked_as_protected"] == 0
    back.want = None
    back.plan(E + 905)
    assert len(asked_of) == 2                                                     # settled for good, and B was asked for a moment ago
    st.close()


def test_a_closed_interval_named_after_a_request_was_planned_drops_it_and_settles_its_market(tmp_path):
    """Up to twenty seconds lie between the plan and the poller that makes the request. Refused there, it would end its source for
    good; it is dropped at the next second, and the next market's turn comes."""
    st, shut = ladder.QuoteStore(str(tmp_path / "ladder.db")), []
    for market, e in ((A, E), (B, E + 600)):
        st.put_read({"market": market, "minute": e, "hour": E + 3600, "strike": 50100.0, "event": "E", "read": [["E-T1", 50000.0]], "below": 1, "whole": True, "unknown": {},
                     "young": [], "problem": None})
    back = ladder.Backcheck(st, withheld=lambda first, end: any(a < end and first < b for a, b in shut))
    back.closed(A, E + 120, "yes")
    back.closed(B, E + 660, "no")
    back.plan(E + 900)
    back.plan(E + 901)
    assert back.request()["market"] == A and back.counts["markets_never_asked_as_a_closed_interval"] == 0
    shut.append((E - 30, E))                                                      # named now, for the recent past
    back.plan(E + 902)                                                            # looked at every second, not only when a request is due
    assert back.request() is None and back.counts["markets_never_asked_as_a_closed_interval"] == 1
    assert (st.markets()[A]["note"], st.markets()[A]["last_answered_s"]) == ("a closed interval: never asked", None)
    back.plan(E + 905)
    assert back.request()["market"] == B and back.counts["requests_planned"] == 2
    st.close()


def test_a_market_read_before_the_first_second_a_run_may_ask_for_is_settled_whole_and_never_asked_for(tmp_path):
    """`earliest_s`: the record outlives a run and its permission, and the request begins with the minute before the first read."""
    def read(st, market, *ends):
        for e in ends:
            st.put_read({"market": market, "minute": e, "hour": E + 3600, "strike": 50100.0, "event": "E", "read": [["E-T1", 50000.0]], "below": 1, "whole": True,
                         "unknown": {}, "young": [], "problem": None})
    st = ladder.QuoteStore(str(tmp_path / "ladder.db"))
    read(st, A, E, E + 60, E + 120)
    read(st, B, E + 600)
    back = ladder.Backcheck(st, earliest_s=E - 119)                                # one second too late for the candle of E - 60
    back.closed(A, E + 180, "yes")
    back.closed(B, E + 660, "no")
    back.plan(E + 900)
    note = "from before this run's permission: never asked"
    kept = st.markets()[A]
    assert (kept["answered"], kept["asked"], kept["last_asked_s"], kept["last_answered_s"], kept["note"]) == (2, 0, None, None, note)
    assert back.request()["market"] == B and back.request()["start_ts"] == E + 540 and back.report() == {
        **dict.fromkeys(back.counts, 0), "requests_planned": 1, "markets_never_asked_as_from_before_the_permission": 1, "waiting_for_an_answer": True}
    back.want = None
    for s in range(E + 905, E + 20_000, 5):
        back.plan(s)
        assert back.want is None or back.want["market"] == B, s                    # not later either, and not its later minutes alone
        back.want = None
    st.close()
    for earliest in (E - 120, None):                                               # from that second on, or where nothing limits it: asked
        st = ladder.QuoteStore(str(tmp_path / f"ladder-{earliest}.db"))
        read(st, A, E, E + 60, E + 120)
        back = ladder.Backcheck(st, earliest_s=earliest)
        back.closed(A, E + 180, "yes")
        back.plan(E + 900)
        assert back.request()["market"] == A and back.request()["start_ts"] == E - 60 and st.markets()[A]["note"] is None
        st.close()


def test_the_candle_read_is_refused_before_anything_is_sent(tmp_path):
    class Transport:
        def __init__(self, *answers):
            self.answers, self.calls = list(answers), []

        def __call__(self, method, host, path, headers, body):
            self.calls.append((method, host, path, body))
            return self.answers.pop(0)
    after = int(guards.PROTECTED_END_MS // 1000) + 6 * 86_400                        # January 2027
    tr = Transport((200, b'{"markets":[]}'), (429, b""), (500, b""))
    c = kc.KalshiClient("prod", "acct", "key-id", lambda m: "sig", transport=tr, clock=lambda: float(after))
    path = str(tmp_path / "control.db")
    led = L.Ledger(path, clock=Clock(after * 1000))
    sealed = L.Ledger(str(tmp_path / "sealed.db"), clock=Clock(after * 1000))
    guards.ack_release(led, guards.RELEASE_STATEMENT, "owner", read_completed_ms=guards.READ_SCHEDULED_MS, evidence="made up, in a test")
    grant_all(led)
    btc = [f"KXBTCD-27JAN0516-T{90000 + 250 * i}" for i in range(10)]
    for tickers, a, b, shown, error in (
            ([], after, after + 600, led, PermitError),                             # no ticker
            ([f"X-T{i}" for i in range(101)], after, after + 60, led, PermitError),     # more than the documented hundred
            (["X-T1", "X-T1"], after, after + 60, led, PermitError),
            (["X-T1"], after + 60, after, led, PermitError),                        # an empty range
            (btc, after, after + 60_000, led, PermitError),                         # more than 10,000 candle periods in all
            (["KXBTCD-26DEC1017-T90000"], after, after + 60, led, guards.IsolationError),      # a ticker dated inside the window
            (["X-T1"], guards.PROTECTED_END_MS // 1000 + 30, after, led, guards.IsolationError),   # its first minute began inside the window
            (["X-T1"], guards.PROTECTED_START_MS // 1000 - 600, guards.PROTECTED_START_MS // 1000, led, guards.IsolationError),
            (btc, after, after + 600, None, guards.NotReleased),                    # a BTC ladder without the acknowledgment shown with the call
            (btc, after, after + 600, sealed, guards.NotReleased)):
        with pytest.raises(error):
            c.candles_text(tickers, a, b, control_ledger=shown)
    assert tr.calls == []                                                           # none of the above left the machine
    assert c.candles_text(btc, after, after + 600, control_ledger=led) == '{"markets":[]}'
    method, host, path_asked, body = tr.calls[0]
    assert (method, host, body) == ("GET", "external-api-read.kalshi.com", None)             # a read: the read host
    assert path_asked == f"/trade-api/v2/markets/candlesticks?market_tickers={'%2C'.join(btc)}&start_ts={after}&end_ts={after + 600}&period_interval=1"
    with pytest.raises(RateLimited):
        c.candles_text(btc, after, after + 600, control_ledger=led)
    with pytest.raises(ExchangeError):
        c.candles_text(btc, after, after + 600, control_ledger=led)
    led.close(), sealed.close()


def test_the_candle_poll_checks_the_release_at_every_call_and_asks_only_what_is_due(tmp_path, monkeypatch):
    class Api:
        def __init__(self):
            self.calls, self.text = [], '{"markets":[]}'

        def candles_text(self, tickers, start_ts, end_ts, *, control_ledger=None):
            self.calls.append((list(tickers), start_ts, end_ts, isinstance(control_ledger, permissions.Pass) and control_ledger.released))
            return self.text
    after = int(guards.PROTECTED_END_MS // 1000) + 6 * 86_400
    path, api, due = str(tmp_path / "control.db"), Api(), {"x": None}
    led = L.Ledger(path, clock=Clock(after * 1000))
    fetch = live.ladder_candle_fetch(path, api, lambda: due["x"])
    with pytest.raises(live.SourceBlocked, match="KT_OFFLINE"):                     # every test runs with KT_OFFLINE=1
        fetch()
    monkeypatch.delenv("KT_OFFLINE")
    with pytest.raises(guards.NotReleased):                                         # sealed: the client is never reached
        fetch()
    guards.ack_release(led, guards.RELEASE_STATEMENT, "owner", read_completed_ms=guards.READ_SCHEDULED_MS, evidence="made up, in a test")
    grant_all(led)
    led.close()
    assert fetch() == "{}" and api.calls == []                                      # nothing due: nothing asked
    due["x"] = {"market": A, "tickers": ["KXBTCD-27JAN0516-T90000"], "start_ts": after, "end_ts": after + 120, "first": after + 60, "last": after + 60, "round": 1}
    got = json.loads(fetch())
    assert got == {"asked": due["x"], "answer": {"markets": []}} and api.calls == [(["KXBTCD-27JAN0516-T90000"], after, after + 120, True)]
    api.text = "<html>"
    with pytest.raises(ExchangeError):
        fetch()
    api.text = "[]"
    with pytest.raises(ExchangeError):
        fetch()

    def over():
        raise RuntimeError("the authorization's window is over")
    with pytest.raises(RuntimeError):                                               # the caller's own check comes before anything else
        live.ladder_candle_fetch(path, api, lambda: due["x"], check=over)()
    assert len(api.calls) == 3


# ------------------------------------------------------------------------------------------ live quotes against published candles
MS = 1_000_000
M = E + 60                                           # the minute end the differences of `scene` are made around
READ = [tk(k) for k in STRIKES[:10]]                 # the rule's ten strikes around 50100


def scene(tmp_path):
    """Market A reads three minute ends (E, M, M + 60) around K = 50100, every book at 0.40 / 0.50 to begin with.
      49000, 49250   their snapshots come only after E: unknown at E, known from M on
      50250 (+1)     its ask falls to 0.48 three seconds BEFORE M
      50000 (-1)     its bid rises to 0.41 in a message the exchange stamped 5 ms before M and this engine received 400 ms after it"""
    r = Rig(tmp_path)
    r.books(E - 20, [k for k in STRIKES if k not in (49000, 49250)])
    r.run(E - 20, E)
    r.judge(A, E + 1, 50100.0)
    for k in (49000, 49250):
        r.quotes.hold((E + 10) * NS, 1, snap(tk(k), seq=2))
    r.quotes.hold((M - 3) * NS, 1, delta(tk(50250), "no", "0.5200", "5.00", seq=3, ts_ms=M * 1000 - 3050))
    r.quotes.hold(M * NS + 400 * MS, 1, delta(tk(50000), "yes", "0.4100", "5.00", seq=4, ts_ms=M * 1000 - 5))
    r.run(E + 1, M)
    r.judge(A, M + 1, 50100.0)
    r.run(M + 1, M + 60)
    r.judge(A, M + 61, 50100.0)
    r.run(M + 61, M + 90)                                                           # the changes around the last minute end are written
    r.close_s = M + 120
    return r


def published(**other):
    """The candles the exchange would publish for `scene`, as this test makes them up. `other` maps (strike, minute end)
    to another (bid, ask), or to None for no candle at all."""
    quotes = {(50000, M): ("0.4100", "0.5000"), (50000, M + 60): ("0.4100", "0.5000"),          # the exchange had the change inside the minute
              (50250, M): ("0.4000", "0.5000"), (50250, M + 60): ("0.4000", "0.4800"),          # the candle of M closes on the OLDER quote
              (50500, M): ("0.3000", "0.6000"),                                                 # a quote the live book never showed
              (49750, M): None,                                                                 # no candle for the minute
              (49500, M): (None, None),                                                         # a candle without a quote
              (49000, E): None}                                                                 # unknown live, and no candle either
    quotes.update(other.get("other", {}))
    out = []
    for k in STRIKES[:10]:
        for e in (E, M, M + 60):
            q = quotes.get((k, e), ("0.4000", "0.5000"))
            if q is not None:
                out.append(candle(tk(k), e, *q))
    return out


def fetched(r, rows, at_s=None):
    back = ladder.Backcheck(r.store)
    back.closed(A, r.close_s, "yes")
    back.plan((at_s or r.close_s + 125) // 5 * 5)
    asked = back.request()
    back.on_answer(answer(asked, rows), ((at_s or r.close_s + 125) + 1) * NS)
    return back


def test_the_comparison_counts_what_differs_by_how_much_where_and_when(tmp_path):
    r = scene(tmp_path)
    back = ladder.Backcheck(r.store)
    back.closed(A, r.close_s, "yes")
    before = ladder.reconcile(r.store)                                              # nothing fetched yet: nothing is compared, nothing is assumed equal
    assert (before["market_minutes"], before["market_minutes_read_whole"], before["market_minutes_not_fetched_yet"], before["market_minutes_compared"]) == (3, 2, 3, 0)
    assert before["strikes"] == {} and before["share_of_strikes_equal"] is None and before["share_of_market_minutes_with_every_strike_equal"] is None
    back.plan(r.close_s + 125)
    asked = back.request()
    assert asked["tickers"] == sorted(READ) and (asked["first"], asked["last"]) == (E, M + 60)
    back.on_answer(answer(asked, published()), (r.close_s + 126) * NS)
    rep = ladder.reconcile(r.store)
    assert (rep["market_minutes"], rep["market_minutes_read_whole"], rep["market_minutes_not_fetched_yet"], rep["market_minutes_compared"]) == (3, 2, 0, 3)
    assert rep["strikes"] == {"equal": 23, "no live quote, no candle": 1, "no live quote, candle published": 1, "candle published without a quote": 1,
                              "no candle published": 1, "bid differs": 1, "ask differs": 1, "both differ": 1}
    assert rep["strikes_compared"] == 30 and rep["share_of_strikes_equal"] == round(23 / 30, 6)
    assert rep["market_minutes_with_every_strike_equal"] == 1 and rep["share_of_market_minutes_with_every_strike_equal"] == round(1 / 3, 6)
    assert rep["market_minutes_with_the_two_strikes_around_K_equal"] == 2          # at M both strikes next to K differ
    assert rep["market_minutes_where_the_listing_as_last_seen_gives_other_strikes"] == 0 and rep["market_minutes_with_a_strike_in_its_first_minute"] == 0
    assert rep["by_state_of_the_live_book"] == {
        "two-sided": {"equal": 23, "candle published without a quote": 1, "no candle published": 1, "bid differs": 1, "ask differs": 1, "both differ": 1},
        "unknown: no book snapshot on this connection yet": {"no live quote, no candle": 1, "no live quote, candle published": 1}}
    assert rep["by_position_from_K"] == {
        "-5": {"no live quote, no candle": 1, "equal": 2}, "-4": {"no live quote, candle published": 1, "equal": 2},
        "-3": {"equal": 2, "candle published without a quote": 1}, "-2": {"equal": 2, "no candle published": 1}, "-1": {"equal": 2, "bid differs": 1},
        "1": {"equal": 2, "ask differs": 1}, "2": {"equal": 2, "both differ": 1}, "3": {"equal": 3}, "4": {"equal": 3}, "5": {"equal": 3}}
    assert list(rep["by_position_from_K"]) == ["-5", "-4", "-3", "-2", "-1", "1", "2", "3", "4", "5"]
    # by how much
    assert rep["difference_of_the_bid"] == {"up to 0.01 dollars": 1, "over 0.05 dollars": 1}
    assert rep["difference_of_the_ask"] == {"up to 0.02 dollars": 1, "over 0.05 dollars": 1}
    assert rep["difference_of_the_mid_cents"] == {"n": 3, "mean_absolute": "0.500", "largest": "1.0000"}
    # and when the live book showed what the candle shows, by this engine's own stamps
    assert rep["when_the_live_book_showed_the_candle"] == {
        "up to 500 ms after the minute's end": 1,                                   # 50000: this engine heard of the change 400 ms late
        "up to 5000 ms before the minute's end": 1,                                 # 50250: the candle closes on a quote that stopped standing 3 s earlier
        "never: the live quote did not change around the minute's end": 1}          # 50500: nothing the live book ever showed
    # a read made later, "as of the minute's end by the exchange's own stamps", would have given the candle for one of the three
    assert rep["differing_strikes_equal_when_read_by_the_exchanges_stamps"] == 1 and rep["differing_strikes_with_no_stamped_change_on_record"] == 1
    assert rep["that_change_had_arrived_within"] == {"1 s": 1, "2 s": 1, "5 s": 1, "10 s": 1, "20 s": 1, "30 s": 1}
    assert rep["candles_fetched_more_than_once"] == 0 and rep["candles_that_changed_between_fetches"] == 0
    ex = {x["ticker"]: x for x in rep["examples"]}
    assert set(ex) == {tk(50000), tk(50250), tk(50500)} and ex[tk(50000)] == {
        "market": A, "minute_end": M, "ticker": tk(50000), "position_from_K": -1, "live": ["0.4000", "0.5000", "two-sided"], "candle": ["0.4100", "0.5000"],
        "when_the_live_book_showed_it": "up to 500 ms after the minute's end"}
    assert rep["record"]["candles"] == 28 and rep["record"]["reads"] == 3 and ladder.reconcile(r.store, examples=0)["examples"] == []
    # a range of minute ends: only the reads inside it
    only = ladder.reconcile(r.store, from_s=M, to_s=M + 60)
    assert only["market_minutes"] == 1 and only["strikes"]["equal"] == 5 and only["strikes_compared"] == 10
    # the second fetch an hour later: a candle that was revised is noticed, and the LATEST copy is the one compared
    back.plan(r.close_s + 3600)
    again = published(other={(51250, M + 60): ("0.3800", "0.5000")})
    back.on_answer(answer(back.request(), again), (r.close_s + 3601) * NS)
    rep = ladder.reconcile(r.store)
    assert rep["candles_fetched_more_than_once"] == 28 and rep["candles_that_changed_between_fetches"] == 1
    assert rep["strikes"]["bid differs"] == 2 and rep["strikes"]["equal"] == 22 and rep["market_minutes_with_every_strike_equal"] == 0
    assert tuple(r.store.candle(tk(51250), M + 60))[3:6] == (r.close_s + 3601, "0.4000", "0.5000")       # when it was fetched last, and the first copy beside it
    assert rep["when_the_live_book_showed_the_candle"]["never: the live quote did not change around the minute's end"] == 2
    r.store.close()


def test_the_operator_reads_the_comparison_and_exports_it_from_files_alone(tmp_path, capsys):
    from kalshi_trading import cli
    state = tmp_path / "state"
    cfg = tmp_path / "kt.toml"
    cfg.write_text(f'state_dir = "{state}"\nartifacts_dir = "{tmp_path / "artifacts"}"\n')
    assert cli.main(["--config", str(cfg), "ladder", "report"]) == 1 and "NO RECORD" in capsys.readouterr().out      # before any shadow run: nothing to read
    r = scene(state / "shadow")
    fetched(r, published())
    r.store.close()
    assert cli.main(["--config", str(cfg), "ladder", "report"]) == 0
    said = capsys.readouterr().out
    assert "market-minutes read 3; read whole 2; published candles fetched for 3 (not fetched yet: 0)" in said
    assert "strikes compared 30: equal: 23; " in said and "(equal: 76.67%)" in said and "position -1 from K: equal: 2; bid differs: 1" in said
    assert "when the live book showed the candle's quote: up to 500 ms after the minute's end: 1" in said and ladder.NOT_EVIDENCE in said
    assert f"e.g. {A} minute end 2026-11-18 12:11:00 UTC {tk(50000)} (position -1): live 0.4000/0.5000 (two-sided), candle 0.4100/0.5000" in said
    assert cli.main(["--config", str(cfg), "ladder", "report", "--json", "--examples", "0", "--since", iso(M)[:16], "--until", iso(M + 60)[:16]]) == 0
    rep = json.loads(capsys.readouterr().out)
    assert rep["market_minutes"] == 1 and rep["strikes_compared"] == 10 and rep["examples"] == []
    assert cli.main(["--config", str(cfg), "ladder", "export", "--out", str(tmp_path / "export.json")]) == 0
    assert "markets with fetched candles 1; hours 1; seconds 3" in capsys.readouterr().out
    ex = json.loads((tmp_path / "export.json").read_text())
    assert list(ex["markets"]) == [A] and [len(x["handed"]) for x in ex["markets"][A]["minutes"]] == [8, 10, 10]
    # nothing was written into the record by reading it, and the commands leave the store's own file as it was
    assert sorted(p.name for p in (state / "shadow").iterdir() if not p.name.startswith("ladder.db")) == []


def test_a_strike_listed_late_shows_as_a_listing_difference_and_its_candles_are_asked_for_too(tmp_path):
    """The exchange lists a strike this engine's listing poll has not seen yet: the rule here read other strikes than a
    researcher with the complete listing would have. Counted, and the missing strike's candle is fetched as well."""
    r = Rig(tmp_path, rows=listing_rows([k for k in STRIKES if k != 50250]))
    r.books(E - 20)
    r.run(E - 20, E)
    v = r.judge(A, E + 1, 50100.0)
    assert [k for _, k in v["read"]] == [49000, 49250, 49500, 49750, 50000, 50500, 50750, 51000, 51250, 51500] and v["whole"] is True
    r.listing.on_listing(text(listing_rows()), (E + 20) * NS)                       # the poll catches up: 50250 was open all along
    r.run(E + 1, M)
    w = r.judge(A, M + 1, 50100.0)
    assert [k for _, k in w["read"]] == [49000, 49250, 49500, 49750, 50000, 50250, 50500, 50750, 51000, 51250] and w["whole"] is True
    r.run(M + 1, M + 30)
    back = ladder.Backcheck(r.store)
    back.closed(A, M + 60, "no")
    back.plan(M + 60 + 125)
    asked = back.request()
    assert asked["tickers"] == sorted(tk(k) for k in STRIKES[:11])                  # the ten read at either minute and the one a complete listing gives
    back.on_answer(answer(asked, [candle(t, e) for t in asked["tickers"] for e in (E, M)]), (M + 190) * NS)
    rep = ladder.reconcile(r.store)
    assert rep["market_minutes_where_the_listing_as_last_seen_gives_other_strikes"] == 1 and rep["strikes"] == {"equal": 20}
    # what the strategy environment is given to re-price it: per minute what was handed, per hour the listing as last seen and what was published
    out = ladder.export(r.store)
    assert set(out) == {"what", "second_keys", "markets", "hours"} and out["second_keys"] == list(ladder.SECOND_KEYS) + ["t_s"]
    minutes = out["markets"][A]["minutes"]
    assert [(m["end_s"], m["strike"], m["hour_s"], m["event"], m["whole"]) for m in minutes] == [(E, 50100.0, CLOSE, EVENT, True), (M, 50100.0, CLOSE, EVENT, True)]
    assert [x["ticker"] for x in minutes[0]["handed"]] == [tk(k) for k in (49000, 49250, 49500, 49750, 50000, 50500, 50750, 51000, 51250, 51500)]
    assert [x["floor_strike"] for x in minutes[1]["listing"]] == STRIKES[:10] and minutes[1]["handed"][5] == live.candle_row(tk(50250), M, "0.4000", "0.5000")
    hour = out["hours"][str(CLOSE)]
    assert [x["floor_strike"] for x in hour["listing"]] == STRIKES and len(hour["published"]) == 21 and "_listed" not in hour
    # at E the ten that were read and the one a complete listing gives; at M the two are the same ten (51500 is in neither)
    assert {(c["ticker"], c["end_period_ts"]) for c in hour["published"]} == {(tk(k), E) for k in STRIKES[:11]} | {(tk(k), M) for k in STRIKES[:10]}
    assert out["markets"][A]["result"] == "no" and out["markets"][A]["close_s"] == M + 60
    seconds = out["markets"][A]["seconds"]
    assert [s[-1] for s in seconds] == [E + 1, M + 1] and seconds[0][out["second_keys"].index("strike_from_the_frame")] == 50100.0
    json.dumps(out)                                                                 # it is written to a file for the strategy environment
    r.store.close()


@pytest.mark.parametrize("its_candle, kind, equal", [
    (None, "no candle published (as the rule here had it)", True),
    ((None, None), "candle published without a quote (it would not have counted)", True),
    (("0.4000", "0.5000"), "candle published with a quote: research had a row the rule here did not, equal to the book then", False),
    (("0.3900", "0.5000"), "candle published with a quote: research had a row the rule here did not, different from the book then", False)])
def test_a_strike_in_its_first_minute_is_compared_apart(tmp_path, its_candle, kind, equal):
    """Whether the exchange publishes a candle for the minute a strike opened in is not known. The comparison says
    what it published: nothing (the rule here had what research had), or a row the rule here was not handed."""
    r = Rig(tmp_path, rows=listing_rows(opens={50250: E - 30}))
    r.books(E - 20)
    r.run(E - 20, E)
    assert r.judge(A, E + 1, 50100.0)["young"] == [tk(50250)]
    r.run(E + 1, E + 30)
    r.close_s = E + 60
    rows = [candle(tk(k), E) for k in STRIKES[:10] if k != 50250] + ([] if its_candle is None else [candle(tk(50250), E, *its_candle)])
    fetched(r, rows)
    rep = ladder.reconcile(r.store)
    assert rep["market_minutes_with_a_strike_in_its_first_minute"] == 1 and rep["strikes_in_their_first_minute_whose_row_was_kept_back"] == {kind: 1}
    assert rep["strikes"] == {"equal": 9} and rep["strikes_compared"] == 9          # the young strike is not among the rows the rule was handed
    assert rep["market_minutes_with_every_strike_equal"] == int(equal) and rep["market_minutes_with_the_two_strikes_around_K_equal"] == int(equal)
    minute = ladder.export(r.store)["markets"][A]["minutes"][0]
    assert tk(50250) not in [x["ticker"] for x in minute["handed"]] and len(minute["handed"]) == 9 and len(minute["listing"]) == 10
    r.store.close()


# ------------------------------------------------------------------------------------------ what a block cost, by cause
def test_the_difference_between_the_frozen_ledger_and_the_pilot_is_split_by_cause_and_adds_up():
    def line(ts, pilot_status, reason=None, frozen_status="filled", frozen_pnl="0.40", pilot_pnl=None, side="yes"):
        return {"ticker": A, "decision_ts": ts, "side": side, "pilot_status": pilot_status, "pilot_reason": reason, "frozen_status": frozen_status,
                "frozen_pnl": None if frozen_pnl is None else D(frozen_pnl), "pilot_pnl": None if pilot_pnl is None else D(pilot_pnl)}
    rows = [line(1000, "filled", pilot_pnl="0.40"), line(2000, "blocked", "safeguard"), line(3000, "blocked", "safeguard", frozen_pnl="-0.55"),
            line(4000, "blocked", "safeguard", frozen_status="unfilled", frozen_pnl="0"), line(5000, "blocked", "cap", frozen_pnl="0.10"),
            line(6000, "blocked", "safeguard"), line(7000, None, frozen_pnl="0.25"), line(8000, "blocked", None, frozen_status=None, frozen_pnl=None)]
    kinds = {(A, 2000, "yes"): live.SAFEGUARD_KINDS["ladder"], (A, 3000, "yes"): live.SAFEGUARD_KINDS["ladder"], (A, 4000, "yes"): live.SAFEGUARD_KINDS["late"]}
    got = measure.by_cause(rows, kinds)
    assert list(got) == sorted(got) and set(got) == {
        "safeguard: hourly ladder not read whole", "safeguard: decided too long after its second", "safeguard: kind not recorded", "blocked: cap",
        "blocked: reason not recorded", "sent by the pilot", "not in the pilot's ledger"}
    lad = got["safeguard: hourly ladder not read whole"]                            # one win kept from the pilot and one loss kept from it
    assert lad == {"decisions": 2, "in_the_frozen_ledger": 2, "filled_in_the_frozen_ledger": 2, "unknown_in_the_frozen_ledger": 0,
                   "frozen_pnl": D("-0.15"), "pilot_pnl": D("0"), "frozen_minus_pilot": D("-0.15")}
    assert got["safeguard: decided too long after its second"]["filled_in_the_frozen_ledger"] == 0
    assert got["blocked: reason not recorded"] == {"decisions": 1, "in_the_frozen_ledger": 0, "filled_in_the_frozen_ledger": 0,
                                                    "unknown_in_the_frozen_ledger": 0, "frozen_pnl": D("0"), "pilot_pnl": D("0"),
                                                    "frozen_minus_pilot": D("0")}
    assert got["sent by the pilot"]["frozen_minus_pilot"] == 0 and got["not in the pilot's ledger"]["frozen_minus_pilot"] == D("0.25")
    frozen, pilot = sum(r["frozen_pnl"] or 0 for r in rows), sum(r["pilot_pnl"] or 0 for r in rows)
    assert sum(c["frozen_minus_pilot"] for c in got.values()) == frozen - pilot == D("0.60")        # the causes add up to the whole difference
    assert sum(c["decisions"] for c in got.values()) == len(rows)
    # without a frozen ledger nothing is said about what a block kept the pilot from
    bare = measure.by_cause(rows, kinds, has_frozen=False)
    assert all(c["frozen_pnl"] is None and c["frozen_minus_pilot"] is None for c in bare.values()) and bare["sent by the pilot"]["pilot_pnl"] == D("0.40")
    # market after market: the tables add up, as Decimals or as the text a report holds; a missing frozen figure stays out of the sum
    as_text = {k: {n: (str(v) if isinstance(v, D) else v) for n, v in c.items()} for k, c in got.items()}
    total = measure.add_causes(measure.add_causes(measure.add_causes({}, got), as_text), bare)
    assert total["safeguard: hourly ladder not read whole"] == {"decisions": 6, "in_the_frozen_ledger": 6, "filled_in_the_frozen_ledger": 6,
                                                                "unknown_in_the_frozen_ledger": 0, "frozen_pnl": D("-0.30"),
                                                                "pilot_pnl": D("0"), "frozen_minus_pilot": D("-0.30")}
    # an order whose frozen outcome is unknown (the frozen code could not read the book) is counted under its cause and
    # carries no dollars: it is in neither sum, so the causes still add up to the difference between the known figures
    more = rows + [line(9000, "blocked", "cap", frozen_status="unavailable", frozen_pnl=None), line(9500, "filled", frozen_status="closed", frozen_pnl=None,
                                                                                                  pilot_pnl="0.20")]
    again = measure.by_cause(more, kinds)
    assert again["blocked: cap"] == {"decisions": 2, "in_the_frozen_ledger": 2, "filled_in_the_frozen_ledger": 1, "unknown_in_the_frozen_ledger": 1,
                                     "frozen_pnl": D("0.10"), "pilot_pnl": D("0"), "frozen_minus_pilot": D("0.10")}
    assert again["sent by the pilot"]["unknown_in_the_frozen_ledger"] == 1 and again["sent by the pilot"]["frozen_minus_pilot"] == D("0.40") - D("0.60")
    cap = measure.cap_effect(again)
    assert (cap["decisions_blocked_by_the_caps"], cap["of_those_with_an_unknown_frozen_outcome"], cap["dollars"]) == (2, 1, D("0.10"))
    assert cap["covers"] == "only the blocked decisions whose frozen outcome is known"
    assert measure.add_causes({}, again)["blocked: cap"]["unknown_in_the_frozen_ledger"] == 1
    assert total["sent by the pilot"]["pilot_pnl"] == D("1.20") and total["sent by the pilot"]["frozen_pnl"] == D("0.80")
    assert measure.add_causes({}, None) == {}
