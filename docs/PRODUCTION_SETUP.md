# Production integration: stages A, B and C (owner decision 2026-12-20: no demo environment)

The Kalshi demo host is no longer part of the readiness path. Exchange integration is tested on
production in three stages, each gated on the one before. Offline tests, simulated lifecycle
scenarios and failure-injection tests are unchanged and still run in CI.

| Stage | Command | Touches money | Gate to start it |
|---|---|---|---|
| A. Read-only connectivity | `kt prod read-check --ticker T` | no; the client holds no write permit | `[production] read_enabled = true`, production key configured on the server |
| B. One real order, unrelated market, $5 ceiling incl. worst-case fees | `kt prodcheck preview`, then `kt prodcheck execute` | **yes, `execute` only** | `[prodcheck] enabled = true`, Stage A passed within 24 h for the same key and subaccount, verified fee rule for that market's series, membership confirmed, flat in that market, exact approval phrase |
| C. BTC micro-pilot | not runnable in this build | yes | release acknowledgment, imported and approved model, parity, shadow health, **a reconciled Stage B fill on record**, separate owner arm |

Nothing has been run against a Kalshi host. Stage A will be the first contact; Stage B will be the
first time the order request body meets the exchange.

## What replaces the demo round-trip as schema verification

1. `kalshi_client.validate_order_body` refuses any order body that is not exactly the documented
   Create Order V2 fields in their documented form (IOC, `taker_at_cross`, 4-decimal price, 2-decimal
   count; no `post_only`, no expiration).
2. The client's write gate is closed by default. It opens only when `prodcheck.execute` presents a
   passing Stage A record, at most 24 hours old, for the same environment, API key and subaccount.
   Stage A proves that signing works and that this account's live balance, market, event, series,
   position, order and fill responses parse with this build.
3. Stage B is then the live test of the request body, capped at $5. A schema rejection (HTTP 400)
   costs nothing; an ambiguous response halts and is never resent.

