"""The pilot's two keys over the in-process mock exchange, for the live pilot's tests (test_pilot_live.py,
test_pilot_keys.py). Each `Side` stands where one key's `kalshi_client.KalshiClient` stands: it answers from the
shared `MockExchange` (and from the test world's made-up market data), records every call with the key that made it,
and refuses, as the real client does before signing, anything its key may not sign. The two sides are put together by
the REAL `kalshi_client.TwoKeyClient`, so which key each call reaches is the production routing, not the test's.

Nothing leaves the process. `status` makes a side answer a call with an HTTP status instead (401 deleted, 403
refused, 429 rate limited), told to the observers first, as the real client tells them of every answer."""
from __future__ import annotations

import time

from kalshi_trading import keyscope
from kalshi_trading.engine import PermitError, WritePermit
from kalshi_trading.exchange import ExchangeError, NotSent, Rejected, hand_over
from kalshi_trading.kalshi_client import RateLimited, TwoKeyClient

DATA_CALLS = frozenset({"ws_headers", "markets_text", "candles_text", "get_market", "get_order", "find_order_by_client_id",
                        "resting_orders", "get_fills", "get_position", "get_balance", "get_settlement", "list_api_keys",
                        "account_identity", "get_limits", "ping_market", "order_records", "fill_records", "historical_cutoff",
                        "fee_changes", "exchange_status"})
EXECUTION_CALLS = frozenset({"get_balance", "create_order", "bind_permit", "open_write_gate"})   # its own read, the order
LOCAL = frozenset({"ws_headers", "bind_permit", "open_write_gate"})            # sign or bind; no request is made


