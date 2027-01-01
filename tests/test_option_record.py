"""Live integrity checks of the options record (`option_record.py`), on MADE-UP trades only. No request is made to
any host and no adapter exists: every copy below is written by hand, the way Deribit documents a trade object.
"""
import json
import os
import pathlib
import re
from datetime import datetime, timezone

import pytest

from kalshi_trading import guards
from kalshi_trading import option_days as od
from kalshi_trading import option_record as orec
from kalshi_trading.strategy_a import live

T0 = int(datetime(2027, 2, 1, 12, tzinfo=timezone.utc).timestamp()) * 1000    # made up, outside every protected window
MIN = 60_000
START = T0 - 40 * MIN                    # a short record: the start-up load would hold 24 hours


def trade(ts, n, *, seq=None, inst="BTC-26FEB27-90000-C", **more):
    return dict({"timestamp": ts, "trade_seq": n if seq is None else seq, "trade_id": str(20_000_000 + n), "instrument_name": inst,
                 "iv": 52.5, "index_price": 97012.5, "amount": 0.1, "direction": "buy", "price": 0.0525}, **more)


def rec(start=START):
    return orec.Record(start)


def ids(handed):
    return [r["trade_id"] for r, _ in handed]


def held_in(r, a, b):
    """What the history holds again when a window is read a second time."""
    return [dict(h) for h in r.held.values() if a <= h["timestamp"] <= b]


# ------------------------------------------------------------------------------------------- one execution, once
def test_one_execution_is_handed_over_once_whatever_the_route_and_however_many_copies():
    r = rec()
    x = trade(T0 - 10 * MIN, 1)
    r.stream(1, [x, trade(T0 - 9 * MIN, 2)], T0 - 9 * MIN + 200)
    r.stream(2, [dict(x), trade(T0 - 8 * MIN, 3)], T0 - 8 * MIN + 200)          # connection 2, after a reconnect, replays x
    assert r.take() == [] and r.health(T0 - 8 * MIN).ok is False               # nothing goes over before the record holds it
    assert r.answer(START, T0 - 6 * MIN, [dict(x), trade(T0 - 9 * MIN, 2), trade(T0 - 8 * MIN, 3)], T0 - 5 * MIN - 30_000)
    assert ids(r.take()) == ["20000001", "20000002", "20000003"] and r.health(T0 - 5 * MIN).ok
    # an overlapping request, a request that repeats the same window, and the stream again: nothing goes over twice
    assert r.answer(T0 - 20 * MIN, T0 - 3 * MIN, [dict(x), trade(T0 - 9 * MIN, 2), trade(T0 - 8 * MIN, 3)], T0 - 2 * MIN)
    assert r.answer(START, T0 - 6 * MIN, [dict(x), trade(T0 - 9 * MIN, 2), trade(T0 - 8 * MIN, 3)], T0 - 2 * MIN + 10)
    r.stream(3, [dict(x)], T0 - MIN)
    assert r.take() == [] and r.handed == {("BTC", "20000001"), ("BTC", "20000002"), ("BTC", "20000003")}
    assert r.counts["repeated copies (stream)"] == 2 and r.counts["repeated copies (history)"] == 6
    assert r.health(T0 - MIN).ok and r.open_faults() == []


def test_the_strategy_weights_every_row_it_is_handed_so_the_record_is_where_copies_are_made_one():
    # LiveChain.add_option_trades appends each row it is given: a copy handed over twice would be weighted twice
    src = (pathlib.Path(orec.__file__).parent / "strategy_a" / "chain.py").read_text()
    body = src.split("def add_option_trades", 1)[1].split("\n    def ", 1)[0]
    assert "self.option_rows.append(" in body and "trade_id" not in body


def test_trade_id_is_unique_per_currency_and_trade_seq_per_instrument():
    a1 = trade(T0 - 30 * MIN, 1, seq=500, inst="BTC-26FEB27-90000-C")
    a2 = trade(T0 - 29 * MIN, 2, seq=500, inst="BTC-26FEB27-95000-P")             # one sequence number on two instruments
    r = rec()
    assert r.answer(START, T0 - 6 * MIN, [a1, a2], T0 - 5 * MIN) and len(r.take()) == 2 and r.health(T0 - 5 * MIN).ok
    assert r._key(a1) == ("BTC", "20000001")
    # one trade_id on two instruments: one id within the currency, two different copies
    r = rec()
    assert not r.answer(START, T0 - 6 * MIN, [a1, dict(a1, instrument_name="BTC-26FEB27-95000-P", trade_seq=7)], T0 - 5 * MIN)
    assert "two different copies of trade 20000001" in r.health(T0 - 5 * MIN).reason and r.take() == []
    # two trade_ids with one (instrument, trade_seq), in one answer, and on the stream against the record
    r = rec()
    assert not r.answer(START, T0 - 6 * MIN, [a1, trade(T0 - 28 * MIN, 3, seq=500)], T0 - 5 * MIN)
    assert "two trades with one sequence number" in r.health(T0 - 5 * MIN).reason
    r = rec()
    assert r.answer(START, T0 - 25 * MIN, [a1], T0 - 24 * MIN)
    r.stream(1, [trade(T0 - 20 * MIN, 4, seq=500)], T0 - 20 * MIN + 100)
    assert "with the sequence number of another trade" in r.health(T0 - 20 * MIN + 200).reason
    # and a later answer that holds both is not clean either
    assert not r.answer(T0 - 25 * MIN + 1, T0 - 6 * MIN, [trade(T0 - 20 * MIN, 4, seq=500)], T0 - 5 * MIN)


