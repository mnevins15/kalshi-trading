"""4 January 2027, walked through on INVENTED data only (Prompt 16, item 3): when the pilot's gate could first be met
that day under the build as shipped (the owner's date policy) and under the Coinbase-only warm-up exception, which is
adopted here in tests only, and what decides it.

Nothing here is a measurement or an observation. Every candle, option trade, listing, paper market, report and time
is made up, and nothing is fetched (conftest forbids every socket). The build ships `warmup.ADOPTED = False`; the tests
that use the exception set it for themselves (the `adopted` fixture of tests/test_warmup.py), and the first test shows
what the build as shipped leaves in force. The options adapter is the disabled one (`deribit.ENABLED` is False), on the
fake rig of tests/test_deribit.py. The gate is read through its own functions (`pilot_live.shadow_evidence`,
`excluded_since_the_eight`, `intervening_since_the_eight`, `_refuse_late_arm`, `lookback`) on made-up shadow records
(tests/test_pilot_live.py). The walkthrough's table: docs/WARMUP_EXCEPTION.md, "4 January 2027, on invented data"."""
import functools
import itertools
import os
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

import pytest
from test_deribit import MIN, Rig, Venue, trade
from test_pilot_live import clean, shadow_record
from test_warmup import F, World, adopted, at, demo, flat, online  # noqa: F401 - adopted and online are fixtures

from kalshi_trading import fivepm, guards
from kalshi_trading import ledger as L
from kalshi_trading.engine import Health
from kalshi_trading.modes import backfill, pilot, pilot_live, series, warmup
from kalshi_trading.strategy_a import deribit, lookback, sources, store

Q = 900
COMPARED_S = 130                      # as tests/test_fivepm.py: a paper market's result 60 s after its close, its candles 130 s
FIRST_S = at(2027, 1, 4, 15, 15)      # the first market the feed owner, started at F (15:00:20), sees from its open
REC = deribit.lookback(FIRST_S)["first_ms"]          # the options record's start: 3 January 15:15:00.001
UNTIL = at(2027, 1, 4, 19) * 1000
hm = lambda s: datetime.fromtimestamp(s, timezone.utc).strftime("%m-%d %H:%M")  # noqa: E731
NEW_YORK = ZoneInfo("America/New_York")
ny = lambda s: datetime.fromtimestamp(s, NEW_YORK).strftime("%m-%d %H:%M")  # noqa: E731
name = lambda e: f"BTC-{e}-90000-C"  # noqa: E731
LISTED = {name("05JAN27"): at(2027, 1, 1, 8) * 1000, name("29JAN27"): at(2026, 10, 30, 8) * 1000}   # both trade in the record


def expiry(e: str) -> int:
    return int(sources.deribit_trade_row({"instrument_name": name(e), "timestamp": 0})[7])


def block(stamp_s):
    """A Block RFQ trade published late: its original stamp, another instrument's sequence number."""
    return trade(stamp_s * 1000, 7000, seq=3, strike=100000, exp="05JAN27", block_trade_id="BT-1", block_delayed=True)


IN_DOUBT = {**LISTED, name("08JAN27"): at(2026, 12, 4, 8) * 1000}                                  # made on 4 December


