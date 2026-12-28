"""`kt feed-check` after Prompt 26: what it counts of Kalshi's book text, what it asks of the frozen fill reader, when
an input has sent enough to be judged, what its result means, and the STOP rule.

  counts        Kalshi's messages by type; each book change's exchange stamp (`msg.ts_ms`) as valid, absent or invalid;
                each snapshot's sending stamp; trades per venue; index ticks. Nothing is ever put in a stamp's place.
  the sample    the first messages of Kalshi's stream, exactly as received (the same text objects), a whole beginning
                and never a selection, bounded, in memory only.
  the reading   `frozen_reading`: each verdict, on crafted answers of the frozen reader. The reader itself, on text of
                each shape, is the private test `tests/test_book_text_private.py`.
  enough        each input by itself against the PROVISIONAL minimums; nothing received is never a healthy stream.
  asked or not  a poll that had nothing due is no message, no evidence and no fault: never "usable".
  refused       a venue's own answer that a subscription failed: "denied" with nothing received, a problem with data.
  the result    `diagnostic_result`: success is not eligibility, and an input that was not attached is named. A set
                granted in part is judged on what was attached.
  STOP          it starts only with every STOP switch set, ends within a second when one is lifted, changes none; a
                switch this user cannot examine counts as set and is reported as not verified.

Everything here is invented: tickers, prices, stamps, counts. No network (conftest forbids every socket; the run-level
tests use the fake transports of test_feed_check.py). `Reader` below is a UNIT-TEST DOUBLE of the frozen reader: it
answers what a test tells it to and is never used where a run's evidence is made."""
from __future__ import annotations

import json
import os

import pytest
from test_feed_check import PERMISSION, ChattyWs, World, files, start
from test_feed_check import gates  # noqa: F401 - a fixture
from test_series import BTC, jan

from kalshi_trading import cli, guards
from kalshi_trading.modes import feed_check as fc
from kalshi_trading.strategy_a import client, live, roll, sources

NS, MS = 1_000_000_000, 1_000_000
OPEN_S = jan(15)                                   # the made-up market: 15:00 to 15:15 on 5 January 2027 (test_series)
OPEN_MS, CLOSE_MS = OPEN_S * 1000, (OPEN_S + 900) * 1000
OTHER = "KXBTC15M-27JAN051530-30"                  # a second made-up market


# ------------------------------------------------------------------------------------------------ made-up texts
def env(kind: str, seq: int, msg: dict, sent_ms=..., *, sid: int = 2, compact: bool = True) -> str:
    d = {"type": kind, "sid": sid, "seq": seq, "msg": msg}
    if sent_ms is not ...:
        d["sending_ts_ms"] = sent_ms
    return json.dumps(d, separators=(",", ":")) if compact else json.dumps(d)


def snapshot(seq: int, at_ms: int, ticker: str = BTC, **kw) -> str:
    return env("orderbook_snapshot", seq, {"market_ticker": ticker, "market_id": "made-up", "clock": 0,
                                           "yes_dollars_fp": [["0.4600", "40.00"]], "no_dollars_fp": [["0.4800", "40.00"]]}, at_ms - 40, **kw)


def change(seq: int, at_ms: int, ticker: str = BTC, stamp=..., **kw) -> str:
    msg = {"market_ticker": ticker, "market_id": "made-up", "clock": seq, "price_dollars": "0.4600", "delta_fp": "1.00", "side": "yes"}
    if stamp is ...:
        msg["ts_ms"] = at_ms - 55
    elif stamp != "absent":
        msg["ts_ms"] = stamp
    return env("orderbook_delta", seq, msg, at_ms - 40, **kw)


def tick(seq: int, at_ms: int) -> str:
    return env("cfbenchmarks_value", seq, {"data": json.dumps({"type": "value", "id": "BRTI", "value": 97000.5, "time": at_ms - 60})}, at_ms - 40, sid=1)


def books_other(f) -> dict:
    return f.t.sample["books"][OTHER]


def iso(ms: int) -> str:
    from datetime import datetime, timezone
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).isoformat().replace("+00:00", "Z")


def coinbase_trade(n: int, at_ms: int) -> str:
    return json.dumps({"type": "match", "trade_id": n, "sequence": 1000 + n, "product_id": "BTC-USD", "price": "97000.00", "size": "0.01",
                       "side": "sell", "time": iso(at_ms - 40)})


def kraken_trades(n: int, at_ms: int, rows: int = 1) -> str:
    return json.dumps({"channel": "trade", "type": "update", "data": [{"symbol": "BTC/USD", "side": "buy", "price": 97000.0, "qty": 0.01,
                                                                        "ord_type": "market", "trade_id": n + i, "timestamp": iso(at_ms - 40)}
                                                                       for i in range(rows)]})


def bitstamp_trade(n: int, at_ms: int) -> str:
    return json.dumps({"event": "trade", "channel": "live_trades_btcusd", "data": {"id": n, "amount": 0.01, "amount_str": "0.01000000", "price": 97000,
                                                                                    "price_str": "97000", "type": 0, "microtimestamp": str((at_ms - 40) * 1000)}})


def options_trades(n: int, at_ms: int, rows: int = 1) -> str:
    return json.dumps({"jsonrpc": "2.0", "method": "subscription", "params": {"channel": "trades.option.BTC.raw", "data": [
        {"timestamp": at_ms - 40, "iv": 45.5, "index_price": 97000.0, "amount": 1.0, "instrument_name": "BTC-6JAN27-97000-C", "direction": "buy",
         "trade_id": str(n + i), "trade_seq": n + i} for i in range(rows)]}})


class Feed:
    """A tally fed by hand, as the pump's observer is: every message with the receipt stamp the test gives it."""

    def __init__(self, start_s: int = OPEN_S + 60):
        self.start_s = start_s
        self.t = fc.Tally(live.PILOT_SILENCE_MS, start_s)
        self.texts: list[str] = []

    def up(self, *names) -> "Feed":
        for name in names:
            self.t.observe(name, "connected", None, self.start_s * NS, self.start_s * NS)
        return self

    def put(self, name: str, text, at_ms: int) -> None:
        if name == "kalshi":
            self.texts.append(text)
        self.t.observe(name, "raw", text, at_ms * MS, at_ms * MS)

    def book(self, first_s: int, last_s: int, *, ticker: str = BTC, seq: int = 0, open_ms: int = OPEN_MS, **kw) -> int:
        """A snapshot received 100 ms after `first_s` seconds into the market and a change in each later second to `last_s`."""
        seq += 1
        self.put("kalshi", snapshot(seq, open_ms + first_s * 1000 + 100, ticker), open_ms + first_s * 1000 + 100)
        for s in range(first_s + 1, last_s + 1):
            seq += 1
            self.put("kalshi", change(seq, open_ms + s * 1000 + 100, ticker, **kw), open_ms + s * 1000 + 100)
        return seq

    def report(self, *, seconds: int = 120, reading=None, stops=None, status=None, expected=None, **kw) -> dict:
        self.t.expected = list(expected if expected is not None else sorted(self.t.by))
        self.t.finish((self.start_s + seconds) * 1000)
        stops = stops or dict(at_start=fc.stop_states([]), at_end=fc.stop_states([]), lifted_while_it_ran=False)
        return fc.report(status or {}, self.t, [], before=None, after=None, seconds=seconds, ran_s=seconds, ended="its time was up",
                         permission=PERMISSION, paper_blockers=["input kalshi: not shown by the shadow runs' records"], reading=reading,
                         stops=stops, **kw)


class Reader:
    """UNIT-TEST DOUBLE of the frozen reader (`fc.frozen_reader`): it answers `runs` (stretches of book states per
    market, in the order the markets were handed over), the tape counts it is told, and a digest of the text it was
    handed, or what `text` says instead. It records what it was handed."""

    def __init__(self, *runs, tape=None, text=..., fails=None, answer=...):
        self.runs, self.tape, self.text, self.fails, self.answer = runs, tape or {}, text, fails, answer
        self.calls: list = []

    def __call__(self, rows, markets):
        self.calls.append((rows, dict(markets)))
        if self.fails is not None:
            raise self.fails
        if self.answer is not ...:
            return self.answer
        book = {}
        for (t, _), runs in zip(sorted(markets.items(), key=lambda kv: kv[1]), self.runs, strict=True):
            ok = sum(z - a + 1 for a, z, st in runs if st == "ok")
            book[t] = {"seconds": 898, "first_second": 0, "last_second": 897, "ok": ok, "unavailable": 898 - ok, "closed": 0,
                       "first_not_ok": None, "arrival": "one second", "runs": [list(r) for r in runs]}
        tape = {"events": len(rows), "changes": 0, "changes_applied": 0, "snapshots": 1, "reconnections": 0, "sequence_gaps": 0,
                "changes_without_a_stamp": 0, "stamps_running_backwards": 0, "slow_path": 0, **self.tape}
        return {"fills": {t: [] for t in markets}, "tape": tape, "book": book,
                "text": client.text_digest(r[3] for r in rows) if self.text is ... else self.text}


