"""`kt pilot recover`: what became of the BTC pilot's orders, from the exchange's own records, read-only there.

The gap it closes. The pilot's process ends by reading the exchange once more for every order it could not settle. What
stayed open then (an acknowledgment lost, records behind it, a process killed) kept its reservation, and no later
command read it again.

Two steps, in any later process, with both STOP switches set and the pilot switched off. Both read with the DATA key
alone, GET only, the account's own records of the pilot's one market and nothing else (`kalshi_client.RecoveryClient`):
  `inspect` (the default)  shows, order by order, what the ledger holds, what the exchange shows and exactly what an
                           apply would change. It opens the ledger read-only and writes nothing anywhere.
  `apply`                  the separate, audited step. Under the sender's own lock and the ledger's writer lock it reads
                           everything again and applies the plan only if it is still the one whose code the owner gives:
                           one transaction, with one journal line (`pilot_recover`) that keeps every row it replaced as
                           it was, the exchange's records, the owner's name and the code. A crash leaves all of it or
                           none of it; a repeat finds nothing to apply.
Neither sends, changes, cancels or resends an order, arms, resumes, clears or sets a halt, touches a STOP switch, an
authorization, the pilot's own record (`pilot_record`: the initial pilot stays over), its report or Stage B's record.

Which account: before any order is read, the data key must be the one the run's own preview proved, or its key list
must show the run's execution key. An order's `user_id` must then match the account identity of that preview.

When an order is final. Exactly one order of the exchange carries its client id (every order of the market is read,
live and archived, each list to its end: there is no client-id filter); its market, side, price, size and subaccount
are the intent's; the exchange calls it executed or canceled; its fills add up to its filled count, fees and cost, are
each within the limit, are at least what its own answer reported, and cost no more than its reservation. Anything less
than a whole fill also needs ten minutes since the send. A zero fill is the order's own terminal record saying zero,
never an empty page, and not a record that calls the order executed (unless its own answer said zero too).

And the whole market must add up, because a contract that lost pays nothing, as an order that never filled does:
  open       its position must be what all its fills make;
  settled    its settlement must agree with all its fills: the payout, the contracts held of each side, and no more in
             fees than theirs. A settlement with no fill at all beside it is a record that is behind, not a zero;
  between    a settled market's position reads zero too. From the close until the settlement is listed, or for an hour,
             nothing less than a whole fill is final.

What stays open. An order the lists do not show is never taken as not delivered: it keeps its reservation and stays
unresolved (one still marked SENT is marked UNKNOWN, so that the owner's documented `kt resolve-unknown` can judge it).
The one exception was never sent: no SENT mark, which is stored before the one write. A read that failed, or shows an
earlier state, concludes nothing. Records that contradict each other, or a ledger that disagrees with the pilot's own
record, block every change: they are only reported. While any order is unresolved, or the exchange disagrees about one
the ledger closed, or its records are not whole, the market's net P&L is not stated.

An order the ledger already closed is compared too. If the exchange shows fills it lacks, the plan adds them and
restates its totals; a fill it holds that the exchange does not show, or shows differently, is a contradiction.
"""
from __future__ import annotations

import fcntl
import json
import os
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from decimal import Decimal

from .. import guards, keyscope, pilot_record, reconcile
from .. import ledger as L
from ..exchange import ExchangeError, RateLimited
from ..money import ZERO, dec
from .pilot import KIND as PILOT
from .pilot_keys import fingerprint
from .stage_b_recovery import (Incomplete, Inconsistent, Refused, VenueFill, VenueOrder, _d, _ms, _payout, check_fills, check_order,
                               digest, parse_fill, parse_order)

JOURNAL = "pilot_recover"
MIN_AGE_MS = 10 * 60 * 1000              # as `resolution.MIN_AGE_MS`: a slow record is never taken for an absent one
SETTLING_MS = 60 * 60 * 1000             # how long a closed market may be without a listed settlement; a judgment, nothing documents it
MONEY = ("filled_count", "actual_cost", "actual_fee", "charged")
FIELDS = ("status", "order_id", *MONEY)
OPTIONAL = ("fees", "fill_cost")         # an order record may leave these out; its fills carry both
SETTLEMENT = ("revenue_dollars", "yes_count_fp", "no_count_fp", "fee_cost")      # documented as required in every settlement record

# Verdicts on one order.
AGREES, SETTLE, CORRECT, MARK, HELD, CONFLICT, UNREAD = "agrees", "settle", "correct", "mark", "held", "conflict", "unread"
CHANGES = (SETTLE, CORRECT, MARK)


@dataclass
class Item:
    row: dict                                  # the ledger's row, whole, as it is
    verdict: str
    why: str = ""
    order: VenueOrder | None = None
    fills: list = field(default_factory=list)   # the exchange's fills of this order
    add: list = field(default_factory=list)     # those the ledger lacks
    after: dict | None = None                  # the fields an apply would write

    def hold(self, verdict: str, why: str) -> None:
        self.verdict, self.why, self.add, self.after = verdict, why, [], None


