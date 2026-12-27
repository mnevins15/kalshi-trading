"""The strategy process: one JSON object per line in, one per line out. RUNS ONLY IN THE ISOLATED STRATEGY ENVIRONMENT.

    .venv-strategy/bin/python -I -B src/kalshi_trading/strategy_a/worker.py --artifact artifacts/strategy-a-<digest>

It holds the frozen code, the registered model file and the live chain. It has no credentials, makes no network
connection and writes only inside its own scratch folder. The engine starts it with an empty environment and without
a network (or reaches one that systemd started that way), feeds it the messages it received and asks it to price each
second. Before any handoff code runs it asks the kernel which network interfaces exist; the engine refuses a process
that reports anything but loopback, or another folder than the approved one.

Requests
  {"op": "step", "t": <epoch second>, "events": [[kind, t_ns, wall_ns, connection, raw], ...]}   -> {"rows": [...]}
        kind: kalshi | kalshi_rest | coinbase | kraken | bitstamp. Events must be stamped at or before t, in order.
  {"op": "minutes", "rows": [[t, low, high, open, close], ...], "received_s": s}
  {"op": "option_trades", "rows": [[ten columns], ...], "received_s": s}
  {"op": "ladder_listing", "markets": [...]}                                                     -> {"ok": true} or {"refused": why}
        refused: the frozen table cannot tell which of two events is the hour's ladder; the listing held before stays.
  {"op": "ladder_candles", "event": e, "rows": [...], "received_s": s}
  {"op": "simulate", "ws": [[t_ns, wall_ns, connection, raw], ...], "markets": {ticker: [open_ns, close_ns]},
   "orders": {ticker: [[side 0/1, second, limit_px], ...]}, "variant": "one second"}             -> {"fills": {...}}
        the frozen one-second arrival and fill code on a recorded stream: the uncapped research ledger. Beside it:
        "tape" (the frozen reader's counts), "book" (`book_states`) and "text" (`text_digest` of the messages as they
        arrived HERE, so that the engine can tell that what the frozen reader read is what the engine received).
  {"op": "contract", "last": n}                                                                  -> {"contract": {...}, "markets": [...]}
        the frozen `KalshiPass.contract_check` and `market_rows` on what was received: the listed strike against the
        average computed from the index, the listed settlement value against it, the result against the rule.
  {"op": "counts"}                                                                               -> {"counts", "sizes", "max_rss_kb"}
  {"op": "close"}
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import resource
import socket
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent


def book_states(m, variant, last_second: int) -> dict:
    """What the frozen fill code finds at the arrival of an order decided at each second the rule decides (0 to
    `last_second`), read by the frozen `e014.sim.Market.state` exactly as the frozen `e021.replay.ioc_buy` reads it
    first: "ok" (the book is known), "unavailable" (unknown: no snapshot yet, a loss, a change without the exchange's
    stamp) or "closed". Counts, the first second that is not "ok", and `runs`: the same states as stretches of equal
    state, [first second, last second, state], in order (a record that covers only part of a market, as the feed
    check's sample does, is "unavailable" before its first snapshot and after its end by construction: the stretches
    show what lies between). No order is involved."""
    tally, first, runs = {"ok": 0, "unavailable": 0, "closed": 0}, None, []
    for sec in range(int(last_second) + 1):
        state = m.state(sec + variant.rows_later, variant.k)
        tally[state] = tally.get(state, 0) + 1
        if state != "ok" and first is None:
            first = {"second": sec, "state": state}
        if runs and runs[-1][2] == state:
            runs[-1][1] = sec
        else:
            runs.append([sec, sec, state])
    return {"seconds": int(last_second) + 1, "first_second": 0, "last_second": int(last_second), **tally, "first_not_ok": first,
            "arrival": variant.name, "runs": runs}


def text_digest(texts) -> dict:
    """How many message texts, and the SHA-256 of them in order, each as its length in bytes (eight bytes, big-endian)
    and then its bytes, so that no two different sequences of texts give the same input: the same reckoning as
    `client.text_digest` on the engine's side. Equal digests say the text that reached the frozen reader is, character
    for character and message for message, the text the engine received; nothing here reads or changes a message."""
    h, n = hashlib.sha256(), 0
    for raw in texts:
        b = raw.encode("utf-8", "surrogatepass")
        h.update(len(b).to_bytes(8, "big") + b)
        n += 1
    return {"messages": n, "sha256": h.hexdigest()}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--artifact", required=True)
    a = ap.parse_args()
    root = Path(a.artifact).resolve()
    seen = {"net": sorted(name for _, name in socket.if_nameindex()), "uid": os.getuid(), "artifact": str(root)}
    sys.path.insert(0, str(HERE))
    sys.path.insert(0, str(root / "reference"))
    out = sys.stdout
    sys.stdout = sys.stderr                       # nothing but protocol lines on the real stdout

    def send(obj) -> None:
        out.write(json.dumps(obj, allow_nan=False) + "\n")
        out.flush()

    from chain import SECOND, WRAPPER_VERSION, LiveChain, jsonable
    from strategy_a_reference import execution, suites
    ctx = suites.Context()
    import numpy, pandas, scipy
    chain = LiveChain(ctx)
    send({"hello": {**seen, "wrapper": WRAPPER_VERSION, "policy": ctx.pol.VERSION, "config_digest": ctx.pol.CONFIG.digest(), "model_digest": ctx.model["digest"],
                    "model_fitted_through": ctx.model["fitted_through"], "registration": ctx.registration.get("registration"),
                    "python": sys.version.split()[0], "numpy": numpy.__version__, "pandas": pandas.__version__, "scipy": scipy.__version__,
                    "quantity": ctx.pol.CONFIG.quantity, "margin": ctx.pol.CONFIG.margin, "fee_rate": ctx.pol.CONFIG.fee_rate, "last_second": ctx.pol.CONFIG.last_second}})
    sims = 0
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
            op = req.get("op")
            if op == "step":
                for kind, t, wall, conn, raw in req.get("events", []):
                    if t > req["t"] * SECOND:
                        raise ValueError("an event stamped after the second it was sent with")
                    if kind == "kalshi":
                        chain.on_kalshi(t, wall, conn, raw)
                    elif kind == "kalshi_rest":
                        chain.on_kalshi(t, wall, conn, raw, rest=True)
                    elif kind in chain.venues:
                        chain.on_venue(kind, t, wall, conn, raw)
                    else:
                        raise ValueError(f"unknown stream {kind!r}")
                send({"rows": [jsonable(r) for r in chain.tick(int(req["t"]))]})
            elif op == "minutes":
                chain.add_minutes(req["rows"], req.get("received_s"))
                send({"ok": True, "minutes": len(chain.minutes)})
            elif op == "option_trades":
                chain.add_option_trades(req["rows"], req.get("received_s"))
                send({"ok": True, "option_trades": len(chain.option_rows)})
            elif op == "ladder_listing":
                try:
                    chain.set_ladder_listing(req["markets"])
                except RuntimeError as e:         # the frozen table's own refusal; nothing was changed
                    send({"refused": str(e), "hourly_events": len(chain._events)})
                else:
                    send({"ok": True, "hourly_events": len(chain._events)})
            elif op == "ladder_candles":
                chain.add_ladder_candles(req["event"], req["rows"], req.get("received_s"))
                send({"ok": True})
            elif op == "simulate":
                sims += 1
                markets = {t: (int(o), int(c)) for t, (o, c) in req["markets"].items()}
                root_dir = ctx.scratch(f"sim_{sims}")
                counts = execution.build_tapes(ctx.tape, [(t, w, c, 1, raw) for t, w, c, raw in req["ws"]], markets, root_dir)
                variant = ctx.replay.VARIANTS[req.get("variant", "one second")]
                fills, books = {}, {}
                for ticker, orders in req["orders"].items():
                    m = ctx.sim.Market(root_dir / f"{ticker}.npz")
                    fills[ticker] = execution.run_orders(ctx.replay, ctx.sim, ctx.tape, m, [tuple(o) for o in orders], variant)
                    books[ticker] = book_states(m, variant, ctx.pol.CONFIG.last_second)
                # `fills` is what it always was. `tape` (the frozen reader's own counts of what it was given) and `book`
                # (what the frozen fill code would find at the arrival of an order decided at each second the rule
                # decides, whether or not one was) are evidence for the engine's launch criteria: no order is made
                # for them, and nothing the rule reads depends on them.
                send({"fills": jsonable(fills), "tape": counts, "book": books, "text": text_digest(raw for _t, _w, _c, raw in req["ws"])})
            elif op == "contract":
                last = int(req.get("last", 8))
                send({"contract": jsonable(chain.kalshi.contract_check()), "markets": jsonable(chain.kalshi.market_rows()[-last:] if last > 0 else [])})
            elif op == "counts":
                send({"counts": chain.counts, "sizes": chain.sizes(), "max_rss_kb": resource.getrusage(resource.RUSAGE_SELF).ru_maxrss})
            elif op == "close":
                send({"ok": True})
                return 0
            else:
                raise ValueError(f"unknown request {op!r}")
        except Exception as e:                    # the engine treats any error as a fault and stops deciding
            send({"error": f"{type(e).__name__}: {e}"})
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
