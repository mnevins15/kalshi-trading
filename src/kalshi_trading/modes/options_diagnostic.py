"""`kt feed-check --options-health`: does Deribit's own public API answer this server, and with what the options adapter
needs? READ-ONLY, BOUNDED, and about that venue's two public routes alone: the WebSocket stream of option trades, and
the history over HTTP (a 24-hour start, then the five-minute updates). It counts; it decides nothing. No test, CI job,
service or startup path of this engine opens the venue.

ITS GATE, all of it before anything is opened, and nothing else opens it:
* every STOP switch set, a stated basis for the use, not KT_OFFLINE, no shadow run;
* `series.options_route_check(use="health")`: a switch of its own, `[options_health] enabled = true` with the server's
  region, the owner's permission for diagnostics, and the owner's `deribit` grant for `health` use, naming a region that
  covers the server's and an expiry at most seven days on. Read afresh at every connection, every request and every
  second, as the STOPs are every second. Any part missing REFUSES the whole check: nothing else is attached here that
  could run without it. The feed check's options route has its own switch and use (`[options_diagnostic]`,
  `diagnostic`): neither opens the other.
The adapter's own lock is untouched (`deribit.ENABLED`, `sources.BLOCKED_HOSTS`): observe, paper and pilot runs still
refuse the options input.

WHAT IT IS NOT. No strategy process, model, parity, key, other source or order path is loaded. The trades go to the
adapter's own record (`deribit.attach`, unchanged), in memory, and what it would hand to the rule is dropped. It writes
no file but the feed lock (`shadow.lock`, empty; SQLite may leave empty side files beside the control ledger, opened
read-only). It shows counts, durations, outcomes and error numbers: no price, volatility, trade id, instrument, expiry,
and none of the venue's text (a word for a place is named in this engine's own word). Nothing reads its result.

ONE OUTCOME FOR EACH ROUTE, each from what was seen (`stream_outcome`, `history_outcome`):
  usable for diagnosis only                     for the whole time asked, in time and enough of it. The stream: it brought
                                                every on-screen trade that the history holds for its time, compared up to
                                                60 s before the end (one last read of the history, 30 s before it, asks for
                                                the trades since the last update). The history: no trade number missing,
                                                most trades with the values the frozen screen keeps, and the adapter ready
                                                and healthy at the end
  refused for the place it was asked from       the server SAID so: ONE sentence with a word of refusal, one place, and a
                                                word to or of the asker ("you", "your", "from ..."), which the venue's own
                                                error, a closing message and a text on the stream do not need: they are said
                                                to this asker alone. Or the country-ban number of a common front server
                                                (Cloudflare 1009). An HTTP 5xx, an outage code, a closing message or a text
                                                on the stream that says it will pass, and neither blocks nor denies, is an
                                                outage, region named or not
  refused, no word for a place recognised       any other refusal, a bare 401, 403 or 451 among them: whether the place is
                                                the reason is unknown, and is not guessed. A refusal that only MENTIONS a
                                                place (a legal notice, a link, another sentence) is undetermined, and says so
  rate limited                                  HTTP 429, the venue's own codes for it, or the words for it
  outage or no answer                           no connection, a timeout, TLS, an answer cut off on its way, HTTP 5xx, "try
                                                again" codes, a drop
  incomplete subscription                       never confirmed, confirmed without the channel, trades missed or late
  incompatible data                             an answer not in the shape, or a field not in the form or the unit, the
                                                adapter reads (which), or a request of ours that the venue did not understand
  incomplete history                            the start, an hour, an update or a trade missing, or in hand too late, or an
                                                expiry that what may be read cannot settle
  undetermined                                  too little was seen: silence, only empty answers, nothing to compare the
                                                stream with, a trade number missing, no venue time to hold the clock
                                                against, an early end
Silence, an empty page and a failed connection are never a refusal for a place; an answer is never proof of a right.
A trade number missing (trade_seq, within one instrument) can be a trade the history lacks or a block trade that is
published later; no page found documents that the numbers run without a gap, so neither is concluded from one.

ONE JUDGE for every form in which a server says no (`said`): an HTTP answer, a refused opening of the stream, a closing
message, a message in the data's place. A dropped connection that says none of it is opened again, as a feed's is.

IT ENDS AT ONCE, and opens and asks nothing more, at any refusal, a rate limit or a history it cannot read, at a STOP
lifted, at a permission or a grant that stops holding, where a gate of this engine's own refuses (a closed interval of the
permission, with its reason), and at `MAX_REQUESTS` requests in all. The other route is then judged on what it had shown,
and is never called usable. Nothing is run again by itself.

PROVISIONAL: the words of a refusal and of a place (no page found says how this venue words one), `CLOCK_MS`,
`IV_LOW_PERCENT`, `IV_HIGH_PERCENT`, and the five trades a stream must bring (`feed_check.ENOUGH`). The units of the
index price and of the size are not checked.
"""
from __future__ import annotations

import contextlib
import fcntl
import functools
import html
import json
import os
import re
import signal
import threading
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timezone
from urllib.parse import parse_qsl

from .. import guards, permissions, stopping
from ..strategy_a import deribit, live, pump, wsclient
from ..strategy_a.wsclient import WsClosed, WsRefused
from . import feed_check as fc
from . import series

WHAT = ("OPTIONS HEALTH CHECK: Deribit's two public routes, read-only and bounded. Counts and outcomes only. It runs no strategy, holds no key, "
        "sends no order and qualifies nothing.")
USABLE, PLACE, REFUSED = "usable for diagnosis only", "refused for the place it was asked from", "refused, no word for a place recognised"
RATE, OUTAGE, SUBSCRIPTION = "rate limited", "outage or no answer", "incomplete subscription"
INCOMPATIBLE, HISTORY, UNDETERMINED = "incompatible data", "incomplete history", "undetermined"
OUTCOMES = (USABLE, PLACE, REFUSED, RATE, OUTAGE, SUBSCRIPTION, INCOMPATIBLE, HISTORY, UNDETERMINED)
FINAL = (PLACE, REFUSED, RATE, INCOMPATIBLE)     # said by an answer: asking again cannot help, and nothing more is asked
TIME_UP = "its time was up"

