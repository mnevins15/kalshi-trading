"""`kt prodcheck recover`: Stage B's uncertain order, shown from the exchange's records with the data key only, and settled
by the owner's separate apply; never resent. Every exchange is the in-process mock (or a fake transport for the live
client's paging); every key is a made-up id. What each test shows is in its name; the rules are in
modes/stage_b_recovery.py and finality.py."""
import dataclasses
import datetime as dt
import gc
import io
import json
import os
import signal
import sqlite3
import subprocess
import sys
import time
from decimal import Decimal as D

import pytest

from conftest import Clock, FakeTerminal, stage_b_on
from kalshi_trading import cli, finality, keyscope, kalshi_client as kc, ledger as L, resolution, stage_b_record as sbr
from kalshi_trading.engine import PermitError
from kalshi_trading.exchange import AmbiguousSubmit, ExchangeError, Fill, MockExchange, OrderAck, RateLimited
from kalshi_trading.fees import FeeBook, FeeSchedule, FeeScheduleMissing
from kalshi_trading.modes import pilot, prodcheck, prodread, stage_b_recovery as rec
from test_stage_b_record import Server

PC = "KXHIGHNY-TEST-1"


class DataKey:
    """The data key's view of the mock exchange: it reads; it never writes, arms or signs the execution key's own read."""
    key_role = "data"

    def __init__(self, ex, key_id="mock-data-key"):
        self.ex, self.key_id, self.env, self.subaccount, self.calls = ex, key_id, ex.env, 0, []

    def __getattr__(self, name):
        if name in ("create_order", "bind_permit", "open_write_gate", "execution_read"):
            raise AssertionError(f"the data key was asked to {name}")
        attr = getattr(self.ex, name)
        if not callable(attr):
            return attr

        def call(*a, **k):
            self.calls.append(name)
            return attr(*a, **k)
        return call


def rig(tmp_path, *, book=((D("0.10"), D("5")),)):
    clock = Clock()
    ex = MockExchange(clock=clock)
    ex.env = "prod"
    ex.add_market(PC, category="Climate and Weather", title="Highest temperature in NYC today?")
    ex.set_book(PC, yes_asks=list(book))
    led = L.Ledger(str(tmp_path / "prodcheck.db"), writer=True, clock=clock)
    fees = FeeBook([FeeSchedule("KXHIGHNY", D("0.07"), "t", "n/a", verified=True)], membership_confirmed=True)
    stage_b_on(led, tmp_path)
    return ex, led, fees, clock


def attempt(tmp_path, *, fault=None, count="1", limit="0.15", book=((D("0.10"), D("5")),), before=None):
    """Stage A, a preview and Stage B's one order, with `fault` injected into the order's write."""
    ex, led, fees, clock = rig(tmp_path, book=book)
    assert prodread.read_check(ex, led, fees, account="acct", ticker=PC, sleep=lambda s: None)["passed"]
    if before:
        before(ex)
    p = prodcheck.preview(ex, led, fees, ticker=PC, side="yes", count=count, limit=limit, account="acct")
    if fault:
        ex.inject.append(fault)
    r = prodcheck.execute(ex, led, fees, run_id=p["run_id"], approval=p["approval_phrase"], account="acct",
                          stop_file=str(tmp_path / "STOP"))
    return ex, led, fees, clock, r


def only(led):
    [row] = led.intents()
    return row


def recover(ex, led, **kw):
    """The owner's two steps as `kt prodcheck recover` takes them: the inspection and, if it shows a plan, that plan
    applied. The inspection writes nothing, and without a plan nothing is written at all."""
    before = sbr.digest(led)
    look = rec.inspect(DataKey(ex, **kw), led)
    assert sbr.digest(led) == before
    if look is None or look.code is None:
        return rec.report(led, look)
    done, now = rec.apply(DataKey(ex, **kw), led, plan=look.code, by="The Owner")
    assert now.code is None and not now.contradiction
    return rec.report(led, now, done)


def shown(ex, led):
    """The inspection's exit code and its one line about the order."""
    look = rec.inspect(DataKey(ex), led)
    return rec.exit_code(look), rec.report(led, look)["intents"][0]["note"]


def says(ex, led, filled, **change):
    """Kalshi's written statement about the attempt's order, recorded as the owner would (`resolution.py`)."""
    i = only(led)
    given = dict(filled=filled, answered_at=dt.datetime.fromtimestamp(led.now() / 1000, dt.timezone.utc).isoformat(), account="acct",
                 statement=f"Kalshi support, made-up ticket 4711, on order {i['client_order_id']}: {filled} contracts of it were filled.") | change
    plan = resolution.propose(led, DataKey(ex), i["intent_id"], **given)["plan"]
    return resolution.record(led, DataKey(ex), i["intent_id"], plan=plan, by="The Owner", **given)


def records_late(ex):
    """From the order on, the exchange's order records show nothing of it, until the test sets `hide_orders_for` to 0.
    Its own answer has arrived."""
    real = ex.create_order

    def create(req, **kw):
        ack = real(req, **kw)
        ex.hide_orders_for = 10**6
        return ack
    ex.create_order = create


def journal(led, kind):
    return [json.loads(r["body"]) for r in led.db.execute("SELECT body FROM journal WHERE kind=? ORDER BY id", (kind,))]


TEN_MINUTES = 10 * 60_000                  # an order without a SENT mark is left alone this long (`rec.MIN_AGE_MS`)
DAY = 24 * 60 * 60_000


def behind(kind, raw):
    """Reads that are behind the order: its record shows it cancelled with nothing filled, and no fill is listed."""
    return None if kind == "fill" else dict(raw, status="canceled", fill_count_fp="0.00", taker_fees_dollars="0", taker_fill_cost_dollars="0")


# ------------------------------------------------------------------------------------------- the outcomes, one by one
def test_a_lost_acknowledgement_is_settled_from_the_exchanges_records_and_never_resent(tmp_path):
    ex, led, fees, _, r = attempt(tmp_path, fault="lost_ack")
    i = only(led)
    assert i["status"] == L.UNKNOWN and i["order_id"] is None and led.halted() and ex.create_calls == 1
    assert not r["fill_confirmed"] and not prodcheck.stage_b_passed(led)
    data, before = DataKey(ex), sbr.digest(led)
    look = rec.inspect(data, led)
    assert rec.exit_code(look) == 3 and look.code and sbr.digest(led) == before        # shown, and nothing written
    done, now = rec.apply(data, led, plan=look.code, by="The Owner")
    assert rec.exit_code(now) == 0
    out = rec.report(led, now, done)
    [x] = out["intents"]
    oid = ex.by_client[i["client_order_id"]]
    assert x["now"] == L.FILLED and x["order_id"] == oid and x["tier"] == "live"
    i = led.intent(i["intent_id"])
    assert i["status"] == L.FILLED and i["order_id"] == oid and D(i["filled_count"]) == 1
    assert D(i["charged"]) == D(i["actual_cost"]) + D(i["actual_fee"]) < D(i["reserved"])       # the rest released
    assert out["proof"]["proven"] and out["proof"]["order_id"] == oid and out["account"]["how"].startswith("the data key")
    assert led.halted() and not prodcheck.stage_b_passed(led)          # its halt stays: clearing it is the owner's
    assert ex.create_calls == 1 and not {"create_order", "execution_read"} & set(data.calls)
    led.clear_halt("the owner, after reviewing the recovery")
    assert prodcheck.stage_b_passed(led)
    with pytest.raises(prodcheck.CheckRefused, match="no second attempt is authorized"):
        prodcheck.preview(ex, led, fees, ticker=PC, side="yes", count="1", limit="0.15", account="acct")
    before = sbr.digest(led)
    again = recover(ex, led)                                           # run again: nothing changes, nothing counted twice
    assert again["intents"][0]["note"] == "settled in the record, and the exchange agrees" and sbr.digest(led) == before
    with pytest.raises(rec.Refused, match="finds nothing to apply"):
        rec.apply(data, led, plan=look.code, by="The Owner")            # the same plan a second time
    assert len(led.fills()) == 1 and ex.create_calls == 1 and sbr.digest(led) == before


def test_a_plan_is_applied_only_as_it_was_shown_whole_and_under_a_name(tmp_path):
    ex, led, _, _, _ = attempt(tmp_path, fault="lost_ack")
    code, before = rec.inspect(DataKey(ex), led).code, sbr.digest(led)
    for plan, by, why in ((code, "  ", "needs your name"), ("0" * 12, "The Owner", "another plan than the one you named")):
        with pytest.raises(rec.Refused, match=why):
            rec.apply(DataKey(ex), led, plan=plan, by=by)
    ex.external_fill(PC, "yes", D("1"), D("0.10"))                      # what the exchange shows changed after the owner read it
    with pytest.raises(rec.Refused, match="another plan than the one you named"):
        rec.apply(DataKey(ex), led, plan=code, by="The Owner")
    ex.pos[PC]["yes"] -= 1
    real = led.journal

    def fails(kind, body):
        if kind == rec.JOURNAL:
            raise sqlite3.OperationalError("disk I/O error")
        return real(kind, body)
    led.journal = fails                                                # the last line of the apply cannot be written
    with pytest.raises(sqlite3.OperationalError):
        rec.apply(DataKey(ex), led, plan=code, by="The Owner")
    led.journal = real
    assert sbr.digest(led) == before and led.fills() == [] and rec.proof(led) is None       # all of it or nothing
    rec.apply(DataKey(ex), led, plan=code, by="The Owner")
    [j] = journal(led, rec.JOURNAL)
    assert j["by"] == "The Owner" and j["plan"] == code and j["before"]["status"] == L.UNKNOWN and j["after"]["status"] == L.FILLED
    assert only(led)["status"] == L.FILLED and rec.proof(led)["proven"] and ex.create_calls == 1


def test_fills_published_after_the_order_change_nothing_until_they_add_up(tmp_path):
    ex, led, _, _, _ = attempt(tmp_path, fault="lost_ack")
    i = only(led)
    ex.hide_fills_for = 2                                              # the live and the archived fill lists, once each
    out = recover(ex, led)
    assert out["intents"][0]["now"] == L.UNKNOWN and "not yet complete" in out["intents"][0]["note"]
    assert led.fills() == [] and led.intent(i["intent_id"])["charged"] == i["reserved"] and out["proof"] is None
    out = recover(ex, led)
    assert out["intents"][0]["now"] == L.FILLED and out["proof"]["proven"]


def test_an_order_listed_late_stays_unresolved_and_is_never_taken_as_unsent(tmp_path):
    ex, led, _, clock, _ = attempt(tmp_path, fault="lost_ack")
    i = only(led)
    for days in (0, 1, 60):                                            # absent from both lists, whenever it is asked
        clock.t += days * DAY
        ex.hide_orders_for = 2
        out = recover(ex, led)
        assert out["intents"][0]["now"] == L.UNKNOWN and "does not prove it was never delivered or never filled" in out["intents"][0]["note"]
        assert led.intent(i["intent_id"])["charged"] == i["reserved"] and led.unresolved()
    out = recover(ex, led)
    assert out["intents"][0]["now"] == L.FILLED and ex.create_calls == 1


def test_a_crash_after_the_write_is_settled_and_halted_for_the_owners_review(tmp_path):
    ex, led, fees, clock = rig(tmp_path)
    assert prodread.read_check(ex, led, fees, account="acct", ticker=PC, sleep=lambda s: None)["passed"]
    p = prodcheck.preview(ex, led, fees, ticker=PC, side="yes", count="1", limit="0.15", account="acct")
    real = ex.create_order

    def made_then_killed(req, **kw):
        real(req, **kw)                                                 # the exchange made and filled it
        raise KeyboardInterrupt("the process was stopped before it read the answer")
    ex.create_order = made_then_killed
    with pytest.raises(KeyboardInterrupt):
        prodcheck.execute(ex, led, fees, run_id=p["run_id"], approval=p["approval_phrase"], account="acct",
                          stop_file=str(tmp_path / "STOP"))
    led.close()
    led = L.Ledger(str(tmp_path / "prodcheck.db"), writer=True, clock=clock)    # the next process
    i = only(led)
    assert i["status"] == L.SENT and not led.halted() and ex.create_calls == 1
    out = recover(ex, led)
    assert out["intents"][0]["now"] == L.FILLED and out["proof"]["proven"]
    assert "went from SENT to FILLED" in led.halted() and not prodcheck.stage_b_passed(led)
    led.clear_halt("the owner, after reviewing the recovery")
    assert prodcheck.stage_b_passed(led) and ex.create_calls == 1


def test_storage_lost_after_the_reservation_is_proven_unsent_and_the_attempt_is_spent(tmp_path):
    ex, led, fees, clock = rig(tmp_path)
    assert prodread.read_check(ex, led, fees, account="acct", ticker=PC, sleep=lambda s: None)["passed"]
    p = prodcheck.preview(ex, led, fees, ticker=PC, side="yes", count="1", limit="0.15", account="acct")
    real = led.update_intent

    def disk_full(intent_id, **fields):
        if fields.get("status") == L.SENT:
            raise sqlite3.OperationalError("disk I/O error")
        return real(intent_id, **fields)
    led.update_intent = disk_full
    with pytest.raises(Exception, match="durable storage failure"):
        prodcheck.execute(ex, led, fees, run_id=p["run_id"], approval=p["approval_phrase"], account="acct",
                          stop_file=str(tmp_path / "STOP"))
    assert ex.create_calls == 0
    led.close()
    led = L.Ledger(str(tmp_path / "prodcheck.db"), writer=True, clock=clock)    # the next process
    i = only(led)
    assert i["status"] == L.RESERVED and sbr.witness_entries(str(tmp_path))     # reserved, seen by the witness
    assert shown(ex, led) == (3, "reserved less than ten minutes ago: its process may still be ending")
    clock.t += TEN_MINUTES
    out = recover(ex, led)
    assert out["intents"][0]["now"] == L.UNSENT and D(led.intent(i["intent_id"])["charged"]) == 0
    assert not led.unresolved() and not prodcheck.stage_b_passed(led) and ex.create_calls == 0
    with pytest.raises(prodcheck.CheckRefused, match="no second attempt is authorized"):       # spent, without qualifying
        prodcheck.preview(ex, led, fees, ticker=PC, side="yes", count="1", limit="0.15", account="acct")


def test_a_partial_fill_with_its_remainder_canceled_qualifies_once_reconciled(tmp_path):
    """Its own answer said 1 of 2 filled, and the records behind it agree at last: final, whatever the time."""
    ex, led, _, _, _ = attempt(tmp_path, before=records_late, count="2", book=((D("0.10"), D("1")),))
    assert only(led)["status"] == L.ACKED and led.acknowledged_fill(only(led)["intent_id"]) == 1
    code, note = shown(ex, led)
    assert code == 3 and "do not show it" in note and "its own answer reported 1" in note.lower()
    ex.hide_orders_for = 0
    out = recover(ex, led)
    i = only(led)
    assert out["intents"][0]["now"] == L.PARTIAL and D(i["filled_count"]) == 1 and ex.orders[i["order_id"]].status == "canceled"
    assert D(i["charged"]) == D(i["actual_cost"]) + D(i["actual_fee"]) and D(i["actual_cost"]) == D("0.10")
    assert out["proof"]["proven"] and out["proof"]["position"] == "1"
    led.clear_halt("the owner")
    assert prodcheck.stage_b_passed(led)


