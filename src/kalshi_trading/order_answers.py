"""What the exchange answered to an order, kept as it came, for the owner alone.

Before this (finding N10), an order the exchange refused left only its status number behind ("HTTP 400"): the answer's
code and text, which say why, were dropped, and so was an acknowledgement the client could not read. With one real
attempt to make, the owner could not have told an unfunded balance from a closed market.

Now every answer to an order is appended to `order-answers.jsonl`, next to the ledger of the process that sent it: the
HTTP status, the exchange's own error code and text, and a bounded copy of the answer's body, with the order's own
client order id and market. An order that got no answer (a timeout, a broken connection) gets a line saying so. The file
is made 0600 and each line is synced with its folder, as the Stage B witness is (`stage_b_record.witness`).

What is never in it: anything of the request. The key's id, the signature and its timestamp are headers of the request,
which this module is never given. As a second guard the body is searched for the ids of this machine's keys, for PEM
blocks and for fields whose names say they hold a secret, and those are cut out before the line is written.

It is evidence, not state. Nothing reads it to decide anything: the order's record, its reservation, the halt and the
one-attempt rule are the ledger's, as before. A line that cannot be written is counted (`Keeper.failed`) and reported;
it never changes how the order is handled. `prodcheck recover` shows the owner the lines of the attempt (`lines_for`).
"""
from __future__ import annotations

import hashlib
import json
import os
import re

NAME = "order-answers.jsonl"
BODY_MOST = 4096                     # characters of the body kept; its whole length and SHA-256 are kept beside it
CODE_MOST, MESSAGE_MOST, DETAILS_MOST = 80, 160, 300
_PLAIN = re.compile(r"[^A-Za-z0-9 _:.,;()/+=%$#@!?&*'-]")
_PEM = re.compile(r"-----BEGIN [A-Z0-9 ]+-----.*?(?:-----END [A-Z0-9 ]+-----|\Z)", re.S)
_SECRET_FIELD = re.compile(
    r"""(?ix) ( ["']? [a-z0-9_-]* (?:signature|secret|token|password|passwd|private[_-]?key|api[_-]?key|access[_-]?key|authorization|credential)
        [a-z0-9_-]* ["']? \s* [:=] \s* ) ( "(?:[^"\\]|\\.)*" | '[^']*' | [^\s,}\]"']+ )""")
REMOVED = "[removed]"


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
    top-level `msg` alone ("Read `error.code` first and fall back to a top-level `code`"). Never raises: what cannot be
    read is simply not said."""
    try:
        d = json.loads(body)
    except (ValueError, TypeError):
        return dict(code="", message="", details="")
    if not isinstance(d, dict):
        return dict(code="", message="", details="")
    err = d.get("error") if isinstance(d.get("error"), dict) else {}

    def first(*names):
        for src in (err, d):
            for n in names:
                if isinstance(src.get(n), str) and src[n].strip():
                    return src[n]
        return ""
    return dict(code=plain(scrubbed(first("code"), remove), CODE_MOST), message=plain(scrubbed(first("message", "msg"), remove), MESSAGE_MOST),
                details=plain(scrubbed(first("details"), remove), DETAILS_MOST))


def words(status: int, body, remove=()) -> str:
    """`HTTP <status>` with the exchange's code and message where it gave them: what an operator and a ledger's detail
    are shown of a refusal."""
    s = said(body, remove)
    inner = ": ".join(x for x in (s["code"], s["message"]) if x)
    return f"HTTP {status}" + (f" ({inner})" if inner else "")


def scrubbed(text: str, remove=()) -> str:
    """`text` without anything that could be a credential: the given strings (this machine's key ids), PEM blocks, and
    the values of fields whose names say they hold a secret."""
    if not isinstance(text, str):
        return ""
    for r in remove:
        if isinstance(r, str) and len(r) >= 6:
            text = text.replace(r, REMOVED)
    text = _PEM.sub(REMOVED, text)
    return _SECRET_FIELD.sub(lambda m: m.group(1) + '"' + REMOVED + '"', text)


def line(*, at_ms: int, mode: str, client_order_id: str, ticker: str, status: int | None, body: bytes | None,
         no_answer: str = "", remove=()) -> dict:
    """One record of one answer (or of none). `body` as the exchange sent it; only a bounded, scrubbed copy is kept."""
    raw = bytes(body or b"")
    text = scrubbed(raw.decode("utf-8", "replace"), remove)
    s = said(raw, remove) if raw else dict(code="", message="", details="")
    return dict(v=1, at_ms=int(at_ms), mode=str(mode), client_order_id=scrubbed(str(client_order_id), remove)[:80],
                ticker=str(ticker)[:80], http_status=status if isinstance(status, int) else None,
                no_answer=plain(no_answer, 80), code=s["code"], message=s["message"], details=s["details"],
                body=text[:BODY_MOST], body_cut=len(text) > BODY_MOST,
                body_bytes=len(raw), body_sha256=hashlib.sha256(raw).hexdigest() if raw else "")


def append(folder: str, record: dict) -> None:
    """One line, synced with its folder. The file is the owner's alone (0600); one that is a link is never followed."""
    path = os.path.join(folder, NAME)
    data = (json.dumps(record, sort_keys=True, separators=(",", ":"), ensure_ascii=True) + "\n").encode()
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0), 0o600)
    try:
        os.fchmod(fd, 0o600)
        os.write(fd, data)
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
    """Every line, oldest first. Never raises: no file is no line, and a line that does not read as one of these is
    given as `{"unreadable": True}` (a reader of evidence must not fail on it)."""
    try:
        with open(os.path.join(folder, NAME), encoding="utf-8", errors="replace") as fh:
            rows = fh.read().splitlines()
    except OSError:
        return []
    out = []
    for row in rows:
        try:
            rec = json.loads(row)
            out.append(rec if isinstance(rec, dict) and rec.get("v") == 1 else {"unreadable": True})
        except ValueError:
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
        else:
            told = "; ".join(f"{k}: {plain(rec.get(k), DETAILS_MOST)}" for k in ("code", "message", "details") if plain(rec.get(k), DETAILS_MOST))
            what = f"HTTP {int(rec['http_status'])}" + (f"; {told}" if told else "; no code or message in the answer")
        out.append(f"{at}: {what}")
    return out
