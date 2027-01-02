# Production integration: stages A, B and C (owner decision 2026-12-20: no demo environment)

The Kalshi demo host is no longer part of the readiness path. Exchange integration is tested on
production in three stages, each gated on the one before. Offline tests, simulated lifecycle
scenarios and failure-injection tests are unchanged and still run in CI.

| Stage | Command | Touches money | Gate to start it |
|---|---|---|---|
| A. Read-only connectivity | `kt prod read-check --ticker T` | no; the client holds no write permit | `[production] read_enabled = true`, production key configured on the server |
| B. One real order, unrelated market, $5 ceiling incl. worst-case fees | `kt prodcheck on`, `kt prodcheck preview`, then `kt prodcheck execute` | **yes, `execute` only** | `[prodcheck] enabled = true` and then `kt prodcheck on` with STOP set (any later edit of the file voids every approval), Stage A passed within 24 h for the same key and subaccount, verified fee rule for that market's series, membership confirmed, flat in that market, the exact approval phrase typed at execute's prompt (echo off) |
| C. BTC micro-pilot | built and rehearsed on the mock exchange (`kt pilot rehearse`); `kt pilot preview` / `kt pilot run` exist, are disabled in configuration (`pilot.enabled`), have never met a host, and their gates cannot be met today (docs/RUNBOOK.md section 9) | yes | the owner's permissions for `paper` and `pilot`, imported model **approved for real money** (the approval on file covers development, replay and paper trading only), parity, shadow health, **a reconciled Stage B fill on record**, separate owner arm |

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
* latency: five spaced GETs of that market, min / median / max. This times the engine's own requests so
  that its own safety limits can be set. Kalshi's Developer Agreement (v1.1, section 3.5) forbids using the
  API "for purposes of monitoring the availability, performance, or functionality of any of Kalshi's
  services or for any other benchmarking or competitive purposes"; I read five requests about your own
  market as operating your own trading, not as that. `KALSHI_SUPPORT_QUESTION.md` (question 7) asks Kalshi
  to confirm, if you want it in writing.

Crypto-looking tickers are refused before any request is made. The result is stored in
`state/prodcheck.db` and excluded from strategy metrics.

## Stage B: the one real order

```
kt --config config/local.toml prodcheck on                                                                # files only, STOP set
kt --config config/local.toml prodcheck preview --ticker <T> --side <yes|no> --count <N> --limit <0.xx>   # read-only
kt --config config/local.toml prodcheck execute                                                           # REAL MONEY: asks for the phrase
kt --config config/local.toml prodcheck status --order-id <ORDER_ID>                                      # read-only
kt --config config/local.toml prodcheck recheck                                                           # read-only; on the day the market settles
```

Unchanged controls: you choose ticker, side, quantity and limit; one IOC, no retry, no repricing,
no second order on that ledger; approval is single-use, bound to the exact preview, account and a
5-minute expiry; the reservation covers cost at the limit plus the worst-case fee; everything is
disarmed after the attempt. Reported separately: submitted, fill confirmed, position reconciled,
settlement reconciled. A zero fill tests submission only and does not satisfy the Stage C gate. What is not proven is
`null`, never a zero, and `execute` then ends with exit 3 (`RUNBOOK.md`, "An order whose outcome is not proven").

If the machine that ran Stage B is gone, `prodcheck status --order-id` falls back to an
exchange-only read (order, fills, fees, settlement payout), whose lists can be behind: it states an
outcome only where they prove it. Keep the order id from the receipt.

## Network allowlist

Owner decision 2026-12-20: production credentials live only on the persistent server
(`docs/HOSTING.md`). The Claude Code cloud environment gets **no** Kalshi trading host and no key.

