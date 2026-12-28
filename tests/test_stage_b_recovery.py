"""`kt prodcheck recover` (round 15R): Stage B's uncertain order settled read-only from the exchange's records, with the
data key only, never resent. Every exchange is the in-process mock (or a fake transport for the live client's paging);
every key is a made-up id. What each test shows is in its name; the rules are in modes/stage_b_recovery.py."""
import dataclasses
import json
import sqlite3
from decimal import Decimal as D

import pytest

from conftest import Clock, stage_b_on
from kalshi_trading import cli, keyscope, kalshi_client as kc, ledger as L, stage_b_record as sbr
from kalshi_trading.engine import PermitError
from kalshi_trading.exchange import ExchangeError, Fill, MockExchange, OrderAck, RateLimited
from kalshi_trading.fees import FeeBook, FeeSchedule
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
    return rec.recover(DataKey(ex, **kw), led)


def journal(led, kind):
    return [json.loads(r["body"]) for r in led.db.execute("SELECT body FROM journal WHERE kind=? ORDER BY id", (kind,))]


TEN_MINUTES = 10 * 60_000                  # anything less than a whole fill waits this long after the send (`rec.MIN_AGE_MS`)


def behind(kind, raw):
    """Reads that are behind the order: its record shows it cancelled with nothing filled, and no fill is listed."""
    return None if kind == "fill" else dict(raw, status="canceled", fill_count_fp="0.00", taker_fees_dollars="0", taker_fill_cost_dollars="0")


# ------------------------------------------------------------------------------------------- the outcomes, one by one
def test_a_lost_acknowledgement_is_settled_from_the_exchanges_records_and_never_resent(tmp_path):
    ex, led, fees, _, r = attempt(tmp_path, fault="lost_ack")
    i = only(led)
    assert i["status"] == L.UNKNOWN and i["order_id"] is None and led.halted() and ex.create_calls == 1
    assert not r["fill_confirmed"] and not prodcheck.stage_b_passed(led)
    data = DataKey(ex)
    out = rec.recover(data, led)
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
    assert again["intents"][0]["note"] == "already settled in the record" and sbr.digest(led) == before
    assert len(led.fills()) == 1 and ex.create_calls == 1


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
    ex, led, _, _, _ = attempt(tmp_path, fault="lost_ack")
    i = only(led)
    for n in range(3):                                                 # absent from both lists, three runs in a row
        ex.hide_orders_for = 2
        out = recover(ex, led)
        assert out["intents"][0]["now"] == L.UNKNOWN and "never taken as proof" in out["intents"][0]["note"]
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
    out = recover(ex, led)
    assert out["intents"][0]["now"] == L.UNSENT and D(led.intent(i["intent_id"])["charged"]) == 0
    assert not led.unresolved() and not prodcheck.stage_b_passed(led) and ex.create_calls == 0
    with pytest.raises(prodcheck.CheckRefused, match="no second attempt is authorized"):       # spent, without qualifying
        prodcheck.preview(ex, led, fees, ticker=PC, side="yes", count="1", limit="0.15", account="acct")


def test_a_partial_fill_with_its_remainder_canceled_qualifies_once_reconciled(tmp_path):
    ex, led, _, clock, _ = attempt(tmp_path, fault="lost_ack", count="2", book=((D("0.10"), D("1")),))
    assert "less than ten minutes ago" in recover(ex, led)["intents"][0]["note"] and only(led)["status"] == L.UNKNOWN
    clock.t += TEN_MINUTES
    out = recover(ex, led)
    i = only(led)
    assert out["intents"][0]["now"] == L.PARTIAL and D(i["filled_count"]) == 1 and ex.orders[i["order_id"]].status == "canceled"
    assert D(i["charged"]) == D(i["actual_cost"]) + D(i["actual_fee"]) and D(i["actual_cost"]) == D("0.10")
    assert out["proof"]["proven"] and out["proof"]["position"] == "1"
    led.clear_halt("the owner")
    assert prodcheck.stage_b_passed(led)