# --------------------------------------------------------------------------------- faults and their resolution
def test_two_stream_copies_that_differ_block_at_once_and_only_a_later_clean_answer_resolves_them():
    r = rec()
    x = trade(T0 - 10 * MIN, 1)
    r.stream(1, [x], T0 - 10 * MIN + 100)
    r.stream(2, [dict(x, iv=61.0)], T0 - 9 * MIN)                               # a reconnect replays it with another iv
    h = r.health(T0 - 9 * MIN)
    assert not h.ok and "differs from an earlier copy of trade 20000001" in h.reason
    assert "realized-variance value is never used in its place" in h.reason
    r.stream(1, [dict(x)], T0 - 8 * MIN)                                        # neither the stream
    assert not r.health(T0 + 30 * MIN).ok                                       # nor time resolves it
    assert r.to_reread() == [(T0 - 10 * MIN, T0 - 10 * MIN)]
    assert r.answer(START, T0 - 6 * MIN, [dict(x, iv=61.0)], T0 - 5 * MIN - 30_000)
    assert [(t["trade_id"], t["iv"]) for t, _ in r.take()] == [("20000001", 61.0)]   # the record's version, alone
    assert r.health(T0 - 5 * MIN).ok


def test_a_stream_copy_that_differs_from_the_record_blocks_until_a_later_read_of_the_record_agrees():
    r = rec()
    x = trade(T0 - 10 * MIN, 1)
    assert r.answer(START, T0 - 6 * MIN, [x], T0 - 5 * MIN - 30_000) and len(r.take()) == 1
    r.stream(3, [dict(x, amount=0.2)], T0 - 4 * MIN)
    assert not r.health(T0 - 4 * MIN).ok and r.to_reread() == [(T0 - 10 * MIN, T0 - 10 * MIN)]
    assert not r.answer(T0 - 12 * MIN, T0 - 3 * MIN, [], T0 - 2 * MIN)          # a re-read without x drops a trade the record holds
    assert "no longer holds trade 20000001" in r.health(T0 - 2 * MIN).reason and "fresh start" in r.health(T0 - 2 * MIN).reason
    # the other way: the re-read agrees with the record; the strategy keeps what it had and is handed nothing again
    r = rec()
    assert r.answer(START, T0 - 6 * MIN, [x], T0 - 5 * MIN - 30_000) and len(r.take()) == 1
    r.stream(3, [dict(x, amount=0.2)], T0 - 4 * MIN)
    assert r.answer(T0 - 12 * MIN, T0 - 3 * MIN, [dict(x)], T0 - 2 * MIN)
    assert r.health(T0 - 2 * MIN).ok and r.take() == []


def test_a_stream_copy_seen_first_and_a_different_record_hold_the_trade_back_until_the_record_is_read_again():
    r = rec()
    x = trade(T0 - 10 * MIN, 1)
    r.stream(1, [x], T0 - 10 * MIN + 100)
    assert r.answer(START, T0 - 6 * MIN, [dict(x, index_price=97100.0)], T0 - 5 * MIN - 30_000)
    assert r.take() == [] and "differs from the record" in r.health(T0 - 5 * MIN).reason
    assert r.answer(T0 - 11 * MIN, T0 - 6 * MIN, [dict(x, index_price=97100.0)], T0 - 5 * MIN)
    assert [t["index_price"] for t, _ in r.take()] == [97100.0] and r.health(T0 - 5 * MIN).ok


def test_a_change_to_a_trade_already_handed_over_can_only_be_cleared_by_a_fresh_start():
    r = rec()
    x = trade(T0 - 10 * MIN, 1)
    assert r.answer(START, T0 - 6 * MIN, [x], T0 - 5 * MIN - 30_000) and len(r.take()) == 1
    r.stream(1, [dict(x, block_rfq_id=77)], T0 - 4 * MIN)                # a block id on a trade first held without one
    assert "differs from an earlier copy of trade 20000001" in r.health(T0 - 4 * MIN).reason
    for when in (T0 - 2 * MIN, T0 - MIN):                                        # the history now says block trade, twice
        assert not r.answer(T0 - 12 * MIN, T0 - 3 * MIN, [dict(x, block_rfq_id=77)], when)
    h = r.health(T0)
    assert "the history changed trade 20000001" in [f.why for f in r.open_faults()][-1] and "fresh start" in h.reason
    assert r.to_reread() == [(T0 - 10 * MIN, T0 - 10 * MIN)]                    # the stream fault could still be re-read; this one not
    assert r.take() == [] and [t for t in r.held.values()][0].get("block_rfq_id") is None
    # a fresh start: a new record loaded from the history alone
    fresh = rec()
    assert fresh.answer(START, T0 - 60_000, [dict(x, block_rfq_id=77)], T0 - 30_000)
    assert fresh.health(T0 + 10).ok and len(fresh.take()) == 1


