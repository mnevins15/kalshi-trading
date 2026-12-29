"""When an order's outcome is final. One rule for the process that sends it, `pilot recover` and `prodcheck recover`.

Every order here is immediate-or-cancel: the exchange ends it as it takes it. The hard part is to KNOW how it ended.
The exchange's lists of orders, fills and positions are served apart from the order itself and can be behind it, and
Kalshi documents neither by how much nor any sign that they have caught up (docs/KALSHI_API_NOTES.md, "What makes an
order's outcome final"). A record that reads "canceled, nothing filled" may be such a read. So may an empty page, a 404
or a position of zero, now or an hour from now. None of them proves a zero fill here, alone or together.

What does prove an outcome (`open_because` gives "" for these, and the reason to wait for everything else):
  whole        fills with ids of their own make up the whole order: nothing more of it can fill
  its answer   the exchange's own direct answer to the order (HTTP 201 with its `fill_count` and nothing remaining,
               `engine.acknowledged_fill`, stored before anything else is done with it) and its lists give the same
               count. Where that answer was lost, or gave no count that can be used, Kalshi's own written statement
               about the order, which the owner records (`resolution.py`), stands in its place
  settlement   the market settled, and its settlement counts and pays exactly what the listed fills make: a fill still
               missing would change those figures (`settlement_proves`). It is listed only where something was held, so
               it closes a partial fill, or a zero beside other fills, and never an account that shows nothing at all
And, for an order the lists do not show, the exchange's direct refusal of it (`REFUSALS`), or this engine's own proof
that it was never sent (no SENT mark, stored before the one write; or the transport's last check).

What an order cost is final only with its fees: a fill that shows none keeps the order open unless the others' fees cover
all that the fee rule makes of the order (`fee_missing`). No record that shows no fee either stands in for the one that is
missing, the market's settlement included: they can all be behind.

Everything else stays as it is: unresolved, its whole reservation held, its P&L not stated (docs/RUNBOOK.md, "An order
whose outcome is not proven")."""
from __future__ import annotations

from . import ledger as L
from .fees import PRECISION
from .money import ZERO

# The balance unit a direct member's fees are rounded to (Kalshi, "Fee Rounding"), the smaller of the two there are.
FEE_UNIT = PRECISION["direct"]

FILLS, FEES = "fills", "fees"            # what a market's settlement can prove (`settlement_proves`)

# The documented codes of a 409 that says the exchange did not take the order. Any other 409 (an order with this client
# id exists already, for one) says nothing of the kind.
REFUSALS = frozenset({"market_inactive", "trading_is_paused", "exchange_is_paused"})

NO_FEE = "a fill of it shows no fee, and nothing shows that it owes none: the fee may not be on record yet"


class Contradiction(Exception):
    """The exchange's own answer to the order and its lists, or the ledger, give two results."""


def held(pairs) -> tuple:
    """The contracts of each side from (side, count) pairs, in the two ways a settlement may count them: every contract
    bought, or what is left once opposing ones have netted. The documentation does not say which."""
    yes, no = (sum((n for side, n in pairs if side == want), ZERO) for want in ("yes", "no"))
    pair = min(yes, no)
    return (yes, no), (yes - pair, no - pair)


def payout(pairs, result: str):
    """What a market settled `result` pays for these fills: opposing contracts were paid when they netted."""
    yes, no = held(pairs)[1]
    return yes if result == "yes" else no


def settlement_proves(settlement: dict | None, pairs, fees, unanswered) -> frozenset:
    """What the market's settlement (`result`, `payout`, the contracts it counts as `yes` and `no`, `fee`) proves about what
    the lists show. Empty: nothing. FILLS: they lack no fill. FEES: its fee is no more than theirs, which is not to say
    that none is missing in both. `pairs`, `fees`: every fill listed in the market, side and count, and their fees in all.
    `unanswered`: the sides of the orders whose own answer is not on record; on both sides at once two missing fills could
    cancel out, and nothing is proven. Its fee may be above theirs by what rounding explains (`fees_apart`), not by more:
    then a fill or a fee is missing. It is documented as that of the settled position: once contracts of both sides were
    bought, what those that netted paid may not be in it, and it says nothing about a fee."""
    if settlement is None or not pairs or len(set(unanswered)) > 1:
        return frozenset()
    over = settlement["fee"] - fees
    if not ((settlement["yes"], settlement["no"]) in held(pairs) and settlement["result"] in ("yes", "no")
            and settlement["payout"] == payout(pairs, settlement["result"]) and over < FEE_UNIT * len(pairs)):
        return frozenset()
    return frozenset({FILLS} if over > ZERO or len({side for side, _ in pairs}) > 1 else {FILLS, FEES})


