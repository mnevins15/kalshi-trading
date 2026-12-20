# Network permissions, hosting and cost (proposal; nothing here is deployed)

## Network allowlists

One environment per purpose, so demo credentials and production credentials never share a network policy.
Hostnames marked * are from Kalshi's docs as read on 2026-12-20; others are to confirm before use.

| Environment | Purpose | Hosts | Status |
|---|---|---|---|
| `kalshi-trading` (exists) | build, tests, docs | package registries; `docs.kalshi.com`, `kalshi.com` | in place; no trading host reachable |
| demo integration (proposed) | Kalshi demo, mock funds | `external-api.demo.kalshi.co`* (REST). Later, if WebSockets are used: `external-api-ws.demo.kalshi.co`*, `user-ws.demo.kalshi.co`* | needs your approval when demo credentials exist |
| production check (future) | one manual order on an unrelated market | `external-api.kalshi.com`* only | do not create yet |
| BTC shadow / pilot (future, after release only) | read-only feeds, then the pilot | `external-api.kalshi.com`*, `external-api-ws.kalshi.com`*, `user-ws.kalshi.com`*, `ws-feed.exchange.coinbase.com`, Kraken and Bitstamp public WebSocket hosts, Deribit API host, CF Benchmarks host if licensed | must not exist before the release acknowledgment |

Rules: no wildcards; no host shared with the `kalshi-research` or `kalshi-and-coinbase-feeds` environments'
purposes; no storage bucket, recorder or log sink from research; CI has no trading host and no secrets.
I did not add any trading host to any environment.

## Hosting architecture (proposed)

* **One small Linux VM, one process, one SQLite file.** The engine is single-writer by design; a second
  instance is refused by the ledger lock. No queue, no database server, no container orchestration.
* **Region:** a US region with low latency to Kalshi's API. Measure from candidate regions with read-only
  calls before choosing; do not assume.
* **State:** the ledger on a persistent disk, with periodic snapshots copied to private object storage in a
  bucket used by nothing else. Loss of the disk halts trading (by design) until the ledger is restored.
* **Secrets:** API private key on the VM only, mode 600, outside the repo; read key and trade key separate
  if Kalshi scopes allow. Nothing in CI.
* **Process control:** a systemd unit that never auto-restarts into an armed state. Arming is always a
  manual, single-use authorization; after any restart the engine starts disarmed and reconciles read-only.
* **Monitoring:** `kt status` and the reconciliation report on a timer, pushing to one alert channel; clock
  sync via chrony, since request signatures must be within 30 seconds and drift is monitored.
* **Separation:** its own cloud project/account, network and credentials. Nothing shared with research.

## Estimated monthly cost (rough; not quotes)

| Item | Estimate | Notes |
|---|---|---|
| VM (2 vCPU, 2-4 GB) | $10-40 | a shadow-only box can be at the low end |
| Disk + snapshots + object storage | $1-5 | ledgers are small |
| Egress / monitoring | $0-10 | |
| Kalshi API | $0 at the basic tier | trading fees are separate |
| Coinbase / Kraken / Bitstamp public data | $0 | if the public channels are what the model needs |
| Deribit data | $0 if public access is permitted from the US; otherwise a vendor subscription, price unknown | see `DATA_SOURCES.md` |
| **BRTI licence** | **unknown; needs a quote** | potentially the largest line item by far |
| **Infrastructure subtotal** | **about $10-55 / month** | excluding any data licence |

Nothing has been provisioned and no paid resource was created.
