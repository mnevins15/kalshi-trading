"""Minimal Kalshi REST client: fixed host allowlist per environment, signed requests,
exactly one attempt per request, and a single write endpoint.

There is no cancel, amend or batch call in this client at all, so it cannot
touch unrelated orders. Writes need a bound WritePermit; a production permit
only exists after a single-use owner authorization was consumed in the ledger.

Field names follow docs.kalshi.com as read on 2026-12-20 (Create Order V2,
fixed-point representation, Get Fills/Order/Market/Event/Series, signing) and
compared again on 2027-01-01 (docs/KALSHI_API_NOTES.md).

Schema verification before any write (there is no demo prerequisite):
  1. every order body is checked against ORDER_BODY_SCHEMA, the documented
     request schema, and anything outside it is refused;
  2. the write gate on a client is closed by default and opens only with a
     recent, passing Stage A record: an authenticated READ-ONLY check that
     this exact account's live responses parse with these parsers.
The first production order (Stage B, <= $5) is itself the first live test
of the request body; nothing here claims otherwise.

Two keys (`keyscope.py`). A client holds one of them and knows which: the DATA key (read scopes only; every read,
market data, Stage A of the data key) or the EXECUTION key (exactly read and write::trade, locked to subaccount 0;
Stage B's one order). An execution-key client signs exactly two requests, its balance read and the order
(EXECUTION_REQUESTS); anything else it is asked for is refused before it is signed. It writes only once a Stage A of
that same key and subaccount, whose binding check passed, has opened its gate. The execution key is read from its own
two variables and only from a file: never from key text in the environment.

`TwoKeyClient` (what `connect(role="execution")` returns) holds both: the execution key for those two requests, the
account-wide data key for every other read (the key list that proves the execution key's scopes and lock, the market
and the account before the order, and the order, its fills and the settlement after it).
"""
from __future__ import annotations

import base64
import http.client
import json
import os
import stat
import re
import socket
import time
import urllib.parse
from collections import deque
from datetime import datetime
from decimal import Decimal

from . import CODE_ROOT, fivepm, guards, keyscope, order_answers, permissions
from .engine import NotYet, PermitError, WritePermit
from .exchange import (AmbiguousSubmit, BalanceStampUnusable, ExchangeError, Fill, MarketInfo, NotSent, OfflineError, OrderAck,
                       OrderRequest, OrderState, RateLimited, Rejected, hand_over, read_error)
from .finality import REFUSALS
from .money import ONE, ZERO, TickTable, dec, fmt_count, fmt_price

# Kalshi's REST hosts (docs: getting_started/api_environments; changelog of 24 December 2026). EVERY GET, private reads
# included (balance, orders, fills, positions, the key list), goes to the environment's READ host; the engine's one
# write, the order (POST), to its TRADING host. Only the hostname differs: the path, the key and the signature
# (timestamp + method + full path; neither the hostname nor the query is signed) are the same on both. A request for
# one host is never sent to the other: no fallback either way, and a read refused, rate limited or failed on the read
# host is not repeated on the trading host. (demo-api.kalshi.co / api.elections.kalshi.com are older aliases; unused.)
HOSTS = {"demo": "external-api.demo.kalshi.co", "prod": "external-api.kalshi.com"}                   # trading: the order only
READ_HOSTS = {"demo": "external-api-read.demo.kalshi.co", "prod": "external-api-read.kalshi.com"}    # every GET


def host_for(env: str, method: str) -> str:
    """The one host a request of `method` may go to in `env`: GET the read host, POST the trading host."""
    if env not in HOSTS:
        raise PermitError(f"unknown environment {env!r}")
    if method == "GET":
        return READ_HOSTS[env]
    if method == "POST":
        return HOSTS[env]
    raise PermitError(f"request not allowed: {method}")


API_PREFIX = "/trade-api/v2"
ORDERS_PATH = API_PREFIX + "/portfolio/events/orders"       # the only write path
# The answers to an order that the documentation calls a rejection of it, whatever their code (docs/KALSHI_API_NOTES.md). 429 is a
# rejection too and halts besides; of a 409, only the codes of `finality.REFUSALS` are taken as one. Any other status is unknown.
REFUSED_STATUSES = frozenset({400, 401, 403, 404, 410})
BALANCE_PATH = API_PREFIX + "/portfolio/balance"
# Everything the execution key ever signs: its one portfolio read (`keyscope.execution_read`) and the order.
EXECUTION_REQUESTS = frozenset({("GET", BALANCE_PATH), ("POST", ORDERS_PATH)})
# `kt prodcheck review` (`ReviewClient`): the reads a Stage B preview makes, and nothing else, GET only. The data key:
# the account's key list, the market with its event and series, the position and the resting orders, whether the
# exchange takes orders, and the balance on the market's shard. The execution key: its own balance read. A path ending
# in "/*" is that folder and one name in it.
REVIEW_READS = {keyscope.DATA: (API_PREFIX + "/api_keys", API_PREFIX + "/markets/*", API_PREFIX + "/events/*",
                                API_PREFIX + "/series/*", API_PREFIX + "/portfolio/positions", API_PREFIX + "/portfolio/orders",
                                API_PREFIX + "/exchange/status",
                                BALANCE_PATH),               # the balance on the market's exchange shard (`get_balance`)
                keyscope.EXECUTION: (BALANCE_PATH,)}
# `kt pilot recover` (`RecoveryClient`): the account's own records of the pilot's one market, GET only, the data key
# alone. No market, event, series, candle, listing or balance is among them.
RECOVERY_READS = tuple(API_PREFIX + p for p in ("/api_keys", "/portfolio/orders", "/portfolio/fills", "/portfolio/positions",
                                                "/portfolio/settlements", "/historical/orders", "/historical/fills"))
WS_PATH = "/trade-api/ws/v2"                                # market data; read only
SCHEMA_CHECKED_ON = "2027-01-01 (docs read again, OpenAPI 3.43.0; no host round-trip yet)"
STAGE_A_MAX_AGE_MS = 24 * 3600 * 1000
# `GET /historical/cutoff`, the archive's four dates: of orders (canceled or executed before it), of fills, of markets (settled before
# it) and of settled positions (last updated before it: the one that is optional in the documentation).
CUTOFFS = ("orders_updated_ts", "trades_created_ts", "market_settled_ts", "market_positions_last_updated_ts")
# The documented filters of `GET /markets` that a listing request here may carry.
LISTING_KEYS = frozenset({"series_ticker", "event_ticker", "tickers", "status", "limit", "cursor", "min_close_ts", "max_close_ts"})
# Documented Create Order V2 request schema, restricted to what this engine is allowed to send.
ORDER_BODY_SCHEMA = {
    "ticker": lambda v: isinstance(v, str) and len(v) >= 1,
    "side": lambda v: v in ("bid", "ask"),
    "price": lambda v: isinstance(v, str) and re.fullmatch(r"0\.\d{4}", v) is not None and 0 < float(v) < 1,
    "count": lambda v: isinstance(v, str) and re.fullmatch(r"\d+\.\d{2}", v) is not None and float(v) > 0,
    "time_in_force": lambda v: v == "immediate_or_cancel",
    "self_trade_prevention_type": lambda v: v == "taker_at_cross",
    "client_order_id": lambda v: isinstance(v, str) and re.fullmatch(r"[A-Za-z0-9_\-:+=/]{1,64}", v) is not None,
    "subaccount": lambda v: isinstance(v, int) and not isinstance(v, bool) and v >= 0,
}


def validate_order_body(body: dict):
    """Exactly the documented fields, each in its documented form. No post_only, expiration or anything else."""
    if set(body) != set(ORDER_BODY_SCHEMA):
        raise PermitError(f"order body fields differ from the verified schema: {sorted(set(body) ^ set(ORDER_BODY_SCHEMA))}")
    for k, ok in ORDER_BODY_SCHEMA.items():
        if not ok(body[k]):
            raise PermitError(f"order body field {k!r} does not match the verified schema")


