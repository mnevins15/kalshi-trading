# Setting up a Kalshi demo account and API key (owner steps)

> **Not required.** Owner decision 2026-12-20: the demo environment is skipped and is not a
> prerequisite for anything. Use `docs/PRODUCTION_SETUP.md`. This page is kept for reference only;
> the client's write gate refuses demo orders.

The demo environment is separate from production: separate account, separate credentials, mock funds.
Per Kalshi's docs, demo keys only work against demo endpoints and production keys only against production.
Menu names in the web app may differ slightly from what is written here; the docs page is
https://docs.kalshi.com/getting_started/demo_env.

1. **Create the demo account** at https://demo.kalshi.co/ . Use an email/password you do not use for the
   production account. Do not reuse the production password.
2. **Create an API key** in the demo web app's account/profile settings (API keys section).
   * Ed25519 is Kalshi's default key type; RSA also works. This client supports both.
   * If the app offers scopes, grant read and trade (`write::trade`). No transfer/withdrawal scopes.
   * The private key is shown/downloaded once. Save it straight to a file; do not paste it into chat,
     the repo, a config file or a ticket.
3. **Store the key outside the repository:**
   ```
   mkdir -p ~/.kalshi && mv ~/Downloads/<downloaded-key-file> ~/.kalshi/demo-key.pem
   chmod 700 ~/.kalshi && chmod 600 ~/.kalshi/demo-key.pem
   ```
   The client refuses a key file inside the repo or readable by group/others.
4. **Export the two variables in the shell that will run the demo commands only:**
   ```
   export KALSHI_DEMO_KEY_ID="<the key id shown next to the key>"
   export KALSHI_DEMO_PRIVATE_KEY_FILE="$HOME/.kalshi/demo-key.pem"
   ```
   Never set `KALSHI_PROD_*` in the same shell. In a cloud session, use the environment's secret store
   rather than typing the key anywhere.
5. **Allow the demo hosts** for the machine that will run it: `external-api-read.demo.kalshi.co` (every read) and
   `external-api.demo.kalshi.co` (orders), and nothing else.
6. **Local config** (`config/local.toml`, git-ignored): set `[account] subaccount`, a `[fee_schedule]`
   version, and a `[[fees]]` row for the series of the unrelated demo market you will use.
7. **Install signing support:** `make install-live`.
8. **Tell me it is ready.** The gate is now the Stage A record described in `PRODUCTION_SETUP.md` (previously `WIRE_SCHEMA_VERIFIED`), which I will
   only flip for demo after read-only calls and one demo order round-trip cleanly (RUNBOOK section 8).

First demo run, in order: read-only checks (`kt demo reconcile`), then one IOC on an unrelated non-crypto
demo market (`kt demo order ...`), then `kt demo reconcile` again. Crypto tickers are refused in demo while
the frozen test is sealed.

If a key is ever exposed: revoke it in the demo web app, create a new one, then run
`kt rebind --db state/demo.db --env demo --by <name> --confirm REBIND`. A rotated key is a different
binding; the ledger refuses it until you rebind, and rebinding revokes every outstanding authorization.
