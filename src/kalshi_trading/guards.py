"""Research-isolation guards.

* The frozen test window (2026-12-08 .. 2026-12-28, read on 2026-12-30) is
  protected permanently: no data stamped inside it, and no market whose ticker
  encodes a date inside it, may enter this repo -- before or after release.
* BTC shadow/live modes need an explicit owner acknowledgment that the
  official read occurred. The calendar is necessary but never sufficient:
  the acknowledgment is refused before the read's scheduled start
  (2026-12-30 00:40 UTC), and it must state when the read completed and what
  the owner checked to confirm it was completed, eligible and archived. Every
  gate reads the stored acknowledgment again and refuses one that does not
  meet these rules (one recorded by an earlier build included).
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
# The read's scheduled start (2026-12-30 00:40 UTC, 19:40 on 29 December in New York). An acknowledgment is refused
# before it, and so is a stated completion before it: the calendar is the lower bound, never the permission.
READ_SCHEDULED_MS = int(datetime(2026, 12, 30, 0, 40, tzinfo=timezone.utc).timestamp() * 1000)
EARLIEST_ACK_MS = READ_SCHEDULED_MS

RELEASE_FORM = 2                    # the acknowledgment's form; one of another form (an earlier build's) opens nothing
RELEASE_STATEMENT = ("I confirm the official December 30 2026 read of the frozen test is complete, was an eligible read "
                     "and its result is archived, and the protected window is closed")
RELEASE_EVIDENCE_MIN = 12           # characters: what the owner checked, where and when (as `resolve-unknown --evidence`)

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


def parse_utc_ms(text: str) -> int:
    """An ISO 8601 time with an explicit offset (`2026-12-30T00:52:00Z`, `...+00:00`, `...-05:00`) as UTC milliseconds.
    A time without an offset is refused: UTC and New York must never be guessed."""
    t = str(text or "").strip()
    try:
        d = datetime.fromisoformat(t[:-1] + "+00:00" if t.endswith(("Z", "z")) else t)
    except ValueError:
        raise NotReleased(f"{t!r} is not a time of the form 2026-12-30T00:52:00Z") from None
    if d.tzinfo is None or d.utcoffset() is None:
        raise NotReleased(f"{t!r} has no offset: write the time in UTC with a Z, as in 2026-12-30T00:52:00Z")
    return int(d.timestamp() * 1000)


def release_problem(raw) -> str | None:
    """Why a stored acknowledgment opens nothing, or None when it meets every rule: this build's form and statement,
    made at or after the read's scheduled start, a stated completion between that start and the acknowledgment, the
    owner's evidence and their name."""
    if not raw:
        return "no owner acknowledgment that the official read occurred (kt ack-release)"
    try:
        rec = json.loads(raw)
        if not isinstance(rec, dict):
            raise ValueError
    except (TypeError, ValueError):
        return "the acknowledgment on record cannot be read; a new one is needed (kt ack-release)"
    if rec.get("form") != RELEASE_FORM or rec.get("statement") != RELEASE_STATEMENT:
        return ("the acknowledgment on record is of an earlier form (it does not state that the read completed, was "
                "eligible and is archived); a new one is needed (kt ack-release)")
    ts, done = rec.get("ts"), rec.get("read_completed_ms")
    if not isinstance(ts, int) or isinstance(ts, bool) or not isinstance(done, int) or isinstance(done, bool):
        return "the acknowledgment on record has no time or no completion time; a new one is needed (kt ack-release)"
    if ts < READ_SCHEDULED_MS:
        return ("the acknowledgment on record was made before the read's scheduled start (2026-12-30 00:40 UTC); "
                "a new one is needed (kt ack-release)")
    if not READ_SCHEDULED_MS <= done <= ts:
        return ("the acknowledgment on record states a completion before the read's scheduled start or after the "
                "acknowledgment itself; a new one is needed (kt ack-release)")
    if len(" ".join(str(rec.get("evidence") or "").split())) < RELEASE_EVIDENCE_MIN or not str(rec.get("by") or "").strip():
        return "the acknowledgment on record has no evidence or no name; a new one is needed (kt ack-release)"
    return None


