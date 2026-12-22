"""The live sources Strategy A reads, as the handoff defines them (STRATEGY.md sections 4 and 12). Declarations only:
nothing in this module opens a connection.

The frozen per-second passes parse the venues' RAW messages themselves (which side is the taker, how a book is rebuilt,
what a reconnection does). A live adapter therefore does not normalize anything: it subscribes, stamps each message on
receipt, numbers its connections and hands the raw text on. What the rule cannot get from a stream is built by the small
adapters in `live.py` (spot minutes from Coinbase trades, the hourly ladder's minute quotes from its books).

Every BTC source is refused by `live.open_source` until the owner has acknowledged the release of the protected window.
Subscription payloads: Kalshi's follow its documentation (read 2026-12-20); the venues' are the research collector's own
texts, shipped in the handoff as reference. This engine has sent none of them to a host.
"""
from __future__ import annotations

import re

from .. import fivepm

KALSHI_WS_HOST = "external-api-ws.kalshi.com"
KALSHI_WS_PATH = "/trade-api/ws/v2"

SOURCES = {
    "kalshi": {
        "stream": "kalshi", "transport": "websocket", "host": KALSHI_WS_HOST, "path": KALSHI_WS_PATH, "auth": "Kalshi API key (read scope)",
        "carries": "KXBTC15M book (orderbook_snapshot / orderbook_delta), trades, and the index (cfbenchmarks_value: BRTI once a second)",
        "rights": "Kalshi Developer Agreement: data may be stored only to facilitate your own trading on Kalshi; index channel availability can change",
        "status": "adapter built, untested against the host; needs release + a read-only production key on the server",
    },
    "kalshi_rest": {
        "stream": "kalshi_rest", "transport": "rest", "host": "external-api.kalshi.com", "path": "/trade-api/v2/markets", "auth": "Kalshi API key (read scope)",
        "carries": "the 15-minute market listing every 15 s (open and close times, floor_strike, result) and the hourly event's strikes",
        "rights": "as above", "status": "adapter built, untested against the host",
    },
    "kalshi_hourly": {
        "stream": None, "transport": "websocket", "host": KALSHI_WS_HOST, "path": KALSHI_WS_PATH, "auth": "Kalshi API key (read scope)",
        "carries": "books of the hourly ladder (KXBTCD), ten strikes around the 15-minute strike; live.HourlyQuotes turns them into minute-end quotes",
        "rights": "as above",
        "status": "REPLACEMENT of the research input (public minute candles fetched a day later). Whether a book read at the minute's last instant "
                  "equals the candle's close is not verified; shadow must measure it (strategy_a/ladder.py keeps the record and makes the comparison)",
    },
    "kalshi_hourly_candles": {
        "stream": None, "transport": "rest", "host": "external-api.kalshi.com", "path": "/trade-api/v2/markets/candlesticks", "auth": "Kalshi API key (read scope)",
        "rule_input": False,
        "carries": "the exchange's PUBLISHED one-minute candles of the hourly strikes the rule read, asked for two minutes after each 15-minute "
                   "market closes and once more an hour later. For comparison with the quotes this engine read from the books; never handed to the rule",
        "rights": "as above",
        "status": "request planner, record and comparison built and tested on synthetic candles; never sent to the host",
    },
    "coinbase": {
        "stream": "coinbase", "transport": "websocket", "host": "ws-feed.exchange.coinbase.com", "path": "/", "auth": "none for these channels",
        "carries": "BTC-USD `matches` (taker bought when side == 'sell') and `level2_batch` book; live.MinuteBuilder also makes the close of the minute just ended from the matches, when their numbering shows none was missed",
        "rights": "public market data; Coinbase market-data terms not read in full", "status": "adapter built, untested against the host",
    },
    "kraken": {
        "stream": "kraken", "transport": "websocket", "host": "ws.kraken.com", "path": "/v2", "auth": "none",
        "carries": "BTC/USD `trade` (side names the taker) and `book`", "rights": "public market data; terms not read in full",
        "status": "adapter built, untested against the host",
    },
    "bitstamp": {
        "stream": "bitstamp", "transport": "websocket", "host": "ws.bitstamp.net", "path": "/", "auth": "none",
        "carries": "`live_trades_btcusd` (taker bought when type == 0) and `order_book_btcusd`", "rights": "public market data; terms not read in full",
        "status": "adapter built, untested against the host",
    },
    "deribit": {
        "stream": None, "transport": "rest", "host": "www.deribit.com", "path": "/api/v2/public/get_last_trades_by_currency_and_time", "auth": "none for public history",
        "carries": "BTC option trades with the venue's own per-trade implied volatility and index price; block and RFQ trades excluded",
        "rights": "BLOCKED: Deribit does not serve US persons and its terms restrict market data to personal use without written approval. "
                  "Live use is an owner decision that has not been made; no authorised alternative with the same fields is confirmed",
        "status": "normalizer built and tested on synthetic rows; no connection code is enabled",
    },
    "coinbase_candles": {
        "stream": None, "transport": "rest", "host": "api.exchange.coinbase.com", "path": "/products/BTC-USD/candles", "auth": "none",
        "carries": "one-minute candles: the record of every finished minute (the frozen clock reaches back 63 days: seven days of means, "
                   "each day's seasonal profile from the 56 before it)",
        "rights": "public market data",
        "status": "normalizer, store and request planner built; never sent to the host; starts only after release and never asks for a minute "
                  "of the protected window (guards.py)",
    },
}

