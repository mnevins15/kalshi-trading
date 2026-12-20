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
