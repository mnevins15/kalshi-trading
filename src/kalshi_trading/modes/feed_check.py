"""`kt feed-check`: a BOUNDED, READ-ONLY look at the BTC feeds through the actual adapters (Prompt 22).

It is the observe phase's own machinery run for at most `MAX_SECONDS`: `series.live_run` attaches Kalshi's stream and
listings, the hourly ladder (the 5 pm exclusion applied before any request), the three venues and Coinbase's candle
history exactly as a shadow run attaches them, and the frozen strategy prices every second as it does there. Deribit
is attached only once its adapter is enabled (`series.options_enabled`), as in a shadow run; in this build it is not,
and the report says so. What it sees is counted by an observer of the pump's own items (`pump.Pump.observers`), which
reads and changes nothing.

What it is not, by construction (tests/test_feed_check.py):
* no order: an observe-phase run (`SeriesRun.CAN_SEND_ORDERS` is False) given the read-only client
  (`shadow.ReadOnlyApi`) of the data key; the command never loads the execution key's settings;
* no approval: no authorization, phrase, preview hash or run is written to any ledger; its window exists in this
  process's memory alone;
* no qualification: its run lives in a temporary folder that is removed when it ends. Nothing is written where the
  paper phase's or the pilot's gates read (`<state>/shadow/`, `<state>/spot-minutes.db`, the shadow, pilot and control
  ledgers). The spot record is COPIED into that folder for the strategy to read; minutes it fetches go into the copy;
* no identifier: counts, durations and the code's own reasons, with every market or strike name replaced by
  `<market>`; no price, strike, connection id, key or account.

Its gates, each refused before the strategy process starts or anything is opened (`FeedCheckBlocked`):
* not offline (KT_OFFLINE unset), and production reads enabled in the configuration (the command's own check);
* the release acknowledged on the control ledger (`guards.require_release`): a date alone never opens it;
* the approved model and verified parity, which any BTC series run needs (`SeriesRun` checks them again);
* the owner's statement of the basis on which this use of the sources' data is permitted (`permission`): shown in
  the report, never stored, never judged by the engine;
* the owner's data grants on record for diagnostic use (`guards.grant_data`): only the sources granted for it are
  attached, none other is opened or asked, and the report names the ones left out (`series.data_rights_for`);
  a grant withdrawn, or one that expires, while it runs ends it within a second (`SeriesRun.tick`), with a report;
* THE OPTIONS ROUTE (Prompt 24), DEFAULT OFF: with `[options_diagnostic] enabled = true` and the server's region
  declared there, the options venue is attached for this check alone, and only while the owner's grant of its data
  for diagnostic use, naming a region that covers the server's and an expiry, holds (`series.options_route_check`,
  asked before anything is built and at every connection and request). The adapter's own lock (`deribit.ENABLED`,
  the host's block) is not touched: observe, paper and pilot runs still refuse the options input, and nothing moves
  this check on to observing or trading;
* no shadow run holding the feeds: it takes the shadow run's own lock (`<state>/shadow.lock`) for its whole life, so
  neither starts under the other and no second set of venue subscriptions is opened beside a running shadow run;
* 10 to 900 seconds.
It reads neither STOP file nor Stage B's switch and changes neither: it works with both STOPs set and Stage B off."""
from __future__ import annotations

import fcntl
import json
import os
import re
import secrets
import shutil
import signal
import sqlite3
import tempfile
import threading
from dataclasses import dataclass
from datetime import datetime

from .. import fivepm, guards
from ..ledger import Ledger
from ..strategy_a import live, pump, sources, store
from . import series, shadow

MIN_SECONDS, MAX_SECONDS, DEFAULT_SECONDS = 10, 900, 120
GRACE_S = 30                    # the first seconds of a run, in which every source is still connecting, are not counted against it
HISTORY_PROBE_S = 3600          # the candle history it may ask for: the last hour at most, never before the release
LAG_KEEP = 20_000               # receipt-lag values kept per stamp (bounded; the frozen reference samples every 97th)
REASONS_KEPT = 20
FOLDER = "feed-check"
WHAT = ("FEED CHECK: read-only and bounded. It sends no order, creates no approval, writes nothing a gate reads, qualifies "
        "no market and names no market, strike, price, key or account.")
OPTIONS_OFF = ("not opened: the Deribit adapter is disabled (deribit.ENABLED is False and its host blocked), so the paper "
               "phase and the pilot stay blocked on the options input; nothing stands in for it")
# Every input of the rule, as this check names it: the run's sources, the index inside Kalshi's stream, and the options
# venue's stream and history. Kraken futures is no input (the rule's flow is the three spot venues': e014/features.py
# SPOT, c_F_30), and is never attached.
CHECKED = ("kalshi", "kalshi_index", "kalshi_rest", "kalshi_hourly", "kalshi_hourly_rest", "kalshi_hourly_candles", "coinbase",
           "coinbase_candles", "kraken", "bitstamp", "deribit", "deribit_history")