def fee_missing(fills, rate, settled: frozenset = frozenset()) -> bool:
    """Whether a fee of these fills of one order (each with its count, price and fee) may still be missing. `rate`:
    `Ledger.fee_rate`; where it is not known, every fill must show its fee. Kalshi rounds each fill's fee up to the
    account's balance unit and gives back, within the order, the whole units that this has added up to. So a fill may
    rightly show no fee, but only where the others' fees cover it: all of them then make at least what the rule makes of
    all the fills. No settlement stands in for that (`settled`: `settlement_proves`). It does settle the other half: at a
    direct member's unit only a very small fill (less than a unit for each fill of the order) can be left without a fee, so
    a larger one waits for a settlement that shows no larger fee than the fills do. Whole cents given back can leave one."""
    if all(f.fee for f in fills):
        return False
    if rate is None:
        return True
    due = [rate * f.count * f.price * (1 - f.price) for f in fills]
    return (sum((f.fee for f in fills), ZERO) < sum(due, ZERO)
            or FEES not in settled and any(not f.fee and d >= FEE_UNIT * len(due) for f, d in zip(fills, due)))


def open_because(count, fills, *, told, fee_rate, said: str = L.ANSWER, settled: frozenset = frozenset()) -> str:
    """"" when what `fills` (each with its count, price and fee) make of an order of `count` is its final outcome; else why
    it is not yet. The caller has checked that the exchange calls the order ended and that they add up to its own filled
    count. `told`: the filled count the exchange gave apart from its lists, in `said` (`Ledger.answered`); None when it gave
    none. `fee_rate`: `fee_missing`. `settled`: `settlement_proves`. Raises `Contradiction`."""
    filled = sum((f.count for f in fills), ZERO)
    if told is not None and filled > told:
        raise Contradiction(f"{said} reported {told} filled, and the exchange's records show {filled}")
    if told is not None and filled < told:
        return f"{said} reported {told} filled, and the exchange's records show {filled}: they are behind it"
    if filled < count and told is None and FILLS not in settled:
        return (f"the exchange's records show {filled} of {count} filled, and its own answer to the order is not on record, or gave no count that "
                "can be used. Records read later can be behind, however long ago it was sent: this proves nothing yet")
    return NO_FEE if fee_missing(fills, fee_rate, settled) else ""


def fees_apart(total, fees) -> str:
    """"" when the fee total of an order's own record (`total`; None: it gives none) and its fills' fees (`fees`) are one
    and the same fee; else what each shows. Kalshi rounds each fill's fee to the account's balance unit and does not say
    which of its records show the fee before that and which after. So the two may differ, either way, by less than a unit
    for each fill. A larger difference stays one whatever the market's settlement shows (`settlement_proves` is about what
    the fills show, not about this). It does not see a fee that both lack: `fee_missing` does. The budget is charged with
    the larger of the two."""
    paid = sum(fees, ZERO)
    if total is None or total == paid or abs(total - paid) < FEE_UNIT * len(fees):
        return ""
    return f"reports fees of {total}, its fills {paid}"


def unlisted(status: str, *, never_sent: bool, order_id, told, said: str, refused, settled: frozenset) -> tuple[str, str]:
    """For an order that the exchange's lists, live and archived, read to their end, do not show: the final status proven
    all the same, and by what; or "" and why nothing is proven. `status`: the ledger's now. `never_sent`: no SENT mark,
    and nothing left that could still store one. `order_id`: the exchange's id, where it ever gave or showed one.
    `told`, `said`: `Ledger.answered`. `refused`: `Ledger.refusal`. `settled`: `settlement_proves`. Raises
    `Contradiction`: the ledger closed it on less than the exchange said."""
    if status in (L.UNSENT, L.REJECTED, L.RESOLVED_ABSENT) and (told or (order_id and told is None)):
        raise Contradiction(f"the ledger closed it as {status} although " + (f"{said} reported {told} filled" if told else
                                                                             "it holds the exchange's id for it: the exchange has shown this order"))
    if status in (L.UNSENT, L.REJECTED):
        return status, ""
    if status in (L.FILLED, L.PARTIAL, L.ZERO_FILL):
        return "", "the exchange's lists do not show it now"
    if never_sent:
        return L.UNSENT, "never marked SENT, a mark stored before the one write, and the exchange lists no such order: it was never sent"
    if refused and told is None and not order_id:
        return L.REJECTED, f"the exchange's own answer refused it ({refused}), and its lists show no such order"
    if told == ZERO and said == L.STATEMENT:
        return L.RESOLVED_ABSENT, "Kalshi's written statement says that nothing of it filled, and the exchange's lists do not show it"
    if FILLS in settled and not told and not order_id:
        return L.RESOLVED_ABSENT, ("the exchange's lists do not show it, and the market's settlement counts and pays exactly what the listed fills "
                                   "make: nothing of it can have filled")
    if status == L.RESOLVED_ABSENT:
        return "", "it was closed because the exchange's lists did not show it, which does not prove that nothing of it filled"
    return "", ("the exchange's lists, live and archived, do not show it. That does not prove it was never delivered or never filled: it stays "
                "unresolved, with its whole reservation held") + (f". {said[:1].upper() + said[1:]} reported {told} filled" if told is not None else "")
