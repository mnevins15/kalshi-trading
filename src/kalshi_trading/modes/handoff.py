"""The LAST check of a BTC pilot order, where it is handed to the transport (owner's instruction, 22 December 2026).

The 300 ms decision check (`live.safeguards`, judged in `pilot_run.MarketRun._sink`) is made when the second is
decided, before any request, and is unchanged. Between that moment and the order's first byte come six reads by the
data key, for the market's first order two more (the key list and the execution key's own balance read), the
reservation and the durable SENT marker, the signature, and the opening of the connection. This check runs after
all of them, inside the transport, with the connection open and not one byte of the order written
(`kalshi_client.https_transport`). In this order:

  stop           the STOP switch is set, or this process was told to stop  refused; not a fault (either stops the pilot)
                 (a signal); both once more right before `late`, since
                 all that lies between takes about a millisecond
  permission     one the pilot stands on was revoked or has ended, or a    refused; not a fault (the sender's loop stops the pilot)
                 closed interval began (`permissions.Pass.ended`)
  break          a market-data connection broke inside the market's life  refused; a fault (halts)
                 (`live.BreakLatch`), even one mended since
  feed           the hub's health AT THIS INSTANT, not at the decision     refused; a fault
  market         past the close, outside the open, excluded by the 5 pm    refused; a fault
                 policy, or not the permit's market
  authorization  the pilot stopped (cap, fault, disarm, restart), the      refused; a fault
                 ledger halted, or the write permit no longer covering it
  key            a 401 or 403 seen on either key, or Stage A records that  refused; a fault
                 no longer bind the two keys (the local half: no request)
  late           LAST: more than HANDOFF_CEILING_MS after the scheduled   refused; not a fault
                 decision second, on the run's monotonic timeline, or past
                 the deadline the decision was given (`note_deadline`: the
                 scheduled second on CLOCK_MONOTONIC plus the ceiling, made
                 where the second was decided and carried unchanged across
                 the process boundary; nothing resets it on arrival)

Every STOP switch named is checked, and fails closed (`stop_set`): a switch that cannot be examined counts as set.

A refusal raises inside the transport, which raises `NotSent`: the intent becomes UNSENT and its reservation is
released, the signal is recorded as blocked with this reason (`handoff_<kind>`), and a fault halts the ledger, which
stops the pilot for good. Nothing waits: a late order is never held back to be sent later, and nothing re-arms.
Anything that fails after the first byte is written stays ambiguous (UNKNOWN), is reconciled read-only by the data
key, and is never resent.

What is measured, per order (`taken`, journalled by the engine once the answer is in): when the second was decided
(the decision's lateness), when the order reached this check (the handoff), and the result. The acknowledgment and
the fill are the engine's own records (`ack_ts`, the exchange's timestamps, the reconciled fills). The research's one
second from decision to arrival is an assumption of the frozen simulation, used only by the replay and the paper
ledger; nothing here is measured against it."""
from __future__ import annotations

import os
import time
from collections import deque

from .. import fivepm, guards

HANDOFF_CEILING_MS = 300      # PROVISIONAL and conservative (owner, 22 December 2026): from the scheduled second to the handoff
KINDS = ("stop", "permission", "break", "feed", "market", "authorization", "key", "late")
FAULTS = frozenset({"break", "feed", "market", "authorization", "key"})


stop_set = guards.stop_set          # fail closed (`guards.stop_set`); kept here under its old name


class Refused(Exception):
    """The order is not handed over. `halt`: the reason is a fault that halts the ledger."""

    def __init__(self, kind: str, why: str):
        super().__init__(f"{kind}: {why}")
        self.kind, self.why, self.halt = kind, why, kind in FAULTS


