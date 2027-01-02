"""`kt prodcheck recover`: what became of Stage B's one order, from the exchange's own records, read-only there.

Two steps, at any time later, with the STOP switches set and Stage B switched off. Both read with the DATA key alone,
GET only: its key list when needed, every order and fill of the one market, live and archived, the archive's cutoff, and
the market's settlement or, while there is none, the position.
  `inspect` (the default)  shows what the record holds, what the exchange shows and exactly what an apply would write.
                           It opens the record read-only and writes nothing.
  `apply`                  the owner's separate step. Under the record's writer lock it reads everything again and
                           writes the plan only if it is still the one whose code the owner gives, under the owner's
                           name: one transaction, with one journal line (`stage_b_recover`) that keeps the row it
                           replaced. A crash leaves all of it or none of it; a repeat finds nothing to apply.
Neither sends, changes, cancels or resends an order, arms anything or clears a halt; an apply that changes the order
leaves the record halted, for the owner's review.

Which account. Before anything about the order is read, the data key must be shown to read the attempt's account: it
is the data key the attempt's own preview proved (its fingerprint, in the record), or a data key whose key list shows
the attempt's execution key. The order's `user_id` must then be the identity the record pinned, when both exist.

How the order is found. Kalshi's order lists have no client-id filter and a fill carries no client id
(docs/KALSHI_API_NOTES.md): every order of the unrelated market in subaccount 0 is read, live and archived, each list
to its end, and the order whose `client_order_id` is exactly this intent's is the order. Its fills are joined by
`order_id`, live and archived (the archive cannot filter by order), and a fill seen in both tiers is counted once.

What is checked before anything is believed: the order's client id, market, side (`outcome_side`, `book_side`), type,
YES price (exactly the wire price), size, subaccount (0, or not reported), user id and a terminal status; each fill's
order, market, side, size, paid price (never beyond the economic limit) and fee; that the fills add up to the order's
filled count, fees and cost, and cost no more than its reservation; and that the fills the record already holds are the
exchange's.

When it is final (`finality.py`, one rule for every process here; `outcome` applies it, for `kt pilot recover` too). A
whole fill is. Anything less is only where the order's own answer (or, that answer lost, Kalshi's written statement about
it, `resolution.py`) reported the same count, or, for a partial fill, where the market's settlement counts and pays exactly
the fills listed and the account had no other order in that market. It also needs a position, or a settlement, that the
account's listed orders explain. The time that has passed, an empty page, a 404, the archive and a position of zero prove
nothing. An order that no list shows is closed only where it was never sent (no SENT mark, which is stored before the one
write), where the exchange's own answer refused it with a documented code, or on Kalshi's statement that nothing of it
filled. Records that are behind, or could not be read, change nothing: the order stays open and its whole reservation
held. Records that contradict each other, or the record, change nothing either, and are reported as that; so is a position
or a settlement that the account's listed orders do not explain, beside an attempt the record closed with nothing filled.

The market's settlement is recorded here only where it counts and pays exactly the attempt's fills; its P&L is stated only
then. An apply also keeps every row its own fresh read was given, whole (`stage_b_evidence`); an inspection keeps nothing.
`prodcheck status` keeps the settlement row it reads where it uses this record, and keeps nothing where it reads the
exchange alone (the proof's own check, below, is what asks for it on the day the market settles).

Stage B's proof (`stage_b_proof`), stored by an apply here or by `prodcheck.execute`, once: an exchange-confirmed fill or
partial fill, with the position matching the fills while the market was still open. A partial fill whose end stands on a
written statement is no proof. It is kept through settlement. An attempt that filled nothing, was rejected or failed is
spent and does not qualify. No second attempt is authorized.

The proof checked again (`recheck`). A stored proof cannot see a later fill by itself: nothing reads the exchange
unless a command asks. `recheck` reads, with the data key, at most two pages of each of the four lists (the order, live
and archived; its fills, live and archived), then the settlement, and while there is none the position; and compares
them with the record: the order's terms and totals, every fill (one the record lacks, one that reads differently),
and the settlement's result, payout, counts, fee and cost, or the position, against the record's fills. Every row it reads is
kept whole first (`stage_b_evidence`). Unless the pilot asks, the settlement is asked for even where the order's own lists could
not be read, and once it is listed the market's settled position (kept, not compared) and its own record (kept, and its result
compared). It runs on demand (`kt prodcheck recheck`), in `kt prodcheck status` (the follow-up), and at the BTC
pilot's preview and again at its arm (`prodcheck.recheck_before_pilot`), never in a decision's path. Its verdicts:
  valid       every record agrees with the record; stored as the last check (`stage_b_proof_checked`)
  incomplete  something could not be read, or reads as an earlier state (a 404, an order or fill listed late, a rate
              limit, a settlement not yet published while the position reads zero), or the settlement this record kept is
              listed no more: nothing is concluded, nothing is invalidated, and the pilot refuses
  invalid     a contradiction: the proof is invalidated (`stage_b_proof_invalid`, durable) and the record halts. The
              invalidation stands until the owner's reviewed reinstatement names it; clearing the halt does not touch
              it, and `prodcheck.stage_b_passed` is false while it stands
Reinstating (`review`, then `reinstate`): a fresh read must show the order's own records consistent (its fills add up
to its filled count, fees and cost; every fill within its terms and limit; the cost with fees within the reservation;
no fill the record holds changed), and the settlement or the position must match the order's fills as they read now.
Then the owner's phrase, bound to the invalidation, to those records and to what will be written, applies them in one
transaction (the fills the record lacked added, the order's totals updated, the proof restated) and records the
reinstatement. The halt stays for the owner to clear. Nothing here writes to the exchange.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import time
import uuid
from collections import Counter
from dataclasses import dataclass, field, replace
from datetime import datetime
from decimal import ROUND_FLOOR, Decimal, InvalidOperation

from .. import finality, keyscope
from .. import ledger as L
from .. import stage_b_evidence
from ..exchange import ExchangeError, RateLimited
from ..money import ONE, ZERO, MoneyError, dec

PROOF = "stage_b_proof"
JOURNAL = "stage_b_recover"
MIN_AGE_MS = 10 * 60 * 1000              # an order without a SENT mark is left alone this long: its process may still be ending


class Refused(Exception):
    """Nothing was read about the order and nothing was changed."""


class Inconsistent(Exception):
    """Two records disagree: the record halts and the order stays as it was."""


class OtherAccount(Inconsistent):
    """The order's own record names another account than the one the record pinned."""


class Incomplete(Exception):
    """A record is missing what this check needs: nothing is changed."""


@dataclass(frozen=True)
class VenueOrder:
    order_id: str
    client_order_id: str
    ticker: str
    side: str | None              # outcome_side (or the deprecated side)
    book_side: str | None
    type: str | None
    status: str
    yes_price: Decimal
    count: Decimal
    filled: Decimal
    fees: Decimal | None
    fill_cost: Decimal | None
    subaccount: int | None
    user_id: str | None
    tier: str
    remaining: Decimal | None = None
    also: tuple = ()              # its other copies, where a list showed it again (`joined`)

    def stated(self, name: str) -> list:
        """What its copies state for `name`, each value once. Two lists may round one fee differently."""
        return list(dict.fromkeys(v for v in (getattr(o, name) for o in (self, *self.also)) if v is not None))


@dataclass(frozen=True)
class VenueFill:
    fill_id: str
    order_id: str
    ticker: str
    side: str
    count: Decimal
    paid: Decimal                 # price paid per contract for `side`
    fee: Decimal
    ts: int | None
    tier: str
    raw: dict
    also: tuple = ()              # its other copies (`joined`)

    @property
    def price(self) -> Decimal:   # the engine's name for it (`exchange.Fill`), which `finality` reads
        return self.paid


def _d(v, what) -> Decimal:
    try:
        return dec(str(v))
    except (InvalidOperation, TypeError, ValueError):
        raise Incomplete(f"{what} is not a number ({v!r})") from None


def _opt(d, *names) -> Decimal | None:
    vals = [(n, d.get(n)) for n in names if d.get(n) is not None]
    return None if not vals else sum((_d(v, n) for n, v in vals), ZERO)


def _ms(v) -> int | None:
    if v is None or isinstance(v, bool):
        return None
    if isinstance(v, int):
        return v if v > 10**11 else v * 1000
    try:
        return int(datetime.fromisoformat(str(v).replace("Z", "+00:00")).timestamp() * 1000)
    except ValueError:
        return None


def _outcome(d: dict) -> str | None:
    """Which outcome an order or a fill is for: `outcome_side`; in a record without it the deprecated `side` with its `action`
    ("buy-yes and sell-no produce 'yes'; buy-no and sell-yes produce 'no'"). Beside `outcome_side` those two are not compared:
    how Kalshi fills them for an order of the present form is not stated."""
    side = d.get("side")
    return d.get("outcome_side") or ({"yes": "no", "no": "yes"}.get(side) if d.get("action") == "sell" else side)


def _subaccount(d: dict, what: str) -> int | None:
    try:
        return None if d.get("subaccount_number") is None else int(d["subaccount_number"])
    except (TypeError, ValueError):
        raise Incomplete(f"{what} has an unreadable subaccount_number ({d['subaccount_number']!r})") from None


def parse_order(d: dict, tier: str) -> VenueOrder:
    if not isinstance(d, dict):
        raise Incomplete(f"an order record of the {tier} list is not an object")
    for k in ("order_id", "client_order_id", "ticker", "status", "yes_price_dollars", "initial_count_fp", "fill_count_fp"):
        if d.get(k) is None:
            raise Incomplete(f"an order record of the {tier} list has no {k}")
    side = _outcome(d)
    if side is None and d.get("book_side") is None:
        raise Incomplete(f"order {d['order_id']} does not say its side (neither outcome_side nor book_side)")
    return VenueOrder(str(d["order_id"]), str(d["client_order_id"]), str(d["ticker"]), side, d.get("book_side"), d.get("type"),
                      str(d["status"]), _d(d["yes_price_dollars"], "yes_price_dollars"), _d(d["initial_count_fp"], "initial_count_fp"),
                      _d(d["fill_count_fp"], "fill_count_fp"), _opt(d, "taker_fees_dollars", "maker_fees_dollars"),
                      _opt(d, "taker_fill_cost_dollars", "maker_fill_cost_dollars"), _subaccount(d, f"order {d['order_id']}"),
                      d.get("user_id") or None, tier, _opt(d, "remaining_count_fp"))


def parse_fill(d: dict, tier: str) -> VenueFill:
    if not isinstance(d, dict):
        raise Incomplete(f"a fill record of the {tier} list is not an object")
    for k in ("fill_id", "order_id", "ticker", "count_fp", "fee_cost"):
        if d.get(k) is None:
            raise Incomplete(f"a fill record of the {tier} list has no {k}")
    side = _outcome(d)
    if side not in ("yes", "no"):
        raise Incomplete(f"fill {d['fill_id']} does not say its side")
    price = d.get(f"{side}_price_dollars")
    if price is None:
        raise Incomplete(f"fill {d['fill_id']} has no {side}_price_dollars")
    return VenueFill(str(d["fill_id"]), str(d["order_id"]), str(d["ticker"]), side, _d(d["count_fp"], "count_fp"),
                     _d(price, f"{side}_price_dollars"), _d(d["fee_cost"], "fee_cost"), _ms(d.get("created_time")), tier, d)


