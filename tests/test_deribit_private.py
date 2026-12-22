"""Parity of the DISABLED Deribit adapter on identical eligible inputs: the handoff's scenario, with its option trades
brought through the adapter (a fake stream, a fake history, the live record, the hub) instead of handed to the
strategy whole. Needs the imported handoff and the strategy environment; skipped without them. Nothing is opened:
the venue is the made-up one of `test_deribit.py`, answering from the scenario's own trades.
"""
import glob
import json
import math
import os
from datetime import datetime, timezone
from decimal import Decimal

import pytest

from kalshi_trading.live_loop import LiveLoop
from kalshi_trading.strategy_a import client, deribit, live, sources
from test_deribit import NS, Venue

D = Decimal
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
RECORDS = sorted(glob.glob(os.path.join(ROOT, "artifacts", "IMPORT_RECORD-*.json")))
HAVE = bool(RECORDS) and os.path.exists(os.path.join(ROOT, ".venv-strategy", "bin", "python"))
private = pytest.mark.skipif(not HAVE, reason="the private handoff or the strategy environment is not present")
MON = {1: "JAN", 2: "FEB", 3: "MAR", 4: "APR", 5: "MAY", 6: "JUN", 7: "JUL", 8: "AUG", 9: "SEP", 10: "OCT", 11: "NOV", 12: "DEC"}
ATOL, RTOL = 1e-12, 1e-9                    # the handoff's rule for per-second floats (`strategy_a/parity.py`)


@pytest.fixture(scope="module")
def art(tmp_path_factory):
    d = tmp_path_factory.mktemp("artifacts")
    with open(RECORDS[0]) as fh:
        rec = json.load(fh)
    rec["extracted_to"] = os.path.join(ROOT, rec["extracted_to"]) if not os.path.isabs(rec["extracted_to"]) else rec["extracted_to"]
    with open(d / os.path.basename(RECORDS[0]), "w") as fh:
        json.dump(rec, fh)
    return str(d), rec


@pytest.fixture(scope="module")
def scenario(art):
    fx = os.path.join(art[1]["extracted_to"], "fixtures", "scenario")
    with open(os.path.join(fx, "input.json")) as fh:
        inp = json.load(fh)
    with open(os.path.join(fx, "expected.json")) as fh:
        exp = json.load(fh)
    return inp, exp


def same(exp, got) -> bool:
    if isinstance(exp, float) and not isinstance(got, bool) and isinstance(got, (int, float)):
        return abs(exp - got) <= max(ATOL, RTOL * abs(exp))
    return type(exp) is type(got) and exp == got


def as_venue(rows):
    """The scenario's ten columns as the venue would send them: the instrument's name from strike, type and expiry
    (08:00 UTC), the Block RFQ id an integer, and made-up identifiers and prices beside them."""
    out = []
    for i, r in enumerate(sorted(rows, key=lambda r: r[0])):
        e = datetime.fromtimestamp(r[7] / 1000, timezone.utc)
        assert (e.hour, e.minute) == (8, 0)
        out.append({"timestamp": r[0], "iv": r[1], "index_price": r[2], "amount": r[3],
                    "instrument_name": f"BTC-{e.day}{MON[e.month]}{e.year % 100:02d}-{int(r[4])}-{'C' if r[5] else 'P'}",
                    "direction": r[6], "block_trade_id": r[8], "block_rfq_id": None if r[9] is None else int(r[9]),
                    "trade_id": str(50_000_000 + i), "trade_seq": 1_000 + i, "price": 0.05})
        back = sources.deribit_trade_row(out[-1])
        assert back[:7] == list(r[:7]) and back[7] == float(r[7]) and back[8] == r[8] and (back[9] is None) == (r[9] is None)
    return out


