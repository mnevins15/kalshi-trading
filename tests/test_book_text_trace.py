"""Prompt 26, item 2: the TEXT of a Kalshi message from the wire to the strategy process, hop by hop.

The frozen fill reader (the handoff's e014 tape, inside the strategy process) reads Kalshi's book messages as text, in
one shape. So every hop that carries a message is tested here for one thing: the text handed on is the text received,
character for character, and a message that cannot be carried whole is not carried at all.

  hop 1  the wire -> `WsClient.recv`       the bytes of a text message (its fragments joined), decoded as strict UTF-8
                                           and nothing else: no trimming, no newline or Unicode normalization, no BOM
                                           removed. A message that is not UTF-8 raises; a binary message is not text.
  hop 2  the reader's thread -> the inbox  the 5 pm screen hands on the SAME text or discards the WHOLE message; a
                                           message that cannot be decoded ends that connection and is never delivered.
  hop 3  the pump -> the run's record      `SeriesRun.on_raw` keeps the same text object, in memory only, with its
                                           receipt stamp and connection number; nothing of it is written to disk.
  hop 4  the record -> the strategy process  one JSON line out and parsed back there; shown equal, message for
                                           message, by the two digests (`client.text_digest`, `worker.text_digest`).
  hop 5  `pilot_run.frozen_simulation`     compares the digests after every simulation; without equal digests the
                                           launch criteria give the frozen reader's reading no credit (`qualify.judge`).
  replay the scripted rehearsal venue      plays a scenario's stream as it is; the one change it can make, renumbering
                                           after its own answer to a request for fresh books, replaces the digits of
                                           the sequence number and nothing else.

NOT here: what the frozen reader then makes of each text shape (tests/test_book_text_private.py, on the approved frozen
code), and Kalshi's real wire format, which no offline test can show (docs/LAUNCH_CRITERIA.md says what is not known).

Every text is invented. `STANDIN` below is a STAND-IN strategy process for CI, where the frozen code is absent: it
speaks the real line protocol and answers a `simulate` with the REAL worker's digest function (loaded from the
repository's worker.py) of the texts as they arrived in ITS process. It runs no frozen code and fills nothing."""
from __future__ import annotations

import base64
import hashlib
import json
import socket
import struct
import sys
import threading
import time
import types

import pytest
import qkit
from kit import BASE, NS, T0, Hand, listing
from test_pump import reader, said
from test_worker_transport import Unit, hello

from kalshi_trading import fivepm, qualify
from kalshi_trading.modes import pilot_run, series, standin
from kalshi_trading.modes import series_rehearsal as sr
from kalshi_trading.strategy_a import client, live, pump, roll, worker
from kalshi_trading.strategy_a.wsclient import GUID, WsClient

A = f"{standin.SERIES}-A"
STAMP = 1_795_000_000_000                          # made up
COMPACT = ('{"type":"orderbook_delta","sid":2,"seq":7,"msg":{"market_ticker":"' + A + '","market_id":"made-up","clock":7,'
           '"price_dollars":"0.4600","delta_fp":"-1.00","side":"yes","ts_ms":%d},"sending_ts_ms":%d}' % (STAMP, STAMP + 15))
SNAPSHOT = ('{"type":"orderbook_snapshot","sid":2,"seq":6,"msg":{"market_ticker":"' + A + '","market_id":"made-up","clock":6,'
            '"yes_dollars_fp":[["0.4600","40.00"]],"no_dollars_fp":[["0.4800","40.00"]]},"sending_ts_ms":%d}' % STAMP)

