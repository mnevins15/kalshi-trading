"""`kt prodcheck recover` (round 15R): Stage B's uncertain order settled read-only from the exchange's records, with the
data key only, never resent. Every exchange is the in-process mock (or a fake transport for the live client's paging);
every key is a made-up id. What each test shows is in its name; the rules are in modes/stage_b_recovery.py."""
import json
import sqlite3
from decimal import Decimal as D

import pytest

from conftest import Clock
from kalshi_trading import cli, keyscope, kalshi_client as kc, ledger as L, stage_b_record as sbr
from kalshi_trading.engine import PermitError
from kalshi_trading.exchange import ExchangeError, Fill, MockExchange, RateLimited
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
    ex, led, _, _, _ = attempt(tmp_path, fault="lost_ack", count="2", book=((D("0.10"), D("1")),))
    out = recover(ex, led)
    i = only(led)
    assert out["intents"][0]["now"] == L.PARTIAL and D(i["filled_count"]) == 1 and ex.orders[i["order_id"]].status == "canceled"
    assert D(i["charged"]) == D(i["actual_cost"]) + D(i["actual_fee"]) and D(i["actual_cost"]) == D("0.10")
    assert out["proof"]["proven"] and out["proof"]["position"] == "1"
    led.clear_halt("the owner")
    assert prodcheck.stage_b_passed(led)


@pytest.mark.parametrize("fault", ["lost_ack", None])
def test_a_zero_fill_spends_the_attempt_without_qualifying(tmp_path, fault):
    ex, led, fees, _, r = attempt(tmp_path, fault=fault, limit="0.05")          # nothing offered at or under 0.05
    if fault:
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