class Handoff:
    """One market's last check. `clock()` is the run's timeline in milliseconds (`pump.SteadyClock`: the monotonic
    clock plus one offset read when the run began), the timeline the decision seconds are on, so the ceiling is a
    monotonic deadline anchored to the scheduled second. Every other input is read, never changed."""

    def __init__(self, *, clock, stop_file: str, ledger, permit, env: str, account: str, ticker: str, open_ms: int, close_ms: int,
                 ceiling_ms: int = HANDOFF_CEILING_MS, guard=None, health=None, latch=None, stop_files=(), ended=None, asked=None,
                 mono=time.monotonic_ns):
        self.clock, self.stop_file, self.ledger, self.permit = clock, stop_file, ledger, permit
        self.stop_files = (stop_file, *[p for p in stop_files if p != stop_file])
        self.ended, self.mono = ended, mono          # `ended(now_ms)`: why the owner's permissions are over, or None
        self.asked = asked                           # `asked()`: that this process was told to stop (a signal), or nothing
        self.deadlines: dict[int, int] = {}          # decision second (ms) -> its deadline on CLOCK_MONOTONIC (ns)
        self.env, self.account, self.ticker, self.open_ms, self.close_ms = env, account, ticker, open_ms, close_ms
        self.ceiling_ms, self.guard, self.health, self.latch = int(ceiling_ms), guard, health, latch
        self.decided: dict[int, int] = {}            # decision second (ms) -> when it was decided (ms)
        self._open: dict[str, dict] = {}             # intent id -> its timing, until the engine takes it
        self.counts = {"handed_over": 0, "refused": 0, "on_time_decision_late_handoff": 0, **{f"refused_{k}": 0 for k in KINDS}}
        self.worst_handoff_ms: int | None = None
        self.log: deque = deque(maxlen=2000)         # every check, for the report

    def note_decided(self, decision_ts: int, decided_ms: int) -> None:
        """The market run tells when the second was decided (its 300 ms check passed): the decision's own lateness."""
        self.decided[decision_ts] = decided_ms
        if len(self.decided) > 2000:
            for k in sorted(self.decided)[:1000]:
                del self.decided[k]

    def note_deadline(self, decision_ts: int, deadline_mono_ns: int) -> None:
        """The deadline the decision was given where its second was decided: never later, never reset."""
        self.deadlines[decision_ts] = min(int(deadline_mono_ns), self.deadlines.get(decision_ts, int(deadline_mono_ns)))
        if len(self.deadlines) > 2000:
            for k in sorted(self.deadlines)[:1000]:
                del self.deadlines[k]

    def _stopped(self) -> None:
        for path in self.stop_files:
            if stop_set(path):
                raise Refused("stop", "the STOP switch is set" if path == self.stop_file else f"a STOP switch is set ({os.path.basename(os.path.dirname(path)) or path})")
        if self.asked is not None and (told := self.asked()):
            raise Refused("stop", f"this process was told to stop ({told})")

    def _check(self, sig) -> None:
        self._stopped()
        over = None if self.ended is None else self.ended(self.clock())
        if over is not None:
            raise Refused("permission", over)
        if self.latch is not None:
            b = self.latch.first_within(self.open_ms, self.close_ms)
            if b is not None:
                raise Refused("break", f"{b['source']} connection ended at {b['ts_ms']} ({b['kind']}: {b['why']}), inside the market's life")
        now = self.clock()
        if self.health is not None:
            h = self.health(now)
            if not h.ok:
                raise Refused("feed", h.reason or "the feed is not healthy")
        if sig.ticker != self.ticker or not (self.open_ms <= now < self.close_ms):
            raise Refused("market", "not the pilot's market, or outside its open life")
        if fivepm.market_excluded(self.close_ms // 1000):
            raise Refused("market", "excluded by the 5 pm policy")
        stopped, halted = self.ledger.get_meta("pilot_stopped"), self.ledger.halted()
        if stopped or halted:
            raise Refused("authorization", f"the pilot is stopped ({stopped})" if stopped else f"the ledger is halted ({halted})")
        try:
            self.permit.check(self.env, self.account, sig.ticker, count_use=False)
        except Exception as e:  # noqa: BLE001 - a permit that does not cover this order is no authorization
            raise Refused("authorization", f"the write permit does not cover this order ({e})") from e
        if self.guard is not None:
            try:
                self.guard.check()
            except Exception as e:  # noqa: BLE001 - the binding is not shown: refused
                raise Refused("key", str(e)[:300]) from e
        self._stopped()                                          # again: what came while the rest was looked at stops this order too
        late = self.clock() - sig.decision_ts
        if late > self.ceiling_ms:
            raise Refused("late", f"handed over {late} ms after its second; the ceiling is {self.ceiling_ms} ms")
        deadline = self.deadlines.get(sig.decision_ts)
        if deadline is not None:
            past = self.mono() - deadline
            if past > 0:
                raise Refused("late", f"handed over {past / 1e6:.3f} ms after the deadline anchored to its second (CLOCK_MONOTONIC)")

    def __call__(self, sig, intent_id: str) -> None:
        decided = self.decided.get(sig.decision_ts)
        rec = dict(decision_ts=sig.decision_ts, decided_after_ms=None if decided is None else decided - sig.decision_ts,
                   ceiling_ms=self.ceiling_ms)
        deadline = self.deadlines.get(sig.decision_ts)
        try:
            self._check(sig)
        except Refused as e:
            at = self.clock()
            rec.update(handoff_after_ms=at - sig.decision_ts, result=f"refused_{e.kind}", why=e.why[:300])
            self.counts["refused"] += 1
            self.counts[f"refused_{e.kind}"] += 1
            if e.kind == "late" and rec["decided_after_ms"] is not None and rec["decided_after_ms"] <= self.ceiling_ms:
                self.counts["on_time_decision_late_handoff"] += 1
            self._keep(intent_id, rec)
            raise
        rec.update(handoff_after_ms=self.clock() - sig.decision_ts, result="handed_over")
        if deadline is not None:
            rec["deadline_margin_ms"] = round((deadline - self.mono()) / 1e6, 3)
        self.counts["handed_over"] += 1
        self._keep(intent_id, rec)

    def _keep(self, intent_id: str, rec: dict) -> None:
        self.worst_handoff_ms = rec["handoff_after_ms"] if self.worst_handoff_ms is None else max(self.worst_handoff_ms, rec["handoff_after_ms"])
        self._open[intent_id] = rec
        self.log.append(dict(rec, intent_id=intent_id))

    def taken(self, intent_id: str) -> dict | None:
        """The order's timing at this check, once (the engine journals it after the answer)."""
        return self._open.pop(intent_id, None)

    def summary(self) -> dict:
        return dict(ceiling_ms=self.ceiling_ms, provisional=True, worst_handoff_after_ms=self.worst_handoff_ms, **self.counts,
                    note="handoff = the order's last check, connection open and nothing written; acknowledgment and fill times are "
                         "the engine's records; the research's one second to arrival is an assumption, not a measurement")
