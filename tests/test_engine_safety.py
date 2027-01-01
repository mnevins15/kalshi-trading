"""Failure-injection tests: nothing here may ever produce an unintended order."""
import os
import random
import signal
import sqlite3
import subprocess
import sys
import time
from decimal import Decimal as D

import pytest

from conftest import Clock, Rig, T
from kalshi_trading import ledger as L
from kalshi_trading import reconcile
from kalshi_trading.engine import Engine, Health, PermitError, Signal, StorageLost, WritePermit
from kalshi_trading.exchange import MockExchange
from kalshi_trading.fees import FeeBook


def test_happy_path_reserves_then_charges_actual(rig):
    o = rig.buy(limit="0.40")
    assert o.status == L.FILLED
    r = rig.ledger.intent(o.intent_id)
    assert D(r["reserved"]) == D("0.40") + D("0.03")           # limit + fee ceiling (2c + 1c slack)
    assert D(r["actual_cost"]) == D("0.30") and D(r["actual_fee"]) == D("0.02")
    assert rig.ledger.charged("total") == D("0.32")
    assert (r["book_side"], r["wire_price"]) == ("bid", "0.4000")
    assert r["client_order_id"].startswith("kt-") and r["send_ts"] is not None


def test_no_buy_goes_out_as_yes_ask(rig):
    o = rig.buy(side="no", limit="0.75")
    r = rig.ledger.intent(o.intent_id)
    assert o.status == L.FILLED and (r["book_side"], r["wire_price"]) == ("ask", "0.2500")
    assert rig.ex.get_position(T) == D("-1")


# ---- duplicate processes ---------------------------------------------------------------------
def test_second_writer_in_same_process_is_refused(rig):
    with pytest.raises(L.SingleWriterError):
        L.Ledger(rig.path, writer=True)


def test_second_writer_process_is_refused(rig):
    code = ("import sys; from kalshi_trading import ledger as L\n"
            "try:\n    L.Ledger(sys.argv[1], writer=True)\nexcept L.SingleWriterError:\n    print('REFUSED')\n")
    out = subprocess.run([sys.executable, "-c", code, rig.path], capture_output=True, text=True,
                         env=dict(os.environ, PYTHONPATH="src"))
    assert out.stdout.strip() == "REFUSED"


def test_engine_requires_the_writer_handle(tmp_path):
    led = L.Ledger(str(tmp_path / "x.db"))
    with pytest.raises(L.SingleWriterError):
        Engine(ledger=led, api=MockExchange(), mode="replay", account="a", fees=FeeBook([]), scopes={},
               permit=WritePermit("mock", "a", "replay", frozenset()), stop_file="x", run_id="r", model_pin="m")


# ---- lost acknowledgement after a fill ---------------------------------------------------------
def test_lost_ack_after_fill_is_never_resent_and_no_engine_settles_it(rig):
    rig.ex.inject.append("lost_ack")
    o = rig.buy()
    assert o.status == L.UNKNOWN and rig.ex.create_calls == 1
    assert rig.ledger.halted() and rig.ledger.charged("total") == D("0.43")    # full reservation held
    assert rig.buy().status == "BLOCKED" and rig.ex.create_calls == 1          # no new orders, no resend
    rig.restart()
    assert rig.buy().status == "BLOCKED" and rig.ex.create_calls == 1          # still blocked in a new process
    assert rig.engine.unsettled() == [o.intent_id]                             # open, although the exchange shows it filled by now:
    assert rig.ledger.intents()[0]["status"] == L.UNKNOWN and not rig.ledger.fills()       # settling it is the owner's recovery
    assert rig.ledger.charged("total") == D("0.43") and rig.ex.create_calls == 1
    with pytest.raises(L.LedgerError):
        rig.ledger.clear_halt("test")                                          # cannot clear while unresolved


def test_disconnect_before_delivery_stays_unknown_and_reserved(rig):
    rig.ex.inject.append("disconnect_before")
    o = rig.buy()
    assert o.status == L.UNKNOWN
    assert rig.engine.unsettled() == [o.intent_id]                             # nothing proves that it never arrived
    assert rig.ledger.charged("total") == D("0.43") and rig.ex.create_calls == 1
    with pytest.raises(L.LedgerError):
        rig.ledger.clear_halt("test")                                          # cannot clear while unresolved


