"""Spot minutes: built from trades only where every trade was provably seen (`live.MinuteBuilder`), kept on disk and
completed from the venue's own candle history (`store.MinuteStore`, `store.Backfill`). Every message and every candle
here is made up; nothing is fetched."""
import json
from datetime import datetime, timezone

import pytest

from kalshi_trading import guards
from kalshi_trading.strategy_a import live, pump, store

NS = 10**9
M = 1_795_000_020                                         # a whole minute of 18 November 2026 (made up)
LAG = 20_000_000                                          # 20 ms from the venue's stamp to receipt
DAY = 86_400
assert M % 60 == 0


def iso(at: float) -> str:
    return datetime.fromtimestamp(at, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def trade(number, at: float, px, kind="match") -> str:
    d = {"type": kind, "time": iso(at), "product_id": "BTC-USD", "size": "0.01", "price": str(px), "side": "sell"}
    if number is not None:
        d["trade_id"] = number
    return json.dumps(d)


def feed(b, at: float, raw: str, conn: int = 1) -> None:
    b.on_raw(raw, round(at * NS) + LAG, conn)


def beat(b, at: float, conn: int = 1) -> None:
    feed(b, at, '{"type":"heartbeat","sequence":1}', conn)


def epoch(*ymdhm) -> int:
    return int(datetime(*ymdhm, tzinfo=timezone.utc).timestamp())


# ------------------------------------------------------------------------------------------ the builder
def test_a_minute_is_handed_out_only_when_every_trade_of_it_was_seen():
    b = live.MinuteBuilder()
    assert b.finished(M) == []                                           # nothing heard yet
    feed(b, M - 9.5, trade(100, M - 20, "90000.00", "last_match"))       # the trade before the subscription: the anchor, no price
    for number, at, px in ((101, M - 5, "90001.00"), (102, M + 1, "90010.00"), (103, M + 30, "90025.50"), (104, M + 59.5, "90007.25")):
        feed(b, at, trade(number, at, px))
    assert b.finished(M + 59) == []                                      # the minute before M began before the anchor did not: see below
    beat(b, M + 59.9)
    assert b.finished(M + 60) == [[M, 90007.25, 90025.5, 90010.0, 90007.25]]
    assert b.counts["minutes_handed_out"] == 1 and b.counts["minutes_not_vouched_for"] == 1      # the minute the stream began in
    # a minute without a trade: nothing is carried into it. The venue's history has no candle there either.
    for s in range(60, 121, 4):
        beat(b, M + s)
    assert b.finished(M + 120) == [] and b.counts["minutes_without_a_trade"] == 1
    # a trade number missing: the minute cannot be vouched for, the next one can
    for number, at in ((105, M + 121), (107, M + 150), (108, M + 179), (109, M + 181), (110, M + 239)):
        feed(b, at, trade(number, at, "90100.00"))
    beat(b, M + 179.9)
    assert b.finished(M + 180) == [] and b.counts["breaks"] == 1
    beat(b, M + 239.9)
    assert b.finished(M + 240) == [[M + 180, 90100.0, 90100.0, 90100.0, 90100.0]]
    assert b.counts == {"minutes_handed_out": 2, "minutes_not_vouched_for": 2, "minutes_without_a_trade": 1, "breaks": 1, "late_trades": 0,
                        "repeats": 0, "unreadable": 0, "minutes_put_in_doubt": 0}
    assert b.open == {} and b.report()["trade_numbers_seen"] is True


def test_the_minute_the_anchor_fell_in_is_never_whole():
    b = live.MinuteBuilder()
    feed(b, M + 10, trade(500, M + 9, "90000.00", "last_match"))          # subscribed ten seconds into the minute
    feed(b, M + 20, trade(501, M + 20, "90001.00"))
    feed(b, M + 61, trade(502, M + 61, "90002.00"))
    beat(b, M + 59.9)
    assert b.finished(M + 60) == []                                       # trades of its first nine seconds were never sent to us
    beat(b, M + 119.9)
    assert b.finished(M + 120) == [[M + 60, 90002.0, 90002.0, 90002.0, 90002.0]]


def test_a_reconnection_is_bridged_by_the_trade_numbers_and_by_nothing_else():
    b = live.MinuteBuilder()
    feed(b, M - 30, trade(10, M - 40, "90000.00", "last_match"))
    feed(b, M + 5, trade(11, M + 5, "90005.00"))
    # the connection is lost and replaced; the new one says the last trade is the one already known
    feed(b, M + 25, '{"type":"subscriptions","channels":[]}', conn=2)
    assert b.unproven
    feed(b, M + 25.1, trade(11, M + 5, "90005.00", "last_match"), conn=2)
    assert not b.unproven and b.counts["repeats"] == 0
    feed(b, M + 40, trade(12, M + 40, "90009.00"), conn=2)
    beat(b, M + 59.9, conn=2)
    assert b.finished(M + 60) == [[M, 90005.0, 90009.0, 90005.0, 90009.0]]
    # a second reconnection during which trades happened: the new connection's last trade is not the next number
    feed(b, M + 70, trade(13, M + 70, "90010.00"), conn=2)
    feed(b, M + 90, trade(17, M + 88, "90020.00", "last_match"), conn=3)
    feed(b, M + 95, trade(18, M + 95, "90021.00"), conn=3)
    beat(b, M + 119.9, conn=3)
    assert b.finished(M + 120) == [] and b.counts["breaks"] == 1
    # a third one that has not yet said anything about trades when the minute ends: unproven, so not vouched for
    feed(b, M + 130, trade(19, M + 130, "90030.00"), conn=3)
    feed(b, M + 170, '{"type":"subscriptions","channels":[]}', conn=4)
    beat(b, M + 179.9, conn=4)
    assert b.unproven and b.finished(M + 180) == []
    feed(b, M + 181, trade(20, M + 181, "90031.00"), conn=4)              # the next number: nothing was missed after all
    assert not b.unproven
    beat(b, M + 239.9, conn=4)
    assert b.finished(M + 240) == [[M + 180, 90031.0, 90031.0, 90031.0, 90031.0]]
    assert b.counts["minutes_not_vouched_for"] == 3                       # the first minute heard, the broken one, the unproven one


def test_a_stream_that_went_quiet_cannot_vouch_for_the_minute():
    b = live.MinuteBuilder()
    feed(b, M - 30, trade(10, M - 40, "90000.00", "last_match"))
    feed(b, M + 5, trade(11, M + 5, "90005.00"))
    beat(b, M + 54)                                                       # then nothing: a trade of the last seconds may be on its way
    assert b.finished(M + 60) == [] and b.counts["minutes_not_vouched_for"] == 2
    feed(b, M + 61, trade(12, M + 61, "90006.00"))                        # the numbers go on: the next minute is whole again
    beat(b, M + 119.9)
    assert b.finished(M + 120) == [[M + 60, 90006.0, 90006.0, 90006.0, 90006.0]]


def test_a_trade_after_its_minute_was_judged_puts_that_minute_in_doubt():
    b = live.MinuteBuilder()
    feed(b, M - 30, trade(10, M - 40, "90000.00", "last_match"))
    feed(b, M + 5, trade(11, M + 5, "90005.00"))
    beat(b, M + 59.9)
    assert b.finished(M + 60) == [[M, 90005.0, 90005.0, 90005.0, 90005.0]]
    b.on_raw(trade(12, M + 59.99, "90006.00"), (M + 60) * NS + 30_000_000, 1)      # stamped inside the minute, received after its end
    assert b.counts["late_trades"] == 1 and list(b.doubt) == [M] and b.counts["minutes_put_in_doubt"] == 1
    # a missing number found later puts the minute of the last known trade in doubt too
    feed(b, M + 65, trade(13, M + 65, "90007.00"))
    beat(b, M + 119.9)
    assert b.finished(M + 120) == [[M + 60, 90007.0, 90007.0, 90007.0, 90007.0]]
    feed(b, M + 121, trade(15, M + 121, "90008.00"))                      # 14 was never seen: it may have been a trade of the minute before
    assert list(b.doubt) == [M, M + 60] and b.counts["breaks"] == 1
    assert b.report()["minutes_in_doubt"] == [M, M + 60]


def test_what_cannot_be_read_as_a_trade_breaks_the_run():
    b = live.MinuteBuilder()
    feed(b, M - 30, trade(10, M - 40, "90000.00", "last_match"))
    feed(b, M + 5, trade(11, M + 5, "90005.00"))
    for bad in ('{"type":"match","trade_id":12,"price":"abc","time":"%s"}' % iso(M + 6),
                '{"type":"match","trade_id":12,"price":"90000","time":"%s"}' % iso(M + 6)[:-1],             # a time without a zone
                '{"type":"match","trade_id":12,"price":"90000","time":"%s"}' % iso(M + 6 + 3600),            # an hour away from its receipt
                '{"type":"match","trade_id":"12","price":"90000","time":"%s"}' % iso(M + 6),
                '{"type":"match","trade_id":12,"price":"-1","time":"%s"}' % iso(M + 6),
                '{"type":"match", not json'):
        feed(b, M + 6, bad)
    assert b.counts["unreadable"] == 6 and b.counts["breaks"] == 6
    beat(b, M + 59.9)
    assert b.finished(M + 60) == []
    feed(b, M + 7, '{"type":"l2update","changes":[["buy","90000.00","0.1"]]}')      # not a trade: nothing to read, nothing broken
    feed(b, M + 8, '{"type":"ticker","price":"1"}')
    assert b.counts["unreadable"] == 6
    assert iso(M) == "2026-11-18T11:07:00.000000Z"
    assert live.venue_ns("2026-11-18T11:07:59.999999Z") == (M + 59) * NS + 999_999_000      # exact: no float in between
    assert live.venue_ns("2026-11-18T06:07:00-05:00") == live.venue_ns("2026-11-18T11:07:00.000Z") == M * NS
    with pytest.raises(ValueError, match="zone"):
        live.venue_ns("2026-11-18T11:07:00")


def test_made_up_records_without_trade_numbers_are_vouched_for_by_the_connection_alone():
    b = live.MinuteBuilder()
    plain = lambda px: json.dumps({"type": "match", "price": str(px), "size": "0.01", "side": "buy"})      # noqa: E731 - the scenario's own shape

    def play(first, last, trades, conn, quiet=()):
        """A heartbeat every four seconds from `first` to `last`, except inside `quiet`, and the trades, in time order."""
        events = [(at, None) for at in range(first, last + 1, 4) if not any(lo < at < hi for lo, hi in quiet)] + list(trades)
        for at, px in sorted(events, key=lambda e: e[0]):
            beat(b, at, conn) if px is None else feed(b, at + 0.001, plain(px), conn)

    play(M - 5, M + 59, [(M + 1, 100.0), (M + 30, 103.5), (M + 59, 101.0)], 1)
    assert b.finished(M + 60) == [[M, 100.0, 103.5, 100.0, 101.0]]
    # a new connection in such a record is a break: nothing can show that no trade was missed
    play(M + 62, M + 78, [(M + 70, 99.0)], 1)
    play(M + 80, M + 119, [(M + 81, 98.0)], 2)
    assert b.finished(M + 120) == [] and b.counts["breaks"] == 1
    # and so is a silence longer than five seconds
    play(M + 120, M + 179, [(M + 121, 97.0), (M + 141, 96.0)], 2, quiet=[(M + 125, M + 139)])
    assert b.finished(M + 180) == [] and b.counts["breaks"] == 2
    play(M + 180, M + 239, [(M + 185, 95.0)], 2)
    assert b.finished(M + 240) == [[M + 180, 95.0, 95.0, 95.0, 95.0]] and b.report()["trade_numbers_seen"] is False


# ------------------------------------------------------------------------------------------ the record on disk
def candle(t, close=90_000.0):
    return [t, close - 5, close + 5, close - 1, close]


def test_minutes_are_kept_first_copy_first_and_the_venues_candle_takes_the_streams_place(tmp_path):
    s = store.MinuteStore(str(tmp_path / "minutes.db"))
    assert s.put([candle(M), candle(M + 60)], "stream", M + 120) == [candle(M), candle(M + 60)]
    assert s.put([candle(M, 91_000.0)], "stream", M + 130) == []                       # a second copy from the same origin: the first stays
    assert s.load(M) == [candle(M), candle(M + 60)]
    assert s.put([candle(M, 90_009.0), candle(M + 60), candle(M + 120)], "rest", M + 400) == [candle(M + 120)]
    assert s.load(M) == [candle(M, 90_009.0), candle(M + 60), candle(M + 120)]          # later processes are given the venue's own
    assert s.put([candle(M, 90_000.0)], "stream", M + 500) == [] and s.load(M, M + 60) == [candle(M, 90_009.0)]
    n = s.notes()
    assert n["stream_minutes_checked_against_the_history"] == "2" and n["stream_minutes_that_differed_from_the_history"] == "1"
    assert n["of_those_with_a_different_close"] == "1" and float(n["largest_close_difference_bp"]) == pytest.approx(0.9999, abs=1e-3)
    assert n["second_copies_from_the_stream_that_differed"] == "1"
    for bad, why in (([[M + 1, 1, 1, 1, 1]], "whole minute"), ([[M, 1, 1, 1, 0]], "no trade can have"), ([[M, 1, float("nan"), 1, 1]], "no trade can have")):
        with pytest.raises(ValueError, match=why):
            s.put(bad, "rest", M)
    with pytest.raises(ValueError, match="unknown origin"):
        s.put([candle(M)], "guess", M)
    s.close()
    ro = store.MinuteStore(str(tmp_path / "minutes.db"), readonly=True)
    assert len(ro.load(0)) == 3
    with pytest.raises(Exception, match="readonly"):
        ro.put([candle(M + 600)], "rest", M)
    ro.close()


def test_nothing_of_the_protected_window_can_be_stored(tmp_path):
    s = store.MinuteStore(str(tmp_path / "minutes.db"))
    first, after = epoch(2026, 12, 7, 0, 0), epoch(2026, 12, 30, 0, 0)
    for t in (first, epoch(2026, 12, 8, 12, 0), epoch(2026, 12, 20, 17, 0), epoch(2026, 12, 28, 23, 59), after - 60):
        for origin in store.ORIGINS:
            with pytest.raises(guards.IsolationError, match="protected"):
                s.put([candle(first - 60), candle(t)], origin, after)
    assert s.load(0) == []                                                # a refused batch stores none of its rows
    assert s.put([candle(first - 60), candle(after)], "rest", after + 60) == [candle(first - 60), candle(after)]
    assert store.outside_window(first - 600, after + 600) == [(first - 600, first), (after, after + 600)]
    assert store.outside_window(first, after) == [] and store.outside_window(first + 60, first + 600) == []
    assert store.outside_window(first - 600, first - 60) == [(first - 600, first - 60)]
    assert store.protected_minute(first - 60) is False and store.protected_minute(first) and store.protected_minute(after - 60) and not store.protected_minute(after)
    s.close()


def test_what_is_missing_and_what_the_clock_would_be_given(tmp_path):
    s = store.MinuteStore(str(tmp_path / "minutes.db"))
    day0 = M // DAY * DAY - 10 * DAY                                      # a UTC midnight ten days before
    now = day0 + 8 * DAY + 3_600
    assert s.missing(day0, day0 + 300) == [(day0, day0 + 300)] and s.missing(day0 + 1, day0 + 59) == []
    s.put([candle(t) for t in range(day0, now, 60) if t not in (day0 + 600, day0 + 660, now - 3_600)], "rest", now)
    assert s.missing(day0, now) == [(day0 + 600, day0 + 720), (now - 3_600, now - 3_540)]
    assert s.not_in_the_history([day0 + 600], now) == (0, 1)
    assert s.missing(day0, now) == [(day0 + 660, day0 + 720), (now - 3_600, now - 3_540)]
    c = s.coverage(now)
    assert c["first_minute"] == day0 and c["minutes"] == 8 * 1440 + 60 - 3 and c["absent_at_the_venue"] == 1 and c["minutes_still_missing"] == 2
    assert c["seven_day_window_whole"] is False and c["minutes_in_the_last_seven_days"] == store.WEEK_MIN - 1
    assert c["whole_days_on_hand"] == 7 and c["seasonal_profile"].startswith("from fewer days")       # day 0 has two holes
    assert s.put([candle(now - 3_600)], "rest", now) == [candle(now - 3_600)]
    c = s.coverage(now)
    assert c["seven_day_window_whole"] is True and c["runs_still_missing"] == 1
    # the window of 10,080 returns needs the minute before it as well
    assert s.coverage(day0 + 7 * DAY)["minutes_in_the_last_seven_days"] == store.WEEK_MIN - 2 and s.coverage(day0 + 7 * DAY)["seven_day_window_whole"] is False
    assert store.MinuteStore.load_from(now) == now // DAY * DAY - 64 * DAY
    assert not any(isinstance(v, float) and v > 1000 for v in c.values())                             # counts only: no price is shown
    s.close()


# ------------------------------------------------------------------------------------------ the venue's history
class Hub:
    def __init__(self):
        self.slow = []

    def on_slow(self, kind, recv_ms, **payload):
        self.slow.append((kind, recv_ms, payload))


def answer(fill, a, b, *, at_s, skip=(), extra=()):
    rows = [[t, 89_995.0, 90_005.0, 89_999.0, 90_000.0, 1.5] for t in range(a, b, 60) if t not in skip] + list(extra)
    fill.on_answer(json.dumps({"asked": [a, b], "candles": rows[::-1]}), at_s * NS)


def test_the_newest_gap_is_asked_for_first_one_request_at_a_time(tmp_path):
    s, hub = store.MinuteStore(str(tmp_path / "minutes.db")), Hub()
    start = M - 1000 * 60
    f = store.Backfill(s, hub, earliest_s=start)
    now = M + 30
    assert f.request() is None
    f.plan(now)
    C = store.Backfill.CHUNK                                             # one short of the venue's 300: fits whether or not the range's end is counted
    assert C == 299 and f.request() == (M - C * 60, M)                   # the newest minutes that have ended
    f.plan(now + 1)
    assert f.request() == (M - C * 60, M)                                # nothing more is asked while that is out
    answer(f, M - C * 60, M, at_s=now + 2, extra=[[M, 89_995.0, 90_005.0, 89_999.0, 90_000.0, 1.5]])   # the venue counted the end too
    assert f.request() is None and len(s.load(0)) == C and f.counts["minutes_stored"] == C               # the candle at the end is not kept
    kind, recv_ms, payload = hub.slow[-1]
    assert kind == "minutes" and recv_ms == (now + 2) * 1000 and [r[0] for r in payload["rows"]] == list(range(M - C * 60, M, 60))
    assert payload["rows"][0] == [M - C * 60, 89_995.0, 90_005.0, 89_999.0, 90_000.0]
    f.plan(now + 3)
    assert f.request() == (M - 2 * C * 60, M - C * 60)
    answer(f, M - 2 * C * 60, M - C * 60, at_s=now + 4)
    for _ in range(2):
        f.plan(now + 5)
        a, b = f.request()
        answer(f, a, b, at_s=now + 6)
    f.plan(now + 7)
    assert f.request() is None and s.missing(start, M) == [] and f.counts["requests_answered"] == 4 and len(hub.slow) == 4
    assert s.coverage(now)["from_the_venues_history"] == 1000
    # nothing before `earliest_s` is ever asked for
    assert s.load(0)[0][0] == start
    s.close()


def test_the_history_is_never_asked_about_the_protected_window(tmp_path):
    s, hub = store.MinuteStore(str(tmp_path / "minutes.db")), Hub()
    first, after = epoch(2026, 12, 7, 0, 0), epoch(2026, 12, 30, 0, 0)
    f = store.Backfill(s, hub, earliest_s=first - 120 * 60)              # told to reach back across the whole window
    now = after + 90 * 60 + 30
    asked = []
    for k in range(40):
        f.plan(now + k)
        want = f.request()
        if want is None:
            break
        asked.append(want)
        assert want[1] <= first or want[0] >= after, want
        answer(f, *want, at_s=now + k)
    assert asked == [(after, after + 90 * 60), (first - 120 * 60, first)]
    assert s.missing(first, after) == [(first, after)] and [r[0] for r in s.load(first, after)] == []
    # an answer that carries protected rows all the same: they are dropped and counted, and the rest is kept
    f2 = store.Backfill(s, hub, earliest_s=after + 90 * 60)
    f2.plan(now + 100)
    f2.on_answer(json.dumps({"asked": [first - 60, first + 120], "candles": [[first - 60, 1, 2, 1.5, 1.7, 9], [first, 1, 2, 1.5, 1.7, 9], [first + 60, 1, 2, 1.5, 1.7, 9]]}), (now + 101) * NS)
    assert f2.counts["rows_refused_as_protected"] == 2 and s.load(first, after) == [] and not any(store.protected_minute(r[0]) for r in s.load(0))
    s.close()


def test_the_history_is_asked_about_every_minute_but_those_of_a_closed_interval(tmp_path):
    """`closed()`: the closed intervals on record at that moment, in milliseconds. One that begins or ends inside a minute
    shuts the whole minute. One named while a request waits takes that request back: it would be refused, and its source end."""
    s, hub, closed = store.MinuteStore(str(tmp_path / "minutes.db")), Hub(), []
    f = store.Backfill(s, hub, earliest_s=M - 200 * 60, closed=lambda: tuple(closed))
    shut = ((M - 90 * 60) * 1000 + 59_999, (M - 60 * 60) * 1000 + 1)                   # the last millisecond of one minute to the first of another: 31 minutes
    lo, hi = M - 90 * 60, M - 59 * 60
    now = M + 30
    f.plan(now)
    assert f.request() == (M - 200 * 60, M)                                            # all of it, before anything is closed
    closed.append(shut)
    f.plan(now + 1)
    assert f.request() is None                                                         # taken back; and no minute is asked for twice within fifteen seconds
    asked = []
    for k in range(2, 35):                                                             # (then the next minute has ended)
        f.plan(now + k)
        if f.request() is not None:
            asked.append((k, *f.request()))
            answer(f, *f.request(), at_s=now + k)
    assert asked == [(15, hi, M), (16, M - 200 * 60, lo)] and s.missing(M - 200 * 60, M) == [(lo, hi)]        # and nothing keeps asking for what is left
    s.close()


@pytest.mark.parametrize("closed", [(), ((M * 1000, (M + 600) * 1000),), (((M + 300) * 1000, (M + 360) * 1000),)], ids=["nothing closed", "all of it", "one minute"])
def test_nothing_of_a_closed_interval_is_asked_about_a_second_time(tmp_path, closed):
    """Two kinds of minute are asked about again: one the history did not return, and one the stream built here. Here are ten of
    each kind, on records of their own; a closed interval is stepped around in both."""
    def asked_for(s, now):
        f, got = store.Backfill(s, Hub(), earliest_s=M - 60, closed=lambda: closed), []
        for k in range(8):
            f.plan(now + k)
            if f.request() is not None:
                got.append(f.request())
                answer(f, *f.request(), at_s=now + k)
        return sorted(got)
    want = {(): [(M, M + 600)], ((M * 1000, (M + 600) * 1000),): []}.get(closed, [(M, M + 300), (M + 360, M + 600)])
    now = M + 2 * 3_600
    for kind in ("not returned", "built by the stream"):
        s = store.MinuteStore(str(tmp_path / f"{kind}.db"))
        ten = list(range(M, M + 600, 60))
        s.put([candle(t) for t in range(M - 60, now, 60) if t not in ten], "rest", now)
        if kind == "not returned":
            s.not_in_the_history(ten, M + 700)
            assert s.due_again(0, now) == [(M, M + 600)]
        else:
            s.put([candle(t) for t in ten], "stream", M + 700)
            assert s.unchecked(0, now) == [(M, M + 600)]
        assert asked_for(s, now) == want, kind
        s.close()


def test_a_minute_the_history_lacks_is_asked_for_again_and_not_given_up_lightly(tmp_path):
    s, hub = store.MinuteStore(str(tmp_path / "minutes.db")), Hub()
    f = store.Backfill(s, hub, earliest_s=M)
    s.put([candle(M)], "rest", M + 60)
    hole = M + 60
    f.plan(hole + 60 + 4)
    assert f.request() is None                                           # a minute is asked for five seconds after it ended, not before
    f.plan(hole + 60 + 5)
    assert f.request() == (hole, hole + 60)
    answer(f, hole, hole + 60, at_s=hole + 66, skip=(hole,))             # the history does not have it yet
    assert f.request() is None and s.coverage(hole + 66)["absent_at_the_venue"] == 0
    f.plan(hole + 70)
    assert f.request() is None                                           # not again within fifteen seconds
    f.plan(hole + 60 + 5 + 15)
    assert f.request() == (hole, hole + 60)
    answer(f, hole, hole + 60, at_s=hole + 60 + 300, skip=(hole,))       # five minutes after it ended: noted as absent
    assert s.coverage(hole + 400)["absent_at_the_venue"] == 1 and f.counts["minutes_the_venue_does_not_have"] == 1
    assert s.missing(M, hole + 400) == [(hole + 60, hole + 360)]          # (the minutes since, which nobody supplied yet in this test)
    s.put([candle(t) for t in range(hole + 60, hole + 60_060, 60)], "rest", hole + 60_060)
    asked = [hole + 360]
    for now in range(hole + 361, hole + 30_000):
        f.plan(now)
        if f.request() is not None:
            assert f.request() == (hole, hole + 60)
            asked.append(now)
            answer(f, *f.request(), at_s=now, skip=(hole,))
    assert [b - a for a, b in zip(asked, asked[1:])] == [300, 600, 1200, 2400, 4800, 9600]      # after 5, 10, 20, 40, 80, 160 minutes
    assert f.counts["minutes_the_venue_does_not_have"] == 1               # counted once
    # when it does come, it is stored and handed on, late as it is
    f.plan(hole + 60_000)
    assert f.request() == (hole, hole + 60)
    answer(f, hole, hole + 60, at_s=hole + 60_001)
    assert s.coverage(hole + 60_001)["absent_at_the_venue"] == 0 and hub.slow[-1][2]["rows"][0][0] == hole and hub.slow[-1][1] == (hole + 60_001) * 1000
    # one that is still missing after eight days is not asked for any more
    old = M - 9 * DAY
    f3 = store.Backfill(s, hub, earliest_s=old)
    s.put([candle(t) for t in range(old + 60, old + 600, 60)], "rest", M)
    assert s.not_in_the_history([old], M + 100_000) == (0, 1) and s.due_again(0, M + 10**9) == []
    s.close()


def test_an_answer_that_cannot_be_read_stores_nothing_and_frees_the_request(tmp_path):
    s, hub = store.MinuteStore(str(tmp_path / "minutes.db")), Hub()
    f = store.Backfill(s, hub, earliest_s=M)
    f.plan(M + 600)
    want = f.request()
    for raw in ("not json", json.dumps({"asked": ["x", "y"], "candles": []}), json.dumps({"asked": list(want), "candles": [["a"]]})):
        f.want = want
        f.on_answer(raw, (M + 601) * NS)
        assert f.request() is None
    assert f.counts["unreadable_answers"] == 3 and s.load(0) == [] and hub.slow == []
    f.on_answer("{}", (M + 602) * NS)                                    # a poll that asked for nothing
    f.on_answer(json.dumps({"asked": list(want), "candles": [[M - 600, 1, 2, 1.5, 1.7, 9], [M + 30, 1, 2, 1.5, 1.7, 9], [M, 0, 2, 1.5, 1.7, 9], [M + 60, 1, 2, 1.5, 1.7, 9]]}), (M + 603) * NS)
    assert [r[0] for r in s.load(0)] == [M + 60]                         # outside what was asked, off the minute, or an impossible price: left out
    s.close()


def test_an_answer_with_a_row_that_is_no_candle_is_not_read_at_all_and_nothing_escapes(tmp_path):
    """A row that is an object, a stamp of Infinity, a stamp between two seconds, a price that is true: each used to
    end the planner with an error it did not expect, or was rounded into a candle."""
    s, hub = store.MinuteStore(str(tmp_path / "minutes.db")), Hub()
    f = store.Backfill(s, hub, earliest_s=M)
    f.plan(M + 600)
    want = f.request()
    good = "[%d, 1, 2, 1.5, 1.7, 9]" % (M + 60)
    for n, row in enumerate(('{"0": %d}' % M, "[Infinity, 1, 2, 1.5, 1.7, 9]", "[NaN, 1, 2, 1.5, 1.7, 9]", "[%d.5, 1, 2, 1.5, 1.7, 9]" % M,
                             "[%d, true, 2, 1.5, 1.7, 9]" % M, "[true, 1, 2, 1.5, 1.7, 9]", '["%d", 1, 2, 1.5, 1.7, 9]' % M,
                             "[%d, %s, 2, 1.5, 1.7, 9]" % (M, "9" * 400)), start=1):
        f.want = want
        f.on_answer('{"asked": [%d, %d], "candles": [%s, %s]}' % (*want, good, row), (M + 601) * NS)
        assert f.counts["unreadable_answers"] == n and f.request() is None and s.load(0) == [] and hub.slow == []
    f.want = want
    f.on_answer("[" * 200_000, (M + 601) * NS)                           # brackets without end
    assert f.counts["unreadable_answers"] == 9 and s.load(0) == []
    f.want = want
    f.on_answer('{"asked": [%d, %d], "candles": [%s]}' % (*want, good), (M + 602) * NS)
    assert [r[0] for r in s.load(0)] == [M + 60]                         # and an answer of candles is read as before
    s.close()


def test_minutes_the_stream_built_are_checked_against_the_history_in_batches(tmp_path):
    s, hub = store.MinuteStore(str(tmp_path / "minutes.db")), Hub()
    f = store.Backfill(s, hub, earliest_s=M)
    at = lambda k: M + 60 * k                                             # noqa: E731
    s.put([candle(at(k), 90_000.0 + k) for k in range(29)], "stream", at(29))
    f.plan(at(29) + 10)
    assert f.request() is None                                           # nothing is missing, and too few have waited five minutes
    s.put([candle(at(k), 90_000.0 + k) for k in range(29, 35)], "stream", at(35))
    f.plan(at(35) - 1)
    assert f.request() is None                                           # twenty-nine that ended five minutes ago: one short of a batch
    f.plan(at(35))
    assert f.request() == (M, at(30))                                    # thirty
    rows = [[at(k), 89_995.0 + k, 90_005.0 + k, 89_999.0 + k, 90_000.0 + k + (0.5 if k in (3, 7) else 0), 2.0] for k in range(30) if k != 11]
    f.on_answer(json.dumps({"asked": [M, at(30)], "candles": rows}), (at(35) + 11) * NS)
    assert hub.slow == []                                                # the running strategy keeps the copies it was first given
    c = s.coverage(at(40))
    assert c["stream_minutes_checked_against_the_history"] == 29 and c["stream_minutes_that_differed_from_the_history"] == 2
    assert c["of_those_with_a_different_close"] == 2 and 0 < c["largest_close_difference_bp"] < 0.1
    assert c["from_the_venues_history"] == 29 and c["from_the_stream_and_absent_from_the_history"] == 1 and c["from_the_stream_not_yet_checked"] == 5
    assert c["stream_minutes_the_history_does_not_have"] == 1
    assert f.counts["stream_minutes_replaced_or_confirmed"] == 29 and f.counts["stream_minutes_kept_as_built"] == 1 and f.counts["minutes_stored"] == 0
    assert s.load(at(3), at(4))[0][4] == 90_003.5 and s.load(at(11), at(12)) == [candle(at(11), 90_011.0)]
    # the few left over are checked once the oldest has waited an hour
    s.put([candle(at(k)) for k in range(35, 100)], "rest", at(100))
    f.plan(at(31) + 3_599)
    assert f.request() is None
    f.plan(at(31) + 3_600)
    assert f.request() == (at(30), at(35))
    s.close()


def test_stream_minutes_reach_the_strategy_once_and_the_record_at_the_same_second(tmp_path):
    s, hub = store.MinuteStore(str(tmp_path / "minutes.db")), Hub()
    b = live.MinuteBuilder()
    hook = pump.minutes_from(hub, b, s)
    feed(b, M - 30, trade(10, M - 40, "90000.00", "last_match"))
    feed(b, M + 5, trade(11, M + 5, "90005.00"))
    feed(b, M + 65, trade(12, M + 65, "90006.00"))
    s.put([candle(M + 60, 90_006.5)], "rest", M + 100)                   # the history got there first for the second minute
    for sec in range(M, M + 121):
        beat(b, sec - 0.1)
        hook(sec)
    assert [(kind, at, p["rows"]) for kind, at, p in hub.slow] == [("minutes", (M + 60) * 1000, [[M, 90005.0, 90005.0, 90005.0, 90005.0]])]
    assert s.load(M) == [[M, 90005.0, 90005.0, 90005.0, 90005.0], candle(M + 60, 90_006.5)]
    assert s.coverage(M + 121)["from_the_stream_not_yet_checked"] == 1
    s.close()
