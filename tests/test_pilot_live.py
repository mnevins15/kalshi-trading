"""The micro-pilot's live run: what its gates read, the armed process on FAKE transports with a stand-in for the
exchange, and its rehearsal through the connection runner on the in-process mock exchange. Everything is made up;
nothing here opens a connection, and no test can reach an exchange (conftest blocks every socket)."""
import dataclasses
import fcntl
import json
import os
import pathlib
import signal
import subprocess
import threading
import time
from decimal import Decimal as D

import pytest

import qkit
import test_series as ts
import twokeys
from kalshi_trading import cli, fivepm, guards, keyscope, permissions, safety
from kalshi_trading import importer as im
from kalshi_trading import ledger as L
from kalshi_trading.engine import Health
from kalshi_trading.exchange import ExchangeError, MockExchange
from kalshi_trading.fees import FeeBook, FeeSchedule
from kalshi_trading.modes import backfill, pilot, pilot_keys, pilot_live, prodcheck, prodread, series, shadow, standin
from kalshi_trading.money import TickTable
from kalshi_trading.strategy_a import ladder, roll, sources, store
from kalshi_trading.strategy_a import lookback
from kit import NS, HeldMono, Interrupted, listing, signal_that_can_start_no_thread

BTC, jan = ts.BTC, ts.jan
T0 = standin.T0_S

@pytest.fixture(autouse=True)
def _lookback_lifted(monkeypatch):
    """These made-up worlds open the pilot's sources seconds before its market, so no look-back of the frozen rule could
    be covered there (`strategy_a/lookback.py`, tested on its own in `test_lookback.py`). It is lifted here, and nothing
    else, so that the rest of the pilot's path is exercised."""
    monkeypatch.setattr(lookback, "REQUIRED", {})

DIGEST = "a" * 64


# ------------------------------------------------------------------------------------------ what the gates read
def clean(i: int, close_s: int, **over) -> dict:
    """A paper-phase market report as the shadow run writes one, with nothing wrong in it."""
    m = {"run_id": "shadow-x", "ticker": f"KXBTC15M-T{i:02d}", "phase": "paper", "open_ts": (close_s - 900) * 1000, "close_ts": close_s * 1000,
         "result_known": True, "result": "yes", "first_listed_after_its_open": False, "note": None, "paper_stopped": None,
         "frozen_ledger": "3 orders through the frozen one-second code", "orders_decided_by_the_rule": 3, "safeguard_blocks": 0,
         "inputs": {"seconds": 900, "eligible_seconds": 700, "seconds_the_feed_was_unhealthy": 0, "seen_from_open": True,
                    "look_backs": covered(close_s - 900)}}
    # the launch criteria's evidence (`qualify.py`), made by the real builder from 900 invented seconds with nothing
    # lacking and three orders the frozen code filled; `evidence` = {...} says what was lacking instead
    lacking = over.pop("evidence", {})
    m.update(over)
    if "qualification" not in over:
        qkit.qualified(m, **{"orders": {60: ("yes", "filled"), 61: ("yes", "filled"), 62: ("yes", "filled")}, **lacking})
    return m


def covered(open_s: int, first: int = 0, last: int = 897, short: dict | None = None) -> dict:
    """A market's look-back record (`series.Watch.look_back_record`) with every decision second from its first eligible
    one (`open_s + first`) through its last received whole, or with `short` = {second: why} not."""
    short = short or {}
    first_short = min(short) if short else None
    return {"seconds_judged": 900, "first_eligible_s": open_s + first, "last_eligible_s": open_s + last, "decision_seconds": last - first + 1,
            "with_every_look_back_received": last - first + 1 - len(short),
            "first_short": None if first_short is None else {"second": first_short, "why": short[first_short]}}


def no_ladder_record(state: str) -> str:
    path = os.path.join(state, "shadow", "ladder.db")
    for ext in ("", "-wal", "-shm"):
        if os.path.exists(path + ext):
            os.remove(path + ext)
    return path


