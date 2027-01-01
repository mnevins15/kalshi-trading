"""The micro-pilot's live run: ONE owner-approved, not-yet-open KXBTC15M market, from the real sources to the armed
order engine, with the capped paper pilot and the frozen simulation beside it on the same received inputs.

DISABLED. `pilot.enabled` is false in every configuration this build ships, and the gates cannot all be met today
(no permitted options source, no real-money approval of the model, no verified fee rule for the series, the window
sealed). NEVER RUN AGAINST A HOST by this engine: its tests use fake transports and a stand-in exchange, and the
rehearsal below runs on the in-process mock exchange with made-up messages.

One process at a time holds the sources. The pilot's process takes the lock of the read-only shadow run
(`shadow.lock`), so the shadow run is stopped first; the pilot process then reads the same sources itself, fills the
same spot record and prices every second in a strategy process of its own. The three ledgers of the pilot's market
are therefore built in one process from one set of received inputs.

  kt pilot preview   read-only: every gate, the market, the fee rule, the terms; stores a single-use authorization
  kt pilot run       consumes it with its exact phrase and IS the armed pilot until its market is reported. The write
                     permit is made at the last moment before the sources are attached, lives in this process and
                     dies with it. However the process ends the pilot is stopped for good: nothing re-arms, a restart
                     arms nothing, and the pilot's ledger is never used for a second pilot.
  kt pilot report    files only

What the gates read. These are defaults chosen here; the owner may change them (docs/RUNBOOK.md):
  inputs ready, healthy shadow   the paper-phase shadow run's own record: its last HEALTHY_MARKETS reported markets,
                                 the latest closed within HEALTHY_WITHIN_S, each with a result, seen from its open,
                                 every second on a healthy feed, eligible seconds, a frozen ledger, no fault, the
                                 hourly ladder read whole in every second that was judged, and every look-back the rule
                                 reads received unbroken from its first eligible decision through its last (the shadow
                                 run's own `lookback.InputCoverage`; no judgment, no count; owner, Prompt 17)
  the hourly ladder compared     the same markets' ladder reads against the candles the exchange published afterwards
                                 (`<state>/shadow/ladder.db`): the comparison must EXIST for each of them, and no
                                 strike handed to the rule may lack a published candle or a published quote (the
                                 live rows would then not be what research had), and no more than
                                 LADDER_DIFFERENCES_ACCEPTED strikes (0) may have had a quote other than the published
                                 candle's. A comparison that merely EXISTS never qualifies a ladder whose quotes differ:
                                 how much difference is acceptable is the owner's decision, from the measured comparison
  the hand-over                  at most INTERVENING_MAX (1) scheduled quarter-hour between the last of the eight and the
                                 pilot's market (`intervening_since_the_eight`), and every look-back of the market's
                                 decisions received unbroken by the pilot's own process (`lookback.py`: the index's hour,
                                 the ladder's preceding minute, the venues' 30 seconds), at the preview, the run and the arm,
                                 and at every decision (`lookback.InputCoverage`). The process receives its sources only
                                 from its own start and nothing carries the shadow run's over, so the index's hour is never
                                 covered: BLOCKED, the missing hand-over capability reported. The route that covers it is the
                                 feed owner's own evaluator with the isolated sender (`modes/evaluator.py`, `modes/sender.py`)
  safety tests                   `kt safety-check` for the code as it is on disk (`safety.py`)
  account reconciled             no ledger of the state folder unresolved or halted, the balance readable, the market
                                 flat with no resting order
  Stage A, Stage B               the records of `kt prod read-check` of BOTH keys (24 hours, lasting until the market's
                                 close) and of the reconciled real-money check
  the two keys                   `pilot_keys.py`: the read-only data key signs all market data and every read, the
                                 reconciliation and every follow-up included; the execution key signs its own balance
                                 read and this market's orders only. Their binding is proven at the preview, at the arm
                                 and immediately before the market's first order; every later order and every 5 seconds
                                 it is checked locally, without a request

Orders are sent from the thread that decides seconds, one at a time, each with its reads before and after. A second
decided while an order is in flight is decided late; the rule's own safeguard then blocks its signal (more than 300
ms after its second) and the block is recorded. That is an execution effect of this pilot, measured in its report.
"""
from __future__ import annotations

import _thread
import fcntl
import glob
import json
import os
import signal
import threading
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal

from .. import fivepm, guards, keyscope, measure, qualify, reconcile
from .. import ledger as L
from ..fees import FeeScheduleMissing, exchange_terms
from ..importer import REAL_MONEY
from ..strategy_a import ladder, lookback, sources, wsclient
from . import backfill, handoff, pilot, pilot_keys, pilot_recovery, pilot_run, prodcheck, series, shadow, shadow_run

HEALTHY_MARKETS = 8                         # the paper-phase shadow run's last eight reported markets (two hours) must all be clean, and
#                                             they must be eight CONSECUTIVE quarter-hours: a market not reported, one the 5 pm policy
#                                             excludes included, breaks the run, and eight clean ones after it are asked for again. Nor
#                                             may a market the policy excludes lie between the last of them and the pilot's own market
#                                             (`excluded_since_the_eight`): the excluded hour is a break wherever it falls
QUARTER_MS = 900_000
HEALTHY_WITHIN_S = 3600                     # and the latest of them must have closed within the last hour
ENTER_WITHIN_S = 3600                       # how long ago the last minute before the first one missing from the spot record may have ended for the
#                                             paper PROCESS to start WAITING for those missing (owner, 28 December 2026). It lets nothing be
#                                             decided or counted: `entry_inputs`
INTERVENING_MAX = 1                         # scheduled quarter-hours allowed between the last of the eight and the pilot's market, for the
#                                             comparison and the hand-over (owner, 22 December 2026; the initial pilot). With the eighth
#                                             closing at 00:00 and its checks done at 00:02:10, only the market opening at 00:15 can use them
LADDER_DIFFERENCES_ACCEPTED = 0             # strikes handed to the rule whose minute-end quote may differ from the published candle. The live
#                                             ladder REPLACES research's input (candles read a day later), so every difference is a different
#                                             input until the owner, from the measured comparison, says how much is acceptable. A PRELIMINARY
#                                             ENGINEERING SETTING like the two above, not part of the rule; raising it is a reviewed change
DIFFERENT_QUOTES = ("bid differs", "ask differs", "both differ")
READ_ON_S = series.RESULT_WAIT_S + 300      # reading goes on this long after the market's close: its result, then its report
WATCH_EVERY_S = 5
FOLDER = "pilot"
DISABLED = "the pilot is disabled in configuration (pilot.enabled is false); nothing was read from or sent to any exchange"
REHEARSAL_LABEL = ("REHEARSAL of the pilot's live run on the in-process MOCK exchange with MADE-UP messages and the SCRIPTED STAND-IN "
                   "-- not Strategy A, not a market, not real execution")


@dataclass(frozen=True)
class PilotWindow:
    """What the pilot's process may READ and until when: the sources of its one market's series, from the arm until a
    little after the market's close. It is not a permit to send anything; that is the `WritePermit` `pilot.arm` makes."""
    run_id: str
    env: str
    account: str
    ticker: str
    start_ts: int
    end_ts: int
    series: str = pilot.SERIES
    phase: str = "paper"
    five_pm_policy: str | None = None    # the 5 pm policy the owner's preview showed (`fivepm.POLICY`); the run refuses any other

    def require_live(self, now_ms: int, ticker: str | None = None) -> None:
        if not self.start_ts <= now_ms < self.end_ts:
            raise shadow.ShadowBlocked("the pilot's read window is over")
        if ticker is not None and ticker != self.ticker:
            raise shadow.ShadowBlocked("the pilot covers one market only")
        if ticker is not None:
            guards.assert_ticker_allowed(ticker)


