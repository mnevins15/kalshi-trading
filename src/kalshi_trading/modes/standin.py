"""A SCRIPTED STAND-IN for the strategy and a made-up scenario, so that the pilot path (authorization -> messages ->
safeguards -> engine -> exchange -> reconciliation -> three ledgers) can be run where the private handoff is absent:
in CI, and on a new server before the handoff is copied to it.

It is NOT Strategy A and shares nothing with it: its "decisions" are a fixed list of orders at fixed seconds, and its
"frozen simulation" is a few lines that fill one contract at the best ask on arrival. It can never unlock a BTC mode
(`IS_REAL` is False, and the live loop refuses it on any crypto ticker).
"""
from __future__ import annotations

import json
from decimal import Decimal

from ..money import ONE
from ..strategy import Decision
from ..strategy_a import live
from ..strategy_a.client import reference_order_fee

PIN = "SCRIPTED STAND-IN (not Strategy A)"
TICKER = "SYNPIPE-A"
T0_S = 1_795_000_200                    # a made-up second on 2026-11-18, outside the protected window
# second of the market -> (side, economic limit, modeled fair value). Three YES buys, a pause, three NO buys.
SCRIPT = {60: ("yes", "0.55", "0.60"), 61: ("yes", "0.55", "0.60"), 62: ("yes", "0.56", "0.61"),
          200: ("no", "0.50", "0.55"), 201: ("no", "0.50", "0.55"), 202: ("no", "0.50", "0.55")}


def scenario(*, seconds_before: int = 20, seconds_after: int = 5, ticker: str = TICKER, t0_s: int = T0_S) -> dict:
    """Made-up Kalshi-shaped messages for one 15-minute market: a snapshot, then one small book change a second."""
    ws = [[-float(seconds_before), 1, json.dumps({"type": "orderbook_snapshot", "sid": 1, "seq": 1, "sending_ts_ms": (t0_s - seconds_before) * 1000, "msg": {
        "market_ticker": ticker, "yes_dollars_fp": [["0.0200", "900.00"], ["0.5200", "50.00"]], "no_dollars_fp": [["0.0200", "900.00"], ["0.4600", "50.00"]]}})]]
    for n, s in enumerate(range(-seconds_before + 1, 900 + seconds_after)):
        at = s + 0.4
        ws.append([at, 1, json.dumps({"type": "orderbook_delta", "sid": 1, "seq": n + 2, "sending_ts_ms": round((t0_s + at) * 1000) - 20, "msg": {
            "market_ticker": ticker, "price_dollars": "0.0200", "delta_fp": "1.00" if n % 2 == 0 else "-1.00", "side": "yes"}})])
    return {"note": "MADE-UP messages for the scripted stand-in; not market data", "t0_ns": t0_s * 10**9, "kalshi_ws": ws,
            "markets": {ticker: {"open_ns": t0_s * 10**9, "close_ns": (t0_s + 900) * 10**9, "yes_won": 1.0}}}


class StandInSimulator:
    """Stands where the isolated strategy process stands for `pilot_run.frozen_simulation`: one contract at the best
    ask one second after the decision, our own earlier orders taken off the book. Plumbing only."""

    def request(self, req: dict, timeout: float | None = None) -> dict:     # the strategy process's own signature
        assert req["op"] == "simulate"
        out = {}
        for ticker, orders in req["orders"].items():
            mirror, taken, rows = live.BookMirror([ticker]), {}, []
            for t_ns, _, conn, raw in req["ws"]:
                mirror.hold(t_ns, conn, raw)
            open_ns = req["markets"][ticker][0]
            for side01, sec, limit_px in orders:
                side, limit = ("yes", "no")[side01], Decimal(limit_px) / 10000
                arrive = open_ns + (sec + 1) * 10**9
                mirror.advance(arrive)
                asks = mirror.asks(ticker, taken)
                best = (asks[side01][0] if asks and asks[side01] else None)
                got = best is not None and best[0] <= limit
                if got:
                    taken[(side, best[0])] = taken.get((side, best[0]), Decimal(0)) + ONE
                rows.append({"side": side01, "second": sec, "limit_px": limit_px, "status": "ok", "arrival_ms": arrive // 10**6, "flagged": False,
                             "got_hundredths": 100 if got else 0, "cost_micro": int(best[0] * 1_000_000) if got else 0,
                             "fee_direct_micro": int(reference_order_fee([(best[0], ONE)]) * 1_000_000) if got else 0})
            out[ticker] = rows
        return {"fills": out}


