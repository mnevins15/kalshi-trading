"""A local HTTP/1.1 server for the tests: 127.0.0.1, a free port, keep-alive, and knobs that misbehave on purpose
(close a connection after its answer without saying so, close one instead of answering, wait). Optionally TLS with a
certificate made for the test by a throw-away authority (`tls_material`, which needs `cryptography`). Nothing here
reaches beyond this machine. `allow_loopback` (a fixture helper) lets a test's own process connect to 127.0.0.1 and
nowhere else, in place of conftest's ban on every network connection."""
from __future__ import annotations

import datetime
import ipaddress
import os
import socket
import ssl
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HOST = "external-api.kalshi.com"            # the TRADING host's name: the order. Checked in the certificate, never resolved
READ_HOST = "external-api-read.kalshi.com"  # the READ host's name: every GET (Kalshi, 24 December 2026)


_REAL_CONNECT, _REAL_CREATE = socket.socket.connect, socket.create_connection   # taken at import, before conftest's ban


def allow_loopback(monkeypatch) -> None:
    real_connect, real_create = _REAL_CONNECT, _REAL_CREATE

    def ok(address) -> bool:
        try:
            return ipaddress.ip_address(address[0]).is_loopback
        except (ValueError, TypeError, IndexError):
            return False

    def connect(self, address, *a, **k):
        if self.family == socket.AF_UNIX or ok(address):
            return real_connect(self, address, *a, **k)
        raise AssertionError(f"network access attempted in offline tests ({address!r})")

    def create(address, *a, **k):
        if ok(address):
            return real_create(address, *a, **k)
        raise AssertionError(f"network access attempted in offline tests ({address!r})")
    monkeypatch.setattr(socket.socket, "connect", connect)
    monkeypatch.setattr(socket, "create_connection", create)


