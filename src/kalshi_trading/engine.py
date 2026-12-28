"""Order engine: precheck -> journal+reserve -> send once -> settle by its own answer and the exchange's records.

Invariants enforced here:
  * the intent, its client order id and its full reservation are durable
    before any network write, and it is marked SENT before the single send;
  * a write is attempted at most once per intent, never retried, never resent;
  * an ambiguous outcome leaves the intent UNKNOWN, keeps the reservation and
    halts all new orders until the owner applies a read-only recovery;
  * a fill is only believed when the order is terminal on the exchange AND the
    authenticated fill records add up to the order's filled quantity;
  * an order is final only when `finality.py` says so. The exchange's records
    are served by another host than the order and can be behind it, so less
    than a whole fill needs the filled count of the order's own answer, and
    the records to give the same. How long ago it was sent proves nothing;
  * this engine settles an order only in the moments after its own answer.
    Later, or in another process, only the owner's recovery does (`pilot
    recover`, `prodcheck recover`): never a restart or the end of a run;
  * the reservation is released only on such a final outcome, in one step with
    the fills it stands on.
"""
from __future__ import annotations

import os
import sqlite3
import time
import uuid
from dataclasses import dataclass, field
from decimal import Decimal

from . import finality, guards
from . import ledger as L
from .exchange import AmbiguousSubmit, NotSent, OrderRequest, RateLimited, Rejected
from .fees import FeeBook, FeeScheduleMissing
from .money import ZERO, MoneyError, dec, to_wire

# Which exchange environments each mode may write to. Shadow has no engine at all.
MODE_ENVS = {
    "replay": {"mock"},
    "demo": {"mock", "demo"},
    "prodcheck": {"mock", "prod"},
    "pilot": {"mock", "prod"},
}


def fee_ceiling_for(fees: FeeBook, market, count, paid_limit, env: str = "mock"):
    """Fee reservation for a market; unknown, unsupported, mismatched or (in prod) unverified rules are refused."""
    return fees.rule_for_market(market, env=env).ceiling(count, paid_limit)


# The two counts of the answer to an order (Create Order V2), each under its documented name and the older one beside it.
FILLED_COUNT, REMAINING_COUNT = ("fill_count", "fill_count_fp"), ("remaining_count", "remaining_count_fp")


def _answered(raw: dict, names) -> Decimal | None:
    """The one count an answer gives under these names: a finite number, not negative, and the same under each name that
    is there. None for anything else."""
    got = set()
    for v in (raw.get(n) for n in names):
        if v is None:
            continue
        if isinstance(v, bool) or not isinstance(v, (str, int, Decimal)):
            return None
        try:
            d = Decimal(v)
        except Exception:  # noqa: BLE001 - not a number: not used
            return None
        if not d.is_finite() or d < ZERO:
            return None
        got.add(d)
    return got.pop() if len(got) == 1 else None


def acknowledged_fill(raw, count: Decimal) -> Decimal | None:
    """The filled count the trading host's answer to an order reported, if the answer is the documented one of an
    immediate-or-cancel order this size: a `fill_count` from 0 to the order's count, and a `remaining_count` of 0 ("For
    IOC orders, this reflects the final state after unfilled contracts are canceled"). An answer that gives one of them
    twice and differently, leaves one out or still has contracts remaining does not say how the order ended, and is not
    used (None). It never ESTABLISHES a fill: fills come from the exchange's order and fill records. It is held against
    them (`finality.open_because`): records that show less than it are behind it, and without it nothing less than a
    whole fill is final."""
    if not isinstance(raw, dict):
        return None
    filled, left = _answered(raw, FILLED_COUNT), _answered(raw, REMAINING_COUNT)
    return filled if filled is not None and filled <= count and left == ZERO else None


class StorageLost(Exception):
    pass


class PermitError(Exception):
    pass


