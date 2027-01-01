"""The pilot's two keys (Stage C), on Stage B's design (docs/EXECUTION_KEY.md, section 9).

  data key       read only, account-wide. Every Kalshi request of the pilot but two kinds: both market-data WebSocket
                 openings, the listing polls, the market reads, the hourly ladder's candle check; the key list that
                 proves both keys; the account's identity; the position and resting orders before each order; the
                 order, its fills and the settlement after it; the closing reconciliation, and every later follow-up
                 (`kt resolve-unknown --key execution` reads with this key too).
  execution key  exactly read and write::trade, locked to subaccount 0. Its own balance read (the proof that this
                 server holds the listed key and that the exchange accepts it) and the orders of the one armed market.
                 Its client refuses anything else before signing it (`kalshi_client.EXECUTION_REQUESTS`).

The binding is proven in full at three moments, in Stage B's order (the data key's key list first, then the execution
key's own read): the preview, the arm, and immediately before the market's first order. At the preview and the arm the
data key also reads the account's identity. The local half, no request at all, is checked at each of those moments,
before every later order, and every 5 seconds while the pilot runs:
  * both Stage A records (`kt prod read-check --key data`, then `--key execution`): passing, of THESE two keys, for
    this environment, within 24 hours (and, at the preview and the arm, until the market closes); the data key
    read-only and account-wide; the execution key exactly read and write::trade, locked to the integer 0, proven with
    this same data key. A newer record that shows other keys, scopes or locks voids the arm;
  * the account's identity pinned in the check ledger (from an order of the account, read by the data key: Stage B's)
    equal to what the data key reads at the preview and the arm; the order engine also holds every order it
    reconciles to it (`expected_user_id`);
  * no answer 401 or 403 to either key since the arm (`KalshiClient.observers`).
Whatever cannot be proven refuses, or blocks the order and halts the pilot. Nothing is retried, nothing broader is
tried in its place, and nothing re-arms. The key list and the balance are read for no decision tick and for no order
but the market's first.
"""
from __future__ import annotations

import hashlib
import os

from .. import keyscope, stage_b_record
from .. import ledger as L
from ..engine import NotYet, PermitError
from . import prodcheck, prodread, stage_b_recovery

SUBACCOUNT = 0                         # the primary subaccount, the one the execution key is locked to: the pilot's only one
MOMENTS = ("preview", "arm", "first_order")
BINDING = prodcheck.BINDING            # both keys as the exchange lists them: fingerprints, scopes, locks
STOPPED = "key_binding"                # the pilot's stop reason when the binding fails after the arm
# Kalshi's balance request has its own limit: one a second at the Basic tier, its bucket holding one second (no burst)
# (https://docs.kalshi.com/getting_started/rate_limits). Whether it counts per key or per account is not documented:
# ASSUMED per account, shared by both keys, until shown otherwise. The first order's proof asks the balance; it is not
# asked within this spacing of the last balance request of either key (`request_budget`); the isolated sender keeps the
# machine's own, a quarter second more and from the answer (`kalshi_client.owner_balance_spacing`).
BALANCE_SPACING_MS = 1_000


class BindingRefused(PermitError):
    """The two keys' binding is not proven, or has changed since it was. Nothing is sent."""


def fingerprint(text) -> str:
    return hashlib.sha256(str(text).encode()).hexdigest()[:12]


def split(api):
    """Local, before any request: `api` must hold both keys (`kalshi_client.TwoKeyClient`). Returns the DATA key's
    client, the only one the pilot's market data is ever given."""
    data, ex = getattr(api, "data", None), getattr(api, "execution", None)
    if getattr(api, "key_role", None) != keyscope.EXECUTION or data is None or ex is None:
        raise BindingRefused(
            f"the pilot needs both keys, and this client holds the {getattr(api, 'key_role', 'unknown')} key alone: the read-only "
            "data key for its market data and every read, the execution key for its orders (`sudo kt-exec-key`, docs/EXECUTION_KEY.md)")
    if getattr(data, "key_role", None) != keyscope.DATA or getattr(ex, "key_role", None) != keyscope.EXECUTION:
        raise BindingRefused("the client's two halves are not the data key and the execution key, one each")
    if not data.env == ex.env == api.env:
        raise BindingRefused("the two keys serve different environments: no execution crosses environments")
    if data.key_id == ex.key_id:
        raise BindingRefused("the execution key and the data key are the same key; they must be two different keys")
    if not data.subaccount == ex.subaccount == api.subaccount == SUBACCOUNT:
        raise BindingRefused(f"the pilot trades subaccount {SUBACCOUNT} (the primary) only, the one the execution key is locked to")
    return data


def lasts_until(local: dict, until_ms: int) -> None:
    """Both Stage A records must still be within 24 hours at `until_ms` (the market's close): no order of this market
    may come after either record has expired."""
    for role in (keyscope.DATA, keyscope.EXECUTION):
        if local[role]["ts"] + prodread.MAX_AGE_MS <= until_ms:
            raise BindingRefused(f"the {role} key's Stage A turns 24 hours old before the market closes: run `kt prod read-check --key "
                                 f"{role}` again, then a new preview")


