# Persistent host for production execution (owner provisions it; nothing is provisioned)

Decisions made by the owner: a dedicated, persistent, US-based VM on AWS Lightsail, created and paid for by
the owner; production API credentials are configured **on that server only**, never in a Claude Code cloud
environment. Stage A, Stage B and Stage C all run there. The cloud session keeps doing what it does now: code,
tests, docs, with no trading host reachable.

**The step-by-step set-up, written for an iPad, is `SERVER_SETUP.md`.** This file is the design behind it.

Prices and vendor facts below are from public pages and search results read on 2026-12-20. Two official AWS
pages disagree on the price of the recommended plan, so confirm in the console before buying. Nothing was
purchased and no account was created.

## Recommendation

**AWS Lightsail, region us-east-2 (Ohio), Linux (Ubuntu 24.04 LTS, x86-64), the 2 vCPU / 2 GB / 60 GB plan,
with a static IP and daily automatic snapshots, in an AWS account used for nothing else.**

| Why | Detail |
|---|---|
| Flat price, one screen | no VPC, IAM or storage design is needed to get a hardened single machine |
| Works from an iPad | the Lightsail console has a browser SSH terminal; no SSH app or key file on the iPad is required |
| Region | Kalshi's API is reported (unofficially) to sit behind CloudFront with an origin in AWS us-east-2. Stage A measures the real latency from the machine; do not treat the region as settled until then |
| Size | measured in the build container: the strategy process peaked at about 0.21 GB during the pilot rehearsal, and the complete parity run at about 0.4 GB. The engine itself is one small process and SQLite files. 2 GB leaves headroom; 1 GB is too tight for a parity run next to the service |

### Monthly cost

| Item | Estimate | Note |
|---|---|---|
| Lightsail 2 vCPU / 2 GB / 60 GB, public IPv4 | **$12 or $24** | AWS's bundle documentation lists $12; AWS's pricing page lists $24. Check the console |
| Static IP | $0 while attached | an unattached static IP is billed |
| Automatic daily snapshots | about $1–3 | billed per GB stored |
| Data transfer | $0 | 3 TB included; the feeds use a small fraction |
| **Infrastructure total** | **about $13–27 a month** | |
| Kalshi API, Coinbase / Kraken / Bitstamp public data | $0 | trading fees are separate |
| Options input | unknown | blocked on rights; a licensed vendor would be several hundred dollars a month (`DATA_SOURCES.md`) |
| BRTI licence | $0 if Kalshi's own index channel is permitted for your own trading; otherwise quote-only | see `DATA_SOURCES.md` and `KALSHI_SUPPORT_QUESTION.md` |

Alternatives considered: EC2 t4g.small with an encrypted volume (about $18–21, more control, more setup, and
ARM, which the locked libraries were not tested on); DigitalOcean / Linode / Vultr (about $6–24, fine, but no
reported proximity to Kalshi). Not recommended: Hetzner US (prices rose sharply in 2026) and Fly.io (not a
fit for one stateful process).

## Architecture

