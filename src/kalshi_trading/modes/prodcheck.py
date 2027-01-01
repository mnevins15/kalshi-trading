"""Stage B: one owner-specified, manually authorized IOC order on an unrelated non-crypto production market.

Isolation: this module must not import the strategy, replay, shadow, pilot,
measurement or importer modules, and it never reads research data or BTC
feeds (tests/test_guards_modes.py enforces the import list). Its ledger is a
separate file and its results are excluded from every strategy metric.

Three different outcomes are reported and never conflated:
  submitted           the exchange accepted the request (null: not known)
  fill_confirmed      authenticated fill records add up on a terminal order
  settlement_reconciled   the market settled, and its settlement counts and pays exactly the recorded fills
An unfilled order tests only submission and cancellation. What is not proven is given as null, never as a zero.

The keys: Stage B's one order is signed by the EXECUTION key only (exactly read and write::trade, locked to the
configured subaccount, `keyscope.py`); every read around it by the account-wide, read-only DATA key (`TwoKeyClient`).
It needs a passing Stage A of that same execution key, data key and subaccount within 24 hours. The binding is proven
again at the preview and again just before the one submission, in this order: the data key reads the account's key
list (both keys, their scopes and locks, nothing left over by the provisioning helper), then the execution key makes
its own balance read; then the market and the account are read again by the data key, including resting orders in
every subaccount. A changed key, scope, lock or data key, a list that cannot be read, an execution key the list does
not show, a refused own read: each refuses before anything is sent, and nothing broader is ever tried instead.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import uuid
from decimal import Decimal
from typing import NamedTuple

from .. import finality, guards, keyscope, order_answers, reconcile, stage_b_evidence, stage_b_record, stage_b_switch
from . import prodread, stage_b_recovery
from .. import ledger as L
from ..engine import Engine, NotYet, PreSendRefused, Signal, WritePermit
from ..exchange import ExchangeError, RateLimited
from ..fees import FeeBook
from ..money import ZERO, dec, to_wire

HARD_CEILING = Decimal("5.00")      # total cost including worst-case fees
SCOPE = "prodcheck-total"
KIND = "prodcheck"


class CheckRefused(Exception):
    pass


class _Held(NamedTuple):
    """A fill of the record, as `stage_b_recovery.pays_for` reads one."""
    side: str
    count: Decimal
    fee: Decimal


def _terms(api, fees: FeeBook, ticker: str, side: str, count, limit) -> dict:  # noqa: C901
    # Refuse crypto-looking tickers before any request is made about them.
    if guards.is_crypto_ticker(ticker):
        raise CheckRefused(f"{ticker} looks crypto-related; the connectivity check only runs on unrelated markets")
    guards.assert_ticker_allowed(ticker)
    count, limit = dec(count), dec(limit)
    if count <= ZERO or count != count.to_integral_value():
        raise CheckRefused("quantity must be a positive whole number of contracts")
    m = api.get_market(ticker)
    try:
        guards.assert_unrelated_market(m.ticker, series=m.series, category=m.category, title=m.title)
    except guards.IsolationError as e:
        raise CheckRefused(str(e)) from e
    if m.status != "active":
        raise CheckRefused(f"market is not open for trading (status {m.status})")
    # What the account already has in this market, read strictly (`KalshiClient.get_position`, `_orders`): an answer that
    # cannot be read is not "nothing". Refused here, which is before an approval is stored or used and before anything
    # is put on record or reserved: the one attempt is not spent by it.
    try:
        held, resting = api.get_position(ticker), api.resting_orders(ticker)
    except ExchangeError as e:
        raise CheckRefused("what this account already holds or has resting in this market could not be read from the "
                           f"exchange ({type(e).__name__}: {e}). That is not the same as nothing, so this is refused. "
                           "Nothing was put on record or reserved, and the one attempt is not used") from e
    if held != ZERO:
        raise CheckRefused("account already holds a position in this market")
    if resting:
        raise CheckRefused("account already has a resting order in this market")
    wire = to_wire(side, limit, m.ticks)
    max_cost = count * wire.paid_limit
    rule = fees.rule_for_market(m, env=api.env)                             # raises if missing/unsupported/unverified
    fee_bound = rule.ceiling(count, wire.paid_limit)
    total = max_cost + fee_bound
    if total > HARD_CEILING:
        raise CheckRefused(f"maximum total cost {total} exceeds the hard ${HARD_CEILING} ceiling")
    shard = _funded_shard(api, m, total)
    return dict(ticker=ticker, market_title=m.title.strip(), category=m.category, side=side, exchange_shard=shard,
                payout=f"pays $1.00 per contract only if the market resolves {side.upper()}",
                order=f"IOC {wire.book_side} (YES-perspective) at {wire.wire}", wire_price=wire.wire,
                book_side=wire.book_side, count=str(count), economic_limit=str(wire.economic_limit),
                max_purchase_cost=str(max_cost), expected_fee_at_limit=str(rule.expected(count, wire.paid_limit)),
                fee_bound=str(fee_bound), fee_schedule_version=fees.version, max_total_cost=str(total),
                possible_loss=str(total), max_payout=str(count),
                exchange_fee_model=f"{m.fee_type or 'not reported'} x{m.fee_multiplier or '?'}")


def _funded_shard(api, m, need: Decimal) -> int:
    """The exchange shard the market trades on, once the account's available balance THERE is seen to cover `need`, the
    order's maximum total cost (its cost at the limit and the fee reserve).

    Kalshi keeps an account's money per exchange shard, and an order sent through the API "is not funded from your other
    balances: its subaccount must already hold enough on the market's shard, or the order is rejected"
    (docs/KALSHI_API_NOTES.md, "Exchange shards"). That rejection would come after the order is on record, and so
    spend Stage B's one attempt on an order that could never have been paid. So it is looked at here, where a review, a
    preview and an execute all pass, before an approval is stored or used and before anything is reserved. Nothing is
    guessed: a shard the exchange's answers do not tell, or a balance that cannot be read, refuses as well, and so does one
    that only one of the answer's two statements covers (`KalshiClient.get_balance`). The data key reads it; this engine
    never moves money between shards."""
    unused = "Nothing was put on record or reserved, and the one attempt is not used"
    shard = getattr(m, "exchange_index", None)
    if shard is None:
        raise CheckRefused("the exchange shard this market trades on could not be told from the exchange's answers "
                           f"(exchange_index: {getattr(m, 'shard_note', '') or 'not shown'}). An order sent through the API is paid "
                           "only from the market's own shard, so without it the money there cannot be checked, and this "
                           f"is refused. {unused}")
    try:
        available = api.get_balance(exchange_index=shard)
    except (RateLimited, NotYet) as e:
        raise CheckRefused(f"the account's available balance on exchange shard {shard}, where this market trades, was not "
                           f"read: the balance limit of one request a second was in the way ({type(e).__name__}: {e}). "
                           f"That says nothing about the money. Wait a few seconds and run the same command again. {unused}") from e
    except ExchangeError as e:
        raise CheckRefused(f"the account's available balance on exchange shard {shard}, where this market trades, could "
                           f"not be read ({type(e).__name__}: {e}). That is not the same as enough, so this is refused. {unused}") from e
    if not isinstance(available, Decimal) or available < need:
        raise CheckRefused(f"the account's available balance on exchange shard {shard}, where this market trades, does not "
                           f"cover this order's maximum total cost of ${need}. An order sent through the API is not funded "
                           "from the account's other shards, so the exchange would refuse it. Kalshi's website shows each "
                           "shard's balance and moves money between them (the account's exchange indexes page); this "
                           "engine never moves money. Money that was moved or paid in a moment ago can take a while to show: "
                           f"then run the same command again later. {unused}")
    return shard


def _hash(p: dict) -> str:
    return hashlib.sha256(json.dumps(p, sort_keys=True).encode()).hexdigest()


def phrase(run_id: str, preview_hash: str) -> str:
    return f"APPROVE {run_id} {preview_hash[:16]}"


# What must be the same at the Stage A, the preview and the last look before the order.
BINDING = ("key_fingerprint", "key_scopes", "key_subaccount_lock", "data_key_fingerprint", "data_key_scopes", "data_key_lock")


def _client(api) -> None:
    """Local, before any request: a client holding both keys."""
    if getattr(api, "key_role", None) != keyscope.EXECUTION:
        raise CheckRefused("Stage B runs on the execution key only (read + write::trade); this client holds the "
                           f"{getattr(api, 'key_role', 'unknown')} key. Install one with `sudo kt-exec-key` (docs/EXECUTION_KEY.md)")
    if not getattr(api, "data_key_id", None):
        raise CheckRefused("the data key is not configured, so the execution key cannot be shown to be on the same account")


def _key(api) -> dict:
    """The binding as the exchange reports it now: the data key's list, then the execution key's own read. Refuses on
    any doubt (`keyscope.verify_execution`)."""
    _client(api)
    try:
        return keyscope.verify_execution(api)
    except keyscope.KeyScopeError as e:
        raise CheckRefused(f"execution key refused: {e}") from e


def _identity_readable(api) -> None:
    """The account as the exchange names it on its own orders, asked while the approval is still unused. The order engine
    asks it again as it starts, when the approval is used up, and there pins it, or halts on another account's, as before:
    nothing is decided here on what the answer says. But an answer that cannot be read (a 404, a page that is not the
    documented one: never "no order yet", `KalshiClient.account_identity`) refuses, and must not cost the approval."""
    read = getattr(api, "account_identity", None)
    if read is None:
        return
    try:
        read()
    except (ExchangeError, NotYet) as e:
        raise CheckRefused("whose account this is could not be read from the exchange, which names it on the account's own "
                           f"orders ({type(e).__name__}: {e}). Nothing was put on record or reserved, and the one attempt "
                           "is not used") from e


def _same_binding(a: dict, b: dict) -> bool:
    return all(a.get(k) == b.get(k) for k in BINDING) and a.get("key_fingerprint") is not None


def _local_record(ledger: L.Ledger) -> None:
    """Before any request: a halted ledger, one marked superseded, or one that lost an order its witness saw, refuses
    (`stage_b_record`). Which file is the record at all is decided where it is opened (cli._check_state)."""
    if (h := ledger.halted()):
        raise CheckRefused(f"this check ledger is halted ({h}); nothing is previewed or sent while it is")
    try:
        stage_b_record.refuse_if_superseded(ledger)
        gone = stage_b_record.lost(ledger)
    except stage_b_record.RecordRefused as e:
        raise CheckRefused(str(e)) from e
    if gone:
        raise CheckRefused(f"the witness saw order(s) {', '.join(gone)} reserved that this ledger does not hold: it was "
                           "replaced by an earlier copy, or that attempt stopped between its witness line and its reservation (nothing "
                           "was sent then). Nothing is previewed or sent; owner review (docs/EXECUTION_KEY.md section 10)")


def _one_attempt(ledger: L.Ledger) -> None:
    """Stage B's one attempt: a record that holds an order refuses every further preview, whatever its switch says."""
    if ledger.intents():
        raise CheckRefused("this check ledger already contains an order: that was Stage B's one attempt, and no second "
                           "attempt is authorized (the owner reviews it: `kt prodcheck recover`, then `kt prodcheck status`)")


