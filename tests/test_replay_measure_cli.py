import copy
import json
import os
from decimal import Decimal as D

import pytest

from conftest import FakeTerminal
from kalshi_trading import cli, guards, measure
from kalshi_trading.modes import replay

FX = "fixtures/synthetic/basic.json"


@pytest.fixture(scope="module")
def fx():
    return replay.load_fixture(FX)


@pytest.fixture(scope="module")
def golden():
    with open("fixtures/synthetic/basic.expected.json") as fh:
        return json.load(fh)


@pytest.fixture(scope="module")
def run(fx, tmp_path_factory):
    return replay.run_replay(fx, str(tmp_path_factory.mktemp("replay")), simulate_actual=True)


def test_end_to_end_offline_run_reconciles(run):
    rep = run["reconciliation"]
    assert rep["reconciled"] and rep["problems"] == []
    assert run["n_decisions"] == 900 and run["n_signals"] > 0 and rep["fills"] > 0
    assert rep["cash"]["expected"] == rep["cash"]["exchange"]
    assert rep["markets"][0]["settled"] and rep["markets"][0]["net_pnl"] is not None
    for b in rep["budgets"]:
        assert b["charged"] <= D("5")
    assert run["model_pin"].startswith("SYNTHETIC")


def test_decisions_match_golden_exactly(fx, golden):
    got = [d.as_dict() for d in replay.decisions_for(fx)]
    assert replay.compare_decisions(got, golden["decisions"]) == {"match": True, "compared": 900}


def test_simulated_arrival_fills_match_golden_separately(run, golden):
    got = {"|".join(map(str, k)): v for k, v in run["frozen"].items()}
    assert replay.compare_fills(got, golden["fills"])["match"]
    k = sorted(golden["fills"], key=lambda s: int(s.split("|")[1]))[3]
    bad = copy.deepcopy(got)
    bad[k]["avg_price"] = "0.01"
    bad[k]["status"] = "filled"
    r = replay.compare_fills(bad, golden["fills"])
    assert not r["match"] and r["key"] == k


def test_earliest_divergent_event_is_reported(fx, golden):
    got = [d.as_dict() for d in replay.decisions_for(fx)]
    idx = [i for i, d in enumerate(got) if d["side"]]
    a = copy.deepcopy(got)
    a[idx[5]]["limit"] = str(D(a[idx[5]]["limit"]) + D("0.01"))
    a[idx[2]]["side"] = "no" if a[idx[2]]["side"] == "yes" else "yes"
    r = replay.compare_decisions(a, golden["decisions"])
    assert not r["match"] and r["index"] == idx[2] and r["field"] == "side" and r["ts"] == got[idx[2]]["ts"]
    b = copy.deepcopy(got)
    b[idx[0]]["features"]["value_yes"] = str(D(b[idx[0]]["features"]["value_yes"]) + D("0.0004"))
    assert replay.compare_decisions(b, golden["decisions"], {"value_yes": "0.001"})["match"]
    r = replay.compare_decisions(b, golden["decisions"], {"value_yes": "0.0001"})
    assert r["field"] == "feature:value_yes" and r["index"] == idx[0]
    assert replay.compare_decisions(got[:-1], golden["decisions"])["field"] == "length"


def test_parity_gate_blocks_btc_on_mismatch_incomplete_or_synthetic():
    ok = {"match": True}
    assert replay.parity_gate(True, ok, ok, True)["btc_parity_verified"]
    for args in ((False, ok, ok, True), (True, {"match": False}, ok, True), (True, ok, {"match": False}, True),
                 (True, ok, ok, False)):
        g = replay.parity_gate(*args)
        assert not g["btc_parity_verified"] and g["blockers"]


def test_late_hourly_update_cannot_change_earlier_decisions(fx):
    """Look-ahead correction: an hourly value stamped early but received late is unusable before it arrives."""
    base = replay.decisions_for(fx)
    m = fx["market"]
    arrive = m["open_ts"] + 400_000
    late = dict(recv_ts=arrive, source_ts=m["open_ts"] + 100_000, source="hourly", seq=10_000, prob="0.99")
    fx2 = copy.deepcopy(fx)
    fx2["events"].append(late)
    got = replay.decisions_for(fx2)
    before = [(a.as_dict(), b.as_dict()) for a, b in zip(base, got) if a.ts < arrive]
    assert before and all(a == b for a, b in before)
    after = [(a, b) for a, b in zip(base, got) if a.ts >= arrive]
    assert any(a.as_dict() != b.as_dict() for a, b in after)                 # it does take effect once received
    # the same update with an honest (earlier) receive time would have changed earlier decisions
    fx3 = copy.deepcopy(fx)
    fx3["events"].append(dict(late, recv_ts=late["source_ts"]))
    assert any(a.as_dict() != b.as_dict() for a, b in zip(base, replay.decisions_for(fx3)) if a.ts < arrive)


