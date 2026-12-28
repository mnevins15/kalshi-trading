"""Prompt 27, section 5: the market status the engine reads can lag the exchange, in both directions. What the INSTALLED
engine does about it, and a TEST-ONLY comparison with a rule that would forgive one early "not yet open" answer.

What Kalshi documents (docs/KALSHI_API_NOTES.md, read 28 December 2026): Get Market is cached "for a short time, so prices,
sizes, and `status` can lag the exchange by a few seconds"; a market becomes `active` when its open time passes and "there is
no `activated` WebSocket event for this transition"; a new order in a market that has not opened, is inactive or has closed is
refused with 409 `market_inactive`, in a pause with 409 `trading_is_paused` or `exchange_is_paused`. How long the cache lasts,
how soon after the open time orders are accepted, and which status the exchange's own order check uses are not stated.

The engine reads the market before EVERY order and sends only on `active`. So:

  a stale "initialized"   the first signal after the open is blocked and the ledger halts: the pilot is over, nothing was
                          sent. It cannot be told from a market that really opens late, and nothing here tries to.
  a stale "active"        NOT seen by any check before the send: one order leaves. The exchange refuses it (documented: 409),
                          the engine records it as UNKNOWN (it never acts on a 409), halts, keeps its whole reservation and
                          never sends again. At most one submission, whatever the lag. The documented code is kept beside the
                          order: with it, and the order in no list, the owner's recovery can show and write it as REJECTED.

The scheduled open time is never taken as proof that the market trades, and no event is waited for.

THE COMPARISON (`SkipOneEarlyInitialized`) exists in this file only. The build has no such rule, no setting for one and no
place it could be switched on; production halts, as the owner decided on 27 December 2026. SIMULATED: the in-process mock
exchange, made-up messages, the scripted stand-in for the strategy (never Strategy A), made-up lags."""
import inspect
import os
import re
from dataclasses import replace
from decimal import Decimal

import pytest
from test_pilot_keys import ready
from test_pipeline import T0, make, statuses  # noqa: F401 - make is a fixture

from kalshi_trading import engine as eng
from kalshi_trading import ledger as L
from kalshi_trading.exchange import AmbiguousSubmit, ExchangeError, hand_over

D = Decimal
YES, NO = ("yes", "0.55", "0.60"), ("no", "0.50", "0.55")
EARLY = {1: YES, 2: YES, 3: YES, 200: NO, 201: NO, 202: NO}          # the stand-in's orders: the first in the market's second 1
AT = [(1, "yes"), (2, "yes"), (3, "yes"), (200, "no"), (201, "no"), (202, "no")]
LATER = {60: YES, 61: YES, 62: YES, 200: NO, 201: NO, 202: NO}       # the same six, long after the open: a lag of seconds is over by then
AT_LATER = [(60, "yes"), (61, "yes"), (62, "yes"), (200, "no"), (201, "no"), (202, "no")]
OVER = "blocked:pilot_stopped:fault"
OPENS_ON_TIME = [(-60, "initialized"), (0, "active")]
NOT_ACTIVE, SENT, UNKNOWN = "blocked:market_not_active", "filled", "unresolved"      # an order left UNKNOWN is reported as unresolved


class Lagging:
    """The exchange as it IS (`truth`: from which second of the market it has which status), and Get Market as it
    ANSWERS: the status of `lag_s` seconds ago, or what `answers` says for that second (an exception: the read fails).
    An order is judged by what is true when it arrives; refused with a 409, it leaves the real client as
    `AmbiguousSubmit` (`kalshi_client.create_order`; the real client itself is in the test below)."""

    def __init__(self, r, truth, *, lag_s=0.0, answers=None):
        self.r, self.truth, self.lag_s, self.answers = r, sorted(truth), lag_s, answers or {}
        self.read: list = []                      # (second, what the answer said)
        self.sent: list = []                      # (second, what the exchange was when the order arrived)
        self._get, self._create = r.ex.get_market, r.ex.create_order
        r.ex.get_market, r.ex.create_order = self.get_market, self.create_order

    def second(self) -> float:
        return self.r.clock() / 1000 - T0

    def status(self, at_s: float) -> str:
        return [st for s, st in self.truth if s <= at_s][-1]

    def get_market(self, ticker):
        at_s = self.second()
        shown = self.answers.get(int(at_s), None) or self.status(at_s - self.lag_s)
        self.read.append((int(at_s), shown if isinstance(shown, str) else type(shown).__name__))
        if isinstance(shown, Exception):
            raise shown
        return replace(self._get(ticker), status=shown)

    def create_order(self, req, handoff=None):
        is_ = self.status(self.second())
        if is_ == "active":
            self.sent.append((int(self.second()), is_))
            return self._create(req, handoff=handoff)
        hand_over(handoff)                        # as the real transport: the order's last check runs, then the bytes leave
        self.sent.append((int(self.second()), is_))
        raise AmbiguousSubmit("HTTP 409 on submit")