class Side:
    def __init__(self, role, key_id, ex, world, log, *, account, status=None, env="prod", subaccount=0):
        self.key_role, self.key_id, self.env, self.subaccount, self.account = role, key_id, env, subaccount, account
        self.ex, self.world, self.log = ex, world, log
        self.status = status if status is not None else {}
        self.observers: list = []
        self._permit = None
        self.gate = None
        self.data_key_id = None
        # As the real client: when this key last asked the balance, on the clients' clock (seconds).
        self.balance_read_at = None
        clock = getattr(world, "clock", None)
        self._clock = (lambda: clock() / 1000) if clock is not None else time.time

    def _call(self, name, fn, *a, **k):
        self.log.append((self.key_role, name))
        if name not in (EXECUTION_CALLS if self.key_role == keyscope.EXECUTION else DATA_CALLS):
            raise PermitError(f"the {self.key_role} key does not sign {name}")
        method = "POST" if name == "create_order" else "GET"
        if name == "get_balance":
            self.balance_read_at = self._clock()
        st = None if name in LOCAL else self.status.get(name)
        if st is not None:
            for look in self.observers:
                look(self.key_role, method, name, st)
            if st == 429:
                raise RateLimited(f"rate limited on {name}")
            if name == "create_order":
                raise Rejected(f"HTTP {st}")
            raise ExchangeError(f"read {name} returned HTTP {st}")
        out = fn(*a, **k)
        if name not in LOCAL:
            for look in self.observers:
                look(self.key_role, method, name, 200)
        return out

    # ---- the data key's -------------------------------------------------------------------------------------------
    def ws_headers(self):
        return self._call("ws_headers", lambda: {"KALSHI-ACCESS-KEY": self.key_id, "KALSHI-ACCESS-TIMESTAMP": "1", "KALSHI-ACCESS-SIGNATURE": "sig"})

    def markets_text(self, query, *, control_ledger=None):
        return self._call("markets_text", self.world.markets_text, query, control_ledger=control_ledger)

    def candles_text(self, tickers, start_ts, end_ts, *, control_ledger=None):
        return self._call("candles_text", self.world.candles_text, tickers, start_ts, end_ts, control_ledger=control_ledger)

    def get_market(self, ticker):
        return self._call("get_market", self.ex.get_market, ticker)

    def fee_changes(self, series_ticker, event_ticker):
        return self._call("fee_changes", self.ex.fee_changes, series_ticker, event_ticker)

    def get_order(self, order_id):
        return self._call("get_order", self.ex.get_order, order_id)

    def find_order_by_client_id(self, ticker, client_order_id):
        return self._call("find_order_by_client_id", self.ex.find_order_by_client_id, ticker, client_order_id)

    # The order and fill lists (live and archived) and the cutoff, as Stage B's checks read them.
    def order_records(self, ticker, *, historical=False, pages=100):
        return self._call("order_records", self.ex.order_records, ticker, historical=historical, pages=pages)

    def fill_records(self, *, ticker, order_id=None, historical=False, pages=100):
        return self._call("fill_records", self.ex.fill_records, ticker=ticker, order_id=order_id, historical=historical, pages=pages)

    def historical_cutoff(self):
        return self._call("historical_cutoff", self.ex.historical_cutoff)

    def resting_orders(self, ticker, account_wide=False):
        return self._call("resting_orders", self.ex.resting_orders, ticker)

    def get_fills(self, **kw):
        return self._call("get_fills", lambda: self.ex.get_fills(**kw))

    def get_position(self, ticker):
        return self._call("get_position", self.ex.get_position, ticker)

    def exchange_status(self):
        return self._call("exchange_status", self.ex.exchange_status)

    def get_balance(self, exchange_index=None):
        if self.key_role == keyscope.EXECUTION:                       # the execution key's own read of its subaccount
            return self._call("get_balance", self.ex.execution_read)
        return self._call("get_balance", lambda: self.ex.get_balance(exchange_index))

    def get_settlement(self, ticker):
        return self._call("get_settlement", self.ex.get_settlement, ticker)

    def list_api_keys(self):
        return self._call("list_api_keys", self.ex.list_api_keys)

    def account_identity(self):
        # The user id of the account's latest order (Stage B's, at least), as the data key reads it account-wide.
        return self._call("account_identity", lambda: getattr(self.world, "identity", self.ex.user_id))

    def get_limits(self):
        return self._call("get_limits", lambda: {"usage_tier": "basic"})

    def ping_market(self, ticker):
        return self._call("ping_market", lambda: ticker in self.ex.markets)

    # ---- the execution key's ----------------------------------------------------------------------------------------
    def bind_permit(self, permit):
        def bind():
            if type(permit) is not WritePermit:
                raise PermitError("only a WritePermit can be bound")
            permit.check(self.env, self.account, next(iter(permit.tickers)), count_use=False)
            self._permit = permit
        return self._call("bind_permit", bind)

    def open_write_gate(self, stage_a, now_ms=None):
        def gate():
            if (not stage_a or not stage_a.get("passed") or stage_a.get("account") != self.account
                    or stage_a.get("key_fingerprint") != keyscope.fingerprint(self.key_id) or stage_a.get("key_subaccount_lock") != self.subaccount):
                raise PermitError("the Stage A on record is not a passing check of THIS execution key")
            self.gate = dict(stage_a)
        return self._call("open_write_gate", gate)

    def create_order(self, req, handoff=None):
        """As the real client: signed, then the transport opens its connection and runs the order's last check
        (`handoff`) before it writes. A refusal there is NotSent: logged as `create_order_not_sent`, never as an order."""
        def check():
            if self._permit is None or self.gate is None:
                raise PermitError("no write permit bound, or the write gate is closed")
            self._permit.check(self.env, self.account, req.ticker, count_use=False)
        if handoff is None:
            return self._call("create_order", lambda: (check(), self.ex.create_order(req))[1])
        check()
        try:
            hand_over(handoff)
        except NotSent:
            self.log.append((self.key_role, "create_order_not_sent"))
            raise
        return self._call("create_order", lambda: self.ex.create_order(req))


def pair(ex, world, log, *, data_key="mock-data-key", exec_key="mock-exec-key", data_account="acct-data", exec_account="acct-1",
         status=None) -> TwoKeyClient:
    """The real two-key client over two sides. `status`: {"data": {...}, "execution": {...}} answers to inject."""
    status = status if status is not None else {"data": {}, "execution": {}}
    data = Side(keyscope.DATA, data_key, ex, world, log, account=data_account, status=status["data"])
    execution = Side(keyscope.EXECUTION, exec_key, ex, world, log, account=exec_account, status=status["execution"])
    execution.data_key_id = data_key
    return TwoKeyClient(data, execution)
