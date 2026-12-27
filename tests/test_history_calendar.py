"""Prompt 24, section 3: the spot history's calendar, from the code's own arithmetic, on invented minutes. Nothing is
fetched, nothing is adopted (`warmup.ADOPTED` stays False), no protected date moves.

* The owner's arithmetic, 30 December 00:00 UTC + 63 days + 1 minute = 3 March 00:01 UTC, is a ROLLING window. The
  frozen clock does not read one: a second reads the 63 whole UTC days before its own day, and the minute before the
  oldest of them (`strategy_a/store.py`, measured with the frozen code). On any second of 3 March those days begin
  on 30 December, whose minute before (29 December 23:59) is in the buffer day and never held under the policy. The
  first second whose whole history the policy allows is 4 March 00:00:00 UTC (3 March 19:00 New York).
* The hypothetical Coinbase-only exception, with the 5 pm study's observed minutes LEFT OUT of it (20:00 to 22:00 UTC
  on its protected New York close dates 16 to 29 December): 1,680 minutes. Fourteen days are then never whole, so
  the 63 days are first whole on 3 March 00:00:00 UTC, one day before the policy, and the seven-day window on
  5 January 22:01 UTC, two hours before the policy's 6 January 00:01. The exception in this build holds the window
  whole or nothing (`warmup.Lift`): leaving minutes out would be a further reviewed change, shown here by a test-only
  stand-in, never in the build."""
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

import pytest
from test_january import earliest_pilot, reports
from test_warmup import at, flat

from kalshi_trading import fivepm, guards
from kalshi_trading.modes import warmup
from kalshi_trading.strategy_a import store

DAY, Q = 86_400, 900
NY = ZoneInfo("America/New_York")


