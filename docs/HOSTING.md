# Persistent host for production execution (recommendation; nothing is provisioned)

Decisions already made by the owner: a dedicated, persistent, US-based VM; production API credentials are
configured **on that server only**, never in a Claude Code cloud environment. Stage A, Stage B and Stage C all
run there. The cloud session keeps doing what it does now: code, tests, docs, with no trading host reachable.

Prices and vendor facts below are from public pages and search results read on 2026-12-20. Two official AWS
pages disagree on the price of the recommended plan, so confirm in the console before buying. Nothing was
purchased and no account was created.

## Recommendation

**AWS Lightsail, region us-east-2 (Ohio), Linux (Ubuntu 24.04 LTS), the 2 vCPU / 2 GB / 60 GB plan, with a
static IP and daily automatic snapshots, in an AWS account used for nothing else.**

| Why | Detail |
|---|---|
| Flat price, one screen | no VPC, IAM or storage design is needed to get a hardened single machine |
| Works from an iPad | the Lightsail console has a browser SSH terminal; no SSH app or key file on the iPad is required |
| Region | Kalshi's API is reported (unofficially) to sit behind CloudFront with an origin in AWS us-east-2. Stage A measures the real latency from the machine; do not treat the region as settled until then |
| Size | the engine is one process and one SQLite file; the strategy process needs numpy and pandas and about 0.5 GB. 2 GB leaves headroom; 1 GB is too tight |

### Monthly cost

| Item | Estimate | Note |
|---|---|---|
| Lightsail 2 vCPU / 2 GB / 60 GB, public IPv4 | **$12 or $24** | AWS's bundle documentation lists $12; AWS's pricing page lists $24. Check the console |
| Static IP | $0 while attached | |
| Automatic daily snapshots | about $1–3 | billed per GB stored |
| Data transfer | $0 | 3 TB included; the feeds use a small fraction |
| **Infrastructure total** | **about $13–27 a month** | |
| Kalshi API, Coinbase / Kraken / Bitstamp public data | $0 | trading fees are separate |
| Options input | unknown | blocked on rights; a licensed vendor would be several hundred dollars a month (`DATA_SOURCES.md`) |
| BRTI licence | $0 if Kalshi's own index channel is permitted for your own trading; otherwise quote-only | see `DATA_SOURCES.md` |

Alternatives considered: EC2 t4g.small with an encrypted volume (about $18–21, more control, more setup);
DigitalOcean / Linode / Vultr (about $6–24, fine, but no reported proximity to Kalshi). Not recommended:
Hetzner US (prices rose sharply in 2026) and Fly.io (not a fit for one stateful process).

## Architecture

```
iPad ── browser SSH / SSH app ──▶  Lightsail VM (Ohio), user `kt`, no inbound ports except SSH
                                   ├─ /opt/kalshi-trading        git checkout of this repo (deploy key, read-only)
                                   ├─ /opt/kalshi-trading/.venv  engine (hash-locked; cryptography for signing)
                                   ├─ /opt/kalshi-trading/.venv-strategy   numpy/pandas for the frozen model (no credentials, no network)
                                   ├─ /var/lib/kt/state/         ledgers (SQLite, single writer), STOP file
                                   ├─ /var/lib/kt/artifacts/     the verified private handoff and its records
                                   └─ /etc/kt/                   kalshi.key (0600, owner kt), local.toml
outbound only:  external-api.kalshi.com                          Stage A, Stage B
after release:  + external-api-ws.kalshi.com, ws-feed.exchange.coinbase.com, ws.kraken.com, ws.bitstamp.net, api.exchange.coinbase.com
never:          anything of kalshi-research; www.deribit.com unless the rights question is settled
```

* **One process, one writer.** A second instance is refused by the ledger lock. No queue, no database server.
* **Starts disarmed.** A systemd unit may run read-only reconciliation and, after release, shadow. It never
  starts armed. Arming is a manual single-use authorization typed by the owner; a restart disarms.
* **The strategy process** has an empty environment and (where `unshare -n` works) no network. The API key is
  never visible to it.
* **Durability.** Ledgers live on the instance disk, snapshotted daily. Losing the disk halts trading by design
  until the ledger is restored or every open item is reconciled by hand.
* **Separation.** Its own AWS account, its own Kalshi API keys, no bucket, log sink or network shared with
  research. The handoff is copied to it once and verified against the same digest.

## Security configuration

