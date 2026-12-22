"""Which markets each Kalshi connection must carry, kept in step with the exchange's listing.

The research collector did this for its own record (handoff, `live/feeds.py`, `KalshiFeed.refresh`): every 15 seconds
it asked for the series' markets that were "listed, open or just closed" and subscribed, on the connection it had, to
any that were new. A live engine has to do the same, or the next market's book would not be there at its open. Nothing
in this module decides anything about an order, and nothing in it opens a connection: it answers "what should be
subscribed" and hands texts to the connection runner (`pump.Pump.send`).

  parse_markets   the engine's own reading of a listing answer (the frozen code reads the raw text itself)
  paged           a listing that may take several requests, as one text
  Subscriber      keeps one connection's market subscriptions equal to a wanted list, and knows what was confirmed
  Series          the 15-minute series: which markets to follow, and what the listing says about each
  Ladder          the hourly ladder: which strikes' books to hold so that the ten around the strike are always there

A market is added the way the collector added it: the channel's `subscribe` again, with the new tickers (Kalshi's
documentation, read 2026-12-20: it "is applied to the existing `sid`: on channels with a market filter it adds the
listed markets and returns `ok`"). The research record therefore already shows how the exchange answers, and the
frozen code was written on that record. Markets are never taken off: "When a market is determined, the server sends
an empty `orderbook_snapshot` for it and removes it from the subscription."

One subscription per channel per connection, always ("a connection holds at most one subscription to each channel").
If the exchange refuses a command that adds several markets, each of them is asked for again in a command of its own,
one at a time, so that one refused name does not cost the rest (D13; the handoff: "subscribe per market so one refusal
does not cost the rest"). Only a market refused on its own counts as refused. A market refused alone is not asked for
again on that connection; while it is still wanted, `check` keeps the feed unhealthy, which blocks every decision
that reads it, and no book of it is ever made up (a missing book is never an empty one). PROVISIONAL (owner, 22
December 2026) and unverified on real feeds: (d) of `sources.PROVISIONAL_CONNECTION_LIMITS`.

After a break in the numbering of any subscription of the connection, every book of the connection is in doubt. The
subscriber asks, on the same connection, for fresh whole books of every market of the book subscription that is still
open and that the 5 pm policy allows (`update_subscription` with `get_snapshot`, D5), and ends the connection if they
have not all come within `RESNAP_WITHIN_MS`, if the request is refused, or after `MAX_RESNAPS` requests on one
connection. Until then the hub is unhealthy (`live.RawHub.gap_conn`); the books return one by one with their snapshots.

Not known until a connection has met the host, and therefore measured, not assumed (`Subscriber.report`): how long
after the answer the book snapshot of an added market arrives, and whether one arrives for a market that has not
opened yet. Without a snapshot the frozen pass has no book for that market and the rule gives no order in it.
"""
from __future__ import annotations

import bisect
import json
import re
from datetime import datetime
from decimal import Decimal

from .. import fivepm
from ..engine import Health
from ..exchange import ExchangeError
from . import sources

PASSING_CODES = frozenset({10, 18, 25, 27})   # the same as `pump.PASSING_ERRORS`: the connection or a subscription broke

MS = 1_000_000
REPLY = re.compile(r'"type"\s*:\s*"(?:ok|subscribed|unsubscribed|error)"')
SNAPSHOT = re.compile(r'"type"\s*:\s*"orderbook_snapshot"')
TICKER = re.compile(r'"market_ticker"\s*:\s*"([^"]+)"')
INDEX = re.compile(r'^\{\s*"type"\s*:\s*"cfbenchmarks_value"')
BOOK = "orderbook_delta"
KEEP_AFTER_CLOSE_S = 180            # the collector's rule: a market is followed until this long after its close
LISTED_BACK_S = 900                 # how far back the listing request reaches, so that a result is seen when it comes
LISTED_AHEAD_S = 3600               # and how far ahead: the collector's own bound (operational handoff, section 3.3: "Both bounds
#                                     matter: the listing is sorted latest first and capped"), so that markets far ahead never fill
#                                     the answer and push out the one that is open
REPLY_TIMEOUT_MS = 10_000           # a subscription command unanswered for this long is a fault
RESNAP_WITHIN_MS = 10_000           # after a break, every book in doubt must have a fresh snapshot within this, or the connection ends
MAX_RESNAPS = 3                     # requests for fresh books on one connection; a break after that ends the connection
#                                     Both PROVISIONAL (owner, 22 December 2026) and unverified on real feeds: (b) of
#                                     `sources.PROVISIONAL_CONNECTION_LIMITS`
OPEN_AFTER_CLOSE_S = 5              # a market counts as open for a fresh book until this long after its close (the collector's rule)
ENVELOPE = re.compile(r'^\{\s*"type"\s*:\s*"([a-z_0-9]+)"\s*,\s*"sid"\s*:\s*(\d+)\s*,\s*"seq"\s*:\s*(\d+)\s*[,}]')
LADDER_AROUND = 8                   # strikes held each side of a level; the rule reads five each side of the strike
LADDER_LEAD_S = 120                 # a strike is subscribed this long before the listing says it opens
LADDER_KEEP_S = 3600                # hourly strikes stay in the listing handed to the rule this long after their close
MAX_PAGES = 20