# ---- restart after reserve ---------------------------------------------------------------------
def _crash_after_reserve(rig, status):
    intent = dict(intent_id="i1", client_order_id="kt-crash", run_id="run", mode="replay", env="mock", account="acct",
                  model_pin="test", ticker=T, side="yes", count=D("1"), economic_limit=D("0.40"), book_side="bid",
                  wire_price="0.4000", max_cost=D("0.40"), fee_ceiling=D("0.03"), reserved=D("0.43"), decision_ts=1)
    rig.ledger.reserve(intent, ["total"])
    if status != L.RESERVED:
        rig.ledger.update_intent("i1", status=status)
    rig.restart()


def test_restart_after_reserve_keeps_the_reservation_and_sends_nothing(rig):
    _crash_after_reserve(rig, L.RESERVED)
    assert rig.ledger.charged("total") == D("0.43")
    assert rig.buy().status == "BLOCKED" and rig.ex.create_calls == 0
    assert rig.engine.unsettled() == ["i1"]                                    # never sent, which the owner's recovery proves and records
    assert rig.ledger.intent("i1")["status"] == L.RESERVED and rig.ledger.charged("total") == D("0.43")
    assert rig.ex.create_calls == 0


def test_restart_after_sent_marker_is_ambiguous_and_keeps_reservation(rig):
    _crash_after_reserve(rig, L.SENT)
    assert rig.engine.unsettled() == ["i1"]
    assert rig.ledger.intent("i1")["status"] == L.SENT
    assert rig.ledger.charged("total") == D("0.43") and rig.ex.create_calls == 0


def test_budget_does_not_reset_on_restart_or_recycle_from_profit_netting_settlement(tmp_path):
    rig = Rig(tmp_path, cap="1.20")
    assert rig.buy(limit="0.40").status == L.FILLED                            # charged 0.32
    assert rig.buy(side="no", limit="0.75", ts=2).status == L.FILLED           # nets against YES, pays $1
    spent = rig.ledger.charged("total")
    assert rig.ex.get_position(T) == 0 and rig.ex.get_balance() > D("99.9")     # netting returned cash
    rig.restart()
    assert rig.ledger.charged("total") == spent
    rig.ex.set_book(T, yes_asks=[(D("0.30"), D("10"))])
    assert rig.buy(limit="0.40", ts=3).status == "BLOCKED"                     # 1.06 + 0.43 > 1.20
    rig.ex.settle(T, "yes")
    reconcile.sync_settlements(rig.ledger, rig.ex, [T])
    assert rig.ledger.charged("total") == spent
    with pytest.raises(L.LedgerError):
        rig.ledger.ensure_budget("total", D("50"))                             # caps are immutable
    rig.ledger.close()


# ---- caps --------------------------------------------------------------------------------------
def test_order_exceeding_cap_by_a_fraction_of_a_cent_is_blocked(tmp_path):
    rig = Rig(tmp_path, cap="0.4299")                                          # needs 0.43
    o = rig.buy(limit="0.40")
    assert o.status == "BLOCKED" and o.reason.startswith("cap") and rig.ex.create_calls == 0
    assert rig.ledger.intents() == [] and len(rig.ledger.blocked()) == 1
    rig.ledger.close()
    rig2 = Rig(tmp_path, cap="0.43", name="exact.db")
    assert rig2.buy(limit="0.40").status == L.FILLED                           # exactly at the cap is allowed
    rig2.ledger.close()


def test_pending_and_unknown_orders_count_against_cap(tmp_path):
    rig = Rig(tmp_path, cap="0.80")
    rig.ex.inject.append("lost_ack")
    rig.buy(limit="0.40")
    rig.ledger.db.execute("DELETE FROM meta WHERE k='halt'")                   # even if someone forced the halt off
    o = rig.buy(limit="0.40", ts=2)
    assert o.status == "BLOCKED" and rig.ex.create_calls == 1
    rig.ledger.close()


# ---- fills -------------------------------------------------------------------------------------
def test_partial_fractional_fill_charges_actual_and_releases_rest(rig):
    rig.ex.inject.append("partial")
    o = rig.buy(limit="0.40")
    r = rig.ledger.intent(o.intent_id)
    assert o.status == L.PARTIAL and D(r["filled_count"]) == D("0.5")
    assert D(r["actual_cost"]) == D("0.150") and rig.ledger.charged("total") == D("0.150") + D(r["actual_fee"])


def test_zero_fill_and_reject_release_reservation(rig):
    assert rig.buy(limit="0.10").status == L.ZERO_FILL and rig.ledger.charged("total") == 0
    rig.ex.inject.append("reject")
    assert rig.buy(ts=2).status == L.REJECTED and rig.ledger.charged("total") == 0
    assert not rig.ledger.halted()