@pytest.mark.parametrize("archived", [False, True])
@pytest.mark.parametrize("what", ["unfilled", "partial", "filled, and every record behind it"])
def test_less_than_a_whole_fill_without_its_own_answer_stays_open_however_long(tmp_path, what, archived):
    """The case Prompt 28 asks about. The answer was lost and the records call the order cancelled with less than all of
    it filled: truly unfilled, truly partial, or filled with every record still behind it, the position included. The
    three read alike at every age, so each stays UNKNOWN: its whole reservation held, the halt and the spent attempt in
    place, no proof. (Up to dd6af04, ten minutes and a flat position were enough: the third was booked as a final zero
    fill.) When the records catch up after a restart, the fill is booked, once."""
    late = what.startswith("filled")
    limit, book = ("0.05", ((D("0.10"), D("5")),)) if what == "unfilled" else ("0.15", ((D("0.10"), D("5" if late else "0.40")),))
    ex, led, fees, clock, _ = attempt(tmp_path, fault="lost_ack", limit=limit, book=book)
    i, before = only(led), sbr.digest(led)
    held = dict(ex.pos[PC])
    if archived:
        ex.archive(ex.by_client[i["client_order_id"]])
    if late:
        ex.record_hook, ex.pos[PC] = behind, {"yes": D(0), "no": D(0)}
    for minutes in (0, 10, 60, 24 * 60, 60 * 24 * 60):
        clock.t += minutes * 60_000
        code, note = shown(ex, led)
        assert code == 3 and "its own answer to the order is not on record" in note and "this proves nothing yet" in note, note
        with pytest.raises(rec.Refused, match="finds nothing to apply"):
            rec.apply(DataKey(ex), led, plan="0" * 12, by="The Owner")
        with pytest.raises(prodcheck.CheckRefused):                    # no second allowance, whatever the record shows
            prodcheck.preview(ex, led, fees, ticker=PC, side="yes", count="1", limit="0.15", account="acct")
    assert sbr.digest(led) == before and led.intent(i["intent_id"])["charged"] == i["reserved"] and led.halted()
    assert rec.proof(led) is None and not prodcheck.stage_b_passed(led)
    if late:
        led.close()
        ex.record_hook, ex.pos[PC] = None, held                        # the exchange's records caught up, and a new process reads them
        led = L.Ledger(str(tmp_path / "prodcheck.db"), writer=True, clock=clock)
        assert recover(ex, led)["intents"][0]["now"] == L.FILLED and len(led.fills()) == 1
        i = only(led)
        assert D(i["filled_count"]) == 1 and D(i["charged"]) == D(i["actual_cost"]) + D(i["actual_fee"]) > 0 and shown(ex, led)[0] == 0
    assert ex.create_calls == 1


@pytest.mark.parametrize("fault", ["lost_ack", None])
def test_a_zero_fill_spends_the_attempt_without_qualifying(tmp_path, fault):
    ex, led, fees, clock, r = attempt(tmp_path, fault=fault, limit="0.05")      # nothing offered at or under 0.05
    if fault:                                                                   # final only with what Kalshi says of that very order
        clock.t += DAY
        assert recover(ex, led)["intents"][0]["now"] == L.UNKNOWN
        says(ex, led, "0")
        assert only(led)["status"] == L.UNKNOWN and D(only(led)["charged"]) == D(only(led)["reserved"])      # recorded, and nothing settled by it
        recover(ex, led)
    i = only(led)
    assert i["status"] == L.ZERO_FILL and D(i["charged"]) == 0 and rec.proof(led) is None and shown(ex, led)[0] == 0
    if led.halted():
        led.clear_halt("the owner")
    assert not prodcheck.stage_b_passed(led)
    with pytest.raises(prodcheck.CheckRefused, match="no second attempt is authorized"):
        prodcheck.preview(ex, led, fees, ticker=PC, side="yes", count="1", limit="0.15", account="acct")


def test_kalshis_statement_never_outvotes_the_records_and_never_makes_stage_bs_proof(tmp_path):
    """A partial fill, its answer lost. A statement that gives less than the records show is refused; one that gives more
    holds the order open until they show it; the right one lets the owner's apply close it, and proves no Stage B."""
    ex, led, _, clock, _ = attempt(tmp_path, fault="lost_ack", count="2", book=((D("0.10"), D("1")),))
    clock.t += DAY
    with pytest.raises(resolution.ResolutionRefused, match="show 1 of this order filled, more than the 0 of the statement"):
        says(ex, led, "0")
    says(ex, led, "2")
    code, note = shown(ex, led)
    assert code == 3 and "Kalshi's written statement reported 2 filled, and the exchange's records show 1: they are behind it" in note
    says(ex, led, "1")
    out = recover(ex, led)
    assert out["intents"][0]["now"] == L.PARTIAL and out["proof"]["proven"] is False and "stands on Kalshi's written statement" in out["proof"]["reason"]
    led.clear_halt("the owner")
    assert rec.proof(led) is None and not prodcheck.stage_b_passed(led)


@pytest.mark.parametrize("own_answer", [True, False])
def test_an_unexplained_position_keeps_less_than_a_whole_fill_open_whatever_says_that_this_was_all(tmp_path, own_answer):
    """The order's own answer, or Kalshi's statement, says that nothing filled and its record agrees; the account holds one
    contract in that market which no listed order explains. It stays open until the position is explained: here by an
    order made on the website, listed later."""
    ex, led, _, clock, _ = attempt(tmp_path, limit="0.05", **(dict(before=records_late) if own_answer else dict(fault="lost_ack")))
    ex.hide_orders_for = 0
    clock.t += DAY
    if own_answer:
        assert led.acknowledged_fill(only(led)["intent_id"]) == 0 and only(led)["status"] == L.ACKED
    else:
        says(ex, led, "0")
    ex.external_fill(PC, "yes", D("1"), D("0.10"))
    before = sbr.digest(led)
    code, note = shown(ex, led)
    assert code == 3 and "is 1 and the account's listed orders in it make 0: a fill may be missing from the lists" in note and sbr.digest(led) == before
    mine = ex.orders[ex.by_client[only(led)["client_order_id"]]]
    ex.orders["WEBSITE-1"] = mine.__class__("WEBSITE-1", "made-on-the-website", PC, "executed", D("1"), D("1"), mine.user_id)
    ex.terms["WEBSITE-1"] = dict(ex.terms[mine.order_id])
    assert recover(ex, led)["intents"][0]["now"] == L.ZERO_FILL and D(only(led)["charged"]) == 0


@pytest.mark.parametrize("hidden", [False, True])
def test_a_partial_fill_ends_with_a_settlement_that_leaves_no_room_for_another_fill(tmp_path, hidden):
    """Lost answer, 0.40 and 0.30 of one contract filled. While the second is not listed, the settlement counts more than
    the lists show, and nothing is settled. Once both are, it counts, pays and charges exactly them. The proof is then
    the owner's to judge: the position was never compared."""
    ex, led, _, _, _ = attempt(tmp_path, fault="lost_ack", book=((D("0.10"), D("0.40")), (D("0.11"), D("0.30"))))
    ex.settle(PC, "yes")

    def first_only(kind, raw):
        if kind == "order":
            return dict(raw, fill_count_fp="0.40", taker_fees_dollars=None, maker_fees_dollars=None, taker_fill_cost_dollars="0.0400")
        return raw if raw["yes_price_dollars"] == "0.10" else None
    ex.record_hook = first_only if hidden else None
    if hidden:
        before = sbr.digest(led)
        code, note = shown(ex, led)
        assert code == 3 and "show 0.40 of 1 filled" in note and sbr.digest(led) == before, note
        ex.record_hook = None
    out = recover(ex, led)
    assert out["intents"][0]["now"] == L.PARTIAL and D(only(led)["filled_count"]) == D("0.70") and out["settlements"] == [PC]
    assert out["proof"]["proven"] is False and "settled before" in out["proof"]["reason"] and rec.proof(led) is None


def test_another_order_of_the_account_in_the_market_makes_its_settlement_no_proof(tmp_path):
    """The settlement counts the whole account. An order this record does not know could be what it counts, so with one
    in the list the partial fill stays open."""
    ex, led, _, _, _ = attempt(tmp_path, fault="lost_ack", count="2", book=((D("0.10"), D("1")),))
    o = ex.orders[ex.by_client[only(led)["client_order_id"]]]
    ex.orders["WEBSITE-1"] = o.__class__("WEBSITE-1", "made-on-the-website", PC, "canceled", D("1"), D("0"), o.user_id)
    ex.terms["WEBSITE-1"] = dict(ex.terms[o.order_id])
    ex.settle(PC, "yes")
    code, note = shown(ex, led)
    assert code == 3 and "this proves nothing yet" in note
    del ex.orders["WEBSITE-1"]
    assert recover(ex, led)["intents"][0]["now"] == L.PARTIAL


def test_a_documented_refusal_whose_status_was_ambiguous_ends_as_rejected_unless_the_lists_show_the_order(tmp_path):
    """A 409 is not taken as a refusal when it arrives (`kalshi_client`): the order stays UNKNOWN and the record halts. Its
    documented code is kept, and the owner's recovery may close the order with it, once every list was read to its end
    and shows no such order."""
    for i, (refused, listed) in enumerate((("market_inactive", False), ("market_inactive", True), ("", False))):
        def ambiguous(ex, refused=refused, listed=listed):
            real = ex.create_order

            def create(req, **kw):
                if listed:
                    real(req, **kw)
                ex.create_calls = 1
                raise AmbiguousSubmit("HTTP 409", refused=refused)
            ex.create_order = create
        (tmp_path / str(i)).mkdir()
        ex, led, fees, _, _ = attempt(tmp_path / str(i), before=ambiguous)
        assert only(led)["status"] == L.UNKNOWN and led.halted() and (led.refusal(only(led)["intent_id"]) or "") == refused
        out = recover(ex, led)
        if refused and not listed:
            assert out["intents"][0]["now"] == L.REJECTED and D(only(led)["charged"]) == 0 and shown(ex, led)[0] == 0
            led.clear_halt("the owner")
            assert not prodcheck.stage_b_passed(led)
            with pytest.raises(prodcheck.CheckRefused, match="no second attempt is authorized"):
                prodcheck.preview(ex, led, fees, ticker=PC, side="yes", count="1", limit="0.15", account="acct")
        elif listed:                                                    # refused, and there it is, filled: the fill counts
            assert out["intents"][0]["now"] == L.FILLED and D(only(led)["charged"]) > 0
        else:                                                           # a 409 that says nothing of the kind proves nothing
            assert out["intents"][0]["now"] == L.UNKNOWN and D(only(led)["charged"]) == D(only(led)["reserved"])
        assert ex.create_calls == 1


def test_a_fill_whose_fee_is_not_on_record_yet_waits_for_it(tmp_path):
    """The fee rule expects a fee and the records show none: it may come late, and would be missing for good."""
    ex, led, _, clock, _ = attempt(tmp_path, fault="lost_ack")
    ex.record_hook = lambda k, r: dict(r, **({"fee_cost": "0"} if k == "fill" else {"taker_fees_dollars": "0"}))
    clock.t += DAY
    code, note = shown(ex, led)
    assert code == 3 and "the fee may not be on record yet" in note and only(led)["status"] == L.UNKNOWN
    ex.record_hook = None
    assert recover(ex, led)["intents"][0]["now"] == L.FILLED and D(only(led)["actual_fee"]) > 0


@pytest.mark.parametrize("total,say", [(None, "a fee is not on record yet"), ("0.01", "a fill of it shows no fee")])
def test_one_of_two_fills_without_its_fee_waits_for_it(tmp_path, total, say):
    """The order's own record says what both fees come to, or is behind by as much. Nothing is settled until every fill
    shows its fee. (Until this version the first was called a contradiction here, and in the second the order closed one
    fee too cheap.)"""
    ex, led, _, _, _ = attempt(tmp_path, fault="lost_ack", book=((D("0.10"), D("0.40")), (D("0.11"), D("0.60"))))
    before = sbr.digest(led)
    ex.record_hook = lambda k, r: (dict(r, fee_cost="0") if k == "fill" and r["yes_price_dollars"] == "0.11" else
                                   dict(r, taker_fees_dollars=total) if k == "order" and total else r)
    code, note = shown(ex, led)
    assert code == 3 and say in note and not note.startswith("CONTRADICTION") and sbr.digest(led) == before
    ex.record_hook = None
    assert recover(ex, led)["intents"][0]["now"] == L.FILLED and D(only(led)["actual_fee"]) == sum(f.fee for f in ex._fills)


@pytest.mark.parametrize("offered", ["0.40", None])
def test_an_order_whose_process_was_killed_before_an_answer_was_stored_ends_with_kalshis_statement(tmp_path, offered):
    """The mark says SENT, no answer is on record, and the exchange lists the order ended with less than all of it filled.
    The lists alone prove nothing. (Until this version Kalshi's statement was refused for such an order, and it could
    never end.)"""
    ex, led, _, clock, _ = attempt(tmp_path, fault="lost_ack", **(dict(book=((D("0.10"), D(offered)),)) if offered else dict(limit="0.05")))
    led.update_intent(only(led)["intent_id"], status=L.SENT)                 # as a kill between the write and its answer leaves it
    clock.t += DAY
    code, note = shown(ex, led)
    assert code == 3 and "this proves nothing yet" in note
    says(ex, led, offered or "0")
    assert only(led)["status"] == L.SENT and D(only(led)["charged"]) == D(only(led)["reserved"])
    assert recover(ex, led)["intents"][0]["now"] == (L.PARTIAL if offered else L.ZERO_FILL)
    assert D(only(led)["filled_count"]) == D(offered or "0") and ex.create_calls == 1 and led.halted()


def test_a_plans_code_names_one_attempt(tmp_path):
    """Two attempts whose plans say the same in every figure (a zero fill, on Kalshi's statement): each has its own code."""
    codes = set()
    for n in ("a", "b"):
        (tmp_path / n).mkdir()
        ex, led, _, clock, _ = attempt(tmp_path / n, fault="lost_ack", limit="0.05")
        ex.hide_orders_for = 10**6
        clock.t += DAY
        says(ex, led, "0")
        codes.add(rec.inspect(DataKey(ex), led).code)
    assert len(codes) == 2 and None not in codes