@dataclass
class Records:
    """What the exchange holds for the market, both tiers of each list read to the end."""
    orders: dict
    raw: dict
    fills: dict
    settlement: dict | None                    # result, payout, the contracts it counts (`yes`, `no`), its `fee`, ts, raw
    position: Decimal | None                   # read only while there is no settlement


@dataclass
class Plan:
    run_id: str
    ticker: str
    armed: dict
    stopped: str | None
    halted: str | None
    items: list
    account: str = ""
    conflicts: list = field(default_factory=list)
    incomplete: list = field(default_factory=list)
    notes: list = field(default_factory=list)   # worth reading, and no reason to wait
    records: Records | None = None
    settlement: dict | None = None             # the market's settlement an apply would record
    market: dict = field(default_factory=dict)  # `reconcile.economics` before, and after the apply
    code: str | None = None
    requests: int = 0
    at: int = 0                                 # the moment it was judged at, by the ledger's clock

    @property
    def changes(self) -> list:
        return [i for i in self.items if i.verdict in CHANGES]

    @property
    def unresolved(self) -> list:
        return [i for i in self.items if i.row["status"] in L.NON_TERMINAL]


# ------------------------------------------------------------------------------------------------- the ledger's side
def _run(led: L.Ledger) -> tuple[dict, dict, list[dict]]:
    """The one run this ledger was used for: what was armed, its own preview, its orders."""
    armed = json.loads(led.get_meta("pilot_armed") or "null")
    rows = [dict(r) for r in led.intents()]
    if not armed:
        raise Refused("this ledger shows no armed pilot run" + (f" and {len(rows)} order(s): it is not as this engine leaves one"
                                                                if rows else ": there is nothing to recover"))
    if armed.get("rehearsal"):
        raise Refused("this is a rehearsal's ledger: its orders are on the in-process mock exchange, never at Kalshi")
    a = led.db.execute("SELECT * FROM authorizations WHERE run_id=? AND kind=?", (armed["run_id"], PILOT)).fetchone()
    if a is None:
        raise Refused("the armed run's own preview is not in this ledger, so its account cannot be proven: nothing was read")
    guards.assert_ticker_allowed(armed["ticker"])
    return armed, dict(json.loads(a["preview"]), env=a["env"], account=a["account"]), rows


def _file_conflicts(led: L.Ledger, armed: dict, preview: dict, rows: list[dict]) -> list[str]:
    """What the ledger and the pilot's own record beside it contradict, before the exchange is asked. Files only."""
    out = []
    want = (armed["run_id"], armed["ticker"], preview["env"], preview["account"])
    if any((r["run_id"], r["ticker"], r["env"], r["account"]) != want for r in rows):
        out.append("the ledger holds an order of another run, market, environment or account than the armed run's")
    orders = {r["intent_id"]: r["order_id"] for r in rows}
    if any(f["ticker"] != armed["ticker"] or f["intent_id"] not in orders or orders[f["intent_id"]] != f["order_id"] for f in led.fills()):
        out.append("the ledger holds a fill that belongs to none of its orders")
    try:
        items = pilot_record.entries(led.path)
        runs = pilot_record.runs(items)
        lost = pilot_record.lost(led, items)
    except pilot_record.RecordRefused as e:
        return out + [str(e)]
    if rows and (list(runs) != [armed["run_id"]] or not runs[armed["run_id"]]["armed"]):
        out.append("the pilot's own record does not show this ledger's run as the one armed: one of the two was replaced")
    elif {r["intent_id"] for r in rows} - {e["intent_id"] for r in runs.values() for e in r["reserved"]}:
        out.append("the ledger holds an order the pilot's own record never saw reserved: one of the two was replaced")
    if lost:
        out.append(f"the pilot's own record shows {len(lost)} order(s) that this ledger does not hold (client order ids "
                   f"{', '.join(e['client_order_id'] for e in lost[:5])}): the ledger is an earlier copy or was replaced, or the last "
                   "reservation never committed")
    return out


def account_proof(api, preview: dict) -> str:
    """Before anything about an order is read: this data key reads the run's account."""
    if getattr(api, "key_role", None) != keyscope.DATA:
        raise Refused(f"recovery reads with the data key only; this client holds the {getattr(api, 'key_role', None)} key")
    if api.env != preview["env"]:
        raise Refused(f"the run was made on {preview['env']!r}; this client reads {api.env!r}")
    shown = preview.get("key_binding") or {}
    bound = shown.get("binding") or {}
    if not bound.get("data_key_fingerprint") or not bound.get("key_fingerprint") or shown.get("subaccount") is None:
        raise Refused("the run's preview shows no key binding: its account cannot be proven, so nothing was read")
    if int(getattr(api, "subaccount", 0) or 0) != int(shown["subaccount"]):
        raise Refused(f"the run used subaccount {shown['subaccount']}; this client reads subaccount {api.subaccount}")
    fp = keyscope.fingerprint(str(api.key_id))
    if fp == bound["data_key_fingerprint"]:
        return "the data key the run's own preview proved"
    try:
        listing = api.list_api_keys()
    except Exception as e:  # noqa: BLE001 - every failure to read the list refuses; none is retried
        raise Refused(f"this is not the run's data key, and its key list could not be read ({type(e).__name__})") from e
    listed = {keyscope.fingerprint(str(k.get("api_key_id"))) for k in (listing or {}).get("api_keys", []) if isinstance(k, dict)}
    if fp in listed and bound["key_fingerprint"] in listed:
        return "a new data key, whose own key list shows the run's execution key"
    raise Refused("this data key is not the one the run's preview proved, and its key list does not show the run's execution key: "
                  "it may read another account. No order was read")


