"""A minimal WebSocket client (RFC 6455) on the standard library: text frames, ping/pong, close, fragmentation.

Enough for subscribe-and-read market data. No compression, no extensions, no automatic reconnection (the caller owns
that, so that every new connection is numbered and the strategy sees it). TLS is always used except for a loopback
address in tests. It never sends anything except the subscribe messages it is given and protocol replies.

A read gives up after `read_timeout` seconds without a byte. Kalshi sends a ping only after 10 seconds without a data
message ("do not treat a missing Ping as a dead connection; treat the connection as idle only when neither messages
nor Pings arrive"), so the wait must be well over 10 seconds or a quiet connection would be dropped for nothing.
"""
from __future__ import annotations

import base64
import hashlib
import os
import socket
import ssl
import struct

GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"


class WsClosed(ConnectionError):
    pass


class WsRefused(WsClosed):
    """The server answered the opening request with something other than "switching protocols". `status` is the HTTP
    status it gave (401 and 403: credentials; 429: rate limit), or None when the answer could not be read."""

    def __init__(self, status_line: str):
        super().__init__(f"handshake refused: {status_line}")
        parts = status_line.split()
        self.status = int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else None


class WsClient:
    def __init__(self, host: str, path: str = "/", *, port: int | None = None, headers: dict | None = None, timeout: float = 10.0, tls: bool | None = None, sock=None,
                 read_timeout: float | None = 30.0):
        if sock is not None:                                   # an already-connected socket (tests)
            self.sock = sock
            self._handshake(host, path, headers)
            if read_timeout is not None:
                self.sock.settimeout(read_timeout)
            return
        loopback = host in ("127.0.0.1", "localhost")
        tls = (not loopback) if tls is None else tls
        if not tls and not loopback:
            raise ValueError("plain connections are allowed only to a loopback address")
        raw = socket.create_connection((host, port or (443 if tls else 80)), timeout=timeout)
        self.sock = ssl.create_default_context().wrap_socket(raw, server_hostname=host) if tls else raw
        self._handshake(host, path, headers)                   # connecting and the opening request: `timeout`
        if read_timeout is not None:
            self.sock.settimeout(read_timeout)

    def _handshake(self, host, path, headers) -> None:
        key = base64.b64encode(os.urandom(16)).decode()
        lines = [f"GET {path} HTTP/1.1", f"Host: {host}", "Upgrade: websocket", "Connection: Upgrade", f"Sec-WebSocket-Key: {key}", "Sec-WebSocket-Version: 13"]
        lines += [f"{k}: {v}" for k, v in (headers or {}).items()]
        self.sock.sendall(("\r\n".join(lines) + "\r\n\r\n").encode())
        self.buf = b""
        head = self._until(b"\r\n\r\n").decode("latin-1")
        status = head.split("\r\n")[0]
        accept = base64.b64encode(hashlib.sha1((key + GUID).encode()).digest()).decode()
        if " 101 " not in status + " ":
            self.sock.close()
            raise WsRefused(status)
        if accept.lower() not in head.lower():
            self.sock.close()
            raise WsClosed("handshake refused: the server's accept key is wrong")
        self.open = True

    def _fill(self) -> None:
        chunk = self.sock.recv(65536)
        if not chunk:
            self.open = False
            raise WsClosed("the connection ended")
        self.buf += chunk

    def _until(self, mark: bytes) -> bytes:
        while mark not in self.buf:
            self._fill()
        out, self.buf = self.buf.split(mark, 1)
        return out

    def _take(self, n: int) -> bytes:
        while len(self.buf) < n:
            self._fill()
        out, self.buf = self.buf[:n], self.buf[n:]
        return out

    def _send(self, opcode: int, payload: bytes) -> None:
        mask = os.urandom(4)
        n = len(payload)
        head = bytes([0x80 | opcode]) + (bytes([0x80 | n]) if n < 126 else bytes([0x80 | 126]) + struct.pack(">H", n) if n < 65536 else bytes([0x80 | 127]) + struct.pack(">Q", n))
        self.sock.sendall(head + mask + bytes(b ^ mask[i % 4] for i, b in enumerate(payload)))

    def send_text(self, text: str) -> None:
        self._send(0x1, text.encode())

    def recv(self) -> str:
        """The next complete text message. Answers pings; raises WsClosed on a close frame or a dead socket."""
        parts, kind = [], None
        while True:
            b0, b1 = self._take(2)
            fin, opcode, n = b0 & 0x80, b0 & 0x0F, b1 & 0x7F
            if n == 126:
                n = struct.unpack(">H", self._take(2))[0]
            elif n == 127:
                n = struct.unpack(">Q", self._take(8))[0]
            mask = self._take(4) if b1 & 0x80 else None
            data = self._take(n)
            if mask:
                data = bytes(b ^ mask[i % 4] for i, b in enumerate(data))
            if opcode == 0x9:
                self._send(0xA, data)
            elif opcode == 0x8:
                self.open = False
                try:
                    self._send(0x8, data[:2])
                except OSError:
                    pass
                raise WsClosed("closed by the server")
            elif opcode in (0x1, 0x2, 0x0):
                kind = opcode if opcode else kind
                parts.append(data)
                if fin:
                    if kind == 0x1:
                        return b"".join(parts).decode()
                    parts, kind = [], None          # binary messages are not expected: dropped

    def abort(self) -> None:
        """For another thread: end a `recv` that is waiting. The reading thread then sees the connection end."""
        try:
            self.sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass

    def close(self) -> None:
        if self.open:
            try:
                self._send(0x8, b"")
            except OSError:
                pass
        self.open = False
        self.sock.close()
