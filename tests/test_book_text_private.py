"""Prompt 26, item 2 (PRIVATE): what the FROZEN fill reader makes of Kalshi's book text, shape by shape.

Skipped where the handoff, its approval or the strategy environment is absent (CI has none of them). The reader is the
approved handoff's own code (e014 tape and book states) in the isolated strategy process; nothing of it is changed,
and it is asked through the same `simulate` request a run uses. The stream is the fixture's (tests/btc_world.py): one
INVENTED market, a book that stands still at 0.48 / 0.48 with a size two cents deeper changing every two seconds, an
index tick a second. Nothing here is a market, a recording or a result.

 1. The four combinations (compact or spaced text, each change stamped or not) and two more text controls: only a
    compact text whose changes carry the exchange's stamp `msg.ts_ms` is readable. In every case the reader was handed
    exactly the text received (the digests agree), so what it could not read is the text's shape and never a change
    made on the way.
 2. The same through `pilot_run.frozen_simulation` with orders, both sides: on the positive text the frozen code
    reads the book and fills at its price; on a spaced text every order's outcome is UNKNOWN ("unavailable"), which
    the launch criteria do not count. This is Prompt 25's discrepancy at its source.
 3. Controls on the positive text: a break in the numbering (no book until the next snapshot), the same with fresh
    books asked for and received, a recovery snapshot without `sending_ts_ms`, a reconnection.
 4. What the frozen reader does NOT judge. A book that fell silent stays readable to it, and a crossed book is read
    as it stands: the frozen code has no "stale" and no "crossed" state. Staleness is the ENGINE's to flag (the hub's
    health, and the gates' zero tolerance for a second on an unhealthy feed), and both are shown beside the reader's
    answer on the same messages.
 5. The feed diagnostic's verdict (`feed_check.frozen_reading`) with the real reader on a part of a market, for each
    of the above.

The expected stretches of seconds are derived in the comments from the frozen reader's own rules (docs/
LAUNCH_CRITERIA.md, "What reaches the frozen book reader"); none is a number copied from a run without a reason."""
from __future__ import annotations

import glob
import json
import os
import re
import types
from decimal import Decimal as D

import pytest

import btc_world as bw
import qkit
from test_feed_reading import Feed
from vtime import MS, NS, VTime

from kalshi_trading import qualify
from kalshi_trading.modes import feed_check as fc
from kalshi_trading.modes import pilot_live, pilot_run
from kalshi_trading.strategy_a import client, live, sources

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ART = os.path.join(ROOT, "artifacts")
HAVE = (bool(glob.glob(os.path.join(ROOT, "artifacts", "IMPORT_RECORD-*.json")))
        and os.path.exists(os.path.join(ROOT, "artifacts", "PARITY_VERIFIED.json"))
        and os.path.exists(os.path.join(ROOT, ".venv-strategy", "bin", "python")))
pytestmark = pytest.mark.skipif(not HAVE, reason="the private handoff, its approval or the strategy environment is not present")

OPEN = 1_813_100_400                               # invented: a quarter-hour in June 2027, far from every protected date
assert OPEN % 900 == 0
TICKER = bw.btc15(OPEN + 900)
MARKET = {"ticker": TICKER, "open_ts": OPEN * 1000, "close_ts": (OPEN + 900) * 1000}
WHOLE = (OPEN - 30, OPEN + 930)                    # from 30 s before the open to 30 s after the close
TAPE = ("events", "changes", "changes_applied", "snapshots", "reconnections", "sequence_gaps", "changes_without_a_stamp",
        "stamps_running_backwards", "slow_path")


class Crossed(bw.KalshiWs):
    """A CONTROL: a book whose YES bid (0.60) is above the YES ask its NO bid implies (1 - 0.60 = 0.40)."""

    def book(self, ticker):
        return {"yes": [(D("0.0100"), D("50.00")), (D("0.6000"), D("10.00"))], "no": [(D("0.0100"), D("50.00")), (D("0.6000"), D("10.00"))]}


