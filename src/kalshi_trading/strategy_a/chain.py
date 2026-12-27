"""Strategy A, second by second, from messages as they are received.

RUNS ONLY IN THE ISOLATED STRATEGY ENVIRONMENT (.venv-strategy, `python -I -B`), never in the engine process.
The engine talks to it through `worker.py`.

What this file is: an integration wrapper around the frozen research code of the private handoff. The frozen code
is used as shipped and never edited. Every number the rule compares is produced by a frozen function, except the
replacements listed below, each of which exists because the frozen function it stands in for reads whole day files
through a date lock (the research loaders admit only the nine development days). The replacements are checked
against the handoff's own scenario fixture by `parity.py`, column by column and second by second.

REPLACEMENTS (docs/MAPPING.md repeats this list with the parity result of each)

  R0  the passes' run loops (`replay.table.KalshiPass.run`, `VenuePass.run`): restated so that messages can be fed
      one at a time and a second priced when the clock passes it. The handlers, `advance` and `_state` are frozen.
  R1  `e018.clock.load_minutes`: its lines without the seal check, on candles held in memory, with an empty row for
      every minute that has not closed (or was not received) up to the current minute.
  R2  `e018.options.load_trades`: its lines without the day guard, on trades held in memory.
  R3  `e018.options.surface` / `build`: the loop body for ONE grid time, computed when that grid time is first
      needed, from the trades received by then. `Book`, `listed`, `fit`, `implied_u` are frozen.
  R4  `e018.struct.index_seconds`: the index as received, one value a second, from the rows of this process.
  R5  `e014.features.day_frame` and the lines of `research.panel` / `features.world_new` / `market_new` it uses for
      the columns the rule reads: q, eligible, strike, need_bp, money_bp, to_close, set_n, the three venues' 30-second
      flow ratios and their mean, and the plain value S0 (`panel.fair_value` itself is frozen).
  R6  the candle files of the hourly ladder are written from candles held in memory (received by the second);
      `e021.ladder.frame_keys` and `features` then run frozen. `features` reads ONE minute of an event's file: the
      minute that ended last. Research kept whole files; here a candle leaves memory and the file CANDLE_KEEP_S after
      the minute that could last read it, and an event's file goes when it holds nothing. No value read differs.
  R7  no universe filter: research dropped markets after the fact with a daily check. Here every market is priced
      and the facts the check looked at are reported with each row for the engine to gate on.
  R8  a hole in a stream longer than the frozen LONG_GAP_NS (one hour): the frozen pass writes no rows across it.
      A process driven by the clock has already produced those rows, so when the stream resumes they are withdrawn
      (the rows of the Kalshi pass, the index seconds and the venue's rows), by the frozen rule on the frozen pass's
      own clock: `FrozenClock` keeps, beside each live pass, the second the BATCH pass would be pricing after every
      message, and the hole is measured from that second exactly as `advance` measures it. Every row AFTER the hole
      is then what the frozen pass gives (fixture: `holes.py`, run by `parity.py`). What cannot be the same, because
      research dropped it in hindsight: (a) rows this process produced inside a Kalshi hole (from the second the
      batch pass was still pricing when the stream stopped) exist here and not in research; (b) for up to 5 s after
      a venue's last message before such a hole, this process still counts that venue as fresh, where research has
      no row for it. Both are reported by the fixture, second by second. A market first seen inside a hole is
      reported as not seen from its open.
  R9  the day boundary. Research ran one pass for each day and carried the passes' state to the next with the frozen
      `KalshiPass.save` / `resume` (`VenuePass` likewise): markets, their books and the settlement averages older
      than two days are left behind there, and the delay samples begin again. A process that runs through midnight
      applies those same lines to the state in memory at the first second of each UTC day (`_new_day`), so that what
      it holds stays what research held. No row depends on what is left behind. `holes.day_check` runs the frozen
      two-day carry beside the chain across a midnight and compares every row and the state left. At the same moment
      this file drops its own notes about markets no longer held and spot minutes older than MINUTES_KEEP_DAYS (the
      variance clock reads 7 days of minutes, and each of those days' profiles the 56 days before it: 63 days).

TIMING THE RESEARCH DID NOT MEASURE (stated, not hidden): research had no receipt time for spot candles, option
trades or ladder candles and took each as known at its own stamp (a candle at its minute's end, an option trade 60 s
after its stamp). Here each is used only once received; `received_s` defaults to that registered convention for
replay of fixtures.
"""
from __future__ import annotations

import math
from pathlib import Path

import numpy as np
import pandas as pd