WHOLE = ([0, 98, "unavailable"], [99, 299, "ok"], [300, 897, "unavailable"])       # what the frozen reader answers for a book seen from 100 s to 300 s


def sampled(first_s: int = 100, last_s: int = 300, **kw) -> Feed:
    f = Feed().up("kalshi")
    f.book(first_s, last_s, **kw)
    f.t.markets[BTC] = (OPEN_MS, CLOSE_MS)
    return f


# ------------------------------------------------------------------------------------------------ what it counts
def test_kalshis_messages_are_counted_by_type_and_every_change_stamp_as_valid_absent_or_invalid():
    f = Feed().up("kalshi", "kalshi_hourly")
    at = OPEN_MS + 100_000
    f.put("kalshi", json.dumps({"id": 1, "type": "subscribed", "msg": {"channel": "orderbook_delta", "sid": 2}}), at)
    f.put("kalshi", snapshot(1, at + 1), at + 1)
    f.put("kalshi", env("orderbook_snapshot", 2, {"market_ticker": OTHER, "yes_dollars_fp": [], "no_dollars_fp": []}), at + 2)        # no sending stamp
    f.put("kalshi", env("orderbook_snapshot", 3, {"market_ticker": OTHER}, "soon"), at + 3)                                       # one that is no number
    stamps = [..., ..., ..., "absent", None, str(at), at + 0.5, True, 0, -5]
    for i, stamp in enumerate(stamps):
        f.put("kalshi", change(4 + i, at + 1000 * (i + 1), stamp=stamp), at + 1000 * (i + 1))
    f.put("kalshi", tick(1, at + 20_000), at + 20_000)
    f.put("kalshi", tick(2, at + 21_000), at + 21_000)
    f.put("kalshi", env("trade", 14, {"market_ticker": BTC, "count_fp": "1.00", "yes_price_dollars": "0.4600", "taker_side": "yes"}, at + 22_000), at + 22_000)
    f.put("kalshi_hourly", snapshot(1, at + 5, "KXBTCD-27JAN0516-T97249.99"), at + 5)
    f.put("kalshi_hourly", change(2, at + 900, "KXBTCD-27JAN0516-T97249.99", stamp="absent"), at + 900)
    k, h = f.t.by["kalshi"], f.t.by["kalshi_hourly"]
    assert k["types"] == {"other": 1, "orderbook_snapshot": 3, "orderbook_delta": 10, "cfbenchmarks_value": 2, "trade": 1}
    assert k["change_stamp"] == {"valid": 3, "absent": 2, "invalid": 5}            # a missing key and null are absent; text, a fraction, a truth value, 0, -5 invalid
    assert k["snapshot_sent_stamp"] == {"valid": 1, "absent": 1, "invalid": 1}
    assert h["types"] == {"orderbook_snapshot": 1, "orderbook_delta": 1} and h["change_stamp"] == {"valid": 0, "absent": 1, "invalid": 0}
    assert f.t.by["kalshi_index"]["messages"] == 2                                 # the index ticks, as a stream of their own
    # the receipt lag against the exchange's stamp exists only for the changes that carried one: nothing stands in for the rest
    assert len(f.t.lags["kalshi_book_change"]) == 3 and all(abs(v - 55) < 0.01 for v in f.t.lags["kalshi_book_change"])
    assert books_other(f) == {"snapshots": 2, "changes": 0, "first_snapshot_ms": at + 2, "unstamped": 0}
    books = f.t.sample["books"]
    assert books[BTC] == {"snapshots": 1, "changes": 10, "first_snapshot_ms": at + 1, "unstamped": 7}
    assert f.t.sample["latest_change_ms"] == at + 3000 - 55                        # the latest VALID stamp, and no other
    rep = f.report()
    kb = rep["kalshi_book"]
    assert kb["received"] == {"book_snapshots": 3, "book_changes": 10, "index_ticks": 2, "trades": 1, "other": 1,
                              "unit": "messages of Kalshi's 15-minute stream, by type"}
    assert {k: kb["change_stamp"][k] for k in ("valid", "absent", "invalid", "field")} == {"valid": 3, "absent": 2, "invalid": 5, "field": "msg.ts_ms"}
    assert "nothing (not sending_ts_ms, not the receipt time) is put in its place" in kb["change_stamp"]["note"]
    assert {k: kb["snapshot_sent_stamp"][k] for k in ("valid", "absent", "invalid", "field")} == {"valid": 1, "absent": 1, "invalid": 1, "field": "sending_ts_ms"}
    assert rep["sources"]["kalshi_hourly"]["change_stamp"] == {"valid": 0, "absent": 1, "invalid": 0}
    assert rep["receipt_lag_ms"]["kalshi_book_change"]["values"] == 3
    text = json.dumps(rep)
    for word in (BTC, OTHER, "KXBTC15M-", "KXBTCD-", "made-up", "0.4600", "97000.5"):   # counts only: no name, id, price or index value
        assert word not in text, word


@pytest.mark.parametrize("value, kind", [(1_798_000_000_000, "valid"), (1, "valid"), (None, "absent"), ("1798000000000", "invalid"),
                                         (1_798_000_000_000.0, "invalid"), (True, "invalid"), (False, "invalid"), (0, "invalid"), (-1, "invalid"),
                                         ([1_798_000_000_000], "invalid"), ({"ms": 1}, "invalid")])
def test_a_millisecond_stamp_is_a_positive_whole_number_or_it_is_not_a_stamp(value, kind):
    assert fc.stamp_kind(value) == kind


def test_trades_are_counted_for_each_venue_by_itself_and_an_answer_or_a_book_is_not_a_trade():
    f = Feed().up("coinbase", "kraken", "bitstamp", "deribit")
    at = OPEN_MS + 100_000
    for i in range(7):
        f.put("coinbase", coinbase_trade(i, at + i), at + i)
    f.put("coinbase", json.dumps({"type": "subscriptions", "channels": []}), at + 9)
    f.put("coinbase", json.dumps({"type": "l2update", "product_id": "BTC-USD", "changes": [["buy", "96999.00", "0.5"]], "time": iso(at)}), at + 10)
    f.put("kraken", kraken_trades(1, at, rows=3), at)                              # one message, three trades
    f.put("kraken", json.dumps({"channel": "trade", "type": "snapshot", "data": [{"symbol": "BTC/USD", "side": "buy", "price": 1.0, "qty": 1.0}]}), at + 1)
    f.put("kraken", json.dumps({"channel": "book", "type": "update", "data": [{"symbol": "BTC/USD", "bids": [], "asks": [], "timestamp": iso(at)}]}), at + 2)
    f.put("kraken", json.dumps({"method": "pong", "time_in": iso(at)}), at + 3)
    f.put("bitstamp", bitstamp_trade(1, at), at)
    f.put("bitstamp", json.dumps({"event": "data", "channel": "order_book_btcusd", "data": {"bids": [], "asks": [], "microtimestamp": str(at * 1000)}}), at + 1)
    f.put("deribit", options_trades(1, at, rows=4), at)
    f.put("deribit", json.dumps({"jsonrpc": "2.0", "id": 3, "result": "ok"}), at + 1)
    assert {n: f.t.by[n]["trades"] for n in ("coinbase", "kraken", "bitstamp", "deribit")} == {"coinbase": 7, "kraken": 3, "bitstamp": 1, "deribit": 4}
    rep = f.report()
    assert {n: rep["sources"][n]["trades"] for n in ("coinbase", "kraken", "bitstamp", "deribit")} == {"coinbase": 7, "kraken": 3, "bitstamp": 1, "deribit": 4}
    assert "types" not in rep["sources"]["coinbase"]                               # the text-shape counts are Kalshi's alone


# ------------------------------------------------------------------------------------------------ the sample
def test_the_sample_is_the_beginning_of_the_stream_exactly_as_received_and_never_a_selection(monkeypatch):
    monkeypatch.setattr(fc, "SAMPLE_MESSAGES", 5)
    f = Feed()
    at = OPEN_MS + 100_000
    f.t.observe("kalshi", "connected", None, at * MS, at * MS)
    texts = [snapshot(1, at), change(2, at), change(3, at, compact=False), tick(1, at), "not json at all"]
    for text in texts:                                                             # five messages with ONE receipt stamp: kept in order, stamps made to rise
        f.put("kalshi", text, at)
    f.t.observe("kalshi", "connected", None, (at + 1) * MS, (at + 1) * MS)         # a second connection: its messages would carry its number
    rows = f.t.sample["rows"]
    assert [r[3] for r in rows] == texts and all(r[3] is t for r, t in zip(rows, texts, strict=True))    # the same objects: nothing re-made
    assert [r[0] for r in rows] == [at * MS + i for i in range(5)] and [r[2] for r in rows] == [1] * 5
    assert f.t.sample["chars"] == sum(len(t) for t in texts) and f.t.sample["closed"] is False
    f.put("kalshi", change(4, at + 10), at + 10)                                   # the bound is reached: the sample closes ...
    f.put("kalshi", "x", at + 11)                                                  # ... and stays closed, however small what follows
    assert len(f.t.sample["rows"]) == 5 and f.t.sample["closed"] is True and f.t.sample["not_kept"] == 2
    assert f.t.by["kalshi"]["types"]["orderbook_delta"] == 3                       # every message is still COUNTED; only the sample is bounded
    assert f.t.sample["books"][BTC]["changes"] == 2                                # ... and the sample's own tally is of the sample alone