def one(text: str = "kalshi", *, span=WHOLE, lost=(), fresh_books_at: int | None = None, conn: int = 1, quiet=None, cls=bw.KalshiWs) -> list:
    """The rows `[receipt ns, wall ns, connection, text]` of one connection of the fixture's exchange, subscribed at
    `span[0]` to the index and to the market's book, as a run's record would hold them.

    `lost`: seconds whose book changes the exchange numbered and sent and that never arrived (a break in the numbering).
    `fresh_books_at`: the second in which the client's `get_snapshot` is answered. `quiet`: (from, to) seconds in which
    the exchange sent nothing at all."""
    vt = VTime(span[0] * NS)
    w = bw.World(vt, book_text=text)
    if quiet:
        w.down["kalshi"] = [quiet]
    ws = cls(w, "kalshi", sources.KALSHI_WS_HOST, "/", {})
    due, n = [], 0

    def add(items):
        nonlocal n
        for at, item in items:
            n += 1
            due.append((at, n, item))
    add(ws._answer(ws, json.dumps({"id": 1, "cmd": "subscribe", "params": dict(sources.KALSHI_INDEX_COMMAND)})))
    add(ws._answer(ws, json.dumps({"id": 2, "cmd": "subscribe", "params": {"channels": ["orderbook_delta"], "market_tickers": [TICKER]}})))
    add(ws._script(ws, span[0] * NS, span[1] * NS))
    if fresh_books_at is not None:
        vt.set(fresh_books_at * NS + 500 * MS)
        add(ws._answer(ws, json.dumps({"id": 3, "cmd": "update_subscription", "params": {
            "action": "get_snapshot", "sids": [ws.sids["orderbook_delta"]], "market_tickers": [TICKER]}})))
    rows = []
    for at, _, item in sorted(due, key=lambda x: (x[0], x[1])):
        raw = item() if callable(item) else item             # numbered when it is sent, in the order of sending
        if at // NS in lost and raw.startswith('{"type":"orderbook_delta"'):
            continue
        rows.append([at, at, conn, raw])
    return rows


@pytest.fixture(scope="module")
def core():
    c = client.Core(ART, repo_root=ROOT, use="offline-replay")
    yield c
    c.close()


def read(core, rows, orders=()) -> tuple[dict, dict, dict]:
    answer = core.worker.request({"op": "simulate", "ws": rows, "orders": {TICKER: [list(o) for o in orders]},
                                  "markets": {TICKER: [OPEN * NS, (OPEN + 900) * NS]}}, timeout=300)
    assert answer["text"] == client.text_digest(r[3] for r in rows)      # handed over exactly as it stands in the record
    return answer["book"][TICKER], {k: answer["tape"].get(k) for k in TAPE}, answer


def counts(*, changes=480, applied=480, snapshots=1, slow=0, unstamped=0, gaps=0, reconnections=0, events=1443) -> dict:
    return {"events": events, "changes": changes, "changes_applied": applied, "snapshots": snapshots, "reconnections": reconnections,
            "sequence_gaps": gaps, "changes_without_a_stamp": unstamped, "stamps_running_backwards": 0, "slow_path": slow}


# ------------------------------------------------------------------------------------------------ 1. the text's shape
# A market of 900 s: 480 changes (one in every even second from 30 s before the open to 30 s after the close), one
# snapshot, 960 index ticks and two answers to the subscriptions: 1,443 messages. 898 seconds are scheduled.
ALL_READABLE, NONE_READABLE = [[0, 897, "ok"]], [[0, 897, "unavailable"]]
SHAPES = {
    # the positive shape: every change matched by the frozen reader's own pattern, the snapshot found
    "kalshi": (ALL_READABLE, counts()),
    # the same messages with a space after each colon and comma: the snapshot is never found (the reader looks for the
    # literal `"market_ticker":"`), so the book is never ready and no change is applied, stamped though each is
    "spaced": (NONE_READABLE, counts(applied=0, snapshots=0, slow=480)),
    # compact with the envelope's keys in another order: the pattern does not match, the slower whole-message parse
    # reads the same values, and the book is as readable as the positive shape's
    "reordered": (ALL_READABLE, counts(slow=480)),
    # compact, no `ts_ms`: the snapshot is found, and the first change without the exchange's stamp takes the book
    # away again; no stamp is put in its place (not `sending_ts_ms`, not the receipt)
    "unstamped": (NONE_READABLE, counts(applied=0, unstamped=480, slow=480)),
    "spaced-unstamped": (NONE_READABLE, counts(applied=0, snapshots=0, unstamped=480, slow=480)),
}