def test_ack_without_fill_records_is_not_a_fill(rig):
    rig.ex.hide_fills_for = 99                 # exchange says executed, fill records have not arrived
    o = rig.buy()
    assert o.status == L.ACKED and rig.ledger.halted()
    assert rig.ledger.charged("total") == D("0.43") and rig.buy(ts=2).status == "BLOCKED"
    rig.ex.hide_fills_for = 0
    assert rig.engine.unsettled() == [o.intent_id] and rig.ledger.intent(o.intent_id)["status"] == L.ACKED and not rig.ledger.fills()


def test_duplicate_out_of_order_paginated_fills_are_deduplicated(tmp_path):
    rig = Rig(tmp_path)
    rig.ex.page_size, rig.ex.duplicate_fills = 1, True
    rig.ex.set_book(T, yes_asks=[(D("0.30"), D("1")), (D("0.31"), D("1")), (D("0.32"), D("1"))])
    o = rig.buy(limit="0.40", count="3")
    r = rig.ledger.intent(o.intent_id)
    assert o.status == L.FILLED and len(rig.ledger.fills()) == 3
    # three fills on one order: per-order rounding accumulator rebates a cent (0.02 + 0.01 + 0.02)
    assert D(r["actual_cost"]) == D("0.93") and D(r["actual_fee"]) == D("0.05")
    assert rig.engine.unsettled() == [] and len(rig.ledger.fills()) == 3
    rig.ledger.close()


# ---- halts -------------------------------------------------------------------------------------
@pytest.mark.parametrize("reason", ["spot feed stale by 9000ms", "book: sequence gap 4->6"])
def test_stale_or_gapped_feed_halts(rig, reason):
    o = rig.engine.submit(Signal(T, "yes", D("1"), D("0.40"), 1), Health(False, reason))
    assert o.status == "BLOCKED" and reason in rig.ledger.halted() and rig.ex.create_calls == 0
    assert rig.buy(ts=2).status == "BLOCKED"


def test_stop_switch_blocks_and_is_independent_of_the_engine(rig):
    open(rig.stop_file, "w").close()
    assert rig.buy().reason == "stop_switch" and rig.ex.create_calls == 0
    os.remove(rig.stop_file)
    assert rig.buy(ts=2).status == L.FILLED


def test_external_activity_in_scope_halts(rig):
    rig.ex.external_fill(T, "yes", D("1"), D("0.5"))
    o = rig.buy()
    assert o.status == "BLOCKED" and "external_activity" in rig.ledger.halted() and rig.ex.create_calls == 0


def test_exchange_pause_and_rate_limit_halt(tmp_path):
    rig = Rig(tmp_path)
    rig.ex.set_status(T, "paused")
    assert rig.buy().status == "BLOCKED" and "market_not_active" in rig.ledger.halted()
    rig.ledger.close()
    rig = Rig(tmp_path, name="rl.db")
    rig.ex.inject.append("rate_limit")
    assert rig.buy().status == L.REJECTED and rig.ledger.halted() == "rate_limited"
    assert rig.buy(ts=2).status == "BLOCKED" and rig.ex.create_calls == 1
    rig.ledger.close()


def test_invalid_terms_and_missing_fee_schedule_block_before_submission(tmp_path):
    rig = Rig(tmp_path, fees=False)
    o = rig.buy()
    assert o.status == "BLOCKED" and o.reason.startswith("fee_schedule_missing") and rig.ex.create_calls == 0
    rig.ledger.close()
    rig = Rig(tmp_path, name="b.db")
    assert rig.buy(limit="0.005").reason.startswith("invalid_terms")
    assert rig.buy(count="0", ts=2).reason.startswith("invalid_terms")
    assert rig.ex.create_calls == 0
    rig.ledger.close()


def test_costs_that_erase_required_margin_block(rig):
    # expected fee at 0.40 for a direct member is 0.0168: edge = 0.43 - 0.40 - 0.0168 = 0.0132 < 0.02
    o = rig.buy(limit="0.40", fair_value=D("0.43"), required_margin=D("0.02"))
    assert o.reason.startswith("margin_erased") and rig.ex.create_calls == 0
    assert rig.ledger.blocked()[-1]["reason"] == "margin_erased_by_costs"          # rejected signal is recorded
    # 0.44 - 0.40 - 0.0168 = 0.0232 >= 0.02: eligible. The 0.03 fee RESERVATION must not veto it.
    o = rig.buy(limit="0.40", fair_value=D("0.44"), required_margin=D("0.02"), ts=2)
    r = rig.ledger.intent(o.intent_id)
    assert o.status == L.FILLED and D(r["expected_fee"]) == D("0.0168") and D(r["fee_ceiling"]) == D("0.03")


