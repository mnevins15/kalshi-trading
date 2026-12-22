"""S2: research's Deribit day reader (`option_days.py`), checked on a MADE-UP history only. No request is made to
any host: every answer comes from the `Venue` below, which answers the way the method is documented to (a page of at
most `count` trades, ascending, and `has_more` when more remain in the window).
"""
import json
import os
import re
from datetime import datetime, timezone

import pytest

from kalshi_trading import guards
from kalshi_trading import option_days as od

DAY = int(datetime(2027, 2, 1, tzinfo=timezone.utc).timestamp()) * 1000      # a made-up day, outside every protected window
MIN = 60_000


def trade(ts, n, *, seq=None, inst="BTC-26FEB27-90000-C", **more):
    return dict({"timestamp": ts, "trade_seq": n if seq is None else seq, "trade_id": str(10_000_000 + n), "instrument_name": inst,
                 "iv": 52.5, "index_price": 97012.5, "amount": 0.1, "direction": "buy"}, **more)


class Venue:
    """A made-up history. `script` is played first, one outcome per request: an exception (a network error), a
    (status, body) pair, or None for a normal answer."""

    def __init__(self, trades=(), *, script=(), clock=None, answer_s=0.0):
        self.trades = sorted(trades, key=lambda t: (t["timestamp"], t["trade_seq"], t["trade_id"]))
        self.script, self.asked, self.clock, self.answer_s = list(script), [], clock, answer_s
        self.extra = {}                                  # (a, b) -> rows added to that window's answer (copies, strays)

    def __call__(self, params):
        self.asked.append(params)
        if self.clock is not None:
            self.clock.t += self.answer_s
        if self.script:
            x = self.script.pop(0)
            if isinstance(x, BaseException):
                raise x
            if x is not None:
                return x
        a, b, n = params["start_timestamp"], params["end_timestamp"], params["count"]
        rows = [t for t in self.trades if a <= t["timestamp"] <= b] + self.extra.get((a, b), [])
        return 200, json.dumps({"jsonrpc": "2.0", "result": {"trades": rows[:n], "has_more": len(rows) > n}})


class Clock:
    def __init__(self):
        self.t, self.slept = 1000.0, []

    def now(self):
        return self.t

    def sleep(self, s):
        self.slept.append(round(s, 6))
        self.t += s


def read(venue, clock=None, start=DAY, rand=lambda: 0.5):
    clock = clock or Clock()
    return od.read_day(start, venue, sleep=clock.sleep, now=clock.now, rand=rand), clock


def test_a_day_is_cut_into_windows_that_meet_exactly_and_end_at_the_day_s_last_millisecond():
    assert od.day_window(DAY) == (DAY, DAY + 86_399_999)
    with pytest.raises(ValueError, match="00:00:00.000"):
        od.day_window(DAY + 1)
    day, _ = read(Venue([trade(DAY + 5 * MIN, 1)]))
    w = day.windows
    assert w[0][:2] == (DAY, DAY + 20 * MIN - 1)                              # the first window: 20 minutes
    assert all(nxt[0] == cur[1] + 1 for cur, nxt in zip(w, w[1:]))           # the next window begins at b + 1
    assert w[-1][1] == DAY + 86_399_999 and sum(b - a + 1 for a, b, _ in w) == od.DAY_MS


def test_split_boundaries():
    assert od.split(0, 9) == ((0, 4), (5, 9))
    assert od.split(0, 10) == ((0, 5), (6, 10))
    assert od.split(7, 8) == ((7, 7), (8, 8))
    a, b = DAY, DAY + 20 * MIN - 1
    (l0, l1), (r0, r1) = od.split(a, b)
    assert (l0, r1) == (a, b) and r0 == l1 + 1 and l1 == (a + b) // 2
    with pytest.raises(ValueError):
        od.split(5, 5)


