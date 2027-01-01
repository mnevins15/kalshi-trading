"""A strict stand-in for Kalshi's REST API, for the execution binding's tests (test_execution_binding.py). It is a
transport function the real client calls: nothing leaves the process, and no credential is real.

It follows the documentation as read for docs/EXECUTION_KEY.md, section 1, and is STRICT where the documentation is
silent, so that the engine is shown to work without relying on anything undocumented:

  - every request must carry a registered key and a valid signature of timestamp + method + path (no query), with a
    timestamp within 30 seconds; otherwise 401. A deleted key is unknown: 401.
  - scopes: every GET needs `read` (the balance also accepts `read::portfolio_balance`); the order needs
    `write::trade` (or `write`). No `write` scope grants `read`. Missing scope: 403.
  - a key locked to a subaccount: its portfolio reads act on that subaccount, and naming any other is refused (400).
    Undocumented, and refused here (403): the key list (GET /api_keys) and the account limits (GET /account/limits).
  - an order made on the website carries no subaccount identity: a request naming a subaccount does not match it,
    and a locked key never sees it (undocumented; the strict reading of "subaccount-scoped requests match rows
    created through the API with an explicit subaccount identity").
  - query parameters are checked per endpoint: an unknown one is a 400.
  - TWO HOSTS, and strict about them: a GET is served at the read host only and the order at the trading host only.
    Kalshi's trading hosts still answer GETs "during the transition"; this stand-in does not, so that the engine is
    shown never to rely on it. A request at the wrong host is answered 421, does nothing, and is kept in `misrouted`
    (which a test asserts is empty); `routes` holds every request's (method, host, path).

  - the order book: `asks` are what a `bid` (a YES buy) can take, `bids` what an `ask` (a NO buy: it sells YES into
    them, paying 1 - the bid) can take, best first. An IOC takes what is there at its price or better and the rest is
    cancelled. NOT documented, and so both are offered: whether a partly filled IOC whose rest was cancelled reads as
    `executed` or `canceled` (`partial_status`).
  - the later life of a market and of its records, each OFF by default: `settled` (its settlement is listed, and its
    position is not any more; the record is the exchange's own count, never behind the lists of orders and fills; NOT
    documented, and so both are offered: whether it counts opposing contracts before or after they net,
    `settlement_counts`, and whether its fee holds what the netted ones paid, `settlement_fees`), `archived` (an order
    and its fills are in the historical lists, instead of the live ones or beside them), `page` (so many records a
    page, each with the cursor to the next) and `view` (a test alters what one list shows: a conflict, a gap, a record
    twice).
  - an answer that is NOT the documented one, OFF by default (`raw`): a test writes what one path answers, status and
    bytes as they are (a 404, a page without its list or its cursor, text that is no JSON), for the reads it chooses.
  - the reads can be BEHIND the order (`lag`): Get Order "can briefly return 404 not_found or its previous state", and
    since 24 December 2026 the reads are served by another host than the order. A test chooses, per order, that it
    answers 404, that its fills are not listed yet, or that it shows without its fill, for a number of reads or until
    `caught_up`; or that its last fill is listed without its fee (`fee_late`), its own fee total being right or behind
    by as much (`total_late`), until `caught_up`. The order's own answer (`fill_count`) is never behind.

Every request is recorded with the key that signed it, so a test can assert which identity made which request.
Signatures: an HMAC per key stands in for the key pair (no `cryptography` needed); a key registered with a real
Ed25519 public key is verified as Kalshi would verify it.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import math
import os
import urllib.parse
from decimal import Decimal

from kalshi_trading.exchange import hand_over
from kalshi_trading.fees import OrderFeeTracker

PREFIX = "/trade-api/v2"
HOST = "external-api.kalshi.com"               # the trading host: the order (POST), and nothing else here
READ_HOST = "external-api-read.kalshi.com"     # the read host: every GET (Kalshi, 24 December 2026)
ABSENT = object()                    # a key whose list entry has no `subaccount` field at all


class Key:
    def __init__(self, kid, user, name, scopes, lock, public_key=None):
        self.kid, self.user, self.name, self.scopes, self.lock = kid, user, name, list(scopes), lock
        self.secret, self.public_key = os.urandom(16), public_key

    def entry(self) -> dict:
        e = {"api_key_id": self.kid, "name": self.name, "scopes": list(self.scopes)}
        if self.lock is not ABSENT:
            e["subaccount"] = self.lock
        return e

    @property
    def restricted(self) -> bool:
        return isinstance(self.lock, int) and not isinstance(self.lock, bool)


class StrictKalshi:
    QUERY = {"/api_keys": set(), "/account/limits": set(), "/exchange/status": set(), "/portfolio/balance": {"subaccount", "exchange_index"},
             "/portfolio/orders": {"ticker", "status", "cursor", "limit", "subaccount"},
             "/portfolio/fills": {"ticker", "order_id", "cursor", "limit", "subaccount"},
             "/portfolio/positions": {"ticker", "subaccount", "cursor", "limit", "settlement_status"},
             "/historical/positions": {"ticker", "event_ticker", "subaccount", "cursor", "limit"},
             "/portfolio/settlements": {"ticker", "subaccount", "cursor", "limit"},
             "/historical/cutoff": set(), "/historical/orders": {"ticker", "cursor", "limit", "subaccount"},
             "/historical/fills": {"ticker", "cursor", "limit", "subaccount"},
             "/series/fee_changes": {"series_ticker", "show_historical"}, "/events/fee_changes": {"event_ticker", "limit", "cursor"}}

    def __init__(self, clock, *, ticker="KXHIGHNY-27JAN01-T50", user="user-A"):
        self.clock = clock                       # milliseconds, the tests' Clock
        self.keys: dict[str, Key] = {}
        self.log: list[tuple] = []               # (key id, method, path, query, body, status)
        self.faults: dict[tuple, object] = {}    # (key id or "*", method, path) -> HTTP status, (status, error code), or an exception to raise
        self.raw: dict[tuple, object] = {}       # (method, path) -> fn(query) -> (status, bytes) answered AS IT IS (an answer that is
                                                 # not the documented one: no JSON, no list, no cursor...), or None: answered as ever
        self.orders: list[dict] = []
        self.fills: list[dict] = []
        self.balances: dict[tuple, Decimal] = {(user, 0): Decimal("25.0000")}
        self.asks: dict[str, list] = {}          # ticker -> [(yes price, count)] the next IOC buy of YES can take, lowest first
        self.bids: dict[str, list] = {}          # ticker -> [(yes price, count)] the next IOC buy of NO can take, highest first
        self.consume_depth = False               # off: every order is offered the listed levels whole (as before); on: taken once
        self.fee_step = Decimal("0.01")          # a fill's fee is rounded up to this; 0.0001 is a direct member's balance precision
        self.fee_unit = None                     # instead of that, the documented mechanics with their rebates, at this balance unit (direct: 0.0001)
        self.total_off = Decimal(0)              # what an order's own fee total shows more (or less) than its fills' fees
        self.partial_status = "executed"         # NOT documented: what a partly filled IOC reads as once its rest is cancelled
        self.answer_fill = None                  # None: the order's answer reports what was filled; a string: that instead; False: nothing
        self.answer_remaining = "0.00"           # what it reports as remaining (documented for an IOC: the final state); None: nothing
        self.settlement_counts = "gross"         # NOT documented: "gross" (every contract bought) or "net" (opposing ones netted first)
        self.settlement_fees = "all"             # NOT clear from its documentation: every fill's, or "position": of the contracts still held as it settled
        self.lag: dict[str, dict] = {}           # order id -> reads still behind it: order_404, order_stale, fills_hidden, first_fill_only (a count, or
                                                 # True), fee_late, total_late (True)
        self.lag_new_orders: dict | None = None  # given to every order made while it is set
        self.lose_ack_after_create = False       # the order is made, its answer never arrives
        self.settled: dict[str, str] = {}        # ticker -> "yes" or "no": settled, for its open net contracts at $1 (made up: how it counts netted pairs)
        self.archived: dict[str, str] = {}       # order id -> "archive": it and its fills are only in /historical/*; "both": in both tiers
        self.handed_off: dict[str, str] = {}     # settled ticker -> "archive": its settlement is listed no more (documented: no archive of it), its
                                                 # position and market are in /historical/* only; "both": the archive shows them too; "neither": a gap
        self.cutoffs: dict[str, str | None] = {} # a field of GET /historical/cutoff that is not `cutoff`; None: that answer leaves it out
        self.settled_position = {}               # NOT documented: what a position's record reads once its market settled, where not as below
        self.page = 0                            # 0: every list is one page; n: n records a page
        self.view = None                         # view(path, records) -> what that list shows
        self.restricted_may_list_keys = False    # undocumented; strict: a locked key is refused the key list
        self.ticker, self.user = ticker, user
        # `exchange_index`: the exchange shard, on the market, its event and its series as the documentation has it
        # (Exchange Sharding: shard 0 is the one for "all other categories").
        self.market = {"ticker": ticker, "event_ticker": "KXHIGHNY-27JAN01", "status": "active",
                       "title": "Highest temperature in NYC on Jan 1, 2027?", "close_time": "2031-01-01T00:00:00Z",
                       "price_ranges": [{"start": "0.0000", "end": "1.0000", "step": "0.0100"}], "exchange_index": 0}
        self.event = {"event_ticker": "KXHIGHNY-27JAN01", "series_ticker": "KXHIGHNY", "title": "NYC high temperature", "exchange_index": 0}
        self.series = {"ticker": "KXHIGHNY", "category": "Climate and Weather", "fee_type": "quadratic", "fee_multiplier": 1,
                       "exchange_index": 0}
        # None: all of an account's money is on shard 0. A dict {shard: dollars}: what is available on each shard, for
        # every account alike; a shard it does not name was never funded. With it set, an order the market's shard
        # cannot pay is refused as documented: 404 `insufficient_shard_balance` (never funded) or 400
        # `insufficient_balance` (funded, and short). "An order sent through the API is not funded from your other balances."
        self.shard_money: dict[int, Decimal] | None = None
        self.shard_parameter_ignored = False     # a fault: Get Balance passes over `exchange_index` and says every shard's money together
        # GET /exchange/status: shard -> which pause it is in, "trading" or "exchange" (none: it takes orders). An order for a
        # market of such a shard is refused as documented (409), whatever the market's own status says.
        self.paused: dict[int, str] = {}
        self.no_breakdown = False                # that answer's list of every shard is absent ("when the per-index breakdown is unavailable")
        self.more: dict[str, dict] = {}          # route -> payload: other markets, their events and series (`add_market`)
        self.series_fee_changes: list[dict] = []     # raw rows of Get Series Fee Changes (none scheduled, by default)
        self.event_fee_changes: list[dict] = []      # raw rows of Get Event Fee Changes, served `fee_change_page` a page
        self.fee_change_page = 100
        self.cutoff = "2026-01-01T00:00:00Z"     # GET /historical/cutoff, both fields: nothing here is older (an empty archive)
        self.routes: list[tuple] = []            # (method, host, path) of every request, in order
        self.misrouted: list[tuple] = []         # the same, of every request that came to the wrong host (answered 421)
        # OFF unless a rehearsal of an OLDER build switches it on: Kalshi's trading host "still accept[s] GET requests
        # during the transition", and the builds before the read host send their reads there. With it on, such a read
        # is answered and kept in `reads_at_the_trading_host`; a write at the read host is refused as ever.
        self.transition_reads = False
        self.reads_at_the_trading_host: list[tuple] = []
        self._n = 0

    # ---- the account -------------------------------------------------------------------------------------------
    def add_key(self, kid, *, user=None, name, scopes, lock=ABSENT, public_key=None):
        """Register a key; returns the signer the client gets (an HMAC stand-in unless `public_key` is given)."""
        k = Key(kid, user or self.user, name, scopes, lock, public_key)
        self.keys[kid] = k
        return lambda message: base64.b64encode(hmac.new(k.secret, message, hashlib.sha256).digest()).decode()

    def delete_key(self, kid):
        self.keys.pop(kid)

    def add_market(self, market: dict, event: dict, series: dict):
        """Another market, served as the first one is: `GET /markets/{ticker}`, its event and its series."""
        self.more[f"/markets/{market['ticker']}"] = {"market": market}
        self.more[f"/events/{event['event_ticker']}"] = {"event": event}
        self.more[f"/series/{series['ticker']}"] = {"series": series}

    def website_order(self, ticker, *, status="resting", user=None, count="1.00"):
        """An order the owner placed on the website: no subaccount identity."""
        return self._order(user or self.user, None, ticker, f"web-{len(self.orders)}", status, Decimal(count), Decimal(0))

    def requests_by(self, kid) -> list[tuple]:
        return [(m, p) for k, m, p, *_ in self.log if k == kid]

    # ---- the transport ------------------------------------------------------------------------------------------
    takes_handoff = True              # as `kalshi_client.https_transport`: an order's last check runs before it is written

    def __call__(self, method, host, path, headers, body, handoff=None):
        assert host in (HOST, READ_HOST), host
        if handoff is not None:
            hand_over(handoff)        # NotSent: nothing reaches the exchange, nothing is logged as a request
        url = urllib.parse.urlsplit(path)
        route, query = url.path, dict(urllib.parse.parse_qsl(url.query, keep_blank_values=True))
        kid = headers.get("KALSHI-ACCESS-KEY")
        doc = json.loads(body) if body else None
        self.routes.append((method, host, route.removeprefix(PREFIX)))
        if method == "GET" and host == HOST and self.transition_reads:    # an older build's read, during the transition
            self.reads_at_the_trading_host.append((method, host, route.removeprefix(PREFIX)))
        elif host != (READ_HOST if method == "GET" else HOST):        # a read at the trading host, a write at the read host
            self.misrouted.append((method, host, route.removeprefix(PREFIX)))
            return self._answer(kid, method, route, query, doc, 421, {"error": {"code": "misdirected_request"}})
        for who in (kid, "*"):
            fault = self.faults.get((who, method, route.removeprefix(PREFIX)))
            if isinstance(fault, BaseException):
                self.log.append((kid, method, route.removeprefix(PREFIX), query, doc, type(fault).__name__))
                raise fault
            if fault is not None:                     # an HTTP status, or one with the error code its answer names
                status, code = fault if isinstance(fault, tuple) else (fault, "injected")
                return self._answer(kid, method, route, query, doc, status, {"error": {"code": code}})
        hook = self.raw.get((method, route.removeprefix(PREFIX)))
        answer = hook(query) if hook is not None else None
        if answer is not None:                        # an answer no documentation describes, as a test wrote it
            self.log.append((kid, method, route.removeprefix(PREFIX), query, doc, answer[0]))
            return answer
        status, payload = self._handle(kid, method, route, query, doc, headers)
        if status == 201 and self.lose_ack_after_create:
            self.log.append((kid, method, route.removeprefix(PREFIX), query, doc, "lost"))
            raise TimeoutError("the order was made; its answer was lost")
        return self._answer(kid, method, route, query, doc, status, payload)

    def _behind(self, oid, what, *, use=True) -> bool:
        """Is this read of the order still behind it (`lag`)? A count is used up by the reads that ask for this order;
        True stays until `caught_up`."""
        left = self.lag.get(oid, {}).get(what)
        if not left:
            return False
        if left is not True and use:
            self.lag[oid][what] = left - 1
        return True

    def caught_up(self, order_id=None) -> None:
        """The reads show the order (or every order) as it is."""
        for oid in ([order_id] if order_id else list(self.lag)):
            self.lag.pop(oid, None)

    @staticmethod
    def _as_before_its_fill(o: dict) -> dict:
        """The order as a read that is behind its fill shows it: terminal, nothing filled."""
        return dict(o, status="canceled", fill_count_fp="0.00", remaining_count_fp="0.00", taker_fees_dollars="0.0000",
                    taker_fill_cost_dollars="0.0000")

    def _first(self, oid) -> dict | None:
        return next((f for f in self.fills if f["order_id"] == oid), None)

    def _shown(self, o: dict, *, use=False) -> dict:
        """The order as a read shows it: as it is, as before its fills (`order_stale`), or as after the first of them alone
        (`first_fill_only`: its fills and the position then show that one too, so that every record agrees)."""
        if self._behind(o["order_id"], "order_stale", use=use):
            return self._as_before_its_fill(o)
        if self._behind(o["order_id"], "total_late", use=False):
            fees = [Decimal(self._listed_fill(f)["fee_cost"]) for f in self.fills if f["order_id"] == o["order_id"]]
            return dict(o, taker_fees_dollars=f"{sum(fees, Decimal(0)):.4f}")
        f = self._first(o["order_id"])
        if f is None or not self._behind(o["order_id"], "first_fill_only", use=use):
            return o
        paid = Decimal(f["yes_price_dollars" if f["outcome_side"] == "yes" else "no_price_dollars"])
        return dict(o, status="canceled", fill_count_fp=f["count_fp"], remaining_count_fp="0.00", taker_fees_dollars=f["fee_cost"],
                    taker_fill_cost_dollars=f"{Decimal(f['count_fp']) * paid:.4f}")

    def _visible(self, f: dict) -> bool:
        """Is this fill in the fill lists, and in the position, yet?"""
        oid = f["order_id"]
        return not self._behind(oid, "fills_hidden", use=False) and (f is self._first(oid) or not self._behind(oid, "first_fill_only", use=False))

    def _listed_fill(self, f: dict) -> dict:
        """The fill as a list shows it: the last one of its order without its fee, while that is late."""
        late = self._behind(f["order_id"], "fee_late", use=False) and f is [x for x in self.fills if x["order_id"] == f["order_id"]][-1]
        return dict(f, fee_cost="0.0000") if late else f

    def _answer(self, kid, method, route, query, doc, status, payload):
        self.log.append((kid, method, route.removeprefix(PREFIX), query, doc, status))
        return status, json.dumps(payload).encode()

    def _authenticate(self, kid, method, route, headers):
        k = self.keys.get(kid)
        if k is None:
            return None
        ts, sig = headers.get("KALSHI-ACCESS-TIMESTAMP", ""), headers.get("KALSHI-ACCESS-SIGNATURE", "")
        if not ts.isdigit() or abs(int(ts) - self.clock()) > 30_000:
            return None
        message = (ts + method + route).encode()
        if k.public_key is not None:
            try:
                k.public_key.verify(base64.b64decode(sig), message)
            except Exception:  # noqa: BLE001
                return None
        elif not hmac.compare_digest(sig, base64.b64encode(hmac.new(k.secret, message, hashlib.sha256).digest()).decode()):
            return None
        return k

    def _handle(self, kid, method, route, query, doc, headers):  # noqa: C901
        k = self._authenticate(kid, method, route, headers)
        if k is None:
            return 401, {"error": {"code": "authentication_error"}}
        r = route.removeprefix(PREFIX)
        if method == "POST" and r == "/portfolio/events/orders":
            if not ({"write::trade", "write"} & set(k.scopes)):
                return 403, {"error": {"code": "permission_denied"}}
            return self._create(k, doc)
        if method != "GET":
            return 405, {"error": {"code": "method_not_allowed"}}
        balance_scope = r == "/portfolio/balance" and "read::portfolio_balance" in k.scopes
        if "read" not in k.scopes and not balance_scope:
            return 403, {"error": {"code": "permission_denied"}}
        base = "/portfolio/orders" if r.startswith("/portfolio/orders/") else r
        if base in self.QUERY and set(query) - self.QUERY[base]:
            return 400, {"error": {"code": "invalid_parameters"}}
        if r in ("/api_keys", "/account/limits"):
            if k.restricted and not (r == "/api_keys" and self.restricted_may_list_keys):
                return 403, {"error": {"message": "this API key is restricted to a single sub-account and cannot access this endpoint"}}
            if r == "/api_keys":
                return 200, {"api_keys": [x.entry() for x in self.keys.values() if x.user == k.user]}
            return 200, {"usage_tier": "basic", "read": {}, "write": {}}
        if r == "/exchange/status":
            return 200, self._exchange_status()
        if r == f"/markets/{self.ticker}":
            return (404, {"error": {"code": "not_found"}}) if self._gone(self.ticker) else (200, {"market": self._market_now(self.market)})
        if r.startswith("/historical/markets/"):
            ticker = urllib.parse.unquote(r.rsplit("/", 1)[1])
            m = self.market if ticker == self.ticker else (self.more.get(f"/markets/{ticker}") or {}).get("market")
            return (200, {"market": self._market_now(m)}) if m and self.handed_off.get(ticker) in ("archive", "both") else (404, {"error": {"code": "not_found"}})
        if r == f"/events/{self.event['event_ticker']}":
            return 200, {"event": self.event}
        if r == f"/series/{self.series['ticker']}":
            return 200, {"series": self.series}
        if r == "/series/fee_changes":                   # documented: no cursor, only changes not yet in effect by default
            want = query.get("series_ticker")
            return 200, {"series_fee_change_arr": [c for c in self.series_fee_changes if want in (None, c.get("series_ticker"))]}
        if r == "/events/fee_changes":
            want = query.get("event_ticker")
            rows = [c for c in self.event_fee_changes if want in (None, c.get("event_ticker"))]
            at = int(query.get("cursor") or 0)
            page = rows[at:at + self.fee_change_page]
            return 200, {"event_fee_changes": page, "cursor": str(at + len(page)) if at + len(page) < len(rows) else ""}
        if r in self.more:
            return 200, self.more[r]
        if r == "/historical/cutoff":
            at = dict.fromkeys(("orders_updated_ts", "trades_created_ts", "market_settled_ts", "market_positions_last_updated_ts"), self.cutoff)
            return 200, {k: v for k, v in {**at, **self.cutoffs}.items() if v is not None}
        if r == "/historical/positions":
            sub = self._subaccount(k, query, default_all=False)
            if sub == "bad":
                return 400, {"error": {"code": "invalid_subaccount"}}
            return self._listed(r, "market_positions", [self._position(k, sub, t) for t, where in self.handed_off.items()
                                                        if where in ("archive", "both") and t == query.get("ticker", t)], query)
        if r in ("/historical/orders", "/historical/fills"):
            if self._subaccount(k, query, default_all=True) == "bad":
                return 400, {"error": {"code": "invalid_subaccount"}}
            what, old = r.rsplit("/", 1)[1], [o for o in self._orders_for(k, "all" if query.get("subaccount") is None else int(query["subaccount"]))
                                              if o["order_id"] in self.archived and o["ticker"] == query.get("ticker", o["ticker"])]
            # none, unless a test archived one; nothing documents an archived record as final, so it can be behind as well
            ids = {o["order_id"] for o in old}
            rows = [self._public(self._shown(o)) for o in old] if what == "orders" else [
                self._listed_fill(f) for f in self.fills if f["order_id"] in ids and self._visible(f)]
            return self._listed(r, what, rows, query)
        if r.startswith("/portfolio/"):
            sub = self._subaccount(k, query, default_all=r in ("/portfolio/orders", "/portfolio/fills", "/portfolio/settlements"))
            if sub == "bad":
                return 400, {"error": {"code": "invalid_subaccount"}}
            if r == "/portfolio/balance":
                b = self.balances.get((k.user, 0 if sub == "all" else sub), Decimal(0))
                if "exchange_index" in query and not self.shard_parameter_ignored:   # that shard alone; omitted: "includes all exchange indexes"
                    if not query["exchange_index"].isdigit():
                        return 400, {"error": {"code": "invalid_parameters"}}
                    shard = int(query["exchange_index"])
                    b = (b if shard == 0 else Decimal(0)) if self.shard_money is None else self.shard_money.get(shard, Decimal(0))
                elif self.shard_money is not None:
                    b = sum(self.shard_money.values(), Decimal(0))
                out = {"balance": int(b * 100), "balance_dollars": f"{b:.4f}"}
                if not k.restricted:                        # every shard, whatever was asked; "Omitted when access is restricted to a subaccount"
                    on = self.shard_money if self.shard_money is not None else {
                        0: sum((v for (user, _sub), v in self.balances.items() if user == k.user), Decimal(0))}
                    out["balance_breakdown"] = [{"exchange_index": i, "balance": f"{on.get(i, Decimal(0)):.4f}"} for i in sorted({0, 1, 2, 3, *on})]
                return 200, out
            if r == "/portfolio/orders":
                # the search of one market's orders (how an order is found by its client id) uses up a count; no other list does
                search = "ticker" in query and "status" not in query
                rows = []
                for o in self._orders_for(k, sub):
                    if o["ticker"] != query.get("ticker", o["ticker"]) or self._behind(o["order_id"], "order_404", use=search and not query.get("cursor")):
                        continue
                    if self.archived.get(o["order_id"]) == "archive":
                        continue
                    shown = self._shown(o, use=search)
                    if shown["status"] == query.get("status", shown["status"]):
                        rows.append(shown)
                return self._listed(r, "orders", [self._public(o) for o in rows], query)
            if r.startswith("/portfolio/orders/"):
                oid = r.rsplit("/", 1)[1]
                o = next((o for o in self._orders_for(k, "all" if not k.restricted else k.lock) if o["order_id"] == oid), None)
                if o is None or self._behind(oid, "order_404"):
                    return 404, {"error": {"code": "not_found"}}
                return 200, {"order": self._public(self._shown(o, use=True))}
            if r == "/portfolio/fills":
                mine = {o["order_id"] for o in self._orders_for(k, sub)}
                rows = [self._listed_fill(f) for f in self.fills if f["order_id"] in mine and f["order_id"] == query.get("order_id", f["order_id"])
                        and f["ticker"] == query.get("ticker", f["ticker"]) and self.archived.get(f["order_id"]) != "archive"
                        and self._visible(f)]
                if "order_id" in query:
                    self._behind(query["order_id"], "fills_hidden")          # this read asked for that order: one of its count
                return self._listed(r, "fills", rows, query)
            if r == "/portfolio/positions":
                ticker, which = query["ticker"], query.get("settlement_status", "unsettled")
                if which not in ("unsettled", "settled", "all"):
                    return 400, {"error": {"code": "invalid_parameters"}}
                done = ticker in self.settled
                shown = (self._net(k, sub, ticker) and not done and which != "settled") or (
                    done and which != "unsettled" and not self._gone(ticker) and self._settlement(k, sub, ticker, self.settled[ticker]) is not None)
                return self._listed(r, "market_positions", [self._position(k, sub, ticker)] if shown else [], query)
            if r == "/portfolio/settlements":
                rows = [self._settlement(k, 0 if sub == "all" else sub, ticker, result) for ticker, result in self.settled.items()
                        if ticker == query.get("ticker", ticker) and not self._gone(ticker)]
                return self._listed(r, "settlements", [x for x in rows if x is not None], query)      # only a market it traded
        return 404, {"error": {"code": "not_found"}}

    def _settlement(self, k, sub, ticker, result) -> dict | None:
        """The account's settlement of `ticker`, with the fields the documentation calls required (docs/KALSHI_API_NOTES.md,
        "Settlement records"), from every fill it has there, listed yet or not."""
        by = {o["order_id"]: o for o in self.orders}
        mine = [f for f in self.fills if f["ticker"] == ticker and by[f["order_id"]]["user"] == k.user and (by[f["order_id"]]["sub"] or 0) == sub]
        if not mine:
            return None
        held, paid = {}, {}
        for side in ("yes", "no"):
            rows = [(Decimal(f["count_fp"]), Decimal(f[f"{side}_price_dollars"])) for f in mine if f["outcome_side"] == side]
            held[side], paid[side] = sum((n for n, _ in rows), Decimal(0)), sum((n * price for n, price in rows), Decimal(0))
        net = {side: n - min(held.values()) for side, n in held.items()}
        shown = held if self.settlement_counts == "gross" else net
        fees, left = Decimal(0), dict(held if self.settlement_fees == "all" else net)      # of so many contracts of each side, the first bought
        for f in mine:
            side, count = f["outcome_side"], Decimal(f["count_fp"])
            take = min(count, left[side])
            fees, left[side] = fees + Decimal(f["fee_cost"]) * take / count, left[side] - take
        return {"ticker": ticker, "exchange_index": 0, "event_ticker": ticker.rsplit("-", 1)[0], "market_result": result,
                "yes_count_fp": f"{shown['yes']:.2f}", "yes_total_cost_dollars": f"{paid['yes']:.4f}",
                "no_count_fp": f"{shown['no']:.2f}", "no_total_cost_dollars": f"{paid['no']:.4f}",
                "revenue": int(net[result] * 100), "revenue_dollars": f"{net[result]:.4f}", "settled_time": "2030-01-01T00:20:00Z",
                "fee_cost": f"{fees:.6f}", "value": 100 if result == "yes" else 0}

    def _exchange_status(self) -> dict:
        """As documented (`ExchangeStatus`): the flags at the top are shard 0's, the list has every shard's own."""
        def flags(shard):
            pause = self.paused.get(shard)
            return {"exchange_active": pause != "exchange", "trading_active": pause is None, "intra_exchange_transfers_active": pause != "exchange"}
        rows = [{"exchange_index": i, "description": f"shard {i}", **flags(i)} for i in range(4)]
        return {**flags(0), **({} if self.no_breakdown else {"exchange_index_statuses": rows})}

    def _gone(self, ticker) -> bool:
        """Has the market, with the account's settlement and settled position in it, left the live data set?"""
        return self.handed_off.get(ticker) in ("archive", "neither")

    def _market_now(self, m: dict) -> dict:
        """The market's record: with its result once it settled (documented: `result` is "" before)."""
        result = self.settled.get(m["ticker"])
        return dict(m, result="") if result is None else dict(m, status="finalized", result=result, settlement_ts="2030-01-01T00:20:00Z",
                                                            settlement_value_dollars="1.0000" if result == "yes" else "0.0000")

    def _position(self, k, sub, ticker) -> dict:
        """The account's position record of a market, with the documented fields. What they read once the market settled is
        NOT documented; here the payout is in `realized_pnl_dollars` and nothing is held any more (`settled_position`)."""
        by = {o["order_id"]: o for o in self.orders}
        mine = [f for f in self.fills if f["ticker"] == ticker and by[f["order_id"]]["user"] == k.user and (by[f["order_id"]]["sub"] or 0) == sub
                and self._visible(f)]
        cost = sum((Decimal(f["count_fp"]) * Decimal(f.get(f"{f['outcome_side']}_price_dollars", "0")) for f in mine), Decimal(0))
        fees, net, result = sum((Decimal(f.get("fee_cost", "0")) for f in mine), Decimal(0)), self._net(k, sub, ticker), self.settled.get(ticker)
        row = {"ticker": ticker, "exchange_index": self._shard_of(ticker), "total_traded_dollars": f"{cost:.4f}", "position_fp": f"{net:.2f}",
               "market_exposure_dollars": f"{cost:.4f}", "realized_pnl_dollars": "0.0000", "fees_paid_dollars": f"{fees:.4f}",
               "last_updated_ts": "2030-01-01T00:00:00Z", "netting_enabled": True}
        if result is None:
            return row
        back = max(net, Decimal(0)) if result == "yes" else max(-net, Decimal(0))
        return {**row, "position_fp": "0.00", "market_exposure_dollars": "0.0000", "realized_pnl_dollars": f"{back - cost:.4f}", **self.settled_position}

    def _net(self, k, sub, ticker) -> Decimal:
        """The account's net YES contracts in `ticker`. A fill not listed yet is not in it yet."""
        by = {o["order_id"]: o for o in self.orders}
        return sum((Decimal(f["count_fp"]) * (1 if f["outcome_side"] == "yes" else -1) for f in self.fills
                    if f["ticker"] == ticker and by[f["order_id"]]["user"] == k.user and (by[f["order_id"]]["sub"] or 0) == sub
                    and self._visible(f)), Decimal(0))

    def _listed(self, route, key, rows, query):
        """One page of a list: all of it, or `page` records from the cursor on."""
        if self.view is not None:
            rows = self.view(route, [dict(x) for x in rows])
        at = int(query.get("cursor") or 0)
        end = at + self.page if self.page else len(rows)
        return 200, {key: rows[at:end], "cursor": str(end) if end < len(rows) else ""}

    @staticmethod
    def _subaccount(k, query, *, default_all):
        """The subaccount a portfolio read acts on: "all", a number, or "bad" (refused)."""
        raw = query.get("subaccount")
        if raw is not None and (not raw.isdigit() or int(raw) > 63):
            return "bad"
        if k.restricted:
            return k.lock if raw is None or int(raw) == k.lock else "bad"   # naming another subaccount is refused
        if raw is None:
            return "all" if default_all else 0
        return int(raw)

    def _orders_for(self, k, sub):
        """A subaccount-scoped view matches only orders with that explicit subaccount; "all" sees every order of the
        login, the website's included."""
        return [o for o in self.orders if o["user"] == k.user and (sub == "all" or o["sub"] == sub)]

    def _public(self, o):
        """The Order object as documented (docs/KALSHI_API_NOTES.md): `subaccount_number` only for an order made with an
        explicit subaccount (nullable, may be omitted); the deprecated `side`/`action` kept beside `outcome_side`."""
        out = {x: o[x] for x in ("order_id", "client_order_id", "ticker", "status", "user_id", "side", "action", "outcome_side",
                                 "book_side", "type", "yes_price_dollars", "initial_count_fp", "fill_count_fp", "remaining_count_fp",
                                 "taker_fees_dollars", "taker_fill_cost_dollars", "created_time", "last_update_time")}
        if o["sub"] is not None:
            out["subaccount_number"] = o["sub"]
        if self.total_off and Decimal(o["taker_fees_dollars"]):
            out["taker_fees_dollars"] = str(Decimal(o["taker_fees_dollars"]) + self.total_off)
        return out

    def _order(self, user, sub, ticker, client_id, status, count, filled, price=Decimal("0.50")):
        self._n += 1
        o = dict(order_id=f"ord-{self._n}", client_order_id=client_id, ticker=ticker, status=status, user=user, user_id=user,
                 sub=sub, side="yes", action="buy", outcome_side="yes", book_side="bid", type="limit",
                 yes_price_dollars=f"{price:.4f}", initial_count_fp=f"{count:.2f}", fill_count_fp=f"{filled:.2f}",
                 remaining_count_fp=f"{(count - filled) if status == 'resting' else 0:.2f}", taker_fees_dollars="0.0000",
                 taker_fill_cost_dollars="0.0000", created_time="2030-01-01T00:00:00Z", last_update_time="2030-01-01T00:00:00Z")
        self.orders.append(o)
        return o

    def _shard_of(self, ticker) -> int:
        if ticker == self.ticker:
            return self.market.get("exchange_index", 0)
        other = (self.more.get(f"/markets/{ticker}") or {}).get("market") or {}
        return other.get("exchange_index", 0)

    def _create(self, k, doc):
        """Create Order V2 as this engine sends it: YES-perspective `side` bid/ask and `price`, IOC, taker_at_cross."""
        allowed = {"ticker", "side", "price", "count", "time_in_force", "self_trade_prevention_type", "client_order_id",
                   "subaccount"}
        if not isinstance(doc, dict) or set(doc) - allowed or (allowed - {"subaccount"}) - set(doc):
            return 400, {"error": {"code": "invalid_order"}}
        sub = doc.get("subaccount", k.lock if k.restricted else 0)
        if k.restricted and sub != k.lock:
            return 400, {"error": {"code": "invalid_subaccount"}}   # "must omit this field or pass their locked subaccount"
        if doc["time_in_force"] != "immediate_or_cancel" or doc["side"] not in ("bid", "ask"):
            return 400, {"error": {"code": "invalid_order"}}
        count, limit = Decimal(doc["count"]), Decimal(doc["price"])
        pause = self.paused.get(self._shard_of(doc["ticker"]))
        if pause is not None:
            return 409, {"error": {"code": {"trading": "trading_is_paused", "exchange": "exchange_is_paused"}[pause]}}
        if self.shard_money is not None:                  # the market's shard pays, and no other (Exchange Sharding, Order Errors)
            shard = self._shard_of(doc["ticker"])
            if shard not in self.shard_money:
                return 404, {"error": {"code": "insufficient_shard_balance", "message": "The account has never been funded on the exchange shard the request reached.",
                                       "details": "API orders are not funded automatically from other exchange indexes."}}
            if self.shard_money[shard] < count * (limit if doc["side"] == "bid" else 1 - limit):
                return 400, {"error": {"code": "insufficient_balance", "message": "The account's balance on the market's exchange shard does not cover the order."}}
        # A bid buys YES from the asks at its price or lower. An ask sells YES into the bids at its price or higher,
        # which is buying NO at 1 - the bid. What is not there at the price is cancelled (IOC).
        buys = "yes" if doc["side"] == "bid" else "no"
        levels = (self.asks if buys == "yes" else self.bids).get(doc["ticker"], [])
        filled, fills, tracker = Decimal(0), [], self.fee_unit and OrderFeeTracker(self.fee_unit)
        for i, (price, qty) in enumerate(list(levels)):
            if (price > limit if buys == "yes" else price < limit) or filled == count:
                break
            take = min(qty, count - filled)
            if take <= 0:
                continue
            filled += take
            paid = price if buys == "yes" else 1 - price
            due = Decimal("0.07") * take * paid * (1 - paid)
            fee = tracker.fill(take, paid, due)["net_fee"] if tracker else Decimal(math.ceil(due / self.fee_step)) * self.fee_step
            fills.append((take, price, paid, fee))
            if self.consume_depth:
                levels[i] = (price, qty - take)
        status = "executed" if filled == count else (self.partial_status if filled else "canceled")
        o = self._order(k.user, sub, doc["ticker"], doc["client_order_id"], status, count, filled, limit)
        o.update(side=buys, outcome_side=buys, book_side=doc["side"])
        o["taker_fees_dollars"] = f"{sum((fee for *_, fee in fills), Decimal(0)):.4f}"
        o["taker_fill_cost_dollars"] = f"{sum((take * paid for take, _, paid, _ in fills), Decimal(0)):.4f}"
        for take, price, paid, fee in fills:
            self.fills.append({"fill_id": f"fill-{len(self.fills) + 1}", "order_id": o["order_id"], "ticker": o["ticker"],
                               "outcome_side": buys, "action": "buy", "count_fp": f"{take:.2f}",
                               "yes_price_dollars": f"{price:.4f}", "no_price_dollars": f"{1 - price:.4f}",
                               "fee_cost": f"{fee:.4f}", "created_time": "2030-01-01T00:00:00Z"})
            self.balances[(k.user, sub)] = self.balances.get((k.user, sub), Decimal(0)) - take * paid - fee
            if self.shard_money is not None:
                self.shard_money[self._shard_of(o["ticker"])] -= take * paid + fee
        if self.lag_new_orders:
            self.lag[o["order_id"]] = dict(self.lag_new_orders)
        # The answer as documented (Create Order V2): `order_id`, `fill_count`, `remaining_count`, `ts_ms`. The two `_fp`
        # names are what this stand-in answered before the documentation was re-read; they are kept beside them.
        counts = {"fill_count": o["fill_count_fp"] if self.answer_fill is None else self.answer_fill or None, "remaining_count": self.answer_remaining}
        return 201, {"order_id": o["order_id"], "client_order_id": o["client_order_id"], "ts_ms": int(self.clock()),
                     **{name + fp: v for name, v in counts.items() if v is not None for fp in ("", "_fp")}}
