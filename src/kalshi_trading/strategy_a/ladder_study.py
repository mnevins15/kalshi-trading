"""The hourly ladder, studied: what a late or stale minute read does to the rule, and what published candles would have given.

RUNS ONLY IN THE ISOLATED STRATEGY ENVIRONMENT (no network; the handoff's code is read, never changed):

    .venv-strategy/bin/python -I -B src/kalshi_trading/strategy_a/ladder_study.py sensitivity --artifact artifacts/strategy-a-<digest> --out report.json
    .venv-strategy/bin/python -I -B src/kalshi_trading/strategy_a/ladder_study.py revalue --artifact artifacts/strategy-a-<digest> --export export.json --out report.json
    .venv-strategy/bin/python -I -B src/kalshi_trading/strategy_a/ladder_study.py windows --artifact artifacts/strategy-a-<digest> --cases cases.json --out out.json

sensitivity   DEVELOPMENT ONLY, on the handoff's SYNTHETIC scenario; it says nothing about any market. The live chain is
              run again with the hourly ladder's minute rows (a) LATE: handed over d seconds after their minute's end
              (a deliberate wait, or a candle taken from the exchange once it is published), and (b) STALE: handed
              over on time but showing the quote of d seconds before the minute's end (what the feed's delay does to
              a read of the book), on a made-up straight path from one minute's close to the next; d = 1, 2, 5, 10,
              20 and 30 s. For each run: the seconds with a ladder value, the decisions lost, gained and changed, and
              the frozen one-second fills and settlement P&L of its orders, each beside the run without a delay.
revalue       After release, on the engine's own record (`kt ladder export`). The frozen `e021.ladder.features` and
              the frozen policy are run twice on the seconds kept: once on the rows the rule was handed, with the
              listing it had, and once on the candles the exchange published afterwards, with the listing as last
              seen. The first run must reproduce the numbers on record; where it does not, the report says so and
              its comparisons are not to be relied on. What differs between the two runs is what reading books in
              place of candles cost: ladder values, gates, decisions, their modelled edge, and their settlement P&L
              IF each had been filled in full at its limit (the 15-minute book is not in this record, so this is not
              a fill simulation).
windows       The frozen code's own choice of event and strikes for given listings, for the test that compares the
              engine's restatement (`ladder.hour_ladder`, `ladder.window`) with it.

Not a wrapper file: nothing here is on the path of a decision. It imports `parity` (the chain runner and the frozen
fill simulation, unchanged) and the handoff's reference package. Three lines of `chain.LiveChain._ladder` and the
snapshot of `chain.LiveChain._decide` are restated in `_values` and `_trace`; `revalue` checks them against the record,
and `sensitivity` checks `revalue` against complete reruns of the chain.
"""
from __future__ import annotations

import argparse
import json
import math
import sys
import time
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path

HERE = Path(__file__).resolve().parent
DELAYS = (1, 2, 5, 10, 20, 30)
ATOL, RTOL = 1e-12, 1e-9
SECOND_KEYS = ("second", "mid", "strike_from_the_frame", "hourly_close_s", "minute_read_end_s", "minutes_between_settlements", "has_ladder", "ladder_value",
               "ladder_gap", "eligible", "yes_bid_px", "no_bid_px", "S3", "S3_took_the_realized_value", "flow_30", "side", "limit_px", "quantity", "reason", "t_s")
SYNTHETIC = "DEVELOPMENT ONLY: the handoff's SYNTHETIC scenario, with made-up delays. It shows the mechanism and says nothing about any market"
NOT_A_FILL = ("settlement P&L IF every order had been filled in full at its limit, with the frozen policy's modelled fee: a bound, not a fill simulation "
              "(the 15-minute book is not in this record)")


def attach(artifact: str):
    root = Path(artifact).resolve()
    sys.path.insert(0, str(HERE))
    sys.path.insert(0, str(root / "reference"))
    from strategy_a_reference import suites
    return root, suites.Context()


def _num(v) -> float:
    return float("nan") if v is None else float(v)


