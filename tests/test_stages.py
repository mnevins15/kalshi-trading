"""Production stages A (read-only) and B (one real order), exercised on the mock and a fake transport only."""
import ast
import dataclasses
import json
import os
from decimal import Decimal as D

import pytest

from kalshi_trading import cli, guards, kalshi_client as kc, ledger as L
from kalshi_trading.engine import PermitError
from kalshi_trading.exchange import MockExchange
from kalshi_trading.fees import FeeBook, FeeSchedule
from kalshi_trading.modes import pilot, prodcheck, prodread

from conftest import Clock, stage_b_on

PC = "KXHIGHNY-TEST-1"


def rig(tmp_path, env="mock"):
    clock = Clock()
    ex = MockExchange(clock=clock)
    ex.env = env
    ex.add_market(PC, category="Climate and Weather", title="Highest temperature in NYC today?")
    ex.set_book(PC, yes_asks=[(D("0.10"), D("5"))])
    led = L.Ledger(str(tmp_path / "prodcheck.db"), writer=True, clock=clock)
    book = FeeBook([FeeSchedule("KXHIGHNY", D("0.07"), "t", "n/a", verified=True)], membership_confirmed=True)
    stage_b_on(led, tmp_path)
    return ex, led, book, clock


def stage_a(ex, led, book, **kw):
    return prodread.read_check(ex, led, book, account="acct", ticker=PC, sleep=lambda s: None, **kw)


def test_stage_a_is_read_only_and_records_a_pass_without_storing_the_balance(tmp_path):
    ex, led, book, _ = rig(tmp_path)
    r = stage_a(ex, led, book)
    assert r["passed"] and r["writes_attempted"] == 0 and ex.create_calls == 0
    assert r["info"]["latency_ms"]["samples"] == 5 and r["info"]["flat"] and r["info"]["fee_rule_ready"]
    stored = led.get_meta("stage_a")
    assert "100" not in stored and json.loads(stored)["account"] == "acct"
    assert prodread.require_stage_a(led, env="mock", account="acct")["passed"]


@pytest.mark.parametrize("ticker", ["KXBTC15M-27JAN051500-00", "KXBTCD-27JAN0517-T1", "KXETH-27JAN05"])
def test_stage_a_refuses_crypto_tickers_before_any_request(tmp_path, ticker):
    ex, led, book, _ = rig(tmp_path)

    class Spy(MockExchange):
        def __getattribute__(self, name):
            if name.startswith("get_") or name == "resting_orders":
                raise AssertionError("request attempted")
            return super().__getattribute__(name)
    with pytest.raises(guards.IsolationError):
        prodread.read_check(Spy(), led, book, account="acct", ticker=ticker, sleep=lambda s: None)
    assert led.get_meta("stage_a") is None


def test_stage_a_fails_on_crypto_metadata_wrong_identity_or_read_errors(tmp_path):
    ex, led, book, _ = rig(tmp_path)
    ex.add_market("KXHIGHNY-TEST-2", category="Crypto")
    assert not prodread.read_check(ex, led, book, account="acct", ticker="KXHIGHNY-TEST-2", sleep=lambda s: None)["passed"]
    ex.account_identity = lambda: "user-1"
    assert stage_a(ex, led, book)["passed"] and led.get_meta("exchange_user_id") == "user-1"
    assert not stage_a(ex, led, book, expected_user_id="user-2")["passed"]
    ex.account_identity = lambda: "user-9"                               # credentials now belong to a different user
    assert not stage_a(ex, led, book)["passed"]
    ex.account_identity = lambda: "user-1"
    ex.execution_read_fault = OSError("down")                            # the execution key's own read fails
    r = stage_a(ex, led, book)
    assert not r["passed"] and "OSError" in [c for c in r["checks"] if c["check"] == "execution_read"][0]["detail"]
    with pytest.raises(prodread.StageARequired):
        prodread.require_stage_a(led, env="mock", account="acct")
    ex.execution_read_fault = None
    ex.key_role, ex.key_id, ex.data_key_id = "data", "mock-data-key", None     # the data key's own Stage A reads the balance
    ex.get_balance = lambda: (_ for _ in ()).throw(OSError("down"))
    r = stage_a(ex, led, book)
    assert not r["passed"] and "OSError" in [c for c in r["checks"] if c["check"] == "balance"][0]["detail"]