STATES = ("disabled", "ungranted", "untested", "denied", "transient fault", "incomplete or stale", "usable for diagnosis only")
POLLED = ("kalshi_rest", "kalshi_hourly_rest", "kalshi_hourly_candles", "coinbase_candles", "deribit_history")
DENIED_STATUS = (401, 403, 451)
_LOCAL = re.compile(r"^(?:DataNotGranted|NotReleased|SourceBlocked|IsolationError|AdapterDisabled|OfflineError|ShadowBlocked|PermitError)\b")
_HTTP = re.compile(r"\bHTTP(?:/\d(?:\.\d)?)? (\d{3})\b")
_TICKER = re.compile(r"\b[A-Z][A-Z0-9]*-[A-Z0-9][A-Z0-9.\-]*")
_DIGITS = re.compile(r"\d+")

# The fields the frozen reference reads from each message (replay/table.py: KalshiPass._delta, _snapshot, _trade,
# _index; VenuePass._coinbase, _kraken, _bitstamp); a message without one is counted, by type and field.
REQUIRED = {
    ("kalshi", "orderbook_delta"): ("market_ticker", "side", "price_dollars", "delta_fp"),
    ("kalshi", "orderbook_snapshot"): ("market_ticker",),
    ("kalshi", "trade"): ("market_ticker", "count_fp", "yes_price_dollars"),
    ("kalshi", "cfbenchmarks_value"): ("data",),
    ("coinbase", "match"): ("price", "size", "side", "time"),
    ("coinbase", "l2update"): ("changes",),
    ("coinbase", "snapshot"): ("bids", "asks"),
    ("kraken", "trade"): ("price", "qty", "side"),
    ("bitstamp", "trade"): ("price", "amount", "type"),
    ("bitstamp", "order_book"): ("bids", "asks", "microtimestamp"),
    ("deribit", "trade"): ("timestamp", "iv", "index_price", "amount", "instrument_name", "direction", "trade_id", "trade_seq"),
}


class FeedCheckBlocked(Exception):
    """Refused before anything was opened."""


@dataclass(frozen=True)
class CheckWindow:
    """What the feed check may READ, and until when: the observe phase's sources, in this process only. It is no
    permit of any ledger and no permit to send anything."""
    run_id: str
    start_ts: int
    end_ts: int
    series: str = shadow.SERIES
    phase: str = "observe"
    five_pm_policy: str | None = fivepm.POLICY

    def require_live(self, now_ms: int, ticker: str | None = None) -> None:
        if not self.start_ts <= now_ms < self.end_ts:
            raise shadow.ShadowBlocked("the feed check's window is over")
        if ticker is not None:
            guards.assert_ticker_allowed(ticker)


def redact(text) -> str:
    """A reason as the code gives it, with every market or strike name replaced. A region code of the options route's
    grant (an ISO 3166 code such as US-OH: two letters, then at most three) is no market's name, and is kept."""
    return _TICKER.sub(lambda m: m.group(0) if guards.REGION_CODE.fullmatch(m.group(0)) else "<market>", str(text))[:300]


def _shape(text) -> str:
    """A reason with its numbers taken out, so that like reasons are counted together."""
    return _DIGITS.sub("N", redact(text))


def _iso_ms(v):
    if not isinstance(v, str) or not v:
        return None
    try:
        return datetime.fromisoformat(v.replace("Z", "+00:00")).timestamp() * 1000
    except ValueError:
        return None


def _num(v):
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else None


def why_kind(payload) -> str:
    """What a source's failed, refused or given-up event says, in a few words of this engine's own (no host, address,
    market or text of the venue): refused here (and by which guard), denied by the venue (its HTTP status), rate
    limited, another HTTP status, or a fault of the connection."""
    text = str(payload or "")
    m = _LOCAL.match(text)
    if m:
        return f"refused by this engine ({m.group(0)})"
    if text.startswith("rate limited") or "(HTTP 429)" in text or re.search(r"\b429\b", text):
        return "rate limited"
    h = _HTTP.search(text)
    if h:
        code = int(h.group(1))
        return f"denied by the venue (HTTP {code})" if code in DENIED_STATUS else f"HTTP {code}"
    if "attempts in a row" in text or "failed requests in a row" in text:
        return "gave up after repeated failures"
    if text.startswith("the source's thread failed"):
        return "a fault of this engine"
    word = (_TICKER.sub("", text).split(":")[0].split() or ["connection fault"])[0][:40]
    return f"no answer ({word})"