@private
def test_the_scenario_s_option_trades_through_the_adapter_give_the_reference_values_and_decisions_exactly(art, scenario):
    d, rec = art
    inp, exp = scenario
    rows = [r for day in inp["option_trades"].values() for r in day]
    trades = as_venue(rows)
    start = min(t["timestamp"] for t in trades) // 3_600_000 * 3_600_000          # the record begins on the hour before the first trade
    names = sorted({t["instrument_name"] for t in trades})
    venue = Venue(trades, listed={n: start - 1 for n in names})
    hub = live.RawHub()
    feed = deribit.OptionFeed(hub, start_ms=start)
    feed.send = lambda conn, text: True
    fetch = feed.fetch_with(venue, venue.instruments, lambda: None, sleep=lambda s: None, now=lambda: 0.0)

    core = client.Core(d, repo_root=ROOT, candidate=rec["outer_sha256"])
    strat, strat_b = (client.StrategyA({"ticker": t}, core=core) for t in ("SYN15M-A", "SYN15M-B"))
    try:
        strat.on_event({"source": "minutes", "rows": inp["spot_minutes"]})
        strat.on_event({"source": "ladder_listing", "markets": inp["ladder_listing"]})
        for event, rws in inp["ladder_candles"].items():
            strat.on_event({"source": "ladder_candles", "event": event, "rows": rws})
        t0 = inp["t0_ns"]
        ev = sorted([(t0 + round(at * 1e9), rank, n, stream, conn, raw) for rank, (key, stream) in enumerate(
            (("kalshi_ws", "kalshi"), ("kalshi_rest", "kalshi_rest"), ("coinbase", "coinbase"), ("kraken", "kraken"), ("bitstamp", "bitstamp")))
            for n, (at, conn, raw) in enumerate(inp[key])])
        loop = LiveLoop(strategy=strat, sync=hub, ticker="SYN15M-A", sink=lambda dec, h: None)
        loop_b = LiveLoop(strategy=strat_b, sync=hub, ticker="SYN15M-B", sink=lambda dec, h: None)
        first, last = -(-ev[0][0] // 10**9), ev[-1][0] // 10**9
        s0 = first - 120                                           # the adapter starts two minutes before the first decision
        feed.on_connection("connected", 1, None, s0 * 1000 * NS)
        sub = feed._sub_ids[1]
        feed.on_stream(json.dumps({"jsonrpc": "2.0", "id": sub, "result": [deribit.CHANNEL]}), (s0 * 1000 + 50) * NS, 1)
        streamed, i, seen = set(), 0, {}
        batches = []
        for s in range(s0, last + 1):
            now = s * 1000
            new = [t for t in trades if s0 * 1000 <= t["timestamp"] <= now - 250 and t["trade_id"] not in streamed]
            if new:                                                # the stream brings each trade 250 ms or more after its stamp
                streamed.update(t["trade_id"] for t in new)
                feed.on_stream(json.dumps({"jsonrpc": "2.0", "method": "subscription", "params": {"channel": deribit.CHANNEL, "data": new}}),
                               (now - 100) * NS, 1)
            feed.plan(s)
            text = fetch()
            if text != "{}":
                before = len(hub.queue)
                feed.on_answer(text, (now + 200) * NS)
                batches += [(e["received_s"], len(e["rows"]), json.loads(text)["asked"]) for e in hub.queue[before:] if e["source"] == "option_trades"]
            if s < first:
                continue
            while i < len(ev) and ev[i][0] <= s * 10**9:
                hub.on_raw(ev[i][3], ev[i][5], ev[i][0], conn=ev[i][4])
                i += 1
            loop.tick(s * 1000)
            loop_b.tick(s * 1000)
            for ticker, r in strat.rows.items():
                seen[(ticker, r["t_s"])] = dict(r)
        # the adapter's own account: no fault, every trade once, each batch received before the grid time that reads it
        assert feed.record.open_faults() == [] and feed.bootstrapped
        handed = sum(n for _, n, _ in batches)
        assert handed == len(feed.record.handed) == len({t["trade_id"] for t in trades if t["timestamp"] <= feed.record.edge()})
        for received_s, n, asked in batches[1:]:                  # after the start-up load: one read 30 s before each grid time
            end = max(b for _, b in asked)
            assert (end + deribit.MARGIN_MS) % deribit.GRID_MS == 0 and received_s * 1000 <= end + deribit.MARGIN_MS
        # every per-second value of both markets, the option layer's included, and every decision: the reference's
        ps = exp["per_second"]
        cols = [c for c in ps if c not in ("ticker", "t_s")]
        for c in ("u_iv1", "u_iv2", "sigma1", "option_trades_in_fit", "option_grid_ms", "S3", "S3_took_the_realized_value", "side", "limit_px",
                  "quantity", "reason"):
            assert c in cols
        wrong = []
        for k in range(len(ps["ticker"])):
            row = seen[(ps["ticker"][k], ps["t_s"][k])]
            for c in cols:
                if c == "trailing_means":                         # five columns, as the handoff stores them
                    parts = [(f"{c}[{j}]", ps[c][j][k], row[c][j]) for j in range(5)]
                else:
                    parts = [(c, ps[c][k], row.get(c))]
                for label, e, g in parts:
                    if not same(e, g):
                        wrong.append((ps["t_s"][k], ps["ticker"][k], label, e, g))
        assert wrong == [], f"earliest divergence: {sorted(wrong)[0]}, {len(wrong)} values in all"
        orders = sum(1 for k in range(len(ps["ticker"])) if ps["side"][k] is not None)
        fits = sum(1 for k in range(len(ps["ticker"])) if ps["S3_took_the_realized_value"][k] is False)
        assert orders > 100 and fits > 0                          # the comparison covers orders, and seconds on the option model's value
        assert core.fault is None and core.refusals == []
    finally:
        core.close()