def test_stage_a_refuses_a_client_that_holds_a_write_permit_or_a_demo_client(tmp_path):
    ex, led, book, _ = rig(tmp_path)
    ex._permit = object()
    with pytest.raises(guards.IsolationError):
        stage_a(ex, led, book)
    ex._permit, ex.env = None, "demo"
    with pytest.raises(guards.IsolationError):
        stage_a(ex, led, book)


def test_stage_b_requires_a_recent_stage_a_for_the_same_account(tmp_path):
    ex, led, book, clock = rig(tmp_path)
    kw = dict(ticker=PC, side="yes", count="1", limit="0.15")
    with pytest.raises(prodcheck.CheckRefused, match="Stage A"):
        prodcheck.preview(ex, led, book, account="acct", **kw)
    stage_a(ex, led, book)
    with pytest.raises(prodcheck.CheckRefused, match="Stage A"):              # other key / subaccount
        prodcheck.preview(ex, led, book, account="other", **kw)
    clock.t += prodread.MAX_AGE_MS + 1
    with pytest.raises(prodcheck.CheckRefused, match="24 hours"):
        prodcheck.preview(ex, led, book, account="acct", **kw)
    stage_a(ex, led, book)
    p = prodcheck.preview(ex, led, book, account="acct", **kw)
    ex.execution_read_fault = OSError("down")                                 # a later failing Stage A closes the gate
    stage_a(ex, led, book)
    with pytest.raises(prodcheck.CheckRefused, match="Stage A"):
        prodcheck.execute(ex, led, book, run_id=p["run_id"], approval=p["approval_phrase"], account="acct",
                          stop_file=str(tmp_path / "STOP"))
    assert ex.create_calls == 0


def test_stage_b_pass_is_a_pilot_gate_and_needs_a_reconciled_production_fill(tmp_path):
    ex, led, book, _ = rig(tmp_path, env="prod")
    control = L.Ledger(str(tmp_path / "control.db"))
    assert any(b.startswith("stage B") for b in pilot.gates(control, str(tmp_path)))
    stage_a(ex, led, book)
    assert not prodcheck.stage_b_passed(led)
    p = prodcheck.preview(ex, led, book, ticker=PC, side="yes", count="2", limit="0.15", account="acct")
    r = prodcheck.execute(ex, led, book, run_id=p["run_id"], approval=p["approval_phrase"], account="acct",
                          stop_file=str(tmp_path / "STOP"))
    assert r["fill_confirmed"] and r["position_reconciled"] and ex.create_calls == 1
    assert prodcheck.stage_b_passed(led)
    assert not any(b.startswith("stage B") for b in pilot.gates(control, str(tmp_path), stage_b_passed=True))
    assert pilot.gates(control, str(tmp_path), stage_b_passed=True)           # everything else still blocks the pilot
    led.halt("test")
    assert not prodcheck.stage_b_passed(led)


def test_zero_fill_does_not_count_as_stage_b(tmp_path):
    ex, led, book, _ = rig(tmp_path, env="prod")
    stage_a(ex, led, book)
    p = prodcheck.preview(ex, led, book, ticker=PC, side="yes", count="1", limit="0.05", account="acct")
    r = prodcheck.execute(ex, led, book, run_id=p["run_id"], approval=p["approval_phrase"], account="acct",
                          stop_file=str(tmp_path / "STOP"))
    assert r["submitted"] and not r["fill_confirmed"] and not prodcheck.stage_b_passed(led)