MAX_REQUESTS = deribit.MAX_REQUESTS              # the whole check, every split, every read asked again and every update counted
LAST_READ_S = deribit.POLL_LEAD_MS // 1000       # the last read is asked this long before the end, as an update is before its grid time
CLOCK_MS = 1_000                                 # PROVISIONAL: with the two clocks further apart than this, no timing is judged
IV_LOW_PERCENT = 5.0                             # PROVISIONAL: volatilities that are mostly below this could be either unit
IV_HIGH_PERCENT = 500.0                          # PROVISIONAL: volatilities that are mostly above this are not percent
ZERO, LOW, LIKELY, HIGH = "zero or less", f"1 to {IV_LOW_PERCENT:g}", f"{IV_LOW_PERCENT:g} to {IV_HIGH_PERCENT:g}", f"above {IV_HIGH_PERCENT:g}"
# The venue's own error codes (its error list, read in search excerpts on 1 January 2027), and JSON-RPC's.
OUTAGE_CODES = (10040, 11051, 11094, 13028, -32603)      # retry, system_maintenance, internal_server_error, temporarily_unavailable
REQUEST_CODES = (-32700, -32600, -32601, -32602, 11050)  # not parsed, unknown method, invalid parameters, bad_request
NOT_SUBSCRIBED_CODE = 11052                              # subscribe_error_unsubscribed
REFUSING_CLOSES = (1008, 3000, 3003)                     # closing codes that refuse by themselves: a policy (RFC 6455), unauthorized, forbidden (IANA's list)
CUT_OFF_TIMES = 3                                        # answers cut off on their way: with this many, it is the form and no accident
NOT_SHOWN = ("the right to use the data: an answer is not a permission",
             "that the history is complete, or equal to research's record: only that it held what the stream brought",
             "the units of the index price and of the size",
             "the next hour, another day, or a longer run", "anything about the strategy: no value was computed")


class CheckOver(guards.IsolationError):
    """The check has ended: nothing more is opened or asked."""


# ------------------------------------------------------------------------------------------------ what an answer says
@dataclass(frozen=True)
class Said:
    """What an answer that is not the data asked for says: an outcome, and why, in this engine's own words. `refusal`: it
    refuses and mentions a place, without saying that the place is the asker's: undetermined, and a refusal all the same."""
    outcome: str
    why: str
    refusal: bool = False

    @property
    def final(self) -> bool:
        """Is nothing more asked or opened after it?"""
        return self.refusal or self.outcome in FINAL


CUT_OFF = Said(OUTAGE, "HTTP 200: an answer that was empty, or cut off on its way")


# Every text is read in small letters, one space between words, "_" as a space, "isn't" as "is not" (`_sentences`).
_GAP = r"(?:\ [\w'-]+){0,3}?\ "                           # up to three words between "not" and what is not done
_DENIES = rf"""(?:not|never){_GAP}(?:allowed|permitted|authori[sz]ed|accept(?:ed)?|eligible)
    | (?:do|does|will|can)\ not(?:\ [\w'-]+){{0,2}}?\ (?:allow|permit)
    | unauthori[sz]ed | disallowed | ineligible | restricted | prohibited | bann?ed | blocked | denied | forbidden | refused | rejected"""
_STATES = "|".join(("alabama alaska arizona arkansas california colorado connecticut delaware florida georgia hawaii idaho illinois indiana iowa kansas kentucky louisiana "
                    "maine maryland massachusetts michigan minnesota mississippi missouri montana nebraska nevada new-hampshire new-jersey new-mexico new-york "
                    "north-carolina north-dakota ohio oklahoma oregon pennsylvania rhode-island south-carolina south-dakota tennessee texas utah vermont virginia "
                    "washington wisconsin wyoming").split()).replace("-", r"\ ")
# A word that refuses by itself; and, wider, a word that refuses when it stands in one sentence with a place.
_DENIED = re.compile(rf"\b(?:{_DENIES})\b", re.X)
_REFUSE = re.compile(rf"""\b(?:{_DENIES}
    | (?:not|never|no\ longer|unable\ to){_GAP}(?:available|accessible|supported?|access(?:ed)?|offer(?:ed)?|served?|provided?|open|possible|intended
        |used?|connect|trade|operate|enabled|welcome|on\ (?:the|our)\ list)
    | unavailable | unsupported | disabled | excluded | illegal | unlawful | stopped | suspended | restrict(?:s|ions?)? | prohibits? | bans?
    | block(?:s|ing)? | den(?:y|ies) | forbids? | refuses? | rejects? | geo[- ]?(?:block|restrict)\w*)\b""", re.X)
_PLACE = re.compile(rf"""\b(?:
      (?P<country>countr(?:y|ies)) | (?P<region>regions?) | (?P<jurisdiction>jurisdictions?) | (?P<territory>territor(?:y|ies))
    | (?P<location>(?<!this\ )(?<!that\ )(?<!the\ )(?<!requested\ )(?<!following\ )(?<!new\ )locations?
        | (?<=from\ )this\ location | (?<=in\ )your\ area | (?<=from\ )your\ area | where\ you\ are)
    | (?P<united_states>united\ states | us\ (?:persons?|residents?|citizens?|customers?|clients?|users?|visitors?|traffic|ips?|ip\ address(?:es)?))
    | (?P<state>{_STATES} | (?:in|from)\ your\ state)
    | (?P<geographic>geo[- ]?(?:block|restrict|fenc)\w* | geo(?:graph\w*|[- ]?(?:location|ip|policy))?(?![\w-]))
)\b""", re.X)
_MANY = ("countries", "regions", "jurisdictions", "territories", "locations")     # said of places in general, unless "one of" them
_ONE_OF, _FROM = re.compile(r"\bone of\b.{0,40}$"), re.compile(r"\b(?:from|within)(?: (?:the|this|a|an|your))?(?: \w+)? $")
_ASKER = re.compile(r"\byou(?:r|rs|'re)?\b")
# A rule for everyone, not what became of this asker: "if you are in ...", "you confirm that you are not ...".
_RULE = re.compile(r"""\b(?:(?:if|unless|whether)\ (?:you|your|they|their|the|a|an|any|it)\b(?!\ (?:believe|think|feel|need|want|have|see|would|wish)\b)
    | must | agree | confirm | certify | represent | warrant | declare | acknowledge)\b""", re.X)
_COUNTRY_BAN = re.compile(r"\berror(?: code)?:? ?1009\b")       # Cloudflare: country or region banned, with HTTP 403
_RATE = re.compile(r"""\b(?:too\ many\ (?:[\w-]+\ ){0,2}(?:requests?|connections?|subscriptions?|attempts?|sessions?|messages?)
    | rate[- ]?limit(?:ed|\ (?:(?:was|is|has\ been)\ )?(?:exceeded|reached|hit)) | (?:exceed(?:ed|s|ing)?|over|reached|hit)\ (?:[\w-]+\ ){0,3}rate[- ]?limits?
    | throttled)\b""", re.X)
