"""What the exchange answers to an order is kept as it came, for the owner alone (finding N10).

The build before this one kept only the status number of a refusal ("HTTP 400"): the exchange's own code and words,
which say why, were dropped, and so was an acknowledgement the client could not read. Here: every answer to an order,
and every order that got none, is one line in `order-answers.jsonl` beside the ledger of the process that sent it
(0600, synced); the refusal's code and message are shown to the operator and kept in the order's detail; and NOTHING
else changes: which answers count as refused, rate limited or unknown, the order's record, its reservation, the halt,
the one attempt and the rule that nothing is ever sent again.

Three layers: the module on its own; the client on scripted answers; Stage B as its owner runs it (the real CLI on the
migrated layout, real clients signed by made-up keys, the strict stand-in for Kalshi). Offline: no credential is real
and no request leaves the process."""
import json
import os
import resource
import stat
import threading
import time

import pytest

import test_account_reads as tar
import test_client as tc
from test_prodcheck_review import DATA, EXEC, SECRET, Host
from kalshi_trading import kalshi_client as kc, ledger as L, order_answers as oa
from kalshi_trading.exchange import AmbiguousSubmit, RateLimited, Rejected

ORDER = "/portfolio/events/orders"
NESTED = {"error": {"code": "insufficient_balance", "message": "The account's balance on the market's exchange shard does not cover the order.",
                    "details": "Reduce the order, cancel resting orders, or fund the shard."}}
TOP = {"code": "insufficient_shard_balance", "message": "never funded here", "details": "API orders are not funded automatically. Fund the exchange index."}
MARK_KEY, MARK_SIG, MARK_PEM = "MARKER-KEY-ID-0001", "MARKERSIG0001==", "MARKERPEMBODY0001"


def j(obj) -> bytes:
    return json.dumps(obj).encode()


# ------------------------------------------------------------------------------------------------- the module on its own
@pytest.mark.parametrize("body,code,message,details", [
    (j(NESTED), "insufficient_balance", "The account's balance on the market's exchange shard does not cover the order.", "Reduce the order, cancel resting orders, or fund the shard."),
    (j(TOP), "insufficient_shard_balance", "never funded here", "API orders are not funded automatically. Fund the exchange index."),
    (j({"msg": "a third shape: a message alone"}), "", "a third shape: a message alone", ""),
    (j({"error": {"code": "TRADING_BLOCKED"}}), "TRADING_BLOCKED", "", ""),                              # codes are kept as sent: upper case too
    (j({"error": {"code": "insufficient_scope:_write::trade_required"}}), "insufficient_scope:_write::trade_required", "", ""),
    (j({"error": {"code": 7, "message": ["no"]}, "code": "fallback_code"}), "fallback_code", "", ""),   # "fall back to a top-level code"
    (b"oops, not JSON", "", "", ""), (b"", "", "", ""), (b"[1, 2]", "", "", ""), (b"null", "", "", ""), (j({"error": "text"}), "", "", ""),
])
def test_the_exchanges_own_words_are_read_from_each_documented_shape(body, code, message, details):
    assert oa.said(body) == dict(code=code, message=message, details=details)


def test_what_is_shown_is_plain_and_bounded_whatever_the_exchange_sent():
    nasty = {"error": {"code": "x\x1b[31m{}\"\\\n" + "c " * 250, "message": "m\r\n\t\x00<script>" + "é" * 500, "details": "d " * 2500}}
    s = oa.said(j(nasty))
    assert len(s["code"]) == oa.CODE_MOST and len(s["message"]) == oa.MESSAGE_MOST and len(s["details"]) == oa.DETAILS_MOST
    for text in (*s.values(), oa.words(400, j(nasty))):
        assert text.isascii() and text.isprintable() and not set(text) & set('{}"\\\x1b')
    assert oa.words(400, j(NESTED)) == "HTTP 400 (insufficient_balance: The account's balance on the market's exchange shard does not cover the order.)"
    assert oa.words(404, j(TOP)) == "HTTP 404 (insufficient_shard_balance: never funded here)"
    assert oa.words(400, b"{}") == "HTTP 400" and oa.words(503, b"<html>") == "HTTP 503"


def test_nothing_that_could_be_a_credential_is_kept_or_shown():
    body = j({"error": {"code": "invalid_signature", "message": f"bad signature for key {MARK_KEY}", "details": f"api_key: {MARK_SIG}"},
              "signature": MARK_SIG, "KALSHI-ACCESS-SIGNATURE": MARK_SIG, "access_token": MARK_SIG, "note": "kept as it is",
              "pem": f"-----BEGIN PRIVATE KEY-----\n{MARK_PEM}\n-----END PRIVATE KEY-----"})
    rec = oa.line(at_ms=1, mode="prodcheck", client_order_id="kt-1", ticker="T", status=401, body=body, remove=(MARK_KEY,))
    text = json.dumps(rec)
    assert MARK_KEY not in text and MARK_SIG not in text and MARK_PEM not in text
    assert rec["code"] == "invalid_signature" and "kept as it is" in rec["body"] and oa.REMOVED in rec["body"]
    assert rec["body_bytes"] == len(body) and len(rec["body_sha256"]) == 64       # the whole answer's size and hash, not its content
    shown = oa.words(401, body, (MARK_KEY,))
    assert MARK_KEY not in shown and MARK_SIG not in shown and shown.startswith("HTTP 401 (invalid_signature: bad signature for key")


