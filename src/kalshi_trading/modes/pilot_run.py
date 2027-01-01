"""One 15-minute market end to end: raw messages -> Strategy A (isolated process) -> safeguards -> order engine.

The same run serves shadow (paper only: there is no actual engine) and the pilot (an actual engine as well).
Three ledgers on the same decisions and the same received inputs:
  frozen   the uncapped research ledger: the frozen one-second arrival-and-fill code on the recorded Kalshi stream
  paper    the capped pilot with the live caps and safety rules, on an in-process paper exchange that is shown the
           observed book at the registered one-second delay
  actual   what the order engine really did (pilot only). In `Rehearsal` the "exchange" is the in-process MOCK.
Nothing here opens a connection: whoever owns the transports hands the messages in.

A restart is a fault. The record of Kalshi's stream is kept in memory, so the frozen ledger of a market that was
interrupted by a restart is reported as unavailable rather than rebuilt from part of a stream.
"""
from __future__ import annotations

import json
import os
import uuid
from decimal import Decimal

from .. import guards, measure, qualify, reconcile
from ..engine import Engine, Health, WritePermit
from ..exchange import MockExchange
from ..fees import FeeBook, FeeSchedule
from ..ledger import Ledger
from ..live_loop import LiveLoop
from ..money import TickTable, dec
from ..strategy_a import live
from ..strategy_a.client import text_digest
from . import pilot
from .pilot_core import PilotSession

REGISTERED_DELAY_MS = 1000          # the registered one-second arrival: paper only. Live latency is measured, never assumed.
NS_PER_MS = 1_000_000
PRICE_UNIT = Decimal("0.0001")
REHEARSAL_LABEL = "REHEARSAL on the in-process MOCK exchange with the handoff's SYNTHETIC scenario -- not a market, not real execution"


def paper_session(state_dir: str, run_id: str, market: dict, *, clock, fees: FeeBook, ticks: TickTable, model_pin: str,
                  required_margin, stop_file: str) -> PilotSession:
    """The capped PAPER pilot: the real engine, the real caps and the real safety rules on an in-process exchange.
    Reopened after a restart it is stopped, as the live pilot would be."""
    ticker = market["ticker"]
    rule = fees.for_ticker(ticker)                                 # no fee rule: refused before any file is made
    path = os.path.join(state_dir, f"{run_id}-paper.db")
    reopened = os.path.exists(path)
    ledger = Ledger(path, writer=True, clock=clock)
    ex = MockExchange(cash=Decimal("1000000"), fee_rate=rule.taker_rate * rule.multiplier, clock=clock, precision=fees.precision)
    ex.add_market(ticker, ticks=ticks, close_ts=market["close_ts"])
    for f in ledger.fills("ticker=?", (ticker,)):                  # a new process: the paper exchange holds what the ledger says
        ex.external_fill(ticker, f["side"], dec(f["count"]), dec(f["price"]))
    engine = Engine(ledger=ledger, api=ex, mode="replay", account="paper", fees=fees,
                    scopes={f"pilot:{run_id}": pilot.PILOT_TOTAL_CAP, f"market:{ticker}": pilot.PER_MARKET_CAP},
                    permit=WritePermit("mock", "paper", "replay", frozenset([ticker])), stop_file=stop_file, run_id=run_id,
                    model_pin=model_pin)
    s = PilotSession(engine, ticker, expiry_ts=market["close_ts"], required_margin=required_margin)
    if reopened:
        s.stop("restart")
    return s


class FrozenLedger(dict):
    """`{(ticker, decision ms, side): order}` as before, with the frozen reader's own evidence about the market beside
    it: `book`, what the frozen fill code finds at the arrival of an order decided at each scheduled second
    (`worker.book_states`), and `tape`, the frozen tape's counts of the stream it was given. Both are None when the
    strategy process gave none (a stand-in, or a wrapper older than `qualify.RULES`). `text`: how many message texts
    the engine handed over, and whether the strategy process's digest of what ARRIVED there equals the engine's own
    of what it received (`client.text_digest`); `same_as_received` is None when the process gave no digest."""
    book: dict | None = None
    tape: dict | None = None
    text: dict | None = None


