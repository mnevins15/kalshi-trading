"""The FROZEN variance clock on a made-up record with a hole in it: what `tests/test_coinbase_gap_private.py` asks.

RUNS ONLY IN THE ISOLATED STRATEGY ENVIRONMENT, started by that test with the network taken away, as
`client.run_clock_study` starts `clock_study.py`. Every minute and every price is INVENTED (`backfill_demo.
made_up_minutes`), on days long before research's seal, so that the frozen loader itself can read them. Nothing of the
handoff is changed, and no number here says anything about a market: only WHEN the frozen code has a value is asked.

Research's rule for a minute Coinbase did not serve (its handoff of 1 January 2027): the minute is a row with empty
prices, never filled, and everything is indexed by time. `grid` below is that record, and it goes through the frozen
`e018.clock.load_minutes`, `build` and `profiles` and `e018.struct.level_features` as they are: no line of them is
copied here. Beside it, the engine's wrapper (`chain.LiveChain`) on the same minutes as the engine's own record hands
them over: without any row for the minutes that are missing.
"""
import argparse
import json
import sqlite3
import sys
import tempfile

DAY, WEEK_S = 86_400, 10_080 * 60
NAN = float("nan")


def main() -> int:
    ap = argparse.ArgumentParser()
    for name in ("--strategy-dir", "--artifact", "--given", "--out"):
        ap.add_argument(name, required=True)
    a = ap.parse_args()
    sys.path.insert(0, a.strategy_dir)
    import clock_study as cs
    ctx = cs.attach(a.artifact)
    import numpy as np
    import pandas as pd
    with open(a.given) as fh:
        given = json.load(fh)
    rows, holes = given["minutes"], given["holes"]
    first_s = rows[0][0]
    with tempfile.TemporaryDirectory(prefix="gap_probe_") as tmp:
        empty = f"{tmp}/record.db"                                   # the study's own record: not used here, and empty
        db = sqlite3.connect(empty)
        db.execute("CREATE TABLE minutes (t INTEGER PRIMARY KEY, low REAL, high REAL, open REAL, close REAL)")
        db.commit()
        db.close()
        st = cs.Study(ctx, {"minutes": rows, "absent": []}, empty, 64)  # st.ref: the frozen clock on the complete record
    from strategy_a_reference import value

    def frozen(record: list, name: str) -> dict:
        """Files of candles through the frozen loader, clock and seasonal tables, and the day's quarter hours it made them of."""
        folder = ctx.scratch(name)
        pd.DataFrame(record, columns=["t", "low", "high", "open", "close"]).astype({"t": "int64"}).to_parquet(folder / "minutes.parquet")
        m = ctx.clock.load_minutes(str(folder))
        b = ctx.clock.build(m, "b")
        days, table = ctx.clock.profiles(m, "b")
        return {"m": m, "t": m["t"].to_numpy(), "s": b["s"], "means": b["means"], "days": list(days), "table": table, "quarters": ctx.clock.day_table(m)[1]}

    whole = frozen(rows, "gap_probe_whole")
    close = np.array([r[4] for r in rows])
    secs = np.arange(len(rows) * 60)                                 # a made-up index that is never missing: between the closes, second by second
    index = np.interp(secs / 60.0, np.arange(1, len(rows) + 1), close)
    silent = np.array([NAN])                                         # and one that never spoke: the candles alone

    def features(res: dict, at, idx):
        return ctx.struct.level_features(np.asarray(at, np.int64), first_s, idx, res["m"], res["s"], res["means"])

    def has_value(res: dict, t: int, idx) -> bool:
        """The frozen value itself at second `t`, on the study's made-up grid of distances and times to the close, with no
        option trade (the realized-variance value): finite everywhere, or nowhere."""
        means, _ = features(res, [t], idx)
        to_close = np.repeat(cs.GRID_TO_CLOSE, len(cs.GRID_NEED_BP))
        need, n = np.tile(cs.GRID_NEED_BP, len(cs.GRID_TO_CLOSE)), len(to_close)
        nan = np.full(n, NAN)
        p = value.s3(ctx.fz(), ctx.model, to_close=to_close, set_n=np.zeros(n), need_bp=need, means=np.repeat(means, n, axis=0),
                     iv={"u_iv1": nan, "u_iv2": nan, "flat1": nan}, s_now=np.full(n, res["s"][t // 60 - first_s // 60]))["p_s3"]
        ok = np.isfinite(p)
        if ok.any() and not ok.all():
            raise AssertionError("a value at some distances and not at others")
        return bool(ok.all())

    out = {"what_this_is": cs.SYNTHETIC, "windows_min": [int(w) for w in ctx.clock.WINDOWS], "days": [whole["days"][0], whole["days"][-1]], "holes": {}}
    for name, (f, last) in holes.items():
        k = (last - f) // 60 + 1
        grid = [[t, NAN, NAN, NAN, NAN] if f <= t <= last else [t, *p] for t, *p in rows]     # research's rule: an empty row
        held = [r for r in rows if not f <= r[0] <= last]                                     # the engine's record: no row
        e = frozen(grid, f"gap_probe_{k}_empty")
        rec = out["holes"][name] = {"first_missing": f, "last_missing": last, "minutes": k}
        # the returns that are undefined, the record's own first one aside
        bad = e["t"][1:][np.isnan(e["m"]["r"].to_numpy()[1:])]
        rec["undefined_returns"] = {"count": len(bad), "first": int(bad[0]), "last": int(bad[-1]), "unbroken": bool((np.diff(bad) == 60).all())}
        # every decision minute around the hole, at its first and its last second
        minutes = np.arange(f - 900, last + WEEK_S + 1_800, 60, dtype=np.int64)
        for which, idx in (("the candles alone", silent), ("with an index that is never missing", index)):
            (lo, used), (hi, _) = features(e, minutes, idx), features(e, minutes + 59, idx)
            ok_lo, ok_hi = np.isfinite(lo).all(axis=1), np.isfinite(hi).all(axis=1)
            none = minutes[~ok_lo]
            rec[which] = {"first_second_without": int(none[0]), "first_second_with_again": int(none[-1]) + 60, "minutes_without": len(none),
                          "unbroken": bool((np.diff(none) == 60).all()), "the_same_at_each_minutes_last_second": bool((ok_lo == ok_hi).all()),
                          "short_windows_taken_from_the_index": sorted({int(x) for x in used}),
                          "windows_back_at": [int(minutes[~np.isfinite(lo[:, c])][-1]) + 60 if (~np.isfinite(lo[:, c])).any() else None for c in range(lo.shape[1])]}
        again = last + 120 + WEEK_S
        rec["the_value_itself"] = {str(t): [has_value(e, t, silent), has_value(e, t, index)]
                                   for t in (f + 59, f + 60, last + 3_600, last + DAY + 120, again - 1, again)}
        # the seasonal tables
        gone = np.argwhere(np.isnan(e["quarters"]) & ~np.isnan(whole["quarters"]))
        rec["quarter_hours_left_out"] = [[e["days"][int(i)], int(q)] for i, q in gone]
        cells = [int((x != y).sum()) for x, y in zip(e["table"], whole["table"])]
        other = [e["days"][i] for i, n in enumerate(cells) if n]
        rel = np.abs(e["table"] / whole["table"] - 1)[[i for i, n in enumerate(cells) if n]]
        nine = sorted({int(q) for _, q in gone})
        rest = [q for q in range(96) if q not in nine]
        rec["seasonal_tables_that_differ"] = {"first": other[0] if other else None, "last": other[-1] if other else None, "days": len(other),
                                              "cells_of_each": sorted({n for n in cells if n}), "of": int(e["table"][0].size),
                                              "largest_in_those_quarter_hours": float(rel[:, :, nine].max()) if other else 0.0,
                                              "largest_elsewhere": float(rel[:, :, rest].max()) if other else 0.0}
        # when nothing a decision reads differs from the complete record any more (the study's own comparison and tolerance)
        near = np.isclose(e["means"], whole["means"], rtol=cs.RTOL, atol=0.0) | (np.isnan(e["means"]) & np.isnan(whole["means"]))
        m_off, s_off = e["t"][~near.all(axis=1)], e["t"][~np.isclose(e["s"], whole["s"], rtol=cs.RTOL, atol=0.0)]
        rec["last_decision_minute_that_reads_something_different"] = int(max(m_off[-1] + 60 if len(m_off) else 0, s_off[-1] if len(s_off) else 0))
        # the engine's wrapper on the same minutes, without a row for the missing ones: the same answers, and its account of the history
        rec["the_wrapper"] = []
        for now in given["instants"][name]:
            lo = (now // DAY - 64) * DAY                              # what `store.MinuteStore.load_from` hands a new process
            chain = st._chain([r for r in held if lo <= r[0] < now // 60 * 60], now)
            live = st._live(chain, now)
            against = {x: e[x] for x in ("t", "s", "means", "days", "table")}
            p = st.values(live, now)["p"]
            need, have, first_missing = chain._history
            rec["the_wrapper"].append({"now": now, "the_same_as_the_empty_grid": st.compare(live, against, now)["equal"],
                                       "value": bool(p is not None and np.isfinite(p).all()), "value_on_the_empty_grid": has_value(e, now, silent),
                                       "history": [int(need), int(have), None if first_missing is None else int(first_missing)]})
        # the minutes served after all, to a process that is running: in the second after they arrive
        noon = f // DAY * DAY + DAY + DAY // 2
        chain = st._chain([r for r in held if (noon // DAY - 64) * DAY <= r[0] < noon], noon)
        before = st.values(st._live(chain, noon), noon)["p"]
        chain.add_minutes([r for r in rows if f <= r[0] <= last], received_s=noon + 1)
        after = st._live(chain, noon + 1)
        rec["served_after_all"] = {"before": bool(np.isfinite(before).all()), "after": bool(np.isfinite(st.values(after, noon + 1)["p"]).all()),
                                   "then_the_same_as_the_complete_record": st.compare(after, st.ref, noon + 1)["equal"]}
        # CONTROL: the same minutes left out of the files instead of written as empty rows. The frozen code finds a second's candle
        # by counting rows from the record's start, so it would then read a LATER minute: the empty rows are what keeps its place.
        x = frozen(held, f"gap_probe_{k}_left_out")
        row = noon // 60 - 1 - first_s // 60
        rec["rows_left_out_instead"] = {"undefined_returns": int(np.isnan(x["m"]["r"].to_numpy()[1:]).sum()), "the_row_read_begins_s_after_the_second": int(x["t"][row]) - noon}
    out["factor_one_days"] = [whole["days"][i] for i in range(len(whole["days"])) if (whole["table"][i] == 1.0).all()]
    with open(a.out, "w") as fh:
        json.dump(cs._clean(out), fh, indent=1)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
