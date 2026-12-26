"""R8, the feed-hole fixture: the live chain across a hole in the record, against the frozen batch code.
R9, the day boundary: the live chain across a midnight, against the frozen passes carried from one day to the next.

RUNS ONLY IN THE ISOLATED STRATEGY ENVIRONMENT (`parity.py` calls `run`). Everything here is SYNTHETIC: the handoff's
made-up scenario played twice, two hours apart, with made-up minutes, option trades and index values in between. It
says nothing about any market and holds no observation of any exchange. Every stream keeps the handoff's day label
(2026-11-29); the frozen loaders refuse anything else.

What is checked

  1. `chain.FrozenClock` against the frozen passes themselves. For random message times (bursts inside one second,
     gaps on either side of the frozen one hour, to the nanosecond) the frozen `KalshiPass.run` and `VenuePass.run`
     must write rows for exactly the seconds the clock says they do.

  2. Four records with a hole. Each goes through the frozen batch code (`suites.scenario_core` and `scenario_rest`:
     tables, frame, value, ladder, decision, ledger) and through the live chain one second at a time. Every row the
     batch code writes must come out of the chain with all its columns equal by the handoff's rule (floats within
     1e-12 absolute or 1e-9 relative, everything else identical), EXCEPT what research could only drop in hindsight,
     which is counted and listed, never waved through:

       a. rows the chain produced inside a Kalshi hole that the batch code never wrote (the process cannot know that
          a silence will last an hour). They must all lie inside a hole the chain itself reported, and none may be
          eligible later than 5 s after the last second research kept (the frozen freshness rule);
       b. for at most 5 s after a venue's last message before such a hole the chain still counts that venue as fresh,
          where research has no row for it. Only that venue's columns, the mean flow and the decision that follows
          from it may differ, and only in those seconds;
       c. at the very end of a record the batch pass leaves its last second pending (the next day's pass finishes
          it): at most two seconds.

     Anything else is an unexplained discrepancy and fails the run. Orders are then put through the frozen arrival
     and fill code for every market in which the chain and research decided the same orders, and compared order by
     order.

  3. A negative control: one of the records again, with the hole measured the way this wrapper first measured it
     (from the second after the stream's last message, for Kalshi's rows too). That run MUST fail; if it passes, the
     records above have stopped testing anything and the whole check fails.

  4. The day boundary (`day_check`, R9). The handoff's scenario moved so that its first market closes at midnight,
     with two long-closed made-up markets in its first listing. Research's way: one frozen pass for each day, the
     state carried by the frozen `save` and `resume`. The chain's way: one second at a time through midnight. Every
     row of the Kalshi pass and of the three venues' passes must be identical, and so must the state left behind:
     which markets, books and settlement averages are still held, the frozen contract check and the market rows.
     Its negative control is the chain run without its day boundary, which must leave a different state.

  5. The ladder-hour rollover (`rollover_check`, R6 across two hourly events). The handoff's scenario, then the same
     messages 30 minutes later under new names, on the SAME connections: no hole, no reconnect, every subscription's
     sequence running on. The first two markets (closing 10:45 and 11:00) read the hourly event closing at 11:00; the
     next two (closing 11:15 and 11:30) read the one closing at 12:00, whose candles arrive from 10:56 while the
     second market still reads the 11:00 event to its close. One listing poller shows every market of both halves.
     Every row of the frozen batch code must come out of the chain, all columns equal, nothing explained away; the
     orders of all four markets go through the frozen arrival and fill code. Its negative control is the chain
     holding one hourly event's candles at a time (the newest received), which must FAIL.
"""
from __future__ import annotations

import json
import math
import random
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

SECOND = 1_000_000_000
SHIFT_S = 7200                              # the second epoch: a whole number of hours later, so that quarter hours and the hourly ladder line up
RENAME = {"SYN15M-A": "SYN15M-C", "SYN15M-B": "SYN15M-D", "SYNBTCD-H11": "SYNBTCD-H13"}
FILLER = "SYN15M-F6"                        # a made-up market with no book, open for the 15 minutes before the second epoch
FILLER_LIFE = (6300, 7200)
LISTED_AT = 1290.0                          # the filler is listed here, before any hole begins
FRESH_S = 5                                 # research.panel.FRESH_MS, in seconds
_STAMP = re.compile(r"(?<![0-9.])(1795[0-9]{9})(?![0-9.])")       # the millisecond stamps of the synthetic Kalshi messages
_STAMPS_IN = {"cfbenchmarks_value": 3, "orderbook_snapshot": 1, "orderbook_delta": 2, "trade": 2}
VENUE_KEYS = ("coinbase", "kraken", "bitstamp", "kraken_futures")
VENUE_COLUMNS = {"coinbase": ("coinbase_fresh", "coinbase_flow_30"), "kraken": ("kraken_fresh", "kraken_flow_30"), "bitstamp": ("bitstamp_fresh", "bitstamp_flow_30")}
FOLLOWS_FROM_FLOW = ("flow_30", "gate_flow", "gate_state", "gate_asked", "reason", "side", "limit_px", "quantity")


def j(obj) -> str:
    return json.dumps(obj, separators=(",", ":"))