def test_follow_up_without_a_local_ledger_reads_the_exchange_only(tmp_path):
    ex, led, book, _ = rig(tmp_path, env="prod")
    stage_a(ex, led, book)
    p = prodcheck.preview(ex, led, book, ticker=PC, side="yes", count="2", limit="0.15", account="acct")
    r = prodcheck.execute(ex, led, book, run_id=p["run_id"], approval=p["approval_phrase"], account="acct",
                          stop_file=str(tmp_path / "STOP"))
    before = ex.create_calls
    f = prodcheck.follow_up_exchange_only(ex, r["order_id"])
    assert f["fill_confirmed"] and not f["settled"] and f["filled"] in ("2", "2.00") and not f["settlement_reconciled"]
    ex.settle(PC, "yes")
    f = prodcheck.follow_up_exchange_only(ex, r["order_id"])
    assert f["settled"] and f["result"] == "yes" and D(f["net_pnl"]) > 0 and f["excluded_from_strategy_metrics"]
    # its fills not listed yet, beside the settlement: what the settlement paid is no profit, and no figure is made of it
    ex.hide_fills_for = 1
    f = prodcheck.follow_up_exchange_only(ex, r["order_id"])
    assert (f["filled"], f["cost"], f["fee"], f["net_pnl"]) == (None,) * 4 and {k: D(v) for k, v in f["listed_now"].items()} == dict(filled=0, cost=0, fee=0)
    assert (f["fill_confirmed"], f["settled"]) == (False, True) and "The P&L is not stated" in f["note"]
    assert "The outcome is not stated: the order reads executed with 2 filled, and its listed fills add up to 0" in f["note"]
    with pytest.raises(prodcheck.CheckRefused):
        prodcheck.follow_up_exchange_only(ex, "no-such-order")
    assert ex.create_calls == before


def test_the_exchanges_lists_alone_never_show_a_zero_as_an_outcome(tmp_path):
    """The order really filled; every list is behind it: canceled, nothing filled, no fill, no position. Read without this
    machine's record, that is only what is listed now. (Until this version it was printed as `filled 0`.)"""
    ex, led, book, _ = rig(tmp_path, env="prod")
    stage_a(ex, led, book)
    p = prodcheck.preview(ex, led, book, ticker=PC, side="yes", count="2", limit="0.15", account="acct")
    r = prodcheck.execute(ex, led, book, run_id=p["run_id"], approval=p["approval_phrase"], account="acct", stop_file=str(tmp_path / "STOP"))
    real, fills = ex.get_order, ex.get_fills
    ex.get_order, ex.get_fills = (lambda oid: dataclasses.replace(real(oid), status="canceled", filled=D(0))), (lambda **k: ([], None))
    f = prodcheck.follow_up_exchange_only(ex, r["order_id"])
    assert (f["order_status"], f["filled"], f["cost"], f["fee"], f["net_pnl"], f["fill_confirmed"]) == ("canceled", None, None, None, None, False)
    assert D(f["listed_now"]["filled"]) == 0 and "Records read later can be behind" in f["note"] and "record of the order was not used" in f["source"]
    # one fill of the two, consistently: still no outcome; and the whole order, but one of its fees is not listed yet
    ex.get_order = lambda oid: dataclasses.replace(real(oid), status="canceled", filled=D(1))
    ex.get_fills = lambda **k: ([dataclasses.replace(x, count=D(1)) for x in fills(**k)[0]], None)
    f = prodcheck.follow_up_exchange_only(ex, r["order_id"])
    assert f["filled"] is None and D(f["listed_now"]["filled"]) == 1 and "show 1 of 2 filled" in f["note"]
    ex.get_order, ex.get_fills = (lambda oid: dataclasses.replace(real(oid), fees=D("0.05"))), fills
    f = prodcheck.follow_up_exchange_only(ex, r["order_id"])
    assert f["filled"] is None and "the order reports fees of 0.05, and its listed fills" in f["note"]
    ex.get_order = real
    assert D(prodcheck.follow_up_exchange_only(ex, r["order_id"])["filled"]) == 2


