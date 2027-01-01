"""P1 (Prompt 17): Stage B's stored proof checked again against the exchange's records (`stage_b_recovery.recheck`),
invalidated durably by a contradiction, reinstated only by the owner's reviewed phrase, and checked again by the BTC
pilot's sender at its preview and at its arm, never at a decision.

Every exchange here is the in-process mock (or a fake transport for the live client's paging); every key is a made-up
id. The one order any of these tests makes is Stage B's own, in its rig (`attempt`). Nothing here writes to the
exchange afterwards: each test counts `create_calls`."""
import dataclasses
import json
import os
import time
from decimal import Decimal as D
from types import SimpleNamespace

import pytest

import test_sender as ts
from test_sender import gates  # noqa: F401 - the fixture
from test_stage_b_recovery import PC, DataKey, attempt, journal, only, paged_client, srv  # noqa: F401 - srv is a fixture
from kalshi_trading import cli, ledger as L, stage_b_record as sbr
from kalshi_trading.exchange import ExchangeError, Fill
from kalshi_trading.modes import link, pilot, prodcheck, stage_b_recovery as rec
from kalshi_trading.modes import request_budget as rb

REAL_RECHECK = prodcheck.recheck_before_pilot        # the real one, kept before any fixture stands in for it


def late_fill(ex, oid, count, *, price="0.10", fee="0.01", fid="LATE-F", order_counts=False):
    """A fill the exchange shows for the order after the record reconciled it, and the position it makes. With
    `order_counts`, the order's own record counts it too (its filled count; its fee and cost totals always do)."""
    ex._fills.append(Fill(fid, oid, PC, "yes", D(count), D(price), D(fee), 0))
    ex.pos[PC]["yes"] += D(count)
    if order_counts:
        o = ex.orders[oid]
        ex.orders[oid] = dataclasses.replace(o, filled=o.filled + D(count))


def check(ex, led):
    return rec.recheck(DataKey(ex), led, by="test")


def invalid_id(led):
    return json.loads(led.get_meta(rec.INVALID))["id"]


# ------------------------------------------------------------------------------------------- the gap, reproduced and closed
def test_reproduced_a_stored_pass_cannot_see_a_late_fill_and_the_recheck_invalidates_it_durably(tmp_path):
    """BEFORE (7633eb1, `test_stage_b_recovery.py::test_an_extra_fill_after_the_record_settled_...`): a fill the
    exchange shows after the record settled left `stage_b_passed` true. The record alone still cannot see it; the
    recheck reads it, invalidates the proof and halts the record, and the invalidation survives a restart and a
    cleared halt."""
    ex, led, _, _, r = attempt(tmp_path)
    oid = only(led)["order_id"]
    assert r["stage_b_proof"]["proven"] and prodcheck.stage_b_passed(led)
    assert check(ex, led)["verdict"] == "valid"
    late_fill(ex, oid, "1")
    ex.settle(PC, "yes")
    assert prodcheck.stage_b_passed(led)                               # the record alone: it cannot see the exchange
    out = prodcheck.follow_up(DataKey(ex), led, oid)                    # `kt prodcheck status --order-id`
    assert out["settlement_reconciled"] is False and out["proof_recheck"]["verdict"] == "invalid"
    assert out["stage_b_passed"] is False
    reasons = " | ".join(out["proof_recheck"]["material"])
    assert "fill LATE-F" in reasons and "settled yes and paid 2" in reasons and "reports fees of" in reasons
    assert led.halted().startswith("stage B proof invalidated (")
    inv = invalid_id(led)
    led.close()
    led = L.Ledger(str(tmp_path / "prodcheck.db"), writer=True)          # a restart
    assert not prodcheck.stage_b_passed(led) and rec.current_invalidation(led)["id"] == inv
    led.clear_halt("the owner, before any review")                      # a cleared halt does not restore the proof
    assert not led.halted() and not prodcheck.stage_b_passed(led) and rec.current_invalidation(led)["id"] == inv
    again = check(ex, led)                                              # the same contradiction: no second invalidation
    assert again["verdict"] == "invalid" and again["invalidation"]["id"] == inv and invalid_id(led) == inv
    assert journal(led, "stage_b_proof_still_invalid") and len(journal(led, rec.INVALID)) == 1
    assert ex.create_calls == 1 and len(led.fills()) == 1                # nothing sent, nothing written over


