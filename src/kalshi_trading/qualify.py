"""Launch criteria: when one 15-minute market may count toward the eight observed and the eight paper markets.

Owner, 27 December 2026 (Prompt 26): "Apply the following conservative launch criteria to offline builds. Keep them
separate from the registered research method. They confer no permission to trade."

THEY ARE THIS ENGINE'S OWN. Nothing here is read by the frozen rule, changes a decision, an order or a ledger, or
says anything about the registered evaluation. A market that does not count is still observed, decided and recorded
exactly as before; it only does not count. Counting opens no gate by itself: the release, the model's approval, the
data rights, Stage B, the account checks and the owner's own preview and arm stay what they were.

ONE JUDGE. Every place that awards, shows or relies on a market's qualification asks `faults` here, on the evidence
the run itself wrote into the market's report (`qualification`, built by `evidence` from a `Coverage` kept second by
second): the paper phase's readiness (`pilot_live.observed_inputs`), the pilot's shadow gate
(`pilot_live.shadow_evidence`, which the evaluator publishes and the sender reads at preview and at arm), and the
rehearsals' own checks. No consumer reads a status sentence.

THE CRITERIA (each a fault when not met; nothing is inferred from text, and a report without this evidence, written
under other rules, malformed or inconsistent with itself never counts):

  schedule   The seconds the frozen rule schedules are fixed from the market's own open and close and the frozen
             configuration's last decision second (`LAST_SECOND`, 897: handoff STRATEGY.md, `policy.CONFIG.last_second`,
             checked against the strategy process's own word where there is one) BEFORE any output is looked at: a
             900-second market has 898, its seconds 0 to 897. The only seconds left out are those after the rule's last
             decision second (898 and 899). A missing input, a stopped or slow process, a stale value or a gap never
             shrinks it: such a second stays in the denominator and is simply not covered.
  model      Every scheduled second has a row of the strategy process, decided on time (the value in hand no more than
             `ON_TIME_MS` after its second, the pilot's own limit for a decision), with a value that is a finite
             number in [0, 1]. A second on which the rule abstains is covered like any other: what is asked for is
             the value, never a signal.
  history    The value of every scheduled second was computed on a whole spot history, as the strategy process itself
             held it at that second (`strategy_a/chain.py: _history_held`): every minute of the 63 whole UTC days
             before the day, the one minute before them, and the day's own minutes up to the one that closed last.
             Minute by minute, not a number of rows; at the market's open and at every later second, across a UTC
             midnight like any other moment. A value the frozen clock gives from a shorter history is a number and
             does not count.
  options    The options input was judged current at every scheduled second, in the observe phase as in the paper
             phase.
  book       The frozen fill code can read the market's book at the arrival of an order decided at each scheduled
             second (`strategy_a/worker.py: book_states`, the frozen `e014.sim.Market.state` on the frozen tape built
             from the stream as received), whether or not the rule decided an order there. A quiet market with no
             order at all qualifies on this and the rest. No order is ever made up for it. And the text the frozen
             reader was handed is shown to be the text this engine received: the strategy process's digest of what
             arrived there equals the engine's own (`client.text_digest`); without that the reading is of something
             not shown to be Kalshi's stream, and does not count.
  orders     (paper phase) Of the orders the frozen one-second code was given, none met an unreadable book
             (`UNREADABLE_FROZEN_ORDERS_ACCEPTED`, 0). A readable order that filled nothing is a miss and is fine;
             an unavailable one is unknown, is never scored as a zero, and the market does not count.

WHAT THIS DOES NOT ASK: a signal, an order, a fill, or any profit.

WHERE IT DIFFERS FROM THE FROZEN RULE'S OWN TOLERANCES (reported, not smoothed over; docs/LAUNCH_CRITERIA.md):
  * The frozen clock accepts minutes the venue has no candle for outside its seven-day window (an empty row; the
    seasonal profile is then made from the rest). Here ONE such minute anywhere in the 63 days keeps a market from
    counting until it has left the history.
  * The frozen rule takes the strike from the listing when the index's sixty values before the open are not all
    there, and has no value until the listing shows it. Such a market has seconds without a value and does not count.
  * The frozen rule takes the realized value where no option fit exists, "without notice". Such a second counts when
    its value is finite and the options input was current; how many there were is reported
    (`took_the_realized_value`).
"""
from __future__ import annotations

