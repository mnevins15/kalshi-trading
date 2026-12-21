# The execution key

Two Kalshi API keys, two jobs, never one key for both (`src/kalshi_trading/keyscope.py`):

| | data key | execution key |
|---|---|---|
| scopes Kalshi must report | `read` only (its documented `read::` children may also be listed) | **exactly** `read` and `write::trade` |
| used by | the engine service, the shadow run, every read-only command, Stage A of the data key, `prodcheck status` | Stage A of the execution key, Stage B's preview and its one order |
| installed with | `sudo kt-set-key` → `/etc/kt/kalshi.key`, `/etc/kt/env` | `sudo kt-exec-key` → `/etc/kt/exec/` |
| visible to the services | yes (`EnvironmentFile=/etc/kt/env`) | **no**: `kt.service` and `kt-shadow.service` have `InaccessiblePaths=-/etc/kt/exec`; the strategy sandbox sees no `/etc/kt` at all |

The engine never holds an administrative key (scope `write`). Its client allows GET requests and one POST, the order:
it cannot create, change or delete a key, move money between subaccounts, or cancel anything.

## 1. Scopes, as Kalshi documents them

Read 2026-12-21, through a documentation reader in a separate environment that reaches docs.kalshi.com only
(`getting_started/api_keys`, `api-reference/api-keys/{create,get,delete,generate}-api-key`, `getting_started/subaccounts`).
Its quotes were not re-checked word for word here; re-read those pages before Stage B.

* Scope names: `read`, `write`, `read::portfolio_balance`, `read::block_trade_accept`, `write::trade`,
  `write::transfer`, `write::fcm_risk`, `write::block_trade_accept`. A parent grants its children; a child never
  grants its parent; **no `write` scope grants `read`**.
