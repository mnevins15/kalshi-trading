"""The local link between the feed owner's pilot evaluator (`modes/evaluator.py`, user kt, no key) and the isolated
sender (`modes/sender.py`, user kt-exec, the one process that holds the execution key). One Unix stream socket on
this machine, lines of JSON, no other channel.

WHO SPEAKS FIRST. The sender, once armed, listens; the evaluator connects. The sender accepts ONE connection, from
the peer the kernel names (`SO_PEERCRED`: the feed owner's uid, and where configured its systemd unit), and says
`hello`: the run, the market, its open and close, and a random session token. The evaluator answers `accept` or
`refuse`. Every later message of the evaluator carries the token. The sender never sends a signature, a key, a
request it could make, or anything that could be used to make one: only outcomes.

    sender -> evaluator   hello    {run_id, ticker, open_ts, close_ts, session, armed_ms, ceiling_ms, env, account}
                          outcome  {decision_ts, status, reason, intent_id, filled, avg_price, fee, timing}
                          stopped  {why}   the pilot is over for good (the connection then ends)
    evaluator -> sender   accept   {session, evaluator}   or   refuse {why}
                          health   {session, second, ok, why, break, mono_ns}   every second
                          order    {session, run_id, ticker, decision_ts, decided_ms, deadline_mono_ns, side, count,
                                    limit, fair_value}
                          fault    {session, why}   the evaluator stopped the pilot (an in-market fault)
                          done     {session, result}   the market was reported

The exact field sets are checked (`FIELDS`): an unknown field, a missing one or a wrong type is a violation, and any
violation ends the pilot. A line is at most `MAX_LINE` bytes.

THE DEADLINE CROSSES THE BOUNDARY AS IT WAS MADE. `deadline_mono_ns` is the scheduled decision second on the feed
owner's timeline (`pump.SteadyClock`), turned into CLOCK_MONOTONIC (one clock for every process of the machine), plus
the ceiling. The sender maps the same second onto its own timeline, requires the two deadlines to agree within
`CLOCK_AGREEMENT_MS` (else the two processes' clocks disagree: the pilot stops), and holds the earlier. Nothing resets
it when the instruction arrives."""
from __future__ import annotations

import hmac
import json
import os
import secrets
import socket
import struct
import threading
import time

VERSION = 1
MAX_LINE = 65_536
HEARTBEAT_STALE_MS = 2_500        # PROVISIONAL: the sender's view of the feed is stale when no health line came for this long
CLOCK_AGREEMENT_MS = 100          # PROVISIONAL: how far the two processes' deadlines for one second may differ
ACCEPT_WITHIN_S = 5.0             # how long the sender waits for the evaluator's answer to its hello

FIELDS = {
    "hello": {"v": int, "type": str, "run_id": str, "ticker": str, "open_ts": int, "close_ts": int, "session": str, "armed_ms": int,
              "ceiling_ms": int, "env": str, "account": str},
    "outcome": {"v": int, "type": str, "decision_ts": int, "status": str, "reason": (str, type(None)), "intent_id": (str, type(None)),
                "filled": str, "avg_price": (str, type(None)), "fee": (str, type(None)), "timing": (dict, type(None))},
    "stopped": {"v": int, "type": str, "why": str},
    "accept": {"v": int, "type": str, "session": str, "evaluator": dict},
    "refuse": {"v": int, "type": str, "why": str},
    "health": {"v": int, "type": str, "session": str, "second": int, "ok": bool, "why": (str, type(None)), "break": (dict, type(None)),
               "mono_ns": int},
    "order": {"v": int, "type": str, "session": str, "run_id": str, "ticker": str, "decision_ts": int, "decided_ms": int,
              "deadline_mono_ns": int, "side": str, "count": str, "limit": str, "fair_value": str},
    "fault": {"v": int, "type": str, "session": str, "why": str},
    "done": {"v": int, "type": str, "session": str, "result": (str, type(None))},
}