def test_the_sample_is_bounded_by_its_characters_too_and_a_message_that_is_not_text_closes_it(monkeypatch):
    monkeypatch.setattr(fc, "SAMPLE_CHARS", 600)
    f = Feed().up("kalshi")
    at = OPEN_MS + 100_000
    a, b = snapshot(1, at), change(2, at)
    f.put("kalshi", a, at)
    f.put("kalshi", b, at + 1)
    assert len(a) + len(b) <= 600 < len(a) + len(b) + len(change(3, at))
    f.put("kalshi", change(3, at + 2), at + 2)
    assert [r[3] for r in f.t.sample["rows"]] == [a, b] and f.t.sample["closed"] is True and f.t.sample["not_kept"] == 1
    g = Feed().up("kalshi")
    g.put("kalshi", a, at)
    g.t.observe("kalshi", "raw", b.encode(), (at + 1) * MS, (at + 1) * MS)         # bytes: not a text message
    g.put("kalshi", b, at + 2)
    assert [r[3] for r in g.t.sample["rows"]] == [a] and g.t.sample["not_kept"] == 2
    h = Feed().up("kalshi_hourly", "coinbase")                                     # no other stream is ever kept
    h.put("kalshi_hourly", a, at)
    h.put("coinbase", coinbase_trade(1, at), at)
    assert h.t.sample["rows"] == []


# ------------------------------------------------------------------------------------------------ the frozen reader's reading
def test_a_reading_is_readable_when_every_second_the_sample_should_make_readable_was_and_the_text_is_the_text_received():
    f = sampled(100, 300)
    reader = Reader(WHOLE, tape={"changes": 200, "changes_applied": 200})
    r = fc.frozen_reading(f.t, reader)
    # what the reader was handed: the sample's rows (the very texts received) and the market's open and close; no order
    rows, markets = reader.calls[0]
    assert [x[3] for x in rows] == f.texts and all(x[3] is t for x, t in zip(rows, f.texts, strict=True)) and len(reader.calls) == 1
    assert markets == {BTC: (OPEN_MS, CLOSE_MS)}
    # asked: from 2 s after the first snapshot (received 100.1 s in) to 4 s before the latest change's exchange stamp (300.045 s in)
    assert (fc.START_ALLOWANCE_S, fc.END_ALLOWANCE_S) == (2, 4)
    assert r["verdict"] == "readable" and r["seconds_expected_readable"] == r["of_them_readable"] == 296 - 102 + 1
    assert r["why"] == "all 195 seconds the sample should make readable were readable by the frozen reader"
    assert r["text_handed_to_the_reader_is_the_text_received"] is True and r["first_expected_second_not_readable"] is None
    assert r["sample"] == {"messages": 201, "characters": sum(len(t) for t in f.texts), "messages_not_kept": 0, "connections": 1, "book_snapshots": 1,
                           "book_changes": 200, "book_changes_without_a_valid_stamp": 0, "markets_with_a_book_message": 1,
                           "kept": "in memory only, for this one reading; never written, shown or sent anywhere else"}
    assert r["markets"] == [{"market": 1, "book_snapshots_received": 1, "book_changes_received": 200, "changes_without_a_valid_stamp": 0,
                             "scheduled_seconds": 898, "readable_seconds_in_all": 201, "first_readable_second": 99, "last_readable_second": 299,
                             "seconds_expected_readable": 195, "of_them_readable": 195}]
    assert r["frozen_tape"]["changes_applied"] == 200 and "qualifies nothing" in r["note"]
    assert BTC not in json.dumps(r) and "KXBTC" not in json.dumps(r)               # the market is a number here, never a name


def test_two_markets_are_read_each_in_its_own_window_and_numbered_in_the_order_of_their_opening():
    f = sampled(700, 890)
    f.book(0, 60, ticker=OTHER, seq=500, open_ms=CLOSE_MS)                         # the next market's book, from its own open
    f.t.markets[OTHER] = (CLOSE_MS, CLOSE_MS + 900_000)
    assert f.t.sample["latest_change_ms"] == CLOSE_MS + 60_045 and books_other(f)["first_snapshot_ms"] == CLOSE_MS + 100
    one = ([0, 698, "unavailable"], [699, 897, "ok"])
    two = ([0, 59, "ok"], [60, 897, "unavailable"])
    r = fc.frozen_reading(f.t, Reader(one, two))
    assert [m["market"] for m in r["markets"]] == [1, 2] and r["verdict"] == "readable"
    assert [(m["seconds_expected_readable"], m["of_them_readable"]) for m in r["markets"]] == [(897 - 702 + 1, 196), (56 - 2 + 1, 55)]
    assert r["seconds_expected_readable"] == 196 + 55


NOT_READABLE = {
    # name: (the reader, the verdict, words of the reason)
    "a snapshot the reader did not find (the text's spacing)": (
        Reader(([0, 897, "unavailable"],), tape={"snapshots": 0, "slow_path": 200}), "not readable",
        "195 of the 195 seconds the sample should make readable were not; the frozen tape found 0 of the 1 snapshot(s) received"),
    "one second unreadable with no break to explain it": (
        Reader(([0, 98, "unavailable"], [99, 199, "ok"], [200, 200, "unavailable"], [201, 299, "ok"], [300, 897, "unavailable"])), "not readable",
        "1 of the 195 seconds the sample should make readable were not"),
    "seconds lost after a break in the numbering": (
        Reader(([0, 98, "unavailable"], [99, 150, "ok"], [151, 200, "unavailable"], [201, 299, "ok"], [300, 897, "unavailable"]),
               tape={"sequence_gaps": 1}), "interrupted",
        "50 of the 195 seconds the sample should make readable were not, with 1 break(s) in the numbering and 0 reconnection(s) in the sample"),
    "seconds lost after a reconnection": (
        Reader(([0, 98, "unavailable"], [99, 150, "ok"], [151, 200, "unavailable"], [201, 299, "ok"], [300, 897, "unavailable"]),
               tape={"reconnections": 1}), "interrupted", "with 0 break(s) in the numbering and 1 reconnection(s)"),
    "a break and nothing readable at all": (
        Reader(([0, 897, "unavailable"],), tape={"sequence_gaps": 3}), "not readable", "195 of the 195 seconds"),
    "the text the reader was handed is not the text received": (
        Reader(WHOLE, text={"messages": 201, "sha256": "0" * 64}), "not readable", "the digests differ"),
    "a reader that says nothing of the text it was handed": (
        Reader(WHOLE, text=None), "not readable", "the digests differ"),
    "a count of messages that differs": (
        Reader(WHOLE, text={"messages": 200, "sha256": "0" * 64}), "not readable", "the digests differ"),
    "the tape found a change without a stamp": (
        Reader(WHOLE, tape={"changes_without_a_stamp": 4}), "not readable", "4 book change(s) in the sample carried no valid exchange stamp (msg.ts_ms)"),
    "the reader failed on the text": (
        Reader(fails=ValueError(f"invalid literal for int() with base 10: 'soon' in {BTC}")), "not readable",
        "the frozen reader failed on the text as it was received (ValueError: invalid literal for int() with base 10: 'soon' in <market>)"),
    "an answer without book states": (Reader(answer={"fills": {}}), "not readable", "the strategy process gave no book states"),
    "an answer that is no table": (Reader(answer=None), "not readable", "the strategy process gave no book states"),
    "stretches that do not cover what was asked": (
        Reader(([0, 98, "unavailable"], [99, 250, "ok"])), "not readable", "46 of the 195 seconds"),
    "a state the reader does not have": (
        Reader(([0, 98, "unavailable"], [99, 299, "fine"], [300, 897, "unavailable"])), "not readable", "195 of the 195 seconds"),
}


@pytest.mark.parametrize("name", list(NOT_READABLE))
def test_a_reading_that_is_not_readable_says_why_and_is_never_called_readable(name):
    reader, verdict, words = NOT_READABLE[name]
    reader.calls.clear()
    r = fc.frozen_reading(sampled(100, 300).t, reader)
    assert r["verdict"] == verdict and words in r["why"], (name, r["verdict"], r["why"])
    assert BTC not in json.dumps(r)