# --------------------------------------------------------------------------------------------- the exchange's records
def _tiers(read, ticker: str, parse, key: str, same: tuple) -> tuple[dict, dict]:
    """One list, live then archived, each to its end, by id. A record seen twice counts once, and must read the same:
    within a tier a difference means the list moved while it was read (incomplete), between tiers a contradiction."""
    out, raw = {}, {}
    for tier, historical in (("live", False), ("archive", True)):
        for d in read(ticker=ticker, historical=historical):
            r = parse(d, tier)
            k = getattr(r, key)
            if k not in out:
                out[k], raw[k] = r, d
                continue
            if not all(getattr(r, f) == getattr(out[k], f) or (f in OPTIONAL and None in (getattr(r, f), getattr(out[k], f))) for f in same):
                what = f"{key.replace('_id', '')} {k}"
                if out[k].tier == tier:
                    raise Incomplete(f"{what} was listed twice and reads differently: the list changed while it was read")
                raise Inconsistent(f"{what} differs between the live list and the archive")
            lacks = [f for f in OPTIONAL if f in same and getattr(out[k], f) is None]
            if lacks:                            # what only the second copy says is compared with the fills all the same
                out[k] = replace(out[k], **{f: getattr(r, f) for f in lacks})
    return out, raw


def read(api, ticker: str) -> Records:
    """Every record of the market, or an exception: never a partial picture. Reads only; none is repeated. Both tiers
    of the orders and fills are always read whole, so where the archive begins (`/historical/cutoff`) decides nothing."""
    orders, raw = _tiers(lambda *, ticker, historical: api.order_records(ticker, historical=historical), ticker, parse_order, "order_id",
                         ("client_order_id", "ticker", "side", "book_side", "yes_price", "count", "filled", "fees", "fill_cost", "status",
                          "subaccount", "user_id"))
    fills, _ = _tiers(api.fill_records, ticker, parse_fill, "fill_id", ("order_id", "ticker", "side", "count", "paid", "fee"))
    if any(x.ticker != ticker for x in (*orders.values(), *fills.values())):
        raise Inconsistent("a list read for this market holds a record of another one")
    st = [s for s in api.settlement_records(ticker) if isinstance(s, dict) and s.get("ticker") == ticker]
    if len(st) > 1:
        raise Inconsistent("the exchange lists two settlements of this market")
    if st:
        result, lacks = st[0].get("market_result"), [k for k in SETTLEMENT if st[0].get(k) is None]
        if result not in ("yes", "no") or lacks:
            raise Incomplete(f"the market's settlement reads result {result!r}" + (f" and has no {', '.join(lacks)}" if lacks else "")
                             + ": only a yes or no settlement with its payout, its counts and its fees is understood")
        payout, yes, no, fee = (_d(st[0][k], k) for k in SETTLEMENT)
        return Records(orders, raw, fills, dict(result=result, payout=payout, yes=yes, no=no, fee=fee, ts=_ms(st[0].get("settled_time")),
                                                raw=st[0]), None)
    rows = [p for p in api.position_records(ticker) if isinstance(p, dict) and p.get("ticker") == ticker]
    if len(rows) > 1 or (rows and rows[0].get("position_fp") is None):
        raise Incomplete("the position in this market does not read as one row with its count")
    return Records(orders, raw, fills, None, _d(rows[0]["position_fp"], "position_fp") if rows else ZERO)


# ------------------------------------------------------------------------------------------------------- the judgment
def _absent(row: dict, age_ms: int, acknowledged: Decimal | None) -> Item:
    """The complete lists hold no order with this client id. Never proof that it was not delivered."""
    st = row["status"]
    if st in (L.UNSENT, L.REJECTED, L.RESOLVED_ABSENT):
        if acknowledged:
            raise Inconsistent(f"the ledger closed it as {st} although its own answer reported {acknowledged} filled")
        if row["order_id"]:
            raise Inconsistent(f"the ledger closed it as {st} although it holds the exchange's id for it: the exchange has shown this order")
        return Item(row, AGREES)
    if st in L.TERMINAL:
        return Item(row, HELD, "the exchange's lists do not show it now")
    if st == L.RESERVED:
        if age_ms < MIN_AGE_MS:
            return Item(row, HELD, "reserved less than ten minutes ago")
        return Item(row, SETTLE, "never marked SENT, a mark stored before the one write, and the exchange lists no such order: it was never sent",
                    after=dict({k: "0" for k in MONEY}, status=L.UNSENT))
    why = ("the exchange's lists, live and archived, do not show it. That does not prove it was never delivered or never filled: it stays "
           "unresolved, with its whole reservation held") + (f". Its own answer reported {acknowledged} filled" if acknowledged is not None else "")
    if st == L.SENT:
        return Item(row, MARK, why, after=dict(status=L.UNKNOWN))
    return Item(row, HELD, why)