def _checks(api, ledger: L.Ledger, fees: FeeBook, *, ticker, side, count, limit, account, before_requests=None):
    """Every check of a preview before it stores anything, in the preview's order: (the execution key's Stage A, the
    binding as the exchange reports it now, the terms). `review` runs this same function. `before_requests`: the
    review's own local check, run after the preview's local checks and before the first request."""
    if api.env not in ("prod", "mock"):
        raise CheckRefused("the production check does not run against the demo environment")
    _one_attempt(ledger)
    _local_record(ledger)
    _client(api)
    try:                                                # local first: no request at all without the execution Stage A
        stage_a = prodread.require_stage_a(ledger, env=api.env, account=account, role=keyscope.EXECUTION)
    except prodread.StageARequired as e:
        raise CheckRefused(str(e)) from e
    if before_requests is not None:
        before_requests()
    key = _key(api)
    if not _same_binding(key, stage_a):
        raise CheckRefused("the Stage A on record checked another execution key, data key, scope set or lock; run "
                           "`kt prod read-check --key execution` again")
    return stage_a, key, _terms(api, fees, ticker, side, count, limit)


def _switched_on(ledger: L.Ledger, generation=None, db=None, *, then: str = "") -> dict:
    """Stage B switched on in its record now (`stage_b_switch.require`), or `CheckRefused`."""
    try:
        return stage_b_switch.require(ledger, generation=generation, db=db)
    except stage_b_switch.SwitchError as e:
        raise CheckRefused(f"{e}{then}") from e