def ladder_record(state: str, rows: list, *, not_fetched=(), candles=None, quotes=None, young=()) -> None:
    """The hourly ladder's record of the same markets, as the shadow run leaves it: a read a minute for each, ten
    strikes two-sided at 0.40 / 0.50, and the candles the exchange published for them fetched and showing the same.
    `candles` and `quotes` map a (strike number, minute number of the market) to another quote, or to None for none;
    `young` holds the (strike number, minute number) pairs whose strike was in its first minute (no row handed over)."""
    path = no_ladder_record(state)
    st = ladder.QuoteStore(path)
    for m in rows:
        open_s, close_s = m["open_ts"] // 1000, m["close_ts"] // 1000
        hour = -(-close_s // 3600) * 3600
        event = f"KXBTCD-H{hour}"
        strikes = {f"{event}-T{90000 + 250 * i}": {"event": event, "strike": 90000.0 + 250 * i, "open_s": hour - 7200, "close_s": hour,
                                                    "row": {"ticker": f"{event}-T{90000 + 250 * i}", "event_ticker": event}} for i in range(10)}
        published = []
        for n, e in enumerate(range(open_s, close_s, 60)):
            st.put_read({"market": m["ticker"], "minute": e, "hour": hour, "strike": 91100.0, "event": event, "read": [[t, x["strike"]] for t, x in strikes.items()],
                         "below": 5, "whole": True, "unknown": {}, "problem": None,
                         "young": [t for i, t in enumerate(strikes) if (i, n) in young]}, strikes=strikes, version=1)
            live_q = {t: (quotes or {}).get((i, n), ("0.4000", "0.5000", "two-sided")) for i, t in enumerate(strikes)}
            st.put_quotes(e, {t: q for t, q in live_q.items() if q is not None}, 1)
            for i, t in enumerate(strikes):
                c = (candles or {}).get((i, n), ("0.4000", "0.5000"))
                if c is not None:
                    published.append({"ticker": t, "end_period_ts": e, "yes_bid": {"close_dollars": c[0]}, "yes_ask": {"close_dollars": c[1]}})
        st.put_market(m["ticker"], close_s, m.get("result"))
        if m["ticker"] not in not_fetched:
            st.put_candles(published, close_s + 130)
            st.answered(m["ticker"], close_s + 130)
    st.close()


def shadow_record(state: str, rows: list, *, with_ladder: bool = True, **ladder_kw) -> None:
    os.makedirs(os.path.join(state, "shadow"), exist_ok=True)
    led = L.Ledger(os.path.join(state, "shadow.db"))
    permit = shadow.ShadowPermit("shadow-x", "prod", "acct-1", "KXBTC15M", jan(0) * 1000, jan(23) * 1000, "pin", True, "paper", fivepm.POLICY)
    led.set_meta("shadow_run", json.dumps(dataclasses.asdict(permit)))               # as `shadow.arm` leaves it
    led.close()
    with open(os.path.join(state, "shadow", "shadow-x.markets.jsonl"), "w") as fh:
        for m in rows:
            fh.write(json.dumps(m) + "\n")
    if with_ladder:
        ladder_record(state, rows, **ladder_kw)
    else:
        no_ladder_record(state)


def eight(now_s: int, **last) -> list:
    return [clean(i, now_s - 900 * (7 - i), **(last if i == 7 else {})) for i in range(8)]


def test_the_shadow_runs_own_record_is_what_opens_the_input_and_shadow_gates(tmp_path):
    state, now = str(tmp_path), jan(15)
    ev = pilot_live.shadow_evidence(state, now)
    assert ev["blockers"] is None and ev["feed_status"] is None and ev["healthy"] is False          # no record: nothing is assumed
    shadow_record(state, eight(now)[:7])
    assert "has reported 7 market(s); 8 clean ones in a row are asked for" in pilot_live.shadow_evidence(state, now)["blockers"][0]
    shadow_record(state, eight(now))
    ev = pilot_live.shadow_evidence(state, now + 600)
    assert ev["healthy"] and ev["blockers"] == [] and set(ev["feed_status"]) == set(shadow.INPUTS) and all(ok for ok, _ in ev["feed_status"].values())
    assert pilot_live.shadow_evidence(state, now + 3601)["blockers"] == ["the last market the paper-phase run reported closed 3601 s ago (more than 3600)"]
    for change, why in (({"inputs": {"eligible_seconds": 700, "seconds_the_feed_was_unhealthy": 2, "seen_from_open": True}}, "2 second(s) on an unhealthy feed"),
                        ({"inputs": {"eligible_seconds": 0, "seconds_the_feed_was_unhealthy": 0, "seen_from_open": True}}, "no eligible second"),
                        ({"result_known": False}, "no result was seen"), ({"first_listed_after_its_open": True}, "not seen from its open"),
                        ({"paper_stopped": "fault"}, "its paper pilot stopped: fault"),
                        # the frozen simulation failed: read from the structured evidence the run writes, not from the sentence
                        ({"evidence": {"frozen": RuntimeError("lost")}}, "no frozen ledger"),
                        ({"note": "no paper pilot: ValueError: no price grid"}, "no paper pilot")):
        shadow_record(state, eight(now, **change))
        ev = pilot_live.shadow_evidence(state, now)
        assert not ev["healthy"] and ev["feed_status"] is None and why in ev["blockers"][0], change
    shadow_record(state, [qkit.qualified(dict(m, phase="observe")) for m in eight(now)])              # observing is not paper trading
    assert pilot_live.shadow_evidence(state, now)["blockers"] is None


def test_the_hourly_ladder_must_have_been_read_whole_and_compared_with_the_published_candles(tmp_path):
    state, now = str(tmp_path), jan(15)
    rows = eight(now)
    # a market in which a judged second's ladder read was not whole is not a healthy market; an older record without the counts says nothing
    part = dict(rows[-1]["inputs"], seconds_the_ladder_read_was_judged=880, seconds_the_ladder_read_was_whole=820)
    shadow_record(state, eight(now, inputs=part))
    assert "the hourly ladder was not read whole in 60 second(s)" in pilot_live.shadow_evidence(state, now)["blockers"][0]
    whole = dict(part, seconds_the_ladder_read_was_whole=880)
    shadow_record(state, eight(now, inputs=whole))
    ev = pilot_live.shadow_evidence(state, now)
    assert ev["healthy"] and ev["blockers"] == []
    lad = ev["hourly_ladder_against_published_candles"]                                               # shown in the preview, for the owner to judge
    assert lad["market_minutes"] == lad["market_minutes_compared"] == lad["market_minutes_with_every_strike_equal"] == 120
    assert lad["strikes"] == {"equal": 1200} and lad["share_of_strikes_equal"] == 1.0 and lad["by_state_of_the_live_book"] == {"two-sided": {"equal": 1200}}
    # no record of the ladder at all, or a market whose published candles were never fetched: the equivalence is unverified
    shadow_record(state, rows, with_ladder=False)
    ev = pilot_live.shadow_evidence(state, now)
    assert not ev["healthy"] and ev["feed_status"] is None and "the hourly ladder has no record to compare" in ev["blockers"][0]
    shadow_record(state, rows, not_fetched=(rows[3]["ticker"],))
    ev = pilot_live.shadow_evidence(state, now)
    assert ev["blockers"] == [f"{rows[3]['ticker']}: its hourly ladder has not been compared with the exchange's published candles"]
    # quotes that differ: the comparison is complete, and that alone does not qualify the ladder. Every difference blocks
    # until the owner, from the measured comparison, sets how much is acceptable (a provisional setting, 0 today)
    shadow_record(state, rows, candles={(4, 7): ("0.4100", "0.5000"), (5, 7): ("0.4000", "0.5100")})
    ev = pilot_live.shadow_evidence(state, now)
    assert not ev["healthy"] and ev["feed_status"] is None
    assert ev["hourly_ladder_against_published_candles"]["strikes"] == {"equal": 1184, "bid differs": 8, "ask differs": 8}
    assert ev["hourly_ladder_against_published_candles"]["market_minutes_with_the_two_strikes_around_K_equal"] == 112
    assert ev["blockers"] == ["hourly ladder: 16 of the 1200 strike(s) compared had a minute-end quote other than the exchange's published candle. "
                              "0 accepted: a completed comparison does not qualify a ladder whose quotes differ, and how much difference is "
                              "acceptable is the owner's decision (a provisional setting)"]
    # one strike in one minute of each market: still a different input
    shadow_record(state, rows, candles={(0, 0): ("0.3900", "0.5000")})
    assert "hourly ladder: 8 of the 1200 strike(s) compared" in pilot_live.shadow_evidence(state, now)["blockers"][0]
    # every quote different and every comparison complete: the same
    shadow_record(state, rows, candles={(i, n): ("0.1000", "0.9000") for i in range(10) for n in range(15)})
    ev = pilot_live.shadow_evidence(state, now)
    assert ev["hourly_ladder_against_published_candles"]["share_of_strikes_equal"] == 0.0 and "1200 of the 1200" in ev["blockers"][0]
    # a strike in its first minute given no row where the exchange published a quote is a difference too
    shadow_record(state, rows, young={(3, 0)})
    ev = pilot_live.shadow_evidence(state, now)
    assert not ev["healthy"] and "8 strike(s) in their first minute were given no row where the exchange published a quote" in ev["blockers"][0]
    # the setting is what decides, and only the owner raises it
    shadow_record(state, rows, candles={(4, 7): ("0.4100", "0.5000"), (5, 7): ("0.4000", "0.5100")})
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(pilot_live, "LADDER_DIFFERENCES_ACCEPTED", 16)
        assert pilot_live.shadow_evidence(state, now)["healthy"]
        mp.setattr(pilot_live, "LADDER_DIFFERENCES_ACCEPTED", 15)
        assert not pilot_live.shadow_evidence(state, now)["healthy"]
    # a strike handed to the rule for which the exchange published no candle, or a candle without a quote, is a difference
    # of KIND: the rule here read a row research's data did not hold. Not tolerated.
    shadow_record(state, rows, candles={(0, 0): None})
    ev = pilot_live.shadow_evidence(state, now)
    assert ev["blockers"] == ["hourly ladder: 8 strike(s) handed to the rule had no candle published by the exchange: the live rows are not what research had"]
    shadow_record(state, rows, candles={(9, 14): (None, None)})
    ev = pilot_live.shadow_evidence(state, now)
    assert not ev["healthy"] and ev["feed_status"] is None
    assert ev["blockers"] == ["hourly ladder: 8 strike(s) handed to the rule had a candle published without a quote: the live rows are not what research had"]
    # a strike with no live quote (the read was not whole) is not a difference of kind; the market reports carry that fault themselves
    shadow_record(state, rows, quotes={(2, 3): None})
    ev = pilot_live.shadow_evidence(state, now)
    assert ev["healthy"] and ev["hourly_ladder_against_published_candles"]["strikes"]["no live quote, candle published"] == 8


def test_the_safety_record_counts_only_for_the_code_on_disk(tmp_path, monkeypatch):
    control = L.Ledger(str(tmp_path / "control.db"))
    assert "no record of a passing safety-test run" in safety.blocker(control)
    seen = {}

    def runner(cmd, **kw):
        seen.update(cmd=cmd, env=kw["env"], cwd=kw["cwd"])
        return subprocess.CompletedProcess(cmd, seen.get("code", 0), stdout="....\n42 passed in 1.00s\n", stderr="")
    monkeypatch.setenv("KALSHI_PRIVATE_KEY_PATH", "/nowhere")
    rec = safety.run(control, runner=runner)
    assert rec["passed"] and rec["summary"] == "42 passed in 1.00s" and safety.blocker(control) is None
    assert seen["env"]["KT_OFFLINE"] == "1" and not any(k.startswith("KALSHI_") for k in seen["env"])  # the child is offline and holds no key
    assert seen["cmd"][1:3] == ["-m", "pytest"] and set(safety.SAFETY_TESTS) <= set(seen["cmd"]) and "tests/test_pilot_live.py" in safety.SAFETY_TESTS
    assert all(os.path.exists(os.path.join(seen["cwd"], t)) for t in safety.SAFETY_TESTS)
    monkeypatch.setattr(safety, "build_hash", lambda root=None: "another build")
    assert "the code changed since the safety tests passed" in safety.blocker(control)
    seen["code"] = 1
    assert not safety.run(control, runner=runner)["passed"] and "did not pass" in safety.blocker(control)

    def broken(cmd, **kw):
        raise OSError("no interpreter")
    assert "could not be run" in safety.run(control, runner=broken)["summary"]
    control.close()


def test_the_safety_check_really_runs_pytest_offline(tmp_path, monkeypatch):
    monkeypatch.setattr(safety, "SAFETY_TESTS", ("tests/test_money_fees.py",))
    control = L.Ledger(str(tmp_path / "control.db"))
    rec = safety.run(control)
    assert rec["passed"] and "passed" in rec["summary"] and safety.blocker(control) is None
    control.close()


def test_the_read_window_is_one_market_for_a_while_and_is_no_permit_to_send(tmp_path):
    w = pilot_live.PilotWindow("pilot-1", "prod", "acct-1", BTC, jan(14, 55) * 1000, jan(15, 30) * 1000)
    w.require_live(jan(15) * 1000)
    w.require_live(jan(15) * 1000, BTC)
    with pytest.raises(shadow.ShadowBlocked, match="one market only"):
        w.require_live(jan(15) * 1000, "KXBTC15M-27JAN051530-00")
    with pytest.raises(shadow.ShadowBlocked, match="window is over"):
        w.require_live(jan(15, 30) * 1000)
    from kalshi_trading.engine import Engine, PermitError
    led = L.Ledger(str(tmp_path / "x.db"), writer=True)
    with pytest.raises(PermitError, match="only under a WritePermit"):                                # the order engine refuses it, as it refuses a shadow permit
        Engine(ledger=led, api=MockExchange(), mode="pilot", account="a", fees=FeeBook([]), scopes={}, permit=w, stop_file=str(tmp_path / "STOP"),
               run_id="r", model_pin="m")
    led.close()
    # A BTC series still needs every gate of a series run: the pilot's run class inherits them and adds none of its own away.
    with pytest.raises(guards.IsolationError, match="needs a shadow authorization"):
        pilot_live.PilotSeriesRun(ticker=BTC, actual_for=None, core=ts.Approved(), view=None, hub=None, clock=lambda: 0, series=roll.Series("KXBTC15M"),
                                  phase="paper")


# ------------------------------------------------------------------------------------------ the rehearsal, through the runner
def rehearse(tmp_path, **kw) -> dict:
    return pilot_live.rehearse_standin(str(tmp_path / "state"), **kw)


def test_the_pilots_run_through_the_runner_sends_only_its_markets_orders_and_reconciles(tmp_path):
    r = rehearse(tmp_path)
    res = r["result"]
    assert r["problems"] == [] and r["orders_sent_to_the_mock_exchange"] == 6 and r["reconciliation"]["reconciled"] and r["unresolved"] == []
    assert r["pilot_stopped"] == "market_closed" and r["halted"] is None and r["market"]["result"] == "yes"
    # Three ledgers of the same six decisions: the frozen one-second code, the capped paper pilot, the engine's own.
    assert res["orders_decided_by_the_rule"] == 6 and len(res["frozen"]) == len(res["paper"]) == len(res["actual"]) == 6
    assert {o["status"] for o in res["actual"].values()} == {"filled"} and sorted(res["actual"]) == sorted(res["frozen"])
    assert {i["ticker"] for i in r["intents"]} == {r["ticker"]} and all(i["mode"] == "pilot" and i["env"] == "mock" for i in r["intents"])
    # One market, no roll: the second market's signals (the same script) reach no session at all.
    assert [(o["ticker"], o["note"]) for o in r["other_markets"]] == [
        ("SYNPIPE-B", "no paper pilot: ValueError: not the pilot's market: one owner-approved market, no other and no roll")]
    assert all(D(b["charged"]) <= b["cap"] == D("5.00") for b in r["budgets"].values()) and len(r["budgets"]) == 2
    assert "MADE-UP" in r["label"] and "not Strategy A" in r["label"] and "MOCK" in r["label"]


def test_the_cap_stops_the_pilot_for_good_and_every_later_signal_is_recorded(tmp_path):
    script = {s: ("yes", "0.55", "0.60") for s in range(60, 120)}
    r = rehearse(tmp_path, script=script)
    sent = r["orders_sent_to_the_mock_exchange"]
    assert r["pilot_stopped"] == "cap" and 0 < sent < 60 and r["reconciliation"]["reconciled"]         # stopped at the cap; the close does not rename it
    assert all(D(b["charged"]) <= D("5.00") for b in r["budgets"].values())
    reasons = [b["reason"] for b in r["blocked"]]
    assert reasons.count("cap") == 1 and reasons.count("pilot_stopped:cap") == 60 - sent - 1           # every signal after it: blocked, on record
    assert sum(D(i["reserved"]) for i in r["intents"]) <= D("5.00") and len(r["intents"]) == sent      # never sized up to spend what is left


def test_a_feed_interruption_stops_the_pilot_before_it_sends_anything(tmp_path):
    def hook(r, s):
        if s == T0 + 40:
            r.drop["kalshi"] = [(T0 + 40, T0 + 70)]                                                   # Kalshi's stream goes silent for thirty seconds
    r = rehearse(tmp_path, hook=hook)
    assert r["orders_sent_to_the_mock_exchange"] == 0 and r["pilot_stopped"] == "fault" and r["halted"].startswith("feed_unhealthy")
    assert r["result"]["feed_faults"][0]["stopped"] == ["paper", "actual"] and r["result"]["actual_stopped"] == "fault"
    assert {b["reason"] for b in r["blocked"]} <= {"pilot_stopped:fault", "safeguard", "halted"} and len(r["blocked"]) >= 3   # the later signals, recorded
    # The money is all accounted for (there is none); what is left for the owner is the halt itself.
    assert r["reconciliation"]["problems"] == [f"HALTED: {r['halted']}"] and r["problems"] == ["the account did not reconcile"]


def test_the_stop_switch_blocks_every_order_and_the_signals_are_recorded(tmp_path):
    def hook(r, s):
        if s == T0 + 50:
            with open(tmp_path / "state" / "STOP", "w") as fh:
                fh.write("stop\n")
    r = rehearse(tmp_path, hook=hook)
    assert r["orders_sent_to_the_mock_exchange"] == 0 and [b["reason"] for b in r["blocked"]] == ["stop_switch"] * 6
    assert r["pilot_stopped"] == "market_closed" and r["reconciliation"]["reconciled"]


def test_a_lost_acknowledgement_after_a_fill_is_never_resent_and_stays_open_with_no_figure(tmp_path):
    r = rehearse(tmp_path, setup=lambda ex: ex.inject.append("lost_ack"))
    # The first order WAS filled and its answer never came: the intent is unknown, everything halts, nothing is sent again.
    assert r["orders_sent_to_the_mock_exchange"] == 1 and r["pilot_stopped"] == "fault" and "ambiguous submit" in r["halted"]
    assert [b["reason"] for b in r["blocked"]] == ["pilot_stopped:fault"] * 5
    # The run's end settles nothing: the order is left open, its whole reservation charged, and no figure is given for it.
    [i] = r["intents"]
    assert r["unresolved"] == [i["intent_id"]] and i["status"] == L.UNKNOWN and D(i["charged"]) == D(i["reserved"])
    assert r["reconciliation"]["reconciled"] is False and f"intent {i['intent_id']} unresolved (UNKNOWN)" in r["reconciliation"]["problems"]
    m = r["result"]["measurement"]
    assert m["actual"]["net_pnl"] is None and m["execution_drag_total"] is None and m["actual"]["net_pnl_of_the_orders_with_a_known_outcome"] == 0


def test_rejections_a_rate_limit_and_a_partial_fill(tmp_path):
    r = rehearse(tmp_path, setup=lambda ex: ex.inject.extend(["partial", "reject", "rate_limit"]))
    status = [i["status"] for i in r["intents"]]
    assert status == [L.PARTIAL, L.REJECTED, L.REJECTED] and r["orders_sent_to_the_mock_exchange"] == 3
    assert r["halted"] == "rate_limited" and r["pilot_stopped"] == "fault"                             # a rate limit halts; the pilot is over
    assert D(r["intents"][0]["filled_count"]) == D("0.5") and all(D(i["charged"]) == 0 for i in r["intents"][1:])
    assert [b["reason"] for b in r["blocked"]] == ["pilot_stopped:fault"] * 3 and r["reconciliation"]["problems"] == ["HALTED: rate_limited"]


# ------------------------------------------------------------------------------------------ the armed process, on fakes
def stage_a_records(path: str, clock, *, data_key="mock-data-key", exec_key="mock-exec-key", data_account="acct-data", exec_account="acct-1",
                    identity="mock-user", **over) -> None:
    """Both keys' passing Stage A, as `kt prod read-check --key data` and then `--key execution` leave them in the check
    ledger, and the account's identity pinned there (from Stage B's order, read by the data key). `over` replaces fields
    of the execution key's record."""
    check = L.Ledger(path, clock=clock)
    dfp, efp = keyscope.fingerprint(data_key), keyscope.fingerprint(exec_key)
    common = dict(passed=True, env="prod", ts=clock(), writes_attempted=0)
    check.set_meta(prodread.META_KEY + ":data", json.dumps(dict(common, account=data_account, key_role="data", key_fingerprint=dfp, key_scopes=["read"],
                                                                key_subaccount_lock=None, same_account_as=[])))
    check.set_meta(prodread.META_KEY + ":execution", json.dumps(dict(dict(
        common, account=exec_account, key_role="execution", key_fingerprint=efp, key_scopes=["read", "write::trade"], key_subaccount_lock=0,
        same_account_as=[dfp], execution_read=True, data_key_fingerprint=dfp, data_key_scopes=["read"], data_key_lock="absent", subaccount=0), **over)))
    if identity:
        check.set_meta("exchange_user_id", identity)
    check.close()



REAL_OPTIONS_INPUTS = series.options_inputs                                      # as built, before any fixture stands in for it


@pytest.fixture(autouse=True)
def _options_route_stood_in(monkeypatch):
    """A paper-phase live run, the pilot's included, builds the options input's transports first and refuses while the
    Deribit adapter is disabled, as in this build (tests/test_options_wiring.py shows that refusal, before anything is
    armed). These tests stand the hub's health in for every input (`PilotWorld.start`), as they did before that route
    existed: so the route is stood in for too, and nothing here enables the adapter."""
    monkeypatch.setattr(series, "options_inputs", lambda *a, **kw: None)

class PilotWorld(ts.FakeWorld):
    """Every gate of the pilot met with made-up records, a market that opens five seconds after the timeline begins,
    and a script that orders in its first seconds. The timeline stands still until the run is started (`start`, or the
    sender's `test_sender.World.run`): `kit.HeldMono`."""

    def __init__(self, tmp_path, *, released=True, real_money=True, verified_fee=True, status=pilot.NOT_YET_OPEN):
        super().__init__(tmp_path, released=released)
        self.shadow.close()                                                       # the pilot does not use the shadow ledger object
        self.tmp, self.open_s, self.close_s = tmp_path, jan(15, 1, 5), jan(15, 16, 5)
        self.art = str(tmp_path / "artifacts")
        os.makedirs(self.art)
        ts_write = lambda name, obj: open(os.path.join(self.art, name), "w").write(json.dumps(obj))  # noqa: E731
        ts_write("APPROVED_MODEL.json", {"version": "strategy-a-v1", "outer_sha256": DIGEST, "path": self.art, "reviewed_by": "owner", "scope": list(im.LIMITED_SCOPE)})
        if real_money:
            im.approve_real_money(self.art, DIGEST, im.REAL_MONEY_STATEMENT.format(d16=DIGEST[:16]), "owner")
        os.makedirs(self.state, exist_ok=True)
        self.control = ts.control_file(pathlib.Path(self.state), released=released)     # the pilot's commands read <state>/control.db
        now = self.clock() // 1000
        shadow_record(self.state, eight(now - 60))
        control = L.Ledger(self.control, clock=self.clock)
        safety.run(control, runner=lambda cmd, **kw: subprocess.CompletedProcess(cmd, 0, stdout="9 passed\n", stderr=""))
        control.close()
        stage_a_records(os.path.join(self.state, "prodcheck.db"), self.clock)
        # The exchange's state; the pilot reaches it only through the two keys' clients (`twokeys.pair`, the real TwoKeyClient).
        self.ex = MockExchange(cash=D("100"), clock=self.clock, user_id="mock-user")
        self.ex.add_market(BTC, series="KXBTC15M", ticks=TickTable.linear_cent(), close_ts=self.close_s * 1000, status=status,
                           fee_type="quadratic", fee_multiplier="1")                      # as the exchange reports its series
        self.calls: list = []                                                     # (key role, call): every call of either key, in order
        self.status = {"data": {}, "execution": {}}                               # answers to inject, per key and call
        self.exec_key, self.exec_account, self.one_key, self.api = "mock-exec-key", "acct-1", False, None
        self.fees = FeeBook([FeeSchedule("KXBTC15M", D("0.07"), "made up for this test", "2027-01-05", verified=verified_fee)],
                            membership="direct", membership_confirmed=True)
        self.connected = 0
        self.core = ts.Approved({1: ("yes", "0.55", "0.60"), 2: ("yes", "0.55", "0.60")})

    def timeline(self, begin_s):
        """Held at `begin_s` until the run starts; its wall clock moves with it, so the machine's clock never seems to step."""
        self.mono = HeldMono()
        self.mono.hold()
        t0 = self.mono()
        return ts.pump.SteadyClock(wall_ns=lambda: begin_s * NS + self.mono() - t0, mono_ns=self.mono)

    def markets_text(self, query, *, control_ledger=None):
        permissions.shown(control_ledger)
        self.listings.append(dict(query))
        if query["series_ticker"] == "KXBTC15M":
            return listing((BTC, self.open_s, self.close_s, self.more))
        return json.dumps({"markets": [], "cursor": ""})

    def connect_api(self):
        self.connected += 1
        self.api = twokeys.pair(self.ex, self, self.calls, exec_key=self.exec_key, exec_account=self.exec_account, status=self.status)
        return self.api.data if self.one_key else self.api

    def by(self, role: str, *, since: int = 0) -> list:
        return [c for r, c in self.calls[since:] if r == role]

    def common(self, **kw):
        return dict(state_dir=self.state, artifacts_dir=self.art, connect_api=self.connect_api, fees=self.fees, enabled=True, **kw)

    def preview(self, **kw):
        return pilot_live.preview(ticker=BTC, clock=self.clock, **self.common(**kw))

    def start(self, p, until, *, timeout_s=20.0, ready=None, halt=None, signals=False, **kw):
        halt = halt or threading.Event()

        def on_ready(a):
            self.assembly = a
            a.run.hub.status = lambda now_ms: Health(True)                        # feed health has its own tests (above, and the hub's)
            self.ex.set_status(BTC, "active")                                    # the exchange opens the market; a real one does that itself
            self.ex.set_book(BTC, yes_asks=[(D("0.50"), D("10"))])               # and has its own book (a mock one is shown none: two keys)
            if ready is not None:
                ready(a)
            deadline = time.monotonic() + timeout_s

            def loop():
                try:
                    while time.monotonic() < deadline and not until(a):
                        time.sleep(0.05)
                finally:
                    halt.set()
            threading.Thread(target=loop, daemon=True).start()
        kw.setdefault("run_id", p["run_id"])
        kw.setdefault("approval", p["approval_phrase"])
        self.mono.go_on()                                                         # the made-up timeline begins with the run
        return pilot_live.start(stop_file=os.path.join(self.state, "STOP"), halt=halt, signals=signals, say=lambda line: None, clock=self.clock,
                                connect=self.connect, get=self.get, core=self.core, view=lambda market: ts.ApprovedView(market, self.core),
                                sim=series.InlineSim(self.core.worker), on_ready=on_ready, **self.common(**kw))

    def ledger(self):
        # read by this world's clock, as it was written: the machine's clock would end every made-up approval on 5 January 2027
        return L.Ledger(os.path.join(self.state, "pilot.db"), readonly=True, clock=self.clock)


WHOLE_HISTORY = dict(days_on_hand=63, days_the_clock_reads=63, first_day="2026-11-03", last_day="2027-01-04", minutes_the_venue_has_no_candle_for=0, complete=True)
real_history_evidence = backfill.history_evidence


def whole_history(monkeypatch):
    """The history gate met by a stand-in. No record can meet it on the made-up day these tests play (5 January 2027:
    the 63 days before it hold the protected window), which is the gate working; its own tests are below and in
    test_backfill."""
    monkeypatch.setattr(backfill, "history_evidence", lambda state_dir, now_s: dict(blockers=[], history=dict(WHOLE_HISTORY)))


@pytest.fixture
def gates_open(monkeypatch):
    monkeypatch.delenv("KT_OFFLINE")                                              # sockets stay forbidden by conftest; the transports are fakes
    monkeypatch.setattr(shadow, "parity_blocker", lambda artifacts_dir, pin: None)      # the parity gate has its own tests; none of it exists in CI
    monkeypatch.setattr(prodcheck, "stage_b_passed", lambda led: True)                 # Stage B has its own tests (test_stages)
    whole_history(monkeypatch)


def test_every_gate_is_needed_and_nothing_connects_while_one_is_unmet(tmp_path, monkeypatch):
    monkeypatch.setattr(shadow, "parity_blocker", lambda artifacts_dir, pin: None)
    monkeypatch.setattr(prodcheck, "stage_b_passed", lambda led: True)
    whole_history(monkeypatch)
    w = PilotWorld(tmp_path / "ok")
    control = L.Ledger(w.control, clock=w.clock)
    kw = pilot_live.evidence(w.state, w.clock() // 1000)["gate_kw"]
    assert pilot.gates(control, w.art, account_reconciled=True, **kw) == []       # every gate met, with made-up records: still nothing is armed
    assert pilot.gates(control, w.art, **kw) == ["account: not reconciled"]
    assert "stage B" in pilot.gates(control, w.art, account_reconciled=True, **dict(kw, stage_b_passed=False))[0]
    # the spot history: no evidence at all, no record, and a record that is not the whole history
    assert pilot.gates(control, w.art, account_reconciled=True, **dict(kw, history_blockers=None)) == [
        "spot history: no record of the 63 days of one-minute history the frozen clock reads"]
    assert pilot.gates(control, w.art, account_reconciled=True, **dict(kw, history_blockers=real_history_evidence(w.state, w.clock() // 1000)["blockers"])) == [
        "spot history: no spot-minute record exists (spot-minutes.db is not there)"]
    control.close()
    with pytest.raises(pilot.PilotBlocked, match="disabled in configuration"):
        pilot_live.preview(ticker=BTC, **dict(w.common(), enabled=False))
    with pytest.raises(pilot.PilotBlocked, match="disabled in configuration"):
        pilot_live.start(stop_file="x", run_id="r", approval="a", **dict(w.common(), enabled=False))
    cases = [(PilotWorld(tmp_path / "sealed", released=False), "release:"),
             (PilotWorld(tmp_path / "paper-only", real_money=False), "real-money trading of Strategy A is not approved")]
    stale = PilotWorld(tmp_path / "stale")
    shadow_record(stale.state, eight(stale.clock() // 1000 - 7200))
    noshadow = PilotWorld(tmp_path / "noshadow")
    os.remove(os.path.join(noshadow.state, "shadow", "shadow-x.markets.jsonl"))
    unsafe = PilotWorld(tmp_path / "unsafe")
    c = L.Ledger(unsafe.control, clock=unsafe.clock)
    safety.run(c, runner=lambda cmd, **kw: subprocess.CompletedProcess(cmd, 1, stdout="1 failed\n", stderr=""))
    c.close()
    cases += [(stale, "shadow: the last market the paper-phase run reported closed"), (noshadow, "shadow: no record of healthy shadow operation"),
              (noshadow, "input options:"), (unsafe, "safety: the last safety-test run on record did not pass")]
    for world, why in cases:
        with pytest.raises(pilot.PilotBlocked, match=why):
            world.preview()
        assert world.connected == 0 and world.sockets == [] and world.listings == [] and not os.path.exists(os.path.join(world.state, "pilot.db"))
    # Refused before anything is asked about the market: another series, and a market dated inside the protected window.
    with pytest.raises(pilot.PilotBlocked, match="one owner-approved future KXBTC15M market"):
        pilot_live.preview(ticker="KXHIGHNY-27JAN05-B40", **w.common())
    with pytest.raises(guards.IsolationError):
        pilot_live.preview(ticker="KXBTC15M-26DEC151515-00", **w.common())
    assert w.connected == 0


def test_the_pilot_waits_for_the_whole_spot_history_whatever_else_is_in_place(tmp_path, monkeypatch):
    """The owner's instruction of 21 December 2026: the full 63 days. On 5 January 2027 the days before today hold the
    protected window, so no record can be whole, and the pilot's preview is refused before anything is connected."""
    monkeypatch.delenv("KT_OFFLINE")
    monkeypatch.setattr(shadow, "parity_blocker", lambda artifacts_dir, pin: None)
    monkeypatch.setattr(prodcheck, "stage_b_passed", lambda led: True)
    w = PilotWorld(tmp_path / "none")
    with pytest.raises(pilot.PilotBlocked, match=r"spot history: no spot-minute record exists"):
        w.preview()
    # every minute that can ever be had, from the window's end to this morning: still not the history the clock reads
    now = w.clock() // 1000
    first, today = jan(0) - 6 * 86_400, now // 86_400 * 86_400
    assert first == guards.PROTECTED_END_MS // 1000
    st = store.MinuteStore(os.path.join(w.state, "spot-minutes.db"))
    with st.db:
        st.db.executemany("INSERT INTO minutes VALUES (?,99.0,101.0,100.0,100.5,'rest',?)", [(t, now) for t in range(first, today, 60)])
    st.close()
    with pytest.raises(pilot.PilotBlocked, match=r"spot history: 6 of the 63 whole days the frozen clock reads are on hand \(2026-11-03 to 2027-01-04\); "
                                                 r"23 of them lie inside the protected window, which is never read; the minute before the first of them is missing; "
                                                 r"the history is first unbroken on 2027-03-04; 34 day\(s\) lack 48960 minute\(s\)"):
        w.preview()
    assert w.connected == 0 and w.sockets == [] and w.listings == [] and not os.path.exists(os.path.join(w.state, "pilot.db"))
    ev = pilot_live.evidence(w.state, now)
    assert ev["history"]["complete"] is False and ev["history"]["complete_possible_from"] == "2027-03-04" and len(ev["gate_kw"]["history_blockers"]) == 1
    # and with the history gate met by a stand-in, the same world previews: the gate, and nothing else, was what refused
    whole_history(monkeypatch)
    p = w.preview()
    assert p["spot_history"] == "63 of the 63 whole days the frozen clock reads are on hand (2026-11-03 to 2027-01-04); minutes the venue has no candle for: 0"


def test_the_preview_needs_stage_a_a_reconciled_account_a_verified_fee_rule_and_a_market_not_yet_open(tmp_path, gates_open):
    for name, record, why in (("failed", {"passed": False, "ts_back": 0}, "stage A: .*has not passed for this environment, key and subaccount"),
                              ("other-key", {"passed": True, "account": "someone-else", "ts_back": 0}, "stage A: .*has not passed for this environment, key and subaccount"),
                              ("old", {"passed": True, "ts_back": 25 * 3_600_000}, "stage A: Stage A result is older than 24 hours"),
                              ("unlabelled", {"passed": True, "ts_back": 0, "role": None}, "stage A: the Stage A on record does not say which key"),
                              ("one-key", {"passed": True, "ts_back": 0, "one_key": True}, "stage A: the execution key's Stage A on record predates the two-key binding")):
        w = PilotWorld(tmp_path / name)
        check = L.Ledger(os.path.join(w.state, "prodcheck.db"))
        rec = json.loads(check.get_meta(prodread.META_KEY + ":execution"))
        rec.update(passed=record["passed"], account=record.get("account", "acct-1"), ts=w.clock() - record["ts_back"])
        if "role" in record:
            rec.pop("key_role")
        if record.get("one_key"):                                   # made by the build before the two-key binding
            for k in ("key_subaccount_lock", "execution_read", "data_key_fingerprint"):
                rec.pop(k)
        check.set_meta(prodread.META_KEY + ":execution", json.dumps(rec))
        check.close()
        with pytest.raises(pilot.PilotBlocked, match=why):
            w.preview()
        assert w.ex.create_calls == 0 and not os.path.exists(os.path.join(w.state, "pilot.db"))
    w = PilotWorld(tmp_path / "data-key")
    w.one_key = True                           # a client holding the data key alone: the pilot needs both, and asks nothing
    with pytest.raises(pilot.PilotBlocked, match="key binding: the pilot needs both keys, and this client holds the data key alone"):
        w.preview()
    assert w.ex.create_calls == 0 and w.calls == [] and not os.path.exists(os.path.join(w.state, "pilot.db"))
    w = PilotWorld(tmp_path / "halted")
    other = L.Ledger(os.path.join(w.state, "prodcheck.db"))
    other.halt("something unresolved")
    other.close()
    with pytest.raises(pilot.PilotBlocked, match=r"account: prodcheck.db: halted \(something unresolved\)"):
        w.preview()
    with pytest.raises(pilot.PilotBlocked, match="fee rule: fee rule for KXBTC15M is not marked verified by the owner"):
        PilotWorld(tmp_path / "unverified", verified_fee=False).preview()
    w = PilotWorld(tmp_path / "nofee")
    w.fees = FeeBook([], membership_confirmed=True)
    with pytest.raises(pilot.PilotBlocked, match="fee rule: no fee rule"):
        w.preview()
    with pytest.raises(pilot.PilotBlocked, match="must be listed and not yet open"):
        PilotWorld(tmp_path / "open", status="active").preview()
    w = PilotWorld(tmp_path / "held")
    w.ex.external_fill(BTC, "yes", D("1"), D("0.50"))
    with pytest.raises(pilot.PilotBlocked, match="starting position must be flat"):
        w.preview()
    for read in ("get_position", "resting_orders"):             # a read that fails is not "flat" (a 404 was once read as zero)
        w = PilotWorld(tmp_path / f"unread-{read}")

        def unreadable(*_a, **_k):
            raise ExchangeError("read /portfolio/positions returned HTTP 404")
        setattr(w.ex, read, unreadable)
        with pytest.raises(pilot.PilotBlocked, match="could not be read .*not the same as flat"):
            w.preview()
        assert w.ex.create_calls == 0
    # And with everything in place: a preview, read-only, bound to this key, environment and market, for five minutes.
    w = PilotWorld(tmp_path / "ok")
    p = w.preview()
    assert p["ticker"] == BTC and p["env"] == "prod" and p["account"] == "acct-1" and p["rehearsal"] is False and p["market_count"] == 1
    assert p["per_market_cap"] == p["pilot_total_cap"] == "5.00" and p["max_contracts_per_second"] == "1" and p["auto_roll"] is False
    assert p["end_ts"] == w.close_s * 1000 and p["expires_ts"] - w.clock() <= 300_000 and p["approval_phrase"] == f"ARM {p['run_id']} {p['preview_hash'][:16]}"
    assert "REAL MONEY" in p["what_it_does"] and p["fee_rule"].startswith("KXBTC15M taker 0.07") and "options" in p["inputs_it_reads"]
    assert w.ex.create_calls == 0 and w.api.execution._permit is None and w.sockets == []      # nothing was sent, bound or opened
    # The two keys, as the preview showed and bound them: the execution key signed its own balance read and nothing else.
    kb = p["key_binding"]
    assert kb["binding"] == {"key_fingerprint": keyscope.fingerprint("mock-exec-key"), "key_scopes": ["read", "write::trade"], "key_subaccount_lock": 0,
                             "data_key_fingerprint": keyscope.fingerprint("mock-data-key"), "data_key_scopes": ["read"], "data_key_lock": "absent"}
    assert kb["subaccount"] == 0 and kb["account_identity"] == pilot_keys.fingerprint("mock-user") and "mock-user" not in json.dumps(p)
    assert w.by("execution") == ["get_balance"]
    # (two balance requests: the execution key's own read, which is the account check's, and last of all, once the exchange's
    # own status shows that it takes orders there, the data key's read of the money on the market's exchange shard; the
    # client keeps them a second apart, tests/test_pilot_funding.py)
    # The market's scheduled fee changes are read once, with the data key, after its terms and before the flat check.
    assert w.by("data") == ["get_market", "list_api_keys", "account_identity", "get_market", "fee_changes", "get_position", "resting_orders", "resting_orders",
                            "exchange_status", "get_balance"]
    assert p["fee_evidence"]["scheduled_changes"] == {"before_close": "none", "after_close": []}
    led = w.ledger()
    assert led.get_meta("pilot_armed") is None and len(led.armed()) == 1
    led.close()


def test_the_armed_process_sends_its_markets_orders_through_the_engine_and_ends_stopped_for_good(tmp_path, gates_open):
    w = PilotWorld(tmp_path)
    p = w.preview()
    # A wrong phrase, another key's client, a held lock and the STOP switch each refuse before anything is armed.
    with pytest.raises(pilot.PilotBlocked, match="approval does not match this exact preview"):
        w.start(p, lambda a: True, approval="ARM " + p["run_id"] + " 0000000000000000")
    w.exec_account = "acct-2"                                                    # another execution key's binding: its Stage A is not on record
    with pytest.raises(pilot.PilotBlocked, match="stage A"):
        w.start(p, lambda a: True)
    w.exec_account = "acct-1"
    with open(os.path.join(w.state, "shadow.lock"), "a+") as other:
        fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with pytest.raises(pilot.PilotBlocked, match="another process holds the sources"):
            w.start(p, lambda a: True)
    open(os.path.join(w.state, "STOP"), "w").close()
    with pytest.raises(pilot.PilotBlocked, match="STOP switch is set"):
        w.start(p, lambda a: True)
    os.remove(os.path.join(w.state, "STOP"))
    led = w.ledger()
    assert led.get_meta("pilot_armed") is None and w.api.execution._permit is None and w.sockets == [] and w.ex.create_calls == 0
    led.close()
    assert w.by("execution") == ["get_balance"]                                   # the preview's proof, and nothing since: every refusal asked nothing of it

    seen = {}

    def until(a):                                                                 # (another thread: plain attributes only, never the ledger)
        e = a.run.live.get(BTC)
        if e is None or e["run"] is None:
            return False
        run = e["run"]
        seen.update(decided=sum(1 for d, _ in run.loop.record if d.skip is None), late=len(run.safeguard_blocks), first_listed_after_open=e["listed_after_open"])
        return seen["decided"] >= 2 and a.run.counts["seconds"] >= 8
    mark = len(w.calls)
    out = w.start(p, until)
    assert seen["first_listed_after_open"] is False and seen["decided"] == 2
    sent = out["orders_sent"]
    assert sent + seen["late"] == 2 and w.ex.create_calls == sent                 # each signal: sent once, or blocked as late and recorded
    assert out["ended"] == "stopped" and out["pilot_stopped"] == "process_ended" and out["market_reported"] is False
    assert out["reconciled"] and out["unresolved"] == [] and out["halted"] is None
    bound = w.api.execution._permit
    assert bound is not None and bound.tickers == frozenset() and bound.authorization_run_id == p["run_id"]   # bound once; covers nothing now
    assert w.api.execution.gate["account"] == "acct-1" and w.api.execution.gate["key_role"] == "execution"
    # Which key did what: the execution key, its own read at the arm and before the first order, the binding, the orders.
    # The data key: everything else, the market data, the key list (twice: the arm, the first order) and the reconciliation.
    ex_calls, data_calls = w.by("execution", since=mark), w.by("data", since=mark)
    assert ex_calls == ["get_balance", "bind_permit", "open_write_gate", "get_balance"] + ["create_order"] * sent
    assert data_calls.count("list_api_keys") == 2 and data_calls.count("ws_headers") == 2 and "create_order" not in data_calls
    # The data key asks the exchange's own status and a balance once in the whole run: the market's shard, before the sources
    # start and so before the arm, whose own balance read is the execution key's. Neither is asked at a decision.
    assert data_calls[:2] == ["exchange_status", "get_balance"] and [data_calls.count(c) for c in data_calls[:2]] == [1, 1]
    assert {s.headers["KALSHI-ACCESS-KEY"] for s in w.sockets if s.host == sources.KALSHI_WS_HOST} == {"mock-data-key"}
    led = w.ledger()
    intents = led.intents()
    assert len(intents) == sent and all(i["ticker"] == BTC and i["mode"] == "pilot" and i["env"] == "prod" and i["status"] == L.FILLED for i in intents)
    assert json.loads(led.get_meta("pilot_armed"))["ticker"] == BTC and led.get_meta("pilot_stopped") == "process_ended" and led.armed() == []
    assert sum(D(i["charged"]) for i in intents) <= D("5.00") and led.get_meta("binding") == "prod|acct-1"
    led.close()
    control = L.Ledger(w.control, readonly=True)
    assert [(e["scope"], "live pilot interval" in e["note"]) for e in control.exposures()] == [(BTC, True)]            # exposed, for future research
    control.close()
    # The sources: Kalshi twice and the three venues, as in the shadow run; the listing asked with the acknowledgment shown.
    assert len(w.sockets) == 5 and all(s.closed for s in w.sockets) and {q["series_ticker"] for q in w.listings} == {"KXBTC15M", "KXBTCD"}
    rep = pilot_live.report(w.state)
    assert rep["report"]["run_id"] == p["run_id"] and rep["report"]["orders_sent"] == sent and rep["pilot_ledger"]["stopped"] == "process_ended"
    # Nothing re-arms: the same phrase, a new preview and a restart all meet a ledger that has been used.
    with pytest.raises(pilot.PilotBlocked, match="already been used"):
        w.start(p, lambda a: True)
    with pytest.raises(pilot.PilotBlocked, match="already been used"):
        w.preview()
    assert w.ex.create_calls == sent


def test_a_binding_changed_after_the_preview_arms_nothing_and_its_authorization_is_spent(tmp_path, gates_open):
    """The keys are proven again at the arm, from the exchange. A key re-scoped since the preview: nothing is armed,
    nothing is sent, no source is attached, and the authorization is revoked, so only a new preview can follow."""
    w = PilotWorld(tmp_path)
    p = w.preview()
    w.ex.api_keys[0]["scopes"] = ["read", "write::trade", "write"]                # the execution key, broadened on the website
    mark = len(w.calls)
    with pytest.raises(pilot.PilotBlocked, match="key binding: arm: .*scope"):
        w.start(p, lambda a: True)
    assert w.by("execution", since=mark) == [] and w.ex.create_calls == 0 and w.sockets == []   # the data key's list refused it first
    assert w.by("data", since=mark).count("list_api_keys") == 1                   # once: nothing retried, nothing broader tried
    led = w.ledger()
    assert led.get_meta("pilot_armed") is None and led.armed() == [] and "key_binding_refused" in [j["kind"] for j in led.db.execute("SELECT kind FROM journal")]
    led.close()
    w.ex.api_keys[0]["scopes"] = ["read", "write::trade"]                         # put right: still nothing, until a new preview
    mark = len(w.calls)
    with pytest.raises(pilot.PilotBlocked, match="authorization revoked"):
        w.start(p, lambda a: True)
    assert w.by("execution", since=mark) == [] and "list_api_keys" not in w.by("data", since=mark)


def test_stage_a_records_of_other_keys_since_the_preview_refuse_the_run_before_any_request(tmp_path, gates_open):
    w = PilotWorld(tmp_path)
    p = w.preview()
    # The owner rotated the execution key and checked the new one: the preview no longer describes the keys.
    stage_a_records(os.path.join(w.state, "prodcheck.db"), w.clock, exec_key="mock-exec-key-2")
    w.exec_key = "mock-exec-key-2"
    mark = len(w.calls)
    with pytest.raises(pilot.PilotBlocked, match="not the ones this preview showed .* preview again"):
        w.start(p, lambda a: True)
    assert w.calls[mark:] == [] and w.ex.create_calls == 0


def test_a_401_or_403_seen_during_the_run_stops_the_pilot_for_good_before_any_order(tmp_path, gates_open):
    """Any request of either key answered 401 or 403 (a listing poll, a candle check, an order) voids the binding: the
    watchdog stops the pilot within 5 seconds, and any order before that is blocked before it is reserved."""
    w = PilotWorld(tmp_path)
    p = w.preview()

    def refused(a):                                                               # as another thread's request would report it
        for look in w.api.data.observers:
            look("data", "GET", "/trade-api/v2/markets", 403)
    mark = len(w.calls)
    out = w.start(p, lambda a: False, ready=refused, timeout_s=20)
    assert out["ended"].startswith("key binding: the exchange answered HTTP 403 to the data key") and out["pilot_stopped"] == pilot_keys.STOPPED
    assert out["orders_sent"] == 0 and w.ex.create_calls == 0 and out["reconciled"]
    assert w.by("execution", since=mark) == ["get_balance", "bind_permit", "open_write_gate"]         # the arm, and nothing after it
    led = w.ledger()
    assert led.get_meta("pilot_stopped") == "key_binding" and led.armed() == [] and led.intents() == []
    led.close()
    with pytest.raises(pilot.PilotBlocked, match="already been used"):
        w.start(p, lambda a: True)


def _quarter_hour_sockets(w) -> list:
    """The pilot's connections to Kalshi that asked for its market, in the order they were opened."""
    return [s for s in w.sockets if s.host == sources.KALSHI_WS_HOST and any(BTC in json.dumps(c) for c in s.sent)]


def _break(ws) -> None:
    """The connection fails at its next read, as a reset one does."""
    def recv(timeout):
        raise OSError("connection reset (made up by the test)")
    ws.recv = recv


def test_a_reconnection_is_signed_by_the_data_key_alone_and_adds_no_remote_check(tmp_path, gates_open, monkeypatch):
    """The 15-minute connection breaks twice: before the market's first order, and inside the market after it. Each
    new opening is signed by the data key, asked afresh; the execution key signs nothing for it, and no key list or
    balance read is added. The first order still gets its full proof, once. The break inside the market is a feed
    fault: the pilot stops for good, and the mended connection re-arms nothing."""
    from kalshi_trading.engine import Health
    from kalshi_trading.strategy_a import pump
    monkeypatch.setattr(pump.Reader, "BACKOFF", pump.Backoff(base_ms=100, cap_ms=100))     # the next attempt in about 0.1 s
    w = PilotWorld(tmp_path)
    w.core = ts.Approved({9: ("yes", "0.55", "0.60"), 12: ("yes", "0.55", "0.60")})
    p = w.preview()
    down = {"now": False}
    seen = {"breaks": 0, "orders_at_the_first_reconnection": None}

    def ready(a):                                                                 # unhealthy while the second break is not mended
        a.run.hub.status = lambda now_ms: Health(False, "kalshi: no connection (made up)") if down["now"] else Health(True)

    def until(a):
        socks = _quarter_hour_sockets(w)
        if seen["breaks"] == 0 and socks:
            seen["breaks"] = 1
            _break(socks[0])
        elif seen["breaks"] == 1 and len(socks) >= 2 and seen["orders_at_the_first_reconnection"] is None:
            seen["orders_at_the_first_reconnection"] = w.ex.create_calls
        elif seen["breaks"] == 1 and w.ex.create_calls == 1:
            seen["breaks"], seen["at"], down["now"] = 2, a.run.counts["seconds"], True
            _break(socks[-1])
        elif seen["breaks"] == 2 and len(socks) >= 3 and a.run.counts["seconds"] >= seen["at"] + 2:
            down["now"] = False                                                   # mended, once two seconds have seen it broken
        e = a.run.live.get(BTC)
        decided = 0 if e is None or e["run"] is None else sum(1 for d, _ in e["run"].loop.record if d.skip is None)
        return decided >= 2 and not down["now"]
    mark = len(w.calls)
    out = w.start(p, until, ready=ready, timeout_s=30)
    socks = _quarter_hour_sockets(w)
    assert len(socks) == 3 and seen["orders_at_the_first_reconnection"] == 0      # reopened twice; the first time before any order
    assert {s.headers["KALSHI-ACCESS-KEY"] for s in socks} == {"mock-data-key"}
    data, ex = w.by("data", since=mark), w.by("execution", since=mark)
    assert data.count("ws_headers") == 4                                         # two connections, and each reopening asked anew
    # The execution key: the arm's own read, the permit, the write gate, the first order's own read and the one order. Nothing else.
    assert ex == ["get_balance", "bind_permit", "open_write_gate", "get_balance", "create_order"] and w.ex.create_calls == 1
    assert data.count("list_api_keys") == 2                                      # the arm and the first order; no reopening asked it
    assert data[:2] == ["exchange_status", "get_balance"] and [data.count(c) for c in data[:2]] == [1, 1]   # the shard, before the sources; no reopening asked it
    assert out["orders_sent"] == 1 and out["blocked_signals"] == 1 and out["unresolved"] == [] and out["pilot_stopped"] == "fault"
    assert not out["ended"].startswith("key binding")                            # a feed fault, not a key failure
    # Not reconciled for one reason only: the halt, which the owner reads. The one order and its fill are accounted for.
    # Which of the two ways of seeing the break comes first is the threads' race: the reader notes the break on the
    # latch the moment it sees it (`live.BreakLatch`), the hub's health says it at the next second. Either halts.
    problems = [x.strip() for x in out["reconciliation"].splitlines() if "PROBLEM" in x]
    assert not out["reconciled"] and len(problems) == 1 and problems[0] in (
        "PROBLEM: HALTED: feed_unhealthy: kalshi: no connection (made up)",
        "PROBLEM: HALTED: feed_unhealthy: kalshi connection ended inside the market's life (closed: OSError: connection reset (made up by "
        "the test)); a mended connection does not mend the market")
    led = w.ledger()
    assert (led.halted() or "").startswith(("feed_unhealthy: kalshi: no connection", "feed_unhealthy: kalshi connection ended inside")) and led.armed() == []
    assert [b["reason"] for b in led.blocked()] == ["pilot_stopped:fault"] and len(led.intents()) == 1   # the later signal: recorded, not sent
    kinds = [r["kind"] for r in led.db.execute("SELECT kind FROM journal ORDER BY id")]
    assert kinds.count("key_binding_proven") == 2 and "key_binding_refused" not in kinds     # the arm and the first order; never refused
    led.close()
    with pytest.raises(pilot.PilotBlocked, match="already been used"):              # mended feeds re-arm nothing; nor does a restart
        w.start(p, lambda a: True)


def test_a_disconnect_mended_between_two_ticks_is_latched_and_no_later_healthy_tick_erases_it(tmp_path, gates_open, monkeypatch):
    """After the market's first order its 15-minute connection breaks and is mended within a tenth of a second, the
    hub's health good throughout: no second ever looked unhealthy. The reader noted the break on the latch when it saw
    it; the market's next second stops the pilot for good, and every later, healthy second leaves it stopped."""
    from kalshi_trading.strategy_a import pump
    monkeypatch.setattr(pump.Reader, "BACKOFF", pump.Backoff(base_ms=100, cap_ms=100))
    w = PilotWorld(tmp_path)
    w.core = ts.Approved({1: ("yes", "0.55", "0.60"), 6: ("yes", "0.55", "0.60")})
    p = w.preview()
    seen = {"broke": False, "after": 0}

    def until(a):
        socks = _quarter_hour_sockets(w)
        if not seen["broke"] and w.ex.create_calls == 1 and socks:
            seen["broke"] = True
            _break(socks[-1])
        e = a.run.live.get(BTC)
        run = None if e is None else e["run"]
        if run is not None and run.break_seen is not None:
            seen["break"] = dict(run.break_seen)
            seen["after"] += 1                                                    # seconds looked at since; each one healthy
        decided = 0 if run is None else sum(1 for d, _ in run.loop.record if d.skip is None)
        return decided >= 2 and len(_quarter_hour_sockets(w)) >= 2 and seen["after"] >= 20
    out = w.start(p, until, timeout_s=30)
    assert seen["break"]["source"] == "kalshi" and seen["break"]["kind"] == "closed" and "connection reset" in seen["break"]["why"]
    assert len(_quarter_hour_sockets(w)) == 2                                    # mended: a new connection
    assert out["orders_sent"] == 1 and w.ex.create_calls == 1 and out["pilot_stopped"] == "fault"
    led = w.ledger()
    assert (led.halted() or "").startswith("feed_unhealthy: kalshi connection ended inside the market's life (closed: OSError")
    assert [b["reason"] for b in led.blocked()] == ["pilot_stopped:fault"]       # the later signal, on a healthy feed: recorded, not sent
    led.close()


@pytest.mark.parametrize("what", ["stop", "feed"])
def test_stop_or_a_feed_failure_during_an_orders_checks_refuses_it_at_its_handoff(tmp_path, gates_open, what):
    """The STOP switch is set (or a feed fails) while the market's first order is being checked, after the engine's
    first STOP check and before the order is written. A feed failure is refused by the order's last check: nothing is
    written, the intent is UNSENT with nothing charged, the signal is recorded, and it halts at once. STOP is asked
    again once the reads are done and before anything is reserved (round 15R): no intent at all, the signal recorded,
    no fault (the watchdog then stops the pilot). The handoff's own STOP refusal: test_handoff.py."""
    w = PilotWorld(tmp_path)
    w.core = ts.Approved({1: ("yes", "0.55", "0.60")})
    p = w.preview()
    from kalshi_trading.engine import Health

    def ready(a):                                                                 # after the arm: the next position read is the order's
        real = w.ex.get_position

        def get_position(ticker):
            w.ex.get_position = real
            if what == "stop":
                open(os.path.join(w.state, "STOP"), "w").close()
            else:
                a.run.hub.status = lambda now_ms: Health(False, "coinbase: silent for 16000 ms (made up)")
            return real(ticker)
        w.ex.get_position = get_position
    mark = len(w.calls)
    out = w.start(p, (lambda a: False) if what == "stop" else (lambda a: w.ex.create_calls > 0 or a.run.counts["seconds"] >= 8),
                  ready=ready, timeout_s=20)
    assert w.ex.create_calls == 0 and out["orders_sent"] == 0
    led = w.ledger()
    if what == "stop":
        assert w.by("execution", since=mark) == ["get_balance", "bind_permit", "open_write_gate", "get_balance"]
        assert led.intents() == [] and led.unresolved() == [] and [b["reason"] for b in led.blocked()][:1] == ["stop_switch"]
        assert out["pilot_stopped"] == "stop_switch" and led.halted() is None
        assert out["handoff"]["refused"] == 0 and out["handoff"]["handed_over"] == 0
        os.remove(os.path.join(w.state, "STOP"))
        led.close()
        return
    assert w.by("execution", since=mark) == ["get_balance", "bind_permit", "open_write_gate", "get_balance", "create_order_not_sent"]
    [i] = led.intents()
    assert i["status"] == L.UNSENT and D(i["charged"]) == 0 and led.unresolved() == []
    assert [b["reason"] for b in led.blocked()][:1] == [f"handoff_{what}"]
    kinds = [r["kind"] for r in led.db.execute("SELECT kind FROM journal ORDER BY id")]
    assert "handoff" in kinds
    assert out["pilot_stopped"] == "fault" and (led.halted() or "").startswith("handoff_feed: ")
    assert out["handoff"]["refused"] == 1 and out["handoff"][f"refused_{what}"] == 1 and out["handoff"]["handed_over"] == 0
    led.close()


@pytest.mark.parametrize("venue,status", [("kalshi", 401), ("kalshi", 403), ("coinbase", 401)])
def test_a_reopening_refused_401_or_403_by_kalshi_voids_the_binding_and_another_venues_does_not(tmp_path, gates_open, monkeypatch, venue, status):
    """The data key signs every Kalshi opening. Kalshi refusing one with 401 or 403 voids the binding as a REST answer
    would: the watchdog stops the pilot within 5 seconds, before its first order; the source asks nothing again, and
    nothing broader is tried. Another venue's refusal says nothing about either key: that source ends, the pilot runs on."""
    from kalshi_trading.strategy_a import pump, wsclient
    monkeypatch.setattr(pump.Reader, "BACKOFF", pump.Backoff(base_ms=100, cap_ms=100))
    w = PilotWorld(tmp_path)
    w.core = ts.Approved({14: ("yes", "0.55", "0.60")})                          # 15:01:19: later than any watchdog check this needs
    p = w.preview()
    host = sources.KALSHI_WS_HOST if venue == "kalshi" else sources.SOURCES[venue]["host"]
    refuse = {"on": False, "refused": 0}
    real = w.connect

    def connect(h, path, headers=None):
        if refuse["on"] and h == host:
            refuse["refused"] += 1
            raise wsclient.WsRefused(f"HTTP/1.1 {status} Refused")
        return real(h, path, headers)
    w.connect = connect

    def until(a):
        if not refuse["on"]:
            socks = _quarter_hour_sockets(w) if venue == "kalshi" else [s for s in w.sockets if s.host == host]
            if socks:
                refuse["on"] = True
                _break(socks[0])
        return venue != "kalshi" and refuse["refused"] == 1 and w.ex.create_calls >= 1
    mark = len(w.calls)
    out = w.start(p, until, timeout_s=30)
    assert refuse["refused"] == 1                                                  # asked once; a 4xx is not asked again
    ex = w.by("execution", since=mark)
    if venue == "kalshi":
        assert out["ended"].startswith(f"key binding: the exchange answered HTTP {status} to the data key (GET /trade-api/ws/v2)")
        assert out["pilot_stopped"] == pilot_keys.STOPPED and out["orders_sent"] == 0 and w.ex.create_calls == 0
        assert ex == ["get_balance", "bind_permit", "open_write_gate"]            # the arm, and nothing after it
        assert w.by("data", since=mark).count("list_api_keys") == 1              # the arm's: nothing broader was tried after the refusal
        led = w.ledger()
        assert led.get_meta("pilot_stopped") == "key_binding" and led.armed() == [] and led.intents() == []
        led.close()
    else:
        assert not out["ended"].startswith("key binding") and out["pilot_stopped"] != pilot_keys.STOPPED
        assert out["orders_sent"] == 1 and ex[-1] == "create_order"
    with pytest.raises(pilot.PilotBlocked, match="already been used"):
        w.start(p, lambda a: True)


def test_a_reconciliation_failure_in_the_live_pilot_resends_nothing_and_a_restart_settles_nothing(tmp_path, gates_open):
    w = PilotWorld(tmp_path)
    p = w.preview()
    mark = len(w.calls)

    def fills_fail(a):
        w.status["data"]["get_fills"] = 503

    def stopped(a):
        led = w.ledger()
        try:
            return led.get_meta("pilot_stopped") is not None
        finally:
            led.close()
    out = w.start(p, stopped, ready=fills_fail, timeout_s=20)
    assert "acknowledged, and its records could not be read: ExchangeError" in out["halted"] and out["pilot_stopped"] == "fault" and w.ex.create_calls == 1
    assert out["reconciled"] is False and any("1 order(s) without a proven outcome" in n and "P&L is unknown" in n for n in out["notes"])
    assert w.by("execution", since=mark) == ["get_balance", "bind_permit", "open_write_gate", "get_balance", "create_order"]
    led = L.Ledger(os.path.join(w.state, "pilot.db"), writer=True, clock=w.clock)
    assert [i["status"] for i in led.intents()] == [L.ACKED]
    # Later, the fault gone: a restart says what is open and changes nothing about it (`kt pilot recover` is the owner's).
    del w.status["data"]["get_fills"]
    mark, [held] = len(w.calls), led.intents()
    r = pilot.recover(w.connect_api(), led, w.fees, account="acct-1", stop_file=os.path.join(w.state, "STOP"))
    assert r["unresolved"] == [held["intent_id"]] and led.intents() == [held] and D(held["charged"]) == D(held["reserved"])
    assert r["pilot_stopped"] == "fault" and w.calls[mark:] == [("data", "account_identity")] and w.ex.create_calls == 1      # no order, no fill read
    led.close()


def test_a_fault_after_arming_leaves_the_pilot_stopped_and_a_restart_arms_nothing(tmp_path, gates_open, capsys):
    w = PilotWorld(tmp_path)
    p = w.preview()

    def crash(a):
        raise RuntimeError("the process broke just after it was armed")
    out = w.start(p, lambda a: True, ready=crash)
    assert out["ended"].startswith("fault: RuntimeError") and out["pilot_stopped"] == "fault" and out["orders_sent"] == 0 and w.ex.create_calls == 0
    assert w.api.execution._permit.tickers == frozenset()
    led = w.ledger()
    assert led.get_meta("pilot_armed") and led.armed() == [] and led.get_meta("pilot_stopped") == "fault"
    led.close()
    with pytest.raises(pilot.PilotBlocked, match="already been used"):
        w.start(p, lambda a: True)
    # `kt recover` (every service start) leaves it as it is: stopped, nothing armed, and it says so.
    cfg = tmp_path / "c.toml"
    cfg.write_text(f'state_dir = "{w.state}"\nartifacts_dir = "{w.art}"\n')
    assert cli.main(["--config", str(cfg), "recover"]) == 0
    assert "pilot.db: revoked 0 outstanding authorization(s)" in capsys.readouterr().out


@pytest.mark.parametrize("sig", [signal.SIGTERM, signal.SIGINT, signal.SIGHUP], ids=lambda s: s.name)
def test_a_signal_waits_for_no_lock_that_the_thread_it_interrupts_may_hold(tmp_path, gates_open, handlers, sig):
    """See the same test of the sender (test_sender.py)."""
    w, seconds = PilotWorld(tmp_path), []
    halt = Interrupted(sig, lambda: len(seconds) >= 2)
    out = w.start(w.preview(), lambda a: False, ready=lambda a: a.run.after.append(seconds.append), signals=True, halt=halt)
    assert halt.returned and out["ended"] == "stopped by a signal" and out["pilot_stopped"] and out["unresolved"] == [] and len(seconds) <= 4
    led = w.ledger()
    assert led.get_meta("pilot_armed") and led.armed() == [] and led.get_meta("pilot_stopped")
    led.close()


def test_a_signal_whose_handler_can_start_no_thread_ends_the_run_all_the_same(tmp_path, gates_open, handlers):
    w, seconds = PilotWorld(tmp_path), []

    def second(s):
        seconds.append(s)
        if len(seconds) == 2:
            signal_that_can_start_no_thread(signal.SIGTERM)
    out = w.start(w.preview(), lambda a: False, ready=lambda a: a.run.after.append(second), signals=True)
    assert out["ended"] == "stopped by a signal" and out["pilot_stopped"] and out["unresolved"] == [] and len(seconds) <= 4


def test_an_armed_pilot_whose_process_died_is_stopped_by_the_next_start(tmp_path, gates_open, capsys):
    """A process that died without running its own ending (power loss): the ledger says armed and not stopped. The
    service's recovery stops it for good; the pilot's own command refuses the used ledger either way."""
    w = PilotWorld(tmp_path)
    p = w.preview()
    control, led = L.Ledger(w.control, clock=w.clock), L.Ledger(os.path.join(w.state, "pilot.db"), writer=True, clock=w.clock)
    kw = pilot_live.evidence(w.state, w.clock() // 1000)["gate_kw"]
    permit, _ = pilot.arm(w.connect_api(), control, led, w.art, run_id=p["run_id"], approval=p["approval_phrase"], account="acct-1", account_reconciled=True, **kw)
    assert permit.env == "prod" and permit.tickers == frozenset([BTC])
    led.close()                                                                   # ... and the process is gone
    control.close()
    with pytest.raises(pilot.PilotBlocked, match="already been used"):
        w.start(p, lambda a: True)
    cfg = tmp_path / "c.toml"
    cfg.write_text(f'state_dir = "{w.state}"\nartifacts_dir = "{w.art}"\n')
    assert cli.main(["--config", str(cfg), "recover"]) == 0
    assert "armed pilot stopped for good (restart)" in capsys.readouterr().out
    led = w.ledger()
    assert led.get_meta("pilot_stopped") == "restart" and w.ex.create_calls == 0
    led.close()


# ------------------------------------------------------------------------------------------ the commands
def test_the_gates_read_stage_b_from_the_sender_s_record_once_the_sender_is_configured(tmp_path, capsys, monkeypatch):
    """Found by the continuous rehearsal (tests/test_btc_continuous.py): `kt pilot gates` read Stage B from the engine
    user's own record, which the migration supersedes, so it listed a qualifying Stage B as missing while the sender's
    preview passed. With `[pilot] sender_state_dir` the sender's user reads the sender's record; any other user lists
    Stage B as judged at the sender's preview, as the account is. Every other gate is stubbed to the account alone."""
    state, sender_dir = tmp_path / "state", tmp_path / "sender"
    state.mkdir()
    sender_dir.mkdir()
    cfg = tmp_path / "c.toml"
    plain = f'state_dir = "{state}"\nartifacts_dir = "{tmp_path / "artifacts"}"\n[pilot]\nenabled = true\n'
    seen = []
    monkeypatch.setattr(pilot_live, "stage_b_on_record", lambda folder: seen.append(str(folder)) or str(folder) == str(sender_dir))
    monkeypatch.setattr(pilot, "gates", lambda control, art, *, stage_b_passed=False, **kw: ["account: not reconciled"] + (
        [] if stage_b_passed else ["stage B: no reconciled real-money production execution test on record"]))

    def gates(text):
        cfg.write_text(text)
        code = cli.main(["--config", str(cfg), "pilot", "gates"])
        return code, capsys.readouterr().out
    # no sender configured: the engine user's own record, as before (here it holds no proof)
    code, out = gates(plain)
    assert code == 1 and "PILOT: BLOCKED" in out and "stage B: no reconciled" in out and seen == [str(state)], out
    # the sender's user (the owner of its folder): the sender's record decides, and it holds the proof
    seen.clear()
    code, out = gates(plain + f'sender_state_dir = "{sender_dir}"\n')
    assert code == 0 and "stage B:" not in out and seen[-1] == str(sender_dir), out
    # any other user cannot read that record: Stage B is not judged here, and is not a blocker read from files
    seen.clear()
    monkeypatch.setattr(cli, "_sender_side", lambda cfg: False)
    code, out = gates(plain + f'sender_state_dir = "{sender_dir}"\n')
    assert code == 0 and cli.STAGE_B_NOT_JUDGED_HERE in out and "stage B: no reconciled" not in out, out
    assert str(sender_dir) not in seen, seen


def test_the_commands_are_disabled_in_configuration_and_the_rehearsal_runs_offline(tmp_path, capsys, monkeypatch):
    state = tmp_path / "state"
    state.mkdir()
    cfg = tmp_path / "c.toml"
    cfg.write_text(f'state_dir = "{state}"\nartifacts_dir = "{tmp_path / "artifacts"}"\n')
    base = ["--config", str(cfg)]
    called = []
    monkeypatch.setattr(cli, "_connect", lambda cfg, env, **kw: called.append(env))
    assert cli.main(base + ["pilot", "preview", "--ticker", BTC]) == 2
    assert cli.main(base + ["pilot", "run", "--run-id", "pilot-x", "--approval-file", str(tmp_path / "no-such-file")]) == 2
    err = capsys.readouterr().err
    assert err.count("the pilot is disabled in configuration (pilot.enabled is false)") == 2 and called == []
    assert cli.main(base + ["pilot", "gates"]) == 1
    out = capsys.readouterr().out
    for why in ("release:", "model: Strategy A artifact not imported and approved", "parity:", "input options:", "shadow: no record of healthy shadow operation",
                "safety: no record of a passing safety-test run", "account: not reconciled", "stage B:", "config: pilot.enabled is false"):
        assert why in out, why
    assert cli.main(base + ["pilot", "report"]) == 0
    assert json.loads(capsys.readouterr().out) == {"pilot_ledger": None, "reports_on_disk": []}
    assert cli.main(base + ["pilot", "rehearse", "--stand-in", "--through-runner"]) == 0
    out = capsys.readouterr().out
    assert "SCRIPTED STAND-IN" in out and "not Strategy A" in out and "MOCK exchange" in out and "STATUS: RECONCILED" in out
    assert "sent to the MOCK exchange 6" in out and "SYNPIPE-B (no paper pilot" in out and "REHEARSAL FAILED" not in out
    monkeypatch.setattr(safety, "run", lambda control: {"passed": False, "summary": "1 failed"})
    assert cli.main(base + ["safety-check"]) == 1 and "NOT PASSED" in capsys.readouterr().out
    # Enabled in configuration alone arms nothing: every gate still refuses, before the client is even made.
    cfg.write_text(cfg.read_text() + "[pilot]\nenabled = true\n")
    assert cli.main(base + ["pilot", "preview", "--ticker", BTC]) == 2
    assert "pilot blocked:" in capsys.readouterr().err and called == []
    assert cli.main(base + ["status"]) == 0
    st = json.loads(capsys.readouterr().out)
    assert st["pilot_enabled_in_config"] is True and any(b.startswith("release:") for b in st["pilot_blockers"])


def test_while_the_options_adapter_is_disabled_the_pilot_refuses_before_it_arms_and_its_authorization_stays_unspent(tmp_path, gates_open, monkeypatch):
    """The route itself, as built (Prompt 22): `series.live_run` builds the options input's transports before any
    process, connection or arm, and the disabled adapter refuses there. The previewed authorization is not spent, the
    ledger holds no arm, no intent and no stop, the exchange saw neither order nor request, and no venue was opened."""
    from kalshi_trading.strategy_a import deribit
    monkeypatch.setattr(series, "options_inputs", REAL_OPTIONS_INPUTS)
    w = PilotWorld(tmp_path)
    p = w.preview()
    calls_at_preview = len(w.calls)
    with pytest.raises(deribit.AdapterDisabled, match=r"disabled \(deribit.ENABLED is False\)"):
        w.start(p, lambda a: True)
    assert getattr(w, "assembly", None) is None and w.sockets == [] and w.ex.orders == {} and w.ex.by_client == {}
    assert not [c for c in w.calls[calls_at_preview:] if "order" in str(c).lower()]
    led = w.ledger()
    try:
        assert led.intents() == [] and led.get_meta("pilot_armed") is None and led.get_meta("pilot_stopped") is None
        row = led.db.execute("SELECT * FROM authorizations WHERE run_id=?", (p["run_id"],)).fetchone()
        assert row is not None and row["consumed_ts"] is None and row["revoked_ts"] is None
    finally:
        led.close()


# ------------------------------------------------------------------------------------------ the launch criteria at the preview and at the arm
def test_the_pilots_preview_its_arm_and_the_displayed_gates_refuse_on_the_judges_reason(tmp_path, gates_open):
    w = PilotWorld(tmp_path)
    now = w.clock() // 1000
    # the gates as `kt status` and `kt pilot gates` show them, and the preview: a record whose eighth market had no model value
    shadow_record(w.state, eight(now - 60, evidence=dict(no_value=range(900))))
    control = L.Ledger(w.control, clock=w.clock)
    try:
        shown = cli._pilot_gates({"state_dir": w.state, "artifacts_dir": w.art, "pilot": {"enabled": True}}, control)
    finally:
        control.close()
    why = "the model gave a valid, finite, on-time value on a whole history in 0 of the 898 seconds the frozen rule schedules"
    assert [b for b in shown if b.startswith("shadow:")] == [f"shadow: KXBTC15M-T07: {why} (decided 898, with a row 898, with a finite value 0, "
                                                              "on time 898, on a whole history 898); first at second 0: no finite value in [0, 1]"]
    with pytest.raises(pilot.PilotBlocked, match="in 0 of the 898 seconds the frozen rule schedules"):
        w.preview()
    assert w.connected == 0 and w.ex.create_calls == 0                        # refused from files: nothing connected, no key bound
    # a record with nothing lacking is previewed ...
    shadow_record(w.state, eight(now - 60))
    p = w.preview()
    # ... and between the preview and the arm the run reports a market whose frozen orders met a book the frozen code could not read
    shadow_record(w.state, eight(now - 60, evidence=dict(orders={60: ("yes", "unavailable")})))
    with pytest.raises(pilot.PilotBlocked, match="1 of the 1 orders given to the frozen one-second code met a book it could not read"):
        w.start(p, lambda a: True)
    led = w.ledger()
    assert led.get_meta("pilot_armed") is None and w.ex.create_calls == 0 and w.sockets == []          # nothing armed, sent or opened
    led.close()