@pytest.mark.parametrize("fault", ["lost_ack", None])
def test_a_zero_fill_spends_the_attempt_without_qualifying(tmp_path, fault):
    ex, led, fees, clock, r = attempt(tmp_path, fault=fault, limit="0.05")      # nothing offered at or under 0.05
    if fault:
        assert "less than ten minutes ago" in recover(ex, led)["intents"][0]["note"] and only(led)["status"] == L.UNKNOWN
        clock.t += TEN_MINUTES
        recover(ex, led)
    i = only(led)
    assert i["status"] == L.ZERO_FILL and D(i["charged"]) == 0 and rec.proof(led) is None
    if led.halted():
        led.clear_halt("the owner")
    assert not prodcheck.stage_b_passed(led)
    with pytest.raises(prodcheck.CheckRefused, match="no second attempt is authorized"):
        prodcheck.preview(ex, led, fees, ticker=PC, side="yes", count="1", limit="0.15", account="acct")


def test_a_rejection_spends_the_attempt_without_qualifying_and_recovery_changes_nothing(tmp_path):
    ex, led, fees, _, _ = attempt(tmp_path, fault="reject")
    i = only(led)
    assert i["status"] == L.REJECTED and D(i["charged"]) == 0
    before = sbr.digest(led)
    out = recover(ex, led)
    assert out["intents"][0]["note"] == "already settled in the record" and sbr.digest(led) == before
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
    ex.get_position = lambda t: (_ for _ in ()).throw(RateLimited("429"))   # the proof's position read is refused
    out = recover(ex, led)
    assert out["intents"][0]["now"] == L.FILLED and out["proof"] is None and "not read" in out["notes"][0]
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
    ("fees that differ", lambda k, r: dict(r, taker_fees_dollars="0.0300") if k == "order" else r),
    ("a cost that differs", lambda k, r: dict(r, taker_fill_cost_dollars="0.1100") if k == "order" else r),
    ("more fills than filled", lambda k, r: dict(r, count_fp="2") if k == "fill" else r),
    ("a resting order", lambda k, r: dict(r, status="resting") if k == "order" else r),
])
def test_records_that_contradict_the_intent_halt_and_leave_the_order_unresolved(tmp_path, what, change):
    ex, led, _, _, _ = attempt(tmp_path, fault="lost_ack")
    i = only(led)
    ex.record_hook = change
    out = recover(ex, led)
    assert out["intents"][0]["now"] == L.UNKNOWN and out["intents"][0]["note"].startswith("HALTED"), what
    assert led.intent(i["intent_id"])["charged"] == i["reserved"] and led.fills() == [] and rec.proof(led) is None
    assert "recover:" in json.dumps(journal(led, "halt")) and ex.create_calls == 1


def test_another_user_id_than_the_pinned_one_halts(tmp_path):
    ex, led, _, _, _ = attempt(tmp_path, fault="lost_ack")
    led.set_meta("exchange_user_id", "the-owners-user-id")
    out = recover(ex, led)                                                       # the mock reports "mock-user"
    assert "user id" in out["intents"][0]["note"] and only(led)["status"] == L.UNKNOWN


def test_two_orders_with_its_client_id_or_a_live_list_that_disagrees_with_the_archive_halt(tmp_path):
    ex, led, _, _, _ = attempt(tmp_path, fault="lost_ack")
    i = only(led)
    oid = ex.by_client[i["client_order_id"]]
    o = ex.orders[oid]
    ex.orders["MOCK-OTHER"] = o.__class__("MOCK-OTHER", o.client_order_id, o.ticker, o.status, o.count, o.filled, o.user_id)
    ex.terms["MOCK-OTHER"] = dict(ex.terms[oid])
    out = recover(ex, led)
    assert "more than one order carries" in out["intents"][0]["note"] and only(led)["status"] == L.UNKNOWN
    (tmp_path / "b").mkdir()
    ex2, led2, _, _, _ = attempt(tmp_path / "b", fault="lost_ack")
    ex2.archive(ex2.by_client[only(led2)["client_order_id"]], keep_live=True)
    ex2.record_hook = lambda k, r: dict(r, fill_count_fp="0") if k == "order" and ex2.record_reads[-1][2] else r
    out = recover(ex2, led2)
    assert "differs between the live list and the archive" in out["intents"][0]["note"]