def test_a_late_fill_before_the_settlement_shows_in_the_position_and_the_order_s_own_totals(tmp_path):
    ex, led, _, _, _ = attempt(tmp_path)
    late_fill(ex, only(led)["order_id"], "1")
    v = check(ex, led)
    reasons = " | ".join(v["material"])
    assert v["verdict"] == "invalid" and "the position on" in reasons and "is 2; the record's fills make 1" in reasons
    assert "not in the record" in reasons and "fill cost" in reasons and not prodcheck.stage_b_passed(led)


# ------------------------------------------------------------------------------------------- unchanged records stay valid
def test_a_partial_fill_with_its_remainder_canceled_stays_valid_through_its_settlement(tmp_path):
    ex, led, _, _, _ = attempt(tmp_path, count="2", book=((D("0.10"), D("1")),))
    i = only(led)
    assert i["status"] == L.PARTIAL and D(i["filled_count"]) == 1
    assert check(ex, led)["verdict"] == "valid"                         # an open, reconciled position: no wait for its settlement
    ex.settle(PC, "yes")
    v = check(ex, led)
    assert v["verdict"] == "valid" and v["settlement_stored"] is True and led.settlements()[0]["payout"] == "1"
    assert check(ex, led)["verdict"] == "valid" and prodcheck.stage_b_passed(led)   # and again: nothing changes
    last = json.loads(led.get_meta(rec.CHECKED))
    assert last["by"] == "test" and last["evidence_digest"] == check(ex, led)["evidence_digest"]
    assert ex.create_calls == 1


def test_a_settlement_against_the_position_and_an_open_position_both_recheck_valid(tmp_path):
    ex, led, _, _, _ = attempt(tmp_path)
    v = check(ex, led)
    assert v["verdict"] == "valid" and v["evidence_digest"]              # the position read: 1, as the record's fills make it
    ex.settle(PC, "no")                                                  # it lost: paid nothing, as the record's fills make it
    assert check(ex, led)["verdict"] == "valid" and prodcheck.stage_b_passed(led)


def test_duplicate_observations_across_the_live_list_and_the_archive_count_once(tmp_path):
    ex, led, _, _, _ = attempt(tmp_path)
    oid = only(led)["order_id"]
    first = check(ex, led)["evidence_digest"]
    ex.archive(oid, keep_live=True)                                     # listed in both, as the documentation allows
    assert check(ex, led)["evidence_digest"] == first
    ex.duplicate_fills = True                                           # each fill twice, in reverse order
    assert check(ex, led)["verdict"] == "valid"
    ex.duplicate_fills = False
    ex.archive(oid, order=True, fills=False)                            # the order archived, its fills still live
    assert check(ex, led)["verdict"] == "valid"
    ex.archive(oid)                                                     # both archived only
    v = check(ex, led)
    assert v["verdict"] == "valid" and v["evidence_digest"] == first     # the tier is not evidence: moving changes nothing
    assert ex.create_calls == 1


def test_fragmented_fills_and_their_rounded_fees_recheck_valid(tmp_path):
    ex, led, _, _, _ = attempt(tmp_path, book=((D("0.10"), D("0.37")), (D("0.11"), D("0.33")), (D("0.12"), D("0.30"))))
    i = only(led)
    assert len(led.fills()) == 3 and D(i["actual_fee"]) == sum(D(f["fee"]) for f in led.fills())
    assert check(ex, led)["verdict"] == "valid"


# ------------------------------------------------------------------------------------------- what concludes nothing
def test_a_transient_404_is_incomplete_concludes_nothing_and_a_later_check_is_valid(tmp_path):
    ex, led, _, _, _ = attempt(tmp_path)
    ex.hide_orders_for = 3                                              # neither list shows it, and its id answers 404
    v = check(ex, led)
    assert v["verdict"] == "incomplete" and "answers 404" in v["incomplete"][0] and "proves nothing" in v["incomplete"][0]
    assert led.get_meta(rec.INVALID) is None and not led.halted() and prodcheck.stage_b_passed(led)
    assert journal(led, "stage_b_proof_recheck")[-1]["verdict"] == "incomplete"
    ex.hide_orders_for = 0
    assert check(ex, led)["verdict"] == "valid"