def test_a_change_without_a_valid_stamp_makes_the_reading_not_readable_whatever_the_reader_answers():
    for stamp in ("absent", None, "1798000000000", 0):
        f = sampled(100, 110)
        f.put("kalshi", change(900, OPEN_MS + 111_100, stamp=stamp), OPEN_MS + 111_100)
        for s in range(112, 301):
            f.put("kalshi", change(900 + s, OPEN_MS + s * 1000 + 100), OPEN_MS + s * 1000 + 100)
        r = fc.frozen_reading(f.t, Reader(WHOLE))                                  # a reader that (wrongly) calls every second readable
        assert r["verdict"] == "not readable" and r["sample"]["book_changes_without_a_valid_stamp"] == 1, stamp
        assert "1 book change(s) in the sample carried no valid exchange stamp (msg.ts_ms)" in r["why"] and "no stamp is ever put in its place" in r["why"]


def test_too_little_is_said_to_be_too_little_and_nothing_handed_over_is_not_checked():
    few = sampled(100, 130)                                                        # 25 seconds asked; 30 are needed before anything is said
    r = fc.frozen_reading(few.t, Reader(([0, 98, "unavailable"], [99, 129, "ok"], [130, 897, "unavailable"])))
    assert fc.ENOUGH_READABLE_S == 30 and r["verdict"] == "too little to judge" and r["seconds_expected_readable"] == 126 - 102 + 1
    assert r["why"] == "the sample should make 25 second(s) readable, and 30 are asked (provisional) before anything is said"
    assert r["asked_of"]["enough_is"] == "provisional"
    # five seconds more of text and it is judged
    assert fc.frozen_reading(sampled(100, 135).t, Reader(([0, 98, "unavailable"], [99, 134, "ok"], [135, 897, "unavailable"])))["verdict"] == "readable"
    none = Feed().up("kalshi")
    assert fc.frozen_reading(none.t, Reader())["verdict"] == "not checked"         # nothing received
    assert fc.frozen_reading(none.t, Reader())["why"] == "nothing was received on Kalshi's stream"
    unfollowed = Feed().up("kalshi")
    unfollowed.book(100, 300)                                                      # book messages of a market the run did not follow
    r = fc.frozen_reading(unfollowed.t, Reader(WHOLE))
    assert r["verdict"] == "not checked" and r["why"] == "no book message of a market this run followed was in the sample"
    r = fc.frozen_reading(sampled(100, 300).t, None)                               # no approved strategy process at hand
    assert r["verdict"] == "not checked" and "no approved strategy process was at hand" in r["why"]
    only_ticks = Feed().up("kalshi")
    only_ticks.put("kalshi", tick(1, OPEN_MS + 100_000), OPEN_MS + 100_000)
    only_ticks.t.markets[BTC] = (OPEN_MS, CLOSE_MS)
    assert fc.frozen_reading(only_ticks.t, Reader())["verdict"] == "not checked"


# ------------------------------------------------------------------------------------------------ enough, each input by itself
def whole_feed(seconds: int = 120, *, index: int = 120, coinbase: int = 60, kraken: int = 30, bitstamp: int = 30, changes: int = 100,
               also=()) -> Feed:
    """Every stream of the stock build up and sending, each as many data messages as said, spread over the run. `also`:
    further messages, (ms after the start, stream, text), each received in its turn."""
    f = Feed().up("kalshi", "kalshi_hourly", "coinbase", "kraken", "bitstamp")
    t0 = f.start_s * 1000

    def at(i: int, n: int) -> int:                                                 # n of them, from half a second in to half a second before the end
        return t0 + 500 + int(i * (seconds * 1000 - 1000) / max(n - 1, 1))
    f.put("kalshi", snapshot(1, t0 + 100), t0 + 100)
    books = {"coinbase": lambda t: json.dumps({"type": "l2update", "product_id": "BTC-USD", "changes": [["buy", "96999.00", "0.5"]], "time": iso(t - 40)}),
             "kraken": lambda t: json.dumps({"channel": "book", "type": "update", "data": [{"symbol": "BTC/USD", "bids": [], "asks": [], "timestamp": iso(t - 40)}]}),
             "bitstamp": lambda t: json.dumps({"event": "data", "channel": "order_book_btcusd", "data": {"bids": [], "asks": [], "microtimestamp": str((t - 40) * 1000)}})}
    events = [("kalshi", lambda i, t: change(2 + i, t), changes), ("index", lambda i, t: tick(1 + i, t), index),
              ("coinbase", coinbase_trade, coinbase), ("kraken", kraken_trades, kraken), ("bitstamp", bitstamp_trade, bitstamp)]
    due = [(at(i, n), 1, name, make(i, at(i, n))) for name, make, n in events for i in range(n)]
    for name, n in (("coinbase", coinbase), ("kraken", kraken), ("bitstamp", bitstamp)):   # a venue that trades also sends its book, each second
        due += [(t0 + 250 + 1000 * i, 0, name, books[name](t0 + 250 + 1000 * i)) for i in range(seconds if n else 0)]
    due += [(t0 + ms, 2, name, text) for ms, name, text in also]
    for t, _, name, text in sorted(due):
        f.put("kalshi" if name == "index" else name, text, t)
    f.put("kalshi_hourly", snapshot(1, t0 + 200, "KXBTCD-27JAN0516-T97249.99"), t0 + 200)
    f.t.markets[BTC] = (OPEN_MS, CLOSE_MS)
    return f


READ = {"verdict": "readable", "why": "all 110 seconds the sample should make readable were readable by the frozen reader"}
STOPS = dict(at_start=[{"switch": "the feed owner's", "state": "set"}], at_end=[{"switch": "the feed owner's", "state": "set"}], lifted_while_it_ran=False)
STREAMS = ("kalshi", "kalshi_index", "kalshi_hourly", "coinbase", "kraken", "bitstamp")


def test_with_enough_of_every_stream_and_a_readable_book_the_diagnostic_succeeds_and_qualifies_nothing():
    rep = whole_feed().report(reading=READ, stops=STOPS)
    st = rep["source_states"]
    assert {n: st[n]["state"] for n in STREAMS} == {n: "usable for diagnosis only" for n in STREAMS}
    assert {n: st[n]["samples"]["sufficient"] for n in STREAMS} == {n: True for n in STREAMS}
    assert st["kalshi"]["samples"] == {"counted": {"book_snapshots": 1, "book_changes": 100}, "needed": {"book_snapshots": 1, "book_changes": 20},
                                       "sufficient": True, "minimums_are": "provisional"}
    assert st["kalshi_index"]["samples"]["counted"] == {"index_ticks": 120} and st["coinbase"]["samples"]["counted"] == {"trades": 60}
    assert st["deribit"]["state"] == st["deribit_history"]["state"] == "disabled" and "samples" not in st["deribit"]
    d = rep["diagnostic_result"]
    assert d["success"] is True and d["why_not"] == [] and set(STREAMS) <= set(d["usable"])
    # the options input cannot be attached in this build: the success covers what was attached, and says what was not
    assert d["not_attached"] == ["deribit", "deribit_history"] and d["covers_every_input_of_the_rule"] is False
    # ... and it is not eligibility: nothing is qualified, and the paper phase's own gate still says what it lacks
    assert d["is_not"].startswith("eligibility. A success here qualifies no market, source or run, opens no gate and grants nothing")
    assert rep["qualifies_nothing"] is True and rep["can_send_orders"] is False
    assert rep["paper_phase_blockers"] == ["input kalshi: not shown by the shadow runs' records"] == [rep["first_blocking_reason"]]
    assert rep["first_feed_fault"] is None


LACKING = {
    # name: (what the feed sent, the input, its state, words of its reason)
    "too few index ticks": (dict(index=29), "kalshi_index", "untested", "too few samples to judge (provisional minimums): index ticks 29 of the 30 asked"),
    "too few Coinbase trades": (dict(coinbase=19), "coinbase", "untested", "trades 19 of the 20 asked"),
    "too few Kraken trades": (dict(kraken=9), "kraken", "untested", "trades 9 of the 10 asked"),
    "too few Bitstamp trades": (dict(bitstamp=9), "bitstamp", "untested", "trades 9 of the 10 asked"),
    "too few book changes": (dict(changes=19), "kalshi", "untested", "book changes 19 of the 20 asked"),
    "no index tick at all": (dict(index=0), "kalshi_index", "incomplete or stale", "it came up and sent nothing"),
    "no Kraken message at all": (dict(kraken=0), "kraken", "incomplete or stale", "it came up and sent nothing"),
    "no Bitstamp message at all": (dict(bitstamp=0), "bitstamp", "incomplete or stale", "it came up and sent nothing"),
    "no Coinbase message at all": (dict(coinbase=0), "coinbase", "incomplete or stale", "it came up and sent nothing"),
}