def _judge(row: dict, held: list, rec: Records, identity: tuple, acknowledged: Decimal | None, now: int) -> Item:
    age = now - int(row["send_ts"] or row["created_ts"] or 0)
    mine = [o for o in rec.orders.values() if o.client_order_id == row["client_order_id"]]
    if len(mine) > 1:
        raise Inconsistent(f"{len(mine)} orders of the exchange carry the client id of one intent")
    if not mine:
        if row["order_id"] and row["order_id"] in rec.orders:
            raise Inconsistent("the exchange shows another client id on the order the ledger holds for this intent")
        return _absent(row, age, acknowledged)
    o = mine[0]
    pinned, shown = identity
    check_order(replace(o, status="canceled"), row, pinned)          # its terms and its account; its status is judged next
    if shown and o.user_id and fingerprint(o.user_id) != shown:
        raise Inconsistent("the order's account identity is not the one the run's preview proved")
    if o.status not in ("executed", "canceled"):
        raise Incomplete(f"the exchange still shows it {o.status}; an immediate-or-cancel order does not stay so: this reading is behind")
    fills = sorted((f for f in rec.fills.values() if f.order_id == o.order_id), key=lambda f: (f.ts or 0, f.fill_id))
    filled, cost, fee = check_fills(fills, o, row, held)
    if acknowledged is not None and filled < acknowledged:
        raise Incomplete(f"its own answer reported {acknowledged} filled and the records show {filled}: they are behind it")
    if o.status == "executed" and filled == ZERO and acknowledged != ZERO:
        raise Incomplete("the exchange calls it executed and shows nothing filled: one of the two is behind the other")
    if cost + fee > dec(row["reserved"]):
        raise Inconsistent(f"its fills cost {cost + fee} with fees, more than its reservation of {row['reserved']}")
    if filled < dec(row["count"]) and age < MIN_AGE_MS:
        raise Incomplete(f"the exchange shows {filled} of {o.count} filled, less than ten minutes after it was sent: too early to call that final")
    status = L.ZERO_FILL if filled == ZERO else (L.FILLED if filled == dec(row["count"]) else L.PARTIAL)
    after = dict(status=status, order_id=o.order_id, filled_count=str(filled), actual_cost=str(cost), actual_fee=str(fee), charged=str(cost + fee))
    have = {h["fill_id"] for h in held}
    add = [f for f in fills if f.fill_id not in have]
    if not add and not _changed(row, after):
        return Item(row, AGREES, order=o, fills=fills)
    if row["status"] in L.NON_TERMINAL:
        return Item(row, SETTLE, order=o, fills=fills, add=add, after=after)
    return Item(row, CORRECT, f"the ledger closed it as {row['status']}, and the exchange's complete records say otherwise", order=o, fills=fills,
                add=add, after=after)


def _changed(row: dict, after: dict) -> list[str]:
    return [k for k, v in after.items() if (dec(row[k] or "0") != dec(v) if k in MONEY else row[k] != v)]


def _net(fills) -> Decimal:
    return sum((f.count if f.side == "yes" else -f.count for f in fills), ZERO)


def _held(pairs) -> tuple:
    """The contracts of each side from (side, count) pairs, in the two ways a settlement may count them: every contract
    bought, or what is left once opposing ones have netted. The documentation does not say which."""
    yes, no = (sum((n for side, n in pairs if side == want), ZERO) for want in ("yes", "no"))
    pair = min(yes, no)
    return (yes, no), (yes - pair, no - pair)