# ------------------------------------------------------------------------------------------ the options input that day
def options_day(listed, *, extra=(), late=None, until=UNTIL):
    """The disabled adapter on its rig, started with the feed owner at F and polled as its poller would be: once just
    after the start-up load (a read-back, where one is planned), then 30 s before each grid time. Two expiries trade
    every 20 minutes through the record. `late` is one (trade, published_ms) the stream brings late. Returns the rig,
    the venue and the grid times (ms) at which the input was unhealthy."""
    n = itertools.count(1)
    rows = [trade(t, next(n), exp="05JAN27") for t in range(REC, until + 1, 20 * MIN)]
    rows += [trade(t, next(n), exp="29JAN27") for t in range(REC + 7 * MIN, until + 1, 20 * MIN)]
    v = Venue(rows + list(extra), listed=dict(listed))
    r = Rig(v, start=REC)
    r.start(F * 1000)
    r.cycle(F * 1000 + 10_000)
    bad, g = [], deribit.first_grid(REC)
    while g <= until:
        if late is not None and g - deribit.POLL_LEAD_MS <= late[1] < g + deribit.GRID_MS - deribit.POLL_LEAD_MS:
            r.stream(1, [late[0]], late[1])
            late = None
        r.cycle(g - deribit.POLL_LEAD_MS)
        if not r.feed.health(g).ok:
            bad.append(g)
        g += deribit.GRID_MS
    return r, v, bad


def never_in_the_window(r, v):
    assert not any(deribit.touches_protected(a, b) for a, b in v.asked)                       # no request touched 7-29 December
    assert all(not guards.is_protected_ts(t) for rows, _ in r.handed() for t in rows)         # and nothing stamped in it was handed on


