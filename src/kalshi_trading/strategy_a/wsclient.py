"""A minimal WebSocket client (RFC 6455) on the standard library: text frames, ping/pong, close, fragmentation.

Enough for subscribe-and-read market data. No compression, no extensions, no automatic reconnection (the caller owns
that, so that every new connection is numbered and the strategy sees it). TLS is always used except for a loopback
address in tests. It never sends anything except the texts it is given and protocol replies.

ONE THREAD OWNS A CONNECTION. Reading, sending and closing all belong to the thread that opened it; nothing here is
safe to call from another thread (a TLS connection in particular must not be read and written at the same moment).
A reader that also has commands to send therefore reads with a short `timeout` and sends between reads.

A connection counts as dead after `read_timeout` seconds without a single byte. Kalshi sends a ping only after 10
seconds without a data message ("do not treat a missing Ping as a dead connection; treat the connection as idle only
when neither messages nor Pings arrive"), so the limit must be well over 10 seconds or a quiet connection would be
dropped for nothing. A ping counts as being heard from.

`ping()` sends a ping frame of this side's own; `pongs` counts the pongs received. Whoever owns the connection decides
how often to ping and how long a pong may take (`pump.Reader`, with the research collector's 20 s and 20 s). Neither a
ping nor a pong is a message: `recv` never returns one, so neither can be taken for market data.
"""
from __future__ import annotations

import base64
import hashlib
import os
import re
import socket
import ssl
import time

GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
MAX_FRAME = 64 * 1024 * 1024         # a length beyond this is not market data: the connection is not to be trusted
REFUSED_BODY = 16_384                # a refused opening: at most this much of its answer's body is kept
REFUSED_WAIT_S = 1.0                 # and how long a caller that reads it waits for it at most (`refusal_wait_s`; no feed does)


class WsClosed(ConnectionError):
    """The connection ended. `code` and `reason`: what the server's closing message said (RFC 6455 5.5.1), when that is
    how it ended, on the exception alone and never in its text, as a refusal's `body`."""
    code: int | None = None
    reason: bytes = b""


class WsRefused(WsClosed):
    """The server answered the opening request with something other than "switching protocols". `status` is the HTTP
    status it gave (401 and 403: credentials; 429: rate limit), or None when the answer could not be read. `body` is
    the start of what it sent with that status, where a server says why: at most `REFUSED_BODY` bytes, on the exception
    alone and never in its text, so that no log or record shows it. Without `refusal_wait_s` it is only what came with
    the status."""

    def __init__(self, status_line: str, body: bytes = b""):
        super().__init__(f"handshake refused: {status_line}")
        parts = status_line.split()
        self.status = int(parts[1]) if len(parts) > 1 and re.fullmatch("[0-9]{3}", parts[1]) else None
        self.body = body


def _unchunked(data: bytes) -> tuple[bytes, bool]:
    """A body sent in chunks (RFC 9112, 7.1) without the chunk lines, as far as it came, and whether its end came. One that
    does not begin with a chunk is left as it came."""
    out, at = b"", 0
    while (end := data.find(b"\r\n", at)) >= 0 and (m := re.fullmatch(rb"([0-9A-Fa-f]{1,8})[ \t]*(;.*)?", data[at:end])):
        n = int(m.group(1), 16)
        if n == 0:
            return out, True
        out += data[end + 2:end + 2 + n]
        at = end + 2 + n + 2
    return (out if at else data), False