def _close(a, b) -> bool:
    """Two numbers of the record, None standing for a missing one, by the handoff's own tolerance."""
    a, b = _num(a), _num(b)
    if a != a or b != b:
        return a != a and b != b
    return abs(a - b) <= max(ATOL, RTOL * abs(a))


def _clean(x):
    if isinstance(x, dict):
        return {str(k): _clean(v) for k, v in x.items()}
    if isinstance(x, (list, tuple)):
        return [_clean(v) for v in x]
    if isinstance(x, float):
        return x if math.isfinite(x) else None
    return x


# ------------------------------------------------------------------------------------------- the frozen window
def windows(ctx, cases: list[dict]) -> list[dict]:
    """For each {"listing", "hour_s", "minute_end_s", "k"}: the frozen `listing_table`, `by_close` and `window`, used
    exactly as the frozen `features` uses them."""
    l21 = ctx.ladder21
    out = []
    for c in cases:
        try:
            events = l21.by_close(l21.listing_table(c["listing"])) if c["listing"] else {}
        except RuntimeError as e:
            out.append({"refused": str(e)})
            continue
        ev = events.get(int(c["hour_s"]))
        if ev is None:
            out.append({"event": None, "read": [], "below": 0})
            continue
        open_now = ev["open_s"] <= int(c["minute_end_s"])
        ks, ticks = ev["strikes"][open_now], ev["tickers"][open_now]
        pos = l21.window(ks, float(c["k"]), l21.HALF)
        out.append({"event": str(ev["event"]), "read": [[str(ticks[i]), float(ks[i])] for i in pos], "below": int((ks[pos] <= float(c["k"])).sum())})
    return out


# ------------------------------------------------------------------------------------------- the two restated pieces of the chain
def _values(lad):
    """(has a ladder value, the value, the gap) of each row of the frozen `features` table, as `chain.LiveChain._ladder` takes them."""
    import numpy as np
    same, later = lad["d_gap_same"].to_numpy().astype(np.float32), lad["d_gap_later"].to_numpy().astype(np.float32)
    gap = np.where(np.isfinite(same), same, later)                # strategy_a_reference.inputs.rows_for_replay
    return [bool(v == 1) for v in lad["d_has"].to_numpy()], [float(v) for v in lad["d_p"].to_numpy()], [float(v) for v in gap]


def _trace(ctx, decision, s: dict, has: bool, gap: float) -> dict:
    """The frozen policy on one second of the record with the ladder's two inputs as given (`chain.LiveChain._decide`)."""
    snap = {"second": s["second"], "eligible": s["eligible"], "mid": s["mid"], "yes_bid_px": s["yes_bid_px"], "no_bid_px": s["no_bid_px"], "value": s["S3"],
            "has_ladder": has, "ladder_gap": gap, "flow_30": s["flow_30"]}
    x = decision.trace(ctx.pol, {k: (None if isinstance(v, float) and v != v else v) for k, v in snap.items()})
    it = x["intent"]
    return {"reason": x["reason"], "side": None if it is None else it["side"], "limit_px": None if it is None else it["limit_px"],
            "quantity": None if it is None else it["quantity"], "edge": None if it is None else it["edge_at_decision"],
            "gates": {g: x["gates"][g] for g in ("has_ladder", "ladder_side", "ladder_size", "state", "asked")}}


def _features(ctx, secs: list[dict], market: str, listing: list[dict], candles: list[dict], root: Path, event_of: dict):
    """The frozen `features` on `secs` with this listing and these candle rows; (has, value, gap) per second, and a note."""
    import numpy as np
    import pandas as pd
    l21 = ctx.ladder21
    n = len(secs)
    none = ([False] * n, [float("nan")] * n, [float("nan")] * n)
    if not listing:
        return none, "no listing"
    try:
        events = l21.by_close(l21.listing_table(listing))
    except RuntimeError as e:
        return none, str(e)
    root.mkdir(parents=True, exist_ok=True)
    by_event: dict = {}
    for row in candles:
        by_event.setdefault(event_of.get(row["ticker"]), []).append(row)
    for event, rows in by_event.items():
        if event is not None:
            ctx.pull_quarter.normal([dict(r) for r in rows]).to_parquet(root / f"{event}.parquet", index=False)
    frame = pd.DataFrame({"ticker": [market] * n, "sec": [s["second"] for s in secs], "q": np.array([_num(s["mid"]) for s in secs], np.float32)})
    keys = pd.DataFrame({"t": np.array([s["t_s"] for s in secs], np.int64), "h": np.array([s["hourly_close_s"] for s in secs], np.int64),
                         "e": np.array([s["minute_read_end_s"] for s in secs], np.int64),
                         "gap_min": np.array([s["minutes_between_settlements"] for s in secs], np.int64),
                         "k": np.array([_num(s["strike_from_the_frame"]) for s in secs], float)})
    return _values(l21.features(frame, keys, events, root=str(root))), None