def test_a_fill_listed_late_or_a_settlement_not_yet_listed_is_incomplete(tmp_path):
    ex, led, _, _, _ = attempt(tmp_path)
    ex.hide_fills_for = 2                                               # the live and archived fill lists, once each
    v = check(ex, led)
    assert v["verdict"] == "incomplete" and "in neither fill list now" in v["incomplete"][0]
    ex.pos[PC]["yes"] = D("0")                                          # settling: the position gone, no settlement listed yet
    v = check(ex, led)
    assert v["verdict"] == "incomplete" and "may be settling" in v["incomplete"][0]
    ex.pos[PC]["yes"] = D("1")
    ex.settle(PC, "yes")
    assert check(ex, led)["verdict"] == "valid"
    ex.settled.pop(PC)                                                  # a settlement the record holds, missing from the list
    v = check(ex, led)
    assert v["verdict"] == "incomplete" and "not in the settlement list now" in v["incomplete"][0]
    assert led.get_meta(rec.INVALID) is None and ex.create_calls == 1


def test_once_the_settled_position_is_archived_the_check_is_incomplete_and_the_pilots_gate_refuses_never_passes(tmp_path):
    """KNOWN LIMIT, fail closed (Prompt 26; docs/KALSHI_API_NOTES.md, "Two REST hosts, and what is live or archived").
    Kalshi keeps no archive of settlement records and states no time for which one stays listed, and the archive's
    position rows carry no result or settled time, so they are not taken in its place (`stage_b_evidence`, where the path
    that would compare them with the record kept is off: `ARCHIVE_ACCEPTED`). Once the settlement Stage B's record holds is no longer listed, the check of the proof says `incomplete`,
    at the pilot's preview and at its arm alike: the pilot is refused. Nothing passes on what cannot be read, nothing
    is invalidated or halted, the stored pass is kept, and no order is made to find out."""
    ex, led, _, _, _ = attempt(tmp_path)
    ex.settle(PC, "yes")
    assert check(ex, led)["verdict"] == "valid" and led.settlements()[0]["payout"] == "1"    # settled, and still listed
    ex.settled.pop(PC)                                                  # archived: no longer in the live settlement list
    data = DataKey(ex)
    v = rec.recheck(data, led, by="test")
    assert v["verdict"] == "incomplete" and "not in the settlement list now" in v["incomplete"][0] and not v["material"]
    assert data.calls == ["order_records", "order_records", "fill_records", "fill_records", "get_settlement"]   # it ends there: no archive read stands in
    assert led.get_meta(rec.INVALID) is None and not led.halted() and prodcheck.stage_b_passed(led)
    led.close()
    for moment in ("preview", "arm"):
        with pytest.raises(prodcheck.CheckRefused, match=f"its proof checked again at the {moment} is incomplete"):
            REAL_RECHECK(SimpleNamespace(data=DataKey(ex)), str(tmp_path), moment=moment)
    led = L.Ledger(str(tmp_path / "prodcheck.db"), readonly=True)
    try:
        assert rec.current_invalidation(led) is None and not led.halted() and prodcheck.stage_b_passed(led)
    finally:
        led.close()
    assert ex.create_calls == 1


def test_a_rate_limit_or_a_failed_read_is_incomplete_and_is_never_retried(tmp_path):
    ex, led, _, _, _ = attempt(tmp_path)
    for faults, at in ((["rate_limit"], "order lists"), (["error"], "order lists"), ([None, None, "rate_limit"], "fills")):
        ex.read_faults = list(faults)
        n = len(ex.record_reads)
        v = check(ex, led)
        assert v["verdict"] == "incomplete" and at in v["incomplete"][0], v
        assert len(ex.record_reads) - n == len(faults)                  # the failed read was the last one made: no retry
    assert led.get_meta(rec.INVALID) is None and not led.halted() and ex.create_calls == 1