class ScriptedStrategy:
    NAME = "scripted stand-in"
    MODEL_PIN = PIN
    IS_REAL = False
    required_margin = Decimal("0.02")

    def __init__(self, market: dict, script: dict | None = None):
        self.market, self.ticker = market, market["ticker"]
        self.script = SCRIPT if script is None else script
        self.first_ts = None
        self.worker = StandInSimulator()

    def on_event(self, ev: dict) -> None:
        pass

    def decide(self, ts: int) -> Decision:
        if self.first_ts is None:
            self.first_ts = ts
        sec = (ts - self.market["open_ts"]) // 1000
        if not 0 <= sec < (self.market["close_ts"] - self.market["open_ts"]) // 1000:
            return Decision(ts, self.ticker, {"row": False}, "no row: the market is not open at this second")
        feats = {"seen_from_open": self.first_ts <= self.market["open_ts"]}       # a process started mid-market did not see it whole
        o = self.script.get(sec)
        if o is None:
            return Decision(ts, self.ticker, {"scripted": False}, "scripted: nothing at this second", features=feats)
        side, limit, fair = o
        return Decision(ts, self.ticker, {"scripted": True}, None, side, ONE, Decimal(limit), Decimal(fair), feats)

    def close(self) -> None:
        pass


# ------------------------------------------------------------------------------------------- a series, scripted
SERIES = "SYNPIPE"


