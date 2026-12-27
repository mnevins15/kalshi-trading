"""Invented qualification evidence for the tests of the gates, made by the REAL builder (`qualify.Coverage`,
`qualify.frozen_book`, `qualify.frozen_orders`, `qualify.evidence`) from invented seconds: a test says which seconds
of a made-up market lacked what, and the evidence in the report is what a run would have written for them. No test
writes a count or a verdict by hand."""
from __future__ import annotations

from kalshi_trading import qualify
from kalshi_trading.modes import pilot_run

LIFE = 900


class Judged:
    """The hub's verdict on the options input for one second (`RawHub.options_judged`)."""

    def __init__(self, ok: bool = True, reason: str = ""):
        self.ok, self.reason = ok, reason


def minutes_needed(second_s: int) -> int:
    """The minutes the frozen clock reads at `second_s` (chain._history_held): 63 whole UTC days, the minute before
    them, and the day's own minutes up to the one that closed last."""
    return qualify.HISTORY_DAYS * 1440 + 1 + (second_s // 60 * 60 % 86_400) // 60


def row(second_s: int, *, value=0.5, missing_minutes: int = 0, first_missing_s: int | None = None, realized: bool = False) -> dict:
    need = minutes_needed(second_s)
    return {"S3": value, "S3_took_the_realized_value": realized, "history_minutes_needed": need, "history_minutes_held": need - missing_minutes,
            "history_first_minute_missing_s": first_missing_s if missing_minutes else None}


def coverage(market: dict, *, not_decided=(), no_row=(), no_value=(), value_of: dict | None = None, late: dict | None = None, history_short: dict | None = None,
             options_off: dict | None = None, options_never_judged: bool = False, realized=()) -> qualify.Coverage:
    """A market's seconds as a run would have decided them: every second of its life in order, each with a row, a
    value of 0.5 in hand 12 ms after its second, a whole history and a current options input, except where told:
    `not_decided` seconds the run never reached, `no_row`, `no_value` (S3 None), `value_of` {second: value}, `late`
    {second: ms}, `history_short` {second: minutes missing}, `options_off` {second: why}, `realized` seconds."""
    open_s = market["open_ts"] // 1000
    cov = qualify.Coverage(market)
    for sec in range((market["close_ts"] - market["open_ts"]) // 1000):
        if sec in not_decided:
            continue
        r = None
        if sec not in no_row:
            value = None if sec in no_value else (value_of or {}).get(sec, 0.5)
            short = (history_short or {}).get(sec, 0)             # minutes missing, or (minutes missing, the first missing minute)
            short, first = short if isinstance(short, tuple) else (short, open_s - 86_400)
            r = row(open_s + sec, value=value, missing_minutes=short, first_missing_s=first, realized=sec in realized)
        options = None if options_never_judged else Judged(sec not in (options_off or {}), (options_off or {}).get(sec, ""))
        cov.on_second(open_s + sec, r, (late or {}).get(sec, 12), options)
    return cov


def frozen_out(market: dict, *, orders: dict | None = None, unreadable: dict | None = None, book: bool = True, tape: dict | None = None,
               text=...):
    """What `pilot_run.frozen_simulation` returns for a market: the ledger of `orders` ({second: (side, what the frozen
    code met: "filled", "partial", "missed", "unavailable" or "closed")}) with the frozen reader's own book states
    beside it, readable at every scheduled second but those in `unreadable` ({second: "unavailable" or "closed"}), and
    the engine's check that the text handed over arrived unchanged (`text`: the default says it did; pass a dict, or
    None for a strategy process that gave none)."""
    out = pilot_run.FrozenLedger()
    for sec, (side, met) in sorted((orders or {}).items()):
        readable = met in ("filled", "partial", "missed")
        out[(market["ticker"], market["open_ts"] + sec * 1000, side)] = dict(
            status=met, side=side, count="1", limit="0.5500", decision_ts=market["open_ts"] + sec * 1000,
            filled={"filled": "1", "partial": "0.50"}.get(met, "0"), fee="0.0174" if met in ("filled", "partial") else "0",
            avg_price="0.5200" if met in ("filled", "partial") else None, arrival_ms=market["open_ts"] + (sec + 1) * 1000,
            frozen_status="ok" if readable else met, flagged=False)
    if book:
        expected = qualify.schedule(market)["expected"]
        bad = {s: v for s, v in (unreadable or {}).items() if 0 <= s < expected}
        first = min(bad) if bad else None
        runs = []
        for sec in range(expected):
            state = bad.get(sec, "ok")
            if runs and runs[-1][2] == state:
                runs[-1][1] = sec
            else:
                runs.append([sec, sec, state])
        out.book = {"seconds": expected, "first_second": 0, "last_second": expected - 1, "ok": expected - len(bad),
                    "unavailable": sum(1 for v in bad.values() if v == "unavailable"), "closed": sum(1 for v in bad.values() if v == "closed"),
                    "first_not_ok": None if first is None else {"second": first, "state": bad[first]}, "arrival": "one second", "runs": runs}
        out.text = {"messages": 2000, "same_as_received": True} if text is ... else text
        out.tape = {"events": 2000, "changes": 1800, "changes_applied": 1800, "snapshots": 1, "reconnections": 0, "sequence_gaps": 0,
                    "changes_without_a_stamp": 0, "stamps_running_backwards": 0, "markets": 1, "markets_written": 1, "slow_path": 0, **(tape or {})}
    return out


def evidence(market: dict, phase: str = "paper", *, orders: dict | None = None, unreadable: dict | None = None, book: bool = True, tape: dict | None = None,
             frozen=..., text=..., **seconds) -> dict:
    """The `qualification` block of a market report, as `series.SeriesRun._report` builds it. `frozen` stands in for
    the frozen simulation's answer where it is not a ledger (None: never run; an exception: it failed)."""
    cov = coverage(market, **seconds)
    out = frozen_out(market, orders=orders, unreadable=unreadable, book=book, tape=tape, text=text) if frozen is ... else frozen
    if phase != "paper":
        return qualify.evidence(phase, cov, qualify.frozen_book(out, cov.expected))
    ledger = out if isinstance(out, dict) else None
    given = len(orders or {})
    return qualify.evidence(phase, cov, qualify.frozen_book(out, cov.expected), orders=qualify.frozen_orders(ledger, given),
                            decisions={"unit": "seconds decided by the paper run", "decided": LIFE, "on_scheduled_seconds": cov.expected,
                                       "abstained": cov.expected - given, "with_a_side": given, "orders_given_to_the_frozen_code": given,
                                       "not_given_because_research_would_have_had_no_row": 0})


def qualified(m: dict, **kw) -> dict:
    """`m`, a made-up market report, with the evidence of a market in which nothing was lacking (or what `kw` says),
    for its own phase."""
    m["qualification"] = evidence(m, m["phase"], **kw)
    return m