@pytest.mark.parametrize("text", list(SHAPES))
def test_only_a_compact_text_whose_changes_carry_the_exchanges_stamp_is_readable_by_the_frozen_reader(core, text):
    runs, tape = SHAPES[text]
    rows = one(text)
    assert len(rows) == 1443
    book, got, _ = read(core, rows)
    assert book["runs"] == runs and got == tape
    assert (book["seconds"], book["first_second"], book["last_second"], book["arrival"]) == (898, 0, 897, "one second")
    assert book["ok"] == (898 if runs is ALL_READABLE else 0) and book["unavailable"] == 898 - book["ok"] and book["closed"] == 0
    assert book["first_not_ok"] == (None if runs is ALL_READABLE else {"second": 0, "state": "unavailable"})


def test_the_four_combinations_side_by_side(core):
    """compact or spaced, each change stamped or not: one of the four is readable."""
    readable = {(compact, stamped): read(core, one(text))[0]["ok"]
                for (compact, stamped), text in {(True, True): "kalshi", (False, True): "spaced", (True, False): "unstamped",
                                                 (False, False): "spaced-unstamped"}.items()}
    assert readable == {(True, True): 898, (False, True): 0, (True, False): 0, (False, False): 0}


def test_a_stamp_that_is_not_a_number_fails_the_reader_and_leaves_no_ledger(core):
    rows = one("bad-stamp")
    with pytest.raises(client.WorkerFault, match="invalid literal for int"):
        core.worker.request({"op": "simulate", "ws": rows, "orders": {TICKER: []}, "markets": {TICKER: [OPEN * NS, (OPEN + 900) * NS]}}, timeout=300)
    # the process is still there for the next market, and `frozen_simulation` raises rather than hand back a ledger
    assert read(core, one())[0]["ok"] == 898
    with pytest.raises(client.WorkerFault):
        pilot_run.frozen_simulation(core, rows, MARKET, [])


def test_the_text_is_what_differs_between_the_shapes_and_nothing_else():
    """The controls carry the same books, numbers and times as the positive text: parsed, they are the same messages."""
    base = [json.loads(r[3]) for r in one("kalshi")]
    assert [json.loads(r[3]) for r in one("spaced")] == base == [json.loads(r[3]) for r in one("reordered")]
    bare = [json.loads(r[3]) for r in one("unstamped")]
    for a, b in zip(base, bare, strict=True):
        if a.get("type") == "orderbook_delta":
            assert {k: v for k, v in a["msg"].items() if k not in ("ts", "ts_ms")} == b["msg"] and "ts_ms" not in b["msg"] and "ts_ms" in a["msg"]
        else:
            assert a == b
    first = next(r[3] for r in one("kalshi") if r[3].startswith('{"type":"orderbook_delta"'))
    assert re.fullmatch(r'\{"type":"orderbook_delta","sid":\d+,"seq":\d+,"msg":\{"market_ticker":"[^"]+","market_id":"[^"]+","clock":\d+,'
                        r'"price_dollars":"0\.4600","delta_fp":"-?1\.00","side":"yes","ts":"[^"]+","ts_ms":\d+\},"sending_ts_ms":\d+\}', first)


# ------------------------------------------------------------------------------------------------ 2. with orders
def order(second: int, side: str, limit: str):
    return types.SimpleNamespace(side=side, ts=(OPEN + second) * 1000, limit=D(limit), count=D("1"))


ORDERS = [order(100, "yes", "0.5500"), order(101, "no", "0.5500"), order(102, "yes", "0.4500"), order(103, "no", "0.3500")]


def test_on_the_positive_text_the_frozen_code_reads_the_book_for_each_order_and_fills_at_its_price_on_both_sides(core):
    out = pilot_run.frozen_simulation(core, one(), MARKET, ORDERS)
    assert out.text == {"messages": 1443, "same_as_received": True} and out.book["runs"] == ALL_READABLE
    got = [(o["side"], o["status"], o["frozen_status"], o["filled"], o["avg_price"], o["shown"], o["blocked"]) for o in out.values()]
    # the book: YES bids 0.46 x40 and 0.48 x100, NO bids the same, so either side is offered at 0.52 (x100) and 0.54 (x40)
    assert got == [("yes", "filled", "ok", "1", "0.52", "140", "0"),        # a YES buy up to 0.55 takes one at 0.52; 140 stood within its limit
                   ("no", "filled", "ok", "1", "0.52", "140", "0"),         # and a NO buy the same, from the YES bids
                   ("yes", "missed", "ok", "0", None, "0", "0"),            # a limit below the offer: a READABLE no-fill, which is a miss
                   ("no", "missed", "ok", "0", None, "0", "0")]
    tally = qualify.frozen_orders(out, len(ORDERS))
    assert (tally["attempted"], tally["readable"], tally["filled"], tally["readable_no_fill"], tally["unavailable"]) == (4, 4, 2, 2, 0)