import math

RULES = "launch-criteria-1"
LAST_SECOND = 897                        # the frozen rule's last decision second of a market (policy.CONFIG.last_second)
ON_TIME_MS = 300                         # a second's value in hand no later than this after the second (the pilot's decision limit)
HISTORY_DAYS = 63                        # whole UTC days before the day (store.CLOCK_DAYS; chain.HISTORY_DAYS)
UNREADABLE_FROZEN_ORDERS_ACCEPTED = 0    # owner, Prompt 26: "Initial tolerance for unreadable books on frozen order attempts is zero"
PHASES = ("observe", "paper")
STATEMENT = ("Launch criteria of this engine's offline builds (qualify.py), separate from the registered research method. "
             "A market that counts confers no permission to trade.")
LEGACY = (f"no structured qualification evidence in its report (written before {RULES}, cut short, or by another build): "
          "it is kept as it is and does not count")

# one byte a scheduled second
_TICKED, _ROW, _VALUE, _ON_TIME, _HISTORY, _OPTIONS, _REALIZED = 1, 2, 4, 8, 16, 32, 64
_MODEL = _TICKED | _ROW | _VALUE | _ON_TIME | _HISTORY
_WHY = ((_TICKED, "the second was never decided by this run (it began late, stopped, or skipped it)"),
        (_ROW, "no row from the strategy process"),
        (_ON_TIME, f"decided more than {ON_TIME_MS} ms after its second"),
        (_VALUE, "no finite value in [0, 1]"),
        (_HISTORY, "the spot history the value was computed on was not whole"))


def schedule(market: dict, last_second: int = LAST_SECOND) -> dict:
    """The denominator, from the market's own times and the frozen configuration alone. No output is looked at."""
    life = (int(market["close_ts"]) - int(market["open_ts"])) // 1000
    last = min(int(last_second), life - 1)
    expected = max(0, last + 1)
    left_out = max(0, life - expected)
    return {"unit": "seconds of the market", "market_seconds": life, "first_second": 0, "last_second": last, "expected": expected,
            "left_out": ({f"seconds {expected} to {life - 1}: after the frozen rule's last decision second ({last_second})": left_out}
                         if left_out else {})}


def _finite01(v) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) and 0.0 <= v <= 1.0