# ------------------------------------------------------------------------------------------------ what it counts
class Tally:
    """Counts by source from the pump's items (`observe`, a `pump.Pump` observer) and the run's seconds (`on_second`):
    messages, data messages, connection events, silences, the senders' own stamps against the receipt wall clock, the
    fields the frozen reference needs, and the taker sides and size types the venues gave. It never changes anything."""

    def __init__(self, limits: dict, start_s: int):
        self.limits, self.start_s = dict(limits), start_s
        self.expected: list[str] = []                    # the run's sources (the pump's), and the index ticks within Kalshi's stream
        self.by: dict[str, dict] = {}
        self.lags: dict[str, list] = {}
        self.lag_not_kept: dict[str, int] = {}
        self.seconds = self.unhealthy = 0
        self.first_unhealthy = None
        self.reasons: dict[str, int] = {}

    def _s(self, name: str) -> dict:
        s = self.by.get(name)
        if s is None:
            s = self.by[name] = {"messages": 0, "data_messages": 0, "not_json": 0, "events": {}, "first_ms": None, "last_ms": None, "first_after_ms": None,
                                 "longest_silence_ms": 0, "ms_beyond_the_silence_limit": 0, "missing_fields": {},
                                 "taker_sides": {}, "size_types": {}, "why": {}}
        return s

    def _lag(self, key: str, wall_ns, sent_ms) -> None:
        if sent_ms is None or wall_ns is None:
            return
        keep = self.lags.setdefault(key, [])
        if len(keep) < LAG_KEEP:
            keep.append(wall_ns / 1e6 - float(sent_ms))
        else:
            self.lag_not_kept[key] = self.lag_not_kept.get(key, 0) + 1

    def _missing(self, s: dict, key: tuple, row) -> None:
        if not isinstance(row, dict):
            s["missing_fields"][f"{key[1]}: not an object"] = s["missing_fields"].get(f"{key[1]}: not an object", 0) + 1
            return
        for f in REQUIRED.get(key, ()):
            alt = f + "_str" if key[0] == "bitstamp" and f in ("price", "amount") else None
            if row.get(f) is None and (alt is None or row.get(alt) is None):
                k = f"{key[1]}.{f}"
                s["missing_fields"][k] = s["missing_fields"].get(k, 0) + 1

    @staticmethod
    def _count(d: dict, key) -> None:
        d[str(key)] = d.get(str(key), 0) + 1

    def observe(self, name: str, kind: str, payload, stamp_ns: int, wall_ns) -> None:
        s = self._s(name)
        if kind != "raw":
            self._count(s["events"], kind)
            if kind in ("failed", "refused", "gave_up"):
                self._count(s["why"], f"{kind.replace('_', ' ')}: {why_kind(payload)}")
            return
        ms = stamp_ns // 1_000_000
        self._arrived(name, s, ms)
        try:
            d = json.loads(payload)
        except (TypeError, ValueError):
            s["not_json"] += 1
            return
        if isinstance(payload, str) and name != "deribit" and sources.is_data(name, payload):
            s["data_messages"] += 1                              # the options stream's data is counted by its trades (`_deribit`)
        if not isinstance(d, dict):
            return
        if name in ("kalshi", "kalshi_hourly"):
            self._kalshi(name, s, d, wall_ns, ms)
        elif name == "coinbase":
            self._coinbase(s, d, wall_ns)
        elif name == "kraken":
            self._kraken(s, d, wall_ns)
        elif name == "bitstamp":
            self._bitstamp(s, d, wall_ns)
        elif name == "deribit":
            self._deribit(s, d, wall_ns)

    def _arrived(self, name: str, s: dict, ms: int) -> None:
        if s["last_ms"] is not None:
            self._silence(name, s, ms - s["last_ms"])
        else:
            s["first_ms"], s["first_after_ms"] = ms, ms - self.start_s * 1000
        s["last_ms"] = ms
        s["messages"] += 1

    def _silence(self, name: str, s: dict, gap_ms: int) -> None:
        s["longest_silence_ms"] = max(s["longest_silence_ms"], gap_ms)
        limit = self.limits.get(name)
        if limit is not None and gap_ms > limit:
            s["ms_beyond_the_silence_limit"] += gap_ms - limit

    def _kalshi(self, name: str, s: dict, d: dict, wall_ns, ms: int) -> None:
        kind, m = d.get("type"), d.get("msg")
        self._lag(name, wall_ns, _num(d.get("sending_ts_ms")))
        if kind in ("orderbook_delta", "orderbook_snapshot") or (name == "kalshi" and kind in ("trade", "cfbenchmarks_value")):
            self._missing(s, ("kalshi", kind), m)
        if kind == "trade" and isinstance(m, dict):
            self._count(s["taker_sides"], m.get("taker_outcome_side") or m.get("taker_side"))
            self._count(s["size_types"], type(m.get("count_fp")).__name__)
        if kind == "cfbenchmarks_value" and isinstance(m, dict):
            inner = m.get("data")
            try:
                tick = json.loads(inner) if isinstance(inner, str) else inner
            except ValueError:
                tick = None
            if not isinstance(tick, dict) or tick.get("value") is None or tick.get("time") is None:
                self._count(s["missing_fields"], "cfbenchmarks_value.data.value or time")
            else:
                self._lag("kalshi_index", wall_ns, _num(tick.get("time")))
                if name == "kalshi":                             # the index ticks as a stream of their own, as the hub judges them
                    self._arrived("kalshi_index", self._s("kalshi_index"), ms)

    def _coinbase(self, s: dict, d: dict, wall_ns) -> None:
        kind = d.get("type")
        if kind in ("match", "l2update", "snapshot"):
            self._missing(s, ("coinbase", kind), d)
        if kind == "match":
            self._lag("coinbase", wall_ns, _iso_ms(d.get("time")))
            self._count(s["taker_sides"], {"sell": "buy (side: sell)", "buy": "sell (side: buy)"}.get(d.get("side"), d.get("side")))
            self._count(s["size_types"], type(d.get("size")).__name__)

    def _kraken(self, s: dict, d: dict, wall_ns) -> None:
        channel, rows = d.get("channel"), d.get("data")
        if channel == "trade" and d.get("type") != "snapshot" and isinstance(rows, list):
            for tr in rows:
                self._missing(s, ("kraken", "trade"), tr)
                if isinstance(tr, dict):
                    self._count(s["taker_sides"], tr.get("side"))
                    self._count(s["size_types"], type(tr.get("qty")).__name__)
        elif channel == "book" and isinstance(rows, list) and rows and isinstance(rows[0], dict):
            self._lag("kraken", wall_ns, _iso_ms(rows[0].get("timestamp")))

    def _bitstamp(self, s: dict, d: dict, wall_ns) -> None:
        event, channel, data = d.get("event"), str(d.get("channel", "")), d.get("data")
        if event == "data" and channel.startswith("order_book_"):
            self._missing(s, ("bitstamp", "order_book"), data)
            micro = data.get("microtimestamp") if isinstance(data, dict) else None
            try:
                self._lag("bitstamp", wall_ns, int(micro) / 1000 if micro else None)
            except (TypeError, ValueError):
                self._count(s["missing_fields"], "order_book.microtimestamp: not a number")
        elif event == "trade":
            self._missing(s, ("bitstamp", "trade"), data)
            if isinstance(data, dict):
                self._count(s["taker_sides"], {0: "buy (type: 0)", 1: "sell (type: 1)"}.get(data.get("type"), data.get("type")))
                self._count(s["size_types"], type(data.get("amount_str", data.get("amount"))).__name__)

    def _deribit(self, s: dict, d: dict, wall_ns) -> None:
        p = d.get("params")
        rows = p.get("data") if isinstance(p, dict) and d.get("method") == "subscription" else None
        if isinstance(rows, list):                       # a notice of trades; an answer, a heartbeat or a test request is no data
            s["data_messages"] += 1
            for tr in rows:
                self._missing(s, ("deribit", "trade"), tr)
                if isinstance(tr, dict):
                    self._lag("deribit", wall_ns, _num(tr.get("timestamp")))
                    self._count(s["taker_sides"], tr.get("direction"))

    def on_second(self, second: int, health) -> None:
        if second < self.start_s + GRACE_S:
            return
        self.seconds += 1
        if health is not None and not health.ok:
            self.unhealthy += 1
            if self.first_unhealthy is None:
                self.first_unhealthy = {"second_of_the_run": second - self.start_s, "reason": redact(health.reason)}
            key = _shape(health.reason)
            if key in self.reasons or len(self.reasons) < REASONS_KEPT:
                self.reasons[key] = self.reasons.get(key, 0) + 1

    def finish(self, end_ms: int) -> None:
        """The silence from each source's last message (or from the start, if it sent none) to the end."""
        for name in set(self.expected) | set(self.by):
            s = self._s(name)
            self._silence(name, s, end_ms - (s["last_ms"] if s["last_ms"] is not None else self.start_s * 1000))

    def lag_summary(self) -> dict:
        out = {}
        for key, v in sorted(self.lags.items()):
            v = sorted(v)
            pick = lambda q, v=v: round(v[min(len(v) - 1, int(q * len(v)))], 1)  # noqa: E731
            out[key] = dict(values=len(v), not_kept=self.lag_not_kept.get(key, 0), min_ms=round(v[0], 1), p50_ms=pick(0.5), p90_ms=pick(0.9),
                            p99_ms=pick(0.99), max_ms=round(v[-1], 1))
        return out