def own_place(f: VenueFill) -> None:
    """Every copy of an order's fill is of the market and the subaccount it was read for, as far as it names them
    (`market_ticker`: "legacy field name, same as ticker")."""
    for d in (x.raw for x in (f, *f.also)):
        if d.get("market_ticker") not in (None, f.ticker):
            raise Inconsistent(f"fill {f.fill_id} names two markets, {f.ticker} and {d['market_ticker']}")
        if _subaccount(d, f"fill {f.fill_id}") not in (None, 0):
            raise Inconsistent(f"fill {f.fill_id} states subaccount {d['subaccount_number']}")


# An order's record as it is compared between the two tiers, and what one may leave out of it: `subaccount_number` is documented as
# optional, and nothing says that an archived copy states all that the live one does. The order's own fills carry the rest.
# Its type, its fee total and its fill cost are not compared with each other but each copy's with the order that was sent and with
# the fills (`check_order`, `apart`), and so is a fill's fee (`one_fee`): Kalshi does not say which of its records show a fee before
# its rounding and which after, so the two copies of one order may show the same fee as two figures.
ORDER_FIELDS = ("client_order_id", "ticker", "side", "book_side", "yes_price", "count", "filled", "status", "subaccount", "user_id")
MAY_OMIT = ("side", "book_side", "subaccount", "user_id")
FILL_FIELDS = ("order_id", "ticker", "side", "count", "paid")
MOVES = ("filled", "status")                     # what may have changed between two readings of one list: the rest of a record never does


def joined(have, also, fields, what: str):
    """A record that was listed twice, as one that keeps the other copy beside it. What both state of `fields` must be the
    same. A difference is a contradiction, but for what moves within one list while it is read (`MOVES`: incomplete). What
    only one of them states is taken from it, and so checked like the rest."""
    for f in fields:
        a, b = getattr(have, f), getattr(also, f)
        if a != b and not (f in MAY_OMIT and None in (a, b)):
            if have.tier != also.tier:
                raise Inconsistent(f"{what} differs between the live list and the archive: its {f} is not the same")
            if f in MOVES:
                raise Incomplete(f"{what} was listed twice and reads differently (its {f}): the list changed while it was read")
            raise Inconsistent(f"{what} was listed twice and its {f} is not the same")
    return replace(have, also=(*have.also, also), **{f: getattr(also, f) for f in fields if getattr(have, f) is None})


def one_fee(fills: list[VenueFill]) -> list[VenueFill]:
    """These fills, each with the one fee its copies make: where the two lists differ by less than rounding explains the larger,
    which is what the budget is charged. That is less than a unit: a fill's fee is rounded up by less than one, and the one
    given back to it for the order's earlier fills is a whole one. (A unit is never given back to a fill that owes less than
    it, so from the third fill on more than one can come back at once: one fewer than the order's fills, at the most.) Two fees
    in one list: it moved while it was read. A list without a fee beside one with it is behind. Any other difference is a
    contradiction."""
    many, out = Counter(f.order_id for f in fills), []
    for f in fills:
        says = {(x.tier, x.fee) for x in (f, *f.also)}
        fees = {fee for _, fee in says}
        if len(says) > len({tier for tier, _ in says}):
            raise Incomplete(f"fill {f.fill_id} was listed twice and reads differently (its fee): the list changed while it was read")
        if len(fees) > 1 and ZERO in fees:
            raise Incomplete(f"fill {f.fill_id} shows its fee in one list and none in the other: one of them is behind")
        if max(fees) - min(fees) >= finality.FEE_UNIT * max(1, many[f.order_id] - 1):
            raise Inconsistent(f"fill {f.fill_id} differs between the live list and the archive: its fee reads {min(fees)} and {max(fees)}")
        out.append(f if len(fees) == 1 else replace(f, fee=max(fees)))
    return out


def apart(o: VenueOrder, fees: list, cost: Decimal) -> list[tuple[str, bool, Decimal]]:
    """Where the order's own fee total or fill cost is not what its fills make (`fees`: each one's; `cost`): what it says; whether no
    copy of the order agrees with them, which is the order's own record against them, or one does and another does not,
    which is the exchange's two lists against each other, and proves nothing; and the figure."""
    out = []
    for name, differs in (("fees", lambda v: finality.fees_apart(v, fees)),
                          ("fill_cost", lambda v: "" if v == cost else f"reports a fill cost of {v}, its fills {cost}")):
        stated = o.stated(name)
        wrong = [(v, say) for v in stated if (say := differs(v))]
        if wrong:
            (v, say), alone = wrong[0], len(wrong) < len(stated)
            out.append((say + (" (its other copy agrees with them: one of the exchange's two lists is behind, or rounds otherwise)" if alone else ""), not alone, v))
    return out


def binding_of(ledger: L.Ledger, row) -> dict | None:
    """The keys this attempt was sent with: its own preview (stored with its single-use authorization), else the
    record's execution Stage A."""
    r = ledger.db.execute("SELECT preview FROM authorizations WHERE run_id=?", (row["run_id"],)).fetchone()
    if r is not None:
        return json.loads(r["preview"])
    st = ledger.get_meta(f"stage_a:{keyscope.EXECUTION}")
    return json.loads(st) if st else None


def account_proof(api, ledger: L.Ledger, row) -> dict:
    """Before anything about the order is read: the data key reads the attempt's account (module docstring)."""
    if getattr(api, "key_role", None) != keyscope.DATA:
        raise Refused(f"recovery reads with the data key only; this client holds the {getattr(api, 'key_role', None)} key")
    if row["env"] != api.env:
        raise Refused(f"the attempt was made on {row['env']!r}, this client reads {api.env!r}")
    b = binding_of(ledger, row)
    if not b or not b.get("data_key_fingerprint") or not b.get("key_fingerprint"):
        raise Refused("the record holds no key binding for this attempt (no preview, no execution Stage A): the owner "
                      "establishes the account from the exchange's website records")
    if int(getattr(api, "subaccount", 0) or 0) != int(b.get("subaccount", 0) or 0):
        raise Refused(f"the attempt used subaccount {b.get('subaccount', 0)}; this client reads subaccount {api.subaccount}")
    fp = keyscope.fingerprint(str(api.key_id))
    if fp == b["data_key_fingerprint"]:
        return dict(data_key=fp, how="the data key the attempt's preview proved on this account")
    try:
        listing = api.list_api_keys()
    except Exception as e:  # noqa: BLE001 - every failure to read the list refuses; none is retried
        raise Refused(f"this is not the attempt's data key, and its key list could not be read ({type(e).__name__})") from e
    listed = {keyscope.fingerprint(str(k.get("api_key_id"))) for k in (listing or {}).get("api_keys", []) if isinstance(k, dict)}
    if fp in listed and b["key_fingerprint"] in listed:
        return dict(data_key=fp, how="a new data key whose own key list shows the attempt's execution key")
    raise Refused("this data key is not the one the attempt's preview proved, and its key list does not show the attempt's "
                  "execution key: it may read another account. Nothing about the order was read")


def _records(fn, *a, pages: int | None = None, **k):
    """A list read to its end, or to `pages` pages (then `ExchangeError`, never a partial list)."""
    return fn(*a, **k) if pages is None else fn(*a, pages=pages, **k)


def evidence(api, ticker: str, *, cutoff: bool = True, pages: int | None = None) -> dict:
    """Every order the exchange holds for this market in this subaccount, both tiers, each list read to its end.
    Raises (RateLimited, ExchangeError, Incomplete, Inconsistent) rather than return a partial picture."""
    cut = api.historical_cutoff() if cutoff else None
    orders: dict[str, VenueOrder] = {}
    for tier, hist in (("live", False), ("archive", True)):
        for d in _records(api.order_records, ticker, historical=hist, pages=pages):
            o = parse_order(d, tier)
            orders[o.order_id] = o if o.order_id not in orders else joined(orders[o.order_id], o, ORDER_FIELDS, f"order {o.order_id}")
    return dict(cutoff=cut, orders=orders)


def fills_of(api, ticker: str, order_id: str, *, pages: int | None = None) -> list[VenueFill]:
    seen: dict[str, VenueFill] = {}
    others = set()
    for tier, hist in (("live", False), ("archive", True)):
        for d in _records(api.fill_records, ticker=ticker, order_id=None if hist else order_id, historical=hist, pages=pages):
            f = parse_fill(d, tier)
            if f.order_id != order_id:
                if not hist:
                    raise Inconsistent(f"the live fills read for order {order_id} include fill {f.fill_id} of order {f.order_id}")
                others.add(f.fill_id)             # the archive cannot filter by order: another order's fill
                continue
            own_place(f)
            seen[f.fill_id] = f if f.fill_id not in seen else joined(seen[f.fill_id], f, FILL_FIELDS, f"fill {f.fill_id}")
    if twice := sorted(others & set(seen)):
        raise Inconsistent(f"fill {twice[0]} is listed for order {order_id} and, in the archive, for another one too")
    return sorted(one_fee(list(seen.values())), key=lambda f: (f.ts or 0, f.fill_id))


def check_order(o: VenueOrder, row, pinned: str | None) -> None:
    bad = []
    if o.client_order_id != row["client_order_id"]:
        bad.append(f"client id {o.client_order_id!r}")
    if o.ticker != row["ticker"]:
        bad.append(f"market {o.ticker}")
    if o.side is not None and o.side != row["side"]:
        bad.append(f"outcome_side {o.side} (the intent bought {row['side']})")
    if o.book_side is not None and o.book_side != row["book_side"]:
        bad.append(f"book_side {o.book_side} (the intent was a {row['book_side']})")
    bad += [f"type {t}" for t in o.stated("type") if t != "limit"]
    if o.yes_price != dec(row["wire_price"]):
        bad.append(f"YES price {o.yes_price} (the wire price was {row['wire_price']})")
    if o.count != dec(row["count"]):
        bad.append(f"size {o.count} (the intent was {row['count']})")
    if o.subaccount not in (None, 0):
        bad.append(f"subaccount {o.subaccount}")
    if o.filled < ZERO or o.filled > o.count:
        bad.append(f"filled {o.filled} of {o.count}")
    elsewhere = bool(pinned and o.user_id and o.user_id != pinned)
    if elsewhere:
        bad.append("a user id other than the one this record pinned")
    if row["order_id"] and o.order_id != row["order_id"]:
        bad.append(f"order id {o.order_id} (the record holds {row['order_id']})")
    if o.status == "resting":
        bad.append("status resting (an immediate-or-cancel order never rests)")
    if bad:
        raise (OtherAccount if elsewhere else Inconsistent)(f"order {o.order_id} does not match intent {row['intent_id']}: " + "; ".join(bad))
    if left := [r for r in o.stated("remaining") if not ZERO <= r <= o.count - o.filled]:
        raise Incomplete(f"order {o.order_id} reports {left[0]} remaining of {o.count} with {o.filled} filled: its own counts do not agree")


def _as_held(fills: list[VenueFill], held) -> list[VenueFill]:
    """One order's fills as listed now, each with the fee the ledger holds for it (`held`: its rows) where none of these fees,
    nor all of them together, have changed by a unit for each fill of the order. So little is a rounding, or a fee that
    `finality.fee_missing` did not wait for, on record since: the ledger's stand, and it is no contradiction. A larger
    change is left to be seen."""
    kept, near = {h["fill_id"]: dec(h["fee"]) for h in held}, finality.FEE_UNIT * len(fills)
    moved = [f.fee - kept.get(f.fill_id, f.fee) for f in fills]
    if any(abs(m) >= near for m in (*moved, sum(moved, ZERO))):
        return fills
    return [replace(f, fee=f.fee - m) for f, m in zip(fills, moved)]


