"""What the exchange answered to an order, kept as it came, for the owner alone.

Before this (finding N10), an order the exchange refused left only its status number behind ("HTTP 400"): the answer's
code and text, which say why, were dropped, and so was an acknowledgement the client could not read. With one real
attempt to make, the owner could not have told an unfunded balance from a closed market.

Now every answer to an order is appended to `order-answers.jsonl`, next to the ledger of the process that sent it: the
HTTP status, the exchange's own error code and text, and a bounded copy of the answer's body, with the order's own
client order id and market. An order that got no answer (a timeout, a broken connection) gets a line saying so. The file
is made 0600 and each line is synced with its folder, as the Stage B witness is (`stage_b_record.witness`).

What this module is never given: the request's headers, which are where the key's id, the signature and its timestamp
are. Of the order itself a line holds the client order id and the market, which say which order it is about. As a second
guard, should an answer ever repeat a credential, it is searched before its line is written, for the ids of this
machine's keys, PEM blocks, fields whose names say they hold a secret, and any unbroken run of 80 or more characters
such as a signature or a token is made of; what is found is cut out (`scrubbed`, `cleaned`). That guard is no proof, and
the file is the owner's alone for that reason too.

It is evidence, not state. Nothing reads it to decide anything: the order's record, its reservation, the halt and the
one-attempt rule are the ledger's, as before. A line that cannot be written is counted (`Keeper.failed`) and reported;
it never changes how the order is handled. `prodcheck recover` shows the owner the lines of the attempt (`lines_for`).
"""
from __future__ import annotations

import errno
import hashlib
import json
import os
import re
import stat

NAME = "order-answers.jsonl"
BODY_MOST = 4096                     # characters of the body kept; its whole length and SHA-256 are kept beside it
READ_MOST = 65_536                   # bytes of an answer that are looked at: an answer to an order is a few hundred
CODE_MOST, MESSAGE_MOST, DETAILS_MOST = 80, 160, 300
DEPTH_MOST = 12                      # levels of an answer that are looked at one by one; a documented one has two
_PLAIN = re.compile(r"[^A-Za-z0-9 _:.,;()/+=%$#@!?&*'-]")
REMOVED = "[removed]"
# What could be a credential, in any text. Each pattern reads a text once, whatever it holds: this runs while an order's
# answer is being judged, so an odd answer must not hold that up.
_PEM = re.compile(r"-----BEGIN[A-Za-z0-9 %+]{1,60}-----.*?(?:-----END[A-Za-z0-9 %+]{1,60}-----|\Z)", re.S)
_RUN_OF = r"A-Za-z0-9+/=_%\\.~-"
_LONG_RUN = re.compile(rf"(?<![{_RUN_OF}])[{_RUN_OF}]{{80,}}")
_BEARER = re.compile(r"(?i)\b(bearer)\s{1,8}[^\s,;\"'}\]]{8,}")
_NAME = re.compile(r"[A-Za-z0-9_-]+(?: key\b)?", re.I)
_SECRET_NAMES = ("signature", "secret", "token", "password", "passwd", "passphrase", "privatekey", "apikey", "accesskey",
                 "keyid", "authorization", "credential", "cookie")
_THEN = re.compile(r"""(?:%22|%27|["'\\]){0,8}\s{0,8}(?:[:=]|%3[AaDd])\s{0,8}""")
_VALUE = re.compile(r'''"(?:[^"\\]|\\.)*(?:"|\Z)|'[^']*(?:'|\Z)|\[[^\]]*(?:\]|\Z)|\{[^}]*(?:\}|\Z)|[^,;}\]&\r\n]*''', re.S)


def plain(text, most: int) -> str:
    """Text of the exchange made safe to show on a terminal and to keep in a ledger's detail: printable ASCII of a
    small set, everything else a "?", cut to `most` characters. "" for anything that is not text."""
    if not isinstance(text, str):
        return ""
    return _PLAIN.sub("?", text.strip())[:most]


def said(body, remove=()) -> dict:
    """The exchange's own words in an error answer: its code, message and details, each without anything that could be a
    credential (`scrubbed`), made plain and bounded; "" where the answer has none that can be read. The documentation
    gives three shapes: `{"error": {"code", "message", "details"}}`, the same three fields at the top level, and a
    top-level `msg` alone ("Read `error.code` first and fall back to a top-level `code`"). Never raises, whatever the
    answer is (no JSON, nested without end, far too long): what cannot be read is simply not said."""
    try:
        if len(body) > READ_MOST:
            return dict(code="", message="", details="")
        d = json.loads(body)
        err = d["error"] if isinstance(d.get("error"), dict) else {}

        def first(*names):
            for src in (err, d):
                for n in names:
                    if isinstance(src.get(n), str) and src[n].strip():
                        return src[n]
            return ""
        return dict(code=plain(scrubbed(first("code"), remove), CODE_MOST), message=plain(scrubbed(first("message", "msg"), remove), MESSAGE_MOST),
                    details=plain(scrubbed(first("details"), remove), DETAILS_MOST))
    except Exception:  # noqa: BLE001 - it is shown beside the order's outcome and must never become part of it
        return dict(code="", message="", details="")