# ------------------------------------------------------------------- closed in the record, and the market does not add up
@pytest.mark.parametrize("settled", [False, True])
@pytest.mark.parametrize("closed", [L.REJECTED, L.ZERO_FILL])
def test_a_position_nothing_explains_contradicts_an_attempt_that_was_closed_with_nothing_filled(tmp_path, closed, settled):
    """The record says that nothing was bought; the account holds one contract in that market, and no listed order explains
    it. That is never "the exchange agrees". (Until this version it was, with exit 0.)"""
    ex, led, _, _, _ = attempt(tmp_path, **(dict(fault="reject") if closed == L.REJECTED else dict(limit="0.05")))
    assert only(led)["status"] == closed and shown(ex, led)[0] == 0
    ex.external_fill(PC, "yes", D("1"), D("0.10"))
    if settled:
        ex.settle(PC, "yes")
    before = sbr.digest(led)
    code, note = shown(ex, led)
    assert code == 1 and note.startswith(f"CONTRADICTION: the record closed it as {closed} with 0 filled, and "), note
    assert ("the market's settlement is listed" if settled else "the position on") in note
    with pytest.raises(rec.Refused, match="finds nothing to apply"):
        rec.apply(DataKey(ex), led, plan="0" * 12, by="The Owner")
    assert sbr.digest(led) == before and ex.create_calls == 1


def test_a_position_nothing_explains_beside_a_proven_fill_is_a_contradiction_until_a_listed_order_explains_it(tmp_path):
    ex, led, _, _, r = attempt(tmp_path)
    assert r["stage_b_proof"]["proven"] and shown(ex, led)[0] == 0
    ex.external_fill(PC, "yes", D("1"), D("0.10"))
    code, note = shown(ex, led)
    assert code == 1 and "is 2 and the account's listed orders in it make 1" in note and "`prodcheck recheck` judges the proof" in note
    mine = ex.orders[ex.by_client[only(led)["client_order_id"]]]                 # made on the website, and listed now
    ex.orders["WEBSITE-1"] = mine.__class__("WEBSITE-1", "made-on-the-website", PC, "executed", D("1"), D("1"), mine.user_id)
    ex.terms["WEBSITE-1"] = dict(ex.terms[mine.order_id])
    assert shown(ex, led) == (0, "settled in the record, and the exchange agrees")
    ex.pos[PC]["yes"] = D(0)                                                     # flat, no settlement listed yet: the market may be settling
    del ex.orders["WEBSITE-1"]
    code, note = shown(ex, led)
    assert code == 3 and "the market may be settling, and its settlement decides" in note


@pytest.mark.parametrize("lost", [False, True])
def test_a_settlement_that_pays_for_more_than_the_fills_is_never_recorded_and_gives_no_profit(tmp_path, lost):
    """The attempt filled one contract. The market's settlement counts two and pays for two. It is reported, never stored,
    and no P&L is made of it. (Until this version an apply stored it, and the P&L included the other contract.)"""
    ex, led, _, _, _ = attempt(tmp_path, fault="lost_ack" if lost else None)
    ex.external_fill(PC, "yes", D("1"), D("0.10"))
    ex.settle(PC, "yes")
    look = rec.inspect(DataKey(ex), led)
    if lost:                                                                     # its own whole fill is proven, and stored; the settlement is not
        assert rec.report(led, look)["to_apply"][0].startswith("UNKNOWN -> FILLED") and len(rec.report(led, look)["to_apply"]) == 1
        out = recover(ex, led)
        assert "is not exactly what this attempt's own fills make" in out["settlement_not_recorded"] and "no P&L is stated" in out["settlement_not_recorded"]
        assert shown(ex, led)[0] == 3 and led.halted()
    else:                                                                        # beside a stored proof: a contradiction
        assert rec.exit_code(look) == 1 and "counts 2 YES and 0 NO held, and the account's listed orders in it make 1 and 0" in look.note and look.code is None
    assert led.settlements() == [] and prodcheck.outcome(led, only(led)["run_id"])["net_pnl"] is None
    oid = only(led)["order_id"]
    f = prodcheck.follow_up(DataKey(ex), led, oid)
    assert (f["settled"], f["settlement_reconciled"], f["net_pnl"]) == (True, False, None) and "does not count and pay exactly these fills" in f["note"]


def test_a_settlement_that_counts_the_accounts_other_orders_too_is_explained_and_not_recorded(tmp_path):
    ex, led, _, _, r = attempt(tmp_path)
    mine = ex.orders[ex.by_client[only(led)["client_order_id"]]]
    ex.external_fill(PC, "yes", D("1"), D("0.10"))
    ex.orders["WEBSITE-1"] = mine.__class__("WEBSITE-1", "made-on-the-website", PC, "executed", D("1"), D("1"), mine.user_id)
    ex.terms["WEBSITE-1"] = dict(ex.terms[mine.order_id])
    ex.settle(PC, "yes")
    look = rec.inspect(DataKey(ex), led)
    out = rec.report(led, look)
    assert (rec.exit_code(look), look.code) == (0, None) and "the account's other orders in this market are in it as well" in out["settlement_not_recorded"]
    assert rec.proof(led) == r["stage_b_proof"] and led.settlements() == []


def test_the_follow_up_reads_the_settlement_and_writes_nothing(tmp_path):
    """`kt prodcheck status`: the settlement is shown beside the record and never written into it. The record takes it by
    the recovery's plan and the owner's name. (Until this version the follow-up stored it, whatever it paid for.)"""
    ex, led, _, _, _ = attempt(tmp_path, fault="lost_ack")
    recover(ex, led)
    ex.pos[PC], held = {"yes": D(0), "no": D(0)}, ex.pos[PC]                     # no proof on record: nothing for its own check to keep
    with led.tx() as db:
        db.execute("DELETE FROM meta WHERE k=?", (rec.PROOF,))
    ex.pos[PC] = held
    ex.settle(PC, "yes")
    before, oid = sbr.digest(led), only(led)["order_id"]
    f = prodcheck.follow_up(DataKey(ex), led, oid)
    assert (f["settled"], f["settlement_reconciled"]) == (True, True) and D(f["net_pnl"]) == 1 - D(f["cost"]) - D(f["fee"])
    assert "it is not in Stage B's record: `prodcheck recover` shows the plan that puts it there" in f["note"]
    assert sbr.digest(led) == before and led.settlements() == [] and "proof_recheck" not in f
    assert recover(ex, led)["settlements"] == [PC]
    g = prodcheck.follow_up(DataKey(ex), led, oid)
    assert (g["settlement_reconciled"], g["net_pnl"]) == (True, f["net_pnl"]) and "it is not in Stage B's record" not in g["note"]


def test_an_open_order_beside_its_markets_settlement_gives_no_figure_and_nothing_is_stored(tmp_path):
    ex, led, _, _, _ = attempt(tmp_path, before=records_late)
    ex.settle(PC, "yes")
    before, i = sbr.digest(led), only(led)
    f = prodcheck.follow_up(DataKey(ex), led, i["order_id"])
    assert i["status"] == L.ACKED and f["submitted"] is True and f["settled"] is True
    assert (f["filled"], f["cost"], f["fee"], f["net_pnl"], f["settlement_reconciled"]) == (None, None, None, None, False) and sbr.digest(led) == before


def test_the_attempt_itself_compares_the_position_only_where_the_outcome_is_known(tmp_path):
    """Open: not compared, since no position proves how it ended. Closed with nothing filled, and a position of one all the
    same: said so, and the record halts."""
    for n in ("open", "rejected", "unfilled"):
        (tmp_path / n).mkdir()

    def outside(ex):
        real = ex.create_order

        def create(req, **kw):
            try:
                return real(req, **kw)
            finally:
                ex.external_fill(PC, "yes", D("1"), D("0.10"))
        ex.create_order = create
    ex, led, _, _, r = attempt(tmp_path / "open", before=records_late)
    assert r["status"] == L.ACKED and r["position_reconciled"] is None and "how the order ended is not proven yet" in r["position_note"]
    for n, how in (("rejected", dict(fault="reject")), ("unfilled", dict(limit="0.05"))):
        ex, led, _, _, r = attempt(tmp_path / n, before=outside, **how)
        assert r["status"] in (L.REJECTED, L.ZERO_FILL) and r["position_reconciled"] is False
        assert f"the position on {PC} is 1 and this record's fills make 0" == r["position_note"] and led.halted() == f"stage B: {r['position_note']}"


def outside_fill(ex):
    ex.external_fill(PC, "yes", D("1"), D("0.10"))


def no_position(ex):
    ex.get_position = lambda ticker: (_ for _ in ()).throw(ExchangeError("down"))


@pytest.mark.parametrize("limit,fault,then,code,line", [
    ("0.15", None, None, 0, None), ("0.15", "reject", None, 0, None), ("0.05", None, None, 0, None),        # filled and proven; refused; nothing filled
    ("0.15", "STOP before it", None, 2, "No order was sent"), ("0.15", "STOP after its reservation", None, 2, "No order was sent"),
    ("0.15", "lost_ack", None, 3, "HOW THIS ORDER ENDED IS NOT PROVEN YET"),
    ("0.15", None, outside_fill, 1, "STAGE B'S RECORD IS HALTED: stage B proof: the position on"),
    ("0.05", None, outside_fill, 1, "STAGE B'S RECORD IS HALTED: stage B: the position on"),
    ("0.15", "rate_limit", None, 1, "STAGE B'S RECORD IS HALTED: rate_limited"),
    ("0.15", None, no_position, 3, "STAGE B IS NOT PROVEN"), ("0.05", None, no_position, 3, "STAGE B IS NOT PROVEN")])
def test_execute_exits_zero_only_where_its_order_and_its_position_leave_nothing_to_look_at(tmp_path, monkeypatch, capsys, limit, fault, then, code, line):
    """`prodcheck execute` as the owner runs it, on the in-process mock. (Until this version it exited 0 beside a record
    that it had just halted, and after sending nothing at all.)"""
    ex, state, run = ready_to_execute(tmp_path, monkeypatch, limit)
    if fault == "STOP before it":
        (state / "STOP").touch()
    elif fault == "STOP after its reservation":
        witness = sbr.witness
        monkeypatch.setattr(sbr, "witness", lambda *a, **k: (witness(*a, **k), (state / "STOP").touch())[0])
    elif fault:
        ex.inject.append(fault)
    if then:
        after_the_order(ex, lambda: then(ex))
    capsys.readouterr()
    assert cli.main([*run, "execute"]) == code and ex.create_calls == (0 if code == 2 else 1)
    out = capsys.readouterr().out
    assert (line is None or line in out) and sum(map(out.count, ("STAGE B", "HOW THIS ORDER ENDED", "No order was sent"))) == (0 if line is None else 1), out


def after_the_order(ex, then):
    real = ex.create_order

    def create(req, **kw):
        try:
            return real(req, **kw)
        finally:
            then()
    ex.create_order = create


def test_an_attempt_that_could_not_be_witnessed_ends_with_1_since_the_record_is_halted(tmp_path, monkeypatch, capsys):
    ex, _, run = ready_to_execute(tmp_path, monkeypatch, "0.15")
    monkeypatch.setattr(sbr, "witness", lambda *_a, **_k: (_ for _ in ()).throw(OSError("made up: a read-only disk")))
    capsys.readouterr()
    assert cli.main([*run, "execute"]) == 1 and ex.create_calls == 0
    out = capsys.readouterr().out
    assert "No order was sent" in out and "STAGE B'S RECORD IS HALTED: " in out


SIGNALS = (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)       # Ctrl-C, kt-emergency-stop, and the terminal that went away


@pytest.fixture(autouse=True)
def time_to_end(monkeypatch):
    """What is not done so long after a first signal ends the process: in these tests that is pytest's own, unless they start one."""
    monkeypatch.setattr(cli, "LAST_WORDS_S", 600)


class Screen(io.StringIO):
    """What `execute` prints. `when(text)` runs before each piece is shown; `gone`: nobody reads it any more."""
    when, gone, stuck = staticmethod(lambda text: None), False, False

    def write(self, text):
        self.when(text)
        if self.gone:
            raise BrokenPipeError("made up")
        return super().write(text)

    def flush(self):
        if self.stuck:
            raise BrokenPipeError("made up")


STOPS = {"the answer is not stored": L.SENT, "the outcome is not stored": L.ACKED, "the record cannot be read either": L.ACKED,
         "something ends the process with a 0": L.FILLED,
         "SIGINT": L.ACKED, "SIGTERM": L.ACKED, "SIGHUP": L.ACKED, "SIGINT, and again as it says so": L.ACKED, "the approvals are not revoked": L.FILLED,
         "the terminal does not close": L.FILLED, "the result cannot be printed": L.FILLED, "the result stays in its buffer": L.FILLED,
         "SIGINT as the result prints": L.FILLED, "the halt cannot be read": L.FILLED}


@pytest.mark.parametrize("fault", STOPS)
def test_execute_never_ends_as_if_nothing_was_sent_once_its_order_is_on_record(tmp_path, monkeypatch, fault):
    """The order filled, and then the disk failed, a signal came, or what the command prints could not be shown. It ends with
    3 and, where it still can, says what to keep and where to look; no second attempt is possible, and the recovery finds
    the fill. (Until this version it ended with 2, "nothing was sent", with the code of a bare interrupt, or with a 0.)"""
    ex, state, run = ready_to_execute(tmp_path, monkeypatch, "0.15")
    store, show, screen, handlers = L.Ledger.update_intent, cli._p, Screen(), [signal.getsignal(x) for x in SIGNALS]
    disk = sqlite3.OperationalError("disk I/O error")

    def fail(*_a, **_k):
        raise disk

    def stop_now(*_a):
        os.kill(os.getpid(), getattr(signal, fault[:7].strip(", a")))

    def once_shown(text, then):
        def when(shown):
            if text in shown:
                del screen.when
                then()
        screen.when = when
    with monkeypatch.context() as broken:
        broken.setattr("sys.stdout", screen)
        if fault.startswith("SIG") and "result" not in fault:
            after_the_order(ex, lambda: setattr(ex, "get_order", stop_now))
            if "again" in fault:
                once_shown("THIS COMMAND STOPPED", stop_now)
        elif fault == "SIGINT as the result prints":
            once_shown("order_id", stop_now)
        elif fault == "the approvals are not revoked":
            broken.setattr(L.Ledger, "revoke_authorizations", fail)
        elif fault == "the terminal does not close":
            broken.setattr(FakeTerminal, "__exit__", lambda *_a: fail())
        elif fault == "something ends the process with a 0":
            broken.setattr(cli, "_p", lambda _r: sys.exit(0))
        elif fault == "the halt cannot be read":
            broken.setattr(cli, "_p", lambda r: (show(r), broken.setattr(L.Ledger, "halted", fail)))
        elif fault.startswith("the result"):
            after_the_order(ex, lambda: setattr(screen, "gone" if "printed" in fault else "stuck", True))
        else:
            broken.setattr(L.Ledger, "update_intent", lambda self, i, **k: fail() if k.get("status") == (
                L.ACKED if fault == "the answer is not stored" else L.FILLED) else store(self, i, **k))
            if fault == "the record cannot be read either":
                after_the_order(ex, lambda: broken.setattr(L.Ledger, "intents", fail))
        assert cli.main([*run, "execute"]) == 3 and ex.create_calls == 1
    assert [signal.getsignal(x) for x in SIGNALS] == handlers
    disk.__traceback__ = disk.__context__ = None                                 # they hold that command's ledger open; the command's own process has ended
    gc.collect()
    led, out = L.Ledger(str(state / "prodcheck.db"), readonly=True), screen.getvalue()
    row = only(led)
    assert row["status"] == STOPS[fault] and D(row["charged"]) > 0 and ex._fills and "No order was sent" not in out
    if fault != "the result cannot be printed":
        assert "THIS COMMAND STOPPED AFTER ITS ORDER WAS PUT ON RECORD" in out and "prodcheck recover" in out
        assert (f"client order id: {row['client_order_id']}." in out) is (fault != "the record cannot be read either"), out
    led.close()
    ex.__dict__.pop("get_order", None)
    assert cli.main([*run, "preview", "--ticker", PC, "--side", "yes", "--count", "1", "--limit", "0.15"]) == 2 and ex.create_calls == 1
    led = L.Ledger(str(state / "prodcheck.db"), writer=True)
    ends = recover(ex, led)
    assert only(led)["status"] == L.FILLED and ends["proof"]["proven"] and shown(ex, led)[0] == 0
    led.close()