_PASSING = re.compile(r"\b(?:temporar(?:y|ily)|maintenance|outage|try again|retry|restart(?:ing|ed)?)\b")
_US = re.compile(r"\bU\.\s?S\.(?:\s?A\.)?|\bUSA\b|(?<=\bin )US\b|(?<=\bfrom )US\b|(?<=\bthe )US\b|(?<=\bwithin )US\b|(?<=\()US(?=\))")
_CODE = re.compile(r"<(script|style)\b.*?(?:</\1\s*>|\Z)", re.I | re.S)
_INLINE, _TAG = re.compile(r"</?(?:b|i|em|strong|span|code|small|u|font)\b[^<>]*>", re.I), re.compile(r"<[^<>]*>")   # a link's text stands alone
TEXT_MAX, SENTENCE_MAX = 65_536, 400                      # what is read of an answer's text; a longer run without an end is read in pieces


def _sentences(text: str) -> list[str]:
    """The sentences of an answer's text, as the words above are written. In a page the tags end them and its line breaks
    do not; elsewhere they do. Scripts and styles are taken out before the text is cut to its first `TEXT_MAX`."""
    text = _CODE.sub("\n", text)[:TEXT_MAX]
    if _TAG.search(text):
        text = _TAG.sub("\n", _INLINE.sub(" ", re.sub(r"\s+", " ", text)))
    text = _US.sub("United States", html.unescape(text).replace("_", " ").replace("\u2019", "'")).lower()
    text = re.sub(r"\bwon't\b", "will not", re.sub(r"\bcan(?:'t|not)\b", "can not", text)).replace("n't ", " not ")
    whole = [s for s in (" ".join(s.split()) for s in re.split(r"[\r\n]+|(?<=[.!?;])\s", text)) if s]
    return [p for s in whole for p in ([s] if len(s) <= SENTENCE_MAX else [s[i:i + SENTENCE_MAX] for i in range(0, len(s), 150)])]


def _place(sentences: list[str], to_us: bool) -> tuple[str | None, str]:
    """What the sentences say of a place, the strongest first: "the asker's" (one of them refuses, names one place, and
    speaks to or of whoever asked, or all of it is said to this asker alone: `to_us`), "a place" (one refuses and names
    one, and no more), "mentioned" (a word for a place stands in it); with what was recognised, in words of this engine."""
    found = (None, "")
    for s in sentences:
        if _COUNTRY_BAN.search(s):
            return "the asker's", "the front server's country-ban number, 1009"
        refuses = _REFUSE.search(s) is not None
        for m in _PLACE.finditer(s):
            word, before = m.lastgroup.replace("_", " ").replace("united states", "United States"), s[:m.start()]
            if refuses and (m.group(0) not in _MANY or _ONE_OF.search(before)):
                if (to_us or _ASKER.search(s) or _FROM.search(before)) and not _RULE.search(s):
                    return "the asker's", f"one sentence of it refuses, names a place (\"{word}\") and {'is said to this asker alone' if to_us else 'speaks to the asker'}"
                found = ("a place", word)
            elif found[0] is None and word != "state":
                found = ("mentioned", word)
    return found


def _texts(v) -> list[str]:
    """Every text in a JSON value, each on its own."""
    if isinstance(v, str):
        return [v]
    return [t for x in (v.values() if isinstance(v, dict) else v if isinstance(v, list) else ()) for t in _texts(x)]


def said(status: int | None, body, *, closing: int | None = None, opening: bool = False) -> Said | None:
    """What an answer says when it is not the data asked for. The one judge of them all: an HTTP answer (`status`), an opening
    of the stream that was refused (`opening` too), a closing message (`closing`: its code; `body`: its reason), and a
    message on the stream in the data's place (none of these). None when it says nothing of the kind: a JSON answer
    without an error, a closing that is only a dropped connection, a message without a word that is known here."""
    raw, d, whole = body.decode("utf-8", "replace") if isinstance(body, bytes) else str(body or ""), None, False
    if closing is None:
        try:
            d, whole = json.loads(body), True
        except (ValueError, TypeError, RecursionError):
            pass
    e = d.get("error") if isinstance(d, dict) else None
    if status == 200 and not opening and isinstance(d, dict) and e is None:
        return None
    code, to_us = deribit.error_code(e), whole or status is None        # the venue's own error, its closing reason or a message of its stream
    label = ", ".join([f"HTTP {status}"] * (status is not None) + [f"closing code {closing}"] * (closing is not None) + [f"error {code}"] * (code is not None)
                      ) or ("an error" if e is not None else "a message in the data's place")
    s = _sentences("\n".join(_texts(d)) if whole else raw)
    if status == 429 or deribit.rate_limited(e) or any(_RATE.search(x) or to_us and "rate limit" in x and len(x.split()) <= 3 for x in s):
        return Said(RATE, label)
    (kind, word), denied = _place(s, to_us), any(_DENIED.search(x) for x in s)
    passes, down = not denied and any(_PASSING.search(x) for x in s), status is not None and (status >= 500 or status == 408)
    if kind == "the asker's" and not (passes and (down or status is None or code in OUTAGE_CODES)):
        return Said(PLACE, f"{label}: {word}")
    refused = (Said(REFUSED, f"{label}: a refusal, and no word for a place was recognised in it" + ("" if s else " (it came without a text)")) if kind is None
               else Said(UNDETERMINED, f"{label}: a refusal that mentions a place (\"{word}\") and does not say that it is the asker's: the reason is not known", True))
    if code in OUTAGE_CODES:
        return Said(OUTAGE, label)
    if code == NOT_SUBSCRIBED_CODE:
        return Said(SUBSCRIPTION, label)
    if code in REQUEST_CODES:
        return Said(INCOMPATIBLE, f"{label}: the venue did not understand the request's method or parameters")
    if status is None:
        return (refused if denied else Said(OUTAGE, f"{label}: it says that this will pass") if passes
                else refused if e is not None or closing in REFUSING_CLOSES else None)
    if down:
        return Said(OUTAGE, label)
    if e is None and status < 400:
        if status >= 300:
            return Said(UNDETERMINED, f"{label}: a redirect, which is never followed")
        if denied or kind == "a place":
            return refused
        if opening:
            return Said(INCOMPATIBLE, f"{label}: the opening was answered, and not as a WebSocket")
        if status == 200 and not whole and raw.strip()[:1] in ("", "{", "["):
            return CUT_OFF
        return Said(INCOMPATIBLE, f"{label}: an answer that is not the venue's JSON")
    if e is None and status in (400, 404, 405) and kind != "a place":
        return Said(INCOMPATIBLE, f"{label}: nothing answers at the path, or to the method, asked")
    return refused


# ------------------------------------------------------------------------------------------------ what was seen
def _int(v) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def differing(a: tuple, b: tuple) -> list[str]:
    """The fields in which two copies of one trade differ (`option_record.compared`)."""
    return [f"{name} (two copies of one trade differ)" for name, x, y in zip(deribit.option_record.COMPARED, a, b) if x != y]