def test_a_row_outside_its_answer_s_window_blocks_until_the_window_is_read_cleanly_again():
    r = rec()
    stray = trade(T0 - 5 * MIN, 9)                                              # stamped after the window it came in
    assert not r.answer(START, T0 - 6 * MIN, [trade(T0 - 20 * MIN, 1), stray], T0 - 5 * MIN - 30_000)
    assert r.take() == [] and r.edge() is None                                  # nothing of that answer joined the record
    assert "outside the window" in r.health(T0 - 5 * MIN).reason and r.to_reread() == [(START, T0 - 5 * MIN)]
    assert r.answer(START, T0 - 4 * MIN, [trade(T0 - 20 * MIN, 1), stray], T0 - 3 * MIN)
    assert r.health(T0 - 3 * MIN).ok and ids(r.take()) == ["20000001", "20000009"]


BAD = [("timestamp", dict(timestamp="1801000000000")), ("timestamp", dict(timestamp=True)), ("timestamp", dict(timestamp=-1)),
       ("trade_id", dict(trade_id="")), ("trade_id", dict(trade_id=None)),
       ("instrument_name", dict(instrument_name="ETH-26FEB27-3000-C")), ("instrument_name", dict(instrument_name="BTC-30FEB27-90000-C")),
       ("iv", dict(iv=None)), ("iv", dict(iv=float("nan"))), ("index_price", dict(index_price="97012.5")),
       ("amount", dict(amount=float("inf"))), ("direction", dict(direction="long")), ("trade_seq", dict(trade_seq=3.0)),
       ("iv", dict(iv=10 ** 400)), ("index_price", dict(index_price=-(10 ** 400))), ("amount", dict(amount=10 ** 400)),   # no float holds them
       ("block_trade_id", dict(block_trade_id="")), ("block_trade_id", dict(block_trade_id=12)),
       ("block_rfq_id", dict(block_rfq_id="RFQ-12")), ("block_rfq_id", dict(block_rfq_id=True)), ("block_rfq_id", dict(block_rfq_id=12.5))]


@pytest.mark.parametrize("field,change", BAD, ids=[f"{f}={c[f]!r}"[:40] for f, c in BAD])
def test_an_invalid_essential_field_blocks_until_resolved_whichever_route_brought_it(field, change):
    bad = dict(trade(T0 - 10 * MIN, 1), **change)
    assert orec.invalid(bad) == field
    good = trade(T0 - 10 * MIN, 1)
    # in a history answer: the answer is not clean and nothing of it joins, until the window is read cleanly
    r = rec()
    assert not r.answer(START, T0 - 6 * MIN, [bad, trade(T0 - 20 * MIN, 2)], T0 - 5 * MIN - 30_000)
    assert f"an invalid {field}" in r.health(T0 - 5 * MIN).reason and r.take() == []
    assert r.answer(START, T0 - 6 * MIN, [good, trade(T0 - 20 * MIN, 2)], T0 - 5 * MIN)
    assert r.health(T0 - 5 * MIN).ok and ids(r.take()) == ["20000002", "20000001"]
    # on the stream: set aside and never handed over
    r = rec()
    r.stream(1, [bad], T0 - 10 * MIN + 100)
    assert f"an invalid {field}" in r.health(T0 - 10 * MIN + 200).reason
    assert r.answer(START, T0 - 6 * MIN, [good], T0 - 5 * MIN)
    assert ids(r.take()) == ["20000001"]
    assert r.health(T0 - 5 * MIN).ok              # a row without a usable id is bounded by its stamp: a clean re-read of it clears it


def test_a_stream_row_without_a_usable_id_is_recovered_by_reading_its_stamp_again_or_needs_a_fresh_start_without_one():
    r = rec()
    r.stream(1, [dict(trade(T0 - 10 * MIN, 1), trade_id=None)], T0 - 10 * MIN + 100)
    assert "an invalid trade_id" in r.health(T0 - 10 * MIN + 200).reason and "fresh start" not in r.health(T0).reason
    assert r.to_reread() == [(T0 - 10 * MIN, T0 - 10 * MIN)]                    # the interval to verify: its own stamp
    assert r.answer(START, T0 - 11 * MIN, [], T0 - 9 * MIN) and not r.health(T0 - 9 * MIN).ok   # an answer that does not cover it
    assert r.answer(T0 - 11 * MIN + 1, T0 - 6 * MIN, [trade(T0 - 10 * MIN, 1)], T0 - 5 * MIN)
    assert r.health(T0 - 5 * MIN).ok and ids(r.take()) == ["20000001"]
    # a reconnection alone (a new connection's copies) does not clear it: only a clean answer received after the fault
    r = rec()
    assert r.answer(START, T0 - 6 * MIN, [trade(T0 - 10 * MIN, 1)], T0 - 5 * MIN - 30_000) and len(r.take()) == 1
    r.stream(1, [dict(trade(T0 - 9 * MIN, 2), trade_id="")], T0 - 5 * MIN)
    r.stream(2, [trade(T0 - 9 * MIN, 2)], T0 - 5 * MIN + 10)                   # connection 2 brings it with its id
    assert not r.health(T0 - 5 * MIN + 20).ok
    assert r.answer(START, T0 - 4 * MIN, [trade(T0 - 10 * MIN, 1), trade(T0 - 9 * MIN, 2)], T0 - 3 * MIN)
    assert r.health(T0 - 3 * MIN).ok and ids(r.take()) == ["20000002"]
    # neither a usable id nor a usable stamp: the interval cannot be bounded, and only a fresh start clears it
    r = rec()
    r.stream(1, [dict(trade(T0 - 10 * MIN, 1), trade_id=None, timestamp="soon")], T0 - 10 * MIN + 100)
    assert r.to_reread() == [] and "fresh start" in r.health(T0).reason
    assert r.answer(START, T0 - 6 * MIN, [trade(T0 - 10 * MIN, 1)], T0 - 5 * MIN) and not r.health(T0 - 5 * MIN).ok