class Coverage:
    """One market's scheduled seconds, as this run decided them. Made when the market is first seen, with its
    denominator already fixed (`schedule`); `on_second` is called for every second of the market's life the run
    decides. A second the run never decides stays what it is here: scheduled and not covered."""

    def __init__(self, market: dict, last_second: int = LAST_SECOND, on_time_ms: int = ON_TIME_MS):
        self.open_s = int(market["open_ts"]) // 1000
        self.sched = schedule(market, last_second)
        self.expected, self.on_time_ms = self.sched["expected"], int(on_time_ms)
        self.seen = bytearray(self.expected)
        self.at_open: dict | None = None             # the history at the market's first second, as the strategy process held it
        self.first_missing: dict | None = None       # the first scheduled second whose history was not whole, and the minute it lacked
        self.options_why: dict | None = None

    def on_second(self, second_s: int, row: dict | None, late_ms: int | None, options=None) -> None:
        i = int(second_s) - self.open_s
        if not 0 <= i < self.expected or self.seen[i] & _TICKED:
            return                                   # outside the schedule, or a second already counted: never twice
        bits = _TICKED
        if late_ms is not None and 0 <= late_ms <= self.on_time_ms:
            bits |= _ON_TIME
        if options is not None and getattr(options, "ok", False):
            bits |= _OPTIONS
        elif self.options_why is None:
            self.options_why = {"second": i, "why": "the options input was not judged" if options is None else str(getattr(options, "reason", ""))[:200]}
        if row is not None:
            bits |= _ROW
            if _finite01(row.get("S3")):
                bits |= _VALUE
                if row.get("S3_took_the_realized_value"):
                    bits |= _REALIZED
            need, held = row.get("history_minutes_needed"), row.get("history_minutes_held")
            whole = isinstance(need, int) and isinstance(held, int) and need > 0 and held == need
            if whole:
                bits |= _HISTORY
            elif self.first_missing is None:
                self.first_missing = {"second": i, "minutes_needed": need, "minutes_held": held,
                                      "first_minute_missing_s": row.get("history_first_minute_missing_s")}
            if i == 0:
                self.at_open = {"minutes_needed": need, "minutes_held": held, "first_minute_missing_s": row.get("history_first_minute_missing_s")}
        self.seen[i] = bits

    def _count(self, mask: int) -> int:
        return sum(1 for b in self.seen if b & mask == mask)

    def report(self) -> dict:
        not_covered, first = {}, None
        for i, b in enumerate(self.seen):
            if b & _MODEL == _MODEL:
                continue
            why = next(text for bit, text in _WHY if not b & bit)
            not_covered[why] = not_covered.get(why, 0) + 1
            if first is None:
                first = {"second": i, "why": why}
        open_day_minutes = self.open_s % 86_400 // 60
        return {"schedule": dict(self.sched),
                "model": {"unit": "scheduled seconds", "expected": self.expected, "decided_by_this_run": self._count(_TICKED),
                          "with_a_row": self._count(_TICKED | _ROW), "with_a_finite_value": self._count(_TICKED | _ROW | _VALUE),
                          "on_time": self._count(_TICKED | _ON_TIME), "on_a_whole_history": self._count(_TICKED | _ROW | _HISTORY),
                          "covered": self._count(_MODEL), "took_the_realized_value": self._count(_MODEL | _REALIZED),
                          "on_time_means_ms": self.on_time_ms, "not_covered": not_covered, "first_not_covered": first},
                "history": {"unit": "spot minutes, as the strategy process held them", "whole_days_before_the_day": HISTORY_DAYS,
                            "minutes_needed_at_open": HISTORY_DAYS * 1440 + 1 + open_day_minutes, "at_open": self.at_open,
                            "scheduled_seconds_on_a_whole_history": self._count(_TICKED | _ROW | _HISTORY), "first_not_whole": self.first_missing},
                "options": {"unit": "scheduled seconds", "expected": self.expected, "current": self._count(_TICKED | _OPTIONS),
                            "first_not_current": self.options_why if self._count(_TICKED | _OPTIONS) < self.expected else None}}


def frozen_book(sim_out, expected: int) -> dict:
    """The frozen reader's own word on the market's book at the scheduled seconds (`worker.book_states`), or why there
    is none. `sim_out` is what `pilot_run.frozen_simulation` returned (its `.book` and `.tape`), an exception, or None."""
    if sim_out is None:
        return {"unit": "scheduled seconds", "expected": expected, "unavailable_because": "the frozen reader was not run on this market"}
    if isinstance(sim_out, Exception):
        return {"unit": "scheduled seconds", "expected": expected, "unavailable_because": f"{type(sim_out).__name__}: {sim_out}"[:300]}
    book, tape = getattr(sim_out, "book", None), getattr(sim_out, "tape", None)
    if not isinstance(book, dict):
        return {"unit": "scheduled seconds", "expected": expected,
                "unavailable_because": "the strategy process gave no book states (a stand-in, or a wrapper older than these criteria)"}
    text = getattr(sim_out, "text", None)
    return {"unit": "scheduled seconds", "expected": expected, "read_by": "the frozen e014.sim.Market.state on the frozen tape of the stream as received",
            "arrival": book.get("arrival"), "seconds": book.get("seconds"), "readable": book.get("ok"), "unavailable": book.get("unavailable"),
            "closed": book.get("closed"), "first_not_readable": book.get("first_not_ok"),
            "text": {"messages": text.get("messages"), "same_as_received": text.get("same_as_received")} if isinstance(text, dict) else None,
            "tape": {k: tape.get(k) for k in ("events", "changes", "changes_applied", "snapshots", "reconnections", "sequence_gaps",
                                              "changes_without_a_stamp", "stamps_running_backwards", "slow_path")} if isinstance(tape, dict) else None}


