# Kalshi API facts this build relies on

Source: docs.kalshi.com (the pages and its AsyncAPI file), read on 2026-12-20 through a separate read-only
helper session (this build's own environment could not reach the docs host). Second-hand and
not yet exercised against any Kalshi host. **Re-read before launch** (RUNBOOK section 8).

| Topic | What the docs say | Where it is used |
|---|---|---|
| Hosts | TWO REST hosts per environment since 24 December 2026 (section "Two REST hosts" below): every `GET` at the read host (prod `external-api-read.kalshi.com`, demo `external-api-read.demo.kalshi.co`), every write at the trading host (prod `external-api.kalshi.com`, demo `external-api.demo.kalshi.co`); base path `/trade-api/v2`; credentials are not shared between environments | `kalshi_client.READ_HOSTS`, `kalshi_client.HOSTS`, `kalshi_client.host_for` |
| Create order | `POST /trade-api/v2/portfolio/events/orders`; required `ticker`, `side` (`bid`/`ask`), `count`, `price`, `time_in_force`, `self_trade_prevention_type`; legacy order endpoints return 410 | `kalshi_client.order_body` |
| Price | always the YES price; `bid` buys YES, `ask` sells YES which equals buying NO at `1 - price` | `money.to_wire` |
| IOC | `immediate_or_cancel`; `expiration_time` cannot be combined with it; `post_only` only with GTC | neither field is ever sent |
| Response | top-level `order_id`, `fill_count`, `remaining_count`, `ts_ms`; 201 means accepted; an unmatched IOC returns 201 with `remaining_count` `0.00` | No fill, price or fee is ever taken from the answer: those come from the lists. Its `fill_count`, given together with nothing remaining, is stored before anything else is done with the order, and is what says how much of it filled: the lists must reach it, and less than a whole fill is final only with it ("What makes an order's outcome final" below; `finality.py`, since 28 December 2026) |
| Refusal | "On a `400`, `403`, `404`, `409`, `410`, or `429`, treat an unknown code as a rejection" (Order Errors); Create Order's own page lists 401 as well | 400, 401, 403, 404 and 410: `REJECTED`. 429: `REJECTED`, and the engine halts. A 409 is not taken as one at once (next row) |
| Ambiguity | 408, any 5xx or a dropped connection leaves the outcome unknown; do not resubmit blindly; do not rely on `order_already_exists` for retry detection | intent goes `UNKNOWN`, engine halts, no resend. The same for a 409, whose three documented codes are kept beside the order for the owner's recovery (`Ledger.refusal`), and for every status no page names (402, 422, a redirect) |
| Fixed point | prices up to 4 decimals in requests; counts 0-2 decimals; fills may be fractional on markets that support it | `money.fmt_price`, `fmt_count`, Decimal throughout |
| Ticks | `price_ranges` `[{start,end,step}]` is the source of truth; do not key off `price_level_structure` | `money.TickTable.from_rows` |
| Fills | `GET /portfolio/fills` with `order_id`, `cursor`; fields `fill_id`, `order_id`, `outcome_side`, `count_fp`, `yes_price_dollars`/`no_price_dollars`, `fee_cost`; no `client_order_id` | `KalshiClient.get_fills` |
| Orders | `GET /portfolio/orders/{id}` (a new order can briefly 404); list has no `client_order_id` filter; status `resting`/`canceled`/`executed` | lookup by client id lists the ticker's orders and filters locally |
| Market | status `active` means tradable, but a read can lag by seconds (section "Market status" below); category is on the series (`GET /series/{ticker}`), which also reports `fee_type` and `fee_multiplier` | `KalshiClient.get_market`, unrelated-market check |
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
| Candles, many markets (read 2026-12-21) | `GET /trade-api/v2/markets/candlesticks` with `market_tickers` (comma-separated, at most 100), `start_ts`, `end_ts`, `period_interval`; at most 10,000 candle periods a request, and a larger one "is rejected ... the response is never truncated"; answer `{"markets": [{"market_ticker", "candlesticks": [...]}]}`; a candle has `end_period_ts` (the period's inclusive end), `yes_bid` and `yes_ask` with `close_dollars`, `price` (may be null), `volume_fp` | `KalshiClient.candles_text`, asked only by `live.ladder_candle_fetch`, under the run's permission, for the strikes the rule read, to COMPARE with the books it read (`MAPPING.md` 4b). Never handed to the rule. Limits, the protected window and the release acknowledgment are checked before anything is sent. Never sent to the host by this engine |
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
  report` counts each of these in a run's own record (`MAPPING.md` 4b).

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

## Fee fields and scheduled fee changes (read 27 December 2026, OpenAPI 3.42.0)

Read by a documentation-only helper session from get-series, get-event, get-market, get-event-fee-changes and
get-series-fee-changes (the per-page Markdown and the OpenAPI file). No API host was called. The pages give no example
JSON and no last-updated date, so every value in this build's tests is invented (tests/test_fee_evidence.py).

* **`FeeType`**: `quadratic`, `quadratic_with_maker_fees`, `quadratic_with_combo_maker_fees` (a 0.5 maker multiplier
  instead of 0.25) and `flat` ("Specific Trading Fees Table"). This build computes the three quadratic ones; `flat` is
  refused wherever it would be the terms in force.
* **Get Series** (`GET /series/{series_ticker}`, `{"series": Series}`): `fee_type` (FeeType) and `fee_multiplier`
  (double, "a floating point multiplier applied to the fee calculations"), both required.
* **Get Event** (`GET /events/{event_ticker}`, `{"event": EventData, ...}`): `fee_type_override` (a plain string, no
  enum) and `fee_multiplier_override` (double), both optional, nullable and omitted when empty. The override "when
  present, takes precedence over the series-level fee for this event's markets"; the multiplier is "paired with"
  the type.
* **Get Market** (`GET /markets/{ticker}`): no fee type and no multiplier. Its only fee field is
  `fee_waiver_expiration_time` (date-time, optional, nullable), "Time when this market's fee waiver expires".
* **Get Event Fee Changes** (`GET /events/fee_changes?event_ticker=&limit=&cursor=`): "scheduled changes to event fee
  overrides that have not yet taken effect", latest first, paginated (`cursor` empty when there are no more). Each
  `EventFeeChange` has `id`, `event_ticker`, `series_ticker`, `fee_type_override` (FeeType, nullable),
  `fee_multiplier_override` (double, nullable) and `scheduled_ts`, all required; null on both clears the override.
* **Get Series Fee Changes** (`GET /series/fee_changes?series_ticker=&show_historical=`): no pagination; by default
  only changes not yet in effect. Each `SeriesFeeChange` has `id`, `series_ticker`, `fee_type`, `fee_multiplier`
  and `scheduled_ts`, all required.

What this build does with them (the BTC pilot only; Stage B's check is unchanged):

* The terms of a market are its event's override when Get Event shows one, else its series' (`fees.exchange_terms`);
  half an override is refused. The owner's verified rule must name the same fee type and multiplier
  (`FeeBook.rule_for_market`, strict). A fee waiver shown and not yet expired, or unreadable, refuses the market.
* The scheduled changes are read with the data key at the pilot's preview and at its arm, never at a decision
  (`pilot.fee_terms`; two requests, `request_budget.FEE_CHANGES`). Refused: any change at or before the market's close
  (inclusive), a change whose time has come although it is listed as pending, a row that cannot be read or names
  another series or event, half an event pair, and rows that disagree. A change after the close is shown in the preview.
  A read that is not a whole, documented answer (a 404, a 429, a 5xx, a missing list, a repeated cursor) refuses.
* Before each order the engine reads the market's terms again and checks them strictly, so a change that took effect
  after the arm stops that order.

Not stated on these pages, and assumed or refused here:

* How a fee waiver applies to a fill: refused while one may be in force (nothing is guessed).
* Whether a scheduled change can be canceled, and how a canceled one would be shown: the lists carry no status, so
  every listed change is taken as scheduled.
* What happens to an active event override when the series' fee changes: the override is taken to keep precedence,
  as Get Event says; a series change before the close refuses the market regardless.
* How `fee_multiplier` maps onto the published rate: the owner's rule states its own multiplier, which must equal the
  exchange's figure exactly.
* Stage B (the unrelated one-order check) still reads only the series' figures: an event override or a scheduled
  change is not judged there. At one contract at $0.05 even a 2x override (an expected fee of $0.0068) fits the
  $0.03 reservation; a change to judge them there too is for the owner's review, and was not made.

## Two REST hosts, and what is live or archived (read 27 December 2026, OpenAPI 3.42.0)

Read by a documentation-only helper session from the changelog, getting_started/api_environments, historical_data,
api_keys, rate_limits and the reference pages of each endpoint named below. Public pages only; no API host was called.
Quotation marks are the documentation's own words; "not stated" means the pages read do not say.

**The hosts (changelog, 24 December 2026).**

| | Reads (every REST `GET`) | Trading (`POST`, `PUT`, `DELETE`) | WebSocket |
|---|---|---|---|
| Production | `https://external-api-read.kalshi.com/trade-api/v2` | `https://external-api.kalshi.com/trade-api/v2` | `wss://external-api-ws.kalshi.com/trade-api/ws/v2` (unchanged) |
| Demo | `https://external-api-read.demo.kalshi.co/trade-api/v2` | `https://external-api.demo.kalshi.co/trade-api/v2` | not used by this build |

* "Send all REST GET requests to the read host for your environment. This includes market data and private reads such
  as balances, orders, fills, and positions." "Keep `POST`, `PUT`, and `DELETE` requests on your trading host." No `GET`
  is excepted.
* "Change only the hostname." "Request paths, query parameters, and API key signing stay the same." The signed text is
  still "the timestamp, HTTP method, and full path. Exclude the hostname and query string." "Private reads still require
  authentication and the same permissions."
* "If a read returns `429`, use exponential backoff on the read host. Do not retry on the trading host."
* The trading hosts "still accept GET requests during the transition. We'll deprecate those reads in the coming weeks."
  No date is given.
* Not stated: redirects between the hosts; what a 5xx, a timeout or a 404 on the read host means for the trading host;
  how long a write on the trading host takes to show on the read host; whether the two hosts share rate-limit buckets;
  an explicit sentence that one key works on both (the api_keys page's own signing examples use the demo read host);
  anything about subaccount-locked keys per host. The OpenAPI `servers` list on the reference pages still names only
  the trading hosts.

**What this build does** (`kalshi_client.host_for`, `https_pool.HostPools`; tests: `tests/test_read_host.py`):

* Every `GET` goes to the read host of its environment and the order (the engine's one write, a `POST`) to the trading
  host, chosen in ONE place (`KalshiClient._call`) from the method alone. The path, the query, the key that signs and
  the signed text are what they were. The WebSocket route is untouched.
* A request is never sent to the other host: not after a 429, a 5xx, a 404, a 421, a timeout, a reset or a redirect
  (a 3xx is an error; nothing follows it). The one-attempt transport itself refuses a `GET` for a trading host and a
  write for a read host before any connection is opened. The engine's own rule stays stricter than the documentation's
  backoff: a 429 halts, on a read as on a write, and nothing is retried.
* The pilot's connection pools are one per host and key: the data key has a pool for the read host only (it cannot
  reach the trading host at all); the execution key has one for the read host (its own balance read) and one for the
  trading host (the order alone).
* CONSEQUENCE, unmeasured: the execution key's balance read no longer warms the order's connection. The first order of
  a run, and any order more than five seconds after the one before it, opens a new connection to the trading host
  (TCP and TLS) before it is signed and before its last check. The 300 ms limit still decides: an order whose
  connection is not ready in time is not sent (`NotSent`), never sent late. How long that connection takes from Ohio is
  a live-only measurement, and the read-only timing diagnostic cannot make it (it never touches the trading host).
* The stand-in exchanges of the tests answer a request at the wrong host with 421 and do nothing, so every test that
  uses them checks the routing; Kalshi's own trading host still answers reads for now, and the engine never relies on
  it. One labelled exception, in the tests alone: the upgrade rehearsals run OLDER builds (b3e31b9, 8665c1d, 3588cc0),
  whose reads name the trading host. The stand-in answers those only while the rehearsal has switched its allowance on
  (`transition-reads`), counts them apart, and the allowance is off again before the commit under test is judged.
* The owner's key helper (`deploy/admin/kt_exec_key.py`): the key list (`GET /api_keys`) at the read host; creating
  and deleting a key (`POST`, `DELETE /api_keys`) at the trading host.
* Network allowlists (the server's, if it has one): `external-api-read.kalshi.com` must be reachable for Stage A,
  Stage B, the review, recovery, the follow-up and every BTC read; `external-api.kalshi.com` for the order (and, in the
  helper, key creation and deletion). `sources.STAGE_C_HOSTS` lists both.

**Reads lag writes.** Get Order: "Order reads are updated asynchronously after the matching engine processes a write, so
an order created, amended, or cancelled moments ago can briefly return `404 not_found` or its previous state. The
response of the write itself is the only immediate result". No duration is given; for fills nothing is stated. The
engine therefore never takes "not found" or "no fill listed" as an order's outcome, however late it is read ("What makes
an order's outcome final" below): an order whose fills are not yet readable stays unresolved, its reservation is kept and
the run halts (`engine.py`); `kt prodcheck recover` and `kt pilot recover` read again later, with the data key.

**An order's answer is kept as it came (1 January 2027).** Order Errors gives three shapes for an error body: the usual
`{"error": {"code", "message", "details"}}`; some 400s with the same three fields at the TOP level; and a top-level `msg`
alone ("Read `error.code` first and fall back to a top-level `code`"). Codes are matched case-sensitively and come in
lower case (`insufficient_balance`), upper case (`TRADING_BLOCKED`) and as sentences with underscores. The build before
kept only the status number of a refusal and dropped an acknowledgement it could not read. Now (`order_answers.py`,
`KalshiClient.create_order`; tests: `tests/test_order_answers.py`) every answer to an order, and every order whose
connection ended without one, is one owner-only line beside the sender's ledger (a command that is stopped while it waits
leaves none), and a refusal's code and message are shown and kept in the order's detail, made plain and bounded. Keeping
it, however long or oddly nested the answer is, neither holds the order's path up nor raises in it: for the line, at most
64 KB of the answer is looked at, in milliseconds. (To judge the order, a 201 and a 409 are parsed whole, as before.)
What counts as refused, rate limited or unknown is as before: 400, 401,
403, 404, 410 refused; 429 refused and halted; a 409 refused only with one of the three codes `finality.REFUSALS` names,
read from `error.code` alone (a top-level code on a 409 is shown and not trusted); every other answer unknown. NOT SEEN ON
THE EXCHANGE: no real refusal has been read by this build; the first one will show which shape Kalshi actually sends.

**The account's own lists are read strictly (1 January 2027).** What the account holds is never inferred from an answer
that is not the documented one. `KalshiClient` reads the account's orders, fills, positions, settlements and balance
with `_object`, `_page` and `_every`: HTTP 200, a JSON object, the documented list, every page to the empty cursor, every
record readable. Anything else is an `ExchangeError` ("could not be read"), never an empty list or a position of zero:
an HTTP 404 or any other status, a body that is not JSON or not an object, a missing list, a cursor that is not text, a
cursor that repeats, more pages than the read allows (positions and settlements 5, orders 50), a record without its id,
market, status or counts, two position rows or two settlements for one market, an order of another market in a list
asked for one. The error names the read and the answer's top-level field names (names only, never their content).

* The cursor, as documented (OpenAPI 3.43.0): `GetOrdersResponse` and `GetFillsResponse` list `cursor` as required, and
  a page of orders or fills without it is not read. `GetPositionsResponse` requires `market_positions` and
  `event_positions` and leaves `cursor` optional ("An empty value of this field indicates there is no next page");
  `GetSettlementsResponse` requires `settlements` only. On those two a page without the field is the last one
  (`kalshi_client.CURSOR_OPTIONAL`).
* The position request now carries `limit=200` and follows the cursor (before, one page was read whatever the cursor
  said). For positions `limit` counts events, not markets ("`market_positions` can hold more than `limit` entries");
  the read filters by `ticker`, so one event.
* A 404 keeps a meaning only where the documentation gives it one: one order by its id ("can briefly return 404
  not_found"; `get_order` gives None, which its callers never take for "no such order"), a market, its event and its
  series, the account's limits.
* Before this, a 404 on the position or on the order list read as "nothing there", and Stage B went on to its one order
  (12 of 36 unreadable answers, measured against the build before: `tests/test_account_reads.py`).
* NOT SEEN ON THE EXCHANGE: whether a real page ever leaves out a list the documentation requires (an empty list written
  as a missing field, say). If it does, Stage B's review refuses with "the page holds no ... list or no cursor (it
  holds: ...)": nothing is stored or spent by that, and the message says what to change. The first review on the server
  after this build is installed is the first time these reads meet the exchange.

**Live and archived records.** `GET /historical/cutoff` (no authentication declared) gives, as RFC 3339 date-times:

| Cutoff field | Live endpoints it bounds | Archive endpoint |
|---|---|---|
| `orders_updated_ts` | `GET /portfolio/orders` (resting orders always stay live; the cutoff "sits two weeks before the present") | `GET /historical/orders` (`ticker`, `min_ts`, `max_ts`, `limit`, `cursor`, `subaccount`) |
| `trades_created_ts` | `GET /portfolio/fills`, `GET /markets/trades` | `GET /historical/fills`, `GET /historical/trades` |
| `market_settled_ts` | `GET /markets`, `GET /markets/{ticker}`, markets nested in `/events`, candlesticks | `GET /historical/markets`, `/historical/markets/{ticker}` (the same `Market` schema), `/historical/markets/{ticker}/candlesticks` |
| `market_positions_last_updated_ts` (optional; "the backfill horizon, not a guarantee that every older position has moved") | `GET /portfolio/positions` | `GET /historical/positions` (`ticker`, `event_ticker`, `subaccount`, `limit`, `cursor`) |

* Changelog, 17 December 2026: "The lookback for settled markets, candlesticks, trades, fills and settled positions
  will gradually shorten from 60 to 35 days. The order lookback is unchanged. Check `GET /historical/cutoff` for current
  timestamps." "Each data type has its own cutoff and the windows differ".
* "Markets, trades, fills, and orders are copied to the archive before they are removed from the live endpoints, so a
  record older than its cutoff can be returned by both for a time. Deduplicate when combining live and historical
  results."
* `GET /portfolio/positions`: `settlement_status` is `unsettled` (default), `settled` ("not yet archived") or `all`.
  "Returns unsettled positions by default, including closed markets awaiting determination or settlement."
* `GET /portfolio/settlements`: "Returns settlement records still in the live data set. Archived positions are available
  via `GET /historical/positions`, which has different fields; this endpoint does not return archived settlement
  records." "there is currently no historical endpoint with the same settlement-record fields."
* `GET /historical/positions` rows (`MarketPosition`): `ticker`, `position_fp`, `total_traded_dollars`,
  `market_exposure_dollars`, `realized_pnl_dollars` ("before fees"), `fees_paid_dollars`, `last_updated_ts`,
  `netting_enabled`. No market result, payout, revenue or settled time.
* `GET /portfolio/orders/{order_id}` for an archived order, and `GET /markets/{ticker}` for a market settled before its
  cutoff (other than "will not appear"): not stated.

**How the engine handles the cutoffs** (`modes/stage_b_recovery.py`; tests: `tests/test_stage_b_recovery.py`,
`tests/test_stage_b_proof.py`, `tests/test_read_host.py`):

* Orders and fills: BOTH tiers are always read (the live list and the archive), whatever the cutoff says; a record seen
  in both counts once; the cutoff is reported and never relied on. A list that cannot be read whole leaves the result
  `incomplete`, never "no order" or "no fill".
* Settlement and position: from the live endpoints (`GET /portfolio/settlements`, and while it lists none
  `GET /portfolio/positions` at its default). Every row read is kept whole in Stage B's record. KNOWN LIMIT, fail-closed:
  once the settlement is listed no more, the check of Stage B's proof answers `incomplete` and the BTC pilot is refused;
  the next part says what is kept, what the archive is compared with, and why that is not accepted in its place. It does
  not arise while that position is still open.
* The pilot's own market is read within minutes of its close, long before any cutoff; no pre-release BTC request was
  added for any of this.

## How long the records of a settled market stay readable (read again on 1 January 2027, OpenAPI 3.43.0)

What Kalshi states, per kind of record, and what it does not. Only the first column is a documented period.

| Record | Stays in the live lists | Afterwards |
|---|---|---|
| an order that ended | "two weeks before the present" (changelog, 24 September 2026) | `GET /historical/orders`, the same schema |
| a fill | 60 days, to "gradually shorten" to 35 (changelog, 17 December 2026); `trades_created_ts` | `GET /historical/fills`, the same schema |
| a settled position | the same 60 to 35 days, counted from the position's last update; longer while "the safety buffer or a market in the same event prevents its handoff" | `GET /historical/positions`: position, profit or loss before fees, fees; no result, payout or time |
| a settled market | the same 60 to 35 days from its settlement; `market_settled_ts` | `GET /historical/markets/{ticker}`, the same schema, with `result` |
| **a settlement** | **no number of days is stated** ("settlement records still in the live data set") | **nothing: "there is currently no historical endpoint with the same settlement-record fields"** |

* ASSUMED, not documented: that a settlement is listed as long as its settled position is (35 to 60 days). It may be less:
  whether a settlement refreshes the position's `last_updated_ts` is not stated, so a market that settles long after its
  last trade could be archived soon after it settles. So: the settlement is read on the day the market settles.
* Not stated either: what `realized_pnl_dollars`, `position_fp` and `market_exposure_dollars` hold once a market settled,
  and whether an archived copy may leave out a field the live one has (`subaccount_number` is optional in both). No
  settled position, settlement or archived record has been read by this engine yet.

**What Stage B's record keeps** (`stage_b_evidence.py`; tests: `tests/test_stage_b_evidence.py`, with records made by the
exact build 6db626c). Five things keep what they read of this market: a check of the proof (`prodcheck recheck`, and the
pilot's own), the order command, the follow-up where it uses this record, and the two steps in which the owner changes the
record (`recover --apply`, `reinstate-proof`, in the same transaction). Each row is stored whole, as it came and before
anything judged it, with its path, tier, time and SHA-256: the order, each fill, the open position, the settlement, and
after the settlement the settled position and the market's own record (two more reads at each check of the owner's; the
pilot's own does without them). A record that reads as it did before something else is stored again, so that the last one
stored is the last one read; where one reading shows a record in several rows, they are stored together (`nth`, `of`), and
again only when that reading changes. Nothing is kept by what only shows: `recover` and `review-proof` without their second
step, and `prodcheck status` with Stage B off. `prodcheck recheck` asks for the settlement whatever the order's own lists gave,
also while the attempt is not proven; only a refusal for the rate limit ends its asking, and it says so. It lists what is kept,
and shows a 12-character code of all of it. Only the attempt's own records count as kept there.

**What the archive is compared with once the settlement is gone.** The settlement kept is held against the record's fills
again. Then, each on its own line: where the position's record is now; its fees and its profit or loss before fees beside
what the settlement kept makes; every field of it beside the settled position kept while it was live; the market's result.
A result that differs is a contradiction (documented meaning) and invalidates the proof. Anything else, agreement of every
line included, leaves the check `incomplete` and the pilot refused: `ARCHIVE_ACCEPTED` is False, because what these fields
say after a real settlement has not been seen. Turning it on is the owner's separate decision (`LAUNCH_CRITERIA.md`,
"Stage B's proof and the archive"), never a repair of evidence that was not kept: without the settlement itself nothing the
exchange still serves proves what it paid.

## Exchange shards, and the re-read of 1 January 2027 (OpenAPI 3.43.0)

Source: docs.kalshi.com pages and its OpenAPI file, read on 1 January 2027 through a separate read-only helper session
(no API host was contacted, no key was involved). The order path was compared field by field with this build before a
first real order. What follows is what that comparison changed or added; what it confirmed is listed at the end.

**Exchange shards (Exchange Sharding; new to this build).** "Kalshi's collateralization checks run within the matching
engine. Programmatic traders normally need to fund the relevant exchange shard before placing an order." An account's
money is kept per shard ("Subaccount balances are local to a specific exchange shard"), and "An order sent through the
API is not funded from your other balances: its subaccount must already hold enough on the market's shard, or the order
is rejected." Orders placed in the app or on the website are funded across shards automatically; API orders are not.

| Shard | What is created there (for NEW events) |
|---|---|
| 0 | all other categories: the catch-all |
| 1 | Exotics (Combos) |
| 2 | Crypto; Commodities |
| 3 | Sports with the tags Tennis, Baseball, Basketball |

* A market's shard is `exchange_index` on its Market, its Event and its Series object: "The `exchange_index` field is the
  authoritative source of truth." "All child markets of an event will live on the same exchange shard." "There is
  currently no plan to migrate any live market to a new exchange shard." The field is not in the schemas' `required`
  lists; it is marked `x-omitempty: false` (the reader's inference: always sent, also when 0).
* The balance of one shard: `GET /portfolio/balance?subaccount=0&exchange_index=N` ("pass `subaccount=0` for the primary
  account's balance on that index"); with `exchange_index` omitted the balance "include[s] all exchange indexes". A key
  locked to a subaccount "always reads that subaccount: with `exchange_index` its `balance` is that subaccount's balance
  on the index". The balance endpoint has its own limit (Basic: one request a second, no burst). NOT STATED: whether
  that limit counts per key or per account. This build takes it as the account's, both keys together.
* The same answer lists every shard: `balance_breakdown`, rows of `exchange_index` and `balance`, "Balance for every
  exchange index, summed across all subaccounts, including zero balances. Unaffected by the `subaccount` and
  `exchange_index` parameters. Omitted when access is restricted to a subaccount" (the data key's is not). "The breakdown
  uses portfolio valuation snapshots; separate requests may reflect different stages of transfer processing." A row's
  `balance` has the type `FixedPointDollars`, a string of dollars, as `balance_dollars` has. The `balance` at the top of
  the answer is a number of cents. So a row that holds a number is refused: its unit is not known, and cents read as
  dollars would show a hundred times the money.
* An order a shard cannot pay is refused: `404 insufficient_shard_balance` ("The account has never been funded on the
  exchange shard the request reached"; since 12 November 2026 its `details` say that API orders are not funded
  automatically) or `400 insufficient_balance` ("The account's balance on the market's exchange shard does not cover
  the order").
* Money is moved between shards on Kalshi's website ("Manual transfers are also available through the Kalshi UI", the
  account's exchange indexes page) or by `POST /portfolio/intra_exchange_instance_transfer` (scope `write::transfer`,
  amount in centicents). This engine holds no key with that scope and never moves money.
* Order routing: Create Order's optional `exchange_index` ("If omitted, auto-routes when ticker is provided; otherwise
  defaults to 0. Use -1 to require auto-routing by ticker"). This build omits it and always names the ticker, so its
  orders are auto-routed. "Automatic routing will incur an additional latency cost", and auto-routed writes are billed
  to the unscoped Write bucket and to every nonzero shard's Write bucket.
* NOT STATED: on which shard a deposit lands; whether a shard with a zero balance counts as "never funded"; how long a
  transfer between shards takes to show.

**The position right after a fill** (`stage_b_recovery.prove`, `behind`; tests: `tests/test_account_reads.py`).
Stage B's proof compares the position with the order's reconciled fills while the market is open, and a mismatch halts
its record. A position list that has not caught up with the fill shows less of what was bought, down to nothing, and
read once it would halt the first real order for the exchange's own delay. So a position that is BEHIND the fills
(fewer contracts of the fills' own side, or none) is read again: four reads in all, one second apart. Nothing else is
read again: more than the fills, or anything on the other side, is not a list catching up and halts at the first read.
The proof is made only from a read that equals the fills; a position still behind at the fourth read halts as a
mismatch always did, and the owner's `prodcheck recover` makes the proof once the list agrees. A re-read that cannot be
read is an error as any read is (not proven, not halted). What was read is kept in the record's journal
(`stage_b_position_reads`). Four reads and one second are this build's choice; Kalshi states no bound, and the delay
has not been measured.

**What this build does with it** (`kalshi_client._shard`, `KalshiClient.get_balance(exchange_index=...)`, and one rule
for Stage B and the pilot, `shards.py`; tests: `tests/test_shard_funding.py`). Stage B takes the market's shard from the objects it
reads anyway, and makes no new request for it: the market's own value is the authority; its event's must agree where
both show one, and stands in where the market shows none; the series' value decides nothing, because it says where NEW
events are created (changelog, 30 July 2026: "identifying the target exchange instance for new events"), which an
older event need not share. A value that is shown and is not a whole number, a market and an event that differ, or
neither showing one, is "not known". Then it asks whether the exchange takes orders on that shard at all ("Market
status", below) and reads the account's available balance there, with the data key
(`GET /portfolio/balance?subaccount=0&exchange_index=N`, the last of a preview's ten requests). It is the
command's second balance request after the execution key's own read, so it is asked no sooner than 1.25 seconds after
that one was answered (`kalshi_client.owner_balance_spacing`; Stage A, the review, the preview and the execute all keep
it, in one file of the machine). As first written on 1 January the preview and the execute asked both inside one second,
which the exchange's limit would have refused on any fast link, every time: found by review before any use, and pinned
against the project's model of a Basic account in `tests/test_balance_limit.py`. What the shard holds is the smaller of
the answer's two statements: the balance asked for that shard, and that shard's row in `balance_breakdown`. Were
`exchange_index` ever passed over, the first would be every shard's money together and could not be told from one
shard's; the second does not depend on the parameter. An answer without that list, or whose list has no readable row for
the shard, is not a balance this can be read from. The list counts every subaccount together, so an account that keeps
money in numbered subaccounts is protected by the first statement alone. Where the shard is not known, the balance
cannot be read, or it does not cover the order's maximum total cost, the review, the preview and the execute refuse,
which is before an approval is stored or used and before anything is on record: the one attempt is not spent on an order
the exchange would have refused. The terms shown and approved name the shard (`exchange_shard`). The balance itself is
never printed. NOT SEEN ON THE EXCHANGE: none of these fields (the shard on a market, the balance of one shard, the list
of shards) has been read from Kalshi by this build; the first read-only `prodcheck review` on the server is the first
time. If a field is not there as documented, that review refuses and its message says what was missing.

**The BTC pilot makes the same check** (since the second update, 31T; `pilot.funded`, tests: `tests/test_pilot_funding.py`).
Crypto series are created on shard 2; on which shard a KXBTC15M market is, its own `exchange_index` says, and nothing
else is taken for it. So **the pilot's $5 must be on that shard, which need not be the one that paid Stage B.** The data
key asks for it twice: last of all at the preview, and in the arming process before it hands over to the evaluator. It
must cover the pilot's WHOLE cap of $5.00, fees included, not one order's cost. The preview names the shard; a market that
reads on another one at the arm is refused, and so is a preview that names none (one made before this build). Nothing of
it is asked at a decision, and nothing of it is inside the arm: the sender waits the balance limit's second out first
(`BalanceSpacing.wait_out`), so that the two seconds of the arm and the 300 ms of an order are as they were. Every
balance request of the sender now keeps the same 1.25 seconds from the last answer as a person's commands. A refusal
before the hand-over uses nothing up: with the money on the shard, the same approval can be used until it expires.
Before this, every order of a pilot on an unfunded shard would have been refused by the exchange (nothing bought, nothing
lost, the one run wasted). The engine still sends without `exchange_index` (see "Order routing" above): naming the shard
on the order would spare the routing's latency and is not done here, because no order has shown what it costs.

**Other differences this re-read found.**

* **Get Positions and Get Settlements may leave `cursor` out** (it is not in their `required` lists; Get Orders and Get
  Fills require it). Handled: `kalshi_client.CURSOR_OPTIONAL` ("The account's own lists are read strictly", above).
* **Error bodies come in three shapes**, and codes in lower case, upper case and as sentences ("An order's answer is
  kept as it came", above).
* **A 409 on Create Order with a code other than `market_inactive`, `trading_is_paused` or `exchange_is_paused`**
  (`order_already_exists`, `order_in_progress`, `DECREASE_POSITION_ONLY`, `TRADING_BLOCKED`, ...) leaves the order
  UNKNOWN and halted here, although Order Errors says to "treat an unknown code as a rejection" on a 409. Kept on
  purpose: the same page calls `order_in_progress` an unknown outcome, and an order wrongly called refused would free
  its reservation. The cost is an owner's recovery for a refusal the exchange was clear about. The exchange's code is
  now kept and shown, which makes that recovery a short one. Changing it is an owner decision.
* **Reads lag writes, without a stated bound** (`GET /exchange/user_data_timestamp`: "There is typically a short delay
  before exchange events are reflected in the API endpoints" for balance, orders, fills and positions). The order and
  its fills are read in a bounded loop; Stage B's position is read right after them ("The position right after a
  fill", above).
* **The fee schedule page and its PDF answered a bot checkpoint again** and were not read ("Not verified", below).
* The weekly maintenance pause (Thursday 03:00 to 05:00 Eastern) and the 30-second limit on a request's timestamp
  apply to a first order as to any other. Since the second update (31T) the exchange's own status is asked before Stage B
  or the pilot uses anything up ("Market status", below).

**Confirmed unchanged** (each against the page named): the Create Order V2 body this build sends, field by field
(`ticker`, `side` bid/ask, `price` as the YES price, `count`, `time_in_force` `immediate_or_cancel`,
`self_trade_prevention_type` `taker_at_cross`, `client_order_id`, `subaccount` 0); its 201 answer with `order_id` at
the top level; the two REST hosts (reads at the read host, writes at the trading host; GET at the trading host ends on
14 January 2027, which no build since 7b656aa uses); the signature over timestamp, method and path without the query;
`limit` up to 1,000 on the lists (this build asks 200); "Continue until the cursor is an empty string"; the required
fields of orders and fills that `_order` and `get_fills` demand; `fee_cost` on every fill; Basic tier budgets (Read 200
and Write 100 tokens a second, 10 tokens a request); the BRTI channel still on the market-data WebSocket host (a
separate "external feeds" host is documented, with no date for any move). Not stated anywhere read: whether a zero-fill
IOC order stays retrievable by its id; any restriction on automated trading by an individual direct member (the member
agreement and rulebook were not read).

## Market status: cached reads, scheduled opens and pauses (read 28 December 2026 and 1 January 2027)

Read through a separate read-only helper session (the documentation pages, no API host): Get Market, Get Markets, Market
Lifecycle, the lifecycle WebSocket page, Create Order V2, Order Errors, Get Order, Get Orders, Get Fills, the changelog.
Nothing below has been seen on the exchange.

| Topic | What the docs say |
|---|---|
| Get Market | "The response is cached for a short time, so prices, sizes, and `status` can lag the exchange by a few seconds; use the WebSocket API when you need current state." |
| Get Markets | the same, "by several seconds, and filtered listings can lag longer than a read of a single market"; "The filter tests each market's stored status, while the `status` field in the response also accounts for the open and close times at the moment of the read, so the two can disagree." |
| The scheduled open | "`initialized` → `active`: when `open_time` passes. There is no `activated` WebSocket event for this transition." |
| A pause of one market | `inactive`: "Temporarily deactivated by the exchange. Trading is paused but the market has not closed." Events `deactivated`, later `activated` |
| An early close | "`close_time` changes. Event: `close_date_updated`. This can happen when a market is closed ahead of its scheduled close time"; "Once `close_time` passes, all order operations, including cancellations, are rejected." |
| An order in a market that is not open | 409 `market_inactive`: "The market is not open for trading: it has not opened, it is inactive, or it has closed." |
| An order in a pause of trading | 409 `trading_is_paused` ("New orders and amends are rejected") or 409 `exchange_is_paused` ("All order requests are rejected, cancels included.") |
| The lifecycle channel | `market_lifecycle_v2`: every market of the exchange ("`market_ticker` filters are not supported") |
| The exchange's own status | `GET /exchange/status`: `exchange_active` and `trading_active` at the top are those of exchange index 0; `exchange_index_statuses` has the same two for each index, and is "Absent when the per-index breakdown is unavailable." "Read the flags only from a 200 response": a 500, 503 or 504 does not "mean the exchange is paused". "an index other than 0 whose status request failed or timed out is reported with all of its flags `false`. Read the status again before treating a single `false` reading for one index as a pause." |
| The weekly pause | "Every Thursday from 3:00 AM to 5:00 AM ET" trading is paused (rarely the whole exchange) |

**Not stated:** how long the cache lasts, or a way past it; whether "the moment of the read" is the request or the moment
the cached copy was made; how soon after `open_time` orders are accepted; which status the exchange's own order check
uses; whether the lifecycle channel gives a market's state when one subscribes; whether, or for how long, the answer of
`GET /exchange/status` is itself a cached one.

**What the engine does with it.** It reads the market before EVERY order and goes on only at `active` (`engine.py`,
`market_not_active`). At that moment it has no other source for the status: no lifecycle channel is subscribed, and the
exchange's own status is asked earlier, not at a decision (next paragraph). The scheduled time is never taken as proof
that the market trades, and no event is waited for. So the lag cuts both ways (`tests/test_status_lag.py`; through the
actual sender: `tests/test_sender_e2e.py`):

| The answer | What happens | What it costs |
|---|---|---|
| a stale `initialized` at a signal after the open | the signal is blocked, the ledger halts, the pilot is over. Nothing was sent. The answer cannot be told from a market that really opens late | the initial pilot, no money |
| `initialized` after an `active` (a regression), or a current `inactive` or `closed` | the same halt; contracts already bought are held to settlement | the rest of the pilot |
| **a stale `active`** in a pause or after an early close | **no check before the send can see it: one order leaves.** By the documentation the exchange refuses it with a 409. The engine does not act on that: the order stays UNKNOWN, its whole reservation charged, the ledger halts, nothing is sent again. The documented code is kept beside the order, and with it, once no list shows the order, the owner's `kt pilot recover --apply` closes it as REJECTED | at most one submission; its reservation is held until that step; no contract, if the exchange refuses as documented |
| the book's stream breaks while the answer still says `active` | the feed's own check comes first: the ledger halts and the market is not even read | the rest of the pilot |
| the read fails | the ledger halts (`market_unavailable`); the read is not repeated | the rest of the pilot |

**What is asked before anything is used up** (since the second update, 31T; `shards.takes_orders`, tests:
`tests/test_exchange_open.py`). A market's copy can say `active` through a pause of the whole exchange, and every pause is
answered with a 409, which this engine never takes for an answer. For Stage B that would be the one attempt spent, for the
pilot its one run. So the exchange is asked about itself first, for the market's own shard, with the data key: one read,
right before the money on that shard is asked for.

* **Where:** Stage B's review, preview and execute (before the approval is used); the pilot's preview; and the pilot's
  arming process before it hands over to the evaluator, so that the answer is at most a minute old at the arm
  (`pilot.FUNDED_WITHIN_MS`).
* **What counts as open:** both flags `true`. For shard 0 they are the ones at the top of the answer, and its record in the
  list as well where the list is there; for any other shard only its own record in the list, exactly one. A list that is
  absent, or lacks the shard, or cannot be read, a flag that is missing or is not `true` or `false`, and any answer but a
  200 are "not known", and not known is refused as a pause is. The message says which of the two it was.
* **A refusal uses nothing up.** No approval is stored or used, nothing is on record, nothing is sent, nothing halts. A
  single `false` for a shard other than 0 can be a status request that failed at Kalshi: the message says so, and the
  command can be run again. It is not read twice by itself.
* **Stage B also holds the market's close time against this machine's clock**, as the engine does for every order: a market
  whose close time cannot be read, has passed, or comes within a minute is refused before anything is stored. An early
  close shows first as a changed `close_time`.
* **Not at a decision.** The engine does not ask it before an order: that is one more round trip inside the 300 ms, and a
  `false` that only means "could not be read" would end a healthy pilot. Nothing is polled.
* **The lifecycle channel is not used.** It cannot be limited to one market, so it would bring every market's events into
  memory, the protected 5 pm Bitcoin event's strikes and results among them; and no first message with a market's present
  state is documented, so silence would prove nothing.
* **What stays unseen:** a pause that begins after the look, and a pause or an early close of this one market within the
  last few seconds. They are the row "a stale `active`" above, met exactly as before: one order at most, held as UNKNOWN
  with its whole reservation, everything halted, nothing sent again.

**The halt stays (the owner, 27 December 2026).** The other rule that was looked at would forgive ONE `initialized`
answer: only before any `active` was read in the run and before any order existed; the signal is lost, recorded as
blocked, never queued or sent later; the next signal is decided afresh, on a new read that must say `active`, with every
other check. It exists in `tests/test_status_lag.py` only, on made-up lags: the build has no such rule and no setting for
one. What the comparison shows:

* It helps in one case: the lag ends before the run's second signal. Then only the first signal is lost.
* It does not help when the second signal comes sooner than the lag ends (signals can be one second apart): the second
  `initialized` halts as now.
* In every other case (a market that opens late, a pause from the open, a regression, a stale `active`, a failed read)
  the outcome and the number of orders are those of the installed engine.

**The least evidence that would let the owner judge it.** All of it is a by-product of a pilot the owner has authorized
for its own sake (none is today): the status the engine's own reads returned before its own orders, the exchange's
answers to those orders, and the book stream received anyway. No extra read, no polling, no timing of the exchange
(Developer Agreement 3.5).

1. It happens at all: in a pilot's ledger, a signal decided after the scheduled open and blocked with
   `market_not_active: initialized`. Without one the change has no purpose.
2. The market was in fact open at that second: a change in that market's book, stamped after the open and before the
   read, in the stream the feed owner received. By the documentation an order in a market that has not opened is
   refused, so a change (not the first snapshot) shows that it had.
3. No counter-example: no own read that said `initialized` and was right (a market that opened late), and none after an
   `active`.

What this can never give: how long the lag is, or how often it happens. The halt ends the run at the first such answer,
so one pilot shows at most one, and a pilot whose first signal comes long after the open shows none.

## Settlement records, and what they say about fills (search summaries, 28 December 2026)

Read as search summaries of the official pages (Get Settlements, the OpenAPI file, the changelog, "Market settlement"),
not on the pages themselves. No API host was called. What `kt pilot recover` relies on:

* **Every field is documented as required**: `ticker`, `exchange_index`, `event_ticker`, `market_result` (`yes`, `no`
  or `scalar`), `yes_count_fp`, `no_count_fp`, `yes_total_cost_dollars`, `no_total_cost_dollars`, `revenue`,
  `settled_time`, `fee_cost`. A record without its result, its payout, its counts or its fee is not understood, and
  settles nothing.
* **The payout is `revenue_dollars`.** The changelog says it is on every settlement; `revenue` (whole cents, rounded
  down) and `value` are deprecated. Where `revenue` is given and is not the same payout in cents, the check of Stage B's
  proof names that and is `incomplete`.
* **`yes_total_cost_dollars`** is the "Total cost basis of all YES contracts in fixed-point dollars", and the other one is the same for
  NO. Whether the fees are in it is not said, so the check takes either figure, the fills' cost or that with their fees.
* **`yes_count_fp` and `no_count_fp`** are the contracts of each side "owned at the time of settlement". Whether
  opposing contracts have netted there is not said. The recovery accepts exactly the two shapes its fills can make,
  gross and netted, and nothing between. Whether every fill was in it when it was made is not said either: that a
  settlement leaves no room for a missing fill is this build's reading of "owned at the time of settlement".
* **`fee_cost`** is "the sum of trade fees paid on the settled position". A fill's own `fee_cost` may include its
  rounding fee, so the settlement's figure can be the smaller one: that is shown and blocks nothing in the pilot's own
  recovery, which asks only whether a fill is missing. Stage B's proof is stricter: there a fee, or a cost, that is not the
  fills' by less than $0.0001 for each fill, smaller or larger, leaves the check `incomplete` (it concludes nothing, and the
  pilot is refused), because why it differs is not known. For the pilot's recovery the figure can be the larger
  one only if the fills show their fees before that rounding and the settlement after it, and then by less than $0.0001
  for each fill of the market: that is shown and blocks nothing either. A figure larger by more means that a fill, or the
  fee of one, may be missing from the lists, and nothing is settled.
* **What a settlement adds.** A contract that lost pays nothing, as an order that never filled does. The payout alone
  cannot tell the two apart; the counts, and the record's being there at all, can.
* **Unverified until a first real settlement is read**: the counts' shape, whether a market whose contracts all netted
  is listed at all (if not, its P&L stays "not settled yet"), and how long after the close a record appears.

## What makes an order's outcome final (28 December 2026)

Every order here is immediate-or-cancel, so the exchange ends it as it takes it. What follows is how this build can KNOW
how it ended. The quotations are from the pages read on 24 and 28 December 2026; nothing has been seen on the exchange.

| Evidence | What the docs say | What it proves here |
|---|---|---|
| the order's own answer: 201 with `fill_count`, and `remaining_count` 0 | `fill_count`: "Number of contracts filled immediately upon placement." `remaining_count`: "For IOC orders, this reflects the final state after unfilled contracts are canceled." "The response of the write itself is the only immediate result" | **how the order ended.** Final once the lists show fills that add up to the same count (they carry the price and the fee). Stored before anything else is done with the order. An answer that leaves one of the two counts out, gives one of them twice and differently, or still has contracts remaining is not that answer: its counts are journaled, and nothing is concluded from them |
| Get Order, Get Orders | "updated asynchronously after the matching engine processes a write", "can briefly return `404 not_found` or its previous state". Not stated: how long, or any sign that a read has caught up | a whole fill, with its fills listed. Never, by themselves, that less than that was filled: "canceled, 0 filled" can be such a read |
| Get Fills | nothing about delay, order or caching; no `client_order_id` | the same |
| the position, the balance | nothing about delay | nothing by themselves. A position that the listed orders do not explain keeps an order open |
| the archive | records "are copied to the archive before they are removed from the live endpoints"; not stated: that a copy is final or complete | nothing more than the live lists |
| the market's settlement | the contracts of each side "owned at the time of settlement", the revenue, the fee | that the listed fills are all, when counts and payout are exactly theirs, the fee no larger than rounding explains, and the orders without an answer all on one side. It says nothing about a fee that no record shows yet. It is listed only where something was held: an account that held nothing shows no record, which is also what a missing record looks like, so it can never prove a zero by itself |
| 400, 401, 403, 404, 410, 429 as the order's answer | a rejection, whatever the code (the row "Refusal" above) | not filled, at once |
| 409 `market_inactive`, `trading_is_paused`, `exchange_is_paused` | the exchange did not take the order | not filled, once no list shows the order. A list that shows it after all is a contradiction. Any other 409 says nothing of the kind (one with this client id may exist already) |
| 408, any 5xx, a timeout, a dropped connection | it "does not tell you whether the exchange processed the request" | nothing |
| Kalshi, asked about that one order | | what its written answer says. The owner records it (`kt resolve-unknown`), and it stands where the lost answer would have stood |

**So one thing establishes a zero fill: the exchange's own count of zero**, in its direct answer or in writing. No list
does, at any time, and there is no documented wait after which one would. `finality.py` holds the rule; the engine,
`prodcheck recover` and `pilot recover` all use it. Reproduced before the change on `dd6af04`: a fill that no read
showed for ten minutes, and that was listed after a later restart, had been closed as a final zero with its reservation
released, by both recoveries, by `resolve-unknown` and by the engine's own closing read
(`tests/test_stage_b_recovery.py`, `tests/test_pilot_recovery.py`, `tests/test_fill_reconciliation.py`).

What it costs: an order whose answer is lost and that truly filled nothing can no longer be closed by reading. It stays
open, its money counted as spent, until Kalshi answers about it in writing. That is the owner's choice of 28 December 2026.

One more wait of the same kind: while a fill of an order shows no fee, the order is not final, unless the fee rule shows
that the fill owes none. Kalshi rounds each fill's fee up to the account's balance unit and gives back, within the order,
the whole units that this has added up to. So a very small fill can rightly show no fee, once the others' fees cover it.
One contract at $0.12, filled as 0.99 and 0.01, pays 0.0074 and nothing. Two things must hold (`finality.fee_missing`):

* the fees that the order's fills show make at least what the rule makes of all of them, before any rounding: its rate x
  contracts x price x (1 - price);
* the fill is very small: by the rule its own fee is less than $0.0001 for each fill of the order.

By the documented mechanics a direct member's complete order always meets both. With a fee still missing it does not, except
where that fee is no more than the rounding had added: less than $0.0001 for each fill, and for one contract at a whole-cent
price at most $0.0001 in all (`tests/test_finality.py`). Such a fee may still show later. What was booked then stands: a
change of that size is no contradiction. The rate is stored with the order's reservation. For an order of an older build it
is the lowest one that the expected fee on record can come from, so no complete order waits for a fee it does not owe.

**The wait for a missing fee ends when the fee shows, and only then.** No record that shows no fee stands in for it, the
market's settlement included: every one of them can be behind, as the lists are. So a fee that Kalshi really did not charge,
against its own published rule, would keep the order open for good. Nothing here records a statement about a fee, so that
would need a change to this program. A published rate of zero is no such case: the rule then makes nothing of the fill.

All of this holds for a direct member, whose balance moves in steps of $0.0001. A non-direct member's moves in whole cents. A
missing fee could hide in such a rounding, and a larger fill could rightly show none. So production takes no order for one:
every preview refuses it (`fees.FeeBook.rule_for_market`).

An order's own fee total (`taker_fees_dollars`, "Fees paid on filled taker contracts, in dollars", with
`maker_fees_dollars`) is held against its fills' `fee_cost`. Kalshi does not say which of its records show the fee before
its rounding and which after: one contract at $0.15 costs 0.008925 before, 0.0090 after. The two count as one fee when they
differ, either way, by less than $0.0001 (a direct member's unit) for each fill (`finality.fees_apart`). For about two weeks
an order can be in the live list and in the archive at once, and a fill as well: each copy's total is then held against the
fills in this way, never the two copies against each other, and a fill's own two figures count as one within the same
measure (the larger is charged). Where one copy agrees with the fills and the other does not, nothing is concluded. Beyond that, a
larger total waits as above, since one fill may not show its fee yet, and a smaller one is a contradiction. The market's
settlement ends neither, for the reason above. The budget is charged with the larger of the two figures as the order
closes. A total that shows the other rounding later changes nothing, so the charge can then be too low by less than $0.0001
for each fill; every reservation holds at least a cent more than its order can cost. The P&L uses the fees the fills show.
Later readings are held to the same measure: where a fill's fee, or all of the order's together, has changed by $0.0001 for
each fill or more, that is a contradiction. (Up to `98bd46e` any difference at all left a normal fill open for good. `4080921`
let the settlement end one, and with it could book a fee that was still missing as none. `3c2304d` still did so where the
settlement was behind as well. `30dc8e9` measured such a change fill by fill, and not all of them together.)

## Not verified

* **Fee schedule.** `kalshi.com/fee-schedule` returned a bot checkpoint, so the taker rate and
  any series-specific rate were not read. Secondary sources describe the standard taker fee as
  0.07 x contracts x P x (1 - P) and say some series carry non-standard multipliers; none
  confirms the KXBTC15M terms. No rate is built in: each traded series needs an owner-entered,
  owner-verified `[[fees]]` row, the multiplier must equal what the exchange reports for the
  series (for the BTC pilot: the event's override when one is shown, and the scheduled changes are read), and
  non-quadratic fee models are refused.
* Whether `fee_cost` on a fill is the net fee after rounding fee and rebate is not stated.
* Whether an order's fee total is exactly the sum of its fills' `fee_cost` is not stated. A difference that rounding
  explains is accepted (above). If the fills turn out to show the fee before rounding, the P&L stated here is too high, by
  less than $0.0001 for each fill.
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