@pytest.mark.parametrize("name", list(LACKING))
def test_each_input_is_judged_by_itself_and_one_that_sent_too_little_or_nothing_is_never_usable(name):
    sent, which, state, words = LACKING[name]
    rep = whole_feed(**sent).report(reading=READ, stops=STOPS, expected=["kalshi", "kalshi_hourly", "coinbase", "kraken", "bitstamp", "kalshi_index"])
    st = rep["source_states"]
    assert st[which]["state"] == state and any(words in w for w in st[which]["why"]), (name, st[which])
    others = [n for n in STREAMS if n != which]
    assert {n: st[n]["state"] for n in others} == {n: "usable for diagnosis only" for n in others}, name     # the rest are not dragged down or up
    d = rep["diagnostic_result"]
    assert d["success"] is False and any(w.startswith(f"{which}: {state}") for w in d["why_not"]), (name, d["why_not"])
    assert which not in d["usable"] and (which in d["not_judged"]) == (state == "untested") and (which in d["with_a_fault"]) == (state != "untested")
    if state == "untested":
        assert st[which]["data_quality"] == "too little to judge" and st[which]["samples"]["sufficient"] is False
        assert rep["first_feed_fault"] is None                                     # too little is no fault, and no pass
    else:
        assert rep["first_feed_fault"] == f"{which}: nothing received in the whole run"


def test_nothing_received_is_never_a_healthy_stream_and_never_a_success():
    quiet = Feed().up("kalshi", "kalshi_hourly", "coinbase", "kraken", "bitstamp")     # every connection came up; not one message
    rep = quiet.report(reading=fc.frozen_reading(quiet.t, Reader()), stops=STOPS, expected=["kalshi", "kalshi_hourly", "coinbase", "kraken", "bitstamp", "kalshi_index"])
    assert {n: rep["source_states"][n]["state"] for n in STREAMS} == {n: "incomplete or stale" for n in STREAMS}
    assert all("it came up and sent nothing" in rep["source_states"][n]["why"] for n in STREAMS)
    assert rep["diagnostic_result"]["success"] is False and rep["diagnostic_result"]["usable"] == []
    assert rep["kalshi_book"]["frozen_reader"]["verdict"] == "not checked"
    never = Feed()                                                                 # nothing came up at all
    rep = never.report(stops=STOPS, expected=["kalshi", "coinbase"])
    assert rep["diagnostic_result"]["success"] is False and rep["first_feed_fault"] == "kalshi: nothing received in the whole run"
    assert {n: rep["source_states"][n]["state"] for n in STREAMS} == {n: "untested" for n in STREAMS}     # never reached: no evidence, and no pass
    assert rep["kalshi_book"]["received"]["book_snapshots"] == rep["kalshi_book"]["received"]["book_changes"] == 0
    # with every source left out (no grant): nothing attached is said, and it is not a success either
    states = fc.source_states({}, {}, left_out=("kalshi", "kalshi_hourly", "coinbase", "kraken", "bitstamp", "kalshi_rest", "kalshi_hourly_rest",
                                                "kalshi_hourly_candles", "coinbase_candles"))
    d = fc.diagnostic_result(states, feed_fault=None, reading=None, stops=STOPS, lost=None)
    assert d["success"] is False and d["why_not"] == ["no stream was attached: nothing was received, and nothing received is never a healthy stream"]


def test_a_poll_that_had_nothing_due_is_no_message_and_its_input_is_untested_never_usable():
    """The candle pollers come round with "{}" when nothing is due and nothing was asked. That was once counted as data,
    and an input nobody had asked for anything was shown as reached and usable."""
    f = whole_feed()
    t0 = f.start_s * 1000
    for i in range(6):
        for name in ("coinbase_candles", "kalshi_hourly_candles", "deribit_history"):
            f.put(name, "{}", t0 + 20_000 * i + 500)
    asked = ["kalshi", "kalshi_hourly", "coinbase", "kraken", "bitstamp", "kalshi_index", "coinbase_candles", "kalshi_hourly_candles"]
    rep = f.report(reading=READ, stops=STOPS, expected=asked)
    for name in ("coinbase_candles", "kalshi_hourly_candles"):
        assert rep["source_states"][name] == dict(state="untested", reachability="not reached in the time", data_quality="none", data_messages=0,
                                                  why=["nothing of it was due in these seconds: it was never asked"]), rep["source_states"][name]
        assert (rep["sources"][name]["messages"], rep["sources"][name]["data_messages"], rep["sources"][name]["polls_with_nothing_due"]) == (0, 0, 6)
        assert rep["sources"][name]["first_message_after_ms"] is None
    assert rep["first_feed_fault"] is None                                         # never asked is no silence ...
    d = rep["diagnostic_result"]
    assert d["success"] is True and {"coinbase_candles", "kalshi_hourly_candles"} <= set(d["not_judged"])     # ... and no pass: named as not judged
    assert not {"coinbase_candles", "kalshi_hourly_candles"} & set(d["usable"])
    # one answer that was asked for is evidence
    f.put("coinbase_candles", json.dumps({"asked": [f.start_s - 60, f.start_s], "candles": []}), t0 + 119_000)
    rep = f.report(reading=READ, stops=STOPS, expected=asked)
    assert rep["source_states"]["coinbase_candles"]["state"] == "usable for diagnosis only" and rep["source_states"]["coinbase_candles"]["reachability"] == "reached"
    assert rep["sources"]["coinbase_candles"]["messages"] == rep["sources"]["coinbase_candles"]["data_messages"] == 1
    # and a request that failed is a fault, whatever else came round empty
    g = whole_feed()
    g.put("coinbase_candles", "{}", t0 + 500)
    g.t.observe("coinbase_candles", "failed", "ExchangeError: candles: HTTP 500", (t0 + 20_500) * MS, (t0 + 20_500) * MS)
    rep = g.report(reading=READ, stops=STOPS, expected=asked[:-1])
    assert rep["source_states"]["coinbase_candles"]["state"] == "transient fault" and rep["first_feed_fault"] == "coinbase_candles: nothing received in the whole run"
    assert fc.ASKED_WHEN_DUE == ("kalshi_hourly_candles", "coinbase_candles", "deribit_history") and set(fc.ASKED_WHEN_DUE) < set(fc.POLLED)
    # a poll that failed after a good answer is a fault of the check, whatever the streams showed
    for why, state in (("ExchangeError: candles: HTTP 403", "denied"), ("ExchangeError: candles: HTTP 500", "transient fault"),
                       ("RateLimited: candles: HTTP 429; the poller stops", "transient fault"), ("IsolationError: a guard of this engine", "disabled")):
        g = whole_feed()
        g.put("coinbase_candles", json.dumps({"asked": [g.start_s - 60, g.start_s], "candles": []}), t0 + 500)
        g.t.observe("coinbase_candles", "failed", why, (t0 + 20_500) * MS, (t0 + 20_500) * MS)
        rep = g.report(reading=READ, stops=STOPS, expected=asked[:-1])
        d = rep["diagnostic_result"]
        assert rep["source_states"]["coinbase_candles"]["state"] == state and rep["first_feed_fault"] is None, rep["source_states"]["coinbase_candles"]
        assert d["success"] is False and len(d["why_not"]) == 1 and d["why_not"][0].startswith(f"coinbase_candles: {state} ("), d
        assert set(STREAMS) <= set(d["usable"]) and ("coinbase_candles" in d["with_a_fault"]) == (state != "disabled")
    # a listing that came back as an empty object was asked for: it is an answer
    h = whole_feed()
    h.put("kalshi_rest", "{}", t0 + 500)
    assert h.report(reading=READ, stops=STOPS)["sources"]["kalshi_rest"]["messages"] == 1


# How each venue may word a refused subscription: Kraken documents `success`; the other two forms are NOT verified.
REFUSALS = {
    "kraken": {"method": "subscribe", "success": False, "error": "MADE UP words of the venue", "time_in": "x", "time_out": "x"},
    "coinbase": {"type": "error", "message": "MADE UP words of the venue", "reason": "MADE UP words of the venue"},
    "bitstamp": {"event": "bts:error", "channel": "", "data": {"code": 4999, "message": "MADE UP words of the venue"}},
}