def utc(s: int) -> str:
    return datetime.fromtimestamp(s, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def ny(s: int) -> str:
    return datetime.fromtimestamp(s, NY).strftime("%Y-%m-%d %H:%M:%S")


def study_minute(t: int) -> bool:
    """A minute of the 5 pm study's observed hours, 20:00 to 22:00 UTC (22:00 not included), on a day whose 17:00 New
    York event is protected (`fivepm`)."""
    day = t // DAY * DAY
    return fivepm.market_excluded(day + 22 * 3600) and day + 20 * 3600 <= t < day + 22 * 3600


class WithoutTheStudy(store.Held):
    """HYPOTHETICAL, TEST ONLY: an exception that would hold every minute of the protected window except the study's.
    Not in the build; the build's exception (`warmup.Lift`, unadopted) holds the window's minutes whole or not at all."""
    name = "a hypothetical exception without the 5 pm study's minutes (test only)"

    def holds(self, t: int) -> bool:
        return t % 60 == 0 and store.protected_minute(t) and not study_minute(t)

    def parts(self, a: int, b: int) -> list[tuple[int, int]]:
        out, run = [], None
        for t in range(max(a, guards.PROTECTED_START_MS // 1000), min(b, guards.PROTECTED_END_MS // 1000), 60):
            if self.holds(t):
                run = [t, t + 60] if run is None else [run[0], t + 60]
            elif run is not None:
                out.append(tuple(run))
                run = None
        return out + ([tuple(run)] if run is not None else [])

    def refusal(self, t: int) -> str:
        return f"{t}: not held by the test's hypothetical exception"


# ------------------------------------------------------------------------------------------ the owner's arithmetic
def test_the_rolling_arithmetic_gives_3_march_00_01_but_the_frozen_clock_reads_whole_days_so_the_policy_gives_4_march(tmp_path):
    first_allowed = guards.PROTECTED_END_MS // 1000                              # the window and its buffer days end here
    assert utc(first_allowed) == "2026-12-30T00:00:00Z" and store.protected_minute(first_allowed - 60)
    assert utc(first_allowed + 63 * DAY + 60) == "2027-03-03T00:01:00Z"           # 63 days and one minute, rolling
    # What the clock reads (`warmup.needed_from`, the same arithmetic as the record's): the minute before the 63 whole
    # UTC days before the second's own day. All of 3 March reads 29 December 23:59, which the policy never holds.
    for t in (at(2027, 3, 3, 0, 1), at(2027, 3, 3, 12), at(2027, 3, 3, 23, 59, 59)):
        assert utc(warmup.needed_from(t)) == "2026-12-29T23:59:00Z" and store.protected_minute(warmup.needed_from(t))
    assert utc(warmup.needed_from(at(2027, 3, 4))) == "2026-12-30T23:59:00Z" and not store.protected_minute(warmup.needed_from(at(2027, 3, 4)))
    assert warmup.NOT_NEEDED_FROM_S == at(2027, 3, 4) and (ny(at(2027, 3, 4)), store.CLOCK_DAYS) == ("2027-03-03 19:00:00", 63)
    # Through the record itself, with every minute the policy allows (invented)
    st = store.MinuteStore(str(tmp_path / "policy.db"))
    try:
        st.put(flat(first_allowed, at(2027, 3, 4, 0, 1)), "rest", at(2027, 3, 4, 0, 2))
        for t in (at(2027, 3, 3, 0, 1), at(2027, 3, 3, 23, 59, 59)):
            h = st.history(t)
            assert not h["complete"] and h["first_day"] == "2026-12-30" and h["the_minute_before_the_first_day"] == "inside the protected window"
            assert h["complete_possible_from"] == "2027-03-04"
        h = st.history(at(2027, 3, 4))
        assert h["complete"] and (h["first_day"], h["last_day"], h["the_minute_before_the_first_day"]) == ("2026-12-31", "2027-03-03", "on hand")
    finally:
        st.close()


# ------------------------------------------------------------------------------------------ the exception without the study's minutes
def test_the_study_minutes_inside_the_exceptions_dates_are_1_680_and_leaving_them_out_gains_one_day(tmp_path):
    a, b = guards.PROTECTED_START_MS // 1000, guards.PROTECTED_END_MS // 1000
    study = [t for t in range(a, b, 60) if study_minute(t)]
    days = sorted({t // DAY for t in study})
    assert (len(study), len(days)) == (1680, 14) and (utc(study[0]), utc(study[-1])) == ("2026-12-16T20:00:00Z", "2026-12-29T21:59:00Z")
    assert sum(1 for d in range(a // DAY, b // DAY) if fivepm.market_excluded(d * DAY + 22 * 3600)) == 14
    assert len(study) + 14 == 1694                                                 # had 22:00 itself been counted: the owner's choice of boundary
    held = WithoutTheStudy()
    assert held.holds(at(2026, 12, 29, 23, 59)) and held.holds(at(2026, 12, 29, 22)) and not held.holds(at(2026, 12, 29, 21, 59))
    assert held.holds(at(2026, 12, 15, 21)) and not held.holds(at(2026, 12, 30))   # 15 December has no protected event; 30 December is no exception's
    main = store.MinuteStore(str(tmp_path / "policy.db"))
    lifted = store.MinuteStore(str(tmp_path / "lifted.db"), held=held)
    try:
        main.put(flat(b, at(2027, 3, 3, 0, 1)), "rest", at(2027, 3, 3, 0, 2))
        lifted.put([r for r in flat(a, b) if held.holds(r[0])], "rest", at(2026, 12, 31))
        # the 63 days: 2 March still reads 29 December, which is never whole; 3 March reads 30 December, and its minute before is held
        h = main.history(at(2027, 3, 2, 23, 59, 59), lifted=lifted)
        assert not h["complete"] and h["first_day"] == "2026-12-29" and h["days_inside_the_protected_window"] == 1
        h = main.history(at(2027, 3, 3), lifted=lifted)
        assert h["complete"] and h["first_day"] == "2026-12-30" and h["the_minute_before_held_under_the_warm_up_exception"] is True
        assert main.history(at(2027, 3, 3))["complete"] is False                   # without it: the policy's 4 March
        # the seven-day window: whole once it and the minute before it lie after 29 December 21:59
        assert not main.coverage(at(2027, 1, 5, 22, 0, 59), lifted=lifted)["seven_day_window_whole"]
        assert main.coverage(at(2027, 1, 5, 22, 1), lifted=lifted)["seven_day_window_whole"]
        assert not main.coverage(at(2027, 1, 5, 22, 1))["seven_day_window_whole"] and main.coverage(at(2027, 1, 6, 0, 1))["seven_day_window_whole"]
    finally:
        main.close()
        lifted.close()
    assert warmup.ADOPTED is False


@pytest.mark.parametrize("label, gap_day, opening_utc, opening_ny", [
    ("the policy: the 63 days whole on 4 March", (2027, 3, 3), "2027-03-04T00:15:00Z", "2027-03-03 19:15:00"),
    ("the exception without the study's minutes: whole on 3 March", (2027, 3, 2), "2027-03-03T00:15:00Z", "2027-03-02 19:15:00"),
])
def test_the_first_pilot_opening_after_the_history_is_whole(tmp_path, label, gap_day, opening_utc, opening_ny):
    """The gate's own reading (tests/test_january.py `earliest_pilot`): eight paper markets after the day's 5 pm gap
    (closes 21:15 to 22:00 UTC excluded), so 22:00 to 00:00, checked at 00:02:10 (results 60 s, candles 130 s), and the
    pilot opening the next quarter-hour, armed at least two seconds before it; its preview and arm read the history
    then, whole from 00:00. Assumed: every other gate met, the options input included, which this build cannot show."""
    first = at(*gap_day, 22)
    assert fivepm.market_excluded(first) and not fivepm.market_excluded(first + Q)   # the 22:00 close is the day's last exclusion
    rows = reports(first, first + 3 * 3600, start_ms=(first - 2 * 3600) * 1000)     # the feed owner running from 20:00 (invented)
    p = earliest_pilot(tmp_path, rows, first_s=first, last_s=first + 3 * 3600)
    assert (utc(p), ny(p)) == (opening_utc, opening_ny), label
