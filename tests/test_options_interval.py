"""The options input's interval at the three grid times around the earliest record (Prompt 23, item 1): 30 December
23:55, 31 December 00:00 and 00:05 UTC (18:55, 19:00 and 19:05 New York), to the millisecond, from the frozen
definition and the requests the DISABLED adapter would make.

The frozen fit at grid time g reads the usable screen trades stamped in (g - w, g - 60 s], w = 90 minutes, then 6 and
24 hours while fewer than eight are kept (e018/options.py, `Book.fit`: `searchsorted(..., side="right")` at both ends).
The widest window is 23 h 59 min, open at g - 24 h and closed at g - 60 s; "24 hours ending 60 s before g" is not the
frozen rule. The choice of expiries (`Book.listed`) reads further: any usable screen trade at or before g - 60 s.
tests/test_options_interval_private.py runs the frozen fit itself on these boundaries.

Every trade is made up; nothing is opened (conftest forbids every socket); the adapter stays disabled (the rig drives
its parts, as in tests/test_deribit.py)."""
import itertools
from datetime import datetime, timezone

from test_december import ACK, IN_DOUBT, LISTED, REC, options_days
from test_deribit import MIN, Rig, Venue, trade

from kalshi_trading import guards
from kalshi_trading.strategy_a import deribit


def ms(*a) -> int:
    return int(datetime(*a, tzinfo=timezone.utc).timestamp() * 1000)


