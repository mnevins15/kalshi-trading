"""Bounded persistent HTTPS connections for the BTC pilot's requests to Kalshi.

Owner, 23 December 2026: "Build bounded persistent HTTPS connection reuse for the relevant Kalshi paths, beginning
with sequential reads. Keep fresh request signatures, certificate checks, deadlines, role isolation and existing
proof checks. Use separate pools by role and origin, with no stale request credentials. No automatic order retry,
redirect replay or fallback submission. ... If an order transport can still open a connection after the final check,
fix that gap."

ONE POOL PER KEY AND HOST. A `PooledTransport` serves one key, so one role, and one host, pinned when it is made (a
request for another host is refused). The data key's connections and the execution key's are never the same
connections. A key that changes means a new process and new pools.

TWO HOSTS (Kalshi, 24 December 2026): every GET goes to the read host, the order to the trading host. A client
(`kalshi_client.KalshiClient`) is therefore given `HostPools`: one `PooledTransport` per host its key may use. The data
key has the read host's alone. The execution key has the read host's (its own balance read) and the trading host's
(the order). A request goes to the pool of the host it names and to no other: a read that fails on the read host is
never made on the trading host, and an order has no pool but the trading host's. A consequence, stated because it
costs time: the execution key's balance read no longer opens the connection its first order uses, so the first order
of a run (and any order after `post_reuse_idle_s` without one) opens a new connection to the trading host before its
last check. The check still comes after the connection is open, and an order that is late then is not sent.

NOTHING OF A CREDENTIAL IS KEPT. Kalshi signs each request (timestamp + method + path); a connection carries no
credential of its own. The pool keeps sockets, never headers: each request is signed when its connection is ready
(`signs_late`: the client hands over a function that signs, called after the wait for a connection and its opening),
so a slow connection never makes a stale signature.

CERTIFICATES. The system's trust store and the host's name, checked as `ssl.create_default_context()` checks them.
Another trust store or another address to connect to exist only for the tests' local stand-in of the exchange:
refused unless the process is offline (`KT_OFFLINE=1`), and then only towards the machine itself (127.0.0.1, ::1).

READS. A read takes an idle connection that is still open (it is looked at first: an end from the far side, or bytes
nobody asked for, retire it), or opens one. If a reused connection turns out to have been closed by the far side
before one byte of its answer came back, the read is made once more on a NEW connection, newly signed: a read
changes nothing, and nothing had answered it. That is the only repetition here.

ORDERS. Never repeated, never redirected, never sent another way. An order is written only through its last check
(`handoff`, `modes/handoff.py`), in this order: a connection (an idle one used within `post_reuse_idle_s`, else a new
one, opened now: a connection that cannot be opened is `NotSent`), the signature, the last check, then
`auto_open = 0`, so that nothing can open a connection after the check: a connection found closed then is `NotSent`
(nothing was written), and from the first byte on, anything that fails is ambiguous and is never resent. An answer of
any status is returned as it came: 3xx included (no redirect is followed), 429 included (the pilot halts on it).

LIMITS (provisional; Kalshi's own keep-alive limits are not documented, so these are on the safe side):
  max_connections      per pool: reads wait for a free one at most until their timeout; an order never waits (if
                       every connection is busy and the pool is full, the order is NotSent)
  max_idle_s           a connection idle longer is closed rather than reused
  post_reuse_idle_s    an order reuses only a connection used this recently (the far side closing an idle connection
                       just as an order is written is what makes an order ambiguous: kept short)
  max_age_s            a connection older is closed after its request
  max_requests         a connection that has carried this many requests is closed
Every request leaves a record in `stats` (waited, opened or reused, connect time, request time): local measurements
of this machine, not the exchange's round trip.
"""
from __future__ import annotations

import http.client
import ipaddress
import socket
import ssl
import threading
import time
from collections import deque

from . import guards
from .engine import PermitError
from .exchange import NotSent, OfflineError, hand_over

MAX_CONNECTIONS = 2
MAX_IDLE_S = 30.0
POST_REUSE_IDLE_S = 5.0
MAX_AGE_S = 300.0
MAX_REQUESTS = 100
LOOPBACK = ("127.0.0.1", "::1")

# A reused connection that fails in one of these ways while its request is written, or before the first byte of the
# answer, was closed by the far side before it answered: the request was not answered.
_NOT_ANSWERED = (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, http.client.RemoteDisconnected)


def _is_loopback(address: str) -> bool:
    try:
        return ipaddress.ip_address(address).is_loopback
    except ValueError:
        return False


class _Conn:
    """One connection and what the pool knows of it."""

    __slots__ = ("http", "opened", "last_used", "requests", "serial")

    def __init__(self, http_conn, now: float, serial: int):
        self.http, self.opened, self.last_used, self.requests, self.serial = http_conn, now, now, 0, serial


