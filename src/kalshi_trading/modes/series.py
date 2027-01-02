"""A READ-ONLY run over a whole series, market after market: one timeline, one hub, one strategy process.

Nothing in this file holds a write permit, an order engine for a real exchange, or a way to get one; the only
"exchange" here is the in-process paper mock of `pilot_run.paper_session`. The armed micro-pilot reuses this
machinery from a file of its own (`modes/pilot_live.py`), which is where its engine and its permit live: it hands
`live_run` its own run class, and a `SeriesRun` as it is here still cannot send an order.

Two phases, each needing its own authorization (`modes/shadow.py`):

  observe   the inputs, and nothing else. Every stream is received, the spot record is filled, the strategy process is
            fed and prices every second, and what is kept of each market is COUNTS about its inputs: was there a
            book, an index, a value, a ladder value, flow; was the feed healthy; did the strike and the settlement
            value the exchange listed equal the ones computed from the index (the frozen `contract_check`). No side,
            no limit, no order count and no profit or loss is recorded: the model is unarmed, and while an input is
            missing (the options input is) its numbers are not the registered rule's.
  paper     the three-ledger measurement, market by market: the rule's decisions, the frozen one-second simulation of
            them (run in a second strategy process so that the one pricing seconds is never held up) and a capped
            paper pilot. Each market is its own micro-pilot with the live caps; nothing is carried from one market
            to the next, and a market's paper pilot stops for good at its first fault.

A market begins when the listing first shows it and ends when the listing gives its result (or fifteen minutes after
its close without one: then it is reported unsettled, never guessed). A market first listed after its open is
reported as not seen from its open and the rule's own safeguard blocks its signals.

A BLIND observation is the observe phase with its answers sealed (`modes/blind.py`): the same run, whose reports go into a
record this machine cannot open, and whose `report` and `status` are a short closed list of the feeds' health.

A paper process that was let in before its newest spot minutes were on record WAITS first (`SeriesRun.hold_back`,
`pilot_live.entry_inputs`): it receives everything and begins no market until every gate is met (`SeriesRun.begin`).

`assemble` attaches the sources to the connection runner; `live_run` is that assembly on the real sources, and it has
never met a host. `modes/series_rehearsal.py` plays the whole of this from a scenario, offline.
"""
from __future__ import annotations

import json
import os
import queue
import re
import sys
import threading
from collections import deque
from decimal import Decimal

from .. import blind_log, fivepm, guards, measure, permissions, qualify
from ..engine import Health
from ..fees import FeeScheduleMissing
from ..money import TickTable
from ..strategy_a import deribit, ladder, live, lookback, pump, roll, sources, store
from . import blind, pilot_run, shadow

NS, MS = 1_000_000_000, 1_000_000
PHASES = ("observe", "paper")
RESULT_WAIT_S = roll.LISTED_BACK_S          # the listing shows a closed market for this long: a result not seen by then is not coming
AFTER_CLOSE_S = 2                           # seconds after the close before a market is settled: the last paper arrival is at close - 1
STATUS_EVERY_S = 60
TICKERS = re.compile(r'"(?:ticker|event_ticker)"\s*:\s*"([^"]+)"')
class SeriesFault(RuntimeError):
    """The strategy process failed: nothing more can be decided or measured by this process."""


WAITING_NOW = ("the paper process waits for its newest spot minutes: no market is begun, so nothing is decided, reported or counted, and "
               "nothing is handed to a pilot")
OBSERVE_NOTE = ("OBSERVATION ONLY: counts about the inputs. The model is unarmed; no side, limit, order count or profit and loss is "
                "recorded, and nothing here may be read as a strategy result.")


def protected_names(raw: str) -> list[str]:
    """Tickers in a listing answer that are dated inside the protected window. One is enough for the whole answer
    to go unused: nothing about such a market reaches the strategy process, the subscriptions or any record."""
    return sorted({t for t in TICKERS.findall(raw) if guards.ticker_in_protected_window(t)})


# ----------------------------------------------------------------------------------- the frozen simulation, off the clock
class _Holds:
    def __init__(self, worker):
        self.worker = worker


class InlineSim:
    """The frozen one-second simulation of a finished market, done at once by the caller: rehearsals and tests."""

    def __init__(self, worker):
        self.strategy, self.out = _Holds(worker), []

    def submit(self, key, record, market, orders) -> None:
        try:
            self.out.append((key, pilot_run.frozen_simulation(self.strategy, record, market, orders)))
        except Exception as e:  # noqa: BLE001 - the measurement must not take the run down
            self.out.append((key, e))

    def done(self) -> list:
        out, self.out = self.out, []
        return out

    def close(self) -> None:
        pass


class SimThread(threading.Thread):
    """The same, in a thread of its own with a strategy process of its own: a market's whole recorded stream goes
    through the frozen fill code, which can take seconds, and the process that prices seconds must not wait for it."""

    def __init__(self, worker):
        super().__init__(name="kt-frozen-sim", daemon=True)
        self.strategy, self.jobs, self.results = _Holds(worker), queue.Queue(), queue.Queue()

    def submit(self, key, record, market, orders) -> None:
        self.jobs.put((key, record, market, orders))

    def run(self) -> None:
        while True:
            job = self.jobs.get()
            if job is None:
                return
            key, record, market, orders = job
            try:
                out = pilot_run.frozen_simulation(self.strategy, record, market, orders)
            except Exception as e:  # noqa: BLE001
                out = e
            self.results.put((key, out))

    def done(self) -> list:
        out = []
        while True:
            try:
                out.append(self.results.get_nowait())
            except queue.Empty:
                return out

    def close(self) -> None:
        self.jobs.put(None)
        if self.is_alive():
            self.join(30)
        getattr(self.strategy.worker, "close", lambda: None)()


# ----------------------------------------------------------------------------------- one market, observed
class Watch:
    """What one market's inputs looked like, second by second, as counts."""

    def __init__(self, market: dict):
        self.market = market
        self.c = {"seconds": 0, "seconds_with_a_row": 0, "eligible_seconds": 0, "seconds_with_a_book_mid": 0, "seconds_with_a_value": 0,
                  "seconds_the_value_fell_back_to_realized_variance": 0, "seconds_with_a_ladder_value": 0, "seconds_with_flow": 0,
                  "seconds_the_feed_was_unhealthy": 0, "seconds_the_ladder_read_was_judged": 0, "seconds_the_ladder_read_was_whole": 0,
                  "seconds_with_a_ladder_value_from_a_read_that_was_not_whole": 0, "seconds_the_ladder_read_held_a_strike_in_its_first_minute": 0,
                  "seconds_the_options_input_was_judged": 0, "seconds_the_options_input_was_current": 0,
                  **{k: 0 for k in REFUSAL_COUNTS}}
        self.ladder_not_whole: dict = {}
        self.options_not_current: dict = {}
        self.value_blockers: dict = {}
        self.unhealthy: dict = {}
        self.strike_sources: dict = {}
        self.seen_from_open = None
        self.reconnections = 0
        self.hole = False
        self.look_backs: dict = {}                               # second -> None (every look-back received unbroken) or why not
        self.first_eligible_s = self.last_eligible_s = None
        # The launch criteria's own count (`qualify.Coverage`): the seconds the frozen rule schedules, fixed here, from
        # the market's times alone, before any second of it is decided. Evidence only: nothing the rule or the paper
        # pilot does reads it.
        self.coverage = qualify.Coverage(market)

    def on_second(self, row: dict | None, health, ladder_read: dict | None = None, look_backs: list | None = None,
                  second_s: int | None = None, options=None, late_ms: int | None = None) -> None:
        """`ladder_read` is `ladder.Coverage`'s verdict on the minute this second's row read, where there is one.
        `look_backs` is the run's `lookback.InputCoverage.short` for this second (empty when every look-back the rule
        reads was received unbroken up to it), where the run judges them; it changes nothing the rule or the paper
        pilot does, and is read only by the pilot's gate (`pilot_live._market_faults`). `options` is the hub's own
        verdict on the options input this second (`RawHub.options_judged`, whatever the phase asks of it): evidence
        only, read by the paper phase's gate (`pilot_live.observed_inputs`); it changes nothing the rule does.
        `late_ms` is how long after the second its row was in hand (`SeriesRun.tick`): evidence for the launch criteria."""
        c = self.c
        c["seconds"] += 1
        if second_s is not None:
            self.coverage.on_second(second_s, row, late_ms, options)
        if options is not None:
            c["seconds_the_options_input_was_judged"] += 1
            if options.ok:
                c["seconds_the_options_input_was_current"] += 1
            elif len(self.options_not_current) < 20 or options.reason in self.options_not_current:
                why = str(options.reason)[:200]
                self.options_not_current[why] = self.options_not_current.get(why, 0) + 1
        if look_backs is not None and second_s is not None:
            self.look_backs[second_s] = (str(look_backs[0])[:300] if look_backs else None)
        if row is not None and row.get("eligible") and second_s is not None:
            if self.first_eligible_s is None:
                self.first_eligible_s = second_s
            self.last_eligible_s = second_s
        if not health.ok:
            c["seconds_the_feed_was_unhealthy"] += 1
            if len(self.unhealthy) < 20 or health.reason in self.unhealthy:
                self.unhealthy[health.reason] = self.unhealthy.get(health.reason, 0) + 1
            if REFUSED in str(health.reason):                    # the scope of the stop on a refused wanted market, measured, not narrowed:
                c["seconds_blocked_while_a_wanted_market_was_refused"] += 1          # every second it blocks,
                if ladder_read is not None and ladder.REFUSED_HERE in (ladder_read.get("unknown") or {}).values():
                    c["of_which_the_rule_read_a_refused_strike"] += 1                # and those whose own read needed a refused strike
        if row is None:
            return
        c["seconds_with_a_row"] += 1
        c["eligible_seconds"] += bool(row.get("eligible"))
        c["seconds_with_a_book_mid"] += row.get("mid") is not None
        c["seconds_with_a_value"] += row.get("S3") is not None
        c["seconds_the_value_fell_back_to_realized_variance"] += row.get("S3") is not None and bool(row.get("S3_took_the_realized_value"))
        c["seconds_with_a_ladder_value"] += row.get("ladder_value") is not None
        c["seconds_with_flow"] += row.get("flow_30") is not None
        if ladder_read is not None:
            c["seconds_the_ladder_read_was_judged"] += 1
            c["seconds_the_ladder_read_was_whole"] += ladder_read["whole"]
            c["seconds_the_ladder_read_held_a_strike_in_its_first_minute"] += bool(ladder_read["young"])
            if not ladder_read["whole"]:
                c["seconds_with_a_ladder_value_from_a_read_that_was_not_whole"] += row.get("ladder_value") is not None
                why = ladder_read["problem"] or "; ".join(sorted(set(ladder_read["unknown"].values())))
                if len(self.ladder_not_whole) < 20 or why in self.ladder_not_whole:
                    self.ladder_not_whole[why] = self.ladder_not_whole.get(why, 0) + 1
        if row.get("value_blocker"):
            self.value_blockers[row["value_blocker"]] = self.value_blockers.get(row["value_blocker"], 0) + 1
        src = str(row.get("strike_source"))
        self.strike_sources[src] = self.strike_sources.get(src, 0) + 1
        if self.seen_from_open is None:
            self.seen_from_open = row.get("seen_from_open")
        self.reconnections = max(self.reconnections, int(row.get("kalshi_reconnections") or 0))
        self.hole = self.hole or bool(row.get("kalshi_hole_in_market"))

    def look_back_record(self) -> dict | None:
        """The market's look-backs from its first eligible decision through its last: how many of those decision
        seconds had every look-back the rule reads received unbroken (`lookback.py`), and the first that did not. A
        second inside that span with no judgment (none was made, or the run missed it) counts as not received. None
        when the run judged none: no evidence, and the pilot's gate counts the market only with evidence."""
        if not self.look_backs:
            return None
        first, last = self.first_eligible_s, self.last_eligible_s
        out = {"seconds_judged": len(self.look_backs), "first_eligible_s": first, "last_eligible_s": last}
        if first is None:
            return {**out, "decision_seconds": 0, "with_every_look_back_received": 0, "first_short": None}
        short = [(t, self.look_backs.get(t, "no judgment of its look-backs was made")) for t in range(first, last + 1)
                 if self.look_backs.get(t, "no judgment of its look-backs was made") is not None]
        return {**out, "decision_seconds": last - first + 1, "with_every_look_back_received": last - first + 1 - len(short),
                "first_short": None if not short else {"second": short[0][0], "why": short[0][1]}}

    def report(self) -> dict:
        return dict(self.c, seen_from_open=self.seen_from_open, strike_taken_from=self.strike_sources, why_no_value=self.value_blockers,
                    why_the_ladder_read_was_not_whole=self.ladder_not_whole, why_the_options_input_was_not_current=self.options_not_current,
                    why_unhealthy=self.unhealthy, kalshi_reconnections_in_market=self.reconnections,
                    kalshi_hole_in_market=self.hole, look_backs=self.look_back_record())