def test_real_client_stage_a_then_gate_binding(tmp_path):
    """The real client against a fake transport: Stage A makes only GETs, and its record is what opens the gate."""
    calls = []
    market = {"market": {"ticker": PC, "event_ticker": "KXHIGHNY-TEST", "status": "active", "title": "NYC high",
                         "close_time": "2031-01-01T00:00:00Z",
                         "price_ranges": [{"start": "0.0000", "end": "1.0000", "step": "0.0100"}]}}
    routes = {"/portfolio/balance": {"balance_dollars": "12.3400"}, "/portfolio/orders": {"orders": [], "cursor": ""},
              "/account/limits": {"usage_tier": "basic"}, f"/markets/{PC}": market,
              "/events/KXHIGHNY-TEST": {"event": {"series_ticker": "KXHIGHNY", "title": "NYC high temp"}},
              "/series/KXHIGHNY": {"series": {"category": "Climate and Weather", "fee_type": "quadratic", "fee_multiplier": 1}},
              "/portfolio/positions": {"market_positions": [], "cursor": ""}, "/portfolio/fills": {"fills": [], "cursor": ""},
              "/api_keys": {"api_keys": [{"api_key_id": "kid", "scopes": ["read", "write::trade"], "subaccount": 0},
                                         {"api_key_id": "data-kid", "scopes": ["read"]}]}}

    def transport(method, host, path, headers, body):
        calls.append((method, host, path, headers["KALSHI-ACCESS-KEY"]))
        return 200, json.dumps(routes[path.split("?")[0].removeprefix("/trade-api/v2")]).encode()
    clock = Clock()

    def client(kid, role, account):
        return kc.KalshiClient("prod", account, kid, lambda m: "sig", transport=transport, clock=lambda: clock.t / 1000,
                               key_role=role, data_key_id="data-kid" if role == "execution" else None)
    c = kc.TwoKeyClient(client("data-kid", "data", "prod-key-ddd-sub0"), client("kid", "execution", "prod-key-abc-sub0"))
    led = L.Ledger(str(tmp_path / "prodcheck.db"), writer=True, clock=clock)
    r = prodread.read_check(c, led, FeeBook([]), account=c.account, ticker=PC, sleep=lambda s: None)
    assert r["passed"], r["checks"]
    # Stage A reads and nothing else, and every read goes to the READ host: the trading host is never asked
    assert calls and all(m == "GET" and h == "external-api-read.kalshi.com" for m, h, _, _ in calls)
    # the data key read the key list and everything else; the execution key signed one request, its own balance read
    assert ("GET", "external-api-read.kalshi.com", "/trade-api/v2/api_keys", "data-kid") in calls
    assert [x for x in calls if x[3] == "kid"] == [("GET", "external-api-read.kalshi.com", "/trade-api/v2/portfolio/balance?subaccount=0", "kid")]
    assert calls.index(("GET", "external-api-read.kalshi.com", "/trade-api/v2/api_keys", "data-kid")) < calls.index(
        ("GET", "external-api-read.kalshi.com", "/trade-api/v2/portfolio/balance?subaccount=0", "kid"))
    assert r["key_scopes"] == ["read", "write::trade"] and r["key_fingerprint"] == kc.keyscope.fingerprint("kid")
    assert r["key_subaccount_lock"] == 0 and r["execution_read"] is True and r["data_key_lock"] == "absent"
    assert r["info"]["fee_rule_ready"] is False                              # no verified fee rule: Stage B would refuse
    c.open_write_gate(prodread.latest(led, "execution"))
    other = client("kid2", "execution", "prod-key-zzz-sub0")
    with pytest.raises(PermitError):
        other.open_write_gate(prodread.latest(led, "execution"))             # rotated key: Stage A must be repeated
    data = kc.KalshiClient("prod", "prod-key-abc-sub0", "data-kid", lambda m: "sig", transport=transport, clock=lambda: clock.t / 1000)
    with pytest.raises(PermitError, match="data key"):
        data.open_write_gate(prodread.latest(led, "execution"))              # the data key never writes, whatever is on record


def test_cli_production_stages_are_off_by_default(tmp_path, capsys, monkeypatch):
    for v in ("KALSHI_PROD_KEY_ID", "KALSHI_PROD_PRIVATE_KEY_FILE", "KALSHI_PROD_PRIVATE_KEY_PEM"):
        monkeypatch.delenv(v, raising=False)
    cfg = tmp_path / "c.toml"
    cfg.write_text(f'state_dir = "{tmp_path / "state"}"\nartifacts_dir = "{tmp_path / "art"}"\n')
    base = ["--config", str(cfg)]
    assert cli.main(base + ["prod", "read-check", "--ticker", PC]) == 2
    assert cli.main(base + ["prodcheck", "status", "--order-id", "x"]) == 2
    assert "disabled" in capsys.readouterr().out
    cfg.write_text(cfg.read_text() + "[production]\nread_enabled = true\n")
    assert cli.main(base + ["prod", "read-check", "--ticker", PC]) == 2      # enabled, but no credentials configured
    assert cli.main(base + ["prodcheck", "preview", "--ticker", PC, "--side", "yes", "--count", "1", "--limit", "0.1"]) == 2
    assert cli.main(base + ["status"]) == 0
    out = capsys.readouterr().out
    assert '"stage_b_reconciled_execution_on_record": false' in out and "stage B" in out