def test_a_page_with_more_is_discarded_and_split_and_only_final_pages_are_kept():
    # 2,500 trades in the first 20 minutes: [a, b] overflows, then its halves and quarters, until each page is final
    rows = [trade(DAY + i * 480, i) for i in range(2500)]                    # one every 480 ms
    v = Venue(rows)
    day, _ = read(v)
    assert len(day.trades) == 2500 and [t["trade_id"] for t in day.trades] == [t["trade_id"] for t in rows]
    first = [(q["start_timestamp"], q["end_timestamp"]) for q in v.asked[:7]]
    a, b = DAY, DAY + 20 * MIN - 1
    (l, r) = od.split(a, b)
    (ll, lr), (rl, rr) = od.split(*l), od.split(*r)
    assert first == [(a, b), l, ll, lr, r, rl, rr]                          # [a, m] before [m + 1, b], depth first
    assert day.pages_discarded == 3 and day.windows[0] == (a, b, 2500)
    assert all(q["count"] == 1000 and q["sorting"] == "asc" and q["kind"] == "option" and q["currency"] == "BTC" for q in v.asked)
    # the next window starts right after, and is narrower: 2,500 trades in 20 minutes -> a factor of 0.25 (500 / 2500 = 0.2, held at 0.25)
    assert day.windows[1][0] == b + 1 and day.windows[1][1] - day.windows[1][0] + 1 == 5 * MIN


def test_a_single_millisecond_that_still_overflows_aborts_the_day_and_nothing_is_returned():
    rows = [trade(DAY + 7 * MIN, i, inst=f"BTC-26FEB27-{90000 + i}-C", seq=1) for i in range(1001)]   # 1,001 trades in one millisecond
    v = Venue(rows)
    with pytest.raises(od.DayAborted, match="a single millisecond"):
        read(v)
    assert v.asked[-1]["start_timestamp"] == v.asked[-1]["end_timestamp"] == DAY + 7 * MIN


def test_the_later_copy_of_a_trade_id_wins_over_the_original_window_and_its_split_halves():
    first = (DAY, DAY + 20 * MIN - 1)
    m = (first[0] + first[1]) // 2
    rows = [trade(DAY + 1000 + i, i) for i in range(600)] + [trade(m + 1 + i, 1000 + i) for i in range(600)]   # more than a page: split once
    v = Venue(rows)
    v.extra[(first[0], m)] = [dict(trade(DAY + 1000, 0), iv=60.0)]          # a second copy of trade 0 in the first half: the later wins
    v.extra[(m + 1, first[1])] = [dict(trade(m + 9, 0), iv=61.0)]           # and a third in the second half, stamped there: it wins over both
    day, _ = read(v)
    ours = [t for t in day.trades if t["trade_id"] == "10000000"]
    assert [(t["timestamp"], t["iv"]) for t in ours] == [(m + 9, 61.0)] and day.copies_replaced == 2
    assert day.pages_discarded == 1 and len(day.trades) == 1200


@pytest.mark.parametrize("row,why", [
    (trade(DAY + 20 * MIN, 99), "outside its window"),                      # one millisecond after the window
    (trade(DAY - 1, 98), "outside its window"),                             # and one before it
    ({"trade_id": "x"}, "missing, null or non-numeric timestamp"),
    (dict(trade(DAY + 3000, 3), timestamp=None), "missing, null or non-numeric timestamp"),
    (dict(trade(DAY + 3000, 3), timestamp=str(DAY + 3000)), "missing, null or non-numeric timestamp"),
    (dict(trade(DAY + 3000, 3), timestamp=True), "missing, null or non-numeric timestamp"),
    ({k: v for k, v in trade(DAY + 3000, 3).items() if k != "trade_id"}, "without a trade_id field"),
    ("a text", "not an object")], ids=["after", "before", "no stamp", "null stamp", "text stamp", "boolean stamp", "no trade_id", "not an object"])
def test_research_s_reference_fails_the_whole_day_on_a_bad_row_and_writes_nothing(row, why):
    v = Venue([trade(DAY + 1000, 1)])
    v.extra[(DAY, DAY + 20 * MIN - 1)] = [row]
    with pytest.raises(od.DayAborted, match=why):
        read(v)
    assert len(v.asked) == 1                                                # nothing more is asked, and no Day is returned


def test_the_reference_s_two_quirks_are_reproduced_only_here_and_counted():
    # research, 22 December 2026: a null trade_id becomes the text "None" (two such rows of one window are one
    # trade), and a missing trade_seq sorts as zero. The live record refuses both (test_option_record).
    first = (DAY, DAY + 20 * MIN - 1)
    no_seq = {k: v for k, v in trade(DAY + 5000, 7, seq=3).items() if k != "trade_seq"}
    v = Venue([trade(DAY + 5000, 6, seq=1), trade(DAY + 5000, 8, seq=-1)])
    v.extra[first] = [dict(trade(DAY + 2000, 2), trade_id=None), dict(trade(DAY + 3000, 3), trade_id=None), no_seq]
    day, _ = read(v)
    nones = [t for t in day.trades if t["trade_id"] is None]
    assert len(nones) == 1 and nones[0]["timestamp"] == DAY + 3000 and day.copies_replaced == 1      # one "None", the later copy
    assert [t.get("trade_seq") for t in day.trades if t["timestamp"] == DAY + 5000] == [-1, None, 1]   # sorted as 0, between -1 and 1
    assert day.quirks == {"null trade_id": 2, "missing trade_seq": 1}
    assert set(od.QUIRKS) == {"null trade_id", "missing trade_seq"}


