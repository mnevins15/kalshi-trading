"""The 5 pm exclusion: S1, the owner's choice 4A of 22 December 2026. Standard library only.

WHAT IS PROTECTED. Research's separate daily 5 pm BTC study registered the block [2026-12-16T00:00Z, 2027-03-10T00:00Z).
On each New York close date from 2026-12-16 to 2027-03-09 inclusive, the protected event is the KXBTCD event that closes
at 17:00 America/New_York: 22:00 UTC on every one of those 84 dates (standard time throughout; daylight time begins on
14 March 2027, which a test checks against the time-zone database). The study observes 20:00 to 22:00 UTC. Each such
event is protected from its discovery on, an advance request included, and the end of the block gives no right to look
back: whether an instant is protected depends on the event, never on today's date.

WHAT THIS ENGINE NEVER DOES WITH A PROTECTED EVENT: ask for it (a listing request is built so that no protected close lies
within its bounds, and the client refuses one that does); keep or pass on a record of it that an answer carries anyway
(discarded before the text reaches anything else: the strategy process, the engine's own reading, a record, a report, a
log); subscribe to its strikes; use a quote of it, even in memory; store, log or compare it; ask for its candles later;
or replay it. Only the listing's minimal metadata (close time, event and market names) is read, to recognize it. A
record that cannot be recognized either way is discarded with it, and an answer that cannot be read is refused whole.

WHAT STRATEGY A LOSES. The rule reads the KXBTCD event closing at the next whole hour at or after its 15-minute market's
close. On an affected day that is the protected event for the markets closing at 21:15, 21:30, 21:45 and 22:00 UTC, and
those four markets are excluded whole, before any quote is used: never subscribed, never handed to the strategy process,
no decision, no paper or pilot order. Nothing is put in their place: no other hour, no zero quote, no stale state and no
reduced ladder. The rule normally reads such a market's ladder from 20:59 UTC; with the market excluded nothing reads it.
Unrelated permitted feeds (the three venues, the index, every other event and market) go on independently.

WHAT IS RECORDED: counts only, without study values or strike identifiers. The research collector's own seal is separate,
open-ended and unaffected, and nothing here changes research's evaluation.
"""
from __future__ import annotations

import json
import re
import threading
from datetime import date, datetime, timedelta, timezone

from . import guards

POLICY = "S1, option 4A (the owner's decision of 22 December 2026)"
LADDER_SERIES = "KXBTCD"
BLOCK_START_S = int(datetime(2026, 12, 16, tzinfo=timezone.utc).timestamp())
BLOCK_END_S = int(datetime(2027, 3, 10, tzinfo=timezone.utc).timestamp())
FIRST_DATE, LAST_DATE = date(2026, 12, 16), date(2027, 3, 9)       # New York close dates, inclusive
CLOSE_UTC_S = 22 * 3600                                            # 17:00 America/New_York in standard time
NEW_YORK_HOUR = 17                                                 # the hour an event's name gives (New York time)
STUDY_HOURS_UTC = (20, 22)                                         # what the study observes (stated; nothing is decided from it)
HOUR_S, QUARTER_S, DAY_S = 3600, 900, 86_400


def _dates():
    d = FIRST_DATE
    while d <= LAST_DATE:
        yield d
        d += timedelta(days=1)


CLOSES = frozenset(int(datetime(d.year, d.month, d.day, tzinfo=timezone.utc).timestamp()) + CLOSE_UTC_S for d in _dates())
_MONTHS = {m: i + 1 for i, m in enumerate("JAN FEB MAR APR MAY JUN JUL AUG SEP OCT NOV DEC".split())}
COUNTS = ("fifteen_minute_markets_excluded", "listing_requests_narrowed", "listing_records_discarded", "listing_answers_refused",
          "messages_discarded", "subscription_names_withheld", "candle_records_discarded", "names_and_close_times_that_disagree")
NEW_YORK_STANDARD_OFFSET_S = 5 * 3600                              # UTC - 5 h on every date of the block (EST throughout)


class Excluded(guards.IsolationError):
    """A refusal of the 5 pm policy. Its text never names a protected event or strike, and never carries a value."""


def protected_close(close_s) -> bool:
    """Whether an event closing at this instant (epoch seconds) is protected."""
    try:
        return int(close_s) in CLOSES
    except (TypeError, ValueError):
        return False


def protected_closes(lo_s: int, hi_s: int) -> list[int]:
    """Every protected close instant P with lo_s <= P <= hi_s."""
    return sorted(p for p in CLOSES if int(lo_s) <= p <= int(hi_s))