# ------------------------------------------------------------------------------------------------ the gates
def refusal(*, state_dir: str, artifacts_dir: str, seconds: int, permission: str) -> str | None:
    """Why the feed check may not run now; None when it may. Files and the environment only: no request."""
    if not isinstance(seconds, int) or not MIN_SECONDS <= seconds <= MAX_SECONDS:
        return f"--seconds must be a whole number from {MIN_SECONDS} to {MAX_SECONDS}"
    if len(" ".join(str(permission or "").split())) < 12:
        return ("state the basis on which this use of the sources' market data is permitted (--permission \"...\"): it is shown "
                "in the report, never stored, and the engine does not judge it")
    if os.environ.get("KT_OFFLINE") == "1":
        return "offline (KT_OFFLINE=1): every source would be refused; nothing was opened"
    control_path = os.path.join(state_dir, "control.db")
    if not os.path.exists(control_path):
        return "release: no control ledger, so no acknowledgment that the official read occurred (kt ack-release); nothing was opened"
    control = Ledger(control_path, readonly=True)
    try:
        guards.require_release(control)
        series.data_rights_for(control, phase="observe", data_use="diagnostic", pilot=False, options=series.options_enabled())
    except guards.NotReleased as e:
        return f"release: {e}"
    except guards.DataNotGranted as e:
        return f"data rights: {e}"
    finally:
        control.close()
    from ..strategy import approved_pin
    pin = approved_pin(artifacts_dir)
    if pin is None:
        return "model: Strategy A artifact not imported and approved"
    if shadow.PHASES["observe"] not in shadow.approval_scope(artifacts_dir):      # what an observe-phase shadow run needs
        return f"model: the owner's approval does not cover {shadow.PHASES['observe'].replace('-', ' ')}"
    why = shadow.parity_blocker(artifacts_dir, pin)
    if why is not None:
        return why
    return None


