# Data sources for BTC shadow / pilot: accessibility and blockers

Status as of 2026-12-20. Compiled from web search and Kalshi's docs, **without connecting to any feed**.
Nothing here is confirmed by an actual connection, and the exact channel/field each model input uses is
defined in the private handoff, which is not imported. Treat every row as "to confirm".

| Input | Likely source | Access for a US individual | Open issues |
|---|---|---|---|
| Kalshi KXBTC15M book | Kalshi WebSocket, authenticated | Available with your Kalshi API key | Read scope only is enough. Demo-market prices are not representative, so shadow needs production read access after release. |
| Kalshi hourly BTC ladder | Kalshi WebSocket / REST, authenticated | Same | Same. Exact series ticker comes from the handoff. |
| BRTI (strike and settlement windows) | CF Benchmarks | **Licence required.** CF Benchmarks states use of its data needs a licence; API keys are issued on licence and historical values need a separate permission. No public individual price found. | Kalshi's docs list an authenticated `cfbenchmarks-value` WebSocket channel that carries CF Benchmarks values. Whether it carries BRTI at the cadence the model needs, and whether your Kalshi terms permit using it for trading decisions, must be confirmed. This is the most likely licensing blocker. |
| Coinbase signed spot trades | Coinbase Exchange `matches` channel, `wss://ws-feed.exchange.coinbase.com` | Public, no authentication required for `matches` | Docs say matches can be dropped and recommend the heartbeat channel to detect gaps. Aggressor side is on the message. |
| Kraken signed spot trades | Kraken public WebSocket trade channel | Believed public; **not verified against current docs** | Confirm aggressor-side field and sequence semantics. |
| Bitstamp signed spot trades | Bitstamp public WebSocket live trades | Believed public; **not verified against current docs** | Same. |
| Deribit options input | Deribit public market-data API | **Unconfirmed.** Third-party sources list the US as a restricted jurisdiction for Deribit accounts. Deribit's docs say public requests are rate-limited per IP and that it prefers authenticated requests even for public data. Whether public endpoints are served to US IP addresses was not established. | If US access to public data is blocked or disallowed by Deribit's terms, the exact options feature cannot be reproduced and the model stays unarmed. A licensed redistributor (e.g. a market-data vendor) is the alternative to investigate; that is a paid service and a change of input source that needs your decision and its own parity check. |
| Realized volatility / rolling history | Derived from the spot feeds | No entitlement of its own | Warm-up must be collected fresh after release. December 8-28 history is never backfilled into this repo. The window length (hence the minimum warm-up time before the first eligible decision) comes from the handoff. |

## What this means

* Two inputs can block the model outright: **BRTI licensing** and **Deribit access from the US**. Neither can be
  resolved by engineering. No substitute input will be wired in silently; each would be a model change.
* The spot venues look unproblematic but two of three are unverified.
* Historical warm-up cannot start before release, so the first eligible decision after release is delayed by
  the longest rolling window in the model.

## Engineering status

`feeds.py` contains the venue-independent machinery (reconnect/backoff, snapshot-then-live, sequence-gap
resync, signed-trade normalization, clock drift, cross-feed sync, warm-up tracking), tested on synthetic input.
Venue parsers and sockets are not written: every entry in `feeds.VENUES` is BLOCKED until the mapping in
`docs/MAPPING.md` exists, and no live BTC connection will be made before the owner's release acknowledgment.

Sources: cfbenchmarks.com/data/indices/BRTI, docs.cfbenchmarks.com, docs.kalshi.com/websockets/cfbenchmarks-value,
docs.cdp.coinbase.com/exchange/websocket-feed, docs.deribit.com/articles/rate-limits,
docs.deribit.com/articles/api-usage-policy.