class PilotSeriesRun(series.SeriesRun):
    """The series run with ONE market that also has the armed session: the owner-approved one. Every other market the
    listing shows gets nothing at all (no paper pilot, no order, no roll); the strategy process still receives the
    whole series, as it does in the shadow run, because that is the input the rule was registered on."""

    CAN_SEND_ORDERS = True
    ACTUAL_LABEL = "actual"

    def __init__(self, *, ticker: str, actual_for, on_reported=None, actual_label: str | None = None, handoff_for=None, **kw):
        super().__init__(**kw)
        if self.phase != "paper":
            raise ValueError("the pilot's run is a paper-phase run with an actual ledger beside it")
        self.ticker, self.actual_for, self.on_reported = ticker, actual_for, on_reported
        if actual_label:
            self.ACTUAL_LABEL = actual_label
        self.actual = None
        # `(market, hub, clock) -> handoff.Handoff`: the actual orders' last check at the transport (`modes/handoff.py`)
        self.handoff_for, self.handoff = handoff_for, None

    def _paper(self, market: dict, listed: dict):
        if market["ticker"] != self.ticker:
            raise ValueError("not the pilot's market: one owner-approved market, no other and no roll")
        return super()._paper(market, listed)

    def _market_run(self, strategy, market: dict, paper):
        self.actual = self.actual_for(strategy)                  # refuses by raising: the run then ends, and the pilot with it
        if self.handoff_for is not None:
            self.handoff = self.handoff_for(market, self.hub, self.clock)
            self.actual.engine.handoff = self.handoff            # every actual order: checked last at the transport
        return pilot_run.MarketRun(strategy=strategy, market=market, paper=paper, actual=self.actual, clock=self.clock, hub=self.hub,
                                   control_ledger=self.control_ledger, parity_verified=self.parity_verified, shadow_permit=self.permit,
                                   frozen_sim=None, extra_safeguard=self.ladder_block, handoff=self.handoff, permits=self.permits)

    def _report(self, ticker: str, e: dict, frozen) -> None:
        super()._report(ticker, e, frozen)
        if ticker == self.ticker and self.on_reported is not None:
            self.on_reported(self.finished[-1])


# ----------------------------------------------------------------------------------- what the gates read
def _market_faults(m: dict) -> list[str]:
    inputs, out = m.get("inputs") or {}, []
    if not m.get("result_known"):
        out.append("no result was seen")
    if m.get("first_listed_after_its_open") or inputs.get("seen_from_open") is not True:
        out.append("not seen from its open")
    if inputs.get("seconds_the_feed_was_unhealthy", 1):
        out.append(f"{inputs.get('seconds_the_feed_was_unhealthy', 'an unknown number of')} second(s) on an unhealthy feed")
    if not inputs.get("eligible_seconds"):
        out.append("no eligible second (the rule did not have complete inputs)")
    judged, whole = inputs.get("seconds_the_ladder_read_was_judged") or 0, inputs.get("seconds_the_ladder_read_was_whole") or 0
    if whole < judged:                             # a record made before the ladder was judged has neither count: no fault from this line
        out.append(f"the hourly ladder was not read whole in {judged - whole} second(s)")
    if m.get("note"):
        out.append(str(m["note"]))
    if m.get("paper_stopped") not in (None, "cap", "expiry"):
        out.append(f"its paper pilot stopped: {m['paper_stopped']}")
    # The launch criteria (owner, Prompt 26; `qualify.py`), from the structured evidence the run wrote: a value in every
    # second the frozen rule schedules, on time, on a whole 63-day history; the options input current; the book readable
    # by the frozen fill code at every scheduled second; no frozen order with an unknown outcome. No sentence is read:
    # a report without that evidence, or with evidence at odds with itself, does not count.
    out += qualify.faults(m, "paper")
    lb = inputs.get("look_backs")                  # the stricter qualification (owner, Prompt 17): no evidence, no count
    if not isinstance(lb, dict):
        out.append("its look-backs were not judged: a market counts toward the eight only with every look-back the rule reads "
                   "received unbroken from its first eligible decision through its last")
    elif lb.get("decision_seconds") and lb.get("with_every_look_back_received") != lb.get("decision_seconds"):
        first = lb.get("first_short") or {}
        out.append(f"{lb['decision_seconds'] - (lb.get('with_every_look_back_received') or 0)} of its {lb['decision_seconds']} decision "
                   f"second(s) from its first eligible decision ({lb.get('first_eligible_s')}) through its last ({lb.get('last_eligible_s')}) "
                   f"lacked a look-back received unbroken, the first at {first.get('second')} ({first.get('why')}): its paper record "
                   "is diagnostic only")
    return out


NOT_WHAT_RESEARCH_HAD = {"no candle published": "no candle published by the exchange",
                         "candle published without a quote": "a candle published without a quote"}


