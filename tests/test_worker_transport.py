"""How the engine reaches the strategy process, and what it refuses: a process that can see a network, a process that
loaded another folder, a socket that runs it as the engine's own user, a process that stops answering. The real
frozen code is not needed here: a small stand-in process speaks the same line protocol. (The real process behind a
socket, as another user with no network, is the private test at the end.)"""
import json
import os
import shutil
import socket
import subprocess
import sys
import threading
from decimal import Decimal

import pytest

from kalshi_trading.modes import pilot_run
from kalshi_trading.strategy import ModelNotAvailable
from kalshi_trading.strategy_a import client

FAKE = r'''
import json, os, sys, time
hello = json.loads(sys.argv[1])
behaviour = sys.argv[2]
print(json.dumps({"hello": hello}), flush=True)
for line in sys.stdin:
    req = json.loads(line)
    if req["op"] == "close":
        print(json.dumps({"ok": True}), flush=True)
        break
    if behaviour == "hang":
        time.sleep(60)
    if behaviour == "die":
        os._exit(3)
    if behaviour == "half":                      # an unfinished line, then silence
        sys.stdout.write('{"rows": ['); sys.stdout.flush(); time.sleep(60)
    print(json.dumps({"echo": req}), flush=True)
'''


class Unit:
    """What systemd's socket unit does on the server, in miniature: one process per connection, its standard input
    and output being the connection itself."""

    def __init__(self, tmp_path, hello, behaviour="echo", command=None):
        self.path = str(tmp_path / "strategy.sock")
        self.script = tmp_path / "fake_worker.py"
        self.script.write_text(FAKE)
        self.command = command or [sys.executable, "-I", str(self.script), json.dumps(hello), behaviour]
        self.server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.server.bind(self.path)
        self.server.listen(4)
        self.procs = []
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self):
        while True:
            try:
                conn, _ = self.server.accept()
            except OSError:
                return
            self.procs.append(subprocess.Popen(self.command, stdin=conn, stdout=conn, stderr=subprocess.DEVNULL))
            conn.close()

    def close(self):
        self.server.close()
        for p in self.procs:
            p.kill()
            p.wait()


def hello(folder, **kw):
    h = {"net": ["lo"], "uid": os.getuid() + 1, "artifact": str(folder), "wrapper": "w", "config_digest": "c" * 64, "model_digest": "m" * 64, "margin": 0.02}
    h.update(kw)
    return h


@pytest.fixture
def unit(tmp_path):
    made = []

    def make(**kw):
        behaviour = kw.pop("behaviour", "echo")
        u = Unit(tmp_path, hello(tmp_path / "artifact", **kw), behaviour)
        made.append(u)
        return u
    (tmp_path / "artifact").mkdir()
    yield make
    for u in made:
        u.close()


def test_a_sandboxed_process_behind_a_socket_is_accepted_and_answers(unit, tmp_path, monkeypatch):
    u = unit()
    w = client.Worker(str(tmp_path / "artifact"), socket_path=u.path)
    assert w.how == f"sandboxed unit behind {u.path}" and w.hello["net"] == ["lo"]
    assert w.request({"op": "step", "t": 5}) == {"echo": {"op": "step", "t": 5}}
    big = {"op": "step", "events": ["x" * 1000] * 3000}                       # several megabytes each way
    assert w.request(big) == {"echo": big}
    w.close()
    w.close()                                                                 # closing twice is harmless
    # the configured socket is used without being named
    monkeypatch.setattr(client, "STRATEGY_SOCKET", u.path)
    w = client.Worker(str(tmp_path / "artifact"))
    assert w.sock is not None and w.proc is None
    w.close()


@pytest.mark.parametrize("kw, why", [
    ({"net": ["eth0", "lo"]}, "can see a network"),
    ({"net": None}, "can see a network"),                                     # no report is not a pass
    ({"artifact": "/somewhere/else"}, "different folder"),
    ({"uid": os.getuid()}, "same user"),
])
def test_a_process_that_is_not_sandboxed_is_refused(unit, tmp_path, kw, why):
    u = unit(**kw)
    with pytest.raises(ModelNotAvailable, match=why):
        client.Worker(str(tmp_path / "artifact"), socket_path=u.path)


def test_a_socket_nobody_listens_on_is_a_clear_refusal(tmp_path):
    with pytest.raises(ModelNotAvailable, match="not accepting connections"):
        client.Worker(str(tmp_path), socket_path=str(tmp_path / "nothing.sock"))