# ------------------------------------------------------------------------------------------- handed rows against published candles
def revalue(ctx, exp: dict, *, tag: str = "revalue", detail: bool = False):
    from strategy_a_reference import decision
    pol = ctx.pol
    names = exp["second_keys"]
    work = ctx.scratch(tag)
    rep = {"what": "the hourly ladder as it was handed to the rule (books read at each minute's end) against the candles the exchange published afterwards",
           "markets": 0, "seconds": 0,
           "reproduced": {"seconds_checked": 0, "seconds_that_did_not_reproduce": 0, "earliest": None},
           "published_side_notes": {},
           "ladder_value": {"seconds_with_one_as_handed": 0, "seconds_with_one_as_published": 0, "only_as_handed": 0, "only_as_published": 0, "both": 0,
                            "both_and_equal": 0, "mean_absolute_difference": None, "largest_difference": None,
                            "difference_by_size": {"up to 0.001": 0, "up to 0.005": 0, "up to 0.01": 0, "up to 0.02": 0, "over 0.02": 0}},
           "gates_that_changed": {"has_ladder": 0, "ladder_side": 0, "ladder_size": 0, "state": 0, "asked": 0},
           "decisions": {"seconds_judged": 0, "as_handed": 0, "as_published": 0, "same": 0, "only_as_handed": 0, "only_as_published": 0, "changed": 0,
                         "of_which_on_the_rules_realized_variance_value": {"as_handed": 0, "as_published": 0},
                         "modelled_edge": {"only_as_handed": 0.0, "only_as_published": 0.0, "changed_as_handed": 0.0, "changed_as_published": 0.0},
                         "if_filled_in_full_at_the_limit": {"what": NOT_A_FILL, "markets_without_a_result_left_out": 0, "as_handed": 0.0, "as_published": 0.0,
                                                            "only_as_handed": 0.0, "only_as_published": 0.0, "published_minus_handed": 0.0},
                         "reasons_where_they_differ": {}},
           "by_market": [], "examples": []}
    diffs: list = []
    per_second: dict = {}
    pub_listing = [row for h in exp["hours"].values() for row in h["listing"]]
    event_of = {row["ticker"]: row["event_ticker"] for row in pub_listing}
    published = [row for h in exp["hours"].values() for row in h["published"]]
    refused = {}
    for h, v in exp["hours"].items():                             # a listing the frozen table refuses takes its own hour only
        try:
            ctx.ladder21.listing_table(v["listing"]) if v["listing"] else None
        except RuntimeError as e:
            refused[h] = str(e)
    rep["published_side_notes"] = refused
    usable = [row for h, v in exp["hours"].items() if h not in refused for row in v["listing"]]
    for n_market, (market, m) in enumerate(sorted(exp["markets"].items(), key=lambda kv: kv[1]["close_s"])):
        secs = [dict(zip(names, s)) for s in m["seconds"]]
        minutes = {(x["end_s"], x["strike"]): x for x in m["minutes"]}
        at = lambda s: (s["minute_read_end_s"], s["strike_from_the_frame"])            # noqa: E731
        secs = [s for s in secs if at(s) in minutes]
        if not secs:
            continue
        rep["markets"] += 1
        rep["seconds"] += len(secs)
        n = len(secs)
        # as handed: minute by minute the rule had exactly the strikes on record, so the minutes are taken in groups that share them
        has_h, p_h, g_h = [False] * n, [float("nan")] * n, [float("nan")] * n
        groups: dict = {}
        for i, s in enumerate(secs):
            groups.setdefault(tuple(r["ticker"] for r in minutes[at(s)]["listing"]), []).append(i)
        for n_group, (_, idx) in enumerate(groups.items()):
            listing = minutes[at(secs[idx[0]])]["listing"]
            rows = list({(r["ticker"], r["end_period_ts"]): r for i in idx for r in minutes[at(secs[i])]["handed"]}.values())
            (a, b, c), _ = _features(ctx, [secs[i] for i in idx], market, listing, rows, work / f"handed_{n_market}_{n_group}",
                                     {r["ticker"]: r["event_ticker"] for r in listing})
            for j, i in enumerate(idx):
                has_h[i], p_h[i], g_h[i] = a[j], b[j], c[j]
        # as published: the listing as last seen, the exchange's candles
        (has_p, p_p, g_p), _ = _features(ctx, secs, market, usable, published, work / "published", event_of)
        result = m.get("result") if m.get("result") in ("yes", "no") else None
        row = {"market": market, "seconds": n, "seconds_where_the_ladder_value_differs": 0, "decisions_as_handed": 0, "decisions_as_published": 0,
               "decisions_that_differ": 0}
        out = per_second.setdefault(market, {"handed": [], "published": []})
        d = rep["decisions"]
        if result is None:
            d["if_filled_in_full_at_the_limit"]["markets_without_a_result_left_out"] += 1
        for i, s in enumerate(secs):
            th = _trace(ctx, decision, s, has_h[i], g_h[i])
            same_inputs = has_h[i] == has_p[i] and _close(g_h[i], g_p[i])
            tp = th if same_inputs else _trace(ctx, decision, s, has_p[i], g_p[i])
            if detail:
                out["handed"].append((has_h[i], p_h[i], g_h[i], th["side"], th["limit_px"], th["quantity"], th["reason"]))
                out["published"].append((has_p[i], p_p[i], g_p[i], tp["side"], tp["limit_px"], tp["quantity"], tp["reason"]))
            # the first run against the record
            rp = rep["reproduced"]
            rp["seconds_checked"] += 1
            ok = (bool(s["has_ladder"]) == has_h[i] and _close(s["ladder_value"], p_h[i]) and _close(s["ladder_gap"], g_h[i])
                  and (s["side"], s["limit_px"], s["quantity"], s["reason"]) == (th["side"], th["limit_px"], th["quantity"], th["reason"]))
            if not ok:
                rp["seconds_that_did_not_reproduce"] += 1
                if rp["earliest"] is None:
                    rp["earliest"] = {"market": market, "t_s": s["t_s"], "second": s["second"],
                                      "on_record": [s["has_ladder"], s["ladder_value"], s["ladder_gap"], s["side"], s["limit_px"], s["reason"]],
                                      "recomputed": [has_h[i], p_h[i], g_h[i], th["side"], th["limit_px"], th["reason"]]}
            # the ladder's value
            lv = rep["ladder_value"]
            lv["seconds_with_one_as_handed"] += has_h[i]
            lv["seconds_with_one_as_published"] += has_p[i]
            if has_h[i] and has_p[i]:
                lv["both"] += 1
                dv = abs(p_h[i] - p_p[i])
                if dv <= max(ATOL, RTOL * abs(p_h[i])):
                    lv["both_and_equal"] += 1
                else:
                    diffs.append(dv)
                    row["seconds_where_the_ladder_value_differs"] += 1
                    size = next((k for k, edge in (("up to 0.001", 0.001), ("up to 0.005", 0.005), ("up to 0.01", 0.01), ("up to 0.02", 0.02)) if dv <= edge), "over 0.02")
                    lv["difference_by_size"][size] += 1
            elif has_h[i] != has_p[i]:
                lv["only_as_handed" if has_h[i] else "only_as_published"] += 1
                row["seconds_where_the_ladder_value_differs"] += 1
            for g in rep["gates_that_changed"]:
                rep["gates_that_changed"][g] += th["gates"][g] != tp["gates"][g]
            # the decision
            d["seconds_judged"] += 1
            a, b = th["side"] is not None, tp["side"] is not None
            d["as_handed"] += a
            d["as_published"] += b
            d["of_which_on_the_rules_realized_variance_value"]["as_handed"] += a and bool(s["S3_took_the_realized_value"])
            d["of_which_on_the_rules_realized_variance_value"]["as_published"] += b and bool(s["S3_took_the_realized_value"])
            row["decisions_as_handed"] += a
            row["decisions_as_published"] += b
            fl = d["if_filled_in_full_at_the_limit"]
            net_h = _at_limit(pol, th, result) if a else 0.0
            net_p = _at_limit(pol, tp, result) if b else 0.0
            if result is not None:
                fl["as_handed"] += net_h
                fl["as_published"] += net_p
            if a and b and (th["side"], th["limit_px"], th["quantity"]) == (tp["side"], tp["limit_px"], tp["quantity"]):
                d["same"] += 1
                continue
            if not a and not b:
                continue
            row["decisions_that_differ"] += 1
            kind = "changed" if a and b else ("only_as_handed" if a else "only_as_published")
            d[kind] += 1
            if kind == "changed":
                d["modelled_edge"]["changed_as_handed"] += th["edge"]
                d["modelled_edge"]["changed_as_published"] += tp["edge"]
            else:
                d["modelled_edge"][kind] += (th if a else tp)["edge"]
                if result is not None:
                    fl[kind] += net_h if a else net_p
            key = f"{th['reason']} -> {tp['reason']}"
            if len(d["reasons_where_they_differ"]) < 30 or key in d["reasons_where_they_differ"]:
                d["reasons_where_they_differ"][key] = d["reasons_where_they_differ"].get(key, 0) + 1
            if len(rep["examples"]) < 10:
                rep["examples"].append({"market": market, "t_s": s["t_s"], "second": s["second"], "minute_read_end_s": s["minute_read_end_s"],
                                        "as_handed": [has_h[i], p_h[i], g_h[i], th["side"], th["limit_px"], th["reason"]],
                                        "as_published": [has_p[i], p_p[i], g_p[i], tp["side"], tp["limit_px"], tp["reason"]]})
        if row["seconds_where_the_ladder_value_differs"] or row["decisions_that_differ"]:
            rep["by_market"].append(row)
    fl = rep["decisions"]["if_filled_in_full_at_the_limit"]
    fl["published_minus_handed"] = fl["as_published"] - fl["as_handed"]
    if diffs:
        rep["ladder_value"]["mean_absolute_difference"] = sum(diffs) / len(diffs)
        rep["ladder_value"]["largest_difference"] = max(diffs)
    rep["markets_with_a_difference"] = len(rep["by_market"])
    rep["by_market"] = sorted(rep["by_market"], key=lambda r: (-r["decisions_that_differ"], -r["seconds_where_the_ladder_value_differs"]))[:50]
    rep["reproduced"]["result"] = "PASS" if rep["reproduced"]["seconds_checked"] and not rep["reproduced"]["seconds_that_did_not_reproduce"] else (
        "NOTHING TO CHECK" if not rep["reproduced"]["seconds_checked"] else "FAIL: the comparisons below are not to be relied on")
    rep["disclaimer"] = ("Counts and sums of what reading books in place of candles changed. Not evidence about profitability; nothing here may be used to tune the rule, "
                         "and nothing here reaches either registered test.")
    return (_clean(rep), per_second) if detail else _clean(rep)