def test_the_price_is_compared_and_only_differences_known_to_be_harmless_are_not_conflicts():
    x = trade(T0 - 10 * MIN, 1)
    same = [dict(x, iv=52.5, price=0.0525), dict(x, amount=0.1), dict(x, block_rfq_id=None)]   # identical, and null = absent
    for y in same:
        assert orec.compared(x) == orec.compared(y)
    assert orec.compared(dict(x, index_price=97012)) == orec.compared(dict(x, index_price=97012.0))   # an integer and its float
    for change in (dict(price=0.053), dict(price=None), dict(price="0.0525"), dict(iv=52.50001), dict(amount=True),
                   dict(direction="sell"), dict(instrument_name="BTC-26FEB27-90000-P"), dict(trade_seq=2), dict(block_trade_id="B-1")):
        assert orec.compared(x) != orec.compared(dict(x, **change)), change
    r = rec()
    r.stream(1, [x], T0 - 10 * MIN + 100)
    r.stream(2, [dict(x, price=0.053)], T0 - 10 * MIN + 200)                    # the same execution at another price
    assert "differs from an earlier copy of trade 20000001" in r.health(T0).reason
    r = rec()
    assert not r.answer(START, T0 - 6 * MIN, [x, dict(x, price=0.053)], T0 - 5 * MIN)
    assert "two different copies" in r.health(T0 - 5 * MIN).reason and r.take() == []
    assert "price" in orec.COMPARED


def test_the_iv_must_be_in_percent_as_the_frozen_code_reads_it():
    # e018.options.load_trades divides the venue's iv by 100: an iv of 0.52 would be read as half a percent
    assert orec.invalid(trade(T0, 1, iv=0.52)) == "iv (below 1: a fraction, not percent)"
    assert orec.invalid(trade(T0, 1, iv=52.0)) is None and orec.invalid(trade(T0, 1, iv=1.0)) is None
    assert orec.invalid(trade(T0, 1, iv=0)) is None and orec.invalid(trade(T0, 1, iv=-3.0)) is None   # the frozen screen leaves these out
    r = rec()
    assert not r.answer(START, T0 - 6 * MIN, [trade(T0 - 10 * MIN, 1, iv=0.52)], T0 - 5 * MIN)
    assert "a fraction, not percent" in r.health(T0 - 5 * MIN).reason


def test_a_block_trade_is_validated_and_its_sequence_checked_before_the_frozen_screen_leaves_it_out():
    blk = trade(T0 - 20 * MIN, 7, seq=500, block_trade_id="BLOCK-1")
    screen = trade(T0 - 30 * MIN, 1, seq=500)                                   # one (instrument, trade_seq) for two trade_ids
    r = rec()
    assert not r.answer(START, T0 - 6 * MIN, [screen, blk], T0 - 5 * MIN)
    assert "two trades with one sequence number" in r.health(T0 - 5 * MIN).reason and r.take() == []
    r = rec()
    assert r.answer(START, T0 - 25 * MIN, [screen], T0 - 24 * MIN) and len(r.take()) == 1
    r.stream(1, [blk], T0 - 20 * MIN + 50)
    assert "with the sequence number of another trade" in r.health(T0 - 20 * MIN + 100).reason
    r = rec()
    r.stream(1, [dict(blk, direction="long")], T0 - 20 * MIN + 50)               # an invalid field on a block trade blocks too
    assert "an invalid direction" in r.health(T0 - 20 * MIN + 100).reason


def test_a_valid_row_the_frozen_screen_leaves_out_is_not_a_fault():
    # a well-formed trade with iv 0 or a negative amount is the frozen rule's to leave out (`usable`), not this record's
    r = rec()
    assert r.answer(START, T0 - 6 * MIN, [trade(T0 - 10 * MIN, 1, iv=0), trade(T0 - 9 * MIN, 2, amount=-0.1)], T0 - 5 * MIN)
    assert r.health(T0 - 5 * MIN).ok and len(r.take()) == 2


def test_a_stream_row_stamped_more_than_a_second_ahead_is_invalid():
    r = rec()
    r.stream(1, [trade(T0 - 10 * MIN, 1)], T0 - 10 * MIN - 1001)
    assert "more than a second in the future" in r.health(T0).reason
    r = rec()
    r.stream(1, [trade(T0 - 10 * MIN, 1)], T0 - 10 * MIN - 1000)
    assert r.open_faults() == []


