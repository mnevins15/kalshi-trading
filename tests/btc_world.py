"""A made-up BTC world for the continuous offline rehearsal (Prompt 24, section 2), at every source's transport
boundary: the fake connections and answers a run of `kt shadow run` meets, on the virtual timeline of `vtime.py`.

SYNTHETIC. Every price, book, trade, listing, strike, candle and option is invented here and says nothing about any
market. The shapes are the venues' documented messages as this engine reads them (the same shapes as the other fakes
of this suite, which cite their sources); none has met a host. Nothing here is a research recording.

One price path drives everything, so that what the run builds from the streams agrees with what the fake venues
publish afterwards, as it would on a real day where nothing was lost:
* `spot(s)` rises 90 dollars over each quarter-hour that opens at :00 and :30 and falls back over the next, with a
  small wiggle; takers buy while it rises and sell while it falls. Coinbase, Kraken and Bitstamp trade at it once a
  second, and their books sit a dollar either side of it.
* The index (Kalshi's `cfbenchmarks_value`, BRTI) is the spot plus one dollar, once a second, stamped at the second.
* A 15-minute market's strike is the average of the sixty index values before its open (the listing and the stream's
  own average agree), its result is YES when the sixty before its close average at least that.
* The 15-minute books stand still at 0.48 / 0.48 (mid 0.50), but for `cheap` markets (0.28 YES bid, 0.70 NO bid: a
  mispriced book the rule buys YES from). A size two cents deeper changes every two seconds so that the book's
  connection is never silent; its best quotes never change.
* The TEXT of Kalshi's book messages (`World(book_text=...)`, `BOOK_TEXTS`). The frozen fill reader reads the raw
  text, so the text is part of the fixture. "kalshi" (the default) is the positive shape: compact JSON, the envelope
  and the message keys in the order of the documentation's examples and of the approved handoff's scenario, every
  change with the exchange's own stamp `msg.ts_ms` (made up here, like every value of this world: an exchange stamp
  can only come from the exchange, and the engine never makes one). The others are CONTROLS: the same books in a text
  the frozen reader treats differently ("spaced", "reordered", "unstamped", "bad-stamp").
* The hourly ladder (KXBTCD): strikes every 250 dollars, books standing still for the hour at a probability that
  falls with the strike; the published one-minute candles close at the same quotes.
* Coinbase one-minute candles: the OHLCV of the same once-a-second trades, for any minute, history or live.
* Options (Deribit): one screen trade every 30 s, in turn on three daily expiries and five strikes, iv 45 to 47, by
  the documented JSON-RPC stream and the history method's pages, each trade the same in both.
"""
from __future__ import annotations

import json
import math
import re
import threading
import urllib.parse
from datetime import datetime, timezone
from decimal import Decimal as D
from zoneinfo import ZoneInfo

from vtime import MS, NS, FakeWs, VTime

from kalshi_trading.strategy_a import deribit, sources

UTC, NY = timezone.utc, ZoneInfo("America/New_York")
Q = 900
MON = "JAN FEB MAR APR MAY JUN JUL AUG SEP OCT NOV DEC".split()
LADDER_STEP = 250
LADDER_WIDTH = 12                       # strikes either side of the centre of the hour's ladder
LADDER_OPEN_S = 3 * 3600                # made up: each hourly event opens three hours before its close. The frozen rule needs
                                        # more than an hour (MAPPING.md: the quote at the end of the minute before an hour's
                                        # first market); the real schedule is not documented and is not assumed by the engine
OPTION_EVERY_MS = 30_000
OPTION_STRIKES = (58000, 59000, 60000, 61000, 62000)