def test_a_long_answer_is_kept_cut_with_its_whole_length_and_hash():
    body = j({"error": {"code": "invalid_order"}, "pad": "words " * 4_000})
    rec = oa.line(at_ms=1, mode="pilot", client_order_id="kt-1", ticker="T", status=400, body=body)
    assert len(rec["body"]) == oa.BODY_MOST and rec["body_cut"] is True and rec["body_bytes"] == len(body) and rec["code"] == "invalid_order"
    assert rec["body_scrubbed"] is False and body.decode().startswith(rec["body"]) and len(json.dumps(rec)) < 6000


def test_an_answer_with_nothing_to_cut_out_is_kept_letter_by_letter():
    for body in (b'{ "order_id" : "b7c1b2f0-1111-4222-8333-123456789abc",\n  "fill_count":"1.00", "average_fill_price": "0.1500", "ts_ms": 1767225600000 }',
                 j(NESTED), b"<html>a page where the order's answer should be</html>", b"", j({"error": {"code": "INCORRECT_API_KEY_SIGNATURE"}})):
        rec = oa.line(at_ms=1, mode="prodcheck", client_order_id="kt-1", ticker="T", status=201, body=body, remove=(MARK_KEY,))
        assert (rec["body"], rec["body_cut"], rec["body_scrubbed"]) == (body.decode(), False, False)


LONG_SIG = "kZ9+/aB3" * 11                                                 # 88 characters, as an ed25519 signature is in base64
SHAPES = {
    "a key id in another letter case": {"message": f"unknown key {MARK_KEY.lower()} and {MARK_KEY.title()}"},
    "a value of two words": {"message": f"Authorization: Bearer {MARK_SIG}"},
    "two words, the field in a header list": {"headers": [f"KALSHI-ACCESS-SIGNATURE: v1 {MARK_SIG}", "Accept: application/json"]},
    "a field of a text that is itself JSON": {"message": 'got {"signature": "%s", "ok": true}' % MARK_SIG},
    "the same, its quotes escaped once more": {"message": 'got {\\"signature\\": \\"%s\\"} here' % MARK_SIG},
    "a list for a value": {"KALSHI-ACCESS-SIGNATURE": [MARK_SIG, MARK_SIG], "x": "kept"},
    "an object for a value": {"credentials": {"id": MARK_SIG, "more": [MARK_SIG]}, "x": "kept"},
    "a list inside a text": {"message": f"headers were {{'KALSHI-ACCESS-SIGNATURE': ['{MARK_SIG}', 'b']}}"},
    "url-encoded": {"message": f"retry with ?signature%3D{MARK_SIG}&x=1 or access_key={MARK_SIG}&y=2"},
    "url-encoded json": {"message": f"%7B%22api_key%22%3A%22{MARK_SIG}%22%7D"},
    "two words for a name": {"message": f"API key: {MARK_SIG}; Private key = {MARK_SIG}"},
    "no field at all: a signature's length": {"message": f"got {LONG_SIG} instead"},
    "bearer without a field": {"message": "sent Bearer MARKERSIG0001abc"},
    "a name of the answer itself": {MARK_KEY: 1},
    "a key that is cut in two by nothing": {"message": f"x{MARK_KEY}y"},
}


@pytest.mark.parametrize("shape", SHAPES)
@pytest.mark.parametrize("wrap", ["json", "json in the error", "text", "broken json"])
def test_no_shape_of_a_credential_gets_through(shape, wrap):
    doc = SHAPES[shape]
    body = {"json": j(doc), "json in the error": j({"error": {"code": "c", **doc}}), "text": ("upstream said: " + json.dumps(doc)).encode(),
            "broken json": j({"note": "cut", **doc})[:-1]}[wrap]
    rec = oa.line(at_ms=1, mode="prodcheck", client_order_id="kt-1", ticker="T", status=401, body=body, remove=(MARK_KEY,))
    everything = json.dumps(rec) + oa.words(401, body, (MARK_KEY,)) + json.dumps(oa.said(body, (MARK_KEY,)))
    low = everything.lower()
    assert MARK_KEY.lower() not in low and "markersig0001" not in low and LONG_SIG not in everything and LONG_SIG[:40] not in everything
    assert rec["body_scrubbed"] is True and oa.REMOVED in rec["body"] and rec["body_bytes"] == len(body)