def test_a_failed_history_query_is_a_fault_at_once_and_only_clean_coverage_resolves_it():
    r = rec()
    assert r.health(T0).reason.startswith("options record: nothing confirmed yet")
    assert r.answer(START, T0 - 61_000, [trade(T0 - 20 * MIN, 1)], T0 - 30_000)
    assert not r.health(T0).ok                                                   # the value at T0 needs every trade to T0 - 60 s
    assert r.answer(T0 - 61_000 + 1, T0 - 60_000, [], T0 - 20_000)
    assert r.health(T0).ok and r.health(T0 + 5 * MIN - 1).ok and not r.health(T0 + 5 * MIN).ok
    r.failed(T0 - 60_000 + 1, T0 + 4 * MIN, "HTTP 429")
    assert "failed (HTTP 429)" in r.health(T0 + 100).reason                     # at once, not at the next grid time
    assert r.answer(T0 - 60_000 + 1, T0 + 4 * MIN, [trade(T0 + MIN, 2)], T0 + 4 * MIN + 30_000)
    assert r.health(T0 + 5 * MIN).ok
    # a hole in the coverage: the edge stops at it
    r = rec()
    assert r.answer(START, T0 - 30 * MIN, [trade(T0 - 35 * MIN, 1)], T0 - 29 * MIN)
    assert r.answer(T0 - 20 * MIN, T0 - 60_000, [trade(T0 - 10 * MIN, 2)], T0 - 30_000)
    assert r.edge() == T0 - 30 * MIN and "confirmed only to" in r.health(T0).reason


def test_an_hour_of_confirmed_history_without_a_trade_is_unavailable_however_it_was_cut_into_requests():
    rows = [trade(T0 - 175 * MIN, 1), trade(T0 - 116 * MIN, 2), trade(T0 - 57 * MIN, 3), trade(T0 - 2 * MIN, 4)]  # 59 minutes apart

    def five_minute_answers(rows):
        r = rec(T0 - 180 * MIN)
        for a in range(T0 - 180 * MIN, T0 - 60_000, 5 * MIN):                   # short answers, most of them empty
            b = min(a + 5 * MIN - 1, T0 - 60_000)
            assert r.answer(a, b, [t for t in rows if a <= t["timestamp"] <= b], b + 30_000)
        return r
    assert five_minute_answers(rows).health(T0).ok
    h = five_minute_answers([t for t in rows if t["trade_id"] != "20000003"]).health(T0)
    assert not h.ok and "hold no trade" in h.reason and "never as an empty market" in h.reason
    # the hour is exact: a run of 3,599,999 empty milliseconds is allowed, 3,600,000 is not
    r = rec(T0 - 90 * MIN)
    assert r.answer(T0 - 90 * MIN, T0 - 60_000, [trade(T0 - 90 * MIN, 1), trade(T0 - 30 * MIN, 2), trade(T0 - 61_000, 3)], T0 - 30_000)
    assert r.health(T0).ok
    r = rec(T0 - 90 * MIN)
    assert r.answer(T0 - 90 * MIN, T0 - 60_000, [trade(T0 - 90 * MIN, 1), trade(T0 - 30 * MIN + 1, 2), trade(T0 - 61_000, 3)], T0 - 30_000)
    assert not r.health(T0).ok
    # an empty hour that no fit at g can read any more (older than g - 24 h) does not count
    r = rec(T0 - 27 * 60 * MIN)
    old = [trade(T0 - 27 * 60 * MIN, 1)] + [trade(T0 - 24 * 60 * MIN + 5 * MIN + i * 30 * MIN, 10 + i) for i in range(48)]
    assert r.answer(T0 - 27 * 60 * MIN, T0 - 60_000, old, T0 - 30_000)
    assert r.health(T0).ok and not r.health(T0 - 3 * 60 * MIN).ok


# -------------------------------------------------------------------------------- delayed block publication
def test_a_block_trade_published_hours_late_is_counted_changes_nothing_and_is_not_a_fault():
    r = rec(T0 - 6 * 60 * MIN)
    fill = [trade(T0 - 6 * 60 * MIN + i * 10 * MIN, 100 + i) for i in range(36)]  # one screen trade every ten minutes
    assert r.answer(T0 - 6 * 60 * MIN, T0 - 6 * MIN, fill, T0 - 5 * MIN - 30_000) and len(r.take()) == 36
    rfq = trade(T0 - 4 * 60 * MIN + 7, 1, block_rfq_id=1, inst="BTC-26FEB27-100000-C")   # stamped 4 hours ago, published now
    r.stream(1, [rfq], T0 - 5 * MIN)
    assert r.health(T0 - 5 * MIN).ok and r.counts["block trades published after their window was confirmed"] == 1
    assert "screen trades added after their window was confirmed (late)" not in r.counts
    # the history publishes it too: still no fault, counted once, handed over (the frozen screen leaves every block trade out)
    a, b = T0 - 4 * 60 * MIN - 10 * MIN, T0 - 4 * 60 * MIN + 10 * MIN
    assert r.answer(a, b, held_in(r, a, b) + [dict(rfq)], T0 - 4 * MIN)
    assert ids(r.take()) == ["20000001"] and r.counts["block trades published after their window was confirmed"] == 1
    assert r.health(T0 - 4 * MIN).ok
    # a block trade that a clean answer covering its stamp does not hold yet: counted, not a fault
    blk = trade(T0 - 5 * MIN - 30_000, 2, block_trade_id="BLOCK-9", inst="BTC-26FEB27-100000-C")
    r.stream(1, [blk], T0 - 5 * MIN - 29_000)
    assert r.answer(T0 - 6 * MIN + 1, T0 - 4 * MIN, held_in(r, T0 - 6 * MIN + 1, T0 - 4 * MIN), T0 - 3 * MIN - 30_000)
    assert r.health(T0 - 3 * MIN).ok and r.counts["block trades brought by the stream and not yet held by the history"] == 1
    assert r.take() == []


