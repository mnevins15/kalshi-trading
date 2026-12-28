"""30 and 31 December 2026, walked through on INVENTED data only (Prompt 22, item 1): when observation, a qualified
shadow and a pilot opening could first happen after the official read (30 December 00:40 UTC), under the build as
shipped (the owner's date policy) and under the Coinbase-only warm-up exception, which is adopted here in tests only.

Nothing here is a measurement, an observation or a forecast. Every option trade, listing, paper market, report and time
is made up, and nothing is fetched (conftest forbids every socket). The release acknowledgment is a made-up record made
at a made-up time: the code refuses one before the read's scheduled start (30 December 00:40 UTC), and only the owner
may make it, after the read completes.
The options adapter is the disabled one (`deribit.ENABLED` is False) on the fake rig of tests/test_deribit.py. The
gate is read through its own functions on made-up shadow records, as in tests/test_january.py. The table these tests
pin is in docs/WARMUP_EXCEPTION.md, "30 December 2026, on invented data"."""
import itertools
import json
import os
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

import pytest

import qkit
from conftest import grant_all
from test_deribit import MIN, Rig, Venue, trade
from test_january import COMPARED_S, Q, reports, unclean_markets
from test_pilot_live import ladder_record, shadow_record
from test_warmup import ARCHIVED, SAID, SCOPE, World, adopted, at, flat, online  # noqa: F401 - adopted and online are fixtures

from kalshi_trading import fivepm, guards
from kalshi_trading import ledger as L
from kalshi_trading.modes import backfill, pilot, pilot_live, warmup
from kalshi_trading.strategy_a import deribit, lookback, sources, store

NEW_YORK = ZoneInfo("America/New_York")
hm = lambda s: datetime.fromtimestamp(s, timezone.utc).strftime("%m-%d %H:%M")  # noqa: E731
ny = lambda s: datetime.fromtimestamp(s, NEW_YORK).strftime("%m-%d %H:%M")  # noqa: E731
name = lambda e: f"BTC-{e}-90000-C"  # noqa: E731

READ = at(2026, 12, 30, 0, 40)                       # the official read, as scheduled (not an observation)
ACK = at(2026, 12, 30, 0, 50)                        # a made-up release acknowledgment ten minutes later: the earliest case
REC = guards.PROTECTED_END_MS                        # the earliest options record the project permits: 30 December 00:00:00.000
LISTED = {name("08JAN27"): at(2026, 12, 4, 8) * 1000, name("29JAN27"): at(2026, 10, 30, 8) * 1000}   # both trade through the record
IN_DOUBT = {**LISTED, name("15JAN27"): at(2026, 12, 18, 8) * 1000}   # made inside the window; no trade of it since 30 December


def expiry(e: str) -> int:
    return int(sources.deribit_trade_row({"instrument_name": name(e), "timestamp": 0})[7])


def options_days(listed, *, start_ms: int, rec_ms: int = REC, extra=(), until_ms: int):
    """The disabled adapter on its rig, its record from `rec_ms`, started with the feed owner at `start_ms` and polled
    as its poller would be, 30 s before each grid time, from the record's first grid time to `until_ms`. Two expiries
    trade every 20 minutes through the record. Returns the rig, the venue and the grid times (ms) it was unhealthy at."""
    n = itertools.count(1)
    rows = [trade(t, next(n), exp="08JAN27") for t in range(rec_ms + 1, until_ms + 1, 20 * MIN)]
    rows += [trade(t, next(n), exp="29JAN27") for t in range(rec_ms + 7 * MIN, until_ms + 1, 20 * MIN)]
    v = Venue(rows + list(extra), listed=dict(listed))
    r = Rig(v, start=rec_ms)
    r.start(start_ms)
    r.cycle(start_ms + 10_000)
    bad, g = [], deribit.first_grid(rec_ms)
    while g <= until_ms:
        r.cycle(g - deribit.POLL_LEAD_MS)
        if not r.feed.health(g).ok:
            bad.append(g)
        g += deribit.GRID_MS
    return r, v, bad