def ack_release(control_ledger, statement: str, by: str, *, read_completed_ms: int | None = None, evidence: str = ""):
    """Record the owner's explicit acknowledgment. Date alone never enables anything: it is refused before the read's
    scheduled start, and it needs the owner's statement that the read is complete, was eligible and is archived, the
    time the read completed (between that start and now), the owner's evidence (what they checked, where and when)
    and their name. Nothing is recorded when anything is refused."""
    now = control_ledger.now()
    if now < READ_SCHEDULED_MS:
        raise NotReleased("the official read is scheduled for 2026-12-30 00:40 UTC; acknowledgment refused before then")
    if str(statement or "").strip() != RELEASE_STATEMENT:
        raise NotReleased("acknowledgment statement does not match the required text exactly (it confirms that the read "
                          "is complete, was eligible and is archived)")
    if not str(by or "").strip():
        raise NotReleased("acknowledgment needs the owner's name")
    if read_completed_ms is None:
        raise NotReleased("state when the read completed, in UTC (--read-completed-at 2026-12-30T00:52:00Z)")
    done = int(read_completed_ms)
    if done < READ_SCHEDULED_MS:
        raise NotReleased("the stated completion is before the read's scheduled start (2026-12-30 00:40 UTC); refused")
    if done > now:
        raise NotReleased("the stated completion is later than now: a read that has not completed cannot be acknowledged "
                          "(a postponed read is acknowledged after it completes)")
    ev = " ".join(str(evidence or "").split())
    if len(ev) < RELEASE_EVIDENCE_MIN:
        raise NotReleased("state what you checked to confirm the read completed, was eligible and is archived, where and "
                          "when (--evidence \"...\")")
    rec = {"form": RELEASE_FORM, "statement": RELEASE_STATEMENT, "by": by.strip(), "ts": now, "read_completed_ms": done,
           "evidence": ev}
    assert release_problem(json.dumps(rec)) is None
    control_ledger.set_meta("release_ack", json.dumps(rec))
    control_ledger.journal("release_ack", {"by": by.strip(), "form": RELEASE_FORM, "read_completed_ms": done})


def release_state(control_ledger) -> dict:
    """What `status` shows: whether the acknowledgment on record opens the BTC gates, and if not, why."""
    raw = control_ledger.get_meta("release_ack") if control_ledger is not None else None
    why = release_problem(raw)
    return dict(acknowledged=why is None, on_record=bool(raw), problem=why)


def require_release(control_ledger):
    """BTC shadow/live gate: an acknowledgment on file that meets every rule of `release_problem`, read afresh at every
    call (every connection, request, start-up, restart, diagnostic and backfill passes here)."""
    raw = control_ledger.get_meta("release_ack") if control_ledger is not None else None
    if not raw:
        raise NotReleased("BTC modes are sealed: no owner acknowledgment that the official read occurred")
    why = release_problem(raw)
    if why is not None:
        raise NotReleased("BTC modes are sealed: " + why)
    return json.loads(raw)


# ---- data rights, per source and use (Prompt 23) -------------------------------------------------------------
# A public endpoint, a successful connection or an answer of HTTP 200 is never evidence of a right to use the data.
# The owner records a grant per source and per use, with the basis they checked (an agreement, a written answer and its
# date). No grant is recorded by this engine, none is implied by any other, and there is no wildcard: each use is named.
# Every connection and every request of a BTC run checks the grants of its source for its use, read afresh from the
# control ledger's file (`grants_hold`), and a running run checks them every second (`SeriesRun.tick`), so a withdrawal
# blocks the source's next connection or request and ends the run. Stage A and Stage B (the unrelated KXFED checks)
# are not BTC data uses and are not gated here.
DATA_USES = ("diagnostic", "observe", "paper", "pilot", "history")
DATA_SUBJECTS = {
    "kalshi": "Kalshi market data: listings, order books and published candles of KXBTC15M and KXBTCD",
    "brti": "the CF Benchmarks Bitcoin Real Time Index as published on Kalshi's cfbenchmarks_value channel",
    "coinbase": "Coinbase Exchange BTC-USD trades and order book, live",
    "coinbase_candles": "Coinbase Exchange BTC-USD one-minute candles",
    "kraken": "Kraken BTC/USD trades and order book, live",
    "bitstamp": "Bitstamp BTC/USD trades and order book, live",
    "deribit": "Deribit BTC option trades",
}
# What each source of a run reads, as subjects. Kalshi's stream carries the index channel beside the books, so opening
# it needs both grants; the hourly ladder's connection carries books only.
SOURCE_SUBJECTS = {"kalshi": ("kalshi", "brti"), "kalshi_rest": ("kalshi",), "kalshi_hourly": ("kalshi",), "kalshi_hourly_rest": ("kalshi",),
                   "kalshi_hourly_candles": ("kalshi",), "coinbase": ("coinbase",), "coinbase_candles": ("coinbase_candles",),
                   "kraken": ("kraken",), "bitstamp": ("bitstamp",), "deribit": ("deribit",)}
GRANT_FORM = 1
GRANT_BASIS_MIN = 12


class DataNotGranted(IsolationError):
    """A source's data has no grant on record for this use: nothing was opened or asked."""


def _grant_key(subject: str) -> str:
    return f"data_grant:{subject}"


def grant_problem(raw, use: str) -> str | None:
    """Why a stored grant does not cover `use`, or None when it does."""
    if not raw:
        return "no grant on record"
    try:
        rec = json.loads(raw)
        if not isinstance(rec, dict):
            raise ValueError
    except (TypeError, ValueError):
        return "the grant on record cannot be read"
    if rec.get("form") != GRANT_FORM:
        return "the grant on record is of another form"
    if rec.get("withdrawn"):
        return "the grant was withdrawn"
    uses = rec.get("uses")
    if not isinstance(uses, list) or use not in uses:
        return f"the grant on record does not cover {use} use"
    if len(" ".join(str(rec.get("basis") or "").split())) < GRANT_BASIS_MIN or not str(rec.get("by") or "").strip():
        return "the grant on record has no basis or no name"
    return None


