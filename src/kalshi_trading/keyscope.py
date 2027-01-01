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

Subaccount. A key may be locked to one subaccount (0-63) when it is made; the list reports the lock per key, and per
the documentation an absent or null lock means the key is unrestricted. A missing lock is therefore NOT a lock to
subaccount 0:
  execution key  its lock must be reported as a whole number equal to the configuration's subaccount (0, the primary).
                 Absent, null, another number, "0", 0.0 or true: refused.
  data key       for the execution binding it must be account-wide (absent or null): it reads the key list and the
                 account's orders for both keys, and a key locked to a subaccount may not see either (`verify_pair`).
                 Its own Stage A accepts a lock to the configured subaccount, as before.

Fail closed. Each of these refuses, and nothing is sent afterwards: a listing that cannot be fetched (a transport
failure, a rate limit, any status but 200), a listing that cannot be parsed, a key the listing does not show (or
shows twice), a scope that is not a string, an empty scope list. One GET; it is never retried here, and a failure
is never read as "probably fine".

The execution binding (`verify_execution`), proven before the execution key is used for anything, and again at the
preview and just before the one order:
  1. the DATA key reads `GET /api_keys`, the list of every key of the login it belongs to. The list must show the
     data key (read scopes only, account-wide) and the execution key (exactly read and write::trade, locked to the
     configured subaccount), each exactly once. An execution key the list does not show was deleted, or belongs to
     another login: refused. So is any key the provisioning helper made and did not clean up (`leftovers`).
  2. only then, the EXECUTION key makes its one permitted portfolio read (`GET /portfolio/balance` of its subaccount):
     proof that this server holds the private half of that listed key and that the exchange accepts it.
The execution key never lists keys and never reads account limits (a key locked to a subaccount may be refused
there, and the client does not let it ask). When a step cannot be proven, the answer is a refusal; nothing broader
is tried in its place.

Nothing here is ever logged whole: a key id appears only as a fingerprint (the first 12 hex digits of its SHA-256),
as in the ledger's account binding.
"""
from __future__ import annotations

import hashlib
import http.client

from .engine import NotYet, PermitError
from .exchange import BalanceStampUnusable, RateLimited

DATA, EXECUTION = "data", "execution"
ROLES = (DATA, EXECUTION)
READ, TRADE = "read", "write::trade"
EXECUTION_SCOPES = frozenset({READ, TRADE})            # exactly these two, nothing more, nothing less
# The documented `read::` children. `read` already grants them; a data key may also list them, nothing else.
DOCUMENTED_READ_CHILDREN: frozenset[str] = frozenset({"read::portfolio_balance", "read::block_trade_accept"})
SUBACCOUNTS = range(0, 64)                              # the documented subaccount numbers: 0 (primary) and 1-63
# Names the owner-run provisioning helper (sudo kt-exec-key) gives the keys it makes; a test keeps them equal.
ADMIN_NAME = "kt-admin-temporary"                       # its disposable administrative key
EXECUTION_NAME = "kt-execution"                         # its execution keys: this name, or this name + "-" + a suffix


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


def lock_report(entry: dict, key_id: str) -> tuple[str, int | None]:
    """How the list reports this key's subaccount lock, exactly: ("absent", None) when the field is not there,
    ("null", None) when it is null (both: unrestricted, per the documentation) or ("int", n). Anything else (a string,
    a boolean, a fraction, a number outside 0-63) refuses."""
    if "subaccount" not in entry:
        return "absent", None
    lock = entry["subaccount"]
    if lock is None:
        return "null", None
    if not isinstance(lock, int) or isinstance(lock, bool) or lock not in SUBACCOUNTS:
        raise KeyScopeError(f"key {fingerprint(key_id)}: the exchange reports an unreadable subaccount lock ({lock!r})")
    return "int", lock


def subaccount_lock(entry: dict, key_id: str, configured: int) -> int | None:
    """The DATA key's own check: the subaccount the exchange says it is locked to, None when it reports no lock. A lock
    to another subaccount than the configured one, or a value that is not a whole number, refuses."""
    kind, lock = lock_report(entry, key_id)
    if kind == "int" and lock != configured:
        raise KeyScopeError(f"key {fingerprint(key_id)} is locked to subaccount {lock}, and this configuration uses subaccount "
                            f"{configured}")
    return lock


def required_lock(entry: dict, key_id: str, configured: int) -> int:
    """The EXECUTION key's lock: reported, a whole number, equal to the configured subaccount. Nothing else passes."""
    kind, lock = lock_report(entry, key_id)
    if kind == "absent":
        raise KeyScopeError(f"key {fingerprint(key_id)}: the exchange's list reports no subaccount lock for it (the field is "
                            "absent, which the documentation reads as unrestricted). A missing lock is not a lock to "
                            f"subaccount {configured}: the execution key must be made locked to subaccount {configured}")
    if kind == "null":
        raise KeyScopeError(f"key {fingerprint(key_id)} is not locked to a subaccount (null: unrestricted). The execution key "
                            f"must be made locked to subaccount {configured}")
    if lock != configured:
        raise KeyScopeError(f"key {fingerprint(key_id)} is locked to subaccount {lock}, and this configuration uses subaccount "
                            f"{configured}")
    return lock