def test_a_fill_the_record_holds_must_be_the_exchanges(tmp_path):
    ex, led, _, _, _ = attempt(tmp_path, fault="lost_ack")
    i = only(led)
    led.add_fill(dict(fill_id="MADE-UP", order_id=ex.by_client[i["client_order_id"]], intent_id=i["intent_id"], ticker=PC,
                      side="yes", count=D("1"), price=D("0.10"), fee=D("0.01"), ts=None, raw=None))
    out = recover(ex, led)
    assert "which the exchange does not show" in out["intents"][0]["note"] and only(led)["status"] == L.UNKNOWN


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
    n = len(w.k.log)
    out = rec.recover(w.api.data, w.led)
    assert out["intents"][0]["now"] == L.FILLED and out["proof"]["proven"] and out["account"]["how"].startswith("the data key")
    row = only(w.led)
    assert D(row["filled_count"]) == 2 and D(row["actual_cost"]) == D("0.20") and D(row["actual_fee"]) == D("0.02")
    read = [(WHO.get(k, k), m, p, q) for k, m, p, q, _b, _s in w.k.log[n:]]
    assert {(who, m) for who, m, _p, _q in read} == {("data", "GET")}             # the data key, reads only
    assert [p for _w, _m, p, _q in read] == ["/historical/cutoff", "/portfolio/orders", "/historical/orders", "/portfolio/fills",
                                             "/historical/fills", "/portfolio/settlements", "/portfolio/positions"]
    assert all(q.get("subaccount") == "0" for _w, _m, p, q in read if p != "/historical/cutoff")
    assert [m for _k, m, *_ in w.k.log].count("POST") == 1


# ------------------------------------------------------------------------------------------- which key, which account
def test_another_data_key_must_show_the_attempts_execution_key_or_nothing_is_read(tmp_path):
    ex, led, _, _, _ = attempt(tmp_path, fault="lost_ack")
    stranger = DataKey(ex, key_id="someone-elses-data-key")
    with pytest.raises(rec.Refused, match="may read another account"):
        rec.recover(stranger, led)
    assert stranger.calls == ["list_api_keys"]                                   # only its own key list was read
    ex.api_keys.append({"api_key_id": "someone-elses-data-key", "name": "kt-data-2", "scopes": ["read"]})
    out = rec.recover(DataKey(ex, key_id="someone-elses-data-key"), led)         # a new data key of the same account
    assert out["account"]["how"].startswith("a new data key") and out["intents"][0]["now"] == L.FILLED


def test_the_execution_key_is_never_used_for_recovery(tmp_path):
    ex, led, _, _, _ = attempt(tmp_path, fault="lost_ack")
    with pytest.raises(rec.Refused, match="data key only"):
        rec.recover(ex, led)                                                     # the mock as the execution key's client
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
    assert rc == 0, out
    (srv.old_dir / "STOP").write_text("")                                       # the owner set STOP again at once


def test_recover_runs_with_stop_set_and_stage_b_switched_off_on_the_data_key_only(srv):
    lost_ack_on_record(srv)
    srv.cfg.write_text(srv.cfg.read_text().replace("[prodcheck]\nenabled = true", "[prodcheck]\nenabled = false"))
    del srv.roles[:]
    rc, out, err = srv.run("kt", "prodcheck", "recover")
    assert rc == 0, err
    r = json.loads(out[out.index("{"):out.rindex("}") + 1])
    assert r["intents"][0]["now"] == L.FILLED and r["proof"]["proven"] and r["halted"] and r["stage_b_passed"] is False
    assert "Nothing clears it but you" in out and "No second Stage B attempt is authorized" in out
    assert srv.roles == ["data"] and srv.ex.create_calls == 1 and (srv.old_dir / "STOP").exists()
    assert not cli.needs_execution_settings(cli.parser().parse_args(["--config", "x", "prodcheck", "recover"]))