def earliest_pilot(tmp_path, rows, *, first_s, last_s, feed_from_ms):
    """As tests/test_january.py's: the first pilot opening the gate allows, the gate read when the eighth's checks are
    done (its close + 130 s, invented), the arm in time, and the evaluator's own look-backs received from `feed_from_ms`."""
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
            pilot_live._refuse_late_arm({"end_ts": close_ms}, checked * 1000)
            with pytest.raises(pilot.PilotBlocked, match="too late to arm"):            # the two-second lead: 1 999 ms is too late
                pilot_live._refuse_late_arm({"end_ts": close_ms}, p * 1000 - pilot.ARM_LEAD_MIN_MS + 1)
            assert lookback.evaluator_blockers(p, p + Q - 1, {s: feed_from_ms for s in lookback.REQUIRED}) == []
            return p
    return None


# ------------------------------------------------------------------------------------------ the release and the calendar
def test_nothing_btc_can_happen_before_the_owner_acknowledges_the_read_and_a_date_alone_opens_nothing(tmp_path):
    """The acknowledgment is refused before the read's scheduled start, 30 December 00:40 UTC (19:40 on 29 December in
    New York); after it, only the owner's statement opens anything (with the read's completion and their evidence:
    tests/test_release_gate.py). The options record may still begin at 30 December 00:00, 40 minutes earlier: what it
    holds is fetched after the release, never before (`series.options_record_start`)."""
    assert (hm(READ), ny(READ)) == ("12-30 00:40", "12-29 19:40")
    assert guards.EARLIEST_ACK_MS == guards.READ_SCHEDULED_MS == READ * 1000
    assert REC == at(2026, 12, 30) * 1000 < guards.READ_SCHEDULED_MS
    early = L.Ledger(str(tmp_path / "early.db"), clock=lambda: guards.EARLIEST_ACK_MS - 1)
    late = L.Ledger(str(tmp_path / "late.db"), clock=lambda: ACK * 1000)
    try:
        with pytest.raises(guards.NotReleased, match="refused before then"):
            guards.ack_release(early, guards.RELEASE_STATEMENT, "owner", read_completed_ms=guards.READ_SCHEDULED_MS, evidence="made up, in a test")
        with pytest.raises(guards.NotReleased):                                         # a date alone: still sealed
            guards.require_release(late)
        guards.ack_release(late, guards.RELEASE_STATEMENT, "owner", read_completed_ms=guards.READ_SCHEDULED_MS, evidence="made up, in a test")                     # made up, in a test
        grant_all(late)
        assert guards.require_release(late)["ts"] == ACK * 1000
    finally:
        early.close()
        late.close()