def leftovers(keys: list, exec_key_id: str) -> list[str]:
    """Keys the provisioning helper made and did not clean up: its temporary administrative key, or an execution key
    other than the configured one. Named only by the helper's own names; every other key on the account (a research
    key, a key made by hand) is none of this code's business and is never touched."""
    out = []
    for k in keys:
        name = k.get("name") if isinstance(k, dict) else None
        if not isinstance(name, str) or k.get("api_key_id") == exec_key_id:
            continue
        if name == ADMIN_NAME or name == EXECUTION_NAME or name.startswith(EXECUTION_NAME + "-"):
            out.append(f"{name} ({fingerprint(str(k.get('api_key_id')))})")
    return out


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
    """The DATA key's own check: one `GET /api_keys` with its own key, then `check`. `also_listed`: other key ids that
    must be in the same account's list. Returns what may be recorded: fingerprints and scopes, never a key id. The
    execution key is never verified this way (it does not list keys): `verify_execution`."""
    if role not in ROLES:
        raise KeyScopeError(f"unknown key role {role!r}")
    if role == EXECUTION:
        raise KeyScopeError("the execution key does not list keys itself (a key locked to a subaccount may not be allowed "
                            "to); its scopes and lock are read from the data key's list (verify_execution)")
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


def verify_pair(listing, *, data_key_id: str, exec_key_id: str, subaccount: int) -> dict:
    """Step 1 of the execution binding, on the list the DATA key read: both keys, as the exchange reports them."""
    if not data_key_id or not exec_key_id:
        raise KeyScopeError("both keys must be configured: the data key reads the list, the execution key is checked in it")
    if data_key_id == exec_key_id:
        raise KeyScopeError("the execution key and the data key are the same key; they must be two different keys")
    try:
        data = entry_in_listing(listing, data_key_id)
    except KeyScopeError as e:
        raise KeyScopeError(f"the data key is not shown once in the list it read itself ({e}); nothing is proven") from e
    data_scopes = scopes_in_listing(listing, data_key_id)
    check(DATA, data_scopes)
    data_kind, data_lock = lock_report(data, data_key_id)
    if data_kind == "int":
        raise KeyScopeError(f"the data key is locked to subaccount {data_lock}: the execution binding needs the account-wide "
                            "data key, which reads the key list and every order of the account (a locked key may not)")
    try:
        entry = entry_in_listing(listing, exec_key_id)
    except KeyScopeError as e:
        raise KeyScopeError(f"the execution key ({fingerprint(exec_key_id)}) is not in the account's key list as the data "
                            f"key reads it ({e}): it was deleted, or it belongs to another Kalshi login. Nothing is sent") from e
    scopes = scopes_in_listing(listing, exec_key_id)
    check(EXECUTION, scopes)
    lock = required_lock(entry, exec_key_id, int(subaccount))
    extra = leftovers(listing["api_keys"], exec_key_id)
    if extra:
        raise KeyScopeError("clean-up is not confirmed: the account still lists " + ", ".join(extra) + ", made by the "
                            "provisioning helper. Delete it on the website's API keys page (it is useless: its private half "
                            "is gone), then run this again")
    return dict(key_role=EXECUTION, key_fingerprint=fingerprint(exec_key_id), key_scopes=sorted(scopes),
                key_subaccount_lock=lock, data_key_fingerprint=fingerprint(data_key_id), data_key_scopes=sorted(data_scopes),
                data_key_lock=data_kind, same_account_as=[fingerprint(data_key_id)], listed_by=DATA)