def disk_error():
    raise sqlite3.OperationalError("disk I/O error")


@pytest.mark.parametrize("spent", [False, True])
@pytest.mark.parametrize("stop", [*SIGNALS, "disk I/O error", "SystemExit: 0"])
def test_what_stops_execute_before_its_order_is_on_record_ends_it_with_2_and_nothing_is_sent(tmp_path, monkeypatch, capsys, stop, spent):
    """A signal, a fault of the disk, or something that ends the process with a 0: before the attempt's line is in the
    witness file, or after it, and then the one attempt is spent, which the command says. (Until this version it did not.
    Earlier Ctrl-C ended it with a bare interrupt; of a signal it died of, systemd says 0 under kt-exec-run.)"""
    ex, state, run = ready_to_execute(tmp_path, monkeypatch, "0.15")
    then = (lambda *_a, **_k: os.kill(os.getpid(), stop)) if stop in SIGNALS else (lambda *_a, **_k: disk_error() if "disk" in stop else sys.exit(0))
    with monkeypatch.context() as broken:
        broken.setattr(L.Ledger, *("reserve", then) if spent else ("consume_authorization", then))
        capsys.readouterr()
        assert cli.main([*run, "execute"]) == 2 and ex.create_calls == 0
    out, err = capsys.readouterr()
    assert (f"Stopped ({stop.name}) before any order was put on record: no order was sent." in out if stop in SIGNALS else
            err.startswith("REFUSED/ERROR: ") and stop in err), (out, err)
    assert ("The one attempt is spent all the same" in out) is spent and "THIS COMMAND STOPPED" not in out
    gc.collect()
    led = L.Ledger(str(state / "prodcheck.db"), readonly=True)
    assert led.intents() == [] and bool(sbr.lost(led)) is spent and signal.getitimer(signal.ITIMER_REAL) == (0, 0)
    led.close()
    assert cli.main([*run, "preview", "--ticker", PC, "--side", "yes", "--count", "1", "--limit", "0.15"]) == (2 if spent else 0) and ex.create_calls == 0


@pytest.mark.filterwarnings("ignore::pytest.PytestUnraisableExceptionWarning")
@pytest.mark.parametrize("name,on_record", [("the connection", []), ("the reservation", [L.UNSENT])])
def test_an_interrupt_that_python_drops_sends_nothing_all_the_same(tmp_path, monkeypatch, name, on_record):
    """Python drops an exception that is raised while it is freeing an object, and the command goes on. The last look before
    the order is put on record asks for the signal itself, and so does the last one before it is sent. (At 30dc8e9 the order
    went out after the owner's Ctrl-C.)"""
    ex, state, run = ready_to_execute(tmp_path, monkeypatch, "0.15")

    def after_a_dropped_one(real):
        def then(*a, **k):
            type("Gone", (), {"__del__": lambda self: os.kill(os.getpid(), signal.SIGINT)})()
            return real(*a, **k)
        return then
    at = (cli, "_connect") if name == "the connection" else (L.Ledger, "reserve")
    monkeypatch.setattr(*at, after_a_dropped_one(getattr(*at)))
    assert cli.main([*run, "execute"]) == 2 and ex.create_calls == 0
    led = L.Ledger(str(state / "prodcheck.db"), readonly=True)
    assert [i["status"] for i in led.intents()] == on_record and not led.halted() and not sbr.lost(led)
    assert ["a signal had stopped this command" in b["detail"] for b in led.blocked()] == [True]
    led.close()


OWN_PROCESS = """
import atexit, os, signal, sys
from types import SimpleNamespace
from kalshi_trading import cli
how, stage = sys.argv[1], sys.argv[2]
sig = 0 if stage == "at each step" else int(sys.argv[3])
sys.argv = ["kt", "--config", sys.argv[4], "prodcheck", "execute"]
rows = []
hit = lambda: os.kill(os.getpid(), sig)
steps, ended = [], []
while stage == "at each step":                  # a process for each step: the next one is hit there
    r, w = os.pipe()
    if (pid := os.fork()) == 0:
        sig = (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)[len(ended) % 3]
        break
    os.close(w)
    there = os.read(r, 1)
    ended.append(os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1]))
    if not there:                               # it was over before it came to that step
        print("ENDED", *ended)
        sys.exit()
def step(_frame, _event, _arg):
    steps.append(0)
    if len(steps) == len(ended) + 1:
        os.write(w, b"x")
        hit()
    return step
def made_up(a, cfg, attempt):
    if how != "refused":
        attempt.update(led=SimpleNamespace(intents=lambda: rows, path=cfg["state_dir"] + "/x.db"), before=0)
        rows.append({"intent_id": "made-up", "client_order_id": "made-up"})
    if stage == "a held terminal":              # it takes no more text, as after Ctrl-S
        r, w = os.pipe()
        os.set_blocking(w, False)
        try:
            while True:
                os.write(w, b"x" * 4096)
        except BlockingIOError:
            os.set_blocking(w, True)
        sys.stdout, cli.LAST_WORDS_S = open(w, "w"), 0.3
        hit()
    if stage == "an interrupt that Python drops":
        cli.LAST_WORDS_S = 0.3
        type("Gone", (), {"__del__": lambda self: hit()})()
        signal.pause()
    if stage == "at each step":
        sys.settrace(step)                      # every line from here to the process's end, in the frames there are as well
        frame = sys._getframe()
        while frame:
            frame.f_trace, frame = step, frame.f_back
    if how != "finished":
        raise RuntimeError("made up")
    return 0
real, cli._prodcheck = cli._prodcheck_execute, made_up
def over(a, cfg):
    try:
        return real(a, cfg)
    finally:
        hit()
if stage == "after it":
    cli._prodcheck_execute = over
    atexit.register(hit)
sys.exit(cli.main())
"""


def own_process(tmp_path, *args):
    cfg = tmp_path / "c.toml"
    cfg.write_text(f'state_dir = "{tmp_path}/state"\n')
    env = dict(os.environ, PYTHONPATH=os.path.dirname(os.path.dirname(cli.__file__)))
    return subprocess.run([sys.executable, "-c", OWN_PROCESS, *args, str(cfg)], capture_output=True, text=True, timeout=60, env=env)


@pytest.mark.parametrize("how,codes", [("finished", {0, 3}), ("stopped after its order", {3}), ("refused", {2})])
def test_a_first_signal_at_any_step_of_executes_end_leaves_a_code_of_its_own(tmp_path, how, codes):
    """At every line from the moment the check is over to the process's end, each in a process of its own: one that finished
    ends with 3 until its result is out and with 0 from then on, one that stopped always with 3, a refused one with 2."""
    done = own_process(tmp_path, how, "at each step", "")
    ended = [int(c) for c in done.stdout.splitlines()[-1].removeprefix("ENDED ").split()]
    assert len(ended) > 15 and set(ended) == codes and ended == sorted(ended, reverse=True), done


@pytest.mark.parametrize("stage", ["after it", "a held terminal", "an interrupt that Python drops"])
@pytest.mark.parametrize("how,code", [("finished", 0), ("stopped after its order", 3), ("refused", 2)])
def test_no_signal_changes_the_code_that_execute_ends_with_and_nothing_makes_it_wait(tmp_path, how, code, stage):
    """`kt` in a process of its own, as kt-exec-run starts it: a signal comes after the command is over and before the process
    is, or the terminal takes no more text while the command says how it ends, or Python drops the interrupt. (Until this
    version the first gave the 0 that systemd makes of a signal, and the others waited for systemd's forced kill.)"""
    if how == "finished" and stage != "after it":
        code = 3                                                                 # stopped before it could say so
    for sig in SIGNALS:
        done = own_process(tmp_path, how, stage, str(int(sig)))
        assert done.returncode == code, (sig.name, done)


def test_a_process_that_goes_on_after_execute_takes_its_signals_as_before(tmp_path, monkeypatch):
    """Only where `kt` is the whole process do they stay ignored."""
    cfg = tmp_path / "c.toml"
    cfg.write_text(f'state_dir = "{tmp_path}/state"\n')
    monkeypatch.setattr(cli, "_prodcheck", lambda *_a: 0)
    mine = lambda *_a: None  # noqa: E731
    old = {s: signal.signal(s, mine) for s in (*SIGNALS, signal.SIGALRM)}
    try:
        assert cli.main(["--config", str(cfg), "prodcheck", "execute"]) == 0
        assert {signal.getsignal(s) for s in old} == {mine}
    finally:
        for s, h in old.items():
            signal.signal(s, h)


@pytest.mark.parametrize("config", [None, ""])
def test_a_refusal_that_nobody_can_read_still_ends_with_2(tmp_path, config):
    """Without a configuration, and with one in which Stage B is off: said on two streams. What stays in a buffer would fail
    once more as Python ends, and turn the code into 120."""
    cfg = tmp_path / "c.toml"
    if config is not None:
        cfg.write_text(f'state_dir = "{tmp_path}/state"\n')
    r, w = os.pipe()
    os.close(r)
    env = {k: v for k, v in os.environ.items() if k != "PYTHONUNBUFFERED"} | {"PYTHONPATH": os.path.dirname(os.path.dirname(cli.__file__))}
    done = subprocess.run([sys.executable, "-m", "kalshi_trading.cli", "--config", str(cfg), "prodcheck", "execute"], stdout=w, stderr=w, timeout=30, env=env)
    os.close(w)
    assert done.returncode == 2


def test_a_result_that_nobody_can_read_any_more_does_not_end_as_a_finished_check():
    """In a process of its own, as kt-exec-run starts it: what it prints goes into a pipe whose other end is closed. That
    shows only as the buffer is written out, and once more as Python ends, which would then turn the code into 120."""
    command = """
from types import SimpleNamespace
from kalshi_trading import cli
rows = []
def finished(a, cfg, attempt):
    attempt.update(led=SimpleNamespace(intents=lambda: rows), before=0)
    rows.append({"client_order_id": "made-up"})
    print("a result")
    return 0
cli._prodcheck = finished
raise SystemExit(cli._prodcheck_execute(None, {}))
"""
    r, w = os.pipe()
    os.close(r)
    env = {k: v for k, v in os.environ.items() if k != "PYTHONUNBUFFERED"} | {"PYTHONPATH": os.path.dirname(os.path.dirname(cli.__file__))}
    done = subprocess.run([sys.executable, "-c", command], stdout=w, stderr=subprocess.PIPE, text=True, timeout=60, env=env)
    os.close(w)
    assert (done.returncode, done.stderr) == (3, "")


def ready_to_execute(tmp_path, monkeypatch, limit):
    """The owner's commands on the in-process mock, up to the approval phrase typed at `execute`'s prompt: the exchange, the
    record's folder and the start of each command line."""
    ex = MockExchange(clock=lambda: int(time.time() * 1000))
    ex.env, ex.account, state = "prod", "acct", tmp_path / "state"
    ex.add_market(PC, category="Climate and Weather", title="Highest temperature in NYC today?")
    ex.set_book(PC, yes_asks=[(D("0.10"), D("5"))])
    fees, term = FeeBook([FeeSchedule("KXHIGHNY", D("0.07"), "t", "n/a", verified=True)], membership_confirmed=True), FakeTerminal()
    for name, stand_in in (("_connect", lambda *a, **k: ex), ("_fees", lambda cfg: fees), ("_terminal", term)):
        monkeypatch.setattr(cli, name, stand_in)
    cfg = tmp_path / "c.toml"
    cfg.write_text(f'state_dir = "{state}"\n[production]\nread_enabled = true\n[prodcheck]\nenabled = true\n')
    state.mkdir()
    (state / "STOP").touch()
    run = ["--config", str(cfg), "prodcheck"]
    assert cli.main([*run, "on"]) == 0
    (state / "STOP").unlink()
    led = L.Ledger(str(state / "prodcheck.db"), writer=True)
    assert prodread.read_check(ex, led, fees, account="acct", ticker=PC, sleep=lambda s: None)["passed"]
    led.close()
    assert cli.main([*run, "preview", "--ticker", PC, "--side", "yes", "--count", "1", "--limit", limit]) == 0
    term.typed = [term.phrase()]
    return ex, state, run


def test_a_rejection_spends_the_attempt_without_qualifying_and_recovery_changes_nothing(tmp_path):
    ex, led, fees, _, _ = attempt(tmp_path, fault="reject")
    i = only(led)
    assert i["status"] == L.REJECTED and D(i["charged"]) == 0
    before = sbr.digest(led)
    out = recover(ex, led)
    assert out["intents"][0]["note"] == "settled in the record, and the exchange agrees" and sbr.digest(led) == before
    assert not prodcheck.stage_b_passed(led)
    with pytest.raises(prodcheck.CheckRefused, match="no second attempt is authorized"):
        prodcheck.preview(ex, led, fees, ticker=PC, side="yes", count="1", limit="0.15", account="acct")


def test_rate_limits_and_read_errors_change_nothing_and_add_no_halt(tmp_path):
    ex, led, _, _, _ = attempt(tmp_path, fault="lost_ack")
    halt = led.halted()
    for fault in ("rate_limit", "error"):
        ex.read_faults = [fault]
        before = sbr.digest(led)
        out = recover(ex, led)
        assert out["intents"][0]["now"] == L.UNKNOWN and ("RateLimited" if fault == "rate_limit" else "ExchangeError") in out["intents"][0]["note"]
        assert sbr.digest(led) == before and led.halted() == halt
    ex.read_faults = []
    real = ex.get_position
    ex.get_position = lambda t: (_ for _ in ()).throw(RateLimited("429"))   # the last read of all is refused: nothing is concluded
    out = recover(ex, led)
    assert out["intents"][0]["now"] == L.UNKNOWN and "RateLimited" in out["intents"][0]["note"] and out["proof"] is None and sbr.digest(led) == before
    ex.get_position = real
    assert recover(ex, led)["proof"]["proven"]


