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
| **Preview** `kt prodcheck preview` | `GET /api_keys`; market, event, series; positions sub 0; resting orders sub 0 and account-wide | `GET /portfolio/balance?subaccount=0` |
| **Final checks** `kt prodcheck execute`, before the order | `GET /api_keys` again; the terms again; identity account-wide; market, event, series; positions sub 0; resting orders sub 0 and account-wide | `GET /portfolio/balance?subaccount=0` again |
| **The order** | nothing | `POST /portfolio/events/orders`, once: IOC, taker_at_cross, body `subaccount: 0` |
| **Reconciliation** | `GET /portfolio/orders/{id}`; fills by order id, sub 0; positions sub 0 | nothing |
| **Follow-up** `kt prodcheck status --order-id` and **UNKNOWN resolution** `kt resolve-unknown --key execution` | the order, fills, positions, settlement; by client order id for an unknown outcome | nothing |

The execution key signs its own balance read three times (Stage A, preview, final checks) and the order once. It
signs nothing else, ever. Its client refuses any other request, and a WebSocket login, locally before signing:
`kalshi_client.EXECUTION_REQUESTS`.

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
| `test` (minimal, unchanged in scope) | the whole suite **without** the live extras; the 67 tests that need `cryptography` skip | everything else; and that each test skipped there for want of `cryptography` is named in `tests/required/signing.txt` |
| `signing` | dev and live lock files (hash-locked; cryptography 50.0.1); every test file named in `tests/required/signing.txt` | all 67 required tests pass; the job fails if one is skipped, failed or missing (`tests/required/check.py`) |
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
* The server's existing data key has not been re-checked under the new binding. The next
  `kt prod read-check --key data` after an update reads its scopes and lock. Its own check accepts no lock or a
  lock to subaccount 0, but the execution binding accepts only no lock: a data key locked to 0 must be replaced by
  an account-wide one before Stage B.

## 9. The pilot (Stage C) is not split yet

The BTC pilot still connects with the data key alone. Its gate requires the execution key's Stage A for the
connection's own account, so it stops there. The two-key client added here serves Stage B and its reconciliation
only. It routes no WebSocket feed, and nothing in this change lets the pilot use the execution key. The pilot is
blocked in any case by the protected window's release and its other gates.

**What remains to split it** (recorded 22 December 2026; no code yet, and no BTC execution change in that round):

1. **Two clients in the pilot command.** `pilot_live.run` takes one `api` and gives it to everything. It must take
   a data client and an execution client, each built from its own key file, and refuse to start if the two are the
   same key, if either is in the wrong role, or if they name different environments.
2. **Market data on the data key only.** `series.live_run` signs both Kalshi WebSocket openings (`api.ws_headers`),
   the two listing polls, the market reads and the ladder's candle check with that one client. All of these move to
   the data client. The execution client is never handed to a feed, a listing or a candle read.
3. **Orders, preview, arm and reconciliation on the execution key.** `pilot.preview`, `pilot.arm`, the order
   engine, `account_blockers` and the market's reconciliation run on the execution client. Wherever it has no
   permission (an account-wide read such as `GET /api_keys` or `/account/limits`), the data key's answer is used,
   with the binding below; nothing falls back to the other key silently.
4. **The binding, before arming and again before each market.** The same proof as Stage B (§3): the data key's
   listing shows the execution key with exactly read and `write::trade`, locked to subaccount 0, and the data key
   with no lock; the execution key's own portfolio read answers; the account matches the identity pinned at the
   first Stage A; both Stage A records are within 24 hours. A rotated key on either side voids the arm.
5. **`_stage_a` in `pilot_live.py`** checks the execution key's record, and the data key's as well.
6. **Tests on the strict mock** (`tests/strict_kalshi.py`): two keys; every feed and listing request signed by the
   data key; every order signed by the execution key; an order attempted through the data client refused before
   sending; a feed opened with the execution key refused; a rotation of either key mid-run stops the pilot, which is
   not rearmed.
7. **The service.** The pilot unit reads both key files; the shadow and observe units keep reading only the data
   key (the systemd test of `tests/systemd/` is extended to show that).

Until then the pilot stays blocked at this gate, as it is today.

## 10. Your decisions

* Which route: `register` (preferred, documented fields) or the website, only if its form offers exactly read, trade
  and subaccount 0.
* Before Stage B: re-read the four pages of §1.
