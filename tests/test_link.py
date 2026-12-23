"""The local link between the pilot's evaluator and the isolated sender (`modes/link.py`): exact messages, whole
lines, one peer checked by the kernel. Real Unix sockets in a temporary folder, inside this process; no network.
Which OS user may connect in production is a matter of the socket's folder and the units (`tests/systemd/`)."""
import os
import socket

import pytest

from kalshi_trading.modes import link


def hello(**over):
    m = {"v": 1, "type": "hello", "run_id": "pilot-1", "ticker": "SYNPIPE-B", "open_ts": 1_000, "close_ts": 901_000, "session": "a" * 32,
         "armed_ms": 1, "ceiling_ms": 300, "env": "prod", "account": "acct-1"}
    m.update(over)
    return m


def order(**over):
    m = {"v": 1, "type": "order", "session": "a" * 32, "run_id": "pilot-1", "ticker": "SYNPIPE-B", "decision_ts": 61_000, "decided_ms": 61_040,
         "deadline_mono_ns": 5, "side": "yes", "count": "1", "limit": "0.55", "fair_value": "0.60"}
    m.update(over)
    return m


def test_only_the_exact_messages_of_the_link_pass_and_none_can_carry_a_signature():
    assert link.check(hello()) and link.check(order())
    for bad in (dict(hello(), extra=1), {k: v for k, v in hello().items() if k != "env"}, hello(open_ts="1000"), hello(open_ts=True),
                hello(v=2), order(count=1), order(deadline_mono_ns=1.5), {"v": 1, "type": "sign"}, [], "hello"):
        with pytest.raises(link.Violation):
            link.check(bad)
    words = {"signature", "headers", "header", "path", "method", "key", "body", "url", "host", "secret", "token"}
    assert not any(set(f) & words for f in link.FIELDS.values())        # no message has a place for a request, a key or a signature
    assert set(link.FIELDS) == {"hello", "outcome", "stopped", "accept", "refuse", "health", "order", "fault", "done"}


def test_lines_are_whole_json_and_bounded():
    raw = link.encode(hello())
    ln = link.Lines()
    assert ln.feed(raw[:10]) == [] and ln.feed(raw[10:] + raw) == [hello(), hello()]
    for bad in (b"not json\n", b'{"v":1,"type":"hello"}\n', b"x" * (link.MAX_LINE + 1)):
        with pytest.raises(link.Violation):
            link.Lines().feed(bad)
    with pytest.raises(link.Violation):
        link.encode(dict(hello(), run_id="r" * link.MAX_LINE))


def test_one_peer_checked_by_the_kernel_and_every_later_one_closed_unanswered(tmp_path):
    path = str(tmp_path / "pilot.sock")
    lis = link.Listener(path, allowed_uid=os.getuid())
    assert os.stat(path).st_mode & 0o777 == 0o660
    a = link.connect(path)
    got = lis.accept(1.0)
    assert got is not None
    ep, peer = got
    assert peer == {"pid": os.getpid(), "uid": os.getuid(), "gid": os.getgid()}
    b = link.connect(path)                                  # a second caller waits in the backlog ...
    assert lis.refuse_more() == 1                           # ... and is closed without a word
    assert b.wait(0.5) == [] and b.closed == "the other end closed the link"
    assert ep.send(hello()) and a.wait(1.0) == [hello()]
    lis.close()
    assert not os.path.exists(path)
    with pytest.raises(OSError):
        link.connect(path)                                  # nothing listens any more


def test_a_peer_of_another_user_or_outside_the_named_unit_is_refused_and_waiting_goes_on(tmp_path):
    path = str(tmp_path / "pilot.sock")
    lis = link.Listener(path, allowed_uid=os.getuid() + 4242)
    c = link.connect(path)
    assert lis.accept(0.3) is None and lis.refused == [f"a peer of uid {os.getuid()}, not the feed owner's"]
    assert c.wait(0.3) == [] and c.closed == "the other end closed the link"
    lis.close()
    proc = tmp_path / "proc"
    (proc / str(os.getpid())).mkdir(parents=True)
    cg = proc / str(os.getpid()) / "cgroup"
    cg.write_text("12:cpu:/system.slice/kt-shadow.service\n0::/system.slice/kt-strategy@probe.service\n")
    lis = link.Listener(str(tmp_path / "u.sock"), allowed_uid=os.getuid(), unit="kt-shadow.service", proc=str(proc))
    link.connect(str(tmp_path / "u.sock"))
    assert lis.accept(0.3) is None and lis.refused == ["a peer outside kt-shadow.service"]   # a cgroup-v1 line names nothing
    cg.write_text("0::/system.slice/kt-shadow.service\n")
    link.connect(str(tmp_path / "u.sock"))
    assert lis.accept(0.5) is not None
    cg.unlink()
    assert link.peer_unit(os.getpid(), str(proc)) is None   # unreadable: no unit, so a unit check refuses
    lis.close()


def test_a_stale_socket_file_is_replaced_and_its_mode_is_the_listeners(tmp_path):
    path = str(tmp_path / "pilot.sock")
    old = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    old.bind(path)
    old.close()                                             # a file left by an ended sender
    lis = link.Listener(path, allowed_uid=os.getuid(), mode=0o600)
    assert os.stat(path).st_mode & 0o777 == 0o600
    lis.close()


def test_a_violation_or_an_end_closes_the_link_for_good_and_nothing_more_is_sent(tmp_path):
    path = str(tmp_path / "pilot.sock")
    lis = link.Listener(path, allowed_uid=os.getuid())
    a = link.connect(path)
    ep, _ = lis.accept(1.0)
    a.sock.sendall(link.encode(hello()))
    assert ep.wait(1.0) == [hello()]
    a.sock.sendall(link.encode(order()) + b'{"v":1,"type":"order"}\n')    # a good line read together with a broken one
    assert ep.wait(1.0) == [] and ep.closed.startswith("violation: order: fields")           # neither is acted on
    assert ep.send(order()) is False and ep.poll() == []
    assert a.wait(0.5) == [] and a.closed == "the other end closed the link"
    # an endpoint never sends what is not one of the link's messages: its own mistake ends it too
    lis2 = link.Listener(str(tmp_path / "b.sock"), allowed_uid=os.getuid())
    c = link.connect(str(tmp_path / "b.sock"))
    assert c.send({"v": 1, "type": "order"}) is False and c.closed.startswith("violation (own)")
    lis.close()
    lis2.close()


def test_the_session_tokens_are_random_and_compared_in_constant_time():
    a, b = link.token(), link.token()
    assert len(a) == 32 and a != b and link.same(a, a) and not link.same(a, b) and not link.same(a, None)
