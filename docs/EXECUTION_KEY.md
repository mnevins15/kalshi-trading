# The execution key

Two Kalshi API keys, two jobs, never one key for both (`src/kalshi_trading/keyscope.py`):

| | data key | execution key |
|---|---|---|
| scopes Kalshi must report | `read` only (its documented `read::` children may also be listed) | **exactly** `read` and `write::trade` |
| subaccount lock Kalshi must report | **none** (field absent or null: account-wide) | **exactly the integer 0** (`[account] subaccount`); absent or null refuses |
| signs | every read: the key list, the account's identity and limits, markets, positions, orders, fills, settlements, every feed | its own balance read, and the one order. Nothing else: the client refuses any other request before signing it |
| installed with | `sudo kt-set-key` → `/etc/kt/kalshi.key`, `/etc/kt/env` | `sudo kt-exec-key` → `/etc/kt/exec/` |
| visible to the services | yes (`EnvironmentFile=/etc/kt/env`) | **no**: `kt.service` and `kt-shadow.service` have `InaccessiblePaths=-/etc/kt/exec`; the strategy sandbox sees no `/etc/kt` at all (checked under a real systemd in CI, §7) |

The engine never holds an administrative key (scope `write`). It cannot create, change or delete a key, move money
between subaccounts, or cancel anything.

## 1. What Kalshi's documentation says, and what it does not

Read on 2026-12-21 by a documentation reader in a separate environment that reaches docs.kalshi.com only. Quotes
were capped at 125 characters, longer passages paraphrased, and none was re-checked word for word here. Re-read the
pages before Stage B. Pages:

* https://docs.kalshi.com/getting_started/subaccounts
* https://docs.kalshi.com/getting_started/api_keys
* https://docs.kalshi.com/api-reference/api-keys/create-api-key
* https://docs.kalshi.com/api-reference/api-keys/get-api-keys
* Also read: generate-api-key and delete-api-key; get-balance, get-fills, get-positions, get-settlements; get-orders,
  get-order and create-order-v2; get-account-api-limits; rate_limits.

What the engine relies on:

* **Subaccounts.** "Every account has a primary subaccount (number `0`) and may use numbered subaccounts `1`–`63`."
  Subaccounts are for Direct accounts. Creating a numbered one needs the Advanced tier; on Basic, the tier your last
  read showed, it is refused (403 `subaccount_creation_requires_advanced_api_usage_level`). Subaccount 0 needs
  nothing.
* **A key locked to a subaccount.** `POST /api_keys` takes `subaccount` (an integer 0–63): "If set, restricts the API
  key to a single sub-account (0-63)"; "Omit to leave the key unrestricted." The key list reports it per key:
  "Absent/null means the key is unrestricted." **So an absent field and a null are both "no lock", and neither is
  a lock to 0.** A locked key cannot "transfer funds between subaccounts, manage subaccounts or API keys…". Other
  endpoints answer it with 403 "this API key is restricted to a single sub-account and cannot access this
  endpoint". "Requests that omit `subaccount` act on the key's locked subaccount, and naming any other subaccount
  is rejected."
* **The key list** (`GET /api_keys`, scope `read`): all keys of the authenticated user, each with `api_key_id`,
  `name`, `scopes`, optional `key_type` (rsa or ed25519) and optional, nullable `subaccount`.
* **Making a key** (`POST /api_keys`, scope `write`): `name`, `public_key` (RSA or Ed25519, PEM), optional `scopes`
  (without them the key gets full access), optional `subaccount`. "This endpoint is available on every API usage
  tier." At most 200 keys. 201 returns `api_key_id`. Errors: 400 (e.g. `write_scope_requires_read_scope`), 401,
  403 (the caller lacks `write`), 409 (`MAXIMUM_NUMBER_OF_API_KEYS_REACHED`), 500. `POST /api_keys/generate`
  returns a private key in its answer; this project never uses it.
* **Deleting a key** (`DELETE /api_keys/{id}`): 204, 400, 401, 404 or 500. "This action cannot be undone."
* **Scopes:** `read`, `write`, `read::portfolio_balance`, `read::block_trade_accept`, `write::trade`,
  `write::transfer`, `write::fcm_risk`, `write::block_trade_accept`. "A child scope never grants its parent, and
  no `write` scope grants `read`."
* **Reads with a locked key.** Balance: `subaccount` defaults to 0, and "an API key restricted to a subaccount
  always reads that subaccount" (scope `read` or `read::portfolio_balance`; 1 request a second on Basic). Orders,
  fills, settlements: without `subaccount` they cover every subaccount; "Subaccount-restricted API keys can pass
  only their locked subaccount". Positions default to 0. "Subaccount-scoped requests match rows created through
  the API with an explicit subaccount identity."
* **The order** (`POST /portfolio/events/orders`, scope `write::trade`): `subaccount` is optional;
  "Subaccount-restricted API keys must omit this field or pass their locked subaccount." "201 means the order was
  accepted, not that it is resting."
* **The website** has "Create New API Key", makes Ed25519 keys by default, and can register a public key you paste.

**Not stated anywhere the reader looked.** The engine assumes the strict reading of each and fails closed:

1. Whether a locked key may call `GET /api_keys`. Assumed: no. The execution key never asks; the data key reads the list.
2. Whether a locked key may call `GET /account/limits`, or `GET /portfolio/orders/{id}` (that endpoint takes no
   `subaccount`). Assumed: no. Both are read by the data key.
3. Whether every portfolio page answers a locked key's out-of-scope request with 403 (the API-keys pages say so in
   general terms). Assumed: any non-200 refuses, and nothing broader is tried.
4. Whether a key may delete itself. The helper's temporary key tries once. Anything but 204 leaves a step for you,
   and the engine refuses while that key remains (§5).
5. Which subaccount an order lands in when an unlocked key leaves `subaccount` out. Moot here: the order body always
   names subaccount 0, and the execution key is locked to it.
6. Whether the website's form offers scopes or a subaccount lock. Hence `register` (the API, documented on every
   tier) is the preferred way to make the key.
7. Which subaccount identity a website order carries, and whether a locked key's reads show it. Assumed: a locked
   key never sees it (§3).

## 2. Who signs each request

The same sequences are asserted request by request, with the signing key, against a strict stand-in for Kalshi in
`tests/test_execution_binding.py` (constants `BINDING`, `TERMS`, `STAGE_A_EXECUTION`, `PREVIEW`, `EXECUTE`). Paths
are under `/trade-api/v2`. "Sub 0" means the query names `subaccount=0`; "account-wide" means it names no subaccount.