# ------------------------------------------------------------------------------------------------ the run
def run(*, state_dir: str, artifacts_dir: str, connect_api, seconds: int = DEFAULT_SECONDS, permission: str, repo_root: str | None = None,
        clock=None, halt: threading.Event | None = None, signals: bool = True, options_route: dict | None = None, **fakes) -> dict:
    """Run the feed check and return its report. Every refusal is raised (`FeedCheckBlocked`) before anything is
    started or opened. `options_route` is the `[options_diagnostic]` settings when they switch the options route on
    (None, the default, leaves the venue unopened). `**fakes` goes on to `series.live_run` so that a test can stand
    fake transports in."""
    why = refusal(state_dir=state_dir, artifacts_dir=artifacts_dir, seconds=seconds, permission=permission)
    if why is not None:
        raise FeedCheckBlocked(why)
    lock = open(os.path.join(state_dir, "shadow.lock"), "a+")
    tmp = None
    try:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise FeedCheckBlocked("a shadow run holds the feeds (its lock is held): the feed check would open a second set of "
                                   "subscriptions beside it; nothing was opened") from None
        control_path = os.path.join(state_dir, "control.db")
        control = Ledger(control_path, readonly=True)
        try:
            ack = guards.require_release(control)                # again, under the lock
            _uses, attach = series.data_rights_for(control, phase="observe", data_use="diagnostic", pilot=False, options=series.options_enabled())
            left_out = [n for n in series.RUN_SOURCES if n not in attach]  # without a grant for diagnostic use: never attached, never counted
            why_left = {n: [redact(g) for g in guards.missing_grants(control, guards.SOURCE_SUBJECTS[n], ("diagnostic",))] for n in left_out}
        finally:
            control.close()
        tmp = tempfile.mkdtemp(prefix="feed-check-", dir=state_dir)
        record = os.path.join(state_dir, "spot-minutes.db")
        copy = os.path.join(tmp, "spot-minutes.db")
        if os.path.exists(record):                               # read-only at the source; the copy is the run's to write
            with sqlite3.connect(f"file:{record}?mode=ro", uri=True) as src, sqlite3.connect(copy) as dst:
                src.backup(dst)
        clock = clock or pump.SteadyClock()
        now = clock()
        window = CheckWindow(f"feed-check-{secrets.token_hex(4)}", now, now + (seconds + 30) * 1000)
        start_s = now // 1000
        tally = Tally(live.PILOT_SILENCE_MS, start_s)
        halt = halt or threading.Event()
        held = {"a": None, "ended": "its time was up", "last_s": start_s}
        before = _coverage(copy, start_s)

        def on_ready(a):
            held["a"] = a
            on = [n for n in sorted(a.pump.routes) if n not in left_out]
            tally.expected = on + (["kalshi_index"] if "kalshi" in on else [])
            a.pump.observers.append(tally.observe)

            def each(second: int) -> None:
                held["last_s"] = second
                tally.on_second(second, a.run.last_health)
                if second >= start_s + seconds:
                    halt.set()
            a.run.after.append(each)
            extra = fakes.get("on_ready_extra")
            if extra is not None:
                extra(a)

        old = {}

        def on_signal(*_):
            held["ended"] = "stopped by a signal"
            halt.set()
        if signals:
            for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
                try:
                    old[sig] = signal.signal(sig, on_signal)
                except ValueError:                               # not the main thread (tests)
                    pass
        earliest = max(-(-int(ack["ts"]) // 1000), start_s - HISTORY_PROBE_S)
        api = connect_api()
        live_kw = {k: v for k, v in fakes.items() if k != "on_ready_extra"}
        try:
            status = series.live_run(permit=window, control_path=control_path, shadow_ledger=None, artifacts_dir=artifacts_dir, state_dir=tmp,
                                     api=shadow.ReadOnlyApi(api), fees=None, halt=halt, repo_root=repo_root, on_ready=on_ready, folder=FOLDER,
                                     earliest_minute_s=earliest, clock=clock, data_use="diagnostic", options_route=options_route, **live_kw)
        except shadow.ShadowBlocked as e:
            if held["a"] is None or "feed check's window is over" not in str(e):
                raise                                            # refused before anything ran, or a fault: the whole answer
            held["ended"] = "its window ended before the pump reached its last second"
            with open(os.path.join(tmp, FOLDER, "status.json")) as fh:
                status = json.load(fh)                           # what the run wrote as it stopped
        except guards.DataNotGranted as e:
            if held["a"] is None:
                raise                                            # refused before anything ran: the whole answer
            held["ended"] = f"a data grant was withdrawn or expired while it ran, and it stopped at once ({redact(e)})"
            held["lost"] = grants_lost(control_path, attach, options_route)
            with open(os.path.join(tmp, FOLDER, "status.json")) as fh:
                status = json.load(fh)
        finally:
            for sig, h in old.items():
                signal.signal(sig, h)
        tally.finish(clock())
        markets = series.read_markets(os.path.join(tmp, FOLDER, f"{window.run_id}.markets.jsonl"))
        return report(status, tally, markets, before=before, after=_coverage(copy, clock() // 1000), seconds=seconds,
                      ran_s=held["last_s"] - start_s, ended=held["ended"], permission=permission,
                      left_out=left_out, why_left=why_left, options_route=options_route, lost=held.get("lost"),
                      paper_blockers=paper_phase_blockers(state_dir, artifacts_dir, clock() // 1000))
    finally:
        if tmp is not None:
            shutil.rmtree(tmp, ignore_errors=True)
        lock.close()


def _coverage(path: str, now_s: int) -> dict | None:
    if not os.path.exists(path):
        return None
    st = store.MinuteStore(path, readonly=True)
    try:
        c = st.coverage(now_s)
    finally:
        st.close()
    return {k: c[k] for k in ("minutes", "whole_days_on_hand", "whole_days_the_clock_reads", "seven_day_window_whole",
                              "minutes_in_the_last_seven_days", "of", "runs_still_missing", "minutes_still_missing", "absent_at_the_venue") if k in c}


def paper_phase_blockers(state_dir: str, artifacts_dir: str, now_s: int) -> list[str]:
    """What keeps a qualified shadow run (the paper phase) blocked now: the paper phase's own gate, on the shadow runs'
    own records (`pilot_live.observed_inputs`, files only). This check's observations are not among them."""
    from . import pilot_live
    control = Ledger(os.path.join(state_dir, "control.db"), readonly=True)
    try:
        return [redact(b) for b in shadow.readiness(control, artifacts_dir, pilot_live.observed_inputs(state_dir, now_s), phase="paper")["blockers"]]
    finally:
        control.close()


# ------------------------------------------------------------------------------------------------ each input's state
def grants_lost(control_path: str, attached, options_route) -> dict:
    """Each attached source whose grant for diagnostic use stopped holding while the check ran, read afresh, with why
    (the options venue's with its region, when its route was on)."""
    control = Ledger(control_path, readonly=True)
    try:
        out = {n: [redact(g) for g in guards.missing_grants(control, guards.SOURCE_SUBJECTS[n], ("diagnostic",))]
               for n in attached if n in guards.SOURCE_SUBJECTS and n != "deribit"}
        if options_route is not None:
            try:
                guards.require_route(control, "deribit", "diagnostic", str(options_route.get("server_region") or ""))
            except guards.DataNotGranted as e:
                out["deribit"] = [redact(e)]
        return {n: w for n, w in out.items() if w}
    finally:
        control.close()


def _numbering_breaks(status: dict, name: str) -> int:
    r = (status.get("subscriptions") or {}).get(name) or {}
    return int(r.get("numbering_breaks_on_this_connection") or 0) + len(r.get("recoveries") or [])


def source_states(by_source: dict, status: dict, *, left_out=(), why_left=None, options_route=None, lost=None) -> dict:
    """Each input (`CHECKED`) in one of `STATES`, with what was REACHED kept apart from what was RECEIVED:

      disabled                    not attachable in this build or configuration (the options venue while its route is
                                  off and its adapter locked), or stopped by another of this engine's own guards
      ungranted                   no grant for diagnostic use holds (none, withdrawn, expired, or naming no region that
                                  covers the server's): never opened or asked; or one lost while it ran
      untested                    attached, and the check gave no evidence either way (a poll with nothing due, or a
                                  stream that never came up in the time)
      denied                      the venue refused it: HTTP 401, 403 or 451, at the handshake or on a request, or a
                                  refused subscription
      transient fault             it failed to connect or answer, was rate limited or gave up; with data or without
      incomplete or stale         data came, with a required field missing, a silence beyond its limit, a break in
                                  Kalshi's numbering, or an open fault of the options record (or its start-up load not
                                  complete); or a stream came up and sent nothing
      usable for diagnosis only   data came whole and on time for the whole check. It qualifies nothing, and a later
                                  run judges its own inputs afresh

    A successful connection or answer is reachability only: it says nothing of a right to use the data or of its
    quality, which are reported apart."""
    why_left, lost, out = dict(why_left or {}), dict(lost or {}), {}
    route = status.get("options_route")
    opt = status.get("options_input") if isinstance(status.get("options_input"), dict) else None
    for name in CHECKED:
        parent = "kalshi" if name == "kalshi_index" else name
        if name in ("deribit", "deribit_history") and opt is None:
            if route is None:
                state, why = "disabled", OPTIONS_OFF if options_route is None else "the options route is on, and nothing of it was attached"
            elif route.get("refused", "").startswith("the options route is off"):
                state, why = "disabled", redact(route["refused"])
            else:
                state, why = "ungranted", redact(route.get("refused") or "no grant for diagnostic use holds")
            out[name] = dict(state=state, reachability="not attempted", data_quality="none", why=[why])
            continue
        if parent in left_out:
            out[name] = dict(state="ungranted", reachability="not attempted", data_quality="none",
                             why=list(why_left.get(parent) or ["no grant for diagnostic use holds"]))
            continue
        s = by_source.get(parent if name == "kalshi_index" else name) or {}
        events = dict(s.get("events") or {})
        why = dict(s.get("why") or {})                   # "<event>: <kind>" -> count, from the pump's failed, refused and given-up events
        if name == "kalshi_index":
            s = by_source.get(name) or {}
            data = int(s.get("messages") or 0)
        elif name == "deribit_history" and opt is not None:
            data = int(opt.get("history reads") or 0)    # the adapter keeps its reads' failures itself: the poller never sees them
            for kind, n in (opt.get("failed_reads") or {}).items():
                key = f"failed: {why_kind(kind)}"
                why[key] = why.get(key, 0) + int(n)
        else:
            data = int(s.get("data_messages") or 0)
        if name == "deribit" and opt is not None and opt.get("refused"):
            why["refused: denied by the venue (its subscription was refused)"] = 1
        denied = sorted(k for k in why if "denied by the venue" in k)
        grants_lost = sorted(k for k in why if "(DataNotGranted)" in k)
        guarded = sorted(k for k in why if "refused by this engine" in k and k not in grants_lost)
        faults = sorted(k for k in why if k not in denied and k not in grants_lost and k not in guarded)
        problems = []
        if s.get("missing_fields"):
            problems.append("fields the rule reads were missing: " + ", ".join(f"{k} x{v}" for k, v in sorted(s["missing_fields"].items())))
        if int(s.get("ms_beyond_the_silence_limit") or 0) > 0:
            problems.append(f"silent beyond its limit ({s.get('silence_limit_ms')} ms) for {s['ms_beyond_the_silence_limit']} ms in all")
        if name in ("kalshi", "kalshi_hourly") and _numbering_breaks(status, name):
            problems.append(f"Kalshi's numbering broke {_numbering_breaks(status, name)} time(s)")
        if name in ("deribit", "deribit_history") and opt is not None:
            if opt.get("open_faults"):
                problems.append(f"the options record has {len(opt['open_faults'])} open fault(s)")
            if not opt.get("bootstrapped"):
                problems.append("the options record's start-up load did not complete")
        answered = any(_HTTP.search(k) or "rate limited" in k for k in why)   # the venue answered, if only to refuse
        reached = (data > 0 or answered or int(s.get("messages") or 0) > 0) if name in POLLED else bool(events.get("connected"))
        if denied:
            reachability = "reached, and denied by the venue"
        elif reached:
            reachability = "reached" + (f", with {sum(why[k] for k in faults)} failure(s)" if faults else "")
        else:
            reachability = "never reached" if faults else "not reached in the time"
        gone = lost.get("deribit" if name == "deribit_history" else parent)
        if gone:                                         # its grant stopped holding while the check ran: the check stopped
            grants_lost = grants_lost + [f"its grant stopped holding while the check ran: {g}" for g in gone]
        if denied:
            state = "denied"
        elif grants_lost:
            state = "ungranted"
        elif guarded:
            state = "disabled"
        elif data == 0 and faults:
            state = "transient fault"
        elif data == 0:
            state = "untested" if name in POLLED or not reached else "incomplete or stale"
            if state == "incomplete or stale":
                problems.append("it came up and sent nothing")
        elif problems:
            state = "incomplete or stale"
        elif faults:
            state = "transient fault"
        else:
            state = "usable for diagnosis only"
        quality = "none" if data == 0 else ("incomplete or stale" if problems else "whole and on time for the check")
        out[name] = dict(state=state, reachability=reachability, data_quality=quality, data_messages=data,
                         why=[redact(x) for x in (denied + grants_lost + guarded + faults + problems)][:8])
    return out


# ------------------------------------------------------------------------------------------------ the report
def _counts_only(d) -> dict:
    return {redact(k): v for k, v in (d or {}).items() if isinstance(v, (int, float)) and not isinstance(v, bool)}


def _options_summary(d) -> dict:
    """The options input's own report (`deribit.OptionFeed.report`), as the feed check shows it: its counts, whether
    its start-up load completed and its input was ever shown ready, how many of its record's faults stay open (their
    text is left out), the stream's receipt minus the venue's stamp, and the warm-up's request budget."""
    d = d or {}
    out = _counts_only(d)
    w = d.get("warm_up") or {}
    out.update(bootstrapped=d.get("bootstrapped") is True, shown_ready=d.get("ready_ms") is not None, open_faults=len(d.get("open_faults") or []),
               receipt_minus_stamp_ms={k: v for k, v in (d.get("receipt_minus_stamp_ms") or {}).items() if v is None or isinstance(v, (int, float))},
               warm_up=dict({redact(k): v for k, v in w.items() if isinstance(v, (int, float)) and not isinstance(v, bool)},
                            spent=None if w.get("spent") is None else redact(w["spent"])))
    return out


def report(status: dict, tally: Tally, markets: list, *, before, after, seconds: int, ran_s: int, ended: str, permission: str,
           paper_blockers: list[str], left_out=(), why_left=None, options_route=None, lost=None) -> dict:
    """Counts only (see the module's text). `first_feed_fault`: a source that ended, else one that sent nothing in the
    whole run, else the first unhealthy second after the grace period. `first_blocking_reason` is that, or else the
    first blocker of the paper phase's own gate (`paper_blockers`)."""
    p = status.get("pump") or {}
    by_source = {}
    for name, s in sorted(tally.by.items()):
        by_source[name] = dict(messages=s["messages"], data_messages=s["data_messages"], not_json=s["not_json"], events=dict(s["events"]),
                             first_message_after_ms=s["first_after_ms"],
                             longest_silence_ms=s["longest_silence_ms"], ms_beyond_the_silence_limit=s["ms_beyond_the_silence_limit"],
                             silence_limit_ms=tally.limits.get(name), missing_fields=dict(s["missing_fields"]),
                             taker_sides={redact(k): v for k, v in s["taker_sides"].items()}, size_types=dict(s["size_types"]),
                             reconnections=(p.get("reconnections") or {}).get(name, 0), ended=redact((p.get("ended") or {}).get(name))
                             if (p.get("ended") or {}).get(name) else None, why=dict(s["why"]))
    subs = {}
    for name, r in (status.get("subscriptions") or {}).items():
        snaps = r.get("book_snapshots") or {}
        subs[name] = dict(commands_sent=r.get("commands_sent"), numbering_breaks=r.get("numbering_breaks_on_this_connection"),
                          recoveries=len(r.get("recoveries") or []), isolated_refusals=len(r.get("isolated_refusals") or []),
                          faults=len(r.get("faults") or []), markets_with_a_book_snapshot=snaps.get("markets_with_one"),
                          carried_to_the_end_without_one=snaps.get("carried_to_the_end_without_one"),
                          without_one_now=len(snaps.get("without_one_now") or []), ms_from_asking_to_the_first=snaps.get("ms_from_asking_to_the_first"))
    lad = status.get("hourly_ladder")
    ladder = None if lad is None else dict(listings=lad.get("listings"), strikes_listed=lad.get("strikes_listed"),
                                           numbering_breaks=lad.get("numbering_breaks"),
                                           connections_that_ended_with_books_held=lad.get("connections_that_ended_with_books_held"),
                                           errors_from_the_exchange=len(lad.get("errors") or []),
                                           minute_ends=_counts_only((lad.get("coverage") or {})),
                                           why_a_read_was_not_whole=_counts_only((lad.get("coverage") or {}).get("why_not_whole")))
    seen = dict(markets_reported=len(markets), seconds_in_a_market=0, seconds_the_feed_was_unhealthy=0, why_unhealthy={})
    for m in markets:
        inp = m.get("inputs") or {}
        seen["seconds_in_a_market"] += int(inp.get("seconds") or 0)
        seen["seconds_the_feed_was_unhealthy"] += int(inp.get("seconds_the_feed_was_unhealthy") or 0)
        for k, v in (inp.get("why_unhealthy") or {}).items():
            key = _shape(k)
            seen["why_unhealthy"][key] = seen["why_unhealthy"].get(key, 0) + int(v or 0)
    feed_fault = None                                            # the clearest first: a source that ended, then one that never spoke,
    for name, s in by_source.items():                            # then the first unhealthy second after the grace period
        if s["ended"]:
            feed_fault = f"{name}: {s['ended']}"
            break
    if feed_fault is None:
        for name in tally.expected:
            if name not in tally.by or tally.by[name]["messages"] == 0:
                feed_fault = f"{name}: nothing received in the whole run"
                break
    if feed_fault is None and tally.first_unhealthy is not None:
        feed_fault = f"second {tally.first_unhealthy['second_of_the_run']}: {tally.first_unhealthy['reason']}"
    options = status.get("options_input")
    blocking = feed_fault or (paper_blockers[0] if paper_blockers else None)
    states = source_states(by_source, status, left_out=left_out, why_left=why_left, options_route=options_route, lost=lost)
    return dict(what_this_is=WHAT, seconds_asked=seconds, seconds_run=ran_s, ended=ended, can_send_orders=False, qualifies_nothing=True,
                data_permission_stated_by_the_owner=" ".join(str(permission).split()),
                data_permission_note="the owner's statement; not stored, not verified and not judged by this engine",
                sources_left_out_without_a_grant=list(left_out),
                sources_left_out_note=("never attached, opened or asked; a run's health needs every source, so with any left out its "
                                       "seconds count as unhealthy, and this check qualifies nothing either way") if left_out else None,
                five_pm_policy=fivepm.POLICY, five_pm_exclusion=status.get("five_pm_exclusion"),
                sources=by_source, receipt_lag_ms=tally.lag_summary(),
                receipt_lag_note=("the receipt wall clock minus the sender's own stamp, from the fields the frozen reference reads for its "
                                  "lag (Kalshi sending_ts_ms and the index tick's time, Coinbase match time, Kraken book timestamp, "
                                  "Bitstamp book microtimestamp, Deribit trade timestamp); it includes any offset of this machine's clock"),
                pump=dict(messages=p.get("messages"), seconds=p.get("seconds"), late_seconds=p.get("late_seconds"), late_handoffs=p.get("late_handoffs"),
                          worst_handoff_ms=p.get("worst_handoff_ms"), numbering_breaks=p.get("numbering_breaks"),
                          messages_lost_to_a_full_inbox=dict(p.get("messages_lost_to_a_full_inbox") or {}),
                          reconnections_asked=p.get("reconnections_asked"), clock_stepped_ms=p.get("clock_stepped_ms")),
                subscriptions=subs, hourly_ladder=ladder,
                spot_history=dict(before=before, after=after, candle_history=_counts_only(status.get("candle_history")),
                                  from_the_stream=_counts_only(status.get("spot_minutes_from_the_stream")),
                                  note="the record was COPIED for this check; the copy, with whatever was fetched into it, is removed"),
                options_input=(OPTIONS_OFF if options_route is None else states["deribit"]["why"][0]) if options is None else _options_summary(options),
                options_route=("off (the default): the options venue is not opened" if options_route is None else
                               dict(server_region=str(options_route.get("server_region") or ""), **(status.get("options_route") or {}),
                                    note="diagnostic only: the adapter's lock is untouched, and observe, paper and pilot runs still "
                                         "refuse the options input")),
                source_states=states,
                source_states_note=("reachability is whether the source was reached; data_quality is what came; neither is a right "
                                    "to use the data, and no state here qualifies anything"),
                health=dict(seconds_counted=tally.seconds, grace_s=GRACE_S, seconds_unhealthy=tally.unhealthy, first_unhealthy=tally.first_unhealthy,
                            reasons=dict(tally.reasons)),
                markets=seen, first_feed_fault=feed_fault, paper_phase_blockers=list(paper_blockers), first_blocking_reason=blocking)