def test_each_list_is_read_to_two_pages_at_most_and_a_longer_one_is_an_error_not_a_partial_list():
    pages = {"/portfolio/orders": {"": {"orders": [{"order_id": "a"}], "cursor": "p2"},
                                   "p2": {"orders": [{"order_id": "b"}], "cursor": "p3"},
                                   "p3": {"orders": [], "cursor": ""}}}
    calls = []
    c = paged_client(pages, calls)
    with pytest.raises(ExchangeError, match="more than 2 pages"):
        c.order_records(PC, pages=rec.RECHECK_PAGES)
    assert len(calls) == 2 and [o["order_id"] for o in c.order_records(PC)] == ["a", "b"]   # the default bound reads it all


# ------------------------------------------------------------------------------------------- contradictions
def test_a_fill_the_record_holds_reading_differently_now_is_material(tmp_path):
    ex, led, _, _, _ = attempt(tmp_path)
    ex.record_hook = lambda k, r: dict(r, fee_cost="0.0300") if k == "fill" else r
    v = check(ex, led)
    assert v["verdict"] == "invalid" and "reads differently now" in v["material"][0]
    with pytest.raises(rec.Refused, match="never written over"):        # a changed fill is never reinstated
        rec.reinstate(DataKey(ex), led, "anything")


def test_activity_in_the_market_from_outside_the_record_invalidates_and_cannot_be_reinstated(tmp_path):
    ex, led, _, _, _ = attempt(tmp_path)
    ex.external_fill(PC, "yes", D("1"), D("0.20"))                       # an order made on the website, say
    v = check(ex, led)
    assert v["verdict"] == "invalid" and "the position on" in v["material"][0]
    r = rec.review(DataKey(ex), led)
    assert "approval_phrase" not in r and any("the position" in w for w in r["cannot_reinstate"])
    with pytest.raises(rec.Refused, match="cannot be reinstated now"):
        rec.reinstate(DataKey(ex), led, "REINSTATE x y")
    assert not prodcheck.stage_b_passed(led) and ex.create_calls == 1


def test_beyond_the_order_s_count_or_beyond_its_reservation_is_never_reinstated(tmp_path):
    (tmp_path / "count").mkdir()
    ex, led, _, _, _ = attempt(tmp_path / "count")
    late_fill(ex, only(led)["order_id"], "1", order_counts=True)        # 2 filled of 1
    assert check(ex, led)["verdict"] == "invalid"
    r = rec.review(DataKey(ex), led)
    assert "approval_phrase" not in r and "contradict" in r["cannot_reinstate"][0] and "filled 2 of 1" in r["cannot_reinstate"][0]
    (tmp_path / "cost").mkdir()
    ex, led, _, _, _ = attempt(tmp_path / "cost", book=((D("0.10"), D("0.5")),))
    i = only(led)
    late_fill(ex, i["order_id"], "0.5", price="0.15", fee="0.20", order_counts=True)   # within the size and limit; its fee is not
    assert check(ex, led)["verdict"] == "invalid"
    r = rec.review(DataKey(ex), led)
    assert any("beyond its reservation" in w for w in r["cannot_reinstate"]), r["cannot_reinstate"]
    assert D(i["reserved"]) <= prodcheck.HARD_CEILING and ex.create_calls == 1


def test_a_fill_without_its_fee_is_not_reinstated(tmp_path):
    ex, led, _, _, _ = attempt(tmp_path, book=((D("0.10"), D("0.5")),))
    late_fill(ex, only(led)["order_id"], "0.1", fee="0", order_counts=True)
    assert check(ex, led)["verdict"] == "invalid"
    r = rec.review(DataKey(ex), led)
    assert "approval_phrase" not in r and [w[:26] for w in r["cannot_reinstate"]] == ["a fill of it shows no fee,"], r["cannot_reinstate"]


# ------------------------------------------------------------------------------------------- the owner's reinstatement
def _reconcilable(tmp_path):
    """A partial fill of 0.5, then the exchange shows 0.1 more for the same order, consistently: its own count, fees
    and cost, and the position."""
    ex, led, _, _, _ = attempt(tmp_path, book=((D("0.10"), D("0.5")),))
    i = only(led)
    assert i["status"] == L.PARTIAL and D(i["filled_count"]) == D("0.5")
    late_fill(ex, i["order_id"], "0.1", fee="0.0007", order_counts=True)
    v = check(ex, led)
    assert v["verdict"] == "invalid"
    return ex, led, i