def _at_limit(pol, t: dict, result: str | None) -> float:
    if result is None:
        return 0.0
    price = t["limit_px"] / 1e4
    return t["quantity"] * ((1.0 if result == t["side"] else 0.0) - price - pol.fee_per_contract(price, pol.CONFIG))


# ------------------------------------------------------------------------------------------- delays, on the synthetic scenario
def stale_candles(candles: dict, d: int) -> dict:
    """Every candle showing the quote of `d` seconds before its minute's end, on a straight path from the strike's
    close of the minute before to its close of this minute, rounded to the cent. A candle with no minute before it, or
    without a quote, is left as it is. MADE UP: the scenario holds no path inside a minute."""
    out = {}
    for event, rows in candles.items():
        by = {(r["ticker"], int(r["end_period_ts"])): r for r in rows}
        new = []
        for r in rows:
            prev, r2 = by.get((r["ticker"], int(r["end_period_ts"]) - 60)), json.loads(json.dumps(r))
            if prev is not None:
                for side in ("yes_bid", "yes_ask"):
                    a, b = (prev.get(side) or {}).get("close_dollars"), (r.get(side) or {}).get("close_dollars")
                    if a is not None and b is not None:
                        v = Decimal(str(b)) + (Decimal(str(a)) - Decimal(str(b))) * d / 60
                        r2[side]["close_dollars"] = str(v.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP).quantize(Decimal("0.0001")))
            new.append(r2)
        out[event] = new
    return out


