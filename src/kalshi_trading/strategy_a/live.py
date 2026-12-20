"""Engine-side live plumbing for Strategy A: standard library only, exercised with recorded and synthetic messages.

  RawHub          receives raw messages from any transport, stamps them, numbers connections, tracks silence and clock
                  drift, and hands them to the existing `live_loop.LiveLoop` (which keeps its release and parity gates).
  MinuteBuilder   one-minute spot closes from Coinbase trades (the handoff: "a live system builds minutes from trades").
  HourlyQuotes    the hourly ladder's bid and ask at each minute end, read from its books (the handoff: "a live system
                  must read the hourly books itself at each minute end").
  safeguards      execution checks added on top of the frozen rule. They can only BLOCK a signal, never create or
                  change one, and every blocked signal is returned for the record.
  open_source     the only place a BTC data connection could be opened. Refuses until the owner has acknowledged the
                  release of the protected window, refuses Deribit outright, refuses under KT_OFFLINE.
"""
from __future__ import annotations

import json
import os
from dataclasses import replace
from datetime import datetime
from decimal import Decimal

from .. import guards
from ..engine import Health
from ..feeds import ClockDriftMonitor
from . import sources

NS = 1_000_000_000
STREAMS = ("kalshi", "kalshi_rest", "coinbase", "kraken", "bitstamp")


class SourceBlocked(guards.IsolationError):
    pass


def open_source(name: str, control_ledger, *, tickers=None, headers=None, connect=None):
    """Open one WebSocket source and subscribe. Never called by tests, CI, replay, parity or any startup path."""
    if os.environ.get("KT_OFFLINE") == "1":
        raise SourceBlocked("KT_OFFLINE=1: no data connection is opened")
    spec = sources.SOURCES[name]
    if spec["host"] in sources.BLOCKED_HOSTS:
        raise SourceBlocked(f"{name}: {sources.BLOCKED_HOSTS[spec['host']]}")
    guards.require_release(control_ledger)                       # raises NotReleased while the window is sealed
    if spec["transport"] != "websocket":
        raise SourceBlocked(f"{name} is polled over REST, not opened here")
    if connect is None:
        from .wsclient import WsClient as connect
    ws = connect(spec["host"], spec["path"], headers=headers or {})
    for msg in sources.subscriptions(name, tickers=tickers):
        ws.send_text(json.dumps(msg))
    return ws