def test_recover_refuses_without_production_reads_a_record_or_the_writer_lock(srv):
    rc, out, _ = srv.run("kt", "prodcheck", "recover")
    assert rc == 2 and "there is no Stage B record" in out and not srv.old_db.exists()       # never made
    lost_ack_on_record(srv)
    held = L.Ledger(str(srv.old_db), writer=True)
    try:
        rc, out, _ = srv.run("kt", "prodcheck", "recover")
        assert rc == 2 and "writer lock" in out
    finally:
        held.close()
    srv.cfg.write_text(srv.cfg.read_text().replace("[production]\nread_enabled = true", "[production]\nread_enabled = false"))
    rc, out, _ = srv.run("kt", "prodcheck", "recover")
    assert rc == 2 and "production reads are disabled" in out


def test_after_the_migration_recover_runs_as_the_sender_on_the_record_only(srv):
    assert srv.migrate("apply").returncode == 0
    srv.configure_sender()
    assert srv.stage_a("kt-exec")[0] == 0
    srv.unstop()
    srv.ex.inject.append("lost_ack")
    rc, out = srv.stage_b("kt-exec")
    assert rc == 0, out
    rc, out, err = srv.run("kt-exec", "prodcheck", "recover")
    assert rc == 0, err
    assert '"now": "FILLED"' in out
    rc, out, err = srv.run("kt", "prodcheck", "recover")                          # the superseded ledger: no record there
    assert rc == 2 and "REFUSED" in out + err and srv.ex.create_calls == 1


# ------------------------------------------------------------------------------------------- Prompt 16: the edge cases
def test_a_temporary_404_after_the_acknowledgement_blocks_and_is_settled_later_without_a_second_write(tmp_path):
    """GET /portfolio/orders/{order_id} "can briefly return 404 not_found or its previous state" (the API reference; the
    live client turns a 404 into None). The engine's reads after the acknowledgement all 404: the order stays ACKED,
    its reservation held, the record halted. Recovery leaves it so while the order is in neither list, says "run again"
    while it answers by its id only, and settles it once listed. One write in all."""
    def acked_then_404(ex):
        real = ex.create_order

        def create(req, **kw):
            ack = real(req, **kw)
            ex.hide_orders_for = 5                                     # its reads 404 for a while
            return ack
        ex.create_order = create
    ex, led, _, _, _ = attempt(tmp_path, before=acked_then_404)
    i = only(led)
    assert i["status"] == L.ACKED and i["order_id"] and "acknowledged but not reconciled" in led.halted()
    assert D(i["charged"]) == D(i["reserved"]) and not prodcheck.stage_b_passed(led) and ex.create_calls == 1
    notes = []
    for _ in range(5):
        x = recover(ex, led)["intents"][0]
        notes.append(x.get("note", ""))
        if x["now"] != L.ACKED:
            break
        assert led.intent(i["intent_id"])["charged"] == i["reserved"] and led.unresolved() and rec.proof(led) is None
    assert x["now"] == L.FILLED and ex.create_calls == 1 and len(notes) == 4
    assert "never taken as proof" in notes[0] and "answers by its id but is in neither list yet" in notes[2]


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
    assert x["now"] == L.ACKED and "the order's own answer reported 1.00 filled and the exchange's records show 0 so far" in x["note"]
    assert sbr.digest(led) == before and led.fills() == [] and rec.proof(led) is None
    behind["on"] = False                                               # the records catch up
    x = recover(ex, led)["intents"][0]
    i = only(led)
    assert x["now"] == L.FILLED and D(i["filled_count"]) == 1 and D(i["charged"]) < D(i["reserved"]) and ex.create_calls == 1