# ------------------------------------------------------------------------------------------------- 1. the clock
class _Seconds:
    """Stands where a frozen pass keeps its rows: remembers which seconds were written."""

    def __init__(self):
        self.seen, self.n = set(), 0

    def add(self, row):
        self.seen.add(row["t_ns"] // SECOND)
        self.n += 1


def _times(rng: random.Random, start: int, long_gap: int, n: int) -> list[int]:
    """Made-up message times: mostly close together, now and then a gap near or beyond the frozen hour."""
    t, out = start + rng.randrange(SECOND), []
    edges = (0, 1, 50_000_000, 300_000_000, 300_000_001, 999_999_999)
    for _ in range(n):
        out.append(t)
        kind = rng.random()
        if kind < 0.50:
            step = rng.randrange(1, 400_000_000)                                   # inside the same second, or just into the next
        elif kind < 0.72:
            step = rng.randrange(1, 4 * SECOND)
        elif kind < 0.80:
            step = (t // SECOND + rng.randrange(1, 4)) * SECOND + rng.choice(edges) - t        # exactly on a moment, or a nanosecond past it
        elif kind < 0.93:
            step = long_gap + rng.randrange(-2 * SECOND, 2 * SECOND)               # either side of the hour
        elif kind < 0.97:
            step = (t // SECOND + 1) * SECOND + long_gap + rng.choice((-1, 0, 1, 300_000_000, 300_000_001)) - t   # the hour to the nanosecond, from a second boundary
        else:
            step = long_gap + rng.randrange(SECOND, 900 * SECOND)
        t += max(1, step)
    return out


def _predicted(clock_cls, offsets, long_gap: int, times: list[int]) -> tuple[set, int]:
    """The seconds the batch pass writes, by the clock alone: every second from its first up to the one it is pricing
    at the end, less what each hole dropped."""
    c = clock_cls(offsets, long_gap)
    spans, first, holes = [], None, 0
    for t in times:
        dropped = c.seen(t)
        if first is None:
            first = c.T
        if dropped is not None:
            spans.append((first, dropped))
            first, holes = c.T, holes + 1
    c.seen(times[-1] + 1)                                          # frozen `run` ends with advance(t_last + 1)
    spans.append((first, c.T))
    return {s for a, b in spans for s in range(a // SECOND, b // SECOND)}, holes


def clock_check(ctx, *, sequences: int = 60, messages: int = 40, seed: int = 20261220) -> dict:
    from chain import FrozenClock
    tb = ctx.tb
    rng = random.Random(seed)
    day0 = 1_795_910_400                                           # 2026-11-29T00:00:00Z, the handoff's day label
    listing = j({"markets": [{"ticker": "SYNHOLE", "event_ticker": "SYNHOLE", "open_time": "2026-11-01T00:00:00Z", "close_time": "2026-12-07T00:00:00Z"}]})
    out = {"sequences": sequences, "messages": 0, "holes_longer_than_the_frozen_hour": 0, "gaps_within_two_seconds_of_the_hour": 0,
           "kalshi_seconds_written": 0, "venue_seconds_written": 0, "sequences_that_differ": 0, "first_difference": None}
    for n in range(sequences):
        times = _times(rng, (day0 + rng.randrange(0, 3600)) * SECOND, tb.LONG_GAP_NS, messages)
        out["messages"] += len(times)
        out["gaps_within_two_seconds_of_the_hour"] += sum(abs(b - a - tb.LONG_GAP_NS) <= 2 * SECOND for a, b in zip(times, times[1:]))
        # the frozen Kalshi pass, run by its own `run`, on listing polls that keep one made-up market open throughout
        k = tb.KalshiPass("2026-11-29")
        k.rows, k.tape = _Seconds(), _Seconds()
        k.run(iter([(1, t, t, 1, 1, listing) for t in times]))
        want, holes = _predicted(FrozenClock, tb.OFFSETS_NS, tb.LONG_GAP_NS, times)
        out["kalshi_seconds_written"] += len(k.rows.seen)
        out["holes_longer_than_the_frozen_hour"] += holes
        # a frozen venue pass, by its own `run`, on messages it counts and ignores
        v = tb.VenuePass("coinbase", "2026-11-29")
        v.rows = _Seconds()
        v.run(iter([(t, t, 1, 1, '{"type":"heartbeat"}') for t in times]))
        want_v, _ = _predicted(FrozenClock, (0,), tb.LONG_GAP_NS, times)
        out["venue_seconds_written"] += len(v.rows.seen)
        if k.rows.seen != want or v.rows.seen != want_v:
            out["sequences_that_differ"] += 1
            if out["first_difference"] is None:
                out["first_difference"] = {"sequence": n, "kalshi_only_in_the_frozen_pass": sorted(k.rows.seen - want)[:5], "kalshi_only_by_the_clock": sorted(want - k.rows.seen)[:5],
                                           "venue_only_in_the_frozen_pass": sorted(v.rows.seen - want_v)[:5], "venue_only_by_the_clock": sorted(want_v - v.rows.seen)[:5]}
    out["result"] = "PASS" if out["sequences_that_differ"] == 0 and out["holes_longer_than_the_frozen_hour"] > 0 else "FAIL"
    return out


# ------------------------------------------------------------------------------------------------- 2. records with a hole
def _iso_later(stamp: str, shift_s: int = SHIFT_S) -> str:
    t = datetime.fromisoformat(stamp.replace("Z", "+00:00")) + timedelta(seconds=shift_s)
    return t.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _later_ws(raw: str, shift_s: int = SHIFT_S, rename: dict | None = None) -> str:
    """One synthetic Kalshi stream message `shift_s` later (two hours, for the second epoch): its stamps moved, its
    market renamed, nothing else touched."""
    kind = json.loads(raw)["type"]
    for old, new in (RENAME if rename is None else rename).items():
        raw = raw.replace(old, new)
    raw, n = _STAMP.subn(lambda m: str(int(m.group(1)) + shift_s * 1000), raw)
    if n != _STAMPS_IN[kind]:
        raise RuntimeError(f"a {kind} message carried {n} stamps, not {_STAMPS_IN[kind]}")
    return raw


def _later_listing(raw: str, extra: list | None = None, shift_s: int = SHIFT_S, rename: dict | None = None) -> str:
    rename = RENAME if rename is None else rename
    d = json.loads(raw)
    for m in d["markets"]:
        m["ticker"], m["event_ticker"] = rename.get(m["ticker"], m["ticker"]), rename.get(m["event_ticker"], m["event_ticker"])
        m["open_time"], m["close_time"] = _iso_later(m["open_time"], shift_s), _iso_later(m["close_time"], shift_s)
    d["markets"] = list(extra or []) + d["markets"]
    return j(d)


def _more_minutes(rows: list, until_s: int) -> list:
    """Made-up one-minute candles continuing the handoff's made-up ones (the same kind of walk, another seed)."""
    rng = random.Random(20261220_2)
    out, t, close = [], int(rows[-1][0]) + 60, float(rows[-1][4])
    while t < until_s:
        sd = 4.0e-4 * (1.0 + 0.5 * math.sin(2 * math.pi * ((t % 86400) // 900) / 96.0))
        new = round(close * math.exp(rng.gauss(0.0, sd)), 2)
        out.append([t, round(min(close, new) - 0.5, 2), round(max(close, new) + 0.5, 2), close, new])
        t, close = t + 60, new
    return out


def _more_option_trades(rows: list, until_ms: int) -> list:
    """Made-up screen trades of the same two expiries, one every four minutes, continuing the handoff's."""
    screen = [r for r in rows if r[8] is None and r[9] is None]
    e1 = min(int(r[7]) for r in screen)
    e2 = max(int(r[7]) for r in screen)
    strikes = [49000.0, 49500.0, 50000.0, 50500.0, 51000.0]
    out, i, ms = [], 1000, max(int(r[0]) for r in rows) + 240_000
    while ms < until_ms:
        k = strikes[i % 5]
        x = (k - 50000.0) / 1000.0
        out.append([ms, round(44.5 + 3.0 * x * x - 1.0 * x + 0.3 * math.sin(i), 2), round(50000.0 + 8.0 * math.sin(i / 7.0), 2), round(0.5 + (i % 4) * 0.5, 1), k, k >= 50000.0,
                    "buy" if i % 2 == 0 else "sell", e1, None, None])
        if i % 3 == 1:
            k2 = strikes[(i + 2) % 5]
            out.append([ms + 45_000, round(46.5 + 2.5 * x * x - 0.8 * x, 2), round(50000.0 + 8.0 * math.sin(i / 7.0), 2), 1.0, k2, k2 >= 50000.0, "sell" if i % 2 == 0 else "buy", e2, None, None])
        i, ms = i + 1, ms + 240_000
    return out


def _index_of(raw: str) -> float:
    return float(json.loads(json.loads(raw)["msg"]["data"])["value"])


def two_epochs(inp: dict, *, cut: float | None = None, cut_streams: tuple = (), filler_ticks_to: int | None = None, until: float | None = None) -> dict:
    """The handoff's scenario, then the same messages two hours later on new connections and under new names.

    `cut`, `cut_streams`: these streams lose every first-epoch message received after `cut` (seconds after t0).
    `filler_ticks_to`: the Kalshi stream goes on after the first epoch with one made-up index value a second, up to
    the one stamped at this second (received 0.3 s later), so that the hole before the second epoch has a chosen length.
    `until`: nothing received after this is kept (the second epoch cut short to save time)."""
    t0_s = int(inp["t0_ns"]) // SECOND
    t0_ms = t0_s * 1000
    day = next(iter(inp["option_trades"]))
    keep = lambda key, rows: [r for r in rows if not (key in cut_streams and cut is not None and r[0] > cut)]      # noqa: E731
    late = lambda rows: [r for r in rows if until is None or r[0] <= until]                                        # noqa: E731
    out = {"note": inp["note"], "what": "the handoff's made-up scenario twice, two hours apart, with a hole between: for the feed-hole check only",
           "t0_ns": inp["t0_ns"], "t0": inp["t0"]}
    # the venues
    for key in VENUE_KEYS:
        first = keep(key, inp[key])
        out[key] = first + late([[at + SHIFT_S, conn + 2, raw] for at, conn, raw in inp[key]])
    # Kalshi's stream
    ws = keep("kalshi_ws", inp["kalshi_ws"])
    if filler_ticks_to is not None:
        ticks = [(at, raw) for at, _, raw in inp["kalshi_ws"] if '"cfbenchmarks_value"' in raw]
        seq = max(json.loads(raw)["seq"] for _, raw in ticks)
        last_n = max(round(at - 0.3) for at, _ in ticks if abs(at - 0.3 - round(at - 0.3)) < 1e-9)
        v0, v1 = _index_of(max(ticks)[1]), _index_of(min(ticks)[1])
        for n in range(last_n + 1, filler_ticks_to + 1):
            seq += 1
            ms = t0_ms + n * 1000
            value = round(v0 + (v1 - v0) * (n - last_n) / (filler_ticks_to - last_n) + 3.0 * math.sin(2 * math.pi * n / 97.0), 2)
            ws.append([n + 0.30, 1, j({"type": "cfbenchmarks_value", "sid": 1, "seq": seq, "msg": {"index_id": "SYNIDX", "received_at": ms,
                                                                                                    "data": j({"type": "value", "id": "SYNIDX", "time": ms, "value": value})}, "sending_ts_ms": ms})])
    out["kalshi_ws"] = ws + late([[at + SHIFT_S, 2, _later_ws(raw)] for at, _, raw in inp["kalshi_ws"]])
    # the listing: the filler market is listed before any hole; a result that the hole swallowed is shown by the first poll afterwards
    iso = lambda s: datetime.fromtimestamp(t0_s + s, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")              # noqa: E731
    filler = {"ticker": FILLER, "event_ticker": FILLER, "open_time": iso(FILLER_LIFE[0]), "close_time": iso(FILLER_LIFE[1]), "status": "active",
              "floor_strike": None, "result": "", "expiration_value": ""}
    rest = keep("kalshi_rest", inp["kalshi_rest"])
    lost = [m for row in inp["kalshi_rest"] if row not in rest for m in json.loads(row[2])["markets"] if m.get("result")]
    later = [[at + SHIFT_S, 2, _later_listing(raw, extra=lost if n == 0 else None)] for n, (at, _, raw) in enumerate(inp["kalshi_rest"])]
    out["kalshi_rest"] = sorted(rest + [[LISTED_AT, 1, j({"markets": [filler]})]] + late(later), key=lambda r: r[0])
    out["daily_check"] = {"markets": inp["daily_check"]["markets"] + [{"ticker": RENAME[m["ticker"]], "why_not": []} for m in inp["daily_check"]["markets"]]
                          + [{"ticker": FILLER, "why_not": []}]}
    # slow inputs, to the end of the second epoch
    out["spot_minutes"] = inp["spot_minutes"] + _more_minutes(inp["spot_minutes"], t0_s + SHIFT_S + 2100)
    out["option_trades"] = {day: sorted(inp["option_trades"][day] + _more_option_trades(inp["option_trades"][day], (t0_s + SHIFT_S + 2100) * 1000), key=lambda r: r[0])}
    # the hourly ladder of the second epoch
    listing2 = []
    for m in inp["ladder_listing"]:
        m2 = dict(m)
        for old, new in RENAME.items():
            m2["event_ticker"], m2["ticker"] = m2["event_ticker"].replace(old, new), m2["ticker"].replace(old, new)
        m2["open_time"], m2["close_time"] = _iso_later(m["open_time"]), _iso_later(m["close_time"])
        listing2.append(m2)
    out["ladder_listing"] = inp["ladder_listing"] + listing2
    out["ladder_candles"] = dict(inp["ladder_candles"])
    for event, rows in inp["ladder_candles"].items():
        moved = []
        for r in rows:
            r2 = json.loads(json.dumps(r))
            r2["ticker"], r2["end_period_ts"] = r2["ticker"].replace(event, RENAME[event]), int(r2["end_period_ts"]) + SHIFT_S
            if until is None or r2["end_period_ts"] - t0_s <= until:
                moved.append(r2)
        out["ladder_candles"][RENAME[event]] = moved
    return out


VARIANTS = (
    {"key": "all_streams", "name": "every stream lost in the middle of a market for 95 minutes",
     "what": "at 10:52:21.5 the whole record stops, while the second market is deciding an order every second; it resumes at 12:27:35. The frozen passes write nothing in between.",
     "build": {"cut": 1341.5, "cut_streams": ("kalshi_ws", "kalshi_rest", "coinbase", "kraken", "bitstamp", "kraken_futures")}, "kalshi_holes": 1},
    {"key": "two_venues", "name": "Kraken and Bitstamp lost in the middle of a market; the rest goes on to the end of the hour",
     "what": "at 10:52:21.5 Kraken and Bitstamp stop, while the second market is deciding an order every second; Kalshi and Coinbase go on to 11:00:18; everything resumes at 12:27:35.",
     "build": {"cut": 1341.5, "cut_streams": ("kraken", "bitstamp"), "until": SHIFT_S + 482.0}, "kalshi_holes": 1},
    {"key": "just_over_the_hour", "name": "a Kalshi hole 0.3 s longer than the frozen hour",
     "what": "the index goes on alone to the value stamped 11:27:40; the stream resumes 3600.3 s after the second the frozen pass was pricing: it begins again and drops what lies between.",
     "build": {"filler_ticks_to": 3460, "until": SHIFT_S + 482.0}, "kalshi_holes": 1},
    {"key": "just_under_the_hour", "name": "a Kalshi hole 0.7 s shorter than the frozen hour",
     "what": "the same with one more index value: 3599.3 s. The frozen pass does NOT begin again: it writes a row for every second of the silence, and so must the chain.",
     "build": {"filler_ticks_to": 3461, "until": SHIFT_S + 482.0}, "kalshi_holes": 0},
)


def _batch(ctx, inp: dict, tag: str) -> tuple[dict, dict]:
    """The frozen batch code on a record: {(ticker, second): row}, and the reference ledgers."""
    from strategy_a_reference import suites
    core = suites.scenario_core(ctx, inp, f"hole_{tag}")
    rest = suites.scenario_rest(ctx, inp, core)
    cols = suites.clean(suites._columns(core["frame"], core, rest))
    rows = {}
    for i in range(len(cols["ticker"])):
        row = {name: ([c[i] for c in v] if name == "trailing_means" else v[i]) for name, v in cols.items()}
        rows[(row["ticker"], row["t_s"])] = row
    return rows, rest["ledgers"]


def _differences(batch: dict, live: dict, same) -> list:
    """(second, ticker, column, research, chain) for every value outside the handoff's tolerance."""
    out = []
    for key, row in batch.items():
        rec = live.get(key)
        if rec is None:
            continue
        for name, exp in row.items():
            parts = [(f"{name}[{k}]", exp[k], rec[name][k]) for k in range(5)] if name == "trailing_means" else [(name, exp, rec.get(name))]
            for label, e, g in parts:
                if not same(e, g)[0]:
                    out.append((key[1], key[0], label, e, g))
    return sorted(out, key=lambda d: (d[0], d[1], d[2]))


def run_variant(ctx, inp: dict, spec: dict, parity, cache: dict | None = None) -> dict:
    """`parity` is the module that calls this (its `run_chain`, `fills`, `compare_ledger`, `same` and `VARIANTS`).
    `cache` keeps a record and what the frozen batch code made of it, for the negative control."""
    from strategy_a_reference import suites
    t0_s = int(inp["t0_ns"]) // SECOND
    cache = {} if cache is None else cache
    if spec["key"] not in cache:
        rec2 = two_epochs(inp, **spec["build"])
        cache[spec["key"]] = (rec2,) + _batch(ctx, rec2, spec["key"])
    rec2, batch, ledgers = cache[spec["key"]]
    recs, ch, ev = parity.run_chain(ctx, rec2)
    live = {(r["ticker"], r["t_s"]): r for r in recs}
    res = {"name": spec["name"], "what": spec["what"], "rows_from_the_frozen_batch_code": len(batch), "rows_from_the_chain": len(live),
           "columns_compared": sum(5 if c == "trailing_means" else 1 for c in next(iter(batch.values()))) if batch else 0}
    problems = []
    # ---- the holes the chain reported, against what the frozen batch code actually wrote
    k_holes = [list(h) for h in ch.kalshi_holes]
    v_holes = {name: [list(h) for h in hs] for name, hs in ch.venue_holes.items() if hs}
    res["holes_reported_by_the_chain"] = {"kalshi": [[b - t0_s, e - t0_s] for b, e in k_holes], **{name: [[b - t0_s, e - t0_s] for b, e in hs] for name, hs in v_holes.items()}}
    res["hole_lengths_s"] = {"kalshi": [e - b for b, e in k_holes], **{name: [e - b for b, e in hs] for name, hs in v_holes.items()}}
    if len(k_holes) != spec["kalshi_holes"]:
        problems.append(f"the chain reported {len(k_holes)} Kalshi hole(s); this record has {spec['kalshi_holes']} longer than the frozen hour")
    in_hole = lambda s: any(b <= s < e for b, e in k_holes)                                    # noqa: E731
    inside = sorted(k for k in batch if in_hole(k[1]))
    if inside:
        problems.append(f"research has {len(inside)} row(s) inside a hole the chain reported, the first at second {inside[0][1] - t0_s} of the record")
    missing = sorted(k for k in batch if k not in live)
    res["rows_research_has_and_the_chain_does_not"] = len(missing)
    if missing:
        problems.append(f"the chain gave no row for {len(missing)} row(s) of research, the first {missing[0][0]} at second {missing[0][1] - t0_s} of the record")
    # ---- column by column
    diffs = _differences(batch, live, parity.same)
    window = {name: {s for b, _ in hs for s in range(b, b + FRESH_S)} for name, hs in v_holes.items()}            # the seconds a silent venue still counted as fresh
    explained, unexplained = [], []
    for d in diffs:
        venues = [name for name, secs in window.items() if d[0] in secs]
        allowed = set(FOLLOWS_FROM_FLOW) | {c for name in venues for c in VENUE_COLUMNS.get(name, ())}
        (explained if venues and d[2] in allowed else unexplained).append(d)
    res["values_compared"] = (len(batch) - len(missing)) * res["columns_compared"]
    res["values_outside_tolerance"] = len(diffs)
    res["unexplained"] = {"values": len(unexplained), "earliest": None if not unexplained else
                          {"second_of_the_record": unexplained[0][0] - t0_s, "ticker": unexplained[0][1], "column": unexplained[0][2], "research": unexplained[0][3], "chain": unexplained[0][4]}}
    if unexplained:
        problems.append(f"{len(unexplained)} value(s) differ outside what a hole explains")
    secs = sorted({d[0] for d in explained})
    orders = sorted({(d[0], d[1]) for d in explained if d[2] == "side"})
    res["explained_a_venue_still_counted_as_fresh"] = {
        "values": len(explained), "seconds_of_the_record": [s - t0_s for s in secs], "columns": sorted({d[2] for d in explained}),
        "longest_run_after_a_venues_last_row_s": max((s - b + 1 for name, hs in v_holes.items() for b, _ in hs for s in secs if b <= s < b + FRESH_S), default=0),
        "decisions_that_differ": [{"second_of_the_record": s - t0_s, "ticker": t, "second": live[(t, s)]["second"], "research": [batch[(t, s)]["reason"], batch[(t, s)]["side"], batch[(t, s)]["limit_px"]],
                                   "chain": [live[(t, s)]["reason"], live[(t, s)]["side"], live[(t, s)]["limit_px"]]} for s, t in orders]}
    # ---- rows only the chain has
    last = max(k[1] for k in batch)
    only = sorted((k for k in live if k not in batch), key=lambda k: (k[1], k[0]))
    after_end = [k for k in only if k[1] > last]
    held = [k for k in only if k[1] <= last and in_hole(k[1])]
    stray = [k for k in only if k[1] <= last and not in_hole(k[1])]
    if stray:
        problems.append(f"the chain wrote {len(stray)} row(s) research does not have, outside any hole, the first {stray[0][0]} at second {stray[0][1] - t0_s} of the record")
    if len({k[1] for k in after_end}) > 2:
        problems.append(f"the chain wrote rows for {len({k[1] for k in after_end})} seconds after the batch record's last")
    begin_of = lambda s: next(b for b, e in k_holes if b <= s < e)                             # noqa: E731
    eligible = [k for k in held if live[k]["eligible"]]
    decided = [k for k in held if live[k]["side"] is not None]
    reach = max((k[1] - begin_of(k[1]) for k in eligible), default=None)
    if reach is not None and reach > FRESH_S:
        problems.append(f"a row inside a hole was still eligible {reach} s after the last second research kept")
    res["explained_rows_inside_a_hole"] = {
        "rows": len(held), "by_market": {t: sum(1 for k in held if k[0] == t) for t in sorted({k[0] for k in held})}, "eligible": len(eligible),
        "eligible_at_most_this_many_s_after_the_first_dropped_second": reach, "orders_the_chain_decided_there": len(decided),
        "those_orders": [{"second_of_the_record": k[1] - t0_s, "ticker": k[0], "second": live[k]["second"], "side": live[k]["side"], "limit_px": live[k]["limit_px"]} for k in decided][:50]}
    res["explained_rows_after_the_record_ends"] = {"rows": len(after_end), "seconds": len({k[1] for k in after_end})}
    # ---- what stands after the first hole (the point of the check)
    first_resume = min((e for _, e in k_holes), default=None)
    if first_resume is not None:
        after = [k for k in batch if k[1] >= first_resume]
        res["after_the_hole"] = {"rows_compared": len(after), "markets": sorted({k[0] for k in after}), "orders_decided_by_research": sum(batch[k]["side"] is not None for k in after),
                                 "orders_decided_by_the_chain": sum(live[k]["side"] is not None for k in after if k in live),
                                 "rows_by_trailing_windows_taken_from_the_index": {str(n): sum(batch[k]["short_windows_from_the_index"] == n for k in after) for n in (0, 1, 2)},
                                 "rows_with_the_control_value_S0": sum(batch[k]["S0"] is not None for k in after)}
    res["chain_counts"] = dict(ch.counts)
    # ---- orders through the frozen arrival and fill code, market by market, where the same orders were decided
    want = {}
    for k, row in batch.items():
        if row["side"] is not None:
            want.setdefault(k[0], []).append((row["second"], row["side"], row["limit_px"]))
    got = {}
    for r in recs:
        if r["side"] is not None:
            got.setdefault(r["ticker"], []).append((r["second"], r["side"], r["limit_px"]))
    same_orders = sorted(t for t in set(want) | set(got) if sorted(want.get(t, [])) == sorted(got.get(t, [])))
    res["fills"] = {"markets_with_the_same_orders": same_orders,
                    "markets_left_out": {t: f"research decided {len(want.get(t, []))} order(s), the chain {len(got.get(t, []))}: the ledgers are not comparable" for t in sorted((set(want) | set(got)) - set(same_orders))}}
    if same_orders:
        mine = parity.fills(ctx, ch, ev, recs, f"hole_{spec['key']}")
        for name, variant in parity.VARIANTS:
            df = ledgers[name]
            exp = suites.clean(suites._ledger(df[df["ticker"].isin(same_orders)].reset_index(drop=True)))
            c = parity.compare_ledger(exp, [r for r in mine[variant] if r["ticker"] in same_orders], recs)
            res["fills"][name] = c
            if c["earliest_divergence"] is not None:
                problems.append(f"the ledger '{name}' differs")
    res["problems"] = problems
    res["result"] = "PASS" if not problems else "FAIL"
    return res


def negative_control(ctx, inp: dict, parity, cache: dict, key: str = "just_over_the_hour") -> dict:
    """The record `key` once more with the hole measured from the second after the stream's last message for Kalshi's
    rows too (this wrapper's first rule, one second out at the frozen hour). It must FAIL."""
    import chain
    good = chain.FrozenClock

    class EarlierRule(good):
        def __init__(self, offsets, long_gap):
            super().__init__((0,), long_gap)

    chain.FrozenClock = EarlierRule
    try:
        r = run_variant(ctx, inp, next(s for s in VARIANTS if s["key"] == key), parity, cache)
    finally:
        chain.FrozenClock = good
    return {"record": r["name"], "changed": "the hole measured from the second after the stream's last message, for Kalshi's rows too", "must": "FAIL", "did": r["result"],
            "problems_it_raised": r["problems"], "unexplained_values": r["unexplained"]["values"], "earliest": r["unexplained"]["earliest"],
            "result": "PASS" if r["result"] == "FAIL" else "FAIL"}


# ------------------------------------------------------------------------------------------------- 4. the day boundary (R9)
DAY_SHIFT_S = 47_700                        # 13 h 15 min: the scenario's first market then closes at 2026-11-30T00:00:00Z
VENUES3 = ("coinbase", "kraken", "bitstamp")


class _Rows:
    """Stands where a frozen pass keeps its rows: keeps every row whole."""

    def __init__(self):
        self.rows, self.n = [], 0

    def add(self, row):
        self.rows.append(dict(row))
        self.n += 1


def _alike(a, b) -> bool:
    """Identical, with a missing number equal to a missing number."""
    if isinstance(a, float) and isinstance(b, float) and a != a and b != b:
        return True
    return type(a) is type(b) and a == b


def _book_state(b) -> dict:
    return {name: getattr(b, name) for name in b.__slots__}


def _pass_state(p) -> dict:
    """What a Kalshi pass still holds, in a form two passes can be compared by. Not the second it stopped at: the
    batch pass stops with its stream's last message, the chain goes on with the clock."""
    return {"markets": {t: {name: getattr(m, name) for name in m.__slots__} for t, m in p.markets.items()},
            "books": {t: _book_state(b) for t, b in p.books.items()}, "settle": dict(p.settle), "fin60": dict(p.fin60),
            "contract": p.contract_check(), "market_rows": p.market_rows(),
            "connection_index_and_totals": (p.conn, dict(p.seq), p.idx, p.idx_ms, p.idx_t, p.acc_close, p.acc_n, str(p.acc_sum), p.c_idx_n, p.c_idx_r2, p.c_reconnect)}


def day_record(inp: dict) -> dict:
    """The handoff's made-up scenario 13 h 15 min later, so that its first market closes at midnight, with two made-up
    markets that closed long before in its first listing: one exactly two days before that midnight (research's carry
    keeps it) and one a quarter of an hour earlier (research's carry leaves it behind)."""
    t0_s = int(inp["t0_ns"]) // SECOND + DAY_SHIFT_S
    midnight = (t0_s // 86_400 + 1) * 86_400
    iso = lambda s: datetime.fromtimestamp(s, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")                      # noqa: E731
    old = [{"ticker": name, "event_ticker": name, "open_time": iso(close - 900), "close_time": iso(close), "status": "finalized",
            "floor_strike": 50000.0, "result": "yes", "expiration_value": "50010.00"}
           for name, close in (("SYN15M-OLD-KEPT", midnight - 2 * 86_400), ("SYN15M-OLD-LEFT", midnight - 2 * 86_400 - 900))]
    out = {"t0_ns": t0_s * SECOND, "midnight_s": midnight, "old": [m["ticker"] for m in old]}
    out["kalshi_ws"] = [[at, conn, _later_ws(raw, DAY_SHIFT_S, {})] for at, conn, raw in inp["kalshi_ws"]]
    out["kalshi_rest"] = [[at, conn, _later_listing(raw, old if n == 0 else None, DAY_SHIFT_S, {})] for n, (at, conn, raw) in enumerate(inp["kalshi_rest"])]
    for name in VENUES3:
        out[name] = [list(r) for r in inp[name]]
    return out


def _plant(p, midnight: int) -> None:
    """Made-up settlement averages of long ago, in a pass before it runs: one the carry keeps, one it leaves."""
    for boundary in (midnight - 2 * 86_400, midnight - 2 * 86_400 - 900):
        p.settle[boundary] = ("50000.125", 60, (boundary - 1) * SECOND)
        p.fin60[boundary] = ("50000.13", boundary * SECOND)


def _day_run(ctx, rec: dict, parity, *, boundary: bool = True):
    """The chain through the record's midnight. Its frozen Kalshi pass keeps its rows whole for the comparison."""
    from chain import LiveChain
    ch = LiveChain(ctx, label="day check")
    ch.kalshi.rows = _Rows()
    _plant(ch.kalshi, rec["midnight_s"])
    if not boundary:
        ch._new_day = lambda t: None
    ev = parity.streams(rec)
    venue_rows = {name: {} for name in VENUES3}
    i = 0
    for t in range(-(-ev[0][0] // SECOND), ev[-1][0] // SECOND + 1):
        while i < len(ev) and ev[i][0] <= t * SECOND:
            ns, _, _, kind, conn, raw = ev[i]
            if kind == "kalshi":
                ch.on_kalshi(ns, ns, conn, raw)
            elif kind == "kalshi_rest":
                ch.on_kalshi(ns, ns, conn, raw, rest=True)
            else:
                ch.on_venue(kind, ns, ns, conn, raw)
            i += 1
        ch.tick(t)
        for name in VENUES3:
            venue_rows[name][t] = ch.vrows[name].get(t)
    return ch, ev, venue_rows


def day_check(ctx, inp: dict, parity) -> dict:
    tb = ctx.tb
    rec = day_record(inp)
    midnight = rec["midnight_s"]
    cut = midnight * SECOND
    days = [datetime.fromtimestamp(s, tz=timezone.utc).strftime("%Y-%m-%d") for s in (midnight - 1, midnight)]
    scratch = Path(ctx.scratch("day_check"))
    ev = parity.streams(rec)
    out = {"what": "the chain across a midnight against the frozen passes carried from one day to the next (frozen save / resume), on a SYNTHETIC record; says nothing about any market",
           "midnight": days[1] + "T00:00:00Z", "messages": len(ev), "messages_after_midnight": sum(e[0] >= cut for e in ev)}
    problems = []
    # ---- research's way: a pass for each day
    kalshi = [(0 if kind == "kalshi" else 1, ns, ns, conn, 1, raw) for ns, _, _, kind, conn, raw in ev if kind in ("kalshi", "kalshi_rest")]
    p1 = tb.KalshiPass(days[0])
    p1.rows, p1.tape = _Rows(), _Rows()
    _plant(p1, midnight)
    p1.run(iter(e for e in kalshi if e[1] < cut))
    held_before = sorted(p1.markets)
    p1.save(scratch / "kalshi.pkl")
    p2 = tb.KalshiPass.resume(scratch / "kalshi.pkl", days[1])
    p2.rows, p2.tape = _Rows(), _Rows()
    p2.run(iter(e for e in kalshi if e[1] >= cut))
    want = {(r["ticker"], r["t_ns"]): r for r in p1.rows.rows + p2.rows.rows}
    venue_want = {}
    for name in VENUES3:
        mine = [(ns, ns, conn, 1, raw) for ns, _, _, kind, conn, raw in ev if kind == name]
        v1 = tb.VenuePass(name, days[0])
        v1.rows = _Rows()
        v1.run(iter(e for e in mine if e[0] < cut))
        v1.save(scratch / f"{name}.pkl")
        v2 = tb.VenuePass.resume(scratch / f"{name}.pkl", name, days[1])
        v2.rows = _Rows()
        v2.run(iter(e for e in mine if e[0] >= cut))
        venue_want[name] = {r["t_ns"] // SECOND: (r.get("ready"), r.get("age_book_ms"), r.get("bid_px"), r.get("ask_px"), r["c_vol"], r["c_vol_buy"]) for r in v1.rows.rows + v2.rows.rows}
    # ---- the chain's way
    ch, _, venue_got = _day_run(ctx, rec, parity)
    got = {(r["ticker"], r["t_ns"]): r for r in ch.kalshi.rows.rows}
    differ = []
    for key, row in want.items():
        mine = got.get(key)
        if mine is None:
            differ.append((key[1], key[0], "(the whole row)", "a row", None))
            continue
        for name in sorted(set(row) | set(mine)):
            if not _alike(row.get(name), mine.get(name)):
                differ.append((key[1], key[0], name, row.get(name), mine.get(name)))
    differ.sort(key=lambda d: (d[0], d[1], d[2]))
    last = max(k[1] for k in want)
    only = [k for k in got if k not in want]
    out["kalshi"] = {"rows_from_the_frozen_two_day_carry": len(want), "rows_from_the_chain": len(got), "rows_after_midnight": sum(k[1] >= cut for k in want),
                     "columns_in_a_row": len(next(iter(want.values()))), "values_that_differ": len(differ),
                     "earliest": None if not differ else {"t_ns": differ[0][0], "ticker": differ[0][1], "column": differ[0][2], "research": differ[0][3], "chain": differ[0][4]},
                     "rows_only_in_the_chain": len(only), "of_those_after_the_frozen_record_ends": sum(k[1] > last for k in only)}
    if differ:
        problems.append(f"{len(differ)} value(s) of the Kalshi rows differ")
    if any(k[1] <= last for k in only) or len({k[1] for k in only}) > 2:
        problems.append("the chain wrote Kalshi rows the frozen passes did not, beyond the record's pending last seconds")
    if not any(k[1] >= cut for k in want):
        problems.append("the record has no rows after midnight: the check tests nothing")
    out["venues"] = {}
    for name in VENUES3:
        bad = sorted(s for s, row in venue_want[name].items() if not all(_alike(a, b) for a, b in zip(row, venue_got[name].get(s) or (object(),) * 6)))
        out["venues"][name] = {"seconds_from_the_frozen_two_day_carry": len(venue_want[name]), "seconds_after_midnight": sum(s >= midnight for s in venue_want[name]),
                               "seconds_that_differ": len(bad), "earliest": bad[0] if bad else None}
        if bad:
            problems.append(f"{name}: {len(bad)} second(s) differ")
    # ---- the state left behind
    a, b = _pass_state(p2), _pass_state(ch.kalshi)
    same = {name: a[name] == b[name] for name in a}
    out["state"] = {"markets_held_before_midnight": held_before, "markets_held_by_research_afterwards": sorted(p2.markets), "markets_held_by_the_chain_afterwards": sorted(ch.kalshi.markets),
                    "left_behind": sorted(set(held_before) - set(p2.markets)), "settlement_averages_kept": sorted(p2.settle), "identical": same,
                    "day_boundaries_the_chain_applied": ch.counts["day_boundaries"],
                    "second_each_pass_stopped_at": {"research": p2.T // SECOND, "chain": ch.kalshi.T // SECOND, "note": "not compared: the batch pass stops with its stream's last message"}}
    if not all(same.values()):
        problems.append("the state left behind differs: " + ", ".join(name for name, ok in same.items() if not ok))
    if rec["old"][1] in p2.markets or rec["old"][0] not in p2.markets or (midnight - 2 * 86_400 - 900) in p2.settle or (midnight - 2 * 86_400) not in p2.settle:
        problems.append("the frozen carry did not keep and leave what this record was built to show")
    if ch.counts["day_boundaries"] != 1:
        problems.append(f"the chain applied {ch.counts['day_boundaries']} day boundaries, not one")
    # ---- negative control: without the day boundary the state must differ
    ch0, _, _ = _day_run(ctx, rec, parity, boundary=False)
    b0 = _pass_state(ch0.kalshi)
    differs = [name for name in a if a[name] != b0[name]]
    out["negative_control"] = {"changed": "the chain run without its day boundary", "must": "FAIL", "did": "FAIL" if differs else "PASS", "state_that_differs": differs,
                               "markets_still_held": sorted(set(ch0.kalshi.markets) - set(p2.markets))}
    if not differs:
        problems.append("the negative control passed: the check tests nothing")
    out["problems"] = problems
    out["result"] = "PASS" if not problems else "FAIL"
    return out


# ------------------------------------------------------------------------------------------ 5. the ladder-hour rollover
ROLL_S = 1800                               # the second half: half an hour later, its markets closing at 11:15 and 11:30
ROLL_RENAME = {"SYN15M-A": "SYN15M-C", "SYN15M-B": "SYN15M-D", "SYNBTCD-H11": "SYNBTCD-H12"}
ROLL_CLOSE = "2026-11-29T12:00:00Z"         # the event the second half reads: the next hourly close at or after 11:15 and 11:30
ROLL_CUT = -145.0 + ROLL_S                  # the second half's first receipt (s after t0); the first half's streams end before it
ROLL_KEEP = "SYN15M-B"                      # ... except this market's book and trades, which go on to its close at 11:00


def _roll_kalshi_ws(inp: dict) -> list:
    """ONE connection: the second market's book and trades go on to its close; the index, and the next two markets,
    come from the second half from ROLL_CUT on. Every subscription's seq is renumbered in receipt order, so that it
    runs on without a gap or a repeat."""
    first = []
    for at, _, raw in inp["kalshi_ws"]:
        d = json.loads(raw)
        keep = d["type"] in ("orderbook_snapshot", "orderbook_delta", "trade") and d["msg"].get("market_ticker") == ROLL_KEEP
        if at < ROLL_CUT or keep:
            first.append((at, 0, d["seq"], raw))
    second = [(at + ROLL_S, 1, json.loads(raw)["seq"], _later_ws(raw, ROLL_S, ROLL_RENAME)) for at, _, raw in inp["kalshi_ws"]]
    seq, out = {}, []
    for at, _, _, raw in sorted(first + second, key=lambda r: (r[0], r[1], r[2])):
        d = json.loads(raw)
        seq[d["sid"]] = seq.get(d["sid"], 0) + 1
        d["seq"] = seq[d["sid"]]
        out.append([at, 1, j(d)])
    return out


def _roll_venue(rows: list, key: str) -> list:
    """The venue's connections go on: the second half's first connection is the first half's last (no reconnect at
    the cut; a reconnect inside the second half is the handoff's own). The second half opens with the venue's own
    book snapshot on the open connection. Kraken futures' book seq runs on (its ticker messages carry none)."""
    first = [r for r in rows if r[0] < ROLL_CUT]
    last = max(c for _, c, _ in first)
    remap = {c: last + i for i, c in enumerate(sorted({c for _, c, _ in rows}))}
    second = [[at + ROLL_S, remap[c], raw] for at, c, raw in rows]
    if key == "kraken_futures":
        n = max(json.loads(raw).get("seq", 0) for _, _, raw in first)
        for r in second:
            d = json.loads(r[2])
            if "seq" in d:
                n += 1
                d["seq"] = n
                r[2] = j(d)
    return first + second


def _roll_rest(inp: dict) -> list:
    """One listing poller: at each poll of either half, every market of both halves as last shown at or before it
    (so a result appears no earlier than the handoff's own poll showed it)."""
    first = [(at, json.loads(raw)["markets"]) for at, _, raw in inp["kalshi_rest"]]
    second = [(at + ROLL_S, json.loads(_later_listing(raw, None, ROLL_S, ROLL_RENAME))["markets"]) for at, _, raw in inp["kalshi_rest"]]
    out = []
    for t in sorted({at for at, _ in first} | {at for at, _ in second}):
        seen = {}
        for half in (first, second):
            last = [ms for at, ms in half if at <= t][-1:]
            for m in (last[0] if last else []):
                seen[m["ticker"]] = m
        out.append([t, 1, j({"markets": list(seen.values())})])
    return out


def rollover(inp: dict) -> dict:
    """The rollover record (section 5): SYNTHETIC, the handoff's day label kept."""
    t0_s = int(inp["t0_ns"]) // SECOND
    day = next(iter(inp["option_trades"]))
    out = {"note": inp["note"], "what": "the handoff's made-up scenario, then the same 30 minutes later on the same connections: for the ladder-hour rollover check only",
           "t0_ns": inp["t0_ns"], "t0": inp["t0"]}
    for key in VENUE_KEYS:
        out[key] = _roll_venue(inp[key], key)
    out["kalshi_ws"] = _roll_kalshi_ws(inp)
    out["kalshi_rest"] = _roll_rest(inp)
    out["daily_check"] = {"markets": inp["daily_check"]["markets"] + [{"ticker": ROLL_RENAME[m["ticker"]], "why_not": []} for m in inp["daily_check"]["markets"]]}
    out["spot_minutes"] = inp["spot_minutes"] + _more_minutes(inp["spot_minutes"], t0_s + ROLL_S + 2100)
    out["option_trades"] = {day: sorted(inp["option_trades"][day] + _more_option_trades(inp["option_trades"][day], (t0_s + ROLL_S + 2100) * 1000), key=lambda r: r[0])}
    (old_event,) = inp["ladder_candles"]
    new_event = ROLL_RENAME[old_event]
    listing2 = []
    for m in inp["ladder_listing"]:
        m2 = dict(m)
        m2["event_ticker"], m2["ticker"] = m2["event_ticker"].replace(old_event, new_event), m2["ticker"].replace(old_event, new_event)
        m2["open_time"], m2["close_time"] = _iso_later(m["open_time"], ROLL_S), ROLL_CLOSE
        listing2.append(m2)
    out["ladder_listing"] = inp["ladder_listing"] + listing2
    moved = []
    for r in inp["ladder_candles"][old_event]:
        r2 = json.loads(json.dumps(r))
        r2["ticker"], r2["end_period_ts"] = r2["ticker"].replace(old_event, new_event), int(r2["end_period_ts"]) + ROLL_S
        moved.append(r2)
    out["ladder_candles"] = {old_event: inp["ladder_candles"][old_event], new_event: moved}
    return out


ROLL_SPEC = {"key": "rollover", "name": "a clean ladder-hour rollover",
             "what": "four markets one after another, the first two on the hourly event closing at 11:00 and the next two on the one closing at "
                     "12:00, with no hole and no reconnect: the 12:00 event's candles arrive from 10:56 while the second market reads the 11:00 event to its close",
             "build": {}, "kalshi_holes": 0}


def _one_event_at_a_time(good):
    """The negative control's chain: after each write it forgets every event but the newest one received."""
    def write(self, t):
        good(self, t)
        have = sorted(ev for ev, held in self.candles.items() if any(rec <= t for rec, _ in held.values()))
        for ev in have[:-1]:
            path = Path(self._candle_dir) / f"{ev}.parquet"
            if path.exists():
                path.unlink()
            self._candle_written.pop(ev, None)
    return write


def rollover_check(ctx, inp: dict, parity) -> dict:
    """Section 5: the rollover record through the frozen batch code and through the chain, compared as the hole
    records are (`run_variant`: no hole is expected and nothing may be explained away), plus what each market read
    from the hourly ladder and the negative control."""
    import chain
    rec = rollover(inp)
    cache = {ROLL_SPEC["key"]: (rec,) + _batch(ctx, rec, ROLL_SPEC["key"])}
    res = run_variant(ctx, inp, ROLL_SPEC, parity, cache)
    batch = cache[ROLL_SPEC["key"]][1]
    t0_s = int(inp["t0_ns"]) // SECOND
    reads = {}
    for (ticker, s), row in sorted(batch.items(), key=lambda kv: (kv[0][1], kv[0][0])):
        d = reads.setdefault(ticker, {"rows": 0, "hourly_closes_read_s_after_t0": set(), "minute_read_at_the_first_row_s_after_t0": row["minute_read_end_s"] - t0_s,
                                      "first_row_s_after_t0": s - t0_s, "rows_with_a_ladder_value": 0, "orders": 0})
        d["rows"] += 1
        d["hourly_closes_read_s_after_t0"].add(row["hourly_close_s"] - t0_s)
        d["rows_with_a_ladder_value"] += bool(row["has_ladder"])
        d["orders"] += row["side"] is not None
    for d in reads.values():
        d["hourly_closes_read_s_after_t0"] = sorted(d["hourly_closes_read_s_after_t0"])
    res["what_each_market_read"] = reads
    want = {"SYN15M-A": [1800], "SYN15M-B": [1800], "SYN15M-C": [5400], "SYN15M-D": [5400]}
    got = {t: d["hourly_closes_read_s_after_t0"] for t, d in reads.items()}
    if got != want:
        res["problems"].append(f"the hourly events read are {got}, not {want}")
    good = chain.LiveChain._write_candles
    chain.LiveChain._write_candles = _one_event_at_a_time(good)
    try:
        neg = run_variant(ctx, inp, ROLL_SPEC, parity, cache)
    finally:
        chain.LiveChain._write_candles = good
    res["negative_control"] = {"changed": "the chain holds one hourly event's candles at a time (the newest received)", "must": "FAIL", "did": neg["result"],
                               "problems_it_raised": neg["problems"], "unexplained_values": neg["unexplained"]["values"], "earliest": neg["unexplained"]["earliest"],
                               "result": "PASS" if neg["result"] == "FAIL" else "FAIL"}
    if neg["result"] != "FAIL":
        res["problems"].append("the negative control passed: the rollover record has stopped testing the two events held at once")
    res["result"] = "PASS" if not res["problems"] else "FAIL"
    return res


def rollover_fixture(ctx, inp: dict, expected: dict, parity) -> dict:
    """The rollover record and what the frozen batch code made of it, in the shape of the handoff's expected output
    (markets, per-second columns, the registered one-second ledger), for the engine's own test of the same record
    through the series run (tests/test_ladder_rollover.py). `expected` is the handoff's own (its markets)."""
    from strategy_a_reference import suites
    rec = rollover(inp)
    core = suites.scenario_core(ctx, rec, "hole_rollover_fixture")
    rest = suites.scenario_rest(ctx, rec, core)
    cols = suites.clean(suites._columns(core["frame"], core, rest))
    markets = dict(expected["markets"])
    for old, new in ROLL_RENAME.items():
        if old in markets:
            m = dict(markets[old])
            m["open_ns"], m["close_ns"] = m["open_ns"] + ROLL_S * SECOND, m["close_ns"] + ROLL_S * SECOND
            markets[new] = m
    out = {"markets": markets, "per_second": cols, "ledgers": {parity.PRIMARY: suites.clean(suites._ledger(rest["ledgers"][parity.PRIMARY]))},
           "orders_decided": sum(x is not None for x in cols["side"])}
    return {"what": "SYNTHETIC: the ladder-hour rollover record and the frozen batch code's output for it; says nothing about any market", "record": rec, "expected": out}


def run(ctx, inp: dict, parity, *, quick: bool = False) -> dict:
    out = {"what": "the live chain across holes in the record, against the frozen batch code, on SYNTHETIC records; says nothing about any market",
           "frozen_clock": clock_check(ctx, sequences=40 if quick else 300), "records": [], "negative_control": None, "ladder_hour_rollover": None}
    if not quick:
        cache = {}
        for spec in VARIANTS:
            out["records"].append(run_variant(ctx, inp, spec, parity, cache))
        out["negative_control"] = negative_control(ctx, inp, parity, cache)
        out["ladder_hour_rollover"] = rollover_check(ctx, inp, parity)
    out["complete"] = not quick
    out["result"] = "PASS" if (out["frozen_clock"]["result"] == "PASS" and all(r["result"] == "PASS" for r in out["records"])
                               and (quick or (out["negative_control"]["result"] == "PASS" and out["ladder_hour_rollover"]["result"] == "PASS"))) else "FAIL"
    return out
