"""The exchange's own records of Stage B's one order, kept whole in Stage B's record, and what its archive says later.

Why. Stage B's proof is checked again weeks after the order, and the exchange serves its records for a limited time.
Orders and fills move to an archive with the same fields. A market's settlement does not: "there is currently no
historical endpoint with the same settlement-record fields", and for how long it stays listed is not stated
(docs/KALSHI_API_NOTES.md, "How long the records of a settled market stay readable"). What was not kept while it was
listed cannot be read again.

What is kept. While a command that checks the proof reads (`Seen`), each row it is given of this market is stored as the
exchange sent it, before anything judged it, whatever it holds: one journal line (KIND) for a row that is not what the
last reading of the same record was, with its path, its query, which tier it came from, when it was read, for which
command, and its SHA-256. (A JSON number with a decimal point is stored as text; Kalshi's fixed-point fields are text
already.) Lines are only ever added. Nothing is filled in: what nobody read says "not kept", and what an earlier version
stored in its own tables (the fills' and the settlement's rows) is shown as that, without the time it was read, which that
version did not note. Only the attempt's own records count as kept (`held`): another order of the market, a settlement that
does not say what it paid, and a row nobody can read are stored too, and are named as what they are.

What the archive is held against (`archive`), once the settlement is listed no more: the settlement this record kept and,
where it was kept too, the position's own record from after the settlement. It shows, figure by figure, whether the
archive agrees. ARCHIVE_ACCEPTED is False, and while it is, agreement proves nothing: what the archive's fields say after
a real settlement has never been seen, so the proof reads `incomplete` and the pilot is refused. Only the owner's separate
decision, on evidence from the exchange itself, changes that line. One thing is a contradiction all the same: a result of
the market that differs from the settlement kept, because what that field means is documented.

Nothing here reads the exchange by itself, writes to it, or changes an order, a budget, a halt or an approval."""
from __future__ import annotations

import hashlib
import json
from contextlib import contextmanager
from datetime import datetime, timezone
from decimal import Decimal

from . import finality
from . import ledger as L
from .exchange import ExchangeError, RateLimited
from .money import ZERO, dec

KIND = "stage_b_evidence"
# Whether the archive may stand in for a settlement record that is listed no more. Off, in the code and by no setting: see above.
ARCHIVE_ACCEPTED = False

ORDER, FILL, POSITION, SETTLEMENT, SETTLED_POSITION, MARKET = "order", "fill", "position", "settlement", "settled position", "market"
# path -> (what a row of it is, its tier)
SOURCES = {"/portfolio/orders": (ORDER, "live"), "/portfolio/orders/<id>": (ORDER, "live"), "/historical/orders": (ORDER, "archive"),
           "/portfolio/fills": (FILL, "live"), "/historical/fills": (FILL, "archive"),
           "/portfolio/positions": (POSITION, "live"), "/historical/positions": (SETTLED_POSITION, "archive"),
           "/portfolio/settlements": (SETTLEMENT, "live"), "/markets/<ticker>": (MARKET, "live"), "/historical/markets/<ticker>": (MARKET, "archive")}
# What is asked for once the market has settled: each can only be read for a while.
AFTER_SETTLEMENT = (SETTLEMENT, SETTLED_POSITION, MARKET)
# What the proof needs of a settlement (all documented as always there; `revenue_dollars` as "always returned").
SETTLEMENT_STATES = ("market_result", "revenue_dollars", "yes_count_fp", "no_count_fp", "fee_cost", "yes_total_cost_dollars", "no_total_cost_dollars")


def _sha(row) -> str:
    return hashlib.sha256(json.dumps(row, sort_keys=True, separators=(",", ":"), default=str).encode()).hexdigest()