class PreSendRefused(Exception):
    """Raised by a pre-send check that refuses this order for a reason that is not a fault of the ledger (Stage B
    switched off during an execute, `stage_b_switch`): blocked and recorded under `kind`, nothing reserved, and the
    ledger halted only when `halt` is true. Only Stage B raises it; the pilot's check never does."""

    def __init__(self, why: str, *, kind: str, halt: bool = False):
        super().__init__(why)
        self.kind, self.halt = kind, halt


class NotYet(Exception):
    """Raised by a pre-send check that cannot be made at this moment without breaking an exchange limit (the pilot's
    first-order proof inside the balance limit's one second): the order is blocked and recorded, the ledger is not
    halted, and a later signal makes the check in full. Nothing is ever skipped."""


@dataclass(frozen=True)
class Signal:
    ticker: str
    side: str
    count: Decimal
    economic_limit: Decimal
    decision_ts: int
    fair_value: Decimal | None = None
    required_margin: Decimal | None = None


@dataclass(frozen=True)
class Health:
    ok: bool = True
    reason: str = ""


@dataclass
class WritePermit:
    """Capability to send orders. Production permits only come from a consumed ledger authorization."""
    env: str
    account: str
    mode: str
    tickers: frozenset
    max_orders: int | None = None
    authorization_run_id: str | None = None
    used: int = field(default=0)

    def check(self, env: str, account: str, ticker: str, count_use: bool = True):
        if env != self.env or account != self.account:
            raise PermitError("permit does not match environment/account")
        if self.env not in MODE_ENVS.get(self.mode, ()):
            raise PermitError(f"mode {self.mode} may not write to {self.env}")
        if self.env == "prod" and not self.authorization_run_id:
            raise PermitError("production write without a consumed owner authorization")
        if ticker not in self.tickers:
            raise PermitError(f"ticker {ticker} outside permit scope")
        if count_use and self.max_orders is not None and self.used >= self.max_orders:
            raise PermitError("permit exhausted")


@dataclass(frozen=True)
class Outcome:
    status: str               # BLOCKED or a ledger status
    intent_id: str | None = None
    reason: str = ""

    @property
    def sent(self) -> bool:
        return self.status not in ("BLOCKED", L.UNSENT)