def test_a_reviewed_reinstatement_needs_the_exact_phrase_and_leaves_the_halt_for_the_owner(tmp_path):
    ex, led, i = _reconcilable(tmp_path)
    before = sbr.digest(led)
    r = rec.review(DataKey(ex), led)
    assert r["cannot_reinstate"] == [] and r["approval_phrase"].startswith(f"REINSTATE {invalid_id(led)} ")
    assert r["plan"]["add_fills"][0]["fill_id"] == "LATE-F" and r["plan"]["filled"] == "0.6" and r["plan"]["status"] == L.PARTIAL
    assert sbr.digest(led) == before                                    # the review changed nothing
    with pytest.raises(rec.Refused, match="not the one the review shows now"):
        rec.reinstate(DataKey(ex), led, "REINSTATE wrong 0000")
    assert sbr.digest(led) == before
    out = rec.reinstate(DataKey(ex), led, r["approval_phrase"])
    assert out["reinstated"] and out["halted"] and "the halt stays" in out["note"]
    row = led.intent(i["intent_id"])
    assert (row["status"], D(row["filled_count"]), len(led.fills())) == (L.PARTIAL, D("0.6"), 2)
    assert D(row["charged"]) == D(row["actual_cost"]) + D(row["actual_fee"]) <= D(row["reserved"])
    assert rec.proof(led)["filled"] == "0.6" and rec.proof(led)["reinstated_from"] == invalid_id(led)
    assert rec.current_invalidation(led) is None and not prodcheck.stage_b_passed(led)   # halted still
    led.clear_halt("the owner, after reviewing the reinstatement")
    assert prodcheck.stage_b_passed(led) and check(ex, led)["verdict"] == "valid"
    [j] = journal(led, rec.REINSTATED)
    assert j["proof_before"]["filled"] == "0.5" and j["intent_before"]["filled_count"] == "0.5"
    with pytest.raises(rec.Refused, match="no invalidated"):            # nothing left to reinstate
        rec.review(DataKey(ex), led)
    assert ex.create_calls == 1


def test_a_phrase_from_an_earlier_review_is_refused_once_the_records_change_but_not_when_they_move_to_the_archive(tmp_path):
    ex, led, i = _reconcilable(tmp_path)
    old = rec.review(DataKey(ex), led)["approval_phrase"]
    late_fill(ex, i["order_id"], "0.1", fee="0.0007", fid="LATE-G", order_counts=True)   # the records change again
    with pytest.raises(rec.Refused, match="not the one the review shows now"):
        rec.reinstate(DataKey(ex), led, old)
    new = rec.review(DataKey(ex), led)["approval_phrase"]
    assert new != old
    ex.archive(i["order_id"])                                           # moved to the archive: the same records
    assert rec.reinstate(DataKey(ex), led, new)["plan"]["filled"] == "0.7"
    assert ex.create_calls == 1


def test_a_contradiction_found_after_a_reinstatement_invalidates_again(tmp_path):
    ex, led, i = _reconcilable(tmp_path)
    rec.reinstate(DataKey(ex), led, rec.review(DataKey(ex), led)["approval_phrase"])
    led.clear_halt("the owner")
    first = invalid_id(led)
    ex.external_fill(PC, "yes", D("1"), D("0.20"))
    v = check(ex, led)
    assert v["verdict"] == "invalid" and v["invalidation"]["id"] != first and not prodcheck.stage_b_passed(led)


# ------------------------------------------------------------------------------------------- the commands
def _stage_b_on_record(srv):
    assert srv.stage_a("kt")[0] == 0
    srv.unstop()
    rc, out = srv.stage_b("kt")
    assert rc == 0, out
    (srv.old_dir / "STOP").write_text("")                               # STOP set again at once
    srv.cfg.write_text(srv.cfg.read_text().replace("[prodcheck]\nenabled = true", "[prodcheck]\nenabled = false"))
    del srv.roles[:]
    led = L.Ledger(str(srv.old_db), readonly=True)
    try:
        return only(led)["order_id"]
    finally:
        led.close()