class WsClient:
    """`refusal_wait_s`: how long a refused opening's text is waited for, for a caller that reads it. By default not at all:
    a feed is told of a refusal at once."""

    def __init__(self, host: str, path: str = "/", *, port: int | None = None, headers: dict | None = None, timeout: float = 10.0, tls: bool | None = None, sock=None,
                 read_timeout: float | None = 30.0, refusal_wait_s: float = 0.0):
        self.timeout, self.read_timeout, self.refusal_wait_s = timeout, read_timeout, refusal_wait_s
        self.buf, self.at = bytearray(), 0                     # received bytes, and how far they have been used
        self._parts, self._kind = [], None                     # a message that is still arriving in fragments
        self.open = False
        self.pongs = 0                                         # pong frames received: the answers to `ping`
        self.pings = 0
        if sock is not None:                                   # an already-connected socket (tests)
            self.sock = sock
        else:
            loopback = host in ("127.0.0.1", "localhost")
            tls = (not loopback) if tls is None else tls
            if not tls and not loopback:
                raise ValueError("plain connections are allowed only to a loopback address")
            raw = socket.create_connection((host, port or (443 if tls else 80)), timeout=timeout)
            self.sock = ssl.create_default_context().wrap_socket(raw, server_hostname=host) if tls else raw
        self.heard = time.monotonic()
        self._handshake(host, path, headers)                   # connecting and the opening request: `timeout`
        self.heard = time.monotonic()

    def _handshake(self, host, path, headers) -> None:
        key = base64.b64encode(os.urandom(16)).decode()
        lines = [f"GET {path} HTTP/1.1", f"Host: {host}", "Upgrade: websocket", "Connection: Upgrade", f"Sec-WebSocket-Key: {key}", "Sec-WebSocket-Version: 13"]
        lines += [f"{k}: {v}" for k, v in (headers or {}).items()]
        self.sock.settimeout(self.timeout)
        self.sock.sendall(("\r\n".join(lines) + "\r\n\r\n").encode())
        end = time.monotonic() + self.timeout
        while (cut := self.buf.find(b"\r\n\r\n")) < 0:
            if len(self.buf) > 65536 or not self._fill(max(end - time.monotonic(), 0.001)):
                self.sock.close()
                raise WsRefused("no answer to the opening request")
        head, self.buf = bytes(self.buf[:cut]).decode("latin-1"), self.buf[cut + 4:]
        status = head.split("\r\n")[0]
        accept = base64.b64encode(hashlib.sha1((key + GUID).encode()).digest()).decode()
        if " 101 " not in status + " ":
            body = self._refusal(head)
            self.sock.close()
            raise WsRefused(status, body)
        if accept.lower() not in head.lower():
            self.sock.close()
            raise WsClosed("handshake refused: the server's accept key is wrong")
        self.open = True

    def _refusal(self, head: str) -> bytes:
        """The start of what the server sent with its refusal, bounded in size and time. Never raises."""
        m = re.search(r"(?im)^content-length:[ \t]*([0-9]{1,9})[ \t]*\r?$", head)           # a length no body has is no length
        chunked = re.search(r"(?im)^transfer-encoding:.*\bchunked\b", head) is not None
        want = min(int(m.group(1)), REFUSED_BODY) if m and not chunked else REFUSED_BODY
        end = time.monotonic() + self.refusal_wait_s
        try:
            while len(self.buf) < want and not (chunked and _unchunked(bytes(self.buf))[1]) and (left := end - time.monotonic()) > 0:
                self._fill(left)
        except (OSError, WsClosed):                            # it ended, as a refusal does
            pass
        body = bytes(self.buf[:want])
        return _unchunked(body)[0] if chunked else body

    def _fill(self, wait: float | None) -> bool:
        """Take what the socket has, waiting at most `wait` seconds. False when nothing came in that time."""
        self.sock.settimeout(None if wait is None else max(wait, 0.001))
        try:
            chunk = self.sock.recv(65536)
        except TimeoutError:
            return False
        except ssl.SSLWantReadError:                           # a TLS record that is not complete yet
            return False
        if not chunk:
            self.open = False
            raise WsClosed("the connection ended")
        self.buf += chunk
        self.heard = time.monotonic()
        return True

    def _frame(self):
        """One whole frame from what has been received, as (final, opcode, payload); None while it is incomplete.
        Nothing is used up until the frame is whole, so a wait that runs out loses nothing."""
        b, at = self.buf, self.at
        have = len(b) - at
        if have < 2:
            return None
        b0, b1 = b[at], b[at + 1]
        n, pos = b1 & 0x7F, at + 2
        if n == 126:
            if have < 4:
                return None
            n, pos = int.from_bytes(b[at + 2:at + 4], "big"), at + 4
        elif n == 127:
            if have < 10:
                return None
            n, pos = int.from_bytes(b[at + 2:at + 10], "big"), at + 10
        if n > MAX_FRAME:
            raise WsClosed(f"a frame of {n} bytes was announced")
        mask = None
        if b1 & 0x80:
            if len(b) < pos + 4:
                return None
            mask, pos = bytes(b[pos:pos + 4]), pos + 4
        if len(b) < pos + n:
            return None
        data = bytes(b[pos:pos + n])
        self.at = pos + n
        if self.at == len(b):
            self.buf, self.at = bytearray(), 0
        elif self.at > 1 << 16:
            del b[:self.at]
            self.at = 0
        if mask:
            data = bytes(x ^ mask[i % 4] for i, x in enumerate(data))
        return b0 & 0x80, b0 & 0x0F, data

    def _send(self, opcode: int, payload: bytes) -> None:
        mask = os.urandom(4)
        n = len(payload)
        head = bytes([0x80 | opcode]) + (bytes([0x80 | n]) if n < 126 else bytes([0x80 | 126]) + n.to_bytes(2, "big") if n < 65536 else bytes([0x80 | 127]) + n.to_bytes(8, "big"))
        self.sock.settimeout(self.timeout)
        self.sock.sendall(head + mask + bytes(b ^ mask[i % 4] for i, b in enumerate(payload)))

    def send_text(self, text: str) -> None:
        self._send(0x1, text.encode())

    def ping(self) -> None:
        """A ping frame of our own (RFC 6455 5.5.2); its pong is counted in `pongs` when it arrives."""
        self.pings += 1
        self._send(0x9, str(self.pings).encode())

    def recv(self, timeout: float | None = None) -> str | None:
        """The next complete text message. With `timeout` (seconds): None when none became complete in that time, and
        whatever part of one has arrived is kept for the next call. Answers pings. Raises WsClosed on a close frame, an
        ended connection, or `read_timeout` seconds without a single byte."""
        end = None if timeout is None else time.monotonic() + timeout
        while True:
            frame = self._frame()
            if frame is None:
                now = time.monotonic()
                wait = None
                if self.read_timeout is not None:
                    wait = self.heard + self.read_timeout - now
                    if wait <= 0:
                        self.open = False
                        raise WsClosed(f"nothing received for {self.read_timeout:g} s")
                if end is not None:
                    if end - now <= 0:
                        return None
                    wait = end - now if wait is None else min(wait, end - now)
                self._fill(wait)
                continue
            fin, opcode, data = frame
            if opcode == 0x9:
                self._send(0xA, data)
            elif opcode == 0xA:
                self.pongs += 1
            elif opcode == 0x8:
                self.open = False
                try:
                    self._send(0x8, data[:2])
                except OSError:
                    pass
                e = WsClosed("closed by the server")
                if len(data) >= 2:
                    e.code, e.reason = int.from_bytes(data[:2], "big"), bytes(data[2:])
                raise e
            elif opcode in (0x1, 0x2, 0x0):
                self._kind = opcode if opcode else self._kind
                self._parts.append(data)
                if fin:
                    parts, kind = self._parts, self._kind
                    self._parts, self._kind = [], None
                    if kind == 0x1:
                        return b"".join(parts).decode()        # binary messages are not expected: dropped

    def close(self) -> None:
        if self.open:
            try:
                self._send(0x8, b"")
            except OSError:
                pass
        self.open = False
        self.sock.close()
