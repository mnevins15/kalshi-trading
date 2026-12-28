"""Three-ledger measurement: frozen uncapped simulation vs simulated pilot vs actual execution.

Rows are matched by (market, decision time, side). The pilot-vs-actual gap is EXECUTION DRAG. The frozen-vs-pilot gap
is a difference from ALL CAUSES (`frozen_minus_pilot`): the caps, the other blocks, and, on orders both were given,
the two simulations' own conventions (which clock a book is read on, depth taken and given back, the fee). The CAP
EFFECT is only the part on matched decisions that the pilot's caps blocked (`cap_effect`, from `by_cause`). They are
never mixed. An order the frozen code could not judge (its book unknown at the arrival: status "unavailable" or
"closed") has NO figure: it is unknown, never a zero, and is counted apart. So has an order that was SENT and whose
outcome the ledger does not know yet (status "unresolved": acknowledged or uncertain, not reconciled): it may have
filled, so it is never a zero, never a missed win or an avoided loss, and while one stands the actual ledger's P&L, the
execution drag and the live gap are not stated, in total and for its market and day: only what the other orders made is
given, under that name. Output is operational fact only.
"""
from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal

from . import ledger as L
from .money import ONE, ZERO, dec

DISCLAIMER = ("A tiny capped pilot establishes operational facts only. Do not infer profitability, annualize, "
              "tune, or increase size from these numbers. Pilot results never feed a registered test.")


UNKNOWN_OUTCOME = ("unavailable", "closed")      # the frozen code could not read the book at the arrival: no figure, not a miss
UNRESOLVED = "unresolved"                        # an engine's order whose outcome is not known yet: it may have filled. No figure
NO_FIGURE = UNKNOWN_OUTCOME + (UNRESOLVED,)
CAP_CAUSES = ("blocked: cap", "blocked: pilot_stopped:cap")


def opp_pnl(o: dict, result: str | None):
    """Net settlement P&L of one opportunity held to settlement. None where it is not known: no result yet, an order
    whose outcome the frozen code could not judge, or an order sent whose outcome the ledger does not know yet."""
    if o.get("status") in NO_FIGURE:
        return None
    filled = dec(o.get("filled", "0"))
    if result is None or filled == ZERO:
        return ZERO if filled == ZERO else None
    payoff = ONE if o["side"] == result else ZERO
    return filled * (payoff - dec(o["avg_price"])) - dec(o.get("fee", "0"))


def opportunity_from_intent(ledger: L.Ledger, row) -> dict:
    fills = ledger.fills("intent_id=?", (row["intent_id"],))
    filled = dec(row["filled_count"])
    status = {L.FILLED: "filled", L.PARTIAL: "partial", L.ZERO_FILL: "missed", L.REJECTED: "rejected",
              L.UNSENT: "unsent", L.RESOLVED_ABSENT: "resolved_absent"}.get(row["status"], "unresolved")
    return dict(status=status, side=row["side"], count=row["count"], limit=row["economic_limit"], filled=str(filled),
                avg_price=str(dec(row["actual_cost"]) / filled) if filled else None, fee=row["actual_fee"],
                expected_fee=row["expected_fee"], fee_ceiling=row["fee_ceiling"], decision_ts=row["decision_ts"], send_ts=row["send_ts"],
                ack_ts=row["ack_ts"], exchange_ts=row["exchange_ts"],
                fill_ts=[f["ts"] for f in fills], intent_id=row["intent_id"])


def engine_opportunities(ledger: L.Ledger) -> dict:
    """All trade opportunities seen by an engine ledger: intents plus blocked signals."""
    out = {}
    for r in ledger.intents():
        out[(r["ticker"], r["decision_ts"], r["side"])] = opportunity_from_intent(ledger, r)
    for b in ledger.blocked():
        out.setdefault((b["ticker"], b["decision_ts"], b["side"]),
                       dict(status="blocked", side=b["side"], reason=b["reason"], filled="0", decision_ts=b["decision_ts"]))
    return out


def _day(ts_ms):
    return datetime.fromtimestamp(ts_ms / 1000, tz=timezone.utc).strftime("%Y-%m-%d")