def iso(s: float) -> str:
    return datetime.fromtimestamp(s, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def iso_ms(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1000, UTC).strftime("%Y-%m-%dT%H:%M:%S.") + f"{ms % 1000:03d}000Z"


# ---------------------------------------------------------------------------------------------------- the price path
def spot_f(s: int) -> float:
    phase = s % 1800
    tri = phase if phase < 900 else 1800 - phase                  # 0 .. 900 .. 0
    return round(59955.0 + 0.1 * tri + 3.0 * math.sin(2 * math.pi * s / 97), 2)


def spot(s: int) -> D:
    return D(f"{spot_f(s):.2f}")


def rising(s: int) -> bool:
    return s % 1800 < 900


def index(s: int) -> D:
    return spot(s) + 1


def window_average(close_s: int) -> D:
    """The average of the sixty index values stamped in [close - 60, close): the frozen pass's own sum, over 60."""
    return sum((index(s) for s in range(close_s - 60, close_s)), D(0)) / 60


# ---------------------------------------------------------------------------------------------------- names
def ny(s: int) -> datetime:
    return datetime.fromtimestamp(s, UTC).astimezone(NY)


def btc15(close_s: int) -> str:
    """KXBTC15M-<yy><MON><dd><HHMM>-<MM>, New York time of the close (as the fixtures of this suite name them)."""
    t = ny(close_s)
    return f"KXBTC15M-{t:%y}{MON[t.month - 1]}{t:%d}{t:%H%M}-{t:%M}"


def _ladder_close(ticker: str) -> int:
    """The close of a ladder strike's hourly event, from its name (New York time). An event of the made-up records
    (tests/test_pilot_live.py `ladder_record`) names its close in seconds."""
    if ticker.startswith("KXBTCD-H"):
        return int(ticker[len("KXBTCD-H"):].split("-", 1)[0])
    m = re.match(r"KXBTCD-(\d{2})([A-Z]{3})(\d{2})(\d{2})-T", ticker)
    yy, mon, dd, hh = m.groups()
    ny = datetime(2000 + int(yy), MON.index(mon) + 1, int(dd), int(hh), tzinfo=NY)
    return int(ny.timestamp())


def ladder_event(close_s: int) -> str:
    t = ny(close_s)
    return f"KXBTCD-{t:%y}{MON[t.month - 1]}{t:%d}{t:%H}"


def option_expiry(day_s: int) -> str:
    t = datetime.fromtimestamp(day_s, UTC)
    return f"{t.day}{MON[t.month - 1]}{t:%y}"


class World:
    """The venues. `vt` is the timeline; `cheap` the opens (s) of markets whose book is mispriced."""

    def __init__(self, vt: VTime, *, cheap=(), listed_ahead_s: int = 1800, result_after_s: int = 60, book_text: str = "kalshi"):
        assert book_text in BOOK_TEXTS, book_text
        self.vt, self.cheap = vt, set(cheap)
        self.book_text = book_text                       # the text of Kalshi's book messages (BOOK_TEXTS)
        self.book_clock: dict = {}                       # ticker -> the exchange's count of its book changes (`msg.clock`)
        self.listed_ahead_s, self.result_after_s = listed_ahead_s, result_after_s
        self.lock = threading.Lock()
        self.sockets: list = []
        self.listings: list = []
        self.candle_requests: list = []
        self.coinbase_gets: list = []
        self.option_gets: list = []
        self.headers_made = 0
        self.down: dict = {}                             # source -> [(from s, to s)]: its messages in these seconds are never sent
        self.refuse_connect: set = set()                 # hosts whose connection attempts fail
        self.get_fails: dict = {}                        # host -> [(from s, to s)]: its HTTPS GETs in these seconds get no answer
        self.failed_gets: list = []                      # (host, second) of each of them
        self.no_candle: set = set()                      # minutes for which Coinbase's history has no candle
        self.env, self.account = "prod", "acct-continuous"

    def now_s(self) -> int:
        return self.vt.now_ns() // NS

    # ------------------------------------------------------------------ the exchange client's reads (Kalshi REST)
    def ws_headers(self):
        self.headers_made += 1
        return {"KALSHI-ACCESS-KEY": "made-up-key", "KALSHI-ACCESS-TIMESTAMP": str(self.headers_made), "KALSHI-ACCESS-SIGNATURE": "made-up"}

    def market(self, open_s: int, now_s: int) -> dict:
        close_s = open_s + Q
        m = {"ticker": btc15(close_s), "event_ticker": btc15(close_s).rsplit("-", 1)[0], "open_time": iso(open_s), "close_time": iso(close_s),
             "status": "initialized", "floor_strike": None, "result": "", "expiration_value": "",
             "price_ranges": [{"start": "0.0000", "end": "1.0000", "step": "0.0100"}]}
        if now_s >= open_s:
            m.update(status="active", floor_strike=str(window_average(open_s)))
        if now_s >= close_s:
            m["status"] = "closed"
        if now_s >= close_s + self.result_after_s:
            final = window_average(close_s)
            m.update(status="finalized", expiration_value=str(final), result="yes" if final >= D(m["floor_strike"]) else "no")
        return m

    def ladder_markets(self, close_s: int, now_s: int) -> list[dict]:
        ev, centre = ladder_event(close_s), int(spot(close_s - 1800) // LADDER_STEP) * LADDER_STEP
        out = []
        for k in range(centre - LADDER_WIDTH * LADDER_STEP, centre + (LADDER_WIDTH + 1) * LADDER_STEP, LADDER_STEP):
            st = "active" if close_s - LADDER_OPEN_S <= now_s < close_s else ("initialized" if now_s < close_s - LADDER_OPEN_S else "closed")
            out.append({"ticker": f"{ev}-T{k}", "event_ticker": ev, "floor_strike": k, "open_time": iso(close_s - LADDER_OPEN_S), "close_time": iso(close_s),
                        "status": st})
        return out

    def ladder_quote(self, ticker: str) -> tuple[D, D]:
        """(YES bid, YES ask) of a ladder strike for its whole hour: a probability falling with the strike. A strike of the
        made-up records: the quote those records hold."""
        if ticker.startswith("KXBTCD-H"):
            return D("0.4000"), D("0.5000")
        k = int(ticker.rsplit("-T", 1)[1])
        p = min(0.95, max(0.05, 0.5 + (60000 - k) / 1000.0))
        p = round(p, 2)
        return D(str(round(p - 0.01, 2))).quantize(D("0.0001")), D(str(round(p + 0.01, 2))).quantize(D("0.0001"))

    def markets_text(self, query, *, control_ledger=None):
        from kalshi_trading import permissions
        permissions.shown(control_ledger)                       # what opened the gate just now comes with every call, as the real client's
        now_s = self.now_s()
        with self.lock:
            self.listings.append(dict(query, at_s=now_s))
        lo, hi = int(query.get("min_close_ts") or 0), int(query.get("max_close_ts") or 10**12)
        rows = []
        if query["series_ticker"] == "KXBTC15M":
            first = max(lo, now_s - 4 * 3600) // Q * Q
            for close_s in range(first, min(hi, now_s + Q + self.listed_ahead_s) + 1, Q):
                if lo <= close_s <= hi and close_s - Q <= now_s + self.listed_ahead_s:
                    rows.append(self.market(close_s - Q, now_s))
        elif query["series_ticker"] == "KXBTCD":
            first = max(lo, now_s - 3 * 3600) // 3600 * 3600
            for close_s in range(first, min(hi, now_s + 2 * 3600) + 1, 3600):
                if lo <= close_s <= hi and close_s % 3600 == 0:
                    rows += self.ladder_markets(close_s, now_s)
        return json.dumps({"markets": rows, "cursor": ""})

    def candles_text(self, tickers, start_ts, end_ts, *, control_ledger=None):
        from kalshi_trading import permissions
        permissions.shown(control_ledger)
        with self.lock:
            self.candle_requests.append((list(tickers), start_ts, end_ts, self.now_s()))
        out, now_s = [], self.now_s()
        for t in tickers:
            bid, ask = self.ladder_quote(t)
            close_s = _ladder_close(t)
            open_s = close_s - LADDER_OPEN_S
            # A candle for each whole minute the strike's market was open and that has ended: none for a period before
            # its open (an assumption of this fake: whether the exchange publishes one is not documented, and the
            # engine counts one it does publish as a difference, `ladder.reconcile`).
            out.append({"market_ticker": t, "candlesticks": [
                {"end_period_ts": e, "yes_bid": {"close_dollars": f"{bid:.4f}"}, "yes_ask": {"close_dollars": f"{ask:.4f}"}, "price": {"close_dollars": None},
                 "volume_fp": "0.00"} for e in range(-(-start_ts // 60) * 60, end_ts + 1, 60) if open_s + 60 <= e <= min(close_s, now_s)]})
        return json.dumps({"markets": out})

    # ------------------------------------------------------------------ HTTPS GETs (Coinbase candles, Deribit)
    def get(self, host, path, timeout):
        if any(a <= self.now_s() < b for a, b in self.get_fails.get(host, ())):
            with self.lock:
                self.failed_gets.append((host, self.now_s()))
            raise OSError("made up: the venue did not answer")
        if host == deribit.HOST:
            return self._deribit_get(path)
        assert host == "api.exchange.coinbase.com" and path.startswith("/products/BTC-USD/candles?"), (host, path)
        q = dict(urllib.parse.parse_qsl(path.split("?", 1)[1]))
        a = int(datetime.fromisoformat(q["start"].replace("Z", "+00:00")).timestamp())
        b = int(datetime.fromisoformat(q["end"].replace("Z", "+00:00")).timestamp())
        with self.lock:
            self.coinbase_gets.append((a, b, self.now_s()))
        now_s = self.now_s()
        rows = [self.candle(m) for m in range(-(-a // 60) * 60, b + 1, 60) if m + 60 <= now_s and m not in self.no_candle]
        return 200, json.dumps(rows[::-1]).encode()                       # newest first, as the venue gives them

    @staticmethod
    def candle(m: int) -> list:
        """The minute's OHLCV of Coinbase's once-a-second trades (0.01 each), as the stream would build it."""
        px = [spot_f(s) for s in range(m, m + 60)]
        return [m, min(px), max(px), px[0], px[-1], 0.6]

    # ------------------------------------------------------------------ options (Deribit), made up
    def expiries(self, now_ms: int) -> list[int]:
        """The three daily expiries (08:00 UTC) after now: their instruments were listed three days before each."""
        day = now_ms // 86_400_000 * 86_400
        first = day + 8 * 3600 if now_ms // 1000 < day + 8 * 3600 else day + 86400 + 8 * 3600
        return [first + i * 86400 for i in range(3)]

    def option_trade(self, k: int) -> dict:
        ts = k * OPTION_EVERY_MS
        exps = self.expiries(ts)
        exp, strike = exps[k % 3], OPTION_STRIKES[(k // 3) % len(OPTION_STRIKES)]
        cp = "C" if (k // 15) % 2 == 0 else "P"
        s = ts // 1000
        return {"timestamp": ts, "trade_seq": k // 3 + 1, "trade_id": str(500_000_000 + k), "instrument_name": f"BTC-{option_expiry(exp)}-{strike}-{cp}",
                "iv": round(45.0 + (k % 7) * 0.3, 2), "index_price": float(index(s)), "amount": 0.1, "direction": "buy" if rising(s) else "sell",
                "price": 0.0125, "mark_price": 0.0124, "tick_direction": 0}

    def option_trades(self, a_ms: int, b_ms: int) -> list[dict]:
        return [self.option_trade(k) for k in range(-(-a_ms // OPTION_EVERY_MS), b_ms // OPTION_EVERY_MS + 1)]

    def _deribit_get(self, path):
        method, _, query = path.partition("?")
        q = dict(urllib.parse.parse_qsl(query))
        now_ms = self.vt.now_ns() // MS
        with self.lock:
            self.option_gets.append((method, q, now_ms))
        if method == f"/api/v2/{deribit.INSTRUMENTS_METHOD}":
            rows = [{"instrument_name": f"BTC-{option_expiry(e)}-{k}-{cp}", "creation_timestamp": (e - 3 * 86400) * 1000,
                     "expiration_timestamp": e * 1000, "kind": "option"} for e in self.expiries(now_ms) for k in OPTION_STRIKES for cp in "CP"]
            return 200, json.dumps({"result": rows}).encode()
        assert method == f"/api/v2/{deribit.HISTORY_METHOD}", method
        a, b, count = int(q["start_timestamp"]), int(q["end_timestamp"]), int(q.get("count", 1000))
        rows = [t for t in self.option_trades(a, min(b, now_ms)) if t["timestamp"] <= now_ms - 1000]
        return 200, json.dumps({"result": {"trades": rows[:count], "has_more": len(rows) > count}}).encode()

    # ------------------------------------------------------------------ connections
    def connect(self, host, path, headers=None):
        name = threading.current_thread().name.replace("kt-feed-", "")
        if host in self.refuse_connect:
            raise OSError("made up: connection refused")
        if host == deribit.HOST:
            ws = OptionsWs(self, name, host, path, headers)
        elif host == sources.KALSHI_WS_HOST:
            ws = KalshiWs(self, name, host, path, headers)
        else:
            ws = VenueWs(self, name, host, path, headers)
        self.sockets.append(ws)
        return ws

    def silenced(self, name: str, s: int) -> bool:
        return any(a <= s < b for a, b in self.down.get(name, ()))


SENT_BEFORE_MS = 40                     # made up: how long before its receipt Kalshi says it sent a message (`sending_ts_ms`)
CHANGED_BEFORE_MS = 55                  # made up: how long before its receipt the exchange says it recorded a book change (`msg.ts_ms`)
# The text of a book message. The first is the positive shape; the rest are controls (the module's docstring).
#   kalshi     compact; envelope type, sid, seq, msg, sending_ts_ms; snapshot msg market_ticker, market_id, clock,
#              yes_dollars_fp, no_dollars_fp; change msg market_ticker, market_id, clock, price_dollars, delta_fp, side,
#              ts, ts_ms (the documentation's example order; the approved handoff's scenario has the same order without
#              market_id and ts)
#   spaced     the same message with a space after every colon and comma (what `json.dumps` writes by default, and what
#              this fixture wrote until Prompt 26); the documentation does not promise a compact text
#   reordered  compact, the envelope's keys in another order
#   unstamped  compact, a change without `ts` and `ts_ms` (the documentation calls `ts_ms` optional)
#   bad-stamp  compact, a change whose `ts_ms` is not a number
#   spaced-unstamped  both at once
BOOK_TEXTS = ("kalshi", "spaced", "reordered", "unstamped", "bad-stamp", "spaced-unstamped")


def _env(kind: str, sid: int, seq: int, msg: dict, sent_ms: int, text: str = "kalshi") -> str:
    """Kalshi's envelope, as `text` (BOOK_TEXTS) says: type, sid and seq first, and the exchange's own sending time,
    from which the hub reads the clock's offset."""
    if text in ("spaced", "spaced-unstamped"):
        return json.dumps({"type": kind, "sid": sid, "seq": seq, "msg": msg, "sending_ts_ms": sent_ms})
    if text == "reordered":
        return json.dumps({"sid": sid, "seq": seq, "sending_ts_ms": sent_ms, "type": kind, "msg": msg}, separators=(",", ":"))
    return json.dumps({"type": kind, "sid": sid, "seq": seq, "msg": msg, "sending_ts_ms": sent_ms}, separators=(",", ":"))


def market_id(ticker: str) -> str:
    """A made-up `market_id` (the documentation: a required string of a book message, possibly empty)."""
    return "made-up-" + ticker.lower()


class KalshiWs(FakeWs):
    """Kalshi's stream on the timeline: the index channel (the 15-minute connection), and order books of whatever the
    connection's subscriptions hold (either connection), answered as the documentation says."""

    def __init__(self, world: World, name, host, path, headers):
        self.world, self.name = world, name
        self.sids: dict = {}                              # channel -> sid
        self.markets: dict = {}                           # channel -> [tickers]
        self.seq: dict = {}                               # sid -> last seq
        super().__init__(world.vt, host, path, headers, script=self._script, answer=self._answer)

    def _next(self, sid: int) -> int:
        self.seq[sid] = self.seq.get(sid, 0) + 1
        return self.seq[sid]

    def book(self, ticker: str) -> dict:
        if "KXBTCD" in ticker:
            bid, ask = self.world.ladder_quote(ticker)
            return {"yes": [(D("0.0100"), D("50.00")), (bid, D("10.00"))], "no": [(D("0.0100"), D("50.00")), ((1 - ask).quantize(D("0.0001")), D("10.00"))]}
        open_s = _open_of(ticker)
        if open_s in self.world.cheap:
            return {"yes": [(D("0.2600"), D("40.00")), (D("0.2800"), D("100.00"))], "no": [(D("0.6800"), D("40.00")), (D("0.7000"), D("100.00"))]}
        return {"yes": [(D("0.4600"), D("40.00")), (D("0.4800"), D("100.00"))], "no": [(D("0.4600"), D("40.00")), (D("0.4800"), D("100.00"))]}

    def _numbered(self, kind: str, sid: int, body: dict, at: int):
        """The book message due at `at`, numbered when it is sent, in the world's text. `body`: what follows
        market_ticker, market_id and clock in `msg`. A change advances the market's `clock` and carries the stamp
        the exchange gives it (`ts`, `ts_ms`), unless the text is a control without one."""
        w, ticker = self.world, body["market_ticker"]

        def make() -> str:
            rest = {k: v for k, v in body.items() if k != "market_ticker"}
            with w.lock:
                if kind == "orderbook_delta":
                    w.book_clock[ticker] = w.book_clock.get(ticker, 0) + 1
                clock = w.book_clock.get(ticker, 0)          # a snapshot: the newest change it includes, 0 if none
            if kind == "orderbook_delta" and w.book_text not in ("unstamped", "spaced-unstamped"):
                changed_ms = at // MS - CHANGED_BEFORE_MS
                rest.update(ts=iso_ms(changed_ms), ts_ms="soon" if w.book_text == "bad-stamp" else changed_ms)
            msg = {"market_ticker": ticker, "market_id": market_id(ticker), "clock": clock, **rest}
            return _env(kind, sid, self._next(sid), msg, at // MS - SENT_BEFORE_MS, w.book_text)
        return make

    def _index(self, sid: int, s: int, at: int):
        """The index tick of second `s`, numbered when it is sent like every message of a subscription, in the
        world's text."""
        def make() -> str:
            msg = {"data": json.dumps({"type": "value", "id": "BRTI", "value": float(index(s)), "time": s * 1000})}
            return _env("cfbenchmarks_value", sid, self._next(sid), msg, at // MS - SENT_BEFORE_MS, self.world.book_text)
        return make

    def _snapshot(self, at: int, sid: int, ticker: str):
        b = self.book(ticker)
        return at, self._numbered("orderbook_snapshot", sid, {
            "market_ticker": ticker, **{f"{side}_dollars_fp": [[f"{p:.4f}", f"{q:.2f}"] for p, q in b[side]] for side in ("yes", "no")}}, at)

    def _answer(self, ws, text):
        cmd = json.loads(text)
        now = self.vt.now_ns()
        params = cmd.get("params") if isinstance(cmd.get("params"), dict) else {}
        out = []
        if cmd.get("cmd") == "subscribe":
            channel = (params.get("channels") or [None])[0]
            tickers = [str(t) for t in params.get("market_tickers") or []]
            new = [t for t in tickers if t not in self.markets.get(channel, [])]
            if channel not in self.sids:
                self.sids[channel] = max(self.sids.values(), default=0) + 1
                self.markets[channel] = list(tickers)
                out.append((now, json.dumps({"id": cmd["id"], "type": "subscribed", "msg": {"channel": channel, "sid": self.sids[channel]}})))
            else:
                self.markets[channel] += new
                out.append((now, json.dumps({"id": cmd["id"], "sid": self.sids[channel], "type": "ok", "msg": {"market_tickers": list(self.markets[channel])}})))
            if channel == "orderbook_delta":
                out += [self._snapshot(now + 1 + i, self.sids[channel], t) for i, t in enumerate(new)]
        elif cmd.get("cmd") == "update_subscription" and params.get("action") == "get_snapshot":
            sid = (params.get("sids") or [None])[0]
            out += [self._snapshot(now + 1 + i, sid, t) for i, t in enumerate(params.get("market_tickers") or [])]
        return out

    def _script(self, ws, a: int, b: int):
        out = []
        first, last = a // NS, (b - 1) // NS
        for s in range(first, last + 1):
            if self.world.silenced(self.name, s):
                continue
            idx_sid = self.sids.get(sources.KALSHI_INDEX_COMMAND["channels"][0]) if self.name == "kalshi" else None
            at = s * NS + 100 * MS
            if idx_sid is not None and a <= at < b:
                out.append((at, self._index(idx_sid, s, at)))
            book_sid = self.sids.get("orderbook_delta")
            at = s * NS + 100 * MS
            if book_sid is not None and s % 2 == 0 and a <= at < b:
                for i, t in enumerate(self.markets.get("orderbook_delta", [])):
                    if not _open_now(t, s):
                        continue
                    deep = self.book(t)["yes"][0][0]
                    out.append((at, self._numbered("orderbook_delta", book_sid, {
                        "market_ticker": t, "price_dollars": f"{deep:.4f}", "delta_fp": "1.00" if s % 4 == 0 else "-1.00", "side": "yes"}, at)))
        return out


def _open_of(ticker: str) -> int:
    """The open (s) of a KXBTC15M market from its name (New York time of the close)."""
    body = ticker.split("-")[1]
    yy, mon, dd, hh, mm = body[:2], body[2:5], body[5:7], body[7:9], body[9:11]
    t = datetime(2000 + int(yy), MON.index(mon) + 1, int(dd), int(hh), int(mm), tzinfo=NY)
    return int(t.timestamp()) - Q


def _open_now(ticker: str, s: int) -> bool:
    if "KXBTCD" in ticker:
        return True
    o = _open_of(ticker)
    return o - 3600 <= s < o + Q + 60


class VenueWs(FakeWs):
    """Coinbase, Kraken or Bitstamp on the timeline: a trade every second at the spot (taker buying while it rises),
    and its book a dollar either side (Coinbase: an update every second; Kraken and Bitstamp: their book every other
    second, a trade the others)."""

    OFFSET_MS = {"coinbase": 200, "kraken": 200, "bitstamp": 200}   # one instant a second for the three: fewer steps of the timeline

    def __init__(self, world: World, name, host, path, headers):
        self.world, self.name, self.n = world, name, 0
        self.on = False
        self.last_book = None
        super().__init__(world.vt, host, path, headers, script=self._script, answer=self._answer)

    def _answer(self, ws, text):
        cmd = json.loads(text)
        now = self.vt.now_ns()
        if self.name == "coinbase" and cmd.get("type") == "subscribe":
            self.on = True
            s = now // NS
            p = spot(s)
            return [(now, json.dumps({"type": "subscriptions", "channels": [{"name": c, "product_ids": ["BTC-USD"]} for c in cmd["channels"]]})),
                    (now + 1, json.dumps({"type": "snapshot", "product_id": "BTC-USD", "bids": [[f"{p - 1:.2f}", "1.00000000"]],
                                          "asks": [[f"{p + 1:.2f}", "1.00000000"]]}))]
        if self.name == "kraken" and cmd.get("method") == "subscribe":
            self.on = True
            return [(now, json.dumps({"method": "subscribe", "result": {"channel": cmd["params"]["channel"], "symbol": "BTC/USD"}, "success": True}))]
        if self.name == "bitstamp" and cmd.get("event") == "bts:subscribe":
            self.on = True
            return [(now, json.dumps({"event": "bts:subscription_succeeded", "channel": cmd["data"]["channel"], "data": {}}))]
        return []

    def _script(self, ws, a: int, b: int):
        out = []
        if not self.on:
            return out
        for s in range((a // NS), (b - 1) // NS + 1):
            at = s * NS + self.OFFSET_MS[self.name] * MS
            if not (a <= at < b) or self.world.silenced(self.name, s):
                continue
            p, up = spot(s), rising(s)
            self.n += 1
            ms = s * 1000 + self.OFFSET_MS[self.name] - 30
            if self.name == "coinbase":
                prev = self.last_book
                self.last_book = p
                ch = [["buy", f"{p - 1:.2f}", "1.00000000"], ["sell", f"{p + 1:.2f}", "1.00000000"]]
                if prev is not None and prev != p:
                    ch += [["buy", f"{prev - 1:.2f}", "0.00000000"], ["sell", f"{prev + 1:.2f}", "0.00000000"]]
                out.append((at, json.dumps({"type": "l2update", "product_id": "BTC-USD", "changes": ch, "time": iso_ms(ms)})))
                out.append((at, json.dumps({"type": "match", "trade_id": 10_000_000 + s, "sequence": 20_000_000 + s, "product_id": "BTC-USD",
                                                "price": f"{p:.2f}", "size": "0.01000000", "side": "sell" if up else "buy", "time": iso_ms(ms)})))
            elif self.name == "kraken":
                if s % 2:
                    out.append((at, json.dumps({"channel": "book", "type": "snapshot", "data": [{"symbol": "BTC/USD", "bids": [{"price": float(p - 1), "qty": 0.5}],
                                                                                         "asks": [{"price": float(p + 1), "qty": 0.5}], "checksum": 0,
                                                                                         "timestamp": iso_ms(ms)}]})))
                else:
                    out.append((at, json.dumps({"channel": "trade", "type": "update", "data": [{"symbol": "BTC/USD", "side": "buy" if up else "sell",
                                                                                                 "price": float(p), "qty": 0.01, "ord_type": "market",
                                                                                                 "trade_id": 30_000_000 + s, "timestamp": iso_ms(ms)}]})))
            else:
                if s % 2:
                    out.append((at, json.dumps({"event": "data", "channel": "order_book_btcusd", "data": {
                        "bids": [[f"{p - 1:.2f}", "0.50000000"]], "asks": [[f"{p + 1:.2f}", "0.50000000"]], "timestamp": str(ms // 1000),
                        "microtimestamp": str(ms * 1000)}})))
                else:
                    out.append((at, json.dumps({"event": "trade", "channel": "live_trades_btcusd", "data": {
                        "id": 40_000_000 + s, "amount": 0.01, "amount_str": "0.01000000", "price": float(p), "price_str": f"{p:.2f}",
                        "type": 0 if up else 1, "microtimestamp": str(ms * 1000)}})))
        return out


class OptionsWs(FakeWs):
    """The options stream: JSON-RPC answers to the heartbeat setting, a test request and the subscription; then a
    notice of each made-up trade 100 ms after its stamp."""

    def __init__(self, world: World, name, host, path, headers):
        self.world, self.name, self.on = world, name, False
        super().__init__(world.vt, host, path, headers, script=self._script, answer=self._answer)

    def _answer(self, ws, text):
        cmd = json.loads(text)
        now = self.vt.now_ns()
        if cmd.get("method") == "public/subscribe":
            self.on = True
            return [(now, json.dumps({"jsonrpc": "2.0", "id": cmd["id"], "result": list(cmd["params"]["channels"])}))]
        if cmd.get("method") in ("public/set_heartbeat", "public/test"):
            return [(now, json.dumps({"jsonrpc": "2.0", "id": cmd["id"], "result": "ok"}))]
        return []

    def _script(self, ws, a: int, b: int):
        if not self.on:
            return []
        out = []
        for t in self.world.option_trades((a - 100 * MS) // MS, (b - 100 * MS) // MS):
            at = t["timestamp"] * MS + 100 * MS
            if a <= at < b and not self.world.silenced("deribit", at // NS):
                out.append((at, json.dumps({"jsonrpc": "2.0", "method": "subscription", "params": {"channel": deribit.CHANNEL, "data": [t]}})))
        return out