* `write::trade`: order create, amend, decrease and cancel (and order groups, RFQs, quotes, block-trade proposals,
  which this engine's client cannot send). Not transfers (`write::transfer`), not key or subaccount management
  (`write`).
* A key created **without** `scopes` gets `read` and `write`: full access. The engine refuses such a key for both jobs.
* A key can be **locked to one subaccount** when it is created (`subaccount`, 0–63); a locked key cannot act on
  another subaccount, move money or manage keys. The key list reports the lock per key.
* `GET /trade-api/v2/api_keys` lists **all** of the account's keys with their scopes. This is how the engine checks a
  key, and how it checks that the execution key and the data key belong to the same account.
* Creating (`POST /trade-api/v2/api_keys`, with `name`, `public_key`, `scopes`, `subaccount`) and deleting
  (`DELETE /trade-api/v2/api_keys/{id}`) a key need `write`. The website registers a public key you paste; whether
  its form lets you choose scopes or a subaccount is **not documented**.
* Requests are signed with Ed25519 (recommended, the website's default) or RSA-PSS; Kalshi picks the algorithm from
  the registered public key. Timestamps must be within 30 seconds of Kalshi's clock. At most 200 keys per account.

## 2. What the engine checks, and when

Each check reads Kalshi's own key list with the key being checked, once, and is never retried. Anything doubtful
refuses before anything is sent: a list that cannot be read, a status other than 200, a key missing from the list or
listed twice, a scope list that is absent, empty or not a list of names.

* `kt prod read-check --key data --ticker <market>`: the data key holds read scopes only, including `read` itself.
* `kt prod read-check --key execution --ticker <market>`: the execution key holds exactly `read` and `write::trade`
  (a key with `write`, `write::transfer`, an unknown or a redundant scope, or a missing one fails), it is not locked
  to another subaccount than `[account] subaccount`, and the account's list also shows the data key's id (two keys
  on one Kalshi login, not two). The same balance, identity, market, fee, account-state and latency checks follow as
  before. Each key's result is kept apart; only the execution key's opens a write, for 24 hours.
* `kt prodcheck preview` loads the execution key, reads the list again, and requires a passing Stage A **of this very
  key** (by fingerprint) within 24 hours. The key's fingerprint, its scopes, the subaccount and the lock become part
  of the approved preview.
* `kt prodcheck execute` reads the list once more just before the one order and refuses if the key, its scopes,
  the subaccount, the lock or the Stage A differ from the preview, or if Stage A is now older than 24 hours.
  Everything else is unchanged: the STOP switch, the single-use approval phrase, one immediate-or-cancel order, no
  retry, no repricing, no rearming, a $5 total ceiling including worst-case fees, the reservation held until a
  terminal status, an uncertain outcome never resent.
* The record of the Stage A that passed on the server before keys had roles is kept and shown apart
  (`kt status` → `stage_a_last_result.before_key_roles`); it opens no write.
* The execution key is read from `KALSHI_PROD_EXEC_KEY_ID` and `KALSHI_PROD_EXEC_PRIVATE_KEY_FILE` only, from a file
  only (never key text in a variable), production only, and is refused if its id or file is the data key's.

## 3. Making the execution key (one time, on the server)

Only when you are ready for Stage B. Nothing here moves money. If the SSH app on the iPad may drop while you switch
to the website, run `sudo tmux new -s key` first and, after a drop, `sudo tmux attach -t key`.

**Website route**, if Kalshi's "Create New API Key" form lets you choose exactly `read` and `write::trade`:

```sh
sudo kt-exec-key new
```

It makes an Ed25519 keypair on the server, keeps the private half in `/etc/kt/exec/` (owner `kt`, mode 600) and
prints only the public half. On the website: name `kt-execution`, paste the public key, permissions exactly read and
trade. Then type the Key ID the website shows:

```sh
sudo kt-exec-key install
```

**API route**, when the form does not offer exactly those scopes:

```sh
sudo kt-exec-key register
```

It makes the execution keypair (or reuses the one `new` made) and a **temporary administrative keypair that exists
only in its own memory**. You register that temporary public key on the website under the name
`kt-admin-temporary` (full access) and type its Key ID. The tool then:
1. reads the key list once, and refuses unless the temporary key has `write` and the list also shows the installed
   data key (the same Kalshi login);
2. shows the one request and waits for you to type `REGISTER`;
3. sends `POST /trade-api/v2/api_keys` once, with `scopes: ["read", "write::trade"]` and the configuration's
   subaccount lock. An unclear answer is never sent again: the key list is read once, by the key's unique name;
4. reads the list once more and installs the key only if Kalshi reports exactly those scopes (and no other
   subaccount lock). Otherwise the private half is deleted, so the key Kalshi made is useless, and you are told to
   delete it on the website;
5. asks Kalshi to delete the temporary administrative key, whatever happened. If that fails, delete
   `kt-admin-temporary` on the website; it is useless anyway, because its private half never left the process.

Then, read-only, check it the way the engine will:

```sh
kt prod read-check --key execution --ticker PUT-THE-TICKER-HERE
```

The helper (`deploy/admin/kt_exec_key.py`, installed as root's own copy in `/usr/local/lib/kt-admin/`) runs as root
with an empty environment on the system's Python and the distribution's `python3-cryptography`, takes no argument
other than its command, reads nothing secret from the terminal, the environment or a file, and prints only public
keys, key ids and fingerprints. It never imports the engine and the engine never imports it.

## 4. Revoking and recovering

* **After Stage B**, or whenever the key is no longer needed: `sudo kt-exec-key revoke` (deletes it at Kalshi with a
  temporary administrative key as above, then from the server), or delete it on the website's API keys page and run
  `sudo kt-exec-key remove`. `remove` alone only takes it off the server: it still exists at Kalshi until deleted.
* **Something is wrong right now**: `sudo kt-emergency-stop` first (STOP switch, disarm, stop the units). The
  execution key cannot be used for an order without a fresh preview and your approval phrase; then revoke it.
* **Server lost or rebuilt**: the private half was only on that server. Delete the key on the website. Make a new one
  on the new server; Stage A of the new key is needed before any write.
* **Rotation**: revoke, make a new key, run `kt prod read-check --key execution` again. A Stage B ledger
  (`/var/lib/kt/state/prodcheck.db`) is bound to the key that sent its order and holds one check ever; a second
  check needs a fresh ledger file. Re-binding an old ledger is deliberate:
  `kt rebind --env prod --key execution --db <ledger> --by <name> --confirm REBIND`.
* **A command stopped half-way**: `sudo kt-exec-key status` shows what is on the server. A keypair waiting to be
  registered can be installed, registered or removed. Delete on the website any `kt-admin-temporary` or
  `kt-execution-…` key you do not recognise.

## 5. Not verified

* Nothing here has met a Kalshi host. The engine's checks and the helper are tested offline: the engine against the
  mock exchange and the real client on a fake transport, the helper against a fake exchange that verifies every
  signature (`tests/test_execution_key.py`, `tests/test_exec_key_helper.py`).
* Whether the website's form offers scope or subaccount selection; whether a key may delete itself; whether the
  live list reports `subaccount` for every key (an unreported lock is recorded as "none reported" and accepted).
* Stage A of the server's existing data key has not been run with the scope check yet; it will be at the next
  `kt prod read-check --key data` after an update.

## 6. The pilot (Stage C) is not split yet

The BTC pilot's market data and its orders still run on one client. Until they are split onto the two keys, a pilot
on the data key stops at its Stage A gate with that message, and nothing else in this change lets it use the execution
key for market data. The pilot is blocked by the protected window's release and its other gates in any case.

## 7. Your decisions

* Whether to **require** the subaccount lock on the execution key (today: a lock to another subaccount refuses, no lock
  is accepted and shown). The API route always asks for the lock.
* Which route: the website (if its form offers exactly read and trade) or `register`.