def test_the_proof_is_kept_through_settlement_and_the_settlement_reconciles(tmp_path):
    ex, led, _, _, r = attempt(tmp_path)                                         # the ordinary path: execute proves it
    assert r["fill_confirmed"] and r["position_reconciled"] and r["stage_b_proof"]["proven"]
    assert prodcheck.stage_b_passed(led)
    proof = rec.proof(led)
    ex.settle(PC, "yes")
    out = recover(ex, led)
    assert out["settlements"] == [PC] and rec.proof(led) == proof and prodcheck.stage_b_passed(led)
    i = only(led)
    assert prodcheck.outcome(led, i["run_id"])["settlement_reconciled"]
    assert recover(ex, led)["settlements"] == []                                # once


def test_recovered_only_after_settlement_the_fill_stands_but_the_proof_is_the_owners_to_judge(tmp_path):
    ex, led, _, _, _ = attempt(tmp_path, fault="lost_ack")
    ex.settle(PC, "no")
    out = recover(ex, led)
    assert out["intents"][0]["now"] == L.FILLED and out["proof"]["proven"] is False and "settled before" in out["proof"]["reason"]
    led.clear_halt("the owner")
    assert not prodcheck.stage_b_passed(led) and rec.proof(led) is None


def test_a_position_that_does_not_match_the_fills_halts_and_never_proves(tmp_path):
    ex, led, _, _, r = attempt(tmp_path, before=None, fault="lost_ack")
    ex.external_fill(PC, "yes", D("1"), D("0.10"))                               # someone else bought here too
    out = recover(ex, led)
    assert out["intents"][0]["now"] == L.FILLED and out["proof"]["proven"] is False and "mismatch" in out["proof"]["reason"]
    assert rec.proof(led) is None and not prodcheck.stage_b_passed(led)
    code, _ = shown(ex, led)
    assert code == 3 and rec.inspect(DataKey(ex), led).code is None              # stays open: nothing to apply while they differ
    ex.pos[PC]["yes"] -= 1
    assert recover(ex, led)["proof"]["proven"] and shown(ex, led)[0] == 0        # the position agrees now: the proof is stored by its own apply
    # and on the ordinary path: execute itself halts on a mismatch
    (tmp_path / "b").mkdir()
    ex2, led2, fees2, _ = rig(tmp_path / "b")
    assert prodread.read_check(ex2, led2, fees2, account="acct", ticker=PC, sleep=lambda s: None)["passed"]
    p = prodcheck.preview(ex2, led2, fees2, ticker=PC, side="yes", count="1", limit="0.15", account="acct")
    real = ex2.get_position
    ex2.get_position = lambda t: real(t) + 1 if ex2.create_calls else real(t)
    r = prodcheck.execute(ex2, led2, fees2, run_id=p["run_id"], approval=p["approval_phrase"], account="acct",
                          stop_file=str(tmp_path / "STOP"))
    assert r["fill_confirmed"] and r["position_reconciled"] is False and "position" in led2.halted()
    assert not prodcheck.stage_b_passed(led2)


def test_an_open_reconciled_position_in_the_unrelated_market_does_not_block_the_pilot(tmp_path):
    ex, led, _, _, _ = attempt(tmp_path)
    assert ex.get_position(PC) == 1 and PC not in ex.settled                     # held, open, to settlement
    assert prodcheck.stage_b_passed(led)
    control = L.Ledger(str(tmp_path / "control.db"))
    assert not any(b.startswith("stage B") for b in pilot.gates(control, str(tmp_path), stage_b_passed=True))


# ------------------------------------------------------------------------------------------- the evidence it reads
def test_an_archived_order_and_its_fills_are_found_and_a_record_in_both_tiers_counts_once(tmp_path):
    for keep_live in (False, True):
        d = tmp_path / str(keep_live)
        d.mkdir()
        ex, led, _, _, _ = attempt(d, fault="lost_ack")
        i = only(led)
        ex.archive(ex.by_client[i["client_order_id"]], keep_live=keep_live)
        ex._fills.append(Fill("OTHER-F", "OTHER-O", PC, "yes", D("1"), D("0.10"), D("0.01"), 0))   # another order's fill,
        ex.archived["OTHER-F"] = False                                                         # archived (no order filter there)
        out = recover(ex, led)
        assert out["intents"][0]["now"] == L.FILLED and out["intents"][0]["tier"] == ("live" if keep_live else "archive")
        assert len(led.fills()) == 1 and out["intents"][0]["archive_cutoff"]["orders_updated_ts"] is not None
        assert ("orders", PC, True) in ex.record_reads and ("fills", PC, None, True) in ex.record_reads


@pytest.mark.parametrize("what, change", [
    ("a fill above the limit", lambda k, r: dict(r, yes_price_dollars="0.2000", no_price_dollars="0.8000") if k == "fill" else r),
    ("another subaccount", lambda k, r: dict(r, subaccount_number=1) if k == "order" else r),
    ("another price", lambda k, r: dict(r, yes_price_dollars="0.1400") if k == "order" else r),
    ("another side", lambda k, r: dict(r, outcome_side="no", book_side="ask") if k == "order" else r),
    ("another size", lambda k, r: dict(r, initial_count_fp="2") if k == "order" else r),
    ("fees below its fills' fees", lambda k, r: dict(r, taker_fees_dollars="0.0050") if k == "order" else r),
    ("a cost that differs", lambda k, r: dict(r, taker_fill_cost_dollars="0.1100") if k == "order" else r),
    ("more fills than filled", lambda k, r: dict(r, count_fp="2") if k == "fill" else r),
])
def test_records_that_contradict_the_intent_are_shown_as_that_and_leave_the_order_unresolved(tmp_path, what, change):
    ex, led, _, _, _ = attempt(tmp_path, fault="lost_ack")
    i, before = only(led), sbr.digest(led)
    ex.record_hook = change
    code, note = shown(ex, led)
    assert code == 1 and note.startswith("CONTRADICTION: "), (what, note)
    with pytest.raises(rec.Refused, match="finds nothing to apply"):
        rec.apply(DataKey(ex), led, plan="0" * 12, by="The Owner")
    assert sbr.digest(led) == before and led.intent(i["intent_id"])["charged"] == i["reserved"] and led.fills() == [] and rec.proof(led) is None
    assert led.halted() and ex.create_calls == 1                                 # halted since the answer was lost


def test_another_user_id_than_the_pinned_one_is_a_contradiction(tmp_path):
    ex, led, _, _, _ = attempt(tmp_path, fault="lost_ack")
    led.set_meta("exchange_user_id", "the-owners-user-id")
    code, note = shown(ex, led)                                                  # the mock reports "mock-user"
    assert code == 1 and "user id" in note and only(led)["status"] == L.UNKNOWN


def test_two_orders_with_its_client_id_or_a_live_list_that_disagrees_with_the_archive_are_contradictions(tmp_path):
    ex, led, _, _, _ = attempt(tmp_path, fault="lost_ack")
    i = only(led)
    oid = ex.by_client[i["client_order_id"]]
    o = ex.orders[oid]
    ex.orders["MOCK-OTHER"] = o.__class__("MOCK-OTHER", o.client_order_id, o.ticker, o.status, o.count, o.filled, o.user_id)
    ex.terms["MOCK-OTHER"] = dict(ex.terms[oid])
    code, note = shown(ex, led)
    assert code == 1 and "more than one order carries" in note and only(led)["status"] == L.UNKNOWN
    (tmp_path / "b").mkdir()
    ex2, led2, _, _, _ = attempt(tmp_path / "b", fault="lost_ack")
    ex2.archive(ex2.by_client[only(led2)["client_order_id"]], keep_live=True)
    ex2.record_hook = lambda k, r: dict(r, fill_count_fp="0") if k == "order" and ex2.record_reads[-1][2] else r
    code, note = shown(ex2, led2)
    assert code == 1 and "differs between the live list and the archive" in note


def test_a_fill_the_record_holds_must_be_the_exchanges(tmp_path):
    ex, led, _, _, _ = attempt(tmp_path, fault="lost_ack")
    i = only(led)
    led.add_fill(dict(fill_id="MADE-UP", order_id=ex.by_client[i["client_order_id"]], intent_id=i["intent_id"], ticker=PC,
                      side="yes", count=D("1"), price=D("0.10"), fee=D("0.01"), ts=None, raw=None))
    code, note = shown(ex, led)
    assert code == 1 and "which the exchange does not show" in note and only(led)["status"] == L.UNKNOWN


def test_missing_fields_change_nothing(tmp_path):
    ex, led, _, _, _ = attempt(tmp_path, fault="lost_ack")
    halt = led.halted()
    ex.record_hook = lambda k, r: {x: v for x, v in r.items() if x != "fee_cost"} if k == "fill" else r
    out = recover(ex, led)
    assert "no fee_cost" in out["intents"][0]["note"] and led.halted() == halt and only(led)["status"] == L.UNKNOWN


def test_against_the_strict_stand_in_the_data_key_alone_reads_the_documented_records(tmp_path):
    from test_execution_binding import WHO, World
    w = World(tmp_path)
    assert w.stage_a()["passed"]
    w.k.lose_ack_after_create = True                                 # made at the exchange; its answer lost
    assert w.execute(w.preview(count="2"))["status"] == L.UNKNOWN
    w.k.lose_ack_after_create = False
    documented = ["/historical/cutoff", "/portfolio/orders", "/historical/orders", "/portfolio/fills", "/historical/fills", "/portfolio/settlements",
                  "/portfolio/positions"]

    def reads(n):
        got = [(WHO.get(k, k), m, p, q) for k, m, p, q, _b, _s in w.k.log[n:]]
        assert {(who, m) for who, m, _p, _q in got} == {("data", "GET")}          # the data key, reads only
        assert [p for _w, _m, p, _q in got] == documented and all(q.get("subaccount") == "0" for _w, _m, p, q in got if p != "/historical/cutoff")
    n = len(w.k.log)
    look = rec.inspect(w.api.data, w.led)
    reads(n)
    n = len(w.k.log)
    done, now = rec.apply(w.api.data, w.led, plan=look.code, by="The Owner")     # reads it all again, once, and then writes
    reads(n)
    out = rec.report(w.led, now, done)
    assert out["intents"][0]["now"] == L.FILLED and out["proof"]["proven"] and out["account"]["how"].startswith("the data key")
    row = only(w.led)
    assert D(row["filled_count"]) == 2 and D(row["actual_cost"]) == D("0.20") and D(row["actual_fee"]) == D("0.02")
    assert [m for _k, m, *_ in w.k.log].count("POST") == 1


# ------------------------------------------------------------------------------------------- which key, which account
def test_another_data_key_must_show_the_attempts_execution_key_or_nothing_is_read(tmp_path):
    ex, led, _, _, _ = attempt(tmp_path, fault="lost_ack")
    stranger = DataKey(ex, key_id="someone-elses-data-key")
    with pytest.raises(rec.Refused, match="may read another account"):
        rec.inspect(stranger, led)
    assert stranger.calls == ["list_api_keys"]                                   # only its own key list was read
    ex.api_keys.append({"api_key_id": "someone-elses-data-key", "name": "kt-data-2", "scopes": ["read"]})
    out = recover(ex, led, key_id="someone-elses-data-key")                      # a new data key of the same account
    assert out["account"]["how"].startswith("a new data key") and out["intents"][0]["now"] == L.FILLED


def test_the_execution_key_is_never_used_for_recovery(tmp_path):
    ex, led, _, _, _ = attempt(tmp_path, fault="lost_ack")
    with pytest.raises(rec.Refused, match="data key only"):
        rec.inspect(ex, led)                                                     # the mock as the execution key's client
    assert only(led)["status"] == L.UNKNOWN


# ------------------------------------------------------------------------------------------- the live client's paging
def paged_client(pages, calls):
    def transport(method, host, path, headers, body):
        calls.append((method, path, headers["KALSHI-ACCESS-KEY"]))
        route = path.split("?")[0].removeprefix("/trade-api/v2")
        q = dict(x.split("=", 1) for x in path.split("?", 1)[1].split("&")) if "?" in path else {}
        answer = pages[route][q.get("cursor", "")]
        return (answer if isinstance(answer, tuple) else (200, json.dumps(answer).encode()))
    return kc.KalshiClient("prod", "prod-key-ddd-sub0", "data-kid", lambda m: "sig", transport=transport,
                           clock=lambda: 1_900_000_000.0, key_role=keyscope.DATA)


def test_the_live_client_reads_every_page_to_the_empty_cursor_with_the_data_key(tmp_path):
    calls = []
    c = paged_client({"/portfolio/orders": {"": {"orders": [{"order_id": "a"}], "cursor": "p2"},
                                            "p2": {"orders": [{"order_id": "b"}], "cursor": "p3"},
                                            "p3": {"orders": [], "cursor": ""}},
                      "/historical/orders": {"": {"orders": [{"order_id": "c"}], "cursor": ""}},
                      "/historical/fills": {"": {"fills": [], "cursor": None}},
                      "/historical/cutoff": {"": {"orders_updated_ts": "2026-12-20T00:00:00Z", "trades_created_ts": "2026-12-20T00:00:00Z"}}},
                     calls)
    assert [o["order_id"] for o in c.order_records(PC)] == ["a", "b"]
    assert [o["order_id"] for o in c.order_records(PC, historical=True)] == ["c"]
    assert c.fill_records(ticker=PC, historical=True) == []
    assert c.historical_cutoff()["orders_updated_ts"] == "2026-12-20T00:00:00Z"
    assert all(m == "GET" and k == "data-kid" for m, _, k in calls)
    assert all("subaccount=0" in p for _, p, _ in calls if "cutoff" not in p) and all("order_id" not in p for _, p, _ in calls)


@pytest.mark.parametrize("bad, why", [
    ({"": {"orders": []}}, "no cursor"),                                         # the cursor is a required field
    ({"": {"orders": [{"order_id": "a"}], "cursor": "x"}, "x": {"orders": [], "cursor": "x"}}, "repeated"),
    ({"": (404, b"{}")}, "HTTP 404"),                                            # not an empty list here
    ({"": (429, b"{}")}, "rate limited"),
    ({"": (200, b"not json")}, "not JSON"),
    ({"": {"orders": {"a": 1}, "cursor": ""}}, "no orders list"),
])
def test_a_page_that_is_not_one_is_an_error_never_an_end(tmp_path, bad, why):
    c = paged_client({"/portfolio/orders": bad}, [])
    with pytest.raises((ExchangeError, RateLimited), match=why):
        c.order_records(PC)


