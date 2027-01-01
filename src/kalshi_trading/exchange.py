"""Exchange interface types and a deterministic in-memory MockExchange.

The mock is for offline tests, replay and the simulated pilot ledger. It is
NOT Kalshi: its matching, fee rounding and settlement are simple stand-ins.
Anything proven only against it must be labeled SIMULATED.
"""
from __future__ import annotations

import itertools
from dataclasses import dataclass, field, replace
from decimal import Decimal

from .fees import OrderFeeTracker
from .money import CENT, ONE, ZERO, TickTable


def _rfc3339(ms) -> str:
    """A time as `GET /historical/cutoff` gives it (RFC 3339, UTC)."""
    import datetime as _dt
    return _dt.datetime.fromtimestamp(int(ms) / 1000, tz=_dt.timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


class ExchangeError(Exception):
    """`http_status`: what the exchange answered a read with, where it did answer: another status than 200, or 200 with
    something that is not what was asked for. None where no answer came, or where the error is about something else."""
    http_status: int | None = None


def read_error(status: int, why: str) -> ExchangeError:
    """The error of a read that the exchange answered, but not with what was asked for."""
    e = ExchangeError(why)
    e.http_status = status
    return e


class Rejected(ExchangeError):
    """Definite refusal by the exchange: the order does not exist."""


class RateLimited(Rejected):
    pass


class OfflineError(ExchangeError):
    """KT_OFFLINE=1: the process is not allowed a network. Never a failure to retry."""


class BalanceStampUnusable(ExchangeError):
    """The file that keeps this machine's balance limit could not be used, so the balance was not asked
    (`kalshi_client.BalanceSpacing`). It says nothing about a key, the account or the exchange."""


class AmbiguousSubmit(ExchangeError):
    """Outcome unknown (timeout, disconnect, 5xx). The order may or may not exist. `refused`: the documented code of the
    exchange's own answer, when that answer was a refusal the documentation defines (`finality.REFUSALS`). The
    sender halts on it all the same; only a recovery the owner applies may take it as the order's end."""

    def __init__(self, why: str, *, refused: str = ""):
        super().__init__(why)
        self.refused = refused


class NotSent(ExchangeError):
    """PROVEN not sent: the order's last check at the transport refused it (`modes/handoff.py`), or the connection to
    the exchange could not be opened, before one byte of the request was written. The order does not exist; its
    reservation can be released at once. `refusal` is the check's own refusal, when it was one; `halt` says whether
    the reason is a fault that halts the ledger (a feed break, a voided key binding) or not (late, STOP)."""

    def __init__(self, why: str, *, refusal=None, halt: bool = True):
        super().__init__(why)
        self.refusal, self.halt = refusal, halt


def hand_over(handoff) -> None:
    """Run an order's last check, where the order is about to be written. Its refusal becomes `NotSent`: nothing of the
    order has left this process."""
    if handoff is None:
        return
    try:
        handoff()
    except NotSent:
        raise
    except Exception as e:  # noqa: BLE001 - whatever the check could not prove, the order is not sent
        raise NotSent(f"refused at the handoff: {e}", refusal=e, halt=getattr(e, "halt", True)) from e


@dataclass(frozen=True)
class OrderRequest:
    ticker: str
    book_side: str        # 'bid' buys YES, 'ask' buys NO (YES-perspective)
    yes_price: Decimal
    count: Decimal
    client_order_id: str


@dataclass(frozen=True)
class OrderAck:
    order_id: str
    exchange_ts: int | None = None
    raw: dict | None = None


@dataclass(frozen=True)
class OrderState:
    order_id: str
    client_order_id: str
    ticker: str
    status: str           # 'resting' | 'canceled' | 'executed'
    count: Decimal
    filled: Decimal
    user_id: str | None = None     # exchange-confirmed account identity, when the venue reports it
    fees: Decimal | None = None    # the fees of its fills in all, when the venue reports them


@dataclass(frozen=True)
class Fill:
    fill_id: str
    order_id: str
    ticker: str
    side: str             # 'yes' | 'no' -- what was bought
    count: Decimal
    price: Decimal        # price paid per contract for `side`
    fee: Decimal
    ts: int | None = None
    raw: dict | None = None


@dataclass(frozen=True)
class MarketInfo:
    ticker: str
    status: str           # 'active' means open for trading
    category: str
    series: str
    title: str
    ticks: TickTable
    close_ts: int | None = None
    result: str | None = None   # 'yes' | 'no' once settled
    fee_type: str = ""          # exchange-reported series fee model, when known (Get Series)
    fee_multiplier: str = ""
    event: str = ""             # its event's ticker (Get Market's `event_ticker`)
    fee_type_override: str | None = None        # its event's fee override as Get Event shows it; None when omitted or null
    fee_multiplier_override: str | None = None  # "Paired with fee_type_override" (the documentation)
    fee_waiver_expiration: str | None = None    # Get Market's `fee_waiver_expiration_time` as shown; None when omitted or null
    # The exchange shard the market trades on (`exchange_index` of its market, event and series objects), or None where
    # the exchange's answers do not tell it as one whole number. An order sent through the API is paid from this shard
    # alone (docs/KALSHI_API_NOTES.md, "Exchange shards"). `shard_note`: what each object showed, for a refusal's text.
    exchange_index: int | None = None
    shard_note: str = ""


@dataclass
class _Book:
    yes_asks: list = field(default_factory=list)   # [(price, size)] to buy YES
    no_asks: list = field(default_factory=list)    # [(price, size)] to buy NO


FAR_MS = 4_102_444_800_000     # 1 January 2100, 00:00 UTC


class MockExchange:
    env = "mock"

    def __init__(self, *, cash=Decimal("100"), fee_rate=Decimal("0.07"), page_size=100, clock=None,
                 precision=CENT, user_id="mock-user"):
        self.precision, self.user_id = precision, user_id     # balance precision: 0.01 non-direct, 0.0001 direct
        self.markets: dict[str, MarketInfo] = {}
        self.series_fee_changes: list[dict] = []   # raw rows as Get Series Fee Changes lists them (none, unless a test adds one)
        self.event_fee_changes: list[dict] = []    # raw rows as Get Event Fee Changes lists them
        self.books: dict[str, _Book] = {}
        self.orders: dict[str, OrderState] = {}
        self.by_client: dict[str, str] = {}
        self._fills: list[Fill] = []
        self.pos: dict[str, dict[str, Decimal]] = {}
        self.cash = cash
        self.fee_rate = fee_rate
        self.page_size = page_size
        self.settled: dict[str, dict] = {}
        self.inject: list[str] = []         # queue of one-shot faults for create_order
        self.hide_fills_for = 0             # number of get_fills calls that return nothing (delay)
        self.duplicate_fills = False        # return each fill twice, reversed order
        self.create_calls = 0
        self._ids = itertools.count(1)
        self._clock = clock or (lambda: 0)
        # The keys this simulated client holds, as a `TwoKeyClient` does (`keyscope.py`): by default the execution key
        # (read + write::trade, locked to subaccount 0) of an account that also holds an account-wide read-only data
        # key, and the account's key list as the DATA key reads it. Tests change these to see each refusal.
        self.key_role, self.key_id, self.data_key_id, self.subaccount = "execution", "mock-exec-key", "mock-data-key", 0
        self.api_keys = [{"api_key_id": "mock-exec-key", "name": "kt-execution-mock", "scopes": ["read", "write::trade"],
                          "subaccount": 0},
                         {"api_key_id": "mock-data-key", "name": "kt-data", "scopes": ["read"]}]
        self.api_keys_fault: Exception | None = None     # raised by list_api_keys, to simulate a failed read
        self.api_key_reads = 0
        self.execution_read_fault: Exception | None = None   # raised by execution_read (401 revoked, 403 refused, ...)
        self.execution_reads = 0
        # The documented records (`order_records`, `fill_records`, `historical_cutoff`: what `kt prodcheck recover`
        # reads), with what tests change: orders listed late (`hide_orders_for` reads), the archive tier (`archive`),
        # faults on those reads (`read_faults`: "rate_limit" or "error", one per read) and `record_hook(kind, raw)`,
        # which may change or drop (return None) a raw record before it is served.
        self.terms: dict[str, dict] = {}
        self.hide_orders_for = 0
        self.archived: dict[str, bool] = {}          # order_id or fill_id -> also still live (True) or archive only
        self.read_faults: list[str] = []
        self.record_hook = None
        self.record_reads: list[tuple] = []
        self.cutoff = {"orders_updated_ts": None, "trades_created_ts": None}
        self.paused = False                          # trading paused on the whole exchange: a market's own status does not say so

    # ---- setup helpers ---------------------------------------------------------
    def add_market(self, ticker, *, category="Synthetic", series=None, title="synthetic test market",
                   ticks=None, close_ts=None, status="active", fee_type="", fee_multiplier=""):
        """`fee_type`, `fee_multiplier`: what the exchange reports for the market's series (GET /series), when the test
        has it report them; empty, as before, when not. Every market has a close time, as on the exchange: one made
        without `close_ts` closes in the year 2100."""
        self.markets[ticker] = MarketInfo(ticker, status, category, series or ticker.split("-")[0], title,
                                          ticks or TickTable.linear_cent(), FAR_MS if close_ts is None else close_ts, None, fee_type, str(fee_multiplier),
                                          event=ticker.rsplit("-", 1)[0] if "-" in ticker else ticker,
                                          exchange_index=0, shard_note="market 0 (the mock has one shard)")
        self.books[ticker] = _Book()
        self.pos[ticker] = {"yes": ZERO, "no": ZERO}

    def set_book(self, ticker, yes_asks=(), no_asks=()):
        self.books[ticker] = _Book(sorted(yes_asks), sorted(no_asks))

    def set_status(self, ticker, status):
        self.markets[ticker] = replace(self.markets[ticker], status=status)

    # ---- write -----------------------------------------------------------------
    def create_order(self, req: OrderRequest, handoff=None) -> OrderAck:
        """IOC only. Unfilled remainder is canceled immediately. `handoff`: the order's last check, run before the order
        reaches the book (where a real transport runs it: connected, nothing written); its refusal raises `NotSent`."""
        hand_over(handoff)
        self.create_calls += 1
        fault = self.inject.pop(0) if self.inject else None
        if fault == "disconnect_before":
            raise AmbiguousSubmit("connection dropped (order never reached the exchange)")
        if fault == "reject":
            raise Rejected("order rejected by exchange")
        if fault == "rate_limit":
            raise RateLimited("429 rate limited")
        if self.paused:
            raise AmbiguousSubmit("HTTP 409 on submit (trading_is_paused)", refused="trading_is_paused")    # as the real client takes it
        m = self.markets.get(req.ticker)
        if m is None or m.status != "active":
            raise Rejected("market not open")
        if not m.ticks.is_on_tick(req.yes_price) or req.count <= ZERO:
            raise Rejected("invalid price or count")
        if req.client_order_id in self.by_client:
            raise Rejected("duplicate client_order_id")
        side = "yes" if req.book_side == "bid" else "no"
        limit = req.yes_price if side == "yes" else ONE - req.yes_price
        book = self.books[req.ticker]
        levels = book.yes_asks if side == "yes" else book.no_asks
        oid = f"MOCK-O{next(self._ids)}"
        remaining, new_levels = req.count, []
        tracker = OrderFeeTracker(self.precision)       # documented per-order fee mechanics
        if fault == "partial":
            remaining = min(remaining, req.count / 2)
        for price, size in levels:
            take = min(size, remaining) if price <= limit else ZERO
            if take > ZERO:
                fee = tracker.fill(take, price, self.fee_rate * take * price * (ONE - price))["net_fee"]
                cost = take * price + fee
                if cost > self.cash:
                    raise Rejected("insufficient balance")
                self.cash -= cost
                self.pos[req.ticker][side] += take
                self._fills.append(Fill(f"MOCK-F{next(self._ids)}", oid, req.ticker, side, take, price, fee, self._clock()))
                remaining -= take
            if size - take > ZERO:
                new_levels.append((price, size - take))
        if side == "yes":
            book.yes_asks = new_levels
        else:
            book.no_asks = new_levels
        self._net(req.ticker)
        filled = sum((f.count for f in self._fills if f.order_id == oid), ZERO)
        self.orders[oid] = OrderState(oid, req.client_order_id, req.ticker,
                                      "executed" if filled == req.count else "canceled", req.count, filled,
                                      self.user_id)
        self.terms[oid] = dict(book_side=req.book_side, yes_price=req.yes_price, side=side, subaccount=self.subaccount,
                               created_ts=self._clock())
        self.by_client[req.client_order_id] = oid
        if fault == "lost_ack":
            raise AmbiguousSubmit("timeout waiting for acknowledgement (order WAS processed)")
        # The answer of Create Order V2: what filled at once, and nothing left of an immediate-or-cancel order.
        return OrderAck(oid, self._clock(), {} if fault == "answer_without_count" else {"fill_count": str(filled), "remaining_count": "0.00"})

    def _net(self, ticker):
        """Exchange netting: an opposing YES+NO pair closes out and pays $1."""
        p = self.pos[ticker]
        n = min(p["yes"], p["no"])
        if n > ZERO:
            p["yes"] -= n
            p["no"] -= n
            self.cash += n

    def external_fill(self, ticker, side, count, price):
        """Simulate activity on the account that did not come from this engine."""
        self.cash -= count * price
        self.pos[ticker][side] += count
        self._net(ticker)

    def settle(self, ticker, result):
        """The settlement record counts what was held as it settled (netted), and what every fill in the market cost and its fees."""
        p = self.pos[ticker]
        payout = p[result]
        cost = {side: str(sum((f.count * f.price for f in self._fills if (f.ticker, f.side) == (ticker, side)), ZERO)) for side in p}
        self.cash += payout
        self.settled[ticker] = {"ticker": ticker, "result": result, "payout": payout, "ts": self._clock(),
                                "raw": {"ticker": ticker, "market_result": result, "revenue_dollars": str(payout),
                                        "yes_count_fp": str(p["yes"]), "no_count_fp": str(p["no"]),
                                        "yes_total_cost_dollars": cost["yes"], "no_total_cost_dollars": cost["no"],
                                        "fee_cost": str(sum((f.fee for f in self._fills if f.ticker == ticker), ZERO))}}
        self.pos[ticker] = {"yes": ZERO, "no": ZERO}
        self.markets[ticker] = replace(self.markets[ticker], status="settled", result=result)

    # ---- read ------------------------------------------------------------------
    def get_market(self, ticker) -> MarketInfo:
        if ticker not in self.markets:
            raise ExchangeError(f"unknown market {ticker}")
        return self.markets[ticker]

    def fee_changes(self, series_ticker: str, event_ticker: str) -> dict:
        """As `KalshiClient.fee_changes`: the rows listed for this series and this event, raw."""
        return {"series": [dict(c) for c in self.series_fee_changes if c.get("series_ticker") == series_ticker],
                "event": [dict(c) for c in self.event_fee_changes if c.get("event_ticker") == event_ticker]}

    def get_order(self, order_id) -> OrderState | None:
        if self.hide_orders_for > 0:
            return None
        return self.orders.get(order_id)

    def find_order_by_client_id(self, ticker, client_order_id) -> OrderState | None:
        if self.hide_orders_for > 0:
            self.hide_orders_for -= 1
            return None
        oid = self.by_client.get(client_order_id)
        return self.orders.get(oid) if oid else None

    # ---- the documented records (read-only) ---------------------------------------------------------------------
    def _read(self, what):
        self.record_reads.append(what)
        fault = self.read_faults.pop(0) if self.read_faults else None
        if fault == "rate_limit":
            raise RateLimited("429 rate limited on read")
        if fault == "error":
            raise ExchangeError("read failed: ConnectionResetError")

    def _served(self, kind, raw):
        return raw if self.record_hook is None else self.record_hook(kind, raw)

    def archive(self, order_id, *, keep_live=False, order=True, fills=True):
        """Move an order and/or its fills to the archive tier (`GET /historical/...`). `keep_live`: listed in both for a
        while, as the documentation allows ("Deduplicate"). Each kind has its own cutoff, as documented (orders by
        `orders_updated_ts`, fills by `trades_created_ts`, RFC 3339 times): an order can be archived while its fills
        are still live, or the other way round."""
        now = _rfc3339(self._clock())
        if order:
            self.archived[order_id] = keep_live
            self.cutoff = dict(self.cutoff, orders_updated_ts=now)
        if fills:
            for f in self._fills:
                if f.order_id == order_id:
                    self.archived[f.fill_id] = keep_live
            self.cutoff = dict(self.cutoff, trades_created_ts=now)

    def _order_raw(self, o: OrderState) -> dict:
        t = self.terms.get(o.order_id, {})
        fills = [f for f in self._fills if f.order_id == o.order_id]
        side = t.get("side")
        return {"order_id": o.order_id, "user_id": o.user_id, "client_order_id": o.client_order_id, "ticker": o.ticker,
                "outcome_side": side, "book_side": t.get("book_side"), "type": "limit", "status": o.status,
                "yes_price_dollars": str(t.get("yes_price")), "initial_count_fp": str(o.count), "fill_count_fp": str(o.filled),
                "remaining_count_fp": "0" if o.status != "resting" else str(o.count - o.filled),
                "taker_fees_dollars": str(sum((f.fee for f in fills), ZERO)),
                "taker_fill_cost_dollars": str(sum((f.count * f.price for f in fills), ZERO)),
                "maker_fees_dollars": "0", "maker_fill_cost_dollars": "0",
                "subaccount_number": t.get("subaccount"), "created_time": t.get("created_ts")}

    def _fill_raw(self, f: Fill) -> dict:
        other = ONE - f.price
        return {"fill_id": f.fill_id, "trade_id": f.fill_id, "order_id": f.order_id, "ticker": f.ticker, "outcome_side": f.side,
                "side": f.side, "yes_price_dollars": str(f.price if f.side == "yes" else other),
                "no_price_dollars": str(f.price if f.side == "no" else other), "count_fp": str(f.count),
                "fee_cost": str(f.fee), "is_taker": True, "created_time": f.ts}

    def _tier(self, rid, historical) -> bool:
        if rid not in self.archived:
            return not historical
        return historical or self.archived[rid]

    def historical_cutoff(self) -> dict:
        self._read(("cutoff",))
        return dict(self.cutoff)

    def order_records(self, ticker, *, historical=False, pages=None) -> list[dict]:
        """Every order of `ticker` in the tier, raw, each page read to its end (`page_size` a page)."""
        self._read(("orders", ticker, historical))
        if self.hide_orders_for > 0:
            self.hide_orders_for -= 1
            return []
        rows = [self._order_raw(o) for o in self.orders.values() if o.ticker == ticker and self._tier(o.order_id, historical)]
        return [r for r in (self._served("order", r) for r in rows) if r is not None]

    def fill_records(self, *, ticker, order_id=None, historical=False, pages=None) -> list[dict]:
        """The live tier filters by order; the archive cannot (as documented)."""
        self._read(("fills", ticker, order_id, historical))
        if self.hide_fills_for > 0:
            self.hide_fills_for -= 1
            return []
        rows = [self._fill_raw(f) for f in self._fills if f.ticker == ticker and self._tier(f.fill_id, historical)
                and (historical or order_id is None or f.order_id == order_id)]
        if self.duplicate_fills:
            rows = list(reversed(rows + rows))
        return [r for r in (self._served("fill", r) for r in rows) if r is not None]

    def resting_orders(self, ticker) -> list[OrderState]:
        return [o for o in self.orders.values() if o.ticker == ticker and o.status == "resting"]

    def get_fills(self, *, ticker=None, order_id=None, cursor=None):
        if self.hide_fills_for > 0:
            self.hide_fills_for -= 1
            return [], None
        rows = [f for f in self._fills if (ticker is None or f.ticker == ticker)
                and (order_id is None or f.order_id == order_id)]
        if self.duplicate_fills:
            rows = list(reversed(rows + rows))
        start = int(cursor or 0)
        page = rows[start:start + self.page_size]
        nxt = str(start + self.page_size) if start + self.page_size < len(rows) else None
        return page, nxt

    def list_api_keys(self) -> dict:
        """The key list as the DATA key reads it."""
        self.api_key_reads += 1
        if self.api_keys_fault is not None:
            raise self.api_keys_fault
        return {"api_keys": [dict(k) for k in self.api_keys]}

    def execution_read(self) -> Decimal:
        """The execution key's own balance read (`TwoKeyClient.execution_read`)."""
        self.execution_reads += 1
        if self.execution_read_fault is not None:
            raise self.execution_read_fault
        return self.cash

    def get_position(self, ticker) -> Decimal:
        """Net position: positive = YES contracts, negative = NO contracts."""
        p = self.pos.get(ticker, {"yes": ZERO, "no": ZERO})
        return p["yes"] - p["no"]

    def exchange_status(self) -> dict:
        """The exchange's own status, as documented (`ExchangeStatus`), the same for each of the four shards that are."""
        flags = {"exchange_active": True, "trading_active": not self.paused, "intra_exchange_transfers_active": True}
        return {**flags, "exchange_index_statuses": [{"exchange_index": i, "description": f"shard {i}", **flags} for i in range(4)]}

    def get_balance(self, exchange_index: int | None = None) -> Decimal:
        """All of the mock's cash is on its one shard, 0; any other shard holds nothing."""
        return self.cash if exchange_index in (None, 0) else ZERO

    def get_settlement(self, ticker) -> dict | None:
        return self.settled.get(ticker)
