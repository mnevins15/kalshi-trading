"""The variance clock on the engine's spot-minute record, studied: DEVELOPMENT ONLY, on MADE-UP minutes.

RUNS ONLY IN THE ISOLATED STRATEGY ENVIRONMENT (no network; the handoff's code is read, never changed):

    .venv-strategy/bin/python -I -B src/kalshi_trading/strategy_a/clock_study.py --artifact artifacts/strategy-a-<digest> \
        --venue venue.json --record spot-minutes.db --instants 1789776030,1789862399 --load-days 64 --out report.json

`venue.json` is a made-up venue's complete candle history (`modes/backfill_demo.py`): {"minutes": [[t, low, high, open,
close], ...], "absent": [...]}, every stamp before research's seal so that the FROZEN loader can read it. `record` is
the engine's spot-minute file after the backfill mode has filled it from that venue.

What is compared, at each instant (a made-up "now"):

  reference   the frozen `e018.clock.load_minutes`, `build` and `profiles` on the venue's COMPLETE history, as research
              ran them: rows only for minutes the venue has.
  handed      the live chain (`chain.LiveChain.add_minutes`, `_clock_at`: replacement R1) on exactly the rows the
              record hands a new strategy process: `load_days` whole days before today, from a UTC midnight.

They must agree on everything a second of that UTC day, up to the instant, reads (`struct.level_features` in the
reference): the seasonal factor of the second's own minute, the five trailing means of the deseasonalized squared
return at the last minute that had CLOSED (for the first minute of a day, yesterday's last), and today's seasonal
table for both day types. An instant at a day's last second covers all 1,440 minutes of the day. Agreement there is
what "the rolling seasonal calculation is handled correctly" means for this engine: the frozen code does the
calculation, and the record's part is to hand it whole days, in UTC, stamped at each minute's first second, one row
a minute, the venue's own. The tolerance is relative only (1e-9): the means are of the order of 1e-7, so an absolute
tolerance would hide a difference in the fifth digit, which is the size of the effect the study is there to find.

Also, each reported and judged:
  rolling     ONE chain started at the first instant and then given only the minutes that closed since, as a process
              that runs through midnights is: equal to a fresh start at every later instant;
  pruning     a chain that held more days than the clock reads drops the oldest at a midnight (R9): unchanged values;
  duplicates  the same rows handed twice, the second time in reverse order: unchanged values;
  alignment   NEGATIVE CONTROL: the same candles stamped with the END of their minute must NOT agree. If they did, the
              comparison could not see a one-minute shift.

And reported without a judgement (made-up numbers; they show the mechanism only):
  the minute  the clock started from the 63 whole days WITHOUT the minute before them (the oldest day then has no
              first return): the size of what the record's `history` means by "the minute before the first day";
  fewer days  the clock started from the last 7, 14, 28, 42 and 56 whole days in place of 63;
  a hole      23 whole days without a row, ending seven days before today, as the protected window will lie in
              January 2027: read as the live chain reads it (empty days, counted as days) and as the frozen loader
              would read the same files (the days are not there, so it reaches 23 days further back);
  a minute    one minute missing three days back (no seven-day mean, so no value, for seven days) and twenty days back;
  a revision  a process that was given the candles as they were before the venue revised them.

Not a wrapper file: nothing here is on the path of a decision.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import sqlite3
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
RTOL = 1e-9                                 # relative only: see the note on the tolerance above
DAY_S = 86_400
FEWER = (7, 14, 28, 42, 56)
GRID_TO_CLOSE = (840.0, 600.0, 300.0, 120.0)
GRID_NEED_BP = (-8.0, -3.0, 0.0, 3.0, 8.0)
SYNTHETIC = "DEVELOPMENT ONLY: made-up minutes. It shows the mechanism and says nothing about any market"


def attach(artifact: str):
    root = Path(artifact).resolve()
    sys.path.insert(0, str(HERE))
    sys.path.insert(0, str(root / "reference"))
    from strategy_a_reference import suites
    return suites.Context()


def _hash(rows) -> str:
    return hashlib.sha256(json.dumps(rows).encode()).hexdigest()


class Study:
    def __init__(self, ctx, venue: dict, record: str, load_days: int):
        import numpy as np
        import pandas as pd
        self.np, self.pd, self.ctx, self.load_days = np, pd, ctx, load_days
        self.venue = [list(r) for r in venue["minutes"]]
        self.db = sqlite3.connect(f"file:{record}?mode=ro", uri=True)
        self.ref = self._frozen(self.venue, "complete")

    # ---- the frozen clock as research ran it: files of candles, rows only for minutes the venue has
    def _frozen(self, rows, name: str) -> dict:
        np, pd, clock = self.np, self.pd, self.ctx.clock
        folder = self.ctx.scratch(f"clock_study_{name}")
        for old in folder.glob("*.parquet"):
            old.unlink()
        pd.DataFrame(rows, columns=["t", "low", "high", "open", "close"]).astype({"t": "int64"}).to_parquet(folder / "minutes.parquet")
        m = clock.load_minutes(str(folder))
        b = clock.build(m, "b")
        days, table = clock.profiles(m, "b")
        return {"t": m["t"].to_numpy(), "s": b["s"], "means": b["means"], "days": list(days), "table": table}

    # ---- the live chain on rows handed to it
    def _chain(self, rows, received_s: int):
        from chain import LiveChain
        c = LiveChain(self.ctx, label="study")
        c.add_minutes(rows, received_s=received_s)
        return c

    def _live(self, chain, now: int) -> dict:
        clk = chain._clock_at(now)
        return {"t": clk["m"]["t"].to_numpy(), "s": clk["s"], "means": clk["means"], "days": list(clk["days"]), "table": clk["table"]}

    def handed(self, now: int) -> list:
        """The rows `store.MinuteStore.load(load_from(now), now // 60 * 60)` hands a new process (the same two lines)."""
        first = (now // DAY_S - self.load_days) * DAY_S
        return [list(r) for r in self.db.execute("SELECT t, low, high, open, close FROM minutes WHERE t >= ? AND t < ? ORDER BY t", (first, now // 60 * 60))]

    # ---- comparing two results over what the seconds of today, up to `now`, read
    def _at(self, res: dict, stamps):
        """Row numbers of `stamps` in a result, and which of them it holds."""
        np = self.np
        i = np.searchsorted(res["t"], stamps)
        ok = i < len(res["t"])
        ok[ok] &= res["t"][i[ok]] == stamps[ok]
        return i, ok

    def compare(self, a: dict, b: dict, now: int) -> dict:
        np = self.np
        cur, day0 = now // 60 * 60, now // DAY_S * DAY_S
        own = np.arange(day0, cur + 60, 60, dtype=np.int64)        # a second's own minute: the seasonal factor it reads
        closed = own - 60                                          # the last minute that had closed: the means it reads
        (ia, oka), (ib, okb) = self._at(a, own), self._at(b, own)
        (ja, pka), (jb, pkb) = self._at(a, closed), self._at(b, closed)
        ok = oka & okb & pka & pkb
        out = {"minutes_compared": int(ok.sum()), "minutes_in_only_one": int((~ok).sum())}
        worst = 0.0
        bad = 0
        for name, x, y in (("seasonal_factor", a["s"][ia[ok]], b["s"][ib[ok]]), ("trailing_means", a["means"][ja[ok]], b["means"][jb[ok]])):
            both_nan = np.isnan(x) & np.isnan(y)
            close = np.isclose(x, y, rtol=RTOL, atol=0.0) | both_nan
            rows_bad = (~close).reshape(len(close), -1).any(axis=1)
            out[name + "_minutes_that_differ"] = int(rows_bad.sum())
            with np.errstate(invalid="ignore", divide="ignore"):
                rel = np.abs(x - y) / np.abs(y)
            rel = rel[np.isfinite(rel)]
            out[name + "_largest_relative_difference"] = float(rel.max()) if len(rel) else 0.0
            out[name + "_with_a_value"] = int(np.isfinite(x).reshape(len(x), -1).all(axis=1).sum())
            bad += int(rows_bad.sum())
            worst = max(worst, out[name + "_largest_relative_difference"])
        today = time.strftime("%Y-%m-%d", time.gmtime(now))
        ta, tb = a["table"][a["days"].index(today)], b["table"][b["days"].index(today)]
        out["todays_table_cells_that_differ"] = int((~np.isclose(ta, tb, rtol=RTOL, atol=0.0)).sum())
        out["equal"] = bad == 0 and out["todays_table_cells_that_differ"] == 0 and out["minutes_in_only_one"] == 0
        out["largest_relative_difference"] = worst
        return out

    # ---- what a difference in the clock does to the realized-variance value, on a made-up grid of rows
    def values(self, res: dict, now: int) -> dict:
        np = self.np
        from strategy_a_reference import value
        cur = now // 60 * 60
        i = int(np.searchsorted(res["t"], cur - 60))
        j = int(np.searchsorted(res["t"], cur))
        if i >= len(res["t"]) or res["t"][i] != cur - 60 or j >= len(res["t"]) or res["t"][j] != cur:
            return {"p": None, "f": None, "s": None, "means": None}
        to_close = np.repeat(GRID_TO_CLOSE, len(GRID_NEED_BP))
        need = np.tile(GRID_NEED_BP, len(GRID_TO_CLOSE))
        n = len(to_close)
        nan = np.full(n, np.nan)
        v = value.s3(self.ctx.fz(), self.ctx.model, to_close=to_close, set_n=np.zeros(n), need_bp=need, means=np.repeat(res["means"][i][None, :], n, axis=0),
                     iv={"u_iv1": nan, "u_iv2": nan, "flat1": nan}, s_now=np.full(n, res["s"][j]))
        return {"p": v["p_rv"], "f": v["f_rv"], "s": float(res["s"][j]), "means": res["means"][i]}

    def against(self, res: dict, ref_values: dict, now: int) -> dict:
        """One altered start beside the complete one, at `now`: the seasonal factor, the seven-day mean, the realized-
        variance forecast and the value it gives (in probability points), each as the largest difference on the grid."""
        np = self.np
        v = self.values(res, now)
        if v["p"] is None:
            return {"has_a_value": False, "why": "the minute is not in what was handed"}
        has = bool(np.isfinite(v["p"]).all())
        out = {"has_a_value": has, "seasonal_factor": v["s"], "seasonal_factor_relative_difference": abs(v["s"] / ref_values["s"] - 1.0),
               "trailing_means_with_a_value": int(np.isfinite(v["means"]).sum())}
        if has:
            out.update(variance_forecast_largest_relative_difference=float(np.max(np.abs(v["f"] / ref_values["f"] - 1.0))),
                       value_largest_difference_in_probability_points=float(np.max(np.abs(v["p"] - ref_values["p"])) * 100),
                       value_mean_difference_in_probability_points=float(np.mean(np.abs(v["p"] - ref_values["p"])) * 100))
        else:
            out["why"] = "no value: a trailing window holds a missing minute"
        return out


def run(a) -> dict:
    ctx = attach(a.artifact)
    with open(a.venue) as fh:
        venue = json.load(fh)
    st = Study(ctx, venue, a.record, a.load_days)
    np = st.np
    instants = [int(x) for x in a.instants.split(",")]
    rep = {"what_this_is": SYNTHETIC, "tolerance": {"absolute": 0.0, "relative": RTOL}, "venue_minutes": len(st.venue), "load_days": a.load_days,
           "minutes_the_venue_has_no_candle_for": len(venue.get("absent", [])), "instants": [], "rolling": [], "checks": []}

    def check(name: str, ok: bool, detail: str = "") -> None:
        rep["checks"].append({"check": name, "result": "PASS" if ok else "FAIL", "detail": detail})

    # 1. a new process at each instant, against the frozen clock on the complete history
    fresh = {}
    for now in instants:
        rows = st.handed(now)
        res = st._live(st._chain(rows, now), now)
        cmp_ = st.compare(res, st.ref, now)
        fresh[now] = (rows, res)
        rep["instants"].append(dict(cmp_, now_s=now, now=time.strftime("%Y-%m-%d %H:%M:%S UTC (%A)", time.gmtime(now)), rows_handed=len(rows),
                                    rows_sha256=_hash(rows), first_minute_handed=rows[0][0] if rows else None,
                                    whole_days_handed=int(len({r[0] // DAY_S for r in rows}) - (1 if now % DAY_S >= 60 else 0))))
    check("a new process at every instant: the frozen clock on the rows the record hands agrees with the frozen clock on the complete history",
          all(x["equal"] and x["trailing_means_with_a_value"] == x["minutes_compared"] > 0 for x in rep["instants"]),
          f"{sum(x['minutes_compared'] for x in rep['instants'])} minutes over {len(instants)} instants; largest relative difference "
          f"{max(x['largest_relative_difference'] for x in rep['instants']):.3g}")

    # 2. one process through the midnights, given only what closed since
    first = instants[0]
    rows0 = fresh[first][0]
    roll = st._chain(rows0, first)
    last_min = first // 60 * 60
    for now in instants[1:]:
        cur = now // 60 * 60
        new = [r for r in fresh[now][0] if r[0] >= last_min]
        for r in new:
            roll.add_minutes([r], received_s=r[0] + 60)                     # as a stream hands a minute: when it has closed
        if now // DAY_S != (last_min - 60) // DAY_S:
            roll._new_day(now)                                              # R9, as `tick` calls it at the first second of a day
        cmp_ = st.compare(st._live(roll, now), fresh[now][1], now)
        rep["rolling"].append(dict(cmp_, now_s=now, minutes_given_since_the_last_instant=len(new), minutes_held=len(roll.minutes)))
        last_min = cur
    check("one process through the midnights, given only the minutes that closed since: equal to a new start at every instant",
          all(x["equal"] for x in rep["rolling"]), f"{len(rep['rolling'])} instants, {sum(x['minutes_given_since_the_last_instant'] for x in rep['rolling'])} minutes given")

    # 3. pruning at a midnight (R9): a process that held everything the venue has. Judged, like 4 and 5, at the
    #    instant latest in its day, where the comparison covers the most minutes
    first = max(instants, key=lambda x: (x % DAY_S, -x))
    rows0 = fresh[first][0]
    everything = [r for r in st.venue if r[0] < first // 60 * 60]
    big = st._chain(everything, first)
    held = len(big.minutes)
    big._new_day(first)
    cmp_ = st.compare(st._live(big, first), st.ref, first)
    rep["pruning"] = dict(cmp_, minutes_held_before=held, minutes_held_after=len(big.minutes))
    check("a process holding more days than the clock reads drops the oldest at a midnight and its values do not change",
          cmp_["equal"] and len(big.minutes) < held, f"{held} minutes held, {len(big.minutes)} after")

    # 4. duplicates and order
    twice = st._chain(rows0, first)
    twice.add_minutes(rows0[::-1], received_s=first)
    cmp_ = st.compare(st._live(twice, first), fresh[first][1], first)
    rep["duplicates"] = cmp_
    check("the same rows handed twice, the second time in reverse order: nothing changes", cmp_["equal"] and len(twice.minutes) == len(rows0), f"{len(rows0)} rows twice")

    # 5. the negative control: every candle stamped with the END of its minute
    shifted = [[r[0] + 60, *r[1:]] for r in rows0 if r[0] + 60 < first // 60 * 60]
    cmp_ = st.compare(st._live(st._chain(shifted, first), first), st.ref, first)
    rep["alignment_negative_control"] = cmp_
    check("NEGATIVE CONTROL: candles stamped with the end of their minute do NOT agree (the comparison sees a one-minute shift)",
          not cmp_["equal"] and cmp_["trailing_means_minutes_that_differ"] > 0.9 * cmp_["minutes_compared"] > 900,
          f"{cmp_['trailing_means_minutes_that_differ']} of {cmp_['minutes_compared']} minutes differ")

    # 6. the minute before the 63 days: without it the oldest day has no first return, and the comparison must see it
    today = first // DAY_S * DAY_S
    bare = [r for r in rows0 if r[0] >= today - 63 * DAY_S]
    cmp_ = st.compare(st._live(st._chain(bare, first), first), st.ref, first)
    rep["without_the_minute_before_compared"] = cmp_
    with_minute = [r for r in rows0 if r[0] >= today - 63 * DAY_S - 60]
    cmp2 = st.compare(st._live(st._chain(with_minute, first), first), st.ref, first)
    rep["the_63_days_and_the_minute_compared"] = cmp2
    check("the 63 whole days and the one minute before them are enough, and the 63 days without that minute are not",
          cmp2["equal"] and not cmp_["equal"] and cmp_["seasonal_factor_minutes_that_differ"] == 0 and cmp_["todays_table_cells_that_differ"] == 0,
          f"without the minute the trailing means differ in {cmp_['trailing_means_minutes_that_differ']} of {cmp_['minutes_compared']} minutes, by up to "
          f"{cmp_['trailing_means_largest_relative_difference']:.2g} of their size")

    # ---- reported, not judged: made-up numbers
    now = instants[1] if len(instants) > 1 else instants[0]
    rows, res = fresh[now]
    today = now // DAY_S * DAY_S
    ref_values = st.values(st.ref, now)
    rep["sensitivities_at"] = time.strftime("%Y-%m-%d %H:%M:%S UTC (%A)", time.gmtime(now))
    rep["grid"] = {"seconds_to_close": list(GRID_TO_CLOSE), "need_bp": list(GRID_NEED_BP), "settlement_values_received": 0,
                   "note": "the realized-variance value alone (no option input), with the candle means in every window"}
    rep["with_all_the_days"] = st.against(res, ref_values, now)
    rep["without_the_minute_before"] = st.against(st._live(st._chain([r for r in rows if r[0] >= today - 63 * DAY_S], now), now), ref_values, now)
    rep["fewer_days"] = []
    for n in FEWER:
        part = [r for r in rows if r[0] >= today - n * DAY_S]
        rep["fewer_days"].append(dict(st.against(st._live(st._chain(part, now), now), ref_values, now), whole_days_handed=n))
    # a hole of 23 whole days ending seven days before today
    lo, hi = today - 30 * DAY_S, today - 7 * DAY_S
    holed = [r for r in rows if not lo <= r[0] < hi]
    as_live = st.against(st._live(st._chain(holed, now), now), ref_values, now)
    frozen_holed = st._frozen([r for r in st.venue if not lo <= r[0] < hi], "holed")
    as_frozen = st.against(frozen_holed, ref_values, now)
    rep["a_hole_of_23_days"] = {"from": time.strftime("%Y-%m-%d", time.gmtime(lo)), "to": time.strftime("%Y-%m-%d", time.gmtime(hi - 1)),
                                "as_the_live_chain_reads_it": dict(as_live, how="the days are empty rows and count as days: the profile of a day is made from the days "
                                                                               "among the 56 before it that hold minutes (33 on the first day after the hole)"),
                                "as_the_frozen_loader_would_read_it": dict(as_frozen, how="the days are not in the files, so the 56 days before a day reach 23 days "
                                                                                          "further back: only possible where that older history is held")}
    # one missing minute
    rep["a_missing_minute"] = []
    for back, label in ((3, "three days back"), (20, "twenty days back")):
        gone = today - back * DAY_S + 11 * 3_600 + 60 * 7
        part = [r for r in rows if r[0] != gone]
        rep["a_missing_minute"].append(dict(st.against(st._live(st._chain(part, now), now), ref_values, now), which=label,
                                            # the first second whose last closed minute's 10,080 returns hold neither the empty row
                                            # nor the return after it (which needs the empty row's close): two minutes after the week
                                            seven_day_mean_whole_again_at=time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(gone + 120 + 10_080 * 60))))
    # a process that holds the candles as they were before the venue revised them
    try:
        was = {r[0]: list(r[1:]) for r in st.db.execute("SELECT t, was_low, was_high, was_open, was_close FROM revisions ORDER BY id")}
    except sqlite3.OperationalError:
        was = {}
    stale = [[r[0], *was[r[0]]] if r[0] in was else r for r in rows]
    rep["before_a_revision"] = dict(st.against(st._live(st._chain(stale, now), now), ref_values, now), candles_revised=len([t for t in was if rows and t >= rows[0][0]]),
                                    note="a running process keeps the copy it was first given; a new one is started from the record")
    rep["result"] = "PASS" if all(c["result"] == "PASS" for c in rep["checks"]) else "FAIL"
    return rep


def _clean(x):
    if isinstance(x, dict):
        return {str(k): _clean(v) for k, v in x.items()}
    if isinstance(x, (list, tuple)):
        return [_clean(v) for v in x]
    if isinstance(x, float):
        return x if math.isfinite(x) else None
    if hasattr(x, "item"):
        return _clean(x.item())
    return x


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--artifact", required=True)
    ap.add_argument("--venue", required=True)
    ap.add_argument("--record", required=True)
    ap.add_argument("--instants", required=True)
    ap.add_argument("--load-days", type=int, default=64)
    ap.add_argument("--out", required=True)
    a = ap.parse_args()
    rep = run(a)
    with open(a.out, "w") as fh:
        json.dump(_clean(rep), fh, indent=1)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