def test_the_live_client_routes_the_records_to_the_data_key_and_refuses_them_on_the_execution_key():
    calls = []
    routes = {"/portfolio/orders": {"orders": [], "cursor": ""}}

    def transport(method, host, path, headers, body):
        calls.append(headers["KALSHI-ACCESS-KEY"])
        return 200, json.dumps(routes[path.split("?")[0].removeprefix("/trade-api/v2")]).encode()
    mk = lambda kid, role: kc.KalshiClient("prod", f"prod-key-{kid}-sub0", kid, lambda m: "sig", transport=transport,  # noqa: E731
                                           clock=lambda: 1.0, key_role=role, data_key_id="data-kid" if role == "execution" else None)
    two = kc.TwoKeyClient(mk("data-kid", "data"), mk("kid", "execution"))
    assert two.order_records(PC) == [] and calls == ["data-kid"]
    with pytest.raises(PermitError, match="data key's to sign"):
        two.execution.order_records(PC)


# ------------------------------------------------------------------------------------------- the command
@pytest.fixture
def srv(tmp_path, monkeypatch):
    s = Server(tmp_path, monkeypatch)
    roles = []

    def connect(env, repo_root=None, subaccount=0, role="data", **kw):
        roles.append(role)
        return DataKey(s.ex) if role == "data" else s.ex
    monkeypatch.setattr(kc, "connect", connect)
    s.roles = roles
    return s


def lost_ack_on_record(srv):
    assert srv.stage_a("kt")[0] == 0
    srv.unstop()
    srv.ex.inject.append("lost_ack")
    rc, out = srv.stage_b("kt")
    assert rc == 3 and "HOW THIS ORDER ENDED IS NOT PROVEN YET" in out, out         # not a success: the outcome is open
    (srv.old_dir / "STOP").write_text("")                                       # the owner set STOP again at once


def test_recover_runs_with_stop_set_and_stage_b_switched_off_on_the_data_key_only(srv):
    lost_ack_on_record(srv)
    srv.cfg.write_text(srv.cfg.read_text().replace("[prodcheck]\nenabled = true", "[prodcheck]\nenabled = false"))
    del srv.roles[:]

    def files():                                                               # the record, and what SQLite has yet to write into it: byte for byte
        wal = srv.old_dir / "prodcheck.db-wal"                                 # (a reader may make this one, empty)
        return srv.old_db.read_bytes(), wal.read_bytes() if wal.exists() else b""

    def content():
        led = L.Ledger(str(srv.old_db), readonly=True)
        try:
            return sbr.digest(led)
        finally:
            led.close()
    gc.collect()                                                               # the earlier commands' connections: each is its own process on the server
    before = files()
    srv.ex.hide_orders_for = 2                                                 # neither list shows it yet
    rc, out, _ = srv.run("kt", "prodcheck", "recover")
    assert rc == 3 and "there is nothing to apply" in out and "Still unresolved" in out and "An order whose outcome is not proven" in out
    assert srv.ex.hide_orders_for == 0 and "--apply" not in out and files() == before
    rc, out, err = srv.run("kt", "prodcheck", "recover")
    r = json.loads(out[out.index("{"):out.rindex("}") + 1])
    assert rc == 3 and r["intents"][0]["now"] == L.UNKNOWN and r["to_apply"][0].startswith("UNKNOWN -> FILLED") and "NOTHING WAS CHANGED" in out, err
    assert f"kt prodcheck recover --apply --plan {r['plan']} --by" in out and "Still unresolved" not in out and files() == before
    held = content()
    for given in (["--apply"], ["--plan", r["plan"]], ["--apply", "--plan", r["plan"]], ["--apply", "--by", "The Owner"]):
        rc, out, _ = srv.run("kt", "prodcheck", "recover", *given)
        assert rc == 2 and "all three are given" in out
    rc, out, _ = srv.run("kt", "prodcheck", "recover", "--apply", "--plan", "0" * 12, "--by", "The Owner")
    assert rc == 2 and "another plan than the one you named" in out and content() == held
    rc, out, err = srv.run("kt", "prodcheck", "recover", "--apply", "--plan", r["plan"], "--by", "The Owner")
    assert rc == 0, err
    r = json.loads(out[out.index("{"):out.rindex("}") + 1])
    assert r["intents"][0]["now"] == L.FILLED and r["proof"]["proven"] and r["halted"] and r["stage_b_passed"] is False
    assert "Nothing clears it but you" in out and "No second Stage B attempt is authorized" in out
    assert set(srv.roles) == {"data"} and srv.ex.create_calls == 1 and (srv.old_dir / "STOP").exists()
    rc, out, _ = srv.run("kt", "prodcheck", "recover")                          # afterwards: final, and the exchange agrees
    assert rc == 0 and "there is nothing to apply" in out
    assert not cli.needs_execution_settings(cli.parser().parse_args(["--config", "x", "prodcheck", "recover"]))


def test_recover_refuses_without_production_reads_a_record_or_the_writer_lock(srv):
    rc, out, _ = srv.run("kt", "prodcheck", "recover")
    assert rc == 2 and "there is no Stage B record" in out and not srv.old_db.exists()       # never made
    lost_ack_on_record(srv)
    held = L.Ledger(str(srv.old_db), writer=True)
    try:
        for given in ([], ["--apply", "--plan", "0" * 12, "--by", "The Owner"]):
            rc, out, _ = srv.run("kt", "prodcheck", "recover", *given)
            assert rc == 2 and "writer lock" in out
    finally:
        held.close()
    srv.cfg.write_text(srv.cfg.read_text().replace("[production]\nread_enabled = true", "[production]\nread_enabled = false"))
    rc, out, _ = srv.run("kt", "prodcheck", "recover")
    assert rc == 2 and "production reads are disabled" in out


def statement(srv, filled="0", **change):
    """`kt resolve-unknown` for Stage B's one order, with Kalshi's words as made up here."""
    led = L.Ledger(str(srv.old_db), readonly=True)
    i = only(led)
    led.close()
    given = {"--filled": filled, "--answered-at": dt.datetime.now(dt.timezone.utc).isoformat(),
             "--statement": f"Kalshi support, made-up ticket 4711, on order {i['client_order_id']}: {filled} contracts of it were filled."} | change
    return ["resolve-unknown", "--db", str(srv.old_db), "--intent", i["intent_id"], *[x for kv in given.items() for x in kv]]


def test_a_statement_waits_for_the_process_that_holds_the_record_and_a_zero_is_shown_with_its_warning(srv):
    """While another process holds the record's writer lock, the order in it may be that process's own: nothing is looked
    at, no key is loaded. And Kalshi not finding an order is no count of zero: the plan says so before it can be used."""
    lost_ack_on_record(srv)
    srv.ex.hide_orders_for = 10**6
    held, n = L.Ledger(str(srv.old_db), writer=True), len(srv.roles)
    try:
        for more in ([], ["--apply", "--plan", "0" * 12, "--by", "The Owner"]):
            rc, out, err = srv.run("kt", *statement(srv), *more)
            assert rc == 2 and "lock" in err and len(srv.roles) == n and "NOTHING WAS RECORDED" not in out, (out, err)
    finally:
        held.close()
    rc, out, err = srv.run("kt", *statement(srv))
    assert rc == 0 and "READ THIS FIRST" in out and "is not a count" in out and "NOTHING WAS RECORDED" in out, err
    assert "READ THIS FIRST" not in srv.run("kt", *statement(srv, "1"))[1]
    srv.ex.hide_orders_for = 0


@pytest.mark.parametrize("error", [ExchangeError("read /portfolio/orders/x returned HTTP 503"), RateLimited("rate limited on read")])
def test_a_read_that_fails_right_after_the_answer_still_leaves_a_receipt_and_a_halted_record(srv, error):
    """The exchange took the order and the first look at its records failed. The command ends with exit 3 and its receipt,
    not with an error alone. (Until this version there was no receipt, and the record was not halted.)"""
    assert srv.stage_a("kt")[0] == 0
    srv.unstop()
    rc, p = srv.preview("kt")
    assert rc == 0, p
    real = srv.ex.get_order
    srv.ex.get_order = lambda oid: (_ for _ in ()).throw(error)
    rc, out, err = srv.execute("kt", p["approval_phrase"])
    srv.ex.get_order = real
    assert rc == 3 and "RECEIPT" in out and "HOW THIS ORDER ENDED IS NOT PROVEN YET" in out and '"submitted": true' in out, err
    led = L.Ledger(str(srv.old_db), readonly=True)
    i = only(led)
    assert (i["status"], i["charged"]) == (L.ACKED, i["reserved"]) and led.acknowledged_fill(i["intent_id"]) == 1 and led.halted() and srv.ex.create_calls == 1
    led.close()


def test_status_by_order_id_with_stage_b_switched_off_never_prints_a_zero_as_the_outcome(srv):
    """Stage B is off, so `prodcheck status` reads the exchange alone, and its lists are behind the order."""
    lost_ack_on_record(srv)
    oid = next(iter(srv.ex.orders))
    srv.cfg.write_text(srv.cfg.read_text().replace("[prodcheck]\nenabled = true", "[prodcheck]\nenabled = false"))
    real = srv.ex.get_order
    srv.ex.get_order, srv.ex.get_fills = (lambda o: dataclasses.replace(real(o), status="canceled", filled=D(0))), (lambda **k: ([], None))
    rc, out, err = srv.run("kt", "prodcheck", "status", "--order-id", oid)
    f = json.loads(out)
    assert rc == 0 and (f["filled"], f["cost"], f["fee"], f["net_pnl"]) == (None,) * 4 and f["listed_now"]["filled"] == "0", err
    assert "this machine's own record of the order was not used" in f["source"] and "The outcome is not stated" in f["note"]


def test_after_the_migration_recover_runs_as_the_sender_on_the_record_only(srv):
    assert srv.migrate("apply").returncode == 0
    srv.configure_sender()
    assert srv.stage_a("kt-exec")[0] == 0
    srv.unstop()
    srv.ex.inject.append("lost_ack")
    rc, out = srv.stage_b("kt-exec")
    assert rc == 3 and "RECEIPT" in out, out
    rc, out, err = srv.run("kt-exec", "prodcheck", "recover")
    r = json.loads(out[out.index("{"):out.rindex("}") + 1])
    assert rc == 3 and f"sudo kt-exec-run prodcheck recover --apply --plan {r['plan']}" in out, err
    rc, out, err = srv.run("kt-exec", "prodcheck", "recover", "--apply", "--plan", r["plan"], "--by", "The Owner")
    assert rc == 0, err
    assert '"now": "FILLED"' in out
    rc, out, err = srv.run("kt", "prodcheck", "recover")                          # the superseded ledger: no record there
    assert rc == 2 and "REFUSED" in out + err and srv.ex.create_calls == 1


# ------------------------------------------------------------------------------------------- Prompt 16: the edge cases
def test_a_temporary_404_after_the_acknowledgement_blocks_and_is_settled_later_without_a_second_write(tmp_path):
    """GET /portfolio/orders/{order_id} "can briefly return 404 not_found or its previous state" (the API reference; the
    live client turns a 404 into None). The engine's reads after the acknowledgement all 404: the order stays ACKED,
    its reservation held, the record halted. The recovery leaves it so while the order is in neither list, and settles it
    once it is listed. One write in all."""
    ex, led, _, clock, _ = attempt(tmp_path, before=records_late)
    i = only(led)
    assert i["status"] == L.ACKED and i["order_id"] and "acknowledged but not reconciled" in led.halted()
    assert D(i["charged"]) == D(i["reserved"]) and not prodcheck.stage_b_passed(led) and ex.create_calls == 1
    before = sbr.digest(led)
    for days in (0, 30):
        clock.t += days * DAY
        out = recover(ex, led)
        assert out["intents"][0]["now"] == L.ACKED and "do not show it" in out["intents"][0]["note"] and "Its own answer reported 1 filled" in out["intents"][0]["note"]
    assert sbr.digest(led) == before and led.unresolved() and rec.proof(led) is None
    ex.hide_orders_for = 0
    assert recover(ex, led)["intents"][0]["now"] == L.FILLED and ex.create_calls == 1


def test_records_that_show_less_than_the_orders_own_answer_reported_settle_nothing(tmp_path):
    """The reads are served by another host than the order. Here the order filled and its own answer said so; every read
    after it shows the order terminal with nothing filled and lists no fill. Neither the engine's reads nor recovery
    settle it as a zero fill: it stays acknowledged, its reservation held, the record halted, until the records show
    what the answer reported. One write in all. (The answer alone never establishes the fill either.)"""
    behind = {"on": False}

    def answer_with_its_count(ex):
        create, get_order, get_fills = ex.create_order, ex.get_order, ex.get_fills

        def created(req, **kw):
            ack = create(req, **kw)
            behind["on"] = True
            return OrderAck(ack.order_id, ack.exchange_ts, {"order_id": ack.order_id, "fill_count": "1.00", "remaining_count": "0.00"})

        def order(order_id):
            o = get_order(order_id)
            return dataclasses.replace(o, status="canceled", filled=D(0)) if behind["on"] and o is not None else o
        ex.create_order, ex.get_order = created, order
        ex.get_fills = lambda **kw: ([], None) if behind["on"] else get_fills(**kw)
        ex.record_hook = lambda kind, raw: raw if not behind["on"] else (None if kind == "fill" else dict(
            raw, status="canceled", fill_count_fp="0.00", taker_fees_dollars="0", taker_fill_cost_dollars="0"))
    ex, led, _, _, r = attempt(tmp_path, before=answer_with_its_count)
    i = only(led)
    assert i["status"] == L.ACKED and "acknowledged but not reconciled" in led.halted()        # not ZERO_FILL
    assert D(i["charged"]) == D(i["reserved"]) and led.acknowledged_fill(i["intent_id"]) == 1
    assert not r["fill_confirmed"] and not prodcheck.stage_b_passed(led) and ex.create_calls == 1
    assert {(x["acknowledged"], x["recorded"]) for x in journal(led, "records_behind_the_acknowledgment")} == {("1.00", "0")}
    before = sbr.digest(led)
    x = recover(ex, led)["intents"][0]
    assert x["now"] == L.ACKED and "its own answer reported 1.00 filled, and the exchange's records show 0: they are behind it" in x["note"]
    assert sbr.digest(led) == before and led.fills() == [] and rec.proof(led) is None
    behind["on"] = False                                               # the records catch up
    x = recover(ex, led)["intents"][0]
    i = only(led)
    assert x["now"] == L.FILLED and D(i["filled_count"]) == 1 and D(i["charged"]) < D(i["reserved"]) and ex.create_calls == 1


@pytest.mark.parametrize("settled", ["yes", "no"])
def test_a_settlement_listed_beside_records_that_show_nothing_filled_means_that_they_are_behind(tmp_path, settled):
    """The market settled while the records still hide the fill. A contract that lost pays nothing, as no fill does; that a
    settlement is listed at all says that something was held. Nothing is booked until the records show it."""
    ex, led, _, clock, _ = attempt(tmp_path, fault="lost_ack")
    before = sbr.digest(led)
    ex.record_hook = behind
    clock.t += DAY
    ex.settle(PC, settled)
    code, note = shown(ex, led)
    assert code == 3 and "the market's settlement is listed" in note and "they are behind" in note and sbr.digest(led) == before
    ex.record_hook = None                                              # the records catch up
    out = recover(ex, led)
    assert out["intents"][0]["now"] == L.FILLED and D(only(led)["filled_count"]) == 1 and ex.create_calls == 1 and out["settlements"] == [PC]
    assert out["proof"]["proven"] is False and led.halted()            # settled first: the proof is the owner's to judge