def test_a_screen_trade_arriving_the_same_way_blocks_until_the_record_holds_it_and_is_then_counted_late():
    r = rec(T0 - 6 * 60 * MIN)
    fill = [trade(T0 - 6 * 60 * MIN + i * 10 * MIN, 100 + i) for i in range(36)]
    assert r.answer(T0 - 6 * 60 * MIN, T0 - 6 * MIN, fill, T0 - 5 * MIN - 30_000) and len(r.take()) == 36
    late = trade(T0 - 4 * 60 * MIN + 7, 1, inst="BTC-26FEB27-100000-C")         # a screen trade: it changes fits already made
    r.stream(1, [late], T0 - 5 * MIN)
    h = r.health(T0 - 5 * MIN)
    assert not h.ok and "already confirmed" in h.reason and r.to_reread() == [(late["timestamp"],) * 2]
    a, b = T0 - 4 * 60 * MIN - 10 * MIN, T0 - 4 * 60 * MIN + 10 * MIN
    assert r.answer(a, b, held_in(r, a, b), T0 - 4 * MIN)                        # a re-read that does not hold it yet
    assert not r.health(T0 - 4 * MIN).ok
    assert r.answer(a, b, held_in(r, a, b) + [dict(late)], T0 - 3 * MIN)       # a re-read that does
    assert ids(r.take()) == ["20000001"] and r.health(T0 - 3 * MIN).ok
    assert r.counts["screen trades added after their window was confirmed (late)"] == 1
    # a screen trade that the history adds to a confirmed window without the stream: added, counted late, not a fault
    extra = trade(T0 - 3 * 60 * MIN + 3, 2, inst="BTC-26FEB27-100000-C")
    a, b = T0 - 3 * 60 * MIN - 5 * MIN, T0 - 3 * 60 * MIN + 5 * MIN
    assert r.answer(a, b, held_in(r, a, b) + [extra], T0 - 2 * MIN)
    assert ids(r.take()) == ["20000002"] and r.health(T0 - 2 * MIN).ok
    assert r.counts["screen trades added after their window was confirmed (late)"] == 2


# ------------------------------------------------------------------------------- no silent substitution
def test_a_fault_reaches_the_hub_at_once_and_nothing_is_put_in_the_option_value_s_place():
    now = T0 - 5 * MIN
    r = rec()
    assert r.answer(START, T0 - 6 * MIN, [trade(T0 - 10 * MIN, 1)], now - 30_000)
    hub = live.RawHub()
    hub.checks.append(r.health)
    hub.on_raw("kalshi", json.dumps({"type": "orderbook_snapshot", "sid": 1, "seq": 1, "sending_ts_ms": now - 10, "msg": {}}), now * 10**6, conn=1)
    hub.options_polled(now)
    assert hub.status(now + 100).ok
    r.stream(1, [dict(trade(T0 - 10 * MIN, 1), iv=70.0)], now + 200)
    h = hub.status(now + 300)                                                   # the hub's ten-minute allowance does not hold it back
    assert not h.ok and h.reason.startswith("options record: a stream copy") and "realized-variance value is never used" in h.reason


# ------------------------------------------------------------------------------------ the protected window
def test_a_protected_stamp_is_refused_before_anything_of_its_batch_is_kept():
    P = int(datetime(2026, 12, 20, tzinfo=timezone.utc).timestamp()) * 1000
    r = rec()
    with pytest.raises(guards.IsolationError):
        r.stream(1, [trade(T0 - 10 * MIN, 1), trade(P, 2)], T0 - 10 * MIN + 100)
    with pytest.raises(guards.IsolationError):
        r.answer(START, T0 - 6 * MIN, [trade(T0 - 10 * MIN, 1), trade(P, 2)], T0 - 5 * MIN)
    for a, b in ((P - 1, P), (guards.PROTECTED_START_MS - 10, guards.PROTECTED_END_MS + 10), (guards.PROTECTED_END_MS - 1, T0)):
        with pytest.raises(guards.IsolationError):
            r.answer(a, b, [], T0)
    assert r.pending == {} and r.held == {} and r.clean == [] and r.n == 0
    with pytest.raises(ValueError, match="ends before it begins"):
        r.answer(T0, T0 - 1, [], T0)
    with pytest.raises(guards.IsolationError):
        orec.Record(guards.PROTECTED_END_MS - 1)
    assert orec.Record(guards.PROTECTED_END_MS).start_ms == guards.PROTECTED_END_MS