@pytest.mark.parametrize("name", list(REFUSALS))
def test_a_refused_subscription_is_denied_when_nothing_came_and_a_problem_when_data_came(name):
    order = ["kalshi", "kalshi_hourly", "coinbase", "kraken", "bitstamp", "kalshi_index"]
    f = whole_feed(**{name: 0})
    f.put(name, json.dumps(REFUSALS[name]), f.start_s * 1000 + 300)
    rep = f.report(reading=READ, stops=STOPS, expected=order)
    st = rep["source_states"][name]
    assert st["state"] == "denied" and st["reachability"] == "reached, and denied by the venue" and st["data_quality"] == "none", st
    assert st["why"][0] == "refused: denied by the venue (its subscription was refused)" and rep["sources"][name]["venue_errors"] == 1
    assert name in rep["diagnostic_result"]["with_a_fault"] and rep["diagnostic_result"]["success"] is False
    assert "MADE UP" not in json.dumps(rep)                                        # its words are counted, never shown
    f = whole_feed()                                                               # one of its two subscriptions refused, and data came on the other
    f.put(name, json.dumps(REFUSALS[name]), f.start_s * 1000 + 300)
    rep = f.report(reading=READ, stops=STOPS, expected=order)
    st = rep["source_states"][name]
    assert st["state"] == "incomplete or stale" and "the venue answered a command with an error 1 time(s)" in st["why"], st
    assert rep["diagnostic_result"]["success"] is False
    f = whole_feed(**{name: 0})                                                    # an answer in a form nobody here has seen: not called a refusal
    f.put(name, json.dumps({"made_up": "MADE UP words of the venue"}), f.start_s * 1000 + 300)
    st = f.report(reading=READ, stops=STOPS, expected=order)["source_states"][name]
    assert st["state"] == "incomplete or stale" and "it came up and sent nothing" in st["why"], st


def refusal(cmd_id, code, text: str = "MADE UP words of the venue") -> str:
    """Kalshi's documented answer to a command it refused: `{"id", "type": "error", "msg": {"code", "msg"}}`."""
    return json.dumps({"id": cmd_id, "type": "error", "msg": {"code": code, "msg": text}})


def test_a_command_kalshi_refuses_is_its_own_channels_and_the_index_is_told_from_the_books():
    order = ["kalshi", "kalshi_hourly", "coinbase", "kraken", "bitstamp", "kalshi_index"]
    assert [c["id"] for c in sources.subscriptions("kalshi", tickers=[BTC])] == [sources.KALSHI_INDEX_COMMAND_ID, 2, 3]
    # the index's own command: the index is denied, with Kalshi's number for it, and the books beside it are not
    rep = whole_feed(index=0, also=[(300, "kalshi", refusal(sources.KALSHI_INDEX_COMMAND_ID, 9))]).report(reading=READ, stops=STOPS, expected=order)
    st = rep["source_states"]
    assert st["kalshi_index"]["state"] == "denied" and st["kalshi_index"]["reachability"] == "reached, and denied by the venue", st["kalshi_index"]
    assert st["kalshi_index"]["why"][0] == "refused: denied by the venue (its subscription was refused, code 9)" and st["kalshi_index"]["data_quality"] == "none"
    assert st["kalshi"]["state"] == "usable for diagnosis only" and rep["sources"]["kalshi"]["venue_errors"] == 0
    assert rep["sources"]["kalshi_index"]["venue_errors"] == 1 and rep["sources"]["kalshi_index"]["venue_error_codes"] == {"9": 1}
    assert rep["diagnostic_result"]["success"] is False and rep["diagnostic_result"]["with_a_fault"] == ["kalshi_index"] and "MADE UP" not in json.dumps(rep)
    # the hourly ladder's connection has a first command of its own number 1: it is the ladder's
    f = whole_feed()
    f.t.by.pop("kalshi_hourly")
    f.up("kalshi_hourly")
    f.put("kalshi_hourly", refusal(1, 16), f.start_s * 1000 + 300)
    st = f.report(reading=READ, stops=STOPS, expected=order)["source_states"]
    assert st["kalshi_hourly"]["state"] == "denied" and "code 16" in st["kalshi_hourly"]["why"][0] and st["kalshi_index"]["state"] == "usable for diagnosis only"
    # a market's command refused while the books of others flow is a problem of that stream
    rep = whole_feed(also=[(60_300, "kalshi", refusal(101, 16))]).report(reading=READ, stops=STOPS, expected=order)
    st = rep["source_states"]
    assert st["kalshi"]["state"] == "incomplete or stale" and "the venue answered a command with an error 1 time(s)" in st["kalshi"]["why"], st["kalshi"]
    assert st["kalshi_index"]["state"] == "usable for diagnosis only" and rep["diagnostic_result"]["success"] is False
    # the numbers that say a subscription broke in passing are no refusal
    for code in sorted(roll.PASSING_CODES):
        rep = whole_feed(index=0, also=[(300, "kalshi", refusal(sources.KALSHI_INDEX_COMMAND_ID, code))]).report(reading=READ, stops=STOPS, expected=order)
        assert rep["sources"].get("kalshi_index", {}).get("venue_errors", 0) == 0 and rep["source_states"]["kalshi_index"]["state"] == "incomplete or stale", code


def test_an_options_history_of_which_only_the_instrument_list_was_asked_is_not_called_never_asked():
    f = whole_feed()
    f.put("deribit_history", "{}", f.start_s * 1000 + 500)
    f.put("deribit_history", json.dumps({"number": 1, "purpose": "instruments", "requests": 1, "failed": [], "listed": {}}), f.start_s * 1000 + 1_500)
    f.put("deribit_history", "{}", f.start_s * 1000 + 2_500)
    opt = {"history reads": 0, "history requests": 1, "failed_reads": {}, "bootstrapped": False, "open_faults": [], "refused": None}
    st = fc.source_states({n: dict(v, data_messages=v["data_messages"], polls_with_nothing_due=v["nothing_due"]) for n, v in f.t.by.items()},
                          {"options_input": opt, "options_route": {"open": True}}, options_route={"server_region": "US-OH"})["deribit_history"]
    assert st["state"] == "untested" and st["reachability"] == "reached" and st["data_quality"] == "none", st
    assert "only the venue's instrument list was asked for in these seconds: no trade history was read" in st["why"]
    assert not any("never asked" in w for w in st["why"])


READINGS = {
    "not readable": ("incomplete or stale", "the frozen fill reader could not read the book as it was received: made up", True),
    "interrupted": ("incomplete or stale", "the frozen fill reader could not read the book as it was received: made up", True),
    "too little to judge": ("untested", "the frozen fill reader's reading of the book was not established: made up", False),
    "not checked": ("untested", "the frozen fill reader's reading of the book was not established: made up", False),
}


@pytest.mark.parametrize("verdict", list(READINGS))
def test_kalshis_book_is_usable_only_when_the_frozen_reader_read_it(verdict):
    state, why, fault = READINGS[verdict]
    rep = whole_feed().report(reading={"verdict": verdict, "why": "made up"}, stops=STOPS)
    k = rep["source_states"]["kalshi"]
    assert k["state"] == state and why in k["why"], k
    assert rep["source_states"]["kalshi_index"]["state"] == "usable for diagnosis only"     # the index is judged apart from the book
    d = rep["diagnostic_result"]
    assert d["success"] is False and f"kalshi: the frozen fill reader's reading of the book is {verdict!r} (made up)" in d["why_not"]
    assert (rep["first_feed_fault"] == "kalshi: the frozen fill reader could not read the book as it was received (made up)") is fault
    assert rep["kalshi_book"]["frozen_reader"] == {"verdict": verdict, "why": "made up"}


def test_the_minimums_are_provisional_positive_and_named_for_every_stream():
    assert set(fc.ENOUGH) == set(fc.STREAMS) and all(v >= 1 for need in fc.ENOUGH.values() for v in need.values())
    assert fc.ENOUGH["kalshi_index"] == {"index_ticks": 30} and fc.ENOUGH["kalshi"] == {"book_snapshots": 1, "book_changes": 20}
    assert {n: fc.ENOUGH[n] for n in ("coinbase", "kraken", "bitstamp", "deribit")} == {
        "coinbase": {"trades": 20}, "kraken": {"trades": 10}, "bitstamp": {"trades": 10}, "deribit": {"trades": 5}}
    assert fc.samples_seen("kalshi_rest", {}) is None                              # a polled input has no minimum: an answer is its evidence