@pytest.mark.parametrize("stored", [0, 1, 2])
def test_fills_already_stored_before_the_order_was_final_are_counted_once(tmp_path, stored):
    """This engine stores an order's fills with its final outcome and not before. Up to dd6af04 it stored each as it read
    it, so a record may hold one or both of two fills beside an order that is still open: they are the same fills, once."""
    ex, led, _, _, r = attempt(tmp_path, before=records_late, book=((D("0.10"), D("0.40")), (D("0.11"), D("0.30"))))
    i = only(led)
    assert i["status"] == L.ACKED and not led.fills() and "acknowledged but not reconciled" in led.halted() and not r["fill_confirmed"]
    for f in ex._fills[:stored]:
        led.add_fill(dict(fill_id=f.fill_id, order_id=f.order_id, intent_id=i["intent_id"], ticker=PC, side="yes", count=f.count, price=f.price,
                          fee=f.fee, ts=f.ts, raw=None))
    ex.hide_orders_for = 0
    out = recover(ex, led)
    assert out["intents"][0]["now"] == L.PARTIAL, out["intents"][0]
    i = only(led)
    assert D(i["filled_count"]) == D("0.70") and len(led.fills()) == 2 and D(i["charged"]) == D(i["actual_cost"]) + D(i["actual_fee"])
    assert out["proof"]["proven"] and led.halted() and ex.create_calls == 1       # the halt stays for the owner's review


def test_an_order_called_executed_with_nothing_filled_is_not_a_zero_fill(tmp_path):
    ex, led, _, clock, _ = attempt(tmp_path, fault="lost_ack", limit="0.05")
    clock.t += DAY
    ex.record_hook = lambda kind, raw: dict(raw, status="executed") if kind == "order" else raw
    code, note = shown(ex, led)
    assert code == 3 and "executed and shows nothing filled" in note
    ex.record_hook = None
    code, note = shown(ex, led)                                         # cancelled, with nothing filled: no better without its answer
    assert code == 3 and "this proves nothing yet" in note


@pytest.mark.parametrize("state", ["pending", "resting"])
def test_a_stale_state_changes_nothing_and_adds_no_halt(tmp_path, state):
    """The other stale answer: the order's previous state. An immediate-or-cancel order never stays pending or resting,
    so either is a reading from before its end: open, not a contradiction."""
    ex, led, _, _, _ = attempt(tmp_path, fault="lost_ack")
    i, halts, before = only(led), len(journal(led, "halt")), sbr.digest(led)
    ex.record_hook = lambda k, r: dict(r, status=state, fill_count_fp="0", taker_fees_dollars="0",
                                       taker_fill_cost_dollars="0") if k == "order" else r
    code, note = shown(ex, led)
    assert code == 3 and f"the exchange still shows it {state}" in note
    assert sbr.digest(led) == before and len(journal(led, "halt")) == halts and led.fills() == []
    ex.record_hook = None
    assert recover(ex, led)["intents"][0]["now"] == L.FILLED and ex.create_calls == 1 and only(led)["intent_id"] == i["intent_id"]


def test_a_partial_fill_published_in_two_parts_is_settled_once_both_are_listed_and_never_resent(tmp_path):
    """Two levels of the book fill 0.40 and 0.30 of one contract; the rest is canceled. The second fill is published
    later: until it is listed, the order's filled count is not met and nothing is stored."""
    ex, led, _, _, _ = attempt(tmp_path, before=records_late, book=((D("0.10"), D("0.40")), (D("0.11"), D("0.30"))))
    ex.hide_orders_for = 0
    i = only(led)
    ex.record_hook = lambda kind, raw: None if kind == "fill" and raw["yes_price_dollars"] == "0.11" else raw
    code, note = shown(ex, led)
    assert code == 3 and "0.40 of 0.70: not yet complete" in note
    assert led.fills() == [] and led.intent(i["intent_id"])["charged"] == i["reserved"]
    ex.record_hook = None
    x = recover(ex, led)["intents"][0]
    assert x["now"] == L.PARTIAL and D(x["filled"]) == D("0.70") and len(led.fills()) == 2 and ex.create_calls == 1
    assert recover(ex, led)["intents"][0]["note"] == "settled in the record, and the exchange agrees" and ex.create_calls == 1


@pytest.mark.parametrize("order_archived, fills_archived", [(True, False), (False, True)])
def test_orders_and_fills_have_their_own_archive_cutoffs_and_both_tiers_are_always_read(tmp_path, order_archived, fills_archived):
    """Kalshi archives each kind by its own cutoff (`orders_updated_ts` for orders, `trades_created_ts` for fills, RFC
    3339 times): the order can be in the archive while its fills are live, or the other way round. Recovery never
    decides by the cutoff (it is reported only): it reads both tiers of both kinds, every time."""
    ex, led, _, _, _ = attempt(tmp_path, fault="lost_ack")
    i = only(led)
    oid = ex.by_client[i["client_order_id"]]
    ex.archive(oid, order=order_archived, fills=fills_archived)
    x = recover(ex, led)["intents"][0]
    assert x["now"] == L.FILLED and x["tier"] == ("archive" if order_archived else "live") and len(led.fills()) == 1
    cut = x["archive_cutoff"]
    assert (cut["orders_updated_ts"] is not None, cut["trades_created_ts"] is not None) == (order_archived, fills_archived)
    assert all(v.endswith("Z") and "T" in v for v in cut.values() if v is not None)
    assert {("orders", PC, False), ("orders", PC, True), ("fills", PC, oid, False), ("fills", PC, None, True)} <= set(ex.record_reads)


def _documented_fee(count, price, precision, acc):
    """The fee rounding page, written out again here: the trade fee rounded up to $0.000001, the balance change floored
    to the account's precision, the rounding kept per order and rebated in whole units, never below zero for a fill."""
    from decimal import ROUND_CEILING, ROUND_FLOOR
    trade = (D("0.07") * count * price * (1 - price)).quantize(D("0.000001"), rounding=ROUND_CEILING)
    raw = -(count * price) - trade
    aligned = (raw / precision).to_integral_value(rounding=ROUND_FLOOR) * precision
    rounding = raw - aligned
    acc += rounding
    rebate = (min(acc, trade + rounding) / precision).to_integral_value(rounding=ROUND_FLOOR) * precision
    return trade + rounding - rebate, acc - rebate


@pytest.mark.parametrize("path", ["the engine's own read", "recovery after a lost acknowledgement"])
def test_fee_rounding_on_a_fragmented_ioc_fill_is_reconciled_fill_by_fill(tmp_path, path):
    """One contract at a limit of 0.15 fills in three fragments (0.37 at 0.10, 0.33 at 0.11, 0.30 at 0.12). Each fill's
    fee follows the documented per-order rounding at a direct member's precision; the record keeps each fill's own
    `fee_cost`, their sum must equal the order's fee total, and it stays inside the order's fee reservation. (Production
    takes no order for a non-direct member, the next test. The engine's own arithmetic at whole cents: test_engine_safety.py.)"""
    levels, precision = ((D("0.10"), D("0.37")), (D("0.11"), D("0.33")), (D("0.12"), D("0.30"))), D("0.0001")
    clock = Clock()
    ex = MockExchange(clock=clock, precision=precision)
    ex.env = "prod"
    ex.add_market(PC, category="Climate and Weather", title="Highest temperature in NYC today?")
    ex.set_book(PC, yes_asks=list(levels))
    led = L.Ledger(str(tmp_path / "prodcheck.db"), writer=True, clock=clock)
    stage_b_on(led, tmp_path)
    fees = FeeBook([FeeSchedule("KXHIGHNY", D("0.07"), "t", "n/a", verified=True, precision=precision)], membership_confirmed=True)
    assert prodread.read_check(ex, led, fees, account="acct", ticker=PC, sleep=lambda s: None)["passed"]
    p = prodcheck.preview(ex, led, fees, ticker=PC, side="yes", count="1", limit="0.15", account="acct")
    if path.startswith("recovery"):
        ex.inject.append("lost_ack")
    prodcheck.execute(ex, led, fees, run_id=p["run_id"], approval=p["approval_phrase"], account="acct",
                      stop_file=str(tmp_path / "STOP"))
    if path.startswith("recovery"):
        assert only(led)["status"] == L.UNKNOWN
        recover(ex, led)
    i = only(led)
    want, acc = [], D("0")
    for price, size in levels:
        fee, acc = _documented_fee(size, price, precision, acc)
        want.append(fee)
    got = [D(f["fee"]) for f in sorted(led.fills(), key=lambda f: D(f["price"]))]
    assert i["status"] == L.FILLED and got == want and D(i["actual_fee"]) == sum(want) and ex.create_calls == 1
    assert D(i["actual_cost"]) == sum(s * px for px, s in levels) and D(i["charged"]) == D(i["actual_cost"]) + D(i["actual_fee"])
    assert D(i["actual_fee"]) <= D(i["fee_ceiling"]) and D(i["charged"]) <= D(i["reserved"]) <= prodcheck.HARD_CEILING
    cash_out = D(i["actual_cost"]) + D(i["actual_fee"])
    assert all(((-(s * px) - f) / precision) % 1 == 0 for (px, s), f in zip(levels, want))   # each balance change is whole units
    assert cash_out == D("0.1162")


def test_no_attempt_is_made_for_a_non_direct_member(tmp_path):
    """Its fees are rounded to whole cents. A missing fee could hide in that rounding, and the order would close without it.
    (Until this version it could be placed: 0.99 at 0.50 and 0.01 at 0.51, the second fee still missing, closed and proven.)"""
    ex, led, _, _ = rig(tmp_path)
    fees = FeeBook([FeeSchedule("KXHIGHNY", D("0.07"), "t", "n/a", verified=True)], membership="non_direct", membership_confirmed=True)
    assert prodread.read_check(ex, led, fees, account="acct", ticker=PC, sleep=lambda s: None)["passed"]
    with pytest.raises(FeeScheduleMissing, match="no order is placed for a non-direct member"):
        prodcheck.preview(ex, led, fees, ticker=PC, side="yes", count="1", limit="0.15", account="acct")
    assert led.intents() == [] and ex.create_calls == 0 and not led.db.execute("SELECT 1 FROM authorizations").fetchall()


def test_an_order_whose_fee_total_differs_from_its_fragmented_fills_is_a_contradiction(tmp_path):
    """If the order's fee total were figured as one fill (the model fee of the whole contract), it would not equal the
    sum of its fills' fees. Neither figure is chosen: the order stays unresolved."""
    ex, led, _, _, _ = attempt(tmp_path, fault="lost_ack",
                               book=((D("0.10"), D("0.37")), (D("0.11"), D("0.33")), (D("0.12"), D("0.30"))))
    i = only(led)
    ex.record_hook = lambda k, r: dict(r, taker_fees_dollars="0.0089") if k == "order" else r
    code, note = shown(ex, led)
    assert code == 1 and "reports fees of 0.0089" in note
    assert led.intent(i["intent_id"])["charged"] == i["reserved"] and led.fills() == [] and rec.proof(led) is None


def fees_as(order, fill):
    """Every read, the engine's and the recovery's, shows the order with a fee total of `order` and each fill with `fill`."""
    def before(ex):
        get_order, get_fills = type(ex).get_order.__get__(ex), type(ex).get_fills.__get__(ex)

        def shown_fills(**k):
            page, cursor = get_fills(**k)
            return [dataclasses.replace(f, fee=D(fill)) for f in page], cursor
        ex.get_order, ex.get_fills = (lambda oid: (o := get_order(oid)) and dataclasses.replace(o, fees=D(order))), shown_fills
        ex.record_hook = lambda k, r: dict(r, **({"fee_cost": fill} if k == "fill" else {"taker_fees_dollars": order}))
    return before


@pytest.mark.parametrize("path", ["the attempt itself", "recovery after a lost acknowledgement"])
@pytest.mark.parametrize("order,fill", [("0.008925", "0.0090"), ("0.0090", "0.008925")])
def test_a_normal_fill_is_closed_and_proven_whichever_record_shows_its_fee_before_rounding(tmp_path, order, fill, path):
    """One contract at 0.15: a fee of 0.008925, rounded to 0.0090 at a direct member's $0.0001. Kalshi does not say which
    record shows which. The attempt is closed and proven either way, its budget charged the larger figure, and the
    proof's own later checks agree. (Until this version it stayed open for good, and the one attempt was lost.)"""
    lost = path.startswith("recovery")
    ex, led, _, _, r = attempt(tmp_path, book=((D("0.15"), D("5")),), fault="lost_ack" if lost else None, before=fees_as(order, fill))
    if lost:
        assert recover(ex, led)["proof"]["proven"]
        led.clear_halt("the owner, after reviewing the recovery")
    else:
        assert r["fill_confirmed"] and r["position_reconciled"] and r["stage_b_proof"]["proven"]
    i = only(led)
    assert (i["status"], D(i["actual_cost"]), D(i["actual_fee"]), D(i["charged"])) == (L.FILLED, D("0.15"), D(fill), D("0.1590"))
    assert prodcheck.stage_b_passed(led) and rec.recheck(DataKey(ex), led, by="test")["verdict"] == "valid" and shown(ex, led)[0] == 0
    alone = prodcheck.follow_up_exchange_only(DataKey(ex), i["order_id"])
    assert (alone["filled"], alone["cost"], alone["fee"]) == ("1", "0.15", fill)
    ex.settle(PC, "yes")
    settlement_fee(ex, order)                                                  # the settlement's own fee, either figure of the two
    assert rec.recheck(DataKey(ex), led, by="test")["verdict"] == "valid" and prodcheck.stage_b_passed(led)
    fees_as("0.0190", fill)(ex)                                                # further apart than any rounding: that is a contradiction still
    again = rec.recheck(DataKey(ex), led, by="test")
    assert again["verdict"] == "invalid" and "now reports fees of 0.0190" in again["material"][0] and not prodcheck.stage_b_passed(led)


def settlement_fee(ex, fee):
    real = type(ex).get_settlement.__get__(ex)
    ex.get_settlement = lambda t: (st := real(t)) and dict(st, raw=dict(st["raw"], fee_cost=fee))


