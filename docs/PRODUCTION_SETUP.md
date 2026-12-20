# Production integration: stages A, B and C (owner decision 2026-12-20: no demo environment)

The Kalshi demo host is no longer part of the readiness path. Exchange integration is tested on
production in three stages, each gated on the one before. Offline tests, simulated lifecycle
scenarios and failure-injection tests are unchanged and still run in CI.

| Stage | Command | Touches money | Gate to start it |
|---|---|---|---|
| A. Read-only connectivity | `kt prod read-check --ticker T` | no; the client holds no write permit | `[production] read_enabled = true`, production key configured |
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

| Purpose | Hosts | When |
|---|---|---|
| Stage A and Stage B | `external-api.kalshi.com` (REST) and nothing else | add now, by you, in the `kalshi-trading` environment |
| Docs lookups (already present) | `docs.kalshi.com`, `kalshi.com` | in place |
| Installing the signing library | package registries (already on) | in place |
| Stage C, after the release acknowledgment only | `external-api-ws.kalshi.com`, `user-ws.kalshi.com`, and the BTC data hosts in `docs/HOSTING.md` | **not before release** |

No wildcard, no demo host, no BTC data host. `api.elections.kalshi.com` is a documented alias of the
same API and is not needed.

## Is the Claude Code cloud session appropriate?

| Concern | Finding |
|---|---|
| Network | Works once `external-api.kalshi.com` is allowed. Traffic goes through the platform's TLS-terminating proxy, which can see requests and responses (not the private key). Kalshi may reject the container's IP region; untested. |
| Key storage | The platform's "network secrets" only inject fixed headers; Kalshi needs a fresh signature per request, so the private key must be inside the sandbox. The only place for that is an environment variable, which is stored as plain text and readable by any command in a session on that environment, including the assistant. |
| Durability | Containers are ephemeral. `state/` (ledger, budget, single-use approvals) is lost when one is reclaimed. |
| Isolation | The `kalshi-trading` environment is personal and separate from `kalshi-research` and `kalshi-and-coinbase-feeds`. |

Conclusion:

* **Stage A: appropriate**, with a key that has read scope only and is deleted afterwards.
* **Stage B: acceptable only with compensating limits**: a trade-capable key sits in plain text for
  the duration, so the real bound on loss is the cash in the Kalshi account. Fund it with a small
  amount (for example $10 to $20), delete the key at Kalshi right after the order, and keep the
  order id. A lost container does not lose money or the position; it loses the local ledger, and
  the follow-up becomes exchange-only.
* **Stage C: not appropriate.** The pilot's budget caps and no-resend guarantees depend on a ledger
  that survives restarts, and it must run continuously. It needs the persistent host in
  `docs/HOSTING.md`.

## Credentials from an iPad

Never paste a key into chat, a commit, an issue or a config file in the repo.

1. In Safari, sign in to kalshi.com, open account settings, API keys, and create a key.
   Let Kalshi generate the pair. If scopes are offered: **read only** for Stage A; for Stage B a
   second key with read + trade, and nothing else. Give each a name you will recognise.
2. Kalshi shows the private key once. Save it to the Files app (On My iPad, not a shared folder)
   or a password manager. Note the Key ID.
3. In the Claude app, open the environment menu, choose `kalshi-trading`, Edit:
   * allowed hosts: add `external-api.kalshi.com`;
   * environment variables: `KALSHI_PROD_KEY_ID` = the Key ID, and
     `KALSHI_PROD_PRIVATE_KEY_PEM` = the whole private key text including the BEGIN and END lines.
     If the field flattens line breaks, that is fine; the client rebuilds them. Wrap the value in
     double quotes if the field uses `NAME=value` lines.
4. Start a **new** session on the `kalshi-trading` environment with this repository. Variables are
   only set when a session starts.
5. When a stage is finished, delete that key at Kalshi and remove both variables. A changed key is
   a different account binding: Stage A must be repeated, and a ledger with history needs
   `kt rebind`.

On a host you control (Stage C), use `KALSHI_PROD_PRIVATE_KEY_FILE` pointing at a mode-600 file
outside the repo instead of the PEM variable.

## Owner checklist: first production connection and first real-money test

**Connect (Stage A)**
1. Confirm the Kalshi account is an individual account opened directly with Kalshi, and fund it
   with only what you are willing to expose (suggested $10 to $20).
2. Create a read-only API key; save the private key and Key ID (steps above).
3. Edit the `kalshi-trading` environment: add host `external-api.kalshi.com` and the two variables.
4. Pick one open, non-crypto market you would not mind holding (weather, for example) and copy its
   ticker from the market page URL.
5. Start a new session on `kalshi-trading` and say: "Run Stage A on ticker <T>." The session
   installs with `make install-live`, writes `config/local.toml` with
   `[production] read_enabled = true`, and runs `kt prod read-check`. Check that the balance and
   market shown are yours and correct.

**Trade once (Stage B)**
6. Read that market's series on https://kalshi.com/fee-schedule and tell the session the taker
   rate and multiplier, and that your membership is direct. The session adds a `[[fees]]` row with
   `verified = true` and `membership_confirmed = true`; Stage A's output shows what the exchange
   itself reports for comparison.
7. Replace the key with a read + trade key (new Key ID and PEM in the environment), start a new
   session, and run Stage A again.
8. Tell the session your ticker, side, whole-contract quantity and limit price. It runs
   `prodcheck preview` (read-only) and shows the terms, wire price, maximum cost, fee bound and
   possible loss, all under $5.
9. If you agree, reply with the exact approval phrase from the preview. That reply is the
   approval for that one order; the phrase expires in 5 minutes and works once.
10. Save the order id from the receipt. Check the fill, fee and position against the Kalshi app.
11. Delete the trade key at Kalshi and remove the variables.
12. After the market settles, in any session with a read-only key:
    `kt prodcheck status --order-id <ORDER_ID>`.
