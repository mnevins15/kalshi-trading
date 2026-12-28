"""Manual resolution of UNKNOWN intents.

An UNKNOWN intent is an order whose submission outcome was ambiguous. It is
never resent. Normal read-only reconciliation resolves it if the order turns
up. If the order never reached the exchange, the reservation stays locked
until the owner resolves it here, which requires all of:

  * written evidence from the owner (what they checked, where, when);
  * a minimum age since the send, so a slow exchange read cannot be mistaken
    for absence;
  * no answer of its own on record that reported a fill, and no order id of
    the exchange's (it did arrive then, whatever the lists show now);
  * a fresh read-only reconciliation at resolution time showing the client
    order id is not on the exchange, live or archived (an ended order leaves
    the live list after about two weeks), that every exchange fill on the
    market, live or archived, belongs to an order this ledger knows, that a
    settlement of the market, if one is listed, is what the ledger's own fills
    make (a contract that lost pays nothing, and a settled position reads 0),
    that the position matches the ledger, and that nothing is resting there.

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


def _more_than_known(st: dict, ledger: L.Ledger, ticker: str) -> str:
    """Why a settlement the exchange lists is not what this ledger's own fills make ("" when it is)."""
    bought = {side: sum((dec(f["count"]) for f in ledger.fills("ticker=? AND side=?", (ticker, side))), ZERO) for side in ("yes", "no")}
    if not any(bought.values()):
        return "the exchange lists a settlement of this market, and the ledger holds no fill in it: something was held there"
    pairs = min(bought.values())                   # opposing contracts net out and are paid at once
    left = {side: n - pairs for side, n in bought.items()}
    if st["result"] not in left or dec(st["payout"]) != left[st["result"]]:
        return f"the market settled {st['result']!r} and paid {st['payout']}, which the ledger's own fills do not make"
    counts = [(st.get("raw") or {}).get(k) for k in ("yes_count_fp", "no_count_fp")]
    if None in counts:
        return "the market's settlement does not say how many contracts it counts"
    if [dec(str(n)) for n in counts] not in (list(bought.values()), list(left.values())):     # before or after netting: not documented
        return (f"the market's settlement counts {counts[0]} YES and {counts[1]} NO, and the ledger's own fills make {bought['yes']} and "
                f"{bought['no']}: a contract that lost pays nothing, and it is missing here")
    return ""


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
    if row["order_id"]:
        raise ResolutionRefused(f"the exchange has shown this order before, as {row['order_id']}: it arrived, whatever the lists show now. "
                                "Run the read-only recovery again later")

    ticker = row["ticker"]
    found = api.find_order_by_client_id(ticker, row["client_order_id"])
    if found is not None:
        raise ResolutionRefused(f"the order exists on the exchange as {found.order_id}; run reconciliation instead")
    for o in api.order_records(ticker, historical=True):
        if o.get("client_order_id") == row["client_order_id"]:
            raise ResolutionRefused(f"the order is in the exchange's archive as {o.get('order_id')}; run the read-only recovery instead")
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
    for f in api.fill_records(ticker=ticker, historical=True):
        checked += 1
        if f.get("order_id") not in known_orders:
            raise ResolutionRefused(f"archived exchange fill {f.get('fill_id')} on {ticker} belongs to order {f.get('order_id')}, which "
                                    "this ledger does not know; the UNKNOWN order may have executed")
    st = api.get_settlement(ticker)
    more = _more_than_known(st, ledger, ticker) if st else ""
    if more:
        raise ResolutionRefused(more)
    expected, recorded = ZERO, any(s["ticker"] == ticker for s in ledger.settlements())
    if not recorded:
        for f in ledger.fills("ticker=?", (ticker,)):
            expected += dec(f["count"]) if f["side"] == "yes" else -dec(f["count"])
    actual = api.get_position(ticker)
    if actual != expected:
        raise ResolutionRefused(f"exchange position {actual} on {ticker} differs from the ledger's {expected}" + (
            "; the market has settled and this ledger has not recorded it: run the read-only recovery first, it does" if st and not recorded else ""))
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