def preview(api, ledger: L.Ledger, fees: FeeBook, *, ticker, side, count, limit, account, ttl_ms=300_000) -> dict:
    """Read-only. Stores a single-use authorization bound to these exact terms, account and expiry, and to the
    generation of Stage B's recorded switch it was made in (`stage_b_switch`): switched off in any way, it is void.
    The switch is checked before the first request and again inside the transaction that stores the approval."""
    on = {}
    _stage_a, key, p = _checks(api, ledger, fees, ticker=ticker, side=side, count=count, limit=limit, account=account,
                               before_requests=lambda: on.update(_switched_on(ledger)))
    run_id = "pc-" + uuid.uuid4().hex[:16]
    p.update(run_id=run_id, env=api.env, account=account, expires_ts=ledger.now() + ttl_ms,
             subaccount=getattr(api, "subaccount", 0), switch_generation=on["generation"], **{k: key[k] for k in BINDING})
    h = _hash(p)
    ledger.create_authorization(run_id=run_id, kind=KIND, preview_hash=h, account=account, env=api.env,
                                expires_ts=p["expires_ts"], preview=p,
                                check=lambda db: _switched_on(ledger, on["generation"], db, then=": nothing was stored"))
    return dict(p, preview_hash=h, approval_phrase=phrase(run_id, h))


