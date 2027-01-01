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
and of the venue's text only the words that `names_a_place` matched. Nothing reads its result.

ONE OUTCOME FOR EACH ROUTE, each from what was seen (`stream_outcome`, `history_outcome`):
  usable for diagnosis only                     whole, in time, and enough of it, for the whole time asked
  refused for the place it was asked from       the server SAID so: a refusal (or a page in the data's place, or a closing
                                                message) with a word of refusal and a word of place in ONE sentence, or the
                                                country-ban number of a common front server (Cloudflare 1009). An HTTP 5xx
                                                or an outage code that says it will pass is an outage, region named or not
  refused, no place named                       any other refusal, a bare 401, 403 or 451 among them: whether the place is
                                                the reason is unknown, and is not guessed
  rate limited                                  HTTP 429, or the venue's own codes for it
  outage or no answer                           no connection, a timeout, TLS, HTTP 5xx, "try again" codes, a drop
  incomplete subscription                       never confirmed, confirmed without the channel, trades missed or late
  incompatible data                             an answer not in the shape, or a field not in the form, the adapter reads
                                                (which), or a request of ours that the venue did not understand
  incomplete history                            the start, an hour, an update or a trade missing, or in hand too late
  undetermined                                  too little was seen: silence, only empty answers, an early end
Silence, an empty page and a failed connection are never a refusal for a place; an answer is never proof of a right.

IT ENDS AT ONCE, and asks nothing more, at an explicit refusal, a rate limit or a history it cannot read, at a STOP
lifted, at a permission or a grant that stops holding, and at `MAX_REQUESTS` requests in all. The other route is then judged on what
it had shown, and is never called usable. Nothing is run again by itself.

PROVISIONAL: the words of a refusal and of a place (no page found says how this venue words one), `CLOCK_MS`,
`IV_LOW_PERCENT`, and the five trades a stream must bring (`feed_check.ENOUGH`).
"""
from __future__ import annotations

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

from .. import guards
from ..strategy_a import deribit, live, pump, wsclient
from ..strategy_a.wsclient import WsClosed, WsRefused
from . import feed_check as fc
from . import series

WHAT = ("OPTIONS HEALTH CHECK: Deribit's two public routes, read-only and bounded. Counts and outcomes only. It runs no strategy, holds no key, "
        "sends no order and qualifies nothing.")
USABLE, PLACE, REFUSED = "usable for diagnosis only", "refused for the place it was asked from", "refused, no place named"
RATE, OUTAGE, SUBSCRIPTION = "rate limited", "outage or no answer", "incomplete subscription"
INCOMPATIBLE, HISTORY, UNDETERMINED = "incompatible data", "incomplete history", "undetermined"
OUTCOMES = (USABLE, PLACE, REFUSED, RATE, OUTAGE, SUBSCRIPTION, INCOMPATIBLE, HISTORY, UNDETERMINED)
FINAL = (PLACE, REFUSED, RATE, INCOMPATIBLE)     # said by an answer: asking again cannot help, and nothing more is asked
TIME_UP = "its time was up"

MAX_REQUESTS = deribit.MAX_REQUESTS              # the whole check, every split, every read asked again and every update counted
CLOCK_MS = 1_000                                 # PROVISIONAL: with the two clocks further apart than this, no timing is judged
IV_LOW_PERCENT = 5.0                             # PROVISIONAL: volatilities that are mostly below this could be either unit
# The venue's own error codes (its error list, read in search excerpts on 1 January 2027), and JSON-RPC's.
OUTAGE_CODES = (10040, 11051, 11094, 13028, -32603)      # retry, system_maintenance, internal_server_error, temporarily_unavailable
REQUEST_CODES = (-32700, -32600, -32601, -32602, 11050)  # not parsed, unknown method, invalid parameters, bad_request
NOT_SUBSCRIBED_CODE = 11052                              # subscribe_error_unsubscribed
POLICY_CLOSE = 1008                                      # RFC 6455: a closing message for "a policy" of the server's
NOT_SHOWN = ("the right to use the data: an answer is not a permission",
             "that the history is complete, or equal to research's record: only that it held what the stream brought",
             "the next hour, another day, or a longer run", "anything about the strategy: no value was computed")


class CheckOver(guards.IsolationError):
    """The check has ended: nothing more is opened or asked."""


# ------------------------------------------------------------------------------------------------ what an answer says
@dataclass(frozen=True)
class Said:
    """What an answer that is not the data asked for says: an outcome, and why, in this engine's own words."""
    outcome: str
    why: str