def test_loss_of_durable_storage_stops_everything(rig):
    rig.ledger.db.close()
    with pytest.raises(StorageLost):
        rig.buy()
    assert rig.buy().reason == "storage_lost" and rig.ex.create_calls == 0
    rig.ledger.db = __import__("sqlite3").connect(rig.path)                    # for fixture teardown


class _At:
    """A connection on which `then` happens right after the statement that starts with `sql`."""

    def __init__(self, db, sql, then):
        self._db, self._sql, self._then = db, sql, then

    def execute(self, sql, *a):
        r = self._db.execute(sql, *a)
        if sql.startswith(self._sql):
            self._then()
        return r

    def __getattr__(self, name):
        return getattr(self._db, name)


def _interrupt(*_):
    raise KeyboardInterrupt


def test_no_signal_leaves_a_write_open_or_shown_otherwise_than_the_file_has_it(tmp_path):
    """Real signals, at random moments of two thousand small writes. With the write's end written in Python, about one in
    fifty of those interrupted stayed open: the command read it as stored (`prodcheck execute` said of an approval that it
    was used up, and the file held it open), and no later write of it, a halt among them, could be stored."""
    led = L.Ledger(str(tmp_path / "l.db"), writer=True)
    led.db.execute("PRAGMA synchronous=OFF")                # no waiting for the disk here: the signals are to land around a write's end
    other, rng = L.Ledger(led.path, readonly=True), random.Random(20270101)
    before, until, n, cut = signal.signal(signal.SIGALRM, _interrupt), time.monotonic() + 60, 0, 0
    try:
        while cut < 2000 and time.monotonic() < until:
            n += 1
            returned = False
            try:
                signal.setitimer(signal.ITIMER_REAL, rng.uniform(0.000002, 0.0002))
                with led.tx() as db:
                    db.execute("INSERT INTO meta(k,v) VALUES('a',?) ON CONFLICT(k) DO UPDATE SET v=excluded.v", (str(n),))
                    db.execute("INSERT INTO meta(k,v) VALUES('b',?) ON CONFLICT(k) DO UPDATE SET v=excluded.v", (str(n),))
                returned = True
                signal.setitimer(signal.ITIMER_REAL, 0)
            except KeyboardInterrupt:                       # what is read here is read while the signal's error is still held, as a command does
                cut += 1
                mine, file = [[x.get_meta("a"), x.get_meta("b")] for x in (led, other)]
                assert mine == file and file[0] == file[1] and not led.db.in_transaction, (n, mine, file)
                assert file[0] == str(n) or not returned
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, before)
    assert cut == 2000, f"only {cut} of {n} writes were interrupted in a minute"
    led.halt("a later write goes through")
    assert other.halted() == "a later write goes through"
    other.close()
    led.close()


def test_a_write_whose_commit_fails_is_taken_back(tmp_path):
    """A COMMIT that fails for real, and of the kind after which SQLite itself leaves the write open."""
    led = L.Ledger(str(tmp_path / "l.db"), writer=True)
    led.db.executescript("PRAGMA foreign_keys=ON; CREATE TABLE p(i INTEGER PRIMARY KEY); "
                         "CREATE TABLE c(i INTEGER REFERENCES p(i) DEFERRABLE INITIALLY DEFERRED);")
    with pytest.raises(sqlite3.IntegrityError, match="FOREIGN KEY"):
        with led.tx() as db:
            db.execute("INSERT INTO meta(k,v) VALUES('k','1')")
            db.execute("INSERT INTO c VALUES(7)")
    other = L.Ledger(led.path, readonly=True)
    assert led.get_meta("k") is other.get_meta("k") is None and not led.db.in_transaction
    led.halt("a later write goes through")
    assert other.halted() == "a later write goes through"
    other.close()
    led.close()


