"""The sealed log of a blind observation: files this machine can write and cannot read.

    <state>/shadow/<run id>.sealed/000001.sealed, 000002.sealed, ...

ONE FILE A RECORD, EVERY FILE `FILE_BYTES` LONG whatever it holds, so that neither a size nor a name says anything about
what is inside. A record too large for that (more than six times what a market's record measured, see `FILE_BYTES`) is
replaced by its size and digest, inside the seal: nothing outside shows it.

THE KEY. An X25519 public key, 64 characters of hex, from the configuration and bound into the owner's approval of the run.
Every record has a key of its own: a fresh X25519 key agreed with the public one, HKDF-SHA256 over that, then
ChaCha20-Poly1305. The fresh private half is never kept, so what was sealed opens with the private key that belongs to the
public one and with nothing on this machine. Nothing here makes, asks for or stores a private key outside the tests:
`read_log` takes one, and no command calls it.

THE FILE. `HEADER_BYTES` of clear text (the form, the run, the record's number, the whole second it was written in, the SHA-256
of the public key, the record's own fresh public half and the SHA-256 of the whole file before it), then the sealed body. The
header is authenticated with the body: changing either is seen. No market, kind or count is in it.

MADE, THEN WRITTEN. Making a record (`pack`) takes longer the more there is to say; writing one of a fixed size does not. So a
record is made first, with the exact time of that inside, and written later, at a moment that has nothing to do with what is in
it (`blind.Sealer.write`, at the start of the next second). The file's own times are those of the writing.

THE CHAIN. Each header names the file before it, across restarts too: a record altered, taken out of the middle, put in
another place or brought from another run or key is named when the log is read. So is a process that began although the one
before it had recorded no end (stopped hard, or its last records are missing), and one that found fewer records than the run's
last status had counted. WHAT THE CHAIN CANNOT SHOW: whether records are missing at the very end of a log (the run's last
status counts them, and `read_log` always closes with the number to hold against it), and a log rewritten as a whole by
someone who can write here: a public key seals, it does not sign.

WRITTEN WHOLE OR NOT AT ALL: under another name, flushed to the disk, then renamed. A failure raises `SealError`, and the
run ends: it never goes on unrecorded."""
from __future__ import annotations

import hashlib
import json
import os
import re
import zlib

FORM = "kt-blind-log-1"
HEADER_BYTES = 512
TAG_BYTES = 16
FILE_BYTES = 1 << 20                         # a market's whole record measured 0.16 MB (the approved strategy on the handoff's synthetic scenario)
BODY_BYTES = FILE_BYTES - HEADER_BYTES - TAG_BYTES
INFO = b"kalshi-trading sealed observation, form 1"
NAME = re.compile(r"([0-9]{6})\.sealed")
MOST_BYTES = 1 << 27                          # a record unpacks to no more: a whole market's measured 1.4 MB
UNFINISHED = "next.tmp"                       # the one name a record has before it is whole


class SealError(RuntimeError):
    """A sealed record could not be made or written, or the log on disk cannot be continued."""


def _raw(key_hex) -> bytes:
    if not isinstance(key_hex, str) or not re.fullmatch(r"[0-9a-f]{64}", key_hex):
        raise ValueError("it is not 64 characters of 0-9 and a-f")
    return bytes.fromhex(key_hex)


def _point(key_hex) -> bytes:
    raw = _raw(key_hex)
    if raw[31] & 0x80:                       # ignored by X25519: what is sealed to it would name a key its owner does not know
        raise ValueError("it is not in the form in which a public key is written (its last byte is 80 or more)")
    return raw


def _agree(public: bytes) -> tuple[bytes, bytes]:
    """(the record's own fresh public half, what only the holder of the private key can also compute)."""
    from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey, X25519PublicKey
    fresh = X25519PrivateKey.generate()
    return fresh.public_key().public_bytes_raw(), fresh.exchange(X25519PublicKey.from_public_bytes(public))


def _cipher(shared: bytes, ephemeral: bytes, public: bytes):
    from cryptography.hazmat.primitives.ciphers.aead import ChaCha20Poly1305
    from cryptography.hazmat.primitives.hashes import SHA256
    from cryptography.hazmat.primitives.kdf.hkdf import HKDF
    return ChaCha20Poly1305(HKDF(algorithm=SHA256(), length=32, salt=ephemeral + public, info=INFO).derive(shared))


NONCE = bytes(12)                            # one record, one key: no nonce is ever used twice with a key