# What might stand on the wire, as bytes. Each is valid UTF-8; what each decodes to is the only thing that may go on.
WIRE = {
    "compact, as the frozen reader reads it": COMPACT.encode(),
    "a compact snapshot": SNAPSHOT.encode(),
    "the same message spaced": json.dumps(json.loads(COMPACT)).encode(),
    "keys in another order": json.dumps(dict(reversed(list(json.loads(COMPACT).items()))), separators=(",", ":")).encode(),
    "tabs, CR LF and trailing blanks": b'{\r\n\t"type" : "orderbook_delta",\r\n\t"sid":2, "seq":8,\r\n "msg":{"market_ticker":"SYN-A"}\r\n}  \r\n',
    "a line feed inside the message": b'{"type":"orderbook_delta","sid":2,\n"seq":9,"msg":{}}',
    "a byte-order mark first": b"\xef\xbb\xbf" + COMPACT.encode(),
    "escapes kept as written": b'{"type":"orderbook_delta","note":"caf\\u00e9 \\"x\\" \\/ \\ud83d\\ude00 \\n","n":1.0,"e":1E+2,"z":-0}',
    "non-ASCII as itself": '{"type":"orderbook_delta","note":"caf\u00e9 \U0001f600 \u2028\u00a0\u0301e"}'.encode(),
    "a lone escaped surrogate": b'{"type":"orderbook_delta","note":"\\ud83d"}',
    "an escaped NUL and a raw DEL": b'{"type":"orderbook_delta","note":"\\u0000\x7f"}',
    "a key twice and a number too long for a float": b'{"type":"orderbook_delta","seq":1,"seq":2,"big":123456789012345678901234567890.5}',
    "not JSON at all": b"<<< not json >>>",
    "an empty message": b"",
    "a snapshot of more than 64 KiB": ('{"type":"orderbook_snapshot","sid":2,"seq":10,"msg":{"market_ticker":"' + A + '","yes_dollars_fp":['
                                       + ",".join('["0.%04d","%d.00"]' % (i % 10000, i) for i in range(6000)) + "]}}").encode(),
}
NOT_UTF8 = {
    "a byte that is never UTF-8": b"\xff" + COMPACT.encode(),
    "a character cut short at the end": COMPACT.encode() + "\u00e9".encode()[:1],
    "an overlong encoding": b'{"note":"\xc0\xaf"}',
    "a surrogate encoded as itself": b'{"note":"\xed\xa0\xbd"}',
}


# ------------------------------------------------------------------------------------------------ a scripted server
def _serve(sock, steps):
    """A scripted WebSocket server on one end of a socket pair: the opening handshake, then `steps`."""
    buf = b""
    while b"\r\n\r\n" not in buf:
        buf += sock.recv(4096)
    key = [ln.split(": ", 1)[1] for ln in buf.decode().split("\r\n") if ln.lower().startswith("sec-websocket-key")][0]
    accept = base64.b64encode(hashlib.sha1((key + GUID).encode()).digest()).decode()
    sock.sendall(f"HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Accept: {accept}\r\n\r\n".encode())

    def frame(op, data, fin=True):
        n = len(data)
        size = bytes([n]) if n < 126 else (bytes([126]) + struct.pack(">H", n) if n < 65536 else bytes([127]) + struct.pack(">Q", n))
        sock.sendall(bytes([(0x80 if fin else 0) | op]) + size + data)
    for step in steps:
        step(frame, sock)


def whole(payload: bytes):
    return lambda frame, sock: frame(0x1, payload)


def in_fragments(payload: bytes, size: int, ping_between: bool = False):
    """The message in fragments of `size` bytes (a multi-byte character is cut wherever a boundary falls), with a
    ping between two of them when asked (a control frame may stand inside a fragmented message: RFC 6455 5.4)."""
    def step(frame, sock):
        parts = [payload[i:i + size] for i in range(0, len(payload), size)] or [b""]
        for i, part in enumerate(parts):
            frame(0x1 if i == 0 else 0x0, part, fin=i == len(parts) - 1)
            if ping_between and i == 0 and len(parts) > 1:
                frame(0x9, b"hi")
    return step


def connection(steps, hold: threading.Event | None = None):
    """A real `WsClient` on a socket pair whose far end plays `steps` and then stays up until `hold` is set."""
    a, b = socket.socketpair()
    a.settimeout(5)
    b.settimeout(5)

    def play():
        try:
            _serve(b, steps)
        except OSError:
            return                                             # the client ended the connection first (a test of exactly that)
        if hold is not None:
            hold.wait(20)
    threading.Thread(target=play, daemon=True).start()
    ws = WsClient("example.invalid", "/trade-api/ws/v2", sock=a)
    ws.far_end = b                                             # stays open as long as the client: its pong to a late ping has somewhere to go
    return ws