def check_fills(fills: list[VenueFill], o: VenueOrder, row, held) -> tuple[Decimal, Decimal, Decimal]:
    limit = dec(row["economic_limit"])
    for f in fills:
        own_place(f)
        if f.ticker != row["ticker"] or f.side != row["side"] or f.count <= ZERO or f.fee < ZERO:
            raise Inconsistent(f"fill {f.fill_id} does not match intent {row['intent_id']}")
        if f.paid > limit or f.paid <= ZERO or f.paid >= ONE:
            raise Inconsistent(f"fill {f.fill_id} paid {f.paid}, beyond the economic limit {limit}")
    got = {f.fill_id: f for f in fills}
    for h in held:
        f = got.get(h["fill_id"])
        if f is None:
            raise Inconsistent(f"the record holds fill {h['fill_id']} of order {o.order_id}, which the exchange does not show")
        if (dec(h["count"]), dec(h["price"]), dec(h["fee"]), h["side"]) != (f.count, f.paid, f.fee, f.side):
            raise Inconsistent(f"the record's fill {h['fill_id']} differs from the exchange's")
    filled = sum((f.count for f in fills), ZERO)
    cost = sum((f.count * f.paid for f in fills), ZERO)
    fee = sum((f.fee for f in fills), ZERO)
    if filled > o.filled:
        raise Inconsistent(f"the fills of order {o.order_id} add up to {filled}, more than its filled count {o.filled}")
    if filled < o.filled:
        raise Incomplete(f"the fills of order {o.order_id} published so far add up to {filled} of {o.filled}: not yet complete")
    for say, no_copy_agrees, _figure in apart(o, [f.fee for f in fills], cost):
        if not no_copy_agrees:
            raise Incomplete(f"order {o.order_id} {say}")
        if say.startswith("reports fees") and fee < max(o.stated("fees")):
            raise Incomplete(f"order {o.order_id} {say}: a fee is not on record yet")
        raise Inconsistent(f"order {o.order_id} {say}")
    return filled, cost, fee


MONEY = ("filled_count", "actual_cost", "actual_fee", "charged")
NOTHING = {k: "0" for k in MONEY}


def never_sent(row, now: int) -> bool:
    """No SENT mark, which is stored before the one write, and nothing left of its process that could still store it."""
    return row["status"] == L.RESERVED and now - int(row["created_ts"] or 0) >= MIN_AGE_MS


def outcome(ledger: L.Ledger, row, o: VenueOrder | None, fills: list[VenueFill], *, pinned, now: int, settled: frozenset) -> tuple[dict | None, str]:
    """What the exchange's records prove about one order of a ledger, by the one rule (`finality.py`): (the fields its row
    takes, or None when nothing is proven; why). Both recoveries judge every order with it; it writes nothing. `o`: the
    exchange's order with its client id, None when no list, read to its end, shows one; `fills`: all of that order's;
    `settled`: `finality.settlement_proves`. An order still marked SENT that no list shows gives only its status,
    UNKNOWN. Raises `Incomplete` (a record is behind, or not enough of one) or `Inconsistent` (they contradict)."""
    told, said = ledger.answered(row["intent_id"])
    refused = ledger.refusal(row["intent_id"])
    try:
        if o is None:
            if row["status"] == L.RESERVED and not never_sent(row, now):
                return None, "reserved less than ten minutes ago: its process may still be ending"
            status, why = finality.unlisted(row["status"], never_sent=row["status"] == L.RESERVED, order_id=row["order_id"], told=told,
                                            said=said, refused=refused, settled=settled)
            return (dict(NOTHING, status=status) if status else dict(status=L.UNKNOWN) if row["status"] == L.SENT else None), why
        check_order(replace(o, status="canceled"), row, pinned)      # its terms and its account; its status is judged next
        if o.status not in ("executed", "canceled"):
            raise Incomplete(f"the exchange still shows it {o.status}; an immediate-or-cancel order does not stay so: this reading is behind")
        held = ledger.fills("intent_id=?", (row["intent_id"],))
        fills = _as_held(fills, held)
        filled, cost, fee = check_fills(fills, o, row, held)
        charged = cost + max([fee, *o.stated("fees")])
        if (row["status"] in L.TERMINAL and (filled, cost, fee) == tuple(dec(row[k]) for k in ("filled_count", "actual_cost", "actual_fee"))
                and abs(charged - dec(row["charged"])) < finality.FEE_UNIT * len(fills)):
            charged = dec(row["charged"])                # only its fee total reads another rounding of the same fee now: what was charged stands
        if o.status == "executed" and filled == ZERO and told is None:
            raise Incomplete("the exchange calls it executed and shows nothing filled: one of the two is behind the other")
        if charged > dec(row["reserved"]):
            raise Inconsistent(f"its fills cost {charged} with fees, more than its reservation of {row['reserved']}")
        refused = refused or ("rejected" if row["status"] == L.REJECTED else "")
        if refused and filled < dec(row["count"]):
            raise Inconsistent(f"the exchange's own answer refused it ({refused}), and its lists show it with {filled} of {o.count} filled")
        wait = finality.open_because(dec(row["count"]), fills, told=told, said=said, fee_rate=ledger.fee_rate(row), settled=settled)
    except finality.Contradiction as e:
        raise Inconsistent(str(e)) from None
    if wait:
        raise Incomplete(wait)
    status = L.ZERO_FILL if filled == ZERO else (L.FILLED if filled == dec(row["count"]) else L.PARTIAL)
    return dict(status=status, order_id=o.order_id, filled_count=str(filled), actual_cost=str(cost), actual_fee=str(fee), charged=str(charged)), ""


def changed(row, after: dict) -> list[str]:
    """The fields of `after` that the row does not hold already."""
    return [k for k, v in after.items() if (dec(row[k] or "0") != dec(v) if k in MONEY else row[k] != v)]


def _halt(ledger: L.Ledger, why: str, by: str = "recover") -> None:
    reason = f"{by}: {why}"[:500]
    with ledger.tx() as db:
        db.execute("INSERT INTO meta(k,v) VALUES('halt',?) ON CONFLICT(k) DO NOTHING", (reason,))
        ledger.journal("halt", {"reason": reason})


def expected_position(ledger: L.Ledger, ticker: str) -> Decimal:
    net = ZERO
    for f in ledger.fills("ticker=?", (ticker,)):
        net += dec(f["count"]) if f["side"] == "yes" else -dec(f["count"])
    return net


SETTLED_FIRST = ("the market settled before the position was compared with the fills: the owner judges from the fills and the settlement record, "
                 "which are kept")


def _proof(row, position: Decimal, now: int) -> dict:
    return dict(proven=True, intent_id=row["intent_id"], order_id=row["order_id"], ticker=row["ticker"], position=str(position),
                filled=row["filled_count"], cost=row["actual_cost"], fee=row["actual_fee"], ts=now)


# Kalshi's own lists can be behind a write for a moment ("There is typically a short delay before exchange events are
# reflected in the API endpoints": the balance, orders, fills and positions; no bound is stated, docs/KALSHI_API_NOTES.md).
# The order and its fills are read in a bounded loop before the proof; the position is read by the proof. A position
# that is BEHIND the fills (none of them yet, or some, on the fills' own side) is read again, POSITION_READS times in
# all, POSITION_WAIT_S apart. Nothing else is read again: a position past the fills, or on the other side, is not a
# list catching up, and halts at once. The proof is made only from a read that EQUALS the fills, and a position still
# behind at the last read halts as a mismatch always did.
POSITION_READS = 4
POSITION_WAIT_S = 1.0
POSITION_READS_KIND = "stage_b_position_reads"
_sleep = time.sleep


def behind(actual: Decimal, want: Decimal) -> bool:
    """Whether `actual` is what a position list shows that has not caught up with fills making `want`: fewer contracts
    of the same side, down to none. Never the fills' own count, more than it, or any of the other side."""
    if want > ZERO:
        return ZERO <= actual < want
    if want < ZERO:
        return want < actual <= ZERO
    return False


def prove(api, ledger: L.Ledger, row, *, settled: bool) -> dict:
    """The position against the fills while the market is open: Stage B's proof, stored once and kept through
    settlement. A mismatch halts the record; a position that is only behind the fills is read again first (above).
    Once the market settled, a proof not yet made cannot be made (the position is gone): it stays unproven, for the
    owner to judge."""
    have = ledger.get_meta(PROOF)
    if have:
        return json.loads(have)
    ticker = row["ticker"]
    if settled:
        return dict(proven=False, reason=SETTLED_FIRST)
    want = expected_position(ledger, ticker)
    seen = []
    while True:
        actual = api.get_position(ticker)            # strict: an answer that cannot be read is an error, never a zero
        seen.append(str(actual))
        if actual == want or not behind(actual, want) or len(seen) >= POSITION_READS:
            break
        _sleep(POSITION_WAIT_S)
    again = dict(ticker=ticker, want=str(want), read=seen, wait_s=POSITION_WAIT_S) if len(seen) > 1 else None
    if actual != want:
        times = ""
        if again:
            times = f" (read {len(seen)} times, {POSITION_WAIT_S:g} s apart" + (", and still behind the fills)" if behind(actual, want) else ")")
            with ledger.tx():
                ledger.journal(POSITION_READS_KIND, again)
        _halt(ledger, f"the position on {ticker} is {actual} and the reconciled fills make {want}{times}", by="stage B proof")
        return dict(proven=False, reason=f"position mismatch: {actual} on the exchange, {want} from the fills{times}")
    out = _proof(row, actual, ledger.now())
    with ledger.tx() as db:
        db.execute("INSERT INTO meta(k,v) VALUES(?,?) ON CONFLICT(k) DO NOTHING", (PROOF, json.dumps(out, sort_keys=True)))
        ledger.journal(PROOF, out)
        if again:
            ledger.journal(POSITION_READS_KIND, again)
    return out


def proof(ledger: L.Ledger) -> dict | None:
    have = ledger.get_meta(PROOF)
    return json.loads(have) if have else None


# ------------------------------------------------------------------------------------------------- the two steps
FIELDS = ("status", "order_id", *MONEY)


@dataclass
class Look:
    """What an inspection found of the record's one attempt, and what an apply would write. Nothing in it was written."""
    row: dict
    account: dict
    at: int                                    # the moment it was judged at, by the record's clock
    records: object                            # `read`'s, or why the exchange's records could not be read whole
    note: str = ""
    final: bool = False                        # they prove how the order ended
    contradiction: bool = False
    after: dict | None = None                  # the fields an apply would write to its row
    add: list = field(default_factory=list)    # the fills it would add
    settlement: dict | None = None             # the market's settlement it would record
    unpaid: str = ""                           # why the market's settlement, listed, is not recorded and gives no P&L
    proof: dict | None = None                  # Stage B's proof it would store
    unproven: str = ""                         # why an attempt that filled is not proven
    mismatch: bool = False                     # one of the two, and nothing listed explains it: a later read can still settle it
    code: str | None = None


def read(api, row) -> dict:
    """Everything the judgment needs, read once and before anything is judged: every order of the market in both tiers,
    all fills of this attempt's order, and the settlement or, while there is none, the position. An exception rather than
    a partial picture; nothing is read twice."""
    ev, ticker = evidence(api, row["ticker"]), row["ticker"]
    mine = [o for o in ev["orders"].values() if o.client_order_id == row["client_order_id"]]
    if len(mine) > 1:
        raise Inconsistent(f"more than one order carries client id {row['client_order_id']}: " + ", ".join(sorted(o.order_id for o in mine)))
    if not mine and row["order_id"] in ev["orders"]:
        raise Inconsistent(f"order {row['order_id']} carries client id {ev['orders'][row['order_id']].client_order_id!r}, not {row['client_order_id']!r}")
    o = mine[0] if mine else None
    fills = fills_of(api, ticker, o.order_id) if o else []
    st = api.get_settlement(ticker)
    return dict(cutoff=ev["cutoff"], orders=ev["orders"], order=o, fills=fills, settlement=st, position=None if st else api.get_position(ticker))