@pytest.mark.parametrize("settled", [None, "yes", "no"])
def test_a_fill_that_lagging_records_hide_is_never_booked_as_a_zero_fill(tmp_path, settled):
    """The answer is lost and the order filled; the records still show it cancelled with nothing filled. Until this commit
    the first recovery booked that as a final zero fill, whatever the position said, and no later one read the order
    again: the one attempt was spent on a fill the record denied (reproduced on 7b656aa). Now: ten minutes first; then the
    position, or the market's settlement, must agree. A contract that lost pays nothing, as no fill does: that a
    settlement is listed at all is what tells the two apart."""
    ex, led, _, clock, _ = attempt(tmp_path, fault="lost_ack")
    i, before = only(led), sbr.digest(led)
    ex.record_hook = behind
    assert "less than ten minutes ago" in recover(ex, led)["intents"][0]["note"]
    clock.t += 60 * 60_000
    if settled:
        ex.settle(PC, settled)
    for _ in range(3):
        x = recover(ex, led)["intents"][0]
        assert x["now"] == L.UNKNOWN and ("the market's settlement is listed" if settled else "position on") in x["note"], x
    assert sbr.digest(led) == before and led.intent(i["intent_id"])["charged"] == i["reserved"] and rec.proof(led) is None
    ex.record_hook = None                                              # the records catch up
    out = recover(ex, led)
    assert out["intents"][0]["now"] == L.FILLED and D(only(led)["filled_count"]) == 1 and ex.create_calls == 1
    assert out["proof"]["proven"] is (settled is None) and led.halted()   # settled first: the proof is the owner's to judge


def test_a_partial_fill_whose_rest_is_still_hidden_stays_open_and_reads_refused_conclude_nothing(tmp_path):
    ex, led, _, clock, _ = attempt(tmp_path, fault="lost_ack", book=((D("0.10"), D("0.40")), (D("0.11"), D("0.30"))))
    clock.t += TEN_MINUTES

    def first_fill_only(kind, raw):                                    # the order's own record and the list agree with each other, and are behind
        if kind == "order":
            return dict(raw, fill_count_fp="0.40", taker_fees_dollars=None, maker_fees_dollars=None, taker_fill_cost_dollars="0.0400")
        return raw if raw["yes_price_dollars"] == "0.10" else None
    ex.record_hook, before = first_fill_only, sbr.digest(led)
    x = recover(ex, led)["intents"][0]
    assert x["now"] == L.UNKNOWN and "position on KXHIGHNY-TEST-1 is 0.70" in x["note"] and "makes 0.40" in x["note"], x
    assert sbr.digest(led) == before and led.fills() == []
    ex.record_hook, real = None, ex.get_position
    ex.get_position = lambda t: (_ for _ in ()).throw(RateLimited("429"))
    assert "RateLimited" in recover(ex, led)["intents"][0]["note"] and sbr.digest(led) == before
    ex.get_position = real
    out = recover(ex, led)
    assert out["intents"][0]["now"] == L.PARTIAL and D(only(led)["filled_count"]) == D("0.70") and out["proof"]["proven"]


@pytest.mark.parametrize("seen, order_shows", [(1, None), (2, "0.00")], ids=["one of its two fills", "both, and an order record without them"])
def test_fills_the_engine_stored_before_the_order_was_final_are_counted_once_against_the_position(tmp_path, seen, order_shows):
    """The engine stores a fill as it reads it, also while the order is not final: here its reads right after the order
    showed one of two fills, or both beside an order record that was still behind. The recovery then compares the
    position with this order's fills once, not with them and those already stored."""
    lag = {"on": True}

    def partly_listed(ex):
        get_order, get_fills = ex.get_order, ex.get_fills

        def fills(**kw):
            page, cursor = get_fills(**kw)
            return (page[:seen] if lag["on"] else page), cursor
        ex.get_fills = fills
        if order_shows is not None:
            ex.get_order = lambda oid: dataclasses.replace(get_order(oid), status="canceled", filled=D(order_shows)) if lag["on"] else get_order(oid)
    ex, led, _, clock, r = attempt(tmp_path, before=partly_listed, book=((D("0.10"), D("0.40")), (D("0.11"), D("0.30"))))
    i = only(led)
    assert i["status"] == L.ACKED and len(led.fills()) == seen and "acknowledged but not reconciled" in led.halted() and not r["fill_confirmed"]
    lag["on"] = False
    clock.t += TEN_MINUTES
    out = recover(ex, led)
    assert out["intents"][0]["now"] == L.PARTIAL, out["intents"][0]
    i = only(led)
    assert D(i["filled_count"]) == D("0.70") and len(led.fills()) == 2 and D(i["charged"]) == D(i["actual_cost"]) + D(i["actual_fee"])
    assert out["proof"]["proven"] and led.halted() and ex.create_calls == 1       # the halt stays for the owner's review