| step | data key (read only, account-wide) | execution key (read + write::trade, locked to 0) |
|---|---|---|
| **Provisioning** `sudo kt-exec-key register` | nothing: the helper's **temporary administrative key** (§5) signs every request here | nothing; only its public half travels, inside the one `POST /api_keys` body |
| **Stage A, data key** `kt prod read-check --key data` | `GET /api_keys` (its own scopes and lock), balance, identity, limits, market, fee rule, account state, latency | nothing |
| **Stage A, execution key** `kt prod read-check --key execution` | `GET /api_keys` (both keys' scopes and locks); identity `GET /portfolio/orders?limit=1` account-wide; `GET /account/limits`; market, event and series twice; positions sub 0; resting orders sub 0 **and** account-wide; fills sub 0; 5 latency reads of the market | `GET /portfolio/balance?subaccount=0` (its own read, after the list) |
| **Preview** `kt prodcheck preview` (and **Review** `kt prodcheck review`, the same reads, nothing stored) | `GET /api_keys`; market, event, series; positions sub 0; resting orders sub 0 and account-wide; whether the exchange takes orders on the market's shard, `GET /exchange/status`; the balance on that shard, `GET /portfolio/balance?subaccount=0&exchange_index=N` | `GET /portfolio/balance?subaccount=0` |
| **Final checks** `kt prodcheck execute`, before the order | `GET /api_keys` again; the terms again, with the exchange's status and the shard's balance; identity account-wide, the last read before the approval is used up, and once more as the order engine starts; market, event, series; positions sub 0; resting orders sub 0 and account-wide | `GET /portfolio/balance?subaccount=0` again |
| **The order** | nothing | `POST /portfolio/events/orders`, once: IOC, taker_at_cross, body `subaccount: 0` |
| **Reconciliation** | `GET /portfolio/orders/{id}`; fills by order id, sub 0; positions sub 0 | nothing |
| **Follow-up** `kt prodcheck status --order-id`, and **Kalshi's statement about one order** `kt resolve-unknown --key execution` | the order, fills, positions, settlement; for the statement: the market's orders and that order's fills, live and archived | nothing; with `--key execution` its id names the ledger's account and its private half is not even loaded |
| **Pilot preview** `kt pilot preview` (BTC, after every offline gate) | market, event, series; `GET /api_keys`; identity account-wide; market, event, series; positions sub 0; resting orders sub 0 and account-wide | `GET /portfolio/balance?subaccount=0` (after the list; it is also the account check's balance read) |
| **Pilot arm** `kt pilot run`, once the strategy process and the sources are ready | `GET /api_keys`; identity account-wide; market, event, series; positions sub 0; resting orders sub 0 and account-wide; then the engine's identity read | `GET /portfolio/balance?subaccount=0`; then the permit is bound and the write gate opened, locally |
| **Pilot market data**, the whole run | both Kalshi WebSocket openings (signed headers), the 15-minute listing every 15 s, the hourly ladder listing every minute, the ladder's candle check once per market | nothing: the sources are given the data key's client only |
| **Pilot, before the market's first order** | market, event, series; positions sub 0; resting orders sub 0 and account-wide; `GET /api_keys` | `GET /portfolio/balance?subaccount=0` |
| **Pilot, every later order** | market, event, series; positions sub 0; resting orders sub 0 and account-wide (no key list) | nothing before the order |
| **Pilot order** | nothing | `POST /portfolio/events/orders`, at most one a second: IOC at the rule's limit, body `subaccount: 0` |
| **Pilot reconciliation, settlement, report, follow-up** | the order, fills by order id, positions, settlement, balance; `kt resolve-unknown --db pilot.db --key execution` | nothing |
| **Pilot recovery** `kt pilot recover` (after a run; a client of its own that can only make these reads) | orders, fills, positions and settlements of the pilot's market; the archived orders and fills; `GET /api_keys` only if the data key was replaced since the run's preview | nothing: not loaded, and its settings are not given to the command |

For Stage B the execution key signs its own balance read three times (Stage A, preview, final checks) and the order
once. For the pilot it signs that read at the preview, at the arm and before the market's first order, and the
market's orders. It signs nothing else, ever. Its client refuses any other request, and a WebSocket login, locally
before signing: `kalshi_client.EXECUTION_REQUESTS`. The pilot's sequences are asserted request by request against
the strict stand-in in `tests/test_pilot_keys.py` (`TERMS`, `BINDING`, `IDENTITY`, `ORDER`).

## 3. How the account and the subaccount are proven

Each step below must pass, in this order, at Stage A, at the preview and again immediately before the order. Any
failure refuses before anything is sent. Nothing is retried, and nothing broader is tried in place of what failed.

1. **The data key reads the account's key list** (`GET /api_keys`), the list of all keys of the user it
   authenticates as. In that one list:
   * the data key is listed once, with read scopes only, and with **no lock** (absent or null). A locked data key
     refuses: the binding needs the account-wide key;
   * the execution key's exact id is listed once (both ids are configured on the server; only their fingerprints are
     ever recorded or printed). A missing id means the key was deleted, revoked or made on another login;
   * the execution key reports **exactly** `read` and `write::trade`, and a lock that is **the integer 0**. Absent,
     null, a string `"0"`, `false`, `0.0`, another number or anything outside 0–63 refuses;
   * no key the helper made is left over: a `kt-admin-temporary`, or another `kt-execution…` key. Clean-up must be
     confirmed (§5). Other keys, such as a research key or one made by hand, are none of this code's business.
2. **The execution key makes its own read** (`GET /portfolio/balance?subaccount=0`). This proves the configured
   private key belongs to the listed id. A 401 (revoked or wrong key), a 403 (not permitted) or anything else refuses.
3. **The account's identity is pinned by the data key.** At the first Stage A the identity read
   (`GET /portfolio/orders?limit=1`, account-wide, so an older website order counts) is stored in the ledger. Every
   later look must match it. The execution key is never asked to see an older website order. Under the strict reading
   it cannot, and it does not need to: step 1 ties its id to this login, and step 2 ties it to the private key.
4. **The subaccount** is proven by the exchange's own report (lock 0, step 1), by the order body (`subaccount: 0`),
   and by the exchange confining a locked key. The engine's configuration (`[account] subaccount = 0`) must equal
   all three.
5. **The preview binds all of it.** The preview records the fingerprints, scopes and locks of both keys, plus the
   subaccount. The final checks must find the same, and must match the execution key's own Stage A, no older than
   24 hours. Otherwise: "run a new preview". A Stage A made with another execution key, another data key, or before
   this two-key binding existed does not count.

A resting order on the market is looked for in subaccount 0 **and** account-wide. A website order, or one in
another subaccount, also refuses: self-trade prevention acts across the account.

## 4. What refuses, as tested

`tests/test_execution_binding.py` (45 tests, against `tests/strict_kalshi.py`, which checks every signature, scope
and lock as documented, under the strict reading of §1) and `tests/test_execution_key.py`:

* lock absent, null, a string, a boolean, a float, out of range, or another subaccount; a data key with a lock;
* wrong account: the execution key listed on another login, or two logins with one key each;
* the list forbidden (403), missing (404), unauthorized (401), failing (500), rate-limited (429) or timed out: one
  attempt, the execution key signs nothing;
* scopes: `write` (with or without `write::trade`), `write::transfer`, `read` alone, `write::trade` alone, a
  redundant `read::portfolio_balance`;
* the execution key revoked between preview and order (the list no longer shows it, or its own read gets 401),
  including a list that lags behind the revocation;
* its own read answered 401, 403, 500 or 429; the data key rotated, given a new scope, or locked; the lock moved,
  nulled or dropped; a helper leftover appearing between preview and order;
* a lost acknowledgement after the order: one POST, the outcome UNKNOWN, found later by the data key, never resent.

STOP, the single-use preview and approval phrase, one IOC, no retry, no repricing, no rearming, and the $5 all-in
local ceiling including worst-case fees are unchanged and still tested.

## 5. Making the execution key (one time, on the server)

Only when you are ready for Stage B. Nothing here moves money. If the SSH app on the iPad may drop while you switch
to the website, run `sudo tmux new -s key` first and, after a drop, `sudo tmux attach -t key`.

**Preferred: `sudo kt-exec-key register`.** It registers a public key made on the server through the documented API
fields, with exactly `read` and `write::trade` and a lock to subaccount 0:

1. It makes the execution keypair on the server (or reuses the one `new` made). The private half stays in
   `/etc/kt/exec/`, owner `kt`, mode 600.
2. It makes a **temporary administrative keypair that exists only in its own memory**, and prints the public half.
   On the website you register that public key under the exact name `kt-admin-temporary`, with full access and no
   subaccount, then type the Key ID the website shows.
3. It reads the key list **with that key**. It acts only once the list it signed shows the typed id. That proves the
   id is the key made in this process; a mistyped or unrelated id gets 401 and nothing more is sent. It then refuses
   unless that entry is named `kt-admin-temporary`, has `write`, has no lock, and the same list shows the installed
   data key (the same login).
4. It shows the one request and waits for you to type `REGISTER`. Then it sends `POST /api_keys` once, with
   `scopes: ["read", "write::trade"]`, `subaccount: 0`, a unique name `kt-execution-<UTC time>-<4 hex>` and the
   public key. An unclear answer is never sent again. The list is read instead, at most 3 times, 2 seconds apart.
5. It installs the key only if the list reports exactly that name, those scopes, the **integer lock 0** and an
   Ed25519 key. Otherwise the server's private half is destroyed, so the key Kalshi made is useless. It then offers
   one `DELETE` of that key, the one this command made a moment ago, after you type `DELETE`.
6. At the end the temporary key deletes itself, once. That needs 204; whether a key may delete itself is not
   documented.

**What it never deletes:** any key it has not proven is its own, the data key, a research key, or anything else.
`revoke` deletes only a key named `kt-execution` or `kt-execution-…` with exactly `read` and `write::trade`; it refuses
any other id, whatever is typed. Every deletion is sent once. It is confirmed by a 204, or by the list no longer
showing the key. Otherwise it is left to you.

**Clean-up is confirmed or blocked, never assumed.** Whatever ends the command (a refusal, Ctrl-C at any prompt or
while a request is in flight, a lost connection), it ends with one of two lines:
* `Nothing is left to do on the website.`
* `BLOCKED until you do this on the website's API keys page:`, followed by each step. For example: delete
  `kt-admin-temporary` (Key ID …), if it is still listed; or delete the key named `kt-execution-…`, which is
  useless because its private half is destroyed.

The engine enforces the second line: `kt prod read-check --key execution` refuses while a `kt-admin-temporary` or
another `kt-execution…` key is on the account. If the write may have happened and nothing was installed, the server's
private half of that attempt is destroyed. If nothing was sent, the keypair is kept for another try.

**Website route** (only if the form offers exactly read and trade **and** a subaccount lock): `sudo kt-exec-key new`
prints the public key; register it on the website as `kt-execution` with exactly read, trade and subaccount 0; then
`sudo kt-exec-key install` and type the Key ID. The helper cannot read the lock on this route. The engine reads it
from the data key's list and refuses a key without lock 0.

Then, read-only, check the key the way the engine will:

```sh
kt prod read-check --key execution --ticker PUT-THE-TICKER-HERE
```

The helper (`deploy/admin/kt_exec_key.py`, root's own copy in `/usr/local/lib/kt-admin/`) runs as root with an empty
environment, on the system's Python and the distribution's `python3-cryptography`. It takes no argument but its
command and reads nothing secret from the terminal, the environment or a file. It prints only public keys, key ids,
fingerprints and HTTP statuses. It never imports the engine, and the engine never imports it. Tests check that no
private key reaches the terminal or a request, and that only `kalshi-exec.key` and `pending.key` ever hold one on disk.

## 6. Revoking and recovering

* **After Stage B**, or whenever the key is no longer needed: `sudo kt-exec-key revoke`. It deletes the key at Kalshi
  with a temporary administrative key as above, then from the server. If the deletion is not confirmed, it still
  removes the server's copy and leaves the website step. Or delete the key on the website and run
  `sudo kt-exec-key remove`. `remove` alone only takes the key off the server: it exists at Kalshi until deleted there.
* **Something is wrong right now**: `sudo kt-emergency-stop` first (STOP switch, disarm, stop the units). The
  execution key cannot place an order without a fresh preview and your approval phrase. Then revoke it.
* **Server lost or rebuilt**: the private half was only on that server. Delete the key on the website, then make a
  new one on the new server. The new key needs its own Stage A before any write.
* **Rotation**: revoke, make a new key, run `kt prod read-check --key execution` again. A Stage B ledger
  (`/var/lib/kt/state/prodcheck.db`) is bound to the key that sent its order and holds one check ever. A second
  check needs a fresh ledger file. Re-binding an old ledger is deliberate:
  `kt rebind --env prod --key execution --db <ledger> --by <name> --confirm REBIND`.
* **A command stopped half-way**: do what its `BLOCKED` lines say. `sudo kt-exec-key status` shows what is on the
  server.

## 7. Tests, and where they run

| CI job | runs | proves |
|---|---|---|
| `test` (minimal, unchanged in scope) | the whole suite **without** the live extras; the 68 tests that need `cryptography` skip | everything else; and that each test skipped there for want of `cryptography` is named in `tests/required/signing.txt` |
| `signing` | dev and live lock files (hash-locked; cryptography 50.0.1); every test file named in `tests/required/signing.txt` | all 68 required tests pass; the job fails if one is skipped, failed or missing (`tests/required/check.py`) |
| `helper-ubuntu` | container `ubuntu:24.04`, `/usr/bin/python3` with the distribution's `python3-cryptography` and `python3-pytest` (versions printed); `tests/test_exec_key_helper.py` against the fake exchange | the helper as the server runs it; no test may skip |
| `systemd-sandbox` | GitHub's ubuntu-24.04 machine (systemd as PID 1): `tests/systemd/key_isolation.sh` | under a real systemd, `kt.service`, `kt-shadow.service` and `kt-strategy@.service` cannot read or list `/etc/kt/exec` |

No job holds a credential, and none can reach the private handoff: it is gitignored and never in a checkout.

**What `systemd-sandbox` actually tests.** The repository's four unit files are installed unchanged, each with one
drop-in. The drop-in replaces only the start command (a probe script instead of the engine), `Type=oneshot`, no
watchdog and no restart. For the strategy unit it also sets `StandardInput=null`, because it is started directly.
Every sandbox setting is the real unit's.

* A **stand-in file** (not a key) sits at `/etc/kt/exec/kalshi-exec.key`, with the helper's owner and mode (`kt:kt`,
  600, in `root:kt` 750).
* **Control:** the same user `kt`, started by systemd *without* the units' sandbox, can read it. So what stops the
  services is the unit files, not the file's mode.
* **Pass condition:** each probe must fail to read the stand-in and fail to list the folder, while still reading
  what its process needs: the configuration and the state marker for `kt` and `kt-shadow`.

**Inferred, not tested there:**
* that the real `kt` and `kt shadow run` processes behave as the probe does (same unit, same user, other program);
* the Lightsail kernel and AppArmor setup;
* socket activation of the strategy process (started directly instead);
* `EnvironmentFile` with real credentials;
* restart and watchdog behaviour;
* the journal's persistence.

The helper's tests run three ways: in the main environment, in `signing`, and in `helper-ubuntu` on Ubuntu 24.04's
own Python 3.12.3, cryptography 41.0.7, pytest 7.4.4 and OpenSSL 3.0.13. That last combination was also run
locally: 67 passed, none skipped. CI prints the versions it actually ran.

## 8. Not verified

* Nothing here has met a Kalshi host. Every check above is against stand-ins.
* The seven "not stated" points of §1. The engine assumes the strict reading of each and fails closed, so a more
  permissive exchange changes nothing.
* The server's data key: the owner reported on 22 December 2026 that its Stage A, refreshed on the installed
  4b567bd, passed with the read scope, no subaccount lock and zero writes attempted. That is evidence for the data
  key only.
* Later the same day the owner reported registering the execution key and that both production Stage A checks
  passed on the installed 4b567bd. Recorded as the owner's report, for that key and account at that time: no record
  of it is in this repository, and a check older than 24 hours no longer opens the write gate. Nothing of the
  pilot's two-key binding has met the exchange.
* The pilot's split (§9) has met no host: its request sequences, its guard and its process boundaries are tested on
  stand-ins only.

## 9. The pilot (Stage C) on the two keys

Built and tested on stand-ins on 22 December 2026 (`modes/pilot_keys.py`). Nothing of it has met a host, and the
pilot stays blocked by the owner's permissions for it, the options input, the model's real-money approval and its other gates.

**Which key does what.** The design is Stage B's (§2, §3), with one change to the plan written here earlier: the
**reconciliation and every follow-up are the data key's**, as in Stage B, not the execution key's (the owner's
decision of 22 December 2026). Nothing needed the execution key for them: the data key is account-wide, and the
execution key, locked to subaccount 0, may not be allowed the account-wide reads at all. So:

* `kt pilot preview` and `kt pilot run` connect with **both** keys (`kalshi_client.TwoKeyClient`), and only after
  every offline gate has passed. A client holding one key is refused before any request.
* The sources (both Kalshi WebSocket openings, the two listing polls, the ladder's candle check) get the **data
  key's client only**, behind `shadow.ReadOnlyApi`. They hold no reference to the execution client.
* The order engine gets the two-key client. Every read it makes (the market, the position and resting orders before
  an order, the order and its fills after it, the settlement, the closing reconciliation) goes to the data key. Only
  the order goes to the execution key.

**The binding, at three moments, in Stage B's order.** At the preview, at the arm (just before the authorization is
consumed) and immediately before the market's first order: the data key's key list shows both keys (the execution
key exactly read and write::trade, locked to the integer 0; the data key read-only, unlocked; nothing the helper
left), then the execution key makes its own balance read. At the preview and the arm the data key also reads the
account's identity, which must equal the identity pinned in the check ledger. The order engine holds every order it
reads to that identity too.

**The local half, before any request.** At each moment, before every later order, and every 5 seconds from the
watchdog: both Stage A records (`kt prod read-check --key data`, then `--key execution`) are present and passing,
of these two keys, for this environment, within 24 hours and, at the preview and the arm, until the market's close.
The execution key's record was proven with this same data key. The records show the same keys, scopes and locks the
preview showed, and the approval phrase covers them: they are part of the preview's hash.

**How later orders are protected.** No key list and no balance read for any order but the first (the owner's
instruction). Instead, before each later order, the engine's `pre_send` hook (`pilot_keys.Guard`) checks the local
half again. Both clients also report every answer to the guard. A 401 or 403 to either key, on any request (an
order, a listing poll, a candle check), voids the binding. The next order is then blocked before anything is
reserved, the ledger halts, the pilot stops for good, and the watchdog ends the process within 5 seconds. A newer
Stage A record of other keys, scopes or locks, a failed one, one that has grown stale, or a check ledger that cannot
be read voids it the same way. So does Kalshi refusing a WebSocket opening with 401 or 403 (since 22 December 2026):
the data key signs every opening, and the pilot's openings are watched for that answer
(`pilot_live._openings_seen_by`). That source then ends without asking again. Another venue's refusal says nothing
about either key.

**A reconnection adds no request of the execution key and no remote check.** Each new Kalshi opening is signed by the
data key, with headers asked afresh. Nothing is re-proven and nothing re-arms. A break inside the pilot's market is a
feed fault: the pilot stops for good, and the mended connection does not start it again.
What a key list would have shown between orders is shown instead by the first request that key makes: a deleted or
refused key is answered 401 or 403.

**What blocks, as tested** (`tests/test_pilot_keys.py`, 38 tests against the strict stand-in; `tests/test_pilot_live.py`,
the armed process on fakes):
* a client with one key, a subaccount other than 0, the same key twice, another environment;
* in the records: a missing (null) lock, a boolean, a lock other than 0, a broader or narrower scope, a data key with
  a lock or with write scopes, a record of another key, another data key, a failed, stale or other-environment
  record, a record expiring before the market closes, no pinned identity;
* at the exchange: the lock absent, null or moved; `write`, `read::portfolio_balance` or `read` alone; the execution key
  on another login; either key revoked; the list forbidden, missing or rate-limited (one attempt; the execution key
  then signs nothing); a helper leftover; the execution key's own read refused, rate-limited, or answered 401
  because its private half does not match; a changed identity;
* after the arm: a permission change before the first order (blocked before anything is reserved); a rotation of
  either key, or a failed Stage A, during the run; a 401 to an order (rejected, then the next order is blocked); a
  403 to another thread's read; a Kalshi WebSocket reopening refused 401 or 403 (and, for contrast, another
  venue's 401, which voids nothing); a reconnection before the first order and one inside the market (the data key
  signs both, nothing is re-proven, the second stops the pilot as a feed fault); a 429 to the key list, the own
  read or the order; a lost acknowledgement (one POST,
  unknown, found by the data key, never resent); fills that cannot be read (the order stays unresolved, nothing is
  resent, the data key reconciles it later, read-only);