def test_escaped_letters_do_not_hide_a_field_or_a_key():
    body = ('{"\\u0073ignature": "%s", "message": "key \\u004dARKER-KEY-ID-0001 is unknown", "message2": "ok"}' % MARK_SIG).encode()
    assert b"signature" not in body and MARK_KEY.encode() not in body          # as sent, neither can be seen in the text
    rec = oa.line(at_ms=1, mode="prodcheck", client_order_id="kt-1", ticker="T", status=401, body=body, remove=(MARK_KEY,))
    assert MARK_SIG not in json.dumps(rec) and MARK_KEY not in json.dumps(rec) and '"message2":"ok"' in rec["body"]


N64 = 65_536
ODD = {
    "one letter": b"a" * N64, "a name without end": b"token" * (N64 // 5), "names and no values": b"token:," * (N64 // 7), "quotes": b'"' * N64,
    "backslashes": b'token:"' + b"\\" * N64, "open lists": b"token=[" * (N64 // 7), "pem heads": b"-----BEGIN AAAAAAAAAAAAAAAAAAAA" * (N64 // 31),
    "runs just too short": (b"a" * 79 + b" ") * (N64 // 80), "percent": b"%22" * (N64 // 3), "fields": j([{"token": "x"}] * 4000),
    "nested lists": b"[" * 32_000 + b"]" * 32_000, "nested objects": b'{"error":' * 20_000 + b"1" + b"}" * 20_000,
    "16 MB": b'{"error": {"code": "x"}, "pad": "' + b"ab " * 5_500_000 + b'"}', "not text": bytes(range(256)) * 256}


@pytest.mark.parametrize("odd", ODD)
def test_an_odd_answer_neither_holds_the_order_up_nor_raises(odd):
    """The pattern this replaced read such a text again from every letter of it: 2.8 s for 8,000 letters, some nine
    minutes for 64 KB, in the order's own path; and an answer nested without end raised out of it."""
    began = time.perf_counter()
    rec = oa.line(at_ms=1, mode="prodcheck", client_order_id="kt-1", ticker="T", status=400, body=ODD[odd], remove=(MARK_KEY, "OTHER-KEY-0002"))
    shown = oa.words(400, ODD[odd], (MARK_KEY,))
    assert time.perf_counter() - began < 2.0
    assert shown.startswith("HTTP 400") and len(rec["body"]) <= oa.BODY_MOST and rec["body_bytes"] == len(ODD[odd]) and len(json.dumps(rec)) < 30_000


def test_the_file_is_the_owners_alone_appended_and_never_a_followed_link(tmp_path):
    folder = str(tmp_path)
    oa.append(folder, oa.line(at_ms=1, mode="prodcheck", client_order_id="kt-1", ticker="T", status=201, body=b'{"order_id":"o1"}'))
    path = tmp_path / oa.NAME
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    os.chmod(path, 0o644)                                                   # widened by hand: the next line narrows it again
    oa.append(folder, oa.line(at_ms=2, mode="prodcheck", client_order_id="kt-2", ticker="T", status=None, body=None, no_answer="TimeoutError"))
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    got = oa.entries(folder)
    assert [(r["client_order_id"], r["http_status"], r["no_answer"]) for r in got] == [("kt-1", 201, ""), ("kt-2", None, "TimeoutError")]
    other = tmp_path / "elsewhere"
    other.mkdir()
    target = tmp_path / "target.txt"
    target.write_text("untouched")
    os.symlink(target, other / oa.NAME)
    with pytest.raises(OSError):
        oa.append(str(other), got[0])
    assert target.read_text() == "untouched"


def without_waiting(pipe, do):
    """`do()` while `pipe` is there, or a failed test after 5 s (never a test that hangs: the one that waits is let go)."""
    got: list = []
    t = threading.Thread(target=lambda: got.append(do()), daemon=True)
    t.start()
    t.join(5)
    if t.is_alive():
        os.close(os.open(pipe, os.O_RDWR | os.O_NONBLOCK))                  # both ends: whichever it waits for is there
        pytest.fail("it waited for the other end of the pipe")
    return got[0]


@pytest.mark.parametrize("read", [False, True], ids=["nobody reads it", "somebody reads it"])
def test_a_pipe_of_that_name_is_not_waited_for_and_gets_nothing(tmp_path, read):
    """Opened as a plain file is, a pipe would have held the order's path, after the order was sent, until somebody read it."""
    os.mkfifo(tmp_path / oa.NAME)
    reader = os.open(tmp_path / oa.NAME, os.O_RDONLY | os.O_NONBLOCK) if read else None
    try:
        k = oa.Keeper(str(tmp_path), mode="prodcheck", now=lambda: 5)
        without_waiting(tmp_path / oa.NAME, lambda: k(client_order_id="kt-1", ticker="T", status=400, body=b"{}"))
        assert (k.kept, k.failed) == (0, ["OSError"])
        if read:
            assert os.read(reader, 1000) == b""
    finally:
        if reader is not None:
            os.close(reader)


@pytest.mark.parametrize("what", ["a pipe", "a link to the real one", "a folder"])
def test_a_reader_says_unreadable_and_neither_waits_nor_follows(tmp_path, what):
    """The lines are shown at the end of `prodcheck recover`: with a pipe of that name it printed its report and never ended."""
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    oa.append(str(elsewhere), oa.line(at_ms=1, mode="prodcheck", client_order_id="kt-1", ticker="T", status=201, body=b"{}"))
    at = tmp_path / oa.NAME
    os.mkfifo(at) if what == "a pipe" else os.symlink(elsewhere / oa.NAME, at) if what.startswith("a link") else at.mkdir()
    assert without_waiting(at, lambda: oa.entries(str(tmp_path))) == [{"unreadable": True}]
    assert oa.lines_for(str(tmp_path), ["kt-1"]) == [] and len(oa.entries(str(elsewhere))) == 1


def test_a_line_of_which_only_part_could_be_written_is_taken_off_again_and_counted(tmp_path):
    """A disk with room for half a line (here: a file that may not grow further). Left there, the half could not be read,
    was counted as kept, and the next line was written onto it and was lost as well."""
    folder, path = str(tmp_path), tmp_path / oa.NAME
    k = oa.Keeper(folder, mode="prodcheck", now=lambda: 5)
    k(client_order_id="kt-1", ticker="T", status=400, body=b"{}")
    first = path.read_bytes()
    soft, hard = resource.getrlimit(resource.RLIMIT_FSIZE)
    resource.setrlimit(resource.RLIMIT_FSIZE, (len(first) + 40, hard))
    try:
        k(client_order_id="kt-2", ticker="T", status=400, body=b"{}")
    finally:
        resource.setrlimit(resource.RLIMIT_FSIZE, (soft, hard))
    assert (k.kept, k.failed) == (1, ["OSError"]) and path.read_bytes() == first
    k(client_order_id="kt-3", ticker="T", status=400, body=b"{}")
    assert [r["client_order_id"] for r in oa.entries(folder)] == ["kt-1", "kt-3"] and k.kept == 2


def test_the_keeper_never_raises_and_counts_what_it_could_not_write(tmp_path):
    missing = oa.Keeper(str(tmp_path / "no-such-folder"), mode="prodcheck", now=lambda: 5)
    missing(client_order_id="kt-1", ticker="T", status=400, body=b"{}")
    assert (missing.kept, missing.failed) == (0, ["FileNotFoundError"])
    (tmp_path / oa.NAME).mkdir()                                            # a folder where the file should be
    blocked = oa.Keeper(str(tmp_path), mode="prodcheck", now=lambda: 5)
    blocked(client_order_id="kt-1", ticker="T", status=400, body=b"{}")
    assert blocked.kept == 0 and len(blocked.failed) == 1
    broken_clock = oa.Keeper(str(tmp_path), mode="prodcheck", now=lambda: 1 / 0)
    broken_clock(client_order_id="kt-1", ticker="T", status=400, body=b"{}")
    assert broken_clock.failed == ["ZeroDivisionError"]


def test_a_line_whose_order_is_no_text_is_unreadable_and_no_other_line_is_lost(tmp_path):
    """Nothing of ours writes one: a damaged or edited file must not end a command that lists the answers of one order."""
    folder = str(tmp_path)
    for odd in (["kt-1"], {"kt-1": 1}, None, 7):
        oa.append(folder, dict(oa.line(at_ms=1, mode="prodcheck", client_order_id="kt-1", ticker="T", status=400, body=b""), client_order_id=odd))
    oa.append(folder, oa.line(at_ms=2, mode="prodcheck", client_order_id="kt-1", ticker="T", status=404, body=j(TOP)))
    assert [e == {"unreadable": True} for e in oa.entries(folder)] == [True] * 4 + [False]


def test_reading_the_file_never_fails_and_the_owners_lines_hold_no_id_and_no_body(tmp_path):
    folder = str(tmp_path)
    assert oa.entries(folder) == [] and oa.lines_for(folder, ["kt-1"]) == []
    oa.append(folder, oa.line(at_ms=1_798_800_000_000, mode="prodcheck", client_order_id="kt-1", ticker="T", status=404, body=j(TOP)))
    oa.append(folder, oa.line(at_ms=1_798_800_001_000, mode="prodcheck", client_order_id="kt-2", ticker="T", status=201, body=b'{"order_id":"ORDER-ID-1"}'))
    oa.append(folder, oa.line(at_ms=1_798_800_002_000, mode="prodcheck", client_order_id="kt-1", ticker="T", status=None, body=None, no_answer="TimeoutError"))
    with open(tmp_path / oa.NAME, "a") as fh:
        fh.write("not a line of this file\n{\"v\": 99}\n" + "[" * 200_000 + "\n")
    assert [bool(r.get("unreadable")) for r in oa.entries(folder)] == [False, False, False, True, True, True]
    mine = oa.lines_for(folder, ["kt-1"])
    assert mine == ["2027-01-01 10:40:00 UTC: HTTP 404; code: insufficient_shard_balance; message: never funded here; "
                    "details: API orders are not funded automatically. Fund the exchange index.",
                    "2027-01-01 10:40:02 UTC: no answer came back (TimeoutError)"]
    for odd_status in ("four hundred", 4.5, [404], True):                    # a line someone edited: shown as what it is, never an error
        oa.append(folder, dict(oa.line(at_ms=1, mode="prodcheck", client_order_id="kt-3", ticker="T", status=400, body=b""), http_status=odd_status))
    assert [x.split(": ", 1)[1] for x in oa.lines_for(folder, ["kt-3"])] == ["this line's status cannot be read"] * 4
    both = " ".join(oa.lines_for(folder, ["kt-1", "kt-2"]))
    assert "kt-1" not in both and "ORDER-ID-1" not in both and "{" not in both and "HTTP 201; no code or message in the answer" in both


# ------------------------------------------------------------------------------------------------- the client
class Kept(list):
    def __call__(self, **kw):
        self.append(kw)


def order_client(responses, keep=None):
    c, tr = tc.client("demo", responses)
    if keep is not None:
        c.keep_order_answers(keep)
    return c, tr


ANSWERS = [
    ((201, b'{"order_id":"o-1","fill_count":"1.00","remaining_count":"0.00","ts_ms":5}'), None),
    ((400, j(NESTED)), Rejected), ((404, j(TOP)), Rejected), ((401, b"{}"), Rejected), ((403, b""), Rejected), ((410, b"gone"), Rejected),
    ((429, j({"error": {"code": "too_many_requests"}})), RateLimited),
    ((409, j({"error": {"code": "market_inactive"}})), AmbiguousSubmit), ((409, j({"error": {"code": "TRADING_BLOCKED"}})), AmbiguousSubmit),
    ((409, j({"error": {"code": "order_in_progress"}})), AmbiguousSubmit), ((408, b""), AmbiguousSubmit), ((500, b"<html>"), AmbiguousSubmit),
    ((503, j({"error": {"code": "service_unavailable"}})), AmbiguousSubmit), ((201, b"not json"), AmbiguousSubmit), ((201, b"{}"), AmbiguousSubmit),
    (TimeoutError("t"), AmbiguousSubmit), (ConnectionResetError("r"), AmbiguousSubmit),
]


def outcome_of(responses, keep=None):
    """How the client judges an answer: the exception's type, its text and what it says was refused (or the order id)."""
    c, tr = order_client(responses, keep)
    try:
        ack = c.create_order(tc.req())
        return ("ack", ack.order_id, ""), len(tr.calls)
    except (Rejected, AmbiguousSubmit) as e:
        return (type(e).__name__, str(e), getattr(e, "refused", "")), len(tr.calls)


@pytest.mark.parametrize("response,exc", ANSWERS)
def test_every_answer_is_handed_over_once_and_judged_exactly_as_without_a_keeper(response, exc):
    plain_result, plain_calls = outcome_of([response])
    kept = Kept()
    result, calls = outcome_of([response], kept)
    assert result == plain_result and calls == plain_calls == 1             # the same judgement, the same single write
    assert result[0] == ("ack" if exc is None else exc.__name__)
    assert len(kept) == 1 and kept[0]["client_order_id"] == "kt-abc" and kept[0]["ticker"] == tc.T and kept[0]["remove"] == ("key-id",)
    if isinstance(response, Exception):
        assert (kept[0]["status"], kept[0]["body"], kept[0]["no_answer"]) == (None, b"", type(response).__name__)
    else:
        assert (kept[0]["status"], kept[0]["body"], kept[0]["no_answer"]) == (response[0], response[1], "")


@pytest.mark.parametrize("status,name,text", [
    (400, "Rejected", "HTTP 400"), (403, "Rejected", "HTTP 403"), (404, "Rejected", "HTTP 404"), (429, "RateLimited", "429 rate limited"),
    (409, "AmbiguousSubmit", "HTTP 409 on submit"), (503, "AmbiguousSubmit", "HTTP 503 on submit"), (201, "AmbiguousSubmit", "unparseable submit response")])
@pytest.mark.parametrize("odd", ["nested objects", "nested lists", "one letter", "16 MB"])
def test_an_odd_answer_is_judged_by_its_status_alone(tmp_path, status, name, text, odd):
    """Found by review: a refusal nested without end raised a RecursionError out of `create_order`, so that the engine took
    an order the exchange had refused for one it knows nothing of (UNKNOWN, halted), where the build before this record
    called it refused."""
    keeper = oa.Keeper(str(tmp_path), mode="prodcheck", now=lambda: 5)
    if (status, odd) == (409, "16 MB"):                                     # a 409's code is read strictly and apart (`_error_code`), however long the rest
        text += " (x)"
    assert outcome_of([(status, ODD[odd])], keeper) == ((name, text, ""), 1)
    assert (keeper.kept, keeper.failed) == (1, []) and oa.entries(str(tmp_path))[0]["http_status"] == status


def test_a_keeper_that_fails_changes_nothing_of_the_order():
    def failing(**kw):
        raise RuntimeError("the disk is gone")
    for response, exc in ANSWERS:
        assert outcome_of([response], failing) == outcome_of([response])


def test_nothing_of_the_request_reaches_the_keeper():
    kept = Kept()
    c, tr = order_client([(400, j(NESTED))], kept)
    with pytest.raises(Rejected):
        c.create_order(tc.req())
    sent_headers = tr.calls[0][3]
    assert sent_headers["KALSHI-ACCESS-SIGNATURE"] == "sig" and set(kept[0]) == {"client_order_id", "ticker", "status", "body", "no_answer", "remove"}
    assert "sig" not in (str(kept[0]["body"]), kept[0]["no_answer"]) and "KALSHI-ACCESS" not in str(kept[0])


def test_a_refusal_says_why_and_its_classes_stay_as_they_were():
    assert outcome_of([(400, j(NESTED))])[0][:2] == ("Rejected", "HTTP 400 (insufficient_balance: The account's balance on the market's exchange shard does not cover the order.)")
    assert outcome_of([(404, j(TOP))])[0][:2] == ("Rejected", "HTTP 404 (insufficient_shard_balance: never funded here)")
    assert outcome_of([(400, b"{}")])[0][:2] == ("Rejected", "HTTP 400")                                   # nothing said: as before
    assert outcome_of([(429, j({"error": {"code": "too_many_requests"}}))])[0][:2] == ("RateLimited", "429 rate limited (too_many_requests)")
    assert outcome_of([(429, b"{}")])[0][:2] == ("RateLimited", "429 rate limited")
    # A 409 is refused only for the three codes `finality.REFUSALS` names, read strictly, exactly as before. Any other
    # code is shown and changes nothing: the outcome is unknown.
    assert outcome_of([(409, j({"error": {"code": "market_inactive"}}))])[0] == ("AmbiguousSubmit", "HTTP 409 on submit (market_inactive)", "market_inactive")
    assert outcome_of([(409, j({"error": {"code": "TRADING_BLOCKED"}}))])[0] == ("AmbiguousSubmit", "HTTP 409 on submit (TRADING_BLOCKED)", "")
    assert outcome_of([(409, j({"code": "market_inactive"}))])[0] == ("AmbiguousSubmit", "HTTP 409 on submit (market_inactive)", "")   # top level: shown, not trusted
    assert outcome_of([(503, j({"error": {"code": "service_unavailable"}}))])[0] == ("AmbiguousSubmit", "HTTP 503 on submit (service_unavailable)", "")
    assert outcome_of([(500, b"<html>")])[0] == ("AmbiguousSubmit", "HTTP 500 on submit", "")
    echo = j({"error": {"code": "bad_request", "message": "no such key key-id here"}})
    assert "key-id" not in outcome_of([(400, echo)])[0][1]                 # this client's own key id is never shown


def test_the_two_key_client_hands_over_the_execution_keys_answers_and_names_both_ids():
    data, _ = tc.client("demo", [], permit=False, gate=False, role="data")
    execution, _tr = tc.client("demo", [(400, j(NESTED))])
    data._key_id = "data-key-id"
    two = kc.TwoKeyClient(data, execution)
    kept = Kept()
    two.keep_order_answers(kept)
    with pytest.raises(Rejected):
        two.create_order(tc.req())
    assert len(kept) == 1 and kept[0]["remove"] == ("key-id", "data-key-id")


def test_no_keeper_is_made_for_a_ledger_in_memory_or_a_client_without_the_hook(tmp_path):
    led = L.Ledger(":memory:")
    c, _tr = tc.client("demo", [])
    assert oa.keep_beside(led, c, mode="pilot") is None and getattr(c, "_order_answers", None) is None
    real = L.Ledger(str(tmp_path / "pilot.db"))
    assert oa.keep_beside(real, object(), mode="pilot") is None
    keeper = oa.keep_beside(real, c, mode="pilot")
    assert keeper is not None and keeper.folder == str(tmp_path) and c._order_answers is keeper
    assert not (tmp_path / oa.NAME).exists()                               # nothing is written until an order is answered

    class Breaks:
        def keep_order_answers(self, keep):
            raise RuntimeError("a hook that fails")

    assert oa.keep_beside(real, Breaks(), mode="pilot") is None            # setting it up can never break an order's path
    two = kc.TwoKeyClient.__new__(kc.TwoKeyClient)                         # a two-key client over stand-ins without the hook:
    two.data, two.execution = object(), object()                           # nothing kept, nothing raised
    assert two.keep_order_answers(keeper) is None


# ------------------------------------------------------------------------------------------------- Stage B, as its owner runs it
@pytest.fixture
def host(tmp_path, monkeypatch):
    return Host(tmp_path, monkeypatch)


def answers(host) -> list[dict]:
    return oa.entries(str(host.new_dir))


def previewed(host, limit="0.15"):
    tar.armed_host(host)
    rc, p = host.preview_now(limit)
    assert rc == 0, p
    return p["approval_phrase"]


def test_a_review_and_a_preview_write_no_answer_file(host):
    rc, out, err = host.review()
    assert rc == 0, out + err
    previewed(host)
    assert answers(host) == [] and not (host.new_dir / oa.NAME).exists()


def test_a_filled_orders_acknowledgement_is_kept_as_it_came(host):
    phrase = previewed(host)
    rc, out, err = host.execute("kt-exec", phrase)
    assert rc == 0, out + err
    [rec] = answers(host)
    row = tar.record(host)
    assert row["intents"] == [L.FILLED] and rec["http_status"] == 201 and rec["mode"] == "prodcheck" and rec["ticker"] == host.T
    ack = json.loads(rec["body"])
    assert ack["order_id"] and rec["client_order_id"].startswith("kt-") and rec["code"] == rec["message"] == ""
    assert stat.S_IMODE((host.new_dir / oa.NAME).stat().st_mode) == 0o600
    shown = json.loads(out[out.index("{"):out.rindex("}") + 1])
    assert shown["exchange_answers"] == {"kept": 1, "file": str(host.new_dir / oa.NAME)}
    assert "THE EXCHANGE REFUSED" not in out and f"kept as it came, for this record's owner alone: {host.new_dir / oa.NAME}" in out
    text = (host.new_dir / oa.NAME).read_text()
    assert DATA not in text and EXEC not in text and "KALSHI-ACCESS" not in text and not SECRET.search(text)


@pytest.mark.parametrize("status,payload,said", [
    (400, NESTED, "HTTP 400 (insufficient_balance: The account's balance on the market's exchange shard does not cover the order.)"),
    (404, TOP, "HTTP 404 (insufficient_shard_balance: never funded here)"),
    (403, {"error": {"code": "TRADING_BLOCKED", "message": "not permitted"}}, "HTTP 403 (TRADING_BLOCKED: not permitted)"),
])
def test_a_refused_order_says_why_on_the_screen_in_the_record_and_in_the_file(host, status, payload, said):
    phrase = previewed(host)
    host.k.raw[("POST", ORDER)] = lambda query: (status, j(payload))
    n = len(host.k.log)
    rc, out, err = host.execute("kt-exec", phrase)
    assert "THE EXCHANGE REFUSED THIS ORDER: " + said in out and "the one attempt is spent" in out, out + err
    assert f"kept as it came, for this record's owner alone: {host.new_dir / oa.NAME}" in out
    row = tar.record(host)
    assert row["intents"] == [L.REJECTED] and row["halted"] is None and row["charged"] == 0 and row["witness"] == 1
    assert [x[2] for x in tar.writes(host, n)] == [ORDER]                   # sent once
    [rec] = answers(host)
    s = oa.said(j(payload))
    assert (rec["http_status"], rec["code"], rec["message"], rec["details"]) == (status, s["code"], s["message"], s["details"])
    # The attempt was made: it is spent, as before, and nothing is sent again.
    host.k.raw.clear()
    rc, _refusal = host.preview_now("0.15")
    assert rc == 2 and [x[2] for x in tar.writes(host, n)] == [ORDER]
    # Later, read-only, the owner is shown what the exchange said: no id, no body, and the report still reads as JSON.
    host.stops(True)
    rc, out, err = host.run("kt-exec", "prodcheck", "recover")
    assert "What the exchange answered when the order was sent" in out and f"HTTP {status}; code: {s['code']}" in out, out + err
    json.loads(out[out.index("{"):out.rindex("}") + 1])
    tail = out[out.index("What the exchange answered"):]
    assert rec["client_order_id"] not in tail and "{" not in tail
    # Something else of that name (a pipe, which a plain opening would wait for): said, and the command ends.
    os.replace(host.new_dir / oa.NAME, host.new_dir / "kept-aside")
    os.mkfifo(host.new_dir / oa.NAME)
    rc2, out, err = without_waiting(host.new_dir / oa.NAME, lambda: host.run("kt-exec", "prodcheck", "recover"))
    assert rc2 == rc and "What the exchange answered" not in out and "1 part(s) of it cannot be read as an answer this engine kept" in out


@pytest.mark.parametrize("status,payload,code", [(409, {"error": {"code": "TRADING_BLOCKED"}}, "TRADING_BLOCKED"),
                                                 (503, {"error": {"code": "service_unavailable"}}, "service_unavailable"),
                                                 (500, None, "")])
def test_an_answer_that_leaves_the_outcome_unknown_is_kept_and_the_order_stays_unknown_and_halted(host, status, payload, code):
    phrase = previewed(host)
    host.k.raw[("POST", ORDER)] = lambda query: (status, j(payload) if payload is not None else b"<html>upstream error</html>")
    n = len(host.k.log)
    rc, out, err = host.execute("kt-exec", phrase)
    assert rc == 3 and "HOW THIS ORDER ENDED IS NOT PROVEN YET" in out, out + err
    row = tar.record(host)
    assert row["intents"] == [L.UNKNOWN] and row["halted"] and row["charged"] > 0       # reserved whole, halted: as before
    assert [x[2] for x in tar.writes(host, n)] == [ORDER]
    [rec] = answers(host)
    assert (rec["http_status"], rec["code"]) == (status, code) and (payload is not None or "upstream error" in rec["body"])
    assert (f"HTTP {status} on submit ({code})" if code else f"HTTP {status} on submit") in out


def test_a_refusal_that_cannot_be_read_is_a_refusal_all_the_same(host):
    phrase = previewed(host)
    host.k.raw[("POST", ORDER)] = lambda query: (400, ODD["nested objects"])
    rc, out, err = host.execute("kt-exec", phrase)
    row = tar.record(host)
    assert rc == 0 and "THE EXCHANGE REFUSED THIS ORDER: HTTP 400\n" in out, out + err
    assert row["intents"] == [L.REJECTED] and row["halted"] is None and row["charged"] == 0 and len(answers(host)) == 1


def test_a_rate_limited_order_is_kept_and_halts_as_before(host):
    phrase = previewed(host)
    host.k.raw[("POST", ORDER)] = lambda query: (429, j({"error": {"code": "too_many_requests", "message": "slow down"}}))
    rc, out, err = host.execute("kt-exec", phrase)
    row = tar.record(host)
    assert rc == 1 and row["intents"] == [L.REJECTED] and "rate_limited" in row["halted"], out + err
    [rec] = answers(host)
    assert (rec["http_status"], rec["code"], rec["message"]) == (429, "too_many_requests", "slow down")


def test_an_acknowledgement_that_cannot_be_read_is_kept_instead_of_dropped(host):
    phrase = previewed(host)
    host.k.raw[("POST", ORDER)] = lambda query: (201, b"<html>a page where the order's answer should be</html>")
    rc, out, err = host.execute("kt-exec", phrase)
    row = tar.record(host)
    assert rc == 3 and row["intents"] == [L.UNKNOWN] and row["halted"], out + err
    [rec] = answers(host)
    assert rec["http_status"] == 201 and "a page where the order's answer should be" in rec["body"] and rec["code"] == ""


def test_a_lost_acknowledgement_leaves_a_line_saying_that_no_answer_came(host):
    phrase = previewed(host)
    host.k.lose_ack_after_create = True
    n = len(host.k.log)
    rc, out, err = host.execute("kt-exec", phrase)
    assert rc == 3, out + err
    row = tar.record(host)
    assert row["intents"] == [L.UNKNOWN] and row["halted"] and [x[2] for x in tar.writes(host, n)] == [ORDER]
    [rec] = answers(host)
    assert (rec["http_status"], rec["no_answer"], rec["body"], rec["body_bytes"]) == (None, "TimeoutError", "", 0)
    host.k.lose_ack_after_create = False
    host.stops(True)
    rc, out, err = host.run("kt-exec", "prodcheck", "recover")
    assert "no answer came back (TimeoutError)" in out, out + err
    assert [x[2] for x in tar.writes(host, n)] == [ORDER]                   # recovery reads; nothing is sent again


def test_an_answer_that_repeats_a_key_id_or_a_signature_is_kept_and_shown_without_them(host):
    phrase = previewed(host)
    host.k.raw[("POST", ORDER)] = lambda query: (401, j({"error": {"code": "INCORRECT_API_KEY_SIGNATURE", "message": f"bad signature for {EXEC} and {DATA}"},
                                                         "signature": MARK_SIG}))
    _rc, out, err = host.execute("kt-exec", phrase)
    text = (host.new_dir / oa.NAME).read_text()
    for where in (text, out, err):
        assert EXEC not in where and DATA not in where and MARK_SIG not in where
    assert "INCORRECT_API_KEY_SIGNATURE" in text and "HTTP 401 (INCORRECT_API_KEY_SIGNATURE: bad signature for" in out
    gc_row = tar.record(host)
    assert gc_row["intents"] == [L.REJECTED]
    led = L.Ledger(str(host.new_db), readonly=True)
    try:
        detail = " ".join(str(r["detail"]) for r in led.intents())
    finally:
        led.close()
    assert EXEC not in detail and DATA not in detail and "INCORRECT_API_KEY_SIGNATURE" in detail


def test_an_answer_file_that_cannot_be_written_changes_nothing_of_the_order(host):
    phrase = previewed(host)
    (host.new_dir / oa.NAME).mkdir()                                        # a folder where the file should be
    n = len(host.k.log)
    rc, out, err = host.execute("kt-exec", phrase)
    assert rc == 0, out + err
    row = tar.record(host)
    assert row["intents"] == [L.FILLED] and row["halted"] is None and row["witness"] == 1 and tar.sbr_proof(host)["proven"] is True
    assert [x[2] for x in tar.writes(host, n)] == [ORDER]
    shown = json.loads(out[out.index("{"):out.rindex("}") + 1])
    assert shown["exchange_answers"]["kept"] == 0 and shown["exchange_answers"]["could_not_be_kept"] == ["IsADirectoryError"]
    assert "one answer could not be written there" in out