def compare(frozen: dict, pilot: dict, actual: dict | None, results: dict, *, impact_window_ms=5000,
            actual_label="actual") -> dict:
    """frozen/pilot/actual: {(ticker, decision_ts, side): opportunity}. results: {ticker: 'yes'|'no'|None}."""
    rows, tot = [], dict(frozen=ZERO, pilot=ZERO, actual=ZERO)
    by_market: dict = {}
    by_day: dict = {}
    missed_wins = avoided_losses = ZERO
    n_missed_wins = n_avoided_losses = 0
    unresolved: dict = {}                          # market or day -> the actual ledger's orders there whose outcome is not known yet
    drag_known = ZERO
    actual_fill_times: dict = {}
    for key in sorted(set(frozen) | set(pilot) | set(actual or {})):
        ticker, ts, side = key
        if not side:
            continue    # pure skips are preserved in the ledgers; they carry no P&L
        res = results.get(ticker)
        f, p, a = frozen.get(key), pilot.get(key), (actual or {}).get(key)
        fp = opp_pnl(f, res) if f else None
        pp = opp_pnl(p, res) if p else None
        ap = opp_pnl(a, res) if a else None
        row = dict(ticker=ticker, decision_ts=ts, side=side,
                   frozen_status=f and f["status"], pilot_status=p and p["status"], actual_status=a and a["status"],
                   pilot_reason=p.get("reason") if p else None,
                   frozen_pnl=fp, pilot_pnl=pp, actual_pnl=ap,
                   frozen_minus_pilot=(fp - pp) if fp is not None and pp is not None else None,
                   execution_drag=(pp - ap) if pp is not None and ap is not None else None)
        if a:
            if a.get("send_ts") is not None:
                row["decision_to_send_ms"] = a["send_ts"] - a["decision_ts"]
            if a.get("ack_ts") is not None and a.get("send_ts") is not None:
                row["send_to_ack_ms"] = a["ack_ts"] - a["send_ts"]
            row["exchange_ts"] = a.get("exchange_ts")
            if a.get("avg_price") is not None and p and p.get("avg_price") is not None:
                row["slippage_vs_pilot"] = dec(a["avg_price"]) - dec(p["avg_price"])
            prev = actual_fill_times.get(ticker, [])
            row["own_orders_may_have_moved_book"] = any(0 <= ts - t <= impact_window_ms for t in prev)
            if dec(a.get("filled", "0")) > ZERO:
                actual_fill_times.setdefault(ticker, []).append(ts)
            if a.get("status") == UNRESOLVED:       # it may have filled: no miss, no avoided loss, no drag until it is reconciled
                for k in (ticker, _day(ts)):
                    unresolved[k] = unresolved.get(k, 0) + 1
            elif dec(a.get("filled", "0")) == ZERO and pp is not None and pp != ZERO:
                if pp > ZERO:
                    missed_wins += pp
                    n_missed_wins += 1
                else:
                    avoided_losses += -pp
                    n_avoided_losses += 1
        rows.append(row)
        if row["execution_drag"] is not None:
            drag_known += row["execution_drag"]
        for name, v in (("frozen", fp), ("pilot", pp), ("actual", ap)):
            if v is not None:
                tot[name] += v
                for bucket, k in ((by_market, ticker), (by_day, _day(ts))):
                    bucket.setdefault(k, dict(frozen=ZERO, pilot=ZERO, actual=ZERO))[name] += v
    have_actual = actual is not None
    n_unresolved = sum(1 for k, o in (actual or {}).items() if k[2] and o.get("status") == UNRESOLVED)
    for bucket in (by_market, by_day):
        for k, v in bucket.items():
            v["frozen_minus_pilot"] = v["frozen"] - v["pilot"]
            v["actual_orders_with_an_unknown_outcome"] = unresolved.get(k, 0) if have_actual else None
            # with an order there whose outcome is not known, neither what was made there nor the gap is a number yet
            v["shadow_vs_live_gap"] = (v["pilot"] - v["actual"]) if have_actual and not unresolved.get(k) else None
            if unresolved.get(k):
                v["actual_on_the_orders_with_a_known_outcome"], v["actual"] = v["actual"], None

    def per(kind, src):
        filled = sum((dec(o.get("filled", "0")) for k, o in src.items() if k[2]), ZERO)
        n = sum(1 for k in src if k[2])
        unknown = sum(1 for k, o in src.items() if k[2] and o.get("status") in NO_FIGURE)
        known = n - unknown                         # an order with an unknown outcome is in no sum and in no average
        if kind == "actual" and n_unresolved:       # real money, and an order that may have filled: no total, only what is known
            return dict(net_pnl=None, net_pnl_of_the_orders_with_a_known_outcome=tot[kind], contracts=None, contracts_known=filled, opportunities=n,
                        opportunities_with_an_unknown_outcome=unknown, pnl_per_contract=None, pnl_per_opportunity=None)
        return dict(net_pnl=tot[kind], contracts=filled, opportunities=n, opportunities_with_an_unknown_outcome=unknown,
                    pnl_per_contract=(tot[kind] / filled) if filled else None,
                    pnl_per_opportunity=(tot[kind] / known) if known else None)

    return dict(disclaimer=DISCLAIMER, actual_label=actual_label if have_actual else "none",
                frozen=per("frozen", frozen), pilot=per("pilot", pilot),
                actual=per("actual", actual) if have_actual else None,
                frozen_minus_pilot_total=tot["frozen"] - tot["pilot"],          # all causes; never called the cap effect
                cap_effect=cap_effect(by_cause(rows)),                          # only the decisions the caps blocked
                # not stated while an order of the actual ledger is unresolved: the part that is known is given beside it
                execution_drag_total=(tot["pilot"] - tot["actual"]) if have_actual and not n_unresolved else None,
                execution_drag_on_the_orders_with_a_known_outcome=drag_known if have_actual else None,
                actual_orders_with_an_unknown_outcome=n_unresolved if have_actual else None,
                missed_wins=dict(n=n_missed_wins, dollars=missed_wins),
                avoided_losses=dict(n=n_avoided_losses, dollars=avoided_losses),
                by_market=by_market, by_day=by_day, rows=rows)