WRAPPER_VERSION = "strategy-a-wrapper-3"
SECOND = 1_000_000_000
SPOT = (("coinbase", "cb"), ("kraken", "kr"), ("bitstamp", "bs"))
FLOW_ROWS = 30                      # e014.features.NEW_WINDOWS: the 30-second window the rule reads
VAR_ROWS = 300                      # research.panel: idx_var_300, for the control value S0 only
INDEX_KEEP_S = 3700                 # e018.struct.level_features looks back 3600 s
VENUE_KEEP_S = 120
OPTION_KEEP_MS = 25 * 3_600_000     # the widest fit window is 24 h
CANDLE_KEEP_S = 300                 # R6: e021.ladder.features reads the minute that ended last, and no earlier one
MINUTES_KEEP_DAYS = 70              # R9: the variance clock reaches back 63 days; a week is kept beyond that
HISTORY_DAYS = 63                   # the whole UTC days before today the variance clock reads (the engine's `store.CLOCK_DAYS`), and one minute more
DAY_S = 86_400
NAN = float("nan")


class CausalityError(RuntimeError):
    """A message stamped at or before a second that has already been decided."""


class FrozenClock:
    """The second the frozen BATCH pass would be pricing after each message (its `T`), kept beside a live pass whose
    own clock the ticks have moved on. The arithmetic of `replay.table.KalshiPass.run` / `advance` / `_moment` and of
    `VenuePass.run` / `advance`, and nothing else: `offsets` are the pass's moments within a second (the six of
    Kalshi's rows; a venue's single one, at the second itself). `holes.py` checks it against the frozen passes."""

    def __init__(self, offsets, long_gap: int):
        self.offsets, self.long_gap = tuple(offsets), int(long_gap)
        self.T = self.due = None

    def seen(self, t: int) -> int | None:
        """A message stamped `t` (ns). Returns the second (ns) from which the batch pass wrote no rows, when this
        message made it begin again after a hole longer than LONG_GAP_NS; otherwise None."""
        dropped = None
        if self.due is None or t > self.due:
            if self.T is None or t - self.T > self.long_gap:                  # frozen `advance`: the start, or a hole
                dropped, self.T = self.T, -(-t // SECOND) * SECOND
                self.due = self.T
            if self.due < t:                                                  # frozen `while self.due < t`: on to the first moment at or after t
                second = t // SECOND * SECOND
                at = next((second + o for o in self.offsets if second + o >= t), None)
                self.T, self.due = (second, at) if at is not None else (second + SECOND, second + SECOND + self.offsets[0])
        return dropped


class _Latest:
    """Stands where a pass keeps its rows: holds them by second instead of gathering a day."""

    def __init__(self):
        self.rows, self.n = {}, 0

    def add(self, row):
        self.rows[row["t_ns"]] = row
        self.n += 1


class _Drop:
    n = 0

    def add(self, row):
        self.n += 1


def _f(x):
    x = float(x)
    return x if math.isfinite(x) else None


def _f32(x) -> float:
    """The frame stores its features in single precision; the rule reads them widened again."""
    return float(np.float32(x))


def _num(v) -> np.float64:
    return np.float64(NAN if v is None else v)


class LiveChain:
    def __init__(self, ctx, *, label: str = "live"):
        self.ctx = ctx
        tb = ctx.tb
        self.fresh_ms = ctx.features.panel.FRESH_MS
        self.last_sec = ctx.features.LAST_SEC
        self.long_gap = tb.LONG_GAP_NS
        self.kalshi = tb.KalshiPass(label)
        self.kalshi.rows, self.kalshi.tape = _Drop(), _Drop()
        self.clocks = {"kalshi": FrozenClock(tb.OFFSETS_NS, tb.LONG_GAP_NS), **{name: FrozenClock((0,), tb.LONG_GAP_NS) for name, _ in SPOT}}
        self.venues = {}
        for name, _ in SPOT:
            p = tb.VenuePass(name, label)
            p.rows = _Latest()
            self.venues[name] = p
        self.vrows: dict[str, dict[int, tuple | None]] = {name: {} for name, _ in SPOT}
        self.world: dict[int, tuple | None] = {}
        self.world_start: int | None = None
        self.idx_sec: dict[int, float] = {}
        self.last_tick: int | None = None
        self.first_row_sec: dict[str, int] = {}
        self.first_row_at: dict[str, int] = {}
        self.kalshi_holes: list[tuple[int, int]] = []    # [first second withdrawn, first second after the stream resumed)
        self.venue_holes: dict[str, list[tuple[int, int]]] = {name: [] for name, _ in SPOT}
        # slow inputs
        self.minutes: dict[int, tuple] = {}             # minute start (s) -> (low, high, open, close, received_s)
        self._minutes_version = 0
        self._clock_key, self._clock = None, None
        self._history = (0, 0, None)                                # evidence only: (minutes needed, held, first missing), `_history_held`
        self.option_rows: list[tuple] = []              # (received_s, the ten columns of e018.options.COLS)
        self._option_first: dict[int, tuple] = {}       # expiry -> its first usable screen trade (kept when others age out)
        self._iv_key, self._iv = None, None
        self.ladder_listing: list[dict] = []
        self._events: dict[int, dict] = {}
        self.candles: dict[str, dict[tuple, tuple]] = {}   # event -> {(ticker, end): (received_s, row)}
        self._candle_version: dict[str, int] = {}          # event -> how often its held candles changed
        self._candle_written: dict[str, tuple] = {}        # event -> (version, rows received by then) of the file as written
        self._candle_minute: int | None = None
        self._candle_dir = ctx.scratch(f"ladder_{id(self)}")
        self._day: int | None = None
        self.counts = {"late_candle_updates_ignored": 0, "kalshi_rows_withdrawn_after_a_long_hole": 0, "venue_rows_withdrawn_after_a_long_hole": 0,
                       "long_holes": 0, "ticks": 0, "candles_dropped_after_their_minute": 0, "candles_too_old_to_be_read": 0, "day_boundaries": 0}

    # ------------------------------------------------------------------ messages (R0)
    def _check(self, t: int) -> None:
        if self.last_tick is not None and t <= self.last_tick * SECOND:
            raise CausalityError(f"a message stamped {t} arrived after second {self.last_tick} was decided")

    def _hole(self, name: str, t: int, stores: list, counter: str) -> int | None:
        """R8. The frozen pass begins again at the next second when a message arrives more than LONG_GAP_NS after the
        second it was still pricing, and writes no row in between. Here the clock has kept the live pass moving, so
        its own test can no longer fire: `FrozenClock` applies the same test to the second the batch pass would have
        been pricing, and what this process produced from that second on is withdrawn. Returns the first withdrawn
        second, or None when the message did not follow such a hole."""
        dropped = self.clocks[name].seen(t)
        if dropped is None:
            return None
        begin = dropped // SECOND
        self.counts["long_holes"] += 1
        for d, gone in stores:
            for s in [s for s in d if s >= begin]:
                d[s] = gone
                self.counts[counter] += 1
        return begin

    def _kalshi_hole(self, t: int) -> None:
        begin = self._hole("kalshi", t, [(self.world, None), (self.idx_sec, NAN)], "kalshi_rows_withdrawn_after_a_long_hole")
        if begin is None:
            return
        self.kalshi_holes.append((begin, -(-t // SECOND)))
        for ticker in [k for k, at in self.first_row_at.items() if at >= begin]:      # first seen inside the hole: research never saw its open
            del self.first_row_at[ticker], self.first_row_sec[ticker]

    def on_kalshi(self, t: int, wall: int, conn: int, raw: str, *, rest: bool = False, run: int = 1) -> None:
        self._check(t)
        p = self.kalshi
        self._kalshi_hole(t)
        if p.due is None or t > p.due:
            if p.t_first is None:
                p.t_first = t
            p.advance(t)
        if rest:
            p.on_rest(t, raw)
        else:
            p.on_ws(t, wall, conn, run, raw)
        p.t_last = t

    def on_venue(self, name: str, t: int, wall: int, conn: int, raw: str, *, run: int = 1) -> None:
        self._check(t)
        p = self.venues[name]
        begin = self._hole(name, t, [(self.vrows[name], None)], "venue_rows_withdrawn_after_a_long_hole")
        if begin is not None:
            self.venue_holes[name].append((begin, -(-t // SECOND)))
        if p.T is None or t > p.T:
            if p.t_first is None:
                p.t_first = t
            p.advance(t)
        here = (run, conn)
        if here != p.conn:
            if p.conn is not None:
                p.c_reconnect += 1
                p.ready = False
                p.perp_seq = None
            p.conn = here
        p.c_msgs += 1
        try:
            getattr(p, "_" + name)(t, wall, self.ctx.tb._loads(raw))
        except (KeyError, ValueError, TypeError, IndexError):
            p.c_problem += 1
        p.t_last = t

    # ------------------------------------------------------------------ slow inputs
    def add_minutes(self, rows, received_s: int | None = None) -> None:
        """Closed one-minute spot candles [t (the minute's first second), low, high, open, close]."""
        for t, low, high, open_, close in rows:
            t = int(t)
            if t not in self.minutes:
                self.minutes[t] = (low, high, open_, close, t + 60 if received_s is None else int(received_s))
                self._minutes_version += 1

    def add_option_trades(self, rows, received_s: int | None = None) -> None:
        """Option trades in the columns of `e018.options.COLS`. Without a receipt time a trade counts as received 60 s
        after its stamp, the registered margin."""
        for r in rows:
            r = tuple(r)
            self.option_rows.append((int(r[0]) // 1000 + 60 if received_s is None else int(received_s), r))
        self._iv_key = None

    def set_ladder_listing(self, markets: list[dict]) -> None:
        """The hourly ladder's listing, whole. The frozen table refuses a listing in which two events close at one
        instant and opened at one instant; the listing held before then stays in force and the refusal reaches the
        caller."""
        markets = list(markets)
        l21 = self.ctx.ladder21
        events = l21.by_close(l21.listing_table(markets)) if markets else {}
        self.ladder_listing, self._events = markets, events

    def add_ladder_candles(self, event: str, rows: list[dict], received_s: int | None = None) -> None:
        """Exchange-shaped one-minute candles of one hourly event. The first copy received of a (strike, minute) is the
        one used; a later different copy is counted and ignored. A candle of a minute that no later second can read
        (R6) is counted and not kept."""
        floor = None if self.last_tick is None else self.last_tick // 60 * 60 - CANDLE_KEEP_S
        held, kept = self.candles.get(event, {}), 0
        for row in rows:
            key = (row.get("ticker"), int(row["end_period_ts"]))
            if floor is not None and key[1] < floor:
                self.counts["candles_too_old_to_be_read"] += 1
                continue
            if key in held:
                if held[key][1] != row:
                    self.counts["late_candle_updates_ignored"] += 1
                continue
            held[key] = (key[1] if received_s is None else int(received_s), dict(row))
            kept += 1
        if kept:
            self.candles[event] = held
            self._candle_version[event] = self._candle_version.get(event, 0) + 1

    # ------------------------------------------------------------------ the variance clock (R1)
    def _clock_at(self, t: int):
        cur = t // 60 * 60
        key = (cur, self._minutes_version)
        if key == self._clock_key:
            return self._clock
        self._clock_key, self._clock = key, None
        known = sorted(c for c, v in self.minutes.items() if c < cur and v[4] <= t)
        self._history = self._history_held(cur, known)
        if not known:
            return None
        first = known[0]
        n = (cur - first) // 60 + 1
        arr = np.full((n, 4), np.nan)
        for c in known:
            arr[(c - first) // 60] = self.minutes[c][:4]
        c = pd.DataFrame({"t": first + 60 * np.arange(n, dtype=np.int64), "low": arr[:, 0], "high": arr[:, 1], "open": arr[:, 2], "close": arr[:, 3]})
        # --- the lines of e018.clock.load_minutes after its seal check
        tt = c["t"].to_numpy()
        r = np.full(len(c), np.nan)
        ok = np.diff(tt) == 60
        with np.errstate(invalid="ignore", divide="ignore"):
            r[1:][ok] = np.log(c["close"].to_numpy()[1:][ok] / c["close"].to_numpy()[:-1][ok])
        stamp = pd.to_datetime(tt, unit="s")
        m = pd.DataFrame({"t": tt, "close": c["close"].to_numpy(), "typical": (c["high"] + c["low"] + c["close"]).to_numpy() / 3,
                          "r": r, "day": stamp.strftime("%Y-%m-%d"), "quarter": (tt % 86400) // 900,
                          "weekend": (stamp.day_of_week >= 5).astype(int), "dow": stamp.day_of_week})
        # ---
        clock = self.ctx.clock
        b = clock.build(m, "b")
        days, table = clock.profiles(m, "b")
        self._clock = {"m": m, "s": b["s"], "means": b["means"], "days": days, "table": table, "t0": int(first)}
        return self._clock

    @staticmethod
    def _history_held(cur: int, known: list) -> tuple[int, int, int | None]:
        """EVIDENCE ONLY, for the engine's launch criteria (`kalshi_trading/qualify.py`); nothing the rule reads, and
        no number of the rule depends on it. The history the variance clock reads at the minute beginning at `cur`,
        minute by minute: the 63 whole UTC days before today (`HISTORY_DAYS`), the one minute before them (it gives the
        oldest day its first return) and today's minutes up to the one that closed last. `known` are the minutes held
        that were received by this second. Returns (minutes needed, of those held, the first one not held or None).
        The frozen clock itself gives a number from whatever it holds (a seasonal profile made of fewer days, a factor
        of one with fewer than seven): a value alone does not show that its history was whole."""
        first = cur // DAY_S * DAY_S - HISTORY_DAYS * DAY_S - 60
        need = (cur - first) // 60
        k = np.asarray(known, dtype=np.int64)
        k = k[(k >= first) & (k < cur) & ((k - first) % 60 == 0)]           # a minute older than the history, or off its grid, fills no place in it
        have = np.zeros(need, dtype=bool)
        have[(k - first) // 60] = True
        held = int(have.sum())
        return int(need), held, (None if held == need else int(first + 60 * int(np.argmin(have))))

    # ------------------------------------------------------------------ the option layer (R2, R3)
    def _trades_frame(self, t: int):
        rows = [r for rec, r in self.option_rows if rec <= t]
        if not rows:
            return None
        opt = self.ctx.options
        tr = pd.DataFrame(rows, columns=opt.COLS)
        tr["expiry_ms"] = tr["expiry_ms"].astype("float64")
        tr["block_trade_id"] = tr["block_trade_id"].astype("object")
        tr["block_rfq_id"] = tr["block_rfq_id"].astype("float64")
        # --- the lines of e018.options.load_trades after its day guard
        tr = tr[tr["expiry_ms"].notna() & tr["call"].notna()]
        out = pd.DataFrame({"ts": tr["timestamp"].to_numpy(np.int64), "iv": tr["iv"].to_numpy(float) / 100.0,
                            "index": tr["index_price"].to_numpy(float), "amount": tr["amount"].to_numpy(float),
                            "strike": tr["strike"].to_numpy(float), "call": tr["call"].to_numpy(bool),
                            "buy": (tr["direction"] == "buy").to_numpy(bool), "expiry": tr["expiry_ms"].to_numpy(np.int64),
                            "screen": (tr["block_trade_id"].isna() & tr["block_rfq_id"].isna()).to_numpy(bool)})
        return out.sort_values("ts", kind="stable").reset_index(drop=True)

    def _prune_options(self, t: int) -> None:
        """Trades older than the widest window leave memory, except each expiry's first usable screen trade: the frozen
        `Book.listed` asks when an expiry was first seen."""
        cut = t * 1000 - OPTION_KEEP_MS
        if not self.option_rows or min(r[0] for _, r in self.option_rows) >= cut:
            return
        fr = self._trades_frame(t)
        if fr is not None and len(fr):
            use = fr[self.ctx.options.usable(fr)]
            firsts = set(zip(use.groupby("expiry", sort=True)["ts"].first().index.astype(int).tolist(), use.groupby("expiry", sort=True)["ts"].first().astype(int).tolist()))
        else:
            firsts = set()
        keep = []
        seen = set()
        for rec, r in self.option_rows:
            k = (int(r[7]) if r[7] is not None and r[7] == r[7] else None, int(r[0]))
            if int(r[0]) >= cut or (k in firsts and k not in seen and r[8] is None and (r[9] is None or r[9] != r[9])):
                keep.append((rec, r))
                if k in firsts:
                    seen.add(k)
        self.option_rows = keep

    def _iv_at(self, t: int, clk) -> dict:
        opt = self.ctx.options
        g = int(opt.grid_of_seconds(np.array([t]))[0])
        if self._iv_key == g:
            return self._iv
        empty = {"g": g, "u_iv1": NAN, "u_iv2": NAN, "flat1": NAN, "sigma1": NAN, "n1": NAN}
        out = empty
        self._prune_options(t)
        trades = self._trades_frame(t)
        if trades is not None and len(trades):
            first = int(trades["ts"].iloc[0]) + opt.WINDOWS_MIN[0] * 60_000
            first = -(-first // opt.GRID_MS) * opt.GRID_MS
            if g >= first:
                # --- the body of e018.options.surface for one grid time
                book = opt.Book(trades)
                row = {"g": g}
                ex = book.listed(g)
                for k, tag in ((0, "1"), (1, "2")):
                    if len(ex) > k:
                        row["e" + tag] = ex[k]
                        fit = book.fit(ex[k], g)
                        if fit:
                            row.update({key + tag: fit[key] for key in opt.FIT_KEYS})
                cols = ["g"] + [key + tag for tag in ("1", "2") for key in ("e",) + opt.FIT_KEYS]
                surf = pd.DataFrame([row]).reindex(columns=cols)
                surf = surf.astype({c: float for c in cols if c != "g"})
                # ---
                u = opt.implied_u(surf, clk["days"], clk["table"])
                out = {"g": g, **{c: float(u[c].iloc[0]) for c in ("u_iv1", "u_iv2", "flat1", "sigma1", "n1")}}
        self._iv_key, self._iv = g, out
        return out

    # ------------------------------------------------------------------ the ladder's files (R6)
    def _write_candles(self, t: int) -> None:
        """An event's file holds the candles received by second `t`. It is written again when the candles held changed
        (`_candle_version`) or more of them have been received by now; between two changes that number only grows."""
        for event, held in self.candles.items():
            rows = [row for (rec, row) in held.values() if rec <= t]
            state = (self._candle_version.get(event, 0), len(rows))
            if state != self._candle_written.get(event):
                self.ctx.pull_quarter.normal([dict(r) for r in rows]).to_parquet(Path(self._candle_dir) / f"{event}.parquet", index=False)
                self._candle_written[event] = state

    def _drop_candles(self, t: int) -> None:
        """R6, once a minute. The frozen `features` reads the candles ending at the last whole minute, `t // 60 * 60`,
        and seconds only move on: a candle that ended CANDLE_KEEP_S before it can never be read again."""
        cut = t // 60 * 60 - CANDLE_KEEP_S
        for event in list(self.candles):
            held = self.candles[event]
            old = [key for key in held if key[1] < cut]
            if not old:
                continue
            for key in old:
                del held[key]
            self.counts["candles_dropped_after_their_minute"] += len(old)
            self._candle_version[event] = self._candle_version.get(event, 0) + 1
            if not held:
                del self.candles[event], self._candle_version[event]
                self._candle_written.pop(event, None)
                (Path(self._candle_dir) / f"{event}.parquet").unlink(missing_ok=True)

    # ------------------------------------------------------------------ the day boundary (R9)
    def _new_day(self, t: int) -> None:
        k = self.kalshi
        # --- the lines of replay.table.KalshiPass.save
        horizon = (k.t_last or 0) // SECOND - 2 * 86_400
        k.markets = {ticker: m for ticker, m in k.markets.items() if m.close_ns // SECOND >= horizon}
        k.books = {ticker: b for ticker, b in k.books.items() if ticker in k.markets}
        k.fin60 = {s: v for s, v in k.fin60.items() if s >= horizon}
        k.settle = {s: v for s, v in k.settle.items() if s >= horizon}
        # --- `resume` begins a new pass: new delay samples (a venue's pass the same; it leaves nothing else behind)
        k.lag = {name: type(v)() for name, v in k.lag.items()}
        for p in self.venues.values():
            p.lag = type(p.lag)()
        # --- this file's own notes
        for ticker in [x for x in self.first_row_sec if x not in k.markets]:
            del self.first_row_sec[ticker], self.first_row_at[ticker]
        self.kalshi_holes = [h for h in self.kalshi_holes if h[1] >= t - 2 * DAY_S]
        for name, holes in self.venue_holes.items():
            self.venue_holes[name] = [h for h in holes if h[1] >= t - 2 * DAY_S]
        first = (t // DAY_S - MINUTES_KEEP_DAYS) * DAY_S
        old = [c for c in self.minutes if c < first]
        for c in old:
            del self.minutes[c]
        if old:
            self._minutes_version += 1
        self.counts["day_boundaries"] += 1

    def sizes(self) -> dict:
        """How much is held, for the engine to watch over a long run."""
        k = self.kalshi
        return {"kalshi_markets": len(k.markets), "kalshi_books": len(k.books), "settlement_averages": len(k.settle), "spot_minutes": len(self.minutes),
                "option_trades": len(self.option_rows), "ladder_strikes_listed": len(self.ladder_listing), "ladder_events_with_candles": len(self.candles),
                "ladder_candles": sum(len(held) for held in self.candles.values()), "index_seconds": len(self.idx_sec),
                "holes_remembered": len(self.kalshi_holes) + sum(len(h) for h in self.venue_holes.values()),
                "delay_samples": sum(len(v.values) for v in k.lag.values()) + sum(len(p.lag.values) for p in self.venues.values())}

    # ------------------------------------------------------------------ one second
    def tick(self, t: int) -> list[dict]:
        """Price second `t` (epoch seconds) from everything fed so far. Call once per second, in order, after every
        message stamped at or before it. Returns one record per market that has a row at this second."""
        if self.last_tick is not None and t <= self.last_tick:
            raise CausalityError(f"second {t} after second {self.last_tick}")
        T = t * SECOND
        self.counts["ticks"] += 1
        if self._day is not None and t // DAY_S != self._day:
            self._new_day(t)
        self._day = t // DAY_S
        if t // 60 != self._candle_minute:
            self._candle_minute = t // 60
            self._drop_candles(t)
        k = self.kalshi
        rows = []
        if k.t_first is not None:
            k.advance(T + 1)                                     # frozen: the states of second T are now in `pending`
            rows = sorted(((ticker, row) for ticker, row in k.pending if row["t_ns"] == T), key=lambda x: x[0])
        for name, p in self.venues.items():
            row = None
            if p.t_first is not None:
                p.advance(T + 1)
                row = p.rows.rows.get(T)
                p.rows.rows.clear()
            self.vrows[name][t] = None if row is None else (row.get("ready"), row.get("age_book_ms"), row.get("bid_px"), row.get("ask_px"), row["c_vol"], row["c_vol_buy"])
            for s in [s for s in self.vrows[name] if s < t - VENUE_KEEP_S]:
                del self.vrows[name][s]
        self.last_tick = t
        if not rows:
            return []
        # what is the same for every market at this second (R4 and the world rows of R5)
        w = rows[0][1]
        self.world[t] = (w.get("idx"), w.get("idx_age_ms"), w["c_idx_n"], w["c_idx_r2"])
        if self.world_start is None:
            self.world_start = t
        age = w.get("idx_age_ms")
        self.idx_sec[t] = NAN if (w.get("idx") is None or (age is not None and age > 5000)) else float(w["idx"])
        for d, keep in ((self.world, VAR_ROWS + 60), (self.idx_sec, INDEX_KEEP_S)):
            for s in [s for s in d if s < t - keep]:
                del d[s]
        flow = self._flow(t)
        out = []
        for ticker, row in rows:
            if ticker not in self.first_row_sec:
                self.first_row_sec[ticker], self.first_row_at[ticker] = int(row["sec"]), t
            if 0 <= row["sec"] <= self.last_sec:
                out.append(self._market(t, ticker, row, flow))
        if out:
            self._ladder(t, out)
            for rec in out:
                self._decide(rec)
        return out

    # ---- R5: the venues' flow
    def _flow(self, t: int) -> dict:
        out, effs, mids = {}, [], 0
        back_ok = self.world_start is not None and t - FLOW_ROWS >= self.world_start
        for name, short in SPOT:
            now, then = self.vrows[name].get(t), (self.vrows[name].get(t - FLOW_ROWS) if back_ok else None)
            fresh = bool(now is not None and now[0] == 1 and now[1] is not None and now[1] < self.fresh_ms)
            e = NAN
            if now is not None and then is not None:
                buy, sell = np.float64(now[5]), np.float64(now[4]) - np.float64(now[5])
                buy0, sell0 = np.float64(then[5]), np.float64(then[4]) - np.float64(then[5])
                b, q = buy - buy0, sell - sell0
                sv, gross = b - q, b + q
                e = float(sv / gross) if gross > 0 else 0.0
            eff = e if fresh else NAN
            if fresh and now[2] is not None and now[3] is not None:
                mids += 1
            out[short + "_fresh"] = 1.0 if (fresh and now[2] is not None and now[3] is not None) else 0.0
            out[short + "_eff"] = _f32(eff)
            effs.append(eff)
        have = [e for e in effs if e == e]
        total = np.float64(0.0)
        for e in effs:
            total = total + (np.float64(e) if e == e else np.float64(0.0))
        out["c_F_30"] = _f32(total / len(have)) if (have and mids >= 2) else NAN
        return out

    # ---- R5: one market's row, then the frozen value
    def _market(self, t: int, ticker: str, row: dict, flow: dict) -> dict:
        ctx = self.ctx
        with np.errstate(invalid="ignore", divide="ignore"):
            ready = row.get("ready") == 1
            yb, nb = row.get("yb_px"), row.get("nb_px")
            if ready and (yb is not None or nb is not None):
                bid = np.float64(yb) / 1e4 if yb is not None else np.float64(0.0)
                ask = 1 - np.float64(nb) / 1e4 if nb is not None else np.float64(1.0)
                q = (bid + ask) / 2
            else:
                q = np.float64(NAN)
            age = row.get("idx_age_ms")
            eligible = bool(q == q and age is not None and age < self.fresh_ms)
            strike = _num(row.get("k_feed") if row.get("k_feed") is not None else row.get("k_listed"))
            idx = _num(row.get("idx"))
            set_n = np.float64(row.get("set_n") or 0)
            set_sum = np.float64(row.get("set_sum") or 0.0)
            need = (60 * strike - set_sum) / (60 - set_n) if set_n < 60 else np.float64(NAN)
            need_bp = (need / idx - 1) * 1e4
            money_bp = (idx / strike - 1) * 1e4
            # the plain value S0 (the control; the rule does not read it)
            now, then = self.world.get(t), self.world.get(t - VAR_ROWS)
            var = np.float64(NAN)
            if now is not None and then is not None:
                n = now[2] - then[2]
                if n > 0:
                    var = (np.float64(now[3]) - np.float64(then[3])) / n
            s0 = ctx.features.panel.fair_value(np.array([idx]), np.array([strike]), np.array([row["to_close"]]), np.array([var]),
                                               np.array([_num(row.get("set_sum"))]), np.array([_num(row.get("set_n"))]))[0]
        rec = {"ticker": ticker, "second": int(row["sec"]), "t_s": t, "eligible": eligible, "mid": _f32(q),
               "yes_bid_px": NAN if yb is None else float(yb), "no_bid_px": NAN if nb is None else float(nb),
               "to_close": _f32(row["to_close"]), "settlement_values_received": _f32(set_n), "need_bp": _f32(need_bp), "money_bp": _f32(money_bp),
               "coinbase_fresh": flow["cb_fresh"], "kraken_fresh": flow["kr_fresh"], "bitstamp_fresh": flow["bs_fresh"],
               "coinbase_flow_30": flow["cb_eff"], "kraken_flow_30": flow["kr_eff"], "bitstamp_flow_30": flow["bs_eff"], "flow_30": flow["c_F_30"],
               "S0": _f32(s0),
               # facts the research's daily check looked at, for the engine to gate on (R7)
               "seen_from_open": self.first_row_sec.get(ticker) == 0, "kalshi_reconnections": int(row["c_reconnect"]),
               "kalshi_hole_in_market": any(b <= t and e > t - int(row["sec"]) for b, e in self.kalshi_holes),
               "strike_source": "feed" if row.get("k_feed") is not None else ("listed" if row.get("k_listed") is not None else None)}
        self._value(t, rec)
        return rec

    def _value(self, t: int, rec: dict) -> None:
        ctx = self.ctx
        blank = {"trailing_means": [NAN] * 5, "short_windows_from_the_index": 0, "seasonal_factor": NAN, "option_grid_ms": int(t // 300 * 300_000),
                 "u_iv1": NAN, "u_iv2": NAN, "sigma1": NAN, "option_trades_in_fit": NAN, "horizon": None, "span": NAN, "f_rv": NAN, "f_rviv": NAN,
                 "p_rv": NAN, "p_rviv": NAN, "S3": NAN, "S3_took_the_realized_value": True, "value_blocker": None}
        rec.update(blank)
        clk = self._clock_at(t)
        need, held, first_missing = self._history                # evidence only (`_history_held`): the rule reads none of it
        rec.update({"history_minutes_needed": need, "history_minutes_held": held, "history_first_minute_missing_s": first_missing})
        if clk is None:
            rec["value_blocker"] = "no spot minutes received"
            return
        m, t0 = clk["m"], clk["t0"]
        last_min = t // 60 - 1 - t0 // 60
        if last_min < 0 or last_min >= len(m):
            rec["value_blocker"] = "the second lies outside the spot record"
            return
        first = t - 3600
        idx = np.array([self.idx_sec.get(s, NAN) for s in range(first, t + 1)])
        means, used = ctx.struct.level_features(np.array([t], np.int64), first, idx, m, clk["s"], clk["means"])
        s_now = clk["s"][np.array([t // 60 - t0 // 60])]
        iv = self._iv_at(t, clk)
        from strategy_a_reference import value
        v = value.s3(ctx.fz(), ctx.model, to_close=np.array([rec["to_close"]]), set_n=np.array([rec["settlement_values_received"]]),
                     need_bp=np.array([rec["need_bp"]]), means=means, iv={c: np.array([iv[c]]) for c in ("u_iv1", "u_iv2", "flat1")}, s_now=s_now)
        rec.update({"trailing_means": [float(x) for x in means[0]], "short_windows_from_the_index": int(used[0]), "seasonal_factor": float(s_now[0]),
                    "option_grid_ms": int(iv["g"]), "u_iv1": iv["u_iv1"], "u_iv2": iv["u_iv2"], "sigma1": iv["sigma1"], "option_trades_in_fit": iv["n1"],
                    "horizon": int(v["horizon"][0]), "span": float(v["span"][0]), "f_rv": float(v["f_rv"][0]), "f_rviv": float(v["f_rviv"][0]),
                    "p_rv": float(v["p_rv"][0]), "p_rviv": float(v["p_rviv"][0]), "S3": float(v["p_s3"][0]), "S3_took_the_realized_value": bool(v["took_rv"][0])})
        if not math.isfinite(rec["S3"]):
            rec["value_blocker"] = "no value: a trailing window holds a missing minute, or the inputs are not finite"

    # ---- the ladder: frozen, on files written from memory (R6)
    def _ladder(self, t: int, recs: list[dict]) -> None:
        l21 = self.ctx.ladder21
        frame = pd.DataFrame({"ticker": [r["ticker"] for r in recs], "sec": [r["second"] for r in recs], "t_ns": np.array([t * SECOND] * len(recs), np.int64),
                              "to_close": np.array([r["to_close"] for r in recs], np.float32), "q": np.array([r["mid"] for r in recs], np.float32),
                              "money_bp": np.array([r["money_bp"] for r in recs], np.float32)})
        keys = l21.frame_keys(frame, t, np.array([self.idx_sec.get(t, NAN)]))
        self._write_candles(t)
        lad = l21.features(frame, keys, self._events, root=str(self._candle_dir))
        same, later = lad["d_gap_same"].to_numpy().astype(np.float32), lad["d_gap_later"].to_numpy().astype(np.float32)
        gap = np.where(np.isfinite(same), same, later)            # strategy_a_reference.inputs.rows_for_replay
        for i, r in enumerate(recs):
            r.update({"strike_from_the_frame": float(keys["k"].iloc[i]), "hourly_close_s": int(keys["h"].iloc[i]), "minute_read_end_s": int(keys["e"].iloc[i]),
                      "minutes_between_settlements": int(keys["gap_min"].iloc[i]), "has_ladder": bool(lad["d_has"].iloc[i] == 1),
                      "ladder_value": float(lad["d_p"].iloc[i]), "ladder_gap": float(gap[i])})

    # ---- the decision: the frozen policy through the reference's trace
    def _decide(self, r: dict) -> None:
        from strategy_a_reference import decision
        snap = {"second": r["second"], "eligible": r["eligible"], "mid": r["mid"], "yes_bid_px": r["yes_bid_px"], "no_bid_px": r["no_bid_px"],
                "value": r["S3"], "has_ladder": r["has_ladder"], "ladder_gap": r["ladder_gap"], "flow_30": r["flow_30"]}
        x = decision.trace(self.ctx.pol, {k: (None if isinstance(v, float) and v != v else v) for k, v in snap.items()})
        r["difference"] = x["compared"]["difference"]
        for g in ("value_gap", "has_ladder", "ladder_side", "ladder_size", "flow", "state", "asked"):
            r["gate_" + g] = x["gates"][g]
        r["edge_yes"], r["edge_no"], r["reason"] = x["entry"]["yes"]["edge"], x["entry"]["no"]["edge"], x["reason"]
        it = x["intent"]
        r["side"], r["limit_px"], r["quantity"] = (None, None, None) if it is None else (it["side"], it["limit_px"], it["quantity"])
        r["kind"] = None if it is None else it["kind"]


def jsonable(x):
    if isinstance(x, dict):
        return {k: jsonable(v) for k, v in x.items()}
    if isinstance(x, (list, tuple)):
        return [jsonable(v) for v in x]
    if isinstance(x, (bool, np.bool_)):
        return bool(x)
    if isinstance(x, (int, np.integer)):
        return int(x)
    if isinstance(x, (float, np.floating)):
        return _f(x)
    return x