# ------------------------------------------------------------------------------------------------ hop 1: the wire
@pytest.mark.parametrize("name", list(WIRE))
def test_a_text_message_is_its_bytes_decoded_as_utf8_and_nothing_else_however_it_was_framed(name):
    payload = WIRE[name]
    ways = [whole(payload)]
    if len(payload) < 4000:
        ways += [in_fragments(payload, 1), in_fragments(payload, 3, ping_between=True), in_fragments(payload, 7)]
    else:
        ways += [in_fragments(payload, 50_000), in_fragments(payload, 70_001, ping_between=True)]
    ws = connection(ways + [whole(b'{"end":true}')])
    for _ in ways:
        text = ws.recv(5)
        assert text == payload.decode("utf-8"), name          # exactly the decoding: nothing trimmed, joined, mapped or removed
        assert text.encode("utf-8") == payload                 # ... so the wire's bytes can be had back from it
    assert ws.recv(5) == '{"end":true}'                        # and each message ended where it ended: none ran into the next
    ws.close()


def test_what_a_decoder_might_have_tidied_is_still_there():
    """The same property, said of the particular things a "helpful" reader would change."""
    ws = connection([whole(WIRE[k]) for k in ("a byte-order mark first", "tabs, CR LF and trailing blanks", "escapes kept as written",
                                              "non-ASCII as itself", "the same message spaced", "an empty message")])
    bom, blanks, escapes, plain, spaced, empty = (ws.recv(5) for _ in range(6))
    assert bom[0] == "\ufeff" and bom[1:] == COMPACT                                # a byte-order mark is a character of the text, not removed
    assert blanks.startswith("{\r\n\t") and blanks.endswith("}  \r\n")           # no strip, no newline translation
    assert "\\u00e9" in escapes and "\\ud83d\\ude00" in escapes and '1E+2' in escapes and "\u00e9" not in escapes     # escapes are not resolved
    assert "\u00e9" in plain and "\\u" not in plain and "\u0301e" in plain         # nor made: no Unicode normalization either
    assert spaced == json.dumps(json.loads(COMPACT)) and '"market_ticker": "' in spaced and spaced != COMPACT
    assert empty == ""
    ws.close()


@pytest.mark.parametrize("name", list(NOT_UTF8))
def test_a_message_that_is_not_utf8_raises_and_is_never_handed_on_as_some_other_text(name):
    ws = connection([whole(WIRE["compact, as the frozen reader reads it"]), whole(NOT_UTF8[name])])
    assert ws.recv(5) == COMPACT
    with pytest.raises(UnicodeDecodeError):
        ws.recv(5)
    ws.close()


def test_a_binary_message_is_not_text_and_is_not_delivered():
    ws = connection([lambda frame, sock: frame(0x2, COMPACT.encode()), whole(b'{"after":1}')])
    assert ws.recv(5) == '{"after":1}'                         # the binary message went nowhere; a lost numbered message shows as a break
    ws.close()


# ------------------------------------------------------------------------------------------------ hop 2: the reader's thread
def test_the_readers_thread_hands_on_the_same_text_or_discards_the_whole_message():
    policy = fivepm.Policy()
    protected = COMPACT.replace(A, "KXBTCD-27JAN0517-T97249.99")                  # a strike of a protected 5 pm event (made up)
    texts = [WIRE[k].decode() for k in WIRE if len(WIRE[k]) < 4000]
    assert all(policy.message(t) is t for t in texts) and policy.message(protected) is None      # the screen itself: the same object, or nothing

    class Scripted:
        def __init__(self, *script):
            self.script, self.closed = list(script), False

        def send_text(self, text):
            pass

        def ping(self):
            pass

        pongs = 0

        def recv(self, timeout=None):
            if not self.script:
                raise OSError("the script is used up")
            return self.script.pop(0)

        def close(self):
            self.closed = True
    r, inbox, _waits, _opened = reader([Scripted(*texts[:3], protected, *texts[3:])])
    r.screen = policy.message
    r.run()
    got = [payload for kind, _gen, payload in said(inbox) if kind == "raw"]
    assert len(got) == len(texts) and all(g is t for g, t in zip(got, texts, strict=True))     # the very objects, in order; the protected one gone whole
    assert r.screened_out == 1 and policy.counts["messages_discarded"] == 2        # (once asked directly above, once by the reader)


@pytest.mark.parametrize("name", list(NOT_UTF8))
def test_an_undecodable_message_ends_that_connection_and_nothing_of_it_arrives(name):
    hold = threading.Event()
    ws = connection([whole(SNAPSHOT.encode()), whole(NOT_UTF8[name]), whole(COMPACT.encode())], hold)
    r, inbox, _waits, _opened = reader([ws])
    r.run()
    hold.set()
    events = said(inbox)
    assert [(kind, payload) for kind, _gen, payload in events if kind in ("raw", "closed")] == [
        ("raw", SNAPSHOT), ("closed", "unreadable message (UnicodeDecodeError)")]   # not the bad message, and nothing after it on that connection
    assert not ws.open