* a binding that fails at the arm revokes the authorization, so only a new preview can follow. Re-checking the same
  keys during the run changes nothing.

**Timing: two checks, and a latch** (since 22 December 2026). The 300 ms decision check is unchanged: judged when
the second is decided, before any request (`pilot_run.MarketRun._sink`). Every pilot order now also has a LAST check
(`modes/handoff.py`), made inside the transport with the connection open and nothing written yet, after the six
reads, the first order's proof, the reservation, the durable SENT marker and the signature
(`kalshi_client.https_transport`). It refuses, in this order: STOP; a permission of the owner that ended, was revoked or came
to a closed interval; a market-data connection that broke inside the
market's life; the hub's health at that instant; the market's validity (its life, the 5 pm policy, the permit's
ticker); the authorization (pilot stopped, ledger halted, permit); the key guard's local half; and, last, more than
`HANDOFF_CEILING_MS` (300, provisional) after the scheduled second, on the run's monotonic timeline. A refusal is
proven unsent: in one transaction the intent becomes UNSENT with nothing charged and the signal is recorded
(`handoff_<kind>`); a fault halts; STOP, an ended permission and lateness do not. Nothing waits to send a stale order. Once anything is
written, a failure stays UNKNOWN, is reconciled read-only by the data key and is never resent. Each order keeps apart
its decision's lateness, its handoff time, its acknowledgment (`ack_ts`) and its reconciled fills; the run's report
counts decisions on time at their second but late at the handoff. Research's one second to arrival is a simulation
assumption, used only by the replay and the paper ledger.

Each end of a market-data connection is noted on the hub's **break latch** by the reader's own thread when it sees it
(`live.BreakLatch`, `pump.Reader._emit`). A break inside the market's life, however soon mended, stops the pilot at
its next second and refuses any order at its handoff; later healthy seconds do not erase it. It also makes a shadow
market with any in-market break unclean for the eight-market gate.

A first order refused at its handoff sent nothing, so the next attempt is again the first and is proven again from
the exchange. The proof asks the balance, which is never asked within 1 second of either key's last balance request
(`pilot_keys.BALANCE_SPACING_MS`; in the isolated sender 1.25 seconds from that request's answer, the machine's own
spacing): such a signal is blocked as `not_yet` and recorded, not a fault, and a later one
makes the proof. An arm less than 2 seconds before the market opens (`pilot.ARM_LEAD_MIN_MS`, provisional) is
refused before any request.

**Revocation: which requests show it.** The five-second watchdog reads local files only, so by itself it cannot see
a key revoked on the website. A revoked **data key** shows at its next signed request: the listing poll (every 15 s),
the ladder listing (every 60 s), a candle request, a WebSocket reopening (401/403), or the six reads before an order;
at worst the first of those six reads fails, and the order is blocked before anything is reserved. Whether Kalshi
closes an open WebSocket of a revoked key is unknown. A revoked **execution key** signs only its balance proofs and
its orders, so between orders nothing shows it, which is harmless: it sends nothing then. At worst one POST is
answered 401 or 403: it is rejected (nothing bought), the binding is void and the pilot stops for good.

**Requests and limits** (`modes/request_budget.py`; Kalshi's rate-limits page, read 22 December 2026). Documented
for Basic: Read 200 tokens a second with a bucket of 600, Write 100 a second with a bucket of 100, most requests 10
tokens, and the balance on its own limit of one request a second with no burst. Assumed, the stricter way: all
buckets are the account's, shared by both keys, and a candle request costs 50 tokens (research's handoff). The pilot
makes 16 requests at the preview (the last two whether the exchange takes orders on the market's shard, and the money
there), 2 in the arming process before its hand-over (the same two again), 11 at the arm, 1 when its engine starts, 6 before every order (8 before the
market's first), the POST, 2 after it (more while an order is not final), and 2 at the end; the sender (the production
path) first checks Stage B's proof again at its preview and at its arm, 6 more data-key reads each (at most 11: two pages
a list and the key list; `STAGE_B_RECHECK`), so 22 and 17, and none at a decision; plus a listing every
15 s, a ladder listing every minute and 2 candle requests after the close. On a fake Basic account an order every
second for a whole market never empties a bucket (Read stays above 400 tokens), and the balance is asked three times:
the shard's money before the hand-over, the arm's proof 1.25 s later, and the first order's. Any 429 halts; nothing is retried. Not verified: the costs at
`GET /account/endpoint_costs`, and whether the buckets are per key or per account.

**The first bottleneck is time, not tokens.** Until `58e8ea5` each read opened a new HTTPS connection, one after
another in one thread; since then each key keeps its own bounded pool per origin (`https_pool.py`). The modelled time
from the scheduled second to the handoff for one order (decision 30 ms, server 5 ms a read, commits 4 ms, signature
2 ms; all assumed):

| round trip | later order | first order | later / first with connection reuse |
|---|---|---|---|
| 2 ms | 106 ms | 128 ms | 78 / 92 ms |
| 5 ms | 166 ms | 206 ms | 96 / 116 ms |
| 10 ms | 266 ms | 336 ms (late) | 126 / 156 ms |
| 15 ms | 366 ms (late) | 466 ms (late) | 156 / 196 ms |
| 25 ms | 566 ms (late) | 726 ms (late) | 216 / 276 ms |

Within 300 ms: later orders up to an 11 ms round trip, the first order up to 8 ms; with connection reuse, 39 and
28 ms. The input is the server's own measurement: Stage A's "GET round-trip ms" median is about three round trips
plus the server's time, so a median up to about 38 ms fits later orders and up to about 29 ms the first. Late orders
are refused at the handoff, never sent late.

**The same forty seconds before and after, SIMULATED** (`request_budget.run_cases`, `tests/test_request_budget.py`):
the forty of `tests/test_handoff.py`, decided 10 to 270 ms after their second, every fifth with a market read 200 ms
slow; the assumptions above, two round trips to open a connection, 1 ms between the evaluator and the sender, and
the balance limit (one a second, no burst) shared by both keys. "Not yet": the first order's balance proof would come
within a second of the last balance read, so that second is recorded and not sent (nothing waits).

| round trip | a new connection per request: sent, late, not yet | pooled: sent, late, not yet | first order sent (new / pooled) | connection setup in all (new / pooled) | worst in the sender, pooled |
|---|---|---|---|---|---|
| 2 ms | 27, 13, 0 | 31, 9, 0 | 1st / 1st second | 1,128 / 8 ms | 227 ms |
| 5 ms | 21, 19, 0 | 29, 11, 0 | 1st / 1st | 2,820 / 20 ms | 236 ms |
| 10 ms | 0, 30, 10 | 24, 16, 0 | never / 1st | 6,800 / 40 ms | 251 ms |
| 15 ms | 0, 30, 10 | 21, 19, 0 | never / 1st | 10,200 / 60 ms | 266 ms |
| 25 ms | 0, 30, 10 | 6, 27, 7 | never / 24th | 17,000 / 100 ms | 356 ms |

If the venue closed a kept connection after 500 ms idle (unknown), the pooled path would keep less of its gain:
21 sent instead of 24 at 10 ms. With pooling, the first bottleneck is the decision's own lateness plus the six reads
before every order, made one after another: the pool could carry them at once, the engine does not. The next is the
reconciliation's waits (0.5 s, then 1 s) in the same thread, which can make the next second's decision late; that is
blocked and recorded.

**MEASURED, loopback only** (`tests/test_sender_e2e.py`, the forty through the actual sender in its own process,
TLS to the stand-in in this container; no network round trip, so this measures the engine, not the venue): 33 sent
and 7 late, the seven all slow seconds; the first order handed over 21 ms after its second; 11.7 to 24.2 ms in the
sender for an ordinary second (receipt of the instruction to its outcome, first-order proof included), 210 to 218 ms
with the slow read; the data key opened 4 connections and reused them 312 times, the execution key opened 1 and
reused it 34 times, 1.8 to 3.0 ms to open one. The first measurement showed every other request on a kept
connection waiting about 40 ms: the stand-in had not set TCP_NODELAY (Nagle's algorithm and a delayed ACK). The
engine's own connections set it (`http.client`; `tests/test_https_pool.py`); the stand-in now does too. The server's
real round trip to Kalshi is still unmeasured, and the earlier 10.8 ms HTTP GET figure is not one either (the owner,
23 December 2026).

**Each stage, from the scheduled second to the first byte (Prompt 22).** There are three kinds of evidence here.

* **Deterministic deadline tests.** These decide on a held or scripted clock; no measured time decides them. The
  300 ms ceiling is anchored to the scheduled second and checked again at the transport, after every read, the
  reservation and the signature:
  * `tests/test_handoff.py`: a stall just before the write is refused, unsent; nothing opens a connection after the
    last check;
  * `tests/test_sender_e2e.py`: each deadline refusal names the anchored deadline.
* **Measured local timing.** The sender's own work, in this container, across its real process boundary, over TLS to
  a loopback stand-in. There is no network round trip in it.
* **Modeled network time.** `request_budget` is SIMULATED: an assumed round trip, and an assumed amount of the
  exchange's work per read. Nothing measured here stands in for the server's round trip to Kalshi.

The engine now marks each stage:
* `engine.on_stage`: the market's read, the account check, the proof check, the reservation, the signature, the
  handover and the answer;
* the pool's POST record: the signing, the last check, and the time from the last check to the first byte
  (`checked_to_write_ms`);
* the sender's outcome: each stage's time after the scheduled second, and whether the attempt was the market's first
  order and made a proof.

**The strategy's own step, MEASURED.** This is the part before the sender
(`tests/test_step_timing_private.py`, private suite only). Each second's messages go to the real isolated strategy
process, which parses them, computes the features and the frozen model and answers, over its pipe. It ran on the
handoff's SYNTHETIC two-market scenario, with the decisions checked identical to the handoff's (900 of 900 seconds of
each market).

* **All 1,966 later steps:** median 12.0 ms, p95 14.5 ms, max 134.6 ms.
* **The 33 steps at a minute's first second:** median 60.3 ms, p95 94.8 ms, max 134.6 ms. That is where the frozen
  code does its once-a-minute work.
* **Every step over 50 ms (30 of them) fell on second :00.** None had a garbage collection of the test's own process
  inside it.

The scenario carries 4 messages a second (median; 12 at most); a live second carries more. These are this
container's figures, not the server's. A decision at a minute's first second therefore has about 60 to 135 ms less of
the 300 ms left for the sender.

The forty cases ran twice through the sender (`tests/test_sender_e2e.py`): idle, and beside load. The load was two
processes, each busy for 150 ms from 5 ms past every second and decoding 1,000 made-up feed messages a second
(`tests/e2e_load.py`). Another process also read the balance 801 ms after the open. The decision times (10 to 270 ms
after the second) and a 200 ms market read every fifth second are SYNTHETIC; everything else is MEASURED.

| step (ms) | the first order, idle | later orders, idle: median / p95 / max | later orders, beside load: median / p95 / max |
|---|---|---|---|
| the link to the sender | 0.91 | 0.69 / 1.24 / 1.25 | 0.77 / 1.22 / 1.29 |
| the market's read and the first checks | 4.42 | 4.91 / 205.7 / 205.8 | 5.28 / 205.4 / 207.8 |
| terms, fees, edge and the account's read | 3.55 | 3.24 / 3.57 / 3.71 | 3.18 / 3.56 / 3.66 |
| the first order's proof: two reads for the first, local afterwards | 5.01 | 1.59 / 1.92 / 1.98 | 1.60 / 2.05 / 2.08 |
| the STOP check, the witness and the reservation | 2.21 | 2.52 / 3.55 / 4.26 | 2.46 / 3.66 / 3.90 |
| the connection and the signature | 0.49 | 0.22 / 0.28 / 0.29 | 0.20 / 0.27 / 0.28 |
| the last check | 1.47 | 1.51 / 1.64 / 1.72 | 1.46 / 1.70 / 1.77 |
| written to answered | 1.00 | 1.13 / 1.27 / 1.28 | 1.10 / 1.29 / 1.35 |

From the last check to the first byte: median 0.028 ms idle (p95 0.032, max 0.036) and 0.028 ms beside load (p95
0.046, max 0.057). Every order went on a kept connection, and the signature took 0.09 ms.

The outcomes:

| run | sent | late | not yet | first order handed over | worst sent |
|---|---|---|---|---|---|
| idle | 33 | 7 | 0 | 29 ms after its second | 286 ms |
| beside load | 32 | 7 | 1 | 66 ms after its second (one second later) | 286 ms |

* **Late.** Each late order was a late decision that also had the slow read. Each was refused at the handoff, proven
  unsent.
* **Not yet.** The first instruction came under a second after the other process's balance read, so its proof was
  held back. The next second's instruction made it.

**Why the in-process positive tests failed** (`test_sender.py:219` and `test_stage_b_proof.py:421` on 25 December,
`test_pilot_record.py:357` on 97d26f3).

* **The slack was small.** Those tests sent their instruction 200 ms after its second. The sender's own work took
  10 to 15 ms, which left 85 to 100 ms before the ceiling.
* **pytest's garbage collection filled it.** A pytest process with 120,000 to 180,000 objects pauses for each full
  collection. Across one full suite on 9ddd5ac (1,989 tests, none failed) there were 233 of them: median 59.7 ms,
  longest 136 ms, 16 over 100 ms. One of 74.8 ms fell inside a watched sender test.
* **The sender was right to refuse.** A pause in that window makes the order late.
* **Load alone did not reproduce it.** CPU load did not; a heap of 4 million objects paused for 504 ms.

The fix (a14e1cb) holds the sender's clock in those five tests while it acts. Their assertions and every limit are
unchanged. The refusals are still tested on scripted clocks. Nothing was rerun until it passed.

**The two earlier forty-case results, reconciled (Prompt 16; SIMULATED, nothing measured)**
(`request_budget.reconcile_forty`, `tests/test_request_budget.py`). `tests/test_handoff.py` counted 11 of 40 late;
`run_cases` on the earlier path at a 10 ms round trip sent none. The same forty cases, the same 10 ms, the same
300 ms ceiling anchored to the same scheduled second; one outcome per decision; each step adds one difference:

| step | adds to the step before | sent | late | not yet | cases changed |
|---|---|---|---|---|---|
| A | `test_handoff`'s own trace: six reads of 10 ms each (the market's three 200 ms in all every fifth second); its clock moved for nothing else | 29 | 11 | 0 | |
| B | the exchange's own work, 5 ms a read | 25 | 15 | 0 | 4 (6, 13, 28, 35) |
| C | the reservation and SENT commits (4 ms) and the signature (2 ms) | 24 | 16 | 0 | 1 (20) |
| D | the first-order proof (2 more reads), asked again after every late order | 24 | 16 | 0 | none: the first case is sent and proves the market |
| E | the balance's own limit, one a second | 24 | 16 | 0 | none: one proof only |
| F | a new HTTPS connection for every request, two round trips first (the earlier path) | 0 | 30 | 10 | 26 |
| G | instead of F, the pooled path (1 ms to the sender) | 24 | 16 | 0 | the same 26, back to E's outcomes |