def tls_material(folder: str, names=(HOST, READ_HOST), *, other_authority: bool = False) -> dict:
    """A throw-away certificate authority and a server certificate for `names`, valid now (by default both of the
    exchange's REST names, so that one listener can stand in for the read host and the trading host and tell them
    apart by the name each connection asked for). Returns the paths: `ca` (what the client trusts), `cert` and `key`
    (what the server presents). `other_authority`: the server's certificate is signed by a SECOND authority, which the
    client does not trust."""
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID
    os.makedirs(folder, exist_ok=True)
    now = datetime.datetime.now(datetime.timezone.utc)

    def authority(label):
        key = ec.generate_private_key(ec.SECP256R1())
        name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, label)])
        cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key()).serial_number(x509.random_serial_number())
                .not_valid_before(now - datetime.timedelta(minutes=5)).not_valid_after(now + datetime.timedelta(days=1))
                .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
                .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False)
                .add_extension(x509.KeyUsage(digital_signature=True, key_cert_sign=True, crl_sign=True, content_commitment=False, key_encipherment=False,
                                             data_encipherment=False, key_agreement=False, encipher_only=False, decipher_only=False), critical=True)
                .sign(key, hashes.SHA256()))
        return key, cert
    ca_key, ca = authority("kt tests: throw-away authority")
    signer_key, signer = (authority("kt tests: an authority nobody trusts") if other_authority else (ca_key, ca))
    key = ec.generate_private_key(ec.SECP256R1())
    cert = (x509.CertificateBuilder().subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, names[0])])).issuer_name(signer.subject)
            .public_key(key.public_key()).serial_number(x509.random_serial_number())
            .not_valid_before(now - datetime.timedelta(minutes=5)).not_valid_after(now + datetime.timedelta(days=1))
            .add_extension(x509.SubjectAlternativeName([x509.DNSName(n) for n in names]), critical=False)
            .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False)
            .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(signer_key.public_key()), critical=False)
            .add_extension(x509.ExtendedKeyUsage([x509.oid.ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
            .sign(signer_key, hashes.SHA256()))
    paths = {k: os.path.join(folder, f"{k}.pem") for k in ("ca", "cert", "key")}
    if not other_authority:                    # the throw-away authority's own key, for `tls_material_from` (a test's second listener)
        paths["ca_key"] = os.path.join(folder, "ca_key.pem")
        fd = os.open(paths["ca_key"], os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "wb") as fh:
            fh.write(ca_key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
    with open(paths["ca"], "wb") as fh:
        fh.write(ca.public_bytes(serialization.Encoding.PEM))
    with open(paths["cert"], "wb") as fh:
        fh.write(cert.public_bytes(serialization.Encoding.PEM))
    with open(paths["key"], "wb") as fh:
        fh.write(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
    os.chmod(paths["key"], 0o600)
    return paths


def tls_material_from(made: dict, folder: str, names) -> dict:
    """Another server certificate for `names`, signed by the authority `tls_material` made (`made`): for a second
    listener the same client trusts, holding a certificate for its own name alone."""
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID
    os.makedirs(folder, exist_ok=True)
    now = datetime.datetime.now(datetime.timezone.utc)
    with open(made["ca"], "rb") as fh:
        ca = x509.load_pem_x509_certificate(fh.read())
    with open(made["ca_key"], "rb") as fh:
        ca_key = serialization.load_pem_private_key(fh.read(), None)
    key = ec.generate_private_key(ec.SECP256R1())
    cert = (x509.CertificateBuilder().subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, names[0])])).issuer_name(ca.subject)
            .public_key(key.public_key()).serial_number(x509.random_serial_number())
            .not_valid_before(now - datetime.timedelta(minutes=5)).not_valid_after(now + datetime.timedelta(days=1))
            .add_extension(x509.SubjectAlternativeName([x509.DNSName(n) for n in names]), critical=False)
            .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False)
            .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(ca_key.public_key()), critical=False)
            .add_extension(x509.ExtendedKeyUsage([x509.oid.ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
            .sign(ca_key, hashes.SHA256()))
    paths = {"ca": made["ca"], "cert": os.path.join(folder, "cert.pem"), "key": os.path.join(folder, "key.pem")}
    with open(paths["cert"], "wb") as fh:
        fh.write(cert.public_bytes(serialization.Encoding.PEM))
    with open(paths["key"], "wb") as fh:
        fh.write(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
    os.chmod(paths["key"], 0o600)
    return paths


def client_context(ca_path: str) -> ssl.SSLContext:
    """What a test's client trusts: the throw-away authority alone, with the host's name checked."""
    return ssl.create_default_context(cafile=ca_path)   # given a file, it trusts that file's authorities and nothing else


def host_of(headers: dict) -> str | None:
    """The name in a request's `Host` header, without a port."""
    for k, v in headers.items():
        if k.lower() == "host":
            return v.rsplit(":", 1)[0] if v.rsplit(":", 1)[-1].isdigit() else v
    return None


class LocalServer:
    """`handle(method, path, headers, body, conn_no) -> (status, body_bytes, extra_headers)` or None (close the
    connection without answering). Counts connections and requests. Knobs: `close_after_answer` (close every
    connection right after this many answers on it, WITHOUT a `Connection: close` header), `delay_s`, `cut_short` (every
    body ends one byte before the length its answer named, and the connection closes; "held": it stays open).

    WHICH HOST A REQUEST WAS FOR: `asked` holds, per request, (connection number, method, path without its query,
    the request's `Host` header, the name the connection's TLS handshake asked for). Under TLS the two must agree;
    `host_of(headers)` gives a handler the `Host` header's name."""

    def __init__(self, handle, *, tls: dict | None = None):
        self.handle, self.tls = handle, tls
        self.connections = 0
        self.requests: list[tuple] = []          # (connection number, method, path, headers)
        self.asked: list[tuple] = []             # (connection number, method, path, Host header, TLS server name or None)
        self.close_after_answer: int | None = None
        self.delay_s, self.cut_short = 0.0, False
        self._lock = threading.Lock()
        outer = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"
            # TCP_NODELAY, as a real HTTPS front end sets it: the handler writes the headers and the body separately,
            # and without it Nagle's algorithm holds the body for the client's delayed ACK (about 40 ms on Linux), which
            # made every other request on a kept connection 40 ms slow on loopback (a stand-in artifact, not the engine's).
            disable_nagle_algorithm = True

            def setup(self):
                super().setup()
                with outer._lock:
                    outer.connections += 1
                    self.conn_no = outer.connections
                self.answered = 0

            def log_message(self, *a):            # quiet
                pass

            def _any(self):
                n = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(n) if n else b""
                with outer._lock:
                    outer.requests.append((self.conn_no, self.command, self.path, dict(self.headers)))
                    outer.asked.append((self.conn_no, self.command, self.path.split("?", 1)[0], host_of(dict(self.headers)),
                                        getattr(self.connection, "kt_server_name", None)))
                if outer.delay_s:
                    import time
                    time.sleep(outer.delay_s)
                out = outer.handle(self.command, self.path, dict(self.headers), body, self.conn_no)
                if out is None:
                    self.close_connection = True
                    try:
                        self.connection.shutdown(socket.SHUT_RDWR)
                    except OSError:
                        pass
                    return
                status, data, extra = out
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data) + bool(outer.cut_short)))
                self.close_connection |= outer.cut_short is True
                for k, v in (extra or {}).items():
                    self.send_header(k, v)
                self.end_headers()
                self.wfile.write(data)
                self.wfile.flush()
                self.answered += 1
                if outer.close_after_answer is not None and self.answered >= outer.close_after_answer:
                    self.close_connection = True

            do_GET = do_POST = _any

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        if tls is not None:
            ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            ctx.load_cert_chain(tls["cert"], tls["key"])

            def name_asked(sock, name, _ctx):         # the name the client's handshake asked for, kept on its connection
                sock.kt_server_name = name
            ctx.sni_callback = name_asked
            self.server.socket = ctx.wrap_socket(self.server.socket, server_side=True)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()