# Hosts a Stage C machine would need, and nothing else. None is allowed anywhere today.
STAGE_C_HOSTS = sorted({v["host"] for k, v in SOURCES.items() if k != "deribit"} | {"external-api.kalshi.com"})
BLOCKED_HOSTS = {"www.deribit.com": SOURCES["deribit"]["rights"]}


KALSHI_MARKET_CHANNELS = ("orderbook_delta", "trade")     # what the rule reads of a 15-minute market
KALSHI_INDEX_COMMAND = {"channels": ["cfbenchmarks_value"], "index_ids": ["BRTI"]}


def market_subscribe(channel: str, tickers, cmd_id: int, *, policy=None) -> dict:
    """The `subscribe` for one market channel. The first one on a connection CREATES its one subscription to that
    channel; the same command sent again with other tickers ADDS those markets to it ("A `subscribe` naming a channel
    you are already subscribed to ... is applied to the existing `sid`: on channels with a market filter it adds the
    listed markets and returns `ok`"; for the book channel it "does not resend snapshots for markets already
    subscribed"). That repeated `subscribe` is what the research collector sent every time a market was listed, so the
    record the frozen code was written on shows how the exchange answers it. The documentation's other way
    (`update_subscription` with `add_markets`) has not met the host in either code base and is not used.

    Kalshi refuses a first market subscription that names no market (error 2), so none is ever built without one.

    `use_yes_price` is sent as false on purpose, in the first command and in every repeat alike. It is today's default
    (the NO side is reported at NO prices, which is what the frozen parser and the handoff's fixtures read), and the
    documentation says the default "will be flipped to `true` in a future release": stating it keeps the wire format
    the parser was written for, and if the exchange ever refuses the old format the refusal arrives as an error
    message, which makes the feed unhealthy, rather than as silently different prices."""
    tickers = [str(t) for t in tickers]
    if not tickers:
        raise ValueError(f"{channel}: a market subscription needs at least one market ticker")
    fivepm.refuse_tickers(tickers)                       # the 5 pm policy: never a protected event's strike (`fivepm.py`)
    if policy is not None:
        fivepm.refuse_tickers(tickers, policy=policy)    # ... nor, in a rehearsal, one of its made-up ladder series
    params = {"channels": [channel], "market_tickers": tickers}
    if channel == "orderbook_delta":
        params["use_yes_price"] = False
    return {"id": int(cmd_id), "cmd": "subscribe", "params": params}