# ------------------------------------------------------------------------------- the comparison: this file only
class SkipOneEarlyInitialized:
    """TEST ONLY, never a setting. Of one run, ONE signal may be blocked without a halt when the market reads
    `initialized`: only while no read of this run has said `active` and nothing was ever sent. The skipped signal is
    recorded as blocked and is gone: not queued, not sent later. The next signal is an independent decision that goes
    through every check of the engine, its own fresh read of the market among them. Anything else halts as it does now:
    a second `initialized`, any other status, any status after an `active`, a failed read."""

    def __init__(self, engine):
        self.engine, self.skipped, self.seen_active = engine, None, False
        self._block, self._read = engine._block, engine.api.get_market
        engine._block, engine.api.get_market = self.block, self.read

    def read(self, ticker):
        m = self._read(ticker)
        self.seen_active = self.seen_active or m.status == "active"
        return m

    def block(self, sig, reason, detail="", halt=False):
        if reason == "market_not_active" and detail == "initialized" and self.skipped is None and not self.seen_active and not self.engine.ledger.intents():
            self.skipped = sig.decision_ts
            return self._block(sig, reason, detail, halt=False)
        return self._block(sig, reason, detail, halt=halt)


def run(make, truth, *, lag_s=0.0, answers=None, script=None, skip=False, sub="s", hook=None):
    r = make(sub=sub, script=script or EARLY)
    r.start()                                     # previewed and armed; from here on the market reads as `Lagging` answers
    x = Lagging(r, truth, lag_s=lag_s, answers=answers)
    rule = SkipOneEarlyInitialized(r.actual.engine) if skip else None
    out = r.run_all(hook and (lambda r_, t_s: hook(r_, x, t_s)))
    return r, x, statuses(out), rule, out


def at_most_one_submission_that_the_exchange_would_not_take(x) -> bool:
    return len([s for s, is_ in x.sent if is_ != "active"]) <= 1


# ================================================================================================= the installed engine
@pytest.mark.parametrize("truth, lag_s", ((OPENS_ON_TIME, 3), ([(-60, "initialized"), (30, "active")], 0)),
                         ids=("the answer is three seconds old", "the market really opens thirty seconds late"))
def test_not_yet_open_at_the_first_signal_halts_the_pilot_whether_the_answer_is_stale_or_true(make, truth, lag_s):
    """The two cannot be told apart from the answer, and the scheduled time proves neither. Nothing is sent, the ledger
    halts, the pilot is over, and the market's `active` a few seconds later changes nothing."""
    r, x, s, _, out = run(make, truth, lag_s=lag_s)
    assert [s[k] for k in AT] == [NOT_ACTIVE] + [OVER] * 5
    assert x.read == [(1, "initialized")] and x.sent == [] and r.ex.create_calls == 0
    assert r.ledger.halted() == "market_not_active: initialized" and out["actual_stopped"] == "fault"
    assert r.ledger.intents() == [] and out["unresolved"] == []


@pytest.mark.parametrize("became, name", (("inactive", "a pause"), ("closed", "an early close"), ("determined", "an early end")))
def test_a_stale_active_costs_one_refused_submission_left_unknown_with_its_reservation_and_nothing_follows_it(make, became, name):
    """The opposite risk. The market stops trading at second 199 and the answer is three seconds old: the order of
    second 200 leaves. The exchange takes nothing; the engine cannot know that from a 409 and keeps the order UNKNOWN,
    its whole reservation charged, the ledger halted. The three earlier fills stay as they are."""
    r, x, s, _, out = run(make, [*OPENS_ON_TIME, (199, became)], lag_s=3, script=LATER)
    assert [s[k] for k in AT_LATER] == [SENT] * 3 + [UNKNOWN, OVER, OVER], (name, s)
    assert [y for y in x.sent if y[1] != "active"] == [(200, became)] and at_most_one_submission_that_the_exchange_would_not_take(x)
    assert x.read[-1] == (200, "active")                                         # what the engine was told
    (row,) = [i for i in r.ledger.intents() if i["status"] == L.UNKNOWN]
    assert D(row["charged"]) == D(row["reserved"]) > 0 and "ambiguous submit" in r.ledger.halted()
    assert out["unresolved"] == [row["intent_id"]] and not out["reconciliation"]["reconciled"]