def frozen_orders(frozen: dict | None, given: int) -> dict:
    """The frozen ledger's orders by what the frozen fill code met. `frozen` is `{key: order}` with each order's
    `frozen_status` ("ok", "unavailable", "closed") and its fill; `given` is how many orders the frozen code was given.
    "readable no-fill" is a miss: the book was there and held nothing at the limit. "unavailable" is unknown."""
    out = {"unit": "orders given to the frozen one-second code", "attempted": int(given), "readable": 0, "filled": 0, "partial": 0,
           "readable_no_fill": 0, "unavailable": 0, "closed": 0, "accepted_unavailable": UNREADABLE_FROZEN_ORDERS_ACCEPTED}
    if frozen is None:
        return {**out, "unknown": int(given), "unavailable_because": "there is no frozen ledger for this market"}
    for o in frozen.values():
        state = o.get("frozen_status")
        if state == "ok":
            out["readable"] += 1
            out[{"filled": "filled", "partial": "partial"}.get(o.get("status"), "readable_no_fill")] += 1
        elif state in ("unavailable", "closed"):
            out[state] += 1
        else:
            out["unknown"] = out.get("unknown", 0) + 1
    return out


def frozen_ledger_problems(available, orders: dict | None) -> list[str]:
    """What keeps a frozen ledger from being compared with the other two, from the structured record alone (a
    rehearsal's check; the gates ask `faults`). `available` is the run's own flag that the frozen code produced a
    ledger; `orders` is `frozen_orders`' tally. Anything other than a plain yes and a tally that adds up is a problem."""
    if available is not True:
        return ["the frozen ledger is unavailable, so two of the three ledgers were not compared with it"]
    if not isinstance(orders, dict) or "unavailable_because" in orders:
        return ["the frozen ledger's orders were not tallied, so nothing shows the frozen code could read the book for them"]
    unknown = sum(int(orders.get(k) or 0) for k in ("unavailable", "closed", "unknown"))
    if unknown > UNREADABLE_FROZEN_ORDERS_ACCEPTED:
        return [f"{unknown} of the {orders.get('attempted')} orders given to the frozen one-second code met a book it could not read "
                f"({orders.get('unavailable')} unavailable, {orders.get('closed')} closed): their outcome is unknown, so the ledgers were not compared on them"]
    return []


def evidence(phase: str, coverage: Coverage, book: dict, *, orders: dict | None = None, decisions: dict | None = None) -> dict:
    """The `qualification` block of a market report: what `faults` reads. Counts with their units, nothing else."""
    out = {"rules": RULES, "phase": phase, "what_this_is": STATEMENT, **coverage.report(), "frozen_book": book}
    if phase == "paper":
        out["frozen_orders"], out["decisions"] = orders, decisions
    return out


def _int(v) -> bool:
    return isinstance(v, int) and not isinstance(v, bool) and v >= 0


PARTS = ("evidence", "model", "history", "options", "book", "orders")