| Purpose | Hosts | Where | When |
|---|---|---|---|
| Stage A and Stage B | `external-api-read.kalshi.com` (every read: Kalshi's read host since 24 December 2026) and `external-api.kalshi.com` (the one order of Stage B; Stage A sends nothing there), and nothing else | the server | when you run them |
| The read-only shadow run (`kt shadow run`) and Stage C | `external-api-read.kalshi.com`, `external-api.kalshi.com` (Stage C's orders alone; a shadow run sends nothing there), `external-api-ws.kalshi.com`, `ws-feed.exchange.coinbase.com`, `api.exchange.coinbase.com`, `ws.kraken.com`, `ws.bitstamp.net` (`strategy_a.sources.STAGE_C_HOSTS`) | the server | **only under the owner's permission for the activity** (`RUNBOOK.md` section 4); every one of these connections refuses on its own until it is in force |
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
On the server the key is installed with one command, `sudo kt-set-key`: it asks for the Key ID and the
private key, shows nothing you paste, checks that it is a private key, stores it as
`/etc/kt/kalshi.key` (mode 0600, owner `kt`) and prints only its public fingerprint.
`sudo kt-set-key --remove` takes it away again. The steps are in `docs/SERVER_SETUP.md` (step 7).

* The data key: **read** scope only, checked against Kalshi's own key list at every Stage A
  (`kt prod read-check --key data`). It stays installed.
* The execution key, for Stage B: **exactly** read + write::trade and locked to subaccount 0, made on the server
  with `sudo kt-exec-key register`. The data key reads Kalshi's key list for both keys; the execution key signs
  only its own balance read and the one order. Checked at its own Stage A (`--key execution`), again at the preview
  and again just before the order, and deleted at Kalshi when the stage ends (docs/EXECUTION_KEY.md). The services
  cannot read it.
* A changed key is a different account binding: Stage A must be repeated, and a ledger with history
  needs `kt rebind`.
* `KALSHI_PROD_PRIVATE_KEY_PEM` still exists in the client for completeness; do not use it.

## Owner checklist: first production connection and first real-money test

The exact commands, ready to paste into the server's browser terminal from an iPad, are in
`docs/SERVER_SETUP.md`. In order:

**Server (once; costs about $13–27 a month): steps 1–5 there**
1. Create the AWS account and the Lightsail instance; open its browser terminal.
2. Make the server's deploy key, add it on GitHub **without** write access, fetch the code and run
   `deploy/bootstrap.sh`. It ends with `kt-server-check`; every line must be PASS (or the SKIP and
   WARN lines the guide lists), and the STOP switch is set.

**Connect (Stage A; read-only): step 7 there**
3. Confirm the Kalshi account is an individual account opened directly with Kalshi, funded only with
   what you are willing to expose (suggested $10–20).
4. Pick one open, non-crypto market you would not mind holding and copy its ticker.
5. Create a **read-only** API key at Kalshi and install it with `sudo kt-set-key`.
6. Switch `read_enabled` on (one pasted line) and run `kt prod read-check --ticker <T>`.
   Check the balance and market are yours. Paste the output into a session if you want it reviewed;
   it contains no key.

**Trade once (Stage B): step 8 there**
7. Read that market's series on https://kalshi.com/fee-schedule. Paste the `[[fees]]` block with the
   series, rate, multiplier and today's date filled in; it also confirms your membership type and
   switches the order stage on. A row whose date was left as the placeholder is refused.
8. Make the execution key (exactly read + write::trade, locked to subaccount 0) with
   `sudo kt-exec-key register` (docs/EXECUTION_KEY.md; the website route only if its form offers exactly those
   scopes and the lock). The read-only key stays installed. Do whatever the command's last lines say is left on
   the website. Then run the key's own read check: `kt prod read-check --key execution --ticker <T>`.
9. `kt prodcheck on` (STOP still set; it sends nothing), then
   `kt prodcheck preview --ticker <T> --side <yes|no> --count <N> --limit <0.xx>`
   Read-only. Shows terms, wire price, maximum cost, fee bound and possible loss, all under $5. Edit nothing in
   `/etc/kt/local.toml` after `prodcheck on`: an edit switches Stage B off and voids the approval.
10. Remove the STOP switch (`kt resume --confirm REMOVE-STOP`), then, **which moves money**, if you agree
    with the preview and within 5 minutes:
    `kt prodcheck execute` (it takes no argument: it shows the armed approval's terms and asks for the phrase the
    preview showed on your terminal, which is not shown as you type; Ctrl-C uses nothing)
11. Save the order id. Compare fill, fee and position with the Kalshi app.
12. `kt stop`, `kt prodcheck off`, switch the order stage off again in the file, and delete the execution key at Kalshi and on the server
    (`sudo kt-exec-key revoke`). Keep this same read-only key until the BTC pilot is over: once the execution key is deleted,
    Stage B's proof can be checked with this read-only key and with no other.
13. **On the day the market settles**: `kt prodcheck recheck`. It only reads Kalshi, and it is what keeps the settlement: its
    `settlement` line must say `kept`, and the last line `VALID`. If not, run it again the same day. Kalshi has no archive of
    settlements, and without it Stage B's proof cannot be checked later. `kt prodcheck status --order-id <ORDER_ID>` shows it
    too, and keeps nothing.
    If it says `INVALID`, run `kt prodcheck review-proof` the same day. An invalidated proof can be reinstated only while Kalshi
    lists the settlement, and Kalshi does not say for how long. If the review shows no phrase that day, run both again the next.

Stop at any time: `sudo kt-emergency-stop` (or `kt stop` for the switch alone).