class Credentials:
    """Per-environment API key. The private key stays in a file outside the repo; nothing is logged."""

    ENV_VARS = {"demo": ("KALSHI_DEMO_KEY_ID", "KALSHI_DEMO_PRIVATE_KEY_FILE"),
                "prod": ("KALSHI_PROD_KEY_ID", "KALSHI_PROD_PRIVATE_KEY_FILE")}
    # Alternative for hosts with no private filesystem (e.g. a cloud session): the PEM text in a variable. DATA KEY ONLY.
    PEM_VARS = {"demo": "KALSHI_DEMO_PRIVATE_KEY_PEM", "prod": "KALSHI_PROD_PRIVATE_KEY_PEM"}
    # The execution key (read + write::trade), production only, from a file only (deploy/bin/kt-exec-key installs it).
    EXEC_VARS = ("KALSHI_PROD_EXEC_KEY_ID", "KALSHI_PROD_EXEC_PRIVATE_KEY_FILE")
    # Under systemd, a key handed to one unit alone (`LoadCredential=`): the NAME of the credential, read from the unit's
    # own credential folder ($CREDENTIALS_DIRECTORY), in place of the file the settings name. The isolated sender's unit
    # (kt-exec-sender@.service) gets both keys this way; no other unit is given either.
    CREDENTIAL_VARS = {"data": "KALSHI_PROD_PRIVATE_KEY_CREDENTIAL", "execution": "KALSHI_PROD_EXEC_PRIVATE_KEY_CREDENTIAL"}

    def __init__(self, env: str, key_id: str, key_file: str | None, subaccount: int = 0, pem: bytes | None = None,
                 role: str = keyscope.DATA):
        self.env, self.key_id, self.key_file, self.subaccount = env, key_id, key_file, int(subaccount)
        self._pem = pem
        self.role = role

    @staticmethod
    def normalize_pem(text: str) -> bytes:
        """Rebuild a PEM that lost its line breaks (pasted into a one-line settings field, or with literal \\n)."""
        m = re.search(r"-----BEGIN ([A-Z0-9 ]+)-----(.*?)-----END \1-----", text.replace("\\n", "\n"), re.S)
        if not m:
            raise PermitError("private key variable does not contain a PEM block")
        body = re.sub(r"\s+", "", m.group(2))
        lines = "\n".join(body[i:i + 64] for i in range(0, len(body), 64))
        return f"-----BEGIN {m.group(1)}-----\n{lines}\n-----END {m.group(1)}-----\n".encode()

    @classmethod
    def from_environment(cls, env: str, repo_root: str | None = None, subaccount: int = 0,
                         role: str = keyscope.DATA) -> "Credentials":
        if role == keyscope.EXECUTION:
            return cls._execution(env, repo_root, subaccount)
        if role != keyscope.DATA:
            raise PermitError(f"unknown key role {role!r}")
        kid_var, file_var = cls.ENV_VARS[env]
        kid, path, pem = os.environ.get(kid_var), os.environ.get(file_var), os.environ.get(cls.PEM_VARS[env])
        cred = cls._credential(env, keyscope.DATA)
        if cred is not None:
            if not kid:
                raise PermitError(f"{env} credentials not configured ({kid_var})")
            return cls(env, kid, cred, subaccount)
        if kid and pem and not path:
            return cls(env, kid, None, subaccount, cls.normalize_pem(pem))      # held in memory only, never written
        if not kid or not path:
            raise PermitError(f"{env} credentials not configured ({kid_var} plus {file_var} or {cls.PEM_VARS[env]})")
        return cls(env, kid, cls._private_file(path, repo_root), subaccount)

    @classmethod
    def _credential(cls, env: str, role: str) -> str | None:
        """The path of a key given to this unit alone by systemd, or None when no credential is named."""
        name = os.environ.get(cls.CREDENTIAL_VARS[role])
        if not name:
            return None
        if env != "prod":
            raise PermitError("a systemd credential names a production key only")
        folder = os.environ.get("CREDENTIALS_DIRECTORY", "")
        if not re.fullmatch(r"[A-Za-z0-9._-]{1,64}", name) or name in (".", "..") or not os.path.isabs(folder):
            raise PermitError(f"{cls.CREDENTIAL_VARS[role]} names no credential of this unit (systemd's LoadCredential=)")
        path = os.path.join(folder, name)
        if not os.path.isfile(path):
            raise PermitError(f"the credential {name!r} is not in this unit's credential folder")
        return cls._credential_file(folder, path)

    @staticmethod
    def _credential_file(folder: str, path: str) -> str:
        """A key handed to this unit by systemd. systemd writes it 0400 in the unit's own credential folder and, where
        the file system has ACLs, gives the unit's user read access by an ACL, which the mode shows as group read (the
        ACL's mask): so group READ is not taken as access here, as it is for an ordinary key file (`_private_file`).
        Refused: a link, anything but a regular file, any access for others, any write access but the owner's, an
        owner other than root or this user, and the same of the folder."""
        uid = os.getuid()
        for p, want_dir in ((folder, True), (path, False)):
            st = os.lstat(p)
            if (stat.S_ISDIR(st.st_mode) if want_dir else stat.S_ISREG(st.st_mode)) is not True:
                raise PermitError("a credential must be a regular file in this unit's credential folder (no link)")
            if st.st_mode & 0o027 or st.st_uid not in (0, uid):
                raise PermitError("a credential, and its folder, must be this unit's alone (systemd's LoadCredential=)")
        return os.path.realpath(path)

    @staticmethod
    def _private_file(path: str, repo_root: str | None) -> str:
        real, root = os.path.realpath(path), os.path.realpath(repo_root or CODE_ROOT)
        if real == root or real.startswith(root + os.sep):
            raise PermitError("private key file must live outside the repository")
        if os.stat(real).st_mode & 0o077:
            raise PermitError("private key file must not be readable by group/others (chmod 600)")
        return real

    @classmethod
    def _execution(cls, env: str, repo_root: str | None, subaccount: int) -> "Credentials":
        """The execution key: production only, a file only, and never the data key under another name."""
        if env != "prod":
            raise PermitError("the execution key exists for production only")
        kid_var, file_var = cls.EXEC_VARS
        kid, path = os.environ.get(kid_var), os.environ.get(file_var)
        cred = cls._credential(env, keyscope.EXECUTION)
        if not kid or not (cred or path):
            raise PermitError(f"no execution key is installed ({kid_var} and {file_var}; sudo kt-exec-key, docs/EXECUTION_KEY.md)")
        real = cred or cls._private_file(path, repo_root)
        data_kid, data_path = os.environ.get(cls.ENV_VARS["prod"][0]), os.environ.get(cls.ENV_VARS["prod"][1])
        if data_kid and data_kid == kid:
            raise PermitError("the execution key id is the data key's id: the two roles need two different keys")
        data_cred = cls._credential(env, keyscope.DATA)
        for other in (data_path, data_cred):
            if other and os.path.exists(other) and os.path.realpath(other) == real:
                raise PermitError("the execution key file is the data key's file: the two roles need two different keys")
        return cls(env, kid, real, subaccount, role=keyscope.EXECUTION)

    @property
    def account(self) -> str:
        import hashlib
        # environment + API key fingerprint + subaccount: a rotated key or another subaccount is a different binding
        return f"{self.env}-key-{hashlib.sha256(self.key_id.encode()).hexdigest()[:12]}-sub{self.subaccount}"

    def signer(self):
        from cryptography.hazmat.primitives import hashes, serialization     # optional dependency: [live]
        from cryptography.hazmat.primitives.asymmetric import padding
        if self._pem is not None:
            data = self._pem
        else:
            with open(self.key_file, "rb") as fh:
                data = fh.read()
        key = serialization.load_pem_private_key(data, password=None)

        from cryptography.hazmat.primitives.asymmetric import ed25519

        def sign(message: bytes) -> str:
            if isinstance(key, ed25519.Ed25519PrivateKey):
                sig = key.sign(message)                                    # Ed25519 keys sign the string directly
            else:
                sig = key.sign(message, padding.PSS(mgf=padding.MGF1(hashes.SHA256()),
                                                    salt_length=padding.PSS.DIGEST_LENGTH), hashes.SHA256())
            return base64.b64encode(sig).decode()
        return sign


def https_transport(method: str, host: str, path: str, headers: dict, body: bytes | None, timeout: float = 5.0, *, handoff=None):
    """One attempt, no redirects, no retries. Refuses to run when KT_OFFLINE=1 (CI, tests), except towards the offline
    tests' local stand-in of the exchange, as `pooled_transport` does: `KT_TEST_VENUE` (host:port on this machine) with
    `KT_TEST_VENUE_CA` (the test's own authority), the certificate still checked for the exchange's own host name.
    Anywhere but offline that setting is refused, and nothing is written (`NotSent`).

    `handoff` (the BTC pilot's orders only, `modes/handoff.py`): the order's LAST check. The connection is opened first
    (TCP and TLS: not one byte of the request), then the check runs, then the request is written. A connection that
    cannot be opened, or a check that refuses, raises `NotSent`: the order provably never left this machine. Anything
    that fails once writing has begun stays ambiguous, as before.

    The exchange's two hosts are told apart here as well as in the client (`host_for`): a read host is never written
    an order, and a trading host is never asked a read. Neither refusal leaves this machine."""
    if host in READ_HOSTS.values() and method != "GET":
        raise NotSent(f"an order is never written to {host} (a read host); nothing was written", halt=True)
    if host in HOSTS.values() and method != "POST":
        raise PermitError(f"{method} is not a request for {host} (the trading host takes the order alone): refused, "
                          "and no other host is asked in its place")
    try:
        to, ca = _test_venue(host)
    except PermitError as e:
        raise NotSent(f"{e}; nothing was written", halt=True) from e
    if to is None:
        if guards.offline():
            raise OfflineError("network disabled (KT_OFFLINE=1)")
        conn = http.client.HTTPSConnection(host, timeout=timeout)
    else:
        import ssl
        from .https_pool import _is_loopback
        if not _is_loopback(to[0]):
            raise NotSent("the tests' stand-in must be on this machine (127.0.0.1 or ::1); nothing was written", halt=True)
        conn = http.client.HTTPSConnection(host, timeout=timeout, context=ssl.create_default_context(cafile=ca))
        conn._create_connection = lambda _addr, t, src=None: socket.create_connection(to, t, src)   # TLS checks the host's name
    try:
        if handoff is not None:
            try:
                conn.connect()
            except (OSError, http.client.HTTPException) as e:
                raise NotSent(f"the connection to the exchange could not be opened ({type(e).__name__}); nothing was written",
                              halt=True) from e
            hand_over(handoff)
            conn.auto_open = 0                       # nothing may open a connection after the last check
            if conn.sock is None:
                raise NotSent("the connection closed after the last check and before the order was written; nothing was written",
                              halt=True)
        conn.request(method, path, body=body, headers=headers)
        resp = conn.getresponse()
        return resp.status, resp.read()
    finally:
        conn.close()


https_transport.takes_handoff = True                 # a transport that can hold an order for its last check (`_call`)


def order_body(req: OrderRequest, subaccount: int = 0) -> dict:
    """V2 event-order body: YES-perspective price, IOC, taker_at_cross; no post_only, no expiration."""
    if req.book_side not in ("bid", "ask"):
        raise Rejected("book_side must be bid or ask")
    return {
        "ticker": req.ticker,
        "side": req.book_side,
        "price": fmt_price(req.yes_price),
        "count": fmt_count(req.count),
        "time_in_force": "immediate_or_cancel",
        "self_trade_prevention_type": "taker_at_cross",
        "client_order_id": req.client_order_id,
        "subaccount": int(subaccount),
    }


def _ts(v) -> int | None:
    if v is None:
        return None
    if isinstance(v, int):
        return v if v > 10**11 else v * 1000
    try:
        return int(datetime.fromisoformat(str(v).replace("Z", "+00:00")).timestamp() * 1000)
    except ValueError:
        return None


_NOT_FOUND: dict = {}        # `KalshiClient._object`'s answer for a 404 where the caller must tell it from an empty 200

# The lists whose page documents `cursor` as an optional field (Get Positions, Get Settlements: OpenAPI 3.43.0, read 1
# January 2027): there a page without it is the last one. Everywhere else a page without its cursor is not that page.
CURSOR_OPTIONAL = frozenset({"/portfolio/positions", "/portfolio/settlements"})


def _field_names(d: dict) -> str:
    """The names of an answer's top-level fields, for an error message: names only, plain ones, at most eight."""
    names = sorted(k for k in d if isinstance(k, str) and re.fullmatch(r"[A-Za-z0-9_]{1,40}", k))
    return ", ".join(names[:8]) or "no field"


def _error_code(data) -> str:
    """The `error.code` of an error answer, "" when it has none that can be read. Never raises: the answer to an order
    was refused or is not understood, and both are the caller's to judge."""
    try:
        code = json.loads(data)["error"]["code"]
    except Exception:  # noqa: BLE001
        return ""
    return code if isinstance(code, str) and re.fullmatch(r"[a-z0-9_]{1,64}", code) else ""


def _first(d: dict, *names):
    for n in names:
        if d.get(n) is not None:
            return d[n]
    return None