def test_an_order_called_executed_with_nothing_filled_is_not_a_zero_fill(tmp_path):
    ex, led, _, clock, _ = attempt(tmp_path, fault="lost_ack", limit="0.05")
    clock.t += TEN_MINUTES
    ex.record_hook = lambda kind, raw: dict(raw, status="executed") if kind == "order" else raw
    x = recover(ex, led)["intents"][0]
    assert x["now"] == L.UNKNOWN and "executed and shows nothing filled" in x["note"], x
    ex.record_hook = None
    assert recover(ex, led)["intents"][0]["now"] == L.ZERO_FILL


def test_a_stale_pending_state_changes_nothing_and_adds_no_halt(tmp_path):
    """The other stale answer: the order's previous state, not yet terminal. Nothing is written and no halt is added;
    a stale RESTING state halts instead (an immediate-or-cancel order never rests:
    test_records_that_contradict_the_intent_halt_and_leave_the_order_unresolved[a resting order])."""
    ex, led, _, _, _ = attempt(tmp_path, fault="lost_ack")
    i = only(led)
    halts, before = len(journal(led, "halt")), sbr.digest(led)
    ex.record_hook = lambda k, r: dict(r, status="pending", fill_count_fp="0", taker_fees_dollars="0",
                                       taker_fill_cost_dollars="0") if k == "order" else r
    x = recover(ex, led)["intents"][0]
    assert x["now"] == L.UNKNOWN and "is pending, not yet terminal" in x["note"]
    assert sbr.digest(led) == before and len(journal(led, "halt")) == halts and led.fills() == []
    ex.record_hook = None
    assert recover(ex, led)["intents"][0]["now"] == L.FILLED and ex.create_calls == 1 and only(led)["intent_id"] == i["intent_id"]


def test_a_partial_fill_published_in_two_parts_is_settled_once_both_are_listed_and_never_resent(tmp_path):
    """Two levels of the book fill 0.40 and 0.30 of one contract; the rest is canceled. The second fill is published
    later: until it is listed, the order's filled count is not met and nothing is stored."""
    ex, led, _, clock, _ = attempt(tmp_path, fault="lost_ack", book=((D("0.10"), D("0.40")), (D("0.11"), D("0.30"))))
    clock.t += TEN_MINUTES
    i = only(led)
    late = {"n": 1}                                                    # the live list, once (it is not archived)

    def second_fill_late(kind, raw):
        if kind == "fill" and raw["yes_price_dollars"] == "0.11" and late["n"] > 0:
            late["n"] -= 1
            return None
        return raw
    ex.record_hook = second_fill_late
    x = recover(ex, led)["intents"][0]
    assert x["now"] == L.UNKNOWN and "0.40 of 0.70: not yet complete" in x["note"]
    assert led.fills() == [] and led.intent(i["intent_id"])["charged"] == i["reserved"]
    x = recover(ex, led)["intents"][0]
    assert x["now"] == L.PARTIAL and D(x["filled"]) == D("0.70") and len(led.fills()) == 2 and ex.create_calls == 1
    assert recover(ex, led)["intents"][0]["note"] == "already settled in the record" and ex.create_calls == 1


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


