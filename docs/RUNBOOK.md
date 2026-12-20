# Operator runbook

Conventions: `CFG=config/local.toml` (git-ignored copy of `config/example.toml`).
Sections are ordered from harmless to dangerous. **Only section 6 can move real money.**

## 0. Always available: stop, disarm, look

```
kt --config $CFG stop        # creates state/STOP; every engine refuses new orders while it exists
kt --config $CFG disarm      # stop + revoke every outstanding (unused) authorization in every ledger
kt --config $CFG status      # read-only: stop switch, halts, unresolved intents, gates
kt --config $CFG resume --confirm REMOVE-STOP   # removes STOP only; arms nothing
```

`stop`/`disarm` do not need the writer lock, so they work while another process is running.
A halt is durable: it survives restarts and is cleared only by
`kt clear-halt --db <ledger> --by <name>`, which refuses while any intent is unresolved.

### UNKNOWN orders (never resent)

An `UNKNOWN` intent keeps its full reservation and halts the engine. First try plain reconciliation
(`kt demo reconcile`, `kt prodcheck status --order-id ...`): if the order turns up it resolves itself.
If you have established that the order never reached the exchange:

```
kt --config $CFG resolve-unknown --db state/<ledger>.db --intent <INTENT_ID> --by "<name>" \
   --evidence "<what you checked on the exchange, where, and when; at least 40 characters>"
kt --config $CFG clear-halt --db state/<ledger>.db --by "<name>"
```

`resolve-unknown` is refused unless the intent is at least 10 minutes old, the client order id is absent on
the exchange, every exchange fill on that market belongs to an order the ledger knows, the position matches
the ledger and nothing is resting there. It releases the reservation and journals your evidence. It does not
clear the halt and it can never send anything (no write permit is bound).

### Rotated or replaced credentials

A ledger is bound to environment + API key fingerprint + subaccount. A new key is refused until:

```
kt --config $CFG rebind --db state/<ledger>.db --env <demo|prod> --by "<name>" --confirm REBIND
```

Rebinding is refused while anything is unresolved and across environments, revokes every outstanding
authorization, and keeps all spent budget. The exchange-confirmed user id seen on earlier orders stays
pinned: if the new key belongs to a different exchange account, the engine halts.

### Fees: expected vs reserved (offline)

```
kt --config $CFG fees --ticker <TICKER> --count 1 --limit 0.40
```

Shows the applicable rule and three separate numbers: the expected fee, the worst-case bound and the
amount reserved. See `docs/RESERVATION_IMPACT.md`.

## 1. Offline verification (no network, no credentials)

```
make install
make verify
```

Or individually: `KT_OFFLINE=1 python -m pytest`, `kt replay --simulate-actual`, `kt demo scenarios`.
The replay report must end `STATUS: RECONCILED`. It always prints `BTC PARITY: NOT VERIFIED`
because the synthetic adapter is not Strategy A.

## 2. Import the strategy handoff (one command, later)

1. Put the archive at `incoming/strategy-a-v1.zip` and the research session's line in
   `incoming/EXPECTED_SHA256` (both git-ignored). The digest must come from the research
   session, not be computed from the file you received.
2. `kt --config $CFG import-model`
   (or `kt import-model --zip <path> --expected "<EXPECTED_SHA256 line>"`).

The importer compares the outer SHA-256 before opening the file, vets every entry
(paths, duplicates, links, types, size, expansion), extracts read-only into a new
`artifacts/strategy-a-<digest16>/`, then requires `MANIFEST.json` to cover and match
every file. Nothing from the archive is executed. Re-running on a clean `artifacts/`
is the reproducible install. The manifest parser accepts the common shapes and fails
closed on anything else; if it rejects the real manifest, fix the parser, do not bypass it.

3. Review: read `STRATEGY.md`, `RESEARCH_NOTES.md`, the `static_review` findings in the
   import record (imports of pickle/subprocess/network modules, eval/exec/open calls),
   `env/requirements-reference.txt` and `frozen/uv.lock`. Run reference code only in an
   isolated environment with no network and no credentials.
4. `kt --config $CFG approve-model --digest <outer_sha256> --reviewed-by <name>` pins version + digest.
5. Fill in `docs/MAPPING.md`, write the wrapper, run parity. BTC stays blocked until parity
   is verified for the pinned digest.

## 3. Demo (mock funds)

Simulated scenarios (no network): `kt demo scenarios`

Account and key setup: `docs/DEMO_SETUP.md`.
Real demo host, needs a demo-only key (`KALSHI_DEMO_KEY_ID`, `KALSHI_DEMO_PRIVATE_KEY_FILE`),
`make install-live`, a `[[fees]]` row for the ticker's series, and the wire-schema flag
(section 7):

```
kt --config $CFG demo order --ticker <UNRELATED-DEMO-TICKER> --side yes --count 1 --limit 0.10
kt --config $CFG demo reconcile
```