def frozen_simulation(strategy, record: list, market: dict, orders: list) -> FrozenLedger:
    """The uncapped research ledger of one market: the frozen one-second arrival-and-fill code, run by the isolated
    strategy process on the stream as it was received. Keys (ticker, decision ms, side).

    The stream goes through the frozen tape whether or not the rule decided an order: how the frozen reader read the
    book at the scheduled seconds is evidence of its own (`qualify.frozen_book`), and no order is made up for it.

    An order the frozen code could not judge because the book was unknown at its arrival has the status "unavailable"
    (or "closed"): its outcome is UNKNOWN. It is never a miss and never a zero (`measure.opp_pnl` gives it no figure)."""
    ticker = market["ticker"]
    req = [[0 if d.side == "yes" else 1, (d.ts - market["open_ts"]) // 1000, int(d.limit / PRICE_UNIT)] for d in orders]
    answer = strategy.worker.request({"op": "simulate", "ws": record, "orders": {ticker: req},
                                      "markets": {ticker: [market["open_ts"] * NS_PER_MS, market["close_ts"] * NS_PER_MS]}}, timeout=1800)
    out = FrozenLedger()
    out.book, out.tape = (answer.get("book") or {}).get(ticker), answer.get("tape")
    mine, theirs = text_digest(e[3] for e in record), answer.get("text")
    out.text = {"messages": mine["messages"],
                "same_as_received": None if not isinstance(theirs, dict) else
                (theirs.get("messages") == mine["messages"] and theirs.get("sha256") == mine["sha256"])}
    for d, f in zip(orders, answer["fills"][ticker], strict=True):
        filled = Decimal(f["got_hundredths"]) / 100
        readable = f["status"] == "ok"
        out[(ticker, d.ts, d.side)] = dict(
            status=("filled" if filled == d.count else ("partial" if filled > 0 else "missed")) if readable else str(f["status"]),
            side=d.side, count=str(d.count),
            limit=str(d.limit), decision_ts=d.ts, filled=str(filled), fee=str(Decimal(f["fee_direct_micro"]) / 1_000_000),
            avg_price=str(Decimal(f["cost_micro"]) / 1_000_000 / filled) if filled else None,
            arrival_ms=f["arrival_ms"], frozen_status=f["status"], flagged=f["flagged"],
            # what the frozen book showed at or inside the limit at the arrival, and how much of it the frozen code
            # counted as already taken by this market's own earlier orders (contracts; None from an older process)
            shown=None if f.get("shown_hundredths") is None else str(Decimal(f["shown_hundredths"]) / 100),
            blocked=None if f.get("blocked_hundredths") is None else str(Decimal(f["blocked_hundredths"]) / 100))
    return out


def _ledger_sentence(n: int, tally: dict) -> str:
    """The frozen ledger in a sentence, for a person. Orders whose outcome the frozen code could not judge are said so:
    a ledger of orders that all met an unreadable book is not an ordinary ledger of misses."""
    unknown = sum(int(tally.get(k) or 0) for k in ("unavailable", "closed", "unknown"))
    return f"{n} orders through the frozen one-second code" + (
        f"; {unknown} of them met a book it could not read: outcome UNKNOWN, not a miss" if unknown else "")


def same_orders(frozen: dict, paper: dict) -> dict:
    """Where the paper exchange and the frozen simulation were given the SAME order and the frozen code could read the
    book: do fill and price agree? A difference here is the paper exchange's approximation of the book at arrival, not
    a cap effect. An order the frozen code met with an unreadable book cannot be compared and is counted apart."""
    both = [k for k in sorted(frozen) if k in paper and paper[k]["status"] in ("filled", "partial", "missed")]
    unknown = [k for k in both if frozen[k].get("frozen_status", "ok") != "ok"]
    both = [k for k in both if frozen[k].get("frozen_status", "ok") == "ok"]
    differ = [k for k in both if dec(frozen[k]["filled"]) != dec(paper[k]["filled"])
              or (frozen[k]["avg_price"] is not None and paper[k]["avg_price"] is not None and dec(frozen[k]["avg_price"]) != dec(paper[k]["avg_price"]))]
    first = None
    if differ:
        k = differ[0]
        first = dict(ticker=k[0], decision_ts=k[1], side=k[2], frozen=(frozen[k]["filled"], frozen[k]["avg_price"]),
                     paper=(paper[k]["filled"], paper[k]["avg_price"]))
    return dict(orders_given_to_both=len(both), identical_fill_and_price=len(both) - len(differ), first_difference=first,
                orders_the_frozen_code_could_not_read=len(unknown))


def same_fees(frozen: dict, paper: dict) -> dict:
    """On the orders both were given and that filled alike in both (`same_orders`): is the fee the same? The frozen
    ledger carries research's fee, a direct member's as the frozen code computes it; the paper exchange charges by the
    account's own schedule and rounding. A difference here is a fee convention. It is not the book, the clock or the
    cap, and it is in the all-cause difference whatever the cap does."""
    both = [k for k in sorted(frozen) if k in paper and paper[k]["status"] in ("filled", "partial") and frozen[k].get("frozen_status", "ok") == "ok"
            and dec(frozen[k]["filled"]) == dec(paper[k]["filled"]) and frozen[k].get("fee") is not None and paper[k].get("fee") is not None
            and not (frozen[k]["avg_price"] is not None and paper[k]["avg_price"] is not None and dec(frozen[k]["avg_price"]) != dec(paper[k]["avg_price"]))]
    differ = [k for k in both if dec(frozen[k]["fee"]) != dec(paper[k]["fee"])]
    first = None
    if differ:
        k = differ[0]
        first = dict(ticker=k[0], decision_ts=k[1], side=k[2], frozen=str(frozen[k]["fee"]), paper=str(paper[k]["fee"]))
    total = lambda ledger: str(sum((dec(ledger[k]["fee"]) for k in both), Decimal(0)))  # noqa: E731
    return dict(orders_filled_alike=len(both), identical_fee=len(both) - len(differ), first_difference=first,
                frozen_fees=total(frozen), paper_fees=total(paper))


class MarketRun:
    def __init__(self, *, strategy, market: dict, paper: PilotSession, clock, actual: PilotSession | None = None, hub=None,
                 control_ledger=None, parity_verified: bool = False, shadow_permit=None, frozen_sim=frozen_simulation,
                 max_decision_lag_ms: int = 300, extra_safeguard=None, handoff=None, live_session=None, permits=()):
        self.strategy, self.market, self.ticker = strategy, market, market["ticker"]
        self.paper, self.actual, self.clock = paper, actual, clock
        if guards.is_crypto_ticker(self.ticker) and actual is None:
            if shadow_permit is None:
                raise guards.IsolationError("a BTC market needs a shadow authorization or an armed pilot")
            shadow_permit.require_live(clock(), self.ticker)
        self.shadow_permit = shadow_permit
        self.hub = hub or live.RawHub()
        self.mirror = live.BookMirror([self.ticker])
        self.record: list = []                    # [recv_ns, wall_ns, connection, raw] of Kalshi's stream: the frozen ledger's input
        self.orders: list = []                    # the rule's own orders on rows research would have had, before any safeguard
        self.queue: list = []                     # paper orders waiting for their registered arrival
        self.taken: dict = {"paper": {}, "actual": {}}
        self.safeguard_blocks: list = []
        self.feed_faults: list = []               # what stopped a session, and the first fault of the market
        self.unhealthy_seconds = 0                # seconds of the market's life decided on an unhealthy feed
        self._gaps_seen = 0
        self.frozen_sim, self.max_decision_lag_ms = frozen_sim, max_decision_lag_ms
        # `decision -> (kind, why) or None`: a safeguard that needs more than the decision itself (the hourly ladder's
        # coverage, kept by the series run). Like every safeguard it can only block, and what it blocks is recorded.
        self.extra_safeguard = extra_safeguard
        # The actual session's last check at the transport (`modes/handoff.py`), told when each second was decided.
        self.handoff = handoff
        # The evaluator's link to the isolated sender (`modes/evaluator.LiveSession`): an eligible decision is offered
        # to it as an instruction; it holds no key and no money. None everywhere else.
        self.live = live_session
        self.break_seen: dict | None = None       # the first connection break inside the market's life (`live.BreakLatch`)
        # LiveLoop keeps its own gates: a BTC ticker needs the run's permissions, the real strategy and verified parity.
        self.loop = LiveLoop(strategy=strategy, sync=self.hub, ticker=self.ticker, sink=self._sink, control_ledger=control_ledger,
                             parity_verified=parity_verified, permits=permits)

    # ---- input ---------------------------------------------------------------------------------
    def on_raw(self, stream: str, raw: str, recv_ns: int, *, conn: int | None = None, wall_ns: int | None = None) -> None:
        self.hub.on_raw(stream, raw, recv_ns, wall_ns, conn)
        if stream == "kalshi":
            e = self.hub.queue[-1]
            self.record.append([e["recv_ns"], e["wall_ns"], e["conn"], raw])
            self.mirror.hold(e["recv_ns"], e["conn"], raw)

    def tick(self, now_ms: int):
        """Call at least once a second, just after the second begins."""
        if self.shadow_permit is not None:
            self.shadow_permit.require_live(now_ms, self.ticker)
        self._paper_arrivals(now_ms - now_ms % 1000)
        for g in self.hub.gaps[self._gaps_seen:]:  # a break in the numbering is a fault even if it is mended within the second
            if self.market["open_ts"] <= g["recv_ms"] < self.market["close_ts"]:
                self._feed_fault(g["recv_ms"], self.hub.gap_text(g))
        self._gaps_seen = len(self.hub.gaps)
        self._breaks()
        d = self.loop.tick(now_ms)
        if d is not None and self.market["open_ts"] <= now_ms < self.market["close_ts"]:
            health = self.loop.record[-1][1]
            if not health.ok:                      # a stale or broken feed inside the market's life is a fault, signal or not
                self.unhealthy_seconds += 1
                self._feed_fault(now_ms, health.reason)
        return d

    def _breaks(self) -> None:
        """A market-data connection that ended inside the market's life, however soon it was mended, is a fault: the
        reader noted it on the hub's latch at that moment, and later healthy seconds do not erase it. Once seen, it
        stays seen for this market (the market's report and the shadow gate read it)."""
        latch = getattr(self.hub, "latch", None)
        if latch is None or self.break_seen is not None:
            return
        b = latch.first_within(self.market["open_ts"], self.market["close_ts"])
        if b is not None:
            self.break_seen = b
            self._feed_fault(b["ts_ms"], f"{b['source']} connection ended inside the market's life ({b['kind']}: {b['why']}); "
                                         "a mended connection does not mend the market")

    def _feed_fault(self, now_ms: int, reason: str) -> None:
        stopped = []
        for which, s in (("paper", self.paper), ("actual", self.actual)):
            if s is not None and not s.stopped:
                s.ledger.halt(f"feed_unhealthy: {reason}")
                s.stop("fault")
                stopped.append(which)
        if self.live is not None and not self.live.stopped:
            self.live.fault(now_ms, f"feed_unhealthy: {reason}")
            stopped.append("live")
        if stopped or not self.feed_faults:
            self.feed_faults.append({"ts": now_ms, "reason": reason, "stopped": stopped})

    # ---- one order decision ----------------------------------------------------------------------
    def _sessions(self):
        return [s for s in (self.paper, self.actual) if s is not None]

    def _show_book(self, session: PilotSession, until_ns: int, which: str) -> None:
        """A MOCK exchange is shown the observed book, less what our own earlier orders took. A real one has its own."""
        ex = session.engine.api
        if not hasattr(ex, "set_book"):
            return
        self.mirror.advance(until_ns)
        asks = self.mirror.asks(self.ticker, self.taken[which])
        ex.set_book(self.ticker, *(asks or ((), ())))

    def _after(self, which: str, session: PilotSession, out) -> None:
        if out is not None and out.intent_id:
            for f in session.ledger.fills("intent_id=?", (out.intent_id,)):
                key = (f["side"], dec(f["price"]))
                self.taken[which][key] = self.taken[which].get(key, Decimal(0)) + dec(f["count"])

    def _sink(self, d, health: Health) -> None:
        now = self.clock()
        if d.features.get("seen_from_open") is not False and not d.features.get("kalshi_hole_in_market"):
            self.orders.append(d)
        self.paper.ledger.put_opportunity("decision", self.paper.engine.run_id, d.ticker, d.ts, d.side, None, d.as_dict())
        _, blocked = live.safeguards(d, now_ms=now, health=Health(True), max_decision_lag_ms=self.max_decision_lag_ms)
        if blocked is None and self.extra_safeguard is not None:
            got = self.extra_safeguard(d)
            if got:
                blocked = {"ts": d.ts, "ticker": d.ticker, "side": d.side, "limit": str(d.limit), "count": str(d.count), "why": got[1], "kind": got[0]}
        if blocked is not None:                    # recorded in every ledger; a late or unusable signal is not a fault
            self.safeguard_blocks.append(blocked)
            for s in self._sessions():
                s.ledger.block(run_id=s.engine.run_id, ticker=d.ticker, side=d.side, decision_ts=d.ts, reason="safeguard", detail=blocked["why"])
            return
        self.queue.append((d, health))
        if self.live is not None:                  # at most an instruction to the sender: never waited for, never repeated
            self.live.offer(d, health, now)
        if self.handoff is not None:               # the decision's own lateness, for the order's last check and its record
            self.handoff.note_decided(d.ts, now)
        if self.actual is not None:                # feed health goes to the engine, which blocks, halts and records
            self._show_book(self.actual, now * NS_PER_MS, "actual")
            self._after("actual", self.actual, self.actual.on_decision(d, health))

    def _paper_arrivals(self, second_ms) -> None:
        due = [x for x in self.queue if x[0].ts + REGISTERED_DELAY_MS <= second_ms]
        self.queue = [x for x in self.queue if x[0].ts + REGISTERED_DELAY_MS > second_ms]
        for d, health in due:
            self._show_book(self.paper, (d.ts + REGISTERED_DELAY_MS) * NS_PER_MS, "paper")
            self._after("paper", self.paper, self.paper.on_decision(d, health))

    # ---- the end of the market -------------------------------------------------------------------
    def finish(self, result: str | None = None, *, actual_label: str = "actual", frozen_note: str | None = None) -> dict:
        """Flush the paper queue, settle what can be settled, write the three ledgers and compare them."""
        self._paper_arrivals(float("inf"))
        run_id = self.paper.engine.run_id
        frozen = None
        if frozen_note is None and self.frozen_sim is not None:
            try:
                frozen = self.frozen_sim(self.strategy, self.record, self.market, self.orders)
            except Exception as e:  # noqa: BLE001 - the measurement must not take the run down
                frozen_note = f"unavailable: {type(e).__name__}: {e}"
        settlement_read_errors = []
        if result is not None:
            for which, s in (("paper", self.paper), ("actual", self.actual)):
                if s is None:
                    continue
                ex = s.engine.api
                try:
                    if hasattr(ex, "settle") and ex.get_settlement(self.ticker) is None:
                        ex.settle(self.ticker, result)           # mock exchanges only; a real one settles itself
                    reconcile.sync_settlements(s.ledger, ex, [self.ticker])
                except Exception as e:  # noqa: BLE001 - a real exchange's read failed: the settlement is read later, read-only
                    settlement_read_errors.append(f"{which}: {type(e).__name__}: {e}"[:200])
        paper = measure.engine_opportunities(self.paper.ledger)
        actual = measure.engine_opportunities(self.actual.ledger) if self.actual is not None else None
        if actual is None and self.live is not None:
            actual = self.live.opportunities()     # as the sender reported them; the sender's own ledger is the record
        led = self.paper.ledger
        led.put_opportunities("decision", run_id, [(d.ticker, d.ts, d.side or "", None, d.as_dict()) for d, _ in self.loop.record])
        led.put_opportunities("frozen_sim", run_id, [(k[0], k[1], k[2], None, o) for k, o in (frozen or {}).items()])
        led.put_opportunities("sim_pilot", run_id, [(k[0], k[1], k[2], o.get("intent_id"), o) for k, o in paper.items()])
        m = measure.compare(frozen or {}, paper, actual, {self.ticker: result}, actual_label=actual_label)
        # Why the frozen ledger and the pilot differ, cause by cause: the safeguards apart from the caps.
        m["frozen_minus_pilot_by_cause"] = measure.by_cause(m["rows"], {(b["ticker"], b["ts"], b["side"]): b["kind"] for b in self.safeguard_blocks},
                                                            has_frozen=frozen is not None)
        m["cap_effect"] = measure.cap_effect(m["frozen_minus_pilot_by_cause"]) if frozen is not None else None
        if frozen is None:                         # no frozen ledger: no difference from it can be stated
            m["frozen_minus_pilot_total"] = None
            for bucket in (m["by_market"], m["by_day"]):
                for v in bucket.values():
                    v["frozen_minus_pilot"] = None
        in_schedule = [d for d, _ in self.loop.record if 0 <= (d.ts - self.market["open_ts"]) // 1000 <= qualify.LAST_SECOND]
        evidence = dict(
            orders=qualify.frozen_orders(frozen, len(self.orders)),
            decisions={"unit": "seconds decided by the paper run", "decided": len(self.loop.record), "on_scheduled_seconds": len(in_schedule),
                       "abstained": sum(1 for d in in_schedule if d.skip is not None), "with_a_side": sum(1 for d in in_schedule if d.skip is None),
                       "orders_given_to_the_frozen_code": len(self.orders),
                       "not_given_because_research_would_have_had_no_row": sum(1 for d, _ in self.loop.record if d.skip is None) - len(self.orders)},
            frozen_out=frozen if frozen is not None else (RuntimeError(frozen_note) if frozen_note else None))
        skips: dict = {}
        for d, _ in self.loop.record:
            if d.skip is not None:
                skips[d.skip] = skips.get(d.skip, 0) + 1
        return dict(run_id=run_id, ticker=self.ticker, result=result, model_pin=self.strategy.MODEL_PIN,
                    seconds_decided=len(self.loop.record), orders_decided_by_the_rule=sum(1 for d, _ in self.loop.record if d.skip is None),
                    skips_by_reason=skips, safeguard_blocks=list(self.safeguard_blocks), feed_faults=list(self.feed_faults),
                    unhealthy_seconds_in_market=self.unhealthy_seconds, numbering_breaks=list(self.hub.gaps),
                    connection_break_in_market=self.break_seen,
                    handoff=self.handoff.summary() if self.handoff is not None else None,
                    live=self.live.summary() if self.live is not None else None,
                    frozen_ledger=frozen_note or _ledger_sentence(len(frozen), evidence["orders"]),   # for a person; no gate reads it
                    frozen_available=frozen is not None, qualification_evidence=evidence,
                    paper_vs_frozen_on_the_same_orders=same_orders(frozen, paper) if frozen is not None else None,
                    paper_vs_frozen_fees_on_the_same_orders=same_fees(frozen, paper) if frozen is not None else None,
                    paper_stopped=self.paper.stopped, actual_stopped=self.actual.stopped if self.actual is not None else None,
                    settlement_read_errors=settlement_read_errors, frozen=frozen or {}, paper=paper, actual=actual, measurement=m)


# ------------------------------------------------------------------------------------------- the rehearsal
class SimClock:
    def __init__(self, t: int = 0):
        self.t = t

    def __call__(self) -> int:
        return self.t


STREAMS = (("kalshi_ws", "kalshi"), ("kalshi_rest", "kalshi_rest"), ("coinbase", "coinbase"), ("kraken", "kraken"), ("bitstamp", "bitstamp"))


def handoff_scenario(artifact_dir: str) -> dict:
    """The SYNTHETIC scenario of the verified handoff (made-up messages; not market data), as plain JSON."""
    fx = os.path.join(artifact_dir, "fixtures")
    with open(os.path.join(fx, "scenario", "input.json")) as fh:
        inp = json.load(fh)
    with open(os.path.join(fx, "scenario", "expected.json")) as fh:
        markets = json.load(fh)["markets"]
    with open(os.path.join(fx, "decision", "expected.json")) as fh:
        grid = json.load(fh)["price_grid"]
    return dict(inp, markets=markets, price_grid=grid)


class Rehearsal:
    """The whole pilot path on a SYNTHETIC scenario with the in-process MOCK exchange standing where the exchange
    would be: preview -> phrase -> arm -> raw messages -> strategy -> safeguards -> engine -> fills -> settlement ->
    reconciliation -> three ledgers. It shows that the parts are connected and that the safety rules hold; it says
    nothing about any market. `crash()` and `restart()` stand in for a process that died and came back."""

    ACCOUNT = "mock-account"

    def __init__(self, scenario: dict, state_dir: str, strategy_factory, *, ticker: str = "SYN15M-A", name: str | None = None,
                 lag_ms: int = 40, fee_rule: FeeSchedule | None = None, membership: str = "direct", artifacts_dir: str = "artifacts",
                 label: str = REHEARSAL_LABEL):
        self.label = label
        if guards.is_crypto_ticker(ticker):
            raise guards.IsolationError("a rehearsal uses a synthetic, non-crypto ticker")
        self.sc, self.state_dir, self.factory, self.ticker = scenario, state_dir, strategy_factory, ticker
        self.artifacts_dir, self.lag_ms = artifacts_dir, lag_ms
        os.makedirs(state_dir, exist_ok=True)
        self.name = name or "rehearsal-" + uuid.uuid4().hex[:10]
        self.stop_file = os.path.join(state_dir, "STOP")
        mk = scenario["markets"][ticker]
        self.market = {"ticker": ticker, "open_ts": mk["open_ns"] // NS_PER_MS, "close_ts": mk["close_ns"] // NS_PER_MS}
        self.result = None if mk.get("yes_won") is None else ("yes" if mk["yes_won"] else "no")
        t0 = scenario["t0_ns"]
        self.events = sorted((t0 + round(at * 1e9), rank, n, stream, conn, raw) for rank, (key, stream) in enumerate(STREAMS)
                             for n, (at, conn, raw) in enumerate(scenario.get(key, [])))
        self.first_s, self.last_s = -(-self.events[0][0] // 10**9), self.events[-1][0] // 10**9
        self.i, self.restarts, self.drop = 0, 0, {}
        self.options_down, self.wall_ahead_ms = False, 0              # faults a test can switch on
        # Every stream of the scenario that the pilot watches for silence (the stand-in has Kalshi's only).
        self.watch = {stream: live.PILOT_SILENCE_MS[stream] for key, stream in STREAMS
                      if stream in live.PILOT_SILENCE_MS and scenario.get(key)}
        if any(f'"{live.INDEX_TYPE}"' in raw for _, _, raw in scenario.get("kalshi_ws", [])):
            self.watch["kalshi_index"] = live.PILOT_SILENCE_MS["kalshi_index"]
        self.clock = SimClock(self.first_s * 1000)
        grid = scenario.get("price_grid")
        self.ticks = (TickTable.from_rows([{"start": Decimal(a) * PRICE_UNIT, "end": Decimal(b) * PRICE_UNIT, "step": Decimal(s) * PRICE_UNIT} for a, b, s in grid])
                      if grid else TickTable.linear_cent())
        rule = fee_rule or FeeSchedule(ticker.split("-")[0], Decimal("0.07"), "synthetic mock schedule (rehearsal)", "n/a")
        self.fees = FeeBook([rule], membership=membership)          # non_direct: balances and fees move in whole cents
        # "The exchange": it outlives every process of the rehearsal, as a real one would.
        self.ex = MockExchange(cash=Decimal("100"), fee_rate=rule.taker_rate * rule.multiplier, clock=self.clock, precision=self.fees.precision)
        self.ex.add_market(ticker, ticks=self.ticks, close_ts=self.market["close_ts"])
        self.baseline_cash = self.ex.get_balance()
        self.strategy = self.ledger = self.run = self.actual = self.paper = None
        self.run_id = self.preview = None

    # ---- a process ---------------------------------------------------------------------------------
    def _strategy(self):
        s = self.factory(self.market)
        for kind, payload in (("minutes", {"rows": self.sc.get("spot_minutes")}), ("ladder_listing", {"markets": self.sc.get("ladder_listing")})):
            if next(iter(payload.values())):
                s.on_event({"source": kind, **payload})
        for rows in (self.sc.get("option_trades") or {}).values():
            s.on_event({"source": "option_trades", "rows": rows})
        for event, rows in (self.sc.get("ladder_candles") or {}).items():
            s.on_event({"source": "ladder_candles", "event": event, "rows": rows})
        return s

    def _market_run(self):
        self.paper = paper_session(self.state_dir, self.run_id, self.market, clock=self.clock, fees=self.fees, ticks=self.ticks,
                                   model_pin=self.strategy.MODEL_PIN, required_margin=self.strategy.required_margin, stop_file=self.stop_file)
        self.run = MarketRun(strategy=self.strategy, market=self.market, paper=self.paper, actual=self.actual, clock=self.clock,
                             hub=live.RawHub(max_silence_ms=self.watch))

    def start(self) -> dict:
        """Preview, the exact phrase, arm: the same single-use authorization a real pilot needs."""
        self.strategy = self._strategy()
        self.ledger = Ledger(os.path.join(self.state_dir, self.name + ".db"), writer=True, clock=self.clock)
        self.ledger.set_meta("baseline_cash", self.baseline_cash)
        self.preview = pilot.preview(self.ex, None, self.ledger, self.artifacts_dir, ticker=self.ticker, account=self.ACCOUNT,
                                     end_ts=self.market["close_ts"], rehearsal=True, model_pin=self.strategy.MODEL_PIN)
        self.run_id = self.preview["run_id"]
        permit, stored = pilot.arm(self.ex, None, self.ledger, self.artifacts_dir, run_id=self.run_id,
                                   approval=self.preview["approval_phrase"], account=self.ACCOUNT)
        self.actual = pilot.session(self.ex, self.ledger, self.fees, permit, stored, stop_file=self.stop_file,
                                    model_pin=self.strategy.MODEL_PIN, required_margin=self.strategy.required_margin)
        self._market_run()
        return self.preview

    def crash(self) -> None:
        """The process dies: nothing is flushed or finished. The files and the exchange stay as they are."""
        if hasattr(self.strategy, "close"):
            self.strategy.close()
        for led in (self.ledger, self.paper.ledger):
            led.close()
        self.strategy = self.ledger = self.run = self.actual = self.paper = None

    def restart(self) -> dict:
        """A new process on the same files: nothing armed, the pilot stopped for good, an open order left as it is."""
        self.restarts += 1
        self.strategy = self._strategy()
        self.ledger = Ledger(os.path.join(self.state_dir, self.name + ".db"), writer=True, clock=self.clock)
        rec = pilot.recover(self.ex, self.ledger, self.fees, account=self.ACCOUNT, stop_file=self.stop_file)
        self.actual = PilotSession(rec["engine"], self.ticker, expiry_ts=self.market["close_ts"], required_margin=self.strategy.required_margin)
        self._market_run()
        return {k: v for k, v in rec.items() if k != "engine"}

    # ---- time --------------------------------------------------------------------------------------
    def step(self, t_s: int):
        """Hand in every message received up to second `t_s`, then decide that second."""
        while self.i < len(self.events) and self.events[self.i][0] <= t_s * 10**9:
            t_ns, _, _, stream, conn, raw = self.events[self.i]
            self.i += 1
            if any(a <= t_ns / 1e9 < b for a, b in self.drop.get(stream, ())):
                continue                                           # a feed interruption: the message never arrives
            if self.run is not None:
                self.run.on_raw(stream, raw, t_ns, conn=conn + 100 * self.restarts, wall_ns=t_ns + self.wall_ahead_ms * NS_PER_MS)
        if self.run is None:
            return None
        self.clock.t = t_s * 1000 + self.lag_ms
        if not self.options_down:
            self.run.hub.options_polled(self.clock.t)              # the options input is part of the scenario, given whole
        return self.run.tick(self.clock.t)

    def run_all(self, hook=None, *, until_s: int | None = None) -> dict:
        for t in range(self.first_s, (until_s if until_s is not None else self.last_s) + 1):
            if hook is not None:
                hook(self, t)
            self.step(t)
        return self.finish()

    def finish(self) -> dict:
        self.clock.t = max(self.clock.t, self.market["close_ts"])
        note = "unavailable: the process restarted inside this market and the recorded stream was lost" if self.restarts else None
        out = self.run.finish(self.result, actual_label="MOCK exchange (rehearsal) -- not real execution", frozen_note=note)
        unresolved = self.actual.engine.unsettled() if not self.actual.engine.dead else ["storage lost"]
        rep = reconcile.build_report(self.ledger, self.ex)
        out.update(label=self.label, restarts=self.restarts, orders_sent_to_the_mock_exchange=self.ex.create_calls,
                   unresolved=unresolved, reconciliation=rep, ledger_path=self.ledger.path, paper_ledger_path=self.paper.ledger.path,
                   budgets={b["scope"]: dict(cap=b["cap"], charged=b["charged"]) for b in rep["budgets"]})
        return out

    def close(self) -> None:
        if self.strategy is not None and hasattr(self.strategy, "close"):
            self.strategy.close()
        for led in (self.ledger, self.paper.ledger if self.paper is not None else None):
            if led is not None:
                led.close()


STANDIN_LABEL = "REHEARSAL on the in-process MOCK exchange with MADE-UP messages and the SCRIPTED STAND-IN -- not Strategy A, not a market"


def rehearse_standin(state_dir: str, *, hook=None) -> dict:
    """`kt pilot rehearse --stand-in`: the same path with the scripted stand-in, where the private handoff is absent."""
    from . import standin
    r = Rehearsal(standin.scenario(), state_dir, standin.ScriptedStrategy, ticker=standin.TICKER, label=STANDIN_LABEL)
    try:
        r.start()
        return r.run_all(hook)
    finally:
        r.close()


def rehearse(artifacts_dir: str, state_dir: str, *, ticker: str = "SYN15M-A", repo_root: str | None = None, hook=None) -> dict:
    """`kt pilot rehearse`: the approved, parity-verified Strategy A on its handoff's synthetic scenario."""
    from ..strategy import require_scope
    from ..strategy_a.client import StrategyA
    pin = require_scope(artifacts_dir, "offline-replay")
    path = pin["path"] if os.path.isabs(pin["path"]) else os.path.join(repo_root or ".", pin["path"])
    r = Rehearsal(handoff_scenario(path), state_dir, lambda market: StrategyA(market, artifacts_dir, repo_root=repo_root, use="offline-replay"),
                  ticker=ticker, artifacts_dir=artifacts_dir)
    try:
        r.start()
        return r.run_all(hook)
    finally:
        r.close()