def _market(plan: Plan, led: L.Ledger, now: int) -> None:
    """Does the whole market add up? If not, nothing in it may change. Then: may its settlement be recorded?"""
    rec = plan.records
    fills = list(rec.fills.values())
    if any(f.order_id not in rec.orders for f in fills):
        plan.incomplete.append("the exchange lists a fill of an order that its order lists do not show: they are behind")
    pilots = {i.row["client_order_id"] for i in plan.items}
    others = sum(1 for o in rec.orders.values() if o.client_order_id not in pilots)
    if others:
        plan.conflicts.append(f"{others} order(s) in this market are not this pilot's: activity outside the pilot, so the market's position and "
                              "payout are not the pilot's alone")
    held = next((s for s in led.settlements() if s["ticker"] == plan.ticker), None)
    st = rec.settlement
    if st is None:
        net = _net(fills)
        if held is not None:
            plan.incomplete.append("the ledger holds this market's settlement and the exchange's list does not show it now")
        elif rec.position != net:
            say = f"the position reads {rec.position} and the exchange's own fills make {net}"
            if rec.position == sum((o.filled if o.side == "yes" else -o.filled for o in rec.orders.values()), ZERO):
                plan.incomplete.append(say + ", while its orders report that position filled: the fills are behind")
            elif rec.position == ZERO:
                plan.incomplete.append(say + ": the market may be settling; its settlement decides")
            else:
                plan.conflicts.append(say + ": a record is behind, or an order was placed outside the pilot (on the website, for instance)")
        elif rec.position == ZERO and 0 <= now - int(plan.armed.get("end_ts") or 0) < SETTLING_MS and any(
                (i.after or i.row)["status"] in (L.ZERO_FILL, L.PARTIAL) for i in plan.items):
            plan.incomplete.append("the market closed less than an hour ago and its settlement is not listed yet. A settled market's position reads 0 "
                                   "too, so a fill that the lists still miss would not show: nothing less than a whole fill is final until the "
                                   "settlement is listed, or an hour after the close")
        return
    if held is not None and (held["result"], dec(held["payout"])) != (st["result"], st["payout"]):
        plan.conflicts.append(f"the ledger holds a settlement of {held['result']}, {held['payout']}; the exchange shows {st['result']}, {st['payout']}")
    if not fills:
        plan.incomplete.append("the exchange lists this market's settlement and not one fill: a settlement is listed for a market something was held "
                               "in, so its lists of orders and fills are behind it")
        return
    pairs = [(f.side, f.count) for f in fills]
    want = _payout(pairs, st["result"])
    if st["payout"] != want:
        plan.conflicts.append(f"the market settled {st['result']} and paid {st['payout']}; the exchange's own fills make {want}")
    if (st["yes"], st["no"]) not in _held(pairs):
        (yes, no), _ = _held(pairs)
        say = f"the market's settlement counts {_n(st['yes'])} YES and {_n(st['no'])} NO held, and the exchange's own fills make {_n(yes)} and {_n(no)}"
        if (st["yes"], st["no"]) in _held([(o.side, o.filled) for o in rec.orders.values()]):
            plan.incomplete.append(say + ", while its orders report that many filled: the fills are behind")
        else:
            plan.conflicts.append(say + ": an order or a fill is missing from the lists, which may be behind, or an order was placed outside the pilot "
                                  "(on the website, for instance)")
    fees = sum((f.fee for f in fills), ZERO)
    if st["fee"] > fees:
        plan.incomplete.append(f"the market's settlement reports fees of {_n(st['fee'])}, and its own fills only {_n(fees)}: a fill may be missing from "
                               "the lists")
    elif st["fee"] < fees:
        plan.notes.append(f"the settlement reports fees of {_n(st['fee'])}; its own fills add up to {_n(fees)}, and each fill's own fee is what is booked")
    known = {f["fill_id"] for f in led.fills()} | {f.fill_id for i in plan.items for f in i.add}
    if held is None and set(rec.fills) == known:             # every fill the payout stands on is in the ledger once this is applied
        plan.settlement = dict(result=st["result"], payout=str(st["payout"]), ts=st["ts"], raw=st["raw"])


def _plan(led: L.Ledger, base: tuple, rec: Records | None, why: list, now: int, contradiction: str | None = None) -> Plan:
    """What the records conclude about every order of the run, and what an apply would change. Writes nothing."""
    armed, preview, rows = base
    conflicts = _file_conflicts(led, armed, preview, rows) + ([contradiction] if contradiction else [])
    plan = Plan(armed["run_id"], armed["ticker"], armed, led.get_meta("pilot_stopped"), led.halted(), [], records=rec, conflicts=conflicts,
                incomplete=list(why), at=now)
    identity = (led.get_meta("exchange_user_id"), (preview.get("key_binding") or {}).get("account_identity"))
    for row in rows:
        if rec is None:
            plan.items.append(Item(row, UNREAD))
            continue
        n = len(plan.items) + 1
        try:
            item = _judge(row, led.fills("intent_id=?", (row["intent_id"],)), rec, identity, led.acknowledged_fill(row["intent_id"]), now)
        except (Incomplete, Inconsistent) as e:
            seen = [o for o in rec.orders.values() if o.client_order_id == row["client_order_id"]]
            o = seen[0] if len(seen) == 1 else None
            item = Item(row, HELD if isinstance(e, Incomplete) else CONFLICT, str(e), order=o,
                        fills=[] if o is None else [f for f in rec.fills.values() if f.order_id == o.order_id])
        if item.verdict == CONFLICT:
            plan.conflicts.append(f"order {n}: {item.why}")
        elif item.verdict == HELD and row["status"] in L.TERMINAL:      # closed, and the records no longer show it so: they are behind
            plan.incomplete.append(f"order {n}, which the ledger closed as {row['status']}: {item.why}")
        plan.items.append(item)
    wrong = any(i.verdict == CORRECT for i in plan.items)            # also when nothing may change below
    if rec is not None:
        _market(plan, led, now)
        if plan.conflicts or plan.incomplete:
            plan.settlement = None
            for i in plan.changes:
                i.hold(HELD, "nothing in this market changes while " + ("its records contradict each other" if plan.conflicts else
                                                                         "its records do not add up yet"))
    fills = [(f["side"], f["count"], f["price"], f["fee"]) for f in led.fills("ticker=?", (plan.ticker,))]
    st = next((s for s in led.settlements() if s["ticker"] == plan.ticker), None)
    left = sum(1 for i in plan.items if (i.after or i.row)["status"] in L.NON_TERMINAL)
    after = fills + [(f.side, f.count, f.paid, f.fee) for i in plan.items for f in i.add]
    plan.market = dict(before=reconcile.economics(plan.ticker, fills, st, unresolved=len(plan.unresolved)),
                       after=reconcile.economics(plan.ticker, after, plan.settlement or st, unresolved=left))
    doubt = ("the records contradict each other" if plan.conflicts else "the exchange's records are not whole" if plan.incomplete else None)
    for m, more in ((plan.market["before"], "the exchange disagrees about an order the ledger closed" if wrong else None), (plan.market["after"], None)):
        m["not_stated"] = f"{m['unresolved_orders']} order(s) unresolved" if m["unresolved_orders"] else doubt or more
        if m["not_stated"]:
            m["net_pnl"] = None
    if plan.changes or plan.settlement:
        plan.code = digest(dict(run=plan.run_id, ticker=plan.ticker, settlement=plan.settlement,
                                ledger=[[r["intent_id"], [r[k] for k in FIELDS]] for r in rows], held=None if st is None else [st["result"], st["payout"]],
                                changes=[[i.row["intent_id"], i.verdict, {k: i.row[k] for k in FIELDS}, i.after,
                                          [_fill(f) for f in i.add]] for i in plan.changes],
                                position=rec.position, orders=sorted([o.order_id, o.client_order_id, o.status, o.filled, o.fees, o.fill_cost]
                                                                     for o in rec.orders.values()),
                                fills=sorted(_fill(f) for f in rec.fills.values())))[:12]
    return plan