def _doc(out):
    return json.loads(out[out.index("{"):out.rindex("}") + 1])


def test_the_proof_commands_run_with_stop_set_and_stage_b_off_on_the_data_key_only(srv):
    oid = _stage_b_on_record(srv)
    rc, out, err = srv.run("kt", "prodcheck", "recheck")
    assert rc == 0 and "VALID:" in out and _doc(out)["verdict"] == "valid", err
    late_fill(srv.ex, oid, "1")
    rc, out, _ = srv.run("kt", "prodcheck", "recheck")
    assert rc == 1 and "INVALID:" in out and _doc(out)["stage_b_passed"] is False
    rc, out, _ = srv.run("kt", "status")
    proof = _doc(out)["stage_b_record"]["proof"]
    assert proof["stored"] and proof["invalidated"]["reasons"] and "cannot see a later fill" in proof["note"]
    rc, out, _ = srv.run("kt", "prodcheck", "review-proof")
    assert rc == 1 and "cannot be reinstated" in out                     # 2 filled by its fills, 1 by the order's own count
    asked = len(srv.term.asked)                                                                     # Stage B's own prompt so far
    rc, out, err = srv.run("kt", "prodcheck", "reinstate-proof", "--approve", "REINSTATE x y")    # given as an argument
    assert rc == 2 and "takes no arguments" in out and "REINSTATE x" not in out + err and len(srv.term.asked) == asked
    srv.term.typed.append("REINSTATE x y")                                                         # typed, not a phrase
    rc, out, err = srv.run("kt", "prodcheck", "reinstate-proof")
    assert rc == 2 and "not a reinstatement phrase" in out and "REINSTATE x" not in out + err
    assert set(srv.roles) == {"data"} and srv.ex.create_calls == 1 and (srv.old_dir / "STOP").exists()
    for argv in (["prodcheck", "recheck"], ["prodcheck", "review-proof"], ["prodcheck", "reinstate-proof"]):
        assert not cli.needs_execution_settings(cli.parser().parse_args(["--config", "x", *argv]))


def test_the_reinstatement_phrase_is_shown_on_the_terminal_alone_and_typed_back_hidden(srv):
    """Prompt 21, item 3, for the proof review: `review-proof` keeps its phrase out of its JSON and shows it on the
    owner's terminal; without one it says so and shows it nowhere. `reinstate-proof` takes no argument, asks for the
    phrase (echo off on a real terminal), and writes only what a fresh read shows. Data key only; nothing is sent."""
    srv.ex.set_book(PC, yes_asks=[(D("0.10"), D("0.5"))])               # a partial fill of 0.5
    oid = _stage_b_on_record(srv)
    late_fill(srv.ex, oid, "0.1", fee="0.0007", order_counts=True)      # the exchange shows 0.1 more, consistently
    assert srv.run("kt", "prodcheck", "recheck")[0] == 1
    shown, asked = len(srv.term.shown), len(srv.term.asked)            # what Stage B's own preview and execute did
    srv.term.refuse = "this command runs from a script"
    rc, out, err = srv.run("kt", "prodcheck", "review-proof")
    assert rc == 0 and "shown on an interactive terminal only" in out and len(srv.term.shown) == shown
    assert "REINSTATE " not in out + err and "approval_phrase" not in _doc(out)
    srv.term.refuse = None
    rc, out, err = srv.run("kt", "prodcheck", "review-proof")
    phrase = srv.term.phrase("REINSTATEMENT")
    assert rc == 0 and phrase and phrase not in out + err and phrase.split()[2] not in out + err
    assert "prodcheck reinstate-proof" in out and "approval_phrase" not in _doc(out)
    srv.term.typed.append(phrase)
    rc, out, err = srv.run("kt", "prodcheck", "reinstate-proof")
    assert rc == 0 and "REINSTATED." in out and phrase not in out + err, out + err
    assert srv.term.asked[asked:] == ["Reinstatement phrase: "] and srv.term.typed == []
    assert set(srv.roles) == {"data"} and srv.ex.create_calls == 1 and (srv.old_dir / "STOP").exists()