def words(status: int, body, remove=()) -> str:
    """`HTTP <status>` with the exchange's code and message where it gave them: what an operator and a ledger's detail
    are shown of a refusal. Never raises, as `said`."""
    s = said(body, remove)
    inner = ": ".join(x for x in (s["code"], s["message"]) if x)
    return f"HTTP {status}" + (f" ({inner})" if inner else "")


def _secretive(name: str) -> bool:
    """Whether a field's name says that it holds a secret: `api_key`, `KALSHI-ACCESS-SIGNATURE`, `API key`."""
    n = re.sub("[^a-z0-9]", "", name.lower())
    return any(w in n for w in _SECRET_NAMES)


def scrubbed(text, remove=()) -> str:
    """`text` without anything that could be a credential: the given strings (this machine's key ids, in any letter
    case), PEM blocks, the whole value of a field whose name says it holds a secret (quoted, a list, or unquoted up to
    the next comma, bracket or line end), what follows "Bearer", and any run of 80 or more characters without a break.
    It cuts out too much rather than too little. "" for anything that is not text."""
    if not isinstance(text, str):
        return ""
    for r in remove:
        if isinstance(r, str) and len(r) >= 6:
            text = re.sub(re.escape(r), REMOVED, text, flags=re.I)
    text = _PEM.sub(REMOVED, text)
    out, at = [], 0
    for m in _NAME.finditer(text):
        if m.start() < at or not _secretive(m.group()):
            continue
        then = _THEN.match(text, m.end())
        if then is None:
            continue
        out += [text[at:then.end()], '"' + REMOVED + '"']
        at = _VALUE.match(text, then.end()).end()
    text = "".join(out) + text[at:]
    return _LONG_RUN.sub(REMOVED, _BEARER.sub(lambda m: m.group(1) + " " + REMOVED, text))


def cleaned(value, remove=(), depth: int = 0) -> tuple[object, bool]:
    """An answer that was read as JSON, without anything that could be a credential: (the value, whether anything was
    cut out). Here a name and its value are what the JSON says they are, however the text wrote them (escaped letters,
    quotes inside a string, a list)."""
    if isinstance(value, str):
        text = scrubbed(value, remove)
        return text, text != value
    if isinstance(value, (dict, list)) and depth >= DEPTH_MOST:
        return "[deeper than is kept]", True
    if isinstance(value, dict):
        out, cut = {}, False
        for k, v in value.items():
            name, a = cleaned(k, remove, depth + 1)
            v, b = (REMOVED, True) if _secretive(k) else cleaned(v, remove, depth + 1)
            out[name], cut = v, cut or a or b
        return out, cut
    if isinstance(value, list):
        rows = [cleaned(v, remove, depth + 1) for v in value]
        return [v for v, _c in rows], any(c for _v, c in rows)
    return value, False


def _kept(raw: bytes, remove) -> tuple[str, bool]:
    """(the answer's text as it is kept, whether anything was cut out of it). An answer with nothing to cut out is kept
    as it came, letter by letter."""
    text = raw[:READ_MOST].decode("utf-8", "replace")
    cut = False
    if len(raw) <= READ_MOST:
        try:
            value, cut = cleaned(json.loads(text), remove)
            if cut:
                text = json.dumps(value, separators=(",", ":"), ensure_ascii=False)
        except (ValueError, RecursionError):
            pass                                         # not JSON, or nested without end: looked at as text
    clean = scrubbed(text, remove)
    return clean, cut or clean != text


def line(*, at_ms: int, mode: str, client_order_id: str, ticker: str, status: int | None, body: bytes | None,
         no_answer: str = "", remove=()) -> dict:
    """One record of one answer (or of none). `body` as the exchange sent it: a bounded copy is kept, as it came unless
    something that could be a credential was cut out of it (`body_scrubbed`)."""
    raw = bytes(body or b"")
    text, cut_out = _kept(raw, remove)
    s = said(raw, remove)
    return dict(v=1, at_ms=int(at_ms), mode=str(mode), client_order_id=scrubbed(str(client_order_id), remove)[:80],
                ticker=str(ticker)[:80], http_status=status if isinstance(status, int) else None,
                no_answer=plain(no_answer, 80), code=s["code"], message=s["message"], details=s["details"],
                body=text[:BODY_MOST], body_cut=len(text) > BODY_MOST or len(raw) > READ_MOST, body_scrubbed=cut_out,
                body_bytes=len(raw), body_sha256=hashlib.sha256(raw).hexdigest() if raw else "")


def _plain(path: str, flags: int) -> int:
    """The file, opened: a plain file or an error, at once. A link is never followed, and a pipe of that name is never
    waited for (opened as a plain file is, it holds whoever opens it until somebody opens its other end)."""
    fd = os.open(path, flags | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, 0o600)
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        os.close(fd)
        raise OSError(errno.EINVAL, "not a plain file", path)
    return fd


