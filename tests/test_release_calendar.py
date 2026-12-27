"""Prompt 23 section 1: the calendar after the read, from the code's own rules, on invented times. Nothing is fetched,
nothing is adopted, no protected date moves.

* A release acknowledged at 00:50 UTC on 30 December starts the feed owner at 00:50:20: it misses the 00:45 market's
  open, sees the 01:00 market from its open, and the first market whose every look-back it holds opens at 02:00 (21:00
  on 29 December in New York). The index's hour is the only blocker before then.
* The first 50 minutes of 30 December: the date policy no longer protects them, but only what a venue serves after the
  fact can be had afterwards: Coinbase minutes (REST candles, under a grant and an authorization) and, technically,
  option trades (REST history; blocked in this build: no permitted route). Kalshi's books, the index and the venues'
  receipts are live only, and the code never relabels a receipt. None of it moves a gate.
* The spot history: under the policy, the seven-day window is first whole on 6 January 00:01 UTC and the 63 days on
  4 March 00:00 UTC (tests/test_december.py reads both from the record itself); the hypothetical Coinbase-only
  exception (unadopted) would request exactly `warmup.interval(forward start)`."""
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

import pytest
from test_lookback import owner_run

from kalshi_trading import fivepm, guards
from kalshi_trading.modes import series, warmup
from kalshi_trading.strategy_a import deribit, lookback, store

Q = 900
NY = ZoneInfo("America/New_York")


def at(*a) -> int:
    return int(datetime(*a, tzinfo=timezone.utc).timestamp())


def utc(s: int) -> str:
    return datetime.fromtimestamp(s, timezone.utc).strftime("%m-%d %H:%M")


def ny(s: int) -> str:
    return datetime.fromtimestamp(s, NY).strftime("%m-%d %H:%M")


ACK = at(2026, 12, 30, 0, 50)
FEED = ACK + 20                                                                  # the feed owner's first receipt (invented)


def blockers(open_s: int, feed_from_s: int) -> list[str]:
    """The sources whose look-back a market opening at `open_s` reads from before `feed_from_s` (`lookback.needed_from_ms`)."""
    return [s for s in lookback.REQUIRED if lookback.needed_from_ms(s, open_s) < feed_from_s * 1000]