# ------------------------------------------------------------------------------------------------ the STOP rule
def test_a_stop_switch_is_set_not_set_or_not_examinable_and_only_a_clean_absence_is_not_set(tmp_path):
    a, b, c = str(tmp_path / "STOP"), str(tmp_path / "sender" / "STOP"), str(tmp_path / "third")
    open(a, "w").close()

    def stat(path):
        if path == b:
            raise PermissionError(13, "Permission denied")
        return os.stat(path)
    assert fc.stop_states([a, b, c], stat) == [{"switch": "the feed owner's", "state": fc.SET}, {"switch": "the order sender's", "state": fc.UNSEEN},
                                               {"switch": "switch 3", "state": fc.NOT_SET}]
    assert fc.UNSEEN == "cannot be examined by this user: counted as set, not verified here"
    assert sorted(os.listdir(tmp_path)) == ["STOP"]                                # looking creates nothing
    S, N, U = ({"switch": "x", "state": s} for s in (fc.SET, fc.NOT_SET, fc.UNSEEN))
    assert fc.stops_refusal([S, S]) is None and fc.stops_refusal([S]) is None
    assert fc.stops_refusal([S, U]) is None                                        # the sender's, in a folder this user may not enter: counted as set
    assert "no STOP switch was named" in fc.stops_refusal([])
    assert "STOP switch is not set" in fc.stops_refusal([N, S]) and "STOP switch is not set" in fc.stops_refusal([S, N])
    assert "STOP switch is not set" in fc.stops_refusal([U, N])
    assert "cannot be examined by this user, so it is not shown to be set" in fc.stops_refusal([U, S])     # the feed owner's own must be SEEN set
    # the guard an order obeys reads a switch the same way: examinable or not, only a clean absence is "not set"
    assert guards.stop_set(a) is True and guards.stop_set(c) is False


@pytest.mark.parametrize("lifted", ["the feed owner's", "the order sender's", "both", "none named"])
def test_it_refuses_to_start_unless_every_stop_switch_is_set_and_opens_nothing(tmp_path, gates, lifted):
    w = World(tmp_path)
    stops = list(w.stops)
    if lifted in ("the feed owner's", "both"):
        os.remove(w.stops[0])
    if lifted in ("the order sender's", "both"):
        os.remove(w.stops[1])
    if lifted == "none named":
        stops = []
    before = files(w.state_dir)
    with pytest.raises(fc.FeedCheckBlocked, match="^STOP: ") as e:
        start(w, seconds=60, stop_files=stops)
    assert str(e.value).endswith("; nothing was opened")
    assert ("no STOP switch was named" if lifted == "none named" else f"{'the feed owner' if lifted == 'both' else lifted[:-2]}'s STOP switch is not set") in str(e.value)
    assert w.calls == 0 and w.sockets == [] and w.gets == [] and w.listings == [] and w.headers == 0     # no key loaded, nothing opened or asked
    assert files(w.state_dir) == before and not os.path.exists(os.path.join(w.state_dir, "shadow.lock"))   # and it set no switch itself


def test_a_stop_switch_lifted_while_it_runs_ends_the_check_within_a_second_and_it_is_no_success(tmp_path, gates, monkeypatch):
    monkeypatch.setattr(fc, "MIN_SECONDS", 3)
    monkeypatch.setattr(fc, "GRACE_S", 1)
    w = World(tmp_path)
    seen = {}

    def lift_later(a):
        def each(second: int) -> None:
            seen.setdefault("first", second)
            if second == seen["first"] + 2 and os.path.exists(w.stops[1]):
                os.remove(w.stops[1])                                              # the owner lifts the sender's switch (a test's stand-in for it)
                seen["lifted_at"] = second
        a.run.after.insert(0, each)                                                # before the check's own look in the same second
    rep = start(w, seconds=60, on_ready_extra=lift_later)
    assert rep["ended"].startswith("a STOP switch was lifted while it ran, and it stopped at once (the order sender's STOP switch is not set")
    assert rep["seconds_run"] <= 4 and all(ws.closed for ws in w.sockets)          # of the sixty asked
    s = rep["stop_switches"]
    assert s["at_start"] == [{"switch": "the feed owner's", "state": "set"}, {"switch": "the order sender's", "state": "set"}]
    assert s["at_end"][1] == {"switch": "the order sender's", "state": "not set"} and s["lifted_while_it_ran"] is True
    assert rep["diagnostic_result"]["success"] is False and rep["diagnostic_result"]["why_not"][0] == "a STOP switch was lifted while it ran"
    assert os.path.exists(w.stops[0]) and not os.path.exists(w.stops[1])           # it set and removed nothing itself


def test_a_sender_switch_this_user_cannot_examine_counts_as_set_and_is_reported_as_not_verified(tmp_path, gates, monkeypatch):
    monkeypatch.setattr(fc, "MIN_SECONDS", 3)
    monkeypatch.setattr(fc, "GRACE_S", 1)
    w = World(tmp_path)
    real = fc.stop_states

    def stat(path):
        if path == w.stops[1]:
            raise PermissionError(13, "Permission denied")                         # as for user kt on a migrated host: the sender's folder is 0700
        return os.stat(path)
    monkeypatch.setattr(fc, "stop_states", lambda stop_files, _stat=None: real(stop_files, stat))
    rep = start(w, seconds=3)
    s = rep["stop_switches"]
    assert s["at_start"] == s["at_end"] == [{"switch": "the feed owner's", "state": "set"},
                                            {"switch": "the order sender's", "state": "cannot be examined by this user: counted as set, not verified here"}]
    assert s["lifted_while_it_ran"] is False and "sudo kt-server-check shows both" in s["note"]
    # ... but the feed owner's own switch must be seen set: unexaminable, it refuses
    monkeypatch.setattr(fc, "stop_states", lambda stop_files, _stat=None: real(stop_files, lambda p: (_ for _ in ()).throw(PermissionError(13, "x"))))
    with pytest.raises(fc.FeedCheckBlocked, match="STOP: the feed owner's STOP switch cannot be examined by this user"):
        start(w, seconds=3)


# ------------------------------------------------------------------------------------------------ a run, with book text
class BookWs(ChattyWs):
    """As `ChattyWs`, and Kalshi's 15-minute connection also sends a change of the followed market's book behind every
    index tick: compact, numbered on its subscription, with the exchange's stamp (all made up). Coinbase's trades are
    whole here (no missing size)."""

    def recv(self, timeout):
        text = super().recv(timeout)
        if text is None:
            return None
        if "coinbase" in self.host and '"size"' not in text:
            return None
        if self.host == sources.KALSHI_WS_HOST and '"type": "cfbenchmarks_value"' in text:     # an index tick, not the answer that names the channel
            self.seq += 1
            now = self.world.clock()
            self.q.put(change(self.seq, now, sid=self.answers.sids["orderbook_delta"]))
        return text


def test_a_run_hands_the_frozen_reader_the_text_as_received_after_the_feeds_are_closed_and_reports_counts_only(tmp_path, gates, monkeypatch):
    monkeypatch.setattr(fc, "MIN_SECONDS", 3)
    monkeypatch.setattr(fc, "GRACE_S", 3)                                          # TEST ONLY: thirty seconds in the build, for the connections to come up
    monkeypatch.setattr(fc, "ENOUGH_READABLE_S", 1)                                # TEST ONLY: a run of a few seconds
    monkeypatch.setattr(fc, "ENOUGH", {name: {what: 1 for what in need} for name, need in fc.ENOUGH.items()})
    w = World(tmp_path)
    w.connect = lambda host, path, headers=None: w.sockets.append(BookWs(w, host, path, headers or {})) or w.sockets[-1]
    closed_when_asked, reader = [], Reader(([0, 897, "ok"],))

    def asked(rows, markets):
        closed_when_asked.append(all(ws.closed for ws in w.sockets))
        return reader(rows, markets)
    before = files(w.state_dir)
    rep = start(w, seconds=10, frozen=asked)
    assert closed_when_asked == [True]                                             # the feeds were closed before the reader was asked, once
    rows, markets = reader.calls[0]
    assert list(markets) == [BTC] and markets[BTC] == (jan(15) * 1000, jan(15, 15) * 1000)
    sent = [r[3] for r in rows]
    assert sum('"orderbook_delta"' in t for t in sent) >= 10 and all(isinstance(t, str) for t in sent)
    assert [r[0] for r in rows] == sorted({r[0] for r in rows})                    # one rising timeline of receipt stamps
    kb = rep["kalshi_book"]
    assert kb["received"]["book_changes"] >= 10 and kb["received"]["index_ticks"] >= 10 and kb["received"]["book_snapshots"] == 1
    assert kb["change_stamp"]["valid"] == kb["received"]["book_changes"] and kb["change_stamp"]["absent"] == kb["change_stamp"]["invalid"] == 0
    assert kb["snapshot_sent_stamp"] == {"valid": 0, "absent": 1, "invalid": 0, "field": "sending_ts_ms"}     # the fake's snapshot carries none
    assert kb["numbering_breaks"] == 0 and kb["recoveries"] == 0 and kb["reconnections"] == 0
    fr = kb["frozen_reader"]
    assert fr["verdict"] == "readable" and fr["text_handed_to_the_reader_is_the_text_received"] is True and fr["sample"]["messages"] == len(rows)
    assert rep["source_states"]["kalshi"]["state"] == "usable for diagnosis only" and rep["source_states"]["kalshi_index"]["state"] == "usable for diagnosis only"
    assert rep["receipt_lag_ms"]["kalshi_book_change"]["values"] == kb["received"]["book_changes"]
    assert rep["stop_switches"]["lifted_while_it_ran"] is False and [s["state"] for s in rep["stop_switches"]["at_end"]] == ["set", "set"]
    d = rep["diagnostic_result"]
    assert d["success"] is True and d["not_attached"] == ["deribit", "deribit_history"], d
    assert rep["qualifies_nothing"] is True and any(b.startswith("input ") for b in rep["paper_phase_blockers"])   # a success, and still nothing qualified
    after = files(w.state_dir)
    assert {k: v for k, v in after.items() if k != "shadow.lock"} == before        # nothing written: not the sample, not the reading
    text = json.dumps(rep)
    for word in (BTC, "KXBTC15M-", "KXBTCD-", "made-up", "0.4600", "key-id", "acct-1", "sig"):
        assert word not in text, word
    assert not any(t in text for t in sent if len(t) > 20)                         # no message of the stream is in the report


