# kalshi-trading

A small, inspectable execution engine for Kalshi event contracts, built to run
**Strategy A** (the frozen three-source KXBTC15M rule) once it is permitted,
imported and verified. Standard-library Python, one process, one SQLite ledger.

**Current state: everything real is off.** The Strategy A handoff is imported,
verified and reproduced offline (`kt parity`: every per-second value, decision and
simulated fill of the handoff's synthetic scenario, and its behaviour across holes
in the record). The owner approved that digest on 2026-12-20 for **infrastructure
development, offline replay and paper trading only**: not for real money, and not
as a release of the protected window. BTC modes are sealed until the owner gives a
permission for each (`kt permit`, five of them, each closed by default), the options
input is blocked on data rights, and no order can reach a real host. Nothing has contacted Kalshi or any BTC feed.

## Quick start (offline)

```
make install      # clean venv, hash-locked
make verify       # tests + offline end-to-end replay + simulated demo scenarios + both rehearsals (stand-in strategy)
```

With the private handoff present (never in git):

```
kt import-model --zip incoming/strategy-a-v1.zip --expected "<EXPECTED_SHA256 line>"
make install-strategy     # separate hash-locked venv for the frozen research code
kt model-summary          # what the owner reviews before `kt approve-model`
kt parity                 # reference parity (about 5 minutes); writes artifacts/PARITY_REPORT-*.json
kt pilot rehearse         # the whole pilot path, Strategy A to the order engine, on the MOCK exchange
kt shadow rehearse        # the read-only run over a series, market after market, on the handoff's scenario
kt backfill demo          # DEVELOPMENT ONLY: the spot-history mode on a made-up venue, and the frozen clock on its record
```

A package of documents from research (an operational handoff) is not a model and has its own commands, for
reading only: `kt import-handoff --zip <path> --expected "<EXPECTED_SHA256 line>"` writes its documents with
every numeral masked; after they are read, `kt handoff-open` opens one file at a time with its numbers, except
where a block names December 2026 or the protected period (`docs/OPS_HANDOFF.md`).

`kt pilot rehearse --stand-in` and `kt shadow rehearse --stand-in` run the same paths with a scripted
stand-in when the handoff is not there (CI does); it is not Strategy A. The frozen research code is
only ever started without a network: where that cannot be arranged the command refuses.

Without make: `pip install --require-hashes -r requirements/dev.lock && pip install --no-deps -e . && KT_OFFLINE=1 python -m pytest && kt replay`.

## The five modes