def test_on_a_spaced_text_every_orders_outcome_is_unknown_and_the_launch_criteria_count_none_of_it(core):
    """Prompt 25's discrepancy at its source: the same market and the same orders in a spaced text."""
    out = pilot_run.frozen_simulation(core, one("spaced"), MARKET, ORDERS)
    assert out.text == {"messages": 1443, "same_as_received": True}         # nothing changed the text on the way: the shape is the exchange's
    assert out.book["runs"] == NONE_READABLE
    assert [(o["status"], o["frozen_status"], o["filled"], o["avg_price"]) for o in out.values()] == [("unavailable", "unavailable", "0", None)] * 4
    tally = qualify.frozen_orders(out, len(ORDERS))
    assert (tally["attempted"], tally["readable"], tally["unavailable"], tally["filled"], tally["readable_no_fill"]) == (4, 0, 4, 0, 0)
    for phase in ("observe", "paper"):
        m = {"ticker": "KXBTC15M-Q", "phase": phase, "open_ts": MARKET["open_ts"], "close_ts": MARKET["close_ts"]}
        cov = qkit.coverage(m)
        book = qualify.frozen_book(out, cov.expected)
        m["qualification"] = (qualify.evidence(phase, cov, book) if phase == "observe" else qualify.evidence(
            phase, cov, book, orders=tally, decisions={"unit": "seconds decided by the paper run", "decided": 900, "on_scheduled_seconds": 898,
                                                       "abstained": 894, "with_a_side": 4, "orders_given_to_the_frozen_code": 4,
                                                       "not_given_because_research_would_have_had_no_row": 0}))
        parts = [part for part, _ in qualify.judge(m, phase)]
        assert parts == (["book"] if phase == "observe" else ["book", "orders"]), parts


# ------------------------------------------------------------------------------------------------ 3. breaks and recovery
# The frozen reader prices the arrival of an order decided at second s (one second later, at s + 1) once it has seen a
# change stamped at or after that arrival while the book was known. Changes are stamped 55 ms before their receipt at
# 100 ms into each even second, so the change of second 198 (stamped 198.045) is the last to price anything before a
# loss that follows it: the arrival at 198.000 (second 197). Second 198's arrival (199.000) is never priced.
def test_a_break_in_the_numbering_leaves_the_frozen_reader_without_a_book_until_the_next_snapshot(core):
    rows = one(lost=range(OPEN + 200, OPEN + 204))                         # the changes of seconds 200 and 202 never arrive
    book, tape, _ = read(core, rows)
    assert len(rows) == 1441 and tape == counts(events=1441, changes=478, applied=115, gaps=1)       # 115: the changes up to second 198
    assert book["runs"] == [[0, 197, "ok"], [198, 897, "unavailable"]]     # no snapshot ever follows: unknown to the end
    assert book["first_not_ok"] == {"second": 198, "state": "unavailable"}


def test_fresh_books_after_a_break_make_it_readable_again_from_the_snapshot_on(core):
    rows = one(lost=range(OPEN + 200, OPEN + 204), fresh_books_at=OPEN + 260)
    book, tape, _ = read(core, rows)
    # the snapshot is sent at 260.460 (40 ms before its receipt at 260.500): the first arrival after it is 261.000, second 260
    assert book["runs"] == [[0, 197, "ok"], [198, 259, "unavailable"], [260, 897, "ok"]]
    assert tape == counts(events=1442, changes=478, applied=449, snapshots=2, gaps=1)      # 449 = 115 before the break + 334 after the snapshot
    # the documentation calls a snapshot's `sending_ts_ms` optional: without it the frozen reader times the snapshot by
    # the latest change stamp it has seen (never by the receipt), and the answer here is the same
    bare, n = [list(r) for r in rows], 0
    for r in bare:
        if r[3].startswith('{"type":"orderbook_snapshot"'):
            n += 1
            if n == 2:
                r[3] = re.sub(r',"sending_ts_ms":\d+', "", r[3])
                assert "sending_ts_ms" not in r[3]
    book2, tape2, _ = read(core, bare)
    assert book2["runs"] == book["runs"] and tape2 == tape