class BalanceSpacing:
    """Kalshi's balance limit (one request a second at the Basic tier, no burst: getting_started/rate_limits), kept
    for every process of this machine that signs a balance request, both keys counted together (whether the limit is
    per key or per account is not documented: `request_budget.BALANCE_SHARED_ACROSS_KEYS`). One file holds when the
    last balance request was made: the boot it was made in and CLOCK_MONOTONIC, which every process of a boot shares.
    It is taken under an exclusive lock, so two processes cannot both believe the second is free.

    `take()`: before the request. If less than a second has passed, it waits for the rest of the second while the
    wait is at most `wait_s`, and otherwise raises `NotYet` (the request is not made). The isolated sender sets
    `wait_s = 0` once it is armed: an order's proof never waits, it is blocked and a later signal makes it.

    `from_answer` (off unless asked for; a person's commands ask, `owner_balance_spacing`): the file is written again when
    the request has been ANSWERED or has failed (`answered()`), so the next one is spaced from the end of this one.
    Spaced from its start alone, two requests a second apart reach the exchange closer together whenever the second
    connection is made faster than the first; spaced from the answer they cannot, whatever the connections take: the
    exchange had counted the first before it answered."""

    def __init__(self, path: str, *, spacing_ms: int = 1_000, wait_s: float = 1.0, from_answer: bool = False,
                 mono=time.monotonic_ns, sleep=time.sleep, boot_id=None):
        self.path, self.spacing_ns, self.wait_s = path, int(spacing_ms) * 1_000_000, float(wait_s)
        self.from_answer = bool(from_answer)
        self.mono, self.sleep = mono, sleep
        self.boot_id = boot_id if boot_id is not None else _boot_id()
        self.waited_s = 0.0
        self.refused = 0
        self.unstamped = 0                                   # answers whose time could not be written (`answered`)

    def _read(self, fh) -> int | None:
        fh.seek(0)
        parts = fh.read().split()
        return int(parts[1]) if len(parts) == 2 and parts[0] == self.boot_id and parts[1].isdigit() else None

    def since_s(self) -> float | None:
        """Seconds since the machine's last balance request, or None if none this boot (or the file is unreadable,
        which `take` will say)."""
        import fcntl
        try:
            with open(self.path, "a+") as fh:
                fcntl.flock(fh, fcntl.LOCK_SH)
                last = self._read(fh)
        except OSError:
            return 0.0                                       # cannot tell: as if one had just been made
        return None if last is None else (self.mono() - last) / 1e9

    def take(self) -> None:
        """Before the request (see above). `BalanceStampUnusable` where the file cannot be used: the request is not made."""
        try:
            self._take()
        except (OSError, ValueError) as e:
            raise BalanceStampUnusable("the balance was not asked: the file that keeps this machine's limit of one balance request a "
                                       f"second ({self.path}) cannot be used ({type(e).__name__})") from e

    def _take(self) -> None:
        import fcntl
        fd = os.open(self.path, os.O_RDWR | os.O_CREAT, 0o600)
        with os.fdopen(fd, "r+") as fh:
            fcntl.flock(fh, fcntl.LOCK_EX)
            last = self._read(fh)
            if last is not None:
                rest = self.spacing_ns - (self.mono() - last)
                if rest > 0:
                    if rest / 1e9 > self.wait_s:
                        self.refused += 1
                        raise NotYet(f"the balance was asked {round((self.spacing_ns - rest) / 1e6)} ms ago by a process of this machine; "
                                     "Kalshi allows one balance request a second (taken as shared by both keys): not asked now")
                    self.sleep(rest / 1e9)
                    self.waited_s += rest / 1e9
            fh.seek(0)
            fh.truncate()
            fh.write(f"{self.boot_id} {self.mono()}\n")
            fh.flush()
            os.fsync(fh.fileno())

    def wait_out(self) -> None:
        """Waits until a balance request could be made again, at most `wait_s`, and makes none: for a caller whose next
        balance request comes at a moment that must not wait (the pilot's arm)."""
        since = self.since_s()
        rest = 0.0 if since is None else min(self.spacing_ns / 1e9 - since, self.wait_s)
        if rest > 0:
            self.sleep(rest)
            self.waited_s += rest

    def answered(self) -> None:
        """After a balance request has been answered, or has failed: with `from_answer`, the file holds this moment
        from now on, and the next request of any process waits from here. Never raises: the answer is already here,
        and a time that could not be written only means the next request may be asked too early and be refused by
        the exchange, which every caller takes as a refusal."""
        if not self.from_answer:
            return
        import fcntl
        try:
            fd = os.open(self.path, os.O_RDWR | os.O_CREAT, 0o600)
            with os.fdopen(fd, "r+") as fh:
                fcntl.flock(fh, fcntl.LOCK_EX)
                fh.seek(0)
                fh.truncate()
                fh.write(f"{self.boot_id} {self.mono()}\n")
                fh.flush()
                os.fsync(fh.fileno())
        except (OSError, ValueError):
            self.unstamped += 1


# A command a person runs (Stage A, and Stage B's review, preview and execute, which each ask the balance twice: the
# execution key's own read, then the data key's read of the money on the market's exchange shard). Kalshi allows one
# balance request a second at the Basic tier, and does not say whether per key or per account: it is taken as the
# account's. Each balance request of such a command is asked no sooner than this long after the ANSWER to the one
# before it, by any process that keeps the same file: a quarter second more than the limit, because the exchange's clock
# is not this machine's. It waits at most that long, before anything is stored or used, and is never refused for its own
# wait. Not in that file: the opt-in `timing-diagnostic --balance-once`, which refuses to run beside a kt-exec command.
OWNER_BALANCE_SPACING_MS = 1_250
OWNER_BALANCE_WAIT_S = 1.5


def owner_balance_spacing(stamp_path: str) -> "BalanceSpacing":
    """The machine's balance limit as a person's command keeps it (above), and the pilot's isolated sender too
    (`modes/sender.py`), which waits for nothing once it is armed (`wait_s = 0`); all of them write the same file."""
    return BalanceSpacing(stamp_path, spacing_ms=OWNER_BALANCE_SPACING_MS, wait_s=OWNER_BALANCE_WAIT_S, from_answer=True)


def _boot_id() -> str:
    try:
        with open("/proc/sys/kernel/random/boot_id") as fh:
            return fh.read().strip() or "unknown"
    except OSError:
        return "unknown"