def first_covered(feed_from_s: int) -> int:
    o = -(-feed_from_s // Q) * Q                                                 # the first market seen from its open
    while blockers(o, feed_from_s):
        o += Q
    return o


# ------------------------------------------------------------------------------------------ the first market after a missed open
def test_a_release_at_00_50_misses_the_00_45_open_and_the_first_fully_covered_market_opens_at_02_00():
    seen_first = -(-FEED // Q) * Q
    assert utc(seen_first) == "12-30 01:00" and FEED > at(2026, 12, 30, 0, 45)  # the 00:45 market opened before the feed: never seen from its open
    by_open = {utc(o): blockers(o, FEED) for o in range(seen_first, at(2026, 12, 30, 2, 15), Q)}
    assert by_open == {"12-30 01:00": ["kalshi"], "12-30 01:15": ["kalshi"], "12-30 01:30": ["kalshi"], "12-30 01:45": ["kalshi"], "12-30 02:00": []}
    first = first_covered(FEED)
    assert (utc(first), ny(first)) == ("12-30 02:00", "12-29 21:00")
    # the index's hour and its boundary sample: 02:00 reads it from 00:59:54.999, 01:45 from 00:44:54.999 (before the feed)
    assert lookback.needed_from_ms("kalshi", first) == (at(2026, 12, 30, 1) - 5) * 1000 - 1
    assert lookback.needed_from_ms("kalshi", first - Q) < FEED * 1000 <= lookback.needed_from_ms("kalshi", first)
    # the same through the coverage check itself: a feed owner receiving every source each second from 00:50:20
    cov = owner_run(start=FEED, until=first, ladder_from=FEED)
    since = cov.report()["received_unbroken_from_ms"]
    assert since["kalshi"] == FEED * 1000
    for o, whole in ((first - Q, False), (first, True)):
        assert all(since[s] <= lookback.needed_from_ms(s, o) for s in lookback.REQUIRED) is whole, utc(o)
    assert not cov.check((first - Q) * 1000).ok and cov.check(first * 1000).ok
    # the lower bound of the earliest acknowledgment (the read's scheduled start, 00:40): the 01:45 market
    assert utc(first_covered(guards.READ_SCHEDULED_MS // 1000 + 20)) == "12-30 01:45"
    # and the 5 pm exclusion does not touch these markets: on 30 December it removes 21:15 to 22:00 UTC closes only
    assert [utc(c)[6:] for c in range(first + Q, at(2026, 12, 31), Q) if fivepm.market_excluded(c)] == ["21:15", "21:30", "21:45", "22:00"]


def test_eight_observed_markets_from_02_00_close_at_04_00_and_still_open_no_paper_phase_in_this_build():
    """The observe phase's eight (consecutive, clean) from the first covered market: 02:00 to 04:00 UTC on 30 December.
    They cannot open the paper phase: its gate needs the options input shown by the observe record, which this build
    never shows (the adapter is disabled), and the warm-up's seven-day window, first whole on 6 January under the policy."""
    first = first_covered(FEED)
    eighth_close = first + 8 * Q
    assert (utc(eighth_close), ny(eighth_close)) == ("12-30 04:00", "12-29 23:00")
    assert not any(fivepm.market_excluded(c) for c in range(first + Q, eighth_close + 1, Q))
    assert series.options_enabled() is False and deribit.first_grid(guards.PROTECTED_END_MS) == at(2026, 12, 31) * 1000
    assert warmup.ADOPTED is False


# ------------------------------------------------------------------------------------------ the first 50 minutes of 30 December
def test_the_first_50_minutes_are_outside_every_protected_date_but_only_venue_history_can_be_had_afterwards():
    rec = guards.PROTECTED_END_MS // 1000
    assert rec == at(2026, 12, 30)                                               # the protected window (with its buffers) ends here
    assert not guards.is_protected_ts(rec * 1000) and guards.is_protected_ts(rec * 1000 - 1)
    assert not store.protected_minute(rec) and store.protected_minute(rec - 60)  # 00:00 may be held; 29 December 23:59 never
    # Coinbase minutes: the observe authorization's candle history may begin at 00:00 (by default at the acknowledgment);
    # 23:59 the day before is refused. Fetched only under a grant of the candles (tests/test_data_rights.py).
    guards.assert_ts_allowed(rec * 1000, "the first minute of the candle history")
    with pytest.raises(guards.IsolationError):
        guards.assert_ts_allowed((rec - 60) * 1000, "the first minute of the candle history")
    # option trades: the record begins at 00:00 and its start-up read covers the 50 minutes (blocked in this build)
    assert series.options_record_start(FEED * 1000) == rec * 1000
    assert not deribit.touches_protected(rec * 1000, FEED * 1000) and deribit.touches_protected(rec * 1000 - 1, FEED * 1000)
    # the live-only inputs: a source's coverage begins at its own first receipt, and nothing else can move it earlier
    cov = owner_run(start=FEED, until=FEED + 5, ladder_from=FEED)
    assert set(cov.report()["received_unbroken_from_ms"].values()) == {FEED * 1000}


# ------------------------------------------------------------------------------------------ the spot history
def test_under_the_policy_the_63_days_begin_on_31_december_because_the_minute_before_30_december_is_never_held():
    assert warmup.NOT_NEEDED_FROM_S == at(2027, 3, 4)
    assert warmup.needed_from(at(2027, 3, 4, 0, 15)) == at(2026, 12, 30, 23, 59)  # held: 31 December is the first whole day
    assert store.protected_minute(warmup.needed_from(at(2027, 3, 3, 23, 59)))      # 29 December 23:59: a day short until 4 March
    assert (utc(at(2027, 3, 4)), ny(at(2027, 3, 4))) == ("03-04 00:00", "03-03 19:00")   # the first second on a whole history


def held_study_minutes(a: int, b: int) -> int:
    """Minutes of [a, b) in the 5 pm study's observed hours (20:00 to 22:00 UTC) on its protected New York close dates."""
    n = 0
    for day in range(a // 86_400 * 86_400, b, 86_400):
        if fivepm.market_excluded(day + 22 * 3600):                             # that day's 17:00 New York event is protected
            lo, hi = max(a, day + 20 * 3600), min(b, day + 22 * 3600)
            n += max(0, hi - lo) // 60
    return n


@pytest.mark.parametrize("label, forward_start, first, last, minutes, held, before, after", [
    ("the feed owner's start after a release at 00:50", FEED, "2026-10-27T23:59Z", "2026-12-30T00:49Z", 90_771, 33_120, 57_601, 50),
    ("the hypothetical pilot opening on 31 December", at(2026, 12, 31, 5, 30), "2026-10-28T23:59Z", "2026-12-31T05:29Z", 91_051, 33_120, 56_161, 1_770),
])
def test_the_hypothetical_exception_would_ask_exactly_these_minutes_and_cross_these_dates(label, forward_start, first, last, minutes, held, before, after):
    """UNADOPTED (`warmup.ADOPTED` is False): what one forward start would need, from `warmup.interval`. The part inside
    the protected window would be the only part held under the exception; it crosses the reserved test window (8 to 28
    December), both buffer days (7 and 29 December) and, as spot minutes only (no KXBTCD quote), the 5 pm study's
    observed hours on its protected dates of 16 to 29 December."""
    assert warmup.ADOPTED is False
    iv = warmup.interval(forward_start)
    assert (iv["first_minute"], iv["last_minute"], iv["minutes_expected"]) == (first, last, minutes), label
    h = iv["held_under_the_exception"]
    assert (h["first_minute"], h["last_minute"], h["minutes"]) == ("2026-12-07T00:00Z", "2026-12-29T23:59Z", held)
    assert h["requests_expected"] == -(-held // store.Backfill.CHUNK) == 111
    assert iv["fetched_under_the_existing_policy"]["minutes"] == before + after and minutes == held + before + after
    a, b = h["range_s"]
    assert (a, b) == (guards.PROTECTED_START_MS // 1000, guards.PROTECTED_END_MS // 1000)
    test_window = (at(2026, 12, 8), at(2026, 12, 29))                            # the frozen test's 8 to 28 December
    assert (test_window[1] - test_window[0]) // 60 == 21 * 1440 and (b - a) // 60 - 21 * 1440 == 2 * 1440   # plus the two buffer days
    assert held_study_minutes(a, b) == 14 * 120                                 # 16 to 29 December, 20:00 to 22:00 UTC
    assert iv["product"] == "BTC-USD" and iv["granularity_s"] == 60


def test_the_exception_is_refused_before_the_read_and_not_used_once_the_policy_alone_suffices():
    with pytest.raises(warmup.WarmupBlocked, match="before"):
        warmup.interval(guards.READ_SCHEDULED_MS // 1000 - 1)
    with pytest.raises(warmup.WarmupBlocked, match="not needed"):
        warmup.interval(warmup.NOT_NEEDED_FROM_S)
    last = warmup.interval(warmup.NOT_NEEDED_FROM_S - 1)["held_under_the_exception"]     # the day before: one minute short
    assert (last["first_minute"], last["last_minute"], last["minutes"]) == ("2026-12-29T23:59Z", "2026-12-29T23:59Z", 1)
