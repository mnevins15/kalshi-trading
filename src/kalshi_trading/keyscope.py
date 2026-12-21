"""What an API key may do, as the exchange itself reports it (`GET /api_keys`), checked before the key is used.

Two roles, two different keys, never one key for both:

  data       market data, Stage A of the data key, every read-only command. READ SCOPES ONLY: `read` itself, and
             at most the documented `read::` children it already covers. A key that can write anything is refused
             (research's collector does the same, and its handoff says: give the market-data connections their own
             read-only key and leave the check in).
  execution  the key that sends Stage B's one order (and, later, the pilot's). EXACTLY `read` and `write::trade`:
             a key with `write` (full access, what a key made without scopes gets), any other `write::` scope, an
             unknown scope, a redundant child or a missing one is refused. `read` is needed to reconcile what the
             key did: per the documentation no `write` scope grants `read`.

The scope names are the documentation's (`ApiKeyScope`, docs.kalshi.com/getting_started/api_keys, read 2026-12-21):
read, write, read::portfolio_balance, read::block_trade_accept, write::trade, write::transfer, write::fcm_risk,
write::block_trade_accept. `write::trade` covers order create, amend, decrease and cancel (and order groups, RFQs,
quotes and block-trade proposals, none of which this engine's client can send: it allows one POST, the order).
`write::transfer` (money between subaccounts) and `write` (which also creates and deletes keys) are never allowed.

Subaccount. A key may be locked to one subaccount when it is made; the list reports the lock per key. A key locked to
another subaccount than the configuration's is refused; a key with no lock is recorded as unlocked (the provisioning
helper always asks for the lock; whether to require it is the owner's decision, docs/EXECUTION_KEY.md).

Fail closed. Each of these refuses, and nothing is sent afterwards: a listing that cannot be fetched (a transport
failure, a rate limit, any status but 200), a listing that cannot be parsed, a key the listing does not show (or
shows twice), a scope that is not a string, an empty scope list. One GET; it is never retried here, and a failure
is never read as "probably fine".

Identity: the execution key must belong to the same Kalshi account as the data key whose Stage A passed. The
listing is the account's own list of keys, so the execution key's listing must also show the data key's id. A key
made on another login does not, and is refused.

Nothing here is ever logged whole: a key id appears only as a fingerprint (the first 12 hex digits of its SHA-256),
as in the ledger's account binding.
"""
from __future__ import annotations

import hashlib

from .engine import PermitError

DATA, EXECUTION = "data", "execution"
ROLES = (DATA, EXECUTION)
READ, TRADE = "read", "write::trade"
EXECUTION_SCOPES = frozenset({READ, TRADE})            # exactly these two, nothing more, nothing less
# The documented `read::` children. `read` already grants them; a data key may also list them, nothing else.
DOCUMENTED_READ_CHILDREN: frozenset[str] = frozenset({"read::portfolio_balance", "read::block_trade_accept"})


class KeyScopeError(PermitError):
    """The key's permissions could not be verified, or are not what its role allows."""


def fingerprint(key_id: str) -> str:
    return hashlib.sha256(str(key_id).encode()).hexdigest()[:12]


def entry_in_listing(listing, key_id: str) -> dict:
    """The one entry the exchange lists for `key_id`, strictly. Raises KeyScopeError on anything unexpected."""
    keys = listing.get("api_keys") if isinstance(listing, dict) else None
    if not isinstance(keys, list):
        raise KeyScopeError("the exchange's key list could not be read, so this key's permissions are unproven")
    mine = [k for k in keys if isinstance(k, dict) and k.get("api_key_id") == key_id]
    if not mine:
        raise KeyScopeError(f"key {fingerprint(key_id)} is not in the account's key list; its permissions are unproven")
    if len(mine) > 1:
        raise KeyScopeError(f"key {fingerprint(key_id)} appears more than once in the account's key list")
    return mine[0]


