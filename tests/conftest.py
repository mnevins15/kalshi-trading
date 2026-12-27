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


def stage_b_on(led, folder) -> str:
    """Stage B switched on in the test record `led`, exactly as `kt prodcheck on` records it
    (`stage_b_switch.switch_on`): a configuration file of its own in `folder` saying `enabled = true`, and a STOP switch
    set while it switches on and removed after (each test hands execute its own STOP paths). Returns that file's path."""
    import pathlib
    from kalshi_trading import stage_b_switch
    folder = pathlib.Path(folder)
    cfg = folder / "stage-b-switch.toml"
    if not cfg.exists():
        cfg.write_text("[prodcheck]\nenabled = true\n")
    stop = folder / "stage-b-switch.STOP"
    stop.touch()
    try:
        snap = stage_b_switch.snapshot(str(cfg))
        stage_b_switch.switch_on(led, str(cfg), dict(path=snap["path"], identity=snap["identity"]), stop_files=[str(stop)])
    finally:
        stop.unlink()
    return str(cfg)


class FakeTerminal:
    """A scripted stand-in for the owner's terminal, put in place of `cli._terminal` by the in-process CLI tests: what
    a command shows on it is kept (`shown`), what the owner types is given in advance (`typed`; nothing left: the
    input ended), and what typed text goes through is checked as the real one checks it (`owner_terminal._checked`).
    The real terminal runs on real terminals in tests/test_owner_terminal.py and, through `sudo kt-exec-run`, under
    systemd in tests/systemd/."""

    APPROVAL = r"APPROVE pc-[0-9a-f]{16} [0-9a-f]{16}"
    REINSTATEMENT = r"REINSTATE [0-9a-f]{12} [0-9a-f]{16}"

    def __init__(self, refuse: str | None = None):
        self.shown: list[str] = []
        self.typed: list[str] = []
        self.asked: list[str] = []
        self.opened: list[str] = []
        self.refuse = refuse                       # set: no terminal (a command run from a script)

    def __call__(self, what):                      # as cli._terminal(what)
        from kalshi_trading import owner_terminal
        if self.refuse:
            raise owner_terminal.TerminalRefused(f"{what} needs your terminal: {self.refuse}")
        self.opened.append(what)
        return self

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return None

    def close(self):
        return None

    def show(self, text):
        self.shown.append(text)

    def ask_hidden(self, prompt, **_kw):
        from kalshi_trading import owner_terminal
        self.asked.append(prompt)
        if not self.typed:
            raise owner_terminal.TerminalRefused("nothing was typed (the input ended): nothing was used")
        return owner_terminal._checked(self.typed.pop(0).encode() + b"\n")

    def phrase(self, kind: str = "APPROVAL") -> str | None:
        """The last phrase of that kind shown on the terminal."""
        import re
        found = re.findall(getattr(self, kind), "".join(self.shown))
        return found[-1] if found else None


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


def grant_all(control, uses=None):
    """Made-up data grants for every source this build lets anyone grant (a test of other rules of the gates). Deribit
    is left out while its host is blocked: no grant can be recorded for it then."""
    from kalshi_trading import guards
    from kalshi_trading.strategy_a import sources
    for s in guards.DATA_SUBJECTS:
        if sources.SOURCES.get(s, {}).get("host") in sources.BLOCKED_HOSTS:
            continue
        # a route's grant names the regions it holds in (only once a test has unblocked its host, as a hypothetical)
        guards.grant_data(control, s, uses or guards.DATA_USES, basis="made up, in a test", by="owner",
                          **({"regions": ["US"]} if s in guards.ROUTE_SUBJECTS else {}))