def _fill(f: VenueFill) -> list:
    return [f.fill_id, f.order_id, f.side, str(f.count), str(f.paid), str(f.fee)]


def _read_and_plan(api, led: L.Ledger, base: tuple) -> Plan:
    how = account_proof(api, base[1])
    rec, why, contradiction = None, [], None
    try:
        rec = read(api, base[0]["ticker"])
    except RateLimited:
        why = ["the exchange answered that its rate limit is reached: nothing was read again, and nothing is concluded"]
    except (ExchangeError, Incomplete) as e:
        why = [str(e)]
    except Inconsistent as e:
        contradiction = str(e)
    plan = _plan(led, base, rec, why, led.now(), contradiction)
    plan.account, plan.requests = how, getattr(api, "requests_made", 0)
    return plan


# -------------------------------------------------------------------------------------------------- the two commands
@contextmanager
def _no_sender(state_dir: str, *, exclusive: bool):
    """The isolated sender's own lock (`sender.lock`). No sender runs while this does (its reads count against the same
    account's limits, and its last orders are its own to settle), none starts, and no two applies overlap."""
    path = os.path.join(state_dir, "sender.lock")
    try:
        fh = open(path, "a+" if exclusive else "r")
    except FileNotFoundError:
        yield                                   # no sender ever ran here (a copied ledger): nothing to wait for
        return
    try:
        fcntl.flock(fh, (fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH) | fcntl.LOCK_NB)
    except OSError:
        fh.close()
        raise Refused("a pilot's sender, or another recovery, is running in this folder: run this again once it has ended") from None
    try:
        yield
    finally:
        fh.close()


def _ledger_path(state_dir: str) -> str:
    path = os.path.join(state_dir, "pilot.db")
    if os.path.exists(path):
        return path
    try:
        seen = pilot_record.entries(path)
    except pilot_record.RecordRefused as e:
        raise Refused(f"there is no pilot ledger at {path}, and {e}") from None
    raise Refused(f"there is no pilot ledger at {path}" + (
        f", and the pilot's own record beside it shows a run with {sum(e['kind'] == pilot_record.RESERVED for e in seen)} order(s): the ledger "
        "was removed. Nothing is made in its place; compare Kalshi's own order history" if seen else ": there is nothing to recover"))


def inspect(connect, state_dir: str, *, clock=None) -> Plan:
    """Read-only, here and at the exchange. `connect()` gives the data key's `RecoveryClient`; it is called only once
    the files show a run to look for."""
    led = L.Ledger(_ledger_path(state_dir), readonly=True, clock=clock)
    try:
        _run(led)                                # with no run to look for, refused before the sender's lock is touched
        with _no_sender(state_dir, exclusive=False):
            return _read_and_plan(connect(), led, _run(led))
    finally:
        led.close()


def apply(connect, state_dir: str, *, plan: str, by: str, clock=None) -> tuple[Plan, Plan]:
    """The plan `inspect` showed, applied if a fresh read still makes exactly that plan. Returns (what was applied, the
    ledger afterwards beside the same records). Raises `Refused`, having changed nothing, in every other case."""
    if not by.strip():
        raise Refused("an apply needs your name (--by), which its journal line keeps")
    path = _ledger_path(state_dir)
    with _no_sender(state_dir, exclusive=True):
        led = L.Ledger(path, writer=True, clock=clock)
        try:
            base = _run(led)
            p = _read_and_plan(connect(), led, base)
            if p.code is None:
                raise Refused("a fresh read finds nothing to apply" + (": " + "; ".join((p.conflicts + p.incomplete)[:3])
                                                                       if p.conflicts or p.incomplete else "") + ". Nothing was changed")
            if p.code != plan.strip():
                raise Refused("a fresh read makes another plan than the one you named: nothing was changed. Run `pilot recover` again and "
                              "read the new plan")
            with led.tx() as db:
                after = _write(db, led, p, by.strip())
            return p, after
        finally:
            led.close()