def test_the_proof_commands_refuse_without_production_reads_a_record_or_the_writer_lock(srv):
    rc, out, _ = srv.run("kt", "prodcheck", "recheck")
    assert rc == 2 and "there is no Stage B record" in out and not srv.old_db.exists()       # never made
    _stage_b_on_record(srv)
    held = L.Ledger(str(srv.old_db), writer=True)
    try:
        rc, out, _ = srv.run("kt", "prodcheck", "recheck")
        assert rc == 2 and "writer lock" in out
    finally:
        held.close()
    srv.cfg.write_text(srv.cfg.read_text().replace("[production]\nread_enabled = true", "[production]\nread_enabled = false"))
    rc, out, _ = srv.run("kt", "prodcheck", "review-proof")
    assert rc == 2 and "production reads are disabled" in out


# ------------------------------------------------------------------------------------------- the pilot relies on it only checked
def _stage_b_world(tmp_path, monkeypatch):
    """Stage B's record and its exchange (an unrelated market), and the sender's check of it run for real against
    them: `moments` lists when the sender asked."""
    (tmp_path / "b").mkdir()
    ex, led, _, _, _ = attempt(tmp_path / "b")
    oid = only(led)["order_id"]
    led.close()
    moments = []

    def real(api, state_dir, *, moment, clock=None):
        moments.append(moment)
        return REAL_RECHECK(SimpleNamespace(data=DataKey(ex)), str(tmp_path / "b"), moment=moment)
    monkeypatch.setattr(prodcheck, "recheck_before_pilot", real)
    return ex, oid, moments


def _record(tmp_path):
    return L.Ledger(str(tmp_path / "b" / "prodcheck.db"), readonly=True)


def test_the_sender_checks_stage_b_at_its_preview_and_its_arm_and_a_late_fill_between_refuses_the_arm(tmp_path, gates, monkeypatch):
    ex_b, oid, moments = _stage_b_world(tmp_path, monkeypatch)
    w = ts.World(tmp_path / "w")
    p = w.preview()                                                     # issued while the proof was valid
    assert moments == ["preview"]
    late_fill(ex_b, oid, "1")                                           # then the exchange shows another fill
    peer = ts.Peer(w)
    t, box = ts.start(w, p, peer)
    box = ts.finish(w, t, box, peer)
    err = box.get("error")
    assert isinstance(err, pilot.PilotBlocked) and "arm refused" in str(err) and "stage B" in str(err) and "invalid" in str(err)
    assert moments == ["preview", "arm"] and w.ex.create_calls == 0 and ex_b.create_calls == 1
    led = _record(tmp_path)
    try:
        assert rec.current_invalidation(led) and led.halted()          # kept in Stage B's record
    finally:
        led.close()
    pl = L.Ledger(os.path.join(w.state, "pilot.db"), readonly=True)
    try:
        row = pl.db.execute("SELECT * FROM authorizations WHERE run_id=?", (p["run_id"],)).fetchone()
        assert row["revoked_ts"] is not None and row["consumed_ts"] is None and pl.get_meta("pilot_armed") is None
    finally:
        pl.close()
    with pytest.raises(pilot.PilotBlocked, match="stage B: its proof checked again at the preview is invalid"):
        w.preview()                                                     # and a new preview refuses too


def test_an_incomplete_check_at_the_arm_refuses_it_and_invalidates_nothing(tmp_path, gates, monkeypatch):
    ex_b, oid, moments = _stage_b_world(tmp_path, monkeypatch)
    w = ts.World(tmp_path / "w")
    p = w.preview()
    ex_b.read_faults = ["rate_limit"]                                   # the arm's first read of Stage B's records: 429
    peer = ts.Peer(w)
    t, box = ts.start(w, p, peer)
    box = ts.finish(w, t, box, peer)
    assert isinstance(box.get("error"), pilot.PilotBlocked) and "is incomplete" in str(box["error"])
    assert moments == ["preview", "arm"] and w.ex.create_calls == 0
    led = _record(tmp_path)
    try:
        assert rec.current_invalidation(led) is None and not led.halted()
    finally:
        led.close()