def test_a_set_granted_in_part_is_judged_on_the_sources_it_attached_and_can_succeed(tmp_path, gates, monkeypatch):
    """Kraken and Bitstamp without a grant: never opened. The run's own health needs every source and stays unhealthy;
    the check's result is judged on the ones it attached. A fault of one of those still decides it."""
    from test_data_rights import only
    monkeypatch.setattr(fc, "MIN_SECONDS", 3)
    monkeypatch.setattr(fc, "GRACE_S", 3)
    monkeypatch.setattr(fc, "ENOUGH_READABLE_S", 1)                                # TEST ONLY: a run of a few seconds
    monkeypatch.setattr(fc, "ENOUGH", {name: {what: 1 for what in need} for name, need in fc.ENOUGH.items()})
    w = World(tmp_path)
    w.connect = lambda host, path, headers=None: w.sockets.append(BookWs(w, host, path, headers or {})) or w.sockets[-1]
    only(os.path.join(w.state_dir, "control.db"), {s: ["diagnostic"] for s in ("kalshi", "brti", "coinbase", "coinbase_candles")})
    before, health = files(w.state_dir), []

    judged, real_status = [], live.RawHub.status

    def status(self, now, without=()):
        if without:
            judged.append(now)
        return real_status(self, now, without)
    monkeypatch.setattr(live.RawHub, "status", status)

    def watch(a):
        a.run.after.append(lambda second: health.append((second, a.run.last_health)))
    rep = start(w, seconds=8, frozen=Reader(([0, 897, "ok"],)), on_ready_extra=watch)
    assert len(judged) == len(health) >= 8 and all(0 <= now - second * 1000 <= 999 for now, (second, _) in zip(judged, health, strict=True))
    assert sorted({ws.host for ws in w.sockets}) == sorted({sources.KALSHI_WS_HOST, "ws-feed.exchange.coinbase.com"})
    assert not health[-1][1].ok and health[-1][1].reason == "kraken: nothing received yet"     # the run itself is not a healthy one, and says so
    assert rep["health"]["clock_offset"] == "judged on Kalshi's order-book stream, with the rest of the feed's health"
    d = rep["diagnostic_result"]
    assert d["success"] is True and d["why_not"] == [] and rep["first_feed_fault"] is None, (d, rep["first_feed_fault"])
    assert d["not_attached"] == ["kraken", "bitstamp", "deribit", "deribit_history"] and d["covers_every_input_of_the_rule"] is False
    assert {n: rep["source_states"][n]["state"] for n in ("kraken", "bitstamp")} == {"kraken": "ungranted", "bitstamp": "ungranted"}
    assert rep["sources_left_out_without_a_grant"] == ["kraken", "bitstamp"] and "a shadow run needs every source" in rep["sources_left_out_note"]
    assert rep["qualifies_nothing"] is True and any(b.startswith("input ") for b in rep["paper_phase_blockers"])
    assert {k: v for k, v in files(w.state_dir).items() if k != "shadow.lock"} == before
    # the same set, and Coinbase falls silent: that is the check's fault to name, not the venues nobody opened
    real = BookWs.recv
    monkeypatch.setattr(BookWs, "recv", lambda self, timeout: None if "coinbase" in self.host else real(self, timeout))
    rep = start(w, seconds=8, frozen=Reader(([0, 897, "ok"],)))
    assert rep["diagnostic_result"]["success"] is False and rep["first_feed_fault"] == "coinbase: nothing received in the whole run"
    assert not any("kraken" in x or "bitstamp" in x for x in rep["diagnostic_result"]["why_not"])


def test_the_health_of_a_set_granted_in_part_leaves_out_only_what_was_never_attached():
    """`RawHub.status(now, without=...)`: the hub's own rules on the rest. With none named it is the run's health."""
    now = OPEN_MS
    hub = live.RawHub(max_silence_ms=live.PILOT_SILENCE_MS, options_required=False)
    verdicts = {"kalshi_rest": live.Health(False, "kalshi_rest: no listing received yet"), "clock": live.Health(False, "the machine's clock moved")}
    hub.checks.append(lambda now_ms: verdicts["kalshi_rest"])
    assert hub.status(now).reason == "kalshi: nothing received yet"
    venues = ("coinbase", "kraken", "bitstamp")
    everything = ("kalshi", "kalshi_index", "kalshi_rest") + venues
    assert hub.status(now, without=everything).ok                                  # nothing attached: nothing to judge here (the check says so elsewhere)
    assert hub.status(now, without=[n for n in everything if n != "coinbase"]).reason == "coinbase: nothing received yet"
    assert hub.status(now, without=[n for n in everything if n != "kalshi_rest"]).reason == "kalshi_rest: no listing received yet"
    hub.checks.append(lambda now_ms: verdicts["clock"])                            # a fault of the machine is no source's: never left out
    assert hub.status(now, without=everything).reason == "the machine's clock moved"
    hub.checks.pop()
    hub.last.update({"coinbase": now - 6_000})
    assert hub.status(now, without=[n for n in everything if n != "coinbase"]).reason == "coinbase: silent for 6000 ms"
    hub.last.update({n: now for n in ("kalshi", "kalshi_index", "coinbase")})
    verdicts["kalshi_rest"] = live.Health(True)
    assert hub.status(now, without=("kraken", "bitstamp")).reason == "clock: no offset samples"     # with Kalshi attached the clock's offset is asked for
    assert hub.status(now).reason == "kraken: nothing received yet"


def test_a_run_with_a_stand_in_strategy_and_no_reader_leaves_the_book_untested_and_is_no_success(tmp_path, gates, monkeypatch):
    """The existing fake-transport tests stand a stand-in in for the strategy process (`core`): the frozen reader is
    then not asked at all, and the report says the reading was not checked. It is never taken for a pass."""
    monkeypatch.setattr(fc, "MIN_SECONDS", 3)
    monkeypatch.setattr(fc, "GRACE_S", 3)
    monkeypatch.setattr(fc, "frozen_reader", lambda *a, **kw: pytest.fail("no strategy process may be started beside a stand-in"))
    w = World(tmp_path)
    w.connect = lambda host, path, headers=None: w.sockets.append(BookWs(w, host, path, headers or {})) or w.sockets[-1]
    rep = start(w, seconds=6)
    fr = rep["kalshi_book"]["frozen_reader"]
    assert fr["verdict"] == "not checked" and "a stand-in stood in for the run's own" in fr["why"]
    k = rep["source_states"]["kalshi"]
    assert k["state"] == "untested" and any("the frozen fill reader's reading of the book was not established" in x for x in k["why"])
    assert rep["diagnostic_result"]["success"] is False and "kalshi" in rep["diagnostic_result"]["not_judged"]
    assert rep["first_feed_fault"] is None


def test_the_command_exits_0_only_on_a_success_of_the_diagnostic_and_3_otherwise(tmp_path, monkeypatch, capsys):
    cfg = {"production": {"read_enabled": True}, "state_dir": str(tmp_path), "artifacts_dir": str(tmp_path), "pilot": {"sender_state_dir": str(tmp_path / "x")}}
    a = cli.parser().parse_args(["--config", "kt.toml", "feed-check", "--permission", PERMISSION])
    got = {}

    def ran(**kw):
        got.update(kw)
        return {"diagnostic_result": {"success": got["answer"], "why_not": []}, "first_feed_fault": got.get("fault")}
    monkeypatch.setattr(fc, "run", ran)
    got["answer"] = True
    assert cli.cmd_feed_check(a, cfg) == 0
    assert got["stop_files"] == [str(tmp_path / "STOP"), str(tmp_path / "x" / "STOP")]     # both switches are named to it, the feed owner's first
    got["answer"] = False
    assert cli.cmd_feed_check(a, cfg) == 3
    got.update(answer=False, fault=None)                                           # no feed fault and still no success (too little to judge): 3, never 0
    assert cli.cmd_feed_check(a, cfg) == 3
    got.update(answer=True, fault="made up")                                       # the result block alone decides
    assert cli.cmd_feed_check(a, cfg) == 0
    capsys.readouterr()
