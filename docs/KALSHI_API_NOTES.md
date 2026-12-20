# Kalshi API facts this build relies on

Source: docs.kalshi.com, read on 2026-12-20 through a separate read-only helper session
(this build's own environment could not reach the docs host). Second-hand and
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
| 4.3 | retries on errors must back off and be bounded | writes are never retried; reads are one attempt each; a 429 halts |
| 5, 8 | Kalshi may limit, suspend or end API access at any time | a refused or rate-limited request halts the engine; it does not work around a limit |
| 6.4 | public statements about Kalshi or its API need Kalshi's prior written approval | relevant if you ever publish results |