def _orders(recs: list[dict]) -> dict:
    return {(r["ticker"], r["second"]): (r["side"], r["limit_px"], r["quantity"]) for r in recs if r["side"] is not None}


def _ledger(rows: list[dict], yes_won: dict) -> dict:
    """The handoff's ledger arithmetic: a contract of the side that won pays one dollar; less what was paid and the direct member's fee."""
    net = 0
    for r in rows:
        won = (yes_won[r["ticker"]] == 1.0) == (r["side"] in (0, "yes"))
        net += r["got_hundredths"] * 10_000 * won - r["cost_micro"] - r["fee_direct_micro"]
    return {"orders": len(rows), "orders_with_fills": sum(r["got_hundredths"] > 0 for r in rows), "contracts": sum(r["got_hundredths"] for r in rows) / 100.0,
            "fees_direct_member": sum(r["fee_direct_micro"] for r in rows) / 1e6, "net_dollars_direct_member": net / 1e6}


def _beside(base: list[dict], recs: list[dict], base_led: dict, led: dict) -> dict:
    b, a = _orders(base), _orders(recs)
    both = [k for k in a if k in b]
    values = [(x["ladder_value"], y["ladder_value"]) for x, y in zip(base, recs) if x["has_ladder"] and y["has_ladder"]]
    moved = [abs(x - y) for x, y in values if not _close(x, y)]
    return {"seconds_with_a_ladder_value": sum(bool(r["has_ladder"]) for r in recs),
            "seconds_that_lost_their_ladder_value": sum(bool(x["has_ladder"]) and not y["has_ladder"] for x, y in zip(base, recs)),
            "seconds_whose_ladder_value_changed": len(moved), "largest_change_of_the_ladder_value": max(moved) if moved else 0.0,
            "orders_decided": len(a), "decisions_lost": sum(k not in a for k in b), "decisions_gained": sum(k not in b for k in a),
            "decisions_changed": sum(a[k] != b[k] for k in both), **{k: led[k] for k in ("orders_with_fills", "contracts", "fees_direct_member", "net_dollars_direct_member")},
            "net_minus_the_run_without_a_delay": round(led["net_dollars_direct_member"] - base_led["net_dollars_direct_member"], 6)}