class Violation(Exception):
    """A line that is not one of `FIELDS`, exactly: the pilot ends."""


def encode(msg: dict) -> bytes:
    check(msg)
    line = json.dumps(msg, separators=(",", ":"), sort_keys=True).encode() + b"\n"
    if len(line) > MAX_LINE:
        raise Violation("a line longer than the link allows")
    return line


def check(msg) -> dict:
    """The message if it is exactly one of `FIELDS` (no field missing, none added, every type right); else Violation.
    A bool is not an int here, and an int is not a bool."""
    if not isinstance(msg, dict) or msg.get("type") not in FIELDS:
        raise Violation("not a message of the link")
    want = FIELDS[msg["type"]]
    if set(msg) != set(want):
        raise Violation(f"{msg['type']}: fields {sorted(set(msg) ^ set(want))} are wrong")
    for k, t in want.items():
        v, types = msg[k], t if isinstance(t, tuple) else (t,)
        if isinstance(v, bool) and bool not in types:
            raise Violation(f"{msg['type']}: {k} is not a {types}")
        if not isinstance(v, types):
            raise Violation(f"{msg['type']}: {k} is not a {types}")
    if msg["v"] != VERSION:
        raise Violation(f"version {msg['v']} is not {VERSION}")
    return msg


class Lines:
    """Bytes in, whole messages out. A line past `MAX_LINE`, or one that is not JSON, is a violation. A violation
    discards every message of the same read with it: nothing that came with a broken line is acted on."""

    def __init__(self):
        self.buf = b""

    def feed(self, data: bytes) -> list[dict]:
        self.buf += data
        out = []
        while b"\n" in self.buf:
            line, self.buf = self.buf.split(b"\n", 1)
            if len(line) > MAX_LINE:
                raise Violation("a line longer than the link allows")
            try:
                msg = json.loads(line)
            except ValueError as e:
                raise Violation(f"not JSON ({type(e).__name__})") from e
            out.append(check(msg))
        if len(self.buf) > MAX_LINE:
            raise Violation("a line longer than the link allows")
        return out


def token() -> str:
    return secrets.token_hex(16)


def same(a: str, b: str) -> bool:
    return isinstance(a, str) and isinstance(b, str) and hmac.compare_digest(a.encode(), b.encode())


def peer_credentials(sock) -> tuple[int, int, int]:
    """(pid, uid, gid) of the process at the other end of a Unix socket, as the kernel recorded them at connect."""
    raw = sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
    return struct.unpack("3i", raw)


def peer_unit(pid: int, proc: str = "/proc") -> str | None:
    """The systemd unit a process runs in (`/proc/<pid>/cgroup`, the unified hierarchy), or None when it is not in one
    or cannot be read."""
    try:
        with open(os.path.join(proc, str(int(pid)), "cgroup")) as fh:
            for line in fh:
                parts = line.strip().split(":", 2)
                if len(parts) == 3 and parts[0] == "0":
                    for seg in reversed(parts[2].split("/")):
                        if seg.endswith(".service"):
                            return seg
    except (OSError, ValueError):
        return None
    return None