def records(state_dir: str, api, *, until_ms: int | None = None, **kw) -> dict:
    """The local half, no request: both Stage A records and the pinned identity, from `<state>/prodcheck.db`."""
    split(api)
    path = os.path.join(state_dir, "prodcheck.db")
    if not os.path.exists(path) or not L.is_ledger(path):
        raise BindingRefused("no read-only production check is on record: `kt prod read-check --key data`, then `--key execution`")
    ok, why = stage_b_record.is_record(path)
    if not ok:
        raise BindingRefused(f"the Stage A records in {path} are not in Stage B's record: {why}")
    led = L.Ledger(path, readonly=True, **kw)
    try:
        try:
            data = prodread.require_stage_a(led, env=api.env, account=api.data.account, role=keyscope.DATA)
            ex = prodread.require_stage_a(led, env=api.env, account=api.account, role=keyscope.EXECUTION)
        except prodread.StageARequired as e:
            raise BindingRefused(f"stage A: {e}") from e
        user_id = led.get_meta("exchange_user_id")
        # Stage B's proof invalidated in this record (by a check of it at any time, `stage_b_recovery.recheck`): the
        # pilot that relied on it stops before its next order, from this file alone. A reinstatement is the owner's.
        inv = stage_b_recovery.current_invalidation(led)
    finally:
        led.close()
    if inv is not None:
        raise BindingRefused(f"Stage B's proof in this record is invalidated ({inv.get('id')}): " + "; ".join(inv.get("reasons") or [])[:300])
    data_fp, exec_fp = keyscope.fingerprint(api.data.key_id), keyscope.fingerprint(api.execution.key_id)
    if data.get("key_fingerprint") != data_fp:
        raise BindingRefused("the data key's Stage A on record checked another key: run `kt prod read-check --key data` again")
    if ex.get("key_fingerprint") != exec_fp:
        raise BindingRefused("the execution key's Stage A on record checked another key: run `kt prod read-check --key execution` again")
    if ex.get("data_key_fingerprint") != data_fp:
        raise BindingRefused("the execution key's Stage A on record was proven with another data key: run `kt prod read-check --key "
                             "execution` again")
    try:
        keyscope.check(keyscope.DATA, data.get("key_scopes") or [])
        keyscope.check(keyscope.EXECUTION, ex.get("key_scopes") or [])
    except keyscope.KeyScopeError as e:
        raise BindingRefused(f"stage A on record: {e}") from e
    if sorted(data.get("key_scopes") or []) != sorted(ex.get("data_key_scopes") or []):
        raise BindingRefused("the two Stage A records list the data key with different scopes: run both read-only checks again")
    if data.get("key_subaccount_lock") is not None or ex.get("data_key_lock") not in ("absent", "null"):
        raise BindingRefused("the data key must be account-wide (no subaccount lock): it reads the key list and every order of the "
                             "account, which a locked key may not")
    lock = ex.get("key_subaccount_lock")
    if type(lock) is not int or lock != SUBACCOUNT or ex.get("subaccount") != SUBACCOUNT:
        raise BindingRefused(f"the execution key's Stage A does not show the integer lock {SUBACCOUNT} on subaccount {SUBACCOUNT} "
                             f"({lock!r}); a missing lock is not a lock to {SUBACCOUNT}")
    if not user_id:
        raise BindingRefused("the account's exchange-confirmed identity is not pinned in the check ledger: it is pinned from an "
                             "order of the account read by the data key (Stage B's order, or a Stage A after it)")
    local = {keyscope.DATA: data, keyscope.EXECUTION: ex, "user_id": user_id, "account_identity": fingerprint(user_id),
             "binding": {k: ex.get(k) for k in BINDING}}
    if until_ms is not None:
        lasts_until(local, until_ms)
    return local


def prove(api, local: dict, *, moment: str) -> dict:
    """The remote half, in Stage B's order: the DATA key reads the account's key list (both keys, their scopes and
    locks, nothing the provisioning helper left over), then the EXECUTION key makes its own balance read. At the
    preview and the arm the data key then reads the account's identity. All of it must agree with `local`."""
    if moment not in MOMENTS:
        raise ValueError(f"unknown moment {moment!r}")
    try:
        rec = keyscope.verify_execution(api)
    except PermitError as e:
        raise BindingRefused(f"{moment}: {e}") from e
    got = {k: rec.get(k) for k in BINDING}
    if got != local["binding"]:
        changed = ", ".join(k for k in BINDING if got.get(k) != local["binding"].get(k))
        raise BindingRefused(f"{moment}: the exchange lists the keys otherwise than their Stage A records show ({changed}): a key "
                             "was rotated, re-scoped or re-locked. Nothing is sent; run both read-only checks again, then a new preview")
    out = dict(got, moment=moment)
    if moment != "first_order":
        try:
            uid = api.account_identity()
        except Exception as e:  # noqa: BLE001 - an identity that cannot be read is not proven
            raise BindingRefused(f"{moment}: the data key could not read the account's identity ({type(e).__name__}); nothing is sent") from e
        if uid != local["user_id"]:
            raise BindingRefused(f"{moment}: the account's identity as the data key reads it is "
                                 f"{'not shown' if not uid else 'another'} than the one pinned in the check ledger; nothing is sent")
        out["account_identity"] = fingerprint(uid)
    return out


