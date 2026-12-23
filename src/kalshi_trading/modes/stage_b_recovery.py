"""`kt prodcheck recover`: Stage B's uncertain order, settled from the exchange's own records, read-only.

What it may do, and nothing more: read with the DATA key (its key list when needed, orders and fills of the one
market, live and archived, the archive's cutoff, the position and the settlement), then store what those records prove,
each change in one transaction of Stage B's record, journalled. It never writes to the exchange, never resends, never
arms, never clears a halt, and works with the STOP switch set and Stage B switched off. Run it again at any time: what
is settled stays settled and a fill is never counted twice. A second run at the same moment is refused by the record's
writer lock (`kt` opens it; `SingleWriterError`).

Which account. Before anything about the order is read, the data key must be shown to read the attempt's account: it
is the data key the attempt's own preview proved (its fingerprint, in the record), or a data key whose key list shows
the attempt's execution key. The order's `user_id` must then be the identity the record pinned, when both exist.

How the order is found. Kalshi's order lists have no client-id filter and a fill carries no client id
(docs/KALSHI_API_NOTES.md): every order of the unrelated market in subaccount 0 is read, live and archived, each list
to its end, and the order whose `client_order_id` is exactly this intent's is the order. Its fills are joined by
`order_id`, live and archived (the archive cannot filter by order), and a fill seen in both tiers is counted once.

What it checks before it believes anything: the order's client id, market, side (`outcome_side`, `book_side`), type,
YES price (exactly the wire price), size, subaccount (0, or not reported), user id and a terminal status; each fill's
order, market, side, size, paid price (never beyond the economic limit) and fee; that the fills add up to the order's
filled count, fees and cost; that the fills the record already holds are the exchange's; and the position against the
fills. Records that contradict each other halt the record and leave the order as it was. Records that are only
incomplete (a fill not yet published, an order listed late, a rate limit) change nothing. Not finding the order changes
nothing either, except for an order whose SENT mark was never stored: the one write comes only after that mark.

Stage B's proof (`stage_b_proof`), stored here or by `prodcheck.execute`, once: an exchange-confirmed fill or partial
fill, reconciled, with the position matching the fills while the market was still open. It is kept through settlement.
An attempt that filled nothing, was rejected or failed is spent and does not qualify. No second attempt is authorized.
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal, InvalidOperation

from .. import keyscope
from .. import ledger as L
from ..exchange import ExchangeError, RateLimited
from ..money import ONE, ZERO, dec

PROOF = "stage_b_proof"


class Refused(Exception):
    """Nothing was read about the order and nothing was changed."""


class Inconsistent(Exception):
    """Two records disagree: the record halts and the order stays as it was."""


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


def parse_order(d: dict, tier: str) -> VenueOrder:
    if not isinstance(d, dict):
        raise Incomplete(f"an order record of the {tier} list is not an object")
    for k in ("order_id", "client_order_id", "ticker", "status", "yes_price_dollars", "initial_count_fp", "fill_count_fp"):
        if d.get(k) is None:
            raise Incomplete(f"an order record of the {tier} list has no {k}")
    side = d.get("outcome_side") or d.get("side")
    if side is None and d.get("book_side") is None:
        raise Incomplete(f"order {d['order_id']} does not say its side (neither outcome_side nor book_side)")
    sub = d.get("subaccount_number")
    try:
        sub = None if sub is None else int(sub)
    except (TypeError, ValueError):
        raise Incomplete(f"order {d['order_id']} has an unreadable subaccount_number ({sub!r})") from None
    return VenueOrder(str(d["order_id"]), str(d["client_order_id"]), str(d["ticker"]), side, d.get("book_side"), d.get("type"),
                      str(d["status"]), _d(d["yes_price_dollars"], "yes_price_dollars"), _d(d["initial_count_fp"], "initial_count_fp"),
                      _d(d["fill_count_fp"], "fill_count_fp"), _opt(d, "taker_fees_dollars", "maker_fees_dollars"),
                      _opt(d, "taker_fill_cost_dollars", "maker_fill_cost_dollars"), sub, d.get("user_id") or None, tier)


def parse_fill(d: dict, tier: str) -> VenueFill:
    if not isinstance(d, dict):
        raise Incomplete(f"a fill record of the {tier} list is not an object")
    for k in ("fill_id", "order_id", "ticker", "count_fp", "fee_cost"):
        if d.get(k) is None:
            raise Incomplete(f"a fill record of the {tier} list has no {k}")
    side = d.get("outcome_side") or d.get("side")
    if side not in ("yes", "no"):
        raise Incomplete(f"fill {d['fill_id']} does not say its side")
    price = d.get(f"{side}_price_dollars")
    if price is None:
        raise Incomplete(f"fill {d['fill_id']} has no {side}_price_dollars")
    return VenueFill(str(d["fill_id"]), str(d["order_id"]), str(d["ticker"]), side, _d(d["count_fp"], "count_fp"),
                     _d(price, f"{side}_price_dollars"), _d(d["fee_cost"], "fee_cost"), _ms(d.get("created_time")), tier, d)


def _same(a, b, fields) -> bool:
    return all(getattr(a, f) == getattr(b, f) for f in fields)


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


def evidence(api, ticker: str) -> dict:
    """Every order the exchange holds for this market in this subaccount, both tiers, each list read to its end.
    Raises (RateLimited, ExchangeError, Incomplete, Inconsistent) rather than return a partial picture."""
    cutoff = api.historical_cutoff()
    orders: dict[str, VenueOrder] = {}
    for tier, hist in (("live", False), ("archive", True)):
        for d in api.order_records(ticker, historical=hist):
            o = parse_order(d, tier)
            if o.order_id in orders:
                if not _same(o, orders[o.order_id], ("client_order_id", "ticker", "side", "book_side", "yes_price", "count",
                                                     "filled", "status", "subaccount", "user_id")):
                    raise Inconsistent(f"order {o.order_id} differs between the live list and the archive")
                continue
            orders[o.order_id] = o
    return dict(cutoff=cutoff, orders=orders)


def fills_of(api, ticker: str, order_id: str) -> list[VenueFill]:
    seen: dict[str, VenueFill] = {}
    for tier, hist in (("live", False), ("archive", True)):
        for d in api.fill_records(ticker=ticker, order_id=None if hist else order_id, historical=hist):
            f = parse_fill(d, tier)
            if f.order_id != order_id:
                if not hist:
                    raise Inconsistent(f"the live fills read for order {order_id} include fill {f.fill_id} of order {f.order_id}")
                continue                          # the archive cannot filter by order: another order's fill
            if f.fill_id in seen:
                if not _same(f, seen[f.fill_id], ("order_id", "ticker", "side", "count", "paid", "fee")):
                    raise Inconsistent(f"fill {f.fill_id} differs between the live list and the archive")
                continue
            seen[f.fill_id] = f
    return sorted(seen.values(), key=lambda f: (f.ts or 0, f.fill_id))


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
    if o.type is not None and o.type != "limit":
        bad.append(f"type {o.type}")
    if o.yes_price != dec(row["wire_price"]):
        bad.append(f"YES price {o.yes_price} (the wire price was {row['wire_price']})")
    if o.count != dec(row["count"]):
        bad.append(f"size {o.count} (the intent was {row['count']})")
    if o.subaccount not in (None, 0):
        bad.append(f"subaccount {o.subaccount}")
    if o.filled < ZERO or o.filled > o.count:
        bad.append(f"filled {o.filled} of {o.count}")
    if pinned and o.user_id and o.user_id != pinned:
        bad.append("a user id other than the one this record pinned")
    if row["order_id"] and o.order_id != row["order_id"]:
        bad.append(f"order id {o.order_id} (the record holds {row['order_id']})")
    if o.status == "resting":
        bad.append("status resting (an immediate-or-cancel order never rests)")
    if bad:
        raise Inconsistent(f"order {o.order_id} does not match intent {row['intent_id']}: " + "; ".join(bad))


def check_fills(fills: list[VenueFill], o: VenueOrder, row, held) -> tuple[Decimal, Decimal, Decimal]:
    limit = dec(row["economic_limit"])
    for f in fills:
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
    if o.fees is not None and fee != o.fees:
        raise Inconsistent(f"order {o.order_id} reports fees of {o.fees}, its fills {fee}")
    if o.fill_cost is not None and cost != o.fill_cost:
        raise Inconsistent(f"order {o.order_id} reports a fill cost of {o.fill_cost}, its fills {cost}")
    return filled, cost, fee


def _store(ledger: L.Ledger, row, o: VenueOrder, fills: list[VenueFill], filled, cost, fee) -> str:
    status = L.ZERO_FILL if filled == ZERO else (L.FILLED if filled == dec(row["count"]) else L.PARTIAL)
    charged = cost + fee
    note = f"reconciled read-only by `kt prodcheck recover` from the {o.tier} order list"
    with ledger.tx() as db:
        for f in fills:
            db.execute("INSERT OR IGNORE INTO fills(fill_id,order_id,intent_id,ticker,side,count,price,fee,ts,raw) "
                       "VALUES(?,?,?,?,?,?,?,?,?,?)",
                       (f.fill_id, f.order_id, row["intent_id"], f.ticker, f.side, str(f.count), str(f.paid), str(f.fee),
                        f.ts, json.dumps(f.raw, sort_keys=True, default=str)))
        if o.user_id and ledger.get_meta("exchange_user_id") is None:
            db.execute("INSERT INTO meta(k,v) VALUES('exchange_user_id',?)", (o.user_id,))
        cur = db.execute("UPDATE intents SET status=?, order_id=?, filled_count=?, actual_cost=?, actual_fee=?, charged=?, "
                         f"terminal_ts=?, detail=? WHERE intent_id=? AND status IN ({','.join('?' * len(L.NON_TERMINAL))})",
                         (status, o.order_id, str(filled), str(cost), str(fee), str(charged), ledger.now(), note,
                          row["intent_id"], *L.NON_TERMINAL))
        if cur.rowcount != 1:
            raise L.LedgerError(f"intent {row['intent_id']} changed while it was being reconciled")
        ledger.journal("stage_b_recover", dict(intent_id=row["intent_id"], order_id=o.order_id, status=status, filled=str(filled),
                                               cost=str(cost), fee=str(fee), fills=[f.fill_id for f in fills], tier=o.tier))
        if charged > dec(row["reserved"]):
            reason = f"intent {row['intent_id']} cost {charged} exceeded its reservation {row['reserved']}"
            db.execute("INSERT INTO meta(k,v) VALUES('halt',?) ON CONFLICT(k) DO NOTHING", (reason,))
            ledger.journal("halt", {"reason": reason})
    return status


def _halt(ledger: L.Ledger, why: str, by: str = "recover") -> None:
    reason = f"{by}: {why}"[:500]
    with ledger.tx() as db:
        db.execute("INSERT INTO meta(k,v) VALUES('halt',?) ON CONFLICT(k) DO NOTHING", (reason,))
        ledger.journal("halt", {"reason": reason})


def _write(ledger: L.Ledger, sql: str, args: tuple, journal: dict) -> None:
    with ledger.tx() as db:
        if db.execute(sql, args).rowcount != 1:
            raise L.LedgerError("the intent changed while it was being reconciled")
        ledger.journal("stage_b_recover", journal)


def expected_position(ledger: L.Ledger, ticker: str) -> Decimal:
    net = ZERO
    for f in ledger.fills("ticker=?", (ticker,)):
        net += dec(f["count"]) if f["side"] == "yes" else -dec(f["count"])
    return net


def prove(api, ledger: L.Ledger, row, *, settled: bool) -> dict:
    """The position against the fills while the market is open: Stage B's proof, stored once and kept through
    settlement. A mismatch halts the record. Once the market settled, a proof not yet made cannot be made (the
    position is gone): it stays unproven, for the owner to judge."""
    have = ledger.get_meta(PROOF)
    if have:
        return json.loads(have)
    ticker = row["ticker"]
    if settled:
        return dict(proven=False, reason="the market settled before the position was compared with the fills: the owner "
                                         "judges from the fills and the settlement record, which are kept")
    actual, want = api.get_position(ticker), expected_position(ledger, ticker)
    if actual != want:
        _halt(ledger, f"the position on {ticker} is {actual} and the reconciled fills make {want}", by="stage B proof")
        return dict(proven=False, reason=f"position mismatch: {actual} on the exchange, {want} from the fills")
    out = dict(proven=True, intent_id=row["intent_id"], order_id=row["order_id"], ticker=ticker, position=str(actual),
               filled=row["filled_count"], cost=row["actual_cost"], fee=row["actual_fee"], ts=ledger.now())
    with ledger.tx() as db:
        db.execute("INSERT INTO meta(k,v) VALUES(?,?) ON CONFLICT(k) DO NOTHING", (PROOF, json.dumps(out, sort_keys=True)))
        ledger.journal(PROOF, out)
    return out


def proof(ledger: L.Ledger) -> dict | None:
    have = ledger.get_meta(PROOF)
    return json.loads(have) if have else None


def _one(api, ledger: L.Ledger, row, pinned) -> dict:
    res = dict(intent_id=row["intent_id"], client_order_id=row["client_order_id"], was=row["status"])
    ev = evidence(api, row["ticker"])
    res["archive_cutoff"] = ev["cutoff"]
    orders = ev["orders"]
    mine = {k: o for k, o in orders.items() if o.client_order_id == row["client_order_id"]}
    if len(mine) > 1:
        raise Inconsistent(f"more than one order carries client id {row['client_order_id']}: {', '.join(sorted(mine))}")
    if row["order_id"] and not mine:
        if row["order_id"] in orders:
            raise Inconsistent(f"order {row['order_id']} carries client id {orders[row['order_id']].client_order_id!r}, "
                               f"not {row['client_order_id']!r}")
        if api.get_order(row["order_id"]) is not None:
            raise Incomplete(f"order {row['order_id']} answers by its id but is in neither list yet: run again later")
    if not mine:
        if row["status"] == L.RESERVED:
            note = ("never sent: its SENT mark was never stored, and the one write comes only after it; no order with its "
                    "client id is in the live or archived lists")
            _write(ledger, "UPDATE intents SET status=?, charged='0', filled_count='0', actual_cost='0', actual_fee='0', "
                           "terminal_ts=?, detail=? WHERE intent_id=? AND status=?",
                   (L.UNSENT, ledger.now(), note, row["intent_id"], L.RESERVED),
                   dict(intent_id=row["intent_id"], status=L.UNSENT, note=note))
            return dict(res, now=L.UNSENT, note=note, written=True)
        written = False
        if row["status"] == L.SENT:
            _write(ledger, "UPDATE intents SET status=?, detail=? WHERE intent_id=? AND status=?",
                   (L.UNKNOWN, "not found yet; never taken as unsent", row["intent_id"], L.SENT),
                   dict(intent_id=row["intent_id"], status=L.UNKNOWN))
            written = True
        return dict(res, now=L.UNKNOWN if row["status"] == L.SENT else row["status"], written=written,
                    note=f"no order with client id {row['client_order_id']} in subaccount 0's live or archived lists. Not "
                         "finding it is never taken as proof that it was not delivered: it stays unresolved, its "
                         "reservation held. Run this again later; if it stays absent, the owner decides with the "
                         "exchange's own records (`kt resolve-unknown`, docs/RUNBOOK.md)")
    o = next(iter(mine.values()))
    check_order(o, row, pinned)
    if o.status not in ("executed", "canceled"):
        raise Incomplete(f"order {o.order_id} is {o.status}, not yet terminal")
    fills = fills_of(api, row["ticker"], o.order_id)
    filled, cost, fee = check_fills(fills, o, row, ledger.fills("order_id=?", (o.order_id,)))
    status = _store(ledger, row, o, fills, filled, cost, fee)
    return dict(res, now=status, order_id=o.order_id, tier=o.tier, filled=str(filled), cost=str(cost), fee=str(fee), written=True)


def recover(api, ledger: L.Ledger) -> dict:
    """Every Stage B intent of the record settled from the exchange's records where they prove it (module docstring).
    Raises `Refused` before any order read when the data key cannot be shown to read the attempt's account."""
    rows = ledger.intents()
    out = dict(intents=[], account=None, proof=proof(ledger), settlements=[])
    if not rows:
        out.update(note="this record holds no Stage B attempt: nothing to recover", unresolved=[], halted=ledger.halted())
        return out
    out["account"] = account_proof(api, ledger, rows[0])
    for row in rows[1:]:
        account_proof(api, ledger, row)
    pinned = ledger.get_meta("exchange_user_id")
    for row in rows:
        if row["status"] in L.TERMINAL:
            out["intents"].append(dict(intent_id=row["intent_id"], was=row["status"], now=row["status"],
                                       note="already settled in the record"))
            continue
        try:
            got = _one(api, ledger, row, pinned)
            out["intents"].append(got)
            if got["now"] != row["status"]:                  # a change is the owner's to review before Stage B counts
                _halt(ledger, f"intent {row['intent_id']} went from {row['status']} to {got['now']} on the exchange's records; "
                      "nothing was sent. Review it, then clear this halt yourself (kt clear-halt)")
        except Inconsistent as e:
            _halt(ledger, str(e))
            out["intents"].append(dict(intent_id=row["intent_id"], was=row["status"], now=ledger.intent(row["intent_id"])["status"],
                                       note=f"HALTED, nothing else changed: {e}", written=True))
        except (Incomplete, RateLimited, ExchangeError) as e:
            out["intents"].append(dict(intent_id=row["intent_id"], was=row["status"], now=row["status"],
                                       note=f"nothing changed: {type(e).__name__}: {e}"))
    for ticker in sorted({r["ticker"] for r in ledger.intents() if r["status"] in (L.FILLED, L.PARTIAL)}):
        try:
            st = api.get_settlement(ticker)
            held = any(s["ticker"] == ticker for s in ledger.settlements())
            for r in ledger.intents("ticker=? AND status IN (?,?)", (ticker, L.FILLED, L.PARTIAL)):
                out["proof"] = prove(api, ledger, r, settled=held or st is not None)
            if st and ledger.add_settlement(ticker, st["result"], dec(st["payout"]), st.get("ts"), st.get("raw") or st):
                out["settlements"].append(ticker)
        except (RateLimited, ExchangeError) as e:
            out.setdefault("notes", []).append(f"{ticker}: position or settlement not read ({type(e).__name__}: {e}); nothing changed")
    out["unresolved"] = [r["intent_id"] for r in ledger.unresolved()]
    out["halted"] = ledger.halted()
    return out