def when(ms) -> str:
    return datetime.fromtimestamp(ms / 1000, timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")


class Seen:
    """The rows a command's reads were given, in order, held in memory until `store`. `now`: the record's clock."""

    def __init__(self, now):
        self.rows: list[tuple] = []
        self._now = now

    def __call__(self, path: str, query: dict, row) -> None:
        self.rows.append((path, query, row, self._now()))

    @contextmanager
    def reading(self, api):
        """What `api` reads inside this block is noted. A client without the hook (a stand-in of a test) notes nothing."""
        hook = getattr(api, "keep_rows", None)
        if hook is not None:
            hook(self)
        try:
            yield self
        finally:
            if hook is not None:
                hook(None)

    def _of(self, what: str, ticker: str) -> list[dict]:
        return [row for path, _, row, _ in self.rows if SOURCES.get(path, ("",))[0] == what and isinstance(row, dict) and row.get("ticker") == ticker]

    def settled(self, ticker: str) -> bool:
        """Whether the settlement list showed this market, readable to this engine or not."""
        return bool(self._of(SETTLEMENT, ticker))

    def result(self, ticker: str) -> str | None:
        """The result that the market's own record showed in these reads, or None."""
        return next((row["result"] for row in reversed(self._of(MARKET, ticker)) if row.get("result")), None)

    def new(self, ledger: L.Ledger, *, ticker: str, by: str) -> list[dict]:
        """The rows of this market that are not what the record holds as the last reading of the same record, oldest first: a
        record that reads as it did before something else is its last reading again. A row whose market cannot be read is among
        them: it could be this one's. Another market's row, and a market's record before it has a result, are not."""
        last, new = {_which(e["what"], e["tier"], e["record"]): e["sha256"] for e in entries(ledger)}, []
        for path, query, row, at in self.rows:
            if path not in SOURCES or (isinstance(row, dict) and isinstance(row.get("ticker"), str) and row["ticker"] != ticker):
                continue
            what, tier = SOURCES[path]
            if what == POSITION and query.get("settlement_status"):
                what = SETTLED_POSITION
            if what == MARKET and not (isinstance(row, dict) and row.get("result")):
                continue
            which, sha = _which(what, tier, row), _sha(row)
            if last.get(which) != sha:
                last[which] = sha
                asked = {k: v for k, v in query.items() if v is not None and k not in ("limit", "cursor")}
                new.append(dict(v=1, what=what, tier=tier, path="GET " + path, query=asked, read_ms=at, by=by, sha256=sha, record=row))
        return new

    def store(self, ledger: L.Ledger, *, ticker: str, by: str) -> int:
        """`new`, added to the record in one transaction of its own: how many rows that were."""
        if new := self.new(ledger, ticker=ticker, by=by):
            with ledger.tx():
                keep(ledger, new)
        return len(new)


def keep(ledger: L.Ledger, new: list[dict]) -> None:
    """Inside the caller's transaction."""
    for e in new:
        ledger.journal(KIND, e)


def _which(what: str, tier: str, row) -> tuple:
    """Which of the exchange's records a row is a reading of: an order and a fill by its id, the others by their market."""
    name = row.get({ORDER: "order_id", FILL: "fill_id"}.get(what, "ticker")) if isinstance(row, dict) else None
    return what, tier, name if isinstance(name, str) else None


def entries(ledger: L.Ledger, what: str | None = None) -> list[dict]:
    """The stored rows, oldest first."""
    rows = [json.loads(r["body"]) for r in ledger.db.execute("SELECT body FROM journal WHERE kind=? ORDER BY id", (KIND,))]
    return [e for e in rows if what is None or e["what"] == what]


def settlement_row(ledger: L.Ledger, ticker: str) -> dict | None:
    """The market's settlement as the exchange listed it, whichever version of this engine kept it: of several readings the one
    that states the most of what a settlement must, and of equals the last. None: never kept."""
    kept = next((s for s in ledger.settlements() if s["ticker"] == ticker), None)
    raw = json.loads(kept["raw"] or "null") or {} if kept is not None else {}
    rows = [raw.get("raw") or raw] + [e["record"] for e in entries(ledger, SETTLEMENT)]        # an early version kept the client's answer around it
    rows = [r for r in rows if isinstance(r, dict) and r.get("ticker") == ticker]
    return max(reversed(rows), key=lambda r: sum(r.get(k) is not None for k in SETTLEMENT_STATES), default=None)


def _mine(e: dict, row, fills: set) -> bool:
    """Whether a stored row is a record of the attempt `row`: its own order, one of its own fills, its market's other records."""
    r = e["record"]
    if not isinstance(r, dict) or r.get("ticker") != row["ticker"]:
        return False
    return r.get("order_id") == row["order_id"] if e["what"] == ORDER else str(r.get("fill_id")) in fills if e["what"] == FILL else True


def unreadable(ledger: L.Ledger) -> int:
    """How many stored rows do not say which market they are of: kept as they came, and counted as no record of it."""
    return sum(not isinstance(e["record"], dict) or not isinstance(e["record"].get("ticker"), str) for e in entries(ledger))


def held(ledger: L.Ledger, row) -> list[dict]:
    """What the record holds of the attempt `row`, item by item, for the owner: kept or not, when it was read, from which
    tier, and the start of its fingerprint. No id and no figure is in it. A settlement is kept once one reading of it says its
    result and what it paid; what else the proof needs of it and that reading does not state is named (`lacks`)."""
    out, by = [], {}
    fills = ledger.fills("intent_id=?", (row["intent_id"],))
    for e in entries(ledger):
        if _mine(e, row, {f["fill_id"] for f in fills}):
            by.setdefault(e["what"], []).append(e)
    earlier = "stored by a version that did not note when it read it"
    for what in (ORDER, FILL, POSITION, *AFTER_SETTLEMENT):
        got = by.get(what, [])
        d = dict(item=what, kept=bool(got))
        if what == FILL:
            whole = {str(e["record"].get("fill_id")) for e in got}
            d.update(kept=bool(fills) and all(f["fill_id"] in whole or f["raw"] for f in fills), fills=len(fills))
        if got:
            first, last = got[0], got[-1]
            d.update(first_read=when(first["read_ms"]), last_change_read=when(last["read_ms"]), tier=last["tier"], sha256=last["sha256"][:12], versions=len(got))
        elif what == FILL and d["kept"]:
            d["note"] = earlier
        elif what == SETTLEMENT and settlement_row(ledger, row["ticker"]) is not None:
            d.update(kept=True, note=earlier, sha256=_sha(settlement_row(ledger, row["ticker"]))[:12])
        if what == SETTLEMENT and d["kept"]:
            fullest = settlement_row(ledger, row["ticker"])
            if lacks := [k for k in SETTLEMENT_STATES if fullest.get(k) is None]:
                d.update(lacks=lacks, kept=not {"market_result", "revenue_dollars"} & set(lacks))
        out.append(d)
    return out


def fingerprint(ledger: L.Ledger, row) -> str:
    """Twelve characters over everything `held` counts as kept, whichever tier it came from: the owner writes them down
    after a capture. A record restored from before that capture shows others."""
    parts = {(e["what"], e["sha256"]) for e in entries(ledger)}
    parts |= {(FILL, _sha(json.loads(f["raw"]))) for f in ledger.fills("intent_id=?", (row["intent_id"],)) if f["raw"]}
    kept = settlement_row(ledger, row["ticker"])
    if kept is not None:
        parts.add((SETTLEMENT, _sha(kept)))
    return hashlib.sha256(json.dumps(sorted(parts)).encode()).hexdigest()[:12]


def after_settlement(api, ledger: L.Ledger, ticker: str) -> list[str]:
    """While the settlement is listed: the two other records of it that can be read only for a while (a `Seen` around this
    stores them). Both are asked for at every check, because what the exchange shows first may not be its last word. One that
    was never read is named; it changes no verdict."""
    have, lacks = {e["what"] for e in entries(ledger) if isinstance(e["record"], dict) and e["record"].get("ticker") == ticker}, []
    if not hasattr(api, "position_rows"):
        return lacks
    for what, ask in ((SETTLED_POSITION, lambda: api.position_rows(ticker, settled=True)), (MARKET, lambda: (api.market_record(ticker) or {}).get("result"))):
        try:
            say = "" if ask() else "the exchange shows none yet"
        except (RateLimited, ExchangeError) as e:
            say = f"{type(e).__name__}: {e}"
        if say and what not in have:
            lacks.append(f"the {what} record: {say}")
    return lacks


# -------------------------------------------------------------------------------------------- what the archive says
AGREES, DIFFERS, MISSING = "agrees", "differs", "missing"


def _n(row, *names) -> Decimal | None:
    """The sum of these figures of a row, or None when one is missing or is no number."""
    try:
        return sum((dec(str(row[k])) for k in names), ZERO)
    except (KeyError, TypeError, ValueError, ArithmeticError):
        return None


def _figure(what: str, said, kept, where: str, near=ZERO) -> dict:
    state = MISSING if said is None or kept is None else AGREES if said == kept or abs(said - kept) < near else DIFFERS
    return dict(what=what, state=state, say=f"{'none' if said is None else said} in the {where}, {'none' if kept is None else kept} by the settlement kept")


def archive(api, ledger: L.Ledger, ticker: str, fills: int) -> dict:
    """The exchange's other records of a settled market beside the settlement this record kept. `lines`: each figure that was
    compared, how it came out and both values; `contradiction`: only what a documented meaning makes one; `agrees`: the
    position's record is in the archive and every line agrees; `cutoff`: the archive's own dates, shown and not relied on.
    GET only, the live settled position before the archive's (documented: records move that way). A read that fails is a
    missing figure. `fills`: how many the order has; its fees may differ by what rounding explains (`finality`)."""
    kept, lines, contradiction, read = settlement_row(ledger, ticker), [], [], {}
    for what, ask in (("the position's record while it is live", lambda: api.position_rows(ticker, settled=True)),
                      ("the position's record in the archive", lambda: api.position_rows(ticker, historical=True)),
                      ("the market's record", lambda: api.market_record(ticker)), ("the archive's dates", api.historical_cutoff)):
        try:
            read[what] = ask()
        except (RateLimited, ExchangeError) as e:
            read[what] = None
            lines.append(dict(what=what, state=MISSING, say=f"could not be read ({type(e).__name__}: {e})"))
    live, old, market, cutoff = read.values()
    where = "archive" if old else "live list" if live else ""
    rows = old or live or []
    if live is not None and old is not None:
        say = {"archive": f"the archive shows {len(rows)} of this market", "": "neither the live list nor the archive shows it now",
               "live list": "it is still in the live list, so its settlement should be listed too"}[where]
        lines.append(dict(what="where the position's record is", state=AGREES if where == "archive" and len(rows) == 1 else MISSING, say=say))
    if len(rows) == 1:
        pos, fee, back = rows[0], _n(kept, "fee_cost"), _n(kept, "revenue_dollars")
        cost = _n(kept, "yes_total_cost_dollars", "no_total_cost_dollars")
        lines.append(_figure("the fees paid", _n(pos, "fees_paid_dollars"), fee, where, finality.FEE_UNIT * fills))
        lines.append(_figure("the profit or loss before fees", _n(pos, "realized_pnl_dollars"), None if None in (back, cost) else back - cost, where))
        was = [e["record"] for e in entries(ledger, SETTLED_POSITION) if e["tier"] == "live" and isinstance(e["record"], dict)]
        if was and where == "archive":
            apart = sorted(k for k in set(was[-1]) | set(pos) if was[-1].get(k) != pos.get(k))
            lines.append(dict(what="the position's record beside the one kept while it was live", state=DIFFERS if apart else AGREES,
                              say="every field is the same" if not apart else "these fields differ: " + ", ".join(apart)))
    result, want = (market or {}).get("result") or None, (kept or {}).get("market_result") or None
    state = MISSING if None in (result, want) else AGREES if result == want else DIFFERS
    lines.append(dict(what="the market's result", state=state, say=f"{result or 'none'} now, {want or 'none'} in the settlement kept"))
    if state == DIFFERS:
        contradiction.append(f"{ticker} settled {want} in the settlement this record kept, and the exchange's record of the market now says {result}")
    return dict(lines=lines, contradiction=contradiction, cutoff=cutoff, result=result,
                agrees=kept is not None and where == "archive" and all(x["state"] == AGREES for x in lines))