def test_a_trade_id_in_two_windows_is_kept_in_both_and_counted():
    v = Venue([trade(DAY + 1000, 1)])
    v.extra[(DAY + 20 * MIN, DAY + 100 * MIN - 1)] = [dict(trade(DAY + 30 * MIN, 1))]   # the same id again, stamped later, in the next window
    day, _ = read(v)
    assert [t["timestamp"] for t in day.trades] == [DAY + 1000, DAY + 30 * MIN] and day.ids_in_more_than_one_window == 1


def test_distinct_trades_of_one_millisecond_are_all_kept_in_stamp_sequence_and_id_order():
    ms = DAY + 9 * MIN
    rows = [trade(ms, 3, seq=7, inst="BTC-26FEB27-95000-P"), trade(ms, 1, seq=7, inst="BTC-26FEB27-90000-C"), trade(ms, 2, seq=5),
            trade(ms - 1, 4, seq=9)]
    day, _ = read(Venue(rows))
    assert [(t["timestamp"], t["trade_seq"], t["trade_id"]) for t in day.trades] == [
        (ms - 1, 9, "10000004"), (ms, 5, "10000002"), (ms, 7, "10000001"), (ms, 7, "10000003")]


def test_empty_pages_are_accepted_but_establish_no_coverage_and_the_window_widens():
    day, _ = read(Venue())
    assert day.trades == [] and day.coverage_established is False
    widths = [(b - a + 1) // MIN for a, b, _ in day.windows]
    assert widths == [20, 80, 320, 360, 360, 300]                          # x4 while empty, held at 6 hours, the last cut at the day's end
    assert day.empty_windows == [(a, b) for a, b, _ in day.windows] and day.empty_ms() == od.DAY_MS
    # an empty answer is an answer: it is not retried, and it is not read as "no trades" by anything but this count
    assert len(day.requests) == 6 and all(r[3] == "final: 0 row(s)" for r in day.requests)


def test_research_s_own_span_checks():
    # research's exact rule: int(min(21,600,000, max(60,000, span * min(4.0, max(0.25, 500 / max(kept, 1)))))), floating point then truncated
    assert od.FIRST_WIDTH_MS == 1_200_000
    assert od.next_width(1_200_000, 2000) == 300_000 and od.next_width(1_200_000, 600) == 1_000_000
    assert od.next_width(100_000, 900) == 60_000 and od.next_width(1_234_567, 501) == 1_232_102
    assert od.next_width(1_200_000, 0) == od.next_width(1_200_000, 1) == 4_800_000                    # empty and one-trade windows quadruple
    assert od.next_width(19_000_000, 0) == 21_600_000                                                 # up to the cap
    for span in (60_000, 1_200_000, 1_234_567, 21_600_000):
        for n in (0, 1, 7, 499, 500, 501, 999, 2000, 10**6):
            assert od.next_width(span, n) == int(min(21_600_000, max(60_000, span * min(4.0, max(0.25, 500 / max(n, 1))))))


def test_the_width_is_adapted_toward_500_trades_within_its_bounds():
    assert od.next_width(20 * MIN, 250) == 40 * MIN
    assert od.next_width(20 * MIN, 1000) == 10 * MIN
    assert od.next_width(20 * MIN, 0) == od.next_width(20 * MIN, 1) == 80 * MIN
    assert od.next_width(20 * MIN, 100_000) == 5 * MIN                     # the factor is held at 0.25
    assert od.next_width(2 * MIN, 100_000) == od.WIDTH_MIN_MS              # and the width at one minute
    assert od.next_width(5 * 3_600_000, 1) == od.WIDTH_MAX_MS              # and at six hours
    assert od.next_width(20 * MIN, 3) == 80 * MIN and isinstance(od.next_width(7 * MIN + 1, 700), int)


def test_network_errors_429_and_5xx_are_tried_seven_times_with_doubling_jittered_waits_then_the_day_is_aborted():
    fails = [OSError("reset"), (429, "{}"), (503, "{}"), (500, "{}"), TimeoutError("read"), (502, "{}"), (599, "{}")]
    v = Venue(script=fails)
    with pytest.raises(od.DayAborted, match="7 attempts failed"):
        read(v)
    assert len(v.asked) == 7
    # six failures, then an answer: the waits are 0.5, 1, 2, 4, 8, 16 s (rand 0.5: a jitter factor of exactly 1.0)
    v = Venue([trade(DAY + 1000, 1)], script=fails[:6])
    day, clock = read(v)
    assert [s for s in clock.slept if s >= 0.5] == [0.5, 1.0, 2.0, 4.0, 8.0, 16.0] and len(day.trades) == 1
    assert [r[3] for r in day.requests[:6]] == ["network error (OSError)", "HTTP 429", "HTTP 503", "HTTP 500", "network error (TimeoutError)", "HTTP 502"]
    # the cap and the jitter
    assert od.retry_wait_s(10, lambda: 0.5) == 30.0
    assert od.retry_wait_s(1, lambda: 0.0) == pytest.approx(0.35) and od.retry_wait_s(1, lambda: 0.999999) == pytest.approx(0.65, abs=1e-5)
    assert od.retry_wait_s(20, lambda: 0.999999) == pytest.approx(39.0, abs=1e-3)


@pytest.mark.parametrize("status", [400, 401, 403, 404, 410])
def test_any_other_answer_stops_the_day_at_once(status):
    v = Venue(script=[(status, '{"error": "no"}')])
    with pytest.raises(od.DayAborted, match=f"HTTP {status}"):
        read(v)
    assert len(v.asked) == 1


@pytest.mark.parametrize("body", ["not json", "[]", '{"result": {}}', '{"result": {"trades": [], "has_more": "no"}}',
                                  '{"result": {"trades": {}, "has_more": false}}'])
def test_a_page_that_cannot_be_read_stops_the_day(body):
    with pytest.raises(od.DayAborted, match="cannot be read"):
        read(Venue(script=[(200, body)]))


def test_a_failure_part_way_through_the_day_returns_nothing_and_a_new_attempt_starts_from_the_day_s_beginning():
    rows = [trade(DAY + i * 37 * MIN, i) for i in range(30)]
    v = Venue(rows, script=[None, None, (403, "{}")])                       # two windows answered, then a refusal
    with pytest.raises(od.DayAborted):
        read(v)
    v2 = Venue(rows)
    day, _ = read(v2)                                                       # a later attempt reads the whole day again
    assert v2.asked[0]["start_timestamp"] == DAY and len(day.trades) == 30


def test_at_least_a_quarter_second_passes_between_the_starts_of_two_requests():
    clock = Clock()
    v = Venue(clock=clock)
    read(v, clock)
    assert clock.slept == [0.25] * 5                                       # six requests, each answered at once
    clock = Clock()
    v = Venue(clock=clock, answer_s=0.4)                                    # answers that take longer than the gap: no wait added
    read(v, clock)
    assert clock.slept == []


def test_a_protected_window_day_is_refused_before_anything_is_asked():
    v = Venue()
    with pytest.raises(guards.IsolationError):
        read(v, start=int(datetime(2026, 12, 15, tzinfo=timezone.utc).timestamp()) * 1000)
    assert v.asked == []


def test_the_reader_is_a_specification_only_it_opens_nothing_and_nothing_calls_it():
    src = open(od.__file__).read()
    assert not re.search(r"^\s*(import|from)\s+(socket|ssl|http|urllib|requests|asyncio|websockets)\b", src, re.M)
    assert "deribit.com" not in src
    root = os.path.dirname(od.__file__)
    imports = re.compile(r"^\s*(from\s+[\w.]*\boption_days\b\s+import|import\s+[\w.]*\boption_days\b|from\s+[\w.]+\s+import\s+[^\n]*\boption_days\b)", re.M)
    users = [os.path.join(d, f) for d, _, fs in os.walk(root) for f in fs
             if f.endswith(".py") and f != "option_days.py" and imports.search(open(os.path.join(d, f)).read())]
    assert users == []
    # the live checks name it (to say they are kept apart from it) but never import it
    assert "option_days" in open(os.path.join(root, "option_record.py")).read()