# ------------------------------------------------------------------------------------------------- the review
REVIEW_ONLY = "REVIEW ONLY"
# What a review checks, in its order, and what it does not do: both are printed with it.
REVIEW_CHECKS = (
    "the guard, from the files as they are now: Stage B switched off; both STOP switches set, each examined; Stage B's "
    "record is the migrated sender's ledger (the root-owned pointer and its marker agree), readable, not halted or "
    "superseded; no attempt on it (no order, reservation, witness line, fill, settlement or Stage B proof; nothing "
    "unresolved); no approval armed in any ledger of the sender's folder; no Stage B write under way (the record's "
    "writer lock, held shared for the whole review)",
    "the environment is production",
    "the execution key's Stage A on record: passed, this account and subaccount, with the two-key binding, within 24 "
    "hours, made after this ledger became the record (as the preview requires)",
    "the data key's Stage A on record: passed, this data key, within 24 hours, made after this ledger became the record "
    "(the review requires it; the preview does not)",
    "the binding as the exchange reports it now (data key): the account's key list shows both keys, the execution key "
    "with exactly read and write::trade and the integer lock 0, the data key read-only and account-wide, nothing left "
    "over by the provisioning helper",
    "the execution key's own balance read (the one request it signs here), within this machine's balance limit of one "
    "a second",
    "the binding equals the one the execution key's Stage A recorded",
    "the market (data key): not crypto, not a protected 5 pm event, unrelated, active, its tick grid",
    "the account on this market (data key): no position, no resting order in this subaccount or any other",
    "the wire terms: the YES-perspective limit on the market's tick grid, never worse than the limit",
    "the fee rule: in the configured schedule, marked verified, the exchange's fee type and multiplier agree, membership "
    "confirmed; the expected fee and, apart from it, the fee reservation",
    "the $5 ceiling: the maximum purchase cost plus the fee reservation",
    "the money on the market's own exchange shard (data key, at least 1.25 seconds after the execution key's read): the "
    "shard as the market and its event show it, and the balance there, by both of the exchange's statements, covering "
    "the maximum total cost",
    "the guard again, after the last read and before this was reported",
)
REVIEW_NOT_DONE = (
    "no approval, phrase, run id or hash was made: nothing here can be executed, and execute refuses anything else",
    "execute's own checks were not run (the approval and its expiry, Stage A, the binding and the terms read again, "
    "both STOP switches, the engine's reservation and its last look): only a real order runs them",
    "the price is not locked: a preview and an execute read the market again, and either can refuse",
    "Stage B is not qualified and the attempt is not used: no order was sent and nothing was reserved",
)


def _data_stage_a(api, ledger: L.Ledger) -> dict:
    """The review's own local check, before any request: the data key's Stage A, of this very data key (as the pilot
    asks it, `pilot_keys.records`)."""
    try:
        rec = prodread.require_stage_a(ledger, env=api.env, account=api.data_account, role=keyscope.DATA)
    except prodread.StageARequired as e:
        raise CheckRefused(str(e)) from e
    if rec.get("key_fingerprint") != keyscope.fingerprint(api.data_key_id):
        raise CheckRefused("the data key's Stage A on record checked another key: run `prod read-check --key data` again")
    return rec


def _guarded(guard, when: str) -> None:
    reasons = guard()
    if reasons:
        raise CheckRefused(f"{when}: " + "; ".join(reasons))


def review(api, ledger: L.Ledger, fees: FeeBook, *, ticker, side, count, limit, account, guard, spacing=None) -> dict:
    """READ-ONLY, and NOTHING is stored. The preview's own checks (`_checks`), in the preview's order, on Stage B's
    record opened read-only and a client that cannot write (`kalshi_client.ReviewClient`), between two calls of
    `guard` (the caller's conditions, read from the files each time: the reasons to refuse, none to go on). No
    authorization, run id, hash or phrase is made: a review cannot be executed, locks no price and qualifies nothing.
    `spacing`: the machine's balance limit (`kalshi_client.BalanceSpacing`), taken before the execution key's read."""
    if not getattr(ledger, "readonly", False) or getattr(ledger, "is_writer", False):
        raise CheckRefused("a review only reads Stage B's record: this ledger was opened to be written")
    if any(hasattr(api, n) for n in ("create_order", "bind_permit", "open_write_gate")):
        raise CheckRefused("a review runs on a client that cannot write (kalshi_client.ReviewClient); this one can")
    _guarded(guard, "before any request")
    if spacing is not None:
        api.share_balance_limit(spacing)
    _stage_a, _binding, terms = _checks(api, ledger, fees, ticker=ticker, side=side, count=count, limit=limit,
                                        account=account, before_requests=lambda: _data_stage_a(api, ledger))
    _guarded(guard, "after the reads")
    return dict(review=REVIEW_ONLY, terms=terms, checks=list(REVIEW_CHECKS), not_done=list(REVIEW_NOT_DONE),
                stored="nothing", requests_signed=api.signed())