def ladder_evidence(state_dir: str, markets: list[dict]) -> tuple[list[str], dict | None]:
    """(blockers, summary) for the hourly ladder of the markets the gate reads, from the shadow run's own record of it
    (`<state>/shadow/ladder.db`), files only. Asked for: the comparison with the exchange's published candles exists
    for every one of these markets, and every strike handed to the rule had a published candle with a quote. A strike
    with a live row and no published quote is a difference of KIND (the rule here read a row research's data did not
    hold), not of timing, and is not tolerated. Nor is a quote that differs from the published candle, beyond
    `LADDER_DIFFERENCES_ACCEPTED` (none), counting the strikes in their first minute that were given no row where the
    exchange published a quote: a completed comparison is a measurement, not a qualification."""
    path = os.path.join(state_dir, "shadow", "ladder.db")
    if not os.path.exists(path):
        return ["the hourly ladder has no record to compare with the exchange's published candles (shadow/ladder.db is not there)"], None
    try:
        store = ladder.QuoteStore(path, readonly=True)
    except Exception as e:  # noqa: BLE001 - a record that cannot be read is not evidence
        return [f"the hourly ladder's record could not be read ({type(e).__name__})"], None
    try:
        known, why = store.markets(), []
        for m in markets:
            row = known.get(m["ticker"])
            if row is None or not row["answered"] or row["last_answered_s"] is None:
                note = f" ({row['note']})" if row is not None and row["note"] else ""
                why.append(f"{m['ticker']}: its hourly ladder has not been compared with the exchange's published candles{note}")
        rep = ladder.reconcile(store, from_s=min(m["open_ts"] for m in markets) // 1000, to_s=max(m["close_ts"] for m in markets) // 1000, examples=0)
    except Exception as e:  # noqa: BLE001
        return [f"the hourly ladder's record could not be compared ({type(e).__name__})"], None
    finally:
        store.close()
    for kind, said in NOT_WHAT_RESEARCH_HAD.items():
        if rep["strikes"].get(kind):
            why.append(f"hourly ladder: {rep['strikes'][kind]} strike(s) handed to the rule had {said}: the live rows are not what research had")
    differ = sum(rep["strikes"].get(k, 0) for k in DIFFERENT_QUOTES)
    kept_back = sum(n for k, n in rep["strikes_in_their_first_minute_whose_row_was_kept_back"].items() if k.startswith("candle published with a quote"))
    if differ + kept_back > LADDER_DIFFERENCES_ACCEPTED:
        parts = ([f"{differ} of the {rep['strikes_compared']} strike(s) compared had a minute-end quote other than the exchange's published candle"] if differ else []) + (
            [f"{kept_back} strike(s) in their first minute were given no row where the exchange published a quote"] if kept_back else [])
        why.append("hourly ladder: " + "; ".join(parts) + f". {LADDER_DIFFERENCES_ACCEPTED} accepted: a completed comparison does not qualify a ladder "
                   "whose quotes differ, and how much difference is acceptable is the owner's decision (a provisional setting)")
    keys = ("market_minutes", "market_minutes_read_whole", "market_minutes_compared", "market_minutes_with_every_strike_equal",
            "market_minutes_with_the_two_strikes_around_K_equal", "market_minutes_where_the_listing_as_last_seen_gives_other_strikes", "strikes_compared",
            "strikes", "share_of_strikes_equal", "share_of_market_minutes_with_every_strike_equal", "by_state_of_the_live_book",
            "strikes_in_their_first_minute_whose_row_was_kept_back", "when_the_live_book_showed_the_candle", "candles_that_changed_between_fetches")
    return why, {k: rep[k] for k in keys}


def shadow_evidence(state_dir: str, now_s: int) -> dict:
    """What the paper-phase shadow run's own record shows, from files only (`<state>/shadow/<run>.markets.jsonl`).
    `blockers` is None when there is no paper-phase record at all, a list of reasons when there is one and it is not
    clean, and empty when it is; `feed_status` says every input ready only in the last case."""
    try:
        rep = shadow_run.report(state_dir, markets=True)
    except Exception as e:  # noqa: BLE001 - a record that cannot be read is not a record of health
        return dict(healthy=False, blockers=[f"the shadow run's record could not be read ({type(e).__name__})"], feed_status=None, run_id=None, markets_read=0,
                    rules=qualify.RULES)
    rows = [m for m in rep.get("each_market") or [] if m.get("phase") == "paper"]
    if not rows:
        return dict(healthy=False, blockers=None, feed_status=None, run_id=rep.get("run_id"), markets_read=0, rules=qualify.RULES)
    rows.sort(key=lambda m: m["close_ts"])
    last, why = rows[-HEALTHY_MARKETS:], []
    if len(last) < HEALTHY_MARKETS:
        why.append(f"the paper-phase run {rep['run_id']} has reported {len(last)} market(s); {HEALTHY_MARKETS} clean ones in a row are asked for")
    breaks = [b["close_ts"] - a["close_ts"] for a, b in zip(last, last[1:]) if b["close_ts"] - a["close_ts"] != QUARTER_MS]
    if breaks:                                   # no market stands in for one that was not reported: an excluded hour is a gap, not a pass
        why.append(f"the last {len(last)} markets reported are not consecutive quarter-hours ({len(breaks)} break(s), the longest "
                   f"{max(breaks) // 1000} s): a market not reported, one the 5 pm policy excludes included, breaks the run; "
                   f"{HEALTHY_MARKETS} consecutive clean ones are asked for after it")
    age = now_s - last[-1]["close_ts"] // 1000
    if age > HEALTHY_WITHIN_S:
        why.append(f"the last market the paper-phase run reported closed {age} s ago (more than {HEALTHY_WITHIN_S})")
    for m in last:
        bad = _market_faults(m)
        if bad:
            why.append(f"{m['ticker']}: " + "; ".join(bad))
    ladder_why, ladder_rep = ladder_evidence(state_dir, last)
    why += ladder_why
    feed = None
    if not why:
        detail = f"current through the last {HEALTHY_MARKETS} markets of the paper-phase shadow run {rep['run_id']}"
        feed = {name: (True, detail) for name in shadow.INPUTS}
    return dict(healthy=not why, blockers=why, feed_status=feed, run_id=rep["run_id"], markets_read=len(last), last_market=last[-1]["ticker"],
                last_close_ts=last[-1]["close_ts"], hourly_ladder_against_published_candles=ladder_rep, rules=qualify.RULES,
                launch_criteria=[{"market": i + 1, "close_ts": m["close_ts"], "counts": not qualify.faults(m, "paper"),
                                  "evidence": qualify.summary(m.get("qualification"))} for i, m in enumerate(last)])


OPTIONS_NOT_OBSERVED = ("no observed record of the options input: the Deribit adapter is disabled in this build (deribit.ENABLED is "
                        "False and its host blocked), so no shadow run attaches it; a run's own record is counted only once it is "
                        "enabled. Nothing stands in for it, and the realized-variance value is never put in its place")
OPTIONS_ENABLED_NOT_OBSERVED = ("no observed record of the options input: the adapter is enabled, and the shadow runs' records do not "
                                "show it current every second of the last markets. Nothing stands in for it")


def _options_faults(m: dict) -> list[str]:
    """Why a reported market's record does not show the options input current in every second of its life: the hub's
    own verdict, counted per second by the run (`series.Watch`, `RawHub.options_judged`)."""
    inputs = m.get("inputs") or {}
    seconds, judged = inputs.get("seconds") or 0, inputs.get("seconds_the_options_input_was_judged")
    current = inputs.get("seconds_the_options_input_was_current") or 0
    if not seconds or not judged:
        return ["no second's options input was judged"]
    if judged != seconds or current != judged:
        why = sorted((inputs.get("why_the_options_input_was_not_current") or {}).items(), key=lambda kv: -kv[1])[:1]
        return [f"the options input was current in {current} of {seconds} second(s)" + (f" ({why[0][0]})" if why else "")]
    return qualify.faults(m, "observe", only=("options",))    # and in every second the frozen rule schedules (the launch criteria)


def _observed_faults(m: dict) -> list[str]:
    """Why an OBSERVE-phase market's record does not show its inputs whole: the parts of `_market_faults` that are about
    the inputs (no decision, paper order or frozen ledger exists in this phase)."""
    inputs, out = m.get("inputs") or {}, []
    if not m.get("result_known"):
        out.append("no result was seen")
    if m.get("first_listed_after_its_open") or inputs.get("seen_from_open") is not True:
        out.append("not seen from its open")
    if inputs.get("seconds_the_feed_was_unhealthy", 1):
        out.append(f"{inputs.get('seconds_the_feed_was_unhealthy', 'an unknown number of')} second(s) on an unhealthy feed")
    if not inputs.get("seconds_with_a_row"):
        out.append("no second was priced")
    judged, whole = inputs.get("seconds_the_ladder_read_was_judged") or 0, inputs.get("seconds_the_ladder_read_was_whole") or 0
    if not judged or whole < judged:
        out.append(f"the hourly ladder was not read whole in {judged - whole} of {judged} second(s) judged")
    if m.get("note"):
        out.append(str(m["note"]))
    lb = inputs.get("look_backs")
    if not isinstance(lb, dict) or lb.get("seconds_judged", 0) == 0:
        out.append("its look-backs were not judged")
    elif lb.get("decision_seconds") and lb.get("with_every_look_back_received") != lb.get("decision_seconds"):
        out.append(f"{lb['decision_seconds'] - (lb.get('with_every_look_back_received') or 0)} second(s) lacked a look-back received unbroken")
    # The launch criteria (`qualify.py`), from the run's structured evidence, with what an observed market can show: the
    # model's value in every scheduled second on a whole history, and the book readable by the frozen fill code. No
    # order, fill ledger or signal is asked of it. The options input is shown apart (`_options_faults`).
    out += qualify.faults(m, "observe", without=("options",))
    return out


def _reported_markets(state_dir: str) -> list[dict]:
    """Every market any shadow run reported (`<state>/shadow/*.markets.jsonl`), either phase, one report per ticker (the
    latest), oldest close first. Files only. Two runs never overlap (one process holds the lock), and a market a
    restart cut through is not seen from its open, so runs cannot be pieced into a clean run they were not."""
    folder = os.path.join(state_dir, "shadow")
    rows: dict = {}
    for f in sorted(os.listdir(folder)) if os.path.isdir(folder) else []:
        if f.endswith(".markets.jsonl"):
            for m in series.read_markets(os.path.join(folder, f)):
                if m.get("phase") in ("observe", "paper") and isinstance(m.get("close_ts"), int):
                    if m.get("ticker") not in rows or m["close_ts"] >= rows[m["ticker"]]["close_ts"]:
                        rows[m.get("ticker")] = m
    return sorted(rows.values(), key=lambda m: m["close_ts"])


def observed_inputs(state_dir: str, now_s: int) -> dict:
    """The `feed_status` that arming, starting or resuming the PAPER phase of shadow reads (`shadow.readiness`): what
    the shadow runs' own records show of each input, from files only, and what the spot record holds now. Asks nothing
    of any host.

    * Every input but the options and the warm-up: ready only when the last `HEALTHY_MARKETS` markets reported (by any
      shadow run, either phase: the observe phase before the first paper run, the paper run's own after a restart) are
      consecutive quarter-hours, the latest closed within `HEALTHY_WITHIN_S`, each seen from its open, priced, on a
      feed healthy every second, its hourly ladder read whole and its look-backs received unbroken, and the ladder's
      comparison with the exchange's published candles clean (`ladder_evidence`, none accepted). One verdict for all
      of them: the run's health is one check of every source. PROVISIONAL: the same eight as the pilot's gate.
    * The options input: ready only when the adapter is enabled (`series.options_enabled`: never in this build,
      `OPTIONS_NOT_OBSERVED`) and the same markets each show it current in every second of their life, by the hub's own
      verdict (`_options_faults`).
    * The warm-up: ready when the frozen clock's seven-day window is whole now (it has no value before), with the
      warm-up exception's minutes counted only while it is in force and its start has come. The pilot's own gate asks
      for the full 63 days separately (`backfill.history_evidence`).

    The paper phase records decisions and paper orders only; it can never send an order, and this opens nothing for
    the pilot, whose gates read the paper phase's own record. Nothing is decided, reported or counted by a paper run
    before this has answered every input yes; `entry_inputs` only lets its process in earlier."""
    out: dict = {}
    last: list = []
    try:
        rows = _reported_markets(state_dir)
    except Exception as e:  # noqa: BLE001 - a record that cannot be read shows nothing
        rows, why = [], [f"the shadow runs' records could not be read ({type(e).__name__})"]
    else:
        last, why = rows[-HEALTHY_MARKETS:], []
        if len(last) < HEALTHY_MARKETS:
            why.append(f"{len(last)} market(s) reported by shadow runs; {HEALTHY_MARKETS} consecutive whole ones are asked for")
        elif any(b["close_ts"] - a["close_ts"] != QUARTER_MS for a, b in zip(last, last[1:])):
            why.append(f"the last {HEALTHY_MARKETS} reported markets are not consecutive quarter-hours (a market excluded or not reported breaks them)")
        if last and now_s - last[-1]["close_ts"] // 1000 > HEALTHY_WITHIN_S:
            why.append(f"the last reported market closed {now_s - last[-1]['close_ts'] // 1000} s ago (more than {HEALTHY_WITHIN_S})")
        for m in last:
            bad = _observed_faults(m)
            if bad:
                why.append(f"{m.get('ticker')}: " + "; ".join(bad))
        if last and not why:
            why += ladder_evidence(state_dir, last)[0]
    seen = (True, f"shown whole by the last {HEALTHY_MARKETS} markets the shadow runs reported") if not why \
        else (False, "not shown by the shadow runs' records: " + "; ".join(why[:4]) + (f"; and {len(why) - 4} more" if len(why) > 4 else ""))
    for name in shadow.INPUTS:
        if name not in ("options", "warmup"):
            out[name] = seen
    if not series.options_enabled():
        out["options"] = (False, OPTIONS_NOT_OBSERVED)
    else:
        opt = [f"{m.get('ticker')}: " + "; ".join(bad) for m in last for bad in [_options_faults(m)] if bad]
        if why or len(last) < HEALTHY_MARKETS:
            out["options"] = (False, OPTIONS_ENABLED_NOT_OBSERVED + ": the markets' records are not whole (" + "; ".join(why[:2]) + ")")
        elif opt:
            out["options"] = (False, OPTIONS_ENABLED_NOT_OBSERVED + ": " + "; ".join(opt[:4]) + (f"; and {len(opt) - 4} more" if len(opt) > 4 else ""))
        else:
            out["options"] = (True, f"shown current in every second of the last {HEALTHY_MARKETS} markets the shadow runs reported")
    out["warmup"] = _seven_days(state_dir, now_s)
    return out


def entry_inputs(state_dir: str, now_s: int) -> dict:
    """`observed_inputs`, for the steps that only let the paper process IN: its preview, its arm, its start and its
    restart; and for the wait that follows. One answer can differ, the warm-up's, and only when every minute missing
    from the seven-day window belongs to the last hour: every one before them is on record, up to a minute that ended at
    most `ENTER_WITHIN_S` ago (the newest on record, unless one is missing between two that are there). It is then yes
    with a third item, what the process has to wait for: it starts in the WAITING STATE (`series.SeriesRun.hold_back`),
    asks the venue for those minutes as every shadow run does, and begins no market until `observed_inputs`, as it stands,
    answers every input yes (`shadow_run.start`). A minute missing from before is refused here as there."""
    out = observed_inputs(state_dir, now_s)
    if not out["warmup"][0]:
        out["warmup"] = _seven_days(state_dir, now_s, entering=True)
    return out


def _seven_days(state_dir: str, now_s: int, *, entering: bool = False) -> tuple:
    from ..strategy_a import store
    from . import warmup
    path = os.path.join(state_dir, "spot-minutes.db")
    if not os.path.exists(path):
        return (False, "no spot record yet: the observe phase fills it from the venue's history and stream after the release")
    st, lifted = store.MinuteStore(path, readonly=True), warmup.for_process(state_dir, now_s)
    try:
        c = st.coverage(now_s, lifted=lifted)
        whole, lacking, end = c["seven_day_window_whole"], [], now_s // 60 * 60   # completed minutes only: the one in progress is neither read nor missed
        if not whole:                                            # the window's own minutes and the one before them, from either record
            span = (end - (store.WEEK_MIN + 1) * 60, end)
            there_too = None if lifted is None else {*lifted.not_on_record(*span)}
            lacking = [t for t in st.not_on_record(*span) if there_too is None or t in there_too]
    finally:
        st.close()
        if lifted is not None:
            lifted.close()
    if entering and lacking and now_s - lacking[0] <= ENTER_WITHIN_S:
        return (True, f"every minute of the frozen clock's seven-day window is on record up to one that ended {now_s - lacking[0]} s ago (at most "
                      f"{ENTER_WITHIN_S}), and {len(lacking)} since then are missing: enough for the paper process to start WAITING, and for nothing else. "
                      "It asks the venue for those since its permission began (`kt backfill` asks for earlier ones) and begins no market before the "
                      "window is whole and every input is shown ready again",
                dict(on_record_up_to_s=lacking[0], age_s=now_s - lacking[0], minutes_missing=len(lacking)))
    if not whole:
        which = ""
        if lacking:
            first, last, then = (datetime.fromtimestamp(s, tz=timezone.utc).strftime("%Y-%m-%d at %H:%M UTC")
                                 for s in (lacking[0], lacking[-1], lacking[-1] + (store.WEEK_MIN + 2) * 60))
            which = (f". Not on record: {len(lacking)} minute(s), the first beginning {first}, the last {last}. If they never come, it is whole on {then} "
                     "at the earliest")
        return (False, f"the frozen clock's seven-day window is not whole ({c['minutes_in_the_last_seven_days']} of {c['of']} minutes, and the one "
                       f"before them): it has no value yet{which}"
                + (f". The paper process may not start waiting for them either: the last minute before the first missing one ended more than {ENTER_WITHIN_S} s ago"
                   if entering else ""))
    return (True, f"the frozen clock's seven-day window is whole; its seasonal profile rests on {c['whole_days_on_hand']} whole day(s) "
                  f"(the frozen clock reads {c['whole_days_the_clock_reads']}; the pilot's own gate asks for all of them)")


def excluded_since_the_eight(shadow_ev: dict, pilot_close_ms: int | None) -> list[str]:
    """Why the pilot's own market may not follow the eight markets the gate read: a quarter-hour the 5 pm policy
    excludes lies between the last of them and it. The gate reads the last eight REPORTED markets, and before the
    first market after an excluded hour is reported those are the eight before it, consecutive; without this a pilot
    armed in the excluded hour, on the first market after it, would rest on them. The excluded hour breaks the run
    wherever it falls, and eight consecutive clean markets after it are asked for. A count only: no market of the
    excluded hour, and nothing of the protected event, is named. Nothing to say when the shadow gate has no record
    (its own blockers say so) or the market's close is not known (the market check refuses it)."""
    last = shadow_ev.get("last_close_ts")
    if last is None or pilot_close_ms is None:
        return []
    n = len(fivepm.excluded_closes(int(last) // 1000 + 1, int(pilot_close_ms) // 1000 - 1))
    if not n:
        return []
    return [f"the 5 pm policy excludes {n} quarter-hour market(s) between the last of the {HEALTHY_MARKETS} markets the gate read and this "
            f"one: the excluded hour breaks the run, and {HEALTHY_MARKETS} consecutive clean markets after it are asked for"]


def intervening_since_the_eight(shadow_ev: dict, pilot_close_ms: int | None) -> list[str]:
    """Why the pilot's market is too far after the eight markets the gate read: more than `INTERVENING_MAX` scheduled
    quarter-hour markets lie wholly between the last of them and the pilot's market. A later market cannot use them,
    whatever happened in between; eight new ones are asked for. Nothing to say when the shadow gate has no record or
    the market's close is not known (their own checks speak)."""
    last = shadow_ev.get("last_close_ts")
    if last is None or pilot_close_ms is None:
        return []
    between = (int(pilot_close_ms) - QUARTER_MS - int(last)) // QUARTER_MS
    if between <= INTERVENING_MAX:
        return []
    return [f"{between} scheduled quarter-hour market(s) lie between the last of the {HEALTHY_MARKETS} markets the gate read (closed at "
            f"{int(last) // 1000}) and this one; at most {INTERVENING_MAX} may, for the comparison and the hand-over: only a market opening "
            f"by {(int(last) + (INTERVENING_MAX) * QUARTER_MS) // 1000} can use them, and {HEALTHY_MARKETS} new consecutive clean markets are asked for"]


def coverage_blockers(pilot_close_ms: int | None, now_ms: int) -> list[str]:
    """Why the pilot's process cannot have received, unbroken, everything its market's decisions read
    (`lookback.handover_blockers`): it receives its sources only from its own start, which is no earlier than now."""
    if pilot_close_ms is None:
        return []
    close_s = int(pilot_close_ms) // 1000
    return lookback.handover_blockers(close_s - QUARTER_MS // 1000, close_s, -(-int(now_ms) // 1000))


def stage_b_on_record(folder: str) -> bool:
    """Does the Stage B record in `folder` (its prodcheck.db, opened read-only) hold a qualifying proof? A missing or
    unreadable record holds none."""
    path = os.path.join(folder, "prodcheck.db")
    if not (os.path.exists(path) and L.is_ledger(path)):
        return False
    led = L.Ledger(path, readonly=True)
    try:
        return prodcheck.stage_b_passed(led)
    finally:
        led.close()


def evidence(state_dir: str, now_s: int) -> dict:
    """Everything the gates read that needs no network: the shadow record and the Stage B record."""
    ev = shadow_evidence(state_dir, now_s)
    stage_b = stage_b_on_record(state_dir)
    hist = backfill.history_evidence(state_dir, now_s)
    return dict(shadow=ev, history=hist["history"],
                gate_kw=dict(feed_status=ev["feed_status"], shadow_blockers=ev["blockers"], stage_b_passed=stage_b, history_blockers=hist["blockers"]))


def account_blockers(api, state_dir: str, *, read_balance: bool = True) -> list[str]:
    """Why the account does not count as reconciled. Reads only. `read_balance=False`: the caller's next request is
    the execution key's own balance read of the same subaccount (`pilot_keys.prove`), which refuses if the balance
    cannot be read; the balance is then asked once, not twice within the same second (on the Basic tier the balance
    has its own limit of one request a second, and whether it counts per key or per account is not documented)."""
    out = []
    for path in sorted(glob.glob(os.path.join(state_dir, "*.db"))):
        name, led = os.path.basename(path), None
        try:
            if not L.is_ledger(path):
                continue
            led = L.Ledger(path, readonly=True)
            if led.unresolved():
                out.append(f"{name}: {len(led.unresolved())} unresolved order(s)")
            if led.halted():
                out.append(f"{name}: halted ({led.halted()})")
        except Exception as e:  # noqa: BLE001 - a ledger that cannot be read is not a reconciled one
            out.append(f"{name}: could not be read ({type(e).__name__})")
        finally:
            if led is not None:
                led.close()
    if read_balance:
        try:
            api.get_balance()
        except Exception as e:  # noqa: BLE001
            out.append(f"the balance could not be read ({type(e).__name__})")
    return out


def _refuse(blockers: list[str]) -> None:
    if blockers:
        raise pilot.PilotBlocked("pilot blocked:\n  - " + "\n  - ".join(blockers))


# What a late arm means: before the first request, and at the arm itself, where requests were made and the caller ends the authorization.
UNUSED = "Nothing was asked; this authorization stays unused until it expires"
ENDED = "Nothing was armed or sent; this authorization is ended, and a new preview is needed"


def _refuse_late_arm(stored: dict, now_ms: int, then: str = UNUSED) -> None:
    """Too late to arm: less than `pilot.ARM_LEAD_MIN_MS` before the market opens. Asks nothing of the exchange. `then`: what
    it means where it is called."""
    lead = stored["end_ts"] - pilot.MARKET_LIFE_MS - now_ms
    if lead < pilot.ARM_LEAD_MIN_MS:
        raise pilot.PilotBlocked(f"too late to arm: the market opens in {max(lead, 0)} ms, and the arm must begin at least "
                                 f"{pilot.ARM_LEAD_MIN_MS} ms before it (its proof and the first order's each ask the balance, one "
                                 f"request a second; the arm's requests and the sources' openings follow). {then}")


def _offline_gates(control, artifacts_dir: str, ev: dict) -> None:
    """Every gate that needs no network, BEFORE anything connects: while one is unmet nothing here touches a host. The
    account is judged afterwards, from the exchange (`account_blockers`); `pilot.preview` and `pilot.arm` check all
    of it again."""
    _refuse(pilot.gates(control, artifacts_dir, account_reconciled=True, **ev["gate_kw"]))


def _two_keys(state_dir: str, api, kw: dict, *, until_ms: int | None = None) -> dict:
    """The local half of the two keys' binding (`pilot_keys.records`), before any request: a client holding both keys,
    both Stage A records, the pinned identity. Refusals are the pilot's."""
    try:
        return pilot_keys.records(state_dir, api, until_ms=until_ms, **kw)
    except pilot_keys.BindingRefused as e:
        raise pilot.PilotBlocked(f"key binding: {e}") from e


def _prove(api, local: dict, moment: str) -> dict:
    try:
        return pilot_keys.prove(api, local, moment=moment)
    except pilot_keys.BindingRefused as e:
        raise pilot.PilotBlocked(f"key binding: {e}") from e


def _same_as_previewed(stored: dict, local: dict) -> None:
    """Local: the keys on record now are the ones the owner's preview showed (and its approval phrase covers)."""
    shown = stored.get("key_binding") or {}
    if shown.get("binding") != local["binding"] or shown.get("account_identity") != local["account_identity"]:
        raise pilot.PilotBlocked("key binding: the keys, their scopes or locks, or the account's identity are not the ones this preview "
                                 "showed (a key was rotated or re-checked since): preview again")


def _history_from(state_dir: str) -> int | None:
    """Where the candle history may begin: what the owner's observe authorization said, if one is on record."""
    path = os.path.join(state_dir, "shadow.db")
    if not os.path.exists(path) or not L.is_ledger(path):
        return None
    led = L.Ledger(path, readonly=True)
    try:
        v = led.get_meta("candle_history_from_s")
        return None if v is None else int(v)
    finally:
        led.close()


def _openings_seen_by(guard_of, connect=None):
    """The pilot's WebSocket openings, as `live.open_source` makes them. Kalshi's are signed by the data key, and an
    opening Kalshi refuses with 401 or 403 is told to the key guard as any REST answer of either key is: the binding
    is void, the next order is blocked before it is reserved, and the watchdog stops the pilot. The source itself ends
    on that refusal without asking again (`pump`). Another venue's refusal says nothing about either key."""
    make = connect or wsclient.WsClient

    def open_(host, path, headers=None):
        try:
            return make(host, path, headers=headers)
        except wsclient.WsRefused as e:
            guard = guard_of()
            if host == sources.KALSHI_WS_HOST and e.status in (401, 403) and guard is not None:
                guard.saw(keyscope.DATA, "GET", path, e.status)
            raise
    return open_


def _stop(led: L.Ledger, why: str) -> None:
    if not led.get_meta("pilot_stopped"):
        led.set_meta("pilot_stopped", why)                       # durable; never cleared


def _plain(x):
    """JSON cannot hold the ledgers' tuple keys or Decimals: both become text."""
    if isinstance(x, dict):
        return {("|".join(str(p) for p in k) if isinstance(k, tuple) else str(k)): _plain(v) for k, v in x.items()}
    if isinstance(x, (list, tuple)):
        return [_plain(v) for v in x]
    return str(x) if isinstance(x, Decimal) else x


# ----------------------------------------------------------------------------------- preview
def preview(*, state_dir: str, artifacts_dir: str, connect_api, fees, ticker: str, enabled: bool, clock=None) -> dict:
    """`kt pilot preview`: READ-ONLY. Every gate first, without a network; then the account, the market and its fee
    rule from the exchange; then the single-use authorization, bound to this key, subaccount, environment and market."""
    if not enabled:
        raise pilot.PilotBlocked(DISABLED)
    if not ticker.startswith(pilot.SERIES + "-"):
        raise pilot.PilotBlocked(f"the pilot only trades one owner-approved future {pilot.SERIES} market")
    guards.assert_ticker_allowed(ticker)                         # a protected-window market is refused before anything is asked about it
    pilot.refuse_excluded_name(ticker)                           # so is a market the 5 pm policy may exclude, by the time in its name
    kw = {"clock": clock} if clock is not None else {}
    control = L.Ledger(os.path.join(state_dir, "control.db"), **kw)
    led = None
    try:
        ev = evidence(state_dir, control.now() // 1000)
        _offline_gates(control, artifacts_dir, ev)
        api = connect_api()
        local = _two_keys(state_dir, api, kw)                    # both keys and both Stage A records, before any request
        _refuse([f"account: {why}" for why in account_blockers(api, state_dir, read_balance=False)])   # the proof below reads it
        m = api.get_market(ticker)
        if m.close_ts is not None and fivepm.market_excluded(m.close_ts // 1000):
            raise pilot.PilotBlocked(pilot.FIVE_PM_REFUSAL)
        _refuse(excluded_since_the_eight(ev["shadow"], m.close_ts))
        _refuse(intervening_since_the_eight(ev["shadow"], m.close_ts))
        _refuse(coverage_blockers(m.close_ts, control.now()))   # the process that would run it can receive nothing from before now
        try:
            rule = fees.rule_for_market(m, env=api.env, now_ms=control.now(), strict=True)
        except FeeScheduleMissing as e:
            raise pilot.PilotBlocked(f"fee rule: {e}") from e
        if m.close_ts is not None:
            try:
                pilot_keys.lasts_until(local, m.close_ts)        # no order of this market may come after either record expires
            except pilot_keys.BindingRefused as e:
                raise pilot.PilotBlocked(f"key binding: {e}") from e
        _prove(api, local, "preview")                            # the data key's key list, the execution key's own read, the identity
        led = L.Ledger(os.path.join(state_dir, "pilot.db"), **kw)
        extra = dict(
            what_it_does="REAL MONEY. `kt pilot run` with the phrase below arms the pinned rule on this one market: at most one contract per "
                         "qualifying second, immediate-or-cancel at the rule's own limit, held to settlement, until the first cap, fault, "
                         "expiry or the market's close",
            what_it_never_does="roll to another market, resize, exit, reprice, retry, resend, or re-arm after it has stopped or restarted",
            inputs_it_reads=sorted(shadow.INPUTS),               # every one of them must be current, the options input included: no fallback
            the_process="takes the lock of the shadow run (stop the shadow run first), reads the same sources itself and ends when the "
                        "market is reported",
            fee_rule=f"{rule.series} taker {rule.taker_rate} x{rule.multiplier} ({rule.source})",
            fee_schedule_version=fees.version, exchange_fee_model="{} x{} ({})".format(*exchange_terms(m)),
            spot_history=None if ev["history"] is None else
            f"{ev['history']['days_on_hand']} of the {ev['history']['days_the_clock_reads']} whole days the frozen clock reads are on hand "
            f"({ev['history']['first_day']} to {ev['history']['last_day']}); minutes the venue has no candle for: {ev['history']['minutes_the_venue_has_no_candle_for']}",
            key_binding=pilot_keys.shown(local), shadow_evidence=f"{ev['shadow']['markets_read']} markets of {ev['shadow']['run_id']}, to {ev['shadow'].get('last_market')}",
            # the measured comparison, for the owner to judge; any difference beyond LADDER_DIFFERENCES_ACCEPTED (none) is also a blocker
            hourly_ladder_against_published_candles=ev["shadow"].get("hourly_ladder_against_published_candles"))
        p = pilot.preview(api, control, led, artifacts_dir, ticker=ticker, account=api.account, end_ts=m.close_ts, account_reconciled=True,
                          extra=extra, fees=fees, **ev["gate_kw"])
        return p
    finally:
        for x in (led, control):
            if x is not None:
                x.close()


# ----------------------------------------------------------------------------------- the armed process
IN_PROCESS_RETIRED = ("the in-process pilot holds the execution key in the process that reads the feeds; in BTC mode only the isolated "
                      "sender may hold it (`kt pilot run`, started by `sudo kt-pilot-start <run>`: modes/sender.py). This path runs "
                      "only on a test's stand-in feeds, for the tests of its gates, and never consumes a preview made for the sender")


def start(*, state_dir: str, artifacts_dir: str, connect_api, fees, stop_file: str, run_id: str, approval: str, enabled: bool,
          repo_root: str | None = None, notify=None, halt: threading.Event | None = None, signals: bool = True, say=None, **fakes) -> dict:
    """`kt pilot run`: arm the previewed pilot and be it until its market is reported. Every refusal is raised before
    anything connects (`pilot.PilotBlocked`, `guards.NotReleased`, ...). Returns the pilot's report; `ended` says why
    the process ended. `**fakes` goes on to `series.live_run` so that a test can stand fake transports in."""
    if not enabled:
        raise pilot.PilotBlocked(DISABLED)
    if fakes.get("connect") is None or fakes.get("get") is None:   # its feeds are a test's stand-ins, or it does not run
        raise pilot.PilotBlocked(IN_PROCESS_RETIRED)
    notify = notify or (lambda msg: None)
    say = say or (lambda line: print(line, flush=True))
    halt = halt or threading.Event()
    extra_ready = fakes.pop("on_ready", None)
    kw = {"clock": fakes["clock"]} if fakes.get("clock") is not None else {}
    os.makedirs(state_dir, exist_ok=True)
    lock = open(os.path.join(state_dir, "shadow.lock"), "a+")
    control = led = None
    state: dict = {"permit": None, "session": None, "result": None, "rep": None, "why": None, "guard": None, "local": None, "handoff": None}
    try:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise pilot.PilotBlocked("another process holds the sources (the shadow run, or a pilot process): stop it first; one process "
                                     "at a time reads the feeds") from None
        if guards.stop_set(stop_file):
            raise pilot.PilotBlocked("the STOP switch is set: nothing starts while it exists")
        control_path, pilot_path = os.path.join(state_dir, "control.db"), os.path.join(state_dir, "pilot.db")
        if not os.path.exists(pilot_path):
            raise pilot.PilotBlocked("unknown pilot run id: no preview is on record (`kt pilot preview`)")
        control = L.Ledger(control_path, **kw)
        ev = evidence(state_dir, control.now() // 1000)
        _offline_gates(control, artifacts_dir, ev)
        led = L.Ledger(pilot_path, writer=True, **kw)            # the single writer: a second pilot process cannot open it
        if led.intents() or led.get_meta("pilot_stopped") or led.get_meta("pilot_armed"):
            raise pilot.PilotBlocked("this pilot ledger has already been used; budgets never reset and nothing re-arms")
        row = led.db.execute("SELECT * FROM authorizations WHERE run_id=? AND kind=?", (run_id, pilot.KIND)).fetchone()
        if row is None:
            raise pilot.PilotBlocked("unknown pilot run id")
        stored = json.loads(row["preview"])
        if stored.get("rehearsal") or "isolated_sender" in stored or approval.strip() != pilot.phrase(run_id, row["preview_hash"]):
            raise pilot.PilotBlocked("approval does not match this exact preview")
        _refuse_late_arm(stored, led.now())                      # before any request; again at the arm itself
        _refuse(excluded_since_the_eight(ev["shadow"], stored["end_ts"]))     # the market's close, as previewed: before anything connects
        _refuse(intervening_since_the_eight(ev["shadow"], stored["end_ts"]))
        _refuse(coverage_blockers(stored["end_ts"], led.now()))  # this process has received nothing yet
        api = connect_api()
        local = _two_keys(state_dir, api, kw, until_ms=stored["end_ts"])   # both keys, both records: refused before any request
        data = api.data                                          # the only client the sources ever get: the read-only data key
        _same_as_previewed(stored, local)
        try:                                                     # a used, revoked or expired authorization asks nothing of the exchange
            led.authorization_usable(run_id=run_id, kind=pilot.KIND, preview_hash=row["preview_hash"], account=api.account, env=api.env)
        except L.AuthorizationError as e:
            raise pilot.PilotBlocked(str(e)) from e
        _refuse([f"account: {why}" for why in account_blockers(api, state_dir, read_balance=False)])   # the arm's proof reads it
        money = pilot.funded(api, stored.get("exchange_shard"), led.now())     # the market's own shard: it takes orders, the whole cap is on it
        ticker = stored["ticker"]
        window = PilotWindow(run_id, api.env, api.account, ticker, led.now(), stored["end_ts"] + READ_ON_S * 1000,
                             five_pm_policy=(stored.get("five_pm_exclusion") or {}).get("policy"))

        def actual_for(strategy):
            if state["session"] is None:
                want, got = stored.get("model_pin"), getattr(strategy, "pin", None)
                if isinstance(want, dict) and isinstance(got, dict) and got.get("outer_sha256") != want.get("outer_sha256"):
                    raise pilot.PilotBlocked("the strategy process runs another model than the one previewed")
                state["session"] = pilot.session(api, led, fees, state["permit"], stored, stop_file=stop_file, model_pin=strategy.MODEL_PIN,
                                                 required_margin=strategy.required_margin, expected_user_id=state["local"]["user_id"],
                                                 pre_send=state["guard"])
            return state["session"]

        def on_detail(t, r, run):
            if t == ticker:
                state["result"] = r

        def handoff_for(market, hub, clock):
            state["handoff"] = handoff.Handoff(clock=clock, stop_file=stop_file, ledger=led, permit=state["permit"], env=api.env,
                                               account=api.account, ticker=ticker, open_ms=market["open_ts"], close_ms=market["close_ts"],
                                               guard=state["guard"], health=lambda now_ms: hub.status(now_ms), latch=hub.latch)
            return state["handoff"]

        def on_reported(rep):
            state["rep"] = rep
            _stop(led, "market_closed")                          # the market is over: whatever had not stopped the pilot, this does
            state["why"] = state["why"] or "the market was reported"
            halt.set()

        def on_ready(a):
            # ARMED HERE, once: everything local is in place (the strategy process, the spot record, the assembly) and
            # the sources are about to be attached. Every gate is checked again; the two keys' binding is proven again,
            # from the exchange; then the authorization is consumed. A binding that cannot be proven revokes it.
            try:
                _refuse_late_arm(stored, led.now(), ENDED)       # the strategy process and the assembly took their time
                _refuse(coverage_blockers(stored["end_ts"], led.now()))       # and so did the coverage it can still have
            except pilot.PilotBlocked:
                led.revoke_authorizations()                      # nothing was asked of the exchange; a new preview is needed
                raise
            try:
                again = pilot_keys.records(state_dir, api, until_ms=stored["end_ts"], **kw)
                _same_as_previewed(stored, again)
                proof = pilot_keys.prove(api, again, moment="arm")
            except (pilot_keys.BindingRefused, pilot.PilotBlocked) as e:
                led.revoke_authorizations()                      # single use: a new preview proves everything again
                with led.tx():
                    led.journal("key_binding_refused", {"run_id": run_id, "moment": "arm", "why": str(e)[:300]})
                raise pilot.PilotBlocked(f"key binding: {e}".replace("key binding: key binding: ", "key binding: ")) from e
            permit, _ = pilot.arm(api, control, led, artifacts_dir, run_id=run_id, approval=approval, account=api.account,
                                  account_reconciled=True, fees=fees, money=money, **ev["gate_kw"])
            state["permit"], state["local"] = permit, again
            api.bind_permit(permit)
            api.open_write_gate(again["execution"], led.now())   # the execution key's own passing Stage A, within 24 hours

            def journal(kind, payload):
                with led.tx():
                    led.journal(kind, payload)
            state["guard"] = pilot_keys.Guard(api, state_dir, again, journal=journal, **kw)
            journal("key_binding_proven", dict(proof, run_id=run_id))
            led.journal("pilot_process_started", {"run_id": run_id, "ticker": ticker})
            say(json.dumps(dict(pilot_run=run_id, ticker=ticker, armed=True, env=api.env, until_ts=stored["end_ts"], can_send_orders=True), sort_keys=True))

            def watch(second: int) -> None:                      # in the pump's thread, which is this one
                if second % WATCH_EVERY_S:
                    return
                notify("WATCHDOG=1")
                stopped = led.get_meta("pilot_stopped")
                if guards.stop_set(stop_file):
                    _stop(led, "stop_switch")
                    state["why"] = "the STOP switch was set"
                elif stopped in ("disarm", "restart"):           # `kt disarm`, or a service start, from another process
                    state["why"] = f"the pilot was stopped from outside ({stopped})"
                else:
                    try:
                        state["guard"].check()                   # local: both Stage A records, no 401 or 403 seen; no request
                    except pilot_keys.BindingRefused as e:
                        _stop(led, pilot_keys.STOPPED)
                        state["why"] = f"key binding: {e}"[:300]
                if state["why"]:
                    halt.set()
            a.run.after.append(watch)
            state["coverage"] = lookback.InputCoverage(a.run.hub, ladder=a.ladder_feed)
            a.run.hub.checks.append(state["coverage"].check)     # every decision: its look-backs received unbroken, or it is blocked
            notify("READY=1")
            if extra_ready is not None:
                extra_ready(a)

        def on_signal(*_):
            # It interrupts the main thread wherever it is, with the locks it holds, and a lost terminal sends more than one signal:
            # nothing is waited for here. `halt` has a plain lock of its own, so another thread sets it.
            state["why"] = state["why"] or "stopped by a signal"
            _thread.start_new_thread(halt.set, ())
        if signals:
            for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
                try:
                    signal.signal(sig, on_signal)
                except ValueError:                               # not the main thread (tests)
                    pass
        status: dict = {}
        fakes["connect"] = _openings_seen_by(lambda: state["guard"], fakes.get("connect"))
        try:
            status = series.live_run(permit=window, control_path=control_path, shadow_ledger=None, earliest_minute_s=_history_from(state_dir),
                                     artifacts_dir=artifacts_dir, state_dir=state_dir, api=shadow.ReadOnlyApi(data), fees=fees, halt=halt,
                                     repo_root=repo_root, on_ready=on_ready, run_class=PilotSeriesRun, folder=FOLDER, use=REAL_MONEY,
                                     run_kw=dict(ticker=ticker, actual_for=actual_for, on_reported=on_reported, detail=on_detail,
                                                 handoff_for=handoff_for), **fakes)
        except shadow.ShadowBlocked:
            if state["permit"] is None or led.now() < window.end_ts:
                raise                                            # refused for another reason: a fault, not the window's end
            state["why"] = state["why"] or "the pilot's read window is over"
        except BaseException as e:
            if state["permit"] is None:
                raise                                            # nothing was armed: the refusal or fault is the whole answer
            state["why"] = state["why"] or f"fault: {type(e).__name__}: {e}"[:300]
        finally:
            notify("STOPPING=1")
        return _close(state_dir, led, api, state, run_id, ticker, status)
    finally:
        if led is not None and state["permit"] is not None:      # armed, and now over, however it went
            state["permit"].tickers = frozenset()                # the permit in memory covers no market any more
            try:
                _stop(led, "process_ended")
                led.revoke_authorizations()
            except Exception:  # noqa: BLE001 - the STOP switch and `kt recover` are the other locks; the fault itself is what is raised
                pass
        for x in (led, control):
            if x is not None:
                x.close()
        lock.close()


def _close(state_dir: str, led: L.Ledger, api, state: dict, run_id: str, ticker: str, status: dict) -> dict:
    """The end of an armed process: the pilot stopped for good, what it left open named, the report written. An order
    without a final outcome stays as it is, with its reservation: `kt pilot recover` reads the exchange's records later."""
    _stop(led, "fault" if (state["why"] or "").startswith("fault") else "process_ended")
    led.revoke_authorizations()
    notes: list = []
    try:                      # from the ledger itself: an engine that lost its storage for a moment lists nothing any more
        unresolved = [r["intent_id"] for r in led.unresolved()]
    except Exception as e:  # noqa: BLE001 - not known, which is not "none"
        unresolved = None
        notes.append(f"the open orders could not be listed: {type(e).__name__}: {e}"[:300])
        led.halt("the pilot's open orders could not be listed when it ended")
    if unresolved:
        led.halt(f"order(s) without a final outcome: {unresolved}")
        notes.append(f"{len(unresolved)} order(s) without a proven outcome: their whole reservation stays held and their P&L is unknown. "
                     "`pilot recover` shows what the exchange's records prove about them")
    try:
        recon = reconcile.build_report(led, api)
    except Exception as e:  # noqa: BLE001 - the ledger alone still says what was sent and charged
        notes.append(f"the exchange could not be read for the reconciliation report: {type(e).__name__}"[:300])
        recon = reconcile.build_report(led)
    r, rep = state["result"], state["rep"]
    out = dict(run_id=run_id, ticker=ticker, ended=state["why"] or "stopped", pilot_stopped=led.get_meta("pilot_stopped"), halted=led.halted(),
               market_reported=rep is not None, market=rep, unresolved=unresolved, notes=notes,
               orders_sent=len([i for i in led.intents() if i["status"] not in (L.UNSENT,)]), blocked_signals=len(led.blocked()),
               budgets={b["scope"]: dict(cap=b["cap"], charged=b["charged"]) for b in recon["budgets"]},
               reconciled=recon["reconciled"], reconciliation=reconcile.render(recon), ledger=led.path,
               counts=status.get("counts"), feed=status.get("feed"), disclaimer=measure.DISCLAIMER,
               handoff=state["handoff"].summary() if state.get("handoff") is not None else None,
               sender=state.get("sender"))                       # the isolated sender's own timings and connections, if it ran
    if r is not None:
        out.update(measurement=_plain(r["measurement"]), measurement_text=measure.render(r["measurement"]), frozen_ledger=r["frozen_ledger"],
                   paper_stopped=r["paper_stopped"], actual_stopped=r["actual_stopped"], safeguard_blocks=len(r["safeguard_blocks"]),
                   settlement_read_errors=r.get("settlement_read_errors", []), actual=_plain(r["actual"]), paper=_plain(r["paper"]), frozen=_plain(r["frozen"]))
    led.journal("pilot_process_stopped", {"run_id": run_id, "why": out["ended"], "reconciled": out["reconciled"]})
    folder = os.path.join(state_dir, FOLDER)
    os.makedirs(folder, exist_ok=True)
    tmp = os.path.join(folder, f"{run_id}.report.json.tmp")
    with open(tmp, "w") as fh:
        json.dump(out, fh, default=str, sort_keys=True)
    os.replace(tmp, tmp[:-4])
    return out


def report(state_dir: str, run_id: str | None = None) -> dict:
    """`kt pilot report`: the report an armed process wrote at its end (never rewritten), and what its ledger says now:
    the market's totals (no net P&L while an order is unresolved) and any `kt pilot recover --apply` since. Files only."""
    folder = os.path.join(state_dir, FOLDER)
    on_disk = sorted(f[:-len(".report.json")] for f in (os.listdir(folder) if os.path.isdir(folder) else []) if f.endswith(".report.json"))
    out: dict = {"reports_on_disk": on_disk, "pilot_ledger": None}
    path = os.path.join(state_dir, "pilot.db")
    if os.path.exists(path) and L.is_ledger(path):
        led = L.Ledger(path, readonly=True)
        try:
            armed = json.loads(led.get_meta("pilot_armed") or "null")
            out["pilot_ledger"] = dict(armed=armed, stopped=led.get_meta("pilot_stopped"), halted=led.halted(),
                                       unresolved=len(led.unresolved()), orders=len(led.intents()), blocked_signals=len(led.blocked()),
                                       market=_plain(reconcile.ticker_economics(led, armed["ticker"])) if armed else None,
                                       recoveries=pilot_recovery.recoveries(led))
            if run_id is None and armed:
                run_id = armed["run_id"]
        finally:
            led.close()
    if run_id is not None:
        if not all(c.isalnum() or c in "-_" for c in run_id):
            raise ValueError("a run id is letters, digits, '-' and '_'")
        try:
            with open(os.path.join(folder, f"{run_id}.report.json")) as fh:
                out["report"] = json.load(fh)
        except (OSError, ValueError):
            out["report"] = None
            out["note"] = "no report was written for this run: its process did not reach its end (`kt reconcile` reads the ledger)"
    return out


# ----------------------------------------------------------------------------------- the rehearsal, through the runner
def rehearse_standin(state_dir: str, *, n_markets: int = 2, hook=None, script: dict | None = None, setup=None) -> dict:
    """`kt pilot rehearse --through-runner`: the pilot's run as the live process makes it (listing, subscriptions, one
    strategy process, the run class above, the armed session, the report at the market's result), played from a
    made-up scenario with the scripted stand-in and the in-process MOCK exchange. The pilot's market is the first of
    the scenario; the second shows that nothing rolls. `setup`, if given, is handed the mock exchange before the first
    second (a test's faults); `hook` is called before each second with the rehearsal and the second."""
    from ..exchange import MockExchange
    from ..money import TickTable
    from . import series_rehearsal as sr
    from . import standin
    scenario = standin.series_scenario(n_markets)
    ticker = sorted(scenario["markets"])[0]
    close_ts = scenario["markets"][ticker]["close_ns"] // 1_000_000
    core, fees = standin.ScriptedCore(script), sr._rehearsal_fees(standin.SERIES)
    name = "pilot-rehearsal-" + uuid.uuid4().hex[:10]
    os.makedirs(state_dir, exist_ok=True)
    stop_file = os.path.join(state_dir, "STOP")
    state: dict = {"session": None, "result": None, "rep": None, "permit": None, "stored": None, "led": None}

    def actual_for(strategy):
        if state["session"] is None:
            state["session"] = pilot.session(ex, state["led"], fees, state["permit"], state["stored"], stop_file=stop_file,
                                             model_pin=strategy.MODEL_PIN, required_margin=strategy.required_margin)
        return state["session"]

    def on_reported(rep):
        state["rep"] = rep
        _stop(state["led"], "market_closed")

    r = sr.Rehearsal(scenario, core=core, view=lambda market: standin.ScriptedView(market, core), series=standin.SERIES, label=REHEARSAL_LABEL,
                     phase="paper", state_dir=os.path.join(state_dir, name), sim=series.InlineSim(core.worker), fees=fees, ticks=TickTable.linear_cent(),
                     run_id=name, run_class=PilotSeriesRun,
                     run_kw=dict(ticker=ticker, actual_for=actual_for, on_reported=on_reported, actual_label="MOCK exchange (rehearsal) -- not real execution"))
    rule = fees.for_ticker(ticker)
    ex = MockExchange(cash=Decimal("100"), fee_rate=rule.taker_rate * rule.multiplier, clock=r.clock, precision=fees.precision)
    ex.add_market(ticker, ticks=TickTable.linear_cent(), close_ts=close_ts)
    if setup is not None:
        setup(ex)
    led = state["led"] = L.Ledger(os.path.join(state_dir, name + ".db"), writer=True, clock=r.clock)
    try:
        led.set_meta("baseline_cash", ex.get_balance())
        p = pilot.preview(ex, None, led, "artifacts", ticker=ticker, account="mock-account", end_ts=close_ts, rehearsal=True, model_pin=core.MODEL_PIN)
        state["permit"], state["stored"] = pilot.arm(ex, None, led, "artifacts", run_id=p["run_id"], approval=p["approval_phrase"], account="mock-account")
        details: dict = {}
        r.run.detail = lambda t, result, run: details.update({t: result})
        out = r.run_all(hook)
        _stop(led, "process_ended")
        led.revoke_authorizations()
        session = state["session"]
        unresolved = [i["intent_id"] for i in led.unresolved()] if session is None or session.engine.dead else session.engine.unsettled()
        recon = reconcile.build_report(led, ex)
        res = details.get(ticker)
        problems = []
        if state["rep"] is None or res is None:
            problems.append("the pilot's market was not reported")
        else:                                        # from the structured record; the sentence in `frozen_ledger` is for a person
            problems += qualify.frozen_ledger_problems(res.get("frozen_available"), (res.get("qualification_evidence") or {}).get("orders"))
        if not recon["reconciled"]:
            problems.append("the account did not reconcile")
        if unresolved:
            problems.append("unresolved orders")
        others = [m for m in out["markets"] if m["ticker"] != ticker]
        if any(m.get("orders_decided_by_the_rule") is not None for m in others):
            problems.append("a market other than the pilot's was given a pilot")
        return dict(label=REHEARSAL_LABEL, run_id=p["run_id"], ticker=ticker, model_pin=core.MODEL_PIN, ledger_path=led.path,
                    orders_sent_to_the_mock_exchange=ex.create_calls, blocked=[dict(b) for b in led.blocked()],
                    intents=[dict(i) for i in led.intents()], pilot_stopped=led.get_meta("pilot_stopped"), halted=led.halted(),
                    unresolved=unresolved, reconciliation=recon, market=state["rep"], result=res, other_markets=others,
                    budgets={b["scope"]: dict(cap=b["cap"], charged=b["charged"]) for b in recon["budgets"]},
                    counts=out["counts"], problems=problems, how_it_was_played=out["how_it_was_played"])
    finally:
        r.close()
        led.close()