def settled_exactly(st, fills) -> bool:
    """`finality.settlement_proves` for the fills of one order (each with its side, count and fee): the market's
    settlement, as the client gives it, says what it counts, and that is exactly these."""
    raw = (st or {}).get("raw") or {}
    if any(raw.get(k) is None for k in ("yes_count_fp", "no_count_fp", "fee_cost")):
        return False
    says = dict(result=st.get("result"), payout=_d(st.get("payout"), "the settlement's payout"), yes=_d(raw["yes_count_fp"], "yes_count_fp"),
                no=_d(raw["no_count_fp"], "no_count_fp"), fee=_d(raw["fee_cost"], "fee_cost"))
    return finality.settlement_proves(says, [(f.side, f.count) for f in fills], sum((f.fee for f in fills), ZERO), ())


def pays_for(st, fills) -> bool:
    """`settled_exactly`, for a P&L to show: a settlement that does not read as one says nothing."""
    try:
        return settled_exactly(st, fills)
    except (Incomplete, Inconsistent):
        return False


def _no_room(rec: dict) -> bool:
    """That, for the attempt: only where the account shows no other order in the market, whose fills would count too."""
    o = rec["order"]
    return o is not None and set(rec["orders"]) == {o.order_id} and settled_exactly(rec["settlement"], rec["fills"])


def _unexplained(rec: dict, ticker: str) -> tuple[str, bool]:
    """Why the market as a whole does not add up: its position or, once settled, what its settlement counts, beside what
    the account's listed orders filled ("" when it does); and whether that is a contradiction, not a market that may be
    settling or a settlement without its counts. It proves nothing about the order; where it differs, less than a whole
    fill of it stays open, whatever else says that this was all."""
    pairs, st = [(o.side or ("yes" if o.book_side == "bid" else "no"), o.filled) for o in rec["orders"].values()], rec["settlement"]
    gross, net = finality.held(pairs)
    if st is None:
        make = net[0] - net[1]
        if rec["position"] == make:
            return "", False
        say = f"the position on {ticker} is {rec['position']} and the account's listed orders in it make {make}: "
        return (say + "the market may be settling, and its settlement decides", False) if rec["position"] == ZERO else (say + "a fill may be missing from the lists", True)
    counts = [(st.get("raw") or {}).get(k) for k in ("yes_count_fp", "no_count_fp")]
    if None in counts:
        return "the market's settlement does not say how many contracts of each side it counts", False
    if tuple(_d(c, "the settlement's count") for c in counts) in (gross, net):
        return "", False
    return (f"the market's settlement counts {counts[0]} YES and {counts[1]} NO held, and the account's listed orders in it make {gross[0]} and {gross[1]}: "
            "a fill may be missing from the lists"), True


def judge(ledger: L.Ledger, row: dict, rec, account: dict, now: int) -> Look:
    """What the exchange's records, as read, prove about the attempt, and what an apply would write. It writes nothing."""
    look, have = Look(row, account, now, rec), proof(ledger)
    try:
        if isinstance(rec, Exception):
            raise rec
        closed = f"the record closed it as {row['status']} with {row['filled_count']} filled, and "
        if rec["settlement"] and not rec["fills"] and not any(o.filled for o in rec["orders"].values()):
            say = "the market's settlement is listed, which means that something was held in it, and no list shows anything filled"
            if row["status"] in (L.ZERO_FILL, L.REJECTED, L.RESOLVED_ABSENT):
                raise Inconsistent(closed + say)
            raise Incomplete(say + ": they are behind")
        after, look.note = outcome(ledger, row, rec["order"], rec["fills"], pinned=ledger.get_meta("exchange_user_id"), now=now,
                                   settled=_no_room(rec))
        look.final = after is not None and after["status"] != L.UNKNOWN
        if look.final:
            held = {h["fill_id"] for h in ledger.fills("intent_id=?", (row["intent_id"],))}
            look.add = [f for f in rec["fills"] if f.fill_id not in held]
        odd, sure = _unexplained(rec, row["ticker"]) if look.final and after["status"] != L.UNSENT else ("", False)     # never sent: not its doing
        if after is not None and (look.add or changed(row, after)):
            if odd and after["status"] != L.FILLED:
                raise Incomplete(odd)
            if have and have.get("intent_id") == row["intent_id"]:
                raise Inconsistent(f"the record closed it as {row['status']} with {row['filled_count']} filled, and Stage B's proof stands on that; the "
                                   f"exchange now shows {after['filled_count']} filled. `prodcheck recheck` judges a proof, not this")
            look.after = after
            look.note = look.note or ("the exchange's records prove how it ended" if row["status"] in L.NON_TERMINAL else
                                      f"the record closed it as {row['status']}, and the exchange's complete records say otherwise")
        elif odd and (have or row["status"] not in (L.FILLED, L.PARTIAL)):       # one that filled and is not proven: `_market` says so
            if not (rec["settlement"] is None and rec["position"] == ZERO and _settled_once(ledger, row["ticker"])):       # and listed no more
                raise (Inconsistent if sure else Incomplete)(closed + odd + (". `prodcheck recheck` judges the proof" if have and sure else ""))
        end = dict(row, **(look.after or {}))
        if look.final and end["status"] in (L.FILLED, L.PARTIAL):
            _market(ledger, look, end, have, odd)
        look.note = look.note or ("settled in the record, and the exchange agrees" if not look.mismatch else
                                  "settled in the record, and the exchange agrees about the order; its market does not add up")
    except Inconsistent as e:
        look.final, look.after, look.add, look.contradiction, look.note = False, None, [], True, str(e)
    except (Incomplete, RateLimited, ExchangeError) as e:
        look.final, look.note = False, str(e) if isinstance(e, Incomplete) else f"{type(e).__name__}: {e}"
    if look.after or look.settlement or look.proof:
        look.code = digest(dict(intent=row["intent_id"], row=[row[k] for k in FIELDS], after=look.after, add=[_fill(f) for f in look.add],
                                settlement=look.settlement, proof=look.proof is not None, position=rec["position"], fills=sorted(_fill(f) for f in rec["fills"]),
                                orders=sorted([o.order_id, o.status, str(o.filled)] for o in rec["orders"].values())))[:12]
    return look


def _kept(ledger: L.Ledger, ticker: str):
    """The market's settlement as the record's own table holds it, or None."""
    return next((s for s in ledger.settlements() if s["ticker"] == ticker), None)


def _held_against(ledger: L.Ledger, ticker: str) -> dict | None:
    """What a settlement that is read now is held against: the one in the record's table or, where there is none, the one that
    only its evidence holds (the client could not take its list as an answer, for example), as far as that says how the market
    ended."""
    if (kept := _kept(ledger, ticker)) is not None:
        return dict(result=kept["result"], payout=kept["payout"])
    s = stage_b_evidence.settlement_row(ledger, ticker)
    said = None if s is None else stage_b_evidence.words(s)
    return None if said is None else dict(result=said[0], payout=str(said[1]))


def _settled_once(ledger: L.Ledger, ticker: str) -> bool:
    """Whether the record holds that the exchange listed a settlement of this market, in its table or as evidence."""
    return _kept(ledger, ticker) is not None or stage_b_evidence.settlement_seen(ledger, ticker)


def has_settled(ledger: L.Ledger, ticker: str) -> bool:
    """Whether the record holds that this market has settled: its settlement was listed once (`_settled_once`), or its own record
    gave its result, which is asked for only once its settlement is listed or its position reads zero."""
    return _settled_once(ledger, ticker) or stage_b_evidence.market_result(ledger, ticker) is not None


def _unpaid(rec: dict, odd: str) -> tuple[str, bool]:
    """Why the market's settlement is not the attempt's alone, so that no P&L of the attempt can be read from it ("" when it
    is), and whether the account's other listed orders explain that whole."""
    st = rec["settlement"]
    if settled_exactly(st, rec["fills"]):
        return "", True
    raw, everyone = st.get("raw") or {}, [(o.side or ("yes" if o.book_side == "bid" else "no"), o.filled) for o in rec["orders"].values()]
    others = (not odd and len([1 for _, n in everyone if n]) > 1 and st["result"] in ("yes", "no")
              and dec(st["payout"]) == finality.payout(everyone, st["result"]))
    return (f"the market's settlement (result {st['result']}, {raw.get('yes_count_fp')} YES and {raw.get('no_count_fp')} NO held, paid {st['payout']}, "
            f"fees {raw.get('fee_cost')}) is not exactly what this attempt's own fills make: "
            + ("the account's other orders in this market are in it as well" if others else odd or "nothing listed explains the difference")
            + ". It is not recorded, and no P&L is stated"), others


def _market(ledger: L.Ledger, look: Look, end: dict, have: dict | None, odd: str) -> None:
    """For an attempt that filled: its market's settlement, once listed, and Stage B's proof, while it still can be made.
    `odd`: `_unexplained`."""
    ticker, rec = look.row["ticker"], look.records
    st, filled = rec["settlement"], dec(end["filled_count"])
    kept = _kept(ledger, ticker)
    if st:
        if kept is not None and (kept["result"], dec(kept["payout"])) != (st["result"], dec(st["payout"])):
            raise Inconsistent(f"the record holds a settlement of {kept['result']}, {kept['payout']}; the exchange shows {st['result']}, {st['payout']}")
        look.unpaid, explained = _unpaid(rec, odd)
        look.mismatch = not explained
        if kept is None and not look.unpaid:
            look.settlement = dict(result=st["result"], payout=str(dec(st["payout"])), ts=st.get("ts"), raw=st.get("raw") or st)
    if have:
        return
    want = filled if end["side"] == "yes" else -filled
    if st or _settled_once(ledger, ticker):
        look.unproven = SETTLED_FIRST
    elif end["status"] == L.PARTIAL and ledger.answered(end["intent_id"])[1] == L.STATEMENT:
        look.unproven = "its outcome stands on Kalshi's written statement, and only the exchange's own records are Stage B's proof"
    elif rec["position"] != want:
        look.unproven, look.mismatch = f"position mismatch: {rec['position']} on the exchange, {want} from the fills", True
    elif odd:
        look.unproven, look.mismatch = odd, True
    else:
        look.proof = _proof(end, rec["position"], look.at)


def _fill(f: VenueFill) -> list:
    return [f.fill_id, f.order_id, f.side, str(f.count), str(f.paid), str(f.fee)]


def inspect(api, ledger: L.Ledger) -> Look | None:
    """Read-only, here and at the exchange; the record may be open read-only. None: it holds no attempt. Raises `Refused`
    before any order is read when the data key cannot be shown to read the attempt's account."""
    rows = [dict(r) for r in ledger.intents()]
    if not rows:
        return None
    if len(rows) > 1:
        raise Refused(f"this record holds {len(rows)} attempts, and this engine makes one at most: it is not as this engine leaves one. Nothing was read")
    [row] = rows
    account = account_proof(api, ledger, row)
    try:
        rec = read(api, row)
    except (Inconsistent, Incomplete, RateLimited, ExchangeError) as e:
        rec = e
    return judge(ledger, row, rec, account, ledger.now())