def execute(api, ledger: L.Ledger, fees: FeeBook, **how) -> dict:
    """At most one IOC submission (`_execute`), and then the exchange's own records of it, as the reads after the order
    showed them, kept whole in Stage B's record (`stage_b_evidence`): said in the result, never acted on, whatever
    becomes of the keeping."""
    seen = stage_b_evidence.Seen(ledger.now)
    with seen.reading(api):
        res = _execute(api, ledger, fees, **how)
    if res.get("submitted") is not False:
        try:
            ticker = ledger.intents("run_id=?", (how["run_id"],))[0]["ticker"]
            res["exchange_records_kept"] = seen.store(ledger, ticker=ticker, by="execute")
        except Exception as e:  # noqa: BLE001 - evidence only: it never changes what is said of the order
            res["exchange_records_kept"] = f"could not be kept ({type(e).__name__}): run `prodcheck recheck`"
    return res


def _execute(api, ledger: L.Ledger, fees: FeeBook, *, run_id: str, approval: str, account: str, stop_file: str,
             stop_files=(), interrupted=lambda: False) -> dict:
    """At most one IOC submission. No repricing, no retry, no rearm. `stop_files`: every other STOP switch it obeys
    (after the migration: the isolated sender's own and the feed owner's). `interrupted`: whether a signal has come to stop
    the command. It is an exception as well, but Python drops one that is raised while it is freeing an object."""
    _local_record(ledger)
    row = ledger.db.execute("SELECT * FROM authorizations WHERE run_id=?", (run_id,)).fetchone()
    if row is None:
        raise CheckRefused("unknown run id")
    stored = json.loads(row["preview"])
    if (not hmac.compare_digest((approval or "").strip().encode(), phrase(run_id, row["preview_hash"]).encode())
            or _hash(stored) != row["preview_hash"]):
        raise CheckRefused("approval does not match this exact preview")
    gen = stored.get("switch_generation")
    if type(gen) is not int:
        raise CheckRefused("this approval was stored by an earlier version, which bound it to nothing of Stage B's switch: "
                           "it is void and is never used; switch Stage B on (`prodcheck on`) and run a new preview")
    if type(stored.get("exchange_shard")) is not int:
        raise CheckRefused("this approval was stored by an earlier version, which had not looked at the money on the "
                           "market's exchange shard: it is void and is never used; run a new preview")
    _switched_on(ledger, gen)                           # local, before any request
    try:
        stage_a = prodread.require_stage_a(ledger, env=api.env, account=account, role=keyscope.EXECUTION)
    except prodread.StageARequired as e:
        raise CheckRefused(str(e)) from e
    key = _key(api)                                     # read again now: the last look before the one submission
    if (not _same_binding(key, stored) or not _same_binding(key, stage_a)
            or getattr(api, "subaccount", 0) != stored.get("subaccount")):
        raise CheckRefused("the execution key, the data key, their scopes or lock, or the subaccount differ from the "
                           "preview or the Stage A; run a new preview")
    fresh = _terms(api, fees, stored["ticker"], stored["side"], stored["count"], stored["economic_limit"])
    if any(fresh[k] != stored[k] for k in fresh):
        raise CheckRefused("market terms changed since the preview; run a new preview")
    _identity_readable(api)                             # the last read before the approval is used up
    try:
        ledger.consume_authorization(run_id=run_id, kind=KIND, preview_hash=row["preview_hash"], account=account,
                                     env=api.env, check=lambda db: _switched_on(ledger, gen, db, then=": nothing was used"))
    except L.AuthorizationError as e:
        raise CheckRefused(str(e)) from e
    stops = tuple(dict.fromkeys(p for p in (stop_file, *stop_files) if p))

    def before_reserve_check(_sig):
        # After the approval is used and before the order is reserved: switched off since, the order is blocked,
        # nothing is reserved and no attempt is spent (a new preview is needed, after `prodcheck on`).
        if interrupted():
            raise PreSendRefused("a signal had stopped this command before the order was put on record", kind="interrupted")
        try:
            stage_b_switch.require(ledger, generation=gen)
        except stage_b_switch.SwitchError as e:
            raise PreSendRefused(str(e), kind="stage_b_switch") from e

    def last_look(_sig, _intent_id):
        # At the transport, after the reservation, the durable SENT marker and the signature, once the connection is
        # open and before one byte of the order is written: a STOP switch set or Stage B switched off since refuses,
        # and the order is proven unsent (`exchange.NotSent`). This attempt is then used, unsent; nothing is resent.
        for p in stops:
            if guards.stop_set(p):
                raise stage_b_switch.SwitchError(f"the STOP switch {p} was set before the order was written")
        if interrupted():
            raise stage_b_switch.SwitchError("a signal had stopped this command before the order was written")
        stage_b_switch.require(ledger, generation=gen)
    permit = WritePermit(api.env, account, "prodcheck", frozenset([stored["ticker"]]), max_orders=1,
                         authorization_run_id=run_id)
    if hasattr(api, "bind_permit"):
        api.bind_permit(permit)
        api.open_write_gate(stage_a, ledger.now())      # schema gate: recent read-only verification of this account
    try:
        folder = os.path.dirname(os.path.abspath(ledger.path))
        # What the exchange answers to the order is kept as it came, beside this record and for its owner alone
        # (`order_answers`): evidence only, which never changes what becomes of the order.
        answers = order_answers.keep_beside(ledger, api, mode="prodcheck")
        engine = Engine(ledger=ledger, api=api, mode="prodcheck", account=account, fees=fees,
                        scopes={SCOPE: HARD_CEILING}, permit=permit, stop_file=stop_file, run_id=run_id,
                        model_pin="none (connectivity check; no strategy)", stop_files=stop_files,
                        before_reserve=lambda it: stage_b_record.witness(folder, run_id=run_id, intent_id=it["intent_id"],
                                                                      client_order_id=it["client_order_id"], ts=ledger.now()),
                        pre_send=before_reserve_check, handoff=last_look)
        out = engine.submit(Signal(stored["ticker"], stored["side"], dec(stored["count"]),
                                   dec(stored["economic_limit"]), ledger.now()))
    finally:
        ledger.revoke_authorizations()          # durable disarm after the attempt, whatever happened
    res = dict(outcome(ledger, run_id), engine_status=out.status, reason=out.reason)
    row = ledger.intent(out.intent_id) if out.intent_id else None
    if row is not None and answers is not None and (answers.kept or answers.failed):
        # Said, never acted on: how many answers were kept for the owner, and whether one could not be written.
        res["exchange_answers"] = dict(kept=answers.kept, file=os.path.join(answers.folder, order_answers.NAME),
                                       **({"could_not_be_kept": answers.failed} if answers.failed else {}))
    try:
        if row is not None and row["status"] in (L.FILLED, L.PARTIAL):
            # Stage B's proof, while the market is still open: the position (data key) against the reconciled fills.
            # Stored once and kept through settlement; a mismatch halts this record (`stage_b_recovery.prove`).
            proof = stage_b_recovery.prove(api, ledger, row, settled=any(s["ticker"] == row["ticker"] for s in ledger.settlements()))
            res["position_reconciled"], res["stage_b_proof"] = bool(proof.get("proven")), proof
        elif row is not None and row["status"] in L.NON_TERMINAL:
            # No reading of the position proves how it ended, a zero least of all, so none is made to stand beside it.
            res["position_reconciled"], res["position_note"] = None, "not compared: how the order ended is not proven yet"
        else:
            at, want = api.get_position(stored["ticker"]), engine.expected_position(stored["ticker"])
            res["position_reconciled"] = at == want
            if at != want:
                res["position_note"] = f"the position on {stored['ticker']} is {at} and this record's fills make {want}"
                if row is not None:                 # closed with nothing filled, and something is held there all the same
                    ledger.halt(f"stage B: {res['position_note']}")
    except Exception as e:  # noqa: BLE001
        res["position_reconciled"] = False
        res["position_note"] = f"could not read position: {type(e).__name__}"
    return res