def judge(m: dict, phase: str) -> list[tuple[str, str]]:
    """Why this market report does not count under the launch criteria applied for `phase`, as (part, reason) pairs;
    empty when it does. Reads only the structured evidence. Anything missing, of another shape or at odds with itself
    is a fault of the "evidence" part, never a pass.

    The observe criteria may be asked of a paper-phase report (it holds everything an observed one does: the paper
    phase's own readiness after a restart reads its own markets); the paper criteria only of a paper-phase report."""
    def bad(text: str) -> list[tuple[str, str]]:
        return [("evidence", text)]

    q = m.get("qualification") if isinstance(m, dict) else None
    if not isinstance(q, dict):
        return bad(LEGACY)
    if q.get("rules") != RULES:
        return bad(f"its qualification evidence was written under other rules ({str(q.get('rules'))[:40]!r}, not {RULES!r}): it does not count")
    own = q.get("phase")
    if phase not in PHASES or own not in PHASES or m.get("phase") != own or (phase == "paper" and own != "paper"):
        return bad(f"its qualification evidence is for the {str(own)[:20]} phase (report: {str(m.get('phase'))[:20]}), not {phase}")
    try:
        want = schedule(m)
    except (KeyError, TypeError, ValueError):
        return bad("its report has no open and close time: the scheduled seconds cannot be established")
    sched, model, hist, opts, book = (q.get(k) for k in ("schedule", "model", "history", "options", "frozen_book"))
    if not all(isinstance(x, dict) for x in (sched, model, hist, opts, book)):
        return bad("its qualification evidence is incomplete (a part is missing): it does not count")
    expected = want["expected"]
    if expected <= 0:
        return bad("the frozen rule schedules no second of this market: nothing can be established")
    if sched.get("expected") != expected or sched.get("last_second") != want["last_second"] or model.get("expected") != expected \
            or opts.get("expected") != expected or book.get("expected") != expected:
        return bad(f"its qualification evidence does not agree with the market's own times (the rule schedules {expected} seconds of it; "
                   f"the evidence says {sched.get('expected')}): inconsistent, it does not count")
    out: list[tuple[str, str]] = []
    # ---- the model's value, every scheduled second
    counts = [model.get(k) for k in ("decided_by_this_run", "with_a_row", "with_a_finite_value", "on_time", "on_a_whole_history", "covered")]
    if not all(_int(c) and c <= expected for c in counts) or not counts[5] <= min(counts[2:5]) or not counts[2] <= counts[1] <= counts[0] \
            or not counts[4] <= counts[1] or not counts[3] <= counts[0]:
        return bad("its model counts are not whole numbers that fit one another: inconsistent, it does not count")
    if counts[5] != expected:
        first = model.get("first_not_covered") or {}
        out.append(("model", f"the model gave a valid, finite, on-time value on a whole history in {counts[5]} of the {expected} seconds the "
                             f"frozen rule schedules (decided {counts[0]}, with a row {counts[1]}, with a finite value {counts[2]}, on time "
                             f"{counts[3]}, on a whole history {counts[4]}); first at second {first.get('second')}: {str(first.get('why'))[:200]}"))
    # ---- the history at the open
    at_open, need = hist.get("at_open"), hist.get("minutes_needed_at_open")
    if not _int(need) or need != HISTORY_DAYS * 1440 + 1 + (int(m["open_ts"]) // 1000 % 86_400) // 60:
        return bad("its history evidence does not agree with the market's open (the minutes the clock reads there): inconsistent, it does not count")
    if not isinstance(at_open, dict):
        out.append(("history", "the spot history at the market's open is not on record (the run did not decide its first second with a row)"))
    elif at_open.get("minutes_needed") is None and at_open.get("minutes_held") is None:
        out.append(("history", "the strategy process gave no account of the spot history it held at the market's open (a stand-in, or a "
                               "wrapper older than these criteria): a whole history is not shown"))
    elif at_open.get("minutes_needed") != need or not _int(at_open.get("minutes_held")):
        return bad("its history evidence does not agree with the market's open (the minutes the clock reads there): inconsistent, it does not count")
    elif at_open.get("minutes_held") != need:
        out.append(("history", f"the spot history was not whole at the market's open: {at_open.get('minutes_held')} of the {need} minutes the "
                               f"clock reads there were held ({HISTORY_DAYS} whole UTC days, the minute before them and the day's own); the first "
                               f"missing begins at {at_open.get('first_minute_missing_s')}"))
    # ---- the options input
    if not _int(opts.get("current")) or opts["current"] > expected:
        return bad("its options counts are not whole numbers that fit: inconsistent, it does not count")
    if opts["current"] != expected:
        first = opts.get("first_not_current") or {}
        out.append(("options", f"the options input was current in {opts['current']} of the {expected} scheduled seconds; first at second "
                               f"{first.get('second')}: {str(first.get('why'))[:200]}"))
    # ---- the book, as the frozen reader reads it
    if "unavailable_because" in book:
        out.append(("book", f"the frozen reader's view of the book is not on record: {str(book['unavailable_because'])[:200]}"))
    else:
        parts = [book.get(k) for k in ("seconds", "readable", "unavailable", "closed")]
        if not all(_int(p) for p in parts) or parts[0] != expected or sum(parts[1:]) != expected:
            return bad("its frozen-book counts are not whole numbers that add up to the scheduled seconds: inconsistent, it does not count")
        text = book.get("text")
        if not isinstance(text, dict) or not _int(text.get("messages")) \
                or not (text.get("same_as_received") is None or isinstance(text.get("same_as_received"), bool)):
            return bad("its frozen-book evidence does not say what text the frozen reader was handed: it does not count")
        if text["same_as_received"] is not True:
            out.append(("book", "the text the frozen reader was handed is not shown to be the text this engine received (" +
                                ("the strategy process gave no digest of it" if text["same_as_received"] is None else "the digests differ") +
                                f", {text['messages']} messages): its reading of the book does not count"))
        if parts[1] != expected:
            first = book.get("first_not_readable") or {}
            tape = book.get("tape") or {}
            out.append(("book", f"the frozen fill code could read the book at {parts[1]} of the {expected} scheduled seconds ({parts[2]} "
                                f"unavailable, {parts[3]} closed); first at second {first.get('second')}: {first.get('state')}; the frozen tape "
                                f"counted {tape.get('snapshots')} snapshot(s), {tape.get('changes_without_a_stamp')} change(s) without the "
                                f"exchange's stamp, {tape.get('sequence_gaps')} numbering gap(s), {tape.get('reconnections')} reconnection(s)"))
    if phase != "paper":
        return out
    # ---- the frozen orders (paper)
    orders, dec = q.get("frozen_orders"), q.get("decisions")
    if not isinstance(orders, dict) or not isinstance(dec, dict):
        return out + bad("its frozen-order evidence is missing: it does not count")
    if "unavailable_because" in orders:
        return out + [("orders", f"no frozen ledger: {str(orders['unavailable_because'])[:200]}")]
    n = [orders.get(k) for k in ("attempted", "readable", "filled", "partial", "readable_no_fill", "unavailable", "closed")]
    if not all(_int(x) for x in n) or orders.get("unknown") or n[0] != n[1] + n[5] + n[6] or n[1] != n[2] + n[3] + n[4] \
            or dec.get("orders_given_to_the_frozen_code") != n[0]:
        return out + bad("its frozen-order counts do not add up (attempted = readable + unavailable + closed; readable = filled + partial + "
                         "readable no-fill; attempted = the orders the rule decided on rows research would have had): inconsistent, it does not count")
    if n[5] + n[6] > UNREADABLE_FROZEN_ORDERS_ACCEPTED:
        out.append(("orders", f"{n[5] + n[6]} of the {n[0]} orders given to the frozen one-second code met a book it could not read ({n[5]} "
                              f"unavailable, {n[6]} closed; accepted: {UNREADABLE_FROZEN_ORDERS_ACCEPTED}): their outcome is unknown, not a miss"))
    return out


def faults(m: dict, phase: str, *, only: tuple = (), without: tuple = ()) -> list[str]:
    """`judge`, as reasons. `only` and `without` choose parts (`PARTS`) for a caller that shows one input apart from
    the others; a fault of the evidence itself is always given."""
    return [text for part, text in judge(m, phase) if part == "evidence" or ((not only or part in only) and part not in without)]


def summary(q: dict | None) -> str:
    """One line for a person, from the evidence alone."""
    if not isinstance(q, dict) or q.get("rules") != RULES:
        return LEGACY
    model, book, orders = q.get("model") or {}, q.get("frozen_book") or {}, q.get("frozen_orders")
    line = (f"scheduled seconds {model.get('expected')}: valued on time on a whole history {model.get('covered')}, options current "
            f"{(q.get('options') or {}).get('current')}, book readable by the frozen code {book.get('readable', 'not on record')}")
    if isinstance(orders, dict):
        line += (f"; frozen orders {orders.get('attempted')}: readable {orders.get('readable')} (filled {orders.get('filled')}, partial "
                 f"{orders.get('partial')}, no fill {orders.get('readable_no_fill')}), unavailable {orders.get('unavailable')}")
    return line
