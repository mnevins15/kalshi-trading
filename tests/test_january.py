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
import itertools
import os
from datetime import datetime, timezone

import pytest
from test_deribit import MIN, Rig, Venue, trade
from test_pilot_live import clean, shadow_record
from test_warmup import F, World, adopted, at, demo, flat, online  # noqa: F401 - adopted and online are fixtures

from kalshi_trading import fivepm, guards
from kalshi_trading import ledger as L
from kalshi_trading.modes import backfill, pilot, pilot_live, warmup
from kalshi_trading.strategy_a import deribit, lookback, sources, store

Q = 900
COMPARED_S = 130                      # as tests/test_fivepm.py: a paper market's result 60 s after its close, its candles 130 s
FIRST_S = at(2027, 1, 4, 15, 15)      # the first market the feed owner, started at F (15:00:20), sees from its open
REC = deribit.lookback(FIRST_S)["first_ms"]          # the options record's start: 3 January 15:15:00.001
UNTIL = at(2027, 1, 4, 19) * 1000
hm = lambda s: datetime.fromtimestamp(s, timezone.utc).strftime("%m-%d %H:%M")  # noqa: E731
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
def reports(first_open_s: int, last_open_s: int, *, unclean=(), strict=False) -> list:
    """The paper markets of the day as the shadow run would report them: one each quarter-hour from `first_open_s`,
    none for a market the 5 pm policy excludes (never run), a fault for those opening in `unclean` (seconds on an
    unhealthy input). `strict`: a market whose own look-backs the feed owner had not all received by its open (the index's
    hour and its boundary sample, the ladder's preceding minute, 30 s of flow) carries a note, so that it does not count
    (a stricter reading than the gate's own: see `test_the_gate_as_coded_counts_a_paper_market_before_its_own_look_backs`)."""
    out = []
    for i, q in enumerate(range(first_open_s, last_open_s + 1, Q)):
        if fivepm.market_excluded(q + Q):
            continue
        over = {}
        if q in unclean:
            over["inputs"] = {**clean(0, q + Q)["inputs"], "seconds_the_feed_was_unhealthy": 300}
        if strict and lookback.handover_blockers(q, q + Q - 1, F):
            over["note"] = "STRICTER READING (a test's label): its look-backs were not all received by its open"
        out.append(clean(i, q + Q, **over))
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


def test_the_gate_as_coded_counts_a_paper_market_before_its_own_look_backs_and_a_stricter_reading_starts_an_hour_later():
    """The frozen rule gives a value while the index's hour is incomplete (its own fallback to the spot candles' means,
    `e018/struct.level_features`), so the market opening 15:15 has eligible seconds, seen from its open. The gate's
    clean-market test (`pilot_live._market_faults`) asks for its result, its open, healthy seconds, an eligible second,
    the whole ladder and its comparison; not that its own look-backs were received. FLAGGED for the owner's review: a
    paper market from 15:15 can count among the eight, although its first hour reads the fallback where an uninterrupted
    reference reads the index. The pilot's own market is covered either way (`evaluator_blockers`)."""
    assert lookback.first_coverable("kalshi", F) == F + 3606                           # 16:00:26: its hour and 5.001 s boundary sample begin after F
    first_strict = min(q for q in range(FIRST_S, FIRST_S + 8 * Q, Q) if not lookback.handover_blockers(q, q + Q - 1, F))
    assert hm(first_strict) == "01-04 16:15"
    assert lookback.handover_blockers(FIRST_S, FIRST_S + Q - 1, F)[0].startswith("input coverage: the index")
    assert pilot_live._market_faults(clean(0, FIRST_S + Q)) == []                          # what the gate reads of a paper market
    assert pilot_live._market_faults(reports(FIRST_S, FIRST_S, strict=True)[0])            # the stricter reading's label is a fault


SCENARIOS = {    # each: the options rig's day; then the earliest pilot opening as the gate is coded, and on the stricter reading
    "(ii) a usable permitted trade on 31 December": (
        dict(listed={**LISTED, name("15JAN27"): at(2026, 12, 18, 8) * 1000}, extra=[trade(at(2026, 12, 31, 10, 14, 5) * 1000, 9002, exp="15JAN27")]),
        "17:30", "18:30"),
    "(iii) a delayed block stamped in the record": (dict(listed=LISTED, late=(block(at(2027, 1, 4, 13)), at(2027, 1, 4, 16, 20) * 1000)), "17:30", "18:30"),
    "(iii) a delayed block stamped before the record": (dict(listed=LISTED, late=(block(at(2027, 1, 3, 15)), at(2027, 1, 4, 16, 20) * 1000)), "17:30", "18:30"),
    "(iii) a delayed block stamped inside the window": (dict(listed=LISTED, late=(block(at(2026, 12, 29, 23)), at(2027, 1, 4, 16, 20) * 1000)), "18:45", "18:45"),
    "(i) a cut read-back, its expiry trading at 16:52:30": (dict(listed=IN_DOUBT, extra=[trade(at(2027, 1, 4, 16, 52, 30) * 1000, 9001, exp="08JAN27")]), "19:15", "19:15"),
    "(i) its expiry trading at 18:29:00": (dict(listed=IN_DOUBT, extra=[trade(at(2027, 1, 4, 18, 29) * 1000, 9001, exp="08JAN27")]), "20:45", "20:45"),
    "(i) its expiry trading at 18:29:01": (dict(listed=IN_DOUBT, extra=[trade(at(2027, 1, 4, 18, 29, 1) * 1000, 9001, exp="08JAN27")]), "00:15 +1", "00:15 +1"),
}


@pytest.mark.parametrize("scenario", list(SCENARIOS))
def test_the_earliest_pilot_opening_on_4_january_in_each_scenario(tmp_path, scenario):
    """Invented: every other input healthy all day, every paper market otherwise clean, results and candle comparisons
    on time (60 and 130 s). The options input's unhealthy grid times are the rig's own, run to 01:00 on 5 January; a
    paper market is unclean when one of its grid times is. The 5 pm policy removes the markets closing 21:15 to 22:00:
    after them the run of eight starts again with the market opening 22:00, and its pilot opens at 00:15 on 5 January."""
    kw, as_coded, strict = SCENARIOS[scenario]
    last = at(2027, 1, 5, 1)
    _r, _v, bad = options_day(kw["listed"], extra=kw.get("extra", ()), late=kw.get("late"), until=last * 1000)
    for reading, expected in (("as coded", as_coded), ("strict", strict)):
        rows = reports(FIRST_S, last, unclean=unclean_markets(bad), strict=reading == "strict")
        p = earliest_pilot(tmp_path / reading.replace(" ", "-"), rows, first_s=FIRST_S, last_s=last)
        got = hm(p)[6:] if hm(p).startswith("01-04") else hm(p)[6:] + " +1"
        assert got == expected, (scenario, reading)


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
    p = earliest_pilot(tmp_path, reports(first, at(2027, 3, 4, 1)), first_s=first, last_s=at(2027, 3, 4, 1))
    assert hm(p) == "03-04 00:15"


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
            guards.ack_release(early, guards.RELEASE_STATEMENT, "owner")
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