def outcome(ledger: L.Ledger, run_id: str, *, listed: dict | None = None) -> dict:
    """What the record says of this run's order. Its net P&L is stated, and its settlement called reconciled, only where
    the market's settlement counts and pays exactly the order's own fills (`stage_b_recovery.pays_for`): the one the
    record holds or, where it holds none, the one the exchange lists now (`listed`), which is not written here."""
    rows = ledger.intents("run_id=?", (run_id,))
    if not rows:
        return dict(run_id=run_id, submitted=False, fill_confirmed=False, settlement_reconciled=False,
                    note="no order was sent")
    r = rows[0]
    # Whether the exchange took it: yes where it answered so, no where it was refused or never sent, else not known.
    submitted = True if r["status"] in (L.ACKED, L.FILLED, L.PARTIAL, L.ZERO_FILL) else (
        False if r["status"] in (L.RESERVED, L.UNSENT, L.REJECTED) else None)
    filled = r["status"] in (L.FILLED, L.PARTIAL)
    fills = ledger.fills("ticker=?", (r["ticker"],))
    kept = next((s for s in ledger.settlements() if s["ticker"] == r["ticker"]), None)
    st = listed
    if kept is not None:
        raw = json.loads(kept["raw"] or "null") or {}
        st = dict(result=kept["result"], payout=kept["payout"], raw=raw.get("raw") or raw)       # an earlier version kept the client's whole answer
    exact = filled and stage_b_recovery.pays_for(st, [_Held(f["side"], dec(f["count"]), dec(f["fee"])) for f in fills])
    econ = reconcile.economics(r["ticker"], [(f["side"], f["count"], f["price"], f["fee"]) for f in fills], st if exact else None)
    open_ = r["status"] in L.NON_TERMINAL           # what it filled, cost and made is not known: no figure, never a zero
    note = {L.ZERO_FILL: "zero fill: this tested only submission and cancellation",
            L.REJECTED: "rejected by the exchange; nothing was bought"}.get(r["status"], "" if not open_ else (
                "how it ended is not proven: what it filled, cost and made is unknown, and its whole reservation stays held. `prodcheck recover` shows "
                "what the exchange's records prove about it, read-only; it is never sent again"))
    if filled and st:
        note = ("the market's settlement counts and pays exactly these fills" + ("" if kept is not None else
                "; it is not in Stage B's record: `prodcheck recover` shows the plan that puts it there")) if exact else (
                "the market has settled, and its settlement does not count and pay exactly these fills: the P&L is not stated. `prodcheck recover` "
                "shows what the exchange's records say")
    return dict(run_id=run_id, order_id=r["order_id"], client_order_id=r["client_order_id"], status=r["status"],
                submitted=submitted, fill_confirmed=filled, settled=bool(st), settlement_reconciled=exact,
                filled=None if open_ else r["filled_count"], cost=None if open_ else r["actual_cost"], fee=None if open_ else r["actual_fee"],
                net_pnl=econ["net_pnl"], note=note,
                excluded_from_strategy_metrics=True)