| Control | Setting |
|---|---|
| AWS account | new, used only for this; root user with MFA; billing alert at $30 |
| Inbound firewall (Lightsail) | SSH (22) only; restrict to your IP if you have a stable one and keep "Allow Lightsail browser SSH" ticked; delete the default HTTP rule |
| SSH | keys only (`PasswordAuthentication no`), no root login |
| OS | unattended security upgrades on; `chrony` running (request signatures must be within 30 s; drift is monitored) |
| Outbound | `ufw` default deny outgoing, then allow DNS, NTP, HTTPS to the hosts above. The engine also enforces its own host allowlist |
| Users | `kt` runs everything, has no sudo; your login user has sudo |
| Key file | `/etc/kt/kalshi.key`, mode 0600, owner `kt`; never in the repo, shell history or a chat |
| Key scope | read-only key for Stage A; a second read + write key only for Stage B / the pilot; delete at Kalshi when unused |
| Stop switch | `touch /var/lib/kt/state/STOP` blocks every new order in every process |
| Money at risk | bounded by the cash in the Kalshi account as well as by the engine's caps: fund it with small amounts |

## Setup from an iPad (owner steps; about 30 minutes; the first costs money)

Do these when you are ready to pay for the machine. I have not done any of them.

1. **Safari → aws.amazon.com → create an account** (new email alias is fine). Turn on MFA for the root user.
   In Billing, set an alert at $30.
2. **Safari → lightsail.aws.amazon.com → Create instance.** Region **Ohio (us-east-2)**; platform Linux;
   blueprint **OS only → Ubuntu 24.04 LTS**; the **2 GB** plan (note the price shown); name it `kt-prod`;
   enable **automatic snapshots**. Create.
3. **Networking tab:** create a static IP and attach it. Under IPv4 firewall delete the HTTP rule; keep SSH.
4. **Connect tab → Connect using SSH.** A terminal opens in Safari. Everything below is typed there.
5. Base hardening (copy as one block):

   ```
   sudo apt-get update && sudo apt-get -y upgrade
   sudo apt-get -y install git python3.13 python3.13-venv chrony ufw unattended-upgrades
   sudo adduser --disabled-password --gecos "" kt
   sudo mkdir -p /opt/kalshi-trading /var/lib/kt/state /var/lib/kt/artifacts /etc/kt
   sudo chown -R kt:kt /opt/kalshi-trading /var/lib/kt /etc/kt && sudo chmod 700 /etc/kt
   sudo ufw default deny incoming && sudo ufw default deny outgoing
   sudo ufw allow 22/tcp && sudo ufw allow out 53 && sudo ufw allow out 123/udp && sudo ufw allow out 443/tcp
   sudo ufw --force enable
   ```

   If Ubuntu 24.04 does not offer `python3.13`, tell the session; it will give the two extra lines for it.
   (The outbound rule allows HTTPS generally because `ufw` filters by address, not name; the engine's own
   allowlist is what pins the hosts.)
6. **Give the machine read access to the repo.** `sudo -iu kt`, then `ssh-keygen -t ed25519 -N "" -f ~/.ssh/deploy`
   and `cat ~/.ssh/deploy.pub`. In Safari → GitHub → the `kalshi-trading` repo → Settings → Deploy keys → Add,
   paste that line, **leave "Allow write access" unticked**.
7. Clone and install (as `kt`):

   ```
   GIT_SSH_COMMAND="ssh -i ~/.ssh/deploy" git clone git@github.com:mnevins15/kalshi-trading.git /opt/kalshi-trading
   cd /opt/kalshi-trading && make install PY=python3.13 && make install-live && make verify
   ```

   `make verify` must end with every test passing and `STATUS: RECONCILED`.
8. **Create the Kalshi API key** (Safari → kalshi.com → profile settings → API Keys → Create New API Key).
   Choose **read** scope only. Kalshi shows the private key once: copy it.
9. **Put the key on the server, not anywhere else.** In the browser terminal, as `kt`:

   ```
   umask 077 && cat > /etc/kt/kalshi.key
   ```

   paste the key, press Return, then Control-D. Check with `head -1 /etc/kt/kalshi.key` (it should print the
   BEGIN line only). Clear the iPad clipboard by copying any other word. Then:

   ```
   printf 'export KALSHI_PROD_KEY_ID=%s\nexport KALSHI_PROD_PRIVATE_KEY_FILE=/etc/kt/kalshi.key\n' "PASTE-KEY-ID" > /etc/kt/env && chmod 600 /etc/kt/env
   ```

   The Key ID is an identifier, not a secret, but keep it out of chat anyway.
10. **Stage A (read-only, moves no money).** `docs/PRODUCTION_SETUP.md` has the exact commands and what the
    output must show. Stage B and its one approval follow from there.

Later, and only after the release acknowledgment and your approval of the model: copy the handoff zip to the
server (Files app → an SFTP-capable app such as Secure ShellFish, or `scp` from a computer), run
`kt import-model` with the same `EXPECTED_SHA256` line, `make install-strategy`, `kt parity`.

## What a Claude Code session can and cannot do with this server

A cloud session cannot reach the VM, and should not: it would need the SSH key. Use sessions to change code
and review output you paste back **with secrets removed**; run every command that touches the account
yourself on the server. If you later want an assistant on the server itself, that is a separate decision
because it would put an AI agent next to a trade-capable key.