Before Stage B, re-read the order page once more
(https://docs.kalshi.com/api-reference/orders/create-order-v2) and compare with
`ORDER_BODY_SCHEMA`; update `SCHEMA_CHECKED_ON`.

## Stage A: what it checks

`kt --config config/local.toml prod read-check --ticker <UNRELATED-NON-CRYPTO-TICKER>`

* authentication and balance retrieval (balance is printed once, never stored or logged);
* account binding: environment + API key fingerprint + subaccount; the exchange-confirmed user id is
  pinned when the account has at least one order (Kalshi only exposes it on order objects, so on a
  brand-new account it is pinned at the Stage B order instead);
* API usage tier, if the limits endpoint reports it (path unverified; informational);
* the one market you named: status, series, category, tick ranges, the exchange's fee type and
  multiplier; it must be verifiably unrelated to crypto. No discovery scan, no other market;
* whether your configured fee rule for that series agrees with the exchange (informational here,
  mandatory in Stage B);
* position, resting orders and fills in that market;
* latency: five spaced GETs of that market, min / median / max.

Crypto-looking tickers are refused before any request is made. The result is stored in
`state/prodcheck.db` and excluded from strategy metrics.

## Stage B: the one real order

```
kt --config config/local.toml prodcheck preview --ticker <T> --side <yes|no> --count <N> --limit <0.xx>   # read-only
kt --config config/local.toml prodcheck execute --run-id <RUN_ID> --approve "<PHRASE FROM PREVIEW>"       # REAL MONEY
kt --config config/local.toml prodcheck status --order-id <ORDER_ID>                                      # read-only
```

Unchanged controls: you choose ticker, side, quantity and limit; one IOC, no retry, no repricing,
no second order on that ledger; approval is single-use, bound to the exact preview, account and a
5-minute expiry; the reservation covers cost at the limit plus the worst-case fee; everything is
disarmed after the attempt. Reported separately: submitted, fill confirmed, position reconciled,
settlement reconciled. A zero fill tests submission only and does not satisfy the Stage C gate.

If the machine that ran Stage B is gone, `prodcheck status --order-id` falls back to an
exchange-only read (order, fills, fees, settlement payout). Keep the order id from the receipt.

## Network allowlist

Owner decision 2026-12-20: production credentials live only on the persistent server
(`docs/HOSTING.md`). The Claude Code cloud environment gets **no** Kalshi trading host and no key.

| Purpose | Hosts | Where | When |
|---|---|---|---|
| Stage A and Stage B | `external-api.kalshi.com` and nothing else | the server | when you run them |
| Stage C | `external-api.kalshi.com`, `external-api-ws.kalshi.com`, `ws-feed.exchange.coinbase.com`, `api.exchange.coinbase.com`, `ws.kraken.com`, `ws.bitstamp.net` (`strategy_a.sources.STAGE_C_HOSTS`) | the server | **only after the release acknowledgment** |
| Blocked | `www.deribit.com` (rights unresolved), every kalshi-research resource, the demo host | | |
| Cloud sessions (code and docs) | package registries, `docs.kalshi.com`, `kalshi.com` | cloud environment | in place; unchanged |

The engine refuses any host outside its per-mode allowlist regardless of the machine's firewall.

## Is the Claude Code cloud session appropriate?

No, for anything that needs a key. A request signature needs the private key inside the sandbox; there
it would be a plain-text environment variable readable by every command, on a container whose disk
(ledger, budget, single-use approvals) disappears. It remains the right place for code, tests and
documentation. All three stages run on the server.

## Credentials (on the server only, from an iPad)

Never paste a key into chat, a commit, an issue, a config file in the repo or a cloud environment.
The exact steps, including creating the key in Safari and pasting it once into `/etc/kt/kalshi.key`
(mode 0600) through the Lightsail browser terminal, are steps 8–9 of `docs/HOSTING.md`.

* Stage A: a key with **read** scope only.
* Stage B and the pilot: a second key with read + write, created just before and deleted at Kalshi
  when the stage ends.
* A changed key is a different account binding: Stage A must be repeated, and a ledger with history
  needs `kt rebind`.
* `KALSHI_PROD_PRIVATE_KEY_PEM` still exists in the client for completeness; do not use it.

## Owner checklist: first production connection and first real-money test

All commands are typed by you in the server's terminal as user `kt`, after
`cd /opt/kalshi-trading && . /etc/kt/env && . .venv/bin/activate`.

**Server (once; costs about $13–27 a month)**
1. Follow `docs/HOSTING.md` steps 1–9. `make verify` must pass on the server.

**Connect (Stage A; read-only)**
2. Confirm the Kalshi account is an individual account opened directly with Kalshi, funded only with
   what you are willing to expose (suggested $10–20).
3. Pick one open, non-crypto market you would not mind holding and copy its ticker.
4. `cp config/example.toml /etc/kt/local.toml`, then in it (`nano /etc/kt/local.toml`) set
   `state_dir = "/var/lib/kt/state"`, `artifacts_dir = "/var/lib/kt/artifacts"` and
   `[production] read_enabled = true`.
5. `kt --config /etc/kt/local.toml prod read-check --ticker <T>`
   Check the balance and market are yours. Paste the output into a session if you want it reviewed;
   it contains no key.

**Trade once (Stage B)**
6. Read that market's series on https://kalshi.com/fee-schedule. Add a `[[fees]]` row for it in
   `/etc/kt/local.toml` with `verified = true` and `membership_confirmed = true`, and set
   `[prodcheck] enabled = true`. (A session can write the exact lines for you from the rate and
   multiplier; Stage A's output shows what the exchange reports.)
7. Replace the key with a read + write key (`/etc/kt/kalshi.key` and the Key ID in `/etc/kt/env`),
   then repeat step 5.
8. `kt --config /etc/kt/local.toml prodcheck preview --ticker <T> --side <yes|no> --count <N> --limit <0.xx>`
   Read-only. Shows terms, wire price, maximum cost, fee bound and possible loss, all under $5.
9. **Moves money.** If you agree with the preview, within 5 minutes:
   `kt --config /etc/kt/local.toml prodcheck execute --run-id <RUN_ID> --approve "<PHRASE FROM PREVIEW>"`
10. Save the order id. Compare fill, fee and position with the Kalshi app.
11. Delete the write key at Kalshi; put the read-only key back.
12. After the market settles: `kt --config /etc/kt/local.toml prodcheck status --order-id <ORDER_ID>`

Stop at any time: `touch /var/lib/kt/state/STOP`.