| Mode | Talks to | Can write orders to | Status in this build |
|---|---|---|---|
| `replay` (default) | nothing | in-process mock only | working, synthetic fixtures |
| `demo` | Kalshi demo host | demo host (mock funds) | simulated scenarios only; the real demo host is not used (owner decision 2026-12-20) |
| `prod read-check` (Stage A) | Kalshi production, read-only, per key (`--key data` or `--key execution`) | nothing (no write permit exists) | implemented, tested on a fake transport only, **disabled** |
| `prodcheck` (Stage B) | Kalshi production, one unrelated market | one IOC, $5 hard ceiling, owner-approved, only on the execution key (exactly read + write::trade, docs/EXECUTION_KEY.md) with its passing Stage A | implemented, tested on the mock only, **disabled** |
| `shadow` | BTC feeds, read-only | nothing: its own authorization (`kt shadow preview` / `arm`) cannot send an order | the run from market to market (`kt shadow run`) and its two phases are built and tested on made-up input and fake connections only; sealed until its permission is given. Observe phase (inputs only, model unarmed): can be armed under it. Paper phase: blocked, the options input has no permitted source |
| `pilot` | production KXBTC15M | one market, $5 total | whole path rehearsed on the mock (`kt pilot rehearse`), with restarts, feed faults, partial fills, stale signals and exchange errors injected. The live run (`kt pilot preview` / `run`: one listed, not-yet-open market through the shadow run's sources, armed for that market only) is built and tested on fake transports and the mock exchange only, **disabled** in configuration, and blocked by its gates |

Mode permissions are enforced in code (`engine.MODE_ENVS`, `WritePermit`), not by flags.
An environment variable can only switch things *off* (`KT_OFFLINE=1`).

## Layout

```
src/kalshi_trading/
  money.py          Decimal prices, tick tables, YES-perspective conversion
  fees.py           conservative fee ceilings (actual fees come from fills)
  ledger.py         SQLite ledger: intents, reservations, fills, authorizations, halt
  engine.py         precheck -> journal+reserve -> send once -> reconcile
  exchange.py       interface types + deterministic MockExchange (SIMULATED)
  kalshi_client.py  signed REST client, host allowlist, one write path, no retries
  reconcile.py      read-only reconciliation report
  measure.py        three-ledger comparison (frozen sim / simulated pilot / actual)
  guards.py         protected window, data grants, the old release acknowledgment (closed), unrelated-market checks
  permissions.py    the owner's five separate permissions for BTC activity, each closed until given
  importer.py       digest-first, safe extraction, manifest check, static review; and the reading-only
                    import of an operational handoff (documents: never run, never a model)
  strategy.py       strategy interface + SYNTHETIC test adapter (not Strategy A)
  health.py         feed freshness / sequence / warm-up monitor
  feeds.py          venue-independent feed machinery (reconnect, gap resync, drift, sync)
  live_loop.py      per-second event loop shared by shadow and pilot
  finality.py       the one rule for when an order's outcome is final (docs/RUNBOOK.md, "An order
                    whose outcome is not proven")
  resolution.py     Kalshi's own written statement about one order, put on record by the owner;
                    it settles nothing by itself
  sizing.py         sizing interface; only one fixed contract is allowed live
  strategy_a/       Strategy A: isolated worker running the frozen code, live chain wrapper,
                    hole handling, parity, source adapters, socket client, the connection
                    runner (one timeline, second-by-second hand-over, bounded reconnection),
                    the market roll and subscriptions, the durable spot-minute record;
                    see docs/MAPPING.md
  modes/            replay, demo, prodread (Stage A), prodcheck (Stage B), shadow (the
                    authorization), series (the read-only run over a series), shadow_run (the
                    process that holds it), series_rehearsal, pilot gates, pilot_core, pilot_run
                    (the pilot path and its rehearsal), pilot_live (the pilot's live run: one
                    approved market through the same sources; DISABLED, never run against a host), standin,
                    backfill (the spot-history mode), warmup (the proposed Coinbase warm-up exception:
                    NOT ADOPTED, refused; see docs/WARMUP_EXCEPTION.md)
  safety.py         the offline safety tests for the code on disk, recorded for the pilot's gate
deploy/             server set-up: bootstrap.sh (idempotent), systemd units (engine, strategy
                    sandbox, the read-only shadow run), operator commands, configuration
                    template with everything off
fixtures/synthetic/ generated numbers only; no market data
docs/RUNBOOK.md            operator procedures and copy-ready commands
docs/MAPPING.md            every input, formula, threshold, replacement and parity result
docs/KALSHI_API_NOTES.md   API facts relied on, and what is unverified
docs/DATA_SOURCES.md       BTC input rights (BRTI, Deribit), alternatives, warm-up
docs/KALSHI_SUPPORT_QUESTION.md   draft question to Kalshi about the index channel (not sent)
docs/DATA_RIGHTS_INQUIRIES.md      draft inquiries to Kalshi, Coinbase, Kraken, Bitstamp and Deribit (not sent)
docs/OPTIONS_ADAPTER_SPEC.md      the options input: what a compliant adapter and source must be (blocked until then)
docs/OPS_HANDOFF.md        the supplemental operational handoff: how it is opened, and what it is compared against
docs/PRODUCTION_SETUP.md   production stages A/B/C, allowlist, what each stage checks
docs/HOSTING.md            persistent US VM: recommendation, cost, architecture, security
docs/SERVER_SETUP.md       the server, step by step from an iPad (owner steps, copy and paste)
docs/DEMO_SETUP.md         reference only; demo is not a prerequisite
docs/RESERVATION_IMPACT.md what the fee reservation costs (generated)
```

## Isolation rules this repo enforces

* No import of, checkout of, or shared resource with `kalshi-research`. The only
  input from research is the private handoff archive, verified by a digest that
  arrives separately.
* Data stamped inside the frozen test window (2026-12-08..28, padded a day each
  side) and tickers dated inside it are rejected permanently (`guards.py`).
* BTC shadow/pilot need an explicit owner acknowledgment that the December 30
  read happened. The date is necessary, never sufficient.
* The production check refuses anything crypto-looking before making a request
  about it, and its module cannot import strategy or research code.
* Pilot and connectivity-check results are operational facts. They never feed a
  registered test, and the pilot interval is recorded as exposed.

See `docs/RUNBOOK.md` for procedures.
