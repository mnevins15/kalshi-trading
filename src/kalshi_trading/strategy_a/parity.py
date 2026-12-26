"""Parity of the live chain (`chain.py`) with the handoff's reference, on the handoff's own SYNTHETIC scenario.

RUNS ONLY IN THE ISOLATED STRATEGY ENVIRONMENT:

    .venv-strategy/bin/python -I -B src/kalshi_trading/strategy_a/parity.py --artifact artifacts/strategy-a-<digest> --out report.json

The scenario's message streams are fed to the chain one second at a time: at second T it has been given exactly the
messages stamped at or before T. Each of the 1,796 per-second records is then compared, column by column, with
`fixtures/scenario/expected.json`, which the research side produced with the frozen batch code. The comparison rule is
the handoff's own (tools/run_fixtures.py): anything that is not a floating-point number must be identical; floats must
agree within 1e-12 absolute or 1e-9 relative.

Separately: the orders the chain decided are run through the frozen one-second arrival and fill code and compared
with the registered ledger, order by order; each "later change" of the fixture is replayed and every earlier second
must be unchanged; a late or revised hourly candle is injected to test the look-ahead correction; records with
a hole in them are compared with the frozen batch code (`holes.py`, replacement R8); and the chain is run across a
midnight beside the frozen passes carried from one day to the next (`holes.day_check`, replacement R9).
Aggregate profit is never the test.
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
ATOL, RTOL = 1e-12, 1e-9
PRIMARY = "S3, one second (the registered primary accounting)"
VARIANTS = ((PRIMARY, "one second"), ("S3, a quarter second", "a quarter second"), ("S3, three seconds", "three seconds"))
LEDGER_EXACT = ("ticker", "sec", "side", "rank", "status", "limit_px", "got_hundredths", "cost_micro", "fee_direct_micro", "fee_fcm_micro", "a_ms", "flagged", "t_ms")
LEDGER_FLOAT = ("shown", "blocked", "edge")


def same(exp, got) -> tuple[bool, float]:
    """(agrees by the handoff's rule, absolute difference if both are floats)."""
    if isinstance(exp, float) and not isinstance(got, bool) and isinstance(got, (int, float)):
        d = abs(exp - got)
        return d <= max(ATOL, RTOL * abs(exp)), d
    return type(exp) is type(got) and exp == got, 0.0


def streams(inp: dict) -> list:
    """Every message of the scenario as (t_ns, order, kind, connection, raw), in arrival order (Kalshi's stream before
    its listing on a tie, as the frozen `merged` has it)."""
    t0 = int(inp["t0_ns"])
    ev = []
    for rank, (key, kind) in enumerate((("kalshi_ws", "kalshi"), ("kalshi_rest", "kalshi_rest"), ("coinbase", "coinbase"), ("kraken", "kraken"), ("bitstamp", "bitstamp"))):
        for n, (at, conn, raw) in enumerate(inp[key]):
            ev.append((t0 + round(at * 1e9), rank, n, kind, int(conn), raw))
    ev.sort(key=lambda e: (e[0], e[1], e[2]))
    return ev


def run_chain(ctx, inp: dict, *, candle_delay_s: int = 0, extra_candles=None) -> tuple[list[dict], object, list]:
    from chain import SECOND, LiveChain, jsonable
    ch = LiveChain(ctx, label="parity")
    ch.add_minutes(inp["spot_minutes"])
    for rows in inp["option_trades"].values():
        ch.add_option_trades(rows)
    ch.set_ladder_listing(inp["ladder_listing"])
    for event, rows in inp["ladder_candles"].items():
        for row in rows:
            ch.add_ladder_candles(event, [row], received_s=int(row["end_period_ts"]) + candle_delay_s)
    for event, rows, received in extra_candles or []:
        ch.add_ladder_candles(event, rows, received_s=received)
    ev = streams(inp)
    out, i = [], 0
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
        out.extend(jsonable(r) for r in ch.tick(t))
    out.sort(key=lambda r: (r["ticker"], r["t_s"]))                # the frame's order: market by market, second by second
    return out, ch, ev


def column(recs: list[dict], name: str, k: int | None = None):
    return [r[name] if k is None else r[name][k] for r in recs]


def compare_columns(exp_cols: dict, recs: list[dict]) -> dict:
    n = len(exp_cols["ticker"])
    res = {"rows_expected": n, "rows_from_the_chain": len(recs), "columns": {}, "earliest_divergence": None}
    if len(recs) != n:
        res["earliest_divergence"] = {"what": "the number of per-second rows differs"}
        return res
    bad = []
    for name, exp in exp_cols.items():
        parts = [(f"{name}[{k}]", exp[k], column(recs, name, k)) for k in range(5)] if name == "trailing_means" else [(name, exp, column(recs, name))]
        for label, e, g in parts:
            worst, wrong, floats, inexact = 0.0, 0, 0, 0
            for i in range(n):
                ok, d = same(e[i], g[i])
                if isinstance(e[i], float):
                    floats += 1
                    inexact += d != 0.0
                worst = max(worst, d)
                if not ok:
                    wrong += 1
                    bad.append((recs[i]["t_s"], recs[i]["ticker"], label, e[i], g[i]))
            res["columns"][label] = {"values": n, "floats": floats, "not_bit_identical": int(inexact), "largest_difference": worst, "outside_tolerance": wrong}
    if bad:
        bad.sort(key=lambda b: (b[0], b[1], b[2]))
        t, ticker, label, e, g = bad[0]
        res["earliest_divergence"] = {"t_s": t, "ticker": ticker, "column": label, "expected": e, "found": g, "values_outside_tolerance": len(bad)}
    return res


def orders_of(recs: list[dict]) -> dict:
    out: dict[str, list] = {}
    for r in recs:
        if r["side"] is not None:
            out.setdefault(r["ticker"], []).append((0 if r["side"] == "yes" else 1, r["second"], r["limit_px"]))
    return out


def fills(ctx, ch, ev, recs: list[dict], tag: str) -> dict:
    """The chain's orders through the frozen book record and fill code (tape.run, sim.Market, replay.ioc_buy/Taken)."""
    from strategy_a_reference import execution
    markets = {t: (m.open_ns, m.close_ns) for t, m in ch.kalshi.markets.items()}
    root = ctx.scratch(f"parity_tape_{tag}")
    ws = [(ns, ns, conn, 1, raw) for ns, _, _, kind, conn, raw in ev if kind == "kalshi"]
    execution.build_tapes(ctx.tape, ws, markets, root)
    orders = orders_of(recs)
    out = {}
    for _, variant in VARIANTS:
        rows = []
        for ticker in sorted(orders, key=lambda t: markets[t][1]):
            m = ctx.sim.Market(root / f"{ticker}.npz")
            for rank, o in enumerate(execution.run_orders(ctx.replay, ctx.sim, ctx.tape, m, orders[ticker], ctx.replay.VARIANTS[variant]), 1):
                rows.append({"ticker": ticker, "sec": o["second"], "side": o["side"], "rank": rank, "status": o["status"], "limit_px": o["limit_px"],
                             "got_hundredths": o["got_hundredths"], "cost_micro": o["cost_micro"], "fee_direct_micro": o["fee_direct_micro"],
                             "fee_fcm_micro": o["fee_fcm_micro"], "a_ms": o["arrival_ms"], "flagged": o["flagged"],
                             "shown": o["shown_hundredths"] / 100.0, "blocked": o["blocked_hundredths"] / 100.0})
        out[variant] = rows
    return out


def compare_ledger(exp: dict, rows: list[dict], recs: list[dict]) -> dict:
    n = len(exp["ticker"])
    res = {"orders_expected": n, "orders_from_the_chain": len(rows), "earliest_divergence": None, "fields_compared": [], "orders_with_fills": sum(r["got_hundredths"] > 0 for r in rows),
           "contracts_hundredths": sum(r["got_hundredths"] for r in rows)}
    if n != len(rows):
        res["earliest_divergence"] = {"what": "the number of orders differs"}
        return res
    by = {(r["ticker"], r["second"]): r for r in recs}
    for i, r in enumerate(rows):
        d = by[(r["ticker"], r["sec"])]
        r["t_ms"] = d["t_s"] * 1000
        r["edge"] = d["edge_yes"] if r["side"] == 0 else d["edge_no"]
    fields = [f for f in LEDGER_EXACT + LEDGER_FLOAT if f in exp]
    res["fields_compared"] = fields
    for i in range(n):
        for f in fields:
            ok, _ = same(exp[f][i], rows[i][f])
            if not ok:
                res["earliest_divergence"] = {"order": i, "ticker": rows[i]["ticker"], "second": rows[i]["sec"], "field": f, "expected": exp[f][i], "found": rows[i][f]}
                return res
    return res


def signature(r: dict) -> str:
    return json.dumps({k: v for k, v in r.items() if k not in ("seen_from_open", "kalshi_reconnections", "kalshi_hole_in_market", "strike_source", "value_blocker", "kind")}, sort_keys=True)


def later_changes(ctx, inp: dict, exp: dict, base: list[dict], base_fills: list[dict]) -> list[dict]:
    out = []
    for n, (ch, want) in enumerate(zip(inp.get("later_changes", []), exp["later_changes"])):
        alt = dict(inp)
        for key, rows in ch.get("add", {}).items():
            alt[key] = list(inp[key]) + [list(r) for r in rows]
        for key, patches in ch.get("patch", {}).items():
            alt[key] = list(inp[key])
            for pos, row in patches:
                alt[key][int(pos)] = row
        for event, patches in ch.get("patch_candles", {}).items():
            alt["ladder_candles"] = {k: list(v) for k, v in inp["ladder_candles"].items()}
            for pos, row in patches:
                alt["ladder_candles"][event][int(pos)] = row
        recs, chain, ev = run_chain(ctx, alt)
        cut, fills_cut = int(ch["first_second_that_may_differ_s"]), int(ch["fills_cut_ms"])
        differ = [i for i in range(len(base)) if signature(base[i]) != signature(recs[i])] if len(recs) == len(base) else None
        got = {"name": ch["name"], "first_second_that_may_differ_s": cut}
        if differ is None:
            got["problem"] = "the changed scenario has a different number of rows"
            out.append({"result": "FAIL", **got})
            continue
        early = [i for i in differ if base[i]["t_s"] < cut]
        f2 = fills(ctx, chain, ev, recs, f"change_{n}")["one second"]
        core = lambda r: tuple(r[k] for k in ("ticker", "sec", "side", "rank", "status", "limit_px", "got_hundredths", "cost_micro", "fee_direct_micro", "a_ms", "shown", "blocked"))  # noqa: E731
        e1 = [core(r) for r in base_fills if by_t(base, r) < cut and r["a_ms"] < fills_cut]
        e2 = [core(r) for r in f2 if by_t(recs, r) < cut and r["a_ms"] < fills_cut]
        got.update({"rows_that_differ": len(differ), "rows_that_differ_before_the_change": len(early), "every_earlier_second_identical": not early,
                    "first_row_that_differs_s": base[differ[0]]["t_s"] if differ else None,
                    "orders_decided_after_the_change": sum(r["side"] is not None for r in recs),
                    "earlier_orders_and_fills_identical": e1 == e2,
                    "decisions_that_differ": [{"t_s": recs[i]["t_s"], "ticker": recs[i]["ticker"], "second": recs[i]["second"],
                                               "before": [base[i]["reason"], base[i]["side"], base[i]["limit_px"]],
                                               "after": [recs[i]["reason"], recs[i]["side"], recs[i]["limit_px"]]}
                                              for i in differ if (base[i]["reason"], base[i]["side"], base[i]["limit_px"]) != (recs[i]["reason"], recs[i]["side"], recs[i]["limit_px"])][:400]})
        mismatch = [k for k in want if k in got and want[k] != got[k]]
        out.append({"result": "PASS" if not mismatch and not early else "FAIL", "fields_that_differ_from_the_reference": mismatch, **{k: v for k, v in got.items() if k != "decisions_that_differ"},
                    "decisions_that_differ": len(got["decisions_that_differ"])})
    return out


def by_t(recs: list[dict], order: dict) -> int:
    for r in recs:
        if r["ticker"] == order["ticker"] and r["second"] == order["sec"]:
            return r["t_s"]
    raise KeyError(order)


def late_hourly(ctx, inp: dict, base: list[dict]) -> list[dict]:
    """The look-ahead correction under late hourly data, which the fixture cannot express (its candles carry no receipt
    time): (a) a REVISED copy of a candle received later must change nothing at any second; (b) candles received 20 s
    after their minute's end must leave every second before the minute's end unchanged, give no ladder value for those
    20 s, and never use a minute that has not ended."""
    out = []
    event = next(iter(inp["ladder_candles"]))
    with_ladder = [r for r in base if r["has_ladder"]]
    minute = with_ladder[len(with_ladder) // 3]["minute_read_end_s"]
    target = [dict(r) for r in inp["ladder_candles"][event] if int(r["end_period_ts"]) == minute]
    revised = []
    for r in target:
        r = json.loads(json.dumps(r))
        r["yes_bid"]["close_dollars"], r["yes_ask"]["close_dollars"] = "0.0100", "0.0300"
        revised.append(r)
    end = int(target[0]["end_period_ts"])
    recs, ch, _ = run_chain(ctx, inp, extra_candles=[(event, revised, end + 25)])
    differ = [i for i in range(len(base)) if signature(base[i]) != signature(recs[i])]
    out.append({"name": "a revised copy of one minute's candles, received 25 s after the minute ended", "result": "PASS" if not differ and ch.counts["late_candle_updates_ignored"] > 0 else "FAIL",
                "rows_that_differ": len(differ), "copies_sent": len(revised), "copies_that_differed_and_were_ignored": ch.counts["late_candle_updates_ignored"]})
    delay = 20
    recs, _, _ = run_chain(ctx, inp, candle_delay_s=delay)
    wrong = []
    for b, r in zip(base, recs):
        waiting = r["t_s"] - r["minute_read_end_s"] < delay
        if waiting:
            if r["has_ladder"] or r["side"] is not None:
                wrong.append(r["t_s"])
        elif signature(b) != signature(r):
            wrong.append(r["t_s"])
    out.append({"name": f"every hourly candle received {delay} s after its minute ended", "result": "PASS" if not wrong else "FAIL",
                "seconds_with_a_ladder_value_before_its_candle_arrived_or_changed_afterwards": len(wrong), "earliest": min(wrong) if wrong else None,
                "seconds_without_a_ladder_value_while_waiting": sum(1 for r in recs if r["t_s"] - r["minute_read_end_s"] < delay),
                "orders_decided": sum(r["side"] is not None for r in recs), "orders_decided_with_no_delay": sum(r["side"] is not None for r in base)})
    return out


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--artifact", required=True, help="the extracted, manifest-verified handoff")
    ap.add_argument("--out", required=True)
    ap.add_argument("--quick", action="store_true", help="columns, decisions, fills and the clock check only (no later changes, no records with holes, no day boundary)")
    ap.add_argument("--rollover-out", help="write the SYNTHETIC ladder-hour rollover record and the frozen batch code's output for it here, "
                                           "for the engine's test of it through the series run, and stop: NOT a parity run (its --out says so)")
    a = ap.parse_args()
    root = Path(a.artifact).resolve()
    sys.path.insert(0, str(HERE))
    sys.path.insert(0, str(root / "reference"))
    started = time.time()
    from chain import WRAPPER_VERSION
    from strategy_a_reference import suites
    ctx = suites.Context()
    import numpy, pandas, scipy
    inp = json.loads((root / "fixtures" / "scenario" / "input.json").read_text())
    exp = json.loads((root / "fixtures" / "scenario" / "expected.json").read_text())
    if a.rollover_out:
        import holes
        Path(a.rollover_out).write_text(json.dumps(holes.rollover_fixture(ctx, inp, exp, sys.modules[__name__]), allow_nan=True) + "\n")
        Path(a.out).write_text(json.dumps({"what": "the ladder-hour rollover fixture only: NOT a parity run", "result": "NOT A PARITY RUN", "complete": False}) + "\n")
        print(f"rollover fixture written: {a.rollover_out} (not a parity run)")
        return 0
    report = {"what": "live chain against the handoff's SYNTHETIC scenario; says nothing about any market", "wrapper": WRAPPER_VERSION, "policy": ctx.pol.VERSION,
              "config_digest": ctx.pol.CONFIG.digest(), "model_digest": ctx.model["digest"], "python": sys.version.split()[0], "numpy": numpy.__version__,
              "pandas": pandas.__version__, "scipy": scipy.__version__, "tolerance": {"absolute": ATOL, "relative": RTOL}}
    recs, ch, ev = run_chain(ctx, inp)
    cols = compare_columns(exp["per_second"], recs)
    report["per_second"] = cols
    decided = sum(r["side"] is not None for r in recs)
    report["decisions"] = {"orders_expected": exp["orders_decided"], "orders_from_the_chain": decided,
                           "exact_fields": ["eligible", "gate_*", "reason", "side", "limit_px", "quantity", "second", "t_s"]}
    got_fills = fills(ctx, ch, ev, recs, "base")
    report["fills"] = {name: compare_ledger(exp["ledgers"][name], got_fills[variant], recs) for name, variant in VARIANTS}
    report["later_changes"] = [] if a.quick else later_changes(ctx, inp, exp, recs, got_fills["one second"])
    report["late_hourly_updates"] = [] if a.quick else late_hourly(ctx, inp, recs)
    import holes
    report["feed_holes"] = holes.run(ctx, inp, sys.modules[__name__], quick=a.quick)
    report["day_boundary"] = None if a.quick else holes.day_check(ctx, inp, sys.modules[__name__])
    report["chain_counts"] = ch.counts
    ok = (cols["earliest_divergence"] is None and decided == exp["orders_decided"] and all(v["earliest_divergence"] is None for v in report["fills"].values())
          and all(x["result"] == "PASS" for x in report["later_changes"] + report["late_hourly_updates"]) and report["feed_holes"]["result"] == "PASS"
          and (a.quick or report["day_boundary"]["result"] == "PASS"))
    report["complete"] = not a.quick
    report["result"] = "PASS" if ok else "FAIL"
    report["seconds"] = round(time.time() - started, 1)
    Path(a.out).write_text(json.dumps(report, indent=1, allow_nan=False) + "\n")
    print(f"parity {report['result']}  rows {cols['rows_from_the_chain']}/{cols['rows_expected']}  orders {decided}/{exp['orders_decided']}  "
          f"earliest divergence {cols['earliest_divergence']}  feed holes {report['feed_holes']['result']}  "
          f"day boundary {'not run' if a.quick else report['day_boundary']['result']}  {report['seconds']} s")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