_REFUSE = re.compile(r"""\b(?:
      (?:not|no\ longer|never)\ (?:currently\ |yet\ )?(?:be\ |been\ )?
        (?:available|allowed|permitted|supported|accessible|offered|authori[sz]ed|served?|eligible|provided?|open)
    | (?:cannot|can\ not|can't|unable\ to|may\ not|must\ not)\ (?:be\ )?(?:access|use|serve|provide|offer|connect|trade)(?:d|ed)?
    | unavailable | disallowed | ineligible | restrict(?:s|ed|ions?) | prohibit(?:s|ed)? | bann?(?:s|ed)? | block(?:s|ed|ing)?
    | den(?:y|ies|ied) | forbid(?:s|den)? | refus(?:e|es|ed) | reject(?:s|ed)? | geo-?(?:block|restrict)\w{0,8}
)\b""", re.I | re.X)
_PLACE = re.compile(r"""\b(?:
      countr(?:y|ies) | jurisdictions? | territor(?:y|ies) | united\ states | us\ (?:persons?|residents?|citizens?|customers?|users?|ips?)
    | (?:your|this|these|certain|some|restricted|prohibited|unsupported)\ (?:current\ |ip\ )?(?:regions?|locations?|area)
    | geo(?:-?(?:block|restrict|fenc)\w{0,8}|graph\w{0,8}|location)
)\b""", re.I | re.X)
_COUNTRY_BAN = re.compile(r"\berror(?: code)?:? ?1009\b", re.I)     # Cloudflare: country or region banned, with HTTP 403
_PASSING = re.compile(r"(?<![a-z])temporar(?:y|ily)|maintenance|outage|try[ _]again", re.I)
_US = re.compile(r"\bU\.\s?S\.(?:\s?A\.)?|\bUSA\b|(?<=\bin )US\b|(?<=\bfrom )US\b|(?<=\bthe )US\b|(?<=\bwithin )US\b")
_CODE = re.compile(r"<(script|style)\b.*?(?:</\1\s*>|\Z)", re.I | re.S)
_INLINE, _TAG = re.compile(r"</?(?:a|b|i|em|strong|span|code|small|u|font)\b[^<>]*>", re.I), re.compile(r"<[^<>]*>")
TEXT_MAX, SENTENCE_MAX = 65_536, 400                      # what is read of an answer; a longer run without an end is no sentence


def _sentences(text: str) -> list[str]:
    """The sentences of an answer's text. In a page the tags end them and its line breaks do not; elsewhere they do."""
    text = _CODE.sub("\n", text[:TEXT_MAX])
    if _TAG.search(text):
        text = _TAG.sub("\n", _INLINE.sub(" ", re.sub(r"\s+", " ", text)))
    text = _US.sub("United States", html.unescape(text).replace("_", " ").replace("\u2019", "'"))
    return [s for s in (" ".join(s.split()) for s in re.split(r"[\r\n]+|(?<=[.!?;])\s", text)) if s and len(s) <= SENTENCE_MAX]


def names_a_place(text: str) -> str | None:
    """Why `text` is a refusal for the place it was asked from, or None: one sentence of it with a word of refusal and a
    word of place, or the front server's own number for a country ban."""
    for s in _sentences(text):
        if _COUNTRY_BAN.search(s):
            return "the front server's country-ban number, 1009"
        no, place = _REFUSE.search(s), _PLACE.search(s)
        if no and place:
            return f"one sentence of it says \"{no.group(0).lower()}\" and \"{place.group(0).lower()}\""
    return None