def test_a_reconnection_is_a_loss_until_the_new_connections_snapshot(core):
    rows = one(span=(OPEN - 30, OPEN + 400)) + one(span=(OPEN + 430, OPEN + 930), conn=2)       # nothing for 30 s, then a new connection
    book, tape, _ = read(core, rows)
    # connection 1's last change is second 398's: arrivals up to 398.000 (second 397) are priced. Connection 2's
    # snapshot is sent at 429.960: the first arrival after it is 430.000, second 429.
    assert book["runs"] == [[0, 397, "ok"], [398, 428, "unavailable"], [429, 897, "ok"]]
    assert tape == counts(events=1401, changes=465, applied=465, snapshots=2, reconnections=1)


# ------------------------------------------------------------------------------------------------ 4. what it does not judge
def test_a_silent_book_stays_readable_to_the_frozen_reader_and_it_is_the_engine_that_calls_the_feed_unhealthy(core):
    rows = one(quiet=(OPEN + 500, OPEN + 560))                             # a minute of nothing at all; the numbering is unbroken
    book, tape, _ = read(core, rows)
    assert book["runs"] == ALL_READABLE and tape == counts(events=1353, changes=450, applied=450)    # no "stale" state exists there
    # The same messages at the engine: the hub's health, read each second as a run reads it.
    hub = live.RawHub(max_silence_ms={"kalshi": live.PILOT_SILENCE_MS["kalshi"]}, options_required=False)
    silent, i = [], 0
    for s in range(OPEN, OPEN + 600):
        while i < len(rows) and rows[i][0] < (s + 1) * NS:
            hub.on_raw("kalshi", rows[i][3], rows[i][0], rows[i][1], rows[i][2])
            i += 1
        h = hub.status((s + 1) * 1000)
        if not h.ok:
            assert h.reason.startswith("kalshi: silent for "), h.reason
            silent.append(s - OPEN)
    # the last message before the silence is second 499's (received 499.100); the limit is 5 s, so the health is bad
    # from the check at 505.000 (second 504) until a message arrives again in second 560
    assert live.PILOT_SILENCE_MS["kalshi"] == 5_000 and silent == list(range(504, 560))
    # ... and a market with even one such second is not counted by either gate, whatever the frozen reader read
    for faults in (pilot_live._market_faults, pilot_live._observed_faults):
        said = faults({"result_known": True, "inputs": {"seen_from_open": True, "seconds_the_feed_was_unhealthy": len(silent)}})
        assert "56 second(s) on an unhealthy feed" in said


def test_a_crossed_book_is_read_as_it_stands_the_frozen_code_has_no_crossed_state(core):
    """A CONTROL that records a limit of the frozen reader, not a protection: it prices a crossed book like any other.
    An exchange's own book cannot stay crossed, so a crossed book in the stream means lost or wrong messages; what
    guards against those is the numbering check above (and, for the hourly ladder's quotes, the engine's own
    "crossed" state, which the rule does not count: tests/test_ladder.py)."""
    out = pilot_run.frozen_simulation(core, one(cls=Crossed), MARKET, ORDERS)
    assert out.book["runs"] == ALL_READABLE and out.text["same_as_received"] is True
    # YES bid 0.60 and NO bid 0.60: each side is "offered" at 0.40, below its own bid, and the frozen code fills there
    assert [(o["side"], o["status"], o["filled"], o["avg_price"], o["shown"]) for o in out.values()] == [
        ("yes", "filled", "1", "0.4", "10"), ("no", "filled", "1", "0.4", "10"), ("yes", "filled", "1", "0.4", "10"), ("no", "missed", "0", None, "0")]
    assert live.QUOTE_STATES == ("two-sided", "no bid", "no ask", "empty", "crossed")      # where the engine does have the state: the ladder


