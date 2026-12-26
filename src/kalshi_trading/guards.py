"""Research-isolation guards.

* The frozen test window (2026-12-08 .. 2026-12-28, read on 2026-12-30) is
  protected permanently: no data stamped inside it, and no market whose ticker
  encodes a date inside it, may enter this repo -- before or after release.
* BTC shadow/live modes need an explicit owner acknowledgment that the
  official read occurred. The calendar is necessary but never sufficient.
* The unrelated-market checks must stay away from anything crypto-related
  (which also keeps them away from the daily 5 pm BTC study's tickers).
"""
from __future__ import annotations

import json
import os
import re
from datetime import datetime, timezone

# Padded by a day on each side so no timezone interpretation can leak the window.
PROTECTED_START_MS = int(datetime(2026, 12, 7, tzinfo=timezone.utc).timestamp() * 1000)
PROTECTED_END_MS = int(datetime(2026, 12, 30, tzinfo=timezone.utc).timestamp() * 1000)
EARLIEST_ACK_MS = int(datetime(2026, 12, 30, tzinfo=timezone.utc).timestamp() * 1000)

RELEASE_STATEMENT = ("I confirm the official December 30 2026 read of the frozen test has occurred "
                     "and the protected window is closed")

_CRYPTO_WORDS = ("BTC", "BITCOIN", "ETH", "ETHEREUM", "CRYPTO", "SOL", "SOLANA", "XRP", "DOGE", "BRTI",
                 "COINBASE", "BINANCE", "STABLECOIN", "ALTCOIN", "LITECOIN", "LTC", "BNB", "ADA", "HYPE")
_CRYPTO_RE = re.compile(r"(?<![A-Z])(" + "|".join(_CRYPTO_WORDS) + r")", re.I)
_TICKER_CRYPTO_RE = re.compile("|".join(_CRYPTO_WORDS), re.I)
_MONTHS = {m: i + 1 for i, m in enumerate("JAN FEB MAR APR MAY JUN JUL AUG SEP OCT NOV DEC".split())}
_TICKER_DATE_RE = re.compile(r"(\d{2})(JAN|FEB|MAR|APR|MAY|JUN|JUL|AUG|SEP|OCT|NOV|DEC)(\d{2})")


class IsolationError(Exception):
    pass


def test_clock_offset_ms() -> int:
    """`KT_TEST_CLOCK_OFFSET_MS`: a shift of this process's wall clock, for the offline end-to-end tests whose made-up
    markets lie outside the protected dates while real time passes. Refused unless the process is offline (it then
    reaches this machine only); 0 when unset."""
    v = os.environ.get("KT_TEST_CLOCK_OFFSET_MS", "").strip()
    if not v:
        return 0
    if not offline():
        raise IsolationError("KT_TEST_CLOCK_OFFSET_MS is for offline tests only")
    try:
        return int(v)
    except ValueError:
        raise IsolationError("KT_TEST_CLOCK_OFFSET_MS is a whole number of milliseconds") from None


def stop_set(path: str) -> bool:
    """Is the STOP switch at `path` set? Fail closed: only a clean "no such file" says it is not. A path this process
    cannot examine (a folder it may not enter, an I/O error) counts as set."""
    try:
        os.stat(path)
    except FileNotFoundError:
        return False
    except OSError:
        return True
    return True


def offline() -> bool:
    """Whether this process is forbidden every use of a network. The switch is written `KT_OFFLINE=1` everywhere
    (tests, CI, the offline wrapper on the server); it is read as set for ANY value but the empty one and `0`, so
    that `true`, `yes` or a stray space never reads as permission to connect."""
    return os.environ.get("KT_OFFLINE", "").strip() not in ("", "0")


PR_GET_DUMPABLE, PR_SET_DUMPABLE = 3, 4      # <linux/prctl.h>


