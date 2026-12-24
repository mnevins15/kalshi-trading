# Kalshi API facts this build relies on

Source: docs.kalshi.com (the pages and its AsyncAPI file), read on 2026-12-20 through a separate read-only
helper session (this build's own environment could not reach the docs host). Second-hand and
not yet exercised against any Kalshi host. **Re-read before launch** (RUNBOOK section 8).

| Topic | What the docs say | Where it is used |
|---|---|---|
| Hosts | prod `external-api.kalshi.com`, demo `external-api.demo.kalshi.co` (older aliases still served); base path `/trade-api/v2`; credentials are not shared between environments | `kalshi_client.HOSTS` |
| Create order | `POST /trade-api/v2/portfolio/events/orders`; required `ticker`, `side` (`bid`/`ask`), `count`, `price`, `time_in_force`, `self_trade_prevention_type`; legacy order endpoints return 410 | `kalshi_client.order_body` |
| Price | always the YES price; `bid` buys YES, `ask` sells YES which equals buying NO at `1 - price` | `money.to_wire` |
| IOC | `immediate_or_cancel`; `expiration_time` cannot be combined with it; `post_only` only with GTC | neither field is ever sent |
| Response | top-level `order_id`, `fill_count`, `remaining_count`, `ts_ms`; 201 means accepted; an unmatched IOC returns 201 with `remaining_count` `0.00` | `fill_count` is not trusted; fills come from reconciliation |
| Ambiguity | 408, any 5xx or a dropped connection leaves the outcome unknown; do not resubmit blindly; do not rely on `order_already_exists` for retry detection | intent goes `UNKNOWN`, engine halts, no resend. 409 is also treated as unknown |
| Fixed point | prices up to 4 decimals in requests; counts 0-2 decimals; fills may be fractional on markets that support it | `money.fmt_price`, `fmt_count`, Decimal throughout |
| Ticks | `price_ranges` `[{start,end,step}]` is the source of truth; do not key off `price_level_structure` | `money.TickTable.from_rows` |
| Fills | `GET /portfolio/fills` with `order_id`, `cursor`; fields `fill_id`, `order_id`, `outcome_side`, `count_fp`, `yes_price_dollars`/`no_price_dollars`, `fee_cost`; no `client_order_id` | `KalshiClient.get_fills` |
| Orders | `GET /portfolio/orders/{id}` (a new order can briefly 404); list has no `client_order_id` filter; status `resting`/`canceled`/`executed` | lookup by client id lists the ticker's orders and filters locally |
| Market | status `active` means tradable; category is on the series (`GET /series/{ticker}`), which also reports `fee_type` and `fee_multiplier` | `KalshiClient.get_market`, unrelated-market check |
| Fee rounding | fees are computed per fill to $0.000001, then a rounding fee aligns the balance ($0.0001 for direct members, $0.01 for FCM-cleared) with a per-order accumulator; rebates are capped so a fill's net fee is never negative | `fees.OrderFeeTracker` implements this for expected fees; the reservation assumes every possible fill keeps a full precision unit; actual `fee_cost` is reconciled |
| Identity | only order objects carry `user_id`; requests accept a `subaccount` | ledger binding = environment + key fingerprint + subaccount; first `user_id` seen is pinned and a different one halts |
| Signing | headers `KALSHI-ACCESS-KEY/TIMESTAMP/SIGNATURE`; sign `timestamp_ms + METHOD + path` (with `/trade-api/v2`, without query); RSA-PSS SHA-256 salt = digest length, or Ed25519 | `Credentials.signer` |
| Scopes | order writes need `write::trade`; reads need `read` | use a read-only key for follow-ups if you can |
| Rate limits | token buckets; 429 has no cooldown | a 429 on submit halts the engine |

## WebSocket (market data)

Documentation only: this engine has never opened a connection to Kalshi. Quotation marks are the documentation's
own words.

| Topic | What the docs say | Where it is used |
|---|---|---|
| Address | production `wss://external-api-ws.kalshi.com/trade-api/ws/v2` (an older alias is still served); a separate address serves only the account's own `fill` and `user_orders` channels | `sources.KALSHI_WS_HOST`; the account channels are not used (fills come from REST reconciliation) |
| Opening request | the same three headers as REST; the signed text is `timestamp + "GET" + "/trade-api/ws/v2"` (no query, no host); the timestamp "must be within 30 seconds of Kalshi's clock" (401 `header_timestamp_expired`); a 429 on opening means too many connections or opening too quickly | `KalshiClient.ws_headers`: new headers for every attempt; signs and sends nothing. Any 4xx answer to the opening request is a refusal and is never retried |
| Keep-alive | "Kalshi sends a Ping frame (`0x9`) with body `heartbeat` after 10 seconds without sending a data message"; "Do not treat a missing Ping as a dead connection; treat the connection as idle only when neither messages nor Pings arrive"; clients should answer with Pong | `wsclient.WsClient` answers every ping; a read gives up after 30 seconds without a byte (it was 10, which would have dropped quiet connections). `pump.Reader` also sends a ping of its own every 20 s and ends the connection if its pong has not come within 20 s (the research collector's `ping_interval=20, ping_timeout=20`). The 15-minute connection is closed after 20 s without MARKET DATA (a book, trade or index message): pings, pongs and answers never count as data (D6, D7). The hourly ladder's connection has no such limit, since its quiet books send nothing; how fresh it was at each minute's end is measured instead (`ladder.Coverage`) |
| Slow reader | a client that does not read is closed (code 1008) after 15 seconds | each source has its own reading thread that does nothing but read and stamp |
| Closing | "The server can close the connection at any time. Reconnect with exponential backoff and subscribe again; subscriptions and `sid` values do not carry over to a new connection." | `pump.Reader`, the research collector's schedule (D8): a connection that lived longer than 60 s is replaced at once; otherwise the wait doubles from 2 s to 30 s, each wait jittered by ×0.7 to 1.3 (1.4 s to 39 s). This engine's own bound: it gives up after 30 attempts in a row without a lasting connection (about 13 minutes), and a person decides what follows. Every new connection subscribes afresh and is numbered |
| Subscribe | `{"id": 1, "cmd": "subscribe", "params": {"channels": ["orderbook_delta"], "market_tickers": [...]}}`; a first market subscription without a market is an error; "a connection holds at most one subscription to each channel" | `sources.subscriptions`: one command per channel; an empty ticker list is refused before any connection is opened. Markets are added with the same `subscribe` again, so a connection always holds one `orderbook_delta` subscription. If a command adding several markets is refused, each is asked for again alone, one command at a time, and only a market refused on its own counts as refused (`roll.Subscriber`, D13). Nothing protected by the 5 pm policy is ever named |
| Price format | `use_yes_price` (default false: the NO side is reported at NO prices); the default "will be flipped to `true` in a future release" | sent explicitly as `false`, the format the frozen parser and the handoff's fixtures read. If the old format is ever refused, the refusal is an error message and the feed is unhealthy; it cannot arrive as silently different prices |
| Index channel | `{"cmd": "subscribe", "params": {"channels": ["cfbenchmarks_value"], "index_ids": ["BRTI"]}}`; "A successful `subscribe` response alone does not confirm that a requested index is available"; error 9 covers a key without access to a restricted feed | the index has its own silence clock (`live.PILOT_SILENCE_MS["kalshi_index"]`): books arriving do not hide an index that never starts or stops |
| Replies | `{"id": 1, "type": "subscribed", "msg": {"channel": ..., "sid": 1}}`; errors `{"id": 1, "type": "error", "msg": {"code": 2, "msg": "..."}}` | an `error` that answers one of the subscriber's own commands (it carries the command's `id`) is judged by the subscriber: a refused market keeps the feed unhealthy while it is wanted (D13); a refused request for fresh books ends the connection (D5). Any other `error` makes the feed unhealthy for as long as that connection is the current one (`RawHub.errors`, `LadderFeed.errors`), and codes 10, 18, 25 and 27 (the connection or a subscription broke) end the connection |
| Numbering | `seq` on book snapshots, book changes, trades and index values; it "counts messages on one subscription only". After a gap: ask for `get_snapshot`, or unsubscribe and subscribe again | a break is counted per connection and subscription; an `ok` answer that carries `sid` and `seq` counts too, as the research collector counted it. After a break of ANY subscription every book of the connection is in doubt (the frozen causal rule): the engine asks, on the same connection, for fresh snapshots of every market of its book subscription that is still open (until 5 s after its close) and that the 5 pm policy allows (`update_subscription` with `"action": "get_snapshot"`, as the collector sent it). It ends the connection if those books have not all come within 10 s, if the request is refused, or after 3 requests on one connection (D5). The feed is unhealthy until they have come. The pilot stops on any break inside its market's life and is never restarted by a recovery |
| Book messages | snapshot: `market_ticker`, `yes_dollars_fp`, `no_dollars_fp` (price and count as strings; a side with no orders is absent); change: `price_dollars`, `delta_fp`, `side`, optional `ts_ms`; every message may carry `sending_ts_ms` | parsed by the frozen code itself, never by the engine. The field names it reads are these (checked against `frozen/.../replay/table.py`) |
| Index message | `index_id`, `received_at`, `data` (the provider's frame as text), `avg_60s_data` (the ticks in `[t - 60 s, t)`), and in the last minute before a quarter-hour `last_60s_windowed_average_15min` (`(close - 60 s, close]`) | the frozen code sums the sixty values itself. The handoff says settlement is the average over `[close - 60 s, close)` and that the feed's own "last 60 s" field is **not** the settlement value; the two documented windows agree with that distinction |
| Listing | `GET /trade-api/v2/markets` with `series_ticker`, `event_ticker`, `status`, `tickers`, `limit` (up to 1000), `cursor`; market fields `open_time`, `close_time`, `floor_strike`, `status`, `result`, `expiration_value` | the raw answer goes to the frozen `on_rest` |
| Candles | `GET /trade-api/v2/series/{series}/markets/{ticker}/candlesticks` with `start_ts`, `end_ts`, `period_interval` (1, 60 or 1440 minutes) | what research used for the hourly ladder a day later; the live engine reads the hourly books instead (replacement L2 in `MAPPING.md`) |
| Candles, many markets (read 2026-12-21) | `GET /trade-api/v2/markets/candlesticks` with `market_tickers` (comma-separated, at most 100), `start_ts`, `end_ts`, `period_interval`; at most 10,000 candle periods a request, and a larger one "is rejected ... the response is never truncated"; answer `{"markets": [{"market_ticker", "candlesticks": [...]}]}`; a candle has `end_period_ts` (the period's inclusive end), `yes_bid` and `yes_ask` with `close_dollars`, `price` (may be null), `volume_fp` | `KalshiClient.candles_text`, asked only by `live.ladder_candle_fetch` after release, for the strikes the rule read, to COMPARE with the books it read (`MAPPING.md` 4b). Never handed to the rule. Limits, the protected window and the release acknowledgment are checked before anything is sent. Never sent to the host by this engine |
| Read budget | token buckets per second by access tier; on a 429 "apply exponential backoff"; no `Retry-After`, no cooldown | the engine's own rule is stricter: a 429 halts, on a read as on a write |

Not stated in the documentation (so measured in shadow, or asked in `KALSHI_SUPPORT_QUESTION.md`):

* whether `seq` starts at 1 and always steps by exactly 1 (the frozen code and this engine both assume a step of 1;
  the frozen code also reads a `seq` of 1 on a known subscription as a new connection);
* whether the index channel sends BRTI exactly once a second without gaps, and whether anything is re-sent after
  a reconnection;
* which of the two documented 60-second averages, if either, is the official KXBTC15M settlement value and strike;
* when the default of `use_yes_price` will change;
* for candles (asked 2026-12-21): whether a minute without any change still has a candle; how a candle shows a
  book side with no order (this engine writes it as the handoff's fixtures do, 0.0000 and 1.0000); whether a
  candle exists for the minute in which a market opened; whether a published candle is ever revised. `kt ladder
  report` counts each of these after release (`MAPPING.md` 4b).

## Orders, fills and the historical archive (read 23 December 2026, OpenAPI 3.42.0)

Read by a documentation-only helper session from get-orders, get-order, get-fills, historical_data, the historical
cutoff, orders, fills and positions pages, get-positions, get-settlements, pagination, order_direction, create-order-v2
and order_errors. No API host was called. What reconciliation and `kt prodcheck recover` rely on:

* `GET /portfolio/orders`: newest first; `ticker`, `status` (`resting`, `canceled`, `executed`), `limit` 1 to 1000,
  `cursor`, `subaccount` ("If omitted, defaults to all subaccounts"), `min_ts`/`max_ts` (on creation time; their unit is
  not stated, so this build never uses them). There is no `client_order_id` filter: an order is found by reading the
  market's orders and matching `client_order_id` exactly.
* The Order object (the same on the live list, the single order and the historical list): `order_id`, `user_id`,
  `client_order_id`, `ticker`, `outcome_side`, `book_side`, `type`, `status`, `yes_price_dollars`,
  `initial_count_fp`, `fill_count_fp`, `remaining_count_fp`, `taker_fees_dollars`, `taker_fill_cost_dollars` (all
  required), `subaccount_number` (nullable, may be omitted), `created_time`, `last_update_time`. Direction is
  `outcome_side` with `book_side` ("bid ≡ yes, ask ≡ no, always"); `side`/`action` are deprecated and were promised
  only until 28 May 2026.
* `client_order_id` is unique per subaccount and exchange shard only while its order is open, and may be reused later
  (order_errors): this build makes a new one for every order (`kt-` and 32 hex digits) and reconciles on `order_id`
  once it is known.
* `GET /portfolio/orders/{order_id}`: no `subaccount` parameter; reads are asynchronous ("can briefly return 404
  not_found or its previous state"). Whether it returns archived orders is not stated.
* `GET /portfolio/fills`: `ticker`, `order_id`, `cursor`, `subaccount` (omitted = all subaccounts). A fill has no
  `client_order_id`: fills are joined to their order by `order_id`. `fee_cost` is required on a fill.
* Pagination: "Continue until the cursor is an empty string"; `cursor` is a required field of every page.
* The archive: `GET /historical/cutoff` (no parameters) gives `orders_updated_ts` (orders canceled or fully executed
  before it are only in `GET /historical/orders`; resting orders always stay live) and `trades_created_ts` (fills before
  it only in `GET /historical/fills`). Both historical lists take `ticker`, `limit`, `cursor`, `subaccount`;
  historical fills cannot be filtered by `order_id`. A record "can be returned by both for a time. Deduplicate".
* `GET /portfolio/positions` defaults to subaccount 0 (unlike orders and fills); a settled position appears only with
  `settlement_status=settled` or `all`. There is no historical settlements endpoint.

Not stated anywhere read: the unit of `min_ts`/`max_ts`, which order field holds the archive's "cancellation or
execution time", whether the single-order read serves archived orders, and how a V2 order fills the deprecated fields.

## Get order, the cutoff, fee rounding and rate limits (read 24 December 2026, OpenAPI 3.42.0)

Read by the same documentation-only helper session from get-order, historical_data, fee_rounding and rate_limits, and
the OpenAPI file they link. No API host was called. No page shows a last-updated date.

* `GET /portfolio/orders/{order_id}`: the path parameter only (no `subaccount`); 2 tokens; errors 401, 404 and 500.
  Required on the order also: `no_price_dollars`, `maker_fees_dollars`, `maker_fill_cost_dollars`;
  `subaccount_number` is optional ("0 for primary, 1-63 for subaccounts"). Dollar fields have up to 6 decimals in
  responses; counts 2 ("minimum granularity is 0.01 contracts"). Reads lag writes: an order "created, amended, or
  cancelled moments ago can briefly return `404 not_found` or its previous state"; the write's own response is the only
  immediate result. Archived orders: not stated.
* `GET /historical/cutoff`: `market_settled_ts`, `trades_created_ts`, `orders_updated_ts` (required) and
  `market_positions_last_updated_ts` (optional, a backfill horizon, not an exact boundary), all RFC 3339 date-times.
  Each data type has its own cutoff; they advance over time; a record can be in both tiers for a time ("Deduplicate").
  Settlements have no cutoff and no historical endpoint. The historical lists' `min_ts`/`max_ts` are int64 Unix
  timestamps (seconds or milliseconds not stated; this build never uses them).
* Fee rounding: as in the table above (trade fee rounded up to $0.000001, the balance change floored to the member's
  precision, the rounding fee into a per-order accumulator, rebates in whole precision units, capped so a fill's net fee
  is never negative; "the total fee converges to what a single equivalent fill would cost"). The page names no
  response field (neither `fee_cost` nor `taker_fees_dollars` nor a rebate field) and does not mention fractional
  contracts.
* Rate limits (Basic): Read 200 tokens a second, Write 100. Read buckets hold three seconds (a burst of 600); Basic
  Write holds one second (no burst). Most requests cost 10 tokens; the single order 2; no per-endpoint table:
  `GET /account/endpoint_costs` is the authoritative list of non-default costs. `GET /portfolio/balance` has its own
  bucket, once a second, no burst, and does not draw on Read. Limits are the account's; public endpoints charge the IP
  first, even when signed; WebSocket limits are per user; per key is not stated. A bucket's 429 carries
  `X-RateLimit-Limit`, `-Remaining`, `-Reset` and `-Cost`, no `Retry-After`, and no penalty or cooldown; other 429s may
  omit the headers. This build halts on any 429 and retries nothing.

## Not verified

* **Fee schedule.** `kalshi.com/fee-schedule` returned a bot checkpoint, so the taker rate and
  any series-specific rate were not read. Secondary sources describe the standard taker fee as
  0.07 x contracts x P x (1 - P) and say some series carry non-standard multipliers; none
  confirms the KXBTC15M terms. No rate is built in: each traded series needs an owner-entered,
  owner-verified `[[fees]]` row, the multiplier must equal what the exchange reports for the
  series, and non-quadratic fee models are refused.
* Whether `fee_cost` on a fill is the net fee after rounding fee and rebate is not stated.
* How `fee_multiplier` maps onto the published rate is not stated.
* Nothing here has round-tripped against the demo host.

## Developer Agreement (v1.1), as it bears on this engine

Read in full on 2026-12-20 from Kalshi's public documents (the copy is undated; the current one at
kalshi.com/developer-agreement could not be opened from the build session, so compare before relying on this).

| Clause | What it says | How the engine stands |
|---|---|---|
| 3 | API use is "expressly limited to facilitating a members own trading on the Exchange" | one member, own account, own orders; nothing is offered to anyone else |
| 3.1 | no collecting, caching, aggregating or storing of API data "except for purposes of facilitating your own trading on Kalshi"; no sharing with third parties without written authorization | ledgers and received inputs stay on the server; nothing is published or shared. Whether the CF Benchmarks index values on the API are covered for automated use is the open question in `KALSHI_SUPPORT_QUESTION.md` |
| 3.3 | no spoofing, wash sales or other rule violations | immediate-or-cancel buys only: nothing rests, so the engine cannot trade with itself, and nothing is cancelled. Opposing fills net on the exchange and are accounted for, never used to recycle budget |
| 3.5 | no use of the API to monitor the "availability, performance, or functionality" of Kalshi's services "or for any other benchmarking or competitive purposes" | Stage A times five of its own requests, and each order's own send and acknowledgment are recorded, to operate the engine's own limits. Read as own trading, not benchmarking; question 7 of the draft asks Kalshi to confirm |
| 4.1.3, 4.4 | contact details must be current; Kalshi may ask about and audit your API use | owner's account settings |
| 4.3 | retries on errors must back off and be bounded | writes are never retried; reads are one attempt each; a 429 halts. Market-data connections reconnect with a doubling wait and give up after 30 attempts (`strategy_a/pump.py`) |
| 5, 8 | Kalshi may limit, suspend or end API access at any time | a refused or rate-limited request halts the engine; it does not work around a limit |
| 6.4 | public statements about Kalshi or its API need Kalshi's prior written approval | relevant if you ever publish results |