def test_fixtures_inside_protected_window_or_unlabeled_are_rejected(fx):
    bad = copy.deepcopy(fx)
    bad["events"][0]["source_ts"] = guards.PROTECTED_START_MS + 5
    with pytest.raises(guards.IsolationError):
        replay.validate_fixture(bad)
    bad = copy.deepcopy(fx)
    bad["label"] = "real data"
    with pytest.raises(guards.IsolationError):
        replay.validate_fixture(bad)
    bad = copy.deepcopy(fx)
    bad["market"]["ticker"] = "KXBTC15M-26DEC201500-00"
    with pytest.raises(guards.IsolationError):
        replay.validate_fixture(bad)
    bad["market"]["ticker"] = "KXBTC15M-30JAN011500-00"
    with pytest.raises(guards.IsolationError):
        replay.validate_fixture(bad)                                          # synthetic must not look like BTC


def test_three_ledgers_share_keys_and_separate_cap_effect_from_execution_drag(run):
    m = run["measurement"]
    assert m["frozen"]["opportunities"] == run["n_signals"] == m["pilot"]["opportunities"] == m["actual"]["opportunities"]
    assert "SIMULATED" in m["actual_label"]
    assert m["frozen_minus_pilot_total"] == m["frozen"]["net_pnl"] - m["pilot"]["net_pnl"]      # the difference from ALL causes
    assert m["execution_drag_total"] == m["pilot"]["net_pnl"] - m["actual"]["net_pnl"]
    assert m["frozen"]["contracts"] > m["pilot"]["contracts"]               # the cap binds in this fixture
    rows = m["rows"]
    assert all(r["frozen_status"] and r["pilot_status"] for r in rows)       # blocked signals preserved
    assert any(r["pilot_status"] == "blocked" for r in rows)
    sent = [r for r in rows if r.get("decision_to_send_ms") is not None]
    assert sent and all(r["decision_to_send_ms"] == 2000 for r in sent)      # the simulated-actual latency
    assert any(r.get("own_orders_may_have_moved_book") for r in rows)
    day = m["by_day"]["2030-01-01"]
    assert day["shadow_vs_live_gap"] == m["execution_drag_total"] and "annualize" in m["disclaimer"]
    assert sum((r["frozen_minus_pilot"] for r in rows if r["frozen_minus_pilot"] is not None), D(0)) == m["frozen_minus_pilot_total"]
    # The cap effect is only the decisions the caps blocked (the same decision in both ledgers), at the frozen ledger's
    # figure for them; it is stated apart from the difference from all causes and is never that difference by name.
    capped = [r for r in rows if r["pilot_status"] == "blocked" and r["pilot_reason"] in ("cap", "pilot_stopped:cap")]
    assert capped and m["cap_effect"]["decisions_blocked_by_the_caps"] == len(capped)
    assert m["cap_effect"]["dollars"] == sum((r["frozen_pnl"] for r in capped), D(0)) and m["cap_effect"]["of_those_with_an_unknown_frozen_outcome"] == 0
    assert "cap_effect_total" not in m and all("cap_effect" not in r for r in rows)


def test_measure_compare_small_example():
    k1, k2, k3 = ("M", 1000, "yes"), ("M", 2000, "no"), ("M", 3000, "yes")
    f = lambda side, price, fee="0.01": dict(status="filled", side=side, filled="1", avg_price=price, fee=fee)  # noqa: E731
    miss = lambda side: dict(status="missed", side=side, filled="0", avg_price=None, fee="0")  # noqa: E731
    frozen = {k1: f("yes", "0.40"), k2: f("no", "0.30"), k3: f("yes", "0.50")}
    pilot = {k1: f("yes", "0.40"), k2: f("no", "0.30"), k3: dict(status="blocked", side="yes", filled="0", reason="cap")}
    actual = {k1: dict(miss("yes"), decision_ts=1000, send_ts=1040, ack_ts=1100),
              k2: dict(miss("no"), decision_ts=2000, send_ts=2030, ack_ts=2090), k3: pilot[k3]}
    m = measure.compare(frozen, pilot, actual, {"M": "yes"})
    assert m["frozen"]["net_pnl"] == D("0.59") - D("0.31") + D("0.49")
    assert m["pilot"]["net_pnl"] == D("0.28") and m["frozen_minus_pilot_total"] == D("0.49")
    assert m["cap_effect"]["dollars"] == D("0.49") and m["cap_effect"]["decisions_blocked_by_the_caps"] == 1    # here the cap is the only cause
    assert m["actual"]["net_pnl"] == 0 and m["execution_drag_total"] == D("0.28")
    assert m["missed_wins"] == dict(n=1, dollars=D("0.59")) and m["avoided_losses"] == dict(n=1, dollars=D("0.31"))
    assert m["rows"][0]["decision_to_send_ms"] == 40 and m["rows"][0]["send_to_ack_ms"] == 60
    assert measure.compare(frozen, pilot, None, {"M": "yes"})["execution_drag_total"] is None