def test_a_write_inside_another_is_refused_and_the_outer_one_is_stored_or_not_as_a_whole(tmp_path):
    led = L.Ledger(str(tmp_path / "l.db"), writer=True)
    with led.tx() as db:
        db.execute("INSERT INTO meta(k,v) VALUES('outer','1')")
        with pytest.raises(sqlite3.OperationalError, match="already open"):
            led.set_meta("inner", "1")
        db.execute("INSERT INTO meta(k,v) VALUES('outer 2','1')")          # the refusal took nothing of the outer one back
    assert (led.get_meta("outer"), led.get_meta("outer 2"), led.get_meta("inner")) == ("1", "1", None)
    with pytest.raises(sqlite3.OperationalError, match="already open"):
        with led.tx() as db:
            db.execute("INSERT INTO meta(k,v) VALUES('another','1')")
            led.set_meta("inner", "1")
    assert led.get_meta("another") is None and not led.db.in_transaction
    led.close()


def test_a_signal_right_after_a_write_was_opened_leaves_none_open(tmp_path):
    led = L.Ledger(str(tmp_path / "l.db"), writer=True)
    whole, led.db = led.db, _At(led.db, "BEGIN", _interrupt)
    with pytest.raises(KeyboardInterrupt):
        led.set_meta("k", "1")
    assert not led.db.in_transaction
    led.db = whole
    led.set_meta("k", "2")
    assert led.get_meta("k") == "2"
    led.close()


# ---- wrong environment -------------------------------------------------------------------------
class FakeEnv(MockExchange):
    def __init__(self, env):
        super().__init__()
        self.env = env


@pytest.mark.parametrize("mode,env", [("replay", "demo"), ("replay", "prod"), ("demo", "prod"), ("shadow", "mock"),
                                      ("shadow", "prod"), ("tests", "prod")])
def test_modes_cannot_write_to_the_wrong_environment(tmp_path, mode, env):
    led = L.Ledger(str(tmp_path / "e.db"), writer=True)
    with pytest.raises(PermitError):
        Engine(ledger=led, api=FakeEnv(env), mode=mode, account="a", fees=FeeBook([]), scopes={},
               permit=WritePermit(env, "a", mode, frozenset([T])), stop_file="x", run_id="r", model_pin="m")
    led.close()


def test_production_permit_needs_a_consumed_authorization_and_scope():
    with pytest.raises(PermitError):
        WritePermit("prod", "a", "pilot", frozenset([T])).check("prod", "a", T)
    ok = WritePermit("prod", "a", "prodcheck", frozenset([T]), max_orders=1, authorization_run_id="r")
    ok.check("prod", "a", T)
    for env, acct, tk in (("demo", "a", T), ("prod", "b", T), ("prod", "a", "OTHER-1")):
        with pytest.raises(PermitError):
            ok.check(env, acct, tk)
    ok.used = 1
    with pytest.raises(PermitError):
        ok.check("prod", "a", T)


def test_ledger_is_bound_to_one_environment_and_account(tmp_path):
    rig = Rig(tmp_path)
    rig.ledger.close()
    led = L.Ledger(rig.path, writer=True)
    with pytest.raises(PermitError):
        Engine(ledger=led, api=rig.ex, mode="replay", account="someone-else", fees=rig.fees, scopes={},
               permit=WritePermit("mock", "someone-else", "replay", frozenset([T])), stop_file="x", run_id="r",
               model_pin="m")
    led.close()


def test_permit_ticker_scope_and_single_use(tmp_path):
    rig = Rig(tmp_path)
    rig.ex.add_market("SYNTH-OTHER-2")
    o = rig.engine.submit(Signal("SYNTH-OTHER-2", "yes", D("1"), D("0.4"), 1))
    assert o.reason.startswith("not_permitted")
    rig.permit.max_orders = 1
    assert rig.buy(ts=2).status == L.FILLED
    assert rig.buy(ts=3).reason.startswith("not_permitted") and rig.ex.create_calls == 1
    rig.ledger.close()


# ---- shutdown / read-only recovery -------------------------------------------------------------
def test_graceful_shutdown_then_safe_read_only_recovery(rig):
    rig.buy()
    rig.ledger.close()                                                         # releases the writer lock
    ro = L.Ledger(rig.path, readonly=True)
    rep = reconcile.build_report(ro, rig.ex)
    assert rep["reconciled"] and rep["by_status"] == {L.FILLED: 1}
    with pytest.raises(Exception):
        ro.set_meta("x", "y")                                                  # read-only handle cannot write
    with pytest.raises(L.SingleWriterError):
        Engine(ledger=ro, api=rig.ex, mode="replay", account="acct", fees=rig.fees, scopes={},
               permit=rig.permit, stop_file="x", run_id="r", model_pin="m")
    ro.close()
    rig.open()                                                                 # a new writer can take over


