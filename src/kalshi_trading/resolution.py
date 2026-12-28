"""Manual resolution of UNKNOWN intents.

An UNKNOWN intent is an order whose submission outcome was ambiguous. It is
never resent. Normal read-only reconciliation resolves it if the order turns
up. If the order never reached the exchange, the reservation stays locked
until the owner resolves it here, which requires all of:

  * written evidence from the owner (what they checked, where, when);
  * a minimum age since the send, so a slow exchange read cannot be mistaken
    for absence;
  * no answer of its own on record that reported a fill (it did arrive then,
    whatever the lists show);
  * a fresh read-only reconciliation at resolution time showing the client
    order id is not on the exchange, that every exchange fill on the market
    belongs to an order this ledger knows, that the position matches the
    ledger, and that nothing is resting there.

Only then is the intent marked RESOLVED_ABSENT and its reservation released.
The halt is not cleared here; that stays a separate deliberate step.
"""
from __future__ import annotations

from . import ledger as L
from .money import ZERO, dec

MIN_AGE_MS = 10 * 60 * 1000
MIN_EVIDENCE_CHARS = 40


class ResolutionRefused(Exception):
    pass


def resolve_unknown_absent(ledger: L.Ledger, api, intent_id: str, *, evidence: str, by: str,
                           account: str, min_age_ms: int = MIN_AGE_MS) -> dict:
    row = ledger.intent(intent_id)
    if row is None:
        raise ResolutionRefused("no such intent")
    if row["status"] != L.UNKNOWN:
        raise ResolutionRefused(f"intent is {row['status']}, not UNKNOWN; nothing to resolve")
    if ledger.get_meta("binding") != f"{api.env}|{account}":
        raise ResolutionRefused("this exchange connection is not the environment/account the ledger is bound to")
    if not by.strip() or len(evidence.strip()) < MIN_EVIDENCE_CHARS:
        raise ResolutionRefused(f"resolution needs the owner's name and at least {MIN_EVIDENCE_CHARS} characters of "
                                "evidence (what was checked on the exchange, where, and when)")
    age = ledger.now() - (row["send_ts"] or row["created_ts"])
    if age < min_age_ms:
        raise ResolutionRefused(f"intent is only {age} ms old; wait at least {min_age_ms} ms before declaring it absent")
    told = ledger.acknowledged_fill(intent_id)
    if told:
        raise ResolutionRefused(f"its own answer reported {told} filled: the order arrived and was filled, whatever the exchange's lists show")

    ticker = row["ticker"]
    found = api.find_order_by_client_id(ticker, row["client_order_id"])
    if found is not None:
        raise ResolutionRefused(f"the order exists on the exchange as {found.order_id}; run reconciliation instead")
    known_orders = {r["order_id"] for r in ledger.intents("ticker=?", (ticker,)) if r["order_id"]}
    cursor, seen, checked = None, set(), 0
    while True:
        page, cursor = api.get_fills(ticker=ticker, cursor=cursor)
        for f in page:
            checked += 1
            if f.order_id not in known_orders:
                raise ResolutionRefused(f"exchange fill {f.fill_id} on {ticker} belongs to order {f.order_id}, which "
                                        "this ledger does not know; the UNKNOWN order may have executed")
        if not cursor or cursor in seen:
            break
        seen.add(cursor)
    expected = ZERO
    if not any(s["ticker"] == ticker for s in ledger.settlements()):
        for f in ledger.fills("ticker=?", (ticker,)):
            expected += dec(f["count"]) if f["side"] == "yes" else -dec(f["count"])
    actual = api.get_position(ticker)
    if actual != expected:
        raise ResolutionRefused(f"exchange position {actual} on {ticker} differs from the ledger's {expected}")
    if api.resting_orders(ticker):
        raise ResolutionRefused(f"there are resting orders on {ticker}")

    record = dict(intent_id=intent_id, client_order_id=row["client_order_id"], by=by, evidence=evidence.strip(),
                  age_ms=age, exchange_fills_checked=checked, exchange_position=str(actual),
                  released=row["charged"], resolved_ts=ledger.now())
    ledger.update_intent(intent_id, status=L.RESOLVED_ABSENT, charged="0", terminal_ts=ledger.now(),
                         detail=f"owner-resolved absent by {by}: {evidence.strip()[:200]}")
    with ledger.tx():
        ledger.journal("unknown_resolved_absent", record)
    return record