def _texts(v) -> list[str]:
    """Every text in a JSON value, each on its own."""
    if isinstance(v, str):
        return [v]
    return [t for x in (v.values() if isinstance(v, dict) else v if isinstance(v, list) else ()) for t in _texts(x)]


def said(status: int | None, body) -> Said | None:
    """What an answer says when it is not the data asked for; None when it is a JSON answer without an error.
    `status` is its HTTP status, or None for an answer on the WebSocket."""
    try:
        d, readable = json.loads(body), True
    except (ValueError, TypeError, RecursionError):
        d, readable = None, False
    e = d.get("error") if isinstance(d, dict) else None
    code = e.get("code") if isinstance(e, dict) and type(e.get("code")) is int else None
    if status in (200, None) and isinstance(d, dict) and e is None:
        return None
    label = ", ".join([f"HTTP {status}"] * (status is not None) + [f"error {code}"] * (code is not None)) or "an error"
    if status == 429 or code in deribit.RATE_LIMIT_CODES:
        return Said(RATE, label)
    text = "\n".join(_texts(d)) if readable else body.decode("utf-8", "replace") if isinstance(body, bytes) else str(body or "")
    where = names_a_place(text)
    if where is not None and not (((status or 0) >= 500 or code in OUTAGE_CODES) and _PASSING.search(text)):
        return Said(PLACE, f"{label}: {where}")
    if code in OUTAGE_CODES:
        return Said(OUTAGE, label)
    if code == NOT_SUBSCRIBED_CODE:
        return Said(SUBSCRIPTION, label)
    if code in REQUEST_CODES:
        return Said(INCOMPATIBLE, f"{label}: the venue did not understand the request's method or parameters")
    if e is None and status is not None:
        if 200 <= status < 300:
            return Said(INCOMPATIBLE, f"{label}: an answer that is not the venue's JSON")
        if status >= 500 or status == 408:
            return Said(OUTAGE, label)
        if status < 400:
            return Said(UNDETERMINED, f"{label}: a redirect, which is never followed")
        if status in (400, 404, 405):
            return Said(INCOMPATIBLE, f"{label}: nothing answers at the path, or to the method, asked")
    return Said(REFUSED, f"{label}: a refusal that names no place")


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

    def __init__(self, clock, *, ceiling: int):
        self.clock, self.ceiling, self.lock = clock, ceiling, threading.RLock()
        self.feed, self.over = None, None                    # the adapter; why nothing more is asked
        self.stream, self.history, self.n = Route(), Route(), Counter()
        self.up: list[list] = []                             # [subscribed, ended or None] (ms): when the stream was delivering
        self.lags: list[tuple] = []                          # (receipt - stamp in ms, a block trade?) of each trade of the stream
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
            if final or s.outcome in FINAL:
                route.refusal = route.refusal or s
                self.end(f"the {name}: {s.outcome}")
            else:
                route.failures[s] += 1

    # ---- the transports
    def connect(self, real):
        def open_(host, path, headers=None):
            self.n["tried"] += 1
            try:
                ws = real(host, path, headers=headers or {})
            except (OSError, WsClosed) as e:
                known = isinstance(e, WsRefused) and e.status is not None
                self._said("stream", said(e.status, e.body) if known else Said(OUTAGE, f"no connection ({type(e).__name__})"))
                raise
            self.n["opened"] += 1
            recv = ws.recv

            def heard(timeout=None):
                try:
                    return recv(timeout)
                except WsClosed as e:                        # a closing message can be where the server says why
                    where = names_a_place(e.reason.decode("utf-8", "replace"))
                    if where is not None or e.code == POLICY_CLOSE:
                        self._said("stream", Said(PLACE, f"closing code {e.code}: {where}") if where is not None
                                   else Said(REFUSED, f"closing code {e.code}: a refusal that names no place"))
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
                status, body = real(host, path, timeout)
            except Exception as e:                           # the adapter fails the window; what the venue did is unknown
                self._said("history", Said(OUTAGE, f"no answer ({type(e).__name__})"))
                raise
            got, s = self.clock(), said(status, body)
            with self.lock:
                self.took.append(got - sent)
                if s is not None:
                    self._said("history", s)
                else:
                    self._answer(method, dict(parse_qsl(query)), status, body, sent, got)
            return status, body
        return ask

    def _answer(self, method: str, params: dict, status: int, body, sent: int, got: int) -> None:
        d, bad = json.loads(body), self.history.bad
        came, left = d.get("usIn"), d.get("usOut")           # the venue's own stamps of the request and its answer (microseconds)
        if _int(came) and _int(left):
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
            iv = row["iv"]
            self.iv["zero" if iv == 0 else f"1 to {IV_LOW_PERCENT:g}" if iv < IV_LOW_PERCENT else f"{IV_LOW_PERCENT:g} or more"] += 1
            if not a <= row["timestamp"] <= b:
                self.history.bad["timestamp (outside the window asked)"] += 1
            self.n["block"] += deribit.option_record.is_block(row)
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
            params = d.get("params") if isinstance(d.get("params"), dict) else {}
        except (ValueError, AttributeError, RecursionError):
            self.stream.bad["a message that cannot be read"] += 1
            return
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
                    self.n["future"] += row["timestamp"] > now + CLOCK_MS
                    self.lags.append((now - row["timestamp"], deribit.option_record.is_block(row)))
                    self._number(self.stream, row, k)
        elif "id" in d:
            s, ours = said(None, raw), d["id"] == self.feed._sub_ids.get(self.feed.conn)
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

    # ---- the facts of the two routes
    def facts(self) -> tuple[dict, dict]:
        """(the stream's facts, the history's): what the outcomes are judged on, once the sources have stopped."""
        with self.lock:
            rec, edge, now = self.feed.record, self.feed.record.edge(), self.clock()
            up = [(a + CLOCK_MS, (now if b is None else b) - deribit.STREAM_LAG_MS) for a, b in self.up]
            due = {k for k, (_c, ts, block) in self.history.copies.items() if not block and any(a <= ts <= b for a, b in up)}
            both = self.stream.copies.keys() & self.history.copies.keys()
            differ = Counter(name for k in both for name in differing(self.stream.copies[k][0], self.history.copies[k][0]))
            fences = [] if edge is None else [rec.start_ms, *sorted(ts for _c, ts, _b in self.history.copies.values() if rec.start_ms <= ts <= edge), edge]
            common = dict(ended=self.over, offset=self.offset)
            return (dict(common, refusal=self.stream.refusal, failures=self.stream.failures, bad=self.stream.bad, trades=len(self.stream.copies),
                         expected=len(due), missed=len(due - self.stream.copies.keys()),
                         late=sum(1 for ms, block in self.lags if ms > deribit.STREAM_LAG_MS and not block),
                         **{k: self.n[k] for k in ("tried", "opened", "confirmed", "drops", "future")}),
                    dict(common, refusal=self.history.refusal, failures=self.history.failures, bad=self.history.bad + differ, trades=len(self.history.copies),
                         asked=sum(self.requests.values()), loaded=self.loaded_s is not None,
                         absent=sum(1 for r, _ in rec.pending.values() if edge is not None and r["timestamp"] <= edge and not deribit.option_record.is_block(r))
                         + int(rec.counts.get("screen trades added after their window was confirmed (late)") or 0),
                         quiet_minutes=max((y - x for x, y in zip(fences, fences[1:])), default=0) // 60_000,
                         open_faults=0 if self.stream.bad else len(rec.open_faults()), iv=self.iv, subscribed=self.n["confirmed"] > 0,
                         **{k: self.n[k] for k in ("pages", "splits", "full", "spent", "due", "late", "held up")}))


