"""`kt feed-check --options-health` (modes/options_diagnostic.py): the options venue's two public routes, counted.

NOTHING HERE MEETS THE VENUE. conftest forbids every socket; the venue, its trades, its refusals and its clock are made
up, and stamped in February 2027. What its answers look like is taken from its public documentation as far as search
excerpts show it (docs/OPTIONS_ADAPTER_SPEC.md), so a test that passes shows what this engine would say of such an
answer, never what the venue sends. Most tests step a clock of their own (`Sim`): fifteen minutes of the check, with the
real pump, adapter, record, paces and windows, take about a second and do not depend on the machine."""
from __future__ import annotations

import bisect
import contextlib
import fcntl
import functools
import json
import os
import re
import signal
import socket
import ssl
import subprocess
import sys
import threading
import time
import tomllib
from collections import Counter
from datetime import datetime, timezone
from urllib.parse import parse_qsl

import pytest
from kit import Interrupted
from test_deribit import FAR, G, MIN, NEAR, trade
from test_feed_check import PERMISSION, World, files
from test_options_route import BASIS, ROUTE, grant, withdraw
from test_pump import _client_frame, _serve

from kalshi_trading import cli, guards, permissions, stopping
from kalshi_trading import ledger as L
from kalshi_trading.exchange import RateLimited
from kalshi_trading.modes import feed_check as fc
from kalshi_trading.modes import options_diagnostic as od
from kalshi_trading.modes import series
from kalshi_trading.strategy_a import deribit, live, pump, sources
from kalshi_trading.strategy_a.wsclient import WsClient, WsClosed, WsRefused

health = functools.partial(grant, uses=("health",))        # the owner's grant for this check's own use (made up)
S, HOUR = 1_000_000_000, 60 * MIN
T0 = G + 100_000                                    # 2 February 2027, 12:01:40 UTC: the record starts a day before 12:00
START = G - 24 * HOUR + 1
COUNTRY_PAGE = (b"<html><head><title>Access denied</title></head><body><h1>Error</h1><p>The owner of this website (made.up) has banned the\n"
                b"country or region your IP address is in (US) from accessing this website.</p></body></html>")


# ------------------------------------------------------------------------------------------------ a made-up venue
class Sim:
    """The check's time, stepped here. The pump's own reader and poller do their work (their gates, commands, requests
    and answers); this stands where their threads and the waiting would be. The poller's requests run on a time of their
    own that starts when it wakes, so the stream goes on while they do and an answer is stamped when it came."""
    STEP = S // 10

    def __init__(self, at_ms: int = T0):
        self.ns, self.poll_ns = at_ms * deribit.MS, None

    def now_ns(self) -> int:
        return self.ns if self.poll_ns is None else self.poll_ns

    wall_ns = now_ns

    def __call__(self) -> int:
        return self.now_ns() // deribit.MS

    def stepped_ms(self) -> int:
        return 0

    def sleep(self, s: float) -> None:
        self.poll_ns += int(s * S)

    def mono(self) -> float:
        return self.now_ns() / S

    def drive(self, p, halt) -> None:
        reader, poller = p.sources["deribit"], p.sources["deribit_history"]
        ws, again, free, dead = None, self.ns, self.ns, set()
        p.next_s = self.ns // S + 1
        while not halt.is_set():
            self.ns += self.STEP
            if ws is None and reader not in dead and self.ns >= again:
                try:
                    ws = reader.opener()
                    reader.gen += 1
                    reader._live = True
                    reader._emit("connected")
                except guards.IsolationError as e:
                    dead.add(reader)
                    reader._emit("refused", str(e))
                except (OSError, WsClosed) as e:
                    if isinstance(e, WsRefused) and e.status is not None and 400 <= e.status < 500:
                        dead.add(reader)
                        reader._emit("refused", str(e))
                    else:
                        again = self.ns + 2 * S
                        reader._emit("failed", type(e).__name__)
            if ws is not None:
                try:
                    reader._flush(ws)
                    while (text := ws.recv(0)) is not None:
                        reader._emit("raw", text)
                except (OSError, WsClosed) as e:
                    ws, again, reader._live = None, self.ns + 2 * S, False
                    reader._emit("closed", type(e).__name__)
            if poller not in dead and self.ns >= free:
                self.poll_ns = self.ns
                try:
                    poller._emit("raw", poller.fetch())
                except (guards.IsolationError, RateLimited) as e:
                    dead.add(poller)
                    poller._emit("refused", str(e))
                free, self.poll_ns = self.poll_ns + S, None
            p.round()


class Ws:
    """The venue's side of one WebSocket connection, as its documentation describes it."""

    def __init__(self, venue):
        self.v, self.q, self.on, self.closed, self.pongs = venue, [], False, False, 0
        self.sent_to = venue.sim() + venue.skew_ms
        self.beat = self.asked_at = None

    def send_text(self, text):
        m = json.loads(text)
        self.v.commands.append(m["method"])
        answer = self.v.on_command(m) if self.v.on_command else None
        if answer is None:
            answer = {"result": "ok"} if m["method"] == "public/set_heartbeat" else {"result": {"version": "made up"}}
            if m["method"] == "public/subscribe":
                answer = {"result": list(m["params"]["channels"])}
        if m["method"] == "public/set_heartbeat":
            self.beat = self.v.sim() + m["params"]["interval"] * 1000
        if m["method"] == "public/subscribe" and deribit.CHANNEL in (answer.get("result") or ()):
            self.on, self.sent_to = True, self.v.sim()
        if m["method"] == "public/test":
            self.asked_at = None
        self.q.append(json.dumps({"jsonrpc": "2.0", "id": m["id"], **answer}))

    def recv(self, timeout):
        now = self.v.sim()
        if self.v.drops and now >= self.v.drops[0]:
            self.v.drops.pop(0)
            e = WsClosed("closed by the server")
            e.code, e.reason = self.v.closing
            raise e
        if self.beat is not None and now >= self.beat:
            if self.asked_at is not None:
                raise WsClosed("closed by the server: no answer to its test request")
            self.beat, self.asked_at = now + 30_000, now
            self.q.append(json.dumps({"jsonrpc": "2.0", "method": "heartbeat", "params": {"type": "test_request"}}))
        if self.q:
            return self.q.pop(0)
        if self.on and now > self.sent_to:
            rows = [r for at, r in self.v.published(self.sent_to, now) if r["trade_id"] not in self.v.unsent]
            self.sent_to = now
            if rows:
                rows = [self.v.on_stream_row(dict(r)) for r in rows] if self.v.on_stream_row else rows
                return json.dumps({"jsonrpc": "2.0", "method": "subscription", "params": {"channel": deribit.CHANNEL, "data": rows}})
        if timeout:                                             # `Sim` never waits here
            time.sleep(min(timeout, 0.02))
        return None

    def ping(self):
        self.pongs += 1

    def close(self):
        self.closed = True