# ----------------------------------------------------------------------------------- the run the pump drives
class SeriesRun:
    """`on_raw`, `tick` and `hub`: what `pump.Pump` asks of a run. Everything here happens in the pump's thread."""

    CAN_SEND_ORDERS = False                 # a statement in every report; the pilot's own run class says otherwise
    ACTUAL_LABEL = "none"                   # what the third ledger is called: here there is none

    def __init__(self, *, core, view, hub, clock, series: roll.Series, phase: str, permit=None, state_dir: str | None = None,
                 fees=None, ticks_of=None, control_ledger=None, parity_verified: bool = False, sim=None, sink=None,
                 result_wait_s: int = RESULT_WAIT_S, run_id: str | None = None, label: str | None = None, detail=None, permits=(), sealer=None):
        if phase not in PHASES:
            raise ValueError(f"phase must be one of {PHASES}")
        if ("blind" in permits or getattr(permit, "blind", False)) != (sealer is not None):
            raise shadow.ShadowBlocked("a blind observation seals what it records, and no other run does")
        if sealer is not None and (phase != "observe" or sink is not None or detail is not None or label):
            raise shadow.ShadowBlocked("a blind observation hands its reports to nothing but the sealed log")
        if guards.is_crypto_ticker(series.series):
            if permit is None:
                raise guards.IsolationError("a BTC series needs a shadow authorization")
            if not getattr(core, "APPROVED", False):
                raise shadow.ShadowBlocked("a BTC series needs the imported, approved Strategy A; a stand-in or a candidate is refused")
            if permit.phase != phase:
                raise shadow.ShadowBlocked(f"the authorization on record is for the {permit.phase} phase, not {phase}")
            permit.require_live(clock())
            permissions.require(control_ledger, permits)         # raises NotReleased while the gate is closed
            if getattr(permit, "five_pm_policy", None) != fivepm.POLICY:
                raise shadow.ShadowBlocked("the authorization on record was not previewed with the 5 pm policy now in force "
                                           f"({fivepm.POLICY}): preview and authorize again")
            if not parity_verified:
                raise shadow.ShadowBlocked("reference parity is not verified for the pinned model")
        if phase == "paper" and (state_dir is None or fees is None or ticks_of is None or sim is None):
            raise ValueError("the paper phase needs a state folder, a fee book, the markets' price grids and a simulator")
        said = (getattr(getattr(core, "worker", None), "hello", None) or {}).get("last_second")
        if said is not None and int(said) != qualify.LAST_SECOND:
            raise ValueError(f"the strategy process's last decision second is {said}; the launch criteria count the seconds 0 to "
                             f"{qualify.LAST_SECOND} (qualify.LAST_SECOND): a reviewed change, not a run")
        self.core, self.view, self.hub, self.clock, self.series, self.phase, self.permit = core, view, hub, clock, series, phase, permit
        self.state_dir, self.fees, self.ticks_of, self.sim, self.sink = state_dir, fees, ticks_of, sim, sink
        self.control_ledger, self.parity_verified, self.result_wait_s = control_ledger, parity_verified, result_wait_s
        self.permits = tuple(permits)                            # the permissions this run stands on (`permissions.USES`)
        self.watch_permits = False                               # set by `live_run`: they are then checked every second
        self.opened = None                                       # and the pass they gave last (`permissions.Pass`)
        self.data_rights = None                                  # (subjects, uses), set by `live_run`: checked every second
        self.route_rights = None                                 # (subject, use, server region) of the feed check's options route: the same
        self.run_id = run_id or (permit.run_id if permit is not None else "series")
        self.label = label
        self.detail = detail                                     # `(ticker, the market run's full result, the run)`: rehearsals compare with it
        self.sealer = sealer                                     # a blind observation's (`blind.Sealer`): every answer goes there, and nowhere else
        self.mirror = live.BookMirror()                          # every market's book, for the paper exchange only
        self.record: list = []                                   # Kalshi's stream as received: the frozen simulation's input (paper phase)
        self.base = 0                                            # index in the whole stream of record[0]
        self.live: dict[str, dict] = {}                          # markets begun and not yet reported
        self.reported: set = set()
        self.finished: deque = deque(maxlen=200)                 # the latest market reports
        self.counts = {"seconds": 0, "markets_begun": 0, "markets_reported": 0, "markets_settled": 0, "markets_without_a_result": 0,
                       "markets_listed_after_their_close": 0, "markets_first_listed_after_their_open": 0, "markets_without_a_paper_pilot": 0,
                       "listings_unused_because_they_name_the_protected_window": 0, "seconds_without_a_market": 0, "seconds_the_feed_was_unhealthy": 0}
        self.totals = {"frozen": Decimal(0), "pilot": Decimal(0), "frozen_orders": 0, "pilot_orders": 0, "orders_decided_by_the_rule": 0,
                       "safeguard_blocks": 0, "safeguard_blocks_by_kind": {}, "markets_with_a_frozen_ledger": 0,
                       "frozen_orders_with_an_unknown_outcome": 0, "markets_with_a_frozen_order_of_unknown_outcome": 0}
        self.by_day: dict = {}
        self.contract: dict | None = None                        # the frozen contract check, as of the last market reported
        self.last_health = None
        self.after: list = []                                    # each `second -> None`, once the second is decided (status, upkeep)
        self.ladder = None                                       # `ladder.Coverage`, attached with the hourly ladder (`assemble`)
        self.five_pm: fivepm.Policy | None = None                # the 5 pm policy, attached with the sources (`assemble`): counts only
        self.ladder_reads: dict = {}                             # market -> its verdict on the minute this second's row read
        # The look-backs every decision of a market reads (`lookback.InputCoverage`, from this run's start), attached with
        # the sources (`assemble`). Judged beside the rule, never added to the hub's health: the paper decisions and the
        # frozen ledger are what they were. A market counts toward the pilot's eight only if every decision second from
        # its first eligible one through its last had them all (`pilot_live._market_faults`); earlier ones stay diagnostic.
        self.look_backs = None
        # The pilot's evaluator (`modes/evaluator.py`), when the feed owner is configured with one: handed this second's
        # drained events first, and ticked before anything here. The markets handed over to it: their paper path is closed.
        self.evaluator = None
        self.paper_closed: set = set()
        # The paper phase's waiting state: what the process waits for (None: it does not), the markets listed meanwhile as
        # (listing, second first listed, where its part of the recorded stream begins), and the first second a market may
        # open at to be begun once the wait is over (None: this process never waited).
        self.waiting: dict | None = None
        self.held: list = []
        self.not_before: int | None = None
        if phase == "observe" and hub.options_required:
            raise ValueError("the observe phase records no decision and takes a hub that does not ask for the options input")
        if phase == "paper" and not hub.options_required:
            raise ValueError("the paper phase needs a hub that requires the options input: no silent fallback")

    # ---- input ---------------------------------------------------------------------------------
    def on_raw(self, stream: str, raw: str, recv_ns: int, *, conn: int | None = None, wall_ns: int | None = None) -> None:
        self.hub.on_raw(stream, raw, recv_ns, wall_ns, conn)
        if stream == "kalshi":
            e = self.hub.queue[-1]
            self.mirror.hold(e["recv_ns"], e["conn"], raw)
            if self.sim is not None and (self.live or self.held):   # with no market begun or held back there is nothing to read: nothing is kept
                self.record.append([e["recv_ns"], e["wall_ns"], e["conn"], raw])

    def on_listing(self, raw: str, stamp: int, number: int = 0) -> None:
        """The handler of the 15-minute series' listing poll. An answer that names a market dated inside the protected
        window is not used at all; any other goes, untouched, to the strategy process and to the engine's own reading."""
        if protected_names(raw):
            self.counts["listings_unused_because_they_name_the_protected_window"] += 1
            return
        self.on_raw("kalshi_rest", raw, stamp, conn=number or 1)
        self.series.on_listing(raw, stamp, number)

    # ---- one second ------------------------------------------------------------------------------
    def tick(self, now_ms: int) -> None:
        second = now_ms - now_ms % 1000
        s = second // 1000
        if self.permit is not None:
            self.permit.require_live(now_ms)                     # the window is over: the run ends here
        if self.watch_permits:                                   # a permission ended, revoked or in a closed interval: the run ends here. Read
            last, self.opened = self.opened, permissions.require_file(self.control_ledger.path, self.permits)     # by its path: a ledger put in
            why = None if last is None else self.opened.follows(last)                                            # this one's place counts
            if why is not None:                                  # open again by now: what ran under the last look is over all the same
                raise permissions.NotPermitted(why)
        if self.data_rights is not None:                         # a grant withdrawn: the run ends here, within a second
            guards.require_grants(self.control_ledger, *self.data_rights)
        if self.route_rights is not None:                        # the options route's grant withdrawn, expired or out of region: the same
            guards.require_route(self.control_ledger, *self.route_rights)
        guards.assert_ts_allowed(now_ms, "the clock")
        evs = self.hub.drain()
        for ev in evs:
            guards.assert_ts_allowed(ev["recv_ts"])
        if self.evaluator is not None:                           # the same events, in the same order, and first
            self.evaluator.tick(now_ms, evs)
        for ev in evs:
            self.core.on_event(ev)
        rows = self.core.step(second)                            # every market priced once; each market reads its own row
        if rows is None:
            raise SeriesFault(f"the strategy process failed: {self.core.fault}")
        late_ms = max(int(now_ms), int(self.clock())) - second   # how long after the second its rows were in hand: evidence only
        health = self.last_health = self.hub.status(now_ms)
        self.mirror.advance(second * MS)
        self._begin_listed(s)
        # The ladder's verdicts, counts and record are of the markets this run has begun: none while a paper process waits, and
        # none of a market its wait left out. The rule prices those too, and what it answered for them is kept nowhere.
        self.ladder_reads = {} if self.ladder is None else {
            t: v for t, v in ((t, self.ladder.on_row(r)) for t, r in rows.items() if t in self.live) if v is not None}
        if self.waiting is not None:
            self.counts["seconds_waiting"] += 1
        self.counts["seconds"] += 1
        self.counts["seconds_the_feed_was_unhealthy"] += not health.ok
        short = None if self.look_backs is None else self.look_backs.short(now_ms)
        judged = getattr(self.hub, "options_judged", None)
        options = None if judged is None else judged(now_ms)     # evidence only: the rule's own options check is in `health`
        in_life = 0
        for e in list(self.live.values()):
            m = e["market"]
            if e.get("closing") or not m["open_ts"] <= second < m["close_ts"]:
                continue
            in_life += 1
            e["watch"].on_second(rows.get(m["ticker"]), health, self.ladder_reads.get(m["ticker"]), short, s, options, late_ms)
            if self.sealer is not None:
                v = self.ladder_reads.get(m["ticker"])
                self.sealer.second(m["ticker"], s, rows.get(m["ticker"]), health, options, v, None if v is None else self.ladder.quotes_of(v), short, late_ms)
            if e["run"] is not None:
                e["run"].tick(now_ms)                            # the rule's last second is 897 and its paper order arrives at 898
        self.counts["seconds_without_a_market"] += not in_life
        self._settle(s)
        self._collect()
        for fn in self.after:
            fn(s)

    # ---- the paper phase's waiting state -------------------------------------------------------------
    def hold_back(self, waits_for: dict) -> None:
        """The paper process was let in while its newest spot minutes were missing (`pilot_live.entry_inputs`). Until
        `begin`, no market is begun: nothing is decided, paper-traded, reported or counted. Everything else is as in any
        run: each source is received from this process's start, so the look-backs are those of a live stream, and the
        missing minutes are asked of the venue by the run's own catch-up (`store.Backfill`)."""
        if self.phase != "paper" or self.live or self.counts["markets_begun"]:
            raise ValueError("only a paper run that has begun no market can wait")
        self.waiting = dict(waits_for)
        self.counts.update(seconds_waiting=0, markets_left_out_by_the_wait=0)

    def begin(self, second: int) -> None:
        """Every gate was met at `second`, the last one decided: markets that open after it are begun. One that opened
        before is left out for good: this process did not decide its first seconds, and nothing makes them up."""
        self.waiting, self.not_before = None, second + 1

    def _to_begin(self, s: int) -> list[tuple]:
        """The markets to begin at second `s`, as (listing, second first listed, where its part of the recorded stream
        begins). In the waiting state none: those listed are held, with their part of the stream, until they open."""
        fresh = [(listed, s, self.base + len(self.record)) for listed in self.series.take_fresh()]
        first_open = s + 1 if self.waiting is not None else self.not_before
        if first_open is None:                                   # this process never waited
            return fresh
        held = self.held + fresh
        kept = [h for h in held if h[0]["open_s"] >= first_open]
        self.counts["markets_left_out_by_the_wait"] += sum(h[0]["close_s"] > s for h in held if h[0]["open_s"] < first_open)
        if self.waiting is None:
            self.held = []
            return kept
        self.held = kept
        self._trim()
        return []

    # ---- a market's beginning ----------------------------------------------------------------------
    def _begin_listed(self, s: int) -> None:
        for listed, first_listed_s, i0 in self._to_begin(s):
            ticker = listed["ticker"]
            if ticker in self.live or ticker in self.reported:
                continue
            if guards.ticker_in_protected_window(ticker):       # cannot be reached: such a listing is not used. Kept as a second lock
                continue
            if listed["close_s"] <= s:
                self.counts["markets_listed_after_their_close"] += 1
                continue
            market = {"ticker": ticker, "open_ts": listed["open_s"] * 1000, "close_ts": listed["close_s"] * 1000}
            e = {"market": market, "watch": Watch(market), "run": None, "first_listed_s": first_listed_s, "i0": i0, "note": None,
                 "listed_after_open": listed["open_s"] < first_listed_s}
            self.counts["markets_begun"] += 1
            self.counts["markets_first_listed_after_their_open"] += e["listed_after_open"]
            if self.phase == "paper":
                try:
                    e["run"], e["restarted"] = self._paper(market, listed)
                except (ValueError, KeyError, ArithmeticError, FeeScheduleMissing) as err:   # no price grid, no fee rule: no paper pilot, and the reason is kept
                    e["note"] = f"no paper pilot: {type(err).__name__}: {err}"
                    self.counts["markets_without_a_paper_pilot"] += 1
            self.live[ticker] = e
            if ticker in self.paper_closed:
                self.close_paper(ticker)

    def close_paper(self, ticker: str) -> None:
        """The pilot's evaluator took this market (`modes/evaluator.py`): this consumer's paper path for it closes now,
        durably, and never reopens; its decisions are still observed and recorded, each as blocked. The paper and the
        live order paths of one market never both run. The market's report then shows the paper pilot stopped, so it
        is never one of the clean markets a later pilot rests on."""
        self.paper_closed.add(ticker)
        e = self.live.get(ticker)
        if e is not None and e.get("run") is not None:
            e["run"].paper.stop("pilot_live")

    def _paper(self, market: dict, listed: dict):
        ticks = self.ticks_of(listed)
        if ticks is None:
            raise ValueError("the listing gives no price grid for this market")
        strategy = self.view(market)
        run_id = f"{self.run_id}-{market['ticker']}"
        folder = os.path.join(self.state_dir, "paper")
        os.makedirs(folder, exist_ok=True)
        restarted = os.path.exists(os.path.join(folder, f"{run_id}-paper.db"))
        paper = pilot_run.paper_session(folder, run_id, market, clock=self.clock, fees=self.fees, ticks=ticks, model_pin=strategy.MODEL_PIN,
                                        required_margin=strategy.required_margin, stop_file=os.path.join(self.state_dir, "STOP"))
        try:
            run = self._market_run(strategy, market, paper)
        except Exception:
            paper.ledger.close()
            raise
        run.mirror = self.mirror                                 # one mirror for every market: it is advanced once a second, here
        return run, restarted

    def _market_run(self, strategy, market: dict, paper):
        """The run of one market: here a paper pilot and nothing else (no engine for an exchange exists in this file)."""
        return pilot_run.MarketRun(strategy=strategy, market=market, paper=paper, clock=self.clock, hub=self.hub, control_ledger=self.control_ledger,
                                   parity_verified=self.parity_verified, shadow_permit=self.permit, frozen_sim=None, extra_safeguard=self.ladder_block,
                                   permits=self.permits)

    def ladder_block(self, d) -> tuple[str, str] | None:
        """An execution safeguard, not the rule: an order decided on a ladder value that came from a read in which
        some of the rule's strikes had no known book, or were in their first minute and so were not handed over, is
        blocked and recorded, as (kind, why). Research's candles held every strike the exchange quoted; a value
        interpolated over other strikes is not the input the rule was tested on. The rule's own numbers, and the
        frozen ledger, are left as they are."""
        v = self.ladder_reads.get(d.ticker)
        return None if v is None else ladder.Coverage.block(v)

    # ---- a market's end ------------------------------------------------------------------------------
    def _settle(self, s: int) -> None:
        for ticker, e in list(self.live.items()):
            close_s = e["market"]["close_ts"] // 1000
            if e.get("closing") or s < close_s + AFTER_CLOSE_S:
                continue
            listed = self.series.markets.get(ticker) or {}
            result = listed.get("result") if listed.get("result") in ("yes", "no") else None
            if result is None and s < close_s + self.result_wait_s:
                continue
            e["closing"], e["result"], e["settled_s"] = True, result, s
            e["listed"] = {k: (str(listed[k]) if listed.get(k) is not None else None) for k in ("floor_strike", "expiration_value", "status")}
            run = e["run"]
            if e.get("restarted"):
                self._report(ticker, e, RuntimeError("the process restarted inside this market and the recorded stream was lost"))
            elif self.sim is None:
                self._report(ticker, e, None)
            elif run is None:                                    # no paper pilot (the observe phase, or none could be made): the frozen
                #                                                  reader is still given the stream, with no order, for its view of the book
                self.sim.submit(ticker, self.record[max(0, e["i0"] - self.base):], e["market"], [])
            else:
                run.record = self.record[max(0, e["i0"] - self.base):]
                self.sim.submit(ticker, run.record, e["market"], list(run.orders))

    def _collect(self) -> None:
        for ticker, out in self.sim.done() if self.sim is not None else ():
            e = self.live.get(ticker)
            if e is not None:
                self._report(ticker, e, out)

    def _report(self, ticker: str, e: dict, frozen) -> None:
        m, result = e["market"], e["result"]
        rep = {"run_id": self.run_id, "ticker": ticker, "phase": self.phase, "open_ts": m["open_ts"], "close_ts": m["close_ts"],
               "first_listed_s": e["first_listed_s"], "first_listed_after_its_open": e["listed_after_open"], "note": e["note"],
               "result": result, "result_known": result is not None,
               "result_seen_s_after_close": (e["settled_s"] - m["close_ts"] // 1000) if result is not None else None,
               "listed": e["listed"], "inputs": e["watch"].report()}
        if self.label:
            rep["label"] = self.label
        run, cov = e["run"], e["watch"].coverage
        if run is None:
            if self.phase == "observe":
                rep["what_this_is"] = OBSERVE_NOTE
            rep["qualification"] = qualify.evidence(self.phase, cov, qualify.frozen_book(frozen, cov.expected))
        else:
            note = None
            if isinstance(frozen, Exception):
                note = f"unavailable: {type(frozen).__name__}: {frozen}"
            else:
                run.frozen_sim = lambda *a, _out=frozen: _out
            try:
                r = run.finish(result, actual_label=self.ACTUAL_LABEL, frozen_note=note)
            finally:
                run.paper.ledger.close()
            if self.detail is not None:
                self.detail(ticker, r, run)
            ev = r["qualification_evidence"]
            rep["qualification"] = qualify.evidence(self.phase, cov, qualify.frozen_book(ev["frozen_out"], cov.expected),
                                                    orders=ev["orders"], decisions=ev["decisions"])
            unknown = ev["orders"].get("unavailable", 0) + ev["orders"].get("closed", 0) + ev["orders"].get("unknown", 0)
            known = note is None and not unknown                 # the frozen figure is stated only when every order's outcome is known
            zero = Decimal(0)                                    # a market without an order has no row in the measurement: its sums are zero
            mk = r["measurement"]["by_market"].get(ticker) or {"frozen": zero, "pilot": zero, "frozen_minus_pilot": zero}
            rep.update(model_pin=r["model_pin"], seconds_decided=r["seconds_decided"], orders_decided_by_the_rule=r["orders_decided_by_the_rule"],
                       skips_by_reason=r["skips_by_reason"], safeguard_blocks=len(r["safeguard_blocks"]),
                       safeguard_blocks_by_reason=_tally(b["why"] for b in r["safeguard_blocks"]),
                       safeguard_blocks_by_kind=_tally(b["kind"] for b in r["safeguard_blocks"]),
                       frozen_minus_pilot_by_cause={cause: _per(row) for cause, row in r["measurement"]["frozen_minus_pilot_by_cause"].items()},
                       feed_faults=r["feed_faults"][:5], connection_break_in_market=r.get("connection_break_in_market"), handoff=r.get("handoff"),
                       unhealthy_seconds_in_market=r["unhealthy_seconds_in_market"], frozen_ledger=r["frozen_ledger"],
                       paper_vs_frozen_on_the_same_orders=r["paper_vs_frozen_on_the_same_orders"], paper_stopped=r["paper_stopped"],
                       paper_vs_frozen_fees_on_the_same_orders=r.get("paper_vs_frozen_fees_on_the_same_orders"),
                       frozen=_per(r["measurement"]["frozen"]), pilot=_per(r["measurement"]["pilot"]),
                       frozen_available=note is None, frozen_orders_with_an_unknown_outcome=unknown,
                       frozen_pnl=_s(mk.get("frozen")) if result is not None and known else None,
                       frozen_pnl_of_the_orders_with_a_known_outcome=_s(mk.get("frozen")) if result is not None and note is None else None,
                       pilot_pnl=_s(mk.get("pilot")) if result is not None else None,
                       frozen_minus_pilot_all_causes=_s(mk.get("frozen_minus_pilot")) if result is not None and known else None,
                       cap_effect=_per(r["measurement"]["cap_effect"]) if result is not None and known and r["measurement"]["cap_effect"] else None,
                       paper_ledger=run.paper.ledger.path, disclaimer=measure.DISCLAIMER)
            self._add(rep, r, note is None)
        got = self.core.ask({"op": "contract", "last": 0}) if hasattr(self.core, "ask") else None
        contract = got["contract"] if got is not None and "contract" in got else None
        if self.sealer is not None:
            self.sealer.second_process_failures += isinstance(frozen, Exception)
            self.sealer.market(ticker, rep, contract)
        elif contract is not None:
            self.contract = contract
        self.counts["markets_reported"] += 1
        self.counts["markets_settled" if result is not None else "markets_without_a_result"] += 1
        del self.live[ticker]
        self.reported.add(ticker)
        if len(self.reported) > 5000:
            self.reported = set(sorted(self.reported)[-2500:])
        self.mirror.books.pop(ticker, None)
        self._trim()
        if self.sealer is not None:
            return
        self.finished.append(rep)
        if self.sink is not None:
            self.sink(rep)

    def _add(self, rep: dict, r: dict, has_frozen: bool) -> None:
        t = self.totals
        t["orders_decided_by_the_rule"] += rep["orders_decided_by_the_rule"]
        t["safeguard_blocks"] += rep["safeguard_blocks"]
        for kind, n in rep["safeguard_blocks_by_kind"].items():
            t["safeguard_blocks_by_kind"][kind] = t["safeguard_blocks_by_kind"].get(kind, 0) + n
        t["pilot_orders"] += r["measurement"]["pilot"]["opportunities"]
        if has_frozen:
            t["markets_with_a_frozen_ledger"] += 1
            t["frozen_orders"] += r["measurement"]["frozen"]["opportunities"]
            t["frozen_orders_with_an_unknown_outcome"] += rep["frozen_orders_with_an_unknown_outcome"]
            t["markets_with_a_frozen_order_of_unknown_outcome"] += bool(rep["frozen_orders_with_an_unknown_outcome"])
        if rep["result"] is None:
            return
        day = measure._day(rep["close_ts"] - 1)
        d = self.by_day.setdefault(day, {"frozen": Decimal(0), "pilot": Decimal(0), "markets": 0})
        d["markets"] += 1
        for name in ("frozen", "pilot"):
            if rep.get(f"{name}_pnl") is not None:
                t[name] += Decimal(rep[f"{name}_pnl"])
                d[name] += Decimal(rep[f"{name}_pnl"])

    def _trim(self) -> None:
        """Drop the part of the recorded stream that no market still running, or held back, began before."""
        keep = min([e["i0"] for e in self.live.values()] + [i0 for _, _, i0 in self.held], default=self.base + len(self.record))
        if keep > self.base:
            del self.record[:keep - self.base]
            self.base = keep

    # ---- reporting -----------------------------------------------------------------------------------
    def close(self) -> list[str]:
        """The end of the process: markets still running are not reported (their paper ledgers stay on disk, stopped
        by the restart rule if the run is resumed). Returns their tickers. A blind observation seals what it has of them."""
        left = sorted(self.live)
        for e in self.live.values():
            if e["run"] is not None:
                e["run"].paper.ledger.close()
        if self.sealer is not None:
            self.sealer.cut_short([(t, dict(e["market"], first_listed_s=e["first_listed_s"], first_listed_after_its_open=e["listed_after_open"],
                                            result=e.get("result"), listed=e.get("listed"), inputs=e["watch"].report())) for t, e in sorted(self.live.items())])
        self.live.clear()
        return left

    def report(self) -> dict:
        """What may be read of this run. Of a blind observation: that it is one."""
        return self._whole_report() if self.sealer is None else blind.identity(self)

    def _whole_report(self) -> dict:
        out = dict(run_id=self.run_id, phase=self.phase, series=self.series.series, counts=dict(self.counts),
                   markets_running=sorted(self.live), feed=None if self.last_health is None else dict(ok=self.last_health.ok, reason=self.last_health.reason),
                   strategy_process=dict(fault=self.core.fault, requests_declined=list(getattr(self.core, "refusals", []))[-5:]),
                   contract_check=self.contract, can_send_orders=self.CAN_SEND_ORDERS)
        if self.label:
            out["label"] = self.label
        if self.waiting is not None:
            out["waiting"] = dict(self.waiting, what=WAITING_NOW, markets_held_back=len(self.held))
        if self.phase == "observe":
            out["what_this_is"] = OBSERVE_NOTE
        else:
            t = self.totals
            out["paper"] = dict(orders_decided_by_the_rule=t["orders_decided_by_the_rule"], safeguard_blocks=t["safeguard_blocks"],
                                safeguard_blocks_by_kind=dict(t["safeguard_blocks_by_kind"]),
                                frozen_orders=t["frozen_orders"], pilot_orders=t["pilot_orders"], markets_with_a_frozen_ledger=t["markets_with_a_frozen_ledger"],
                                frozen_orders_with_an_unknown_outcome=t["frozen_orders_with_an_unknown_outcome"],
                                markets_with_a_frozen_order_of_unknown_outcome=t["markets_with_a_frozen_order_of_unknown_outcome"],
                                frozen_pnl=str(t["frozen"]), pilot_pnl=str(t["pilot"]), frozen_minus_pilot_all_causes=str(t["frozen"] - t["pilot"]),
                                sums_cover="the markets with a result; a market with a frozen order of unknown outcome adds no frozen figure",
                                by_day={d: {k: str(v) for k, v in row.items()} for d, row in sorted(self.by_day.items())},
                                disclaimer=measure.DISCLAIMER)
        return out


def _s(v):
    return None if v is None else str(v)


def _per(p: dict) -> dict:
    return {k: (str(v) if isinstance(v, Decimal) else v) for k, v in p.items()}


def _tally(items) -> dict:
    out: dict = {}
    for x in items:
        out[x] = out.get(x, 0) + 1
    return out


def ticks_from_listing(listed: dict) -> TickTable | None:
    """The market's price grid as the listing gives it (`price_ranges`), or None: without one no paper order is priced."""
    ranges = listed.get("price_ranges")
    if not ranges:
        return None
    return TickTable.from_rows([{"start": str(r["start"]), "end": str(r["end"]), "step": str(r["step"])} for r in ranges])


# ----------------------------------------------------------------------------------- putting a run together
class Assembly:
    """A series run with everything attached to it: the pump, its sources, and the parts that feed on them. Building
    one opens nothing: sources start in `pump.run_forever` (or never, in a test that hands the messages in itself)."""

    def __init__(self, run: SeriesRun, p: pump.Pump):
        self.run, self.pump = run, p
        self.subs: dict = {}
        self.builder = self.store = self.backfill = self.ladder = self.quotes = self.ladder_feed = None
        self.coverage = self.ladder_store = self.backcheck = self.ladder_reader = None
        self.options = None                                      # the options adapter, when one is attached (`live_run`: none while disabled)
        self.options_route = None                                # the feed check's route: {"attached": ...}, or None when not asked
        self.evaluator = None                                    # the pilot's evaluator, on a feed owner configured with one
        self.five_pm: fivepm.Policy | None = None
        self.seen = run.after                                    # each `second -> None` whose doing can be seen from outside (`assemble`)
        self.minutes: dict | None = None                         # a blind run's: the spot record's account, as of a second ago (`count_minutes`)
        self.unwritten: Exception | None = None                  # why the last of this run's own files is not on the disk (`live_run`)
        self.status_path: str | None = None
        self._status_s, self._began_ms = 0, run.clock()

    def last_data_ms(self) -> dict:
        """For the watcher: when each source last gave data (while it has given none: when this process began), and nothing of it."""
        return {s: self.run.hub.last.get(s, self._began_ms) for s in self.run.hub.max_silence_ms}

    def status(self) -> dict:
        """What is written and shown of this run. Of a blind observation: the closed list (`blind.facts`)."""
        return self._whole_status() if self.run.sealer is None else blind.facts(self)

    def _whole_status(self) -> dict:
        out = dict(self.run._whole_report(), pump=self.pump.report(), subscriptions={k: v.report() for k, v in self.subs.items()})
        out["last_data_ms"] = self.last_data_ms()
        if self.five_pm is not None:                             # counts only: no study value, no event or strike named
            out["five_pm_exclusion"] = dict(self.five_pm.report(), fifteen_minute_markets_seen_excluded_by_the_series=self.run.series.excluded,
                                            ladder_records_not_held=None if self.ladder is None else self.ladder.protected_records)
        if self.options is not None:
            out["options_input"] = self.options.report()
        if self.options_route is not None:                       # the feed check's route: attached, or why not
            out["options_route"] = dict(self.options_route)
        if self.evaluator is not None:                           # it holds no key and can send nothing; what it has received
            out["pilot_evaluator"] = dict(self.evaluator.snapshot(), counts=dict(self.evaluator.counts), log=list(self.evaluator.log)[-10:])
        if self.builder is not None:
            out["spot_minutes_from_the_stream"] = self.builder.report()
        if self.store is not None:
            out["spot_record"] = self.store.coverage(self.pump.clock.now_ns() // NS)
        if self.backfill is not None:
            out["candle_history"] = self.backfill.report()
        if self.ladder_feed is not None:
            out["hourly_ladder"] = dict(listings=self.ladder.listings, strikes_listed=len(self.ladder.strikes), numbering_breaks=self.ladder_feed.breaks,
                                        connections_that_ended_with_books_held=self.ladder_feed.ended,
                                        errors=self.ladder_feed.errors[-5:], coverage=self.coverage.report(), reader=dict(self.ladder_reader.counts),
                                        record=None if self.ladder_store is None else self.ladder_store.sizes(),
                                        published_candles=None if self.backcheck is None else self.backcheck.report())
        return out

    def count_minutes(self, second: int) -> None:
        """The one slow part of a status (77 ms with 63 days on hand, measured), for the next second's: a blind run writes its
        status before the rule is asked, and this must not make that second's answer late."""
        if self.store is not None and second + 1 - self._status_s >= STATUS_EVERY_S:
            self.minutes = self.store.coverage(second)

    def write_status(self, second: int) -> None:
        if self.status_path is None or second - self._status_s < STATUS_EVERY_S:
            return
        self._status_s = second
        tmp = self.status_path + ".tmp"
        with open(tmp, "w") as fh:
            json.dump(dict(self.status(), at_s=second), fh, default=str)
        os.replace(tmp, self.status_path)


def assemble(run: SeriesRun, clock, *, openers: dict, fetchers: dict, ladder_series: str | None = None, minute_store: store.MinuteStore | None = None,
             earliest_minute_s: int | None = None, earliest_ladder_s: int | None = None, listing_ms: int = 15_000, ladder_listing_ms: int = 60_000, candles_ms: int = 2_000,
             status_path: str | None = None, lag_ms: int = 300, listing_silence_ms: int | None = None,
             ladder_store: ladder.QuoteStore | None = None, ladder_candles_ms: int = 20_000, policy: fivepm.Policy | None = None,
             options: dict | None = None, look_backs: dict | None = None) -> Assembly:
    """Attach the sources of a series run to a pump. `openers` maps a WebSocket source's name to its opener: for the
    three venues the opener itself, for "kalshi" and "kalshi_hourly" a function that is given the list of tickers the
    connection must name when it opens and returns the opener; None in a test that plays the source's thread
    itself. `fetchers` maps "kalshi_rest", "kalshi_hourly_rest", "kalshi_hourly_candles" and "coinbase_candles" to their
    `fetch` (the ones given are attached). Only sources named are attached: a run without a ladder, venues or a spot
    record is a smaller run, and the hub's own silence rules say what is missing. With a `ladder_store` the hourly
    ladder's reads are kept on disk, and with "kalshi_hourly_candles" as well the candles the exchange publishes for
    them are fetched after each market's close, for comparison only. `earliest_minute_s` is the first second whose spot
    candle may be asked for, and `earliest_ladder_s` the first whose hourly strikes' candles may be (None: no bound).

    THE 5 PM POLICY (`fivepm.py`) is attached to every Kalshi source here, always: each of their messages and answers
    passes its screen in the source's own thread before anything else sees it, the subscribers withhold its names,
    the 15-minute series never takes in a market it excludes, and the ladder never holds a protected event. `policy`
    is the one the fetchers were given (the live run's); without one a new one is made for `ladder_series` (KXBTCD
    when none is named), so that a rehearsal of a made-up ladder series is held to it the same way.

    THE OPTIONS INPUT (`options`: the keyword arguments of `deribit.attach`) is attached first, so that a refusal
    leaves nothing attached. DISABLED: `deribit.attach` refuses while `deribit.ENABLED` is False; the one caller that
    passes `options` is `live_run` (`options_inputs`, refused the same way). Without it the hub's options check stays
    unhealthy and every signal is blocked."""
    p = pump.Pump(run, clock, lag_ms=lag_ms)
    a = Assembly(run, p)
    if options is not None:
        a.options = deribit.attach(p, run.hub, **options)
    a.status_path = status_path
    hub, series = run.hub, run.series
    policy = a.five_pm = run.five_pm = policy if policy is not None else fivepm.Policy(ladder_series or fivepm.LADDER_SERIES)
    listing_silence_ms = 4 * listing_ms if listing_silence_ms is None else listing_silence_ms

    # the 15-minute series: its connection's subscriptions follow the listing
    sub = a.subs["kalshi"] = roll.Subscriber(p, "kalshi", sources.KALSHI_MARKET_CHANNELS)
    sub.policy = policy
    sub.close_of = lambda t: (series.markets.get(t) or {}).get("close_s")      # which markets are still open, for fresh books after a break
    series.sub = sub
    levels = {"index": None}

    def on_kalshi(raw, stamp, number):
        sub.on_message(raw, stamp, number)
        v = roll.index_value(raw)
        if v is not None:
            levels["index"] = v

    def made(name, tickers):
        """An opener is made with the list its connection must name when it opens: `openers[name](tickers)`."""
        return openers[name](tickers) if openers.get(name) is not None else None
    p.add_reader("kalshi", made("kalshi", sub.tickers), stream="kalshi", handler=on_kalshi)
    p.screen("kalshi", policy.message)
    hub.checks.append(sub.check)
    p.before_tick.append(lambda s: sub.service(s * 1000))
    if "kalshi_rest" in fetchers:
        p.add_poller("kalshi_rest", fetchers["kalshi_rest"], listing_ms, handler=run.on_listing)
        p.screen("kalshi_rest", policy.series_listing)

        def listing_heard(now_ms: int) -> Health:                # without the listing the next market is never subscribed
            if series.last_ms is None:
                return Health(False, "kalshi_rest: no listing received yet")
            if now_ms - series.last_ms > listing_silence_ms:
                return Health(False, f"kalshi_rest: no listing for {now_ms - series.last_ms} ms")
            return Health(True)
        hub.checks.append(listing_heard)

    # the three venues
    for name in ("coinbase", "kraken", "bitstamp"):
        if name in openers:
            handler = None
            if name == "coinbase" and minute_store is not None:
                a.builder = live.MinuteBuilder()
                handler = a.builder.on_raw
            p.add_reader(name, openers[name], stream=name, handler=handler)

    # the spot record: the minute just ended from the stream, everything else from the venue's candle history
    if minute_store is not None:
        a.store = minute_store
        if a.builder is not None:
            p.before_tick.append(pump.minutes_from(hub, a.builder, minute_store))
        if "coinbase_candles" in fetchers:
            if earliest_minute_s is None:
                raise ValueError("the candle history needs the second it may begin at")
            a.backfill = store.Backfill(minute_store, hub, earliest_s=earliest_minute_s, closed=lambda: () if run.opened is None else run.opened.closed)
            p.add_poller("coinbase_candles", fetchers["coinbase_candles"], candles_ms, handler=a.backfill.on_answer)
            p.before_tick.append(a.backfill.plan)

    # the hourly ladder: its own connection, its own listing, strikes held around the strike and the index
    if ladder_series is not None:
        sub_h = a.subs["kalshi_hourly"] = roll.Subscriber(p, "kalshi_hourly", ("orderbook_delta",), first_id=1000)
        sub_h.policy = policy
        a.ladder = roll.Ladder(ladder_series, sub_h, policy=policy)
        sub_h.close_of = lambda t: (a.ladder.strikes.get(t) or {}).get("close_s")
        a.quotes = live.HourlyQuotes()
        a.ladder_feed = pump.LadderFeed(p, "kalshi_hourly", a.quotes)
        a.ladder_feed.recovery = sub_h                           # a break is recovered on the same connection, not by ending it (D5)
        seen = {"version": -1}

        def on_hourly(raw, stamp, number):
            sub_h.on_message(raw, stamp, number)
            a.ladder_feed(raw, stamp, number)

        def on_ladder_listing(raw, stamp, number=0):
            if protected_names(raw):
                run.counts["listings_unused_because_they_name_the_protected_window"] += 1
                return
            a.ladder.on_listing(raw, stamp, number)
            if a.ladder.version != seen["version"]:              # handed to the rule whole, and only when it changed
                seen["version"] = a.ladder.version
                hub.on_slow("ladder_listing", stamp // MS, markets=a.ladder.listing_rows())

        def follow(second):
            """The strikes to hold. Levels: the strike of each coming market as the listing gives it, the strike the
            strategy process itself used for each market in the last second (the K the rule's window is taken
            around, whatever the listing shows), and the index, near which the next market's strike will fall.
            Hours: those of the coming markets as listed, and of this quarter of an hour and the next one, so that
            the next hour's ladder is held before its first market is listed. All of this only widens what is held."""
            coming = series.coming(second)
            strikes = [float(m["floor_strike"]) for m in coming if m.get("floor_strike") is not None]
            used = [r["strike_from_the_frame"] for r in (getattr(run.core, "rows", None) or {}).values() if r.get("strike_from_the_frame") is not None]
            quarter = -(-(second + 1) // 900) * 900
            a.ladder.update(second, [m["close_s"] for m in coming] + [quarter, quarter + 900], strikes + used + [levels["index"]])
            sub_h.service(second * 1000)
        p.add_reader("kalshi_hourly", made("kalshi_hourly", sub_h.tickers), stream=None, handler=on_hourly)
        p.screen("kalshi_hourly", policy.message)
        hub.checks.append(sub_h.check)
        if "kalshi_hourly_rest" in fetchers:
            p.add_poller("kalshi_hourly_rest", fetchers["kalshi_hourly_rest"], ladder_listing_ms, handler=on_ladder_listing)
            p.screen("kalshi_hourly_rest", policy.ladder_listing)
        a.on_ladder_listing = on_ladder_listing
        a.ladder_store = ladder_store
        if ladder_store is not None:
            ladder_store.policy = policy
        a.coverage = run.ladder = ladder.Coverage(a.ladder, sub_h, store=ladder_store)
        a.ladder_reader = ladder.Reader(hub, a.quotes, a.ladder, coverage=a.coverage, store=ladder_store, feed=a.ladder_feed)
        p.before_tick.append(follow)
        p.before_tick.append(a.ladder_reader)
        if ladder_store is not None:
            a.backcheck = ladder.Backcheck(ladder_store, withheld=lambda first, end: run.opened is not None and run.opened.touches_closed(first, end),
                                           earliest_s=earliest_ladder_s)
            told = run.sink

            def sink(rep):                                       # a market reported: its strikes' published candles are due
                if told is not None:
                    told(rep)
                a.backcheck.closed(rep["ticker"], rep["close_ts"] // 1000, rep.get("result"))
            run.sink = sink
            if "kalshi_hourly_candles" in fetchers:
                p.add_poller("kalshi_hourly_candles", fetchers["kalshi_hourly_candles"], ladder_candles_ms, handler=a.backcheck.on_answer)
                p.screen("kalshi_hourly_candles", policy.candles)
                p.before_tick.append(a.backcheck.plan)
    # the look-backs of every decision, judged from this run's start: the frozen ones (`lookback.REQUIRED`), or a test's
    # own for a synthetic series (`look_backs`), as the evaluator takes them
    run.look_backs = lookback.InputCoverage(hub, ladder=a.ladder_feed, required=look_backs)
    if run.sealer is not None:                                   # a blind observation: what a second leaves to be seen is done at the start of the
        a.seen = [run.sealer.write]                              # next, before the rule is asked. After it, the moment would tell how much it answered
        p.before_tick.insert(0, lambda second: [fn(second) for fn in a.seen])
        run.after.append(a.count_minutes)
        a.count_minutes(clock() // 1000)                         # (for the first status)
    a.seen.append(a.write_status)
    return a


def _attach_evaluator(run, a, cfg: dict, *, core, view, clock, permit, control, verified: bool, state_dir: str, folder: str, fees):
    """The pilot's evaluator on this feed owner, and the publication of what the sender reads."""
    import threading

    from ..strategy_a import client
    from . import evaluator as ev
    from . import pilot_live
    from .backfill import history_evidence
    view = view or (lambda market: client.StrategyA(market, core=core))
    e = ev.Evaluator(core=core, view=view, hub=run.hub, clock=clock, series=run.series, permit=permit, control_ledger=control,
                     parity_verified=verified, state_dir=os.path.join(folder, "evaluator"), fees=fees, ticks_of=ticks_from_listing,
                     socket_path=cfg["socket_path"], ladder_cov=a.coverage, ladder_feed=a.ladder_feed, result_wait_s=run.result_wait_s,
                     permits=run.permits)
    e.on_handover = run.close_paper
    e.held_back = lambda: None if run.waiting is None else WAITING_NOW
    run.evaluator = e
    owner = {"pid": os.getpid(), "boot_id": _boot_id(), "started_ms": clock(), "run_id": permit.run_id}
    busy = {"job": None}

    def job(now_ms: int, snap: dict) -> None:
        try:
            shadow_ev = pilot_live.shadow_evidence(state_dir, now_ms // 1000)
            if e.held_back() is not None:                        # whatever an earlier run's markets show
                shadow_ev = dict(shadow_ev, healthy=False, feed_status=None, blockers=[*(shadow_ev.get("blockers") or []), e.held_back()])
            hist = history_evidence(state_dir, now_ms // 1000)
            ev.publish(cfg["publish_dir"], now_ms=now_ms, owner=owner, evaluator=snap, shadow_ev=shadow_ev, history=hist,
                       control_path=os.path.join(state_dir, "control.db"))
        except Exception as err:  # noqa: BLE001 - evidence not published is no evidence: the sender's gate refuses
            e.log.append({"ts": now_ms, "what": "publish_failed", "why": f"{type(err).__name__}: {err}"[:200]})

    def publish(second: int) -> None:                            # in the pump's thread: a snapshot, then the files read in another
        if second % ev.PUBLISH_EVERY_S or (busy["job"] is not None and busy["job"].is_alive()):
            return
        busy["job"] = threading.Thread(target=job, args=(clock(), e.snapshot()), name="kt-publish", daemon=True)
        busy["job"].start()
    run.after.append(publish)
    return e


def _boot_id() -> str | None:
    try:
        with open("/proc/sys/kernel/random/boot_id") as fh:
            return fh.read().strip()
    except OSError:
        return None


def reload_minutes(core, minute_store: store.MinuteStore, now_s: int, *, lifted: store.MinuteStore | None = None) -> int:
    """Hand a new strategy process the spot record kept from earlier processes: the last `store.LOAD_DAYS` days, a
    day at a time, as received now. Returns the number of minutes handed over. With `lifted`, the record of the
    warm-up exception in force (`warmup.for_process` gives it only at or after its forward start), its minutes of the
    protected window are handed too, in time order (`warmup.hand_over_rows` refuses them before that start)."""
    from . import warmup
    n = 0
    rows = warmup.hand_over_rows(minute_store, lifted, minute_store.load_from(now_s), now_s // 60 * 60, now_s)
    for i in range(0, len(rows), 1440):
        core.on_event({"source": "minutes", "rows": rows[i:i + 1440], "received_s": now_s})
        n += len(rows[i:i + 1440])
    return n


# ----------------------------------------------------------------------------------- reports on disk
class MarketLog:
    """One line of JSON per market reported, appended and flushed: the record `kt shadow report` reads."""

    def __init__(self, path: str):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        self.path = path

    def __call__(self, rep: dict) -> None:
        with open(self.path, "a") as fh:
            fh.write(json.dumps(rep, default=str, sort_keys=True) + "\n")
            fh.flush()
            os.fsync(fh.fileno())


def read_markets(path: str) -> list[dict]:
    out = []
    if os.path.exists(path):
        with open(path) as fh:
            for line in fh:
                line = line.strip()
                if line:
                    try:
                        out.append(json.loads(line))
                    except ValueError:
                        continue                         # a line cut short by a crash: the market is simply not in the record
    return out


LADDER_COUNTS = ("seconds_the_ladder_read_was_judged", "seconds_the_ladder_read_was_whole", "seconds_with_a_ladder_value_from_a_read_that_was_not_whole",
                 "seconds_the_ladder_read_held_a_strike_in_its_first_minute")
REFUSED = "a subscription command was refused"         # `roll.Subscriber.check`'s reason while a market it refused is still wanted
REFUSAL_COUNTS = ("seconds_blocked_while_a_wanted_market_was_refused", "of_which_the_rule_read_a_refused_strike")


def summarize(markets: list[dict]) -> dict:
    """Totals of a list of market reports, by UTC day of each market's close. Observation reports give counts about
    the inputs; paper reports give the frozen ledger, the capped paper pilot and the difference between them from all
    causes, in dollars, and apart from it the cap effect (the decisions the caps blocked, `measure.cap_effect`). Markets
    without a result, without a frozen ledger, or with a frozen order whose outcome is unknown (the frozen code could
    not read the book) are counted and left out of the sums they cannot be part of: an unknown is never a zero."""
    if not markets:
        return {"markets": 0}
    phase = markets[-1].get("phase")
    days: dict = {}
    tot = {"markets": 0, "with_a_result": 0, "seconds": 0, "eligible_seconds": 0, "seconds_with_a_value": 0, "seconds_with_a_ladder_value": 0,
           "seconds_with_flow": 0, "seconds_the_feed_was_unhealthy": 0, "first_listed_after_their_open": 0, **{k: 0 for k in LADDER_COUNTS},
           **{k: 0 for k in REFUSAL_COUNTS}}
    paper = {"orders_decided_by_the_rule": 0, "safeguard_blocks": 0, "safeguard_blocks_by_kind": {}, "markets_with_a_frozen_ledger": 0,
             "markets_with_a_frozen_order_of_unknown_outcome": 0, "frozen_orders_with_an_unknown_outcome": 0,
             "markets_reported_without_qualification_evidence": 0,
             "frozen_pnl": Decimal(0), "pilot_pnl": Decimal(0), "pilot_pnl_where_there_is_a_frozen_ledger": Decimal(0), "paper_pilots_stopped": {}}
    causes: dict = {}
    cap = {"unit": "dollars, at the frozen ledger's fills and fees", "decisions_blocked_by_the_caps": 0, "of_those_with_an_unknown_frozen_outcome": 0,
           "dollars": Decimal(0), "markets_where_it_is_stated": 0, "markets_where_it_is_not": 0}
    for m in markets:
        day = measure._day(m["close_ts"] - 1)
        d = days.setdefault(day, {"markets": 0, "with_a_result": 0, "eligible_seconds": 0, "seconds_the_feed_was_unhealthy": 0,
                                  **({"frozen_pnl": Decimal(0), "pilot_pnl": Decimal(0), "orders_decided_by_the_rule": 0} if phase == "paper" else {})})
        inputs = m.get("inputs") or {}
        for bucket in (tot, d):
            bucket["markets"] += 1
            bucket["with_a_result"] += bool(m.get("result_known"))
            bucket["eligible_seconds"] += inputs.get("eligible_seconds", 0)
            bucket["seconds_the_feed_was_unhealthy"] += inputs.get("seconds_the_feed_was_unhealthy", 0)
        for k in ("seconds", "seconds_with_a_value", "seconds_with_a_ladder_value", "seconds_with_flow", *LADDER_COUNTS, *REFUSAL_COUNTS):
            tot[k] += inputs.get(k, 0)
        tot["first_listed_after_their_open"] += bool(m.get("first_listed_after_its_open"))
        if phase != "paper" or "orders_decided_by_the_rule" not in m:
            continue
        paper["orders_decided_by_the_rule"] += m["orders_decided_by_the_rule"]
        d["orders_decided_by_the_rule"] += m["orders_decided_by_the_rule"]
        paper["safeguard_blocks"] += m.get("safeguard_blocks", 0)
        for kind, n in (m.get("safeguard_blocks_by_kind") or {}).items():
            paper["safeguard_blocks_by_kind"][kind] = paper["safeguard_blocks_by_kind"].get(kind, 0) + n
        measure.add_causes(causes, m.get("frozen_minus_pilot_by_cause"))
        unknown = m.get("frozen_orders_with_an_unknown_outcome") or 0
        paper["frozen_orders_with_an_unknown_outcome"] += unknown
        paper["markets_with_a_frozen_order_of_unknown_outcome"] += bool(unknown)
        paper["markets_reported_without_qualification_evidence"] += not isinstance(m.get("qualification"), dict)
        if isinstance(m.get("cap_effect"), dict):                # stated only where every frozen order's outcome is known
            cap["markets_where_it_is_stated"] += 1
            cap["decisions_blocked_by_the_caps"] += m["cap_effect"].get("decisions_blocked_by_the_caps", 0)
            cap["of_those_with_an_unknown_frozen_outcome"] += m["cap_effect"].get("of_those_with_an_unknown_frozen_outcome", 0)
            cap["dollars"] += Decimal(m["cap_effect"].get("dollars", "0"))
        else:
            cap["markets_where_it_is_not"] += 1
        if m.get("paper_stopped"):
            paper["paper_pilots_stopped"][m["paper_stopped"]] = paper["paper_pilots_stopped"].get(m["paper_stopped"], 0) + 1
        if m.get("pilot_pnl") is not None:
            paper["pilot_pnl"] += Decimal(m["pilot_pnl"])
            d["pilot_pnl"] += Decimal(m["pilot_pnl"])
        if m.get("frozen_pnl") is not None:
            paper["markets_with_a_frozen_ledger"] += 1
            paper["frozen_pnl"] += Decimal(m["frozen_pnl"])
            d["frozen_pnl"] += Decimal(m["frozen_pnl"])
            if m.get("pilot_pnl") is not None:
                paper["pilot_pnl_where_there_is_a_frozen_ledger"] += Decimal(m["pilot_pnl"])
    out = dict(phase=phase, run_ids=sorted({m.get("run_id") for m in markets}), first_market=markets[0]["ticker"], last_market=markets[-1]["ticker"],
               totals=tot, by_day={k: {a: (str(b) if isinstance(b, Decimal) else b) for a, b in v.items()} for k, v in sorted(days.items())},
               can_send_orders=False)
    if phase == "paper":
        out["paper"] = {k: (str(v) if isinstance(v, Decimal) else v) for k, v in paper.items()}
        out["paper"]["frozen_minus_pilot_all_causes"] = str(paper["frozen_pnl"] - paper["pilot_pnl_where_there_is_a_frozen_ledger"])
        out["paper"]["cap_effect"] = _per(cap)
        # The same difference by cause, over every market reported: the preliminary safeguards apart from the caps. A
        # market without a frozen ledger adds its decisions and its pilot figure and no frozen figure.
        out["paper"]["frozen_minus_pilot_by_cause"] = {cause: _per(row) for cause, row in sorted(causes.items())}
        out["disclaimer"] = measure.DISCLAIMER
    else:
        out["what_this_is"] = OBSERVE_NOTE
    return out


# ----------------------------------------------------------------------------------- the live assembly
RUN_SOURCES = ("kalshi", "kalshi_rest", "kalshi_hourly", "kalshi_hourly_rest", "kalshi_hourly_candles", "coinbase", "kraken", "bitstamp",
               "coinbase_candles")


def source_check(permit, clock, control_path: str, name: str, uses, permits=()):
    """What every connection and every request of source `name` asks first, in this order: the authorization's window
    still open (`permit.require_live`), the run's permissions (`permits`), then the owner's grant of the source's data
    for `uses` (`guards.grants_hold`, read afresh from the control ledger's file). A refusal raises before anything is opened."""
    subjects = guards.SOURCE_SUBJECTS[name]

    def check():
        permit.require_live(clock())
        guards.grants_hold(control_path, subjects, uses, permits)
    return check


def data_uses(*, phase: str, data_use: str | None, pilot: bool) -> tuple:
    """The data uses a run needs: the diagnostic's alone, or its phase's (and the pilot's, for the pilot's feed owner)."""
    if data_use is not None and data_use != "diagnostic":
        raise ValueError(f"data_use is the feed check's (diagnostic), not {data_use!r}")
    if data_use:
        return ("diagnostic",)
    if phase not in shadow.PHASES:
        raise ValueError(f"no data use for phase {phase!r}")
    return (phase,) + (("pilot",) if pilot else ())


def data_rights_for(control, *, phase: str, data_use: str | None, pilot: bool, options: bool) -> tuple[tuple, list]:
    """(the data uses a run needs, the sources it may attach). A shadow run needs every one of its sources granted for its
    phase's use (and, as the pilot's feed owner, for pilot use too); refused (`guards.DataNotGranted`) otherwise, before
    anything is started, opened or asked. The diagnostic (`data_use="diagnostic"`) attaches the granted subset only; it
    is refused when no source is granted for it. Files only: no request."""
    uses = data_uses(phase=phase, data_use=data_use, pilot=pilot)
    names = RUN_SOURCES + (("deribit",) if options else ())
    gaps = {n: guards.missing_grants(control, guards.SOURCE_SUBJECTS[n], uses) for n in names}
    if data_use:
        attach = [n for n in names if not gaps[n]]
        if not attach:
            raise guards.DataNotGranted("feed check: no source has a data grant for diagnostic use on record (kt data-grant); nothing was opened")
        return uses, attach
    missing = sorted({g for n in names for g in gaps[n]})
    if missing:
        raise guards.DataNotGranted(f"{phase} run: no data right on record (kt data-grant) for " + "; ".join(missing) + "; nothing was started, opened or asked")
    return uses, list(names)


def options_enabled() -> bool:
    """Whether this build may attach the options input: its adapter enabled by a reviewed change AND its host no longer
    blocked. False in this build: `deribit.ENABLED` is False and www.deribit.com is in `sources.BLOCKED_HOSTS`."""
    return bool(deribit.ENABLED) and deribit.HOST not in sources.BLOCKED_HOSTS


def options_record_start(now_ms: int) -> int:
    """The options record's first millisecond for a run that starts at `now_ms`: the first trade the value at the
    current grid time may read (`deribit.lookback`: 24 hours before it), and never a millisecond of the protected
    window (from 30 December 2026 00:00 UTC: `guards.PROTECTED_END_MS`)."""
    return max(guards.PROTECTED_END_MS, deribit.lookback(int(now_ms) // 1000)["first_ms"])


OPTIONS_ROUTE_OFF = ("the options route is off (options_diagnostic.enabled is false in config): the feed check opens nothing of "
                     "the options venue")
OPTIONS_HEALTH_OFF = ("the options health check is off (options_health.enabled is false in config; the feed check's own options "
                      "route does not open it): nothing of the options venue is opened")


def options_route_check(control_path: str, route, use: str = "diagnostic"):
    """One of this engine's two routes to the options venue (`guards.ROUTE_USES`), each DEFAULT OFF and for its own use:
    the feed check's diagnostic (Prompt 24, `[options_diagnostic]`) and the venue's own health check (31T,
    `[options_health]`, `use="health"`). A callable that raises (`deribit.AdapterDisabled`, `guards.DataNotGranted`,
    `guards.NotReleased`) unless, read afresh at that moment, the route is switched on in the configuration
    (`route["enabled"]` is True), the server declares the region it runs in there (`server_region`), and the owner's
    grant of the venue's data for THAT use is on record, unexpired, naming a region that covers the server's
    (`guards.route_holds`, after the diagnostic permission). It stands in for the adapter's lock in that check ONLY: the
    lock itself (`deribit.ENABLED`, the host's block) is untouched, and an observe, paper or pilot run still refuses
    the options input. Nothing moves a diagnostic on to observing or trading."""
    def check():
        if not isinstance(route, dict) or route.get("enabled") is not True:
            raise deribit.AdapterDisabled(OPTIONS_HEALTH_OFF if use == guards.HEALTH_USE else OPTIONS_ROUTE_OFF)
        guards.route_holds(control_path, "deribit", use, str(route.get("server_region") or ""), ("diagnostic",))
    return check


def options_inputs(control_path: str, *, check, now_ms: int, connect=None, get=live.https_get, timeout: float = 10.0, route=None, use: str = "diagnostic",
                   permits=()) -> dict:
    """The keyword arguments of `deribit.attach` for a live run, on this engine's own guarded transports.

    `route` (the settings of `use`'s table) is a diagnostic's own route: its check (`options_route_check`) stands where
    the adapter's lock stands below, before anything is built and at every connection and request, and it is handed to
    `deribit.attach` as its refusal. Only the two diagnostics pass it: `live_run` with `data_use="diagnostic"`, and
    `modes/options_diagnostic.py` (`use="health"`), which attaches this venue alone.

    REFUSED (`deribit.AdapterDisabled`) while the adapter is disabled or its host blocked: here, before anything is
    built, and again at every connection and every request, each of which also passes the gates of every guarded read
    (`live.gates_open`: not under KT_OFFLINE, the authorization's window still open, the run's permissions in force at
    that moment). A history window that touches the protected December window is refused before
    it is asked, by the adapter (`deribit.History`) and again here.

    * The stream: wss://www.deribit.com/ws/api/v2, opened with no header and no message; the adapter sets its
      heartbeat and subscribes to `deribit.CHANNEL` once connected (`OptionFeed.on_connection`).
    * The history and the instrument list: one unauthenticated GET of /api/v2/<method> per request (one attempt, no
      redirect followed, at most 4 MB read: `live.https_get`), paced and capped by the adapter (`MAX_REQUESTS`).
    * The record's start: `options_record_start(now_ms)`.

    UNVERIFIED until observed on the server (docs/OPTIONS_ADAPTER_SPEC.md, section 5c): every path and parameter here,
    read only in search excerpts of the venue's documentation; the unit of iv; whether the venue serves that machine."""
    from urllib.parse import urlencode
    if route is None:
        deribit.refuse_unless_enabled()
        refuse = deribit.refuse_unless_enabled
    else:                                                        # a diagnostic's route: its own check, in the lock's place
        refuse = options_route_check(control_path, route, use)
        refuse()

    def gate():
        refuse()
        return live.gates_open(control_path, check, permits)

    def open_():
        gate()
        c = connect
        if c is None:
            from ..strategy_a.wsclient import WsClient as c
        ws = c(deribit.HOST, deribit.WS_PATH, headers={})
        ws.subscribed = ()
        return ws

    def rest(method: str, history: bool):
        def ask(params: dict):
            if history and deribit.touches_protected(params["start_timestamp"], params["end_timestamp"]):
                raise guards.IsolationError("options history: the window touches the protected December 2026 window; nothing is asked")
            opened = gate()
            if history and opened.touches_closed(int(params["start_timestamp"]) // 1000, -(-int(params["end_timestamp"]) // 1000)):
                raise guards.IsolationError("options history: the window touches a closed interval on record; nothing is asked")
            return get(deribit.HOST, f"/api/v2/{method}?{urlencode(params)}", timeout)
        return ask
    return dict(opener=open_, ask=rest(deribit.HISTORY_METHOD, True), ask_instruments=rest(deribit.INSTRUMENTS_METHOD, False), gate=gate,
                start_ms=options_record_start(now_ms), **({} if route is None else {"refuse": refuse}))


def live_run(*, permit, control_path: str, shadow_ledger, artifacts_dir: str, state_dir: str, api, fees, halt, repo_root: str | None = None,
             clock=None, connect=None, get=live.https_get, core=None, view=None, sim=None, on_ready=None,
             run_class=None, run_kw: dict | None = None, folder: str = "shadow", use: str | None = None, earliest_minute_s: int | None = None,
             evaluator: dict | None = None, evaluator_core=None, evaluator_view=None, data_use: str | None = None,
             options_route: dict | None = None) -> dict:
    """The series run on the real sources: READ-ONLY, for the phase the owner's authorization names and under the permission it needs.

    `evaluator` (`{"socket_path", "publish_dir"}`, the `[pilot]` settings) makes this the feed owner of the pilot as
    well: a second, independent strategy process started for real-money use (refused unless the model is approved for
    it), the pilot's evaluator (`modes/evaluator.py`), handed the same events first, and the evidence the sender reads
    published every `evaluator.PUBLISH_EVERY_S`. It holds no key and sends no order; a paper-phase run only.
    `evaluator_core` and `evaluator_view` stand fakes in, as `core` and `view` do.

    `run_class`, `run_kw`, `folder`, `use` and `earliest_minute_s` are for the armed micro-pilot (`modes/pilot_live.py`),
    which attaches the same sources for one approved market: its run class, the folder its files go to, the approval
    its strategy process must be covered by, and where the candle history may begin when no shadow ledger says. With
    none of them given this is the shadow run, and `api` is all it holds of the exchange.

    NEVER RUN AGAINST A HOST by this engine: no test, CI job, rehearsal or startup path calls it with real transports,
    and every source it attaches refuses on its own unless the run's permissions are in force (`live.opener`,
    `live.listing_fetch`, `live.candle_fetch`), refuses under KT_OFFLINE, and refuses once the authorization's window
    is over. `api` is a `shadow.ReadOnlyApi`: it has no way to write. The options input (Deribit, `options_inputs`)
    is attached by the paper phase, which refuses to start while its adapter is disabled (as in this build), and by the
    observe phase only once it is enabled; the gates of `kt shadow arm` do not let a paper phase be armed today.

    PERMISSIONS (`permissions.py`): the run stands on the owner's permission for what it is (a diagnostic, a blind or a
    visible observation, visible paper, and as the pilot's feed owner the pilot too), asked at every connection and
    request and every second by the run: one that ends, is revoked or enters a closed interval ends the run.

    DATA RIGHTS (`guards.DATA_USES`): every source's data must be granted by the owner for this run's use, checked at
    every connection and request of that source, read afresh from the control ledger's file, and every second by the
    run (`data_rights_for`). An observe run needs the observe use, a paper run the paper use and, as the pilot's feed
    owner, the pilot use as well. A shadow run starts only when every source it attaches is granted; the feed check
    (`data_use="diagnostic"`) attaches only the sources granted for diagnostic use and none other.

    THE OPTIONS ROUTE (`options_route`, the `[options_diagnostic]` settings): the feed check's alone, refused for any
    other run. With it the options input is attached for the diagnostic when its own check passes
    (`options_route_check`); when it does not, nothing of the venue is attached and the reason is in the status
    (`options_route`). It does not touch the adapter's lock, and no run moves on from it to observing or trading.

    A BLIND OBSERVATION (`permit.blind`, under the permission of that name) is this run and no other of its variants: what it
    records is sealed before anything else is done with it, no market log and no ladder record are kept, no published
    candle is asked for, and the status is `blind.facts` (`modes/blind.py`).

    THE FROZEN READER (`sim`): a second strategy process that is handed each finished market's Kalshi stream as it was
    received. In the paper phase it gives the frozen ledger; in both phases it says, second by second, whether the
    frozen fill code could read the market's book (`worker.book_states`), which a market needs to count
    (`qualify.faults`). The observe phase hands it no order and records no side, limit or profit and loss.

    `connect`, `get`, `core`, `view` and `sim` exist so that a test can stand fakes in their places. Returns the last status
    when `halt` is set; an error of the run (the window over, the strategy process failed) is raised after everything
    has been stopped and closed."""
    from ..importer import REAL_MONEY
    from ..ledger import Ledger
    from ..strategy import approved_pin
    from ..strategy_a import client
    phase, use = permit.phase, use or shadow.PHASES[permit.phase]
    if evaluator is not None and phase != "paper":
        raise shadow.ShadowBlocked("the pilot's evaluator runs in a paper-phase shadow run only")
    clock = clock or pump.SteadyClock()
    pilot = evaluator is not None or use == REAL_MONEY
    uses = data_uses(phase=phase, data_use=data_use, pilot=pilot)
    permits = permissions.for_data(uses, blind=getattr(permit, "blind", False))
    control = Ledger(control_path, readonly=True)
    try:
        opened = permissions.require(control, permits)           # raises NotReleased while the gate is closed
        permit.require_live(clock())
        blinded = blind.key_of(permit) is not None
        if blinded and (run_class is not None or run_kw or folder != "shadow" or use != shadow.PHASES[phase] or earliest_minute_s is not None):
            raise shadow.ShadowBlocked("a blind observation is the observe run as it is, sealed: no other run class, folder or approval")
    except BaseException:
        control.close()
        raise
    verified = shadow.parity_blocker(artifacts_dir, approved_pin(artifacts_dir)) is None
    # The frozen reader of the recorded stream, in a strategy process of its own: the paper phase's frozen ledger, and in
    # both phases the launch criteria's evidence of what the frozen fill code can read of each market's book
    # (`qualify.frozen_book`). The observe phase is given one too, with no order ever handed to it; the feed check is not
    # (it has its own, bounded look: `feed_check`), and neither is a run whose strategy process a test stands in for.
    own_core = core is None
    own_sim = sim is None and (phase == "paper" or (own_core and data_use != "diagnostic"))
    own_ecore = evaluator is not None and evaluator_core is None

    if options_route is not None and (data_use != "diagnostic" or phase != "observe" or evaluator is not None or pilot):
        control.close()
        raise guards.IsolationError("the options route is the feed check's alone: an observe, paper or pilot run never takes it")

    def check_for(name: str):                                    # every connection and every request of `name` asks this first
        return source_check(permit, clock, control_path, name, uses, permits)

    # THE OPTIONS INPUT: the paper phase needs it, and refuses here, before any process is started or anything is
    # connected or asked, while the adapter is disabled (as in this build). The observe phase attaches it only once it
    # is enabled, to record whether it was current every second (`Watch`), which the paper phase's gate reads.
    route_said = options = None
    try:
        if phase == "paper" or options_enabled() or options_route is not None:
            try:
                options = options_inputs(control_path, check=check_for("deribit"), now_ms=clock(), connect=connect, get=get, route=options_route,
                                         permits=permits)
            except (deribit.AdapterDisabled, guards.DataNotGranted) as e:
                if options_route is None:
                    raise                                        # a shadow run's options input refused: the run is refused
                route_said = {"attached": False, "refused": str(e)[:300]}   # the feed check's route: the options left out, nothing else
            else:
                route_said = None if options_route is None else {"attached": True}
        with_options = options is not None
        _uses, attach = data_rights_for(control, phase=phase, data_use=data_use, pilot=pilot, options=with_options)
    except BaseException:
        control.close()
        raise
    if "deribit" not in attach:
        if options is not None and route_said is not None:
            route_said = {"attached": False, "refused": "; ".join(guards.missing_grants(control, ("deribit",), uses))[:300]}
        options = None                                           # the diagnostic, without a grant of the options for it
    minutes = quotes = None
    try:
        if own_core:
            core = client.Core(artifacts_dir, repo_root=repo_root, use=use)
        if own_ecore:
            from ..importer import REAL_MONEY
            evaluator_core = client.Core(artifacts_dir, repo_root=repo_root, use=REAL_MONEY)   # its own process: refused unless approved for real money
        if own_sim:
            worker, _ = client.start_verified(artifacts_dir, repo_root=repo_root, use=use)
            sim = SimThread(worker)
            sim.start()
        folder = os.path.join(state_dir, folder)
        os.makedirs(folder, exist_ok=True)
        series = roll.Series(permit.series)
        hub = live.RawHub(max_silence_ms=live.PILOT_SILENCE_MS, options_required=phase == "paper")
        sealer = blind.Sealer(folder, permit, clock) if blinded else None
        run = (run_class or SeriesRun)(core=core, view=view or (lambda market: client.StrategyA(market, core=core)), hub=hub, clock=clock, series=series,
                                       phase=phase, permit=permit, state_dir=folder if phase == "paper" else None, fees=fees, ticks_of=ticks_from_listing,
                                       control_ledger=control, parity_verified=verified, sim=sim,
                                       sink=None if blinded else MarketLog(os.path.join(folder, f"{permit.run_id}.markets.jsonl")), permits=permits,
                                       **({"sealer": sealer} if blinded else {}), **(run_kw or {}))
        if ("blind" in permits) != (getattr(run, "sealer", None) is not None):          # the run itself is asked, whatever made it
            raise shadow.ShadowBlocked("the permission named blind is for a run that seals what it records, and for no other")
        run.watch_permits, run.opened = True, opened
        run.data_rights = (sorted({s for n in attach for s in guards.SOURCE_SUBJECTS[n]}), uses)
        if route_said is not None and route_said.get("attached"):           # the route's region, with its grant, every second too
            run.route_rights = ("deribit", "diagnostic", str(options_route.get("server_region") or ""))
        minutes = store.MinuteStore(os.path.join(state_dir, "spot-minutes.db"))
        five_pm = fivepm.Policy(shadow.LADDER_SERIES)            # the 5 pm policy: requests built around it, answers filtered by it first
        quotes = None if blinded else ladder.QuoteStore(os.path.join(folder, "ladder.db"), policy=five_pm)   # the rule's ladder value, and results
        earliest = earliest_minute_s if earliest_minute_s is not None or shadow_ledger is None else shadow_ledger.get_meta("candle_history_from_s")
        begins = opened.first_s(clock())                         # earlier minutes are `kt backfill`'s alone, under the history permission
        earliest = begins if earliest is None else int(earliest) if opened.released else max(int(earliest), begins)
        from . import warmup
        # The diagnostic hands the rule NO history, and does not touch the exception: without seven whole days of minutes the
        # rule has no value in any second, so nothing the diagnostic shows, or a fault of it could show, is the rule's.
        diagnostic = data_use == "diagnostic"
        lifted = None if diagnostic else warmup.for_process(state_dir, clock() // 1000, control_path=control_path, starting=True)   # None unless in force and its start has come; its use put on record first
        lift_id = None if lifted is None else lifted.held.run_id
        try:
            now_s = clock() // 1000                              # without the exception, the call is exactly what it always was
            handed = 0 if diagnostic else reload_minutes(core, minutes, now_s) if lifted is None else reload_minutes(core, minutes, now_s, lifted=lifted)
            if evaluator_core is not None:                       # the same record, as of the same second
                e_handed = (reload_minutes(evaluator_core, minutes, now_s) if lifted is None
                            else reload_minutes(evaluator_core, minutes, now_s, lifted=lifted))
                if e_handed != handed:
                    raise SeriesFault("the evaluator's strategy process was handed another spot record than the shadow consumer's")
        finally:
            if lifted is not None:
                lifted.close()
        ladder_query = roll.Ladder(shadow.LADDER_SERIES).query
        holder: dict = {}
        openers = {"kalshi": lambda tickers: live.opener("kalshi", control_path, tickers=tickers, headers=api.ws_headers, connect=connect,
                                                         check=check_for("kalshi"), permits=permits),
                   "kalshi_hourly": lambda tickers: live.opener("kalshi_hourly", control_path, tickers=tickers, headers=api.ws_headers, connect=connect,
                                                                check=check_for("kalshi_hourly"), permits=permits),
                   **{name: live.opener(name, control_path, connect=connect, check=check_for(name), permits=permits)
                      for name in ("coinbase", "kraken", "bitstamp")}}
        fetchers = {"kalshi_rest": live.listing_fetch(control_path, api, lambda: series.query(clock() // 1000), check=check_for("kalshi_rest"),
                                                      policy=five_pm, permits=permits),
                    "kalshi_hourly_rest": live.listing_fetch(control_path, api, lambda: ladder_query(clock() // 1000), check=check_for("kalshi_hourly_rest"),
                                                             pages=True, policy=five_pm, permits=permits),
                    "kalshi_hourly_candles": live.ladder_candle_fetch(control_path, api, lambda: holder["a"].backcheck.request(),
                                                                      check=check_for("kalshi_hourly_candles"), policy=five_pm, permits=permits),
                    "coinbase_candles": live.candle_fetch(control_path, lambda: holder["a"].backfill.request(), earliest_s=earliest, get=get,
                                                          check=check_for("coinbase_candles"), permits=permits, steps_around=True)}
        openers = {n: o for n, o in openers.items() if n in attach}          # a source without its grant is never attached
        fetchers = {n: f for n, f in fetchers.items() if n in attach}
        a = holder["a"] = assemble(run, clock, options=options, openers=openers, fetchers=fetchers, ladder_series=shadow.LADDER_SERIES, minute_store=minutes,
                                   earliest_minute_s=earliest, earliest_ladder_s=None if opened.released else begins,
                                   status_path=os.path.join(folder, "status.json"), ladder_store=quotes, policy=five_pm)
        a.options_route = route_said
        a.spot_minutes_handed_over_at_start = handed
        a.warm_up_exception_at_start = lift_id                   # the approval whose minutes were handed over, or None
        if evaluator is not None:
            a.evaluator = _attach_evaluator(run, a, evaluator, core=evaluator_core, view=evaluator_view, clock=clock, permit=permit, control=control,
                                            verified=verified, state_dir=state_dir, folder=folder, fees=fees)
        if blinded:                                              # nothing is open yet: a log that cannot be written is no beginning
            sealer.start(model_pin=core.MODEL_PIN, wrapper_sha256=client.wrapper_sha256(), spot_minutes_handed_over=handed, parity_verified=verified)
        if on_ready is not None:
            on_ready(a)
        try:
            a.pump.run_forever(halt)
        finally:
            left, a.minutes = run.close(), None
            if blinded:
                sealer.end(a._whole_status, sys.exc_info()[1])
            status = dict(a.status(), **({} if blinded else {"markets_left_unreported": left}), stopped=True)
            tmp = a.status_path + ".tmp"
            try:
                with open(tmp, "w") as fh:
                    json.dump(dict(status, at_s=clock() // 1000), fh, default=str)
                os.replace(tmp, a.status_path)
            except OSError as e:                                 # a full disk never takes the place of what ended the run: a permission
                a.unwritten = e                                  # that closed must still end it for good first (`shadow_run.start`)
            if blinded and sealer.failed:
                a.unwritten = blind_log.SealError("the last of the sealed log could not be written")
        if a.unwritten is not None:
            raise a.unwritten
        return status
    finally:
        if own_sim and sim is not None:
            sim.close()
        if own_core and core is not None:
            core.close()
        if own_ecore and evaluator_core is not None:
            evaluator_core.close()
        if minutes is not None:
            minutes.close()
        if quotes is not None:
            quotes.close()
        control.close()