def key_problem(key_hex) -> str | None:
    """Why nothing can be sealed to this key here, in words; None when it can."""
    try:
        _agree(_point(key_hex))
    except ImportError:
        return "the `cryptography` package is not installed here"
    except ValueError as e:
        return str(e) if str(e).startswith("it is not") else "it is not a usable X25519 public key"
    return None


def key_sha256(key_hex: str) -> str:
    """The SHA-256 of the key's 32 bytes: what a person compares and every record names."""
    return hashlib.sha256(_raw(key_hex)).hexdigest()


def _flush(folder: str) -> None:
    """A new name in a folder is on the disk only once the folder itself is."""
    fd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _names(folder: str) -> dict[int, str]:
    return {int(m.group(1)): n for n in os.listdir(folder) if (m := NAME.fullmatch(n)) and int(m.group(1))}


def _header(data: bytes) -> dict:
    """A file's clear header, or `ValueError`: nothing of it is believed before its body has opened."""
    if len(data) != FILE_BYTES:
        raise ValueError(f"it is {len(data)} bytes long, not {FILE_BYTES}")
    head = json.loads(data[:HEADER_BYTES])
    if not isinstance(head, dict) or head.get("form") != FORM:
        raise ValueError("it is not a record of this form")
    return head


def pack(text: str, brief: dict) -> bytes:
    """What goes into one record: `text` is a JSON object. Too large for a file, `brief` stands in its place with the size and
    digest of what was left out."""
    data = text.encode()
    packed = zlib.compress(data, 6)
    if len(packed) > BODY_BYTES - 8:
        packed = zlib.compress(json.dumps(dict(brief, too_large={"bytes": len(data), "compressed": len(packed),
                                                                 "sha256": hashlib.sha256(data).hexdigest()})).encode(), 6)
    return packed


class SealedLog:
    """The log of one run, for the one process that holds it (`shadow.lock`). Opened on a folder that holds records of an
    earlier process of the same run and key, it goes on after the last of them; on anything else there it is refused."""

    def __init__(self, folder: str, run_id: str, key_hex: str, clock):
        self.folder, self.run_id, self.clock = folder, run_id, clock
        why = key_problem(key_hex)
        if why is not None:
            raise SealError(f"the sealing key cannot be used: {why}")
        self._public, self.key_sha256 = _point(key_hex), key_sha256(key_hex)
        try:
            os.makedirs(folder, mode=0o700, exist_ok=True)
            _flush(os.path.dirname(os.path.abspath(folder)))
            self.count, self.previous = self._goes_on()
        except OSError as e:
            raise SealError(f"the sealed log's folder cannot be used ({type(e).__name__})") from None

    def _goes_on(self) -> tuple[int, str | None]:
        found = _names(self.folder)
        last = len(found)
        if sorted(found) != list(range(1, last + 1)):
            raise SealError("the sealed log on disk has a gap in its numbers: it is not continued")
        if not last:
            return 0, None
        with open(os.path.join(self.folder, found[last]), "rb") as fh:
            data = fh.read(FILE_BYTES + 1)
        try:
            head = _header(data)
        except ValueError:
            raise SealError("the last record of the sealed log on disk is not whole: it is not continued") from None
        if (head.get("run_id"), head.get("number"), head.get("key_sha256")) != (self.run_id, last, self.key_sha256):
            raise SealError("the sealed log on disk is of another run or key: it is not continued")
        return last, hashlib.sha256(data).hexdigest()

    def add(self, packed: bytes) -> None:
        """Seal one record (`pack` made it) and write it, under the next number."""
        number = self.count + 1
        ephemeral, shared = _agree(self._public)
        head = json.dumps(dict(form=FORM, run_id=self.run_id, number=number, written_at_s=int(self.clock()) // 1000, key_sha256=self.key_sha256,
                               ephemeral=ephemeral.hex(), previous=self.previous), sort_keys=True).encode().ljust(HEADER_BYTES)
        body = (len(packed).to_bytes(8, "big") + packed).ljust(BODY_BYTES, b"\0")
        if len(head) != HEADER_BYTES or len(body) != BODY_BYTES:
            raise SealError("a sealed record does not have its fixed size")
        whole = head + _cipher(shared, ephemeral, self._public).encrypt(NONCE, body, head)
        try:
            self._write(f"{number:06d}.sealed", whole)
            self.count, self.previous = number, hashlib.sha256(whole).hexdigest()     # it has its name: the next one takes the next
            _flush(self.folder)
        except OSError as e:
            raise SealError(f"a sealed record could not be written ({type(e).__name__})") from None

    def _write(self, name: str, whole: bytes) -> None:
        path, tmp = os.path.join(self.folder, name), os.path.join(self.folder, UNFINISHED)
        if os.path.lexists(path):
            raise FileExistsError(path)
        if os.path.lexists(tmp):                                 # of a process that was stopped hard while it wrote: never whole
            os.unlink(tmp)
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        try:
            with os.fdopen(fd, "wb") as fh:
                fh.write(whole)
                fh.flush()
                os.fsync(fh.fileno())
            os.rename(tmp, path)
        except OSError:
            if os.path.lexists(tmp):
                os.unlink(tmp)
            raise