# ------------------------------------------------------------------------------------------------ the outcomes
def _times(c: Counter) -> str:
    return ", ".join(f"{x.why if isinstance(x, Said) else x} x{n}" for x, n in c.most_common(5))


def _before_all(f: dict, answered: int) -> Said | None:
    """What decides either route before its own facts: the answer that ended it, data it cannot read, no answer at all,
    and clocks that disagree."""
    if f["refusal"] is not None:
        return f["refusal"]
    if f["bad"]:
        return Said(INCOMPATIBLE, _times(f["bad"]))
    if f["failures"] and not answered:
        return Said(UNDETERMINED if all(s.outcome == UNDETERMINED for s in f["failures"]) else OUTAGE, f"it never answered: {_times(f['failures'])}")
    if f["offset"] is not None and (f["offset"][0] > CLOCK_MS or f["offset"][1] < -CLOCK_MS):
        return Said(UNDETERMINED, f"this machine's clock and the venue's are more than {CLOCK_MS} ms apart: put the clock right before any timing is judged")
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
    return Said(USABLE, "confirmed, whole and in time for the whole check")


def history_outcome(f: dict) -> Said:
    """The history's outcome, by the same order."""
    first = _before_all(f, f["pages"])
    if first is not None:
        return first
    if f["absent"]:
        return Said(HISTORY, f"{f['absent']} on-screen trade(s) were not in the answer that covered their stamp")
    if f["pages"] > f["splits"] and not f["trades"]:
        return Said(UNDETERMINED, "only empty answers: they show neither an empty market nor a refusal")
    if f["failures"]:
        return Said(OUTAGE, f"{_times(f['failures'])}, and another request worked")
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
    if f["full"]:
        return Said(UNDETERMINED, f"{f['full']} page(s) came full and said that nothing more was left: whether they were cut is not shown")
    if f["due"] == f["held up"]:
        return Said(UNDETERMINED, "the start was complete, and no five-minute update could be judged in the time (a check of 900 s holds at least one)")
    if f["iv"][f"{IV_LOW_PERCENT:g} or more"] * 2 <= sum(n for k, n in f["iv"].items() if k != "zero"):
        return Said(UNDETERMINED, f"iv: not most volatilities are {IV_LOW_PERCENT:g} or more, so the unit is not shown")
    return Said(USABLE, "the start and every update due were whole and in hand in time")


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
        signals: bool = True, connect=None, get=live.https_get, drive=pump.Pump.run_forever, **timing) -> dict:
    """Run the check and return its report. Every refusal is raised (`feed_check.FeedCheckBlocked`) before anything is
    opened. `connect`, `get`, `clock`, `drive` and `timing` (the history poller's `sleep` and `now`) let a test stand a
    fake venue and its time in."""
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
        last = [start_ms // 1000]
        watch, route_holds = Watch(clock, ceiling=MAX_REQUESTS), series.options_route_check(control_path, options_route, guards.HEALTH_USE)

        def each(second: int) -> None:
            last[0] = second
            watch.second(second)
            lifted = fc.stops_refusal(fc.stop_states(stop_files))
            if lifted is not None:
                watch.end(f"a STOP switch was lifted while it ran ({lifted})")
            try:
                route_holds()
            except guards.IsolationError as e:
                watch.end(f"its permission stopped holding while it ran ({fc.redact(e)})")
            if second >= start_ms // 1000 + seconds:
                watch.end(TIME_UP)
            if watch.over is not None:
                halt.set()
        r = _Run(each)
        p = pump.Pump(r, clock)
        watch.feed = deribit.attach(p, r.hub, **series.options_inputs(control_path, check=watch.check, now_ms=start_ms, connect=watch.connect(connect),
                                                                     get=watch.get(get), route=options_route, use=guards.HEALTH_USE, permits=fc.PERMITS), **timing)
        p.observers.append(watch.observe)

        def on_signal(*_):
            watch.end("stopped by a signal")
            halt.set()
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
                signal.signal(sig, h)
        stops["at_end"] = fc.stop_states(stop_files)
        return dict(what_this_is=WHAT, can_send_orders=False, qualifies_nothing=True,
                    started_utc=datetime.fromtimestamp(start_ms / 1000, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                    seconds_asked=seconds, seconds_run=last[0] - start_ms // 1000, ended=watch.over, ran_its_whole_time=watch.over == TIME_UP,
                    server_region=str(options_route.get("server_region") or ""), data_permission_stated_by_the_owner=" ".join(permission.split()),
                    stop_switches=stops, **results(watch, start_ms))


def _span(values) -> dict:
    v = sorted(values)
    return dict(values=len(v), middle_ms=v[len(v) // 2] if v else None, longest_ms=v[-1] if v else None)


def results(w: Watch, start_ms: int) -> dict:
    """The two outcomes and what they rest on: counts and durations."""
    s, h = w.facts()
    stream, history = stream_outcome(s), history_outcome(h)
    rec, edge, n = w.feed.record, w.feed.record.edge(), w.n
    missing = sum(max(x) - min(x) + 1 - len(x) for x in w.numbers.values())
    filled = sum(len([1 for x in w.numbers[i] if lo < x < hi and x not in was]) for i, was in w.at_load.items() for lo, hi in ((min(was), max(was)),))
    good = stream.outcome == history.outcome == USABLE
    return dict(
        stream=dict(outcome=stream.outcome, why=stream.why, connections_tried=n["tried"], connections=n["opened"], dropped=n["drops"],
                    failures={x.why: k for x, k in w.stream.failures.items()}, subscriptions_confirmed=n["confirmed"], notices=n["notices"],
                    trades=s["trades"], repeated_copies=w.stream.repeated, on_screen_trades_missed=s["missed"], on_screen_trades_late=s["late"],
                    block_trades_published_late=sum(1 for ms, block in w.lags if block and ms > deribit.STREAM_LAG_MS),
                    receipt_after_the_trade=_span(ms for ms, block in w.lags if not block), test_requests_answered=w.feed.counts["heartbeats answered"]),
        history=dict(outcome=history.outcome, why=history.why, requests=dict(w.requests), requests_allowed=w.ceiling, pages=n["pages"], pages_split=n["splits"],
                     failures={x.why: k for x, k in w.history.failures.items()}, time_to_answer=_span(w.took),
                     start=dict(hours_asked=round((start_ms - rec.start_ms) / 3_600_000, 1), complete=h["loaded"],
                                seconds=None if w.loaded_s is None or w.first_ask_ms is None else round(w.loaded_s - w.first_ask_ms / 1000, 1)),
                     hours_held=0.0 if edge is None else round((edge - rec.start_ms + 1) / 3_600_000, 1),
                     longest_minutes_without_a_trade=h["quiet_minutes"],
                     updates=dict(due=n["due"], in_hand_in_time=len(w.spare), late=n["late"], not_judged=n["held up"], least_seconds_to_spare=min(w.spare, default=None)),
                     trades=h["trades"], repeated_copies=w.history.repeated, on_screen_trades_absent_or_added_late=h["absent"], block_trades=n["block"],
                     rows_with_block_trade_id=n["block_trade_id"], rows_with_block_rfq_id=n["block_rfq_id"],
                     published_late=dict(rows=len(w.delays), longest_minutes=max(w.delays, default=0) // 60_000),
                     trade_numbers_missing=missing, missing_at_the_start_and_filled_since=filled, iv_values_by_size=dict(w.iv), open_faults=len(rec.open_faults()),
                     instruments_listed=n["instruments"], expiries_listed=n["expiries"], expiries_the_adapter_could_not_settle=len(w.feed.in_doubt)),
        clock=dict(answers_with_the_venue_s_time=n["clock"],
                   venue_ahead_of_this_machine_ms=None if w.offset is None else dict(at_least=round(w.offset[0], 1), at_most=round(w.offset[1], 1))),
        does_not_show=list(NOT_SHOWN),
        diagnostic_result=dict(success=good, meaning="both routes answered this server whole and in time, for diagnosis only: no right, no "
                                                     "eligibility, no value" if good else "not both routes were usable: see each route's outcome"))