The differences: the trace (a read was 10 ms in all there, a round trip plus 5 ms of the exchange's work here, and
35 ms on the earlier path with its two round trips to open a connection); the first-order checks (none there; here
two more reads before the market's first order and after each late one, so on the earlier path, where no order is
ever sent, every order is a first order: eight reads at 35 ms, the 6 ms of local work and the order's own 20 ms
connection make 306 ms before any decision time); the clock (there only reads moved it; here the commits, the
signature and the order's connection come before the last check too; the decision times, 10 to 270 ms after the
second, are the same in both); and the balance spacing (none there; on the earlier path one proof in four would read
the balance within a second of the last, and that second is held back). The decision's own 30 ms in `Assumptions`
belongs to the single-order table above, not to these cases, whose decision times are given.

**The read-only timing diagnostic: built and tested offline, not installed, never run against Kalshi**
(`modes/timing_diagnostic.py`, `kt timing-diagnostic`, `tests/test_timing_diagnostic.py`). It makes the six reads
the sender makes before every order, on one unrelated market the owner names, through the pilot's own connection pool
and with the data key alone; then the data key's key list once and, with `--balance-once`, the balance once (its
value is not shown). It reports, MEASURED in its own process: each new connection's setup, the wait for a pooled
connection, requests on new and on kept connections, reconnections, the client's own work, each sample's six reads,
and each path, as n, median, 95th percentile and maximum, with the errors; and, DERIVED from its 95th percentile and
the assumed 6 ms of local work, how late a later order's decision could come. A request's time includes the
exchange's own work: no round trip is derived from it, and no earlier figure is divided to make one.

* It cannot order or write: no order method, no POST, no ledger, no Stage A record, no STOP change. It qualifies
  nothing and works with STOP set and Stage B off.
* Bounds, checked before the first request: 1 to 30 samples, 1 to 10 s apart, 90 s in all, at most 182 requests,
  one at a time. At Kalshi's documented default of 10 tokens a read (an assumption: `GET /account/endpoint_costs` is
  not read) that is at most 60 tokens a second of Basic's 200 (30 at the default 2 s), leaving at least 140 for
  everything else. The balance at most once, after a 1.1 s pause. It stops at the first 429, at any other failure, and
  when an order list answers in pages (more requests than it counted). It never starts beside a running kt-exec unit
  (the sender, a `kt-exec-run` command), or when that cannot be told, and one run at a time.
* Isolation: it refuses to start as root, with either execution setting in its environment, or when it can enter
  `/etc/kt/exec` or read the key or its settings file. **Before the migration the engine's own user owns the
  execution key and enters its folder, so the diagnostic stays BLOCKED until `kt-exec-migrate apply`**; after it the
  folder is root:kt-exec 0750 and the key root:root 0600, and the diagnostic runs as `kt`.

An owner-run plan, for later (nothing to do now: 5de978a does not contain the diagnostic, and it needs the migration):
1. After a reviewed update that contains it and after the migration, add to `/etc/kt/local.toml`:
   `[timing_diagnostic]` and `enabled = true` (production reads stay as they are for Stage A).