def apply(api, ledger: L.Ledger, *, plan: str, by: str) -> tuple[Look, Look]:
    """What `inspect` showed, applied if a fresh read still makes exactly that plan: one transaction, with one journal
    line that keeps the row it replaced, the owner's name and the code. Returns (what was applied, the record afterwards
    beside the same records). Raises `Refused`, having changed nothing, in every other case."""
    if not by.strip():
        raise Refused("an apply needs your name (--by), which its journal line keeps")
    seen = stage_b_evidence.Seen(ledger.now)
    with seen.reading(api):
        look = inspect(api, ledger)
    if look is None or look.code is None:
        raise Refused("a fresh read finds nothing to apply" + (f": {look.note}" if look else "") + ". Nothing was changed")
    if look.code != plan.strip():
        raise Refused("a fresh read makes another plan than the one you named: nothing was changed. Run `prodcheck recover` again and read the new plan")
    rows = seen.new(ledger, ticker=look.row["ticker"], by="recover --apply")
    with ledger.tx() as db:
        stage_b_evidence.keep(ledger, rows)
        return look, _write(db, ledger, look, by.strip())


def _write(db, ledger: L.Ledger, look: Look, by: str) -> Look:
    """The whole plan inside the caller's transaction, and then its own check: with the same records, at the same moment,
    the record must leave nothing to apply. Anything unexpected raises, and all of it is undone."""
    row, o, halt = look.row, look.records["order"], ledger.halted()
    for f in look.add:                          # plain INSERT: a fill already there would be a second count, and raises
        db.execute("INSERT INTO fills(fill_id,order_id,intent_id,ticker,side,count,price,fee,ts,raw) VALUES(?,?,?,?,?,?,?,?,?,?)",
                   (f.fill_id, f.order_id, row["intent_id"], f.ticker, f.side, str(f.count), str(f.paid), str(f.fee), f.ts,
                    json.dumps(f.raw, sort_keys=True, default=str)))
    if look.after:
        new = dict(look.after, detail=f"settled read-only from the exchange's records by `kt prodcheck recover` (plan {look.code})")
        if new["status"] in L.TERMINAL:
            new["terminal_ts"] = ledger.now()
        else:
            new["detail"] = "sent, and not in the exchange's lists; its outcome is not known"
        cur = db.execute(f"UPDATE intents SET {','.join(f'{k}=?' for k in new)} WHERE intent_id=? AND status=? AND charged=? AND filled_count=?",
                         (*new.values(), row["intent_id"], row["status"], row["charged"], row["filled_count"]))
        if cur.rowcount != 1:
            raise L.LedgerError(f"intent {row['intent_id']} is not as it was read: nothing was changed")
        if o is not None and o.user_id:
            db.execute("INSERT INTO meta(k,v) VALUES('exchange_user_id',?) ON CONFLICT(k) DO NOTHING", (o.user_id,))
        reason = (f"recover: intent {row['intent_id']} went from {row['status']} to {new['status']} on the exchange's records; nothing was sent"
                  + (f". {look.unpaid or look.unproven}" if look.mismatch else "") + ". Review it, then clear this halt yourself (kt clear-halt)")[:500]
        db.execute("INSERT INTO meta(k,v) VALUES('halt',?) ON CONFLICT(k) DO NOTHING", (reason,))
        ledger.journal("halt", {"reason": reason})
    if look.settlement:
        s = look.settlement
        db.execute("INSERT INTO settlements(ticker,result,payout,ts,raw) VALUES(?,?,?,?,?)",
                   (row["ticker"], s["result"], s["payout"], s["ts"], json.dumps(s["raw"], default=str)))
    if look.proof:
        db.execute("INSERT INTO meta(k,v) VALUES(?,?)", (PROOF, json.dumps(look.proof, sort_keys=True)))
        ledger.journal(PROOF, look.proof)
    ledger.journal(JOURNAL, dict(plan=look.code, by=by, intent_id=row["intent_id"], before=row, after=look.after, fills_added=[_fill(f) for f in look.add],
                                 settlement=look.settlement, proof_stored=look.proof is not None, halt_before=halt,
                                 order=None if o is None else dict(order_id=o.order_id, status=o.status, filled=str(o.filled), tier=o.tier)))
    again = judge(ledger, dict(ledger.intent(row["intent_id"])), look.records, look.account, look.at)
    if again.code is not None or again.contradiction or again.final != look.final:
        raise L.LedgerError("the record would not agree with the exchange's records after this apply: nothing was changed")
    return again


def exit_code(look: Look | None) -> int:
    """0: the attempt is final, the exchange agrees, and nothing more can come of it (or there was none). 3: something
    can be applied, is still open, or does not add up yet. 1: a contradiction."""
    if look is None:
        return 0
    return 1 if look.contradiction else 0 if look.final and look.code is None and not look.mismatch else 3


def report(ledger: L.Ledger, look: Look | None, applied: Look | None = None) -> dict:
    """What `kt prodcheck recover` prints: the inspection, or the record after `applied`."""
    out = dict(intents=[], account=None, proof=proof(ledger), settlements=[], plan=None, to_apply=[], unresolved=[r["intent_id"] for r in ledger.unresolved()],
               halted=ledger.halted())
    if look is None:
        return dict(out, note="this record holds no Stage B attempt: nothing to recover")
    row, done, o = look.row, applied or look, look.records["order"] if isinstance(look.records, dict) else None
    x = dict(intent_id=row["intent_id"], client_order_id=row["client_order_id"], was=done.row["status"], now=row["status"],
             note=("CONTRADICTION: " if look.contradiction else "") + (done if applied else look).note)
    if o is not None:
        x.update(order_id=o.order_id, tier=o.tier, order_status=o.status)
    if row["status"] in L.TERMINAL:
        x.update(filled=row["filled_count"], cost=row["actual_cost"], fee=row["actual_fee"], charged=row["charged"])
    if isinstance(look.records, dict):
        x["archive_cutoff"] = look.records["cutoff"]
    if out["proof"] is None and look.unproven:
        out["proof"] = dict(proven=False, reason=look.unproven)
    if look.unpaid:
        out["settlement_not_recorded"] = look.unpaid
    listed = isinstance(look.records, dict) and look.records["settlement"]
    if not listed and _kept(ledger, row["ticker"]) is None and (have := _held_against(ledger, row["ticker"])):
        out["settlement_kept"] = (f"this record keeps the market's settlement as the exchange listed it earlier ({have['result']}, {have['payout']}), and this read "
                                  "was not shown one. No plan is made from it: what is listed now alone makes one. If it stays so, show this to your engineer")
    out.update(intents=[x], account=look.account, settlements=[row["ticker"]] if applied and applied.settlement else [], plan=look.code)
    if look.after:
        a = dict(row, **look.after)
        out["to_apply"].append(f"{row['status']} -> {a['status']}" + ("" if a["status"] not in L.TERMINAL else (
            f": filled {a['filled_count']} of {row['count']}, cost {a['actual_cost']}, fee {a['actual_fee']}, charged {row['charged']} -> {a['charged']}, "
            f"{len(look.add)} fill(s) added")))
    if look.settlement:
        out["to_apply"].append(f"the settlement of {row['ticker']}: {look.settlement['result']}, {look.settlement['payout']}")
    if look.proof:
        out["to_apply"].append(f"Stage B's proof: an exchange-confirmed fill of {look.proof['filled']}, and a position of {look.proof['position']} that matches it")
    return out


# ------------------------------------------------------------------------------------- the proof checked again (P1)
INVALID = "stage_b_proof_invalid"          # the latest contradiction found; it stands until a reinstatement names it
REINSTATED = "stage_b_proof_reinstated"    # the owner's reviewed reinstatement of exactly one invalidation
CHECKED = "stage_b_proof_checked"          # the last check that found the exchange's records and the record agreeing
RECHECK_PAGES = 2                          # each of the four lists, at most two pages of 200 a check: bounded


def current_invalidation(ledger: L.Ledger) -> dict | None:
    """The invalidation that stands: the latest one, unless the owner's reviewed reinstatement names it. Clearing a
    halt does not touch it."""
    inv = ledger.get_meta(INVALID)
    if not inv:
        return None
    inv = json.loads(inv)
    rein = ledger.get_meta(REINSTATED)
    if rein and json.loads(rein).get("invalidation_id") == inv.get("id"):
        return None
    return inv


RECHECKED = "stage_b_proof_recheck"        # journal: a check that concluded nothing, or found the invalidation still standing
# What every place says that tells the owner of an invalidation.
ONLY_WHILE_LISTED = ("Once the market has settled, a reinstatement is possible only while Kalshi lists the settlement, and for how long that is it does not say: "
                     "do it the same day. If the review shows no phrase then, run `recheck` and `review-proof` again the next day")


def proof_state(ledger: L.Ledger) -> dict:
    """For `kt status`: the stored proof, any invalidation standing, the last reinstatement, the last check that read valid,
    how the last check of all came out, and which of the exchange's records are kept (`stage_b_evidence`)."""
    out = dict(proof=proof(ledger), invalidated=current_invalidation(ledger))
    last = ledger.db.execute("SELECT ts, kind, body FROM journal WHERE kind IN (?,?,?,?) ORDER BY id DESC LIMIT 1",
                             (CHECKED, RECHECKED, INVALID, "stage_b_proof_still_invalid")).fetchone()
    if last is not None:
        said = json.loads(last["body"])
        out["last_verdict"] = dict(ts=last["ts"], by=said.get("by"), verdict=dict([(CHECKED, "valid"), (RECHECKED, said.get("verdict"))]).get(
            last["kind"], "invalid"), why=(said.get("incomplete") or said.get("reasons") or [None])[0])
    row = _attempt(ledger)
    if row is not None:
        items = stage_b_evidence.held(ledger, row)
        out["evidence"] = dict(kept=[x["item"] for x in items if x["kept"]], not_kept=[x["item"] for x in items if not x["kept"]],
                               fingerprint=stage_b_evidence.fingerprint(ledger, row))
    for k, name in ((REINSTATED, "reinstated"), (CHECKED, "last_check")):
        v = ledger.get_meta(k)
        out[name] = json.loads(v) if v else None
    if out["reinstated"]:
        out["reinstated"] = {k: out["reinstated"].get(k) for k in ("invalidation_id", "ts", "by", "evidence_digest")}
    return out


def digest(obj) -> str:
    return hashlib.sha256(json.dumps(obj, sort_keys=True, default=str).encode()).hexdigest()


def _sides(fills) -> tuple[Decimal, Decimal]:
    """Open YES and NO contracts from (side, count) pairs, opposing contracts netted as `reconcile.ticker_economics`."""
    yes = no = ZERO
    for side, count in fills:
        if side == "yes":
            yes += count
        else:
            no += count
    n = min(yes, no)
    return yes - n, no - n


def _payout(fills, result) -> Decimal:
    yes, no = _sides(fills)
    return yes if result == "yes" else no


def _proven(ledger: L.Ledger):
    """The stored proof and its intent, if the proof is a reconciled fill of the record's order."""
    pr = proof(ledger)
    if not pr or not pr.get("proven"):
        return pr, None
    row = next((r for r in ledger.intents() if r["intent_id"] == pr.get("intent_id")), None)
    if row is None or row["status"] not in (L.FILLED, L.PARTIAL) or row["order_id"] != pr.get("order_id"):
        return pr, None
    return pr, row