def scopes_in_listing(listing, key_id: str) -> list[str]:
    """The scope list the exchange reports for `key_id`, strictly. Raises KeyScopeError on anything unexpected."""
    scopes = entry_in_listing(listing, key_id).get("scopes")
    if not isinstance(scopes, list) or not scopes or not all(isinstance(s, str) for s in scopes):
        raise KeyScopeError(f"key {fingerprint(key_id)}: the exchange reports no readable scope list ({type(scopes).__name__})")
    return list(scopes)


def subaccount_lock(entry: dict, key_id: str, configured: int) -> int | None:
    """The subaccount the exchange says this key is locked to: None when it reports no lock. A lock to another
    subaccount than the configured one, or a value that is not a whole number, refuses."""
    lock = entry.get("subaccount")
    if lock is None:
        return None
    if not isinstance(lock, int) or isinstance(lock, bool) or lock < 0:
        raise KeyScopeError(f"key {fingerprint(key_id)}: the exchange reports an unreadable subaccount lock ({lock!r})")
    if lock != configured:
        raise KeyScopeError(f"key {fingerprint(key_id)} is locked to subaccount {lock}, and this configuration uses subaccount "
                            f"{configured}")
    return lock


def check(role: str, scopes) -> None:
    """Raise unless `scopes` is exactly what `role` allows."""
    have = set(scopes)
    if not have:
        raise KeyScopeError(f"the {role} key holds no scopes at all")
    if role == EXECUTION:
        missing, extra = sorted(EXECUTION_SCOPES - have), sorted(have - EXECUTION_SCOPES)
        if missing or extra:
            parts = ([f"missing {missing}"] if missing else []) + ([f"not allowed {extra}"] if extra else [])
            raise KeyScopeError("the execution key must hold exactly read and write::trade: " + "; ".join(parts)
                                + ". Make a new key with those two scopes only (docs/EXECUTION_KEY.md)")
        return
    if role == DATA:
        bad = sorted(s for s in have if s != READ and s not in DOCUMENTED_READ_CHILDREN)
        if bad:
            raise KeyScopeError(f"the data key must hold read scopes only; it also holds {bad}. Give market data a key "
                                "made with the read scope only, and keep the execution key apart")
        if READ not in have:
            raise KeyScopeError(f"the data key must hold the read scope itself; it holds only {sorted(have)}")
        return
    raise KeyScopeError(f"unknown key role {role!r}")


def verify(api, role: str, *, also_listed=()) -> dict:
    """One `GET /api_keys` with `api`'s own key, then `check`. `also_listed`: other key ids that must be in the same
    account's list (the data key's, when the execution key is verified). Returns what may be recorded: fingerprints
    and scopes, never a key id."""
    if role not in ROLES:
        raise KeyScopeError(f"unknown key role {role!r}")
    if getattr(api, "key_role", None) != role:
        raise KeyScopeError(f"this client holds the {getattr(api, 'key_role', None)} key; the {role} key is needed here")
    key_id = getattr(api, "key_id", None)
    if not key_id:
        raise KeyScopeError("the client does not know its own key id")
    try:
        listing = api.list_api_keys()
    except PermitError:
        raise
    except Exception as e:  # noqa: BLE001 - every failure to read the list is a refusal, none is retried
        raise KeyScopeError(f"the key list could not be read ({type(e).__name__}); permissions unproven, nothing is sent") from e
    scopes = scopes_in_listing(listing, key_id)
    check(role, scopes)
    lock = subaccount_lock(entry_in_listing(listing, key_id), key_id, int(getattr(api, "subaccount", 0) or 0))
    listed = {k.get("api_key_id") for k in listing["api_keys"] if isinstance(k, dict)}
    for other in also_listed:
        if other == key_id:
            raise KeyScopeError("the execution key and the data key are the same key; they must be two different keys")
        if other not in listed:
            raise KeyScopeError(f"key {fingerprint(other)} (the data key) is not in this key's account list: the two keys "
                                "belong to different Kalshi accounts")
    return dict(key_role=role, key_fingerprint=fingerprint(key_id), key_scopes=sorted(scopes), key_subaccount_lock=lock,
                same_account_as=sorted(fingerprint(o) for o in also_listed))