def ladder_hour(close_s: int) -> int:
    """The close of the hourly event the rule reads for a 15-minute market closing at `close_s`: the next whole hour at
    or after it (STRATEGY.md 4.4)."""
    return -(-int(close_s) // HOUR_S) * HOUR_S


def market_excluded(close_s) -> bool:
    """Whether Strategy A's 15-minute market closing at this instant reads a protected event, and so is excluded."""
    try:
        return protected_close(ladder_hour(int(close_s)))
    except (TypeError, ValueError):
        return False


def excluded_closes(lo_s: int, hi_s: int) -> list[int]:
    """The 15-minute closes in [lo_s, hi_s] that the policy excludes (for previews and reports)."""
    first = -(-int(lo_s) // QUARTER_S) * QUARTER_S
    return [c for c in range(first, int(hi_s) + 1, QUARTER_S) if market_excluded(c)]


def affected_dates(lo_s: int, hi_s: int) -> list[str]:
    """The New York close dates whose protected event closes in [lo_s, hi_s], or whose excluded markets do."""
    return sorted({datetime.fromtimestamp(p, timezone.utc).date().isoformat() for p in CLOSES if int(lo_s) <= p and p - HOUR_S + QUARTER_S <= int(hi_s)})


def epoch_s(v) -> int | None:
    """An ISO time of a listing ("2027-01-05T22:00:00Z") as epoch seconds; None when it is not one."""
    try:
        return int(datetime.fromisoformat(str(v).replace("Z", "+00:00")).timestamp())
    except (ValueError, TypeError, OverflowError):
        return None


def statement() -> dict:
    """What previews and reports show of the policy before any paper run."""
    return {"policy": POLICY,
            "registered_block_utc": ["2026-12-16T00:00:00Z", "2027-03-10T00:00:00Z"],
            "protected_event": f"{LADDER_SERIES} closing at 17:00 America/New_York (22:00 UTC) on each New York close date from "
                               f"{FIRST_DATE.isoformat()} to {LAST_DATE.isoformat()} inclusive",
            "never": "listed, subscribed, quoted (even in memory), stored, logged, compared, asked for later or replayed; from discovery on, "
                     "and not opened by the end of the block",
            "strategy_a_markets_excluded": "those closing at 21:15, 21:30, 21:45 and 22:00 UTC on each of those dates: no subscription, no "
                                           "decision, no paper or pilot order, and nothing in their place",
            "kept_running": "the three venues, the index, and every other event and market",
            "recorded": "counts only, without study values or strike identifiers",
            "research_collector_seal": "separate, open-ended and unaffected"}


def scope(lo_s: int, hi_s: int) -> dict:
    """The policy as it bears on a window: shown in a preview."""
    closes = excluded_closes(lo_s, hi_s)
    return dict(statement(), affected_dates_in_this_window=affected_dates(lo_s, hi_s), strategy_a_markets_excluded_in_this_window=len(closes))


class Policy:
    """The policy for one run: which series is the hourly ladder (KXBTCD; a rehearsal names its own made-up one), and
    counts of what was excluded. Two things are held IN MEMORY ONLY, never written anywhere, so that a later message
    can be recognized: the names of protected events learned from their close times, and the names of Strategy A's
    own excluded markets. The sources' threads and the pump's thread all call in: everything is under one lock."""

    def __init__(self, ladder_series: str = LADDER_SERIES):
        self.ladder_series = str(ladder_series)
        # An event's own name carries its New York date and hour: KXBTCD-27JAN0517 is 17:00 New York on 5 January 2027
        # (Kalshi's naming of its hourly events; the close time decides on its own, and the two are compared).
        self._named = re.compile(rf"(?<![A-Za-z0-9]){re.escape(self.ladder_series)}-(\d{{2}})([A-Z]{{3}})(\d{{2}})(\d{{2}})(?![0-9])", re.IGNORECASE)
        self._lock = threading.Lock()
        self.counts = {k: 0 for k in COUNTS}
        self._events: frozenset = frozenset()           # protected events learned from close times (memory only)
        self._excluded: dict = {}                       # Strategy A's excluded markets: name -> close (memory only)

    def _count(self, key: str, n: int = 1) -> None:
        with self._lock:
            self.counts[key] += n

    # ---- recognizing
    def _name_says(self, text) -> bool:
        for yy, mon, dd, hh in self._named.findall(str(text or "")):
            mon = mon.upper()
            if int(hh) != NEW_YORK_HOUR or mon not in _MONTHS:
                continue
            try:
                d = date(2000 + int(yy), _MONTHS[mon], int(dd))
            except ValueError:
                continue
            if FIRST_DATE <= d <= LAST_DATE:
                return True
        return False

    def names_protected(self, text) -> bool:
        """Whether a text names a protected event: by the date and hour in the event's name, or as an event this run
        has learned is protected from its close time."""
        text = str(text or "")
        return self._name_says(text) or any(re.search(re.escape(e) + r"(?![0-9A-Za-z])", text, re.IGNORECASE) for e in self._events)

    def ladder_record(self, m) -> bool | None:
        """For a listing record of the ladder's series: True when protected, False when not, None when it cannot be told
        (no readable close time). The close time decides; a name that says otherwise is counted and also excludes."""
        if not isinstance(m, dict):
            return None
        said = self._name_says(m.get("event_ticker")) or self._name_says(m.get("ticker"))        # the date and hour in the name
        named = said or self.names_protected(m.get("event_ticker")) or self.names_protected(m.get("ticker"))
        close_s = epoch_s(m.get("close_time"))
        if close_s is None:
            return True if named else None
        timed = protected_close(close_s)
        if timed != said:                                # the naming read from the name and the close time do not agree: counted
            self._count("names_and_close_times_that_disagree")
        if timed and m.get("event_ticker"):
            with self._lock:
                if str(m["event_ticker"]) not in self._events:
                    self._events = frozenset(sorted(self._events | {str(m["event_ticker"])})[-16:])
        return timed or named

    def market_named_excluded(self, ticker: str) -> bool:
        """Whether one of Strategy A's markets, by its name alone, may be an excluded one, under EITHER reading of the
        time in its name (New York or UTC): the pilot's check before anything is asked about a market."""
        m = re.match(r"^[A-Z0-9]+-(\d{2})([A-Z]{3})(\d{2})(\d{2})(\d{2})(?![0-9])", str(ticker or ""), re.IGNORECASE)
        if m is None or m.group(2).upper() not in _MONTHS:
            return False
        try:
            d = date(2000 + int(m.group(1)), _MONTHS[m.group(2).upper()], int(m.group(3)))
        except ValueError:
            return False
        wall = int(datetime(d.year, d.month, d.day, tzinfo=timezone.utc).timestamp()) + int(m.group(4)) * 3600 + int(m.group(5)) * 60
        return market_excluded(wall) or market_excluded(wall + NEW_YORK_STANDARD_OFFSET_S)

    # ---- requests
    def narrow(self, query: dict) -> list[dict]:
        """A listing request of the ladder's series as requests whose close-time bounds hold no protected instant: the
        range is cut at each such instant P into [.., P - 1] and [P + 1, ..], so that no reading of the bounds (inclusive
        or not) reaches P. Both bounds are required; without them no request is safe and none is made. A request that
        names a protected event is refused."""
        for k in ("event_ticker", "tickers"):
            if query.get(k) and self.names_protected(query[k]):
                raise Excluded("5 pm policy: the request names a protected event; nothing is asked")
        named = [x.strip().upper() for x in str(query.get("series_ticker") or "").split(",")]
        if self.ladder_series.upper() not in named:                  # also in a list of series, and whatever its case
            return [dict(query)]
        lo, hi = query.get("min_close_ts"), query.get("max_close_ts")
        if lo is None or hi is None:
            raise Excluded("5 pm policy: a listing of the hourly series must bound its close times; nothing is asked")
        lo, hi = int(lo), int(hi)
        cuts = protected_closes(lo, hi)
        if not cuts:
            return [dict(query)]
        self._count("listing_requests_narrowed")
        out, start = [], lo
        for p in cuts:
            if start <= p - 1:
                out.append(dict(query, min_close_ts=start, max_close_ts=p - 1))
            start = p + 1
        if start <= hi:
            out.append(dict(query, min_close_ts=start, max_close_ts=hi))
        return out

    # ---- answers
    def _mine(self, m: dict) -> bool:
        return any(str(m.get(k, "")).upper().startswith(self.ladder_series.upper() + "-") for k in ("ticker", "event_ticker"))

    def ladder_listing(self, raw: str) -> str | None:
        """A listing answer with every record of a protected event taken out. The text is returned untouched when
        nothing is taken out. None, the answer refused whole, when it is not a JSON object holding a list of markets,
        or when a record of the ladder's series cannot be told either way (no safe determination: nothing of it used)."""
        d = _object(raw)
        if d is None:
            self._count("listing_answers_refused")
            return None
        kept = []
        for m in d["markets"]:
            if not isinstance(m, dict):
                verdict = None
            elif self._mine(m):
                verdict = self.ladder_record(m)
            else:                                        # not of the ladder's series: kept unless it names a protected event
                verdict = self.names_protected(json.dumps(m))
            if verdict is None:
                self._count("listing_answers_refused")
                return None
            if not verdict:
                kept.append(m)
        return self._rebuilt(raw, d, kept)

    def series_listing(self, raw: str) -> str | None:
        """Strategy A's 15-minute listing without the markets the policy excludes (and without anything naming a
        protected event). Untouched when nothing is taken out. None, refused whole, when it cannot be read or a record's
        close time cannot be read."""
        d = _object(raw)
        if d is None:
            self._count("listing_answers_refused")
            return None
        kept, newly = [], {}
        for m in d["markets"]:
            close_s = epoch_s(m.get("close_time")) if isinstance(m, dict) else None
            if close_s is None:
                self._count("listing_answers_refused")
                return None
            if market_excluded(close_s):
                if m.get("ticker"):
                    newly[str(m["ticker"])] = close_s
            elif not self.names_protected(json.dumps(m)):
                kept.append(m)
        if newly:
            with self._lock:
                fresh = {t: c for t, c in newly.items() if t not in self._excluded}
                self.counts["fifteen_minute_markets_excluded"] += len(fresh)
                merged = {**self._excluded, **fresh}
                newest = max(merged.values())
                self._excluded = {t: c for t, c in merged.items() if c > newest - DAY_S}
        return self._rebuilt(raw, d, kept)

    def _rebuilt(self, raw: str, d: dict, kept: list) -> str:
        if len(kept) == len(d["markets"]):
            return raw
        self._count("listing_records_discarded", len(d["markets"]) - len(kept))
        return json.dumps(dict(d, markets=kept), separators=(",", ":"))

    def candles(self, raw: str) -> str | None:
        """An answer of the published-candle poller (`{"asked": .., "answer": {"markets": [..]}}`) without any market of
        a protected event; None when what was asked names one, or when the answer cannot be read."""
        try:
            d = json.loads(raw)
        except (ValueError, TypeError, RecursionError):
            self._count("listing_answers_refused")
            return None
        if not isinstance(d, dict) or self.names_protected(json.dumps(d.get("asked"))):
            self._count("listing_answers_refused")
            return None
        answer = d.get("answer")
        markets = answer.get("markets") if isinstance(answer, dict) else None
        if not isinstance(markets, list):
            if self.names_protected(raw):
                self._count("listing_answers_refused")
                return None
            return raw
        kept = [m for m in markets if not self.names_protected(json.dumps(m))]
        if len(kept) == len(markets):
            return raw
        self._count("candle_records_discarded", len(markets) - len(kept))
        return json.dumps(dict(d, answer=dict(answer, markets=kept)), separators=(",", ":"))

    def message(self, raw: str) -> str | None:
        """A stream message, or None when it names a protected event or one of Strategy A's excluded markets: it is
        then discarded before anything reads it. A discarded message that carried a sequence number leaves a gap
        behind it, and the gap is treated as every other gap is (that connection's books are distrusted)."""
        text = str(raw)
        excluded = self._excluded
        if self.names_protected(text) or any(f'"{t}"' in text for t in excluded):
            self._count("messages_discarded")
            return None
        return raw

    def names(self, tickers) -> list[str]:
        """Market names that may be subscribed: protected events and excluded markets withheld (and counted)."""
        out, excluded = [], self._excluded
        for t in tickers:
            if self.names_protected(t) or str(t) in excluded:
                self._count("subscription_names_withheld")
                continue
            out.append(str(t))
        return out

    def report(self) -> dict:
        with self._lock:
            return {"policy": POLICY, "counts": dict(self.counts)}


def _object(raw) -> dict | None:
    try:
        d = json.loads(raw)
    except (ValueError, TypeError, RecursionError):
        return None
    if not isinstance(d, dict) or not isinstance(d.get("markets", []), list):
        return None
    d.setdefault("markets", [])
    return d


DEFAULT = Policy()


def refuse_request(query: dict, *, policy: Policy = DEFAULT) -> None:
    """The last check before a listing request leaves this machine (`kalshi_client.markets_text`): a request naming a
    protected event, or a listing of the hourly series whose close-time bounds are missing or hold a protected
    instant, is refused."""
    if policy.narrow(query) != [dict(query)]:
        raise Excluded("5 pm policy: the listing's close-time bounds hold a protected instant; nothing is asked")


def refuse_tickers(tickers, *, policy: Policy = DEFAULT) -> None:
    """The last check before a request naming markets leaves this machine (a candle request, a subscription, a market
    read)."""
    if any(policy.names_protected(t) for t in tickers):
        raise Excluded("5 pm policy: a protected event's market is named; nothing is asked or subscribed")
