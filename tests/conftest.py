import os
import socket
from decimal import Decimal

import pytest

os.environ["KT_OFFLINE"] = "1"
for _v in ("KALSHI_PROD_KEY_ID", "KALSHI_PROD_PRIVATE_KEY_FILE", "KALSHI_DEMO_KEY_ID", "KALSHI_DEMO_PRIVATE_KEY_FILE"):
    os.environ.pop(_v, None)

from kalshi_trading import ledger as L  # noqa: E402
from kalshi_trading.engine import Engine, Signal, WritePermit  # noqa: E402
from kalshi_trading.exchange import MockExchange  # noqa: E402
from kalshi_trading.fees import FeeBook, FeeSchedule  # noqa: E402

D = Decimal
T = "SYNTH-TEST-1"


@pytest.fixture(autouse=True)
def no_stage_b_pointer(monkeypatch, tmp_path):
    """Stage B's record pointer (`stage_b_record.POINTER`, /etc/kt/stage-b-record on a server) is never this
    machine's: each test has its own path, absent unless the test writes it."""
    from kalshi_trading import stage_b_record
    monkeypatch.setattr(stage_b_record, "POINTER", str(tmp_path / "no-stage-b-record-pointer"))


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    """Tests can never reach a network, whatever the code under test does. A socket file on the local disk (how the
    engine reaches the sandboxed strategy process on the server) is not a network and stays usable."""
    real = socket.socket.connect

    def deny(*a, **k):
        raise AssertionError("network access attempted in offline tests")

    def local_only(self, address, *a, **k):
        if self.family == socket.AF_UNIX:
            return real(self, address, *a, **k)
        deny()
    monkeypatch.setattr(socket.socket, "connect", local_only)
    monkeypatch.setattr(socket, "create_connection", deny)


class Clock:
    def __init__(self, t=1_900_000_000_000):
        self.t = t

    def __call__(self):
        return self.t


class Rig:
    """One mock exchange + one writer ledger + one engine."""

    def __init__(self, tmp, *, cap="5", mode="replay", fees=True, name="t.db", exchange=None, clock=None):
        self.tmp, self.clock = str(tmp), clock or Clock()
        self.path = os.path.join(self.tmp, name)
        self.stop_file = os.path.join(self.tmp, "STOP")
        self.ex = exchange or MockExchange(cash=D("100"), clock=self.clock)
        if T not in self.ex.markets:
            self.ex.add_market(T)
            self.ex.set_book(T, yes_asks=[(D("0.30"), D("10"))], no_asks=[(D("0.72"), D("10"))])
        # whole-contract synthetic market: keeps the 1-contract reservation at limit + 0.03 in these tests
        self.fees = FeeBook([FeeSchedule("SYNTH", D("0.07"), "test", "n/a", fractional_fills=False)] if fees else [])
        self.cap, self.mode = D(cap), mode
        self.open()

    def open(self):
        self.ledger = L.Ledger(self.path, writer=True, clock=self.clock)
        self.permit = WritePermit("mock", "acct", self.mode, frozenset([T]))
        self.engine = Engine(ledger=self.ledger, api=self.ex, mode=self.mode, account="acct", fees=self.fees,
                             scopes={"total": self.cap}, permit=self.permit, stop_file=self.stop_file,
                             run_id="run", model_pin="test")
        return self

    def restart(self):
        self.ledger.close()
        return self.open()

    def buy(self, side="yes", limit="0.40", count="1", ts=None, **kw):
        return self.engine.submit(Signal(T, side, D(count), D(limit), ts or self.clock.t, **kw))


@pytest.fixture
def rig(tmp_path):
    r = Rig(tmp_path)
    yield r
    r.ledger.close()