def epoch_s(v) -> int | None:
    """An ISO time of the listing ("2026-11-29T10:30:00Z") as epoch seconds; None when it is not one."""
    try:
        return int(datetime.fromisoformat(str(v).replace("Z", "+00:00")).timestamp())
    except (ValueError, TypeError):
        return None


def parse_markets(raw: str) -> tuple[list[dict], str]:
    """(markets, cursor) of a `GET /markets` answer, for the engine's own use. Numbers are read as Decimal. A market
    without a ticker or without readable open and close times is left out. `status` is the market's own word
    (`initialized`, `active`, `closed`, `determined`, `finalized` ...), which is not the word the listing's filter takes."""
    d = json.loads(raw, parse_float=Decimal)
    if not isinstance(d, dict):
        raise ValueError("a listing answer is a JSON object")
    out = []
    for m in d.get("markets") or []:
        if not isinstance(m, dict) or not m.get("ticker"):
            continue
        open_s, close_s = epoch_s(m.get("open_time")), epoch_s(m.get("close_time"))
        if open_s is None or close_s is None or close_s <= open_s:
            continue
        strike, value = m.get("floor_strike"), m.get("expiration_value")
        try:
            strike = None if strike in (None, "") else Decimal(str(strike))
            value = None if value in (None, "") else Decimal(str(value))
        except ArithmeticError:
            continue
        out.append({"ticker": str(m["ticker"]), "event": str(m.get("event_ticker") or ""), "open_s": open_s, "close_s": close_s,
                    "status": str(m.get("status") or ""), "result": str(m.get("result") or "") or None, "floor_strike": strike,
                    "expiration_value": value, "price_ranges": m.get("price_ranges")})
    return out, str(d.get("cursor") or "")


def paged(fetch, query: dict, *, max_pages: int = MAX_PAGES) -> str:
    """A listing that may not fit one answer, as one JSON text `{"markets": [...]}`: `fetch(query)` is called with the
    returned `cursor` until the exchange returns none ("stop when the returned cursor is empty"), and a market that
    appears on two pages is kept once ("Deduplicate by ticker"). A listing that does not end is an error, never a
    silently shortened list: the ladder's window is counted in strikes, so a missing strike would move it."""
    seen, out, cursor = set(), [], None
    for _ in range(max_pages):
        d = json.loads(fetch(dict(query, cursor=cursor) if cursor else dict(query)))
        if not isinstance(d, dict):
            raise ExchangeError("a listing answer is not a JSON object")
        for m in d.get("markets") or []:
            if isinstance(m, dict) and m.get("ticker") not in seen:
                seen.add(m.get("ticker"))
                out.append(m)
        cursor = d.get("cursor")
        if not cursor:
            return json.dumps({"markets": out}, separators=(",", ":"))
    raise ExchangeError(f"a listing did not end within {max_pages} pages")