@pytest.mark.parametrize("behaviour, why", [("hang", "did not answer within"), ("half", "did not answer within"), ("die", "ended")])
def test_a_process_that_stops_answering_is_a_fault_and_no_decision_follows(unit, tmp_path, monkeypatch, behaviour, why):
    """Silence, half a line, or death: the strategy object faults for good and decides nothing more; the engine side
    never waits for ever."""
    monkeypatch.setattr(client, "REQUEST_TIMEOUT_S", 0.3)
    u = unit(behaviour=behaviour)
    w = client.Worker(str(tmp_path / "artifact"), socket_path=u.path)
    strat = client.StrategyA({"ticker": "SYN15M-A"}, worker=w, pin={"version": "v", "outer_sha256": "0" * 64})
    assert strat.required_margin == Decimal("0.02")
    d = strat.decide(60_000)
    assert d.side is None and d.skip.startswith("fault: ") and why in d.skip and d.gates == {"strategy_process": False}
    d2 = strat.decide(61_000)                                                 # durable for this instance
    assert d2.side is None and d2.skip == d.skip
    strat.close()


def test_frozen_code_is_never_started_where_its_network_cannot_be_taken_away(monkeypatch):
    """An ordinary server user may not create a network namespace. Then the code runs only if the whole command is
    already off the network; otherwise it is refused, with the way out named. There is no quiet fallback."""
    monkeypatch.setattr(shutil, "which", lambda name: None)                   # no `unshare` at all
    monkeypatch.setattr(client, "network_interfaces", lambda: ["eth0", "lo"])
    with pytest.raises(ModelNotAvailable, match="kt-offline"):
        client.isolation()
    monkeypatch.setattr(client, "network_interfaces", lambda: ["lo"])
    assert client.isolation() == ([], "the whole command runs without a network (loopback only)")
    monkeypatch.setattr(client, "network_interfaces", lambda: [])
    assert client.isolation()[0] == []
    # `unshare` exists but this user may not use it: the same two outcomes
    monkeypatch.setattr(shutil, "which", lambda name: "/usr/bin/false")
    monkeypatch.setattr(client, "network_interfaces", lambda: ["ens5", "lo"])
    with pytest.raises(ModelNotAvailable, match="cannot be taken away"):
        client.isolation()
    assert client.off_network(["lo"]) and client.off_network([]) and not client.off_network(None) and not client.off_network(["lo", "wg0"])


def test_the_engine_reads_its_own_interfaces_from_the_kernel():
    names = client.network_interfaces()
    assert names == sorted(names) and "lo" in names


# --------------------------------------------------------------------------- private: the real frozen code
ARTIFACTS = os.path.join(os.path.dirname(__file__), "..", "artifacts")
REPO = os.path.join(os.path.dirname(__file__), "..")


def real_unit_possible():
    return (os.path.exists(os.path.join(ARTIFACTS, "PARITY_VERIFIED.json")) and os.path.exists(os.path.join(REPO, ".venv-strategy", "bin", "python"))
            and os.getuid() == 0 and shutil.which("unshare") and shutil.which("setpriv"))


@pytest.mark.skipif(not real_unit_possible(), reason="needs the approved private handoff, the strategy environment and root (to drop to another user)")
def test_private_the_real_strategy_behind_a_socket_as_another_user_with_no_network_gives_the_same_rehearsal(tmp_path, monkeypatch):
    """The server arrangement with the real frozen code: the process is started per connection, as user `nobody`,
    in an empty network namespace, and reached only through a socket file. The whole pilot rehearsal through it gives
    the same result as the directly started process (tests/test_pipeline.py)."""
    from kalshi_trading.strategy import approved_pin
    pin = approved_pin(ARTIFACTS)
    link = os.path.join(ARTIFACTS, "approved")
    assert os.path.realpath(link) == os.path.realpath(pin["path"])           # what the server's unit file names
    command = ["unshare", "-n", "setpriv", "--reuid=65534", "--regid=65534", "--clear-groups", "--inh-caps=-all", "--no-new-privs",
               "env", "-i", "LANG=C.UTF-8", "OPENBLAS_NUM_THREADS=1", "OMP_NUM_THREADS=1", "MKL_NUM_THREADS=1",
               os.path.join(REPO, ".venv-strategy", "bin", "python"), "-I", "-B", os.path.join(os.path.dirname(client.__file__), "worker.py"), "--artifact", link]
    os.chmod(tmp_path, 0o755)
    u = Unit(tmp_path, {}, command=command)
    os.chmod(u.path, 0o666)
    try:
        monkeypatch.setattr(client, "STRATEGY_SOCKET", u.path)
        w = client.Worker(pin["path"])
        assert w.hello["net"] == ["lo"] and w.hello["uid"] == 65534 and w.proc is None
        w.close()
        out = pilot_run.rehearse(ARTIFACTS, str(tmp_path / "state"), repo_root=REPO)
    finally:
        u.close()
    assert out["orders_decided_by_the_rule"] == 192 and out["orders_sent_to_the_mock_exchange"] == 8
    assert out["actual_stopped"] == "cap" and out["paper_stopped"] == "cap" and out["unresolved"] == []
    assert out["reconciliation"]["reconciled"] is True and out["frozen_ledger"] == "192 orders through the frozen one-second code"
    assert out["paper_vs_frozen_on_the_same_orders"] == {"orders_given_to_both": 8, "identical_fill_and_price": 8, "first_difference": None,
                                                             "orders_the_frozen_code_could_not_read": 0}