class Venue:
    """Trades, each with the moment it is published, on both routes. `script(method, params, n)` answers request `n` in
    the venue's place: an exception, a (status, body), or None for the usual answer."""

    def __init__(self, sim, *, every_ms=20_000, until_ms=T0 + 20 * MIN, from_ms=START):
        self.sim, self.rtt_ms, self.skew_ms = sim, 80, 0
        self.rows, self.times, self.asked, self.starts, self.commands, self.sockets, self.drops, self.unsent = [], [], [], [], [], [], [], set()
        self.script = self.on_command = self.on_connect = self.on_stream_row = None
        self.listed = {f"BTC-{NEAR}-90000-C": from_ms - 30 * 24 * HOUR, f"BTC-{FAR}-90000-C": from_ms - 30 * 24 * HOUR}
        self.history_delay_ms, self.closing = 0, (None, b"")
        self.held_back = {}                                     # trade id -> when the history first has it
        n = 0
        for n, ts in enumerate(range(from_ms + 7_000, until_ms, every_ms), 1) if every_ms else ():
            self.add(trade(ts, n, seq=(n + 1) // 2, exp=NEAR if n % 2 else FAR))
        self.n = n

    def add(self, row, *, published_ms=None, history_ms=None):
        at = row["timestamp"] + 50 if published_ms is None else published_ms
        i = bisect.bisect_right(self.times, at)
        self.times.insert(i, at)
        self.rows.insert(i, (at, row))
        if history_ms is not None:
            self.held_back[row["trade_id"]] = history_ms

    def more(self, ts, **fields):
        """One more trade at `ts`, numbered in its place: every later one of its instrument moves up by one, so that no number is
        missing (unless `seq` says otherwise)."""
        self.n += 1
        row = trade(ts, self.n, **fields)
        if "seq" not in fields:
            same = [r for _at, r in self.rows if r["instrument_name"] == row["instrument_name"]]
            row["trade_seq"] = 1 + max((r["trade_seq"] for r in same if r["timestamp"] <= ts), default=0)
            for r in same:
                r["trade_seq"] += r["timestamp"] > ts
        return row

    def published(self, after, to):
        return self.rows[bisect.bisect_right(self.times, after):bisect.bisect_right(self.times, to)]

    def connect(self, host, path, headers=None):
        assert (host, path, headers) == (deribit.HOST, deribit.WS_PATH, {})
        n = len(self.sockets)
        x = self.on_connect(n) if self.on_connect else None
        self.sockets.append(None if x is not None else Ws(self))
        if x is not None:
            raise x
        return self.sockets[-1]

    def get(self, host, path, timeout):
        assert host == deribit.HOST
        method, _, query = path.partition("?")
        method, params, at = method.removeprefix("/api/v2/"), dict(parse_qsl(query)), self.sim()
        self.asked.append((method, params, at))
        self.starts.append(self.sim.now_ns())
        x = self.script(method, params, len(self.asked)) if self.script else None
        self.sim.sleep(self.rtt_ms / 1000)
        if isinstance(x, BaseException):
            raise x
        if x is not None:
            return x
        there = at + self.rtt_ms // 2
        if method == deribit.INSTRUMENTS_METHOD:
            result = [{"instrument_name": k, "creation_timestamp": v} for k, v in self.listed.items()]
        else:
            assert method == deribit.HISTORY_METHOD, method
            a, b, n = int(params["start_timestamp"]), int(params["end_timestamp"]), int(params["count"])
            rows = [r for pub, r in self.published(0, there) if a <= r["timestamp"] <= b
                    and self.held_back.get(r["trade_id"], pub + self.history_delay_ms) <= there]
            rows.sort(key=lambda r: int(r["trade_id"]))         # documented: ordered by trade id, not by time
            result = {"trades": rows[:n], "has_more": len(rows) > n}
        us = int((there + self.skew_ms) * 1000)
        return 200, json.dumps({"jsonrpc": "2.0", "result": result, "usIn": us, "usOut": us + 900, "usDiff": 900, "testnet": False}).encode()

    def history(self):
        return [(int(p["start_timestamp"]), int(p["end_timestamp"]), at) for m, p, at in self.asked if m == deribit.HISTORY_METHOD]


@pytest.fixture
def world(tmp_path, monkeypatch):
    """A state folder with the release and the owner's grant for health use on record (made up) and both STOPs set; the
    venue's lock is never touched."""
    monkeypatch.delenv("KT_OFFLINE")                            # sockets stay forbidden by conftest; the transports are fakes
    w = World(tmp_path)
    health(w)
    yield w
    assert deribit.ENABLED is False and deribit.HOST in sources.BLOCKED_HOSTS and all(os.path.exists(s) for s in w.stops)


def check(w, venue, *, seconds=900, **kw):
    kw.setdefault("options_route", ROUTE)
    kw.setdefault("drive", venue.sim.drive)
    kw.setdefault("signals", False)
    return od.run(state_dir=w.state_dir, stop_files=w.stops, permission=PERMISSION, seconds=seconds, clock=venue.sim,
                  connect=venue.connect, get=venue.get, sleep=venue.sim.sleep, now=venue.sim.mono, **kw)


def outcomes(rep):
    return rep["stream"]["outcome"], rep["history"]["outcome"]


# ------------------------------------------------------------------------------------------------ the whole check
def test_a_full_day_start_then_the_five_minute_updates_then_one_last_read_all_in_time(world):
    """15 minutes: the 24-hour start in hourly windows a quarter of a second apart, then the updates of 12:05, 12:10
    and 12:15, each asked 30 s before its time and in hand before it, then, 30 s before the end, what came since the last."""
    v = Venue(Sim())
    before = files(world.state_dir)
    rep = check(world, v)
    assert outcomes(rep) == (od.USABLE, od.USABLE), (rep["stream"], rep["history"])
    assert rep["ran_its_whole_time"] is True and rep["seconds_run"] == 900 and rep["diagnostic_result"]["success"] is True
    assert rep["can_send_orders"] is False and rep["qualifies_nothing"] is True
    # the requests: the instrument list, 24 whole hours and the minutes since, then one for each update and the last read, never more
    asked = v.history()
    assert v.asked[0][0] == deribit.INSTRUMENTS_METHOD and [m for m, _p, _t in v.asked].count(deribit.INSTRUMENTS_METHOD) == 1
    assert asked[0][0] == START and all(b - a + 1 == HOUR for a, b, _t in asked[:24]) and len(asked) == 25 + 3 + 1
    assert [b for _a, b, _t in asked[25:]] == [G + m * MIN - 60_000 for m in (5, 10, 15)] + [T0 + 14 * MIN]      # up to 60 s before the end
    assert all(x[1] + 1 == y[0] for x, y in zip(asked, asked[1:]))                # one after the other, nothing between them
    assert [round((t - (G + m * MIN)) / 1000) for m, (_a, _b, t) in zip((5, 10, 15), asked[25:])] == [-30, -30, -30]
    assert -30 <= (asked[-1][2] - (T0 + 15 * MIN)) / 1000 <= -28.9             # the last read, planned at 30 s before the end, goes out within the second
    assert min(y - x for x, y in zip(v.starts, v.starts[1:])) >= 250_000_000 - 1_000          # 4 a second at most
    h, s = rep["history"], rep["stream"]
    assert h["requests"] == {deribit.INSTRUMENTS_METHOD: 1, deribit.HISTORY_METHOD: 29} and h["pages_split"] == 0 and h["requests_allowed"] == 600
    assert h["start"]["complete"] is True and h["start"]["hours_asked"] == 24.0 and 6 <= h["start"]["seconds"] <= 8
    assert h["updates"] == {"due": 3, "in_hand_in_time": 3, "late": 0, "not_judged": 0, "least_seconds_to_spare": 29}
    held = [r for _at, r in v.rows if START <= r["timestamp"] <= T0 + 14 * MIN]
    assert h["trades"] == len(held) and h["trade_numbers_missing"] == 0 and h["iv_values_by_size"] == {"5 to 500": len(held)}
    assert h["on_screen_trades"] == h["on_screen_trades_the_frozen_screen_keeps"] == len(held) and h["adapter_healthy_when_the_time_was_up"] is True
    assert s["connections"] == s["subscriptions_confirmed"] == 1 and s["trades"] >= 40 and s["on_screen_trades_missed"] == 0
    assert s["compared_with_the_history"] == {"on_screen_trades": 42, "up_to": "12:15:40 UTC"} and 0 <= s["last_trade_came_seconds_before_the_end"] <= 20
    assert rep["still_open_at_the_end"] == {"openings": 0, "requests": 0}
    assert s["test_requests_answered"] == v.commands.count("public/test") == 29   # every 30 s, or the venue would have hung up
    assert rep["clock"]["venue_ahead_of_this_machine_ms"] == {"at_least": -39.1, "at_most": 40.0}
    # nothing of the venue is in the report, and nothing was written but the empty lock
    text = json.dumps(rep)
    for word in (NEAR, FAR, "90000", "97012.5", "0.0525", "52.5", "BTC-", *(r["trade_id"] for _at, r in v.rows)):
        assert word not in text, word
    after = files(world.state_dir)
    assert {k: x for k, x in after.items() if k != "shadow.lock"} == before and os.path.getsize(os.path.join(world.state_dir, "shadow.lock")) == 0


@pytest.mark.parametrize("page,trades,splits", [(1_000, 4_800, 0), (1_000, 48_000, 24), (100, 9_600, 24 * 3), (100, 19_200, 24 * 7)])
def test_a_busier_day_costs_more_requests_and_every_trade_is_found_once(world, monkeypatch, page, trades, splits):
    """Made-up days, their trades spread evenly: an hour with more than a page is halved until each part fits, so an hour
    costs 1, 3, 7 or 15 requests up to one, two, four or eight pages of trades. The requests are the 25 windows, two for
    every halving, the last read before the end, and the instrument list. (A page of 100 is for the test alone, so that the
    busiest days stay small.)"""
    monkeypatch.setattr(deribit, "PAGE", page)
    v = Venue(Sim(), every_ms=24 * HOUR // trades, until_ms=T0)
    rep = check(world, v, seconds=120)
    h = rep["history"]
    assert h["pages_split"] == splits and h["requests"][deribit.HISTORY_METHOD] == 25 + 2 * splits + 1 and h["start"]["complete"] is True
    assert h["trades"] == len(v.rows) and h["repeated_copies"] == 0 and h["trade_numbers_missing"] == 0
    assert rep["history"]["start"]["seconds"] <= (25 + 2 * splits) * 0.25 + 2


def test_a_day_too_busy_for_600_requests_ends_the_check_at_the_ceiling(world, monkeypatch):
    """More than eight pages in every hour cost 31 requests an hour, 744 for the day."""
    monkeypatch.setattr(deribit, "PAGE", 100)                   # TEST ONLY: a page of 100, so that the made-up day stays small
    v = Venue(Sim(), every_ms=HOUR // 900, until_ms=T0)
    rep = check(world, v)
    assert len(v.asked) == 600 and rep["ended"] == "its 600 requests were spent" and rep["history"]["outcome"] == od.HISTORY
    assert 149.75 <= (v.starts[-1] - v.starts[0]) / S <= 152 and rep["history"]["start"]["complete"] is False    # four a second at most


def test_pages_that_always_say_there_is_more_end_by_themselves(world):
    v = Venue(Sim(), every_ms=0)
    full = [{"trade_id": "x"}] * 1_000
    v.script = lambda method, params, n: (200, json.dumps({"result": {"trades": full, "has_more": True}})) if method == deribit.HISTORY_METHOD else None
    rep = check(world, v)                                       # halved down to a single millisecond, then asked again after a growing wait
    assert len(v.asked) < 200 and rep["history"]["outcome"] == od.HISTORY and rep["history"]["why"] == "the 24-hour start was not complete in the time"


@pytest.mark.parametrize("most", [27, 29])
def test_one_request_more_than_the_ceiling_is_never_sent(world, monkeypatch, most):
    monkeypatch.setattr(od, "MAX_REQUESTS", most)               # the list, the 25 windows and one update, or all three: the last read counts too
    v = Venue(Sim())
    rep = check(world, v)
    assert len(v.asked) == most and rep["ended"] == f"its {most} requests were spent" and rep["history"]["outcome"] == od.HISTORY
    assert rep["history"]["why"] == "every request allowed was spent before the check was done" and rep["stream"]["outcome"] == od.UNDETERMINED


def test_an_answer_that_cannot_be_read_or_a_trade_the_history_never_shows_is_not_asked_for_in_a_loop(world):
    """What would once have spent the 600 requests: here the check ends, or the adapter waits longer each time."""
    v = Venue(Sim())
    v.rows[3][1]["iv"] = 0.5
    rep = check(world, v)
    assert rep["history"]["outcome"] == od.INCOMPATIBLE and len(v.history()) == 1
    v = Venue(Sim())
    lost = v.more(T0 + MIN)
    v.add(lost, history_ms=10 ** 15)                            # the stream brings it, the history never does
    rep = check(world, v)
    assert outcomes(rep) == (od.USABLE, od.HISTORY) and rep["history"]["why"] == "1 on-screen trade(s) were not in the answer that covered their stamp"
    assert len(v.history()) <= 25 + 3 + 6 and rep["ran_its_whole_time"] is True


# ------------------------------------------------------------------------------------------------ what an answer says
@pytest.mark.parametrize("status,body,outcome", [
    (403, COUNTRY_PAGE, od.PLACE),
    (403, b"error code: 1009", od.PLACE),                                         # a front server's own number for a country ban
    (403, b"<p>The distribution is configured to block access from your country.</p>", od.PLACE),
    (200, b'{"error": {"code": 13021, "message": "forbidden", "data": {"reason": "restricted_country"}}}', od.PLACE),
    (400, b'{"error": {"code": 13021, "message": "Not available to U.S. persons."}}', od.PLACE),
    (None, '{"id": 2, "error": {"code": 13021, "message": "not permitted in your jurisdiction"}}', od.PLACE),
    (200, b"<html>This service is not available in your region.</html>", od.PLACE),
    (451, b"Unavailable for legal reasons", od.REFUSED),                          # legal, and it does not say that it is the place
    (403, b"", od.REFUSED), (401, b"", od.REFUSED), (403, b"Forbidden", od.REFUSED), (403, b"error code: 1020", od.REFUSED),
    (403, b"Your country is supported. Access is denied.", od.UNDETERMINED),      # two sentences: a place is mentioned, and not given as the reason
    (403, b"Access denied\nRegion: us-east-2", od.UNDETERMINED),                  # a region of its own, perhaps
    (403, b"<script>var t='country',u='blocked';</script><p>Access denied</p>", od.REFUSED),
    (403, b"Your IP address has been blocked.", od.REFUSED),                      # an address is not a place
    (200, b'{"error": {"code": 13778, "message": "raw_subscriptions_not_available_for_unauthorized"}}', od.REFUSED),
    (429, b"", od.RATE), (200, b'{"error": {"code": 10028, "message": "too_many_requests"}}', od.RATE),
    (400, b'{"error": {"code": 10066, "message": "too_many_concurrent_requests"}}', od.RATE), (429, COUNTRY_PAGE, od.RATE),
    (500, b"", od.OUTAGE), (503, b"busy", od.OUTAGE), (504, b"", od.OUTAGE), (200, b'{"error": {"code": 10040, "message": "retry"}}', od.OUTAGE),
    (400, b'{"error": {"code": 11051, "message": "system_maintenance"}}', od.OUTAGE),
    (503, b"<p>The service is temporarily unavailable in your region.</p>", od.OUTAGE), (503, b"Not available in your country.", od.PLACE),
    (200, b'{"error": {"code": 13028, "message": "temporarily_unavailable", "data": {"reason": "not available in this region"}}}', od.OUTAGE),
    (400, b'{"error": {"code": -32602, "message": "Invalid params"}}', od.INCOMPATIBLE), (404, b"", od.INCOMPATIBLE),
    (200, b"<html>hello</html>", od.INCOMPATIBLE), (200, b"[]", od.INCOMPATIBLE), (200, b'{"result": ', od.OUTAGE), (200, b"", od.OUTAGE),
    (200, b"<html>Access denied</html>", od.REFUSED), (200, b"<html>You are being rate limited.</html>", od.RATE),
    (503, b"Too many requests", od.RATE), (403, b"<h1>Access from your region is temporarily blocked</h1>", od.PLACE),
    (503, b"Access from your region is temporarily blocked", od.PLACE),           # it will pass, and it blocks: no outage
    (405, b"Method Not Allowed", od.INCOMPATIBLE), (400, b"region_not_supported", od.UNDETERMINED),
    (403, b'{"message": "Service unavailable from a restricted location according to our terms."}', od.PLACE),     # a JSON answer that is not in the venue's form
    (None, "what is this", None), (None, '{"jsonrpc": "2.0", "error": {"code": 97012, "message": "odd"}}', od.REFUSED),
    (302, b"", od.UNDETERMINED), (None, '{"id": 2, "error": {"code": 11052, "message": "subscribe_error"}}', od.SUBSCRIPTION),
    (200, b'{"result": {"trades": [], "has_more": false}}', None), (None, '{"id": 2, "result": []}', None)])
def test_what_an_answer_says(status, body, outcome):
    s = od.said(status, body)
    assert (s.outcome if s else None) == outcome, s
    if s is not None:                                           # this engine's words, the status and the number: never the venue's text
        assert "made.up" not in s.why and "raw_subs" not in s.why and "busy" not in s.why and len(s.why) < 160
        # the sentence says what was recognised, and nothing of a reason that was not: "names no place" would claim too much
        assert (s.outcome == od.REFUSED) is ("no word for a place was recognised in it" in s.why) and "names no place" not in s.why
        assert s.refusal is ("mentions a place" in s.why) and (not s.refusal or s.outcome == od.UNDETERMINED and s.final)


# Made-up refusals for the place, as a server could word them, and whether one speaks to or of the asker ("you", "your", "from ..."). In a page,
# which can say things to everyone, one that does not is no finding; the venue's own error, its closing reason or a text on its stream is said to
# this asker alone.
WORDINGS = [
    ("This service isn't available in your country.", True), ("Our services aren't offered to residents of the United States.", False),
    ("We do not offer our services to residents of the United States.", False), ("We do not accept customers from the United States.", True),
    ("Deribit does not accept users from your country.", True), ("We are not able to offer this service in your region.", True),
    ("We are unable to offer this service in your region.", True), ("We are unable to provide services to persons located in the United States.", False),
    ("Access from the United States has been disabled.", True), ("Access from your location is not possible.", True),
    ("Requests from your country are not accepted.", True), ("This website is not intended for persons in the United States.", False),
    ("Service not available in Ohio.", False), ("Users in the United States may not use this service.", False),
    ("Users in the United States can\u2019t use this service.", False), ("US IP addresses are blocked.", False), ("Your region is not supported.", True),
    ("Unsupported region", False), ("unsupported_region", False), ("region_not_supported", False), ("restricted_region", False), ("forbidden_region", False),
    ("location_forbidden", False), ("country_blocked", False), ("Access denied: region US", False), ("Denied by geo policy", False),
    ("Access is not available from US", True), ("Your IP address is located in a prohibited jurisdiction.", True), ("Access from this location is blocked.", True),
    ("The service is not available to you because of where you are located.", True), ("Sorry, you are in a country we do not serve.", True),
    ("We don't serve your country.", True), ("Country not supported.", False), ("Location not allowed.", False), ("Region not allowed.", False),
    ("Your country is not on the list of countries we support.", True), ("US persons are excluded from using this service.", False),
    ("Use of this service from the U.S. is illegal and has been stopped.", True), ("This service is not available in your area.", True),
    ("You are located in one of the jurisdictions that we cannot serve.", True), ("Not available in your region; write to us if you believe this is an error.", True)]


@pytest.mark.parametrize("text,asker", WORDINGS, ids=[t for t, _ in WORDINGS])
def test_a_plain_refusal_for_the_place_is_never_told_as_one_in_which_no_place_was_recognised(text, asker):
    for body in (text.encode(), f"<html><body><h1>Sorry</h1><p>{text}</p></body></html>".encode()):
        s = od.said(403, body)
        assert (s.outcome, s.refusal) == ((od.PLACE, False) if asker else (od.UNDETERMINED, True)), s
        assert s.final and ("speaks to the asker" if asker else "does not say that it is the asker's") in s.why
    for s in (od.said(403, json.dumps({"error": {"code": 13021, "message": text}})), od.said(None, text), od.said(None, text.encode(), closing=4003),
              od.said(None, json.dumps({"jsonrpc": "2.0", "error": {"code": 13021, "message": "forbidden", "data": {"reason": text}}})), ):
        assert s.outcome == od.PLACE and ("is said to this asker alone" in s.why), s


@pytest.mark.parametrize("status,text,outcome", [
    (401, "Restricted Area", od.REFUSED), (403, "You are attempting to access a restricted area.", od.REFUSED),
    (403, "Access to this area is restricted to staff.", od.REFUSED), (403, "You are not authorized to view this location.", od.REFUSED),
    (404, "The resource you requested is not available at this location.", od.INCOMPATIBLE),
    (404, "The page you requested could not be found. This location is not available.", od.INCOMPATIBLE),
    (403, "Access denied. Your IP was blocked by the firewall rule geolocation-service-health.", od.REFUSED),
    (403, "<html><body><h1>Forbidden</h1><p>Invalid signature.</p><footer><a href='/t'>Terms</a> <a href='/r'>Restricted countries</a></footer></body></html>", od.UNDETERMINED),
    (403, "<html><body>Your signature is not accepted <a href='/r'>Supported region</a></body></html>", od.UNDETERMINED),     # the link's text is not the sentence's
    (403, "<html><body><h1>Checking your browser</h1><div><a href='/'>Home</a><a href='/legal'>Restricted jurisdictions</a></div></body></html>", od.UNDETERMINED),
    (403, "<html><body><h1>Login required</h1><div>Deribit is not available to persons in certain jurisdictions, see the terms.</div></body></html>", od.UNDETERMINED),
    (403, "Your request was blocked. Geographic distribution of edge nodes: see status page.", od.UNDETERMINED),
    (403, "If you are in a restricted country, you may not use this service.", od.UNDETERMINED),
    (403, "By logging in you confirm that you are not located in a restricted jurisdiction.", od.UNDETERMINED),
    (403, "You will find the list of restricted countries in our terms.", od.UNDETERMINED)])
def test_what_says_nothing_of_the_asker_s_place_is_never_told_as_a_refusal_for_it(status, text, outcome):
    """A legal notice, a link, a part of a site, the name of a firewall's rule: a page with one of these is no refusal for the place."""
    s = od.said(status, text.encode())
    assert s.outcome == outcome and s.final and s.refusal is (outcome == od.UNDETERMINED), s


def test_a_long_sentence_and_a_text_after_a_long_script_are_read_too():
    long = "Access to this website and to every service, product, interface, feed, document and tool offered on it or through it, " * 4
    for end, outcome in (("is not available to persons who are located in, or are residents of, the United States.", od.UNDETERMINED),
                         ("is not available from your country.", od.PLACE)):
        assert len(long + end) > od.SENTENCE_MAX and od.said(403, (long + end).encode()).outcome == outcome
    page = b"<html><head><script>" + b"x" * 70_000 + b"</script></head><body><p>This service is not available in your country.</p></body></html>"
    assert len(page) > od.TEXT_MAX and od.said(403, page).outcome == od.PLACE
    begun = time.monotonic()                                    # a hostile text costs no more than a moment
    for hostile in (b"country " * 500_000, b"not " * 1_000_000, b"<script " * 500_000, b"<" * 4_000_000, b"your country is not one of " * 150_000, b".\n" * 2_000_000):
        od.said(403, hostile)
    assert time.monotonic() - begun < 10


@pytest.mark.parametrize("where", ["handshake", "instrument list", "history", "subscription", "closing message"])
def test_a_refusal_that_names_the_place_is_told_as_one_and_ends_the_check_at_once(world, where):
    v = Venue(Sim())
    refusal = {"error": {"code": 13021, "message": "forbidden", "data": {"reason": "not available in your country"}}}
    if where == "handshake":
        v.on_connect = lambda n: WsRefused("HTTP/1.1 403 Forbidden", COUNTRY_PAGE)
    elif where == "subscription":
        v.on_command = lambda m: refusal if m["method"] == "public/subscribe" else None
    elif where == "closing message":
        v.drops, v.closing = [T0], (1008, b"Access from your region is not permitted")
    else:
        v.script = lambda method, params, n: ((403, COUNTRY_PAGE) if method == deribit.INSTRUMENTS_METHOD and where == "instrument list"
                                              else (200, json.dumps(refusal)) if n == 4 and where == "history" else None)
    rep = check(world, v)
    route, other = ("history", "stream") if where in ("instrument list", "history") else ("stream", "history")
    assert rep[route]["outcome"] == od.PLACE and rep["diagnostic_result"]["success"] is False
    assert ("region" if where == "closing message" else "country") in rep[route]["why"]
    assert rep["ended"] == f"the {route}: {od.PLACE}" and rep["seconds_run"] <= 5 and rep["ran_its_whole_time"] is False
    assert len(v.sockets) == 1 and len(v.asked) == {"instrument list": 1, "history": 4}.get(where, 0)
    assert rep[other]["outcome"] == od.UNDETERMINED                               # what was not asked, or not for long enough, is not judged
    assert "made.up" not in json.dumps(rep) and "forbidden" not in json.dumps(rep)


@pytest.mark.parametrize("status,outcome", [(403, od.REFUSED), (451, od.REFUSED), (429, od.RATE), (404, od.INCOMPATIBLE)])
@pytest.mark.parametrize("route", ["stream", "history"])
def test_a_bare_refusal_is_never_called_geographic_and_is_not_asked_again(world, route, status, outcome):
    v = Venue(Sim())
    if route == "stream":
        v.on_connect = lambda n: WsRefused(f"HTTP/1.1 {status} x")
    else:
        v.script = lambda method, params, n: (status, b"") if method == deribit.HISTORY_METHOD else None
    rep = check(world, v)
    assert rep[route]["outcome"] == outcome and str(status) in rep[route]["why"]
    assert len(v.sockets) == 1 and len(v.history()) == (0 if route == "stream" else 1)


def test_an_opening_the_pump_will_not_try_again_ends_the_check_and_shows_only_its_number(world):
    """HTTP 408 is an outage, and the pump opens nothing more after any 4xx: the check does not run on without its stream."""
    v = Venue(Sim())
    v.on_connect = lambda n: WsRefused("HTTP/1.1 408 SECRET")
    rep = check(world, v)
    assert outcomes(rep) == (od.OUTAGE, od.UNDETERMINED) and rep["stream"]["why"] == "HTTP 408" and rep["ended"] == f"the stream: {od.OUTAGE}"
    assert len(v.sockets) == 1 and rep["seconds_run"] <= 2 and "SECRET" not in json.dumps(rep)


@pytest.mark.parametrize("code,reason,outcome", [
    (1008, b"policy", od.REFUSED), (1008, b"", od.REFUSED), (3000, b"unauthorized", od.REFUSED), (3003, b"", od.REFUSED), (4003, b"forbidden", od.REFUSED),
    (4003, b"access denied", od.REFUSED), (1002, b"not permitted here", od.REFUSED), (1008, b"your IP is temporarily banned", od.REFUSED),
    (4003, b"We do not accept connections from your region", od.PLACE), (4003, b"region_not_supported", od.PLACE),
    (4003, b"blocked in certain countries", od.UNDETERMINED),
    (1008, b"too_many_requests", od.RATE), (1008, b"rate limit exceeded", od.RATE), (4029, b"too many requests", od.RATE)])
def test_a_closing_message_that_refuses_or_limits_ends_the_check_and_nothing_is_opened_again(world, code, reason, outcome):
    """By the same rules as an HTTP answer; a code that refuses by itself needs no words."""
    v = Venue(Sim())
    v.drops, v.closing = [T0 + MIN], (code, reason)
    rep = check(world, v)
    assert rep["stream"]["outcome"] == outcome and rep["stream"]["why"].startswith(f"closing code {code}"), rep["stream"]
    assert len(v.sockets) == 1 and rep["seconds_run"] <= 62 and rep["ended"].startswith("the stream: ") and rep["history"]["outcome"] == od.UNDETERMINED
    assert outcome != od.REFUSED or "no word for a place was recognised in it" in rep["stream"]["why"]


@pytest.mark.parametrize("closing", [(1001, b"server restart"), (4000, b"no message from the client"), (None, b""), (1000, b""), (1013, b"try again later"),
                                     (1008, b"maintenance, try again later"), (1011, b"service temporarily unavailable in your region")])
def test_any_other_closing_message_is_a_dropped_connection_and_is_opened_again(world, closing):
    v = Venue(Sim())
    v.drops, v.closing = [T0 + 7 * MIN], closing
    rep = check(world, v)
    assert outcomes(rep) == (od.OUTAGE, od.USABLE) and len(v.sockets) == 2 and rep["ran_its_whole_time"] is True, rep["stream"]


@pytest.mark.parametrize("text,outcome", [
    ("This service is not available in your country.", od.PLACE), ("Access denied for your region", od.PLACE), ("Access denied", od.REFUSED),
    ("too many requests", od.RATE),
    (json.dumps({"jsonrpc": "2.0", "error": {"code": 13780, "message": "not available in your country"}}), od.PLACE),
    (json.dumps({"jsonrpc": "2.0", "id": None, "error": {"code": 13780, "message": "not available in your country"}}), od.PLACE),
    (json.dumps({"jsonrpc": "2.0", "method": "error", "params": {"message": "not available in your country"}}), od.PLACE),
    (json.dumps({"jsonrpc": "2.0", "method": "notice", "params": {"message": "not available in your country"}}), od.PLACE),
    (json.dumps({"jsonrpc": "2.0", "error": {"code": 10028, "message": "too_many_requests"}}), od.RATE),
    (json.dumps({"jsonrpc": "2.0", "error": {"code": 13021, "message": "forbidden"}}), od.REFUSED)])
def test_a_refusal_told_in_the_data_s_place_is_judged_as_one_and_ends_the_check(world, text, outcome):
    """The connection opens, and the first thing it says is this: a text, or an error that answers no command."""
    v = Venue(Sim())
    real = v.connect

    def connect(host, path, headers=None):
        ws = real(host, path, headers=headers)
        ws.send_text, ws.q = lambda text: None, [text]
        return ws
    v.connect = connect
    rep = check(world, v)
    assert rep["stream"]["outcome"] == outcome, rep["stream"]
    assert len(v.sockets) == 1 and rep["seconds_run"] <= 2 and v.asked == [] and rep["ended"] == f"the stream: {outcome}"


def test_a_text_that_says_nothing_known_is_no_refusal(world):
    for odd in ("made up", json.dumps({"jsonrpc": "2.0", "method": "error", "params": {"code": 5}}), "[1, 2]"):
        v = Venue(Sim())
        v.on_connect = lambda n: None
        real = v.connect
        v.connect = lambda *a, odd=odd, real=real, **kw: (lambda ws: (ws.q.append(odd), ws)[1])(real(*a, **kw))
        rep = check(world, v, seconds=60)
        assert rep["stream"]["outcome"] == od.INCOMPATIBLE and rep["stream"]["why"] == "a message that cannot be read x1" and rep["ran_its_whole_time"] is True


def test_an_opening_answered_with_a_page_or_with_json_is_no_websocket(world):
    for body in (b"", b'{"result": "ok"}', b"<html>hello</html>"):
        v = Venue(Sim())
        v.on_connect = lambda n, body=body: WsRefused("HTTP/1.1 200 OK", body)
        rep = check(world, v, seconds=60)
        assert rep["stream"]["outcome"] == od.INCOMPATIBLE and rep["stream"]["why"] == "HTTP 200: the opening was answered, and not as a WebSocket"
        assert len(v.sockets) == 1 and v.asked == []


@pytest.mark.parametrize("body", [b"", b'{"jsonrpc": "2.0", "result": {"trades": [{"trade_'])
def test_an_answer_cut_off_on_its_way_is_an_outage_and_asked_again_until_it_is_no_accident(world, body):
    for n in (5, 27):                                           # one of the start's, and the second update's
        v = Venue(Sim())
        v.script = lambda method, params, i, n=n: (200, body) if i == n else None
        rep = check(world, v)
        assert outcomes(rep) == (od.USABLE, od.OUTAGE) and rep["ran_its_whole_time"] is True, rep["history"]
        assert rep["history"]["why"] == "HTTP 200: an answer that was empty, or cut off on its way x1, and another request worked"
    v = Venue(Sim())
    v.script = lambda method, params, i: (200, body) if method == deribit.HISTORY_METHOD else None
    rep = check(world, v)
    assert rep["history"]["outcome"] == od.INCOMPATIBLE and rep["history"]["why"] == "HTTP 200: 3 answers were empty or no whole JSON"
    assert len(v.history()) == 3 and rep["ended"] == f"the history: {od.INCOMPATIBLE}"


@pytest.mark.parametrize("closed", [False, True])
def test_a_closed_interval_of_the_permission_inside_the_day_ends_the_check_with_its_reason(world, this_boot, closed):
    """The owner's permission for diagnostics, as the server needs it, with two hours of the evening before left out: this engine's
    own gate refuses the ninth hour before it is asked. The check once ran its whole time after that, and said that the start was
    not complete."""
    this_boot.every_ledger_reads(lambda: T0)
    this_boot.give(world.control, "diagnostic", clock=lambda: T0, until_ts=T0 + 3 * HOUR,
                   closed=[(START - 1 + 8 * HOUR, START - 1 + 10 * HOUR)] if closed else ())
    health(world)
    v = Venue(Sim())
    rep = check(world, v)
    if not closed:
        assert outcomes(rep) == (od.USABLE, od.USABLE)
        return
    assert len(v.history()) == 8 and rep["seconds_run"] <= 8 and outcomes(rep) == (od.UNDETERMINED, od.UNDETERMINED)
    assert rep["ended"].startswith("a gate of this engine's own refused (") and "a closed interval on record" in rep["ended"]
    assert rep["ended"] in rep["history"]["why"]


@pytest.mark.parametrize("where", ["error text", "error text with a place", "page with a place", "a word glued to a value", "not JSON", "an odd row", "an odd id",
                                   "names as keys", "a code that is a text", "subscription", "closing", "a text on the stream", "opening"])
def test_nothing_of_the_venue_s_text_reaches_the_report_or_the_screen(world, where, capsys, caplog):
    v, row = Venue(Sim()), trade(START + HOUR, 77777, seq=77777)
    text = "SECRET 97012.5 BTC-27FEB27-90000-C 52.5 is not available in your country SECRET"
    answer = {"error text": (200, {"error": {"code": 13009, "message": text, "data": {"reason": text}}}),
              "error text with a place": (403, {"error": {"code": 13009, "message": text, "data": [text]}}),
              "a code that is a text": (400, {"error": {"code": text, "message": text}}),
              "an odd row": (200, {"result": {"trades": [{**row, "instrument_name": text}], "has_more": False}}),
              "an odd id": (200, {"result": {"trades": [{**row, "block_rfq_id": text}], "has_more": False}}),
              "names as keys": (200, {"result": {"trades": [{text: text}], "has_more": False}}),
              "page with a place": (403, f"<p>{text} is blocked in your country {text}</p>"), "not JSON": (200, text),
              "a word glued to a value": (403, "geoblocked97012 in your country; geographSECRET restricted; geo-restrictSECRET97 blocked")}.get(where)
    if answer is not None:
        v.script = lambda method, params, n: (answer[0], json.dumps(answer[1]) if isinstance(answer[1], dict) else answer[1]) if n >= 3 else None
    elif where == "subscription":
        v.on_command = lambda m: {"error": {"code": 13009, "message": text}} if m["method"] == "public/subscribe" else None
    elif where == "closing":
        v.drops, v.closing = [T0 + 30_000], (1008, text.encode())
    elif where == "opening":
        v.on_connect = lambda n: WsRefused(f"HTTP/1.1 403 {text}", text.encode())
    else:
        real = v.connect
        v.connect = lambda *a, **kw: (lambda ws: (ws.q.append(text), ws)[1])(real(*a, **kw))
    rep = check(world, v)
    out = capsys.readouterr()
    everything = json.dumps(rep) + out.out + out.err + caplog.text
    assert not [m for m in ("SECRET", "97012", "BTC-27", "52.5", "77777", "90000-C") if m in everything], rep
    assert rep["diagnostic_result"]["success"] is False


@pytest.mark.parametrize("answer", [(429, b""), (200, b'{"error": {"code": 10028, "message": "too_many_requests"}}'),
                                    (400, b'{"error": {"code": 10028, "message": "too_many_requests"}}'),
                                    (200, b'{"error": {"code": 10066, "message": "too_many_concurrent_requests"}}')])
def test_a_rate_limit_ends_the_check_whatever_the_http_status_and_nothing_more_is_asked(world, answer):
    v = Venue(Sim())
    v.script = lambda method, params, n: answer if n == 10 else None
    rep = check(world, v)
    assert outcomes(rep) == (od.UNDETERMINED, od.RATE) and len(v.asked) == 10 and rep["seconds_run"] <= 10


@pytest.mark.parametrize("command,answer,outcome", [
    ("public/subscribe", {"error": {"code": 10028, "message": "too_many_requests"}}, od.RATE),
    ("public/subscribe", {"error": {"code": 11051, "message": "system_maintenance"}}, od.OUTAGE),
    ("public/subscribe", {"error": {"code": 13778, "message": "raw_subscriptions_not_available_for_unauthorized"}}, od.REFUSED),
    ("public/subscribe", {"error": {"code": 11052, "message": "subscribe_error_unsubscribed"}}, od.SUBSCRIPTION),
    ("public/subscribe", {"result": []}, od.SUBSCRIPTION),                        # documented: a channel can be missing with no error
    ("public/subscribe", {"result": ["trades.option.ETH.100ms"]}, od.SUBSCRIPTION),
    ("public/set_heartbeat", {"error": {"code": -32602, "message": "Invalid params"}}, od.INCOMPATIBLE)])
def test_a_subscription_not_made_is_told_apart_and_the_history_is_then_never_asked(world, command, answer, outcome):
    v = Venue(Sim())
    v.on_command = lambda m: answer if m["method"] == command else None
    rep = check(world, v)
    assert outcomes(rep)[0] == outcome, rep["stream"]
    assert rep["history"]["outcome"] == od.UNDETERMINED and rep["seconds_run"] <= 3 and len(v.sockets) == 1


# ------------------------------------------------------------------------------------------------ silence, outages
def test_a_confirmed_stream_that_stays_silent_is_judged_by_what_the_history_holds(world):
    v = Venue(Sim(), until_ms=T0)                               # no trade at all after the start: the history has none either
    rep = check(world, v)
    assert outcomes(rep) == (od.UNDETERMINED, od.USABLE) and "silence shows neither a quiet market nor a refusal" in rep["stream"]["why"]
    v = Venue(Sim(T0))                                          # trades in the history, none of them on the stream
    v.unsent = {r["trade_id"] for _at, r in v.rows}
    rep = check(world, v)
    assert outcomes(rep) == (od.SUBSCRIPTION, od.USABLE) and rep["stream"]["notices"] == 0
    assert re.fullmatch(r"(\d+) of the \1 on-screen trades the history holds for its time never came on the stream", rep["stream"]["why"])


def test_one_trade_of_many_missed_by_the_stream_is_enough_to_say_so(world):
    v = Venue(Sim())
    v.unsent = {next(r["trade_id"] for _at, r in v.rows if r["timestamp"] > T0 + 2 * MIN)}
    rep = check(world, v)
    assert outcomes(rep) == (od.SUBSCRIPTION, od.USABLE) and rep["stream"]["on_screen_trades_missed"] == 1


@pytest.mark.parametrize("start_s,dead_s", [(269, 328), *((s, 85) for s in (0, 60, 100, 200, 275, 299))])
def test_a_stream_that_dies_before_the_end_is_never_usable_whenever_the_check_starts(world, start_s, dead_s):
    """It sends only heartbeats for its last minutes. The history was last asked for the last five-minute time, so how long that
    went unnoticed once depended on the second of the start: 328 s for 12:04:29. A made-up trade every 20 s."""
    at = G + start_s * 1000
    v, end = Venue(Sim(at), until_ms=at + 20 * MIN), at + 15 * MIN
    v.unsent = {r["trade_id"] for _at, r in v.rows if r["timestamp"] > end - dead_s * 1000}
    rep = check(world, v)
    lost = sum(1 for _at, r in v.rows if end - dead_s * 1000 < r["timestamp"] <= end - MIN)
    assert outcomes(rep) == (od.SUBSCRIPTION, od.USABLE) and rep["stream"]["on_screen_trades_missed"] == lost >= 1 and rep["diagnostic_result"]["success"] is False
    assert dead_s <= rep["stream"]["last_trade_came_seconds_before_the_end"] <= dead_s + 20


def test_a_stream_with_nothing_to_compare_it_with_is_undetermined(world):
    """The history answers 503 to everything, or has no trade of the stream's time. Five trades came, and nothing for the 13 minutes
    after: that was once "confirmed, whole and in time for the whole check"."""
    v = Venue(Sim())
    v.script = lambda method, params, n: (503, b"")
    v.unsent = {r["trade_id"] for _at, r in v.rows if r["timestamp"] > T0 + 100_000}
    rep = check(world, v)
    assert outcomes(rep) == (od.UNDETERMINED, od.OUTAGE) and rep["stream"]["trades"] == 5 and "there is nothing to compare it with" in rep["stream"]["why"]
    assert rep["stream"]["compared_with_the_history"] == {"on_screen_trades": 0, "up_to": None} and rep["stream"]["last_trade_came_seconds_before_the_end"] > 780


def test_without_the_history_s_last_read_the_stream_is_compared_no_further_than_it_says(world):
    """The last read fails, and fails again after the adapter's own wait: what the stream missed since the last update is not known."""
    v = Venue(Sim())
    v.script = lambda method, params, n: (503, b"") if n > 29 else None
    v.unsent = {r["trade_id"] for _at, r in v.rows if r["timestamp"] > G + 14 * MIN}
    rep = check(world, v)
    assert outcomes(rep) == (od.UNDETERMINED, od.OUTAGE) and len(v.asked) == 31 and v.asked[30][2] - v.asked[29][2] >= 15_000
    assert rep["stream"]["compared_with_the_history"]["up_to"] == "12:14:00 UTC" and "up to 12:14:00 UTC; the history's last read, up to 12:15:40 UTC, was not in hand" in rep["stream"]["why"]


def test_only_empty_answers_show_nothing_and_end_the_check_after_the_start(world):
    v = Venue(Sim(), every_ms=0)
    rep = check(world, v)
    assert outcomes(rep) == (od.UNDETERMINED, od.UNDETERMINED) and "neither an empty market nor a refusal" in rep["history"]["why"]
    assert rep["ended"] == "its whole start held not one trade" and len(v.history()) <= 27


@pytest.mark.parametrize("fault", [ConnectionRefusedError("made up"), TimeoutError("timed out"), ssl.SSLCertVerificationError("made up"),
                                   OSError(113, "No route to host"), WsRefused("HTTP/1.1 503 Service Unavailable"), WsRefused("no answer to the opening request")])
def test_no_connection_is_an_outage_never_a_refusal_for_a_place(world, fault):
    v = Venue(Sim())
    v.on_connect = lambda n: fault
    rep = check(world, v, seconds=60)
    assert rep["stream"]["outcome"] == od.OUTAGE and rep["stream"]["connections"] == 0 and len(v.sockets) > 1
    assert rep["history"]["outcome"] == od.UNDETERMINED and "asks it nothing before its stream is subscribed" in rep["history"]["why"] and v.asked == []
    assert "made up" not in json.dumps(rep)


@pytest.mark.parametrize("fault", [(503, b""), (200, b'{"error": {"code": 10040, "message": "retry"}}'), TimeoutError("timed out"), ssl.SSLError("made up")])
def test_a_history_that_fails_for_good_or_for_a_while_is_an_outage(world, fault):
    v = Venue(Sim())
    v.script = lambda method, params, n: fault
    rep = check(world, v)
    assert outcomes(rep) == (od.UNDETERMINED, od.OUTAGE) and "it never answered" in rep["history"]["why"]
    starts = [t for _m, _p, t in v.asked]
    assert len(starts) <= 8 and all(y - x >= 15_000 for x, y in zip(starts, starts[1:]))     # asked again only after a growing wait
    v = Venue(Sim())
    v.script = lambda method, params, n: fault if n == 5 else None                   # once, then it answers
    rep = check(world, v)
    assert outcomes(rep) == (od.USABLE, od.OUTAGE) and "another request worked" in rep["history"]["why"] and rep["history"]["start"]["complete"] is True


def test_a_dropped_stream_that_comes_back_is_an_outage_and_the_gap_is_read_from_the_history(world):
    v = Venue(Sim())
    v.drops = [T0 + 7 * MIN]
    rep = check(world, v)
    assert outcomes(rep) == (od.OUTAGE, od.USABLE) and rep["stream"]["why"] == "the connection dropped 1 time(s) and came back"
    assert rep["stream"]["subscriptions_confirmed"] == 2 and rep["stream"]["on_screen_trades_missed"] == 0
    v = Venue(Sim())                                            # 20 s before the end: back in time, and too late to read its gap again
    v.drops = [T0 + 15 * MIN - 20_000]
    rep = check(world, v)
    assert outcomes(rep) == (od.OUTAGE, od.UNDETERMINED) and "would not rely on its input at the end" in rep["history"]["why"]
    assert rep["history"]["adapter_healthy_when_the_time_was_up"] is False


# ------------------------------------------------------------------------------------------------ the data itself
def percent(x):
    return lambda r: {**r, "iv": x}


@pytest.mark.parametrize("change,field", [
    (percent(0.525), "iv (below 1: a fraction, not percent)"), (percent("52.5"), "iv"), (lambda r: {k: x for k, x in r.items() if k != "iv"}, "iv"),
    (lambda r: {**{k: x for k, x in r.items() if k != "index_price"}, "index": r["index_price"]}, "index_price"),
    (lambda r: {**r, "timestamp": str(r["timestamp"])}, "timestamp"), (lambda r: {**r, "trade_id": None}, "trade_id"),
    (lambda r: {**r, "trade_seq": "7"}, "trade_seq"), (lambda r: {**r, "instrument_name": "BTC-PERPETUAL"}, "instrument_name"),
    (lambda r: {**r, "block_rfq_id": "154"}, "block_rfq_id"), (lambda r: {**r, "block_trade_id": ""}, "block_trade_id"),
    (lambda r: {**r, "block_delayed": r["timestamp"] + 5}, "block_delayed (a late block publication on a trade with no block id)")])
@pytest.mark.parametrize("route", ["stream", "history"])
def test_one_row_that_is_not_as_the_adapter_reads_it_names_its_field(world, route, change, field):
    """One contradicting row among hundreds is enough: the unit of iv, a field renamed or of another type, a trade that
    says it was published late and has no block id."""
    v = Venue(Sim())
    i = next(i for i, (_at, r) in enumerate(v.rows) if r["timestamp"] > (T0 + MIN if route == "stream" else START + 90 * MIN))
    if route == "stream":
        odd = v.rows[i][1]["trade_id"]
        v.on_stream_row = lambda r: change(r) if r["trade_id"] == odd else r
    else:
        at, row = v.rows[i]
        bad = json.dumps(change(row))
        good = v.get

        def get(host, path, timeout):
            status, body = good(host, path, timeout)
            return status, body.replace(json.dumps(row).encode(), bad.encode())
        v.get = get
    rep = check(world, v, seconds=150)
    assert rep[route]["outcome"] == od.INCOMPATIBLE and rep[route]["why"].startswith(f"{field} x"), rep[route]
    assert "52.5" not in json.dumps(rep) and "0.525" not in json.dumps(rep)
    if route == "history":                                      # it cannot be loaded: nothing more is asked
        assert rep["ended"] == "the history could not be read as the adapter reads it" and len(v.history()) <= 6


@pytest.mark.parametrize("change,what", [
    (lambda d: {**d, "result": d["result"]["trades"]}, "the page (result.trades, has_more)"),
    (lambda d: {**d, "result": {"trades": d["result"]["trades"]}}, "the page (result.trades, has_more)"),
    (lambda d: {**d, "result": {**d["result"], "has_more": "false"}}, "the page (result.trades, has_more)")])
def test_a_page_in_another_shape_is_incompatible(world, change, what):
    v = Venue(Sim())
    good = v.get

    def get(host, path, timeout):
        status, body = good(host, path, timeout)
        return status, json.dumps(change(json.loads(body))) if deribit.HISTORY_METHOD in path else body
    v.get = get
    rep = check(world, v)
    assert rep["history"]["outcome"] == od.INCOMPATIBLE and rep["history"]["why"] == f"{what} x1" and len(v.history()) == 1


def test_an_instrument_list_without_its_fields_is_incompatible(world):
    v = Venue(Sim())
    v.script = lambda m, p, n: (200, json.dumps({"result": [{"name": f"BTC-{NEAR}-90000-C"}]})) if m == deribit.INSTRUMENTS_METHOD else None
    rep = check(world, v)
    assert rep["history"]["outcome"] == od.INCOMPATIBLE and "instrument list" in rep["history"]["why"] and v.history() == []


def test_volatilities_that_could_be_either_unit_leave_it_undetermined(world):
    v = Venue(Sim())
    for _at, r in v.rows:
        r["iv"] = 2.5
    rep = check(world, v)
    assert outcomes(rep) == (od.USABLE, od.UNDETERMINED) and "the unit is not shown" in rep["history"]["why"]
    v = Venue(Sim())
    for i, (_at, r) in enumerate(v.rows):                       # a third without one: valid, and the frozen screen leaves them out
        r["iv"] = 0 if i % 3 == 0 else r["iv"]
    rep = check(world, v)
    assert outcomes(rep) == (od.USABLE, od.USABLE) and rep["history"]["iv_values_by_size"]["zero or less"] > 1_000


@pytest.mark.parametrize("field", ["iv", "index_price", "amount"])
def test_values_the_rule_cannot_use_on_most_trades_are_incompatible_and_their_number_is_shown(world, field):
    """A zero is a valid field, and the frozen screen leaves the trade out: an input of mostly such trades is none."""
    v = Venue(Sim())
    for i, (_at, r) in enumerate(v.rows):
        r[field] = r[field] if i % 50 < 2 else 0                # two of fifty, one of each expiry
    rep = check(world, v)
    h = rep["history"]
    assert outcomes(rep) == (od.USABLE, od.INCOMPATIBLE) and h["on_screen_trades_the_frozen_screen_keeps"] * 20 < h["on_screen_trades"] == h["trades"]
    assert h["why"].startswith(f"only {h['on_screen_trades_the_frozen_screen_keeps']} of the {h['on_screen_trades']} on-screen trades have the values the frozen screen keeps")


def test_volatilities_that_no_percent_could_be_are_incompatible_and_the_other_units_are_not_checked(world):
    v = Venue(Sim())
    for _at, r in v.rows:
        r["iv"] *= 100
    rep = check(world, v)
    assert outcomes(rep) == (od.USABLE, od.INCOMPATIBLE) and rep["history"]["why"] == "iv: most volatilities are above 500, so they are not the percent the adapter reads"
    for field, factor in (("index_price", 0.001), ("amount", 1_000)):           # a limit that the report names: it does not see these
        v = Venue(Sim())
        for _at, r in v.rows:
            r[field] *= factor
        rep = check(world, v)
        assert outcomes(rep) == (od.USABLE, od.USABLE) and "the units of the index price and of the size" in rep["does_not_show"]


def test_an_expiry_the_adapter_cannot_settle_is_named_and_not_usable(world):
    """4 January 2027, 12:01:40. Listed inside the protected December days and never traded since: what it had before is never read,
    so the adapter stays blocked for good. The check once said that both routes were usable."""
    at = int(datetime(2027, 1, 4, 12, 1, 40, tzinfo=timezone.utc).timestamp() * 1000)
    v = Venue(Sim(at), from_ms=at - 24 * HOUR - 100_000 + 1, until_ms=at + 20 * MIN)
    v.listed["BTC-8JAN27-90000-C"] = int(datetime(2026, 12, 15, tzinfo=timezone.utc).timestamp() * 1000)
    rep = check(world, v)
    assert outcomes(rep) == (od.USABLE, od.HISTORY) and rep["history"]["expiries_the_adapter_could_not_settle"] == 1
    assert rep["history"]["why"].startswith("1 expiry(ies) listed before the record began cannot be settled") and rep["diagnostic_result"]["success"] is False
    assert rep["history"]["adapter_healthy_when_the_time_was_up"] is False and not re.search(r"8JAN27|\d{9}", json.dumps(rep["history"]))


@pytest.mark.parametrize("hole,least", [("58 minutes", 170), ("every second trade", 2_000), ("nine of ten trades", 3_800), ("one of the two expiries", 2_000)])
def test_a_history_with_holes_is_never_usable_and_says_how_many_numbers_are_missing(world, hole, least):
    """Trades taken out of a made-up day, and none of them is an hour without a trade. Each was once "whole and in hand in time"."""
    v = Venue(Sim())
    late = T0 - 10 * MIN
    keep = [(at, r) for i, (at, r) in enumerate(v.rows) if r["timestamp"] >= late or
            {"58 minutes": not START + 5 * HOUR < r["timestamp"] < START + 5 * HOUR + 58 * MIN, "every second trade": i % 4 < 2,
             "nine of ten trades": i % 20 < 2, "one of the two expiries": NEAR in r["instrument_name"] or i < 4}[hole]]
    v.rows, v.times = keep, [at for at, _r in keep]
    rep = check(world, v)
    missing = rep["history"]["trade_numbers_missing"]
    assert outcomes(rep) == (od.USABLE, od.UNDETERMINED) and missing >= least and rep["diagnostic_result"]["success"] is False
    assert re.match(rf"{missing} of \d+ trade numbers came on neither route by the end: ", rep["history"]["why"])


def test_the_same_copy_twice_is_one_trade_and_two_different_copies_are_incompatible(world):
    v = Venue(Sim())
    twice = [r for _at, r in v.rows if T0 + MIN < r["timestamp"] < T0 + 3 * MIN]
    for r in twice:                                             # each again two minutes later, unchanged, on both routes
        v.add(dict(r), published_ms=r["timestamp"] + 2 * MIN)
    held = [r for _at, r in v.rows if r["timestamp"] < START + HOUR][:7]
    for r in held:
        v.add(dict(r), published_ms=r["timestamp"] + 3)
    rep = check(world, v)
    assert outcomes(rep) == (od.USABLE, od.USABLE), rep["history"]
    assert rep["stream"]["repeated_copies"] == len(twice) == 6 and rep["history"]["repeated_copies"] >= len(held) == 7
    v = Venue(Sim())                                            # the stream's copy and the history's disagree in one field
    odd = next(r["trade_id"] for _at, r in v.rows if r["timestamp"] > T0 + MIN)
    v.on_stream_row = lambda r: {**r, "iv": 52.4} if r["trade_id"] == odd else r
    rep = check(world, v)
    assert rep["history"]["outcome"] == od.INCOMPATIBLE and rep["history"]["why"] == "iv (two copies of one trade differ) x1"
    v = Venue(Sim())                                            # one number of one instrument on two trades
    first = next(r for _at, r in v.rows if r["timestamp"] > START + 30 * MIN)
    v.add(v.more(first["timestamp"] + 5, seq=first["trade_seq"], exp=first["instrument_name"].split("-")[1]))
    rep = check(world, v)
    assert rep["history"]["outcome"] == od.INCOMPATIBLE and rep["history"]["why"] == "trade_seq (one number on two trades) x1"


def test_a_full_page_that_says_nothing_is_left_leaves_it_undetermined(world):
    v = Venue(Sim(), every_ms=3_600, until_ms=T0)               # exactly 1,000 in every hour
    rep = check(world, v)
    assert rep["history"]["outcome"] == od.UNDETERMINED and "23 page(s) came full" in rep["history"]["why"]


def test_an_hour_without_a_trade_is_missing_never_quiet(world):
    v = Venue(Sim())
    keep = [(at, r) for at, r in v.rows if not START + 5 * HOUR < r["timestamp"] < START + 6 * HOUR + 2 * MIN]
    v.rows, v.times = keep, [at for at, _r in keep]
    rep = check(world, v)
    assert rep["history"]["outcome"] == od.HISTORY and rep["history"]["longest_minutes_without_a_trade"] >= 60
    assert rep["history"]["trade_numbers_missing"] > 100                          # and the numbers say that there were trades


# ------------------------------------------------------------------------------------------------ late block prints
def test_a_block_rfq_trade_published_hours_late_is_expected_and_only_its_missing_number_shows_before(world):
    """A Block RFQ trade made at 06:00 and published at 12:09 (documented: with its original stamp and number, and
    `block_delayed`, the time it is published). Before that its number is missing, exactly as a lost trade's would be."""
    v = Venue(Sim())
    made, out = START + 18 * HOUR, G + 9 * MIN + 500
    near = [r for _at, r in v.rows if NEAR in r["instrument_name"] and r["timestamp"] > made]
    for r in near:
        r["trade_seq"] += 1                                     # the number before these is the delayed trade's
    late = v.more(made + 11, seq=near[0]["trade_seq"] - 1, block_rfq_id=77, block_trade_id="154", block_delayed=out)
    v.add(late, published_ms=out)
    rep = check(world, v)
    assert outcomes(rep) == (od.USABLE, od.USABLE), rep["history"]
    assert rep["stream"]["block_trades_published_late"] == 1 and rep["stream"]["on_screen_trades_late"] == 0
    h = rep["history"]
    assert h["trade_numbers_missing"] == 0 and h["missing_at_the_start_and_filled_since"] == 1 and h["open_faults"] == 0
    assert h["rows_with_block_rfq_id"] == h["rows_with_block_trade_id"] == h["block_trades"] == 0     # the history was not asked for 06:00 again
    # published before the check instead: in the start-up load, and no fault
    v = Venue(Sim())
    v.add(v.more(made + 11, block_rfq_id=77, block_trade_id="154", block_delayed=made + 5 * HOUR), published_ms=made + 5 * HOUR)
    h = check(world, v)["history"]
    assert h["outcome"] == od.USABLE and h["block_trades"] == h["rows_with_block_rfq_id"] == 1
    assert h["published_late"] == {"rows": 1, "longest_minutes": 299}


def test_a_number_still_missing_at_the_end_is_counted_and_proves_nothing(world):
    v = Venue(Sim())
    i = next(i for i, (_at, r) in enumerate(v.rows) if r["timestamp"] > START + 3 * HOUR)
    del v.rows[i], v.times[i]                                   # lost, or a block trade not published yet: it cannot be told which
    rep = check(world, v)
    assert outcomes(rep) == (od.USABLE, od.UNDETERMINED) and rep["history"]["trade_numbers_missing"] == 1
    assert "which" in rep["history"]["why"] and rep["history"]["why"].startswith("1 of 4") and "block trades not published yet" in rep["history"]["why"]
    assert "that the history is complete, or equal to research's record: only that it held what the stream brought" in rep["does_not_show"]


def test_an_on_screen_trade_the_history_publishes_late_makes_it_incomplete(world):
    """The rule reads on-screen trades to g - 60 s, the history is asked at g - 30 s: a trade made at g - 65 s that the
    history holds only at g - 20 s is not in the value at g."""
    g = G + 10 * MIN
    v = Venue(Sim())
    v.add(v.more(g - 65_000), history_ms=g - 20_000)
    rep = check(world, v)
    assert outcomes(rep) == (od.USABLE, od.HISTORY) and rep["history"]["on_screen_trades_absent_or_added_late"] == 1
    v = Venue(Sim())                                            # 30 s after its stamp is soon enough
    v.add(v.more(g - 65_000), history_ms=g - 31_000)
    rep = check(world, v)
    assert outcomes(rep) == (od.USABLE, od.USABLE) and rep["history"]["on_screen_trades_absent_or_added_late"] == 0
    v = Venue(Sim())                                            # the stream brings one 61 s after its stamp, the history has it in time
    late = v.more(T0 + 2 * MIN)
    v.add(late, published_ms=late["timestamp"] + 61_000, history_ms=0)
    rep = check(world, v)
    assert rep["stream"]["outcome"] == od.SUBSCRIPTION and rep["stream"]["on_screen_trades_late"] == 1


def test_an_update_that_is_not_in_hand_at_its_grid_time_is_late(world):
    v = Venue(Sim())

    def script(method, params, n):
        v.rtt_ms = 31_000 if int(params.get("end_timestamp", 0)) == G + 9 * MIN else 80
    v.script = script
    rep = check(world, v)
    u = rep["history"]["updates"]
    assert rep["history"]["outcome"] == od.HISTORY and (u["due"], u["in_hand_in_time"], u["late"]) == (3, 2, 1)
    assert "1 of the 3 five-minute update(s) due" in rep["history"]["why"]


def test_a_check_too_short_for_an_update_says_that_none_was_judged(world):
    rep = check(world, Venue(Sim()), seconds=120)
    assert outcomes(rep) == (od.USABLE, od.UNDETERMINED) and "no five-minute update could be judged" in rep["history"]["why"]
    assert rep["history"]["start"]["complete"] is True and rep["ran_its_whole_time"] is True and rep["diagnostic_result"]["success"] is False


def test_an_update_held_up_by_this_engine_s_own_reading_is_not_the_venue_s(world):
    """An expiry listed before the record and never traded in it is read back first, hour by hour to its creation: an
    update that waits behind that is counted apart."""
    v = Venue(Sim(G + 220_000))                                 # started 80 s before 12:05
    v.listed["BTC-5FEB27-90000-C"] = START - 300 * HOUR         # nearer than both others, and not one trade: 300 requests, 75 s
    rep = check(world, v)
    u = rep["history"]["updates"]
    assert outcomes(rep) == (od.USABLE, od.USABLE) and (u["due"], u["in_hand_in_time"], u["late"], u["not_judged"]) == (3, 2, 0, 1), rep["history"]
    assert rep["history"]["why"].startswith("the start and every update judged (2 of 3 due) were in hand in time, ")
    assert rep["history"]["requests"][deribit.HISTORY_METHOD] >= 25 + 300 and rep["history"]["expiries_listed"] == 3


# ------------------------------------------------------------------------------------------------ the clocks
@pytest.mark.parametrize("skew", [3_000, -3_000])
def test_clocks_apart_leave_every_timing_undetermined_and_the_difference_is_measured(world, skew):
    v = Venue(Sim())
    v.skew_ms = skew
    rep = check(world, v, seconds=300)
    assert outcomes(rep) == (od.UNDETERMINED, od.UNDETERMINED) and "put the clock right" in rep["history"]["why"]
    c = rep["clock"]["venue_ahead_of_this_machine_ms"]
    assert c["at_least"] <= skew <= c["at_most"] and c["at_most"] - c["at_least"] < 100
    v = Venue(Sim())
    v.skew_ms = 900 if skew > 0 else -900                       # within a second: no finding
    assert outcomes(check(world, v)) == (od.USABLE, od.USABLE)


@pytest.mark.parametrize("skew", [0, 25_000, -25_000])
def test_without_the_venue_s_own_time_no_timing_is_judged(world, skew):
    """Answers without `usIn` and `usOut`: how far the two clocks are apart is not known, and 25 s went unnoticed."""
    v = Venue(Sim())
    good = v.get
    v.get = lambda *a: (lambda st, b: (st, json.dumps({k: x for k, x in json.loads(b).items() if k not in ("usIn", "usOut")})))(*good(*a))
    for _at, r in v.rows:                                       # the venue's clock is `skew` ahead of this machine's: every stamp moves by it
        r["timestamp"] += skew
    rep = check(world, v)
    assert outcomes(rep) == (od.UNDETERMINED, od.UNDETERMINED) and rep["clock"] == {"answers_with_the_venue_s_time": 0, "venue_ahead_of_this_machine_ms": None}
    assert all("no answer carried the venue's own time" in rep[r]["why"] for r in ("stream", "history") if not skew or r == "history")


def test_a_trade_from_the_future_is_the_stamp_s_fault_only_when_the_clocks_agree(world):
    v = Venue(Sim())
    ahead = v.more(T0 + 5 * MIN)
    v.add(ahead, published_ms=T0 + 4 * MIN)
    rep = check(world, v)
    assert rep["stream"]["outcome"] == od.INCOMPATIBLE and rep["stream"]["why"].startswith("timestamp: 1 trade(s) stamped in this machine's future")
    v = Venue(Sim())
    v.add(v.more(T0 + 5 * MIN), published_ms=T0 + 4 * MIN)
    good = v.get
    v.get = lambda *a: (lambda st, b: (st, json.dumps({k: x for k, x in json.loads(b).items() if k not in ("usIn", "usOut")})))(*good(*a))
    rep = check(world, v)
    assert rep["clock"]["answers_with_the_venue_s_time"] == 0 and rep["stream"]["outcome"] == od.UNDETERMINED


# ------------------------------------------------------------------------------------------------ the gate
def nothing_opened(v):
    return v.sockets == [] and v.asked == [] and v.commands == []


@pytest.mark.parametrize("case", ["route off", "no region", "no grant", "the feed check's grant", "other region", "withdrawn", "expired", "no release",
                                  "no control ledger", "a STOP not set", "offline", "no basis", "seconds", "a shadow run"])
def test_every_part_of_the_gate_refuses_before_anything_is_opened(world, monkeypatch, case):
    v, kw, lock = Venue(Sim()), {}, None
    if case == "route off":
        kw["options_route"] = None
    elif case == "no region":
        kw["options_route"] = {"enabled": True, "server_region": ""}
    elif case in ("no grant", "no release", "no control ledger"):
        os.remove(world.control)
        if case != "no control ledger":                         # every other source granted, and another use of this one refused by guards
            led = L.Ledger(world.control, clock=lambda: guards.EARLIEST_ACK_MS + 1)
            if case == "no grant":
                guards.ack_release(led, guards.RELEASE_STATEMENT, "owner", read_completed_ms=guards.READ_SCHEDULED_MS, evidence="made up, in a test")
                for s in guards.DATA_SUBJECTS:
                    if s != "deribit":
                        guards.grant_data(led, s, list(guards.DATA_USES), basis=BASIS, by="owner")
            led.close()
            if case == "no release":
                health(world)
    elif case == "the feed check's grant":
        grant(world)
    elif case == "other region":
        health(world, regions=("US-NY",))
    elif case == "withdrawn":
        withdraw(world)
    elif case == "expired":
        now = int(time.time() * 1000)
        health(world, clock=lambda: now - 3 * 24 * HOUR, expires_ms=now - 1_000)
    elif case == "a STOP not set":
        os.remove(world.stops[1])
    elif case == "offline":
        monkeypatch.setenv("KT_OFFLINE", "1")
    elif case == "a shadow run":
        lock = open(os.path.join(world.state_dir, "shadow.lock"), "a+")
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    why = {"route off": "the options health check is off", "no region": "declares no region it runs in .options_health.server_region",
           "no grant": "data rights: .*no grant on record", "the feed check's grant": "data rights: .*does not cover health use", "other region": "holds in US-NY", "withdrawn": "the grant was withdrawn", "expired": "the grant expired", "no release": "^release: .*sealed",
           "no control ledger": "^release: .*no control ledger", "a STOP not set": "^STOP: the order sender's STOP switch is not set",
           "offline": "KT_OFFLINE=1", "no basis": "state the basis", "seconds": "--seconds must be", "a shadow run": "a shadow run holds the feeds"}[case]
    with pytest.raises(fc.FeedCheckBlocked, match=why):
        od.run(state_dir=world.state_dir, stop_files=world.stops, permission="yes" if case == "no basis" else PERMISSION,
               seconds=901 if case == "seconds" else 900, signals=False, clock=v.sim, connect=v.connect, get=v.get, drive=v.sim.drive,
               sleep=v.sim.sleep, now=v.sim.mono, **{"options_route": ROUTE, **kw})
    assert nothing_opened(v)
    if lock is not None:
        lock.close()
    open(world.stops[1], "a").close()


@pytest.mark.parametrize("sig", [signal.SIGHUP, signal.SIGINT, signal.SIGTERM], ids=lambda s: s.name)
def test_a_signal_ends_it_within_a_second_and_its_report_is_still_given(world, sig):
    """The terminal went away, Ctrl-C, or the process was told to stop: the owner still gets what was counted until then."""
    v, before = Venue(Sim()), signal.getsignal(sig)
    sim_step, at = v.published, T0 + 8 * MIN

    def published(after, to):
        if to >= at and not v.__dict__.setdefault("done", []):
            v.done.append(len(v.asked))
            os.kill(os.getpid(), sig)
        return sim_step(after, to)
    v.published = published
    rep = check(world, v, signals=True)
    assert rep["ended"] == "stopped by a signal" and 8 * 60 - 1 <= rep["seconds_run"] <= 8 * 60 + 2 and len(v.asked) == v.done[0]
    assert outcomes(rep) == (od.UNDETERMINED, od.UNDETERMINED) and rep["stream"]["trades"] > 0 and rep["diagnostic_result"]["success"] is False
    assert signal.getsignal(sig) == before


@pytest.mark.parametrize("sig", [signal.SIGHUP, signal.SIGINT, signal.SIGTERM], ids=lambda s: s.name)
def test_a_signal_waits_for_no_lock_that_the_thread_it_interrupts_may_hold(world, sig):
    """A lost page sends more than one signal. Where the second came while the first was setting the event of the run, the process
    waited for itself, for ever: its stream open, its lock held, deaf to every signal but SIGKILL (seen on a terminal, 2 times in 137)."""
    v, halt = Venue(Sim()), Interrupted(sig, lambda: False)
    sim_step, at, sent = v.published, T0 + 8 * MIN, []

    def published(after, to):
        if to >= at and not sent:
            sent.append(len(v.asked))
            halt.interrupt()
        return sim_step(after, to)
    v.published = published
    rep = check(world, v, signals=True, halt=halt)
    assert halt.returned and rep["ended"] == "stopped by a signal" and 8 * 60 - 1 <= rep["seconds_run"] <= 8 * 60 + 2 and len(v.asked) == sent[0]


def test_the_command_s_report_is_not_lost_to_the_next_signal(world, monkeypatch):
    """Between the end of the check and its report on the screen or in the file, a signal had its usual effect again: the process was
    gone, and the report with it (10 of 127 lost pages)."""
    was = {sig: signal.getsignal(sig) for sig in (signal.SIGHUP, signal.SIGINT, signal.SIGTERM, signal.SIGALRM)}
    try:
        last = stopping.LastWords(2)
        check(world, Venue(Sim()), seconds=10, signals=True, last_words=last)
        for sig in (signal.SIGHUP, signal.SIGINT, signal.SIGTERM):
            os.kill(os.getpid(), sig)
        assert last.seen == [signal.SIGHUP] and 0 < signal.setitimer(signal.ITIMER_REAL, 0)[0] <= stopping.LAST_WORDS_S    # and it is not held for ever
    finally:
        for sig, h in was.items():
            signal.signal(sig, h)
    check(world, Venue(Sim()), seconds=10, signals=True)
    assert {sig: signal.getsignal(sig) for sig in was} == was    # for any other caller, as it was
    asked, settings = [], os.path.join(world.state_dir, "local.toml")
    with open(settings, "w") as f:
        f.write(f'state_dir = "{world.state_dir}"\n[production]\nread_enabled = true\n')

    def run(**kw):
        asked.append(isinstance(kw["last_words"], stopping.LastWords) and kw["last_words"].code)
        raise fc.FeedCheckBlocked("made up")
    monkeypatch.setattr(od, "run", run)
    monkeypatch.setattr(fc, "run", run)
    for check_s in (["--options-health"], []):                                        # this check, and the plain one
        argv = ["--config", settings, "feed-check", *check_s, "--permission", PERMISSION]
        monkeypatch.setattr(sys, "argv", ["kt", *argv])
        assert [cli.main(), cli.main(argv)] == [2, 2] and asked == [2, False]         # `kt` itself asks for it, nothing else does
        asked.clear()


@pytest.mark.parametrize("what", ["grant", "STOP"])
def test_a_permission_or_a_stop_that_goes_while_it_runs_ends_it_within_a_second_and_is_never_usable(world, what):
    v = Venue(Sim())
    sim_step, at = v.published, T0 + 8 * MIN

    def published(after, to):                                   # the owner acts at 12:09:40
        if to >= at and not v.__dict__.setdefault("done", []):
            v.done.append(len(v.asked))
            withdraw(world) if what == "grant" else os.remove(world.stops[0])
        return sim_step(after, to)
    v.published = published
    rep = check(world, v)
    open(world.stops[0], "a").close()
    assert rep["seconds_run"] <= 8 * 60 + 2 and rep["ran_its_whole_time"] is False and len(v.asked) == v.done[0]
    assert ("stopped holding" if what == "grant" else "was lifted") in rep["ended"]
    assert outcomes(rep) == (od.UNDETERMINED, od.UNDETERMINED) and rep["diagnostic_result"]["success"] is False


@pytest.mark.parametrize("nth", [1, 2, 3, 4, 20, 21])
def test_one_moment_at_which_its_own_permission_cannot_be_read_costs_a_request_and_is_named(world, monkeypatch, nth):
    """At the history poller's look number `nth` at its gates, which each request passes twice: the instrument list's (1 and 2), a
    window's (the others). The same request is made after a wait, the whole time is run, and what the report then says is not the
    venue's fault."""
    v, real, n = Venue(Sim()), live.gates_open, []

    def gates(control_path, check=None, permits=()):
        if v.sim.poll_ns is not None:                           # the poller's turn, not the stream's
            n.append(nth)
            if len(n) == nth:
                raise permissions.CannotTell("made up: this boot's own record could not be listed")
        return real(control_path, check, permits)
    monkeypatch.setattr(live, "gates_open", gates)
    rep = check(world, v)
    assert len(v.history()) >= 29 and rep["ended"] == od.TIME_UP and rep["ran_its_whole_time"] is True
    assert outcomes(rep) == (od.USABLE, od.UNDETERMINED) and rep["diagnostic_result"]["success"] is False
    assert rep["history"]["why"] == ("1 request(s) were not made, because this engine could not read its own permission at that moment: what it lacks shows "
                                     "nothing of the venue")


def test_a_moment_at_which_it_cannot_tell_whether_it_is_still_permitted_ends_it_and_is_not_called_a_revocation(world, monkeypatch):
    v, real = Venue(Sim()), series.options_route_check

    def route_check(*a, **kw):
        holds = real(*a, **kw)

        def asked():
            if v.sim() >= T0 + 8 * MIN:
                raise permissions.CannotTell("made up: this boot's own record could not be listed")
            return holds()
        return asked
    monkeypatch.setattr(series, "options_route_check", route_check)
    rep = check(world, v)
    assert rep["ended"].startswith("whether its permission still stands could not be read while it ran (") and rep["seconds_run"] <= 8 * 60 + 2
    assert outcomes(rep) == (od.UNDETERMINED, od.UNDETERMINED) and rep["diagnostic_result"]["success"] is False


def test_no_other_permission_opens_it_and_it_opens_nothing_else(world):
    """Its result is read by nothing: the paper and pilot gates still see no options input, and the adapter's own lock
    refuses a run."""
    v = Venue(Sim())
    assert outcomes(check(world, v)) == (od.USABLE, od.USABLE)
    with pytest.raises(deribit.AdapterDisabled):
        series.options_inputs(world.control, check=lambda: None, now_ms=T0)
    with pytest.raises(guards.DataNotGranted, match="does not cover observe use"):
        guards.route_holds(world.control, "deribit", "observe", "US-OH")
    assert any(b.startswith("input options:") for b in fc.paper_phase_blockers(world.state_dir, world.art, T0 // 1000))
    src = os.path.dirname(os.path.dirname(od.__file__))
    users = sorted(os.path.relpath(os.path.join(d, f), src) for d, _dirs, names in os.walk(src) for f in names
                   if f.endswith(".py") and re.search(r"import [^\n]*\boptions_diagnostic\b|options_diagnostic import", open(os.path.join(d, f)).read()))
    assert users == ["cli.py"]                                  # no mode reads its result: the command alone runs it, and prints it
    with open(od.__file__) as fh:
        text = fh.read()
    for word in ("KALSHI_", "exec_key", "connect_api", "start_verified", "approved_pin", "open(tmp", "strategy_a.client", "Ledger("):
        assert word not in text, word


# ------------------------------------------------------------------------------------------------ the command
def conf(w, on=("options_health",), read=True):
    """The settings the commands read; `on`: the tables of the venue's two routes that are switched on."""
    return {"production": {"read_enabled": read}, "state_dir": w.state_dir, "artifacts_dir": "/nonexistent",
            "pilot": {"sender_state_dir": os.path.dirname(w.stops[1])},
            **{t: {"enabled": t in on, "server_region": "US-OH"} for t in ("options_diagnostic", "options_health")}}


def command(w, v, monkeypatch, *, seconds="900", **kw):
    """`kt feed-check --options-health` with the fake venue and its time stood in for the transports."""
    monkeypatch.setattr(cli, "_connect", lambda *a, **kw: pytest.fail("no key may be loaded"))
    monkeypatch.setattr(fc, "run", lambda **kw: pytest.fail("the feed check proper may not run"))
    monkeypatch.setattr(od, "run", functools.partial(od.run, signals=False, clock=v.sim, connect=v.connect, get=v.get, drive=v.sim.drive,
                                                     sleep=v.sim.sleep, now=v.sim.mono))
    a = cli.parser().parse_args(["--config", "kt.toml", "feed-check", "--options-health", "--seconds", seconds, "--permission", PERMISSION])
    assert cli.needs_execution_settings(a) is False
    return cli.cmd_feed_check(a, conf(w, **kw))


def test_the_command_loads_no_key_and_its_exit_code_says_which(world, monkeypatch, capsys):
    v = Venue(Sim())
    assert command(world, v, monkeypatch) == 0
    got = capsys.readouterr()
    rep = json.loads(got.out)
    assert rep["what_this_is"] == od.WHAT and got.err.splitlines() == [
        f"stream: {od.USABLE} (confirmed, and the 42 on-screen trades that the history holds for its time up to 12:15:40 UTC, 60 s before the end, all came on it, "
        "none later than 60 s)",
        f"history: {od.USABLE} (the start and every update judged (3 of 3 due) were in hand in time, no trade number is missing, and the adapter was ready and "
        "healthy at the end)",
        "ended: its time was up"]
    monkeypatch.undo()
    monkeypatch.delenv("KT_OFFLINE")
    assert command(world, Venue(Sim()), monkeypatch, seconds="60") == 3          # too short to judge an update
    assert "no five-minute update could be judged" in capsys.readouterr().err
    monkeypatch.undo()
    monkeypatch.delenv("KT_OFFLINE")
    for kw in (dict(read=False), dict(on=())):
        v = Venue(Sim())
        assert command(world, v, monkeypatch, **kw) == 2 and nothing_opened(v)
        assert capsys.readouterr().out.startswith("REFUSED: ")
        monkeypatch.undo()
        monkeypatch.delenv("KT_OFFLINE")


@pytest.mark.parametrize("uses", [("diagnostic",), ("health",), ("diagnostic", "health")], ids="+".join)
@pytest.mark.parametrize("on", [("options_diagnostic",), ("options_health",), ("options_diagnostic", "options_health")], ids="+".join)
def test_neither_switch_and_neither_grant_opens_the_other_command(world, monkeypatch, capsys, on, uses):
    """Two commands open this venue, each on its own switch and the owner's grant for its own use. With the older switch and grant
    the health check ran too, so that a yes to the one was a yes to the other."""
    grant(world, uses=uses)
    v = Venue(Sim())
    opens = "options_health" in on and "health" in uses
    assert command(world, v, monkeypatch, seconds="60", on=on) == (3 if opens else 2)
    assert nothing_opened(v) is not opens
    said = capsys.readouterr()
    assert opens or said.out.startswith("REFUSED: the options health check is off" if "options_health" not in on else
                                        "REFUSED: data rights: no data right on record (kt data-grant): deribit for health use: the grant on record")
    # the plain feed check, asked with the same settings and the same record: its own switch and its own use, whatever this one holds
    given = {}
    monkeypatch.undo()
    monkeypatch.setattr(fc, "run", lambda **kw: given.update(kw) or {"diagnostic_result": {"success": False}})
    monkeypatch.setattr(od, "run", lambda **kw: pytest.fail("the health check may not run"))
    assert cli.cmd_feed_check(cli.parser().parse_args(["feed-check", "--permission", PERMISSION]), conf(world, on)) == 3
    assert given["options_route"] == (ROUTE if "options_diagnostic" in on else None)
    if "options_diagnostic" in on and "diagnostic" in uses:
        series.options_route_check(world.control, given["options_route"])()
    else:
        with pytest.raises((deribit.AdapterDisabled, guards.DataNotGranted), match="the options route is off|does not cover diagnostic use"):
            series.options_route_check(world.control, given["options_route"])()


# ------------------------------------------------------------------------------------------------ the owner's steps
REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CONF = "/etc/kt/local.toml"


def steps() -> list[str]:
    """The pastes of docs/RUNBOOK.md, "The options venue alone", in their order."""
    with open(os.path.join(REPO, "docs", "RUNBOOK.md")) as f:
        text = f.read()
    part = text[text.index("### The options venue alone"):]
    return re.findall(r"^```sh\n(.*?)^```$", part[:part.index("\n### ")], re.S | re.M)


class Terminal:
    """Where the owner pastes: a shell with stand-ins for `sudo`, `kt` and `kt-server-check`, and a settings file of its own."""

    def __init__(self, folder, settings: str):
        self.home, self.bin, self.conf, self.calls = folder / "home", folder / "bin", folder / "local.toml", folder / "calls"
        for d in (self.home, self.bin):
            d.mkdir()
        self.conf.write_text(settings)
        for name, body in (("sudo", 'exec "$@"'),
                           ("kt", 'printf "%s\\0" "$@" >> "$CALLS"; printf "\\n" >> "$CALLS"; echo "$SAYS"; echo "three lines" >&2; exit "${EXITS:-0}"'),
                           ("kt-server-check", 'echo "PASS  STOP switch is set: no order can be sent"; echo "PASS  another line"\n'
                                               'echo "PASS  the isolated sender (kt-exec): STOP switch is set: no order can be sent"; echo "FAILED=0"')):
            (self.bin / name).write_text(f"#!/bin/sh\n{body}\n")
            (self.bin / name).chmod(0o755)

    def paste(self, block: str, *answers: str, **env):
        assert CONF not in block or "/etc/" not in block.replace(CONF, ""), block
        return subprocess.run(["bash", "-c", block.replace(CONF, str(self.conf))], input="".join(f"{a}\n" for a in answers), capture_output=True, text=True,
                              env={"PATH": f"{self.bin}:/usr/bin:/bin", "HOME": str(self.home), "CALLS": str(self.calls), "SAYS": "said", **env})

    def called(self) -> list:
        """What `kt` was given since the last look, each read as the engine reads it."""
        given = self.calls.read_text() if self.calls.exists() else ""
        self.calls.write_text("")
        return [cli.parser().parse_args(c.split("\0")[:-1]) for c in given.split("\n") if c]

    def settings(self) -> dict:
        return tomllib.loads(self.conf.read_text())


def test_the_runbook_s_pastes_are_valid_shell_without_anything_to_lose_or_to_fill_in():
    """Each is ONE command for the shell. In a terminal that does not mark what is pasted, the first `sudo` of a paste reads
    what stands after its own command, and the shell never runs it (tried on a terminal, with Ubuntu 24.04's own sudo)."""
    assert len(steps()) == 7
    for block in steps():
        lines = block.splitlines()
        assert len(lines) == 1 or (lines[0], lines[-1]) == ("(", ")") and all(line.startswith("  ") for line in lines[1:-1]), block
        run = subprocess.run(["bash", "-n"], input=block, capture_output=True, text=True)
        assert run.returncode == 0, block + run.stderr
        assert "\t" not in block and "\\\n" not in block and not re.search(r"<[a-z]|\bPUT-|\b(nano|vim?)\b", block), block
        assert not any(line.startswith(("$ ", "#")) for line in block.splitlines()), block


@pytest.mark.parametrize("server", ["installed by this build", "older than this build", "step 1 pasted twice"])
def test_the_runbook_s_steps_open_this_check_and_close_it_again(world, this_boot, tmp_path, server):
    """A server's settings file is written once, at its first installation: one set up before this build has no table for the
    check, which is off. The steps work on both, change nothing else there, and what they give is what the gate asks for."""
    (switch, permit, give, stops, run, look, after), control = steps(), world.control
    with open(os.path.join(REPO, "deploy", "etc", "local.toml")) as f:
        shipped = f.read()
    settings = re.sub(r"^\[options_health\]\n(?:.+\n)+", "", shipped, flags=re.M) if server.startswith("older") else shipped
    assert ("[options_health]" in settings) is not server.startswith("older")
    t = Terminal(tmp_path, settings)
    before = {k: v for k, v in t.settings().items() if k != "options_health"}
    withdraw(world)                                             # nothing is granted, and no permission is on record of this boot

    def refused():
        return od.refusal(control_path=control, seconds=900, permission=PERMISSION, stop_files=world.stops, route=cli._options_route(t.settings(), "options_health"))
    assert "the options health check is off" in refused()
    for _ in range(2 if "twice" in server else 1):
        shown = t.paste(switch)
        assert shown.returncode == 0 and [line.split("  ")[0].strip() for line in shown.stdout.splitlines()] == [
            "[options_health]", "enabled = true", 'server_region = "US-OH"'], shown
    assert t.settings() == {**before, "options_health": ROUTE} and cli._options_route(t.settings()) is None
    assert "no permission is in force for it" in refused()
    # the permission for one day, given as the command gives it once its line is pasted back (tests/test_permissions.py)
    assert t.paste(permit, "made up, in a test of the steps", "the owner").returncode == 0
    a, = t.called()
    assert (a.cmd, a.pm_cmd, a.use, a.basis, a.by) == ("permit", "give", "diagnostic", "made up, in a test of the steps", "the owner")
    led = L.Ledger(control)
    rec = permissions.terms(led, a.use, basis=a.basis, by=a.by, until_ts=guards.parse_utc_ms(a.until))
    assert 23 * HOUR < rec["until_ts"] - time.time() * 1000 <= 24 * HOUR
    permissions.give(led, rec, permissions.phrase(rec))
    led.close()
    assert "the grant was withdrawn" in refused()
    # the grant, given to the engine as the paste gives it
    assert t.paste(give, "a made-up answer of 1 February 2027: counts only", "the owner").returncode == 0
    a, = t.called()
    assert a.cmd == "data-grant" and a.basis == "a made-up answer of 1 February 2027: counts only" and cli.cmd_data_grant(a, conf(world)) == 0
    led = L.Ledger(control, readonly=True)
    assert refused() is None and guards.grants_state(led)["deribit"] == ["health"]
    led.close()
    shown = t.paste(stops)
    assert shown.returncode == 0 and shown.stdout.count("STOP switch is set: no order can be sent") == 2 == len(shown.stdout.splitlines())
    with open(os.path.join(REPO, "deploy", "bin", "kt-server-check")) as f:
        assert '"STOP switch is "' in f.read()
    # the check: its report in a file of the owner's alone, its words and its exit code on the screen, a refusal's reason too
    for code in (0, 3, 2):
        said = t.paste(run, "a made-up basis for this use", EXITS=str(code), SAYS=f"report {code}")
        a, = t.called()
        assert (a.cmd, a.options_health, a.seconds, a.permission) == ("feed-check", True, 900, "a made-up basis for this use")
        *shown, where, last = said.stdout.splitlines()
        kept = where.removeprefix("report: ")
        assert said.returncode == 0 and last == f"exit: {code}" and shown == (["report 2"] if code == 2 else []) and "three lines" in said.stderr
        assert os.path.dirname(kept) == str(t.home) and oct(os.stat(kept).st_mode & 0o777) == "0o600" and open(kept).read() == f"report {code}\n"
        os.remove(kept)
    # after a lost page: is one still running, and what the reports hold, each line with its file's name; nothing is started
    whole, early = (str(t.home / f"options-health-20270202T12{m}40Z.txt") for m in ("01", "30"))
    held = {path: check(world, Venue(Sim()), seconds=seconds) for path, seconds in ((whole, 900), (early, 10))}
    assert outcomes(held[whole]) == (od.USABLE, od.USABLE) and outcomes(held[early]) == (od.UNDETERMINED, od.HISTORY)
    for path, rep in held.items():
        with open(path, "w") as f, contextlib.redirect_stdout(f):
            cli._p(rep)
    for still, says in ((0, "a check is still running"), (1, "no check is running")):
        (t.bin / "pgrep").write_text(f'#!/bin/sh\n[ "$*" = "-u kt -f feed-check --options-health" ] || exit 9\nexit {still}\n')
        (t.bin / "pgrep").chmod(0o755)
        first, *shown = t.paste(look).stdout.splitlines()
        assert first == says and t.called() == []
        for path, rep in held.items():
            lines = [line.removeprefix(path + ":").strip().rstrip(",") for line in shown if line.startswith(path + ":")]
            assert [line.split('"')[1] for line in lines] == ["ended", "history", "outcome", "why", "started_utc", "stream", "outcome", "why"], lines
            assert lines[0] == f'"ended": "{od.TIME_UP}"' and (lines[6], lines[2]) == tuple(f'"outcome": "{x}"' for x in outcomes(rep))
        assert len(shown) == 16
    # and closed again: the switch, the grant, the permission
    shown = t.paste(after, "the owner")
    withdrawn, revoked = t.called()
    assert shown.returncode == 0 and t.settings() == {**before, "options_health": {"enabled": False, "server_region": "US-OH"}}
    assert (withdrawn.cmd, withdrawn.source) == ("data-withdraw", "deribit") and (revoked.pm_cmd, revoked.use, revoked.by) == ("revoke", "diagnostic", "the owner")
    assert "the options health check is off" in refused()
    assert cli.cmd_data_withdraw(withdrawn, conf(world)) == 0
    with pytest.raises(guards.DataNotGranted, match="withdrawn"):
        series.options_route_check(control, ROUTE, "health")()
    assert cli.cmd_permit(revoked, conf(world)) == 0
    with pytest.raises(guards.NotReleased, match="no permission is in force"):
        series.options_route_check(control, ROUTE, "health")()


def test_with_its_real_threads_and_waits_it_runs_for_its_time_and_stops_clean(world, monkeypatch):
    """Six seconds of real time: the pump's own threads and its clock, in the place of `Sim`."""
    monkeypatch.setattr(fc, "MIN_SECONDS", 3)
    monkeypatch.setattr(deribit, "MIN_START_GAP_S", 0.01)       # TEST ONLY: the pace has its own test above

    class RealTime:
        now_ns, sleep, __call__ = staticmethod(world.clock.now_ns), staticmethod(time.sleep), staticmethod(world.clock)
    at = world.clock()
    v = Venue(RealTime(), from_ms=at - 25 * HOUR, until_ms=at)
    for ts in range(at, at + 20_000, 300):
        v.add(v.more(ts))
    before, threads = files(world.state_dir), set(threading.enumerate())
    rep = od.run(state_dir=world.state_dir, stop_files=world.stops, permission=PERMISSION, seconds=6, signals=False, clock=world.clock,
                 connect=v.connect, get=v.get, options_route=ROUTE)
    assert len(v.sockets) == 1 and v.sockets[0].closed and world.sockets == [] and world.calls == 0 and set(threading.enumerate()) <= threads
    assert rep["ran_its_whole_time"] is True and outcomes(rep) == (od.UNDETERMINED, od.UNDETERMINED), (rep["stream"], rep["history"])
    assert rep["stream"]["trades"] >= 10 and "nothing to compare it with" in rep["stream"]["why"] and rep["history"]["start"]["complete"] is True and "no five-minute update" in rep["history"]["why"]
    assert {k: x for k, x in files(world.state_dir).items() if k != "shadow.lock"} == before


@pytest.mark.parametrize("what", ["openings", "requests"])
def test_what_is_still_open_when_the_check_returns_is_named(world, monkeypatch, what):
    """Each thread of the pump is waited for 5 s and no longer (here 0.1 s, for the test): an opening or an answer that takes longer is
    still under way when the report is made, and the report says so."""
    monkeypatch.setattr(fc, "MIN_SECONDS", 1)
    monkeypatch.setattr(pump.Pump, "stop", functools.partialmethod(pump.Pump.stop, 0.1))
    come, v = threading.Event(), Venue(world.clock)
    v.sim = type("RealTime", (), dict(now_ns=staticmethod(world.clock.now_ns), sleep=staticmethod(time.sleep), __call__=staticmethod(world.clock)))()

    def slow(*a, **kw):
        come.wait(20)
        raise TimeoutError("made up")
    rep = od.run(state_dir=world.state_dir, stop_files=world.stops, permission=PERMISSION, seconds=3, signals=False, clock=world.clock, options_route=ROUTE,
                 connect=slow if what == "openings" else v.connect, get=slow if what == "requests" else v.get)
    come.set()
    assert rep["still_open_at_the_end"] == {"openings": 0, "requests": 0, what: 1} and rep["ran_its_whole_time"] is True


@pytest.mark.parametrize("where", ["handshake", "closing message"])
def test_the_engine_s_own_websocket_client_brings_the_server_s_words_to_the_outcome(world, where, monkeypatch):
    """`WsClient` itself on one end of a socket pair, as the check opens it, and the pump's own threads: the words above are not only
    the fakes'. The text of a refusal comes a little after its status here, and the check waits for it, as no feed does."""
    asked = []

    def refuses(sock):
        sock.recv(65536)
        sock.sendall(b"HTTP/1.1 403 Forbidden\r\nContent-Length: %d\r\n\r\n" % len(COUNTRY_PAGE))
        time.sleep(0.1)
        sock.sendall(COUNTRY_PAGE)

    def closes(frame, sock):
        while asked[-1:] != ["public/subscribe"]:
            m = json.loads(_client_frame(sock))
            asked.append(m["method"])
            frame(0x1, json.dumps({"jsonrpc": "2.0", "id": m["id"], "result": m["params"].get("channels", "ok")}).encode())
        frame(0x8, (1008).to_bytes(2, "big") + b"Access from your region is not permitted")

    def near(host, path, **kw):
        a, b = socket.socketpair()
        b.settimeout(5)
        threading.Thread(target=refuses if where == "handshake" else functools.partial(_serve, steps=[closes]), args=(b,), daemon=True).start()
        return WsClient(host, path, sock=a, **kw)
    monkeypatch.setattr(od.wsclient, "WsClient", near)
    rep = od.run(state_dir=world.state_dir, stop_files=world.stops, permission=PERMISSION, seconds=30, signals=False, clock=world.clock,
                 get=lambda *a: (503, b""), options_route=ROUTE)
    assert rep["stream"]["outcome"] == od.PLACE and rep["ended"] == f"the stream: {od.PLACE}" and rep["seconds_run"] <= 5
    assert rep["stream"]["why"].startswith("HTTP 403: " if where == "handshake" else "closing code 1008: ") and "made.up" not in json.dumps(rep)
    assert rep["stream"]["connections_tried"] == 1 and rep["stream"]["subscriptions_confirmed"] == (where != "handshake")


# ------------------------------------------------------------------------------------------------ the outcomes' own order
BOTH = dict(ended=od.TIME_UP, offset=(-40, 40), answers=29, last=T0 + 14 * MIN, refusal=None, failures=Counter(), bad=Counter())
STREAM = dict(BOTH, trades=40, expected=40, compared=T0 + 14 * MIN, missed=0, late=0, tried=1, opened=1, confirmed=1, drops=0, future=0)
HIST = {**dict(BOTH, trades=4000, asked=28, spent=0, loaded=True, absent=0, quiet_minutes=3, open_faults=0, iv=Counter({"5 to 500": 4000}), subscribed=True, pages=27,
               splits=0, full=0, due=3, late=0, on_screen=3900, kept=3800, numbers=4000, numbers_missing=0, unsettled=0, healthy=True, unread=0), "held up": 0}
DOWN, APART = Counter({od.Said(od.OUTAGE, "HTTP 503"): 2}), (3000, 3100)
REDIRECTS, PLACED, ODD = Counter({od.Said(od.UNDETERMINED, "HTTP 302"): 1}), od.Said(od.PLACE, "x"), Counter(iv=1)


@pytest.mark.parametrize("change,outcome", [
    ({}, od.USABLE), ({"ended": "x"}, od.UNDETERMINED), ({"trades": 4}, od.UNDETERMINED), ({"confirmed": 0, "trades": 0}, od.SUBSCRIPTION),
    ({"confirmed": 0, "trades": 0, "ended": "x"}, od.UNDETERMINED), ({"tried": 0, "opened": 0, "confirmed": 0}, od.UNDETERMINED),
    ({"opened": 0, "confirmed": 0, "failures": DOWN}, od.OUTAGE), ({"opened": 0, "confirmed": 0, "failures": REDIRECTS}, od.UNDETERMINED),
    ({"drops": 1, "opened": 2}, od.OUTAGE), ({"failures": DOWN}, od.OUTAGE), ({"missed": 1, "ended": "x"}, od.SUBSCRIPTION), ({"late": 1}, od.SUBSCRIPTION),
    ({"bad": ODD, "offset": APART}, od.INCOMPATIBLE), ({"missed": 1, "offset": APART}, od.UNDETERMINED), ({"offset": None}, od.UNDETERMINED),
    ({"missed": 1, "offset": None}, od.UNDETERMINED), ({"offset": None, "answers": 0, "expected": 0}, od.UNDETERMINED), ({"offset": None, "drops": 1, "ended": "x"}, od.OUTAGE),
    ({"expected": 0}, od.UNDETERMINED), ({"compared": T0 + 14 * MIN - 1}, od.UNDETERMINED), ({"expected": 0, "drops": 1}, od.OUTAGE),
    ({"refusal": PLACED, "bad": ODD}, od.PLACE), ({"future": 1}, od.INCOMPATIBLE), ({"future": 1, "offset": None}, od.UNDETERMINED)])
def test_the_stream_s_outcome_is_the_first_its_facts_show(change, outcome):
    assert od.stream_outcome({**STREAM, **change}).outcome == outcome


@pytest.mark.parametrize("change,outcome", [
    ({}, od.USABLE), ({"ended": "x"}, od.UNDETERMINED), ({"due": 0}, od.UNDETERMINED), ({"held up": 3}, od.UNDETERMINED), ({"late": 1, "ended": "x"}, od.HISTORY),
    ({"loaded": False, "due": 0}, od.HISTORY), ({"loaded": False, "due": 0, "ended": "x"}, od.UNDETERMINED), ({"trades": 0}, od.UNDETERMINED),
    ({"trades": 0, "splits": 27, "loaded": False}, od.HISTORY),
    ({"trades": 0, "absent": 2}, od.HISTORY), ({"quiet_minutes": 60}, od.HISTORY), ({"quiet_minutes": 59}, od.USABLE), ({"absent": 1}, od.HISTORY),
    ({"full": 1}, od.UNDETERMINED), ({"spent": 1, "ended": "x"}, od.HISTORY), ({"open_faults": 1}, od.HISTORY), ({"failures": DOWN}, od.OUTAGE),
    ({"failures": DOWN, "late": 1}, od.OUTAGE), ({"failures": DOWN, "pages": 0}, od.OUTAGE), ({"failures": REDIRECTS, "pages": 0}, od.UNDETERMINED),
    ({"unread": 1}, od.UNDETERMINED), ({"unread": 1, "late": 1}, od.UNDETERMINED), ({"unread": 1, "loaded": False, "due": 0}, od.UNDETERMINED),
    ({"unread": 1, "failures": DOWN}, od.OUTAGE), ({"unread": 1, "bad": ODD}, od.INCOMPATIBLE), ({"unread": 1, "refusal": PLACED}, od.PLACE),
    ({"asked": 0, "pages": 0, "loaded": False, "subscribed": False}, od.UNDETERMINED), ({"bad": ODD, "late": 1}, od.INCOMPATIBLE),
    ({"offset": APART, "late": 1}, od.UNDETERMINED), ({"iv": Counter({"zero or less": 10})}, od.UNDETERMINED),
    ({"iv": Counter({"1 to 5": 6, "5 to 500": 5})}, od.UNDETERMINED), ({"iv": Counter({"1 to 5": 4, "5 to 500": 5})}, od.USABLE),
    ({"iv": Counter({"5 to 500": 5, "above 500": 6})}, od.INCOMPATIBLE), ({"iv": Counter({"5 to 500": 6, "above 500": 5})}, od.USABLE),
    ({"iv": Counter({"above 500": 6}), "failures": DOWN}, od.INCOMPATIBLE), ({"iv": Counter({"above 500": 6}), "loaded": False, "ended": "x"}, od.UNDETERMINED),
    ({"kept": 1950}, od.INCOMPATIBLE), ({"kept": 1951}, od.USABLE), ({"kept": 0, "on_screen": 0}, od.INCOMPATIBLE), ({"kept": 0, "loaded": False}, od.HISTORY),
    ({"numbers_missing": 1}, od.UNDETERMINED), ({"numbers_missing": 1, "late": 1}, od.HISTORY), ({"healthy": False}, od.UNDETERMINED),
    ({"unsettled": 1, "healthy": False}, od.HISTORY), ({"unsettled": 1, "due": 0}, od.HISTORY), ({"offset": None}, od.UNDETERMINED),
    ({"offset": None, "failures": DOWN, "pages": 0, "answers": 0}, od.OUTAGE), ({"refusal": PLACED, "bad": ODD}, od.PLACE)])
def test_the_history_s_outcome_is_the_first_its_facts_show(change, outcome):
    assert od.history_outcome({**HIST, **change}).outcome == outcome


def test_the_outcomes_are_a_closed_set():
    assert len(set(od.OUTCOMES)) == 9 and od.NOT_SHOWN and all(x in od.OUTCOMES for x in od.FINAL)