def by_cause(rows: list[dict], safeguard_kinds: dict | None = None, *, has_frozen: bool = True) -> dict:
    """The frozen ledger beside the capped pilot, decision by decision, by WHY the two differ. Every row of `compare`
    falls under exactly one cause, and the causes' dollars add up to the frozen total, the pilot total and so to the
    difference between them from all causes (`compare`'s `frozen_minus_pilot_total`):

      safeguard: <kind>              blocked by an additional execution safeguard (a preliminary engineering setting);
                                     `safeguard_kinds` maps (ticker, decision ms, side) to the kind that was recorded
      blocked: <reason>              blocked by the pilot's own rules or by the engine: the caps, a stop, the margin check
      sent by the pilot              the pilot sent the order; what differs, if anything, is the fill or the price
      not in the pilot's ledger      the pilot has no row for the decision

    `frozen_pnl` is what the frozen one-second simulation gives the decisions of a cause: for a blocked decision, what
    the block kept the pilot from, win or loss. None where there is no frozen ledger. Operational fact only."""
    out: dict = {}
    for r in rows:
        if r["pilot_status"] == "blocked":
            reason = r.get("pilot_reason") or "reason not recorded"
            cause = (f"safeguard: {(safeguard_kinds or {}).get((r['ticker'], r['decision_ts'], r['side']), 'kind not recorded')}" if reason == "safeguard"
                     else f"blocked: {reason}")
        else:
            cause = "not in the pilot's ledger" if r["pilot_status"] is None else "sent by the pilot"
        c = out.setdefault(cause, {"decisions": 0, "in_the_frozen_ledger": 0, "filled_in_the_frozen_ledger": 0,
                                   "unknown_in_the_frozen_ledger": 0, "frozen_pnl": ZERO, "pilot_pnl": ZERO})
        c["decisions"] += 1
        c["in_the_frozen_ledger"] += r["frozen_status"] is not None
        c["filled_in_the_frozen_ledger"] += r["frozen_status"] in ("filled", "partial")
        c["unknown_in_the_frozen_ledger"] += r["frozen_status"] in UNKNOWN_OUTCOME      # no figure: in neither sum
        for name in ("frozen_pnl", "pilot_pnl"):
            if r[name] is not None:
                c[name] += r[name]
    for c in out.values():
        c["frozen_minus_pilot"] = c["frozen_pnl"] - c["pilot_pnl"]
        if not has_frozen:
            c["frozen_pnl"] = c["frozen_minus_pilot"] = None
    return dict(sorted(out.items()))


def cap_effect(causes: dict | None) -> dict | None:
    """The cap effect, and only it: on the decisions the pilot's caps blocked (`CAP_CAUSES`: the same decision, the
    same second, the same side and limit in both ledgers), what the frozen one-second simulation gives the orders the
    pilot did not send. Every other assumption is the frozen ledger's own on both sides of the subtraction, since the
    pilot's figure for a blocked decision is zero. Decisions among them whose frozen outcome is unknown are counted and
    carry no dollars; with any of those the figure covers only the rest and says so. None without a frozen ledger."""
    if causes is None:
        return None
    rows = [c for cause, c in causes.items() if cause in CAP_CAUSES]
    if any(c.get("frozen_pnl") is None for c in rows):
        return None
    unknown = sum(c.get("unknown_in_the_frozen_ledger", 0) for c in rows)
    return {"unit": "dollars, at the frozen ledger's fills and fees", "decisions_blocked_by_the_caps": sum(c["decisions"] for c in rows),
            "of_those_with_an_unknown_frozen_outcome": unknown, "dollars": sum((dec(c["frozen_pnl"]) for c in rows), ZERO),
            "covers": "every decision the caps blocked" if not unknown else "only the blocked decisions whose frozen outcome is known"}


