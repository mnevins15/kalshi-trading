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
                  "equals the candle's close is not verified; shadow must measure it",
    },
    "coinbase": {
        "stream": "coinbase", "transport": "websocket", "host": "ws-feed.exchange.coinbase.com", "path": "/", "auth": "none for these channels",
        "carries": "BTC-USD `matches` (taker bought when side == 'sell') and `level2_batch` book; live.MinuteBuilder also makes the one-minute closes from the matches",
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
        "carries": "one-minute candles for the warm-up history only (seven complete days for the 7-day mean; up to 56 days for the seasonal profile)",
        "rights": "public market data", "status": "normalizer built; warm-up must start after release and must not read 8-28 December 2026",
    },
}

# Hosts a Stage C machine would need, and nothing else. None is allowed anywhere today.
STAGE_C_HOSTS = sorted({v["host"] for k, v in SOURCES.items() if k != "deribit"} | {"external-api.kalshi.com"})
BLOCKED_HOSTS = {"www.deribit.com": SOURCES["deribit"]["rights"]}


def _markets(source: str, tickers) -> list[str]:
    tickers = [str(t) for t in (tickers or [])]
    if not tickers:                                    # the exchange answers a first subscribe without a market with an error
        raise ValueError(f"{source}: a subscription needs at least one market ticker")
    return tickers


def subscriptions(source: str, *, tickers: list[str] | None = None) -> list[dict]:
    """The subscribe messages of one WebSocket source. Kalshi's are as its documentation gives them (read 2026-12-20);
    none has been sent to a host.

    `use_yes_price` is sent as false on purpose. It is today's default (the NO side is reported at NO prices, which is
    what the frozen parser and the handoff's fixtures read), and the documentation says the default "will be flipped to
    `true` in a future release": stating it keeps the wire format the parser was written for, and if the exchange ever
    refuses the old format the refusal arrives as an error message, which makes the feed unhealthy, rather than as
    silently different prices. One command per channel: "a connection holds at most one subscription to each channel"."""
    if source == "kalshi":
        markets = _markets(source, tickers)
        return [{"id": 1, "cmd": "subscribe", "params": {"channels": ["orderbook_delta"], "market_tickers": markets, "use_yes_price": False}},
                {"id": 2, "cmd": "subscribe", "params": {"channels": ["trade"], "market_tickers": markets}},
                {"id": 3, "cmd": "subscribe", "params": {"channels": ["cfbenchmarks_value"], "index_ids": ["BRTI"]}}]
    if source == "kalshi_hourly":
        return [{"id": 1, "cmd": "subscribe", "params": {"channels": ["orderbook_delta"], "market_tickers": _markets(source, tickers), "use_yes_price": False}}]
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


def deribit_trade_row(tr: dict) -> list | None:
    """One Deribit public option trade as the ten columns `e018.options.COLS` reads: timestamp (ms), iv (percent),
    index_price, amount, strike, call, direction, expiry_ms, block_trade_id, block_rfq_id. Strike, type and expiry are
    read from the instrument name (BTC-27DEC26-90000-C; expiries are at 08:00 UTC). None for anything that is not a
    BTC option trade. UNVERIFIED against how the research record derived `expiry_ms`: confirm before any use."""
    import calendar
    parts = str(tr.get("instrument_name", "")).split("-")
    if len(parts) != 4 or parts[0] != "BTC" or parts[3] not in ("C", "P"):
        return None
    d = parts[1]
    try:
        day, mon, yy = int(d[:-5]), _MONTHS[d[-5:-2]], 2000 + int(d[-2:])
        expiry_ms = calendar.timegm((yy, mon, day, 8, 0, 0)) * 1000
        strike = float(parts[2])
    except (KeyError, ValueError):
        return None
    return [int(tr["timestamp"]), tr.get("iv"), tr.get("index_price"), tr.get("amount"), strike, parts[3] == "C", tr.get("direction"), float(expiry_ms),
            tr.get("block_trade_id"), tr.get("block_rfq_id")]


def coinbase_candle_rows(candles: list) -> list:
    """Coinbase Exchange candles [time, low, high, open, close, volume] as [t, low, high, open, close], oldest first."""
    return sorted([int(c[0]), float(c[1]), float(c[2]), float(c[3]), float(c[4])] for c in candles)