class PooledTransport:
    """`transport(method, host, path, headers, body, handoff=None) -> (status, body)`, as `kalshi_client` asks of a
    transport. `headers` is the signed headers, or (with `signs_late`) a function that signs when called."""

    takes_handoff = True
    signs_late = True

    def __init__(self, host: str, *, role: str, port: int = 443, timeout: float = 5.0, max_connections: int = MAX_CONNECTIONS,
                 max_idle_s: float = MAX_IDLE_S, post_reuse_idle_s: float = POST_REUSE_IDLE_S, max_age_s: float = MAX_AGE_S,
                 max_requests: int = MAX_REQUESTS, context: ssl.SSLContext | None = None, connect_to: tuple | None = None,
                 plain: bool = False, mono=time.monotonic, stats: deque | None = None, methods: tuple | None = None):
        if (context is not None or connect_to is not None or plain) and not guards.offline():
            raise PermitError("another trust store, another address or plain HTTP is for the offline tests' local stand-in only")
        if connect_to is not None and not _is_loopback(connect_to[0]):
            raise PermitError("the tests' stand-in must be on this machine (127.0.0.1 or ::1)")
        if plain and connect_to is None:
            raise PermitError("plain HTTP only towards the tests' local stand-in")
        self.host, self.role, self.port, self.timeout = host, role, port, float(timeout)
        # The methods this pool carries: ("GET",) for a read host's, ("POST",) for a trading host's (`kalshi_client.
        # pooled_transport`). None: both, for a pool made by hand in a test.
        self.methods = None if methods is None else tuple(methods)
        self.max_connections, self.max_idle_s, self.post_reuse_idle_s = int(max_connections), float(max_idle_s), float(post_reuse_idle_s)
        self.max_age_s, self.max_requests = float(max_age_s), int(max_requests)
        self.context = context or ssl.create_default_context()
        if self.context.verify_mode != ssl.CERT_REQUIRED or not self.context.check_hostname:
            raise PermitError("certificates and the host's name are always checked")
        self.connect_to, self.plain, self.mono = connect_to, plain, mono
        self._idle: list[_Conn] = []
        self._busy = 0
        self._cv = threading.Condition()
        self._serial = 0
        self.closed = False
        self.stats: deque = deque(maxlen=5000) if stats is None else stats   # `HostPools` gives a key's pools one record
        self.counts = {"requests": 0, "opened": 0, "reused": 0, "retired": 0, "read_retried": 0, "refused_full": 0, "not_sent": 0}

    # ---- connections -----------------------------------------------------------------------------
    def _new_http(self, timeout: float):
        if self.plain:
            c = http.client.HTTPConnection(self.host, self.port, timeout=timeout)
        else:
            c = http.client.HTTPSConnection(self.host, self.port, timeout=timeout, context=self.context)
        if self.connect_to is not None:
            to = tuple(self.connect_to)
            c._create_connection = lambda _addr, t, src=None: socket.create_connection(to, t, src)   # the name stays the host's: TLS checks it
        return c

    def _open(self, timeout: float) -> tuple[_Conn, float]:
        """A new connection, opened now (TCP and TLS). Returns it and the seconds it took."""
        if guards.offline() and self.connect_to is None:
            raise OfflineError("network disabled (KT_OFFLINE=1)")
        h = self._new_http(timeout)
        t0 = self.mono()
        h.connect()
        took = self.mono() - t0
        if guards.offline():
            peer = h.sock.getpeername()[0]
            if not _is_loopback(peer):                           # cannot happen; checked again where it would matter
                h.close()
                raise OfflineError("an offline process may reach this machine only")
        with self._cv:
            self._serial += 1
            serial = self._serial
        self.counts["opened"] += 1
        return _Conn(h, self.mono(), serial), took

    @staticmethod
    def _alive(c: _Conn) -> bool:
        """Is the connection still open, with nothing waiting on it that nobody asked for? A TLS record that carries
        no data (a session ticket) is taken in; data, or an end from the far side, retires the connection."""
        sock = c.http.sock
        if sock is None:
            return False
        try:
            if isinstance(sock, ssl.SSLSocket):
                if sock.pending():
                    return False
                sock.setblocking(False)
                try:
                    sock.recv(1)                                 # b"" (closed) or a byte nobody asked for: either retires it
                except (ssl.SSLWantReadError, BlockingIOError):
                    return True
                except (ssl.SSLError, OSError):
                    return False
                finally:
                    sock.settimeout(c.http.timeout)
                return False
            sock.setblocking(False)                              # a socket with a timeout would wait for it
            try:
                sock.recv(1, socket.MSG_PEEK)
            except BlockingIOError:
                return True
            except OSError:
                return False
            finally:
                sock.settimeout(c.http.timeout)
            return False
        except OSError:
            return False

    def _retire(self, c: _Conn) -> None:
        self.counts["retired"] += 1
        try:
            c.http.close()
        except Exception:  # noqa: BLE001 - closing what is gone
            pass

    def _usable(self, c: _Conn, now: float) -> bool:
        return (now - c.last_used <= self.max_idle_s and now - c.opened <= self.max_age_s and c.requests < self.max_requests
                and self._alive(c))

    def _take_idle(self, now: float, *, order: bool) -> _Conn | None:
        """The most recently used idle connection that may carry this request, or None. One that may carry no request
        any more is closed; one too long idle for an order (but not for a read) is left for the reads. Lock held."""
        keep: list[_Conn] = []
        found = None
        for c in reversed(self._idle):
            if found is not None:
                keep.append(c)
            elif not self._usable(c, now):
                self._retire(c)
            elif order and now - c.last_used > self.post_reuse_idle_s:
                keep.append(c)
            else:
                found = c
        self._idle = list(reversed(keep))
        return found

    def _checkout(self, *, order: bool, deadline: float, fresh: bool = False) -> tuple[_Conn | None, bool]:
        """(an idle connection, True) or (None, False) when a new one may be opened (`fresh`: never an idle one). An
        order never waits."""
        with self._cv:
            while True:
                if self.closed:
                    raise OSError("the pool is closed")
                now = self.mono()
                c = None if fresh else self._take_idle(now, order=order)
                if c is not None:
                    self._busy += 1
                    return c, True
                if self._busy + len(self._idle) < self.max_connections:
                    self._busy += 1
                    return None, False
                if self._idle:                                   # make room: close the least recently used idle one
                    self._retire(self._idle.pop(0))
                    continue
                if order:
                    self.counts["refused_full"] += 1
                    raise NotSent("every connection of the pool is busy and an order never waits for one; nothing was written", halt=False)
                left = deadline - now
                if left <= 0:
                    raise TimeoutError("no connection of the pool became free in time")
                self._cv.wait(left)

    def _checkin(self, c: _Conn | None, *, keep: bool) -> None:
        with self._cv:
            self._busy -= 1
            if c is not None:
                if keep and not self.closed and c.requests < self.max_requests and self.mono() - c.opened <= self.max_age_s:
                    c.last_used = self.mono()
                    self._idle.append(c)
                else:
                    self._retire(c)
            self._cv.notify()

    def close(self) -> None:
        with self._cv:
            self.closed = True
            while self._idle:
                self._retire(self._idle.pop())
            self._cv.notify_all()

    # ---- a request --------------------------------------------------------------------------------
    def __call__(self, method: str, host: str, path: str, headers, body: bytes | None, timeout: float | None = None, *, handoff=None):
        if host != self.host:
            raise PermitError(f"this pool serves {self.host} only")
        if self.methods is not None and method not in self.methods:
            if method == "POST":
                raise NotSent(f"an order is never written to {self.host} (a read host); nothing was written", halt=True)
            raise PermitError(f"{method} is not a request for {self.host}: refused, and no other host is asked in its place")
        if method == "POST" and handoff is None:
            raise NotSent("an order goes through this pool only with its last check; nothing was written", halt=True)
        if method not in ("GET", "POST"):
            raise PermitError(f"request not allowed: {method}")
        timeout = self.timeout if timeout is None else float(timeout)
        if method == "POST":
            return self._order(path, headers, body, timeout, handoff)
        return self._read(method, path, headers, body, timeout)

    @staticmethod
    def _sign(headers) -> dict:
        return dict(headers() if callable(headers) else headers)

    def _read(self, method, path, headers, body, timeout):
        t0 = self.mono()
        deadline = t0 + timeout
        rec = {"method": method, "path": path.split("?", 1)[0], "role": self.role, "host": self.host}
        for attempt in (1, 2):
            c, reused = self._checkout(order=False, deadline=deadline, fresh=attempt == 2)
            waited = self.mono() - t0
            connect_s = 0.0
            keep = False
            try:
                if c is None:
                    c, connect_s = self._open(timeout)
                hdrs = self._sign(headers)                        # signed now: after the wait and the opening
                t1 = self.mono()
                answered = cut = False
                try:
                    c.http.request(method, path, body=body, headers=hdrs)
                    resp = c.http.getresponse()
                    answered = True
                    try:
                        data = resp.read()
                    except (OSError, http.client.HTTPException):
                        if resp.status != 429:
                            raise
                        data, cut = b"", True                     # refused for the rate limit: its status says all there is to act on
                except _NOT_ANSWERED:
                    if reused and not answered and attempt == 1:
                        self.counts["read_retried"] += 1
                        rec["retried_after_a_closed_connection"] = True
                        continue                                  # the finally retires it; a new connection, signed anew
                    raise
                c.requests += 1
                keep = not (cut or resp.will_close)
                self.counts["requests"] += 1
                self.counts["reused"] += reused
                self.stats.append(dict(rec, reused=reused, waited_ms=round(waited * 1000, 3), connect_ms=round(connect_s * 1000, 3),
                                       request_ms=round((self.mono() - t1) * 1000, 3), status=resp.status, connection=c.serial))
                return resp.status, data
            finally:
                self._checkin(c, keep=keep)
        raise AssertionError("unreachable")

    def _order(self, path, headers, body, timeout, handoff):
        t0 = self.mono()
        c, reused = self._checkout(order=True, deadline=t0)
        connect_s, keep, written, dead = 0.0, False, False, False
        try:
            if c is None:
                try:
                    c, connect_s = self._open(timeout)
                except (OSError, http.client.HTTPException, ssl.SSLError) as e:
                    self.counts["not_sent"] += 1
                    raise NotSent(f"the connection to the exchange could not be opened ({type(e).__name__}); nothing was written", halt=True) from e
            t_sign = self.mono()
            hdrs = self._sign(headers)                            # signed after the connection is there
            t_check = self.mono()
            hand_over(handoff)                                    # the LAST check: NotSent if it refuses; nothing written
            t_checked = self.mono()
            h = c.http
            h.auto_open = 0                                       # from here on nothing may open a connection
            if h.sock is None or not self._alive(c):
                dead = True
                self.counts["not_sent"] += 1
                raise NotSent("the connection closed after the last check and before the order was written; nothing was written", halt=True)
            t1 = self.mono()
            written = True                                        # from the first byte on, ambiguous
            h.request("POST", path, body=body, headers=hdrs)
            resp = h.getresponse()
            data = resp.read()
            c.requests += 1
            keep = not resp.will_close
            self.counts["requests"] += 1
            self.counts["reused"] += reused
            self.stats.append({"method": "POST", "path": path, "role": self.role, "host": self.host, "reused": reused, "waited_ms": 0.0,
                               "connect_ms": round(connect_s * 1000, 3), "sign_ms": round((t_check - t_sign) * 1000, 3),
                               "last_check_ms": round((t_checked - t_check) * 1000, 3),
                               "checked_to_write_ms": round((t1 - t_checked) * 1000, 3),     # the window a STOP set now cannot close
                               "request_ms": round((self.mono() - t1) * 1000, 3),
                               "status": resp.status, "connection": c.serial})
            return resp.status, data
        except NotSent:
            keep = c is not None and not written and not dead          # refused at the check: the connection is clean
            raise
        finally:
            self._checkin(c, keep=keep)


