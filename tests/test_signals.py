"""No signal handler of the package waits for anything. It interrupts the main thread wherever that is, with the locks it holds
(`threading.Event` has a plain one): a handler that asks for one of them waits for its own thread, for ever. The runs themselves
are tried in test_options_diagnostic.py, test_feed_check.py, test_shadow_run.py, test_pilot_live.py and test_sender.py."""
import ast
import pathlib
import signal
import threading
import time

import pytest

from kalshi_trading import stopping

SRC = pathlib.Path(__file__).resolve().parents[1] / "src" / "kalshi_trading"
# What a handler may call: each returns at once, whatever the interrupted thread holds (or ends the process, or the prompt).
MAY_CALL = {"stopping.ask", "ending.append", "seen.append", "self.seen.append", "fired.append", "signal.setitimer", "signal.Signals", "KeyboardInterrupt",
            "_Interrupted", "os._exit", "code"}


def _handlers(tree) -> list:
    """Every function that the module gives to `signal.signal`, by the name it has there (or the lambda itself)."""
    defs = {n.name: n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef)}
    out = []
    for n in ast.walk(tree):
        if isinstance(n, ast.Call) and ast.unparse(n.func) == "signal.signal":
            h = n.args[1]
            if isinstance(h, ast.Lambda):
                out.append((f"line {n.lineno}", h))
            elif isinstance(h, ast.Name) and h.id in defs:
                out.append((h.id, defs[h.id]))
            elif isinstance(h, ast.Attribute) and h.attr in defs:
                out.append((h.attr, defs[h.attr]))
            else:                                                # an earlier handler put back, or signal.SIG_IGN / SIG_DFL
                assert "signal.SIG_" in ast.unparse(h) or isinstance(h, ast.Name), ast.unparse(n)
    return out


def test_no_signal_handler_of_the_package_calls_anything_that_can_wait():
    seen = {}
    for path in sorted(SRC.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for name, h in _handlers(tree):
            calls = {ast.unparse(c.func) for c in ast.walk(h) if isinstance(c, ast.Call)}
            seen.setdefault(str(path.relative_to(SRC)), set()).add(name)
            assert calls <= MAY_CALL, (str(path.relative_to(SRC)), name, sorted(calls - MAY_CALL))
    assert set(seen) == {"cli.py", "watch.py", "owner_terminal.py", "stopping.py", "modes/options_diagnostic.py", "modes/feed_check.py", "modes/shadow_run.py",
                         "modes/pilot_live.py", "modes/sender.py"}, seen


def test_ask_waits_for_nothing_and_raises_nothing_where_no_thread_can_be_started(monkeypatch):
    """Into an order's answer, say, which would be booked as unknown for it."""
    halt = threading.Event()
    with halt._cond:                                             # held by the thread that the handler interrupted
        stopping.ask(halt)
        assert not halt.is_set()
    assert halt.wait(5)
    for error in (RuntimeError("can't start new thread"), MemoryError()):
        halt = threading.Event()
        monkeypatch.setattr(stopping._thread, "start_new_thread", lambda *a, e=error: (_ for _ in ()).throw(e))
        stopping.ask(halt)
        assert not halt.is_set()


def test_the_last_words_give_what_is_left_its_time_and_end_what_it_can_do_without(monkeypatch, handlers):
    """Once: the later signals of a lost terminal change nothing, and a question begun after the first is not asked at all."""
    left = []
    monkeypatch.setattr(stopping.os, "_exit", left.append)
    monkeypatch.setattr(stopping, "LAST_WORDS_S", 0.3)
    was = signal.getsignal(signal.SIGALRM)
    try:
        last, t0 = stopping.LastWords(2), time.monotonic()
        for sig in handlers:
            last.take(sig)
        signal.raise_signal(signal.SIGHUP)                       # the report is being made: nothing is raised into it
        time.sleep(0.05)
        rest = signal.getitimer(signal.ITIMER_REAL)[0]
        for sig in handlers:
            signal.raise_signal(sig)
        assert 0 < signal.getitimer(signal.ITIMER_REAL)[0] <= rest < 0.3
        with pytest.raises(stopping.Enough), last:
            raise AssertionError("asked all the same")
        last.code = 3
        while not left and time.monotonic() < t0 + 5:
            time.sleep(0.01)
        assert left == [3] and 0.25 < time.monotonic() - t0 < 2
        last = stopping.LastWords(2)
        last.take(signal.SIGTERM)
        with pytest.raises(stopping.Enough), last:
            signal.raise_signal(signal.SIGTERM)
            raise AssertionError("not ended")
        assert not last.asking
        signal.raise_signal(signal.SIGTERM)                      # and the report that follows is not interrupted
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, was)