@pytest.mark.parametrize("became", ("inactive", "closed", "determined"))
def test_the_same_with_a_current_answer_sends_nothing(make, became):
    r, x, s, _, out = run(make, [*OPENS_ON_TIME, (199, became)], script=LATER)
    assert [s[k] for k in AT_LATER] == [SENT] * 3 + [NOT_ACTIVE, OVER, OVER]
    assert r.ledger.halted() == f"market_not_active: {became}" and [y for y in x.sent if y[1] != "active"] == [] and out["unresolved"] == []


def test_an_older_answer_after_an_active_one_halts_and_the_fills_already_made_stay(make):
    """A regression: the reads said `active` three times, then one says `initialized` (an older answer, from wherever).
    It is not believed and not forgiven: the ledger halts, the three contracts are held to settlement."""
    r, x, s, _, out = run(make, OPENS_ON_TIME, answers={200: "initialized"})
    assert [s[k] for k in AT] == [SENT] * 3 + [NOT_ACTIVE, OVER, OVER]
    assert r.ledger.halted() == "market_not_active: initialized" and len(x.sent) == 3 and out["unresolved"] == []
    assert out["reconciliation"]["cash"]["expected"] == out["reconciliation"]["cash"]["exchange"]


def test_a_disconnect_of_the_book_s_feed_is_caught_before_the_market_is_even_asked(make):
    """The book's stream falls silent at second 150 while Get Market would still say `active`. The feed's own check
    comes first: about five seconds later the ledger halts, no market read is made any more and nothing is sent."""
    r = make(sub="s", script=LATER)
    r.start()
    r.drop = {"kalshi": [(T0 + 150, T0 + 203)]}
    x = Lagging(r, OPENS_ON_TIME, lag_s=3)
    out = r.run_all()
    s = statuses(out)
    assert [s[k] for k in AT_LATER] == [SENT] * 3 + [OVER] * 3, s
    assert [y[0] for y in x.sent] == [60, 61, 62] == [y[0] for y in x.read]
    assert r.ledger.halted().startswith("feed_unhealthy: kalshi: silent for 5") and out["actual_stopped"] == "fault"
    assert T0 + 154 <= out["feed_faults"][0]["ts"] / 1000 <= T0 + 157


def test_a_market_read_that_fails_halts_and_is_not_asked_again(make):
    r, x, s, _, out = run(make, OPENS_ON_TIME, answers={1: ExchangeError("made up: no answer")})
    assert [s[k] for k in AT] == ["blocked:market_unavailable"] + [OVER] * 5
    assert x.read == [(1, "ExchangeError")] and x.sent == [] and out["actual_stopped"] == "fault"


@pytest.mark.parametrize("code", ("market_inactive", "trading_is_paused", "exchange_is_paused"))
def test_the_real_client_reads_each_documented_409_as_unknown_after_one_submission(tmp_path, code):
    """`kalshi_client` itself, both keys, on the strict stand-in: Get Market says `active`, the order is answered 409
    with the documented code. One POST, UNKNOWN, halted, the reservation whole; the next signal reaches no exchange.
    (Kalshi documents these codes as rejections. The engine does not act on that: it keeps the code beside the order, and
    releasing the reservation is the owner's `kt pilot recover --apply`. The pilot is over either way.)"""
    w = ready(tmp_path)
    w.arm()
    first = w.decide()
    assert first.status == L.FILLED, first
    w.k.faults[("*", "POST", "/portfolio/events/orders")] = (409, code)
    n = len(w.k.log)
    o = w.decide()
    posts = [(m, p, st) for _, m, p, _, _, st in w.k.log[n:] if m == "POST"]
    assert o.status == L.UNKNOWN and posts == [("POST", "/portfolio/events/orders", 409)], (o, posts)
    row = w.led.intent(o.intent_id)
    assert D(row["charged"]) == D(row["reserved"]) > 0 and "never resend" in w.led.halted() and w.led.refusal(o.intent_id) == code
    n = len(w.k.log)
    later = w.decide()
    assert later.status == "BLOCKED" and w.k.log[n:] == [] and w.session.stopped == "fault"


# ===================================================================================== TEST ONLY: installed vs one skip
def compared(make, name, truth, **kw):
    a = run(make, truth, sub=f"{name}-installed", **kw)
    b = run(make, truth, sub=f"{name}-skip", skip=True, **kw)
    return a, b