def _attempt(ledger: L.Ledger):
    """The proven order's intent or, where nothing is proven, the one attempt on record (this engine makes one at most)."""
    _pr, row = _proven(ledger)
    rows = ledger.intents()
    return row if row is not None else rows[0] if len(rows) == 1 else None


def _stated(raw: dict, k: str) -> Decimal | None:
    try:
        return _d(raw[k], k)
    except (KeyError, Incomplete):
        return None


def _settlement(r: dict, st: dict, recorded: list, kept, ticker: str) -> None:
    """The market's settlement beside the record's fills there (each with its side, count and fee): what it paid, what it
    counts and what it charged. A count is what was "owned at the time of settlement" (documented), so a count that the
    fills do not make, every contract bought or what netting left, is a contradiction: something else was bought or sold
    there. A figure it does not state is missing, never taken as agreeing, and so is a result it does not state yet. A fee or a
    cost other than the fills', by more than rounding explains, and a payout in cents that is not the one in dollars, is named and
    concludes nothing: what else those fields may hold is not documented. The cost is the "total cost basis of all YES contracts":
    that does not say whether the fees are in it, so a figure with them agrees as well."""
    r["settlement"] = st
    try:
        payout = r["payout"] = _d(st.get("payout"), "the settlement's payout")
    except Incomplete as e:
        r["incomplete"].append(str(e))
        return
    result, pairs, raw = st.get("result"), [(f["side"], dec(f["count"])) for f in recorded], st.get("raw")
    if result in (None, ""):
        r["incomplete"].append(f"the settlement of {ticker} does not state its result now: check again later")
        return
    if result not in ("yes", "no"):
        r["material"].append(f"{ticker} settled with result {result!r}, which this check does not reckon: the owner reviews it")
    elif payout != _payout(pairs, result):
        r["material"].append(f"{ticker} settled {result} and paid {payout}; the record's fills make {_payout(pairs, result)}")
    if kept is not None and (kept["result"], dec(kept["payout"])) != (result, payout):
        r["material"].append(f"the settlement of {ticker} reads differently now than the record holds it")
    if r["material"] or not isinstance(raw, dict):           # a stand-in of a test may have no record behind its answer
        return
    says = {k: _stated(raw, k) for k in ("yes_count_fp", "no_count_fp", "fee_cost", "yes_total_cost_dollars", "no_total_cost_dollars")}
    yes, no, fee, *costs = says.values()
    lacks = [k for k, v in says.items() if v is None]
    if lacks:
        r["incomplete"].append(f"the settlement of {ticker} does not state {', '.join(lacks)} (documented as always there): it is kept as it came, and "
                               "that nothing else was held or charged there is not shown")
    if None not in (yes, no) and (yes, no) not in finality.held(pairs):
        r["material"].append(f"the settlement of {ticker} counts {yes} YES and {no} NO; the record's fills make " + " or ".join(
            dict.fromkeys(f"{y} and {n}" for y, n in finality.held(pairs))))
    paid = sum((dec(f["fee"]) for f in recorded), ZERO)
    if fee is not None and abs(fee - paid) >= finality.FEE_UNIT * len(recorded):
        r["incomplete"].append(f"the settlement of {ticker} gives fees of {fee}; the record's fills {paid}. Why they differ is not known")
    cents = _stated(raw, "revenue")
    if cents is not None and cents != (payout * 100).to_integral_value(ROUND_FLOOR):
        r["incomplete"].append(f"the settlement of {ticker} paid {payout} dollars by one of its fields and {cents} cents by another (documented as the "
                               "same, without the fraction of a cent). Why they differ is not known")
    near, sides = finality.FEE_UNIT * len(recorded), [[f for f in recorded if f["side"] == side] for side in ("yes", "no")]
    cost = [sum((dec(f["count"]) * dec(f["price"]) for f in fills), ZERO) for fills in sides]
    with_fees = [c + sum((dec(f["fee"]) for f in fills), ZERO) for c, fills in zip(cost, sides)]
    if None not in costs and not any(all(abs(a - b) < near for a, b in zip(costs, made)) for made in (cost, with_fees)):
        r["incomplete"].append(f"the settlement of {ticker} gives a cost of {costs[0]} for YES and {costs[1]} for NO; the record's fills make "
                               f"{cost[0].normalize():f} and {cost[1].normalize():f}. Why they differ is not known")


def kept_settlement_fits(ledger: L.Ledger, ticker: str) -> bool:
    """Whether the settlement that the record keeps whole says what the record's fills in this market make, in every figure, and
    the market's own record nothing else (`_own_record`). A fill whose figures cannot be read makes none."""
    s = stage_b_evidence.settlement_whole(ledger, ticker)
    if s is None:
        return False
    r = dict(material=[], incomplete=[], payout=None)
    try:
        _settlement(r, dict(result=s["market_result"], payout=stage_b_evidence.words(s)[1], raw=s), ledger.fills("ticker=?", (ticker,)), None, ticker)
    except MoneyError:
        return False
    _own_record(r, ledger, ticker)
    return not r["material"] and not r["incomplete"]


def _settled_before(api, ledger: L.Ledger, r: dict, recorded: list, left: dict, ticker: str, extra: bool) -> None:
    """The exchange lists no settlement, and this record kept the one it listed before (`left`): that one is held against
    the record's fills again, and against what the exchange's other records, its archive's included, say of the market now.
    Alone that proves nothing (`stage_b_evidence.ARCHIVE_ACCEPTED`); a contradiction counts all the same."""
    accepted = stage_b_evidence.ARCHIVE_ACCEPTED
    try:
        st = dict(ticker=ticker, result=left.get("market_result"), payout=_d(left.get("revenue_dollars"), "the payout of the settlement kept"),
                  ts=_ms(left.get("settled_time")), raw=left)
    except Incomplete as e:
        r["incomplete"].append(f"the settlement of {ticker} is not in the settlement list now, and {e}")
        return
    was = dict(r, material=[], incomplete=[])
    _settlement(was, st, recorded, None, ticker)
    r["material"], r["incomplete"] = r["material"] + was["material"], r["incomplete"] + was["incomplete"]
    gone = (f"the settlement of {ticker} is not in the settlement list now. This record kept it ({st['result']}, {st['payout']}), which is what the "
            "proof stands on")
    if not hasattr(api, "position_rows") or not (extra or accepted):
        r["incomplete"].append(gone + "; what the archive says of the market is not accepted in its place")
        return
    a = r["archive"] = stage_b_evidence.archive(api, ledger, ticker, len(recorded))
    r["limited"] = a["limited"]
    r["material"] += a["contradiction"]
    if not accepted:
        other = [f"{x['what']}: {x['say']}" for x in a["lines"] if x["state"] != stage_b_evidence.AGREES]
        r["incomplete"].append(gone + ". The archive " + ("agrees with it on every figure compared" if a["agrees"] else
                               "does not agree with it on every figure (" + "; ".join(other) + ")") + ", and is not accepted in its place")
        return
    r["material"] += [f"{x['what']} differ: {x['say']}" for x in a["lines"] if x["state"] == stage_b_evidence.DIFFERS and not a["contradiction"]]
    missing = [f"{x['what']}: {x['say']}" for x in a["lines"] if x["state"] == stage_b_evidence.MISSING]
    if missing:
        r["incomplete"].append(gone + ", and the exchange's other records do not show all of it now: " + "; ".join(missing))
    if not r["material"] and not r["incomplete"]:
        r["settlement"], r["payout"] = st, st["payout"]


def _nothing_read() -> dict:
    """What `_compare` fills in."""
    return dict(material=[], incomplete=[], order=None, fills=None, new=[], changed=[], missing=[], settlement=None,
                payout=None, position=None, asked=False, answered=False, unread=None, limited=False, elsewhere=False)


def _compare(api, ledger: L.Ledger, row, pinned, *, pages: int, seen, extra: bool = True) -> dict:
    """The exchange's records of the proven order now, beside the record. `material`: contradictions. `incomplete`:
    what could not be read or reads as an earlier state. Every read failure is incomplete; nothing is retried. `extra`:
    the market's other records are read too, where its settlement is listed no more. `asked`: the settlement list was,
    `answered`: and it was read, and `unread`: why that failed; `limited`: a read was refused for the exchange's rate limit;
    `elsewhere`: the order's own record names another account. `seen`: what was read since the command began, its first reads
    included."""
    ticker, oid = row["ticker"], row["order_id"]
    r = _nothing_read()
    try:
        ev = evidence(api, ticker, cutoff=False, pages=pages)
    except Inconsistent as e:
        r["material"].append(str(e))
        return r
    except (Incomplete, RateLimited, ExchangeError) as e:
        r["limited"] = isinstance(e, RateLimited)
        r["incomplete"].append(f"the order lists could not be read in full ({type(e).__name__}: {e})")
        return r
    mine = [o for o in ev["orders"].values() if o.client_order_id == row["client_order_id"]]
    if len(mine) > 1:
        r["material"].append(f"more than one order carries client id {row['client_order_id']}: " + ", ".join(sorted(o.order_id for o in mine)))
        return r
    if not mine:
        if oid in ev["orders"]:
            r["material"].append(f"order {oid} carries client id {ev['orders'][oid].client_order_id!r}, not {row['client_order_id']!r}")
            return r
        try:
            answer = "answers 404" if api.get_order(oid) is None else "answers"
        except (RateLimited, ExchangeError) as e:
            r["limited"] = isinstance(e, RateLimited)
            answer = f"could not be read ({type(e).__name__})"
        r["incomplete"].append(f"order {oid} is in neither order list now and its id {answer} (reads may briefly show that): not "
                               "finding it proves nothing; check again later")
        return r
    o = r["order"] = mine[0]
    try:
        check_order(o, row, pinned)
    except Inconsistent as e:
        r["material"].append(str(e))
        r["elsewhere"] = isinstance(e, OtherAccount)
        return r
    except Incomplete as e:
        r["incomplete"].append(f"{e}: check again later")
    if o.status not in ("executed", "canceled"):
        r["incomplete"].append(f"order {oid} reads {o.status!r} now, an earlier state (reads may briefly show one): check again later")
        return r
    try:
        fills = fills_of(api, ticker, oid, pages=pages)
    except Inconsistent as e:
        r["material"].append(str(e))
        return r
    except (Incomplete, RateLimited, ExchangeError) as e:
        r["limited"] = isinstance(e, RateLimited)
        r["incomplete"].append(f"the fills of order {oid} could not be read in full ({type(e).__name__}: {e})")
        return r
    held = {h["fill_id"]: h for h in ledger.fills("order_id=?", (oid,))}
    fills = r["fills"] = _as_held(fills, held.values())
    got = {f.fill_id: f for f in fills}
    for fid, h in sorted(held.items()):
        f = got.get(fid)
        if f is None:
            r["missing"].append(fid)
            r["incomplete"].append(f"fill {fid}, which the record holds, is in neither fill list now: check again later")
        elif (h["ticker"], h["side"], dec(h["count"]), dec(h["price"]), dec(h["fee"])) != (f.ticker, f.side, f.count, f.paid, f.fee):
            r["changed"].append(fid)
            r["material"].append(f"fill {fid} reads differently now: {f.count} {f.side} at {f.paid}, fee {f.fee} (the record: "
                                 f"{h['count']} {h['side']} at {h['price']}, fee {h['fee']})")
    for f in fills:
        if f.fill_id not in held:
            r["new"].append(f)
            r["material"].append(f"fill {f.fill_id} of order {oid} ({f.count} {f.side} at {f.paid}, fee {f.fee}) is not in the record")
    if o.filled != dec(row["filled_count"]):
        r["material"].append(f"order {oid} now reports {o.filled} filled; the record holds {row['filled_count']}")
    for say, no_copy_agrees, figure in apart(o, [dec(h["fee"]) for h in held.values()], dec(row["actual_cost"])):
        if no_copy_agrees:
            what, kept_as = ("fees", "actual_fee") if say.startswith("reports fees") else ("a fill cost", "actual_cost")
            r["material"].append(f"order {oid} now reports {what} of {figure}; the record holds {row[kept_as]}")
        else:
            r["incomplete"].append(f"order {oid} {say}: check again later")
    # The market: its settlement once there is one; until then its position.
    r["asked"] = True
    try:
        st = api.get_settlement(ticker)
    except (RateLimited, ExchangeError) as e:
        r["limited"] = isinstance(e, RateLimited)
        r["unread"] = None if r["limited"] else e
        r["incomplete"].append(f"the settlement of {ticker} could not be read ({type(e).__name__}: {e})")
        return r
    r["answered"] = True
    recorded, kept = ledger.fills("ticker=?", (ticker,)), _held_against(ledger, ticker)
    if st:
        _settlement(r, st, recorded, kept, ticker)
        return r
    left, split = stage_b_evidence.settlement_kept(ledger, ticker)
    if split:
        r["incomplete"].append(f"the settlement of {ticker} is not in the settlement list now, and when this record last read that list it showed more than "
                               "one of this market, and they did not say the same, or another reading says otherwise: none of them counts")
        return r
    if left is not None:
        _settled_before(api, ledger, r, recorded, left, ticker, extra)
        return r
    just_now = seen.settled(ticker)                          # the command's own first read of that list showed it: what it showed is kept
    if just_now or has_settled(ledger, ticker):              # with no row of it that counts: there is nothing to hold the archive against
        r["incomplete"].append(f"this record saw before that {ticker} has settled, and its settlement is not in the settlement list now: a position that "
                               "still shows would be an earlier state; check again later" + ("" if just_now else _result_now(api, ticker, extra, r)))
        return r
    try:
        pos = r["position"] = api.get_position(ticker)
    except (RateLimited, ExchangeError) as e:
        r["limited"] = isinstance(e, RateLimited)
        r["incomplete"].append(f"the position on {ticker} could not be read ({type(e).__name__}: {e})")
        return r
    want = expected_position(ledger, ticker)
    if pos != want:
        if pos == ZERO:
            r["incomplete"].append(f"the position on {ticker} reads 0 and the record's fills make {want}: the market may be settling, "
                                   "and its settlement decides; check again later" + _result_now(api, ticker, extra, r))
        else:
            r["material"].append(f"the position on {ticker} is {pos}; the record's fills make {want}")
    return r


