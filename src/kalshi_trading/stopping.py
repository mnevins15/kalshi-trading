"""How a signal ends a run, for every command that takes one.

A handler interrupts the main thread wherever that is, with the locks it holds, and a terminal that goes away sends more than one
signal. So a handler waits for nothing: it notes in a plain value of its run that the signal came and asks for the run's end
(`ask`), and the run's loop looks at both. Once a command has closed all it had open and only its report is left, `LastWords`
takes the signals."""
from __future__ import annotations

import _thread
import os
import signal

BY_SIGNAL = "stopped by a signal"
LAST_WORDS_S = 5          # after a first signal: how long a command may take to say how it ends


def ask(halt) -> None:
    """Another thread sets `halt` (a `threading.Event`, which has a plain lock of its own). Where none can be started, nothing is
    raised into what the signal interrupted (an order's answer, say): the loop finds the plain value."""
    try:
        _thread.start_new_thread(halt.set, ())
    except (RuntimeError, MemoryError):
        pass


class Enough(Exception):
    """A signal came while the command was asking something that it can do without."""


class LastWords:
    """The end of a command that is its whole process: nothing of it is open any more, its report is made and printed. No signal cuts
    that short (of the several that a lost terminal sends, the second would take the report with it), and none is without effect: the
    first gives what is left `LAST_WORDS_S` seconds, and then the process ends with `code`, whatever holds it (a terminal held by
    Ctrl-S takes no more text). Inside `with` the command is asking something it can do without: a signal ends that at once."""

    def __init__(self, code: int):
        self.code, self.seen, self.asking = code, [], False

    def take(self, sig: int) -> None:
        signal.signal(signal.SIGALRM, self.over)
        signal.signal(sig, self.first)

    def first(self, signum, _frame) -> None:
        if not self.seen:
            self.seen.append(signum)
            signal.setitimer(signal.ITIMER_REAL, LAST_WORDS_S)
            if self.asking:
                raise Enough

    def over(self, *_) -> None:
        os._exit(self.code)

    def __enter__(self) -> None:
        self.asking = True
        if self.seen:
            raise Enough

    def __exit__(self, *_) -> None:
        self.asking = False