class KalshiClient:
    def __init__(self, env: str, account: str, key_id: str, sign, *, transport=https_transport, clock=time.time,
                 subaccount: int = 0, key_role: str = keyscope.DATA, data_key_id: str | None = None):
        if env not in HOSTS:
            raise PermitError(f"unknown environment {env!r}")
        if key_role not in keyscope.ROLES:
            raise PermitError(f"unknown key role {key_role!r}")
        self.env, self.account, self._key_id, self._sign = env, account, key_id, sign
        self.key_role = key_role                    # which of the two keys this client holds (keyscope.py)
        self.data_key_id = data_key_id              # execution clients: the data key that must share their account
        self.host = HOSTS[env]                      # the trading host: the order, and nothing else
        self.read_host = READ_HOSTS[env]            # the read host: every GET
        self._transport, self._clock = transport, clock
        self._permit: WritePermit | None = None
        self.subaccount = int(subaccount)
        self.requests_made = 0
        self.balance_read_at: float | None = None  # this client's clock when it last asked the balance (its own limit)
        self.balance_spacing: BalanceSpacing | None = None   # the machine's balance limit, across processes (the isolated sender)
        self._write_gate: dict | None = None        # a passing Stage A record; None = writes refused
        # Called with (key role, method, path, HTTP status) after every answer. They only look: the pilot's key guard
        # notes a 401 or 403 here, and the next order is then refused before it is reserved (`modes/pilot_keys.py`).
        self.observers: list = []
        self._keep_rows = None                      # `keep_rows`: what the account's lists showed, handed over as it came
        # None: as above. A tuple of paths (`REVIEW_READS`, `RECOVERY_READS`): this client only reads, only these
        # paths, GET only; it takes no permit, opens no write gate and has no order (`ReviewClient`,
        # `RecoveryClient`). Set once, never cleared.
        self.reads: tuple[str, ...] | None = None

    @property
    def key_id(self) -> str:
        """Not a secret (it names the key; the private key signs), but only its fingerprint is ever recorded."""
        return self._key_id

    def open_write_gate(self, stage_a: dict | None, now_ms: int | None = None):
        """Allow writes only on a recent, passing read-only verification of this same environment, account and
        EXECUTION key, whose exchange-reported scopes were exactly read and write::trade."""
        now_ms = int(self._clock() * 1000) if now_ms is None else now_ms
        if self.reads is not None:
            raise PermitError("this client only reads: it opens no write gate")
        if self.key_role != keyscope.EXECUTION:
            raise PermitError("this client holds the data key, which never writes; orders need the execution key")
        if (not stage_a or not stage_a.get("passed") or stage_a.get("env") != self.env
                or stage_a.get("account") != self.account):
            raise PermitError("no passing Stage A read-only verification for this environment and account")
        lock = stage_a.get("key_subaccount_lock")
        if (stage_a.get("key_role") != keyscope.EXECUTION or sorted(stage_a.get("key_scopes") or []) != sorted(keyscope.EXECUTION_SCOPES)
                or stage_a.get("key_fingerprint") != keyscope.fingerprint(self._key_id)
                or stage_a.get("execution_read") is not True or type(lock) is not int or lock != self.subaccount):
            raise PermitError("the Stage A on record is not a passing check of THIS execution key's scopes, lock and own "
                              "read; run `kt prod read-check --key execution` again")
        if not (0 <= now_ms - stage_a.get("ts", 0) <= STAGE_A_MAX_AGE_MS):
            raise PermitError("Stage A read-only verification is older than 24 hours; run it again")
        self._write_gate = dict(stage_a)

    def keep_order_answers(self, keep, also_remove=()) -> None:
        """`keep` is called once for every answer to an order of this client, and for every order that got none, with
        the answer as it came (`order_answers.Keeper`: an owner-only file beside the sender's ledger). It is evidence
        only. Nothing of the request is handed over, and the ids of this machine's keys are named so that the keeper
        cuts them out of the answer should the exchange ever repeat one."""
        self._order_answers = keep
        self._answers_remove = tuple(x for x in (self._key_id, *also_remove) if isinstance(x, str) and x)

    def _answered(self, req: OrderRequest, status, data, no_answer: str = "") -> None:
        keep = getattr(self, "_order_answers", None)
        if keep is None:
            return
        try:
            keep(client_order_id=req.client_order_id, ticker=req.ticker, status=status, body=data, no_answer=no_answer,
                 remove=getattr(self, "_answers_remove", ()))
        except Exception:  # noqa: BLE001 - evidence only: it never changes what becomes of the order
            pass

    def keep_rows(self, keep) -> None:
        """Until it is called with None, every record this client reads (each row of an account's list, one order by its
        id, one market's record) is handed to `keep(path, query, row)` as the exchange sent it, before anything here
        judges it (`stage_b_evidence`). It changes no read, asks for nothing more and cannot refuse one: a `keep` that
        raises is passed over."""
        self._keep_rows = keep

    def _hand_over(self, path: str, query: dict | None, rows) -> None:
        if self._keep_rows is None:
            return
        for row in rows:
            try:
                self._keep_rows(path, dict(query or {}), row)
            except Exception:  # noqa: BLE001 - evidence only: it never changes what a read says
                pass

    def bind_permit(self, permit: WritePermit):
        if self.reads is not None:
            raise PermitError("this client only reads: no permit is ever bound to it")
        if type(permit) is not WritePermit:
            raise PermitError("only a WritePermit can be bound to a client; a shadow permit never can")
        permit.check(self.env, self.account, next(iter(permit.tickers)), count_use=False)
        self._permit = permit

    # ---- transport -------------------------------------------------------------
    def _call(self, method: str, path: str, query: dict | None = None, body: dict | None = None, *, handoff=None):
        if self.reads is not None and (method != "GET" or not _one_of(path, self.reads)):
            raise PermitError(f"this client only reads, and only what its command needs: {method} {path} is refused before it is signed")
        if method not in ("GET", "POST") or not path.startswith(API_PREFIX + "/"):
            raise PermitError(f"request not allowed: {method} {path}")
        if method == "POST" and path != ORDERS_PATH:
            raise PermitError("the only permitted write is order creation")
        if self.host != HOSTS[self.env] or self.read_host != READ_HOSTS[self.env]:
            raise PermitError("host is not on this environment's allowlist")
        host = host_for(self.env, method)                # a read never goes to the trading host, the order never to the read host
        if self.key_role == keyscope.EXECUTION and (method, path) not in EXECUTION_REQUESTS:
            raise PermitError(f"the execution key signs only its balance read and the order; {method} {path} is the data "
                              "key's to sign")
        raw = None if body is None else json.dumps(body, separators=(",", ":")).encode()

        def signed() -> dict:
            ts = str(int(self._clock() * 1000))
            h = {"KALSHI-ACCESS-KEY": self._key_id, "KALSHI-ACCESS-TIMESTAMP": ts,
                 "KALSHI-ACCESS-SIGNATURE": self._sign((ts + method + path).encode()), "Accept": "application/json"}
            if raw is not None:
                h["Content-Type"] = "application/json"
            return h
        # A pooled transport signs once its connection is ready (`https_pool`): the timestamp is never older than the
        # wait for a connection. Every other transport is handed headers signed now.
        headers = signed if getattr(self._transport, "signs_late", False) else signed()
        full = path + ("?" + urllib.parse.urlencode({k: v for k, v in (query or {}).items() if v is not None}) if query else "")
        spaced = self.balance_spacing if path == API_PREFIX + "/portfolio/balance" else None
        if path == API_PREFIX + "/portfolio/balance":
            if spaced is not None:
                spaced.take()                            # NotYet, before anything is written, if this second is taken
            self.balance_read_at = self._clock()         # its own limit, one request a second: counted when asked (`request_budget`)
        if handoff is not None:
            if not getattr(self._transport, "takes_handoff", False):
                raise NotSent("this transport cannot hold the order for its last check; nothing was sent", halt=True)
            try:
                status, data = self._transport(method, host, full, headers, raw, handoff=handoff)
            except NotSent:
                raise                                    # nothing was written: no request was made
            except BaseException:
                self.requests_made += 1                  # written, or perhaps: it counts
                raise
            self.requests_made += 1
        else:
            self.requests_made += 1
            try:
                status, data = self._transport(method, host, full, headers, raw)
            finally:
                if spaced is not None:
                    spaced.answered()                    # where it spaces from the answer: the next one waits from here
        for look in self.observers:
            look(self.key_role, method, path, status)
        return status, data

    def ws_headers(self) -> dict:
        """Signed headers for the opening request of the market-data WebSocket. Per the documentation the signature
        "follows the same pattern as REST API requests": timestamp + "GET" + "/trade-api/ws/v2", no query, no host.
        Good for one attempt only (the timestamp must be within 30 seconds of the exchange's clock), so a caller asks
        for new ones at every connection. This sends nothing and is not a write. Market data is the data key's."""
        if self.key_role == keyscope.EXECUTION:
            raise PermitError("the execution key does not sign market-data connections; the data key does")
        ts = str(int(self._clock() * 1000))
        return {"KALSHI-ACCESS-KEY": self._key_id, "KALSHI-ACCESS-TIMESTAMP": ts,
                "KALSHI-ACCESS-SIGNATURE": self._sign((ts + "GET" + WS_PATH).encode())}

    def _object(self, path: str, query: dict | None = None, *, not_found=None) -> dict:
        """One read, strictly: HTTP 200 and a JSON object, and nothing else is an answer. A 404 is an error like any other
        status, unless the caller says what "not found" means for this one path (`not_found`)."""
        try:
            status, data = self._call("GET", API_PREFIX + path, query)
        except (OSError, http.client.HTTPException) as e:
            raise ExchangeError(f"read failed: {type(e).__name__}") from e
        if status == 404 and not_found is not None:
            return not_found
        if status == 429:
            raise RateLimited("rate limited on read")
        if status != 200:
            raise read_error(status, f"read {path} returned HTTP {status}")
        try:
            d = json.loads(data, parse_float=Decimal)
        except (ValueError, RecursionError) as e:
            raise read_error(status, f"read {path}: the answer is not JSON that can be read") from e
        if not isinstance(d, dict):
            raise read_error(status, f"read {path}: the answer is not an object")
        return d

    def _get(self, path: str, query: dict | None = None) -> dict:
        """A read of something NAMED, where the exchange's 404 is its documented answer "there is none" and is read as an
        empty one: a market, its event and its series, one order by its id (`get_order`), the account's limits. Never
        the account's own lists (orders, fills, positions, settlements) nor its balance: for those a 404 says nothing
        about what the account holds, and they are read with `_object`, `_page` and `_every`."""
        return self._object(path, query, not_found={})

    def markets_text(self, query: dict, *, control_ledger=None) -> str:
        """One page of `GET /markets` exactly as the exchange sent it: the frozen strategy code and `strategy_a.roll`
        each read the text themselves. A read; no permit is involved. Three refusals come before anything is sent:
        a listing that names no series, event or ticker (no scan of the exchange); a ticker dated inside the
        protected window, or a close-time filter inside it; and a listing of anything crypto-related unless the
        caller shows WITH THIS CALL the pass it was given (`permissions.shown`; such a listing is BTC market data)."""
        unknown = sorted(set(query) - LISTING_KEYS)
        if unknown:
            raise PermitError(f"listing filter not allowed: {unknown}")
        named = [t for k in ("series_ticker", "event_ticker", "tickers") if query.get(k) for t in str(query[k]).split(",")]
        if not named:
            raise PermitError("a listing must name a series, an event or tickers")
        for t in named:
            guards.assert_ticker_allowed(t)
        for k in ("min_close_ts", "max_close_ts"):
            if query.get(k) is not None:
                guards.assert_ts_allowed(int(query[k]) * 1000, f"listing filter {k}")
        fivepm.refuse_request(query)                     # the 5 pm policy: no protected event named, none within the bounds
        if any(guards.is_crypto_ticker(t) for t in named):
            permissions.shown(control_ledger)                # raises NotReleased unless the caller shows its pass
        try:
            status, data = self._call("GET", API_PREFIX + "/markets", query)
        except (OSError, http.client.HTTPException) as e:
            raise ExchangeError(f"read failed: {type(e).__name__}") from e
        if status == 429:
            raise RateLimited("rate limited on read")
        if status != 200:
            raise ExchangeError(f"read /markets returned HTTP {status}")
        return data.decode("utf-8")

    def candles_text(self, tickers, start_ts: int, end_ts: int, *, control_ledger=None) -> str:
        """`GET /markets/candlesticks`: the published one-minute candles of up to 100 named markets that END from
        `start_ts` to `end_ts` (seconds), exactly as the exchange sent them. A read; no permit is involved. Refused
        before anything is sent: no ticker, more than 100 of them, or more than 10,000 candle periods in all (the
        documented limits, read 2026-12-21: a larger request "is rejected ... the response is never truncated"); a
        ticker dated inside the protected window; a range any minute of which touches the protected window; and
        anything crypto-related unless the caller shows WITH THIS CALL the pass it was given (`permissions.shown`).
        NEVER SENT TO THE HOST by this engine: the request is a reading of the exchange's documentation."""
        tickers = [str(t) for t in tickers]
        start_ts, end_ts = int(start_ts), int(end_ts)
        if not tickers or len(tickers) > 100 or len(set(tickers)) != len(tickers):
            raise PermitError("candles: between 1 and 100 different market tickers must be named")
        if end_ts < start_ts or ((end_ts - start_ts) // 60 + 1) * len(tickers) > 10_000:
            raise PermitError("candles: the range is empty or asks for more than 10,000 candle periods")
        for t in tickers:
            guards.assert_ticker_allowed(t)
        fivepm.refuse_tickers(tickers)                   # the 5 pm policy: never a later candle request for a protected strike
        if (start_ts - 60) * 1000 < guards.PROTECTED_END_MS and end_ts * 1000 >= guards.PROTECTED_START_MS:
            raise guards.IsolationError("candles: the range touches the protected December 2026 window; nothing is asked")
        if any(guards.is_crypto_ticker(t) for t in tickers):
            permissions.shown(control_ledger)                # raises NotReleased unless the caller shows its pass
        try:
            status, data = self._call("GET", API_PREFIX + "/markets/candlesticks",
                                      {"market_tickers": ",".join(tickers), "start_ts": start_ts, "end_ts": end_ts, "period_interval": 1})
        except (OSError, http.client.HTTPException) as e:
            raise ExchangeError(f"read failed: {type(e).__name__}") from e
        if status == 429:
            raise RateLimited("rate limited on read")
        if status != 200:
            raise ExchangeError(f"read /markets/candlesticks returned HTTP {status}")
        return data.decode("utf-8")

    # ---- the single write ------------------------------------------------------
    def create_order(self, req: OrderRequest, handoff=None) -> OrderAck:
        """`handoff`: the order's last check, run by the transport after it has connected and before it writes (see
        `https_transport`). Without one (Stage B), the order is written as before."""
        if self.reads is not None:
            raise PermitError("this client only reads: it has no order")
        if self.key_role != keyscope.EXECUTION:
            raise PermitError("this client holds the data key, which never writes")
        if self._permit is None:
            raise PermitError("no write permit bound to this client")
        self._permit.check(self.env, self.account, req.ticker, count_use=False)
        if self._write_gate is None:
            raise PermitError("write gate closed: no Stage A read-only verification has been presented")
        body = order_body(req, self.subaccount)
        validate_order_body(body)
        try:
            status, data = (self._call("POST", ORDERS_PATH, body=body, handoff=handoff) if handoff is not None
                            else self._call("POST", ORDERS_PATH, body=body))
        except (PermitError, NotSent):
            raise
        except OfflineError as e:
            raise Rejected(str(e)) from e                  # nothing left this machine
        except (OSError, socket.timeout, http.client.HTTPException) as e:
            self._answered(req, None, b"", type(e).__name__)
            raise AmbiguousSubmit(f"transport failure during submit: {type(e).__name__}") from e
        # The answer as it came goes to the owner's record first (`keep_order_answers`, a few milliseconds); then it is
        # judged, by its status alone. What the exchange said (its code and message, made plain and bounded:
        # `order_answers.words`, which never raises) is shown beside the status; which answers count as a refusal, a rate
        # limit or unknown does not depend on it. A command stopped between the two leaves the order SENT, unresolved
        # and never sent again, and what the exchange answered in the file.
        self._answered(req, status, data)
        ids = getattr(self, "_answers_remove", (self._key_id,))      # never shown, should an answer repeat one
        if status == 429:
            raise RateLimited("429 rate limited" + order_answers.words(status, data, ids)[len(f"HTTP {status}"):])
        if status in REFUSED_STATUSES:
            raise Rejected(order_answers.words(status, data, ids))
        if status not in (200, 201):                      # 408, 409, any 5xx, and any status the documentation does not name: unknown
            code = _error_code(data) if status == 409 else ""
            shown = code or order_answers.said(data, ids)["code"]
            raise AmbiguousSubmit(f"HTTP {status} on submit" + (f" ({shown})" if shown else ""), refused=code if code in REFUSALS else "")
        try:
            o = json.loads(data, parse_float=Decimal)
            oid = o["order_id"]
        except Exception as e:  # noqa: BLE001
            raise AmbiguousSubmit("unparseable submit response") from e
        # A 201 only proves acceptance (an unmatched IOC also returns 201 with remaining_count 0.00).
        # fill_count in this response is informational; fills are established by reconciliation.
        return OrderAck(oid, o.get("ts_ms"), o)

    # ---- reads -----------------------------------------------------------------
    @staticmethod
    def _order(o) -> OrderState:
        """One order record. A record without its id, market, status or counts, or with a count that is no number, is
        not read as anything: `ExchangeError`."""
        try:
            count, filled = dec(str(o["initial_count_fp"])), dec(str(o["fill_count_fp"]))
            fees = [dec(str(o[k])) for k in ("taker_fees_dollars", "maker_fees_dollars") if o.get(k) is not None]
            oid, ticker, status, cid, uid = o["order_id"], o["ticker"], o["status"], o.get("client_order_id") or "", o.get("user_id") or None
            if not all(isinstance(v, str) and v for v in (oid, ticker, status)) or not isinstance(cid, str) or not isinstance(uid, (str, type(None))):
                raise ValueError("a field of it is not text")
            if count < ZERO or filled < ZERO:
                raise ValueError("a count of it is negative")
        except (KeyError, TypeError, AttributeError, ValueError, ArithmeticError) as e:
            raise ExchangeError(f"an order record of the exchange cannot be read ({type(e).__name__})") from None
        return OrderState(oid, cid, ticker, status, count, filled, uid, sum(fees, Decimal(0)) if fees else None)

    def account_identity(self) -> str | None:
        """Exchange-confirmed user id. Only order objects carry one, so this is None until the account has an order, and
        for a first order that shows none (then nothing is pinned, and nothing is claimed). Account-wide (no subaccount:
        the documentation's "all subaccounts"), so that an order made on the website counts."""
        rows, _more = self._page("/portfolio/orders", {"limit": 1}, "orders")     # strictly: a 404 is not "no orders yet"
        if not rows:
            return None
        if not isinstance(rows[0], dict) or not isinstance(rows[0].get("user_id"), (str, type(None))):
            raise ExchangeError("read /portfolio/orders: its first order cannot be read")
        return rows[0].get("user_id") or None

    def get_order(self, order_id: str) -> OrderState | None:
        """One order by its id. None only on the exchange's 404 (no such order; or a read that is behind the order, which
        is why None never proves that there is none). An answer of any other kind that holds no order is an error."""
        d = self._object(f"/portfolio/orders/{urllib.parse.quote(order_id, safe='')}", not_found=_NOT_FOUND)
        if d is _NOT_FOUND:
            return None
        if not isinstance(d.get("order"), dict):
            raise ExchangeError("read /portfolio/orders/<id>: the answer holds no order")
        self._hand_over("/portfolio/orders/<id>", None, [d["order"]])
        return self._order(d["order"])

    def ping_market(self, ticker: str) -> bool:
        """One cheap authenticated GET, for latency measurement."""
        return bool(self._get(f"/markets/{urllib.parse.quote(ticker, safe='')}").get("market"))

    def get_limits(self) -> dict:
        d = self._get("/account/limits")
        return {k: d.get(k) for k in ("usage_tier", "read", "write")}

    def list_api_keys(self) -> dict:
        """`GET /api_keys`: the account's keys and the scopes the exchange reports for each (`keyscope.verify`). A read.
        Unlike other reads, a 404 is not an empty answer here: the list must exist for any key to be trusted."""
        try:
            status, data = self._call("GET", API_PREFIX + "/api_keys")
        except (OSError, http.client.HTTPException) as e:
            raise ExchangeError(f"read failed: {type(e).__name__}") from e
        if status == 429:
            raise RateLimited("rate limited on read")
        if status != 200:
            raise ExchangeError(f"read /api_keys returned HTTP {status}")
        return json.loads(data)

    def _orders(self, ticker: str, status: str | None = None, account_wide: bool = False) -> list[OrderState]:
        """The account's orders of one market, read strictly and to the end of the list (`_every`): HTTP 200 with the
        documented list and its cursor, every page. A 404, a page without its list or cursor, a cursor that repeats,
        more than 50 pages, a record that cannot be read or one of another market is an error, never "no orders": what
        the account has resting must be KNOWN before an order (`prodcheck._terms`, `Engine._account_drift`)."""
        rows = self._every("/portfolio/orders", {"ticker": ticker, "status": status, "subaccount": None if account_wide else self.subaccount},
                           "orders", pages=50)
        out = [self._order(o) for o in rows]
        if any(o.ticker != ticker for o in out):
            raise ExchangeError("read /portfolio/orders: the list asked for one market holds an order of another")
        return out

    def find_order_by_client_id(self, ticker: str, client_order_id: str) -> OrderState | None:
        return next((o for o in self._orders(ticker) if o.client_order_id == client_order_id), None)

    def resting_orders(self, ticker: str, account_wide: bool = False) -> list[OrderState]:
        """This subaccount's resting orders; `account_wide`: every subaccount's (the query then names none)."""
        return self._orders(ticker, "resting", account_wide)

    def get_fills(self, *, ticker=None, order_id=None, cursor=None):
        """One page of the account's fills and the cursor to the next (None at the end), strictly (`_page`): a 404 or a
        page without its list or cursor is an error, never "no fills", and so is a record that cannot be read."""
        rows, more = self._page("/portfolio/fills", {"ticker": ticker, "order_id": order_id, "cursor": cursor, "limit": 200,
                                                     "subaccount": self.subaccount}, "fills")
        out = []
        for f in rows:
            try:
                side = _first(f, "outcome_side", "side")
                if side not in ("yes", "no"):
                    raise ValueError("its side is neither yes nor no")
                price = dec(str(f[f"{side}_price_dollars"]))
                fee = _first(f, "fee_cost")
                if fee is None:
                    raise ExchangeError("fill record without fee_cost; cannot reconcile fees")
                fid, oid, mkt = f["fill_id"], f["order_id"], f["ticker"]
                if not all(isinstance(v, str) and v for v in (oid, mkt)) or isinstance(fid, bool) or not isinstance(fid, (str, int)) or fid == "":
                    raise ValueError("a field of it is not text")
                fill = Fill(str(fid), oid, mkt, side, dec(str(f["count_fp"])), price, dec(str(fee)), _ts(_first(f, "created_time", "ts")), f)
            except ExchangeError:
                raise
            except (KeyError, TypeError, AttributeError, ValueError, ArithmeticError) as e:
                raise ExchangeError(f"a fill record of the exchange cannot be read ({type(e).__name__})") from None
            out.append(fill)
        return out, more or None

    # ---- the documented records, read whole (`kt prodcheck recover`: the data key only) ---------------------------
    def _page(self, path: str, query: dict, key: str) -> tuple[list, str]:
        """One page of a list, strictly: HTTP 200 with the list and its cursor. The cursor is a required field of every
        page of orders and of fills, live and archived; on positions and settlements the documentation leaves it
        optional, and a page without it is the last (`CURSOR_OPTIONAL`). Here a 404 is not an empty answer, and neither
        is anything else that is not that page. The error names the fields the answer did hold (names only), so that a
        page of another shape can be told from one that failed.

        A cursor that is there and null is the end, on every list: "An empty value of this field indicates there is no
        next page". The schema calls it text, so a null is not expected; but it says the same as "", nothing that
        matters here could hide behind it (one page holds up to 200 rows of one market, and a single resting order
        refuses already), and to refuse it could leave the records of an order that was sent unread."""
        d = self._object(path, query)
        if isinstance(d.get(key), list):
            self._hand_over(path, query, d[key])
        cursor = d.get("cursor")
        if (not isinstance(d.get(key), list) or not isinstance(cursor, (str, type(None)))
                or ("cursor" not in d and path not in CURSOR_OPTIONAL)):
            raise ExchangeError(f"read {path}: the page holds no {key} list or no cursor (it holds: {_field_names(d)})")
        return d[key], cursor or ""

    def _every(self, path: str, query: dict, key: str, *, pages: int = 100) -> list[dict]:
        """Every page, to the empty cursor ("Continue until the cursor is an empty string"). A cursor seen before, or
        more than `pages` pages, is an error and never taken as the end."""
        out, cursor, seen = [], "", set()
        for _ in range(pages):
            rows, cursor = self._page(path, dict(query, cursor=cursor or None, limit=200), key)
            out += rows
            if cursor == "":
                return out
            if cursor in seen:
                raise ExchangeError(f"read {path}: the cursor repeated")
            seen.add(cursor)
        raise ExchangeError(f"read {path}: more than {pages} pages")

    def historical_cutoff(self) -> dict:
        """`GET /historical/cutoff`: where the archive begins for each kind of record, its four documented times as the
        exchange states them (None for one it leaves out). Reported, never relied on: both tiers are always read."""
        try:
            status, data = self._call("GET", API_PREFIX + "/historical/cutoff")
        except (OSError, http.client.HTTPException) as e:
            raise ExchangeError(f"read failed: {type(e).__name__}") from e
        if status == 429:
            raise RateLimited("rate limited on read")
        if status != 200:
            raise ExchangeError(f"read /historical/cutoff returned HTTP {status}")
        d = json.loads(data, parse_float=Decimal)
        if not isinstance(d, dict):
            raise ExchangeError("read /historical/cutoff: not an object")
        return {k: d.get(k) for k in CUTOFFS}

    def order_records(self, ticker: str, *, historical: bool = False, pages: int = 100) -> list[dict]:
        """Every order of `ticker` in this subaccount, raw: the live list, or the archive's (orders canceled or executed
        before the cutoff are only there). More than `pages` pages is an error, never a partial list."""
        return self._every("/historical/orders" if historical else "/portfolio/orders",
                           {"ticker": ticker, "subaccount": self.subaccount}, "orders", pages=pages)

    def fill_records(self, *, ticker: str, order_id: str | None = None, historical: bool = False, pages: int = 100) -> list[dict]:
        """Fills of `ticker` in this subaccount, raw. The live list filters by order; the archive's cannot."""
        q = {"ticker": ticker, "subaccount": self.subaccount}
        if not historical:
            q["order_id"] = order_id
        return self._every("/historical/fills" if historical else "/portfolio/fills", q, "fills", pages=pages)

    def position_rows(self, ticker: str, *, settled: bool = False, historical: bool = False) -> list[dict]:
        """This subaccount's position record of one market, raw: the open one, with `settled` the settled one while it is
        still live (`settlement_status=settled`: "not yet archived"), or with `historical` the archive's. The list holds
        none or one of a market; anything else is for the caller to judge. A 404 is an error, never "none"."""
        q = {"ticker": ticker, "subaccount": self.subaccount}
        if settled and not historical:
            q["settlement_status"] = "settled"
        rows = self._every("/historical/positions" if historical else "/portfolio/positions", q, "market_positions", pages=5)
        if any(not isinstance(p, dict) or not isinstance(p.get("ticker"), str) for p in rows):
            raise ExchangeError(f"read {'/historical' if historical else '/portfolio'}/positions: a row of the list cannot be read")
        return [p for p in rows if p["ticker"] == ticker]

    def market_record(self, ticker: str) -> dict | None:
        """One market's own record, raw, from the live markets or, where those answer 404, from the archive's. None only
        where both answer 404. For its result after it settled: nothing that trades reads a market this way."""
        fivepm.refuse_tickers([ticker])
        name = urllib.parse.quote(ticker, safe="")
        for path in (f"/markets/{name}", f"/historical/markets/{name}"):
            d = self._object(path, not_found=_NOT_FOUND)
            if d is _NOT_FOUND:
                continue
            if not isinstance(d.get("market"), dict) or d["market"].get("ticker") != ticker:
                raise ExchangeError(f"read {path}: the answer holds no record of this market")
            self._hand_over(path.rsplit("/", 1)[0] + "/<ticker>", None, [d["market"]])
            return d["market"]
        return None

    def get_market(self, ticker: str) -> MarketInfo:
        fivepm.refuse_tickers([ticker])                  # the 5 pm policy: a protected event's market is never read
        m = self._get(f"/markets/{urllib.parse.quote(ticker, safe='')}").get("market")
        if not m:
            raise ExchangeError(f"market {ticker} not found")
        ev = self._get(f"/events/{urllib.parse.quote(m['event_ticker'], safe='')}").get("event") or {}
        series = ev.get("series_ticker", "")
        # Category lives on the series (the event-level field is deprecated).
        ser = (self._get(f"/series/{urllib.parse.quote(series, safe='')}").get("series") or {}) if series else {}
        ranges = m.get("price_ranges")
        if not ranges:
            raise ExchangeError("market has no price_ranges; tick grid unknown")
        ticks = TickTable.from_rows([{"start": str(r["start"]), "end": str(r["end"]), "step": str(r["step"])} for r in ranges])
        category = " / ".join([str(ser.get("category", ""))] + [str(c) for c in ser.get("categories") or []]).strip(" /")
        title = " ".join(str(x) for x in (ev.get("title", ""), ev.get("sub_title", ""), ser.get("title", ""),
                                          m.get("title", ""), m.get("rules_primary", "")) if x)
        # The fee terms (docs/KALSHI_API_NOTES.md, "Fee fields and scheduled fee changes"): the series' type and
        # multiplier (Get Series), its event's override when one is shown (Get Event: "takes precedence over the
        # series-level fee for this event's markets"), and the market's fee waiver, its only fee field (Get Market
        # carries no fee type or multiplier, and none is read from it). Each as shown; `fees` judges them.
        ft_o, fm_o, waiver = ev.get("fee_type_override"), ev.get("fee_multiplier_override"), m.get("fee_waiver_expiration_time")
        shard, shard_note = _shard(m, ev, ser)
        return MarketInfo(m["ticker"], m.get("status", ""), category, series, title, ticks, _ts(m.get("close_time")),
                          m.get("result") or None, str(ser.get("fee_type", "")), str(ser.get("fee_multiplier", "")),
                          event=str(m.get("event_ticker") or ""), fee_type_override=None if ft_o is None else str(ft_o),
                          fee_multiplier_override=None if fm_o is None else str(fm_o),
                          fee_waiver_expiration=None if waiver is None else str(waiver),
                          exchange_index=shard, shard_note=shard_note)

    def fee_changes(self, series_ticker: str, event_ticker: str, *, pages: int = 20) -> dict:
        """The fee changes scheduled for one market's series and its event, raw (`fees.scheduled_changes` judges
        them): `GET /series/fee_changes` for the series, with `show_historical` at its default (false: only changes
        not yet in effect), and `GET /events/fee_changes` for the event, every page. The BTC pilot reads them at its
        preview and its arm, never at a decision. Strictly: HTTP 200 with the documented list, and nothing else is
        an answer (a 404 is never "no change")."""
        if not series_ticker or not event_ticker:
            raise ExchangeError("the market's series or event is not known, so its scheduled fee changes cannot be read")
        try:
            status, data = self._call("GET", API_PREFIX + "/series/fee_changes", {"series_ticker": series_ticker})
        except (OSError, http.client.HTTPException) as e:
            raise ExchangeError(f"read failed: {type(e).__name__}") from e
        if status == 429:
            raise RateLimited("rate limited on read")
        if status != 200:
            raise ExchangeError(f"read /series/fee_changes returned HTTP {status}")
        try:
            d = json.loads(data, parse_float=Decimal)
        except ValueError:
            raise ExchangeError("read /series/fee_changes: the answer is not JSON") from None
        rows = d.get("series_fee_change_arr") if isinstance(d, dict) else None
        if not isinstance(rows, list):
            raise ExchangeError("read /series/fee_changes: the answer has no series_fee_change_arr list")
        return {"series": rows, "event": self._every("/events/fee_changes", {"event_ticker": event_ticker}, "event_fee_changes", pages=pages)}

    def get_position(self, ticker: str) -> Decimal:
        """This subaccount's position in one market: zero ONLY where the exchange's list, read strictly and to its end
        (`_every`), holds no row of it. A 404, a page without its list, a cursor that repeats, too many pages, a row
        that cannot be read, two rows of the market or one without its count is an error: none of them says that
        nothing is held (the pilot's recovery reads the list by the same rule, `pilot_recovery.read`). The documentation
        leaves this list's cursor optional, so a page without one is its last (`CURSOR_OPTIONAL`)."""
        mine = self.position_rows(ticker)
        if not mine:
            return ZERO
        try:
            if len(mine) > 1 or mine[0].get("position_fp") is None:
                raise ValueError("not one row with its count")
            return dec(str(mine[0]["position_fp"]))
        except (TypeError, ValueError, ArithmeticError):
            raise ExchangeError("read /portfolio/positions: the position in this market does not read as one row with its count") from None

    def exchange_status(self) -> dict:
        """`GET /exchange/status`, whether the exchange itself takes orders, strictly: HTTP 200 and an object. "Read the
        flags only from a 200 response": whatever comes with another status is an error, and never a pause. What the
        flags say of one market's shard is for `shards.takes_orders` to judge."""
        return self._object("/exchange/status")

    def get_balance(self, exchange_index: int | None = None) -> Decimal:
        """The balance, strictly: HTTP 200 with `balance_dollars`, a number. Nothing else is an answer. Without
        `exchange_index` it is every shard together (Get Balance: "It includes all exchange indexes when `exchange_index`
        is omitted").

        With it, what this account surely has on that exchange shard alone, which is what pays an order sent through the
        API in a market of that shard: the SMALLER of the answer's two statements, the balance asked for that shard and
        that shard's row in the answer's list of every shard (`_on_shard`). Were the parameter ever passed over, the
        balance would be every shard's money together, and could not be told from one shard's; the list does not depend
        on the parameter, so the two together can. An answer without that list is not one this can be read from."""
        query = {"subaccount": self.subaccount}
        if exchange_index is not None:
            if not isinstance(exchange_index, int) or isinstance(exchange_index, bool) or exchange_index < 0:
                raise ExchangeError("the exchange shard asked for is not a whole number")
            query["exchange_index"] = exchange_index
        d = self._object("/portfolio/balance", query)
        try:
            if d.get("balance_dollars") is None:
                raise ValueError("no balance_dollars")
            asked = dec(str(d["balance_dollars"]))
        except (TypeError, ValueError, ArithmeticError):
            raise read_error(200, "read /portfolio/balance: the answer holds no balance that can be read") from None
        return asked if exchange_index is None else min(asked, self._on_shard(d, exchange_index))

    @staticmethod
    def _on_shard(d: dict, exchange_index: int) -> Decimal:
        """One shard's row in a balance answer's own list (`balance_breakdown`: "Balance for every exchange index, summed
        across all subaccounts, including zero balances. Unaffected by the `subaccount` and `exchange_index` parameters.
        Omitted when access is restricted to a subaccount", which the data key's is not). One readable row per shard,
        and a row for this one; anything else is an error that names what was missing and never an amount. A row's
        balance is documented as a dollar string (`FixedPointDollars`, as `balance_dollars`), while the field of the same
        name at the top of the answer is a number of cents: a row that holds a number says no unit, and is not read."""
        rows, by = d.get("balance_breakdown"), {}
        try:
            if not isinstance(rows, list):
                raise ValueError("there is no such list")
            for r in rows:
                i = r["exchange_index"]
                if type(i) is not int or i in by:
                    raise ValueError("a shard of it is no whole number, or is listed twice")
                if r["balance"] is not None and not isinstance(r["balance"], str):
                    raise ValueError("a balance of it is not the dollar string that is documented, so its unit is not known")
                by[i] = dec(str(r["balance"]))
            if exchange_index not in by:
                raise ValueError(f"it has no row for shard {exchange_index}")
            return by[exchange_index]
        except (KeyError, TypeError, AttributeError, ValueError, ArithmeticError) as e:
            why = str(e) if type(e) is ValueError else "a row of it cannot be read"
            raise ExchangeError("read /portfolio/balance: the answer's list of every exchange shard's balance (balance_breakdown) does not "
                                f"confirm what shard {exchange_index} holds: {why}") from None

    def get_settlement(self, ticker: str) -> dict | None:
        """This subaccount's settlement of one market, or None where the exchange's list, read strictly and to its end,
        holds none (not settled yet, or nothing was held). A 404 or a page without its list is an error, as are a row
        that cannot be read (it could be this market's), two settlements of the market and one whose payout cannot be
        read."""
        rows = self._every("/portfolio/settlements", {"ticker": ticker, "subaccount": self.subaccount}, "settlements", pages=5)
        if any(not isinstance(s, dict) or not isinstance(s.get("ticker"), str) for s in rows):
            raise ExchangeError("read /portfolio/settlements: a row of the list cannot be read")
        mine = [s for s in rows if s["ticker"] == ticker]
        if not mine:
            return None
        try:
            if len(mine) > 1 or mine[0].get("revenue_dollars") is None:
                raise ValueError("not one settlement with its payout")
            return dict(ticker=ticker, result=mine[0].get("market_result"), payout=dec(str(mine[0]["revenue_dollars"])),
                        ts=_ts(mine[0].get("settled_time")), raw=mine[0])
        except (TypeError, ValueError, ArithmeticError):
            raise ExchangeError("read /portfolio/settlements: the settlement of this market does not read as one row with its payout") from None


def _connection_stats(client) -> dict | None:
    """A client's pool (`https_pool`): its counts and the setup time of each new connection it opened (MEASURED in the
    process, on CLOCK_MONOTONIC). None when its transport is not a pool."""
    t = getattr(client, "_transport", None)
    counts = getattr(t, "counts", None)
    if not isinstance(counts, dict):
        return None
    stats = list(getattr(t, "stats", []))
    new = [r["connect_ms"] for r in stats if not r.get("reused")]
    orders = [{k: r.get(k) for k in ("reused", "connect_ms", "sign_ms", "last_check_ms", "checked_to_write_ms", "request_ms", "status")}
              for r in stats if r.get("method") == "POST"]
    by_host = getattr(t, "counts_by_host", None)            # `https_pool.HostPools`: the read host's pool and the trading host's, apart
    return dict(role=getattr(client, "key_role", None), counts=dict(counts), new_connection_setup_ms=new[-50:],
                request_ms_worst=max((r["request_ms"] for r in stats), default=None), requests_logged=len(stats), orders=orders[-50:],
                **({"counts_by_host": by_host} if isinstance(by_host, dict) else {}))


class TwoKeyClient:
    """The execution binding: two clients, one per key, each signing only what is its own (docs/EXECUTION_KEY.md,
    the request table).

      execution key  `GET /portfolio/balance` of its subaccount (`execution_read`: proof that this server holds the
                     listed key and that the exchange accepts it) and `POST /portfolio/events/orders` (the one order).
                     Nothing else: it never lists keys, never reads account limits, orders or fills.
      data key       every other read: the key list (both keys' scopes and locks), the market, the position and resting
                     orders before the order, and the order, its fills and the settlement after it. It is account-wide,
                     so it also sees orders made on the website, which a key locked to a subaccount may not.

    Its account (the ledger binding) is the execution key's: a new execution key or another subaccount is another
    binding, as before."""

    key_role = keyscope.EXECUTION

    def __init__(self, data: KalshiClient, execution: KalshiClient):
        if data.key_role != keyscope.DATA or execution.key_role != keyscope.EXECUTION:
            raise PermitError("a two-key client needs the data key and the execution key, one each")
        if data.env != execution.env or data.subaccount != execution.subaccount:
            raise PermitError("the two keys must serve the same environment and subaccount")
        if data.key_id == execution.key_id:
            raise PermitError("the execution key and the data key are the same key; they must be two different keys")
        self.data, self.execution = data, execution
        self.env, self.account, self.subaccount = execution.env, execution.account, execution.subaccount
        self.data_key_id = data.key_id

    def connection_stats(self) -> dict:
        """Each key's pool, apart: their connections are never shared (`https_pool`)."""
        return {"data": _connection_stats(self.data), "execution": _connection_stats(self.execution)}

    @property
    def key_id(self) -> str:
        return self.execution.key_id

    @property
    def _permit(self):
        return self.execution._permit

    @property
    def requests_made(self) -> int:
        return self.data.requests_made + self.execution.requests_made

    # ---- the execution key ---------------------------------------------------------------------------------------
    def bind_permit(self, permit: WritePermit):
        self.execution.bind_permit(permit)

    def open_write_gate(self, stage_a: dict | None, now_ms: int | None = None):
        self.execution.open_write_gate(stage_a, now_ms)

    def keep_order_answers(self, keep) -> None:
        """The execution key's client sends the orders, so it is the one that hands their answers over; both keys' ids
        are cut out of what is kept."""
        hook = getattr(self.execution, "keep_order_answers", None)
        if hook is not None:                              # a stand-in without the hook keeps nothing, and sends as ever
            hook(keep, also_remove=(getattr(self.data, "_key_id", ""),))

    def keep_rows(self, keep) -> None:
        """The data key's client makes every list read, so it is the one that hands the rows over."""
        hook = getattr(self.data, "keep_rows", None)
        if hook is not None:                              # a stand-in without the hook keeps nothing, and reads as ever
            hook(keep)

    def create_order(self, req: OrderRequest, handoff=None) -> OrderAck:
        return self.execution.create_order(req, handoff=handoff) if handoff is not None else self.execution.create_order(req)

    def since_balance_read_s(self) -> float | None:
        """Seconds since either key last asked the balance, on the clients' clock, or None if neither has. Kalshi's
        balance has its own limit, one request a second at the Basic tier with no burst, and whether it counts per key
        or per account is not documented: the pilot treats it as the account's, shared by both keys
        (`request_budget.BALANCE_SHARED_ACROSS_KEYS`)."""
        seen = [t for t in (self.data.balance_read_at, self.execution.balance_read_at) if t is not None]
        mine = None if not seen else self.execution._clock() - max(seen)
        shared = {id(sp): sp for sp in (getattr(c, "balance_spacing", None) for c in (self.data, self.execution)) if sp is not None}
        theirs = [g for g in (sp.since_s() for sp in shared.values()) if g is not None]
        gaps = [g for g in ([mine] if mine is not None else []) + theirs]
        return None if not gaps else min(gaps)

    def share_balance_limit(self, spacing: BalanceSpacing) -> None:
        """Both keys' balance requests are counted in the machine's one file (`BalanceSpacing`)."""
        self.data.balance_spacing = self.execution.balance_spacing = spacing

    @property
    def balance_spacing_ms(self) -> float:
        """The spacing the shared file keeps, for a caller that asks first whether a balance request could be made."""
        sp = getattr(self.execution, "balance_spacing", None)
        return 0.0 if sp is None else sp.spacing_ns / 1e6

    def execution_read(self) -> Decimal:
        return self.execution.get_balance()

    # ---- the data key --------------------------------------------------------------------------------------------
    def list_api_keys(self) -> dict:
        return self.data.list_api_keys()

    def account_identity(self) -> str | None:
        return self.data.account_identity()

    def get_limits(self) -> dict:
        return self.data.get_limits()

    def exchange_status(self) -> dict:
        return self.data.exchange_status()

    def get_balance(self, exchange_index: int | None = None) -> Decimal:
        return self.data.get_balance(exchange_index)

    def ping_market(self, ticker: str) -> bool:
        return self.data.ping_market(ticker)

    def get_market(self, ticker: str) -> MarketInfo:
        return self.data.get_market(ticker)

    def fee_changes(self, series_ticker: str, event_ticker: str) -> dict:
        return self.data.fee_changes(series_ticker, event_ticker)

    def get_order(self, order_id: str) -> OrderState | None:
        return self.data.get_order(order_id)

    def historical_cutoff(self) -> dict:
        return self.data.historical_cutoff()

    def order_records(self, ticker: str, *, historical: bool = False, pages: int = 100) -> list[dict]:
        return self.data.order_records(ticker, historical=historical, pages=pages)

    def fill_records(self, *, ticker: str, order_id: str | None = None, historical: bool = False, pages: int = 100) -> list[dict]:
        return self.data.fill_records(ticker=ticker, order_id=order_id, historical=historical, pages=pages)

    def find_order_by_client_id(self, ticker: str, client_order_id: str) -> OrderState | None:
        return self.data.find_order_by_client_id(ticker, client_order_id)

    def resting_orders(self, ticker: str) -> list[OrderState]:
        """This subaccount's resting orders AND every subaccount's: whether an order made on the website carries
        subaccount 0 is not documented, and any resting order of the account on this market must be seen."""
        mine = self.data.resting_orders(ticker)
        seen = {o.order_id for o in mine}
        return mine + [o for o in self.data.resting_orders(ticker, account_wide=True) if o.order_id not in seen]

    def get_fills(self, **kw):
        return self.data.get_fills(**kw)

    def get_position(self, ticker: str) -> Decimal:
        return self.data.get_position(ticker)

    def get_settlement(self, ticker: str) -> dict | None:
        return self.data.get_settlement(ticker)


def _shard(market, event, series) -> tuple[int | None, str]:
    """The exchange shard a market trades on, and what each object showed of it.

    Kalshi puts `exchange_index` on the market, its event and its series. The market's own value is the authority ("The
    `exchange_index` field is the authoritative source of truth"). Its event's must agree where both show one, and stands
    in where the market shows none ("All child markets of an event will live on the same exchange shard"). The series'
    value decides nothing: it is where NEW events of the series are created ("identifying the target exchange instance
    for new events"), which an older event need not share; it is kept in the note alone. None where neither the market
    nor its event shows a whole number, or where the two differ: nothing is guessed, and what needs the shard refuses
    (Stage B, before anything is stored)."""
    def whole(o):
        v = o.get("exchange_index") if isinstance(o, dict) else None
        return v if isinstance(v, int) and not isinstance(v, bool) and v >= 0 else None

    def shown(o):
        if not isinstance(o, dict) or "exchange_index" not in o:
            return "absent"
        v = whole(o)
        return str(v) if v is not None else "not a whole number"
    own, ev = whole(market), whole(event)
    note = f"market {shown(market)}, event {shown(event)}, series {shown(series)}"
    for o in (market, event):                 # shown, and not a whole number: not known, whatever the other one shows
        if isinstance(o, dict) and "exchange_index" in o and whole(o) is None:
            return None, note
    if own is not None and ev is not None and own != ev:
        return None, note
    first = own if own is not None else ev
    return first, note


def _one_of(path: str, reads: tuple[str, ...]) -> bool:
    """Is `path` one of `reads` (`REVIEW_READS`): equal to one, or one name in a folder written "<folder>/*"?"""
    for r in reads:
        if r.endswith("/*"):
            rest = path[len(r) - 1:] if path.startswith(r[:-1]) else ""
            if rest and "/" not in rest:
                return True
        elif path == r:
            return True
    return False


class ReviewClient:
    """What `kt prodcheck review` reads with, and all it can do: the two keys' clients, each restricted to the reads a
    Stage B preview makes (`REVIEW_READS`: GET only, those paths only; anything else is refused before it is signed,
    `KalshiClient.reads`), behind an object that has no write method at all: no order, no permit, no write gate. The
    data key signs every read but one; the execution key signs one request, its own balance read. Routing is the
    real `TwoKeyClient`'s."""

    key_role = keyscope.EXECUTION

    def __init__(self, data: KalshiClient, execution: KalshiClient):
        data.reads, execution.reads = REVIEW_READS[keyscope.DATA], REVIEW_READS[keyscope.EXECUTION]
        self._two = TwoKeyClient(data, execution)
        self.env, self.account, self.subaccount = self._two.env, self._two.account, self._two.subaccount
        self.data_key_id, self.data_account = data.key_id, data.account

    @property
    def key_id(self) -> str:
        return self._two.key_id

    def signed(self) -> dict:
        """How many requests each key signed (made, or perhaps made)."""
        return {keyscope.DATA: self._two.data.requests_made, keyscope.EXECUTION: self._two.execution.requests_made}

    def share_balance_limit(self, spacing: BalanceSpacing) -> None:
        self._two.share_balance_limit(spacing)

    def list_api_keys(self) -> dict:
        return self._two.list_api_keys()

    def execution_read(self) -> Decimal:
        return self._two.execution_read()

    def exchange_status(self) -> dict:
        return self._two.exchange_status()

    def get_balance(self, exchange_index: int | None = None) -> Decimal:
        return self._two.get_balance(exchange_index)

    def get_market(self, ticker: str) -> MarketInfo:
        return self._two.get_market(ticker)

    def get_position(self, ticker: str) -> Decimal:
        return self._two.get_position(ticker)

    def resting_orders(self, ticker: str) -> list[OrderState]:
        return self._two.resting_orders(ticker)


class RecoveryClient:
    """What `kt pilot recover` reads with, and all it can do: the DATA key's client, restricted to the account's own
    records of one market (`RECOVERY_READS`: GET only, those paths only; anything else is refused before it is signed,
    `KalshiClient.reads`), behind an object that has no write method at all: no order, no permit, no write gate. Every
    list is read strictly and to its end (`KalshiClient._every`): HTTP 200 with the documented list and its cursor. A
    404, a missing list or cursor, a cursor that repeats or too many pages is an error, never an empty answer."""

    key_role = keyscope.DATA

    def __init__(self, data: KalshiClient):
        if data.key_role != keyscope.DATA:
            raise PermitError(f"recovery reads with the data key only; this client holds the {data.key_role} key")
        if data._permit is not None or data._write_gate is not None:
            raise PermitError("recovery needs a client that was never given a permit or an open write gate")
        data.reads = RECOVERY_READS
        self._data = data
        self.env, self.account, self.subaccount = data.env, data.account, data.subaccount

    @property
    def key_id(self) -> str:
        return self._data.key_id

    @property
    def requests_made(self) -> int:
        return self._data.requests_made

    def list_api_keys(self) -> dict:
        return self._data.list_api_keys()

    def order_records(self, ticker: str, *, historical: bool = False) -> list[dict]:
        return self._data.order_records(ticker, historical=historical)

    def fill_records(self, *, ticker: str, historical: bool = False) -> list[dict]:
        """Every fill of the market, whatever its order: a fill of an order nobody expected must be seen."""
        return self._data.fill_records(ticker=ticker, historical=historical)

    def position_records(self, ticker: str) -> list[dict]:
        return self._data._every("/portfolio/positions", {"ticker": ticker, "subaccount": self.subaccount}, "market_positions", pages=5)

    def settlement_records(self, ticker: str) -> list[dict]:
        return self._data._every("/portfolio/settlements", {"ticker": ticker, "subaccount": self.subaccount}, "settlements", pages=5)


def _signs_nothing(message: bytes) -> str:
    raise PermitError("this command only reads: the execution key's private half was not loaded, and it signs nothing here")


def pooled_transport(env: str, role: str):
    """The BTC pilot's transport: bounded persistent connections, one pool per key AND host (`https_pool.HostPools`).
    The data key reads and never writes: it gets a pool for the read host alone, and a request of its for the trading
    host has nowhere to go. The execution key gets one for the read host (its own balance read) and one for the trading
    host (the order). In an offline test alone, `KT_TEST_VENUE` (host:port on this machine; `KT_TEST_VENUE_READ` for the
    read host when the test gives it a listener of its own) and `KT_TEST_VENUE_CA` (the test's own authority) point
    them at the local stand-in of the exchange; the certificate is still checked, for each host's own name."""
    from .https_pool import HostPools, PooledTransport
    if role not in keyscope.ROLES:
        raise PermitError(f"unknown key role {role!r}")
    stats: deque = deque(maxlen=5000)                    # one record of requests for the key, in the order they ended
    pools = {}
    for host, methods in [(READ_HOSTS[env], ("GET",))] + ([(HOSTS[env], ("POST",))] if role == keyscope.EXECUTION else []):
        to, ca = _test_venue(host)
        if to is None:
            pools[host] = PooledTransport(host, role=role, stats=stats, methods=methods)
        else:
            import ssl
            pools[host] = PooledTransport(host, role=role, stats=stats, methods=methods, connect_to=to,
                                          context=ssl.create_default_context(cafile=ca))
    return HostPools(pools, stats=stats)


def _test_venue(host: str | None = None):
    """The offline tests' local stand-in of the exchange, for `host`: (address, authority file), or (None, None). One
    listener may stand in for both hosts (it holds a certificate for both names and tells them apart by the name
    asked for); `KT_TEST_VENUE_READ` gives the read host a listener of its own."""
    v = os.environ.get("KT_TEST_VENUE")
    if not v:
        return None, None
    if not guards.offline():
        raise PermitError("KT_TEST_VENUE is for the offline tests' local stand-in of the exchange only")
    if host is not None and host in READ_HOSTS.values():
        v = os.environ.get("KT_TEST_VENUE_READ") or v
    addr, _, port = v.rpartition(":")
    ca = os.environ.get("KT_TEST_VENUE_CA")
    if not ca or not port.isdigit():
        raise PermitError("KT_TEST_VENUE is host:port, with KT_TEST_VENUE_CA naming the test's authority")
    return (addr, int(port)), ca


def connect(env: str, repo_root: str | None = None, subaccount: int = 0, role: str = keyscope.DATA, *, execution_signs: bool = True,
            pooled: bool = False, clock=None):
    """A client for `role`. "data": the data key alone. "execution": a `TwoKeyClient`, the execution key AND the data
    key (both must be installed: the data key is how the execution key's scopes, lock and account are proven).
    `execution_signs=False`: for commands that only read a ledger bound to the execution key's account (`kt
    resolve-unknown`, `kt rebind`): every read is the data key's anyway, so the execution key's private half is not
    even loaded; its id names the account. `pooled`: each key's client gets its own pool of persistent connections
    (the isolated sender of the BTC pilot); every other command keeps one new connection a request."""
    if role == keyscope.EXECUTION:
        missing, dc, ec = [], None, None             # say everything that is missing, the execution key first
        try:
            ec = Credentials.from_environment(env, repo_root, subaccount, role=keyscope.EXECUTION)
        except PermitError as e:
            missing.append(str(e))
        try:
            dc = Credentials.from_environment(env, repo_root, subaccount, role=keyscope.DATA)
        except PermitError as e:
            missing.append(f"the execution key works only beside the read-only data key, which proves its scopes, lock and "
                           f"account: {e}")
        if missing:
            raise PermitError("; and ".join(missing))
        tr = (lambda r: dict({"transport": pooled_transport(env, r)} if pooled else {}, **({"clock": clock} if clock else {})))
        data = KalshiClient(env, dc.account, dc.key_id, dc.signer(), subaccount=dc.subaccount, key_role=keyscope.DATA, **tr(keyscope.DATA))
        execution = KalshiClient(env, ec.account, ec.key_id, ec.signer() if execution_signs else _signs_nothing, subaccount=ec.subaccount,
                                 key_role=keyscope.EXECUTION, data_key_id=dc.key_id, **tr(keyscope.EXECUTION))
        return TwoKeyClient(data, execution)
    creds = Credentials.from_environment(env, repo_root, subaccount, role=role)
    extra = dict({"transport": pooled_transport(env, creds.role)} if pooled else {}, **({"clock": clock} if clock else {}))
    return KalshiClient(env, creds.account, creds.key_id, creds.signer(), subaccount=creds.subaccount, key_role=creds.role, **extra)


def connect_recovery(env: str, repo_root: str | None = None, subaccount: int = 0, *, clock=None) -> RecoveryClient:
    """`kt pilot recover`'s client: the data key alone, as `connect(role="data")` loads it, restricted to the account's
    own records (`RecoveryClient`). The execution key is not asked for, named or loaded."""
    return RecoveryClient(connect(env, repo_root, subaccount, role=keyscope.DATA, clock=clock))


def connect_review(env: str, repo_root: str | None = None, subaccount: int = 0) -> ReviewClient:
    """`kt prodcheck review`'s client: both keys, as `connect(role="execution")` loads them, each restricted to the
    reads a preview makes (`ReviewClient`). It has no order, permit or write gate, however it is called."""
    two = connect(env, repo_root, subaccount, role=keyscope.EXECUTION)
    return ReviewClient(two.data, two.execution)