class Route:
    """What one route said and brought, each trade once by its id. In memory for the check's own life."""

    def __init__(self):
        self.refusal: Said | None = None                 # the answer that ended the check
        self.failures: Counter = Counter()               # Said -> times: the route can still work after one
        self.bad: Counter = Counter()                    # what is not as the adapter reads it -> times
        self.copies: dict = {}                           # trade id -> (the compared fields, its stamp, a block trade?)
        self.repeated = 0

    def add(self, row) -> str | None:
        """Counts `row`; its id when it is a trade not seen before on this route."""
        why = deribit.option_record.invalid(row)
        if why is None and guards.PROTECTED_START_MS <= row["timestamp"] < guards.PROTECTED_END_MS:
            why = "timestamp (inside the protected window)"
        if why is not None:
            self.bad[why] += 1
            return None
        k, now = str(row["trade_id"]), (deribit.option_record.compared(row), row["timestamp"], deribit.option_record.is_block(row))
        was = self.copies.setdefault(k, now)
        if was is now:
            return k
        self.repeated += was[0] == now[0]
        self.bad.update(differing(was[0], now[0]))
        return None


class Watch:
    """Everything the check counts. `connect` and `get` stand around the transports (the reader's and the poller's
    threads), `observe` is a `pump.Pump` observer and `second` runs once a second (the pump's thread)."""

    def __init__(self, clock, *, ceiling: int, until_s: int):
        self.clock, self.ceiling, self.until_s, self.lock = clock, ceiling, until_s, threading.RLock()     # until_s: when its time is up
        self.feed, self.over = None, None                    # the adapter; why nothing more is asked
        self.gate: str | None = None                         # why a gate of this engine's own refused to open or to ask, once one did
        self.stream, self.history, self.n = Route(), Route(), Counter()
        self.up: list[list] = []                             # [subscribed, ended or None] (ms): when the stream was delivering
        self.lags: list[tuple] = []                          # (receipt - stamp in ms, a block trade?) of each trade of the stream
        self.last_trade_ms: int | None = None                # when the stream's last trade came
        self.still_open: Counter = Counter()                 # "openings" and "requests" under way now
        self.healthy = False                                 # would the adapter's input be relied on, when the time was up?
        self.requests: Counter = Counter()
        self.took: list[int] = []
        self.delays: list[int] = []                          # block_delayed - stamp: how late a Block RFQ trade is published
        self.iv: Counter = Counter()
        self.numbers: dict = {}                              # instrument -> {trade_seq: trade id}, both routes
        self.at_load: dict = {}                              # instrument -> its trade_seqs when the start was complete
        self.offset = None                                   # (least, most) ms the venue's clock is ahead of this machine's
        self.first_ask_ms = self.loaded_s = self.held_up_s = None
        self.ready: dict = {}                                # grid second -> the second at which its update was in hand
        self.spare: list[int] = []                           # how long before its grid time each update due was in hand (s)

    def end(self, why: str) -> None:
        with self.lock:
            self.over = self.over or why

    def _spent(self) -> None:
        self.n["spent"] = 1
        self.end(f"its {self.ceiling} requests were spent")

    def check(self) -> None:
        if self.over is not None:
            raise CheckOver(f"the options health check is over ({self.over}): nothing more is opened or asked")

    def _said(self, name: str, s: Said, *, final: bool = False) -> None:
        with self.lock:
            route = getattr(self, name)
            if final or s.final:
                route.refusal = route.refusal or s
                self.end(f"the {name}: {'a refusal that mentions a place' if s.refusal else s.outcome}")
            else:
                route.failures[s] += 1

    # ---- the transports
    @contextlib.contextmanager
    def _under_way(self, what: str):
        """Counts one of `what` while it lasts: the run can return while one is still open (`pump.Pump.stop` waits a few seconds)."""
        with self.lock:
            self.still_open[what] += 1
        try:
            yield
        finally:
            with self.lock:
                self.still_open[what] -= 1

    def connect(self, real):
        def open_(host, path, headers=None):
            self.n["tried"] += 1
            try:
                with self._under_way("openings"):
                    ws = real(host, path, headers=headers or {})
            except (OSError, WsClosed) as e:
                known = isinstance(e, WsRefused) and e.status is not None     # after an HTTP 4xx the pump opens it no more, whatever it says
                self._said("stream", said(e.status, e.body, opening=True) if known else Said(OUTAGE, f"no connection ({type(e).__name__})"),
                           final=known and 400 <= e.status < 500)
                raise
            self.n["opened"] += 1
            recv = ws.recv

            def heard(timeout=None):
                try:
                    return recv(timeout)
                except WsClosed as e:                        # a closing message can be where the server says why
                    s = None if e.code is None else said(None, e.reason, closing=e.code)
                    if s is not None:
                        self._said("stream", s)
                    raise
            ws.recv = heard
            return ws
        return open_

    def get(self, real):
        def ask(host, path, timeout):
            path_, _, query = path.partition("?")
            method, sent = path_.rpartition("/api/v2/")[2], self.clock()
            with self.lock:
                if sum(self.requests.values()) >= self.ceiling:
                    self._spent()
                    self.check()
                self.requests[method] += 1
                if method == deribit.HISTORY_METHOD and self.first_ask_ms is None:
                    self.first_ask_ms = sent
            try:
                with self._under_way("requests"):
                    status, body = real(host, path, timeout)
            except Exception as e:                           # the adapter fails the window; what the venue did is unknown
                self._said("history", Said(OUTAGE, f"no whole answer ({type(e).__name__})"))
                raise
            got, s = self.clock(), said(status, body)
            with self.lock:
                self.took.append(got - sent)
                self.n["cut off"] += s == CUT_OFF
                if s == CUT_OFF and self.n["cut off"] >= CUT_OFF_TIMES:
                    s = Said(INCOMPATIBLE, f"HTTP 200: {self.n['cut off']} answers were empty or no whole JSON")
                if s is not None:
                    self._said("history", s)
                else:
                    self._answer(method, dict(parse_qsl(query)), status, body, sent, got)
            return status, body
        return ask

    def _answer(self, method: str, params: dict, status: int, body, sent: int, got: int) -> None:
        d, bad = json.loads(body), self.history.bad
        self.n["answers"] += 1
        came, left = d.get("usIn"), d.get("usOut")           # the venue's own stamps of the request and its answer (microseconds)
        if all(_int(x) and 0 <= x < 10 ** 18 for x in (came, left)):
            self.n["clock"] += 1
            span = (left / 1000 - got, came / 1000 - sent)
            if self.offset is None or span[1] - span[0] < self.offset[1] - self.offset[0]:
                self.offset = span
        try:
            if method == deribit.INSTRUMENTS_METHOD:
                self.n["expiries"], self.n["instruments"] = len(deribit.listed_expiries(status, body)), len(d["result"])
            else:
                rows, more = deribit._page(status, body)
                self._page(rows, more, int(params["start_timestamp"]), int(params["end_timestamp"]))
        except ValueError:
            bad["the instrument list (instrument_name, creation_timestamp)" if method == deribit.INSTRUMENTS_METHOD
                else "the page (result.trades, has_more)"] += 1
        if bad:
            self.end("the history could not be read as the adapter reads it")

    def _page(self, rows: list, more: bool, a: int, b: int) -> None:
        self.n["pages"] += 1
        if more:                                             # thrown away by the adapter too: its two halves are asked
            self.n["splits"] += 1
            return
        self.n["full"] += len(rows) >= deribit.PAGE
        for row in rows:
            k = self.history.add(row)
            if k is None:
                continue
            iv, block = row["iv"], deribit.option_record.is_block(row)
            self.iv[ZERO if iv <= 0 else LOW if iv < IV_LOW_PERCENT else HIGH if iv > IV_HIGH_PERCENT else LIKELY] += 1
            if not a <= row["timestamp"] <= b:
                self.history.bad["timestamp (outside the window asked)"] += 1
            self.n["block"] += block
            self.n["kept"] += not block and deribit.usable_screen(row) is not None
            for name in deribit.option_record.BLOCK_IDS:
                self.n[name] += row.get(name) is not None
            if _int(row.get("block_delayed")):
                self.delays.append(row["block_delayed"] - row["timestamp"])
            self._number(self.history, row, k)

    def _number(self, route: Route, row: dict, k: str) -> None:
        """One (instrument, trade_seq) names one trade, whichever route brought it."""
        if self.numbers.setdefault(row["instrument_name"], {}).setdefault(row["trade_seq"], k) != k:
            route.bad["trade_seq (one number on two trades)"] += 1

    # ---- the stream's messages
    def observe(self, source, kind, payload, stamp_ns, wall_ns) -> None:
        if kind == "gave_up" and str(payload).startswith("the source's thread failed"):
            self.end("a thread of this engine failed")
        if kind == "refused" and self.over is None:          # by no answer (that ends the check by itself): the run says so at its next second
            self.gate = self.gate or str(payload)
        if source != "deribit":
            return
        now = stamp_ns // deribit.MS
        with self.lock:
            if kind == "closed":
                if self.up and self.up[-1][1] is None:
                    self.up[-1][1] = now
                self.n["drops"] += payload != "stopped"
            elif kind == "raw":
                self._message(payload, now)

    def _message(self, raw: str, now: int) -> None:
        try:
            d = json.loads(raw)
        except (ValueError, RecursionError):
            d = None
        if not isinstance(d, dict) or d.get("method") == "error":    # a text in the data's place: a refusal can come as one
            s = said(None, raw)
            if s is None:
                self.stream.bad["a message that cannot be read"] += 1
            else:
                self._said("stream", s)
            return
        params = d.get("params") if isinstance(d.get("params"), dict) else {}
        if d.get("method") == "subscription":
            if params.get("channel") != deribit.CHANNEL:
                return
            if not isinstance(params.get("data"), list):
                self.stream.bad["a message that cannot be read"] += 1
                return
            self.n["notices"] += 1
            for row in params["data"]:
                k = self.stream.add(row)
                if k is not None:
                    self.last_trade_ms = now
                    self.n["future"] += row["timestamp"] > now + CLOCK_MS
                    self.lags.append((now - row["timestamp"], deribit.option_record.is_block(row)))
                    self._number(self.stream, row, k)
        elif d.get("method") != "heartbeat":
            ours = d.get("id") is not None and d["id"] == self.feed._sub_ids.get(self.feed.conn)
            s = said(None, raw) if d.get("error") is not None or d.get("id") is None else None      # an error, whatever it answers, or a notice
            if ours and s is None and not (isinstance(d.get("result"), list) and deribit.CHANNEL in d["result"]):
                s = Said(SUBSCRIPTION, "the subscription was answered without the channel asked for")
            if s is not None:                                # an error to the subscription is final: the adapter asks for it once a connection
                self._said("stream", s, final=ours)
            elif ours:
                self.n["confirmed"] += 1
                self.up.append([now, None])

    # ---- each second
    def second(self, s: int) -> None:
        feed, grid, lead = self.feed, deribit.GRID_MS // 1000, deribit.POLL_LEAD_MS // 1000
        if feed.spent is not None:
            self._spent()
        if feed.subscribed_ms is None or (feed.want is not None and feed.want[1] == "read-back"):
            self.held_up_s = s                               # the adapter asks no update now: its stream is down, or it reads an old expiry back
        if not feed.bootstrapped:
            return
        if self.loaded_s is None:
            with self.lock:
                self.loaded_s, self.at_load = s, {i: set(n) for i, n in self.numbers.items()}
                if not self.history.copies:
                    self.end("its whole start held not one trade")
        g, edge = -(-s // grid) * grid, feed.record.edge()
        if edge is not None and edge >= g * 1000 - deribit.MARGIN_MS:
            self.ready.setdefault(g, s)
        if s == g and self.loaded_s <= g - lead:             # an update the adapter asks `lead` seconds before g
            self.n["due"] += 1
            if g in self.ready:
                self.spare.append(g - self.ready[g])
            else:
                self.n["held up" if self.held_up_s is not None and self.held_up_s >= g - lead else "late"] += 1
        if s >= self.until_s - LAST_READ_S and not self.n["last read"]:
            self._last_read(s * 1000)
        if s >= self.until_s:                                # before the sources stop: without its stream the adapter is never healthy
            self.healthy = feed.health(s * 1000).ok

    def _last_read(self, now: int) -> None:
        """Once, shortly before the end: the trades since the last update, up to `_last_ms()`, so that the stream is compared up to
        there. Asked as the adapter asks an update: with nothing else under way, and never before a wait of its own is over."""
        feed = self.feed
        first = feed._unconfirmed()
        if first > self._last_ms():
            self.n["last read"] = 1                          # the last update reached as far
        elif feed.want is None and feed.subscribed_ms is not None and now >= feed.retry_ms and not feed._held((first, first), now):
            self.n["last read"] = feed._ask("read", ((first, self._last_ms()),))

    def _last_ms(self) -> int:
        """The last stamp the two routes are compared up to: a trade after it may still be on its way when the time is up."""
        return self.until_s * 1000 - deribit.STREAM_LAG_MS

    # ---- the facts of the two routes
    def facts(self) -> tuple[dict, dict]:
        """(the stream's facts, the history's): what the outcomes are judged on, once the sources have stopped."""
        with self.lock:
            rec, edge, now = self.feed.record, self.feed.record.edge(), min(self.clock(), self.until_s * 1000)
            up = [(a + CLOCK_MS, (now if b is None else b) - deribit.STREAM_LAG_MS) for a, b in self.up]
            due = {k for k, (_c, ts, block) in self.history.copies.items() if not block and any(a <= ts <= b for a, b in up)}
            both = self.stream.copies.keys() & self.history.copies.keys()
            differ = Counter(name for k in both for name in differing(self.stream.copies[k][0], self.history.copies[k][0]))
            fences = [] if edge is None else [rec.start_ms, *sorted(ts for _c, ts, _b in self.history.copies.values() if rec.start_ms <= ts <= edge), edge]
            common = dict(ended=self.over, offset=self.offset, answers=self.n["answers"], last=self._last_ms())
            numbers = self.numbers.values()
            return (dict(common, refusal=self.stream.refusal, failures=self.stream.failures, bad=self.stream.bad, trades=len(self.stream.copies),
                         expected=len(due), missed=len(due - self.stream.copies.keys()), compared=min(rec.start_ms if edge is None else edge, self._last_ms()),
                         late=sum(1 for ms, block in self.lags if ms > deribit.STREAM_LAG_MS and not block),
                         **{k: self.n[k] for k in ("tried", "opened", "confirmed", "drops", "future")}),
                    dict(common, refusal=self.history.refusal, failures=self.history.failures, bad=self.history.bad + differ, trades=len(self.history.copies),
                         asked=sum(self.requests.values()), loaded=self.loaded_s is not None,
                         absent=sum(1 for r, _ in rec.pending.values() if edge is not None and r["timestamp"] <= edge and not deribit.option_record.is_block(r))
                         + int(rec.counts.get("screen trades added after their window was confirmed (late)") or 0),
                         quiet_minutes=max((y - x for x, y in zip(fences, fences[1:])), default=0) // 60_000,
                         open_faults=0 if self.stream.bad else len(rec.open_faults()), iv=self.iv, subscribed=self.n["confirmed"] > 0,
                         on_screen=len(self.history.copies) - self.n["block"], numbers=sum(map(len, numbers)),
                         numbers_missing=sum(max(x) - min(x) + 1 - len(x) for x in numbers), unsettled=len(self.feed.in_doubt), healthy=self.healthy,
                         unread=self.feed.failed_reads.get(deribit.GATE_UNREAD, 0),
                         **{k: self.n[k] for k in ("pages", "splits", "full", "spent", "due", "late", "held up", "kept")}))


# ------------------------------------------------------------------------------------------------ the outcomes
def _times(c: Counter) -> str:
    return ", ".join(f"{x.why if isinstance(x, Said) else x} x{n}" for x, n in c.most_common(5))


def _at(ms: int) -> str:
    return datetime.fromtimestamp(ms // 1000, tz=timezone.utc).strftime("%H:%M:%S UTC")


def _before_all(f: dict, answered: int) -> Said | None:
    """What decides either route before its own facts: the answer that ended it, data it cannot read, no answer at all,
    and clocks that disagree, or that nothing in the answers lets it compare."""
    if f["refusal"] is not None:
        return f["refusal"]
    if f["bad"]:
        return Said(INCOMPATIBLE, _times(f["bad"]))
    if f["failures"] and not answered:
        return Said(UNDETERMINED if all(s.outcome == UNDETERMINED for s in f["failures"]) else OUTAGE, f"it never answered: {_times(f['failures'])}")
    if f["offset"] is not None and (f["offset"][0] > CLOCK_MS or f["offset"][1] < -CLOCK_MS):
        return Said(UNDETERMINED, f"this machine's clock and the venue's are more than {CLOCK_MS} ms apart: put the clock right before any timing is judged")
    if f["offset"] is None and f["answers"] and f["ended"] == TIME_UP:
        return Said(UNDETERMINED, "no answer carried the venue's own time, so this machine's clock is held against nothing and no timing is judged")
    return None


def stream_outcome(f: dict) -> Said:
    """The stream's outcome: the first that its facts show. What was SEEN is judged first; what is merely missing, only
    when the check ran its whole time."""
    first = _before_all(f, f["opened"])
    if first is not None:
        return first
    if f["future"]:
        return Said(UNDETERMINED if f["offset"] is None else INCOMPATIBLE, f"timestamp: {f['future']} trade(s) stamped in this machine's future")
    if f["missed"]:
        return Said(SUBSCRIPTION, f"{f['missed']} of the {f['expected']} on-screen trades the history holds for its time never came on the stream")
    if f["late"]:
        return Said(SUBSCRIPTION, f"{f['late']} on-screen trade(s) came more than {deribit.STREAM_LAG_MS // 1000} s after their stamp")
    if f["drops"]:
        return Said(OUTAGE, f"the connection dropped {f['drops']} time(s)" + (" and came back" if f["opened"] > f["drops"] else ""))
    if f["ended"] != TIME_UP:
        return Said(UNDETERMINED, f"the check ended early: {f['ended']}")
    if not f["confirmed"]:
        return Said(SUBSCRIPTION, "it connected, and the subscription was never confirmed") if f["opened"] else Said(UNDETERMINED, "no connection was tried")
    if f["failures"]:
        return Said(OUTAGE, f"{_times(f['failures'])}, and a later attempt worked")
    need = fc.ENOUGH["deribit"]["trades"]
    if f["trades"] < need:
        return Said(UNDETERMINED, f"confirmed, and {f['trades'] or 'no'} trade(s) came, fewer than the {need} needed; the history, as far as it was "
                                  f"read, holds {f['expected'] or 'none'} for its time: silence shows neither a quiet market nor a refusal")
    if not f["expected"]:
        return Said(UNDETERMINED, f"confirmed, and {f['trades']} trades came; the history, as far as it was read, holds no on-screen trade for its time, so "
                                  "there is nothing to compare it with")
    if f["compared"] < f["last"]:
        return Said(UNDETERMINED, f"confirmed, and it missed none of the {f['expected']} on-screen trades that the history holds for its time up to {_at(f['compared'])}; "
                                  f"the history's last read, up to {_at(f['last'])}, was not in hand, so what it missed since is not known")
    return Said(USABLE, f"confirmed, and the {f['expected']} on-screen trades that the history holds for its time up to {_at(f['last'])}, "
                        f"{deribit.STREAM_LAG_MS // 1000} s before the end, all came on it, none later than {deribit.STREAM_LAG_MS // 1000} s")


def history_outcome(f: dict) -> Said:
    """The history's outcome, by the same order."""
    first = _before_all(f, f["pages"])
    if first is not None:
        return first
    if f["absent"]:
        return Said(HISTORY, f"{f['absent']} on-screen trade(s) were not in the answer that covered their stamp")
    if f["pages"] > f["splits"] and not f["trades"]:
        return Said(UNDETERMINED, "only empty answers: they show neither an empty market nor a refusal")
    if f["loaded"] and f["iv"][HIGH] * 2 > sum(n for k, n in f["iv"].items() if k != ZERO):
        return Said(INCOMPATIBLE, f"iv: most volatilities are above {IV_HIGH_PERCENT:g}, so they are not the percent the adapter reads")
    if f["loaded"] and f["kept"] * 2 <= f["on_screen"]:
        return Said(INCOMPATIBLE, f"only {f['kept']} of the {f['on_screen']} on-screen trades have the values the frozen screen keeps (a volatility, an index "
                                  "price and a size above zero, before the expiry)")
    if f["failures"]:
        return Said(OUTAGE, f"{_times(f['failures'])}, and another request worked")
    if f["unread"]:                                          # what came late, or not at all, is not the venue's doing
        return Said(UNDETERMINED, f"{f['unread']} request(s) were not made, because this engine could not read its own permission at that moment: "
                                  "what it lacks shows nothing of the venue")
    if f["late"]:
        return Said(HISTORY, f"{f['late']} of the {f['due']} five-minute update(s) due were not in hand at their grid time")
    if f["spent"]:
        return Said(HISTORY, "every request allowed was spent before the check was done")
    if f["ended"] != TIME_UP:
        return Said(UNDETERMINED, f"the check ended early: {f['ended']}")
    if not f["asked"]:
        return Said(UNDETERMINED, "never asked" + ("" if f["subscribed"] else ": the adapter asks it nothing before its stream is subscribed"))
    if not f["loaded"]:
        return Said(HISTORY, "the 24-hour start was not complete in the time")
    if f["quiet_minutes"] >= deribit.option_record.EMPTY_MS // 60_000:
        return Said(HISTORY, f"{f['quiet_minutes']} minutes in a row hold no trade, which the adapter reads as missing, never as quiet")
    if f["open_faults"]:
        return Said(HISTORY, f"{f['open_faults']} fault(s) of the adapter's record were still open at the end")
    if f["unsettled"]:
        return Said(HISTORY, f"{f['unsettled']} expiry(ies) listed before the record began cannot be settled from what may be read, so the adapter stays blocked")
    if f["full"]:
        return Said(UNDETERMINED, f"{f['full']} page(s) came full and said that nothing more was left: whether they were cut is not shown")
    if f["due"] == f["held up"]:
        return Said(UNDETERMINED, "the start was complete, and no five-minute update could be judged in the time (a check of 900 s holds at least one)")
    if f["numbers_missing"]:
        return Said(UNDETERMINED, f"{f['numbers_missing']} of {f['numbers'] + f['numbers_missing']} trade numbers came on neither route by the end: trades that the history "
                                  "lacks, or block trades not published yet; the numbers do not say which")
    if not f["healthy"]:
        return Said(UNDETERMINED, "the adapter would not rely on its input at the end: an interval was not read again in time, or an old expiry was still being read back")
    if f["iv"][LIKELY] * 2 <= sum(n for k, n in f["iv"].items() if k != ZERO):
        return Said(UNDETERMINED, f"iv: not most volatilities are {IV_LOW_PERCENT:g} or more, so the unit is not shown")
    return Said(USABLE, f"the start and every update judged ({f['due'] - f['held up']} of {f['due']} due) were in hand in time, no trade number is missing, and the "
                        "adapter was ready and healthy at the end")


# ------------------------------------------------------------------------------------------------ the run
class _Run:
    """What the pump needs of a run: a hub, and something to call every second. What the adapter hands on is dropped."""

    def __init__(self, each):
        self.hub, self.each = live.RawHub(), each

    def on_raw(self, *args, **kw) -> None:
        raise RuntimeError("no source of this check goes to the frozen passes")

    def tick(self, now_ms: int) -> None:
        self.hub.drain()
        self.each(now_ms // 1000)


def refusal(*, control_path: str, seconds: int, permission: str, stop_files, route) -> str | None:
    """Why the check may not run now; None when it may. Files and the environment only: no request."""
    if not isinstance(seconds, int) or isinstance(seconds, bool) or not fc.MIN_SECONDS <= seconds <= fc.MAX_SECONDS:
        return f"--seconds must be a whole number from {fc.MIN_SECONDS} to {fc.MAX_SECONDS}"
    why = fc.stops_refusal(fc.stop_states(stop_files))
    if why is not None:
        return f"STOP: {why}; nothing was opened"
    if len(" ".join(str(permission or "").split())) < 12:
        return ("state the basis on which this use of the venue's market data is permitted (--permission \"...\"): it is shown in the "
                "report, never stored, and the engine does not judge it")
    if guards.offline():
        return "offline (KT_OFFLINE=1): the venue would be refused; nothing was opened"
    try:
        series.options_route_check(control_path, route, guards.HEALTH_USE)()
    except guards.IsolationError as e:
        return ("release: " if isinstance(e, guards.NotReleased) else "data rights: " if isinstance(e, guards.DataNotGranted) else "") + str(e)
    return None


def run(*, state_dir: str, stop_files, options_route, permission: str, seconds: int = fc.DEFAULT_SECONDS, clock=None, halt=None,
        signals: bool = True, last_words: stopping.LastWords | None = None, connect=None, get=live.https_get, drive=pump.Pump.run_forever, **timing) -> dict:
    """Run the check and return its report. Every refusal is raised (`feed_check.FeedCheckBlocked`) before anything is
    opened. `last_words`: the caller is `kt` itself and only prints the report: what a signal does once the two routes are
    closed (`stopping.LastWords`). `connect`, `get`, `clock`,
    `drive` and `timing` (the history poller's `sleep` and `now`) let a test stand a fake venue and its time in."""
    control_path = os.path.join(state_dir, "control.db")
    why = refusal(control_path=control_path, seconds=seconds, permission=permission, stop_files=stop_files, route=options_route)
    if why is not None:
        raise fc.FeedCheckBlocked(why)
    stops = dict(at_start=fc.stop_states(stop_files))
    with open(os.path.join(state_dir, "shadow.lock"), "a+") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise fc.FeedCheckBlocked("a shadow run holds the feeds (its lock is held): nothing was opened") from None
        if connect is None:                                      # a refusal's text is what this check is for: it waits for it, as no feed does
            connect = functools.partial(wsclient.WsClient, refusal_wait_s=wsclient.REFUSED_WAIT_S)
        clock, halt = clock or pump.SteadyClock(), halt or threading.Event()
        start_ms = clock()
        last, until_s = [start_ms // 1000], start_ms // 1000 + seconds
        watch, route_holds = Watch(clock, ceiling=MAX_REQUESTS, until_s=until_s), series.options_route_check(control_path, options_route, guards.HEALTH_USE)

        def each(second: int) -> None:
            last[0] = second
            watch.second(second)
            lifted = fc.stops_refusal(fc.stop_states(stop_files))
            if lifted is not None:
                watch.end(f"a STOP switch was lifted while it ran ({lifted})")
            try:
                route_holds()
            except guards.IsolationError as e:
                unread = isinstance(e, permissions.CannotTell)
                watch.end(f"{'whether its permission still stands could not be read' if unread else 'its permission stopped holding'} while it ran ({fc.redact(e)})")
            if watch.gate is not None:
                watch.end(f"a gate of this engine's own refused ({fc.redact(watch.gate)})")
            if second >= until_s:
                watch.end(TIME_UP)
            if watch.over is not None:
                halt.set()
        r = _Run(each)
        p = pump.Pump(r, clock)
        watch.feed = deribit.attach(p, r.hub, **series.options_inputs(control_path, check=watch.check, now_ms=start_ms, connect=watch.connect(connect),
                                                                     get=watch.get(get), route=options_route, use=guards.HEALTH_USE, permits=fc.PERMITS), **timing)
        p.observers.append(watch.observe)

        def on_signal(*_):
            watch.over = watch.over or stopping.BY_SIGNAL
            stopping.ask(halt)
        old = {}
        for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP) if signals else ():
            try:
                old[sig] = signal.signal(sig, on_signal)
            except ValueError:                                   # not the main thread (tests)
                pass
        try:
            drive(p, halt)
        finally:
            watch.end("stopped")
            for sig, h in old.items():
                signal.signal(sig, h) if last_words is None else last_words.take(sig)
        stops["at_end"] = fc.stop_states(stop_files)
        return dict(what_this_is=WHAT, can_send_orders=False, qualifies_nothing=True,
                    started_utc=datetime.fromtimestamp(start_ms / 1000, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                    seconds_asked=seconds, seconds_run=last[0] - start_ms // 1000, ended=watch.over, ran_its_whole_time=watch.over == TIME_UP,
                    still_open_at_the_end={k: watch.still_open[k] for k in ("openings", "requests")},
                    server_region=str(options_route.get("server_region") or ""), data_permission_stated_by_the_owner=" ".join(permission.split()),
                    stop_switches=stops, **results(watch, start_ms, last[0] * 1000))


def _span(values) -> dict:
    v = sorted(values)
    return dict(values=len(v), middle_ms=v[len(v) // 2] if v else None, longest_ms=v[-1] if v else None)


def results(w: Watch, start_ms: int, end_ms: int) -> dict:
    """The two outcomes and what they rest on: counts and durations."""
    s, h = w.facts()
    stream, history = stream_outcome(s), history_outcome(h)
    rec, edge, n = w.feed.record, w.feed.record.edge(), w.n
    filled = sum(len([1 for x in w.numbers[i] if lo < x < hi and x not in was]) for i, was in w.at_load.items() for lo, hi in ((min(was), max(was)),))
    good = stream.outcome == history.outcome == USABLE
    return dict(
        stream=dict(outcome=stream.outcome, why=stream.why, connections_tried=n["tried"], connections=n["opened"], dropped=n["drops"],
                    failures={x.why: k for x, k in w.stream.failures.items()}, subscriptions_confirmed=n["confirmed"], notices=n["notices"],
                    trades=s["trades"], last_trade_came_seconds_before_the_end=None if w.last_trade_ms is None else round((end_ms - w.last_trade_ms) / 1000, 1),
                    compared_with_the_history=dict(on_screen_trades=s["expected"], up_to=None if edge is None else _at(s["compared"])),
                    repeated_copies=w.stream.repeated, on_screen_trades_missed=s["missed"], on_screen_trades_late=s["late"],
                    block_trades_published_late=sum(1 for ms, block in w.lags if block and ms > deribit.STREAM_LAG_MS),
                    receipt_after_the_trade=_span(ms for ms, block in w.lags if not block), test_requests_answered=w.feed.counts["heartbeats answered"]),
        history=dict(outcome=history.outcome, why=history.why, requests=dict(w.requests), requests_allowed=w.ceiling, pages=n["pages"], pages_split=n["splits"],
                     failures={x.why: k for x, k in w.history.failures.items()}, time_to_answer=_span(w.took),
                     start=dict(hours_asked=round((start_ms - rec.start_ms) / 3_600_000, 1), complete=h["loaded"],
                                seconds=None if w.loaded_s is None or w.first_ask_ms is None else round(w.loaded_s - w.first_ask_ms / 1000, 1)),
                     hours_held=0.0 if edge is None else round((edge - rec.start_ms + 1) / 3_600_000, 1),
                     longest_minutes_without_a_trade=h["quiet_minutes"],
                     updates=dict(due=n["due"], in_hand_in_time=len(w.spare), late=n["late"], not_judged=n["held up"], least_seconds_to_spare=min(w.spare, default=None)),
                     trades=h["trades"], on_screen_trades=h["on_screen"], on_screen_trades_the_frozen_screen_keeps=h["kept"],
                     repeated_copies=w.history.repeated, on_screen_trades_absent_or_added_late=h["absent"], block_trades=n["block"],
                     rows_with_block_trade_id=n["block_trade_id"], rows_with_block_rfq_id=n["block_rfq_id"],
                     published_late=dict(rows=len(w.delays), longest_minutes=max(w.delays, default=0) // 60_000),
                     trade_numbers_missing=h["numbers_missing"], missing_at_the_start_and_filled_since=filled, iv_values_by_size=dict(w.iv),
                     open_faults=len(rec.open_faults()), instruments_listed=n["instruments"], expiries_listed=n["expiries"],
                     expiries_the_adapter_could_not_settle=h["unsettled"], adapter_healthy_when_the_time_was_up=h["healthy"]),
        clock=dict(answers_with_the_venue_s_time=n["clock"],
                   venue_ahead_of_this_machine_ms=None if w.offset is None else dict(at_least=round(w.offset[0], 1), at_most=round(w.offset[1], 1))),
        does_not_show=list(NOT_SHOWN),
        diagnostic_result=dict(success=good, meaning="both routes answered this server, in time and as far as the two could be compared, for diagnosis only: "
                                                     "no right, no eligibility, no value" if good else "not both routes were usable: see each route's outcome"))
