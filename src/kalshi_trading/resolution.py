"""`kt resolve-unknown`: Kalshi's own written statement about one order, put on record beside it.

An order is final here only when its end is proven (`finality`). Where the exchange's direct answer to it was lost, its
lists cannot prove that less than the whole order was filled: they are updated after the fact, and nothing says how long
after. Time, an empty page, a flat position and a look at the website prove no more than the lists do. What is left is to
ask Kalshi about that exact order, and to record its answer here: how many contracts were filled, when Kalshi said so,
and its words.

Recording it settles nothing. The statement stands where the exchange's own answer would have stood, and `kt prodcheck
recover` (Stage B) or `kt pilot recover` then judges the order with it and shows what it would write; those two alone
write an outcome, each into its own ledger. Refused here: an order whose own answer is on record, or that is not open; a
statement that does not name the order, that is older than it, or that gives less than the exchange's records show now.
An order still marked SENT (its process was killed before an answer was stored) is open too: while that process ran, the
ledger's writer lock would keep this one out.

A zero is a count as well. "We cannot find it" and "our systems do not show it" say what an empty list says, and are not one.

Read-only on the exchange. Nothing is sent, no reservation is released and no halt is cleared.
"""
from __future__ import annotations

import datetime as dt
import json
from decimal import Decimal, InvalidOperation

from . import ledger as L
from .exchange import ExchangeError
from .modes.stage_b_recovery import Incomplete, Inconsistent, digest, evidence, fills_of
from .money import ZERO, dec

MIN_STATEMENT_CHARS = 40
JOURNAL = "stated_fill"


class ResolutionRefused(Exception):
    pass


def _count(text, row) -> Decimal:
    try:
        n = Decimal(str(text))
        ok = n.is_finite() and ZERO <= n <= dec(row["count"]) and n == n.quantize(Decimal("0.01"))
    except InvalidOperation:
        ok = False
    if not ok:
        raise ResolutionRefused(f"--filled is the number of contracts Kalshi says were filled: from 0 to {row['count']}, in hundredths at most")
    return n


def _said_at(text: str, row, now: int) -> int:
    try:
        t = dt.datetime.fromisoformat(str(text).strip())
    except ValueError:
        t = None
    if t is None or t.tzinfo is None:
        raise ResolutionRefused("--answered-at is when Kalshi gave the statement, with its time zone, for example 2027-01-05T14:30:00-05:00")
    ms = int(t.timestamp() * 1000)
    if not (row["send_ts"] or row["created_ts"]) < ms <= now:
        raise ResolutionRefused("Kalshi's statement must be from after the order was sent, and not from the future")
    return ms


def propose(ledger: L.Ledger, api, intent_id: str, *, filled, answered_at: str, statement: str, account: str) -> dict:
    """What would be recorded, and the code that records exactly it. The ledger may be open read-only; nothing is
    written. Raises `ResolutionRefused`."""
    row, now, text = ledger.intent(intent_id), ledger.now(), " ".join(str(statement).split())
    if row is None:
        raise ResolutionRefused("no such intent")
    if row["status"] not in (L.SENT, L.UNKNOWN, L.ACKED):
        raise ResolutionRefused(f"intent is {row['status']}: a statement is for an order that was sent and whose outcome is still open" + (
            ". Run the read-only recovery first" if row["status"] in L.NON_TERMINAL else ""))
    if ledger.get_meta("binding") != f"{api.env}|{account}":
        raise ResolutionRefused("this exchange connection is not the environment/account the ledger is bound to")
    told = ledger.acknowledged_fill(intent_id)
    if told is not None:
        raise ResolutionRefused(f"the exchange's own answer to this order is on record ({told} filled): no statement stands above it. Run the read-only "
                                "recovery again later")
    n = _count(filled, row)
    if len(text) < MIN_STATEMENT_CHARS or not any(k and k in text for k in (row["client_order_id"], row["order_id"])):
        raise ResolutionRefused(f"--statement is Kalshi's answer about this exact order: at least {MIN_STATEMENT_CHARS} characters, its reference and its "
                                f"words, naming the order ({row['client_order_id']}" + (f" or {row['order_id']}" if row["order_id"] else "") + ")")
    new = dict(filled=str(n), answered_ts=_said_at(answered_at, row, now), text=text)
    try:
        orders = [o for o in evidence(api, row["ticker"])["orders"].values() if o.client_order_id == row["client_order_id"]]
        listed = max([ZERO] + [max(o.filled, sum((f.count for f in fills_of(api, row["ticker"], o.order_id)), ZERO)) for o in orders])
    except (Incomplete, Inconsistent, ExchangeError) as e:
        raise ResolutionRefused(f"the exchange's own records could not be read whole beside the statement: {type(e).__name__}: {e}") from None
    if listed > n:
        raise ResolutionRefused(f"the exchange's own records show {listed} of this order filled, more than the {n} of the statement: one of them is wrong. "
                                "Run the read-only recovery, and ask Kalshi again")
    old = ledger.statement(intent_id)
    if old and all(old.get(k) == v for k, v in new.items()):
        raise ResolutionRefused("exactly this statement is on record already")
    return dict(intent_id=intent_id, client_order_id=row["client_order_id"], order_id=row["order_id"], status=row["status"], count=row["count"],
                charged=row["charged"], statement=new, replaces=old, listed_now=str(listed),
                plan=digest(dict(intent=intent_id, status=row["status"], order_id=row["order_id"], new=new, old=old))[:12])


def record(ledger: L.Ledger, api, intent_id: str, *, plan: str, by: str, **given) -> dict:
    """The statement `propose` showed, recorded if everything is as it was shown: beside the order, in one transaction
    with its journal line, which also keeps the statement it replaces. The order itself stays as it is."""
    if not by.strip():
        raise ResolutionRefused("a statement is recorded under your name (--by)")
    p = propose(ledger, api, intent_id, **given)
    if p["plan"] != plan.strip():
        raise ResolutionRefused("this is not what the code you named stands for: nothing was recorded. Run it without --apply and read it again")
    kept = dict(p["statement"], by=by.strip(), recorded_ts=ledger.now())
    with ledger.tx() as db:
        db.execute("INSERT INTO meta(k,v) VALUES(?,?) ON CONFLICT(k) DO UPDATE SET v=excluded.v", (L.STATED_FILL + intent_id, json.dumps(kept, sort_keys=True)))
        ledger.journal(JOURNAL, dict(intent_id=intent_id, client_order_id=p["client_order_id"], statement=kept, replaces=p["replaces"], plan=p["plan"]))
    return dict(p, statement=kept)