def undumpable() -> None:
    """Make this process non-dumpable (`prctl(PR_SET_DUMPABLE, 0)`), before it loads a key. The kernel then writes no
    core dump of its memory, and lets no process without CAP_SYS_PTRACE (no engine unit has it), of the same user
    and group or not, open this process's /proc entries: its root (and through it the unit's private
    /run/credentials), its open files, environment and memory. It holds until the process starts another program,
    which the sender never does. Raises OSError when the kernel did not take it: the caller refuses (fail closed)."""
    import ctypes
    try:
        prctl = ctypes.CDLL(None, use_errno=True).prctl
    except (OSError, AttributeError) as e:
        raise OSError("prctl is not available here: this process cannot be made non-dumpable") from e
    if prctl(PR_SET_DUMPABLE, 0, 0, 0, 0) != 0:
        raise OSError(ctypes.get_errno(), "prctl(PR_SET_DUMPABLE, 0) was refused")
    if prctl(PR_GET_DUMPABLE, 0, 0, 0, 0) != 0:
        raise OSError("this process is still dumpable after prctl(PR_SET_DUMPABLE, 0)")


class NotReleased(IsolationError):
    pass


def is_protected_ts(ts_ms: int) -> bool:
    return PROTECTED_START_MS <= ts_ms < PROTECTED_END_MS


def assert_ts_allowed(ts_ms: int, what: str = "event"):
    if is_protected_ts(ts_ms):
        raise IsolationError(f"{what} timestamp {ts_ms} falls inside the protected December 2026 window")


def ticker_in_protected_window(ticker: str) -> bool:
    for yy, mon, dd in _TICKER_DATE_RE.findall(ticker.upper()):
        try:
            d = datetime(2000 + int(yy), _MONTHS[mon], int(dd), 12, tzinfo=timezone.utc)
        except ValueError:
            continue
        if is_protected_ts(int(d.timestamp() * 1000)):
            return True
    return False


def assert_ticker_allowed(ticker: str):
    if ticker_in_protected_window(ticker):
        raise IsolationError(f"ticker {ticker} encodes a date inside the protected window")


def is_crypto_ticker(ticker: str) -> bool:
    """Deliberately over-broad substring match on tickers (false positives are fine)."""
    return bool(_TICKER_CRYPTO_RE.search(ticker))


def is_crypto_text(text: str) -> bool:
    return bool(_CRYPTO_RE.search(text or ""))


def assert_unrelated_market(ticker: str, *, series: str = "", category: str = "", title: str = ""):
    """Raise unless the market is verifiably unrelated to crypto."""
    for name, v in (("ticker", ticker), ("series", series)):
        if is_crypto_ticker(v or ""):
            raise IsolationError(f"{name} {v!r} looks crypto-related; refused")
    if not category:
        raise IsolationError("market category unknown; cannot verify it is unrelated")
    if is_crypto_text(category) or category.strip().lower() in ("crypto", "cryptocurrency", "financials"):
        raise IsolationError(f"category {category!r} is not allowed for the unrelated-market check")
    if is_crypto_text(title):
        raise IsolationError("market title mentions crypto; refused")
    assert_ticker_allowed(ticker)


def ack_release(control_ledger, statement: str, by: str):
    """Record the owner's explicit acknowledgment. Date alone never enables anything."""
    now = control_ledger.now()
    if now < EARLIEST_ACK_MS:
        raise NotReleased("the official read is scheduled for 2026-12-30; acknowledgment refused before then")
    if statement.strip() != RELEASE_STATEMENT:
        raise NotReleased("acknowledgment statement does not match the required text exactly")
    if not by.strip():
        raise NotReleased("acknowledgment needs the owner's name")
    control_ledger.set_meta("release_ack", json.dumps({"statement": statement, "by": by, "ts": now}))
    control_ledger.journal("release_ack", {"by": by})


def require_release(control_ledger):
    """BTC shadow/live gate: explicit owner acknowledgment on file."""
    raw = control_ledger.get_meta("release_ack") if control_ledger is not None else None
    if not raw:
        raise NotReleased("BTC modes are sealed: no owner acknowledgment that the official read occurred")
    return json.loads(raw)