def _unpack(body: bytes) -> dict:
    """What `pack` made. Bounded: whoever has the public key can seal something of their own here."""
    plain = zlib.decompressobj()
    data = plain.decompress(body[8:8 + int.from_bytes(body[:8], "big")], MOST_BYTES)
    if not plain.eof or plain.unused_data:
        raise ValueError("it does not end where it says, or is larger than any record")
    record = json.loads(data)
    if not isinstance(record, dict):
        raise ValueError("it is not a record")
    return record


def read_log(folder: str, private_hex: str, run_id: str | None = None):
    """Open a sealed log with the private key: yields (name, record or None, problem or None) in the order of the numbers,
    and names what is missing, altered, out of its place, of another run or key, or foreign to the folder, and where a process
    ended without its last record. Last, always, the number of its last record: records taken away from the end leave no gap, and
    only that number, held against the one the run's own status gave, shows them. FOR THE COMPARISON AFTER RESEARCH'S READ, on another machine: no command calls this, and the
    key has no place on the server. `run_id`: default, the folder's own name."""
    from cryptography.exceptions import InvalidTag
    from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey, X25519PublicKey
    private = X25519PrivateKey.from_private_bytes(_raw(private_hex))
    public = private.public_key().public_bytes_raw()
    key, run_id = hashlib.sha256(public).hexdigest(), run_id or os.path.basename(os.path.abspath(folder)).removesuffix(".sealed")
    found, previous, last = _names(folder), None, 0
    running: bool | None = False                                 # whether a process of the run is under way at this place of the log; None: not known
    for other in sorted(set(os.listdir(folder)) - set(found.values())):
        yield other, None, "not a record of this log"
    for number in sorted(found):
        name, record = found[number], None
        if number > last + 1:
            previous = running = None
            yield f"{last + 1:06d}.sealed" + (f" to {number - 1:06d}.sealed" if number > last + 2 else ""), None, "missing"
        last = number
        try:
            with open(os.path.join(folder, name), "rb") as fh:
                data = fh.read(FILE_BYTES + 1)
        except OSError as e:
            previous = running = None
            yield name, None, f"cannot be read ({type(e).__name__})"
            continue
        before, previous, problems = previous, hashlib.sha256(data).hexdigest(), []
        try:
            head = _header(data)
            if head.get("key_sha256") != key:
                raise ValueError("sealed to another key")
            ephemeral = _point(head.get("ephemeral"))
            body = _cipher(private.exchange(X25519PublicKey.from_public_bytes(ephemeral)), ephemeral, public).decrypt(NONCE, data[HEADER_BYTES:], data[:HEADER_BYTES])
            record = dict(_unpack(body), written_at_s=head["written_at_s"])
        except InvalidTag:
            problems.append("altered: it does not open")
        except (ValueError, TypeError, KeyError, RecursionError, zlib.error) as e:
            problems.append(f"altered or foreign: {str(e)[:200] or type(e).__name__}")
        else:
            if head.get("run_id") != run_id:
                problems.append("of another run")
            if head.get("number") != number:
                problems.append(f"out of its place: it was sealed as record {head.get('number')}")
            if head.get("previous") != before:
                problems.append("it does not follow the record before it")
            if "too_large" in record:
                problems.append("too large for a file: only its size and digest were sealed")
            begins, before_it = record.get("kind") == "start", record.get("records_before")
            counted = before_it.get("counted") if isinstance(before_it, dict) else None
            if begins and isinstance(counted, int) and counted > number - 1:
                problems.append(f"the run had sealed {counted} records before this process began, and {number - 1} were here")
            if begins and running:
                problems.append("a process began here, and the one before it recorded no end: it was stopped hard, or its last records are missing. "
                                "What it had not sealed yet is lost")
            elif not begins and running is False:
                problems.append("no process had begun here: a beginning is missing")
        running = None if record is None else record.get("kind") != "end"
        yield name, record, "; ".join(problems) or None
    yield "the end of the log", None, (
        "the last record is no end record: the process was stopped hard, or what came after is missing. " if running is not False or not found else "") + (
        f"The last record here is number {last}: compare it with `records_sealed`, as `kt shadow status` gave it when the run was over")