# ---------------------------------------------------------------------- kept apart from the historical reference
def test_the_reference_and_the_live_record_read_the_same_copies_differently_by_design():
    day = int(datetime(2027, 2, 1, tzinfo=timezone.utc).timestamp()) * 1000
    first = (day, day + 20 * MIN - 1)

    def reference(rows):
        def ask(q):
            got = rows if (q["start_timestamp"], q["end_timestamp"]) == first else []
            return 200, json.dumps({"result": {"trades": got, "has_more": False}})
        t = [1000.0]
        return od.read_day(day, ask, sleep=lambda s: None, now=lambda: t[0], rand=lambda: 0.5)

    def live_record(rows):
        r = orec.Record(day)
        return r, r.answer(*first, rows, first[1] + 30_000)
    # two different copies of one trade: research keeps the later one; the live record refuses to choose
    copies = [trade(day + 1000, 1), dict(trade(day + 1000, 1), iv=60.0)]
    assert [(x["trade_id"], x["iv"]) for x in reference(copies).trades] == [("20000001", 60.0)]
    r, clean = live_record(copies)
    assert not clean and r.take() == [] and "two different copies of trade 20000001" in r.open_faults()[0].why
    # a null trade_id: research keys it "None" and keeps it; the live record refuses it
    nid = [dict(trade(day + 3000, 3), trade_id=None)]
    ref = reference(nid)
    assert len(ref.trades) == 1 and ref.quirks == {"null trade_id": 1}
    r, clean = live_record(nid)
    assert not clean and "an invalid trade_id" in r.open_faults()[0].why
    # a missing trade_seq: research sorts it as zero; the live record refuses it
    nseq = [{k: v for k, v in trade(day + 4000, 4).items() if k != "trade_seq"}]
    assert reference(nseq).quirks == {"missing trade_seq": 1}
    r, clean = live_record(nseq)
    assert not clean and "an invalid trade_seq" in r.open_faults()[0].why
    # a row stamped outside its window: research fails the whole day; the live record blocks until a clean re-read
    with pytest.raises(od.DayAborted, match="outside its window"):
        reference([trade(day + 20 * MIN, 99)])
    r, clean = live_record([trade(day + 20 * MIN, 99)])
    assert not clean and r.to_reread() == [(day, day + 20 * MIN)]


def test_the_reference_s_remaining_readings_are_named_and_shown_as_provisional():
    assert set(od.PROVISIONAL) == {"unreadable body", "numeric timestamp", "null trade_seq", "out of range"}
    assert od.JITTER == (0.7, 1.3) and od.retry_wait_s(1, lambda: 1.0) == pytest.approx(0.65)   # (0.7 + 0.6 U), research's literal 0.6
    spec = (pathlib.Path(__file__).parents[1] / "docs" / "OPTIONS_ADAPTER_SPEC.md").read_text()
    section = spec.split("## 5a.", 1)[1].split("\n## ", 1)[0]
    assert "provisional" in section.lower()
    for k in list(od.PROVISIONAL) + list(od.QUIRKS):
        assert k in section.lower(), k


def _imports(src: str, name: str) -> bool:
    return bool(re.search(rf"^\s*(from\s+[\w.]*\b{name}\b\s+import|import\s+[\w.]*\b{name}\b|from\s+[\w.]+\s+import\s+[^\n]*\b{name}\b)", src, re.M))


def test_the_record_opens_nothing_neither_file_imports_the_other_and_only_the_disabled_adapter_uses_it():
    src = open(orec.__file__).read()
    assert not re.search(r"^\s*(import|from)\s+(socket|ssl|http|urllib|requests|asyncio|websockets)\b", src, re.M)
    assert "deribit.com" not in src
    assert not _imports(src, "option_days") and not _imports(open(od.__file__).read(), "option_record")
    root = os.path.dirname(orec.__file__)
    users = [os.path.relpath(os.path.join(d, f), root) for d, _, fs in os.walk(root) for f in fs if f.endswith(".py") and f != "option_record.py"
             and re.search(r"\boption_record\b", open(os.path.join(d, f)).read()) and re.search(r"^\s*(from|import)\s", open(os.path.join(d, f)).read(), re.M)
             and re.search(r"^\s*from\s+\.\.?\s+import\s+[^\n]*\boption_record\b|^\s*from\s+[\w.]*\s+import\s+[^\n]*\boption_record\b|^\s*import\s+[\w.]*\boption_record\b",
                          open(os.path.join(d, f)).read(), re.M)]
    assert users == [os.path.join("strategy_a", "deribit.py")]
    from kalshi_trading.strategy_a import deribit
    assert deribit.ENABLED is False


# ------------------------------------------------------------------------------------------- the documented block fields
# The owner's reading of the venue's two public trade schemas (23 December 2026): block_rfq_id an optional integer,
# block_trade_id an optional string, block_delayed on a late publication, which keeps the original timestamp and
# trade_seq. Made-up copies only.
@pytest.mark.parametrize("more, bad", [
    ({}, None),
    ({"block_rfq_id": 12}, None), ({"block_rfq_id": None}, None), ({"block_rfq_id": "12"}, "block_rfq_id"),
    ({"block_rfq_id": True}, "block_rfq_id"), ({"block_rfq_id": 1.5}, "block_rfq_id"),
    ({"block_trade_id": "BLOCK-1"}, None), ({"block_trade_id": None}, None), ({"block_trade_id": ""}, "block_trade_id"),
    ({"block_trade_id": 7}, "block_trade_id"),
    ({"block_trade_id": "BLOCK-1", "block_delayed": True}, None), ({"block_rfq_id": 3, "block_delayed": False}, None),
    ({"block_delayed": False}, None), ({"block_delayed": None}, None),
    ({"block_trade_id": "BLOCK-1", "block_delayed": "true"}, "block_delayed"), ({"block_rfq_id": 3, "block_delayed": 1}, "block_delayed"),
    ({"block_delayed": True}, "block_delayed (a late block publication on a trade with no block id)"),
    # the type the venue documents (read in search excerpts on 1 January 2027): the publication time, in milliseconds
    ({"block_rfq_id": 3, "block_trade_id": "154", "block_delayed": T0 - 10 * MIN + 8 * 60 * MIN}, None),
    ({"block_rfq_id": 3, "block_delayed": T0 - 10 * MIN}, None), ({"block_rfq_id": 3, "block_delayed": T0 - 10 * MIN - 1}, "block_delayed"),
    ({"block_rfq_id": 3, "block_delayed": float(T0)}, "block_delayed"), ({"block_rfq_id": 3, "block_delayed": str(T0)}, "block_delayed"),
    ({"block_delayed": T0}, "block_delayed (a late block publication on a trade with no block id)"),
])
def test_the_block_fields_are_checked_by_their_documented_types(more, bad):
    assert orec.invalid(trade(T0 - 10 * MIN, 1, **more)) == bad