def follow_up_exchange_only(api, order_id: str) -> dict:
    """Read-only follow-up that does not use this machine's record: it is gone (an ephemeral machine was reclaimed), or
    Stage B is off here. The exchange's own answer to the order is in that record alone, and its lists can be behind. So
    what they show is given as that (`listed_now`), and `filled`, `cost` and `fee` only where the lists prove the outcome
    by themselves (`finality`): the whole order, or fills that the market's settlement counts and pays exactly, and each
    of them with its fee (this has no fee rule to show that one owes none)."""
    o = api.get_order(order_id)
    if o is None:
        raise CheckRefused("order not found on the exchange")
    if guards.is_crypto_ticker(o.ticker):
        raise CheckRefused("that order is on a crypto market; this command only reports the connectivity check")
    fills, cursor, seen = {}, None, set()
    while True:
        page, cursor = api.get_fills(order_id=order_id, cursor=cursor)
        fills.update({f.fill_id: f for f in page})
        if not cursor or cursor in seen:
            break
        seen.add(cursor)
    filled = sum((f.count for f in fills.values()), ZERO)
    cost = sum((f.count * f.price for f in fills.values()), ZERO)
    fee = sum((f.fee for f in fills.values()), ZERO)
    st = api.get_settlement(o.ticker)
    exact = stage_b_recovery.pays_for(st, fills.values())
    if filled != o.filled or o.status not in ("executed", "canceled"):
        why = f"the order reads {o.status} with {o.filled} filled, and its listed fills add up to {filled}"
    elif finality.fees_apart(o.fees, [f.fee for f in fills.values()]):
        why = f"the order reports fees of {o.fees}, and its listed fills {fee}"
    else:           # no answer of its own to hold the lists against, and no fee rule: a fill without a fee waits for one
        why = finality.open_because(o.count, fills.values(), told=None, fee_rate=None, settled=exact)
    known = (lambda v: None) if why else str
    return dict(source="the exchange only: this machine's own record of the order was not used", order_id=order_id, ticker=o.ticker,
                order_status=o.status, submitted=True, fill_confirmed=bool(filled > ZERO and filled == o.filled and o.status != "resting"),
                filled=known(filled), cost=known(cost), fee=known(fee), listed_now=dict(filled=str(filled), cost=str(cost), fee=str(fee)), settled=bool(st),
                result=st["result"] if st else None, payout=str(st["payout"]) if st else None,
                net_pnl=str(dec(st["payout"]) - cost - fee) if exact and not why else None,
                settlement_reconciled=False, excluded_from_strategy_metrics=True,
                note="settlement_reconciled needs this machine's record. " + ("What is listed now is the whole outcome" if not why else
                     f"The outcome is not stated: {why}. `listed_now` is only what the exchange's lists show at this moment") + (
                    "" if exact or not st else ". The P&L is not stated: the market's settlement does not count and pay exactly these fills, so one may "
                                               "be missing from the list, or the account held something else in this market"))