@pytest.mark.parametrize("table, key", [("production", "read_enabled"), ("prodcheck", "enabled"), ("pilot", "enabled"), ("backfill", "enabled"),
                                        ("fee_schedule", "membership_confirmed")])
@pytest.mark.parametrize("value", ['"false"', '"true"', "1", "0", '"no"', "[]"])
def test_a_switch_that_is_not_the_boolean_true_or_false_is_an_error_before_any_command_runs(tmp_path, capsys, table, key, value):
    """`enabled = "false"` is a text, and a text is "truthy": read as it used to be, it switched the stage ON."""
    cfg = tmp_path / "kt.toml"
    cfg.write_text(f'state_dir = "{tmp_path / "state"}"\nartifacts_dir = "{tmp_path / "artifacts"}"\n[{table}]\n{key} = {value}\n')
    for command in (["status"], ["prod", "read-check", "--ticker", PC], ["prodcheck", "status", "--order-id", "x"], ["disarm"]):
        assert cli.main(["--config", str(cfg), *command]) == 2
        err = capsys.readouterr().err
        assert f"configuration: [{table}] {key} must be true or false, written without quotes" in err and "Nothing is switched on" in err
    assert not os.path.exists(tmp_path / "state")                # refused before anything was made or read
    with pytest.raises(ValueError):
        cli._switch(str(cfg), table, key)


def test_the_other_yes_or_no_settings_are_booleans_too(tmp_path, capsys):
    cfg = tmp_path / "kt.toml"
    cfg.write_text(f'state_dir = "{tmp_path / "state"}"\nartifacts_dir = "{tmp_path / "artifacts"}"\nstate_must_exist = "false"\n')
    assert cli.main(["--config", str(cfg), "status"]) == 2 and "state_must_exist must be true or false" in capsys.readouterr().err
    cfg.write_text(f'state_dir = "{tmp_path / "state"}"\nartifacts_dir = "{tmp_path / "artifacts"}"\nbackfill = true\n')
    assert cli.main(["--config", str(cfg), "status"]) == 2 and "[backfill] must be a table" in capsys.readouterr().err
    rule = dict(series="KXHIGHNY", taker_rate="0.07", source="s", as_of="2027-01-05")
    for flag in ("verified", "fractional_fills"):
        for value in ("false", "true", 1, 0, None):
            with pytest.raises(ValueError, match=f"fee schedule: {flag} must be true or false"):
                FeeBook.from_config([dict(rule, **{flag: value})], {})
    with pytest.raises(ValueError, match="fee schedule: membership_confirmed must be true or false"):
        FeeBook.from_config([rule], dict(membership_confirmed="false"))
    book = FeeBook.from_config([dict(rule, verified=True, fractional_fills=False)], dict(membership_confirmed=True))
    assert book.membership_confirmed is True and book.for_ticker("KXHIGHNY-X").verified is True


def test_stage_a_module_cannot_reach_strategy_or_research_code():
    forbidden = {"strategy", "replay", "shadow", "pilot", "pilot_core", "measure", "importer", "health", "demo",
                 "feeds", "live_loop", "engine"}
    src = open(os.path.join("src", "kalshi_trading", "modes", "prodread.py")).read()
    names = set()
    for node in ast.walk(ast.parse(src)):
        if isinstance(node, ast.ImportFrom):
            names |= {a.name for a in node.names} | set((node.module or "").split("."))
        elif isinstance(node, ast.Import):
            names |= {a.name for a in node.names}
    assert not names & forbidden
    assert "create_order" not in src and "bind_permit" not in src