def test_block_delayed_is_publication_metadata_checked_and_never_compared():
    a = trade(T0 - 10 * MIN, 1, block_trade_id="BLOCK-1")
    assert orec.compared(a) == orec.compared(dict(a, block_delayed=True)) and "block_delayed" in orec.PUBLICATION
    r = rec()
    r.stream(1, [dict(a, block_delayed=True)], T0 - 10 * MIN + 50)          # published late on the stream, on time in the history
    assert r.answer(START, T0 - 6 * MIN, [a], T0 - 5 * MIN) and r.health(T0 - 5 * MIN).ok
    assert ids(r.take()) == ["20000001"] and "history answers not clean" not in r.counts


def test_a_delayed_block_publication_keeps_its_original_stamp_and_sequence_and_rewrites_nothing():
    inst = "BTC-26FEB27-95000-C"
    r = rec(T0 - 6 * 60 * MIN)
    fill = [trade(T0 - 6 * 60 * MIN + i * 10 * MIN + 1, 100 + i) for i in range(36)]   # one screen trade every ten minutes elsewhere
    screens = fill + [trade(T0 - 5 * 60 * MIN, 1, seq=10, inst=inst), trade(T0 - 5 * 60 * MIN + 20 * MIN, 3, seq=12, inst=inst)]
    assert r.answer(T0 - 6 * 60 * MIN, T0 - 6 * MIN, screens, T0 - 5 * MIN - 30_000)
    first = r.take()
    assert len(first) == 38 and {x for _, x in first} == {T0 - 5 * MIN - 30_000}
    # the block trade between them, number 11, published three hours later with its original stamp and sequence
    late = trade(T0 - 5 * 60 * MIN + 10 * MIN, 2, seq=11, inst=inst, block_trade_id="BLOCK-11", block_delayed=True)
    r.stream(1, [late], T0 - 2 * 60 * MIN)
    assert r.health(T0 - 2 * 60 * MIN).ok and r.counts["block trades published after their window was confirmed"] == 1
    a, b = T0 - 5 * 60 * MIN - MIN, T0 - 5 * 60 * MIN + 30 * MIN
    assert r.answer(a, b, held_in(r, a, b) + [dict(late, block_delayed=False)], T0 - 2 * 60 * MIN + 40_000)
    got = r.take()
    assert ids(got) == ["20000002"] and got[0][1] == T0 - 2 * 60 * MIN + 40_000      # handed over with the late receipt: no past second sees it
    assert r.health(T0 - 2 * 60 * MIN + 41_000).ok and r.counts["block trades published after their window was confirmed"] == 1
    # its sequence is checked before the frozen screen leaves it out: a delayed block with another trade's number is a conflict
    r2 = rec(T0 - 6 * 60 * MIN)
    assert r2.answer(T0 - 6 * 60 * MIN, T0 - 6 * MIN, screens, T0 - 5 * MIN - 30_000) and len(r2.take()) == 38
    r2.stream(1, [dict(late, trade_seq=12)], T0 - 2 * 60 * MIN)
    assert "with the sequence number of another trade" in r2.health(T0 - 2 * 60 * MIN).reason and r2.take() == []


def test_an_unchanged_re_read_30_s_later_is_never_completeness_and_a_later_screen_trade_still_counts_late():
    r = rec()
    rows = [trade(T0 - 30 * MIN, 1), trade(T0 - 20 * MIN, 2)]
    assert r.answer(START, T0 - 6 * MIN, rows, T0 - 5 * MIN) and len(r.take()) == 2
    assert r.answer(START, T0 - 6 * MIN, [dict(x) for x in rows], T0 - 5 * MIN + 30_000)      # the same window, unchanged
    assert r.take() == [] and r.counts["repeated copies (history)"] == 2 and not hasattr(r, "complete")
    added = trade(T0 - 25 * MIN, 3)                                         # published later still, stamped inside the window
    assert r.answer(START, T0 + 4 * MIN, [dict(x) for x in rows] + [added], T0 + 5 * MIN)
    got = r.take()
    assert ids(got) == ["20000003"] and got[0][1] == T0 + 5 * MIN and r.health(T0 + 5 * MIN).ok
    assert r.counts["screen trades added after their window was confirmed (late)"] == 1