class RawHub:
    """Stands where `feeds.Synchronizer` stands for `LiveLoop`: `drain()` and `status(now_ms)`."""

    def __init__(self, *, max_silence_ms: dict | None = None, options_max_age_ms: int = 600_000, drift: ClockDriftMonitor | None = None):
        self.max_silence_ms = {"kalshi": 5_000, **(max_silence_ms or {})}
        self.options_max_age_ms = options_max_age_ms
        self.drift = drift or ClockDriftMonitor()
        self.queue: list[dict] = []
        self.last: dict[str, int] = {}
        self.conn: dict[str, int] = {}
        self.reconnects: dict[str, int] = {}
        self.last_recv_ns = 0
        self.options_ok_ms: int | None = None

    def connected(self, stream: str) -> int:
        """A transport calls this for every new connection; the number travels with each message so that the frozen
        passes see the reconnection exactly as the research recorder's files showed it."""
        if stream in self.conn:
            self.reconnects[stream] = self.reconnects.get(stream, 0) + 1
        self.conn[stream] = self.conn.get(stream, 0) + 1
        return self.conn[stream]

    def on_raw(self, stream: str, raw: str, recv_ns: int, wall_ns: int | None = None, conn: int | None = None) -> None:
        if stream not in STREAMS:
            raise ValueError(f"unknown stream {stream!r}")
        recv_ns = max(recv_ns, self.last_recv_ns + 1)            # receipt stamps strictly increase: one timeline for every stream
        self.last_recv_ns = recv_ns
        wall_ns = recv_ns if wall_ns is None else wall_ns
        self.last[stream] = recv_ns // 1_000_000
        self.queue.append({"source": stream, "raw": raw, "recv_ns": recv_ns, "wall_ns": wall_ns, "conn": conn if conn is not None else self.conn.get(stream, 1),
                           "recv_ts": recv_ns // 1_000_000, "seq": None})
        if stream == "kalshi" and '"sending_ts_ms"' in raw:
            try:
                sent = json.loads(raw).get("sending_ts_ms")
                if sent:
                    self.drift.observe(wall_ns // 1_000_000, int(sent))
            except ValueError:
                pass

    def on_slow(self, kind: str, recv_ms: int, **payload) -> None:
        """minutes | option_trades | ladder_listing | ladder_candles, with the second it was received."""
        if kind == "option_trades":
            self.options_ok_ms = recv_ms
        self.queue.append({"source": kind, "recv_ts": recv_ms, "seq": None, "received_s": -(-recv_ms // 1000), **payload})

    def options_polled(self, recv_ms: int) -> None:
        """A successful poll that returned no new trade still shows the input is current."""
        self.options_ok_ms = recv_ms

    def drain(self) -> list[dict]:
        out, self.queue = self.queue, []
        return out

    def status(self, now: int) -> Health:
        for stream, limit in self.max_silence_ms.items():
            last = self.last.get(stream)
            if last is None:
                return Health(False, f"{stream}: nothing received yet")
            if now - last > limit:
                return Health(False, f"{stream}: silent for {now - last} ms")
        if self.options_ok_ms is None or now - self.options_ok_ms > self.options_max_age_ms:
            return Health(False, "options input not current: the model is not allowed to fall back silently to its realized-variance value")
        return self.drift.status()


class MinuteBuilder:
    """[t, low, high, open, close] for each finished minute, from Coinbase `match` messages. A trade is placed by the
    venue's own time when it parses, else by its receipt. A minute without a trade repeats the last close (a return
    of zero); a trade that arrives after its minute was closed is counted and left out. REPLACEMENT of the research
    input (the venue's candle history), which the handoff says a live system cannot reproduce exactly."""

    def __init__(self):
        self.open: dict[int, list] = {}
        self.last_close: float | None = None
        self.emitted_to: int | None = None
        self.late_trades = 0

    def on_raw(self, raw: str, recv_ns: int) -> None:
        if '"match"' not in raw and '"last_match"' not in raw:
            return
        try:
            d = json.loads(raw)
            if d.get("type") not in ("match", "last_match"):
                return
            px = float(d["price"])
            try:
                t = int(datetime.fromisoformat(str(d["time"]).replace("Z", "+00:00")).timestamp())
            except (KeyError, ValueError):
                t = recv_ns // NS
        except (ValueError, KeyError, TypeError):
            return
        minute = t // 60 * 60
        if self.emitted_to is not None and minute < self.emitted_to:
            self.late_trades += 1
            return
        c = self.open.get(minute)
        if c is None:
            self.open[minute] = [px, px, px, px]                 # low, high, open, close
        else:
            c[0], c[1], c[3] = min(c[0], px), max(c[1], px), px

    def finished(self, now_s: int) -> list[list]:
        """Candles of every minute that ended at or before `now_s` and was not handed out yet."""
        end = now_s // 60 * 60
        if self.emitted_to is None:
            if not self.open:
                return []
            self.emitted_to = min(self.open)
        out = []
        while self.emitted_to < end:
            c = self.open.pop(self.emitted_to, None)
            if c is None and self.last_close is not None:
                c = [self.last_close] * 4
            if c is not None:
                out.append([self.emitted_to, c[0], c[1], c[2], c[3]])
                self.last_close = c[3]
            self.emitted_to += 60
        return out


class HourlyQuotes:
    """Best YES bid and ask (one dollar less the best NO bid) of each hourly strike at a minute's end, in the shape of
    the exchange's candle rows that `e021.ladder` reads. A strike whose book is not known on the present connection
    gives no row. REPLACEMENT of the research input (public candles fetched later); equivalence is not verified."""

    def __init__(self):
        self.books: dict[str, dict] = {}

    def reconnected(self) -> None:
        self.books.clear()

    def on_raw(self, raw: str) -> None:
        try:
            d = json.loads(raw, parse_float=str)
            m = d.get("msg") or {}
            ticker = m.get("market_ticker")
            if d.get("type") == "orderbook_snapshot":
                self.books[ticker] = {side: {Decimal(str(p)): Decimal(str(q)) for p, q in (m.get(f"{side}_dollars_fp") or []) if Decimal(str(q)) > 0} for side in ("yes", "no")}
            elif d.get("type") == "orderbook_delta" and ticker in self.books:
                level = self.books[ticker][m["side"]]
                p = Decimal(str(m["price_dollars"]))
                q = level.get(p, Decimal(0)) + Decimal(str(m["delta_fp"]))
                if q > 0:
                    level[p] = q
                else:
                    level.pop(p, None)
        except (ValueError, KeyError, TypeError, ArithmeticError):
            return

    def minute_rows(self, end_s: int) -> list[dict]:
        rows = []
        for ticker, b in sorted(self.books.items()):
            row = {"ticker": ticker, "end_period_ts": int(end_s), "volume_fp": "0.00"}
            if b["yes"]:
                row["yes_bid"] = {"close_dollars": f"{max(b['yes']):.4f}"}
            if b["no"]:
                row["yes_ask"] = {"close_dollars": f"{1 - max(b['no']):.4f}"}
            if "yes_bid" in row and "yes_ask" in row:
                rows.append(row)
        return rows


def safeguards(d, *, now_ms: int, health: Health, max_decision_lag_ms: int = 300):
    """Additional execution safeguards on one decision. Returns (decision, blocked): `decision` is `d` itself when it
    asks for nothing or passes; otherwise the same decision with the order removed and the reason in `skip`, and
    `blocked` describes what was blocked, for the record. The frozen rule's own numbers are never altered."""
    if d.skip is not None:
        return d, None
    f = d.features
    why = None
    if not health.ok:
        why = health.reason
    elif now_ms - d.ts > max_decision_lag_ms:
        why = f"decided {now_ms - d.ts} ms after its second"
    elif f.get("seen_from_open") is False:
        why = "the market was not observed from its open (research took only markets seen whole)"
    if why is None:
        return d, None
    blocked = {"ts": d.ts, "ticker": d.ticker, "side": d.side, "limit": str(d.limit), "count": str(d.count), "why": why}
    return replace(d, skip=f"safeguard: {why}", side=None, count=None, limit=None), blocked