2. `systemctl list-units 'kt-exec-*'` must list nothing.
3. As the engine's user, through the wrapper: `kt timing-diagnostic --ticker <your unrelated market> --samples 20
   --interval 2` (about 40 s, 121 reads, read-only). Optionally once more with `--balance-once`.
4. Set `enabled = false` again, and share the JSON: it holds no balance, position, order, key or account detail.

**Which processes can read which key** (the server, as `deploy/` installs it):

| process | data key | execution key |
|---|---|---|
| `kt.service` (always on) | as configured | **cannot**: `InaccessiblePaths=-/etc/kt/exec` (tested under a real systemd in CI, job `systemd-sandbox`) |
| `kt-shadow.service` (shadow, observe, paper) | reads it | **cannot**: the same, tested the same way |
| `kt-strategy@.service` (the frozen rule) | **cannot**: `/etc/kt` inaccessible, no network | **cannot** (tested) |
| `sudo kt-offline …` (import, parity, rehearsal) | hidden | hidden |
| `kt pilot preview`, `kt pilot run`: the isolated sender (user kt-exec, `kt-exec-sender@.service`, after the migration in "The isolated order sender" below) | loads it | loads it, from its unit's credentials: the only BTC path that does. Signs only its own balance proofs and this market's orders. It runs no feed |
| the pilot's evaluator (inside `kt-shadow.service`, user kt) | reads it (its feeds) | **cannot**: the same sandbox; it holds no execution client and never calls the order endpoint |
| `kt resolve-unknown`, `kt rebind` with `--key execution` | loads it (all reads) | **not loaded**: its id names the ledger's account (tested) |
| Stage A of the execution key, Stage B's preview and execute | loads it | loads it |
| `kt timing-diagnostic` (opt-in, read-only; not installed) | loads it, on a connection pool | **settings not given**, and it refuses to start while it could read the key, its settings or its folder: blocked until the migration (tested) |
| every other `kt` command (`status`, `reconcile`, `fees`, `disarm`, `recover`, `shadow …`, `warmup …`, data-key Stage A, …) | as configured | **settings not given**: removed from its environment before it runs (tested) |

**Since 22 December 2026 the wrapper no longer reads `/etc/kt/exec/env`.** It only names the file
(`KT_EXEC_ENV_FILE`). The engine reads it for the commands in the table that use the execution key, and accepts
exactly the two lines `kt-exec-key` writes; anything else in it is refused and nothing of it used
(`cli.execution_settings`, `tests/test_exec_settings.py`, which also runs the wrapper's own shell text). Each of those
commands still opens the key file only when it signs.

**What remains open to the same user.** The engine user `kt` owns the key file (600) and can read the settings file
(640 root:kt). The two always-on services run as `kt` but cannot see `/etc/kt/exec` (`InaccessiblePaths`, tested
under systemd in CI). Outside those sandboxes, any process running as `kt` can read both files by their permissions:
every `kt` command typed through the wrapper and `sudo -u kt` shells. The wrapper change removes the settings from
commands that do not need them. It does not stop a process running as `kt` from opening the files. Operating-system
isolation (the isolated sender, below) is required before a real BTC pilot (the owner, 22 December 2026). After its
migration the key file is root's alone and only the sender's unit gets a copy. Until Prompt 22 another process of
user kt-exec could read that copy while the unit ran; that is now closed for every process the deployment starts
("Who can reach the execution key", below).

### Who can reach the execution key, and who can submit (Prompt 22)

After the migration, as built and tested. "Can submit" means holding the execution key, which is what a write needs:
the data key's own Stage A proves it read-only at the exchange.

| Process (who starts it) | User, group | Data key | Execution key | Can submit |
| --- | --- | --- | --- | --- |
| `kt.service`, `kt-shadow.service`, `kt feed-check`, `kt …` (the engine; root starts the units, `kt` runs as user kt) | kt, kt | file `/etc/kt/kalshi.key` (0600 kt:kt) | no: `/etc/kt/exec` cannot be opened by kt (0750 root:kt-exec), the services also have it `InaccessiblePaths` | no |
| the strategy sandbox (`kt-strategy@.service`) | kt-strategy | no | no | no |
| the watcher (`kt-watch.service`; off until you turn it on: RUNBOOK, "The watcher") | kt-watch | no | no | no: it can open no folder of the engine's and has no network |
| its facts steps (`kt-watch-facts@kt`, `kt-watch-facts@kt-exec`; they run only with it) | kt; kt-exec, **kt-exec** | not given, and hidden by path (`/etc/kt`, `/run/credentials`). Not out of reach: one that was taken over could open it through `/proc` where a process of its own user and group has it: kt's through `kt.service`, kt-exec's in a `kt-exec-run` command that does not sign, while one runs | no: hidden the same way, its holders run in kt-sender, and its file is root's | no: no network |
| `sudo kt-exec-run <command>` that does not sign (status, recover, Stage A of the data key, …) | kt-exec, **kt-exec** | its own credential copy | no | no |
| `sudo kt-exec-run prodcheck preview / execute / review`, `pilot preview`, Stage A `--key execution` | kt-exec, **kt-sender** | its own copy | its own copy, while it runs | `prodcheck execute` only, through its own gates (one Stage B attempt) |
| the BTC pilot's sender `kt-exec-sender@<run>.service` (only `sudo kt-pilot-start <run>`) | kt-exec, **kt-sender**, non-dumpable | its own copy | its own copy, while it runs | yes, its one approved market, through its own gates |
| root (the owner's sudo login) | root | yes | yes | anything: the administrator is trusted |

How a process of one row is kept from another's copy, and what was checked:

* **By path.** systemd puts each unit's copies in `/run/credentials/<unit>`, and gives every unit with a mount
  namespace (all of the above have one: `ProtectSystem=strict`, `PrivateTmp`) a view of `/run/credentials` that holds
  its own folder only. Checked under systemd: units with `kt-exec-run`'s own properties, signing and not, cannot list
  or read the sender's folder, beside a control showing they ran and read their own copy.
* **Through `/proc`.** Linux lets one process open another's `/proc/<pid>/root` (and through it that unit's private
  credential folder), its open files, environment or memory only when user AND group match, or with CAP_SYS_PTRACE,
  which no unit here has. The key's holders run in the group **kt-sender**, which no other process has and no user is
  in (`kt-server-check` requires both on a migrated server); `kt-exec-run`'s other commands run in kt-exec. And the
  sender makes itself non-dumpable (`guards.undumpable`, `prctl(PR_SET_DUMPABLE, 0)`) right after taking its approval
  and before it reads anything else, so even a process of its own user and group is refused, and no core dump of its
  memory is written (`LimitCORE=0` too, for its start). Checked: `tests/test_undumpable.py` with the real kernel
  call (same user and group: refused; without the call: readable), and under systemd the sender's process groups,
  its root-owned `/proc` entries, and the probes above through its `/proc/<pid>/root`, `fd` and `environ`, beside a
  control that root reads the copy through the same path.
* **What remains.** (1) root, and an unsandboxed process of kt-exec, which only root can start (CI shows it reads
  the copy by its path). (2) Two key holders can reach each other's copies (same user and group; a signing
  `kt-exec-run` command is not made non-dumpable): both hold the same key. (3) Every kt-exec process owns the
  sender's folder: a compromised `kt-exec-run` command (or facts step) could alter the sender's ledgers and the pilot's run record
  (`pilot-run.record`, `pilot_record.py`) in that folder; a command that does not sign still cannot sign with the
  execution key, and Kalshi's own order history and fills (read by the data key) stay the outside evidence a review
  compares. Separate users for the sender's folder would close this and are not built. (4) Signals: a kt-exec process
  may still signal the sender (same user), which can only stop it, never make it send.

### The isolated order sender: built and tested offline, not installed

`src/kalshi_trading/modes/sender.py`, run as `kt pilot run --run-id <run> --approval-file <file>` inside
`deploy/systemd/kt-exec-sender@.service`. The old in-process pilot path is retired: it refuses unless a test hands it
stand-in feeds, and a sender preview cannot arm it.

* **Who holds what.** The shadow run (user kt, `kt-shadow.service`) owns the feeds and runs the pilot's evaluator,
  which decides; it holds no execution key and never calls the order endpoint. The sender (user kt-exec) decides
  nothing: it reads the evaluator's instruction, checks it, and sends the order itself. After the migration the
  execution key file is root's (600 root:root); systemd hands a copy to the sender's unit alone
  (`LoadCredential=`), and the engine reads it from `$CREDENTIALS_DIRECTORY` (`Credentials._credential`). kt cannot
  open `/etc/kt/exec` at all.
* **The interface.** One Unix socket, `/run/kt-pilot/pilot.sock` (660 kt-exec:kt in a 2750 folder). The sender
  accepts one peer: uid kt (`SO_PEERCRED`) inside `kt-shadow.service` (its `/proc/<pid>/cgroup`). Messages: hello,
  accept or refuse, health every second, order, outcome, stopped, done. No message asks for a signature, and none
  carries one.
* **What the sender checks itself, for every order.** The run's session token; the market and run it was armed for;
  a whole second inside the market's life, after the arm and after the last one; side, count 1, a limit inside (0, 1)
  and a fair value inside [0, 1], as decimals of at most 32 characters; the decision made within 300 ms of its second;
  and a deadline that agrees with its own (the scheduled second + 300 ms on CLOCK_MONOTONIC, within 100 ms). Anything
  else ends the run, nothing sent. Then the engine's own checks (STOP, halts, unresolved orders, the market, the fee
  row, the margin, the account drift, the binding, the caps) and the last check at the hand-over, after the connection
  is taken and the request signed: STOP (either folder), a latched break, stale health, the market, the authorization,
  the key, and the deadline. Past it: not sent, recorded, the budget untouched.
* **Its ledger.** `/var/lib/kt-exec/state`: its own pilot ledger, its own check ledger (both keys' Stage A and Stage
  B), its STOP, its balance stamp, its reports. The feed owner publishes its evidence and a copy of its control ledger
  (the permissions, the approvals) in `/var/lib/kt/state/published`; the sender uses the copy only if its digest is the
  one the evidence names, reads this boot's own record of the permissions (`/run/kt-permit`) itself, and records the pilot's exposure in its own ledger (`sudo kt-exec-run exposure`).
* **Its lifetime.** `sudo kt-pilot-start <run id>` asks for the preview's phrase on the owner's terminal with echo off
  (Prompt 22: it takes the run id alone, refuses anything else given and any input or output that is not a terminal,
  and puts the terminal back however the prompt ends; `pilot preview` shows the phrase on the terminal only and
  revokes its approval at once if it cannot), writes it for kt-exec alone in
  `/run/kt-exec/arm/<run>` and starts the unit. The sender reads the file once and removes it, refuses a used ledger,
  and ends at the market's close, a cap, a fault, STOP, `kt disarm` or a stale link. The unit is never enabled and
  never restarted. A restored or copied ledger arms nothing: an arm needs a fresh preview, its phrase typed again,
  both keys' fresh Stage A and the proofs at the arm. **The residual (owner, 23 December 2026: a restored or copied
  ledger must never authorize trading by itself).** A pilot ledger copied back, or restored with a snapshot, from
  before its run no longer shows that the run was used or what it spent. Since P2 (Prompt 17) the pilot keeps its own
  record beside its ledger, `pilot-run.record` (`pilot_record.py`): the run, written and synced when its authorization
  is consumed and before any permit exists, and each order, written before its reservation commits. Any run on it
  refuses every later preview and arm, for any market; an order on it that the ledger lacks, or the reverse, refuses
  and halts; a record that cannot be read or written does the same. What it cannot see: the record and the ledger
  restored together (a whole folder or machine), or removed together. Then Kalshi's order history (the client order
  ids the record listed), your off-machine record and a fresh preview and phrase stand. Not built, for later review:
  a data-key read of the account's KXBTC15M orders at the preview, which would also catch a restore of the whole
  machine for every order that reached the exchange.

**Migration (not run).** Owner, on the server, with STOP set and after reviewing an update that contains it:

    sudo bash /opt/kalshi-trading/deploy/admin/kt-exec-migrate plan
    sudo bash /opt/kalshi-trading/deploy/admin/kt-exec-migrate apply
    (add the [pilot] lines it prints to /etc/kt/local.toml)
    sudo bash /opt/kalshi-trading/deploy/admin/kt-exec-migrate check

Afterwards both keys' Stage A are run again as kt-exec (`sudo kt-exec-run prod read-check --key data|execution
--ticker ...`), and Stage B's preview and execute also run through `sudo kt-exec-run`, unchanged otherwise. Rollback:
`sudo bash /opt/kalshi-trading/deploy/admin/kt-exec-migrate rollback` puts every owner and mode back as the bootstrap
and `kt-exec-key` left them and removes the unit and the two scripts; the user kt-exec and its folder stay (its
ledgers are records). `kt-emergency-stop` sets both STOP switches first, then stops the sender's units (the pilot's
`kt-exec-sender@`, and any command started with `sudo kt-exec-run`, whose units are named `kt-exec-run-<time>-<pid>`),
with or without `--keep-service`, before it disarms as kt and as kt-exec. Its closing summary counts each user's own
ledgers, labelled: `kt status` run as kt-exec shows the sender's folder alone (`sudo kt-exec-run status`), where Stage B's
record and the pilot's ledger are. `kt-update` counts both the same way before it refuses to update under something
armed, and also refuses while a sender or `kt-exec-run` unit runs (`--even-if-armed` stops them first).

**Where each check runs.**

| Check | Pure mock (in one process) | Real processes over TLS to a local fake venue (`tests/test_sender_e2e.py`, signing job) | Real systemd (CI, disposable machine) |
| --- | --- | --- | --- |
| Instructions refused (token, market, before open, part second, limit, count, deadline, late decision, replay) | `tests/test_sender.py` | a forged session token; a replayed instruction | |
| Shadow-only authority, a rehearsal or an old preview cannot arm | `tests/test_sender.py` | shadow-only authority and a plausible paper signal: no request, no socket | |
| A look-back 1 ms short, a feed owner restarted before the arm, a 5 pm market | `tests/test_lookback.py`, `tests/test_sender.py`, `tests/test_evaluator.py` | each refused before anything is asked | |
| STOP during the checks, late at the sender, a slow read: not sent, ledger and budget agree | `tests/test_sender.py`, `tests/test_handoff.py` | STOP during the first order's checks; a first order past its deadline, then a fresh one sent; the forty seconds | |
| A brief feed break after the hand-over | `tests/test_evaluator.py`, `tests/test_sender.py` | the pilot ends at once; nothing later is acted on | |
| Lost acknowledgement: one POST, UNKNOWN, no resend | `tests/test_sender.py` | one POST, UNKNOWN, found read-only by the data key, never resent | |
| One allowed order, filled and reconciled | `tests/test_sender.py` | sent by the sender itself, the execution key signing only its balance proofs and the POST | |
| A sender killed after the arm | `tests/test_pilot_live.py` (a restart after a fault arms nothing) | never re-armed; the budget never reset | |
| Keys from the unit's credentials; systemd's own modes | `tests/test_execution_key.py` | (keys given as files) | `tests/systemd/sender_isolation.sh` |
| The key file: only the sender's unit gets it; kt, kt-strategy and kt-exec outside the unit cannot read it |  |  | `tests/systemd/sender_isolation.sh` |
| The unit's credential copy while it runs: kt and kt-strategy cannot read it; units with `kt-exec-run`'s own properties (signing and not) cannot read it by its path, through the sender's `/proc/<pid>/root`, its open files or its environment, each beside a control; an **unsandboxed** kt-exec process (only root starts one) can read it by its path | `tests/test_undumpable.py` (the real prctl: closed to its own user and group) |  | `tests/systemd/sender_isolation.sh` |
| The sender runs in the group kt-sender and is non-dumpable before it loads a key | `tests/test_sender.py` (the order; a refusal when the kernel does not take it) | every sender of `tests/test_sender_e2e.py` makes the real call | `tests/systemd/sender_isolation.sh` (its process's groups, its `/proc` entries root's) |
| Only `kt-shadow.service` reaches the socket; a kt process in `kt.service` is refused | `tests/test_link.py` (fake `/proc`) | the peer's uid only (one user, no units) | `tests/systemd/sender_isolation.sh` |
| The migration: apply, check, rollback | `tests/test_exec_migrate.py` (dry run) | | `tests/systemd/sender_isolation.sh` |

Limits, as built:

* The sender trusts the feed owner's data-quality claims (the eight markets, the ladder comparison, the history, the
  evaluator's coverage): it cannot see the feeds and does not say it does. Its own checks are about money and
  authorization.
* The evaluator must be running inside the shadow run from before the input coverage begins; a shadow run restarted
  later has to cover the look-backs again.
* After the hand-over the paper path for that market is closed, and the market counts as faulty for later gates.
* `ProtectProc=default` in the sender's unit, so it can read the peer's cgroup; the feed units keep `invisible`.
* While a sender runs, an UNSANDBOXED process of user kt-exec can read its credential copy by its path (CI shows
  it can). Only root starts one; `kt-exec-run`'s units and the sender's unit are sandboxed (below).

## 10. Stage B's one record (round 15R)

**The problem, reproduced on 9111d77 before it was fixed.** `kt-exec-migrate apply` switched Stage B's commands to
the sender's folder (/var/lib/kt-exec/state/prodcheck.db) and left the engine user's ledger
(/var/lib/kt/state/prodcheck.db) where it was. Each side read only its own file: a fill on record there lost its proof,
a halt there was no longer seen, and a fresh Stage A in the new, empty ledger let a second $5 check through (two orders
in all, on the mock exchange). `tests/test_stage_b_record.py` repeats that sequence: it is now refused, and one order is
sent in all.

**The rule.** Exactly one prodcheck.db is Stage B's record. Two things name it, and both must agree:

* the pointer `/etc/kt/stage-b-record` (root:kt 0640: both engine users read it, neither can change it), written only by
  `kt-exec-migrate apply` and `rollback`, as root, in one rename;
* the ledger's own marker (meta `stage_b_record`): authoritative under the pointer's id, or superseded toward the record.

Every Stage B write is refused anywhere else and whenever the two disagree: both keys' Stage A, the preview, the order,
recovery, a settlement read into the ledger, `kt clear-halt`, `kt rebind` and `kt resolve-unknown` on that file. The
record is asked before the file is opened (a missing record is never made anew) and again once its writer lock is held,
which the migration's steps also take. `kt status` shows the record on each side. A server never migrated has no pointer
and keeps its one ledger, as before. `kt disarm` still revokes authorizations everywhere: it only takes authority away.

**What the migration does.** With the STOP switch set and no sender running, `apply` first inspects both ledgers, each
as its own user and read-only, and changes nothing if any of these is true. The recovery for each:

| Found | Where | Recovery |
| --- | --- | --- |
| a Stage B attempt (any order, whatever its status) | either ledger | It stays the record (no import). Reconcile it read-only (`kt prodcheck recover`) and keep the layout. |
| an unresolved order, or a reservation | either | `kt prodcheck recover`. Nothing moves while it is open. |
| a halt (other than the migration's own) | either | Find out why (`kt status`). A migration never clears a halt. |
| an armed authorization | either | `kt disarm`. |
| an order the witness saw that the ledger lacks | either | The ledger was replaced by an earlier copy, or the attempt stopped before its reservation: owner review with Kalshi's own records. |
| a file that cannot be read as a ledger | either | Look at it. Unknown is never taken as empty. |
| a sender's ledger already the record under another id, or with history | sender's | Conflicting records: owner review. |

Otherwise it marks the old ledger superseded (its Stage A records stay there, as records, and it gets a halt), makes the
sender's ledger the record (made new, if absent) and writes the pointer. Each step can be run again: stopped after the
first or the second, neither side takes a Stage B write, and `apply` run again finishes with the same id. Both keys'
Stage A must then be run again on the sender's side (`sudo kt-exec-run prod read-check --key data|execution ...`): a
Stage A made before the claim does not count there, even copied in.

**Rollback** is refused while any ledger in the sender's folder holds history (an order, an unresolved order, a halt,
an armed authorization): going back would be a path that could spend again. The recovery is to stay migrated. A clean
rollback does the same steps in reverse. The old ledger is the record again, still halted: clearing that halt is yours
(`kt clear-halt`), and both Stage A checks must be run again. Stage B and the BTC pilot keep separate budgets and
separate ledgers throughout.

**The witness.** `stage-b.witness`, next to the record, gets one line for each Stage B order. Since E2 (a separate
change for your review) the line is written and synced BEFORE its reservation is stored, and so before anything is sent.
If it cannot be written, the attempt is still reserved, then proven unsent (UNSENT, nothing charged, halted). A record
that does not hold an order its witness names was replaced by an earlier copy, or the attempt stopped between its line
and its reservation (nothing was sent then). Either way nothing is previewed or sent, and Stage B does not count as
passed. A crash in that short interval therefore spends the attempt even though no intent was stored: owner review.

**Recovering an uncertain order: `kt prodcheck recover`.** Read-only on the exchange and signed by the data key only; it
works with STOP set and `prodcheck.enabled = false` (it needs `production.read_enabled`). Before the migration it is `kt
prodcheck recover`, after it `sudo kt-exec-run prodcheck recover`; neither wrapper gives it the execution key. By itself
it shows what the record holds, what the exchange shows and what an apply would write, and changes nothing (exit 3 while
something can be applied or the order is open, 0 once it is final and agrees, 1 for a contradiction). A separate
`--apply --plan <the code it showed> --by "<name>"` reads everything again and writes exactly that, in one transaction
with one journal line, or refuses. It never writes to the exchange, resends, arms or clears a halt, and a second run at
the same moment is refused by the record's writer lock. It reads, in this order: the data key's own key list, only when
it is not the data key the attempt's preview recorded (that list must show the attempt's execution key, or nothing else
is read); the archive's cutoff; every order of the unrelated market in subaccount 0, live and archived, each list to its
empty cursor; the order's fills, live by order id and archived by market (the archive cannot filter by order); then the
position and the settlement. A fill seen in both tiers is counted once.

| the exchange's records show | what an apply writes |
|---|---|
| the order (its exact client id), terminal, its fills adding up and matching, and its end proven: a whole fill, or the same count from its own answer or Kalshi's written statement, or a settlement that leaves no room for more (RUNBOOK.md, "An order whose outcome is not proven") | FILLED, PARTIAL or ZERO_FILL; actual cost and fees charged, the rest of the reservation released |
| the order, terminal, with less than the whole filled and no such proof, whatever its age; or a position (once settled: the settlement's counts) that the account's listed orders do not explain | nothing: it stays open, its reservation held. Until the build of 28 December 2026 this ended as a final ZERO_FILL or PARTIAL |
| the order, with fills still being published, less than its own answer reported, or a list that could not be read (429, an error) | nothing; look again later |
| records that contradict the intent or each other (price, side, size, type, subaccount, user id, fees, cost, more filled than its own answer reported, two orders with its client id, the live list against the archive, a fill the record holds that the exchange does not) | nothing, exit 1: the order unchanged, its reservation held |
| no order with its client id, the intent SENT, ACKED or UNKNOWN | nothing (SENT becomes UNKNOWN): never taken as proof that it was not delivered. Two things close it: the exchange's own documented refusal of it, kept beside it (REJECTED), or Kalshi's written statement that nothing of it filled (RESOLVED_ABSENT) |
| no order with its client id, the intent RESERVED (its SENT mark was never stored), ten minutes after it was reserved | UNSENT, nothing charged: the one write comes only after that mark |

An apply that changes the order also halts the record ("went from SENT to FILLED on the exchange's records"): an
order whose process died after writing it, like one whose answer was lost, counts for Stage B only after you have
reviewed what recovery found and cleared that halt yourself.

Stage B's proof (`stage_b_proof`) is stored once, by `execute` or by a recovery's apply, while the market is open: an
exchange-confirmed fill or partial fill, reconciled, with the position matching the fills. It is kept through
settlement. A mismatch halts. If the market settled before the position could be compared, or a partial fill's end
stands on Kalshi's written statement, the fills and the settlement are kept and the proof stays unmade: that one is
yours to judge. Stage B counts as passed only with the proof, nothing unresolved and no halt; a halt that recovery found
or kept is cleared by you alone (`kt clear-halt`), after your review. An attempt that filled nothing, was rejected or
failed is spent without qualifying, and no second attempt is authorized. A reconciled open position in that unrelated
market does not block the BTC pilot (the pilot checks its own market only).

Not verified on real records (each fails closed): that an order's `taker_fees_dollars` always equals the sum of its
fills' `fee_cost` (a difference that rounding explains, less than $0.0001 for each fill, is accepted and the larger figure
charged; with any other the order stays open, or its proof is void, for your review), and where a rebate shows (the fee-rounding page names no
response field); whether the single-order read serves archived orders; that the lists read with `subaccount=0` hold
every order of the execution key's subaccount (the single-order read takes no subaccount, `subaccount_number` may be
omitted, and an order naming another subaccount halts). The cutoff's fields are RFC 3339 times (OpenAPI 3.42.0); they
are reported, never relied on: both tiers are always read. A temporary 404, an order listed as not yet terminal, or
fills that do not yet add up change nothing and are read again on the next run (`tests/test_stage_b_recovery.py`).

**The proof checked again (P1, Prompt 17).** A stored proof cannot see a later fill by itself, and recovery never reads
a settled order again. `stage_b_recovery.recheck` does: with the data key it reads the order's lists (live and
archived), its fills (live and archived), the settlement, and while there is none the position, at most two pages a
list, nothing retried, and compares them with the record. Reproduced before the change on 7633eb1: a fill shown after
the record settled left `stage_b_passed` true (`tests/test_stage_b_proof.py`, its first test).

Every row it reads is kept whole in the record before it is judged (`stage_b_evidence.py`): the exchange serves some
of it for a limited time only, and a settlement has no archive (`docs/KALSHI_API_NOTES.md`, "How long the records of a
settled market stay readable"). **Run `kt prodcheck recheck` on the day Stage B's market settles.** It asks for the
settlement whatever the order's own lists gave, prints what is kept, and shows a 12-character code of it. (After a
refusal for the rate limit it asks for nothing more, says so, and is run again in a minute.) What it read then is also
judged then, against the record's fills and the market's own result, and every later check holds the settlement
against what was kept: a contradiction is not lost with the day. Ctrl-C, a stop or a page that goes away ends it: run
it again. The code changes with every record that is kept: write down each new one with its date; a record restored
from an older copy shows an older one. The settlement counts as kept once one reading of it gave all that the proof
needs (its result, payout, counts, fee and cost): a damaged reading after that takes nothing from it. Where the list
shows two of this market that do not say the same, neither counts, nor do two that say the same while any other
reading says otherwise; and where it could not be read to its end, nothing of it does. **Once this record was shown
two settlements that differ, on whatever list, the one listed now counts only beside the market's own record,** which
says which result is right: `recheck` reads that one, the pilot's own check does not, and until it has given a result
neither says `valid`. Run `recheck` that day and every day until it has: a settlement that is listed no more leaves
every later check `incomplete`, whatever the archive says, until you separately decide otherwise. That holds as well
where nothing of it could be kept: once this record saw the market settled, a position that still shows is an earlier
state and counts no more. While the attempt is not proven (its answer was lost, say) the same command keeps the
settlement too and judges nothing (`no_proof`): `prodcheck recover` does, and is run the same day.

| when it reads the exchange | what follows |
|---|---|
| `kt prodcheck recheck` (yours, any time; with STOP set and Stage B off) | valid: kept as the last check; incomplete: nothing; invalid: below |
| `kt prodcheck status --order-id`, when Stage B is on, proven and its record is here | the same, after the settlement is read |
| the BTC pilot's preview, and again at its arm (the sender, before anything else there) | only `valid` lets either go on; a preview made while it was valid never stands in for the arm's own read |
| no request: the sender's own check of the two keys' records, before every order and every 5 s | it reads the record's file: an invalidation written there by any of the above stops a running pilot before its next order, latched (`pilot_keys.records`) |
| never: a decision, an order, a feed, `kt status` | `kt status` shows what the record holds |

A contradiction invalidates the proof (meta `stage_b_proof_invalid`) and halts the record, in one transaction: a fill
the record lacks or one that reads differently, the order's filled count, cost or fees (beyond rounding), the settlement's payout or its
count of contracts against the record's fills, a result that the market's own record shows now and that differs from its settlement (one that
was only kept earlier concludes nothing until the owner's check reads that record again), the position, a second order
with its client id, a fill or an order that names another subaccount or market, or one that is listed twice with unlike terms that
never change (price, side, size, client id). A settlement that leaves out its result, a count, its fee or its cost, or whose fee or cost
differs from the fills', or whose payout in cents is not the one in dollars, is `incomplete`; so is an order whose filled and
remaining counts are more than its size. Not compared: the deprecated `side` and `action` beside `outcome_side` (how Kalshi fills them
for these orders is not stated), and a fee total or cost that the order leaves out (its fills state both). Where the live list and the archive both show an order or a fill, their fees may differ by less than rounding
explains (an order's total by $0.0001 for each of its fills; one fill's fee by $0.0001, or from three fills on by that for each
fill but one, because of what Kalshi gives back): both are right then, and so is an order's total that only one of them shows. A
fill whose two fees are further apart is a contradiction. An order whose two totals are, and a fill with a fee in one list and
0.0000 in the other, are `incomplete`: one list is behind. The invalidation survives restarts, and clearing
the halt does not touch it: `stage_b_passed` stays false, and with it every pilot gate that needs Stage B. Whatever
could not be read, or reads as an earlier state (a 404, an order or fill listed late, a 429, a position of 0 while the
settlement is not yet listed), is `incomplete`: nothing is concluded or invalidated, and the pilot refuses until a later
check is valid. A partial fill with its remainder canceled, records moved to the archive or listed in both, and a
normal settlement stay valid; an open, reconciled position needs no settlement first.

Reinstating is yours alone. `kt prodcheck review-proof` (read-only) shows what a fresh read finds, what would be written
and why it cannot be. It can be only when the order's own records agree with each other (its fills add up to its
filled count, fees and cost, each within its terms and limit, the total within its reservation, no fill the record holds
changed), the settlement or the position matches them, and the market's own record shows no other result than its settlement (now, or
when this record last kept it; where it has given no result, now or before, nothing is reinstated on a settlement that this
record was ever shown differently). **Do it the day the
invalidation is found:** once the market has settled it can be only while Kalshi lists the settlement, and Kalshi does not say for
how long. `kt prodcheck reinstate-proof` (no argument: it asks for the phrase review-proof showed on your terminal, echo off) then
writes exactly that in one transaction, if a new read still shows the same records; the halt stays for you to clear.
Activity from outside the record (an order made on the website in that market), a fill beyond the order's size or
reservation, and a changed fill are never reinstated: Stage B stays failed, the pilot blocked, and no second attempt is
authorized. A market settled other than yes or no is invalid and this code cannot reinstate it. What Kalshi lists first of a
settlement may not be its last word: where the record holds another result or payout than the list shows now, the review shows
both (`settlement`), and the reinstatement puts the one listed now in its place; the journal keeps the other. The reinstatement
and `recover --apply` also keep the rows that their own read was given, in the same transaction.

**The operator path under a real systemd** (CI job `stage-b-operator`, `tests/systemd/stage_b_operator.sh`, two
runs: `complete` and `crash`). On a disposable GitHub ubuntu-24.04 machine, after `key_isolation.sh` has made the users
kt and kt-strategy and installed the unit files: the migration (`plan`, `apply`, `check`) makes kt-exec; both keys'
Stage A, the preview, the order and recovery go through the commands you type (`kt`, `sudo kt-exec-run`,
`sudo kt-emergency-stop`); each runs the engine's own command line, credential loading (systemd's `LoadCredential=`),
Ed25519 signing and HTTPS, against a local fake exchange on 127.0.0.1 that verifies every signature. The account has no
order before Stage B: who it is comes from the data key's key list and the execution key's own balance read, and no
trade is made to learn it. Before the one order it refuses an execute with each STOP switch set alone, with both, and
after the emergency stop, each without a reservation (no attempt spent; the used approval is refused again). `complete`:
the one order, FILLED, proven and passed. `crash`: the exchange holds the order's answer back; meanwhile the script
checks who can read the command's credential copy and who can start another kt-exec process, then runs
`sudo kt-emergency-stop`, which stops the command before the answer arrives (its summary counts the sender's unresolved
order; before this round it read the engine user's ledgers only and showed 0). The intent stays SENT, the money reserved.
`sudo kt-exec-run prodcheck recover` (Stage B switched off, STOP set, data key only, reads only) runs first while the
exchange's lists still show the order ended with nothing filled: it stays open and nothing changes. Once they show the
fill it shows a plan, and its separate `--apply` settles the order as FILLED with its proof and halts the record for your
review; only after `kt clear-halt` does Stage B count. The same script then does this for the pilot's own ledger, and records
a made-up statement of Kalshi's about an order that no list shows. Both runs end with a
second preview refused ("no second attempt is authorized") and one order in all at the exchange. Stand-ins (labelled in
the script): the exchange, the two keys, the server's virtual environment (this checkout under the CI's Python and the
locked cryptography), `/etc/kt/local.toml` (Stage A and Stage B switched on, one made-up verified fee row) and the
offline test-venue settings in `/etc/kt/env`, which the engine honours only offline (`KT_OFFLINE=1`) and refuses
otherwise, writing nothing. Not there: the real exchange, a settlement (the in-process tests settle), the pilot's sender
(`sender_isolation.sh` runs it, with the refusal of a wrong service under the same user), a whole-machine restore.

**What no local record can do** (do not rely on it):

* A restore of the whole machine (a Lightsail snapshot) takes the pointer, both markers and the witness back together.
  So does a restore of the sender's whole folder (the test shows it). Nothing on the machine can tell. After any
  restore, treat Stage B as unknown until you have compared Kalshi's own order history (website, or
  `kt prodcheck status --order-id` read-only) with your own off-machine note of what was sent. Nothing can be sent in
  any case without a fresh preview, a fresh approval phrase and both STOP switches cleared by you.
* An old binary ignores the pointer and the markers. The installed 4b567bd obeys two things that still stop it after a
  migration: its engine refuses on the superseded ledger's halt before every order, and the execution key and its
  settings are no longer readable by kt (root:root 0600 and root:kt-exec 0640). Clearing that halt by hand, or
  re-running an old `kt-exec-key` that installs a key for kt, takes both away.
* An attempt that never reached the exchange, lost in a whole-machine restore, cannot be seen anywhere. Its money was
  never at risk, but your rule that an attempt is spent once an intent exists cannot be enforced across such a restore.
* The ledger restored alone. An order that failed before any send (the connection never opened) spends the attempt,
  and its witness line refuses the restored ledger. Since E2 (a separate change for your review) the witness line is
  written and synced BEFORE the reservation: a crash at any point after it, restored or not, refuses every later
  preview (`tests/test_restore_evidence.py`). What remains: a witness that could not be written at all (a full disk:
  the attempt is then reserved, proven unsent, and halted) AND a restore of the ledger alone from before it. Nothing
  was sent in that case either; your off-machine record is what shows it.
* The BTC pilot's ledger (`pilot.db`). Used once, it refuses every later preview ("budgets never reset"). Restored
  alone or deleted, it looked unused, and a preview for a different market offered a fresh $5 (reproduced in
  `tests/test_restore_evidence.py` before the fix). Since P2 the pilot's own record beside it (`pilot-run.record`, the
  run and each order written ahead) refuses that preview for every market and lists the orders the ledger lacks
  (`tests/test_pilot_record.py`). What remains: the record and the ledger restored or removed together, as with
  Stage B's witness. The pilot's budget is separate from Stage B's: neither record counts the other's.

**Your off-machine record** (on the iPad, not on the server; no keys, key ids, account or user ids, or balances).
Write it after each Stage B step (preview, execute, recover) and after any migration:

```
UTC time:                     installed commit:
record: /var/lib/kt-exec/state/prodcheck.db  (before the migration: /var/lib/kt/state/prodcheck.db)   pointer id:
witness lines:                intents in the record:
each attempt: run id | client order id (kt-...) | order id | status | filled | cost | fee
Stage A, data key (time):     Stage A, execution key (time):
STOP switches: feed owner's present?   sender's present?
halts (their text):
BTC pilot (when one is ever armed): run id | market | each order's client order id (kt-...) | status | cost | fee
```

**The rule.** If this record is missing, or it disagrees with the machine or with Kalshi's order history (the website,
or `kt prodcheck status --order-id`, read-only), keep both STOP switches set and Stage B switched off, preview nothing,
and treat any attempt that may have existed as spent: owner review, and no second attempt is authorized.

### Reviewing the terms without an approval: `prodcheck review` (round 20)

A preview stores an approval that execute accepts for five minutes. Up to 8665c1d nothing tied it to the Stage B
switch: switched off and on again within those minutes, it was still usable. From Prompt 21 on it is void after any
such cycle (below: "Stage B's switch, recorded"). The review shows the same terms and stores nothing:

    sudo kt-exec-run prodcheck review --ticker <market> --side yes|no --count <n> --limit <price>

**When it runs, and only then** (`cli._review_blockers`, read from the files before the first request and again after
the last): Stage B switched OFF (`[prodcheck] enabled = false`); production reads on; as kt-exec, through
`kt-exec-run`, on a migrated server (its `sender_state_dir`); both STOP switches set, each examined (a switch that
cannot be examined is not verifiably set); Stage B's record is the migrated sender's ledger (the root-owned pointer and
its marker agree), readable, not halted or superseded; no attempt on it (no order, reservation, witness line, fill,
settlement or Stage B proof, nothing unresolved); no approval armed and no run armed in any ledger of the sender's
folder; and no Stage B write under way: it holds the record's writer lock SHARED for the whole review (it never makes
that lock file), so a preview, an execute, a recovery or a Stage A refuses while it runs. Anything else refuses, and
`kt-exec-run` refuses an option before the command, `--config` anywhere, and a `--key` given twice, abbreviated or
other than `data` or `execution`, before anything runs.

**What it checks: exactly the preview's own code** (`prodcheck._checks`, which the preview calls too), in its order:

| Check | Review | Preview |
| --- | --- | --- |
| The environment is production; no intent on the record; the record is the record | yes | yes |
| The execution key's Stage A: passed, this account and subaccount, the two-key binding, within 24 hours, after the record was claimed | yes | yes |
| The data key's Stage A: passed, this data key, within 24 hours, after the record was claimed | **yes (added)** | no |
| The key list, read with the data key: the execution key exactly `read` and `write::trade`, integer lock 0; the data key read-only, account-wide | yes | yes |
| The execution key's own balance read (its one request), within the machine's one-a-second balance limit | yes | yes |
| The binding equals the one the execution key's Stage A recorded | yes | yes |
| The market: not crypto, not a protected 5 pm event, unrelated, open, its close time more than a minute away by this machine's clock (since the second update), its ticks; no position and no resting order (this subaccount and account-wide) | yes | yes |
| The wire terms (YES perspective, never worse than the limit); the fee rule (verified row, the exchange's fee type and multiplier, membership); the expected fee and, apart from it, the reservation; the $5 ceiling | yes | yes |
| The exchange's own status, read with the data key: it takes orders on the market's exchange shard now; a pause, and a status that cannot be read, both refuse (since the second update; `docs/KALSHI_API_NOTES.md`, "Market status") | yes | yes |
| The money on the market's exchange shard, read with the data key: the shard is told by the exchange's own answers (the market's `exchange_index`; its event's must agree), and the balance there, in this subaccount, covers the order's maximum total cost, both as the balance asked for that shard and as that shard's row in the same answer's list of every shard (since 1 January 2027) | yes | yes |
| The guard above, again, after the last read | yes | no (the preview has its own refusals) |
| An approval, a phrase, a run id, a hash | **no** | stored |
| Execute's own checks (the approval and its expiry, the binding and terms read again, both STOP switches, the reservation, the last look) | no | no (execute runs them) |

**Who signs what.** The same ten requests as the preview, every one a GET, refused by the client before it is signed
otherwise (`kalshi_client.ReviewClient`, which has no order, permit or write-gate method at all): the data key's key
list, the execution key's balance read, then the data key's market, event, series, position and two order lists
(this subaccount, then account-wide), the exchange's own status (since the second update), and last the data key's read
of the balance on the market's exchange shard (since 1 January 2027; it is the command's second balance request, asked no sooner than 1.25 seconds after
the first was ANSWERED: Kalshi's balance limit of one request a second, kept with a margin). An order is impossible in a
review: the client cannot make one, the record is opened read-only, nothing is stored for execute to accept, and the
review runs only while Stage B is off and both switches are set.

**What it shows.** The exact terms (the order, the wire price, the count), the maximum purchase cost, the expected fee,
the fee reservation (labelled as the conservative bound a real order would reserve, not a cost) and the maximum
all-in amount against the $5.00 ceiling, under REVIEW ONLY. Key ids, key fingerprints, the account string and the
exchange's user id are redacted. A review locks no price (a preview and an execute read the market again) and does not
qualify Stage B or use the attempt.

**What it leaves on the machine** (none of it a Stage B record, an approval or a reservation):

* SQLite's side files. A read-only reader of a WAL database whose `-wal` and `-shm` files are absent creates them: an
  empty `-wal` and a 32 KiB `-shm`, beside each ledger the review reads in `/var/lib/kt-exec/state`, owned by kt-exec,
  with the database file's own mode (SQLite gives them that), in that 0700 folder. They hold no record; the next writer uses them, and its clean close, as the last
  connection, removes them. The database files' bytes do not change.
* The balance stamp, `/var/lib/kt-exec/state/balance.stamp` (kt-exec, 0600): the boot id and a monotonic clock
  reading, written under an exclusive lock at each balance request of a command a person runs (Stage A, the review,
  the preview, the execute) and again when that request has been answered or has failed. The next balance request of
  any such command waits until 1.25 seconds after that answer (at most 1.25 seconds, before anything is stored or
  used), so that two of them never reach the exchange inside one second whatever their connections take; the pilot's
  sender keeps the same file and the same 1.25 seconds, and once it is armed it waits for nothing: an order's proof that
  would come too early is not asked, and that signal is recorded as `not_yet`. No account data. Until 1 January 2027 only the review took it; the
  preview and the execute, which since the shard check ask the balance twice each, then asked both inside a second
  (`tests/test_balance_limit.py`). Commands started at the same moment in two terminals are spaced from each other's
  requests only, not from the answers: run Stage B's commands one after the other.
* The journal. systemd's lines for the review's unit (started, finished), with the fixed description `kt-exec-run: one
  engine command as kt-exec`; before this change the description was the command line, which repeated execute's
  approval phrase in the journal. sudo itself still logs every command line it runs; since Prompt 21 no phrase is
  ever on one (execute and reinstate-proof ask for it on the terminal: "Approval phrases: shown and typed on your
  terminal" below).
* Interrupted (a dropped session, `systemctl stop`, Ctrl-C), there is nothing to undo: it wrote nothing, its lock goes
  with its process, and systemd removes the unit's credential copy when the unit ends.

**Updating to it, and back.** `kt-exec-migrate apply` installed `/usr/local/sbin/kt-exec-run`, and an update never
runs the migration again. From this change on, on a migrated server (the record pointer names the sender's ledger), the
bootstrap that every update runs puts the wrapper of the code it installs in its place, so updating from b3e31b9 with
its own `kt-update` installs this one; nothing else of the migration changes. A rollback to b3e31b9 leaves this
wrapper in place (b3e31b9's bootstrap does not install it): it works with b3e31b9's code (the `review-update` CI job),
and one command puts b3e31b9's back, from the code the rollback checked out:

    sudo install -m 0755 -o root -g root /opt/kalshi-trading/deploy/bin/kt-exec-run /usr/local/sbin/kt-exec-run

From Prompt 21 on, the bootstrap also puts `kt-pilot-start` and the sender's unit (then `systemctl daemon-reload`) on a
migrated server, so a later change to either reaches it by an update; both are unchanged since the migration, so an
update now rewrites neither. `kt-exec-migrate check` does not compare these files; `kt-server-check` does (below).

**Revoking an approval, and seeing that none is left.** `sudo kt-exec-run disarm` revokes every unused approval in the
sender's ledgers (it needs no writer lock), and from Prompt 21 on also records Stage B's switch off; `sudo kt-exec-run
prodcheck off` does both for Stage B's record. `sudo kt-exec-run status` then lists no `armed_authorizations` in any
ledger and shows `stage_b_switch` with `"state": "off"` and `"holds_now": false`. A review that passes has itself found
none armed at that moment (it refuses otherwise).

### The server check on each layout (Prompt 21)

Up to 8665c1d, `kt-server-check` expected one layout only, the one the bootstrap sets up before the migration:
`/var/lib/kt/state` 0700, `/etc/kt/exec` root:kt, the execution key kt:kt and its settings root:kt. It was written
before `kt-exec-migrate` existed and was never changed with it, so on a correctly migrated server it failed those four
lines (December 25). The bootstrap ran it as `kt-server-check || true` and ended 0 whatever it said, and `kt-update`
ends by handing over to the bootstrap of the code it checked out, so the update returned 0 too.

Now root's own copy of `deploy/admin/kt_layout.py` (`/usr/local/lib/kt-admin/kt_layout.py`, 0644 root:root, run by
the system's Python with nothing of the engine's environment) first decides which layout the server has, from
evidence that must agree, then checks owners, modes and access against that layout's table and no other:

| layout | the record pointer `/etc/kt/stage-b-record` | and also |
|---|---|---|
| `original` | absent | no user kt-exec, no `/var/lib/kt-exec`, none of the sender's three files, no migration marker in the engine user's Stage B ledger |
| `migrated` | names `/var/lib/kt-exec/state/prodcheck.db` | the user kt-exec, the sender folder's marker, the three files, each the checkout's own (a stale copy FAILs: the update puts the checkout's in place; never run the migration again for it); the sender's ledger marked authoritative under the pointer's id; the engine user's ledger marked superseded toward it under the same id, both markers recording the same digest, halted by the migration's own halt, holding the orders it held when superseded |
| `rolled-back` | names `/var/lib/kt/state/prodcheck.db` | the rollback's markers; the files it removed absent; a WARN while the migration's halt is still on the engine user's ledger (clearing it is yours) |

The tables are the ones `kt-exec-migrate apply` and `rollback`, the bootstrap and `kt_exec_key.owners()` set; a test
compares them. Each layout's access boundaries are tried as each user (for example: after the migration the engine's
user kt cannot open the execution key's folder, and the sender's user reads the key's settings but not the key file;
before it, kt reads its key). An access test that did not run is never a pass.

Evidence that disagrees is `mixed`; evidence that cannot be read is `unknown`; a pointer naming any other file is
conflicting. Each FAILs, and no permission set is accepted until the evidence agrees: neither layout's modes are ever
accepted on their own. The check reads only: it repairs nothing, clears no halt, never runs the migration and never
moves the pointer. A `mixed` or `unknown` result is for your review, with the files as found. Do not change modes to
make the check pass: the layout comes from the record, and the modes follow it.

`sudo kt-server-check --layout` runs this part alone, with the ledgers' status as each owner sees it (after the
migration also as kt-exec, whose ledgers kt cannot read). Every run ends with
`kt-server-check: RESULT=pass|fail FAILED=<n> LAYOUT=<layout>`; `FAILED` counts the FAIL lines, one each.

Found while writing this, not changed: after a rollback the user kt-exec still exists, so `kt-exec-key` gives a key
installed then the migrated owners (root:root), which the rolled-back engine cannot read. The check now FAILs on
that key (the rolled-back layout wants kt:kt). Deciding what `kt-exec-key` should do on a rolled-back server is left
for your review.

### Stage B's switch, recorded: an approval does not outlive switching off (Prompt 21)

**The finding, reproduced on 8665c1d.** A preview's approval is a row in Stage B's record, usable once within five
minutes. Execute checked only that the configuration file it read said `enabled = true`. Switched off and on again by
two edits of `/etc/kt/local.toml`, back to the very same bytes, with no command run between, the approval executed:
one order reached the stand-in exchange (`tests/test_switch_base.py` runs 8665c1d's own code and test rig from a copy
of that commit; CI runs it with the full history). Checking the final file again, or its digest, cannot see such a
cycle: the final settings are identical.

**What now ties an approval to the switch.** The switch is also a state recorded in Stage B's record
(`stage_b_switch.py`), which only these commands change:

* `sudo kt-exec-run prodcheck on`. It refuses unless the file says `enabled = true`, every STOP switch is set, it
  holds the record's writer lock, and the record holds no attempt and is not halted or superseded. It waits until the
  file has been unchanged for 20 ms, then records in one transaction: every open approval revoked, a new generation
  number, the state on, the file's path and identity (device, inode, size, modification and change times to the
  nanosecond, SHA-256 of its bytes) and this boot's id. Files only: no key is loaded and no request is made.
* `sudo kt-exec-run prodcheck off`. In one transaction: every open approval revoked, a new generation, the state off.
  It needs no writer lock, so it works while a preview or an execute runs. `disarm` and `kt-emergency-stop`, which
  runs disarm as kt-exec, also record it off.

A preview stores the generation in its approval and refuses unless the switch holds. It holds only when all of these
are true: it is recorded on, during this boot, in the same record as it was then (a migration or a rollback since
rewrites the record's marker, and a copy has another path), for the very file this command read, with the identity
it was recorded with, and that file says `enabled = true`. Any write, touch, replacement or restore of that file changes its
change time, even back to the same bytes, and Linux has no call that sets a change time. Execute refuses an approval
made by an earlier version (it has no generation) and does not use it. It also refuses an approval made in another
generation. It checks that the switch holds at five points:

1. before the execution key is loaded;
2. before its first request;
3. in the transaction that uses the approval;
4. after that use and before the reservation: the order is blocked, nothing is reserved, no attempt is spent and the
   record is not halted;
5. at the transport handoff, after the witness line, the reservation and signing, immediately before the first byte
   is written, with every STOP switch checked again there. A refusal at this point is proven unsent: UNSENT, the
   attempt used, nothing sent, the record not halted.

**When a send becomes irreversible.** When that handoff check has returned and the transport begins to write. Before
that, every refusal leaves the order provably unsent. After it, switching off changes nothing for that order. It is
reconciled read-only (`prodcheck recover`) and never sent again. Its witness line, intent and reservation stay as
evidence. Tested: off just after the handoff, the order was sent once and FILLED, the witness kept; on a lost
acknowledgement it stays UNKNOWN.

**The workflow** (the same with `kt` before the migration):

1. Both STOP switches set. Make every edit `/etc/kt/local.toml` needs (fee row, membership, `enabled = true`).
2. `sudo kt-exec-run prodcheck on`. Edit nothing in the file after this; an edit switches Stage B off again.
3. Preview. Then, separately, the existing steps to execute within five minutes.
4. To switch off: `sudo kt-exec-run prodcheck off`, then `enabled = false` in the file. Either one alone voids every
   approval; `off` also revokes them in the record.

**Direct edits, and the trust boundary.** Only root can write the file (root:kt 0640). A direct edit, including
switching off and on again to identical bytes, voids every approval made before it, before any request is made.
Stage B then stays off until `prodcheck on`. The approval's row stays armed in the record until `on`, `off`, `disarm`
or its five minutes end it, because nothing ran to revoke it. `status` shows `stage_b_switch` with `holds_now: false`
and the reason. A failed `off` prints `OFF FAILED`, records nothing and exits 1; setting `enabled = false` in the file
still voids every approval. An interrupted or failed `on` records nothing. Two concurrent `on` commands: the writer
lock refuses one.

What it trusts and cannot detect:

* root setting the clock back so that a rewrite gets the very change time recorded, to the nanosecond, with the same
  bytes, size and inode;
* writes beneath the file system, such as a raw device or a disk snapshot restored under the running system, which
  set no change time;
* root editing Stage B's record or replacing the code;
* a code rollback to 8665c1d or earlier, whose execute ignores the switch. Run `sudo kt-exec-run disarm` before a
  code rollback: it revokes every approval, and the older code honours that.

An approval made while the switch holds, with nothing changed since, is usable within its five minutes. That is the
approval working as intended.

**A restart.** The switch records the boot id, so after a restart it does not hold: preview and execute refuse, and
every approval made before the restart is void. `prodcheck on`, which also revokes them, is needed again.

**Tests.** `tests/test_stage_b_switch.py` covers:

* six kinds of direct edit (an off/on cycle to the same bytes, the same bytes rewritten, a touch, the times put back
  by hand, a copy in its place, an unrelated setting);
* a restart, a legacy approval and a used approval;
* `off` during a preview's reads, during an execute's reads, after the approval is used, after the reservation and
  after the handoff;
* a lost acknowledgement;
* a failed `off` and an interrupted `on`;
* `on`'s refusals;
* the command line's order: the switch is checked before any key is loaded.

In CI, under a real systemd: `stage-b-review (preview)` voids the approval after a direct-edit cycle. Its execute,
with both STOP switches removed on that disposable machine, is refused before any request. In `stage-b-operator`, the
emergency stop records the switch off, a preview then refuses, and `on` again brings back no earlier approval.

### Approval phrases: shown and typed on your terminal (Prompt 21)

**Before.** On 8665c1d execute took the phrase as an argument (`--approve`, with `--run-id`). That put
it in your shell's history, in sudo's log (the journal and `/var/log/auth.log`) and, while the command ran, in every
process listing (any user can read another process's arguments). The preview printed it in its JSON, which a pipe or
a redirection could send to a file.

**Now.**

* **Preview** needs your terminal: its input and output on a terminal, `/dev/tty` open and the command in the
  terminal's foreground. Otherwise it refuses before the execution key is loaded and before any request, so no approval
  is made. Its JSON no longer holds the phrase or the preview's hash. After "This was READ-ONLY: nothing was sent." it
  writes the phrase to `/dev/tty` alone. If that write fails, the approval is revoked at once.
* **Execute** takes no argument. `kt-exec-run` refuses one before starting anything, and the engine refuses one too
  (for `kt` before the migration). What was given is never repeated. Then, before the execution key is loaded:
  1. the record's and the switch's checks, from files;
  2. your terminal, checked as for the preview;
  3. the armed approval's terms (never its run id or code);
  4. `Approval phrase: ` with echo off. Typeahead is discarded when the prompt starts and when it ends. At most 200
     printable characters are accepted; anything else is refused without being repeated. The phrase is compared in
     constant time.

  Ctrl-C, Ctrl-D, a dropped session (SIGHUP), SIGTERM or SIGQUIT at the prompt uses nothing, restores the terminal
  and exits 2. Ctrl-Z is ignored while the prompt is up.
* **reinstate-proof** works the same way. **review-proof** shows its reinstatement phrase on the terminal only.
* **No fallback.** Run piped, redirected, from cron, by `ssh host command` without `-t`, or as a background job, these
  commands refuse before anything is used.
* **The phrase is a confirmation, not a secret from root.** Anyone who can read Stage B's record (kt-exec or root) can
  derive it from the stored preview hash. It proves that a person at a terminal saw these exact terms within five
  minutes.

**What can still record it, outside the engine** (none of this is changed or turned off here):

* **What the screen shows: the preview's phrase.** Your terminal app's scrollback and any log it keeps; a browser
  console that records sessions; `script`; tmux or screen logging; sudo's `log_output`; screenshots and screen
  sharing.
* **What you type, even with echo off.** sudo's `log_input`; the Linux audit TTY log (`pam_tty_audit` with
  `log_passwd`); a keystroke logger on the device; an iPad keyboard extension with full access, or the keyboard's
  learned words; the clipboard, if you paste the phrase (Universal Clipboard copies it to your other Apple devices).
  Ubuntu enables neither of the first two by default; this code does not check for them.

**Tests.**

* `tests/test_owner_terminal.py`, on real pseudo-terminals:
  * echo off; spaces and Enter;
  * Ctrl-C, Ctrl-D, no Enter, an empty line, a tab, an escape, non-ASCII and an overlong line: each refused, with the
    terminal's settings restored;
  * SIGTERM and a hang-up;
  * typeahead discarded;
  * refusal when piped, with no controlling terminal, in the background, or under pytest.
* The CLI tests type the phrase through a scripted terminal. A legacy argument is refused before any key is loaded.
* In CI, `stage-b-operator` section 5a, under a real systemd and sudo's default configuration, through the installed
  wrapper (`tests/systemd/tty_drive.py` plays the person at the terminal):
  * a preview redirected to a file: refused, nothing stored;
  * the phrase given as an argument: refused by the wrapper, no unit started;
  * Ctrl-C, Ctrl-D and a hang-up at the prompt: nothing used, no unit left running;
  * an overlong line and a wrong code: refused;
  * the phrase typed in an interactive shell. The shell's history holds the command alone.

  Then, scanned for every phrase shown or typed: no journal entry, no file under `/var/log`, the ledgers, `/etc/kt`,
  `/tmp`, `/var/tmp`, `/root` or `/home`, no process's arguments or environment (read every 20 ms to the end of the
  scenario), and not the job's own output. The controls: a made-up phrase given as an argument is found by the same
  journal scan (sudo logged it) and by the process watch.

**The BTC pilot's phrase, since Prompt 22 (`tests/test_pilot_phrase.py`, `tests/test_sender_e2e.py`,
`tests/systemd/sender_isolation.sh`).** It is handled as Stage B's: `pilot preview` passes its gates first (their
refusals need no terminal), then needs the owner's terminal, prints its JSON without the phrase or the preview's hash,
and shows the phrase on the terminal only; a preview whose phrase cannot be shown there is revoked at once (one
`authorization_revoked` line in the sender's pilot ledger), so no approval exists that nobody saw. `kt-pilot-start`
takes the run id alone (anything else: refused, not repeated), needs a terminal (a piped phrase: refused under a real
systemd in CI), reads with echo off (`read -rs`) and restores the terminal on Enter, Ctrl-C, Ctrl-D, a hang-up,
SIGTERM or SIGQUIT. In CI the phrase is typed on a pseudo-terminal and the terminal's capture must not hold it.

**Not changed (data modes, no money: kept as they are).** The shadow's, backfill's and warm-up's approvals are still
given as `--approve` arguments. None of them can make an order: a shadow authorization never reaches the sender
(`tests/test_shadow_auth.py`), and the backfill and warm-up approve data use only.

### Stage B across an update, a stranded approval and the last check (Prompt 22)

**An attempt made on 3588cc0, read after the update** (`tests/test_stage_b_upgrade.py`). Each outcome is made in a
process of its own that runs 3588cc0's `src` and `tests`, taken from this clone with `git archive`. That process uses
3588cc0's own Stage B rig: Stage A, the preview and the one order, on the in-process mock exchange. This commit's code
then reads what it left: the record, the witness file and the mock exchange as it stood. Reading changes nothing: the
record's digest is the same before and after. Since 3588cc0, only `engine.py` changed among Stage B's files, to add the
timing marks below: one optional callback, whose errors are swallowed. The test prints that list each run.

| on 3588cc0 | qualifies, read by this commit | the one attempt | afterwards |
|---|---|---|---|
| a full fill | yes | used | a preview is refused: "no second attempt is authorized" |
| a partial fill, the rest canceled | yes | used | the same |
| no fill | no | used | the same |
| rejected | no | used | the same |
| unknown (acknowledgment lost) | no: halted | used | read-only recovery with the data key finds the order by its client id, never writes; still halted until you clear it; then it qualifies, once |
| a further fill appears after the update | the proof becomes invalid, for good | used | the recheck (data key, read-only) halts the record; a cleared halt does not bring the proof back |
| STOP set before the reservation | no attempt was made | not used | no order and no witness line on record; a fresh preview works |

Stage B's switch is bound to its record where it was recorded. A copy of the record elsewhere voids the switch
(Prompt 21), so the last case reads the record in place, as an update leaves it.

**A stranded approval** (`tests/test_stage_b_stranded.py`, through the CLI as the user kt-exec). A preview stores its
approval, then prints its JSON, then shows the phrase on your terminal (`cli.py` 1452–1462). The process can end
between the two: a dropped session's hang-up, or SIGKILL. Then one approval stays armed and nobody saw its phrase. Its
limits:

* **It cannot send without its phrase.** The phrase was never shown, and only kt-exec or root can derive it from the
  stored preview hash, which no command prints. A wrong phrase is refused, and nothing is sent.
* **It lapses five minutes after its preview.**
* **It shows up.** `sudo kt-exec-run status` (your filter's `approvals armed: 1`), and `prodcheck review` refuses while
  it is armed.
* **`sudo kt-exec-run disarm` revokes it.** Disarm also sets STOP and switches Stage B off in its record, so a later
  phrase is refused as "switched off". `prodcheck off` voids it too.
* **The attempt is not used.** After `prodcheck on` and a fresh preview, the new phrase alone sends the one order.

If the terminal refuses the write (an OSError), the approval is revoked at once and nothing is stranded. One case
looks the same as a normal preview: the write "succeeds", but you never saw it, say because the iPad app was sent to
the background. So treat any preview whose phrase you did not see as stranded: run status, then disarm.

Stage B's code was kept as it is on 3588cc0. Catching a hang-up and revoking first would narrow the gap, but SIGKILL
cannot be caught, so the guarantee is detection plus revocation, not prevention.

**The last check and the first byte.** The engine runs these in order:
1. STOP is checked, then the Stage B switch. Either refuses with no intent and no witness line, so the attempt is
   not spent and a fresh preview is needed.
2. The witness line is written, then the reservation is made, then the SENT marker, then the signature.
3. At the transport, the last look (`last_look` in `prodcheck.py`, called by `https_pool.py`) checks the switch once more,
   then each STOP file, then whether a signal has come to stop the command. A refusal there means the order is proven
   unsent; the attempt is used, and nothing is resent.

Once the last look passes, nothing local can stop that order. `auto_open = 0` and the connection's alive check come
next, then the first byte. The pool now reports that window as `checked_to_write_ms`: about 0.03 ms on loopback,
0.057 ms at most (section 9). A STOP set in it is too late for this order: it is sent once, its evidence is kept and
recovery reconciles it read-only. It is never resent.

The tests, all of them earlier:
* `test_stage_b_switch.py::test_off_or_stop_after_the_reservation_is_seen_at_the_handoff_and_the_order_is_proven_unsent`;
* `::test_off_after_the_handoff_is_too_late_the_order_is_sent_once_and_its_evidence_kept`;
* `test_stage_b_record.py::test_either_stop_switch_refuses_stage_b_before_any_reservation_and_a_fresh_preview_is_needed`;
* `test_handoff.py::test_nothing_can_open_a_connection_after_the_last_check`.

## 11. Your decisions

* Which route: `register` (preferred, documented fields) or the website, only if its form offers exactly read, trade
  and subaccount 0.
* Before Stage B: re-read the four pages of §1.
* Decided on 22 December 2026: operating-system isolation of the execution key is required before a real BTC pilot,
  and the wrapper reads the execution settings only for the commands that use them (built, §9). The isolated
  sender of §9 is built and tested offline (`c51782e`), not installed: its migration waits for your review.
  Prompt 22 closed the copy of the key that another kt-exec process could read while the sender ran (group
  kt-sender, a non-dumpable sender, "Who can reach the execution key" in §9); what remains is listed there.