```
iPad ── Lightsail browser terminal (user ubuntu, sudo) ──▶  Lightsail VM (Ohio); inbound: SSH only

  user kt-deploy   owns the code and the READ-ONLY GitHub deploy key        no login, no sudo
     /opt/kalshi-trading                  git checkout (branch or tag you name)
     /opt/kalshi-trading/.venv            engine: hash-locked, Python 3.13 (pinned, hash-locked installer)
     /opt/kalshi-trading/.venv-strategy   numpy / pandas / scipy from the handoff's own lock
     /var/lib/kt-deploy/.ssh              deploy key, GitHub's pinned host key

  user kt          runs the engine                                          no login, no sudo
     kt.service                           `kt service`: recovery first, then a heartbeat; restarts itself
     kt-shadow.service                    `kt shadow run`: the READ-ONLY run, once permitted; installed, never
                                          enabled or started for you; a refusal is never retried
     /var/lib/kt/state        (0700)      ledgers (SQLite, single writer), STOP switch, and the shadow run's
                                          records (its status, per-market reports, the spot-minute record)
     /var/lib/kt/incoming     (0700)      where you put the private handoff zip
     /var/lib/kt/artifacts    (2750)      the verified handoff and its records; readable by kt-strategy
     /etc/kt                  (root:kt)   local.toml; after `sudo kt-set-key`: kalshi.key (0600 kt), env
     /etc/kt/exec             (0750)      after `sudo kt-exec-key`: the execution key; hidden from both services

  user kt-strategy runs the frozen strategy code                            no login, no sudo
     kt-strategy.socket  ->  kt-strategy@.service   one sandboxed process per connection:
                              no network at all, read-only system, cannot see /etc/kt or the ledgers

  user kt-watch    runs the independent watcher, once you turn it on        no login, no sudo
     kt-watch.service                     looks, tells, can ask for the STOP switches; cannot open a ledger or a key;
                                          no network. Installed, never enabled or started for you (RUNBOOK.md)

outbound, by stage:  external-api-read.kalshi.com  (every read)              Stage A, Stage B
                     external-api.kalshi.com       (an order alone)          Stage B's one order; later the pilot's
once permitted:      + external-api-ws.kalshi.com, ws-feed.exchange.coinbase.com, ws.kraken.com,
                       ws.bitstamp.net, api.exchange.coinbase.com
never:               anything of kalshi-research; www.deribit.com unless the rights question is settled
set-up and updates:  github.com (deploy key), Ubuntu's package mirrors, PyPI, the Python build download
```

* **Three users, three jobs.** The process that holds the API key cannot change the code it runs; the user
  that can fetch code cannot read the key or the ledgers; the frozen research code runs as a third user with
  no network and no sight of either. None of them can log in or use `sudo`. (A fourth, `kt-watch`, only looks.)
* **One process, one writer.** A second service instance is refused by a lock; a second writer on a ledger is
  refused by the ledger. No queue, no database server.
* **Starts disarmed, every time.** The service's first act at every start (boot, crash, hang, update) is
  recovery: every outstanding authorization revoked, an armed pilot stopped for good, nothing resent, the STOP
  switch left as it was. Arming is a manual single-use authorization typed by the owner. A new server starts
  with the STOP switch set. In this build the service reads no feed and sends no order.
* **Hang detection.** The service reports to systemd's watchdog every 30 s; two minutes of silence restarts
  it, into the same disarmed state.
* **The shadow run is a process of its own.** It holds no write permit and reads the exchange through a
  wrapper that cannot write. It begins only a run you armed, for the key that run is bound to; the STOP
  switch, a disarm, the end of its window or a signal end it. A restart of it or of the engine service ends
  the run unless your authorization said it may resume (`RUNBOOK.md` section 4, `SERVER_SETUP.md` step 10).
* **The strategy process never has a network.** On the server it runs only inside its sandboxed unit; the
  engine checks what the process reports (interfaces, user, folder, digests) before using it and refuses
  otherwise. Commands that run the frozen code directly (`parity`, the import) go through `sudo kt-offline`,
  which removes the network and hides the key for that command. There is no fallback that runs it with a
  network.
* **Durability.** Ledgers live on the instance disk, snapshotted daily. A missing state folder is an error;
  the engine never creates a fresh, empty ledger in its place on the server. A restored snapshot is an old
  ledger: reconcile against the Kalshi app before arming anything (`SERVER_SETUP.md`).
* **Separation.** Its own AWS account, its own Kalshi API keys, no bucket, log sink or network shared with
  research. The handoff is copied to it once and verified against the same digest.
* **Logs.** The service writes to the system journal (kept across reboots, capped in size). Nothing it prints
  contains a key or a balance.

## Security configuration