def test_authorization_is_single_use_expiring_and_revocable(tmp_path):
    clock = Clock()
    led = L.Ledger(str(tmp_path / "a.db"), writer=True, clock=clock)
    kw = dict(kind="k", preview_hash="h", account="acct", env="mock")
    for rid in ("r1", "r2", "r3"):
        led.create_authorization(run_id=rid, expires_ts=clock.t + 1000, preview={}, **kw)
    led.consume_authorization(run_id="r1", **kw)
    with pytest.raises(L.AuthorizationError):
        led.consume_authorization(run_id="r1", **kw)                           # repeated approval
    for bad in (dict(kw, account="other"), dict(kw, env="prod"), dict(kw, preview_hash="x"), dict(kw, kind="pilot")):
        with pytest.raises(L.AuthorizationError):
            led.consume_authorization(run_id="r2", **bad)
    assert led.revoke_authorizations() == 2 and led.armed() == []
    with pytest.raises(L.AuthorizationError):
        led.consume_authorization(run_id="r2", **kw)
    led.create_authorization(run_id="r4", expires_ts=clock.t + 1000, preview={}, **kw)
    clock.t += 1000
    with pytest.raises(L.AuthorizationError):
        led.consume_authorization(run_id="r4", **kw)                           # expired
    led.close()


def test_report_flags_cash_and_position_mismatch(rig):
    rig.ledger.set_meta("baseline_cash", rig.ex.get_balance())
    rig.buy()
    assert reconcile.build_report(rig.ledger, rig.ex)["reconciled"]
    rig.ex.cash -= D("0.01")
    rig.ex.pos[T]["yes"] += 1
    probs = reconcile.build_report(rig.ledger, rig.ex)["problems"]
    assert any("cash" in p for p in probs) and any("position" in p for p in probs)


def test_non_quadratic_fee_model_is_refused_before_submission(rig):
    from kalshi_trading.exchange import MarketInfo
    m = rig.ex.markets[T]
    rig.ex.markets[T] = MarketInfo(m.ticker, m.status, m.category, m.series, m.title, m.ticks, m.close_ts, None, "flat", "1")
    o = rig.buy()
    assert o.reason.startswith("fee_schedule_missing") and rig.ex.create_calls == 0


# ---- E2: a hook that runs before the reservation (Stage B's write-ahead witness) ---------------------------
def test_before_reserve_runs_before_the_reservation_exists_and_its_failure_still_records_the_attempt_unsent(rig):
    """The hook sees an intent the ledger does not hold yet. If it fails, the reservation is still made, so the attempt
    stays on record, and it is then proven unsent: nothing charged, nothing sent, the ledger halted."""
    seen = []

    def hook(intent):
        seen.append((intent["intent_id"], rig.ledger.intent(intent["intent_id"]), rig.ledger.charged("total")))
    rig.engine.before_reserve = hook
    o = rig.buy(limit="0.40")
    assert o.status == L.FILLED and rig.ex.create_calls == 1
    assert seen == [(o.intent_id, None, D("0"))]                       # called before the reservation, never after

    def full(intent):
        raise OSError(28, "No space left on device")
    rig.engine.before_reserve = full
    o2 = rig.buy(limit="0.40")
    row = rig.ledger.intent(o2.intent_id)
    assert o2.status == L.UNSENT and row["status"] == L.UNSENT and D(row["charged"]) == 0
    assert row["detail"].startswith("not sent: witness: OSError") and rig.ledger.halted().startswith("witness: OSError")
    assert rig.ex.create_calls == 1                                    # the second order was never sent
    assert rig.buy(limit="0.40").status == "BLOCKED" and rig.ex.create_calls == 1   # halted: nothing more


def test_a_cap_refusal_after_the_hook_reserves_nothing_and_sends_nothing(tmp_path):
    """The witness line is written first; the cap then refuses: no intent, nothing sent. For Stage B its line, naming
    an intent the ledger lacks, refuses every later preview (`stage_b_record.lost`: fail closed)."""
    rig = Rig(tmp_path, cap="0.40")
    try:
        lines = []
        rig.engine.before_reserve = lambda intent: lines.append(intent["intent_id"])
        o = rig.buy(limit="0.40")                                        # 0.40 + 0.03 fee ceiling > 0.40
        assert o.status == "BLOCKED" and len(lines) == 1 and rig.ex.create_calls == 0
        assert rig.ledger.intents() == [] and rig.ledger.charged("total") == 0
    finally:
        rig.ledger.close()