@pytest.mark.parametrize("membership, precision", [("direct", D("0.0001")), ("non_direct", D("0.01"))])
@pytest.mark.parametrize("path", ["the engine's own read", "recovery after a lost acknowledgement"])
def test_fee_rounding_on_a_fragmented_ioc_fill_is_reconciled_fill_by_fill(tmp_path, membership, precision, path):
    """One contract at a limit of 0.15 fills in three fragments (0.37 at 0.10, 0.33 at 0.11, 0.30 at 0.12). Each fill's
    fee follows the documented per-order rounding at the account's precision; the record keeps each fill's own
    `fee_cost`, their sum must equal the order's fee total, and it stays inside the order's fee reservation."""
    levels = ((D("0.10"), D("0.37")), (D("0.11"), D("0.33")), (D("0.12"), D("0.30")))
    clock = Clock()
    ex = MockExchange(clock=clock, precision=precision)
    ex.env = "prod"
    ex.add_market(PC, category="Climate and Weather", title="Highest temperature in NYC today?")
    ex.set_book(PC, yes_asks=list(levels))
    led = L.Ledger(str(tmp_path / "prodcheck.db"), writer=True, clock=clock)
    stage_b_on(led, tmp_path)
    fees = FeeBook([FeeSchedule("KXHIGHNY", D("0.07"), "t", "n/a", verified=True, precision=precision)],
                   membership=membership, membership_confirmed=True)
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
    assert cash_out == {"direct": D("0.1162"), "non_direct": D("0.1200")}[membership]


def test_an_order_whose_fee_total_differs_from_its_fragmented_fills_halts(tmp_path):
    """If the order's fee total were figured as one fill (the model fee of the whole contract), it would not equal the
    sum of its fills' fees. Neither figure is chosen: the record halts and the order stays unresolved."""
    ex, led, _, _, _ = attempt(tmp_path, fault="lost_ack",
                               book=((D("0.10"), D("0.37")), (D("0.11"), D("0.33")), (D("0.12"), D("0.30"))))
    i = only(led)
    ex.record_hook = lambda k, r: dict(r, taker_fees_dollars="0.0089") if k == "order" else r
    x = recover(ex, led)["intents"][0]
    assert x["now"] == L.UNKNOWN and "reports fees of 0.0089" in x["note"] and x["note"].startswith("HALTED")
    assert led.intent(i["intent_id"])["charged"] == i["reserved"] and led.fills() == [] and rec.proof(led) is None


def test_an_extra_fill_after_the_record_settled_is_not_read_again_by_recovery_and_the_follow_up_s_recheck_invalidates(tmp_path):
    """Recovery settles uncertain intents only: a settled intent is never read again by it, so a fill that appeared for
    it afterwards leaves the record as it was. Until P1 (Prompt 17) that was the whole story and `stage_b_passed` stayed
    true (reproduced on 7633eb1). Now the follow-up checks the proof again (`stage_b_recovery.recheck`; its own tests
    are in test_stage_b_proof.py): the contradiction invalidates the proof and halts the record."""
    ex, led, _, _, r = attempt(tmp_path)
    i = only(led)
    assert i["status"] == L.FILLED and r["stage_b_proof"]["proven"] and prodcheck.stage_b_passed(led)
    oid = i["order_id"]
    ex._fills.append(Fill("LATE-F", oid, PC, "yes", D("1"), D("0.10"), D("0.01"), 0))
    ex.pos[PC]["yes"] += 1
    x = recover(ex, led)["intents"][0]
    assert x["note"] == "already settled in the record" and len(led.fills()) == 1 and rec.proof(led)["position"] == "1"
    assert prodcheck.stage_b_passed(led)                               # the record alone cannot see the exchange
    ex.settle(PC, "yes")
    out = prodcheck.follow_up(DataKey(ex), led, oid)
    assert out["settlement_reconciled"] is False and ex.create_calls == 1
    assert out["proof_recheck"]["verdict"] == "invalid" and not prodcheck.stage_b_passed(led) and led.halted()