def _result_now(api, ticker: str, extra: bool, r: dict) -> str:
    """Where no settlement is listed now and none on record counts, and the position reads zero or the market was seen settled:
    whether the market has its result."""
    if not extra or not hasattr(api, "market_record"):
        return ""
    try:
        result = (api.market_record(ticker) or {}).get("result")
    except (RateLimited, ExchangeError) as e:
        r["limited"] = isinstance(e, RateLimited)
        return ""
    return "" if not result else (f". The market's own record says it settled {result}: its settlement is not listed yet, or it has left the list "
                                  "before this record could keep it, and then nothing the exchange still serves can stand in for it")


def _own_record(c: dict, ledger: L.Ledger, ticker: str, seen=None) -> None:
    """The market's settlement beside the result of the market's own record. What that field means is documented, so a
    difference to what it says now (in the reads `seen`; the pilot's own check does not ask for it) is a contradiction. Where it
    was not read now, what this record kept of it earlier may not be its last word: then a difference concludes nothing, and the
    owner's check reads it again. Where it never gave a result, a settlement counts only while nothing that was ever shown here of it
    says otherwise, on a list that was read to its end or not: which of two is right, the market's own record alone can say."""
    said, now = (c["settlement"] or {}).get("result"), None if seen is None else seen.result(ticker)
    result = now or stage_b_evidence.market_result(ledger, ticker)
    if said and result and said != result:
        if now:
            c["material"].append(f"{ticker} settled {said} in its settlement, and the exchange's own record of the market says {result}")
        else:
            c["incomplete"].append(f"{ticker} settled {said} in its settlement, and the exchange's own record of the market said {result} when this record last "
                                   "kept it. It was not read now: run `prodcheck recheck`, which reads it again")
    elif said and not result and stage_b_evidence.said_otherwise(
            ledger, ticker, dict(market_result=said, revenue_dollars=c["payout"]), () if seen is None else seen.settlements(ticker)):
        c["incomplete"].append(f"this record was shown another settlement of {ticker} than this one, and the market's own record, which says which result is "
                               "right, has given this record no result yet. `prodcheck recheck` reads it: run it TODAY, and every day until it has. This "
                               "settlement counts only while the exchange lists it")


def _while_listed(api, ledger: L.Ledger, ticker: str, seen, c: dict, *, proven: bool = True) -> list[str]:
    """What the exchange archives nowhere, or only without its last word, is asked for in every check of the owner's, whatever
    the order's own lists gave (`c`, from `_compare`): the market's settlement and, once it is listed, the market's settled
    position and its own record. What could not be read is named, and what was read is judged like any other day's (`proven`:
    there is a proof to hold it against). After a refusal for the rate limit, and after an order that names another account,
    nothing more is asked."""
    if c["elsewhere"]:
        return ["the settlement: not asked for, because the order's own record names another account. Nothing read now is kept as the attempt's"]
    if not c["asked"] and not c["limited"]:
        try:
            st = api.get_settlement(ticker)
            if st and proven:
                _settlement(c, st, ledger.fills("ticker=?", (ticker,)), _held_against(ledger, ticker), ticker)
        except RateLimited:
            c["limited"] = True
        except ExchangeError as e:
            c["unread"] = e
    lacks, e = [], c["unread"]
    if e is not None or (c["limited"] and not c["answered"] and not seen.settled(ticker, whole=True)):
        refused = getattr(e, "http_status", None) in (401, 403)
        lacks.append("the settlement: " + (stage_b_evidence.LIMITED if e is None else f"{type(e).__name__}: {e}") + (
            ". The exchange refuses this key there: find out today why (your API keys page), then run this again" if refused else ". Run this again in a minute")
            + ": once the exchange lists the settlement no more, nothing can stand in for it")
    if seen.settled(ticker):
        lacks += stage_b_evidence.after_settlement(api, ledger, ticker, limited=c["limited"])
    _own_record(c, ledger, ticker, seen)
    return lacks


def _evidence(c: dict) -> dict:
    """What the exchange showed, without tiers (a record moving to the archive changes nothing) or local times."""
    o = c["order"]
    said = lambda name: "/".join(str(v) for v in sorted(o.stated(name))) or None  # noqa: E731 - one figure nearly always
    return dict(order=None if o is None else dict(order_id=o.order_id, status=o.status, filled=str(o.filled), fees=said("fees"), fill_cost=said("fill_cost")),
                fills=None if c["fills"] is None else sorted([f.fill_id, f.side, str(f.count), str(f.paid), str(f.fee)] for f in c["fills"]),
                settlement=None if not c["settlement"] else [c["settlement"].get("result"), str(c["payout"])],
                position=None if c["position"] is None else str(c["position"]))


def invalidate(ledger: L.Ledger, reasons: list[str], ev: dict, *, by: str) -> dict:
    """The proof invalidated, durably, and the record halted, in one transaction. While one invalidation stands, a
    later contradiction is journalled against it and creates no other."""
    standing = current_invalidation(ledger)
    if standing is not None:
        with ledger.tx():
            ledger.journal("stage_b_proof_still_invalid", dict(id=standing["id"], by=by, reasons=list(reasons)[:10]))
        return standing
    inv = dict(id=uuid.uuid4().hex[:12], ts=ledger.now(), by=by, reasons=list(reasons)[:20], evidence=ev, evidence_digest=digest(ev))
    halt = f"stage B proof invalidated ({inv['id']}): {reasons[0]}"[:500]
    with ledger.tx() as db:
        db.execute("INSERT INTO meta(k,v) VALUES(?,?) ON CONFLICT(k) DO UPDATE SET v=excluded.v", (INVALID, json.dumps(inv, sort_keys=True)))
        db.execute("INSERT INTO meta(k,v) VALUES('halt',?) ON CONFLICT(k) DO NOTHING", (halt,))
        ledger.journal(INVALID, inv)
        ledger.journal("halt", {"reason": halt})
    return inv


def _what_is_kept(ledger: L.Ledger, row, new: list, lacks: list) -> dict:
    """What a check of the owner's says about the exchange's records that the ledger keeps of the attempt."""
    return dict(kept=stage_b_evidence.held(ledger, row), kept_fingerprint=stage_b_evidence.fingerprint(ledger, row), kept_now=new,
                kept_unreadable=stage_b_evidence.unreadable(ledger), **(dict(could_not_be_kept=lacks) if lacks else {}))


def _without_proof(api, ledger: L.Ledger, row, *, by: str, seen) -> dict:
    """An attempt that is not proven (its answer was lost, its lists were behind): the market's settlement and, once it is
    listed, the two other records of it are asked for and kept all the same, since later nothing may show them. It judges
    nothing and closes nothing: `recover` does, with a plan the owner applies. Raises `Refused` like the check of a proof."""
    acct = account_proof(api, ledger, row)
    seen = stage_b_evidence.Seen(ledger.now) if seen is None else seen
    try:
        with seen.reading(api):
            lacks = _while_listed(api, ledger, row["ticker"], seen, _nothing_read(), proven=False)
    finally:
        new = seen.store(ledger, ticker=row["ticker"], by=by)
    return dict(ticker=row["ticker"], account=acct, by=by, **_what_is_kept(ledger, row, new, lacks))