def test_a_valid_proof_is_checked_once_at_the_preview_and_once_at_the_arm_and_never_at_a_decision(tmp_path, gates, monkeypatch):
    ex_b, oid, moments = _stage_b_world(tmp_path, monkeypatch)
    w = ts.World(tmp_path / "w")
    p = w.preview()
    peer = ts.Peer(w, hold=True)                                        # each sent at its decision, the clock held (`kit.HeldMono`)
    t, box = ts.start(w, p, peer)
    ts.at_open(w, 1.0)
    peer.todo.put(dict(second_s=w.open_s + 1))
    ts.at_open(w, 2.0)
    peer.todo.put(dict(second_s=w.open_s + 2))
    end = time.monotonic() + 10
    while len(peer.outcomes()) < 2 and time.monotonic() < end:
        time.sleep(0.02)
    reads = len(ex_b.record_reads)
    peer.todo.put(lambda pr: {"v": link.VERSION, "type": "done", "session": pr.hello["session"], "result": None})
    box = ts.finish(w, t, box, peer)
    assert "error" not in box, box.get("error")
    assert box["out"]["orders_sent"] == 2 and w.ex.create_calls == 2, json.dumps(dict(out=box["out"], blocked=ts.blocks(w)), default=str)[:6000]
    assert moments == ["preview", "arm"]                                # two decisions, two orders: no check of Stage B at either
    assert len(ex_b.record_reads) == reads and ex_b.create_calls == 1
    # its requests: the data key's six reads (`request_budget.STAGE_B_RECHECK`), at most two pages a list
    assert rec.RECHECK_PAGES == 2 and len(rb.STAGE_B_RECHECK) == 6 and all(k == "data" for k, _m, _r in rb.STAGE_B_RECHECK)


def test_the_check_s_requests_are_the_listed_six_by_the_data_key(tmp_path):
    ex, led, _, _, _ = attempt(tmp_path)
    data = DataKey(ex)
    assert rec.recheck(data, led, by="test")["verdict"] == "valid"
    assert data.calls == ["order_records", "order_records", "fill_records", "fill_records", "get_settlement", "get_position"]
    assert [r[:2] for r in ex.record_reads[-4:]] == [("orders", PC), ("orders", PC), ("fills", PC), ("fills", PC)]
    named = {"order_records": "/orders", "fill_records": "/fills", "get_settlement": "/portfolio/settlements",
             "get_position": "/portfolio/positions"}
    assert [named[c] for c in data.calls] == [r.replace("/portfolio", "").replace("/historical", "") if r.endswith(("/orders", "/fills"))
                                              else r for _k, _m, r in rb.STAGE_B_RECHECK]


def test_an_invalidation_recorded_while_the_pilot_runs_stops_it_before_its_next_order_from_the_file_alone(tmp_path, gates):
    """The owner's `kt prodcheck recheck` finds a contradiction while the pilot's market is open (here: written into the
    record the pilot's keys are bound in). The pilot's local check, before every order and every 5 s, reads it: the next
    instruction is not sent, the pilot stops for good, and no request is made to learn it."""
    w = ts.World(tmp_path)
    p = w.preview()
    peer = ts.Peer(w, hold=True)                                        # sent at its decision, the clock held (`kit.HeldMono`)
    t, box = ts.start(w, p, peer)
    ts.at_open(w, 1.0)
    peer.todo.put(dict(second_s=w.open_s + 1))
    end = time.monotonic() + 10
    while not peer.outcomes() and time.monotonic() < end:
        time.sleep(0.02)
    assert w.ex.create_calls == 1, (peer.outcomes(), ts.blocks(w))      # one order sent while the proof stood
    led = L.Ledger(os.path.join(w.state, "prodcheck.db"), writer=True)
    try:
        rec.invalidate(led, ["made up: a fill the record lacks"], {}, by="test")
    finally:
        led.close()
    ts.at_open(w, 2.0)
    peer.todo.put(dict(second_s=w.open_s + 2))
    box = ts.finish(w, t, box, peer)
    out = box.get("out") or {}
    assert out["pilot_stopped"] == "fault" and "Stage B's proof in this record is invalidated" in out["halted"], out
    assert "NOT RECONCILED" in out["reconciliation"] or out["halted"]   # halted for review, as every fault is
    assert w.ex.create_calls == 1                                       # the next instruction was never sent