def test_cli_offline_commands(tmp_path, capsys):
    cfg = tmp_path / "c.toml"
    cfg.write_text(f'state_dir = "{tmp_path}/state"\nartifacts_dir = "{tmp_path}/artifacts"\n')
    base = ["--config", str(cfg)]
    assert cli.main(base + ["replay"]) == 0
    assert "RECONCILED" in capsys.readouterr().out
    assert cli.main(base + ["import-model", "--zip", "nope.zip", "--expected-file", str(tmp_path / "none")]) == 2
    assert cli.main(base + ["prodcheck", "preview", "--ticker", "KXHIGHNY-1", "--side", "yes", "--count", "1",
                            "--limit", "0.1"]) == 2
    assert "disabled" in capsys.readouterr().out
    assert cli.main(base + ["demo", "order", "--ticker", "KXHIGHNY-1", "--side", "yes", "--count", "1",
                            "--limit", "0.1"]) == 2                           # no demo credentials configured
    assert cli.main(base + ["shadow", "check"]) == 1 and cli.main(base + ["pilot", "gates"]) == 1
    assert cli.main(base + ["ack-release", "--statement", "it is after the 30th", "--by", "owner", "--read-completed-at",
                            "2026-12-30T00:52:00Z", "--evidence", "made up, in a test"]) == 2
    assert cli.main(base + ["disarm"]) == 0 and os.path.exists(tmp_path / "state" / "STOP")
    assert cli.main(base + ["resume"]) == 2 and cli.main(base + ["resume", "--confirm", "REMOVE-STOP"]) == 0
    assert cli.main(base + ["status"]) == 0


def test_cli_prodcheck_enabled_in_config_still_needs_production_credentials(tmp_path, capsys, monkeypatch):
    """Stage B sends with the EXECUTION key only (read and write::trade, `sudo kt-exec-key`): with it absent, nothing
    is sent whatever the configuration says, and the refusal names what is missing."""
    cfg = tmp_path / "c.toml"
    cfg.write_text(f'state_dir = "{tmp_path}/state"\n[prodcheck]\nenabled = true\n')
    os.makedirs(tmp_path / "state")
    (tmp_path / "state" / "STOP").touch()
    assert cli.main(["--config", str(cfg), "prodcheck", "on"]) == 0           # recorded on, with its STOP switch set
    capsys.readouterr()
    monkeypatch.setattr(cli, "_ask_approval", lambda led, term: ("pc-" + "0" * 16, "APPROVE pc-" + "0" * 16 + " " + "0" * 16))
    monkeypatch.setattr(cli, "_terminal", FakeTerminal())                  # an approval typed: then the key is needed
    assert cli.main(["--config", str(cfg), "prodcheck", "execute"]) == 2
    err = capsys.readouterr().err
    assert "no execution key is installed (KALSHI_PROD_EXEC_KEY_ID and KALSHI_PROD_EXEC_PRIVATE_KEY_FILE" in err


def test_cli_phase2_commands(tmp_path, capsys):
    cfg = tmp_path / "c.toml"
    cfg.write_text(f'state_dir = "{tmp_path}/state"\n[fee_schedule]\nversion = "t1"\nmembership = "direct"\n'
                   '[[fees]]\nseries = "KXFOO"\ntaker_rate = "0.07"\nsource = "s"\nas_of = "2026-12-20"\n')
    base = ["--config", str(cfg)]
    assert cli.main(base + ["fees", "--ticker", "KXFOO-1", "--count", "1", "--limit", "0.40"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert (D(out["expected_fee_single_fill_at_limit"]), D(out["reservation"]), out["schedule_version"]) == \
        (D("0.0168"), D("0.04"), "t1")
    assert cli.main(base + ["fees", "--ticker", "KXBTC15M-27JAN051500-00", "--count", "1", "--limit", "0.40"]) == 2
    assert cli.main(base + ["replay"]) == 0
    capsys.readouterr()
    db = [p for p in os.listdir(tmp_path / "state") if p.startswith("replay-") and p.endswith(".db")][0]
    db = str(tmp_path / "state" / db)
    assert cli.main(base + ["resolve-unknown", "--db", db, "--intent", "x", "--filled", "0", "--answered-at", "2026-12-28T12:00:00Z",
                            "--statement", "s" * 50]) == 2
    assert "only the pilot's and Stage B's production ledgers" in capsys.readouterr().out
    assert cli.main(base + ["rebind", "--db", db, "--env", "demo", "--by", "o"]) == 2          # no --confirm
    assert cli.main(base + ["rebind", "--db", db, "--env", "demo", "--by", "o", "--confirm", "REBIND"]) == 2  # no creds
