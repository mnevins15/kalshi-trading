"""The owner's own terminal: where Stage B shows an approval phrase and where the owner types it back (Prompt 21,
item 3). A phrase is never a command-line argument, an environment variable, or a line of any output but this one
terminal's.

- `prodcheck preview` shows its phrase with `show`, after the JSON (which no longer holds it), written to the command's
  controlling terminal (/dev/tty) only. `prodcheck review-proof` shows its reinstatement phrase the same way.
- `prodcheck execute` and `prodcheck reinstate-proof` take no arguments. They ask for the phrase with `ask_hidden`:
  echo off, one line, and the terminal put back as it was whatever happens (Enter, Ctrl-C, Ctrl-D, a hang-up,
  SIGTERM, SIGQUIT, a time limit of the command's own; Ctrl-Z is ignored while it asks), without waiting for a terminal
  that Ctrl-S holds. Anything typed before the prompt is discarded when echo goes
  off, and anything left after the line is discarded on the way out, so nothing typed reaches the shell. The mode
  is the one used for passwords: echo off, line editing on.

Both refuse a command that is not interactive: its standard input and output must be a terminal, /dev/tty must
open, and the process must be in that terminal's foreground. Through `sudo kt-exec-run` this holds only with
`systemd-run --pty`, which the wrapper uses when its own input and output are a terminal. `--pipe` gives the unit
no terminal, and both refuse there. Nothing here falls back to reading standard input with echo on (the standard
library's getpass does that when it cannot turn echo off; it is not used).

What this cannot keep from a recording outside it (docs/EXECUTION_KEY.md, section 10): the terminal program's
scrollback and logs, tmux or screen, `script`, sudo's I/O log (log_output records what the preview shows, log_input
what is typed, echo or not), auditd or pam_tty_audit configured to record keystrokes (pam_tty_audit leaves out what
is typed with echo off unless its log_passwd option is set), a keystroke logger, the iPad's keyboard, a screenshot,
the clipboard. None of these is turned off here."""
from __future__ import annotations

import os
import re
import signal
import termios

LIMIT = 200                    # longer than any approval phrase: a longer line is refused, never cut to fit
TTY = "/dev/tty"
_PRINTABLE = re.compile(rb"[\x20-\x7e]*")
_SIGNALS = (signal.SIGINT, signal.SIGTERM, signal.SIGHUP, signal.SIGQUIT, signal.SIGALRM)


class TerminalRefused(Exception):
    """Nothing was typed in, read or used: the command says why and stops. `signum`: the signal that ended the prompt, which
    the command's own handler then never saw."""
    signum = 0


class _Interrupted(BaseException):
    """A signal while the prompt waits (raised by its handler, caught in `ask_hidden`)."""


def _interrupted(signum, _frame):
    raise _Interrupted(signum)