def export_of(ctx, inp: dict, recs: list[dict], published: dict, yes_won: dict) -> dict:
    """The scenario's base run in the shape of the engine's `ladder.export`: handed = the scenario's own candles for
    the strikes the frozen window gives, published = `published`."""
    l21 = ctx.ladder21
    events = l21.by_close(l21.listing_table(inp["ladder_listing"]))
    row_of = {r["ticker"]: r for r in inp["ladder_listing"]}
    have = {(r["ticker"], int(r["end_period_ts"])): r for rows in inp["ladder_candles"].values() for r in rows}
    out = {"second_keys": list(SECOND_KEYS), "markets": {}, "hours": {}}
    for h in sorted({r["hourly_close_s"] for r in recs}):
        out["hours"][str(h)] = {"listing": [r for r in inp["ladder_listing"] if events.get(h) is not None and r["event_ticker"] == events[h]["event"]],
                                "published": [r for rows in published.values() for r in rows]}
    for market in sorted({r["ticker"] for r in recs}):
        mine = [r for r in recs if r["ticker"] == market]
        minutes = []
        for e, k in sorted({(r["minute_read_end_s"], r["strike_from_the_frame"]) for r in mine if r["strike_from_the_frame"] is not None}):
            r0 = next(r for r in mine if r["minute_read_end_s"] == e)
            ev, read = events.get(r0["hourly_close_s"]), []
            if ev is not None:
                open_now = ev["open_s"] <= e
                read = [str(t) for t in ev["tickers"][open_now][l21.window(ev["strikes"][open_now], float(k), l21.HALF)]]
            minutes.append({"end_s": e, "strike": k, "hour_s": r0["hourly_close_s"], "event": None if ev is None else str(ev["event"]), "whole": True,
                            "listing": [row_of[t] for t in read], "handed": [have[(t, e)] for t in read if (t, e) in have]})
        out["markets"][market] = {"close_s": max(r["t_s"] for r in mine) + 1, "result": "yes" if yes_won[market] == 1.0 else "no", "minutes": minutes,
                                  "seconds": [[r.get(k) for k in SECOND_KEYS] for r in mine]}
    return out