@pytest.mark.parametrize("order,code", [("0.0300", 3), ("0.0010", 1)])
def test_a_fee_total_that_rounding_does_not_explain_is_not_settled_by_the_markets_settlement(tmp_path, order, code):
    """Neither figure is chosen, before the market settled or after it, whatever fee its settlement reports. The order keeps
    its reservation until the two agree. The follow-up from the exchange alone states no result either."""
    ex, led, _, _, _ = attempt(tmp_path, book=((D("0.15"), D("5")),), fault="lost_ack", before=fees_as(order, "0.0090"))
    before, [oid] = sbr.digest(led), list(ex.orders)
    got, note = shown(ex, led)
    assert got == code and f"reports fees of {order}, its fills 0.0090" in note and sbr.digest(led) == before
    ex.settle(PC, "no")
    for fee in ("0.0100", "0.0090", "0.008925", "0"):
        settlement_fee(ex, fee)
        assert shown(ex, led)[0] == code and sbr.digest(led) == before, fee
        alone = prodcheck.follow_up_exchange_only(DataKey(ex), oid)
        assert (alone["filled"], alone["fee"], alone["net_pnl"]) == (None, None, None) and f"reports fees of {order}, and its listed fills 0.0090" in alone["note"]
    fees_as("0.0090", "0.0090")(ex)
    settlement_fee(ex, "0.008925")
    out = recover(ex, led)
    i = only(led)
    assert (i["status"], D(i["actual_fee"]), D(i["charged"])) == (L.FILLED, D("0.0090"), D("0.1590"))
    assert out["proof"]["proven"] is False and shown(ex, led)[0] == 0 and not prodcheck.stage_b_passed(led)


def test_a_fee_that_the_fill_and_the_settlement_both_lack_is_not_taken_as_none(tmp_path):
    """The order's own record says 0.0175; its fill shows no fee yet, and nor does the market's settlement. It stays open,
    and no P&L is stated. (Until this version it closed with a fee of 0, and the P&L was stated too high by it.)"""
    ex, led, _, _, r = attempt(tmp_path, book=((D("0.50"), D("5")),), limit="0.55", before=fees_as("0.0175", "0"))
    assert r["status"] == L.ACKED and led.halted()
    ex.settle(PC, "yes")
    settlement_fee(ex, "0.0000")
    before = sbr.digest(led)
    code, note = shown(ex, led)
    i = only(led)
    assert code == 3 and "reports fees of 0.0175, its fills 0: a fee is not on record yet" in note and sbr.digest(led) == before
    assert prodcheck.outcome(led, i["run_id"])["net_pnl"] is None and prodcheck.follow_up_exchange_only(DataKey(ex), i["order_id"])["net_pnl"] is None
    fees_as("0.0175", "0.0175")(ex)
    settlement_fee(ex, "0.0175")
    assert recover(ex, led)["intents"][0]["now"] == L.FILLED
    assert D(prodcheck.outcome(led, i["run_id"])["net_pnl"]) == D(1) - D("0.50") - D("0.0175")


def direct_member(*then):
    """The documented rounding and rebates at a direct member's balance unit (the mock's own default is a whole cent)."""
    def before(ex):
        ex.precision = finality.FEE_UNIT
        for change in then:
            change(ex)
    return before


@pytest.mark.parametrize("book", [[(D("0.50"), D("0.10"))] * 10, [(D("0.95"), D("1"))] * 4])
def test_an_attempt_filled_below_its_limit_in_small_pieces_waits_for_its_fees(tmp_path, book):
    """No record shows a fee yet. (Until this version each piece was measured by its share of the fee at the limit: with a
    limit of 0.99 it was too small to be waited for, and the attempt was closed and proven without any fee.)"""
    count = str(sum(n for _, n in book))
    ex, led, _, _, r = attempt(tmp_path, count=count, limit="0.99", book=book, before=direct_member(fees_as("0", "0")))
    before = sbr.digest(led)
    code, note = shown(ex, led)
    assert r["status"] == L.ACKED and rec.proof(led) is None and led.halted()
    assert code == 3 and "a fill of it shows no fee" in note and sbr.digest(led) == before
    del ex.get_order, ex.get_fills
    ex.record_hook = None
    out, i = recover(ex, led), only(led)
    cost, fee = sum(p * n for p, n in book), sum(f.fee for f in ex._fills)
    assert out["proof"]["proven"] and fee > 0 and (i["status"], D(i["actual_cost"]), D(i["actual_fee"])) == (L.FILLED, cost, fee)


def test_a_small_fill_that_a_rebate_leaves_without_a_fee_is_closed_and_proven_and_stays_so(tmp_path):
    """One contract with a limit of 0.20, filled as 0.99 at 0.12 for 0.0074 and 0.01 at 0.13 for nothing: the first fill's fee,
    rounded up, covers the second's $0.00008. The proof stands whichever rounding the order's own total shows later. The follow-up
    that has only the exchange to go by knows no fee rule, so it states no result, settled market or not.
    (Until this version the attempt stayed open and halted for good.)"""
    ex, led, _, _, r = attempt(tmp_path, limit="0.20", book=[(D("0.12"), D("0.99")), (D("0.13"), D("0.01"))], before=direct_member())
    i = only(led)
    assert r["stage_b_proof"]["proven"] and i["status"] == L.FILLED and [D(f["fee"]) for f in led.fills()] == [D("0.0074"), D(0)]
    assert D(i["charged"]) == D("0.1275") == D("0.1201") + sum(f.fee for f in ex._fills) and not led.halted()
    for total in ("0.007399", "0.0074"):
        ex.record_hook = lambda k, row, total=total: dict(row, taker_fees_dollars=total) if k == "order" else row
        assert shown(ex, led)[0] == 0 and rec.recheck(DataKey(ex), led, by="test")["verdict"] == "valid" and prodcheck.stage_b_passed(led)
    for settled in (False, True):
        if settled:
            ex.settle(PC, "yes")
        alone = prodcheck.follow_up_exchange_only(DataKey(ex), i["order_id"])
        assert (alone["settled"], alone["filled"], alone["net_pnl"]) == (settled, None, None) and "a fill of it shows no fee" in alone["note"]
        assert alone["listed_now"] == dict(filled="1.00", cost="0.1201", fee="0.007400")
    assert recover(ex, led)["settlements"] == [PC] and D(prodcheck.outcome(led, i["run_id"])["net_pnl"]) == 1 - D("0.1275") and prodcheck.stage_b_passed(led)


def without_the_fee_at(price):
    """Every read, the engine's and the recovery's, leaves the fee of the fill at `price` out, of the order's total too."""
    def before(ex):
        get_order, get_fills = type(ex).get_order.__get__(ex), type(ex).get_fills.__get__(ex)

        def late():
            return sum((f.fee for f in ex._fills if f.price == price), D(0))

        def shown_fills(**k):
            page, cursor = get_fills(**k)
            return [dataclasses.replace(f, fee=D(0)) if f.price == price else f for f in page], cursor
        ex.get_order, ex.get_fills = (lambda oid: (o := get_order(oid)) and dataclasses.replace(o, fees=o.fees and o.fees - late())), shown_fills
        ex.record_hook = lambda k, r: (dict(r, fee_cost="0") if k == "fill" and D(r["yes_price_dollars"]) == price else
                                       dict(r, taker_fees_dollars=str(D(r["taker_fees_dollars"]) - late())) if k == "order" else r)
    return before


@pytest.mark.parametrize("book", [[(D("0.50"), D("1"))], [(D("0.49"), D("0.40")), (D("0.50"), D("0.60"))]])
def test_a_fee_that_no_record_shows_not_even_the_settlement_is_never_taken_as_none(tmp_path, book):
    """The fill at 0.50 shows no fee, the order's own total lacks it, and so does the market's settlement: it reports what the
    other fill paid, or nothing at all. The attempt stays open and halted and no P&L is stated until the fee is on record.
    (Until this version it was closed without it, and the P&L stated $0.01 and more too high.)"""
    ex, led, _, _, r = attempt(tmp_path, limit="0.55", book=book, before=direct_member(without_the_fee_at(D("0.50"))))
    paid = [f.fee for f in ex._fills]
    ex.settle(PC, "yes")
    before, i = sbr.digest(led), only(led)
    assert r["status"] == L.ACKED and led.halted() and paid[-1] > D("0.01")
    for fee in (sum(paid[:-1]), "0"):
        settlement_fee(ex, str(fee))
        code, note = shown(ex, led)
        assert code == 3 and "a fill of it shows no fee" in note and sbr.digest(led) == before
        assert prodcheck.outcome(led, i["run_id"])["net_pnl"] is None and prodcheck.follow_up_exchange_only(DataKey(ex), i["order_id"])["net_pnl"] is None
    del ex.get_order, ex.get_fills, ex.get_settlement
    ex.record_hook = None
    assert recover(ex, led)["intents"][0]["now"] == L.FILLED and D(only(led)["actual_fee"]) == sum(paid)
    assert D(prodcheck.outcome(led, i["run_id"])["net_pnl"]) == 1 - sum(p * n for p, n in book) - sum(paid)


def test_a_least_fee_that_the_rule_does_not_miss_may_show_later_and_the_proof_stands(tmp_path):
    """0.01 at 0.98 and 0.99 at 0.99 (a limit of 0.99): fees of 0.0001 and 0.0007, and the rule makes 0.0007 of the two. Without
    the first the attempt looks complete, and is closed and proven. It shows later: what was booked stands. (Until this
    version that was a contradiction: the proof was invalidated, the record halted, and nothing could mend it.)"""
    ex, led, _, _, r = attempt(tmp_path, limit="0.99", book=[(D("0.98"), D("0.01")), (D("0.99"), D("0.99"))],
                               before=direct_member(without_the_fee_at(D("0.98"))))
    was = only(led)
    assert r["stage_b_proof"]["proven"] and [f.fee for f in ex._fills] == [D("0.0001"), D("0.0007")] and D(was["actual_fee"]) == D("0.0007")
    del ex.get_order, ex.get_fills
    ex.record_hook = None
    for settled in (False, True):
        if settled:
            ex.settle(PC, "yes")
            assert recover(ex, led)["settlements"] == [PC]
        assert shown(ex, led) == (0, "settled in the record, and the exchange agrees") and dict(only(led)) == dict(was)
        assert rec.recheck(DataKey(ex), led, by="test")["verdict"] == "valid" and prodcheck.stage_b_passed(led) and not led.halted()
    assert D(prodcheck.outcome(led, was["run_id"])["net_pnl"]) == 1 - D("0.9899") - D("0.0007")
    ex.record_hook = lambda k, raw: dict(raw, fee_cost="0.0002") if k == "fill" and D(raw["yes_price_dollars"]) == D("0.98") else raw
    again = rec.recheck(DataKey(ex), led, by="test")                       # a unit for each of its fills: no rounding explains it
    assert again["verdict"] == "invalid" and "reads differently now" in again["material"][0] and not prodcheck.stage_b_passed(led)


@pytest.mark.parametrize("each,verdict", [("0.00009", "valid"), ("0.0001", "invalid"), ("0.0009", "invalid")])
def test_small_changes_of_many_fees_are_no_rounding_once_they_add_up_to_a_unit_for_each_fill(tmp_path, each, verdict):
    """One contract in ten fills. Every fill's fee shows a little more later, and the order's own total does not. Less than
    $0.0010 in all is a rounding: what was booked stands. (At 30dc8e9 each fill was held against that limit by itself, so
    that ten times as much passed: a proof stood beside fees of 0.0275 where 0.0175 had been booked.)"""
    ex, led, _, _, r = attempt(tmp_path, limit="0.55", book=[(D("0.50"), D("0.10"))] * 10, before=direct_member())
    was, paid = only(led), sum(f.fee for f in ex._fills)
    assert r["stage_b_proof"]["proven"] and D(was["actual_fee"]) == paid
    ex.record_hook = lambda k, row: (dict(row, fee_cost=str(D(row["fee_cost"]) + D(each))) if k == "fill" else
                                     dict(row, taker_fees_dollars=str(paid)) if k == "order" else row)
    code, _ = shown(ex, led)
    again = rec.recheck(DataKey(ex), led, by="test")["verdict"]
    assert (code, again) == ((0, "valid") if verdict == "valid" else (1, "invalid"))
    assert prodcheck.stage_b_passed(led) is (verdict == "valid") and dict(only(led)) == dict(was)


@pytest.mark.parametrize("settlement", ["0.008925", "0.0090"])
@pytest.mark.parametrize("first,later", [("0.0090", "0.008925"), ("0.008925", "0.0090")])
def test_an_order_total_that_shows_the_other_rounding_later_leaves_a_proven_attempt_alone(tmp_path, first, later, settlement):
    """The order's own record shows its fee before the rounding when the attempt reads it and after it later, or the other way
    round. The record agrees both times: what was charged stands, the proof is valid, and the settlement is offered and
    stored, whichever of the two it shows. (Until this version the recovery called it a contradiction, and never offered the
    settlement; and one that shows the fee after its rounding, beside a fill that shows it before, was never stored.)"""
    ex, led, _, _, r = attempt(tmp_path, book=((D("0.15"), D("5")),), before=fees_as(first, "0.008925"))
    was = only(led)
    assert r["stage_b_proof"]["proven"] and D(was["charged"]) == D("0.15") + D(first)
    fees_as(later, "0.008925")(ex)
    assert shown(ex, led) == (0, "settled in the record, and the exchange agrees")
    assert rec.recheck(DataKey(ex), led, by="test")["verdict"] == "valid" and prodcheck.stage_b_passed(led)
    ex.settle(PC, "yes")
    settlement_fee(ex, settlement)
    assert recover(ex, led)["settlements"] == [PC] and shown(ex, led)[0] == 0 and dict(only(led)) == dict(was)
    assert D(prodcheck.outcome(led, was["run_id"])["net_pnl"]) == D(1) - D("0.15") - D("0.008925") and prodcheck.stage_b_passed(led)


def test_an_extra_fill_after_the_record_settled_is_shown_by_recovery_and_the_follow_up_s_recheck_invalidates(tmp_path):
    """A fill of the proven order that its own answer did not report: the recovery shows the contradiction, and neither
    books it nor touches the proof. The proof's own check does that (`stage_b_recovery.recheck`; its tests are in
    test_stage_b_proof.py): it invalidates the proof and halts the record."""
    ex, led, _, _, r = attempt(tmp_path)
    i = only(led)
    assert i["status"] == L.FILLED and r["stage_b_proof"]["proven"] and prodcheck.stage_b_passed(led)
    oid = i["order_id"]
    ex._fills.append(Fill("LATE-F", oid, PC, "yes", D("1"), D("0.10"), D("0.01"), 0))
    ex.pos[PC]["yes"] += 1
    before = sbr.digest(led)
    code, note = shown(ex, led)
    assert code == 1 and "CONTRADICTION" in note and rec.inspect(DataKey(ex), led).code is None
    assert sbr.digest(led) == before and len(led.fills()) == 1 and rec.proof(led)["position"] == "1"
    assert prodcheck.stage_b_passed(led)                               # the record alone cannot see the exchange
    ex.settle(PC, "yes")
    out = prodcheck.follow_up(DataKey(ex), led, oid)
    assert out["settlement_reconciled"] is False and ex.create_calls == 1
    assert out["proof_recheck"]["verdict"] == "invalid" and not prodcheck.stage_b_passed(led) and led.halted()