class Subscriber:
    """One connection's market subscriptions, kept equal to `wanted`.

    When a connection opens, its opening commands name the markets wanted at that moment (`tickers()` is read by the
    connecting thread). Everything after that happens in the pump's thread: a market wanted later is added with one
    command per channel, one command in flight per channel, and every command is matched with the exchange's answer.
    Nothing is assumed: a market counts as carried only when the exchange has said so, and a command that is refused,
    answered without the market, or not answered is a fault of that connection. A market the exchange has confirmed
    once on a connection is never asked for again on it (the exchange drops determined markets itself, and asking
    again for one could only be refused)."""

    def __init__(self, pump, source: str, channels, *, reply_timeout_ms: int = REPLY_TIMEOUT_MS, first_id: int = 100,
                 resnap_within_ms: int = RESNAP_WITHIN_MS, max_resnaps: int = MAX_RESNAPS):
        self.pump, self.source, self.channels = pump, source, tuple(channels)
        self.reply_timeout_ms, self.resnap_within_ms, self.max_resnaps = reply_timeout_ms, resnap_within_ms, max_resnaps
        self.wanted: tuple[str, ...] = ()               # replaced whole, never changed in place: another thread reads it
        self.next_id = first_id
        self.faults: list[dict] = []                    # every fault of every connection, for the report
        self.sent = 0
        self.first_snapshot_ms: list[int] = []          # asked -> first book snapshot, per market and connection
        self.no_snapshot = 0                            # markets a connection carried to its end without one
        self.recoveries: list[dict] = []                # every break and what became of it, for the report (D5)
        self.isolations: list[dict] = []                # every refused command of several markets, asked again one by one (D13)
        self.gen = None
        self.policy = None                              # `fivepm.Policy`: names it withholds are never wanted, never asked for
        self.close_of = None                            # ticker -> its close (epoch s) or None: which markets are still open
        self._reset(None)
        pump.watch(source, self.on_event)
        if BOOK in self.channels:
            pump.recovers[source] = self                # breaks in its numbering are recovered here, not by ending the connection

    def _reset(self, gen: int | None) -> None:
        if self.gen is not None and BOOK in self.channels:
            self.no_snapshot += sum(1 for t in self.ever[BOOK] if t not in self.snapshot_ms)
        self.gen = gen                                  # the connection that is up, by the source's own count
        self.sids: dict[str, int] = {}
        self.ever: dict[str, set] = {c: set() for c in self.channels}        # confirmed on this connection, at any time
        self.listed: dict[str, set] = {c: set() for c in self.channels}      # the exchange's latest full list, where it gave one
        self.refused: dict[str, set] = {c: set() for c in self.channels}     # refused on this connection: not asked again on it
        self.flying: dict[int, tuple] = {}              # command id -> (channel, tickers, sent ms)
        self.asked_ms: dict[str, int] = {}
        self.snapshot_ms: dict[str, int] = {}
        self.fault: dict | None = None                  # the latest fault of THIS connection
        self.mine: list[dict] = []                      # every fault of THIS connection
        self.asked_again = False
        self.alone: dict[str, list] = {c: [] for c in self.channels}         # markets to ask for one at a time after a refusal (D13)
        self.seq: dict[int, int] = {}                   # subscription -> the last number seen on this connection
        self.breaks = 0                                 # breaks in the numbering seen on this connection
        self.resnaps = 0                                # requests for fresh books sent on this connection
        self.resnap_ids: set = set()
        self.recovery: dict | None = None               # the break being recovered: since (ms), books awaited, request id
        self.ending = False                             # this subscriber has asked for the connection to end: nothing more is asked on it

    # ---- read by the connecting thread
    def tickers(self) -> list[str]:
        return list(self.wanted)

    # ---- the pump's thread
    def _now_ms(self) -> int:
        return self.pump.clock.now_ns() // MS

    def on_event(self, kind: str, gen: int, payload, stamp: int | None = None) -> None:
        if kind == "connected":
            if self.recovery is not None:
                self._end_recovery("the connection ended first")
            self._reset(gen)
            named = tuple(payload or ())
            now = self._now_ms() if stamp is None else stamp // MS       # the opening commands went out as the connection came up
            if named:                                    # the opening commands, exactly as `sources.subscriptions` numbers them
                for cmd in sources.subscriptions(self.source, tickers=list(named)):
                    channel = cmd["params"]["channels"][0]
                    if channel in self.channels:
                        self.flying[cmd["id"]] = (channel, named, now)
                for t in named:
                    self.asked_ms[t] = now
            self._sync()
        elif kind == "closed" and gen == self.gen:
            if self.recovery is not None:
                self._end_recovery("the connection ended first")
            self._reset(None)

    def want(self, tickers) -> None:
        tickers = {str(t) for t in tickers}
        if self.policy is not None:
            tickers = set(self.policy.names(sorted(tickers)))
        self.wanted = tuple(sorted(tickers))
        self._sync()

    def _fault(self, what: str, **more) -> None:
        self.fault = {"ts": self._now_ms(), "source": self.source, "connection": self.gen, "what": what, **more}
        self.faults.append(self.fault)
        self.mine.append(self.fault)

    def _sync(self) -> None:
        if self.gen is None:
            return
        for channel in self.channels:
            if any(c == channel for c, _, _ in self.flying.values()):
                continue                                 # one command at a time per channel: its answer comes first
            alone = self.alone[channel]
            while alone and (alone[0] not in self.wanted or alone[0] in self.ever[channel] or alone[0] in self.refused[channel]):
                alone.pop(0)
            if alone:
                need = [alone.pop(0)]                    # after a refusal of several: one market per command (D13)
            else:
                need = [t for t in self.wanted if t not in self.ever[channel] and t not in self.refused[channel]]
            if not need:
                continue
            cmd = sources.market_subscribe(channel, need, self.next_id, policy=self.policy)
            if self.pump.send(self.source, self.gen, json.dumps(cmd)):
                now = self._now_ms()
                self.flying[cmd["id"]] = (channel, tuple(need), now)
                for t in need:
                    self.asked_ms.setdefault(t, now)
                self.next_id += 1
                self.sent += 1

    def on_message(self, raw: str, stamp: int = 0, number: int = 0) -> None:
        """Every message of the connection passes here: its numbering is checked, and book snapshots and the answers
        to commands are read."""
        head = raw[:240]
        env = ENVELOPE.match(head)
        d = None
        if env is not None:
            sid, seq = int(env.group(2)), int(env.group(3))
        elif '"seq"' in head or REPLY.search(head) is not None:
            try:
                d = json.loads(raw)
            except ValueError:
                return
            if not isinstance(d, dict):
                return
            sid, seq = d.get("sid"), d.get("seq")
        else:
            sid = seq = None
        if self.gen is not None and type(sid) is int and type(seq) is int:
            last = self.seq.get(sid)
            self.seq[sid] = seq
            if last is not None and seq != last + 1:
                self._broke(sid, last + 1, seq, stamp, number)
        if SNAPSHOT.search(head) is not None:
            m = TICKER.search(raw)
            if m is not None and self.gen is not None:
                ticker = m.group(1)
                if ticker not in self.snapshot_ms:
                    if ticker in self.asked_ms:
                        self.first_snapshot_ms.append(stamp // MS - self.asked_ms[ticker])
                self.snapshot_ms[ticker] = stamp // MS
                r = self.recovery
                if r is not None and ticker in r["awaited"] and stamp >= r["since_ns"]:
                    r["awaited"].discard(ticker)
                    if not r["awaited"]:
                        self._recovered(number, stamp)
            return
        if d is None or REPLY.search(head) is None:
            return
        kind, msg, cmd_id = d.get("type"), d.get("msg"), d.get("id")
        if type(cmd_id) is int and cmd_id in self.resnap_ids:
            self._resnap_answer(kind, msg, cmd_id, number)
            return
        flown = self.flying.pop(cmd_id, None) if isinstance(cmd_id, int) and not isinstance(cmd_id, bool) else None
        if kind == "subscribed":
            if isinstance(msg, dict) and msg.get("channel") in self.channels and isinstance(msg.get("sid"), int):
                self.sids[msg["channel"]] = msg["sid"]
                if flown is not None and flown[0] == msg["channel"]:
                    self.ever[flown[0]].update(flown[1])
        elif kind == "ok":
            channel = flown[0] if flown is not None else next((c for c, s in self.sids.items() if s == d.get("sid")), None)
            if channel is None:
                return
            listed = msg.get("market_tickers") if isinstance(msg, dict) else None
            if isinstance(listed, list):
                self.listed[channel] = {str(t) for t in listed}
                held = self.refused[channel] & self.listed[channel]
                if held:                                 # the exchange's own list shows them in the subscription after all
                    self.refused[channel] -= held
                    self.ever[channel] |= held
            if flown is not None:
                missing = [t for t in flown[1] if t not in self.listed[channel]] if isinstance(listed, list) else []
                self.ever[channel].update(t for t in flown[1] if t not in missing)
                if missing:
                    self.refused[channel].update(missing)
                    self._fault("the exchange's answer does not list a market that was asked for", channel=channel, tickers=missing)
        elif kind == "error":
            m = msg if isinstance(msg, dict) else {}
            if flown is not None:
                code = m.get("code")
                if code not in PASSING_CODES:
                    self._account(number, cmd_id)        # judged here: unhealthy while a refused market is wanted
                if len(flown[1]) > 1 and code not in PASSING_CODES:
                    self.alone[flown[0]].extend(t for t in flown[1] if t not in self.alone[flown[0]])
                    self.isolations.append({"ts": stamp // MS, "source": self.source, "connection": self.gen, "channel": flown[0],
                                            "markets": len(flown[1]), "code": code, "msg": str(m.get("msg"))[:200]})
                else:
                    self.refused[flown[0]].update(flown[1])
                    self._fault("a subscription command was refused", code=code, msg=str(m.get("msg"))[:200], channel=flown[0], tickers=list(flown[1]))
            elif cmd_id is None:
                self._fault("error from the exchange", code=m.get("code"), msg=str(m.get("msg"))[:200])
            else:
                return
        elif kind == "unsubscribed":
            ended = [c for c, s in self.sids.items() if s == d.get("sid")]
            for channel in ended:
                del self.sids[channel]
                self._fault("the exchange ended a subscription", channel=channel)
            return                                       # the connection is to be replaced; nothing more is asked on it
        else:
            return
        self._sync()

    # ---- a break in the numbering (D5)
    def _hub(self):
        """The hub, when this source is the one whose health it keeps (the 15-minute connection); None otherwise."""
        return self.pump.hub if self.pump.routes.get(self.source, (None, None))[0] == "kalshi" else None

    def _account(self, number: int, cmd_id) -> None:
        hub = self._hub()
        if hub is not None and type(cmd_id) is int:
            hub.account(number, cmd_id)

    def in_doubt(self, now_s: int) -> list[str]:
        """The markets of the book subscription whose books a break leaves in doubt and that may be asked for again:
        confirmed on this connection, still open (until `OPEN_AFTER_CLOSE_S` after the close), and allowed by the 5 pm
        policy by the same tests that let them be subscribed (their close time; the policy's withheld names). A
        protected or excluded market is never asked for, on any path; none can be in the subscription to begin with."""
        out = []
        for t in sorted(self.ever.get(BOOK, ())):
            close = self.close_of(t) if self.close_of is not None else None
            if close is not None:
                if close <= now_s - OPEN_AFTER_CLOSE_S or fivepm.market_excluded(close) or fivepm.protected_close(close):
                    continue
            elif t not in self.wanted:
                continue
            out.append(t)
        return list(self.policy.names(out)) if self.policy is not None else out

    def _broke(self, sid: int, expected: int, got: int, stamp: int, number: int) -> None:
        """A break in the numbering of subscription `sid`: ask for fresh books of every market in doubt."""
        self.breaks += 1
        if self.ending:
            return                                       # the connection is being replaced: its books come with the next one
        now_ms = stamp // MS
        if self.recovery is None:
            self.recovery = {"since_ns": stamp, "since_ms": now_ms, "connection": self.gen, "number": number, "breaks": 0, "requests": 0,
                             "awaited": set(), "asked": 0}
        r = self.recovery
        r["breaks"] += 1
        r["since_ns"] = stamp                            # a snapshot must come after the LAST break to count
        tickers = self.in_doubt(stamp // 1_000_000_000)
        known = {t for t in tickers if t in self.snapshot_ms}   # a book that was never known is not restored by waiting for it
        r["awaited"], r["asked"] = set(known), len(tickers)
        sid_book = self.sids.get(BOOK)
        if self.resnaps >= self.max_resnaps:
            self._give_up(f"numbering broke on subscription {sid} after {self.resnaps} requests for fresh books on this connection")
            return
        if tickers and sid_book is not None:
            cmd = sources.market_snapshot(sid_book, tickers, self.next_id, policy=self.policy)
            if self.pump.send(self.source, self.gen, json.dumps(cmd)):
                self.resnap_ids.add(cmd["id"])
                self.next_id += 1
                self.resnaps += 1
                self.sent += 1
                r["requests"] += 1
        if not r["awaited"]:                             # no open book known on this connection: there is nothing to wait for
            self._recovered(number, stamp, "no open book known on this connection was in doubt" if not tickers else None)

    def _resnap_answer(self, kind, msg, cmd_id: int, number: int) -> None:
        if kind == "error":
            m = msg if isinstance(msg, dict) else {}
            self._account(number, cmd_id)
            if self.recovery is not None:
                self._give_up(f"the request for fresh books was refused (code {m.get('code')}: {str(m.get('msg'))[:200]})")

    def _recovered(self, number: int, stamp: int, result: str | None = None) -> None:
        r = self.recovery
        hub = self._hub()
        if hub is not None and not hub.recovered(number, self.breaks):
            self._give_up("the hub counted a break in the numbering that this subscriber did not see")
            return
        self._end_recovery(result or "fresh books on the same connection", ms=stamp // MS - r["since_ms"])

    def _give_up(self, why: str) -> None:
        if self.gen is not None and not self.ending:
            self.ending = True                           # asked once: the connection runner's own limits apply from here
            self.pump.reconnect(self.source, self.gen, f"{why}: reconnecting for fresh snapshots")
        self._end_recovery(f"the connection was ended: {why}")

    def _end_recovery(self, result: str, ms: int | None = None) -> None:
        r, self.recovery = self.recovery, None
        if r is None:
            return
        self.recoveries.append({"source": self.source, "connection": r["connection"], "ts": r["since_ms"], "breaks": r["breaks"],
                                "requests": r["requests"], "markets_asked": r["asked"], "books_awaited_at_the_end": len(r["awaited"]),
                                "result": result, "ms": ms})
        del self.recoveries[:-200]

    def missing(self) -> list[str]:
        """Wanted markets the exchange has not confirmed on the present connection, on every channel."""
        return [t for t in self.wanted if any(t not in self.ever[c] for c in self.channels)]

    def unanswered(self, now_ms: int) -> tuple | None:
        for cmd_id, (channel, _, sent_ms) in self.flying.items():
            if now_ms - sent_ms > self.reply_timeout_ms:
                return cmd_id, channel, now_ms - sent_ms
        return None

    def service(self, now_ms: int) -> None:
        """Once a second. A command the exchange has not answered in time gets a new connection, subscribed afresh,
        once; so do books still awaited `resnap_within_ms` after a break. The connection runner's own limits on
        reconnection apply."""
        r = self.recovery
        if r is not None and now_ms - r["since_ms"] > self.resnap_within_ms:
            self._give_up(f"{len(r['awaited'])} of {r['asked']} books had no fresh snapshot {self.resnap_within_ms} ms after a break in the numbering")
        late = self.unanswered(now_ms)
        if late is not None and self.gen is not None and not self.asked_again:
            self.asked_again = True
            self.pump.reconnect(self.source, self.gen, f"no answer to subscription command {late[0]} within {self.reply_timeout_ms} ms")

    def refused_wanted(self) -> list[str]:
        """Wanted markets the exchange refused on the present connection (on any channel)."""
        return [t for t in self.wanted if any(t in self.refused[c] for c in self.channels)]

    def check(self, now_ms: int) -> Health:
        """Unhealthy while the present connection has a fault of its own (an error that answers no command, an ended
        subscription), while a market it refused is still wanted, or while a command has gone unanswered too long. A
        market refused and no longer wanted no longer counts (D13): what is carried is known market by market. A
        missing connection is not judged here: the stream's own silence rule speaks for it."""
        if self.gen is None:
            return Health(True)
        refused = set(self.refused_wanted())
        for f in reversed(self.mine):
            if f.get("tickers") is None or set(f["tickers"]) & refused:
                return Health(False, f"{self.source}: {f['what']}" + (f" (code {f['code']}: {f['msg']})" if f.get("code") is not None else ""))
        late = self.unanswered(now_ms)
        if late is not None:
            return Health(False, f"{self.source}: no answer to a subscription command for {late[2]} ms ({late[1]})")
        return Health(True)

    def report(self) -> dict:
        waits = sorted(self.first_snapshot_ms)
        return dict(source=self.source, connection=self.gen, wanted=list(self.wanted), confirmed={c: sorted(self.ever[c]) for c in self.channels},
                    not_confirmed=self.missing(), waiting_for_an_answer=len(self.flying), commands_sent=self.sent, faults=list(self.faults),
                    numbering_breaks_on_this_connection=self.breaks, recoveries=list(self.recoveries[-20:]), isolated_refusals=list(self.isolations[-20:]),
                    book_snapshots=dict(markets_with_one=len(waits), carried_to_the_end_without_one=self.no_snapshot,
                                        without_one_now=sorted(t for t in self.ever.get(BOOK, ()) if t not in self.snapshot_ms),
                                        ms_from_asking_to_the_first=dict(median=waits[len(waits) // 2], worst=waits[-1]) if waits else None))


class Series:
    """The 15-minute series as its listing shows it. `on_listing` is the handler of the listing poll: the same raw text
    goes to the frozen code untouched; here it is read once more for the engine, which must know which markets to
    subscribe to, their terms, and their results."""

    def __init__(self, series: str, sub: Subscriber | None = None, *, keep_after_close_s: int = KEEP_AFTER_CLOSE_S, listed_back_s: int = LISTED_BACK_S):
        self.series, self.sub = series, sub
        self.keep_after_close_s, self.listed_back_s = keep_after_close_s, listed_back_s
        self.markets: dict[str, dict] = {}
        self.fresh: list[str] = []                       # tickers listed for the first time, for whoever runs the markets to collect
        self.listings = self.unparsed = self.more_pages = self.other_series = 0
        self.excluded = 0                                # markets the 5 pm policy excludes, seen here all the same (never taken in)
        self.last_ms: int | None = None

    def query(self, now_s: int) -> dict:
        """The listing request. `min_close_ts` may be combined with no status filter (documented), and takes every
        market that closes within the next hour, plus those that closed in the last quarter of an hour: about twenty
        markets, far below the page's 200, so that one answer is the whole listing."""
        return {"series_ticker": self.series, "min_close_ts": (int(now_s) - self.listed_back_s) // 60 * 60,
                "max_close_ts": int(now_s) + LISTED_AHEAD_S, "limit": 200}

    def on_listing(self, raw: str, stamp: int, number: int = 0) -> None:
        now_s = stamp // 1_000_000_000
        self.listings += 1
        self.last_ms = stamp // MS
        try:
            markets, cursor = parse_markets(raw)
        except (ValueError, ArithmeticError):
            self.unparsed += 1
            return
        if cursor:
            self.more_pages += 1                         # the request is sized so that this never happens; counted if it does
        for m in markets:
            if not m["ticker"].startswith(self.series + "-"):
                self.other_series += 1
                continue
            if fivepm.market_excluded(m["close_s"]):     # the 5 pm policy: no subscription, no run, no decision, nothing in its place
                self.excluded += 1
                continue
            old = self.markets.get(m["ticker"])
            if old is None:
                self.markets[m["ticker"]] = dict(m, first_listed_ms=self.last_ms, result_ms=self.last_ms if m["result"] else None)
                self.fresh.append(m["ticker"])
            else:
                if m["result"] and not old["result"]:
                    old["result_ms"] = self.last_ms      # known from this listing on, not before
                old.update(m)
        for ticker in [t for t, m in self.markets.items() if m["close_s"] < now_s - 4 * 3600]:
            del self.markets[ticker]                     # long over: forgotten
        if self.sub is not None:
            self.sub.want(self.following(now_s))

    def following(self, now_s: int) -> list[str]:
        """Listed and not closed for longer than the collector kept a market: what the connection should carry."""
        return sorted(t for t, m in self.markets.items() if m["close_s"] > now_s - self.keep_after_close_s)

    def open_at(self, second: int) -> dict | None:
        """The market whose life holds this second, if the listing has shown one."""
        for m in self.markets.values():
            if m["open_s"] <= second < m["close_s"]:
                return m
        return None

    def coming(self, now_s: int, n: int = 2) -> list[dict]:
        """The next markets to close, soonest first: the one that is open and the one after it."""
        return sorted((m for m in self.markets.values() if m["close_s"] > now_s), key=lambda m: m["close_s"])[:n]

    def take_fresh(self) -> list[dict]:
        out, self.fresh = [self.markets[t] for t in self.fresh if t in self.markets], []
        return out


class Ladder:
    """The hourly ladder's listing, and which of its strikes to hold books for.

    The rule reads, for a 15-minute market with strike K, the five strikes at or below K and the five above it, in the
    hourly event that closes at the next whole hour at or after the market's close (STRATEGY.md 4.4). Research had
    the exchange's candles for every strike; a live engine has only the books it subscribed to, so it must hold the ten
    the rule will read before it reads them. It holds `around` strikes each side of every level it is given (the
    strike of the market that is open, and the index, near which the next market's strike will fall), in EVERY event
    closing at the hours in question: which of two events closing together is the hour's ladder stays the frozen
    code's decision (`e021.ladder.listing_table`), made from the listing handed to it unfiltered."""

    def __init__(self, series: str, sub: Subscriber | None = None, *, around: int = LADDER_AROUND, lead_s: int = LADDER_LEAD_S, keep_s: int = LADDER_KEEP_S,
                 policy=None):
        self.series, self.sub, self.around, self.lead_s, self.keep_s = series, sub, around, lead_s, keep_s
        self.policy = policy if policy is not None else fivepm.Policy(series)       # the 5 pm policy, for this ladder's own series
        self.strikes: dict[str, dict] = {}               # ticker -> event, strike, open_s, close_s and the listing's own row
        self.listings = self.unparsed = 0
        self.protected_records = 0                       # records of a protected event that reached here all the same: never held
        self.version = 0                                 # counts changes of what is listed
        self.last_ms: int | None = None

    def query(self, now_s: int) -> dict:
        """Every market of the ladder's series closing from the hour that has begun to two hours on: the hour's own
        event, the next one, and whatever else closes at those instants. The listing's fetcher asks for it around the
        protected 5 pm instants (`fivepm.Policy.narrow`); `queries` gives the requests themselves."""
        hour = int(now_s) // 3600 * 3600
        return {"series_ticker": self.series, "min_close_ts": hour, "max_close_ts": hour + 7200, "limit": 1000}

    def queries(self, now_s: int) -> list[dict]:
        """The requests actually sent for `query(now_s)`: none of their close-time bounds holds a protected instant."""
        return self.policy.narrow(self.query(now_s))

    def _key(self) -> dict:
        return {t: (m["event"], m["strike"], m["open_s"], m["close_s"]) for t, m in self.strikes.items()}

    def on_listing(self, raw: str, stamp: int, number: int = 0) -> None:
        now_s = stamp // 1_000_000_000
        self.listings += 1
        self.last_ms = stamp // MS
        try:
            d = json.loads(raw)
            rows = d.get("markets") or []
        except (ValueError, AttributeError):
            self.unparsed += 1
            return
        before = self._key()
        for m in rows:
            if not isinstance(m, dict) or not str(m.get("ticker", "")).startswith(self.series + "-"):
                continue
            if self.policy.ladder_record(m) is not False:  # protected, or not to be told apart: never held, never handed on
                self.protected_records += 1
                continue
            open_s, close_s = epoch_s(m.get("open_time")), epoch_s(m.get("close_time"))
            try:
                strike = float(m["floor_strike"])
            except (KeyError, TypeError, ValueError):
                continue
            if open_s is None or close_s is None or not m.get("event_ticker") or strike != strike:
                continue
            self.strikes[str(m["ticker"])] = {"event": str(m["event_ticker"]), "strike": strike, "open_s": open_s, "close_s": close_s,
                                              "row": {"event_ticker": m["event_ticker"], "ticker": m["ticker"], "floor_strike": m["floor_strike"],
                                                      "open_time": m["open_time"], "close_time": m["close_time"]}}
        for ticker in [t for t, m in self.strikes.items() if m["close_s"] < now_s - self.keep_s]:
            del self.strikes[ticker]
        if before != self._key():
            self.version += 1

    def listing_rows(self) -> list[dict]:
        """The listing in the shape the frozen `listing_table` reads, every event included."""
        return [m["row"] for _, m in sorted(self.strikes.items())]

    def event_of(self, ticker: str) -> str | None:
        m = self.strikes.get(ticker)
        return None if m is None else m["event"]

    def wanted(self, now_s: int, closes, levels) -> list[str]:
        """The strikes to hold: `around` each side of every level, in every event that closes at the whole hour at or
        after one of the 15-minute closes given. The rule counts its five each side among the strikes "already open
        at the minute read"; a strike about to open is held ahead of that minute. So the window is taken twice, among
        the strikes open now and among those open within `lead_s`, and both are held: whichever the rule's own
        count turns out to be, its ten are inside."""
        hours = {h for h in (-(-int(c) // 3600) * 3600 for c in closes) if not fivepm.protected_close(h)}   # never a protected hour
        out = set()
        for horizon in (now_s, now_s + self.lead_s):
            by_event: dict[str, list] = {}
            for ticker, m in self.strikes.items():
                if m["close_s"] in hours and m["open_s"] <= horizon and m["close_s"] > now_s:
                    by_event.setdefault(m["event"], []).append((m["strike"], ticker))
            for rows in by_event.values():
                rows.sort()
                strikes = [s for s, _ in rows]
                for level in levels:
                    if level is None:
                        continue
                    j = bisect.bisect_right(strikes, float(level))               # strikes[j - 1] <= level < strikes[j], as the rule's `window`
                    out.update(t for _, t in rows[max(0, j - self.around):j + self.around])
        return sorted(out)

    def update(self, now_s: int, closes, levels) -> None:
        if self.sub is not None:
            self.sub.want(self.wanted(now_s, closes, levels))


def index_value(raw: str) -> float | None:
    """The value of an index message of Kalshi's stream, for the engine's own use (which ladder strikes to hold). The
    rule reads the raw message itself."""
    if INDEX.match(raw) is None:
        return None
    try:
        inner = json.loads(raw)["msg"]["data"]
        v = float((json.loads(inner) if isinstance(inner, str) else inner)["value"])
        return v if v > 0 else None
    except (ValueError, KeyError, TypeError):
        return None
