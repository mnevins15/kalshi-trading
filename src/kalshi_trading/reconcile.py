"""Read-only reconciliation report built from the ledger (and optionally the exchange)."""
from __future__ import annotations

from decimal import Decimal

from . import ledger as L
from .money import ZERO, dec


def sync_settlements(ledger: L.Ledger, api, tickers) -> list[str]:
    """Pull settlement records for tickers we traded. Read-only on the exchange."""
    new = []
    for t in tickers:
        s = api.get_settlement(t)
        if s and ledger.add_settlement(t, s["result"], dec(s["payout"]), s.get("ts"), s):
            new.append(t)
    return new


def economics(ticker: str, fills, settlement=None, *, unresolved: int = 0) -> dict:
    """Costs, fees, exchange netting and settlement value of one market, from its fills ((side, count, price, fee), in
    the order they happened) and its settlement (`result`, `payout`), if there is one.

    `unresolved`: how many orders of this market have an outcome that is not known. While there is one, the market's
    net P&L is NOT STATED (None), settled or not: an order that may have filled is not a zero, and neither is the sum
    of the others (`measure.py` keeps the same rule for the comparison of the ledgers). Its other figures are then only
    what is known so far (`known_so_far`). Nor is it stated where the settlement paid anything but what these fills
    make: the two are not of the same contracts."""
    yes = no = cost = fee = netted = ZERO
    for side, count, price, f in fills:
        c = dec(count)
        cost += c * dec(price)
        fee += dec(f)
        if side == "yes":
            yes += c
        else:
            no += c
        n = min(yes, no)            # opposing contracts net out and pay $1 per pair
        yes, no, netted = yes - n, no - n, netted + n
    st = settlement
    expected_payout = None
    if st:
        expected_payout = yes if st["result"] == "yes" else no
    payout = dec(st["payout"]) if st else None
    pnl = (netted + payout - cost - fee) if st and not unresolved and payout == expected_payout else None
    return dict(ticker=ticker, open_yes=yes, open_no=no, purchase_cost=cost, fees=fee, netting_payout=netted,
                settled=bool(st), result=st["result"] if st else None, settlement_payout=payout,
                expected_settlement_payout=expected_payout, unresolved_orders=unresolved, known_so_far=bool(unresolved), net_pnl=pnl)


def not_stated(m: dict) -> str:
    """Why `economics` states no net P&L of a market that has settled or holds an open order; "" otherwise."""
    if m["unresolved_orders"]:
        return f"{m['unresolved_orders']} order(s) unresolved"
    if m["settled"] and m["settlement_payout"] != m["expected_settlement_payout"]:
        return f"the settlement paid {_s(m['settlement_payout'])}, and these fills make {_s(m['expected_settlement_payout'])}"
    return ""


def ticker_economics(ledger: L.Ledger, ticker: str) -> dict:
    """`economics` of one market as this ledger holds it."""
    st = next((s for s in ledger.settlements() if s["ticker"] == ticker), None)
    return economics(ticker, [(f["side"], f["count"], f["price"], f["fee"]) for f in ledger.fills("ticker=?", (ticker,))], st,
                     unresolved=sum(1 for r in ledger.unresolved() if r["ticker"] == ticker))


def build_report(ledger: L.Ledger, api=None) -> dict:
    intents = ledger.intents()
    tickers = sorted({r["ticker"] for r in intents})
    problems = []
    by_status: dict[str, int] = {}
    for r in intents:
        by_status[r["status"]] = by_status.get(r["status"], 0) + 1
        if r["status"] in L.NON_TERMINAL:
            problems.append(f"intent {r['intent_id']} unresolved ({r['status']})")
        if r["status"] in L.TERMINAL:
            fills = ledger.fills("intent_id=?", (r["intent_id"],))
            if sum((dec(f["count"]) for f in fills), ZERO) != dec(r["filled_count"]):
                problems.append(f"intent {r['intent_id']} fill records do not sum to filled_count")
            if dec(r["charged"]) > dec(r["reserved"]):
                problems.append(f"intent {r['intent_id']} charged more than reserved")
            if dec(r["actual_fee"]) > dec(r["fee_ceiling"]):
                problems.append(f"intent {r['intent_id']} actual fee above fee ceiling")
    markets = []
    for t in tickers:
        e = ticker_economics(ledger, t)
        if e["settled"] and e["settlement_payout"] != e["expected_settlement_payout"]:
            problems.append(f"{t}: settlement payout {e['settlement_payout']} != expected {e['expected_settlement_payout']}")
        if api is not None and not e["settled"]:
            try:
                actual = api.get_position(t)
                if actual != e["open_yes"] - e["open_no"]:
                    problems.append(f"{t}: exchange position {actual} != ledger {e['open_yes'] - e['open_no']}")
            except Exception as ex:  # noqa: BLE001
                problems.append(f"{t}: cannot read exchange position: {ex}")
        markets.append(e)
    budgets = []
    for b in ledger.db.execute("SELECT scope, cap FROM budgets ORDER BY scope"):
        used = ledger.charged(b["scope"])
        budgets.append(dict(scope=b["scope"], cap=dec(b["cap"]), charged=used, remaining=dec(b["cap"]) - used))
        if used > dec(b["cap"]):
            problems.append(f"budget {b['scope']} over cap")
    cash = None
    base = ledger.get_meta("baseline_cash")
    if api is not None and base is not None:
        flow = sum(((m["netting_payout"] + (m["settlement_payout"] or ZERO) - m["purchase_cost"] - m["fees"])
                    for m in markets), ZERO)
        actual = api.get_balance()
        cash = dict(baseline=dec(base), expected=dec(base) + flow, exchange=actual)
        if actual != dec(base) + flow:
            problems.append(f"cash {actual} != expected {dec(base) + flow}")
    halted = ledger.halted()
    if halted:
        problems.append(f"HALTED: {halted}")
    return dict(binding=ledger.get_meta("binding"), intents=len(intents), by_status=by_status,
                fills=len(ledger.fills()), blocked_signals=len(ledger.blocked()), markets=markets,
                budgets=budgets, cash=cash, halted=halted, problems=problems, reconciled=not problems)


def _s(v):
    return "-" if v is None else (format(v, "f") if isinstance(v, Decimal) else str(v))


def render(rep: dict) -> str:
    out = [f"RECONCILIATION REPORT  binding={rep['binding']}",
           f"  intents={rep['intents']} {rep['by_status']}  fills={rep['fills']}  blocked_signals={rep['blocked_signals']}"]
    for m in rep["markets"]:
        out.append(f"  {m['ticker']}: cost={_s(m['purchase_cost'])} fees={_s(m['fees'])} netting={_s(m['netting_payout'])} "
                   f"open_yes={_s(m['open_yes'])} open_no={_s(m['open_no'])} result={_s(m['result'])} "
                   f"payout={_s(m['settlement_payout'])} net_pnl="
                   + (f"NOT STATED ({why}): the figures here are what is known so far" if (why := not_stated(m)) else _s(m["net_pnl"])))
    for b in rep["budgets"]:
        out.append(f"  budget {b['scope']}: cap={_s(b['cap'])} charged={_s(b['charged'])} remaining={_s(b['remaining'])}")
    if rep["cash"]:
        c = rep["cash"]
        out.append(f"  cash: baseline={_s(c['baseline'])} expected={_s(c['expected'])} exchange={_s(c['exchange'])}")
    for p in rep["problems"]:
        out.append(f"  PROBLEM: {p}")
    out.append("  STATUS: " + ("RECONCILED" if rep["reconciled"] else "NOT RECONCILED"))
    return "\n".join(out)