def test_only_one_skip_helps_when_the_lag_ends_before_the_second_signal(make):
    """The answer is stale at second 1 and current at second 2. Installed: the pilot is over. With one skip: the signal
    of second 1 is lost for good, the five later ones are decided, checked and sent as ever, each on a read of its own."""
    (r, x, s, _, _), (r2, x2, s2, rule, out2) = compared(make, "one", OPENS_ON_TIME, lag_s=1.5)
    assert [s[k] for k in AT] == [NOT_ACTIVE] + [OVER] * 5 and x.sent == []
    assert [s2[k] for k in AT] == [NOT_ACTIVE] + [SENT] * 5
    assert rule.skipped == (T0 + 1) * 1000 and r2.ledger.halted() is None and out2["actual_stopped"] is None
    assert [y[0] for y in x2.sent] == [2, 3, 200, 201, 202]                       # nothing for second 1, then or later
    assert [y[0] for y in x2.read] == [1, 2, 3, 200, 201, 202]                    # a read of its own before every order
    assert not [i for i in r2.ledger.intents() if i["decision_ts"] == rule.skipped]
    assert [b["reason"] for b in r2.ledger.blocked()] == ["market_not_active"]    # the skipped signal is on record


def test_only_one_skip_does_not_help_when_the_lag_outlasts_two_signals(make):
    """Signals one second apart and an answer three seconds old: the second one reads `initialized` again and halts. A
    single skip covers a lag only up to the gap between the first two signals, which may be one second."""
    (_, _, s, _, _), (r2, x2, s2, rule, _) = compared(make, "two", OPENS_ON_TIME, lag_s=3)
    assert [s[k] for k in AT] == [NOT_ACTIVE] + [OVER] * 5
    assert [s2[k] for k in AT] == [NOT_ACTIVE, NOT_ACTIVE] + [OVER] * 4 and x2.sent == []
    assert rule.skipped == (T0 + 1) * 1000 and r2.ledger.halted() == "market_not_active: initialized"


SAME = {   # both rules end the pilot in the same way: (truth, how the reads answer, the six outcomes)
    "a market that opens thirty seconds late": ([(-60, "initialized"), (30, "active")], {}, [NOT_ACTIVE, NOT_ACTIVE] + [OVER] * 4),
    "paused from its open": ([(-60, "initialized"), (0, "inactive")], {}, [NOT_ACTIVE] + [OVER] * 5),
    "an older answer after an active one": (OPENS_ON_TIME, {"answers": {200: "initialized"}}, [SENT] * 3 + [NOT_ACTIVE, OVER, OVER]),
    "a stale active in a pause": ([*OPENS_ON_TIME, (199, "inactive")], {"lag_s": 3, "answers": {1: "active", 2: "active", 3: "active"}},
                                  [SENT] * 3 + [UNKNOWN, OVER, OVER]),
    "the read after the skipped one fails": (OPENS_ON_TIME, {"lag_s": 1.5, "answers": {2: ExchangeError("made up: no answer")}},
                                             [NOT_ACTIVE, "blocked:market_unavailable"] + [OVER] * 4),
}


@pytest.mark.parametrize("case", list(SAME))
def test_only_one_skip_changes_no_other_outcome(make, case):
    truth, kw, expected = SAME[case]
    (r, x, s, _, _), (r2, x2, s2, rule, _) = compared(make, "same", truth, **kw)
    assert [s2[k] for k in AT] == expected, s2
    if rule.skipped is None:
        assert s == s2 and x.sent == x2.sent
    else:                                                                         # the skip was used, and the pilot still ended before any order
        assert [s[k] for k in AT] == [NOT_ACTIVE] + [OVER] * 5 and x.sent == x2.sent == []
    assert r.ledger.halted() and r2.ledger.halted() and at_most_one_submission_that_the_exchange_would_not_take(x2)


def test_the_build_has_no_such_rule_and_no_setting_for_one():
    """The halt is unconditional in the engine, and the comparison's name is found nowhere outside this file."""
    src = inspect.getsource(eng.Engine._submit)
    assert re.search(r'if market\.status != "active":\s+return self\._block\(sig, "market_not_active", market\.status, halt=True\)', src)
    root = os.path.dirname(os.path.dirname(os.path.abspath(eng.__file__)))
    for folder, _, files in os.walk(root):
        for f in files:
            if f.endswith(".py"):
                with open(os.path.join(folder, f), encoding="utf-8") as fh:
                    text = fh.read()
                assert "SkipOneEarlyInitialized" not in text and "skip_early" not in text and "skip_one" not in text, f