def sensitivity(ctx, root: Path, *, delays=DELAYS, log=print) -> dict:
    import parity as P
    inp = json.loads((root / "fixtures" / "scenario" / "input.json").read_text())
    exp = json.loads((root / "fixtures" / "scenario" / "expected.json").read_text())
    yes_won = {t: m["yes_won"] for t, m in exp["markets"].items()}
    primary = P.VARIANTS[0][0]

    def run(tag: str, alt: dict, **kw):
        recs, ch, ev = P.run_chain(ctx, alt, **kw)
        return recs, _ledger(P.fills(ctx, ch, ev, recs, tag)["one second"], yes_won)

    base, base_led = run("study_base", inp)
    want = exp["ledgers"][primary]["totals"]
    rep = {"what": SYNTHETIC, "delays_s": list(delays),
           "the_two_forms": {"late": "every minute row of the ladder is handed to the rule d seconds after its minute's end; until then the rule has no ladder value "
                                     "for that minute (it reads the minute that ended last and no earlier one)",
                             "stale": "every minute row is handed over at its minute's end but shows the quote of d seconds earlier, on a made-up straight path "
                                      "from the strike's close of the minute before to its close of this minute, rounded to the cent"},
           "without_a_delay": {"seconds": len(base), "seconds_with_a_ladder_value": sum(bool(r["has_ladder"]) for r in base), "orders_decided": len(_orders(base)),
                               **base_led,
                               "equals_the_handoffs_ledger": bool(len(_orders(base)) == exp["orders_decided"] and base_led["orders_with_fills"] == want["orders_with_fills"]
                                                                  and abs(base_led["net_dollars_direct_member"] - want["net_dollars_direct_member"]) < 1e-6)},
           "late": [], "stale": []}
    for d in delays:
        recs, led = run(f"study_late_{d}", inp, candle_delay_s=d)
        waiting = [r for r in recs if r["t_s"] - r["minute_read_end_s"] < d]
        row = {"delay_s": d, **_beside(base, recs, base_led, led), "seconds_waiting_for_their_minute": len(waiting),
               "a_waiting_second_had_a_ladder_value_or_an_order": any(r["has_ladder"] or r["side"] is not None for r in waiting),
               "a_second_that_was_not_waiting_differs": any(P.signature(b) != P.signature(r) for b, r in zip(base, recs) if r["t_s"] - r["minute_read_end_s"] >= d)}
        rep["late"].append(row)
        log(f"late {d:>2} s: orders {row['orders_decided']} net {row['net_dollars_direct_member']}")
        alt = dict(inp, ladder_candles=stale_candles(inp["ladder_candles"], d))
        recs_s, led = run(f"study_stale_{d}", alt)
        row = {"delay_s": d, **_beside(base, recs_s, base_led, led),
               "candles_changed_by_the_made_up_path": sum(a != b for e in alt["ladder_candles"] for a, b in zip(alt["ladder_candles"][e], inp["ladder_candles"][e]))}
        rep["stale"].append(row)
        log(f"stale {d:>2} s: orders {row['orders_decided']} net {row['net_dollars_direct_member']}")
        if d == delays[-1]:
            # `revalue` against complete reruns: its first run must give the run without a delay, its second the stale run
            got, per = revalue(ctx, export_of(ctx, inp, base, alt["ladder_candles"], yes_won), tag="study_revalue", detail=True)
            bad = {"handed": 0, "published": 0}
            for side, full in (("handed", base), ("published", recs_s)):
                by = {(r["ticker"], r["t_s"]): r for r in full}
                for market, rows in per.items():
                    mine = [r for r in base if r["ticker"] == market and r["strike_from_the_frame"] is not None]
                    for r0, (has, p, gap, s, limit, qty, reason) in zip(mine, rows[side]):
                        r = by[(market, r0["t_s"])]
                        bad[side] += not (bool(r["has_ladder"]) == has and _close(r["ladder_value"], p) and _close(r["ladder_gap"], gap)
                                          and (r["side"], r["limit_px"], r["quantity"], r["reason"]) == (s, limit, qty, reason))
            rep["revalue_against_complete_reruns"] = {
                "what": f"`revalue` on the run without a delay with the {d} s stale candles in place of the published ones, second by second against the two complete runs of the chain",
                "seconds": got["seconds"], "seconds_of_the_chain_without_a_strike_and_so_without_a_ladder_value": sum(r["strike_from_the_frame"] is None for r in base),
                "a_second_without_a_strike_had_a_ladder_value_or_an_order": any(r["has_ladder"] or r["side"] is not None for r in list(base) + list(recs_s)
                                                                                 if r["strike_from_the_frame"] is None),
                "seconds_where_the_handed_run_differs_from_the_chain": bad["handed"],
                "seconds_where_the_published_run_differs_from_the_chain": bad["published"], "reproduced": got["reproduced"]["result"],
                "decisions": {k: got["decisions"][k] for k in ("as_handed", "as_published", "same", "only_as_handed", "only_as_published", "changed")},
                "result": "PASS" if (not bad["handed"] and not bad["published"] and got["reproduced"]["result"] == "PASS"
                                     and not any(r["has_ladder"] or r["side"] is not None for r in list(base) + list(recs_s) if r["strike_from_the_frame"] is None)) else "FAIL"}
    ok = (rep["without_a_delay"]["equals_the_handoffs_ledger"] and rep["revalue_against_complete_reruns"]["result"] == "PASS"
          and not any(r["a_waiting_second_had_a_ladder_value_or_an_order"] or r["a_second_that_was_not_waiting_differs"] for r in rep["late"]))
    rep["self_checks"] = "PASS" if ok else "FAIL"
    rep["disclaimer"] = "Synthetic inputs and made-up delays: no number here is evidence about any market, and none may be used to tune the rule."
    return _clean(rep)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("what", choices=("sensitivity", "revalue", "windows"))
    ap.add_argument("--artifact", required=True, help="the extracted, manifest-verified handoff")
    ap.add_argument("--out", required=True)
    ap.add_argument("--export", help="revalue: the engine's `kt ladder export` file")
    ap.add_argument("--cases", help="windows: the cases, as JSON")
    ap.add_argument("--delays", default=",".join(str(d) for d in DELAYS))
    a = ap.parse_args()
    started = time.time()
    root, ctx = attach(a.artifact)
    if a.what == "sensitivity":
        rep = sensitivity(ctx, root, delays=tuple(int(x) for x in a.delays.split(",")))
    elif a.what == "revalue":
        rep = revalue(ctx, json.loads(Path(a.export).read_text()))
    else:
        rep = {"answers": windows(ctx, json.loads(Path(a.cases).read_text()))}
    rep.update(policy=ctx.pol.VERSION, config_digest=ctx.pol.CONFIG.digest(), model_digest=ctx.model["digest"], seconds_taken=round(time.time() - started, 1))
    Path(a.out).write_text(json.dumps(rep, indent=1, allow_nan=False) + "\n")
    if a.what == "sensitivity":
        print(f"ladder sensitivity (SYNTHETIC): self checks {rep['self_checks']}  {rep['seconds_taken']} s")
        return 0 if rep["self_checks"] == "PASS" else 1
    if a.what == "revalue":
        print(f"ladder revalue: {rep['markets']} markets, {rep['seconds']} seconds, the record reproduced: {rep['reproduced']['result']}")
        return 0 if not rep["reproduced"]["seconds_that_did_not_reproduce"] else 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