def test_the_options_record_starts_24_hours_before_the_first_decision_and_a_usable_permitted_trade_settles_an_older_expiry():
    """(ii) 15JAN27, made on 18 December (inside the window), has a usable screen trade on 31 December 10:14:05. Its
    read-back runs from the record's start backwards an hour at a time and stops at the first window holding it, long
    before 30 December: the input is ready at the first grid time served, 15:15."""
    assert (deribit.ENABLED, hm(REC // 1000), hm(deribit.first_grid(REC) // 1000)) == (False, "01-03 15:15", "01-04 15:15")
    r, v, bad = options_day({**LISTED, name("15JAN27"): at(2026, 12, 18, 8) * 1000}, extra=[trade(at(2026, 12, 31, 10, 14, 5) * 1000, 9002, exp="15JAN27")])
    assert bad == []
    w = r.feed.warmup
    assert w["by purpose"] == {"instruments": 1, "start-up": 24, "read-back": 78, "read": 1} and w["requests"] == 104 <= deribit.MAX_REQUESTS
    assert min(a for a, _b in v.asked) == at(2026, 12, 31, 9, 15) * 1000 + 1       # the window that held it; nothing older was asked
    assert r.feed.before == {expiry("15JAN27"): at(2026, 12, 31, 10, 14, 5) * 1000}
    never_in_the_window(r, v)


def test_an_older_expiry_whose_read_back_the_window_cuts_blocks_until_it_trades_and_no_request_reaches_into_the_window():
    """(i) 08JAN27, made on 4 December, has no usable screen trade from 30 December to the record's start. Whether the
    frozen code would list it depends on trades inside the protected window, which are never read: the read-back stops
    at 30 December 00:00 and the input stays blocked. A fresh usable trade at 16:52:30 settles it from the 16:55 grid
    time. 18:29:00 is the latest stamp that makes the 18:30 grid time; one second later makes 18:35. With no trade at
    all it stays in doubt while it can be one of the two expiries the rule reads: here through 8 January 07:00."""
    in_doubt = IN_DOUBT
    r, v, bad = options_day(in_doubt, extra=[trade(at(2027, 1, 4, 16, 52, 30) * 1000, 9001, exp="08JAN27")])
    assert hm(bad[0] // 1000) == "01-04 15:15" and hm(bad[-1] // 1000) == "01-04 16:50" and len(bad) == 20
    why = r.feed.health(bad[0]).reason
    assert f"expiry {expiry('08JAN27')}" in why and "before the end of the protected window" in why
    assert r.feed.warmup["by purpose"]["read-back"] == 112 and r.feed.warmup["requests"] <= deribit.MAX_REQUESTS
    assert min(a for a, _b in v.asked) == guards.PROTECTED_END_MS                 # the read-back's last window begins 30 December 00:00
    assert deribit.read_back_span(at(2026, 12, 4, 8) * 1000, REC) == ((guards.PROTECTED_END_MS, REC - 1), True)
    never_in_the_window(r, v)
    for stamp, ready in ((at(2027, 1, 4, 18, 29), "18:30"), (at(2027, 1, 4, 18, 29, 1), "18:35")):
        _r, _v, bad = options_day(in_doubt, extra=[trade(stamp * 1000, 9001, exp="08JAN27")])
        assert hm(bad[-1] // 1000 + 300) == f"01-04 {ready}", stamp
    held = [trade(REC + 10, 1, exp="05JAN27"), trade(REC + 20, 2, exp="29JAN27")]
    made = {expiry("08JAN27"): at(2026, 12, 4, 8) * 1000, expiry("05JAN27"): at(2027, 1, 1, 8) * 1000, expiry("29JAN27"): at(2026, 10, 30, 8) * 1000}
    assert deribit.expiry_gap(at(2027, 1, 8, 7) * 1000, made, held, REC) == [expiry("08JAN27")]
    assert deribit.expiry_gap(at(2027, 1, 8, 7, 5) * 1000, made, held, REC) == []


@pytest.mark.parametrize("stamp, published, unhealthy, counted", [
    (at(2027, 1, 4, 13), at(2027, 1, 4, 16, 20), [], "block trades published late (stream)"),
    (at(2027, 1, 3, 15), at(2027, 1, 4, 16, 20), [], "block trades published late (stream)"),            # stamped before the record
    (at(2026, 12, 29, 23), at(2027, 1, 4, 16, 20), ["16:20"], "stream batches refused for a protected stamp"),
], ids=["stamped-in-the-record", "stamped-before-the-record", "stamped-inside-the-window"])
def test_a_delayed_block_changes_nothing_unless_its_stamp_is_inside_the_window_and_then_one_grid_time_is_lost(stamp, published, unhealthy, counted):
    """(iii) A Block RFQ trade published late keeps its original stamp and trade_seq (another instrument's sequence
    here). The frozen screen leaves blocks out: counted, never a fault. A late block stamped inside the protected window
    is refused with its whole stream batch, as every protected stamp is, and the last minute the stream covered is in
    doubt until the history is read again: one grid time, 16:20, is unhealthy, and 16:25 is healthy again."""
    r, v, bad = options_day(LISTED, late=(block(stamp), published * 1000))
    assert [hm(g // 1000)[6:] for g in bad] == unhealthy
    counts = {**r.feed.counts, **r.feed.record.counts}
    assert counts[counted] == 1 and r.feed.warmup["requests"] == 26
    never_in_the_window(r, v)


# ------------------------------------------------------------------------------------------ the gate's own timeline
class FeedOwner:
    """The feed owner's sources as `lookback.InputCoverage` reads them: the hub's `last`, `latch` and `gaps`, and the
    hourly ladder feed's `heard_ns` and `breaks`. Every source is heard at every tick from `start_ms`; `breaks` are
    (source, ms) ends of a connection, `gaps` the ms of breaks in Kalshi's numbering. Invented."""

    def __init__(self, start_ms: int, breaks=(), gaps=()):
        self.start_ms, self.breaks, self.due = start_ms, list(breaks), sorted(gaps)
        self.last, self.gaps, self.latch, self.heard_ns = {}, [], self, None

    def latest(self, source: str, before_ms: int):
        hits = [ms for src, ms in self.breaks if src == source and ms < before_ms]
        return max(hits) if hits else None

    def at(self, now_ms: int) -> None:
        if now_ms >= self.start_ms:
            for name in ("kalshi_index", "coinbase", "kraken", "bitstamp"):
                self.last[name] = now_ms
            self.heard_ns = now_ms * 1_000_000
        while self.due and self.due[0] <= now_ms:
            self.gaps.append({"recv_ms": self.due.pop(0)})


class _Ladder:
    def __init__(self, owner):
        self.owner, self.breaks = owner, 0

    @property
    def heard_ns(self):
        return self.owner.heard_ns


LAST_DECISION = 897                   # the rule's last second of a market (its paper order arrives at 898)


@functools.lru_cache(maxsize=None)
def judged(start_ms: int, first_open_s: int, last_open_s: int, breaks=(), gaps=()) -> dict:
    """Each market's `inputs` as the shadow run records them, through the run's own parts: a `series.Watch` per market
    and one `lookback.InputCoverage` for the run (the frozen look-backs, `lookback.REQUIRED`), ticked every second from
    the feed owner's start. Every second of a market from its open through 897 is eligible (the frozen rule decides
    while the index's hour is incomplete, on its own fallback) and the feed healthy: only the look-backs differ."""
    owner = FeedOwner(start_ms, breaks, gaps)
    cov = lookback.InputCoverage(owner, ladder=_Ladder(owner))
    watches = {}
    for t in range(start_ms // 1000, last_open_s + Q):
        now = start_ms if t == start_ms // 1000 else t * 1000 + 999
        owner.at(now)
        short = cov.short(now)
        q = t - t % Q
        if q < first_open_s or fivepm.market_excluded(q + Q):          # an excluded market is never a paper market
            continue
        w = watches.setdefault(q, series.Watch({"ticker": f"KXBTC15M-{q}", "open_ts": q * 1000, "close_ts": (q + Q) * 1000}))
        w.on_second({"eligible": t - q <= LAST_DECISION, "seen_from_open": True}, Health(True), None, short, t)
    return {q: w.report() for q, w in watches.items()}


def reports(first_open_s: int, last_open_s: int, *, unclean=(), start_ms: int = F * 1000, breaks=(), gaps=()) -> list:
    """The paper markets of the day as the shadow run would report them: one each quarter-hour from `first_open_s`,
    none for a market the 5 pm policy excludes (never run), a fault for those opening in `unclean` (seconds on an
    unhealthy input), and each market's look-backs as the run judged them from the feed owner's start (`judged`)."""
    out = []
    for i, (q, inputs) in enumerate(sorted(judged(start_ms, first_open_s, last_open_s, tuple(breaks), tuple(gaps)).items())):
        if q in unclean:
            inputs = {**inputs, "seconds_the_feed_was_unhealthy": 300}
        out.append(clean(i, q + Q, inputs=dict(inputs)))
    return out


def earliest_pilot(tmp_path, rows, *, first_s, last_s):
    """The opening (s) of the first pilot market the gate allows, trying each quarter-hour from `first_s`: the gate read
    when the eighth's checks are done (its close + 130 s), on what was reported by then; the pilot market not excluded,
    nothing excluded since the eight, at most one quarter-hour between, armed while not yet open."""
    for p in range(first_s, last_s + 1, Q):
        done = [m for m in rows if m["close_ts"] // 1000 <= p - Q][-10:]
        if len(done) < 8:
            continue
        state = str(tmp_path / f"p{p}")
        shadow_record(state, done)
        checked, close_ms = p - Q + COMPARED_S, (p + Q) * 1000
        ev = pilot_live.shadow_evidence(state, checked)
        if (ev["healthy"] and not fivepm.market_excluded(p + Q) and not pilot_live.excluded_since_the_eight(ev, close_ms)
                and not pilot_live.intervening_since_the_eight(ev, close_ms)):
            pilot_live._refuse_late_arm({"end_ts": close_ms}, checked * 1000)          # 12 min 50 s before its open: in time
            shadow_record(state, done, not_fetched=(done[-1]["ticker"],))              # a second earlier: the eighth's candles not yet answered
            assert not pilot_live.shadow_evidence(state, checked - 1)["healthy"]
            assert lookback.evaluator_blockers(p, p + Q - 1, {s: F * 1000 for s in lookback.REQUIRED}) == []   # its own look-backs, from F
            return p
    return None


def unclean_markets(bad_grids_ms) -> set:
    return {g // 1000 // Q * Q for g in bad_grids_ms}


def test_a_paper_market_counts_toward_the_eight_only_with_every_look_back_from_its_first_eligible_decision_through_its_last():
    """Adopted (owner, Prompt 17): the stricter qualification. The frozen rule still decides the markets opening from
    15:15 (its own fallback to the spot candles' means while the index's hour is incomplete), so their paper records,
    orders and frozen ledgers are what they were; they stay diagnostic. A market counts toward the eight only if every
    decision second from its first eligible one through its last had every look-back received unbroken: the index's
    hour and its 5.001 s boundary sample, the ladder's preceding minute, 30 s of each venue's flow. With the feed owner
    from 15:00:20 UTC (10:00:20 New York) the index is covered from 16:00:26: the market opening 16:00 lacks it for its
    first 26 seconds, and the first market counted opens 16:15 UTC (11:15 New York)."""
    assert lookback.first_coverable("kalshi", F) == F + 3606 and ny(F) == "01-04 10:00"
    inputs = judged(F * 1000, FIRST_S, at(2027, 1, 4, 17), (), ())
    first = inputs[FIRST_S]
    assert first["eligible_seconds"] == LAST_DECISION + 1                     # decided, as before: a diagnostic record
    lb = first["look_backs"]
    assert (lb["decision_seconds"], lb["with_every_look_back_received"], lb["first_short"]["second"]) == (898, 0, FIRST_S)
    assert lb["first_short"]["why"].startswith("kalshi: received unbroken from")
    sixteen = inputs[at(2027, 1, 4, 16)]["look_backs"]
    assert (sixteen["with_every_look_back_received"], sixteen["first_short"]["second"]) == (898 - 26, at(2027, 1, 4, 16))
    assert inputs[at(2027, 1, 4, 16, 15)]["look_backs"]["with_every_look_back_received"] == 898
    faults = {hm(q)[6:]: pilot_live._market_faults(clean(0, q + Q, inputs=dict(i))) for q, i in inputs.items()}
    assert [k for k, v in faults.items() if not v] == ["16:15", "16:30", "16:45", "17:00"]
    assert "26 of its 898 decision second(s) from its first eligible decision" in faults["16:00"][0]
    # no evidence, no count: a record whose look-backs were never judged does not count, and one whole one does
    bare = {k: v for k, v in inputs[at(2027, 1, 4, 16, 15)].items() if k != "look_backs"}
    assert pilot_live._market_faults(clean(0, at(2027, 1, 4, 16, 30), inputs=bare))[0].startswith("its look-backs were not judged")


EARLY = ["15:15", "15:30", "15:45", "16:00"]
TIMELINE = {    # the feed owner's start, its breaks; the paper markets before the pilot that do not count; the pilot, UTC and New York
    "a positive case, every look-back covered from the feed owner's start at 15:00:20":
        (F * 1000, (), (), EARLY, ("01-04 18:30", "01-04 13:30")),
    "the boundary sample received in time: the feed owner from 15:14:54.999":
        (at(2027, 1, 4, 15, 14, 54) * 1000 + 999, (), (), EARLY, ("01-04 18:30", "01-04 13:30")),
    "one millisecond late: the feed owner from 15:14:55.000":
        (at(2027, 1, 4, 15, 14, 55) * 1000, (), (), EARLY + ["16:15"], ("01-04 18:45", "01-04 13:45")),
    "a gap: Kalshi's numbering broken at 17:05:00":
        (F * 1000, (), (at(2027, 1, 4, 17, 5) * 1000,), EARLY + ["17:00", "17:15", "17:30", "17:45", "18:00"], ("01-04 20:30", "01-04 15:30")),
    "a gap: Kraken's connection ends at 17:05:00":
        (F * 1000, (("kraken", at(2027, 1, 4, 17, 5) * 1000),), (), EARLY + ["17:00"], ("01-04 19:30", "01-04 14:30")),
    "the 5 pm exclusion: the feed owner from 19:00:20":
        (at(2027, 1, 4, 19, 0, 20) * 1000, (), (), ["19:15", "19:30", "19:45", "20:00"], ("01-05 00:15", "01-04 19:15")),
}


@pytest.mark.parametrize("case", list(TIMELINE))
def test_the_first_pilot_on_4_january_under_the_stricter_qualification(tmp_path, case):
    """Invented, every other input healthy and every market otherwise clean. In New York (EST, UTC-5) 4 January is a
    close date of the 5 pm block: the markets closing 21:15, 21:30, 21:45 and 22:00 UTC (16:15 to 17:00 New York) are
    never paper markets, the run of eight starts again with the market opening 22:00 UTC, and its pilot opens 00:15
    UTC on 5 January (19:15 New York on 4 January). A 1 ms miss of the index's boundary sample moves the first market
    counted, and with it the pilot, by a quarter-hour. A break in Kalshi's numbering costs the hour of index it reads; a
    venue's end costs 30 s of its flow, and still the whole market it falls in."""
    start_ms, breaks, gaps, not_counted, (utc, new_york) = TIMELINE[case]
    first_s = start_ms // 1000 - start_ms // 1000 % Q + Q                 # the first market the feed owner sees from its open
    last = at(2027, 1, 5, 1)
    rows = reports(first_s, last, start_ms=start_ms, breaks=breaks, gaps=gaps)
    p = earliest_pilot(tmp_path, rows, first_s=first_s, last_s=last)
    assert (hm(p), ny(p)) == (utc, new_york)
    before = [m for m in rows if m["open_ts"] // 1000 < p]
    assert [hm(m["open_ts"] // 1000)[6:] for m in before if pilot_live._market_faults(m)] == not_counted
    assert all("decision second(s) from its first eligible decision" in pilot_live._market_faults(m)[0] for m in before if pilot_live._market_faults(m))
    assert not fivepm.market_excluded(p + Q) and not any(fivepm.market_excluded(m["close_ts"] // 1000) for m in rows)


SCENARIOS = {    # each: the options rig's day; then the earliest pilot opening under the stricter qualification
    "(ii) a usable permitted trade on 31 December": (
        dict(listed={**LISTED, name("15JAN27"): at(2026, 12, 18, 8) * 1000}, extra=[trade(at(2026, 12, 31, 10, 14, 5) * 1000, 9002, exp="15JAN27")]), "18:30"),
    "(iii) a delayed block stamped in the record": (dict(listed=LISTED, late=(block(at(2027, 1, 4, 13)), at(2027, 1, 4, 16, 20) * 1000)), "18:30"),
    "(iii) a delayed block stamped before the record": (dict(listed=LISTED, late=(block(at(2027, 1, 3, 15)), at(2027, 1, 4, 16, 20) * 1000)), "18:30"),
    "(iii) a delayed block stamped inside the window": (dict(listed=LISTED, late=(block(at(2026, 12, 29, 23)), at(2027, 1, 4, 16, 20) * 1000)), "18:45"),
    "(i) a cut read-back, its expiry trading at 16:52:30": (dict(listed=IN_DOUBT, extra=[trade(at(2027, 1, 4, 16, 52, 30) * 1000, 9001, exp="08JAN27")]), "19:15"),
    "(i) its expiry trading at 18:29:00": (dict(listed=IN_DOUBT, extra=[trade(at(2027, 1, 4, 18, 29) * 1000, 9001, exp="08JAN27")]), "20:45"),
    "(i) its expiry trading at 18:29:01": (dict(listed=IN_DOUBT, extra=[trade(at(2027, 1, 4, 18, 29, 1) * 1000, 9001, exp="08JAN27")]), "00:15 +1"),
}


@pytest.mark.parametrize("scenario", list(SCENARIOS))
def test_the_earliest_pilot_opening_on_4_january_in_each_scenario(tmp_path, scenario):
    """Invented: every other input healthy all day, every paper market otherwise clean, results and candle comparisons
    on time (60 and 130 s), the feed owner from 15:00:20. The options input's unhealthy grid times are the rig's own,
    run to 01:00 on 5 January; a paper market is unclean when one of its grid times is. The 5 pm policy removes the
    markets closing 21:15 to 22:00: after them the run of eight starts again with the market opening 22:00, and its
    pilot opens at 00:15 on 5 January."""
    kw, expected = SCENARIOS[scenario]
    last = at(2027, 1, 5, 1)
    _r, _v, bad = options_day(kw["listed"], extra=kw.get("extra", ()), late=kw.get("late"), until=last * 1000)
    rows = reports(FIRST_S, last, unclean=unclean_markets(bad))
    p = earliest_pilot(tmp_path, rows, first_s=FIRST_S, last_s=last)
    got = hm(p)[6:] if hm(p).startswith("01-04") else hm(p)[6:] + " +1"
    assert got == expected, scenario


def test_the_5_pm_gap_ends_4_january_s_last_chance_at_20_45_and_the_next_opening_is_00_15():
    """The markets closing 21:15, 21:30, 21:45 and 22:00 UTC are excluded on 4 January (a New York close date of the
    block): a pilot opening 21:00 or later that evening is refused, and none of the four is ever a paper market."""
    excluded = [hm(c)[6:] for c in range(at(2027, 1, 4, 20), at(2027, 1, 5, 1), Q) if fivepm.market_excluded(c)]
    assert excluded == ["21:15", "21:30", "21:45", "22:00"]
    assert not fivepm.market_excluded(at(2027, 1, 4, 21)) and not fivepm.market_excluded(at(2027, 1, 5, 0, 30))


# ------------------------------------------------------------------------------------------ the spot history that day
def test_the_build_as_shipped_closes_4_january_by_the_calendar_and_4_march_00_15_is_its_first_pilot_opening(tmp_path):
    """The owner's policy: no minute of 7 to 29 December is ever held. On 4 January the frozen clock's seven-day mean
    has no value (its window reaches 28 and 29 December) and the 63-day history the gate asks for is incomplete. The
    seven days are whole from 6 January 00:01:00 (the window then begins 30 December 00:01, with 00:00 before it); the
    63 days and their preceding minute from a start on 4 March 00:00:00. With the 5 pm gap of 3 March, the first pilot
    the gate allows under the build as shipped opens at 00:15 on 4 March (eight markets 22:00 to 00:00, checks 00:02:10)."""
    assert warmup.ADOPTED is False
    w = World(tmp_path / "jan")
    w.policy_parts()
    ev = backfill.history_evidence(w.state, F)
    assert "first unbroken on 2027-03-04" in ev["blockers"][0]
    c = L.Ledger(os.path.join(w.state, "control.db"), readonly=True)
    try:
        gate = pilot.gates(c, str(tmp_path / "artifacts"), account_reconciled=True, **pilot_live.evidence(w.state, F)["gate_kw"])
    finally:
        c.close()
    assert any(b.startswith("spot history: ") and "2027-03-04" in b for b in gate)
    st = store.MinuteStore(str(tmp_path / "policy.db"))
    try:
        st.put(flat(at(2026, 12, 30), at(2027, 3, 4, 0, 3)), "rest", at(2027, 3, 4, 0, 4))      # every minute the policy allows, made up
        assert not st.coverage(F)["seven_day_window_whole"]
        assert not st.coverage(at(2027, 1, 6, 0, 0, 59))["seven_day_window_whole"] and st.coverage(at(2027, 1, 6, 0, 1))["seven_day_window_whole"]
        h = st.history(at(2027, 3, 3, 23, 59, 59))
        assert not h["complete"] and h["the_minute_before_the_first_day"] == "inside the protected window"
        h = st.history(at(2027, 3, 4))
        assert h["complete"] and h["first_day"] == "2026-12-31" and h["days_inside_the_protected_window"] == 0
    finally:
        st.close()
    with pytest.raises(warmup.WarmupBlocked, match="not needed"):
        warmup.interval(at(2027, 3, 4))
    first = at(2027, 3, 3, 22)                                                    # the first market after the 3 March gap
    rows = reports(first, at(2027, 3, 4, 1), start_ms=at(2027, 3, 3, 20) * 1000)   # the feed owner running from 20:00 (invented)
    p = earliest_pilot(tmp_path, rows, first_s=first, last_s=at(2027, 3, 4, 1))
    assert (hm(p), ny(p)) == ("03-04 00:15", "03-03 19:15")


def test_under_the_exception_adopted_here_only_the_spot_history_is_whole_at_15_00_20_and_nothing_else_follows(tmp_path, adopted, online):
    """The exception (adopted in this test only) holds the 23 days of the window, fetched fresh after the release, for
    this forward start alone: the history is whole at F and the gate's spot-history line is met; every other gate is
    as it was. The release itself is never decided by a date: without the owner's acknowledgment every BTC mode stays
    sealed, and an acknowledgment is refused before 30 December 00:00."""
    w, rep = demo(tmp_path)
    assert rep["ended"] == "complete"
    ev = backfill.history_evidence(w.state, F)
    assert ev["blockers"] == [] and ev["history"]["first_day"] == "2026-11-02" and ev["history"]["days_held_under_the_warm_up_exception"] == 23
    c = L.Ledger(os.path.join(w.state, "control.db"), readonly=True)
    try:
        gate = pilot.gates(c, str(tmp_path / "artifacts"), account_reconciled=True, **pilot_live.evidence(w.state, F)["gate_kw"])
    finally:
        c.close()
    assert gate and not any(b.startswith("spot history: ") for b in gate)
    sealed = World(tmp_path / "sealed", released=False)
    c = sealed.control()
    try:
        with pytest.raises(guards.NotReleased):
            guards.require_release(c)
        with pytest.raises(guards.NotReleased, match="sealed"):                          # the exception's preview asks for it first
            warmup.preview(c, forward_start_s=F, evaluation_archived="x", permission_scope="y")
    finally:
        c.close()
    early = L.Ledger(str(tmp_path / "early.db"), clock=lambda: guards.EARLIEST_ACK_MS - 1)
    try:
        with pytest.raises(guards.NotReleased, match="refused before then"):
            guards.ack_release(early, guards.RELEASE_STATEMENT, "owner", read_completed_ms=guards.READ_SCHEDULED_MS, evidence="made up, in a test")
    finally:
        early.close()


def test_a_full_read_back_grows_by_24_requests_a_day_since_30_december_and_would_spend_the_ceiling_from_22_january_23_00():
    """A calendar bound, separate from missing data: one expiry in doubt with no usable trade since 30 December is read
    back an hour at a time to 30 December 00:00. With the instrument list and a day's start-up load (24 windows), the
    ceiling of 600 (PROVISIONAL) leaves 575 windows: a record starting more than 575 hours after 30 December 00:00 would
    spend it on the read-back alone, and the input would then stay blocked until a person restarts it."""
    def requests(rec_ms):
        (lo, hi), cut = deribit.read_back_span(at(2026, 12, 4, 8) * 1000, rec_ms)
        assert cut
        return 1 + 24 + len(deribit.read_back_windows(lo, hi))
    assert requests(REC) == 1 + 24 + 112
    limit = guards.PROTECTED_END_MS + 575 * 3_600_000
    assert hm(limit // 1000) == "01-22 23:00"
    assert requests(limit) == 600 and requests(limit + 1) == 601 > deribit.MAX_REQUESTS