class HostPools:
    """One key's pools, one per host (see the module's text): `transport(method, host, path, headers, body,
    handoff=None)` as `kalshi_client` asks of a transport. The request goes to the pool of the host it names. A host
    this key has no pool for is refused before anything is opened or signed; nothing is ever sent to another host in
    its place. `stats` is the key's one record of requests (each names its host), `counts` the pools' counts added
    up, `counts_by_host` each pool's own."""

    takes_handoff = True
    signs_late = True

    def __init__(self, pools: dict, *, stats: deque | None = None):
        if not pools:
            raise PermitError("a key needs a pool for at least one host")
        roles = {p.role for p in pools.values()}
        if len(roles) != 1:
            raise PermitError("the pools of one key serve one role")
        for host, pool in pools.items():
            if pool.host != host:
                raise PermitError(f"the pool given for {host} serves {pool.host}")
            if stats is not None and pool.stats is not stats:
                raise PermitError("the pools of one key keep one record of requests")
        if stats is None and len(pools) > 1:
            raise PermitError("the pools of one key keep one record of requests")
        self.pools = dict(pools)
        self.role = next(iter(roles))
        self.stats = next(iter(self.pools.values())).stats if stats is None else stats

    @property
    def hosts(self) -> tuple:
        return tuple(self.pools)

    @property
    def counts(self) -> dict:
        out: dict = {}
        for pool in self.pools.values():
            for k, v in pool.counts.items():
                out[k] = out.get(k, 0) + v
        return out

    @property
    def counts_by_host(self) -> dict:
        return {host: dict(pool.counts) for host, pool in self.pools.items()}

    def __call__(self, method: str, host: str, path: str, headers, body: bytes | None, timeout: float | None = None, *, handoff=None):
        pool = self.pools.get(host)
        if pool is None:
            if method == "POST":
                raise NotSent(f"this key has no connection pool for {host}; nothing was written", halt=True)
            raise PermitError(f"this key has no connection pool for {host}: the request is refused, and no other host is asked in its place")
        return pool(method, host, path, headers, body, timeout, handoff=handoff)

    def close(self) -> None:
        for pool in self.pools.values():
            pool.close()
