"""Shared pieces for tests of the live plumbing: a clock moved by hand, a stand-in for a market run, and the items a
source's thread would hand to the pump. Everything is made up; nothing here opens a connection."""
import json
import queue

from kalshi_trading.modes import standin
from kalshi_trading.strategy_a import live, pump

NS, MS = pump.NS, pump.MS
T0 = standin.T0_S                                    # 18 November 2026: outside the protected window
BASE = T0 * NS


class Hand:
    """A timeline moved by hand. `step` moves the wall clock away from it."""

    def __init__(self, s: int = T0):
        self.t, self.step = s * NS, 0

    def at(self, s: int, ms: int = 0):
        self.t = s * NS + ms * MS
        return self

    def now_ns(self):
        return self.t

    def wall_ns(self):
        return self.t + self.step

    def __call__(self):
        return self.t // MS

    def stepped_ms(self):
        return self.step // MS


class Recorder:
    """Stands where a market run stands: a real hub, and a list of everything the pump did to it."""

    def __init__(self):
        self.hub = live.RawHub()
        self.calls, self.health = [], None

    def on_raw(self, stream, raw, recv_ns, *, conn=None, wall_ns=None):
        self.hub.on_raw(stream, raw, recv_ns, wall_ns, conn)
        e = self.hub.queue[-1]
        self.calls.append(("raw", stream, e["recv_ns"], e["conn"], raw))

    def tick(self, now_ms):
        self.calls.append(("tick", now_ms))
        self.health = self.hub.status(now_ms)

    def raws(self):
        return [c[4] for c in self.calls if c[0] == "raw"]


def put(p, name, stamp, kind="raw", payload=None, gen=1):
    """What a source's thread would put in the inbox, with a stamp of the test's choosing."""
    src = p.sources[name]
    if kind == "raw":
        payload = src.screened(payload)                  # as the source's own thread does (the 5 pm policy's screen)
        if payload is None:
            return
    src._count += 1
    p.inbox.put((stamp, src.index, src._count, kind, name, gen, payload, stamp))


def up(p, name, stamp, tickers=(), gen=1):
    """Source `name` has connection number `gen` up, opened with a subscription naming `tickers`: what its thread
    would have done and said. From here `pump.send` reaches it; `sent` shows what it was asked to send."""
    src = p.sources[name]
    src.gen, src._live, src._why = gen, True, None
    put(p, name, stamp, "connected", tuple(tickers), gen)


def down(p, name, stamp, gen=1, why="closed by the server"):
    src = p.sources[name]
    src._live = False
    put(p, name, stamp, "closed", why, gen)


def sent(p, name) -> list[dict]:
    """The commands waiting in a reader's queue for its connection, oldest first (and taken off it)."""
    out, q = [], p.sources[name]._out
    while True:
        try:
            gen, text = q.get_nowait()
        except queue.Empty:
            return out
        out.append(dict(json.loads(text), _connection=gen))


def kmsg(seq, kind="orderbook_delta", sid=1, sent_ms=None, ticker="SYN-A", **msg):
    d = {"type": kind, "sid": sid, "seq": seq, "msg": {"market_ticker": ticker, **msg}}
    if sent_ms is not None:
        d["sending_ts_ms"] = sent_ms
    return json.dumps(d)


def iso(s: int) -> str:
    from datetime import datetime, timezone
    return datetime.fromtimestamp(s, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def listing(*markets) -> str:
    """A `GET /markets` answer: each market (ticker, open s, close s, {extra fields})."""
    rows = []
    for ticker, open_s, close_s, *more in markets:
        rows.append({"ticker": ticker, "event_ticker": ticker.rsplit("-", 1)[0] if ticker.count("-") > 1 else ticker, "open_time": iso(open_s),
                     "close_time": iso(close_s), "status": "active", "floor_strike": None, "result": "", "expiration_value": "", **(more[0] if more else {})})
    return json.dumps({"markets": rows, "cursor": ""})