def shown(local: dict) -> dict:
    """What the preview shows and binds (it is part of the preview's hash): fingerprints, scopes, locks, the subaccount
    and the identity's fingerprint. Never a key id, never the identity itself."""
    b = local["binding"]
    return dict(binding=dict(b), subaccount=SUBACCOUNT, account_identity=local["account_identity"],
                data_key=f"{b['data_key_fingerprint']}: scopes {b['data_key_scopes']}, account-wide (lock {b['data_key_lock']}); signs "
                         "every read and all market data",
                execution_key=f"{b['key_fingerprint']}: scopes {b['key_scopes']}, locked to subaccount {b['key_subaccount_lock']}; signs "
                              "its own balance read and this market's orders, nothing else",
                stage_a_ts=dict(data=local[keyscope.DATA]["ts"], execution=local[keyscope.EXECUTION]["ts"]),
                proven="at this preview; again at the arm and immediately before the market's first order")


class Guard:
    """Protects every order after the arm. The order engine calls it immediately before it reserves money for an order
    (`Engine.pre_send`): before the market's FIRST order, the binding in full again, from the exchange (two requests);
    before every order, and every 5 seconds from the pilot's watchdog, the local half alone (no request). Once refused
    it stays refused: the pilot stops for good, and nothing re-arms. `observers` on both clients tell it of any 401 or
    403 answer, on any request of either key."""

    def __init__(self, api, state_dir: str, local: dict, *, journal=None, **kw):
        split(api)
        self.api, self.state_dir, self.local, self.kw = api, state_dir, local, kw
        self.journal = journal or (lambda kind, payload: None)
        self.void: str | None = None
        self.first_order_proven = False      # a proof made for the market's first order
        self.first_order_written = False     # an order since that proof may have left the process (the engine says)
        self.local_checks = 0
        self.proofs = 0
        self.not_yet = 0                     # signals blocked because the proof could not be made inside the balance limit
        for client in (api.data, api.execution):
            client.observers.append(self.saw)

    def saw(self, role: str, method: str, path: str, status: int) -> None:
        """From any thread, after any answer. Only notes; the pump thread acts on it."""
        if status in (401, 403) and self.void is None:
            self.void = (f"the exchange answered HTTP {status} to the {role} key ({method} {path}): it may have been deleted, rotated "
                         "or re-scoped, or the exchange refuses it")

    def check(self) -> None:
        """The local half, no request."""
        if self.void is not None:
            raise BindingRefused(self.void)
        self.local_checks += 1
        try:
            again = records(self.state_dir, self.api, **self.kw)
        except BindingRefused as e:
            self.void = f"the Stage A records no longer bind the two keys: {e}"
            raise BindingRefused(self.void) from e
        except Exception as e:  # noqa: BLE001 - a check ledger that cannot be read proves nothing: refused, like a refusal
            self.void = f"the Stage A records could not be read ({type(e).__name__}): the binding cannot be shown"
            raise BindingRefused(self.void) from e
        if again["binding"] != self.local["binding"] or again["user_id"] != self.local["user_id"]:
            self.void = ("a newer Stage A record shows other keys, scopes or locks than the arm proved, or the pinned identity changed: "
                         "the arm is void")
            raise BindingRefused(self.void)

    def __call__(self, sig) -> None:
        """`Engine.pre_send`. Until an order of the market may have left the process, every attempt is the market's
        first order and is proven in full: an attempt the last check refused (late, STOP, `modes/handoff.py`) sent
        nothing, so the next attempt is proven again. The proof is never skipped; when it cannot be made now without
        breaking the balance limit, this signal is blocked (`NotYet`, recorded, not a fault) and a later one makes it."""
        self.check()
        if self.first_order_written:
            return
        since = getattr(self.api, "since_balance_read_s", None)
        gap = since() if since is not None else None
        if gap is not None and round(gap * 1000) < max(BALANCE_SPACING_MS, getattr(self.api, "balance_spacing_ms", 0)):
            self.not_yet += 1
            raise NotYet(f"the first order's proof asks the balance, which was asked {max(0, round(gap * 1000))} ms ago; Kalshi allows one "
                         f"balance request a second (taken as shared by both keys): this signal is blocked, a later one makes the proof")
        try:
            proof = prove(self.api, self.local, moment="first_order")
        except BindingRefused as e:
            self.void = self.void or str(e)
            raise
        self.first_order_proven = True
        self.proofs += 1
        self.journal("key_binding_proven", dict(proof, ticker=sig.ticker, decision_ts=sig.decision_ts))

    def written(self) -> None:
        """The engine: the order just proven may have left the process (an answer of any kind, or none). Every later
        order is protected by the local half and the order's last check alone, as before."""
        if self.first_order_proven:
            self.first_order_written = True