def recheck(api, ledger: L.Ledger, *, by: str, pages: int = RECHECK_PAGES, extra: bool = True, seen=None) -> dict:
    """Stage B's stored proof against the exchange's records now (module docstring): `verdict` is valid, incomplete,
    invalid or no_proof. Read-only on the exchange, with the data key; raises `Refused` before any order read when the
    data key cannot be shown to read the attempt's account. Locally it writes only: the rows it read, whole and before any
    of it is judged (`stage_b_evidence`), a settlement it read and the record lacks, the invalidation and its halt, the
    last check, and journal lines. `extra`: the market's settlement is asked for even where the order's own lists could not
    be read, and once it is listed the market's two other records that stay readable only for a while (`_while_listed`; the
    pilot's own check does without them). `seen`: what the caller read just before this, kept with the rest, and like the
    rest only once the data key is shown to read the attempt's account: another account's row is no evidence here. An order
    that names another account after all contradicts the record, and then nothing that was read is kept as the attempt's.
    Where no proof is on record, the owner's check still keeps what has no archive (`_without_proof`)."""
    pr, row = _proven(ledger)
    if row is None:
        out = dict(verdict="no_proof", material=[], incomplete=[],
                   why=["no Stage B proof is on record" if not pr or not pr.get("proven") else
                        "the proof's order is not a reconciled fill of this record"])
        row = _attempt(ledger) if extra else None
        return out if row is None else dict(out, **_without_proof(api, ledger, row, by=by, seen=seen))
    acct = account_proof(api, ledger, row)
    seen, lacks = stage_b_evidence.Seen(ledger.now) if seen is None else seen, []
    try:
        with seen.reading(api):
            c = _compare(api, ledger, row, ledger.get_meta("exchange_user_id"), pages=pages, seen=seen, extra=extra)
            if extra:
                lacks = _while_listed(api, ledger, row["ticker"], seen, c)
            else:
                _own_record(c, ledger, row["ticker"])
            if c["elsewhere"]:
                seen.rows.clear()
    finally:
        new = seen.store(ledger, ticker=row["ticker"], by=by)
    ev, st, stored = _evidence(c), c["settlement"], {}
    if st and c["payout"] is not None and st.get("result") in ("yes", "no"):
        stored = dict(settlement_stored=ledger.add_settlement(row["ticker"], st["result"], c["payout"], st.get("ts"), st.get("raw") or st))
    out = dict(intent_id=row["intent_id"], order_id=row["order_id"], ticker=row["ticker"], account=acct, by=by,
               material=c["material"], incomplete=c["incomplete"], evidence_digest=digest(ev), **_what_is_kept(ledger, row, new, lacks), **stored)
    if "archive" in c:
        out["archive"] = c["archive"]
    standing = current_invalidation(ledger)
    if c["material"]:
        out.update(verdict="invalid", invalidation=invalidate(ledger, c["material"], ev, by=by),
                   note="only your reviewed reinstatement (`kt prodcheck review-proof`) restores the proof. " + ONLY_WHILE_LISTED)
    elif standing is not None:
        out.update(verdict="invalid", invalidation=standing,
                   note=("not everything could be read now, so nothing new is concluded: " if c["incomplete"] else "the records agree now, but ")
                   + "the invalidation stands until your reviewed reinstatement (`kt prodcheck review-proof`). " + ONLY_WHILE_LISTED)
    elif c["incomplete"]:
        out.update(verdict="incomplete")
    else:
        checked = dict(ts=ledger.now(), by=by, evidence_digest=out["evidence_digest"])
        with ledger.tx() as db:
            db.execute("INSERT INTO meta(k,v) VALUES(?,?) ON CONFLICT(k) DO UPDATE SET v=excluded.v", (CHECKED, json.dumps(checked, sort_keys=True)))
            ledger.journal(CHECKED, checked)
        out.update(verdict="valid", checked=checked)
    if out["verdict"] == "incomplete" or (out["verdict"] == "invalid" and not c["material"]):
        with ledger.tx():
            ledger.journal(RECHECKED, dict(verdict=out["verdict"], by=by, incomplete=c["incomplete"][:5]))
    return out


def _plan(ledger: L.Ledger, row, c: dict) -> tuple[dict | None, list[str]]:
    """What a reinstatement would write, and every reason it cannot (module docstring). `settlement`: the record holds another
    one, which the exchange listed first, and the one it lists now takes its place."""
    why = [f"incomplete: {w}" for w in c["incomplete"]]
    o, fills = c["order"], c["fills"]
    if o is None or fills is None:
        return None, why or [f"the order's own records contradict the record: {'; '.join(c['material'])}"]
    if c["changed"]:
        why.append("fills the record holds read differently now (" + ", ".join(c["changed"]) + "): a changed fill is never written over")
    limit = dec(row["economic_limit"])
    for f in fills:
        if f.ticker != row["ticker"] or f.side != row["side"] or f.count <= ZERO or f.fee < ZERO or not ZERO < f.paid < ONE or f.paid > limit:
            why.append(f"fill {f.fill_id} is not within the order's terms (market, side, size, a price within {limit}, a fee)")
    filled = sum((f.count for f in fills), ZERO)
    cost = sum((f.count * f.paid for f in fills), ZERO)
    fee = sum((f.fee for f in fills), ZERO)
    if filled != o.filled:
        why.append(f"the order's fills add up to {filled}; it reports {o.filled} filled")
    if filled > dec(row["count"]):
        why.append(f"{filled} filled is more than the order's {row['count']}")
    if filled <= ZERO:
        why.append("the order shows no fill now")
    why += [f"the order {say}" for say, _, _ in apart(o, [f.fee for f in fills], cost)]
    if finality.fee_missing(fills, ledger.fee_rate(row)):
        why.append(finality.NO_FEE)
    charged = cost + max([fee, *o.stated("fees")])
    if charged > dec(row["reserved"]):
        why.append(f"its cost with fees, {charged}, is beyond its reservation of {row['reserved']}: never reinstated")
    others = ledger.fills("ticker=? AND order_id<>?", (row["ticker"], row["order_id"]))
    sides = [(f["side"], dec(f["count"])) for f in others] + [(f.side, f.count) for f in fills]
    settled: dict = {}
    if c["settlement"] is not None:
        result, payout = c["settlement"].get("result"), c["payout"]
        if result not in ("yes", "no") or payout != _payout(sides, result):
            why.append(f"the settlement ({result}, {payout}) does not match the order's fills as they read now")
        else:                                                # what else of it would contradict the record as this would leave it
            left = dict(material=[], incomplete=[])
            _settlement(left, c["settlement"], [*others, *(dict(side=f.side, count=str(f.count), price=str(f.paid), fee=str(f.fee)) for f in fills)],
                        None, row["ticker"])
            why += left["material"]
            was = _held_against(ledger, row["ticker"])
            if was is not None and (was["result"], dec(was["payout"])) != (result, payout):
                settled = dict(settlement=dict(now=[result, str(payout)], on_record=[was["result"], was["payout"]]))
    elif c["position"] is not None:
        y, n = _sides(sides)
        if c["position"] != y - n:
            why.append(f"the position, {c['position']}, does not match the order's fills as they read now ({y - n})")
    elif not c["incomplete"]:
        why.append("neither the settlement nor the position was read")
    status = L.FILLED if filled == dec(row["count"]) else L.PARTIAL
    plan = dict(add_fills=[dict(fill_id=f.fill_id, side=f.side, count=str(f.count), price=str(f.paid), fee=str(f.fee)) for f in c["new"]],
                status=status, filled=str(filled), cost=str(cost), fee=str(fee), charged=str(charged), **settled)
    return plan, why


def _review(api, ledger: L.Ledger, pages: int, seen):
    inv = current_invalidation(ledger)
    if inv is None:
        raise Refused("there is no invalidated Stage B proof to review")
    pr, row = _proven(ledger)
    if row is None:
        raise Refused("the invalidated proof's order is not a reconciled fill of this record: there is nothing to reinstate")
    acct = account_proof(api, ledger, row)
    with seen.reading(api):
        c = _compare(api, ledger, row, ledger.get_meta("exchange_user_id"), pages=pages, seen=seen)
        before = len(c["material"])
        lacks = _while_listed(api, ledger, row["ticker"], seen, c)
    ev = _evidence(c)
    plan, why = _plan(ledger, row, c)
    why += c["material"][before:]                            # the market's own record against its settlement: the next check would say it again
    out = dict(invalidation=inv, account=acct, now=dict(material=c["material"], incomplete=c["incomplete"], **(dict(could_not_be_read=lacks) if lacks else {})),
               plan=plan, cannot_reinstate=why, evidence_digest=digest(ev))
    if not why:
        out["approval_phrase"] = f"REINSTATE {inv['id']} {digest(dict(ev, plan=plan, invalidation=inv['id']))[:16]}"
    return out, c, row, pr


def review(api, ledger: L.Ledger, *, pages: int = RECHECK_PAGES) -> dict:
    """`kt prodcheck review-proof`: READ-ONLY, on the exchange and here. What a fresh read shows, what a reinstatement
    would write and why it cannot, or the phrase that would apply exactly that."""
    return _review(api, ledger, pages, stage_b_evidence.Seen(ledger.now))[0]


def reinstate(api, ledger: L.Ledger, approval: str, *, by: str = "owner", pages: int = RECHECK_PAGES) -> dict:
    """`kt prodcheck reinstate-proof --approve "<phrase>"`: read again; if the review shows the same records, the same
    plan and the same invalidation as the phrase covers, apply the plan in one transaction and record the
    reinstatement. The halt stays. Nothing is sent, and nothing is written when anything differs."""
    seen = stage_b_evidence.Seen(ledger.now)
    out, c, row, pr = _review(api, ledger, pages, seen)
    if out["cannot_reinstate"]:
        raise Refused("it cannot be reinstated now: " + "; ".join(out["cannot_reinstate"]))
    if not hmac.compare_digest((approval or "").strip().encode(), str(out["approval_phrase"]).encode()):
        raise Refused("this phrase is not the one the review shows now: the exchange's records, what would be written or the "
                      "invalidation changed since it was shown, or it was mistyped. Nothing was written: review again")
    inv, plan, now = out["invalidation"], out["plan"], ledger.now()
    note = f"reconciled again by the owner's reinstatement of invalidation {inv['id']}"
    after = dict(pr, proven=True, filled=plan["filled"], cost=plan["cost"], fee=plan["fee"], ts=now, reinstated_from=inv["id"],
                 position=None if c["position"] is None else str(c["position"]))
    rein = dict(invalidation_id=inv["id"], ts=now, by=by, evidence_digest=out["evidence_digest"], plan=plan)
    rows = seen.new(ledger, ticker=row["ticker"], by="reinstate-proof")
    with ledger.tx() as db:
        stage_b_evidence.keep(ledger, rows)
        for f in c["new"]:
            db.execute("INSERT OR IGNORE INTO fills(fill_id,order_id,intent_id,ticker,side,count,price,fee,ts,raw) VALUES(?,?,?,?,?,?,?,?,?,?)",
                       (f.fill_id, f.order_id, row["intent_id"], f.ticker, f.side, str(f.count), str(f.paid), str(f.fee), f.ts,
                        json.dumps(f.raw, sort_keys=True, default=str)))
        cur = db.execute("UPDATE intents SET status=?, filled_count=?, actual_cost=?, actual_fee=?, charged=?, detail=? "
                         "WHERE intent_id=? AND order_id=? AND status IN (?,?)",
                         (plan["status"], plan["filled"], plan["cost"], plan["fee"], plan["charged"], note, row["intent_id"],
                          row["order_id"], L.FILLED, L.PARTIAL))
        if cur.rowcount != 1:
            raise L.LedgerError(f"intent {row['intent_id']} changed while it was being reinstated")
        st, was = c["settlement"], None
        if "settlement" in plan:                             # (none in the table where only the evidence held the other one)
            was = next((dict(s) for s in db.execute("SELECT * FROM settlements WHERE ticker=?", (row["ticker"],))), None)
            db.execute("DELETE FROM settlements WHERE ticker=?", (row["ticker"],))
        if st is not None:
            db.execute("INSERT OR IGNORE INTO settlements(ticker,result,payout,ts,raw) VALUES(?,?,?,?,?)",
                       (row["ticker"], st["result"], str(c["payout"]), st.get("ts"), json.dumps(st.get("raw") or st, default=str)))
        db.execute("UPDATE meta SET v=? WHERE k=?", (json.dumps(after, sort_keys=True), PROOF))
        db.execute("INSERT INTO meta(k,v) VALUES(?,?) ON CONFLICT(k) DO UPDATE SET v=excluded.v", (REINSTATED, json.dumps(rein, sort_keys=True)))
        ledger.journal(REINSTATED, dict(rein, proof_before=pr, proof_after=after, settlement_before=was,
                                        intent_before={k: row[k] for k in ("status", "filled_count", "actual_cost", "actual_fee", "charged")}))
    return dict(reinstated=True, invalidation_id=inv["id"], plan=plan, proof=after, halted=ledger.halted(),
                note="the halt stays: clear it yourself once you have reviewed this (`kt clear-halt`); nothing was sent")
