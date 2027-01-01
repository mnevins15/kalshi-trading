"""No signal handler of the package waits for anything. It interrupts the main thread wherever that is, with the locks it holds
(`threading.Event` has a plain one): a handler that asks for one of them waits for its own thread, for ever. The runs themselves
are tried in test_options_diagnostic.py, test_feed_check.py, test_shadow_run.py, test_pilot_live.py and test_sender.py."""
import ast
import pathlib

SRC = pathlib.Path(__file__).resolve().parents[1] / "src" / "kalshi_trading"
# What a handler may call: each returns at once, whatever the interrupted thread holds (or ends the process, or the prompt).
MAY_CALL = {"_thread.start_new_thread", "ending.append", "seen.append", "fired.append", "signal.setitimer", "signal.Signals", "KeyboardInterrupt",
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
    assert set(seen) == {"cli.py", "watch.py", "owner_terminal.py", "modes/options_diagnostic.py", "modes/feed_check.py", "modes/shadow_run.py",
                         "modes/pilot_live.py", "modes/sender.py"}, seen