def add_causes(total: dict, causes: dict | None) -> dict:
    """Sum `by_cause` tables (their numbers as Decimals or as text) into `total`. A missing frozen figure stays out of the sum."""
    for cause, row in (causes or {}).items():
        t = total.setdefault(cause, {"decisions": 0, "in_the_frozen_ledger": 0, "filled_in_the_frozen_ledger": 0, "unknown_in_the_frozen_ledger": 0,
                                     "frozen_pnl": ZERO, "pilot_pnl": ZERO, "frozen_minus_pilot": ZERO})
        for k in ("decisions", "in_the_frozen_ledger", "filled_in_the_frozen_ledger", "unknown_in_the_frozen_ledger"):
            t[k] += row.get(k, 0)
        for k in ("frozen_pnl", "pilot_pnl", "frozen_minus_pilot"):
            if row.get(k) is not None:
                t[k] += dec(row[k])
    return total


def render(m: dict) -> str:
    s = lambda v: "-" if v is None else (format(v, "f") if isinstance(v, Decimal) else str(v))  # noqa: E731
    out = ["MEASUREMENT (three ledgers on identical timestamps)"]
    for k in ("frozen", "pilot", "actual"):
        v = m[k]
        if v:
            label = {"frozen": "frozen uncapped 1s sim", "pilot": "simulated capped pilot", "actual": m["actual_label"]}[k]
            if "net_pnl_of_the_orders_with_a_known_outcome" in v:
                out.append(f"  {label}: pnl=NOT STATED ({v['opportunities_with_an_unknown_outcome']} order(s) without a known outcome) "
                           f"opps={v['opportunities']}; on the others: pnl={s(v['net_pnl_of_the_orders_with_a_known_outcome'])} "
                           f"contracts={s(v['contracts_known'])}")
                continue
            out.append(f"  {label}: pnl={s(v['net_pnl'])} contracts={s(v['contracts'])} opps={v['opportunities']} "
                       f"per_contract={s(v['pnl_per_contract'])} per_opp={s(v['pnl_per_opportunity'])}")
    out.append(f"  frozen - pilot, all causes: {s(m['frozen_minus_pilot_total'])}")
    cap = m.get("cap_effect")
    if cap is not None:
        out.append(f"  cap effect (the {cap['decisions_blocked_by_the_caps']} decision(s) the caps blocked, at the frozen ledger's fills and fees): "
                   f"{s(cap['dollars'])}" + (f"; {cap['of_those_with_an_unknown_frozen_outcome']} of them have an unknown frozen outcome and no figure"
                                             if cap["of_those_with_an_unknown_frozen_outcome"] else ""))
    unknown = (m.get("frozen") or {}).get("opportunities_with_an_unknown_outcome")
    if unknown:
        out.append(f"  frozen orders with an UNKNOWN outcome (the frozen code could not read the book): {unknown}; they are in no sum above")
    unresolved = m.get("actual_orders_with_an_unknown_outcome")
    out.append(f"  execution drag (pilot - actual): {'NOT STATED' if unresolved else s(m['execution_drag_total'])}")
    if unresolved:
        out.append(f"  orders SENT whose outcome is not known yet: {m['actual_orders_with_an_unknown_outcome']}; they may have filled, they are in "
                   f"no sum, and the execution drag is not stated until they are reconciled (on the others: "
                   f"{s(m.get('execution_drag_on_the_orders_with_a_known_outcome'))})")
    out.append(f"  missed wins: {m['missed_wins']['n']} (${s(m['missed_wins']['dollars'])})  "
               f"avoided losses: {m['avoided_losses']['n']} (${s(m['avoided_losses']['dollars'])})")
    for cause, c in (m.get("frozen_minus_pilot_by_cause") or {}).items():
        out.append(f"  frozen - pilot, {cause}: {c['decisions']} decision(s), {c['filled_in_the_frozen_ledger']} filled in the frozen ledger, "
                   f"{c.get('unknown_in_the_frozen_ledger', 0)} unknown there, "
                   f"frozen={s(c['frozen_pnl'])} pilot={s(c['pilot_pnl'])} difference={s(c['frozen_minus_pilot'])}")
    for name in ("by_market", "by_day"):
        for k, v in m[name].items():
            none = "NOT STATED" if v.get("actual_orders_with_an_unknown_outcome") else None
            out.append(f"  {name[3:]} {k}: frozen={s(v['frozen'])} pilot={s(v['pilot'])} actual={none or s(v['actual'])} "
                       f"frozen_minus_pilot_all_causes={s(v['frozen_minus_pilot'])} shadow_vs_live_gap={none or s(v['shadow_vs_live_gap'])}")
    out.append("  NOTE: " + m["disclaimer"])
    return "\n".join(out)