| Control | Setting |
|---|---|
| AWS account | new, used only for this; root user with MFA; billing alert at $30 |
| Inbound firewall (Lightsail) | SSH (22) only, "Allow Lightsail browser SSH" ticked; delete the default HTTP rule |
| Inbound firewall (server) | `ufw` default deny incoming, allow 22/tcp |
| SSH | keys only (`PasswordAuthentication no`), no root login; checked with `sshd -t` before it is applied |
| OS | unattended security upgrades on; `chrony` with the Amazon time source (request signatures must be within 30 s; drift is monitored) |
| Outbound | **allowed by default.** The engine enforces its own host allowlist per mode, and the strategy process has no network at all. Filtering outgoing traffic by port is available (`bootstrap.sh --restrict-outbound`: DNS, DHCP, NTP, 80, 443, 22) but is off by default; see below |
| Users | `kt`, `kt-deploy`, `kt-strategy`, `kt-watch`: no login shell, no `sudo`, no privileged group. Only your login user (`ubuntu`) has `sudo` |
| Repository access | a deploy key made on the server, added on GitHub **without** write access; GitHub's host key is pinned. `kt-server-check` proves the key cannot push |
| Supply chain | every package is installed with `--require-hashes` from the lock files in the repo, as `kt-deploy`; Python itself comes from a pinned, hash-locked installer |
| Key file | `/etc/kt/kalshi.key`, mode 0600, owner `kt`, installed with `sudo kt-set-key` (nothing is echoed; only the public fingerprint is shown); never in the repo, shell history or a chat |
| Key scope | a read-only data key (Stage A; market data); a separate execution key with exactly read + write::trade, locked to subaccount 0, only for Stage B, made and revoked with `sudo kt-exec-key` (docs/EXECUTION_KEY.md), checked in Kalshi's own key list (read by the data key) and by its own read before any order; it signs nothing but that read and the order; the services cannot read it (tested under systemd in CI) |
| Stop | `sudo kt-emergency-stop`: STOP switch, stop the units, revoke every authorization. `kt stop` sets the switch alone. Stopping the instance in the console also works: it comes back disarmed |
| Money at risk | bounded by the cash in the Kalshi account as well as by the engine's caps: fund it with small amounts |

**Why outgoing traffic is not port-filtered by default** (a change from the first version of this document).
`ufw` filters by address and port, not by name, so "allow 443" permits every HTTPS host anyway: it adds little
on top of the engine's allowlist. Against that, a wrong outbound rule on a machine whose only door is a
browser terminal can cut off DHCP or DNS and lock you out, and none of it could be tested from the build
session. The switch exists and is listed by the tests; turn it on once the server has run for a while, if you
want it.

## How the set-up is automated, and how far it was tested

`deploy/bootstrap.sh` does everything after the code is on the machine, and can be run again at any time: a
second run changes nothing, and it never touches your configuration, the key, the ledgers or a STOP switch you
removed. `sudo kt-update <branch, tag or commit>` moves to other code (refused while anything is armed) and
runs it again. `sudo kt-server-check` is a read-only check of the whole server.

It was run for real in the build session's container (same Ubuntu release, as root), with `apt-get`, `ufw`,
`sshd` and `systemctl` replaced by recorders. Under those conditions the users, folders, permissions,
hash-locked installs, import, complete parity run and pilot rehearsal as the server's users all worked. **It
has not run on an AWS instance, under a running systemd, behind `ufw`, or against GitHub with a real deploy
key.** The unit files pass `systemd-analyze verify` and were never started. The table at the end of
`SERVER_SETUP.md` says which is which.

## What a Claude Code session can and cannot do with this server

A cloud session cannot reach the VM, and should not: it would need the SSH key. Use sessions to change code
and review output you paste back **with secrets removed**; run every command that touches the account
yourself on the server. If you later want an assistant on the server itself, that is a separate decision
because it would put an AI agent next to a trade-capable key.