# ------------------------------------------------------------------------------------------------ hop 3: the run's record
class NoDecision:
    """Stands where the run stands for the pump, so that deciding a second (which is not what is traced here) does
    nothing. Every message still goes through the REAL `SeriesRun.on_raw`."""

    def __init__(self, run):
        self.run, self.hub = run, run.hub

    def on_raw(self, *a, **kw):
        self.run.on_raw(*a, **kw)

    def tick(self, now_ms):
        pass


def a_run(clock, sim="a frozen simulation is asked for"):
    run = series.SeriesRun(core=standin.ScriptedCore(), view=None, hub=live.RawHub(options_required=False), clock=clock,
                           series=roll.Series(standin.SERIES), phase="observe", sim=sim)
    return run


def begin(run, at_s: int = T0) -> None:
    run.on_listing(listing((A, at_s, at_s + 900)), at_s * NS + 1, 1)
    run._begin_listed(at_s)                                    # the run's own beginning of a listed market
    assert list(run.live) == [A]


def test_the_run_keeps_the_text_object_it_was_given_only_for_a_market_it_follows_and_only_kalshis_stream():
    run = a_run(Hand())
    early = WIRE["compact, as the frozen reader reads it"].decode()
    run.on_raw("kalshi", early, BASE + 5, conn=1, wall_ns=BASE + 5)
    assert run.record == []                                    # no market begun: nothing to read, nothing kept
    begin(run)
    texts = [WIRE[k].decode() for k in WIRE]
    for i, t in enumerate(texts):
        run.on_raw("kalshi", t, BASE + 10, conn=1 + i // 6, wall_ns=BASE + 99)       # the same receipt stamp each time: the hub makes them rise
    run.on_raw("coinbase", '{"type":"match","price":"1"}', BASE + 11, conn=1)
    run.on_raw("kalshi_rest", listing((A, T0, T0 + 900)), BASE + 12, conn=1)
    assert len(run.record) == len(texts) and all(row[3] is t for row, t in zip(run.record, texts, strict=True))
    stamps = [row[0] for row in run.record]
    assert stamps == sorted(set(stamps)) and stamps[0] >= BASE + 10 and all(row[1] == BASE + 99 for row in run.record)
    assert [row[2] for row in run.record] == [1 + i // 6 for i in range(len(texts))]
    # with no simulation asked for (a run that makes no frozen ledger) nothing is kept at all
    bare = a_run(Hand(), sim=None)
    begin(bare)
    bare.on_raw("kalshi", early, BASE + 20, conn=1)
    assert bare.record == []


def test_nothing_of_kalshis_stream_is_written_to_a_file_by_the_run():
    """The record is the engine's memory. `SeriesRun` has no file handle of its own for it: a market's report carries
    counts and the frozen ledger, never a message (the sink below is what a run writes its reports with)."""
    written = []
    run = series.SeriesRun(core=standin.ScriptedCore(), view=None, hub=live.RawHub(options_required=False), clock=Hand(),
                           series=roll.Series(standin.SERIES), phase="observe", sim="asked for", sink=written.append)
    begin(run)
    marker = COMPACT.replace("made-up", "a-marker-that-must-not-be-written")
    run.on_raw("kalshi", marker, BASE + 10, conn=1)
    assert run.record[0][3] is marker and written == []
    with open(series.__file__) as fh:
        src = fh.read()
    assert "self.record" in src and not [ln for ln in src.splitlines() if "self.record" in ln and ("write(" in ln or "dump(" in ln)]


# ------------------------------------------------------------------------------------------------ hops 4 and 5: the strategy process
STANDIN = r'''
import importlib.util, json, sys
hello, worker_py, behaviour = json.loads(sys.argv[1]), sys.argv[2], sys.argv[3]
spec = importlib.util.spec_from_file_location("the_real_worker", worker_py)
w = importlib.util.module_from_spec(spec)
spec.loader.exec_module(w)
print(json.dumps({"hello": hello}), flush=True)
for line in sys.stdin:
    req = json.loads(line)
    if req["op"] == "close":
        print(json.dumps({"ok": True}), flush=True)
        break
    texts = [e[3] for e in req["ws"]]
    arrived = [len(t) for t in texts]
    if behaviour == "reserialize":               # a "harmless" tidy-up: each message parsed and written out again
        texts = [json.dumps(json.loads(t)) if t.startswith("{") and "\\ud83d\"" not in t else t for t in texts]
    if behaviour == "strip":
        texts = [t.strip() for t in texts]
    if behaviour == "drop-last":
        texts = texts[:-1]
    if behaviour == "swap":
        texts[0], texts[1] = texts[1], texts[0]
    answer = {"fills": {t: [] for t in req["orders"]}, "tape": {}, "book": {}, "text": w.text_digest(texts), "arrived": arrived}
    if behaviour == "silent":
        del answer["text"]
    print(json.dumps(answer), flush=True)
'''


@pytest.fixture
def process(tmp_path):
    made = []

    def make(behaviour: str = "faithful"):
        folder = tmp_path / "artifact"
        folder.mkdir(exist_ok=True)
        script = tmp_path / f"standin_{len(made)}.py"
        script.write_text(STANDIN)
        sub = tmp_path / f"unit{len(made)}"
        sub.mkdir()
        u = Unit(sub, hello(folder), command=[sys.executable, "-I", str(script), json.dumps(hello(folder)), worker.__file__, behaviour])
        made.append(u)
        return types.SimpleNamespace(worker=client.Worker(str(folder), socket_path=u.path))
    yield make
    for u in made:
        u.close()


MARKET = {"ticker": A, "open_ts": T0 * 1000, "close_ts": (T0 + 900) * 1000}


def record_of(texts) -> list:
    return [[BASE + i, BASE + i, 1, t] for i, t in enumerate(texts)]


def test_the_strategy_process_receives_every_text_exactly_and_the_digests_say_so(process):
    texts = [WIRE[k].decode() for k in WIRE] + ["a lone surrogate \ud83d as a character", "\x00\x01\x1f", "line\nfeed", "\u2028\u2029"]
    strategy = process()
    out = pilot_run.frozen_simulation(strategy, record_of(texts), MARKET, [])
    assert out.text == {"messages": len(texts), "same_as_received": True}
    # the answer's own account of what arrived there: as many messages, each as long as it was sent
    answer = strategy.worker.request({"op": "simulate", "ws": record_of(texts), "orders": {A: []}, "markets": {A: [0, 1]}})
    assert answer["arrived"] == [len(t) for t in texts] and answer["text"] == client.text_digest(texts) == worker.text_digest(texts)
    strategy.worker.close()


@pytest.mark.parametrize("behaviour, same", [("reserialize", False), ("strip", False), ("drop-last", False), ("swap", False), ("silent", None)])
def test_a_process_that_changed_dropped_or_reordered_a_text_or_gives_no_digest_gets_no_credit(process, behaviour, same):
    texts = [WIRE[k].decode() for k in ("compact, as the frozen reader reads it", "the same message spaced", "tabs, CR LF and trailing blanks")]
    strategy = process(behaviour)
    out = pilot_run.frozen_simulation(strategy, record_of(texts), MARKET, [])
    assert out.text == {"messages": 3, "same_as_received": same}
    strategy.worker.close()
    # ... and the launch criteria then give the frozen reader's reading of that market no credit, though it says every second was readable
    for phase in ("observe", "paper"):
        m = qkit.qualified({"ticker": "KXBTC15M-Q", "phase": phase, "open_ts": T0 * 1000, "close_ts": (T0 + 900) * 1000}, text=out.text)
        assert m["qualification"]["frozen_book"]["readable"] == 898 and m["qualification"]["frozen_book"]["text"] == out.text
        faults = qualify.judge(m, phase)
        assert [part for part, _ in faults] == ["book"], faults
        assert ("the digests differ" if same is False else "the strategy process gave no digest of it") in faults[0][1]
    whole = qkit.qualified({"ticker": "KXBTC15M-Q", "phase": "observe", "open_ts": T0 * 1000, "close_ts": (T0 + 900) * 1000})
    assert qualify.judge(whole, "observe") == []               # the same market with the text shown equal lacks nothing


def test_the_digest_tells_any_two_sequences_of_texts_apart():
    d = client.text_digest
    assert d(["a\nb", "c"]) != d(["a", "b\nc"]) != d(["a\nb\nc"])               # where a message ends is part of it
    assert d(["ab", ""]) != d(["a", "b"]) != d(["", "ab"]) and d([]) != d([""])
    assert d([COMPACT]) != d([COMPACT + " "]) != d([" " + COMPACT]) and d([COMPACT, SNAPSHOT]) != d([SNAPSHOT, COMPACT])
    assert d(["\ud83d"]) == worker.text_digest(["\ud83d"]) and d(["\ud83d"]) != d(["\ufffd"])     # a lone surrogate is itself, not a replacement
    assert d(t for t in [COMPACT]) == d([COMPACT]) == worker.text_digest([COMPACT])
    assert d([COMPACT])["messages"] == 1 and len(d([COMPACT])["sha256"]) == 64


# ------------------------------------------------------------------------------------------------ every hop at once
def test_bytes_on_a_real_connection_reach_the_strategy_process_unchanged_through_every_hop(process):
    names = [k for k in WIRE if k != "an empty message"]
    payloads = [WIRE[k] for k in names]
    protected = COMPACT.replace(A, "KXBTCD-27JAN0517-T97249.99").encode()
    hold = threading.Event()
    steps = []
    for i, p in enumerate(payloads):
        steps.append(whole(p) if i % 3 == 0 or len(p) > 4000 else in_fragments(p, 5 if i % 3 == 1 else 11, ping_between=i % 2 == 0))
        if i == 4:
            steps.append(whole(protected))                     # a message the 5 pm screen must discard whole
    mono0 = time.monotonic_ns()
    clock = pump.SteadyClock(wall_ns=lambda: BASE + time.monotonic_ns() - mono0)
    run = a_run(clock)
    begin(run)
    p = pump.Pump(NoDecision(run), clock)
    opened = []

    def opener():
        if opened:
            raise OSError("one connection only (the test's)")
        opened.append(1)
        return connection(steps, hold)
    src = p.add_reader("kalshi", opener, stream="kalshi")
    policy = fivepm.Policy()
    p.screen("kalshi", policy.message)
    halt = threading.Event()
    loop = threading.Thread(target=p.run_forever, args=(halt,), daemon=True)
    loop.start()
    deadline = time.monotonic() + 20
    while len(run.record) < len(payloads) and time.monotonic() < deadline:
        time.sleep(0.01)
    halt.set()
    hold.set()
    loop.join(5)
    assert not loop.is_alive() and not src.is_alive()
    kept = [row[3] for row in run.record]
    assert [t.encode("utf-8") for t in kept] == payloads       # the wire's bytes, message for message, in order; the protected one absent
    assert src.screened_out == 1 and policy.counts["messages_discarded"] == 1
    assert [row[0] for row in run.record] == sorted({row[0] for row in run.record}) and {row[2] for row in run.record} == {1}
    strategy = process()
    out = pilot_run.frozen_simulation(strategy, run.record, MARKET, [])
    assert out.text == {"messages": len(payloads), "same_as_received": True}
    answer = strategy.worker.request({"op": "simulate", "ws": run.record, "orders": {A: []}, "markets": {A: [0, 1]}})
    assert answer["arrived"] == [len(b.decode()) for b in payloads] and answer["text"] == client.text_digest(b.decode() for b in payloads)
    strategy.worker.close()


# ------------------------------------------------------------------------------------------------ replay: the scripted venue
def test_the_scripted_rehearsal_venue_plays_a_text_as_it_is_and_renumbering_changes_the_digits_of_the_number_only():
    for text in (COMPACT, json.dumps(json.loads(COMPACT)), WIRE["tabs, CR LF and trailing blanks"].decode()):
        m = sr.NUMBERED.search(text[:240])
        assert m is not None
        for shift in (1, 3, 1000):                             # what `Play.put` does to a message numbered after its own answer
            moved = text[:m.start(2)] + str(int(m.group(2)) + shift) + text[m.end(2):]
            assert moved[:m.start(2)] == text[:m.start(2)] and moved.endswith(text[m.end(2):])
            assert json.loads(moved) == {**json.loads(text), "seq": json.loads(text)["seq"] + shift}
    with open(sr.__file__) as fh:
        src = fh.read()
    # the splice above is the only place the venue rebuilds a scenario's message, and it is the code's own line
    assert src.count("payload = payload[:m.start(2)] + str(int(m.group(2)) + shift) + payload[m.end(2):]") == 1
    assert "json.dumps(json.loads(payload" not in src and "json.loads(payload)" not in src