While the frozen test is sealed, crypto tickers are refused in demo.
Cases the demo host cannot produce on request (lost acknowledgement, partial fill,
restart mid-order) are covered by the simulated scenarios and are labeled SIMULATED.

## 4. BTC shadow (read-only, after release)

```
kt --config $CFG ack-release --by "<owner>" --statement "I confirm the official December 30 2026 read of the frozen test has occurred and the protected window is closed"
kt --config $CFG shadow check
```

`ack-release` is refused before 2026-12-30 and with any other wording. After it, `shadow check`
lists the remaining blockers (import, parity, each feed adapter). Warm-up starts from fresh
post-release data; a full rolling window on day one is not assumed. December 8-28 data never
enters this repo, before or after release.

## 5. Production preview (read-only on production)

Prerequisites, all owner actions: `[prodcheck] enabled = true` in the local config; a
production key with the least privilege Kalshi offers, exported as `KALSHI_PROD_KEY_ID` /
`KALSHI_PROD_PRIVATE_KEY_FILE` in that shell only; a `[[fees]]` row for the market's series
re-checked that day and marked `verified = true`; `membership_confirmed = true` under
`[fee_schedule]` once you have confirmed the account is a direct member; the wire-schema flag
(section 8).

```
kt --config $CFG prodcheck preview --ticker <UNRELATED-NON-CRYPTO-TICKER> --side <yes|no> --count <N> --limit <0.xx>
```

You choose the ticker, side, quantity and limit; there is no scan, default or suggestion.
The preview verifies the market is open and unrelated to crypto, that the account has no
position or resting order there, and prints the wire price, payout side, maximum purchase
cost, fee bound, possible loss, expiry (5 minutes), run id and the exact approval phrase.
Total cost including worst-case fees above $5.00 is refused.

## 6. REAL MONEY: one-shot manual confirmation

```
kt --config $CFG prodcheck execute --run-id <RUN_ID> --approve "APPROVE <RUN_ID> <HASH16>"
```

Sends at most one immediate-or-cancel order with exactly the previewed terms, then disarms.
It re-checks the market first and refuses if anything changed, the approval expired, the
account differs, or the phrase was already used. No repricing, no retry, no second order;
the check ledger accepts one order ever (archive `state/prodcheck.db` to run another check).

The result separates three things: `submitted`, `fill_confirmed`, `settlement_reconciled`.
A zero fill tested only submission and cancellation. If the status is `UNKNOWN`, do not
re-run execute; use the follow-up below.

## 7. After the order: read-only follow-up and reconciliation

```
kt --config $CFG prodcheck status --order-id <ORDER_ID>    # read-only; reports settlement when it happens
kt --config $CFG reconcile --db state/prodcheck.db         # ledger-only report
kt --config $CFG disarm
```

Connectivity-check results live in their own ledger and are excluded from strategy metrics.

## 8. Before any write to a real host: re-verify the wire schema

`kalshi_client.WIRE_SCHEMA_VERIFIED` is `False`, which blocks every demo and production
write. The client follows the docs as read on 2026-12-20 (`docs/KALSHI_API_NOTES.md`) but has
never talked to a Kalshi host. Before changing the flag, re-read the official pages and
compare field by field with `kalshi_client.order_body` and the response parsers:

* https://docs.kalshi.com/api-reference/orders/create-order-v2
* https://docs.kalshi.com/getting_started/fixed_point_migration
* https://docs.kalshi.com/getting_started/fee_rounding
* https://docs.kalshi.com/api-reference/portfolio/get-fills
* https://docs.kalshi.com/getting_started/demo_env
* https://kalshi.com/fee-schedule

Then exercise the demo host (section 3) before production. Record the date in `SCHEMA_CHECKED_ON`.

## 9. BTC micro-pilot (not runnable in this build)

`kt pilot gates` lists what is missing. Requirements: release acknowledgment, imported and
approved model, parity verified for the pinned digest, every feed adapter ready, a record
of healthy shadow operation, a passing safety-test run, a reconciled account, and a
separate owner arm bound to one future KXBTC15M market. Fixed limits: one contract per
qualifying second, $5 cumulative gross purchases including fees across both sides for the
market and $5 for the whole pilot, stop at the first cap, expiry, fault or close, no
auto-roll, no budget reset on restart. Multi-market runs are refused.

## Fault reference

| Symptom | Meaning | What to do |
|---|---|---|
| intent `UNKNOWN` | outcome of a send is ambiguous | never resend; `reconcile` read-only until the order is found; budget stays reserved |
| intent `ACKED`, halted | accepted but fills not yet consistent | wait, reconcile again |
| `external_activity_or_drift` | exchange position differs from ledger, or a foreign resting order | investigate manually; this engine never cancels anything |
| `cap` | reservation would exceed an immutable cap | expected end of a pilot; budgets never reset |
| `fee_schedule_missing` | no `[[fees]]` row for that series | add one after re-checking the schedule |
| `StorageLost` | ledger unavailable | process refuses all orders; restore storage, restart, reconcile |
| `SingleWriterError` | another process holds the ledger | only one writer per ledger |