class Terminal:
    """The controlling terminal of an interactive command, open for reading and writing."""

    def __init__(self, fd: int):
        self.fd = fd

    @classmethod
    def open(cls, what: str) -> "Terminal":
        if not (os.isatty(0) and os.isatty(1)):
            raise TerminalRefused(f"{what} needs your terminal: run it by hand in an interactive session (its input and "
                                  "output on the terminal: not piped, redirected or run from a script)")
        try:
            fd = os.open(TTY, os.O_RDWR | os.O_NOCTTY | os.O_CLOEXEC)
        except OSError:
            raise TerminalRefused(f"{what} needs your terminal, and this command has none: run it by hand in an interactive "
                                  "session") from None
        try:
            if not os.isatty(fd) or os.tcgetpgrp(fd) != os.getpgrp():
                raise TerminalRefused(f"{what} must run in the foreground of your terminal")
        except BaseException as e:
            os.close(fd)
            if isinstance(e, OSError):
                raise TerminalRefused(f"{what} cannot use this terminal: run it by hand in an interactive session") from None
            raise
        return cls(fd)

    def close(self) -> None:
        if self.fd >= 0:
            os.close(self.fd)
            self.fd = -1

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        self.close()

    def show(self, text: str) -> None:
        """Write `text` on this terminal (never to standard output or a log)."""
        view = memoryview(text.encode("utf-8", "replace"))
        while view:
            view = view[os.write(self.fd, view):]

    def ask_hidden(self, prompt: str, *, limit: int = LIMIT) -> str:
        """One line typed with echo off, checked (`_checked`). The terminal is put back as it was before this returns
        or raises, and whatever else was typed is discarded. Raises TerminalRefused, never echoes what was typed."""
        fd, prior, data, outcome, fired = self.fd, {}, None, None, []
        mask = signal.pthread_sigmask(signal.SIG_BLOCK, ())          # the signal mask as it is (nothing changed)
        try:
            old = termios.tcgetattr(fd)
        except (termios.error, OSError):
            raise TerminalRefused("this terminal's settings cannot be read: nothing was typed in or used") from None
        new = [*old[:6], list(old[6])]
        new[0] = (old[0] | termios.ICRNL) & ~(termios.IGNCR | termios.INLCR)   # Enter (CR or NL) ends the line
        new[3] = (old[3] & ~(termios.ECHO | termios.ECHONL)) | termios.ICANON | termios.ISIG

        def stop(signum, _frame):                                    # the first signal ends the prompt; later ones
            if not fired:                                            # while it is put back are noted, not raised
                fired.append(signum)
                raise _Interrupted(signum)

        try:
            try:
                for s in _SIGNALS:
                    prior[s] = signal.signal(s, stop)
                prior[signal.SIGTSTP] = signal.signal(signal.SIGTSTP, signal.SIG_IGN)
                termios.tcsetattr(fd, termios.TCSAFLUSH, new)        # echo off; what was typed before is discarded
                if termios.tcgetattr(fd)[3] & (termios.ECHO | termios.ECHONL):
                    raise TerminalRefused("echo cannot be turned off on this terminal: nothing was typed in or used")
                self.show(prompt)
                data = os.read(fd, limit + 2)                        # one line, at most: line editing is on
            except BaseException as e:  # noqa: BLE001 - kept, and raised as a refusal once the terminal is back
                outcome = e
        except _Interrupted as e:                                    # the one signal, while the first was being kept
            outcome = e
        finally:
            # Put back with the signals held, so that nothing can leave echo off. Python runs a signal's handler at
            # its own moment (after any call, or a loop's jump back), which can be in here: `stop` raises at most
            # once, and only inside this `try` (the loop calls nothing outside it), so a second pass always ends.
            done = False
            while not done:
                try:
                    signal.pthread_sigmask(signal.SIG_BLOCK, _SIGNALS)
                    try:
                        termios.tcsetattr(fd, termios.TCSAFLUSH, old)    # echo back on; the rest typed is discarded
                    except (termios.error, OSError):
                        pass                                         # a terminal that hung up: nothing to put back
                    for s, h in prior.items():
                        signal.signal(s, h)
                    try:
                        os.set_blocking(fd, False)                   # held by Ctrl-S it takes no text: nothing waits for it here
                        try:
                            os.write(fd, b"\n")                      # the Enter that was not shown
                        finally:
                            os.set_blocking(fd, True)
                    except OSError:
                        pass
                    signal.pthread_sigmask(signal.SIG_SETMASK, mask)
                    done = True
                except _Interrupted as e:
                    outcome = outcome or e
        if fired:
            how = "Ctrl-C" if fired[0] == signal.SIGINT else signal.Signals(fired[0]).name
            refused = TerminalRefused(f"interrupted ({how}) at the prompt: nothing was used")
            refused.signum = fired[0]
            raise refused
        if isinstance(outcome, TerminalRefused):
            raise outcome
        if isinstance(outcome, KeyboardInterrupt):
            raise TerminalRefused("interrupted (Ctrl-C) at the prompt: nothing was used")
        if isinstance(outcome, (OSError, termios.error)):
            raise TerminalRefused("the terminal went away at the prompt (hung up): nothing was used")
        if outcome is not None:
            raise outcome
        return _checked(data, limit)


def _checked(data: bytes | None, limit: int = LIMIT) -> str:
    """The line as typed, or TerminalRefused, which never repeats it: printable ASCII only, at most `limit`
    characters, ended by Enter; the spaces a copy and paste may add around it are taken off, nothing else."""
    if not data:
        raise TerminalRefused("nothing was typed (the input ended): nothing was used")
    if not data.endswith(b"\n"):
        raise TerminalRefused("the line typed did not end with Enter, or is longer than any approval phrase: nothing was used")
    line = data[:-1]
    if len(line) > limit or not _PRINTABLE.fullmatch(line):
        raise TerminalRefused("the line typed holds characters that no approval phrase has: nothing was used")
    text = line.decode("ascii").strip(" ")
    if not text:
        raise TerminalRefused("nothing was typed: nothing was used")
    return text