def _write(db, led: L.Ledger, p: Plan, by: str) -> Plan:
    """The whole plan inside the caller's transaction, and then its own check: with the same records, at the same moment,
    the ledger must leave nothing to apply. Anything unexpected raises, and all of it is undone."""
    now = led.now()
    note = f"settled read-only from the exchange's records by `kt pilot recover` (plan {p.code})"
    for i in p.changes:
        for f in i.add:                         # plain INSERT: a fill already there would be a second count, and raises
            db.execute("INSERT INTO fills(fill_id,order_id,intent_id,ticker,side,count,price,fee,ts,raw) VALUES(?,?,?,?,?,?,?,?,?,?)",
                       (f.fill_id, f.order_id, i.row["intent_id"], f.ticker, f.side, str(f.count), str(f.paid), str(f.fee), f.ts,
                        json.dumps(f.raw, sort_keys=True, default=str)))
        new = dict(i.after, detail=(note if i.verdict != MARK else "sent, and not in the exchange's lists; its outcome is not known")[:400])
        if i.after["status"] in L.TERMINAL:
            new["terminal_ts"] = now
        cur = db.execute(f"UPDATE intents SET {','.join(f'{k}=?' for k in new)} WHERE intent_id=? AND status=? AND charged=? AND filled_count=?",
                         (*new.values(), i.row["intent_id"], i.row["status"], i.row["charged"], i.row["filled_count"]))
        if cur.rowcount != 1:
            raise L.LedgerError(f"intent {i.row['intent_id']} is not as it was read: nothing was changed")
    if p.settlement:
        s = p.settlement
        db.execute("INSERT INTO settlements(ticker,result,payout,ts,raw) VALUES(?,?,?,?,?)",
                   (p.ticker, s["result"], s["payout"], s["ts"], json.dumps(s["raw"], default=str)))
    led.journal(JOURNAL, dict(plan=p.code, by=by, run_id=p.run_id, ticker=p.ticker, settlement=p.settlement, halt_kept=p.halted, changes=[
        dict(intent_id=i.row["intent_id"], what=i.verdict, before=i.row, after=i.after, fills_added=[_fill(f) for f in i.add],
             order=None if i.order is None else _plain_order(p.records.raw[i.order.order_id])) for i in p.changes]))
    base = _run(led)
    again = _plan(led, base, p.records, [], p.at)
    if again.code is not None or again.conflicts or again.incomplete or led.halted() != p.halted:
        raise L.LedgerError("the ledger would not agree with the exchange's records after this apply: nothing was changed")
    again.account, again.requests = p.account, p.requests
    return again


def _plain_order(d: dict) -> dict:
    """The exchange's order record for the journal, with its account identity as a fingerprint."""
    return {k: (fingerprint(v) if k == "user_id" and v else v) for k, v in d.items()}


def recoveries(led: L.Ledger) -> list[dict]:
    """The applies on record, for `kt pilot report`: when, by whom, which plan, how much changed."""
    rows = led.db.execute("SELECT ts, body FROM journal WHERE kind=? ORDER BY id", (JOURNAL,)).fetchall()
    out = []
    for r in rows:
        b = json.loads(r["body"])
        out.append(dict(at=_utc(r["ts"]), by=b.get("by"), plan=b.get("plan"), orders_changed=len(b.get("changes") or []),
                        settlement_recorded=bool(b.get("settlement"))))
    return out


# ------------------------------------------------------------------------------------------------- what the owner reads
def exit_code(p: Plan) -> int:
    """0: every order is final and agrees with the exchange. 3: something can be applied, or is still open. 1: a
    contradiction."""
    if p.conflicts:
        return 1
    return 3 if p.code or p.incomplete or p.unresolved else 0