# ------------------------------------------------------------------------------------------------ 5. the diagnostic's verdict
def sample(rows, *, connections: int = 1) -> Feed:
    """The diagnostic's tally fed with `rows` as its observer is fed (receipt stamps and all), following the market."""
    f = Feed(start_s=rows[0][0] // NS)
    seen = 0
    for at, wall, conn, raw in rows:
        while seen < conn:
            f.t.observe("kalshi", "connected", None, at, wall)
            seen += 1
        f.t.observe("kalshi", "raw", raw, at, wall)
    f.t.markets = {TICKER: (MARKET["open_ts"], MARKET["close_ts"])}
    assert [r[3] for r in f.t.sample["rows"]] == [r[3] for r in rows] and all(a[3] is b[3] for a, b in zip(f.t.sample["rows"], rows, strict=True))
    return f


PART = (OPEN + 100, OPEN + 300)                    # what a 200-second check that began 100 s into a market would receive


def reading(rows) -> dict:
    return fc.frozen_reading(sample(rows).t, fc.frozen_reader(ART, ROOT))


def test_the_diagnostic_reads_a_part_of_a_market_with_the_real_frozen_reader_and_says_readable():
    r = reading(one(span=PART))
    # the snapshot arrives at 100.000 and the last change is second 298's (stamped 298.045): seconds 102 to 294 are asked
    assert (r["verdict"], r["seconds_expected_readable"], r["of_them_readable"], r["first_expected_second_not_readable"]) == ("readable", 193, 193, None)
    assert r["text_handed_to_the_reader_is_the_text_received"] is True
    assert r["frozen_tape"]["snapshots"] == 1 and r["frozen_tape"]["changes"] == r["frozen_tape"]["changes_applied"] == 100
    assert r["frozen_tape"]["slow_path"] == 0 and r["frozen_tape"]["changes_without_a_stamp"] == 0
    m = r["markets"][0]
    assert (m["market"], m["first_readable_second"], m["last_readable_second"], m["scheduled_seconds"]) == (1, 99, 299, 898)
    assert TICKER not in json.dumps(r) and "made-up" not in json.dumps(r)   # counts and seconds only: no market named, no message shown


@pytest.mark.parametrize("text, why", [
    ("spaced", "193 of the 193 seconds the sample should make readable were not; the frozen tape found 0 of the 1 snapshot(s) received"),
    ("spaced-unstamped", "100 book change(s) in the sample carried no valid exchange stamp (msg.ts_ms)"),
    ("unstamped", "100 book change(s) in the sample carried no valid exchange stamp (msg.ts_ms)"),
    ("bad-stamp", "the frozen reader failed on the text as it was received (WorkerFault"),
])
def test_the_diagnostic_says_not_readable_for_each_text_the_frozen_reader_cannot_use(text, why):
    r = reading(one(text, span=PART))
    assert r["verdict"] == "not readable" and why in r["why"], r["why"]


def test_the_diagnostic_says_readable_for_a_reordered_text_and_shows_the_slow_path():
    r = reading(one("reordered", span=PART))
    assert r["verdict"] == "readable" and r["frozen_tape"]["slow_path"] == 100 and r["of_them_readable"] == 193


def test_the_diagnostic_says_interrupted_for_a_break_and_readable_again_only_where_the_reader_is():
    lost = range(OPEN + 200, OPEN + 204)
    r = reading(one(span=PART, lost=lost))
    assert r["verdict"] == "interrupted" and r["frozen_tape"]["sequence_gaps"] == 1
    assert (r["seconds_expected_readable"], r["of_them_readable"]) == (193, 96)            # seconds 102 to 197
    assert r["first_expected_second_not_readable"] == {"market": 1, "second": 198, "state": "unavailable"}
    r = reading(one(span=PART, lost=lost, fresh_books_at=OPEN + 260))
    assert r["verdict"] == "interrupted" and (r["seconds_expected_readable"], r["of_them_readable"]) == (193, 131)   # 102..197 and 260..294
    r = reading(one(span=(OPEN + 100, OPEN + 200)) + one(span=(OPEN + 230, OPEN + 330), conn=2))
    assert r["verdict"] == "interrupted" and r["frozen_tape"]["reconnections"] == 1 and r["sample"]["connections"] == 2