def stage_b_passed(ledger: L.Ledger) -> bool:
    """Stage B's proof is on record: an exchange-confirmed fill or partial fill of the one production order,
    reconciled, its position matching its fills (`stage_b_recovery.PROOF`, kept through settlement), with nothing
    unresolved and no halt; no invalidation standing (`stage_b_recovery.current_invalidation`: a later contradiction
    found by a recheck, which clearing the halt does not undo); and the ledger is the record: not marked superseded,
    not missing an order its witness saw, and in the isolated sender's folder (where `.kt-exec-state` is) only once
    the migration claimed it. This reads the record only: it cannot see a fill the exchange shows later. The pilot's
    preview and arm read the exchange as well (`recheck_before_pilot`)."""
    try:
        if not stage_b_record.is_record(ledger.path)[0] or stage_b_record.lost(ledger):
            return False
    except stage_b_record.RecordRefused:
        return False
    proof = stage_b_recovery.proof(ledger) or {}
    row = next((r for r in ledger.intents() if r["intent_id"] == proof.get("intent_id")), None)
    return bool(proof.get("proven") and row is not None and row["status"] in (L.FILLED, L.PARTIAL) and row["env"] == "prod"
                and row["order_id"] == proof.get("order_id")) and not ledger.unresolved() and not ledger.halted() \
        and stage_b_recovery.current_invalidation(ledger) is None


def recheck_before_pilot(api, state_dir: str, *, moment: str, clock=None) -> dict:
    """Before the BTC pilot relies on Stage B's proof, at its preview and again at its arm (never in a decision's
    path): the record's own pass, then the proof checked against the exchange's records now (`stage_b_recovery.
    recheck`), with the DATA key, at most RECHECK_PAGES pages a list, no retry. Anything but `valid` refuses, and an
    invalidation it finds is kept in the record (and halts it). A preview made earlier cannot stand in for this: the
    arm reads again. Raises CheckRefused."""
    path = os.path.join(state_dir, stage_b_record.NAME)
    if not os.path.exists(path) or not L.is_ledger(path):
        raise CheckRefused(f"there is no Stage B record in {state_dir}")
    try:
        led = L.Ledger(path, writer=True, clock=clock)
    except L.SingleWriterError:
        raise CheckRefused("another kt command holds Stage B's record (its writer lock): try again once it has ended") from None
    try:
        if not stage_b_passed(led):
            raise CheckRefused("Stage B has not passed on this record (or its proof is invalidated, or the record is halted)")
        data = getattr(api, "data", api)                         # the two keys' client: its data key alone reads
        try:
            r = stage_b_recovery.recheck(data, led, by=f"pilot {moment}", extra=False)      # its requests are counted: no others
        except stage_b_recovery.Refused as e:
            raise CheckRefused(f"its proof could not be checked: {e}") from e
    finally:
        led.close()
    if r["verdict"] != "valid":
        why = (r.get("material") or r.get("incomplete") or r.get("why") or [r["verdict"]])[0]
        raise CheckRefused(f"its proof checked again at the {moment} is {r['verdict']}: {why}"[:600])
    return r


def follow_up(api, ledger: L.Ledger, order_id: str) -> dict:
    """Read-only on the exchange: the market's settlement for a previously submitted check order, shown beside the record
    and not written into it (that is `prodcheck recover --apply`, with its plan and the owner's name). When the record
    holds Stage B's proof and this is the data key, the proof is checked again (`stage_b_recovery.recheck`): a fill or a
    settlement that contradicts the record invalidates it here, and that check keeps the settlement it read."""
    rows = ledger.intents("order_id=?", (order_id,))
    if not rows:
        raise CheckRefused("order id not found in the check ledger")
    listed, more = api.get_settlement(rows[0]["ticker"]), {}
    if stage_b_recovery.proof(ledger) and getattr(api, "key_role", None) == keyscope.DATA:
        try:
            r = stage_b_recovery.recheck(api, ledger, by="follow-up")
            more["proof_recheck"] = {k: r.get(k) for k in ("verdict", "material", "incomplete", "why", "note")}
        except stage_b_recovery.Refused as e:
            more["proof_recheck"] = dict(verdict="refused", why=[str(e)])
        more["stage_b_passed"] = stage_b_passed(ledger)
    return dict(outcome(ledger, rows[0]["run_id"], listed=listed), **more)