class Engine:
    def __init__(self, *, ledger: L.Ledger, api, mode: str, account: str, fees: FeeBook, scopes: dict,
                 permit: WritePermit, stop_file: str, run_id: str, model_pin: str,
                 reconcile_attempts: int = 3, sleep=None, expected_user_id: str | None = None, pre_send=None, handoff=None,
                 stop_files=(), on_reserved=None, before_reserve=None):
        if not ledger.is_writer:
            raise L.SingleWriterError("engine requires the single-writer ledger handle")
        if mode not in MODE_ENVS or api.env not in MODE_ENVS[mode]:
            raise PermitError(f"mode {mode!r} may not use exchange environment {api.env!r}")
        if type(permit) is not WritePermit:
            raise PermitError("the order engine runs only under a WritePermit; no other permit (shadow included) can send orders")
        if permit.mode != mode or permit.env != api.env:
            raise PermitError("permit was issued for a different mode/environment")
        self.ledger, self.api, self.mode, self.account, self.fees = ledger, api, mode, account, fees
        self.env, self.permit, self.stop_file, self.run_id, self.model_pin = api.env, permit, stop_file, run_id, model_pin
        self.scopes = dict(scopes)
        # Real hosts serve order reads asynchronously (a new order can briefly 404), so wait between attempts.
        self.reconcile_attempts = reconcile_attempts
        self.sleep = sleep or ((lambda s: None) if api.env == "mock" else time.sleep)
        self.dead = False
        self.expected_user_id = expected_user_id
        # The last check before money is reserved for an order (the pilot's key binding, `modes/pilot_keys.Guard`).
        # Whatever it raises blocks that order and halts the ledger; nothing is reserved, journalled as sent or sent.
        self.pre_send = pre_send
        # The LAST check of an order (the BTC pilot's, `modes/handoff.py`): run by the transport once the connection is
        # open and before one byte is written, after every read, the reservation, the durable SENT marker and the
        # signature. A refusal is proven unsent: the intent becomes UNSENT and its reservation is released.
        self.handoff = handoff
        # A timing mark for the caller's report (`modes/sender.py`): called with a stage's name as the order passes it.
        # It is never part of a decision, and `_stage` never lets it raise.
        self.on_stage = None
        # Every STOP switch this engine obeys: `stop_file` and `stop_files` (the isolated sender's own and the feed
        # owner's, for Stage B after the migration). Fail closed: one that cannot be examined counts as set.
        self.stop_files = tuple(dict.fromkeys(p for p in (stop_file, *stop_files) if p))
        # `before_reserve`: called with the intent BEFORE its reservation is stored (Stage B's write-ahead witness,
        # `stage_b_record.witness`). If it raises, the attempt is still reserved, so the ledger holds what the witness
        # could not, and it is then proven unsent: UNSENT, nothing charged, halted. `on_reserved`: called once the
        # reservation is stored and before the order is marked sent; if it raises, the same.
        self.on_reserved = on_reserved
        self.before_reserve = before_reserve
        self._guard(self._init_ledger)

    def _init_ledger(self):
        bound = self.ledger.get_meta("binding")
        binding = f"{self.env}|{self.account}"
        if bound is None:
            self.ledger.set_meta("binding", binding)
        elif bound != binding:
            raise PermitError(f"ledger is bound to {bound}, refusing to use it for {binding}. If credentials were "
                              "rotated on the same account, re-authorize deliberately with `kt rebind`.")
        if identity := getattr(self.api, "account_identity", None):
            uid = identity()
            if uid and not self._confirm_identity(uid):
                raise PermitError("exchange-confirmed account identity does not match this ledger")
        for scope, cap in self.scopes.items():
            self.ledger.ensure_budget(scope, dec(cap))

    def _guard(self, fn, *a, **k):
        """Any storage failure permanently disables this engine instance."""
        try:
            return fn(*a, **k)
        except sqlite3.Error as e:
            self.dead = True
            raise StorageLost(f"durable storage failure: {e}") from e

    # ---- submission ------------------------------------------------------------
    def submit(self, sig: Signal, health: Health | None = None) -> Outcome:
        if self.dead:
            return Outcome("BLOCKED", reason="storage_lost")
        return self._guard(self._submit, sig, health or Health())

    def _block(self, sig, reason, detail="", halt=False) -> Outcome:
        self.ledger.block(run_id=self.run_id, ticker=sig.ticker, side=sig.side,
                          decision_ts=sig.decision_ts, reason=reason, detail=detail)
        if halt:
            self.ledger.halt(f"{reason}: {detail}" if detail else reason)
        return Outcome("BLOCKED", reason=reason + (f": {detail}" if detail else ""))

    def _stopped(self) -> bool:
        return any(guards.stop_set(p) for p in self.stop_files)

    def _stage(self, name: str) -> None:
        """A timing mark for the report, nothing else: whatever the caller's mark does, the order's path is the same."""
        if self.on_stage is not None:
            try:
                self.on_stage(name)
            except Exception:  # noqa: BLE001 - a report's mark never changes what happens to an order
                pass

    def _submit(self, sig: Signal, health: Health) -> Outcome:
        if self._stopped():
            return self._block(sig, "stop_switch")
        if (h := self.ledger.halted()):
            return self._block(sig, "halted", h)
        if self.ledger.unresolved():
            return self._block(sig, "unresolved_state", halt=True)
        if not health.ok:
            return self._block(sig, "feed_unhealthy", health.reason, halt=True)
        try:
            self.permit.check(self.env, self.account, sig.ticker)
            guards.assert_ticker_allowed(sig.ticker)
        except (PermitError, guards.IsolationError) as e:
            return self._block(sig, "not_permitted", str(e))
        try:
            market = self.api.get_market(sig.ticker)
        except Exception as e:  # noqa: BLE001 - any read failure blocks
            return self._block(sig, "market_unavailable", str(e), halt=True)
        self._stage("market_read")
        if market.status != "active":
            return self._block(sig, "market_not_active", market.status, halt=True)
        if market.close_ts is not None and self.ledger.now() >= market.close_ts:
            return self._block(sig, "market_closed", halt=True)
        try:
            count = dec(sig.count)
            if count <= ZERO:
                raise MoneyError("count must be positive")
            wire = to_wire(sig.side, sig.economic_limit, market.ticks)
        except MoneyError as e:
            return self._block(sig, "invalid_terms", str(e))
        try:
            rule = self.fees.rule_for_market(market, env=self.env, now_ms=self.ledger.now(), strict=self.mode == "pilot")
        except FeeScheduleMissing as e:
            return self._block(sig, "fee_schedule_missing", str(e))
        # Economics and risk are separate: the edge check uses the EXPECTED actual fee at the limit price;
        # the reservation below uses the conservative ceiling and never enters the edge calculation.
        expected_fee = rule.expected(count, wire.paid_limit)
        fee_ceiling = rule.ceiling(count, wire.paid_limit)
        if sig.fair_value is not None and sig.required_margin is not None:
            edge = sig.fair_value - wire.paid_limit - expected_fee / count
            if edge < sig.required_margin:
                return self._block(sig, "margin_erased_by_costs",
                                   f"modeled edge after expected fees {edge} < required {sig.required_margin}")
        drift = self._account_drift(sig.ticker)
        if drift:
            return self._block(sig, "external_activity_or_drift", drift, halt=True)
        self._stage("account_checked")
        if self.pre_send is not None:
            try:
                self.pre_send(sig)
            except NotYet as e:                    # cannot be checked at this moment: blocked and recorded, not a fault
                return self._block(sig, "not_yet", str(e)[:400])
            except PreSendRefused as e:            # refused for its own stated reason (Stage B's switch): halts only if it says so
                return self._block(sig, e.kind, str(e)[:400], halt=e.halt)
            except Exception as e:  # noqa: BLE001 - what the check cannot prove blocks the order, before any reservation
                return self._block(sig, "key_binding", f"{type(e).__name__}: {e}"[:400], halt=True)
            self._stage("proof_checked")

        if self._stopped():                         # again, after every read above: set during the checks, nothing is reserved
            return self._block(sig, "stop_switch", "set during the checks, before anything was reserved")
        max_cost = count * wire.paid_limit
        intent_id = uuid.uuid4().hex
        intent = dict(
            intent_id=intent_id, client_order_id=f"kt-{uuid.uuid4().hex}", run_id=self.run_id, mode=self.mode,
            env=self.env, account=self.account, model_pin=self.model_pin, ticker=sig.ticker, side=sig.side,
            count=count, economic_limit=wire.economic_limit, book_side=wire.book_side, wire_price=wire.wire,
            max_cost=max_cost, expected_fee=expected_fee, fee_ceiling=fee_ceiling, reserved=max_cost + fee_ceiling,
            decision_ts=sig.decision_ts)
        ahead = None
        if self.before_reserve is not None:
            try:
                self.before_reserve(intent)          # written and synced first: a crash after it leaves a trace beside the ledger
            except Exception as e:  # noqa: BLE001 - recorded once the reservation holds the attempt, below
                ahead = e
        try:
            self.ledger.reserve(intent, list(self.scopes), fee_rate=rule.rate)
        except L.CapExceeded as e:
            return self._block(sig, "cap", str(e))
        if ahead is not None:                        # nothing was sent: the attempt is on record, proven unsent, and the ledger halts
            why = f"witness: {type(ahead).__name__}: {ahead}"[:400]
            self.ledger.mark_unsent(intent_id, detail=f"not sent: {why}"[:400],
                                    block=dict(run_id=self.run_id, ticker=sig.ticker, side=sig.side, decision_ts=sig.decision_ts,
                                               reason="witness", detail=why),
                                    halt=why)
            return Outcome(L.UNSENT, intent_id, why)

        if self.on_reserved is not None:
            try:
                self.on_reserved(intent)
            except Exception as e:  # noqa: BLE001 - nothing was sent: proven unsent, and the ledger halts
                self.ledger.mark_unsent(intent_id, detail=f"not sent: {type(e).__name__}: {e}"[:400],
                                        block=dict(run_id=self.run_id, ticker=sig.ticker, side=sig.side, decision_ts=sig.decision_ts,
                                                   reason="on_reserved", detail=f"{type(e).__name__}: {e}"[:400]),
                                        halt=f"on_reserved: {type(e).__name__}: {e}"[:400])
                return Outcome(L.UNSENT, intent_id, f"on_reserved: {type(e).__name__}: {e}")

        # Durable SENT marker first, then exactly one network write.
        self.permit.used += 1
        self.ledger.update_intent(intent_id, status=L.SENT, send_ts=self.ledger.now())
        self._stage("reserved")
        req = OrderRequest(sig.ticker, wire.book_side, wire.yes_price, count, intent["client_order_id"])

        def last_check():                            # run by the transport: the connection is open, the request signed
            self._stage("signed")
            self.handoff(sig, intent_id)
            self._stage("handed_over")               # the check passed: the first byte is written next
        try:
            if self.handoff is None:
                ack = self.api.create_order(req)
            else:
                ack = self.api.create_order(req, handoff=last_check)
        except NotSent as e:
            # Proven: not one byte of this order left the process. In one transaction: UNSENT with nothing charged (the
            # reservation released), the signal recorded as blocked with the check's own reason, and a fault (a feed
            # break, a voided binding, a closed market) halting the ledger. A late order is never held to be sent later.
            kind = getattr(e.refusal, "kind", None) or "transport"
            self.ledger.mark_unsent(intent_id, detail=f"not sent: {e}"[:400],
                                    block=dict(run_id=self.run_id, ticker=sig.ticker, side=sig.side, decision_ts=sig.decision_ts,
                                               reason=f"handoff_{kind}", detail=str(e)[:400]),
                                    halt=f"handoff_{kind}: {e}"[:400] if e.halt else None)
            self._handed(intent_id, "unsent")
            return Outcome(L.UNSENT, intent_id, f"handoff_{kind}: {e}")
        except RateLimited as e:
            self._written()
            self._terminal(intent_id, L.REJECTED, detail=str(e))
            self.ledger.halt("rate_limited")
            self._handed(intent_id, "rate_limited")
            return Outcome(L.REJECTED, intent_id, str(e))
        except Rejected as e:
            self._written()
            self._terminal(intent_id, L.REJECTED, detail=str(e))
            self._handed(intent_id, "rejected")
            return Outcome(L.REJECTED, intent_id, str(e))
        except sqlite3.Error:
            self._written()
            raise
        except Exception as e:  # noqa: BLE001 - everything else is ambiguous
            self._written()
            if refused := getattr(e, "refused", ""):     # a refusal the documentation defines: evidence for the owner's recovery, no more
                self.ledger.note_refusal(intent_id, refused)
            self.ledger.update_intent(intent_id, status=L.UNKNOWN, detail=f"ambiguous: {type(e).__name__}: {e}")
            self.ledger.halt(f"ambiguous submit for intent {intent_id}; recover read-only, never resend")
            self._handed(intent_id, "ambiguous")
            return Outcome(L.UNKNOWN, intent_id, str(e))
        self._stage("answered")
        self._written()
        told = acknowledged_fill(ack.raw, count)
        if told is not None:                         # stored first: a crash before ACKED leaves it for the recovery's reads
            self.ledger.note_acknowledged_fill(intent_id, told)
        else:                                        # its counts as given, to ask Kalshi about; nothing is concluded from them
            given = ack.raw if isinstance(ack.raw, dict) else {}
            self.ledger.journal("answer_without_a_usable_count",
                                {"intent_id": intent_id, **{n: str(given.get(n))[:40] for n in (*FILLED_COUNT, *REMAINING_COUNT) if n in given}})
        self.ledger.update_intent(intent_id, status=L.ACKED, ack_ts=self.ledger.now(), order_id=ack.order_id,
                                  exchange_ts=ack.exchange_ts)
        self._handed(intent_id, "acknowledged")
        for i in range(self.reconcile_attempts):
            try:
                if self._settle(intent_id):
                    break
            except sqlite3.Error:
                raise
            except Exception as e:  # noqa: BLE001 - a read that failed says nothing about the order: it stays open, and nothing more is read or sent
                why = f"intent {intent_id} acknowledged, and its records could not be read: {type(e).__name__}: {e}"[:400]
                self.ledger.halt(f"rate_limited: {why}" if isinstance(e, RateLimited) else why)
                return Outcome(self.ledger.intent(intent_id)["status"], intent_id, why)
            self.sleep(0.5 * (i + 1))
        else:
            why = f"intent {intent_id} acknowledged but not reconciled"
            self.ledger.halt(why)
            return Outcome(self.ledger.intent(intent_id)["status"], intent_id, why)
        return Outcome(self.ledger.intent(intent_id)["status"], intent_id)

    def _written(self) -> None:
        """The order may have left this process (whatever its answer): the pre-send check is told, once per order
        (`pilot_keys.Guard.written`: the market's first order is the first one that may have left)."""
        told = getattr(self.pre_send, "written", None)
        if told is not None:
            told()

    def _handed(self, intent_id, what: str) -> None:
        """The order's timing at its last check, journalled once its answer is in (never in the way of the write)."""
        took = getattr(self.handoff, "taken", None)
        rec = took(intent_id) if took is not None else None
        if rec is not None:
            self.ledger.journal("handoff", dict(rec, intent_id=intent_id, outcome=what))

    def _terminal(self, intent_id, status, *, filled=ZERO, cost=ZERO, fee=ZERO, charged=ZERO, detail="", fills=()):
        row = self.ledger.intent(intent_id)
        self.ledger.update_intent(intent_id, fills=fills, status=status, filled_count=filled, actual_cost=cost, actual_fee=fee,
                                  charged=charged, terminal_ts=self.ledger.now(), detail=detail)
        if charged > dec(row["reserved"]):
            self.ledger.halt(f"intent {intent_id} cost {charged} exceeded its reservation {row['reserved']}")

    # ---- what became of an order (read-only against the exchange) -------------
    def unsettled(self) -> list[str]:
        """The ids of the orders without a final outcome; halts while there is one. It asks the exchange nothing and
        settles nothing: at a run's end or after a restart that is the owner's recovery, never this engine's."""
        if self.dead:
            raise StorageLost("engine disabled after storage failure")
        return self._guard(self._unsettled)

    def _unsettled(self):
        left = [r["intent_id"] for r in self.ledger.unresolved()]
        if left:
            self.ledger.halt(f"order(s) without a final outcome: {left}")
        return left

    def _settle(self, intent_id) -> bool:
        """The order just acknowledged, read once and closed if its answer, its record and its fills agree on how it
        ended (`finality.open_because`). Its fills are stored with that, in one step, and not before: what a fill
        shows (its fee, for one) can still change while the order is open here."""
        row = self.ledger.intent(intent_id)
        state = self.api.get_order(row["order_id"])
        if state is None:
            return False
        if state.client_order_id != row["client_order_id"] or state.ticker != row["ticker"]:
            self.ledger.halt(f"order {state.order_id} does not match intent {intent_id}")
            return False
        if not self._confirm_identity(state.user_id):
            return False
        fills, cursor, seen = {}, None, set()
        while True:
            page, cursor = self.api.get_fills(order_id=state.order_id, cursor=cursor)
            for f in page:
                if f.order_id != state.order_id or f.ticker != row["ticker"] or f.side != row["side"]:
                    self.ledger.halt(f"fill {f.fill_id} inconsistent with intent {intent_id}")
                    return False
                known = fills.setdefault(f.fill_id, f)       # listed twice, it counts once, and must read the same
                if (known.count, known.price, known.fee) != (f.count, f.price, f.fee):
                    return False                             # the list changed while it was read
            if not cursor or cursor in seen:
                break
            seen.add(cursor)
        filled = sum((f.count for f in fills.values()), ZERO)
        if state.status not in ("executed", "canceled") or filled != state.filled:
            return False  # not terminal yet, or fill records still arriving
        cost = sum((f.count * f.price for f in fills.values()), ZERO)
        fee = sum((f.fee for f in fills.values()), ZERO)
        told = self.ledger.acknowledged_fill(intent_id)
        try:
            wait = finality.open_because(dec(row["count"]), fills.values(), told=told, fee_rate=self.ledger.fee_rate(row))
        except finality.Contradiction as e:
            self.ledger.halt(f"intent {intent_id}: {e}")
            return False
        if not wait and (apart := finality.fees_apart(state.fees, [f.fee for f in fills.values()])):      # as both recoveries ask
            wait = f"the exchange's record of the order {apart}: a fee may not be on record yet"
        if wait:
            kind = "records_behind_the_acknowledgment" if told is not None and filled < told else "order_not_final_yet"
            self.ledger.journal(kind, dict(intent_id=intent_id, acknowledged=None if told is None else str(told),
                                           recorded=str(filled), order_status=state.status, why=wait))
            return False
        if filled > dec(row["count"]) or any(f.price > dec(row["economic_limit"]) for f in fills.values()):
            self.ledger.halt(f"intent {intent_id}: exchange fills violate order terms")
        status = L.ZERO_FILL if filled == ZERO else (L.FILLED if filled == dec(row["count"]) else L.PARTIAL)
        self._terminal(intent_id, status, filled=filled, cost=cost, fee=fee, charged=cost + max(fee, state.fees or ZERO), fills=list(fills.values()))
        return True

    def _confirm_identity(self, user_id) -> bool:
        """Exchange-confirmed account identity: first sighting is pinned, any later difference halts."""
        if not user_id:
            return True                       # venue did not report one
        want = self.expected_user_id or self.ledger.get_meta("exchange_user_id")
        if want is None:
            self.ledger.set_meta("exchange_user_id", user_id)
            return True
        if user_id != want:
            self.ledger.halt("exchange-confirmed account identity does not match this ledger's account")
            return False
        if self.ledger.get_meta("exchange_user_id") is None:
            self.ledger.set_meta("exchange_user_id", user_id)
        return True

    def expected_position(self, ticker) -> Decimal:
        if any(s["ticker"] == ticker for s in self.ledger.settlements()):
            return ZERO
        net = ZERO
        for f in self.ledger.fills("ticker=?", (ticker,)):
            net += dec(f["count"]) if f["side"] == "yes" else -dec(f["count"])
        return net

    def _account_drift(self, ticker) -> str:
        try:
            actual = self.api.get_position(ticker)
            resting = self.api.resting_orders(ticker)
        except Exception as e:  # noqa: BLE001
            return f"cannot read account state: {e}"
        expected = self.expected_position(ticker)
        if actual != expected:
            return f"position on {ticker} is {actual}, ledger expects {expected}"
        if resting:
            return f"{len(resting)} resting order(s) on {ticker} not created by this engine"
        return ""

    def check_account(self, ticker) -> str:
        """Read-only drift check; halts on mismatch."""
        drift = self._guard(self._account_drift, ticker)
        if drift:
            self.ledger.halt(f"external_activity_or_drift: {drift}")
        return drift