def append(folder: str, record: dict) -> None:
    """One whole line, synced with its folder, or an error and no line. The file is the owner's alone (0600) and a plain
    one (`_plain`). Part of a line (a disk that is nearly full) is taken off again: it could not be read, and the next
    line would be written onto it. That takes bytes off the END of the file, so it needs one writer at a time. Two
    ledgers with a lock each write here, Stage B's and the pilot's, and what keeps them apart is their order: the pilot
    is armed only on Stage B's stored proof, which is stored after the answer to Stage B's only order was written."""
    path = os.path.join(folder, NAME)
    data = (json.dumps(record, sort_keys=True, separators=(",", ":"), ensure_ascii=True) + "\n").encode()
    fd = _plain(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND)
    try:
        os.fchmod(fd, 0o600)
        wrote = os.write(fd, data)
        if wrote != len(data):
            os.ftruncate(fd, os.fstat(fd).st_size - wrote)
            raise OSError(errno.ENOSPC, "only part of the line could be written", path)
        os.fsync(fd)
    finally:
        os.close(fd)
    dfd = os.open(folder, os.O_RDONLY)
    try:
        os.fsync(dfd)
    finally:
        os.close(dfd)


class Keeper:
    """The client's hook (`KalshiClient.keep_order_answers`): called once for each answer to an order and for each order
    that got none. It never raises: a line that cannot be written is counted in `failed` (the error's type only), and the
    order goes on exactly as it would have."""

    def __init__(self, folder: str, *, mode: str, now):
        self.folder, self.mode, self.now = str(folder), str(mode), now
        self.kept, self.failed = 0, []

    def __call__(self, *, client_order_id, ticker, status, body, no_answer="", remove=()) -> None:
        try:
            append(self.folder, line(at_ms=self.now(), mode=self.mode, client_order_id=client_order_id, ticker=ticker,
                                     status=status, body=body, no_answer=no_answer, remove=remove))
            self.kept += 1
        except Exception as e:  # noqa: BLE001 - evidence only: it must never change what becomes of the order
            self.failed.append(type(e).__name__)

    def summary(self) -> dict:
        return dict(kept=self.kept, failed=list(self.failed), file=os.path.join(self.folder, NAME))


def keep_beside(ledger, api, *, mode: str):
    """Have `api` hand the answers to its orders to a keeper that writes beside `ledger`'s own file. None, and nothing
    is kept, where the client has no such hook (a stand-in exchange of the tests and rehearsals) or the ledger is not a
    file (one held in memory): there is then no owner's folder to write into."""
    try:
        path = getattr(ledger, "path", None)
        if not hasattr(api, "keep_order_answers") or not isinstance(path, str) or not os.path.isfile(path):
            return None
        keeper = Keeper(os.path.dirname(os.path.abspath(path)), mode=mode, now=ledger.now)
        api.keep_order_answers(keeper)
        return keeper
    except Exception:  # noqa: BLE001 - evidence only: an order's path is never broken for want of it
        return None


def entries(folder: str) -> list[dict]:
    """Every line, oldest first. Never raises and never waits: no file is no line, and a file that is not a plain one or
    cannot be read, like a line that does not read as one of these, is given as `{"unreadable": True}` (a reader of
    evidence must not fail on it)."""
    try:
        with open(_plain(os.path.join(folder, NAME), os.O_RDONLY), encoding="utf-8", errors="replace") as fh:
            rows = fh.read().splitlines()
    except FileNotFoundError:
        return []
    except OSError:
        return [{"unreadable": True}]
    out = []
    for row in rows:
        try:
            rec = json.loads(row)
            out.append(rec if isinstance(rec, dict) and rec.get("v") == 1 and isinstance(rec.get("client_order_id"), str) else {"unreadable": True})
        except (ValueError, RecursionError):
            out.append({"unreadable": True})
    return out


def lines_for(folder: str, client_order_ids) -> list[str]:
    """For the owner's screen: one plain line per kept answer to these orders, without any id and without the body."""
    from datetime import datetime, timezone
    want, out = set(client_order_ids), []
    for rec in entries(folder):
        if rec.get("unreadable") or rec.get("client_order_id") not in want:
            continue
        try:
            at = datetime.fromtimestamp(int(rec["at_ms"]) / 1000, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
        except (KeyError, TypeError, ValueError, OverflowError, OSError):
            at = "time not read"
        if rec.get("http_status") is None:
            what = "no answer came back (" + (plain(rec.get("no_answer"), 80) or "no reason kept") + ")"
        elif type(rec["http_status"]) is not int:
            what = "this line's status cannot be read"
        else:
            told = "; ".join(f"{k}: {plain(rec.get(k), DETAILS_MOST)}" for k in ("code", "message", "details") if plain(rec.get(k), DETAILS_MOST))
            what = f"HTTP {rec['http_status']}" + (f"; {told}" if told else "; no code or message in the answer")
        out.append(f"{at}: {what}")
    return out