def test_the_options_input_s_first_whole_window_is_31_december_00_00_utc_and_nothing_inside_7_to_29_december_is_asked():
    """The frozen fit at grid time g reads the trades stamped in (g - 24 h, g - 60 s]. No request may touch
    [7 December, 30 December), so the earliest record starts 30 December 00:00:00.000, and its first grid time is
    31 December 00:00:00 UTC (30 December 19:00 New York). The record cannot read back at all: an expiry whose earlier
    trades lie inside the window cannot be settled by the history."""
    g = deribit.first_grid(REC)
    assert (hm(g // 1000), ny(g // 1000)) == ("12-31 00:00", "12-30 19:00")
    assert deribit.lookback(g // 1000)["first_ms"] == REC + 1 and deribit.lookback(g // 1000)["last_ms"] == g - deribit.MARGIN_MS
    assert deribit.first_grid(REC + 1) == g and deribit.first_grid(REC + 2) == g + deribit.GRID_MS   # (g - 24 h] is open: g - 24 h + 1 ms suffices
    assert not deribit.touches_protected(REC, REC + 3_600_000) and deribit.touches_protected(REC - 1, REC + 3_600_000)
    assert deribit.read_back_span(at(2026, 12, 18, 8) * 1000, REC) == ((None, None), True)
    r, v, bad = options_days(LISTED, start_ms=(ACK + 20) * 1000, until_ms=at(2026, 12, 31, 3) * 1000)
    assert bad == []                                                               # every grid time from 31 December 00:00 is served
    assert min(a for a, _b in v.asked) == REC                                      # the first data window the project permits
    assert not any(deribit.touches_protected(a, b) for a, b in v.asked)
    assert all(not guards.is_protected_ts(t) for rows, _ in r.handed() for t in rows)
    w = r.feed.warmup
    assert w["requests"] <= deribit.MAX_REQUESTS and w["by purpose"]["instruments"] == 1
    assert deribit.MIN_WARMUP_S == 149.75                                          # 600 starts 0.25 s apart, first to last
    before = r.feed.health(g - deribit.GRID_MS)                                    # 30 December 23:55: its window reaches into the pad
    assert not before.ok


def test_an_expiry_whose_older_trades_lie_in_the_window_blocks_until_it_trades_again():
    """15JAN27, made on 18 December, has no usable trade since 30 December 00:00 and is nearer than the second expiry
    the record picks: whether the frozen code would list it depends on trades inside the window, never read. It blocks
    every grid time until a fresh usable trade of it: one stamped 31 December 00:52:30 settles it from the 00:55 grid
    time. Without one it stays in doubt while it could be one of the two expiries the rule reads."""
    fresh = trade(at(2026, 12, 31, 0, 52, 30) * 1000, 9001, exp="15JAN27")
    r, v, bad = options_days(IN_DOUBT, start_ms=(ACK + 20) * 1000, extra=[fresh], until_ms=at(2026, 12, 31, 4) * 1000)
    assert hm(bad[0] // 1000) == "12-31 00:00" and hm(bad[-1] // 1000) == "12-31 00:50" and len(bad) == 11
    assert f"expiry {expiry('15JAN27')}" in r.feed.health(bad[0]).reason
    assert not any(deribit.touches_protected(a, b) for a, b in v.asked) and r.feed.warmup["requests"] <= deribit.MAX_REQUESTS
    _r, _v, never = options_days(IN_DOUBT, start_ms=(ACK + 20) * 1000, until_ms=at(2026, 12, 31, 4) * 1000)
    assert len(never) == (at(2026, 12, 31, 4) - at(2026, 12, 31)) // 300 + 1      # every grid time to 04:00: blocked


# ------------------------------------------------------------------------------------------ the gate's timeline
CASES = {   # the feed owner's start (ms), the options scenario, the last opening tried, the pilot (UTC, New York)
    "the earliest release: acknowledged 00:50, the feed owner from 00:50:20": (
        (ACK + 20) * 1000, dict(listed=LISTED), at(2026, 12, 31, 4), ("12-31 02:15", "12-30 21:15")),
    "the earliest release, an expiry in doubt until a trade stamped 00:52:30": (
        (ACK + 20) * 1000, dict(listed=IN_DOUBT, extra=[trade(at(2026, 12, 31, 0, 52, 30) * 1000, 9001, exp="15JAN27")]), at(2026, 12, 31, 5),
        ("12-31 03:15", "12-30 22:15")),
    "a release delayed to 31 December 14:00, the feed owner from 14:00:20": (
        at(2026, 12, 31, 14, 0, 20) * 1000, dict(listed=LISTED), at(2026, 12, 31, 19), ("12-31 17:30", "12-31 12:30")),
    "a release delayed to 31 December 19:00: the 5 pm exclusion breaks the run": (
        at(2026, 12, 31, 19, 0, 20) * 1000, dict(listed=LISTED), at(2027, 1, 1, 1), ("01-01 00:15", "12-31 19:15")),
}


@pytest.mark.parametrize("case", list(CASES))
def test_the_first_pilot_opening_after_the_read_if_every_other_gate_were_met(tmp_path, case):
    """Invented: every other input healthy, every paper market otherwise clean, results and candle comparisons on time
    (60 and 130 s), the spot history whole (the exception, adopted in another test). A paper market is unclean when
    any of its grid times lacks the options value, or any decision second lacks a look-back (the index's hour and its
    5.001 s boundary sample, the ladder's preceding minute, 30 s of each venue's flow), or when the 5 pm policy
    excludes it (never run: 21:15 to 22:00 UTC closes, each day of the block). A lower bound by the calendar alone."""
    feed_from, opts, last, (utc, new_york) = CASES[case]
    first_s = feed_from // 1000 - feed_from // 1000 % Q + Q                        # the first market the feed owner sees from its open
    rec = max(REC, deribit.lookback(first_s)["first_ms"])                         # the options record: 24 h before its first market, never earlier than REC
    _r, _v, bad = options_days(opts["listed"], start_ms=feed_from, rec_ms=rec, extra=opts.get("extra", ()), until_ms=(last + Q) * 1000)
    before_record = {q for q in range(first_s, last + Q, Q) if q * 1000 < deribit.first_grid(rec)}
    rows = reports(first_s, last, unclean=unclean_markets(bad) | before_record, start_ms=feed_from)
    p = earliest_pilot(tmp_path, rows, first_s=first_s, last_s=last, feed_from_ms=feed_from)
    assert (hm(p), ny(p)) == (utc, new_york), case
    assert not fivepm.market_excluded(p + Q)


PAPER_START_AFTER_S = 50     # invented: the paper preview, its phrase typed, its arm and the run's start, once the observe evidence is complete
#                              (any start inside the same quarter-hour gives the same calendar; what the paper gate leaves for it: tests/test_hand_over.py)


def observed(rows: list) -> list:
    """The same markets as an OBSERVE-phase run reports them (the counts `pilot_live.observed_inputs` reads)."""
    out = []
    for m in rows:
        m = json.loads(json.dumps(m))
        m.update(phase="observe", run_id="obs-1")
        m["inputs"].update(seconds_with_a_row=900, seconds_the_ladder_read_was_judged=840, seconds_the_ladder_read_was_whole=840)
        out.append(qkit.qualified(m))                # the launch criteria's evidence, for the observe phase (tests/qkit.py)
    return out


def paper_may_start(tmp_path, rows, *, first_s, last_s):
    """The first moment the paper phase's input gate (`pilot_live.observed_inputs`) shows every input but the options
    input, on what the observe run had reported by then: a close + the 130 s of its checks, invented."""
    for c in range(first_s + Q, last_s + Q + 1, Q):
        done = [m for m in rows if m["close_ts"] // 1000 <= c][-10:]
        if len(done) < 8:
            continue
        state = str(tmp_path / f"o{c}")
        os.makedirs(os.path.join(state, "shadow"))
        with open(os.path.join(state, "shadow", "obs-1.markets.jsonl"), "w") as fh:
            fh.writelines(json.dumps(m) + "\n" for m in done)
        ladder_record(state, done)
        fs = pilot_live.observed_inputs(state, c + COMPARED_S)
        if all(ok for n, (ok, _) in fs.items() if n not in ("options", "warmup")):
            assert fs["options"] == (False, pilot_live.OPTIONS_NOT_OBSERVED)              # this build: no record can show it
            return c + COMPARED_S
    return None


OBSERVE_FIRST = {   # the observe run's start (ms), the last opening tried, the paper gate met (UTC, NY), the pilot (UTC, NY)
    "the earliest release: observe from 00:50:20 on 30 December": (
        (ACK + 20) * 1000, at(2026, 12, 31, 7), ("12-31 02:02", "12-30 21:02"), ("12-31 05:30", "12-31 00:30")),
    "a release delayed to 31 December 14:00": (
        at(2026, 12, 31, 14, 0, 20) * 1000, at(2027, 1, 1, 2), ("12-31 17:17", "12-31 12:17"), ("12-31 20:45", "12-31 15:45")),
    "a release delayed to 31 December 19:00: the 5 pm exclusion breaks the observe run": (
        at(2026, 12, 31, 19, 0, 20) * 1000, at(2027, 1, 1, 5), ("01-01 00:02", "12-31 19:02"), ("01-01 03:30", "12-31 22:30")),
}


@pytest.mark.parametrize("case", list(OBSERVE_FIRST))
def test_with_the_paper_phases_input_gate_observation_comes_first_and_the_paper_runs_look_backs_start_again(tmp_path, case):
    """The chain the production commands now enforce: the paper phase is armed only once the observe phase's own
    record shows its inputs whole (eight consecutive markets, `pilot_live.observed_inputs`), and the paper run is a new
    process whose look-backs start from ITS start (the index's hour again). Invented, as above, and further assuming
    what this build cannot do: that the observe phase also shows the options input (here, markets before the options
    record's first whole window are unclean in both phases). In this build the options input is never shown, and the
    paper phase cannot be armed at all; these times are calendar lower bounds for the change that enables it."""
    feed_from, last, (ready_utc, ready_ny), (utc, new_york) = OBSERVE_FIRST[case]
    first_s = feed_from // 1000 - feed_from // 1000 % Q + Q
    rec = max(REC, deribit.lookback(first_s)["first_ms"])
    before_record = {q for q in range(first_s, last + Q, Q) if q * 1000 < deribit.first_grid(rec)}
    c = paper_may_start(tmp_path, observed(reports(first_s, last, unclean=before_record, start_ms=feed_from)), first_s=first_s, last_s=last)
    assert (hm(c), ny(c)) == (ready_utc, ready_ny), case
    paper_from = (c + PAPER_START_AFTER_S) * 1000
    p_first = paper_from // 1000 - paper_from // 1000 % Q + Q
    rec2 = max(REC, deribit.lookback(p_first)["first_ms"])                        # read back again at the restart, within the 600-request cap
    again = {q for q in range(p_first, last + Q, Q) if q * 1000 < deribit.first_grid(rec2)}
    rows = reports(p_first, last, unclean=again, start_ms=paper_from)
    p = earliest_pilot(tmp_path, rows, first_s=p_first, last_s=last, feed_from_ms=paper_from)
    assert (hm(p), ny(p)) == (utc, new_york), case
    assert not fivepm.market_excluded(p + Q)


def test_the_5_pm_markets_of_30_and_31_december_are_excluded_and_fall_before_the_earliest_options_run():
    for d in (30, 31):
        closes = [hm(c)[6:] for c in range(at(2026, 12, d, 20), at(2026, 12, d, 23), Q) if fivepm.market_excluded(c)]
        assert closes == ["21:15", "21:30", "21:45", "22:00"]
    assert at(2026, 12, 30, 22) < deribit.first_grid(REC) // 1000                 # the 30 December gap ends before the options' first grid time


# ------------------------------------------------------------------------------------------ the spot history
def test_under_the_owner_s_policy_the_spot_history_closes_december_and_the_seven_day_window_is_first_whole_on_6_january(tmp_path):
    """The build as shipped: no minute of 7 to 29 December is ever held. On 31 December the frozen clock's seven-day
    mean has no value; its window is first whole at 6 January 00:01:00 UTC (5 January 19:01 New York); the 63 days the
    pilot's gate asks for are first whole on 4 March 2027 (the first pilot then at 05:30 UTC, 00:30 New York:
    tests/test_launch_calendar.py)."""
    assert warmup.ADOPTED is False
    st = store.MinuteStore(str(tmp_path / "policy.db"))
    try:
        st.put(flat(at(2026, 12, 30), at(2027, 1, 7)), "rest", at(2027, 1, 7))
        assert not st.coverage(at(2026, 12, 31, 2, 15))["seven_day_window_whole"]
        assert not st.coverage(at(2027, 1, 6, 0, 0, 59))["seven_day_window_whole"] and st.coverage(at(2027, 1, 6, 0, 1))["seven_day_window_whole"]
    finally:
        st.close()
    assert (hm(at(2027, 1, 6, 0, 1)), ny(at(2027, 1, 6, 0, 1))) == ("01-06 00:01", "01-05 19:01")
    w = World(tmp_path / "dec", now=at(2026, 12, 31, 2))
    w.policy_parts(at(2026, 12, 31, 2, 15))
    ev = backfill.history_evidence(w.state, at(2026, 12, 31, 2, 15))
    assert "first unbroken on 2027-03-04" in ev["blockers"][0]
    assert warmup.for_process(w.state, at(2026, 12, 31, 2, 15)) is None             # nothing of the window is handed to any process


def test_under_the_exception_adopted_here_only_the_spot_history_is_whole_at_a_forward_start_on_30_december(tmp_path, adopted, online):
    """Adopted in this test only, with a made-up acknowledgment, made-up statements and the made-up venue: a forward
    start at 30 December 01:10:20 UTC has its 63 days (28 October to 29 December) and the minute before them, the
    window's 23 days fetched fresh after the release. Every other gate is as it was."""
    f = at(2026, 12, 30, 1, 10, 20)
    w = World(tmp_path / "x", now=at(2026, 12, 30, 1, 5))
    w.policy_parts(f)
    w.approve(f)
    w.backfill()
    assert w.run()["ended"] == "complete"
    ev = backfill.history_evidence(w.state, f)
    assert ev["blockers"] == [] and ev["history"]["first_day"] == "2026-10-28" and ev["history"]["days_held_under_the_warm_up_exception"] == 23
    assert "first unbroken on 2027-03-04" in backfill.history_evidence(w.state, f - 1)["blockers"][0]
    c = L.Ledger(os.path.join(w.state, "control.db"), readonly=True)
    try:
        gate = pilot.gates(c, str(tmp_path / "artifacts"), account_reconciled=True, **pilot_live.evidence(w.state, f)["gate_kw"])
    finally:
        c.close()
    assert gate and not any(b.startswith("spot history: ") for b in gate)
    assert any(b.startswith("stage B: ") for b in gate) and any(b.startswith("input options: ") for b in gate)