class Endpoint:
    """One end of an established link: whole messages in (`poll`, never blocking), lines out (`send`, a bounded
    wait). Closed for good on the first error, end of file or violation; `closed` says why."""

    def __init__(self, sock: socket.socket):
        self.sock, self.lines, self.closed = sock, Lines(), None
        self.sock.setblocking(False)
        self._send_lock = threading.Lock()               # lines from two threads never interleave

    def poll(self) -> list[dict]:
        out = []
        while self.closed is None:
            try:
                data = self.sock.recv(65_536)
            except (BlockingIOError, InterruptedError):
                break
            except OSError as e:
                self.close(f"the link failed ({type(e).__name__})")
                break
            if not data:
                self.close("the other end closed the link")
                break
            try:
                out += self.lines.feed(data)
            except Violation as e:
                self.close(f"violation: {e}")
                break
        return out

    def wait(self, timeout_s: float) -> list[dict]:
        """Messages, waiting up to `timeout_s` for the first."""
        import select
        end = time.monotonic() + timeout_s
        while self.closed is None:
            got = self.poll()
            if got:
                return got
            left = end - time.monotonic()
            if left <= 0:
                return []
            try:
                select.select([self.sock], [], [], left)
            except (OSError, ValueError):
                self.close("the link failed")
        return []

    def send(self, msg: dict, *, within_s: float = 0.05) -> bool:
        with self._send_lock:
            return self._send(msg, within_s)

    def _send(self, msg: dict, within_s: float) -> bool:
        if self.closed is not None:
            return False
        try:
            data = encode(msg)
        except Violation as e:
            self.close(f"violation (own): {e}")
            return False
        end = time.monotonic() + within_s
        view = memoryview(data)
        while view:
            try:
                n = self.sock.send(view)
                view = view[n:]
            except (BlockingIOError, InterruptedError):
                if time.monotonic() > end:
                    self.close("the link could not take a line in time")
                    return False
                time.sleep(0.001)
            except OSError as e:
                self.close(f"the link failed ({type(e).__name__})")
                return False
        return True

    def close(self, why: str) -> None:
        if self.closed is None:
            self.closed = why
            try:
                self.sock.close()
            except OSError:
                pass


def connect(path: str, *, timeout_s: float = 0.2) -> Endpoint:
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(timeout_s)
    try:
        s.connect(path)
    except OSError:
        s.close()
        raise
    return Endpoint(s)


class Listener:
    """The sender's end: bound once, at `path`, readable and writable only as `mode` allows, for one accepted peer.
    `allowed_uid` is the feed owner's user; `unit`, where given, the systemd unit its process must be in."""

    def __init__(self, path: str, *, allowed_uid: int, unit: str | None = None, mode: int = 0o660, proc: str = "/proc"):
        self.path, self.allowed_uid, self.unit, self.proc = path, int(allowed_uid), unit, proc
        if os.path.lexists(path):
            os.unlink(path)                                     # a socket left by an ended sender: it is this run's path
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        old = os.umask(0o777 & ~mode)
        try:
            self.sock.bind(path)
        finally:
            os.umask(old)
        os.chmod(path, mode)
        self.sock.listen(2)
        self.refused: list[str] = []

    def accept(self, timeout_s: float) -> tuple[Endpoint, dict] | None:
        """The one peer, checked; None when none came in time. A peer that is not the feed owner is refused (and
        noted), and waiting goes on."""
        end = time.monotonic() + timeout_s
        while True:
            left = end - time.monotonic()
            if left <= 0:
                return None
            self.sock.settimeout(left)
            try:
                conn, _ = self.sock.accept()
            except (TimeoutError, socket.timeout):
                return None
            pid, uid, gid = peer_credentials(conn)
            why = None
            if uid != self.allowed_uid:
                why = f"a peer of uid {uid}, not the feed owner's"
            elif self.unit is not None and peer_unit(pid, self.proc) != self.unit:
                why = f"a peer outside {self.unit}"
            if why is not None:
                self.refused.append(why)
                conn.close()
                continue
            return Endpoint(conn), {"pid": pid, "uid": uid, "gid": gid}

    def refuse_more(self) -> int:
        """Close every connection waiting beyond the one accepted (none is answered). Returns how many."""
        n = 0
        self.sock.settimeout(0)
        while True:
            try:
                conn, _ = self.sock.accept()
            except (BlockingIOError, TimeoutError, socket.timeout, OSError):
                return n
            conn.close()
            n += 1

    def close(self) -> None:
        try:
            self.sock.close()
        finally:
            try:
                os.unlink(self.path)
            except OSError:
                pass
