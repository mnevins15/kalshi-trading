"""Exchange interface types and a deterministic in-memory MockExchange.

The mock is for offline tests, replay and the simulated pilot ledger. It is
NOT Kalshi: its matching, fee rounding and settlement are simple stand-ins.
Anything proven only against it must be labeled SIMULATED.
"""
from __future__ import annotations

import itertools
from dataclasses import dataclass, field
from decimal import Decimal

from .fees import OrderFeeTracker
from .money import CENT, ONE, ZERO, TickTable


class ExchangeError(Exception):
    pass


class Rejected(ExchangeError):
    """Definite refusal by the exchange: the order does not exist."""


class RateLimited(Rejected):
    pass


class OfflineError(ExchangeError):
    """KT_OFFLINE=1: the process is not allowed a network. Never a failure to retry."""


class AmbiguousSubmit(ExchangeError):
    """Outcome unknown (timeout, disconnect, 5xx). The order may or may not exist."""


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
    fee_type: str = ""          # exchange-reported series fee model, when known
    fee_multiplier: str = ""


@dataclass
class _Book:
    yes_asks: list = field(default_factory=list)   # [(price, size)] to buy YES
    no_asks: list = field(default_factory=list)    # [(price, size)] to buy NO


class MockExchange:
    env = "mock"

    def __init__(self, *, cash=Decimal("100"), fee_rate=Decimal("0.07"), page_size=100, clock=None,
                 precision=CENT, user_id="mock-user"):
        self.precision, self.user_id = precision, user_id     # balance precision: 0.01 non-direct, 0.0001 direct
        self.markets: dict[str, MarketInfo] = {}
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

    # ---- setup helpers ---------------------------------------------------------
    def add_market(self, ticker, *, category="Synthetic", series=None, title="synthetic test market",
                   ticks=None, close_ts=None, status="active"):
        self.markets[ticker] = MarketInfo(ticker, status, category, series or ticker.split("-")[0], title,
                                          ticks or TickTable.linear_cent(), close_ts)
        self.books[ticker] = _Book()
        self.pos[ticker] = {"yes": ZERO, "no": ZERO}

    def set_book(self, ticker, yes_asks=(), no_asks=()):
        self.books[ticker] = _Book(sorted(yes_asks), sorted(no_asks))

    def set_status(self, ticker, status):
        m = self.markets[ticker]
        self.markets[ticker] = MarketInfo(m.ticker, status, m.category, m.series, m.title, m.ticks, m.close_ts, m.result)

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
        self.by_client[req.client_order_id] = oid
        if fault == "lost_ack":
            raise AmbiguousSubmit("timeout waiting for acknowledgement (order WAS processed)")
        return OrderAck(oid, self._clock())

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
        p = self.pos[ticker]
        payout = p[result]
        self.cash += payout
        self.settled[ticker] = {"ticker": ticker, "result": result, "payout": payout, "ts": self._clock()}
        self.pos[ticker] = {"yes": ZERO, "no": ZERO}
        m = self.markets[ticker]
        self.markets[ticker] = MarketInfo(m.ticker, "settled", m.category, m.series, m.title, m.ticks, m.close_ts, result)

    # ---- read ------------------------------------------------------------------
    def get_market(self, ticker) -> MarketInfo:
        if ticker not in self.markets:
            raise ExchangeError(f"unknown market {ticker}")
        return self.markets[ticker]

    def get_order(self, order_id) -> OrderState | None:
        return self.orders.get(order_id)

    def find_order_by_client_id(self, ticker, client_order_id) -> OrderState | None:
        oid = self.by_client.get(client_order_id)
        return self.orders.get(oid) if oid else None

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

    def get_balance(self) -> Decimal:
        return self.cash

    def get_settlement(self, ticker) -> dict | None:
        return self.settled.get(ticker)