def _utc(ms) -> str:
    return "at an unrecorded time" if not ms else datetime.fromtimestamp(int(ms) / 1000, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")


def _n(v) -> str:
    """A number as it is, without trailing zeros or an exponent."""
    return format(dec(v or "0").normalize() + ZERO, "f")


def _average(filled, cost) -> str:
    filled = dec(filled or "0")
    return "-" if filled == ZERO else _n((dec(cost) / filled).quantize(Decimal("0.000001")))


def _money_line(m: dict) -> str:
    pnl = f"NOT STATED: {m['not_stated']}" if m["not_stated"] else ("not settled yet" if m["net_pnl"] is None else f"${_n(m['net_pnl'])}")
    return (("known so far: " if m["not_stated"] else "") + f"cost ${_n(m['purchase_cost'])}, fees ${_n(m['fees'])}, open YES {_n(m['open_yes'])}, open NO {_n(m['open_no'])}, netted pairs "
            f"{_n(m['netting_payout'])}, " + (f"settled {m['result']} for ${_n(m['settlement_payout'])}" if m["settled"] else "no settlement recorded")
            + f"; net P&L {pnl}")


def _item_lines(n: int, i: Item) -> list[str]:
    r = i.row
    head = f"{n:>3}. {r['side'].upper()} {_n(r['count'])} at {_n(r['economic_limit'])} or better, " + (
        f"sent {_utc(r['send_ts'])}" if r["send_ts"] else f"reserved {_utc(r['created_ts'])}, never marked sent")
    totals = ("known so far: " if r["status"] in L.NON_TERMINAL else "") + f"filled {_n(r['filled_count'])}, average price {_average(r['filled_count'], r['actual_cost'])}, fee {_n(r['actual_fee'])}, charged {_n(r['charged'])}"
    if i.verdict in (AGREES, UNREAD):
        return [head, f"       {r['status']}: {totals}. " + ("The exchange agrees" if i.verdict == AGREES else "Not compared")]
    out = [head, f"       intent id     {r['intent_id']}", f"       ledger now    {r['status']}: {totals}"
           + (" (its whole reservation, held)" if r["status"] in L.NON_TERMINAL else "")]
    if i.order is not None:
        out.append(f"       exchange      {i.order.status}, filled {_n(i.order.filled)} of {_n(i.order.count)}, in {len(i.fills)} fill(s)")
    if i.why and i.verdict != CONFLICT:          # a contradiction is printed once, with the market's
        out.append(f"       why           {i.why}")
    if i.after is not None:
        a = dict(r, **i.after)
        lines = [f"status {r['status']} -> {a['status']}"]
        for k, name in (("filled_count", "filled"), ("actual_cost", "cost"), ("actual_fee", "fee"), ("charged", "charged")):
            if dec(r[k] or "0") != dec(a[k] or "0"):
                lines.append(f"{name} {_n(r[k])} -> {_n(a[k])}")
        if _average(r["filled_count"], r["actual_cost"]) != _average(a["filled_count"], a["actual_cost"]):
            lines.append(f"average price {_average(r['filled_count'], r['actual_cost'])} -> {_average(a['filled_count'], a['actual_cost'])}")
        if i.after.get("order_id") and not r["order_id"]:
            lines.append("the exchange's order id recorded")
        if i.add:
            lines.append(f"{len(i.add)} fill(s) added")
        if r["status"] in L.NON_TERMINAL:
            back = dec(r["charged"]) - dec(a["charged"])
            lines.append(f"{_n(back)} of the reservation released" if a["status"] in L.TERMINAL else "nothing released")
        out.append("       to apply      " + ("\n" + " " * 21).join(lines))
    return out


def render(p: Plan, *, applied: str | None = None, command: str = "sudo kt-exec-run pilot recover") -> str:
    """The inspection, or, with `applied` (the applied plan's code), the ledger after an apply."""
    out = [("PILOT RECOVERY: APPLIED plan " + applied + ". The sender's own ledger was changed; the exchange was only read") if applied else
           "PILOT RECOVERY: INSPECTION. The exchange and the ledger were only read; nothing was changed",
           f"market {p.ticker}, armed {_utc(p.armed.get('armed_ts'))}; stopped: {p.stopped or 'not recorded (its process did not reach its end)'}",
           f"account: {p.account}; {p.requests} request(s), every one a read with the data key", "", f"ORDERS ({len(p.items)})"]
    if not p.items:
        out.append("  none: this run reserved no order")
    for n, i in enumerate(p.items, 1):
        out += _item_lines(n, i)
    out += ["", "MARKET", f"  the ledger now     {_money_line(p.market['before'])}"]
    if p.code:
        if p.settlement:
            out.append(f"  to apply           the market's settlement recorded: {p.settlement['result']}, ${_n(p.settlement['payout'])}")
        out.append(f"  after the apply    {_money_line(p.market['after'])}")
    out += [f"  NOT READ WHOLE     {x}" for x in p.incomplete] + [f"  CONTRADICTION      {x}" for x in p.conflicts] + [f"  NOTE               {x}" for x in p.notes] + [""]
    open_ = [i for i in p.items if (i.after or i.row)["status"] in L.NON_TERMINAL]
    if p.conflicts:
        out.append("RESULT: NOT AGREED (exit 1). Nothing can be applied while this stands, and nothing was changed. A record can be behind: run this "
                   "again later. If it stays, keep this output and compare Kalshi's own order history; do not edit the ledger.")
    elif p.code:
        out += [f"RESULT: {len(p.changes)} order(s){' and the settlement' if p.settlement else ''} can be brought up to date (exit 3). To apply exactly "
                "what is shown above, and only if a fresh read still shows it:", f"  {command} --apply --plan {p.code} --by \"YOUR NAME\"",
                "It changes the sender's own ledger, in one step, and keeps every value it replaces. It sends nothing."]
    elif exit_code(p):
        out.append("RESULT: STILL OPEN (exit 3). " + ("What the records prove was applied, and nothing more can be concluded now" if applied else
                                                       "Nothing can be concluded now, and nothing was changed") + ". Run this again later; no order is ever resent.")
    else:
        out.append("RESULT: every order is final and agrees with the exchange (exit 0). There is nothing to apply.")
    if open_ and not p.conflicts:
        out.append(f"{len(open_)} order(s) stay unresolved{' after that' if p.code else ''}, each with its reservation held, and the market's P&L is not "
                   "stated: an unknown outcome is never a zero.")
    out.append("The halt stays (" + p.halted[:160] + "): only you clear it, separately." if p.halted else "The ledger is not halted.")
    out.append("Nothing was armed, resumed or sent. The initial pilot is over, whatever this shows.")
    return "\n".join(out)