def grant_data(control_ledger, subject: str, uses, *, basis: str, by: str) -> dict:
    """Record the owner's grant for one source and the uses they name, with the basis they checked. Replaces any earlier
    grant of that source. A source whose host is blocked in this build cannot be granted: a grant never lifts a block."""
    if subject not in DATA_SUBJECTS:
        raise DataNotGranted(f"unknown source {subject!r}: one of {', '.join(DATA_SUBJECTS)}")
    uses = [uses] if isinstance(uses, str) else list(uses or ())
    if not uses or any(u not in DATA_USES for u in uses):
        raise DataNotGranted(f"name each use, one or more of {', '.join(DATA_USES)} (there is no wildcard)")
    from .strategy_a import sources
    host = sources.SOURCES[subject]["host"] if subject in sources.SOURCES else None
    if host in sources.BLOCKED_HOSTS:
        raise DataNotGranted(f"{subject}: its host is blocked in this build ({sources.BLOCKED_HOSTS[host][:80]}...); a grant "
                             "cannot lift it, and a permitted route needs a reviewed change")
    said = " ".join(str(basis or "").split())
    if len(said) < GRANT_BASIS_MIN:
        raise DataNotGranted("state the basis you checked: which agreement or written answer, its date and what it covers (--basis \"...\")")
    if not str(by or "").strip():
        raise DataNotGranted("a grant needs the owner's name")
    rec = dict(form=GRANT_FORM, subject=subject, uses=sorted(set(uses), key=DATA_USES.index), basis=said, by=by.strip(), ts=control_ledger.now())
    control_ledger.set_meta(_grant_key(subject), json.dumps(rec))
    control_ledger.journal("data_grant", {"subject": subject, "uses": rec["uses"], "by": rec["by"]})
    return rec


def withdraw_data(control_ledger, subject: str, *, by: str, why: str) -> None:
    """Withdraw a source's grant: its next connection or request is refused, and a running run ends within a second."""
    if subject not in DATA_SUBJECTS:
        raise DataNotGranted(f"unknown source {subject!r}: one of {', '.join(DATA_SUBJECTS)}")
    if not str(by or "").strip() or len(" ".join(str(why or "").split())) < GRANT_BASIS_MIN:
        raise DataNotGranted("a withdrawal needs the owner's name and the reason (--why \"...\")")
    rec = dict(form=GRANT_FORM, subject=subject, withdrawn=True, by=by.strip(), why=" ".join(why.split()), ts=control_ledger.now())
    control_ledger.set_meta(_grant_key(subject), json.dumps(rec))
    control_ledger.journal("data_withdraw", {"subject": subject, "by": rec["by"]})


def missing_grants(control_ledger, subjects, uses) -> list[str]:
    """`subject: why` for every subject and use not covered now; empty when every one is."""
    out = []
    for s in dict.fromkeys(subjects):
        raw = control_ledger.get_meta(_grant_key(s)) if control_ledger is not None else None
        for u in ([uses] if isinstance(uses, str) else uses):
            why = grant_problem(raw, u)
            if why is not None:
                out.append(f"{s} for {u} use: {why}")
    return out


def require_grants(control_ledger, subjects, uses) -> None:
    gaps = missing_grants(control_ledger, subjects, uses)
    if gaps:
        raise DataNotGranted("no data right on record (kt data-grant): " + "; ".join(gaps) + "; nothing was opened or asked")


def grants_hold(control_path: str, subjects, uses) -> None:
    """The owner's release (`require_release`), THEN `require_grants`, read afresh from the control ledger's FILE: what a
    connection or request asks first, in any thread. The release is asked first so that a sealed window is refused as
    such (NotReleased), whatever the grants say."""
    from .ledger import Ledger, LedgerError
    try:
        control = Ledger(control_path, readonly=True)
    except LedgerError as e:
        raise NotReleased(f"BTC modes are sealed: no control ledger to read an acknowledgment from ({e})") from e
    try:
        require_release(control)
        require_grants(control, subjects, uses)
    finally:
        control.close()


def grants_state(control_ledger) -> dict:
    """What `status` shows: each source's uses on record (or why none), without the basis text."""
    out = {}
    for s in DATA_SUBJECTS:
        raw = control_ledger.get_meta(_grant_key(s)) if control_ledger is not None else None
        try:
            rec = json.loads(raw) if raw else None
        except ValueError:
            rec = None
        if not raw:
            out[s] = "none"
        elif not isinstance(rec, dict) or rec.get("form") != GRANT_FORM:
            out[s] = "unreadable"
        elif rec.get("withdrawn"):
            out[s] = "withdrawn"
        else:
            out[s] = [u for u in rec.get("uses", []) if grant_problem(raw, u) is None] or "none"
    return out