def subscriptions(source: str, *, tickers: list[str] | None = None) -> list[dict]:
    """What is sent when a connection of one WebSocket source opens. Kalshi's commands are as its documentation gives
    them (read 2026-12-20); none has been sent to a host by this engine.

    Kalshi: the index first, which needs no market, then one command per market channel ("a connection holds at most
    one subscription to each channel") if any market is known yet. Markets that are listed later are added on the open
    connection by the same command (`strategy_a/roll.py`). The hourly ladder's connection carries books only and may open with nothing."""
    tickers = [str(t) for t in (tickers or [])]
    if source == "kalshi":
        return ([{"id": 1, "cmd": "subscribe", "params": dict(KALSHI_INDEX_COMMAND)}]
                + ([market_subscribe(c, tickers, n) for n, c in enumerate(KALSHI_MARKET_CHANNELS, start=2)] if tickers else []))
    if source == "kalshi_hourly":
        return [market_subscribe("orderbook_delta", tickers, 1)] if tickers else []
    # The three venues: the research collector's own texts (handoff, frozen/src/kalshi_research/live/feeds.py, VENUES),
    # which have met the hosts, less Coinbase's `ticker` channel, which the frozen per-second pass ignores.
    if source == "coinbase":
        return [{"type": "subscribe", "product_ids": ["BTC-USD"], "channels": ["level2_batch", "matches", "heartbeat"]}]
    if source == "kraken":
        return [{"method": "subscribe", "params": {"channel": "book", "symbol": ["BTC/USD"], "depth": 100, "snapshot": True}},
                {"method": "subscribe", "params": {"channel": "trade", "symbol": ["BTC/USD"], "snapshot": False}}]
    if source == "bitstamp":
        return [{"event": "bts:subscribe", "data": {"channel": "live_trades_btcusd"}}, {"event": "bts:subscribe", "data": {"channel": "order_book_btcusd"}}]
    raise KeyError(source)


_MONTHS = {m: i + 1 for i, m in enumerate("JAN FEB MAR APR MAY JUN JUL AUG SEP OCT NOV DEC".split())}
# Research's own reading of an option's name, from the reader that built the record the rule was fitted on
# (operational handoff, e018/deribit.py: `_OPTION`, `parse_instrument`, EXPIRY_HOUR_UTC = 8): the same pattern, the
# same months, the expiry at 08:00 UTC of the named day.
_DERIBIT_OPTION = re.compile(r"^BTC-(\d{1,2})([A-Z]{3})(\d{2})-(\d+)-([CP])$")
DERIBIT_EXPIRY_HOUR_UTC = 8


def deribit_trade_row(tr: dict) -> list | None:
    """One Deribit public option trade as the ten columns `e018.options.COLS` reads: timestamp (ms), iv (percent),
    index_price, amount, strike, call, direction, expiry_ms, block_trade_id, block_rfq_id. Strike, type and expiry are
    read from the instrument name exactly as research's reader did (BTC-29JAN27-90000-C: expiry 08:00 UTC of the named
    day; open point O1 of OPTIONS_ADAPTER_SPEC.md, closed by the operational handoff). None for anything that is not a
    BTC option by that pattern, and for a name with an impossible date (research's reader would have stopped there).
    Every field the venue sends is passed through unaltered; blocks are kept here and left out by the frozen screen."""
    from datetime import datetime, timezone
    m = _DERIBIT_OPTION.match(str(tr.get("instrument_name")))
    if m is None or m.group(2) not in _MONTHS:
        return None
    d, mon, yy, strike, cp = m.groups()
    try:
        expiry_ms = int(datetime(2000 + int(yy), _MONTHS[mon], int(d), DERIBIT_EXPIRY_HOUR_UTC, tzinfo=timezone.utc).timestamp()) * 1000
    except ValueError:
        return None
    return [int(tr["timestamp"]), tr.get("iv"), tr.get("index_price"), tr.get("amount"), float(strike), cp == "C", tr.get("direction"), float(expiry_ms),
            tr.get("block_trade_id"), tr.get("block_rfq_id")]


def coinbase_candle_rows(candles: list) -> list:
    """Coinbase Exchange candles [time, low, high, open, close, volume] as [t, low, high, open, close], oldest first."""
    return sorted([int(c[0]), float(c[1]), float(c[2]), float(c[3]), float(c[4])] for c in candles)