def iso(t: int) -> str:
    return datetime.fromtimestamp(t / 1000, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


DAY = 86_400_000
G2355, G0000, G0005 = ms(2026, 12, 30, 23, 55), ms(2026, 12, 31), ms(2026, 12, 31, 0, 5)
START = (ACK + 20) * 1000                       # the feed owner at the earliest made-up release (00:50:20 on 30 December)


def test_the_window_at_each_grid_time_is_open_at_g_minus_24_h_and_closed_at_g_minus_60_s_to_the_millisecond():
    assert (deribit.GRID_MS, deribit.MARGIN_MS, deribit.WINDOWS_MIN) == (300_000, 60_000, (90, 360, 1440))
    for g in (G2355, G0000, G0005):
        lb = deribit.lookback(g // 1000)
        assert (lb["grid_ms"], lb["first_ms"], lb["last_ms"]) == (g, g - DAY + 1, g - 60_000)
        assert lb["last_ms"] - lb["first_ms"] + 1 == (23 * 60 + 59) * 60_000          # 23 h 59 min of stamps, not 24 h
        edge = [g - DAY - 60_000, g - DAY - 1, g - DAY, g - DAY + 1, g - 60_001, g - 60_000, g - 59_999, g]
        got = [t["timestamp"] for t in deribit.available([{"timestamp": s} for s in edge], g)]
        assert got == [g - DAY + 1, g - 60_001, g - 60_000]
    lb = deribit.lookback(G0000 // 1000)
    assert (iso(lb["first_ms"]), iso(lb["last_ms"])) == ("2026-12-30T00:00:00.001Z", "2026-12-30T23:59:00.000Z")
    assert not deribit.touches_protected(lb["first_ms"], lb["last_ms"])
    # "24 hours ending 60 s before g" would begin on 29 December at 23:59, inside the exclusion: it is not the frozen
    # rule, and no request may touch it. Under it the first grid time from 30 December 00:00 would be 00:05, not 00:00.
    assert deribit.touches_protected(G0000 - DAY - 60_000, G0000 - 60_000)
    assert -(-(REC + DAY + 60_000 - 1) // deribit.GRID_MS) * deribit.GRID_MS == G0005
    # the preceding grid time, 23:55, reads from 29 December 23:55:00.001: only a record begun inside the exclusion serves it
    lb = deribit.lookback(G2355 // 1000)
    assert iso(lb["first_ms"]) == "2026-12-29T23:55:00.001Z" and deribit.touches_protected(lb["first_ms"], lb["last_ms"])
    assert deribit.first_grid(G2355 - DAY + 1) == G2355 and guards.is_protected_ts(G2355 - DAY + 1)
    assert deribit.first_grid(REC) == G0000 == deribit.first_grid(REC + 1) and deribit.first_grid(REC + 2) == G0005
    # the grid read for g asks to g - 60 s, 30 s before g: the history has had 30 s to publish the last stamp it needs
    assert deribit.POLL_LEAD_MS == 30_000 and deribit.SETTLE_MS == 30_000 and deribit.MARGIN_MS - deribit.POLL_LEAD_MS == 30_000


def test_from_the_earliest_record_nothing_is_asked_in_the_exclusion_23_55_is_never_served_and_midnight_and_00_05_are():
    r, v, bad = options_days(LISTED, start_ms=START, until_ms=G0005 + 5 * MIN)
    assert bad == []
    assert min(a for a, _ in v.asked) == REC == guards.PROTECTED_END_MS          # 30 December 00:00:00.000, the first permitted millisecond
    assert not any(deribit.touches_protected(a, b) for a, b in v.asked)
    h = r.feed.health(G2355)
    assert not h.ok and f"the first grid time it serves is {G0000}" in h.reason
    assert not r.feed.health(G0000 - 1).ok                                       # 23:59:59.999 reads the value at 23:55
    assert r.feed.health(G0000).ok and r.feed.health(G0005).ok
    ends, starts = {b for _, b in v.asked}, {a for a, _ in v.asked}
    assert {G0000 - 60_000, G0005 - 60_000} <= ends                               # each grid read ends at its g - 60 s ...
    assert G0000 - 60_000 + 1 in starts                                           # ... and the next begins a millisecond later
    assert all(not guards.is_protected_ts(t) for rows, _ in r.handed() for t in rows)


def test_pagination_and_overlap_at_the_record_s_start_split_inside_it_and_hand_each_trade_once():
    n = itertools.count(1)
    rows = [trade(REC, next(n), exp="08JAN27") for _ in range(3)]                 # three at 00:00:00.000 itself: permitted
    rows += [trade(t, next(n), exp="08JAN27") for t in range(REC + 1, START - 31_000, 1_000)]   # one a second: pages split
    v = Venue(rows, listed=dict(LISTED))
    r = Rig(v, start=REC)
    r.subscribed(1, START - 2_000)
    tail = [t for t in rows if START - 60_000 <= t["timestamp"] <= START - 31_000]
    r.stream(1, tail, START - 1_000)                                              # the stream brings the load's last half-minute too
    assert r.cycle(START)["purpose"] == "instruments"
    got = r.cycle(START + 2_000)
    assert got["purpose"] == "start-up" and r.feed.warmup["splits"] >= 2
    assert all(a >= REC for a, _ in v.asked) and not any(deribit.touches_protected(a, b) for a, b in v.asked)
    handed = sorted(t for stamps, _ in r.handed() for t in stamps)
    assert handed == sorted(t["timestamp"] for t in rows)                         # every trade once, whichever route brought it first
    assert r.feed.warmup["requests"] <= deribit.MAX_REQUESTS


def test_a_millisecond_holding_more_than_a_page_fails_the_load_and_nothing_is_served_on_less():
    rows = [trade(REC + 1, k, exp="08JAN27") for k in range(1, deribit.PAGE + 2)]
    v = Venue(rows, listed=dict(LISTED))
    r = Rig(v, start=REC)
    r.subscribed(1, START - 2_000)
    r.cycle(START)
    r.cycle(START + 2_000)
    assert not r.feed.bootstrapped and r.handed() == []
    h = r.feed.health(G0000)
    assert not h.ok and "start-up load from the history is not complete" in h.reason
    assert not any(deribit.touches_protected(a, b) for a, b in v.asked)


def test_a_trade_stamped_at_23_59_00_000_published_late_blocks_midnight_and_one_a_millisecond_later_is_00_05_s():
    r, v, _ = options_days(LISTED, start_ms=START, until_ms=G2355)               # started; no grid time served yet
    assert r.cycle(G0000 - 30_000)["asked"][-1][1] == G0000 - 60_000              # midnight's read: every trade to 23:59:00.000
    r.handed()
    at, after = trade(G0000 - 60_000, 9101, exp="08JAN27"), trade(G0000 - 59_999, 9102, exp="08JAN27")
    r.stream(1, [at, after], G0000 - 10_000)              # 50 s after its stamp, after the window to 23:59:00.000 was confirmed
    h = r.feed.health(G0000)
    assert not h.ok and "already confirmed" in h.reason                           # midnight is blocked, never decided on less
    v.add(at, after)
    got = r.cycle(G0000)                                                          # its stamp has settled: read again at once
    assert [G0000 - 60_000, G0000 - 60_000] in got["asked"]
    (stamps, received_s), = r.handed()
    assert stamps == (at["timestamp"],) and received_s > G0000 // 1000           # reaches only the seconds after its receipt
    assert r.feed.record.counts["screen trades added after their window was confirmed (late)"] == 1
    assert r.feed.health(G0000 + 1_000).ok
    r.cycle(G0005 - 30_000)                                                       # 23:59:00.001 belongs to 00:05's window
    assert [s for stamps, _ in r.handed() for s in stamps] == [after["timestamp"]]
    assert r.feed.record.counts["screen trades added after their window was confirmed (late)"] == 1   # not late: never confirmed without it


def test_recovery_and_a_late_block_stamped_in_the_exclusion_ask_nothing_before_the_record_s_start():
    r, v, bad = options_days(LISTED, start_ms=START, until_ms=G0005)
    assert bad == []
    block = trade(ms(2026, 12, 29, 20), 9201, exp="08JAN27", block_trade_id="BLOCK_9201", block_delayed=True)   # made up
    screen = trade(G0005 - 20_000, 9202, exp="08JAN27")
    v.add(screen)
    r.stream(1, [screen, block], G0005 + 20_000)          # the stream brings a delayed block with its original, protected stamp
    assert r.feed.counts["stream batches refused for a protected stamp"] == 1   # nothing of the batch is kept
    assert not r.feed.health(G0005 + 20_100).ok
    r.feed.on_connection("closed", 1, None, (G0005 + 25_000) * 1_000_000)         # and the connection is lost
    r.subscribed(2, G0005 + 40_000)
    assert r.feed.counts["reconnections"] == 1
    assert [g[:2] for g in r.feed.gaps] == [[G0005 - 40_000, G0005 + 20_000], [G0005 - 35_000, G0005 + 40_050]]   # the doubt; the loss, to the new subscription
    for t in range(G0005 + 60_000, G0005 + 4 * MIN, 30_000):                      # the poller recovers what may have been missed
        r.cycle(t)
    assert r.feed.health(G0005 + 4 * MIN).ok
    assert all(a >= REC for a, _ in v.asked) and not any(deribit.touches_protected(a, b) for a, b in v.asked)
    assert all(lo >= REC for lo, _hi, _n in r.feed.gaps)
    handed = [s for stamps, _ in r.handed() for s in stamps]
    assert screen["timestamp"] in handed and block["timestamp"] not in handed


def test_an_expiry_in_doubt_at_the_boundary_is_never_read_back_and_blocks_every_grid_time():
    """15JAN27 (made up) was created inside the exclusion and has no trade since: the read-back would have to begin
    before 30 December 00:00, so none is asked; the input is blocked at 00:00, 00:05 and after, and no request was
    made for it (a request whose answer would be filtered later is still a request)."""
    r, v, bad = options_days(IN_DOUBT, start_ms=START, until_ms=G0005 + 5 * MIN)
    assert bad[:3] == [G0000, G0005, G0005 + 5 * MIN]
    assert r.feed.counts["read-backs"] == 0 and "nothing before it can be read" in r.feed.health(G0000).reason
    assert all(a >= REC for a, _ in v.asked)