def read_pair(api) -> dict:
    """Step 1 with the request: `GET /api_keys` signed by the DATA key (`api.list_api_keys`), then `verify_pair`."""
    if getattr(api, "key_role", None) != EXECUTION or not callable(getattr(api, "execution_read", None)):
        raise KeyScopeError("the execution binding needs both keys on one client: the data key to read the account's key "
                            "list, the execution key for its own read (kalshi_client.connect with role execution)")
    data_key_id, exec_key_id = getattr(api, "data_key_id", None), getattr(api, "key_id", None)
    if not data_key_id:
        raise KeyScopeError("the data key is not configured, so the execution key's scopes and lock cannot be read")
    try:
        listing = api.list_api_keys()
    except PermitError:
        raise
    except Exception as e:  # noqa: BLE001 - every failure to read the list is a refusal, none is retried
        raise KeyScopeError(f"the data key could not read the account's key list ({type(e).__name__}: {e}); the execution "
                            "key's scopes and lock are unproven, and the execution key is never asked to list keys in its "
                            "place. Nothing is sent") from e
    return verify_pair(listing, data_key_id=data_key_id, exec_key_id=exec_key_id,
                       subaccount=int(getattr(api, "subaccount", 0) or 0))


AGAINST_A_KEY = (401, 403, 404)          # deleted, or its private half does not match; refused; not known


def execution_read(api) -> None:
    """Step 2: the EXECUTION key's one permitted portfolio read (`GET /portfolio/balance` of its subaccount). Every failure
    refuses, and nothing broader is tried. Only an answer with one of `AGAINST_A_KEY` speaks against the key, and only then
    does the refusal: an outage, a paused exchange or an answer without a balance must not have a good key replaced."""
    try:
        api.execution_read()
    except (PermitError, NotYet):                # NotYet: the machine's balance second is taken; the read was not made
        raise
    except RateLimited as e:
        raise KeyScopeError("the exchange answered the execution key's own read with its rate limit (HTTP 429): it allows "
                            "one balance request a second. That says nothing against the key. Wait a few seconds and run "
                            "the same command again. Nothing is sent, and no other key or request is tried in its place") from e
    except BalanceStampUnusable as e:
        raise KeyScopeError(f"the execution key's own read was not made: {e}. That says nothing against the key: do not replace it. "
                            "Nothing is sent, and no other key or request is tried in its place") from e
    except Exception as e:  # noqa: BLE001
        if isinstance(e.__cause__, (OSError, http.client.HTTPException)):       # the connection, a name not found, a time limit: no answer came
            raise KeyScopeError(f"the execution key's own read got no answer ({type(e).__name__}: {e}). That says nothing against the "
                                "key: do not replace it. Nothing is sent, and no other key or request is tried in its place") from e
        if getattr(e, "http_status", None) not in (None, *AGAINST_A_KEY):
            raise KeyScopeError(f"the execution key's own read was answered, but not with a balance ({type(e).__name__}: {e}). That says "
                                "nothing against the key: do not replace it. Run the same command again later. Nothing is sent, and no "
                                "other key or request is tried in its place") from e
        raise KeyScopeError(f"the execution key's own read failed ({type(e).__name__}: {e}): it may have been deleted, its "
                            "private half may not match, or the exchange refuses it. Nothing is sent, and no other key or "
                            "request is tried in its place") from e


def verify_execution(api) -> dict:
    """The whole binding, in order: the data key's list first (so that no request is ever signed by an execution key
    the account does not show), then the execution key's own read."""
    rec = read_pair(api)
    execution_read(api)
    return dict(rec, execution_read=True)