def series_scenario(n_markets: int = 2, *, t0_s: int = T0_S, lead_s: int = 30, result_after_s: int = 20, results=("yes", "no"), series: str = SERIES,
                    reconnect_s: int | None = None) -> dict:
    """Made-up messages for `n_markets` 15-minute markets one after the other: a listing every 15 seconds that shows a
    market from five minutes before its open (and, from `result_after_s` after its close, its result; never, where
    `results` holds None for it), a book snapshot for each market the second after the listing first shows it, and one
    small book change a second. The book messages are numbered on one subscription, as the exchange numbers them.
    `reconnect_s` (seconds after `t0_s`) begins a second connection there: its numbering starts again, and it opens
    with a snapshot of every market then carried, as the exchange sends one to a connection that has just subscribed."""
    def iso(s):
        from datetime import datetime, timezone
        return datetime.fromtimestamp(s, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    def snapshot(t, at):
        nonlocal seq
        seq += 1
        ws.append([at, conn, json.dumps({"type": "orderbook_snapshot", "sid": 5, "seq": seq, "sending_ts_ms": round((t0_s + at) * 1000) - 20, "msg": {
            "market_ticker": t, "yes_dollars_fp": [["0.0200", "900.00"], ["0.5200", "50.00"]], "no_dollars_fp": [["0.0200", "900.00"], ["0.4600", "50.00"]]}})])
    tickers = [f"{series}-{chr(65 + i)}" for i in range(n_markets)]
    life = {t: (t0_s + 900 * i, t0_s + 900 * (i + 1)) for i, t in enumerate(tickers)}
    won = {t: results[i % len(results)] for i, t in enumerate(tickers)}
    end_s = t0_s + 900 * n_markets + result_after_s + 20
    rest, ws, seq, conn = [], [], 0, 1
    for s in range(t0_s - lead_s, end_s, 15):
        rows = []
        for i, t in enumerate(tickers):
            o, c = life[t]
            if (i == 0 or o - 300 <= s) and s < c + 600:         # listed five minutes before its open, and for ten minutes after its close
                done = won[t] is not None and s >= c + result_after_s
                rows.append({"ticker": t, "event_ticker": t, "open_time": iso(o), "close_time": iso(c), "status": "finalized" if done else "active",
                             "floor_strike": 50000.5, "result": won[t] if done else "", "expiration_value": "50001.25" if done else ""})
        rest.append([float(s - t0_s), 1, json.dumps({"markets": rows, "cursor": ""})])
    first_listed = {t: next(at for at, _, raw in rest if f'"{t}"' in raw) for t in tickers}
    for s in range(t0_s - lead_s + 1, end_s):
        at = s - t0_s + 0.4
        if reconnect_s is not None and s - t0_s == reconnect_s:
            conn, seq = 2, 0
            for t in tickers:                                    # every market the connection carries: listed, and not long closed
                if first_listed[t] + 1 < s - t0_s and s < life[t][1] + 180:
                    snapshot(t, at - 0.2)
        for t in tickers:
            if first_listed[t] + 1 == s - t0_s:                  # its snapshot: the second after the listing that first showed it
                snapshot(t, at - 0.2)
        open_now = [t for t in tickers if life[t][0] - lead_s <= s < life[t][1] + 5 and first_listed[t] + 1 < s - t0_s]
        for t in open_now[:1] or tickers[:1]:
            seq += 1
            ws.append([at, conn, json.dumps({"type": "orderbook_delta", "sid": 5, "seq": seq, "sending_ts_ms": round((t0_s + at) * 1000) - 20, "msg": {
                "market_ticker": t, "price_dollars": "0.0200", "delta_fp": "1.00" if seq % 2 == 0 else "-1.00", "side": "yes"}})])
    return {"note": "MADE-UP messages for the scripted stand-in; not market data", "t0_ns": t0_s * 10**9, "kalshi_ws": ws, "kalshi_rest": rest,
            "markets": {t: {"open_ns": life[t][0] * 10**9, "close_ns": life[t][1] * 10**9, "yes_won": None if won[t] is None else float(won[t] == "yes")}
                        for t in tickers}}


class ScriptedCore:
    """Stands where `strategy_a.client.Core` stands in a run over a series: every listed market "priced" once a second
    from the fixed script. It learns the markets from the listing texts it is handed, as the frozen code does.
    Plumbing only; it is not Strategy A and shares nothing with it."""

    MODEL_PIN = PIN
    APPROVED = False
    required_margin = Decimal("0.02")

    def __init__(self, script: dict | None = None):
        self.script = SCRIPT if script is None else script
        self.markets: dict = {}                              # ticker -> (open s, close s)
        self.first_row: dict = {}                            # ticker -> second of the market at its first row
        self.rows: dict = {}
        self.fault: str | None = None
        self.refusals: list = []
        self.stepped: int | None = None
        self.steps = 0
        self.streams: dict = {}                              # stream -> messages handed in
        self.slow: list = []                                 # every slow input handed in: (kind, payload)
        self.worker = StandInSimulator()

    def on_event(self, ev: dict) -> None:
        src = ev["source"]
        if "raw" not in ev:
            self.slow.append((src, {k: v for k, v in ev.items() if k != "source"}))
            return
        self.streams[src] = self.streams.get(src, 0) + 1
        if src == "kalshi_rest":
            from ..strategy_a import roll
            for m in roll.parse_markets(ev["raw"])[0]:
                self.markets[m["ticker"]] = (m["open_s"], m["close_s"])

    def ask(self, req: dict, timeout: float | None = None) -> dict | None:
        if self.fault:
            return None
        if req.get("op") == "contract":
            return {"contract": {"markets": len(self.markets), "note": "scripted stand-in: nothing is checked"}, "markets": []}
        return {"ok": True}

    def step(self, ts: int) -> dict | None:
        t = ts // 1000
        if self.fault:
            return None
        if self.stepped is not None and t <= self.stepped:
            if t < self.stepped:
                self.fault = f"second {t} asked for after second {self.stepped}"
                return None
            return self.rows
        self.stepped, self.rows = t, {}
        self.steps += 1
        for ticker, (o, c) in self.markets.items():
            if o <= t < c:
                sec = t - o
                self.first_row.setdefault(ticker, sec)
                x = self.script.get(sec)
                self.rows[ticker] = {"ticker": ticker, "t_s": t, "second": sec, "eligible": True, "mid": 0.5, "S3": 0.6, "S3_took_the_realized_value": False,
                                     "ladder_value": 0.55, "flow_30": 0.3, "value_blocker": None, "strike_source": "listed",
                                     "seen_from_open": self.first_row[ticker] == 0, "kalshi_hole_in_market": False, "kalshi_reconnections": 0,
                                     "side": x[0] if x else None, "limit": x[1] if x else None, "fair": x[2] if x else None}
        return self.rows

    def close(self) -> None:
        pass


class ScriptedView:
    """One market's view of a `ScriptedCore`, in the shape the live loop asks of a strategy."""

    NAME = "scripted stand-in"
    MODEL_PIN = PIN
    IS_REAL = False
    required_margin = Decimal("0.02")

    def __init__(self, market: dict, core: ScriptedCore):
        self.market, self.ticker, self.core, self.worker = market, market["ticker"], core, core.worker

    def on_event(self, ev: dict) -> None:
        self.core.on_event(ev)

    def decide(self, ts: int) -> Decision:
        rows = self.core.step(ts)
        if rows is None:
            return Decision(ts, self.ticker, {"strategy_process": False}, f"fault: {self.core.fault}")
        r = rows.get(self.ticker)
        if r is None:
            return Decision(ts, self.ticker, {"row": False}, "no row: the market is not open at this second")
        feats = {"seen_from_open": r["seen_from_open"]}
        if r["side"] is None:
            return Decision(ts, self.ticker, {"scripted": False}, "scripted: nothing at this second", features=feats)
        return Decision(ts, self.ticker, {"scripted": True}, None, r["side"], ONE, Decimal(r["limit"]), Decimal(r["fair"]), feats)

    def close(self) -> None:
        pass
