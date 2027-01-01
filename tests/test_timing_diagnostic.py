"""The read-only timing diagnostic (`modes/timing_diagnostic.py`), against a plain-HTTP stand-in for the exchange on
127.0.0.1 (tests/local_venue.py) and on the pilot's own connection pool (`https_pool`). Nothing leaves this machine
(conftest forbids every other connection), no key is real (the client signs with a stand-in), and nothing here needs
`cryptography`. The times these tests see are loopback times: they show what the tool does and refuses, never how
long anything takes against the exchange."""
import ast
import inspect
import json
import os
import socket

import pytest

from kalshi_trading import cli
from kalshi_trading import https_pool as hp
from kalshi_trading import kalshi_client as kc
from kalshi_trading.modes import timing_diagnostic as td
from local_venue import READ_HOST, LocalServer, allow_loopback

T = "KXRAINNYC-27JAN31-T3"                         # made up: an unrelated, non-crypto market
ACCOUNT, KEY_ID, BALANCE, KEY_LISTED = "acct-7731", "data-key-0042", "987.65", "listed-key-9911"   # none may be shown


def ok(d):
    return 200, json.dumps(d).encode(), {}


class Venue:
    """The six reads, the key list and the balance, as the exchange's documented answers have them. `rate_limit_at`:
    429 from that request on. `category`: what the market's series says. `paged`: the order list answers in two pages."""

    def __init__(self, *, category="Climate and Weather", rate_limit_at=None, paged=False):
        self.category, self.rate_limit_at, self.paged = category, rate_limit_at, paged
        self.n = 0
        self.seen = []

    def __call__(self, method, path, headers, body, conn_no):
        self.n += 1
        self.seen.append((method, path.split("?", 1)[0], headers.get("KALSHI-ACCESS-KEY")))
        if self.rate_limit_at is not None and self.n >= self.rate_limit_at:
            return 429, b'{"error": {"code": "too_many_requests"}}', {}
        p = path.split("?", 1)[0]
        if p.startswith("/trade-api/v2/markets/"):
            return ok({"market": {"ticker": T, "event_ticker": "KXRAINNYC-27JAN31", "status": "active", "title": "Rain in New York?",
                                  "price_ranges": [{"start": "0.01", "end": "0.99", "step": "0.01"}], "close_time": "2027-01-31T23:00:00Z"}})
        if p.startswith("/trade-api/v2/events/"):
            return ok({"event": {"series_ticker": "KXRAINNYC", "title": "Rain in New York"}})
        if p.startswith("/trade-api/v2/series/"):
            return ok({"series": {"category": self.category, "title": "Rain"}})
        if p.endswith("/portfolio/positions"):
            return ok({"market_positions": [{"ticker": T, "position_fp": "4242.42"}], "cursor": ""})
        if p.endswith("/portfolio/orders"):
            if self.paged and "cursor=" not in path:
                return ok({"orders": [], "cursor": "page-2"})
            return ok({"orders": [], "cursor": ""})
        if p.endswith("/api_keys"):
            return ok({"api_keys": [{"api_key_id": KEY_LISTED, "name": "kt-data", "scopes": ["read"]}]})
        if p.endswith("/portfolio/balance"):
            return ok({"balance_dollars": BALANCE})
        return 404, b"{}", {}


@pytest.fixture
def venue(monkeypatch):
    allow_loopback(monkeypatch)
    made = []

    def make(**kw):
        v = Venue(**kw)
        s = LocalServer(v)
        made.append(s)
        return v, s
    yield make
    for s in made:
        s.close()


def client(server, *, role="data"):
    pool = hp.PooledTransport(READ_HOST, role=role, plain=True, connect_to=("127.0.0.1", server.port))   # the diagnostic reads: the read host
    return kc.KalshiClient("prod", ACCOUNT, KEY_ID, lambda m: "sig", transport=pool, key_role=role)


KEPT = dict(isolation=lambda: [], exec_active=lambda: False)                   # as on the server after the migration
FAST = dict(sleep=lambda s: None)


def run(api, **kw):
    return td.run(api, **{**dict(ticker=T, samples=3, interval_s=1.0), **KEPT, **FAST, **kw})


# ------------------------------------------------------------------------------------------- isolation
def test_isolation_names_root_the_execution_key_s_settings_its_folder_and_its_files(tmp_path):
    folder = tmp_path / "exec"
    folder.mkdir()
    key, env = folder / "kalshi-exec.key", folder / "env"
    key.write_text("not a key")
    env.write_text("KALSHI_PROD_EXEC_KEY_ID=x\n")
    every = td.isolation_problems(files=(str(key), str(env)), folder=str(folder), environ={"KALSHI_PROD_EXEC_KEY_ID": "x"}, euid=0,
                                  can=lambda p, m: True)
    assert len(every) == 5 and "runs as root" in every[0] and "KALSHI_PROD_EXEC_KEY_ID" in every[1]
    assert f"it can enter {folder}" in every[2] and every[3:] == [f"it can read {key}", f"it can read {env}"]
    # after the migration: the folder is root:kt-exec 0750 and the engine's user is not in kt-exec, so nothing in it can be reached
    assert td.isolation_problems(files=(str(key), str(env)), folder=str(folder), environ={}, euid=1000, can=lambda p, m: False) == []
    # no execution key on the machine at all: nothing to be kept from
    assert td.isolation_problems(files=(str(tmp_path / "none.key"),), folder=str(tmp_path / "none"), environ={}, euid=1000) == []
    assert td.EXEC_DIR == "/etc/kt/exec" and td.EXEC_FILES == ("/etc/kt/exec/kalshi-exec.key", "/etc/kt/exec/env")


def test_the_execution_key_s_paths_are_the_ones_the_deployment_installs_and_migrates():
    root = os.path.join(os.path.dirname(__file__), "..", "deploy")
    migrate = open(os.path.join(root, "admin", "kt-exec-migrate")).read()
    assert "root:kt-exec 0750" in migrate and "kalshi-exec.key to root:root 0600" in migrate     # what makes it isolated
    assert "LoadCredential=kalshi-exec.key:/etc/kt/exec/kalshi-exec.key" in open(os.path.join(root, "systemd", "kt-exec-sender@.service")).read()


def test_not_kept_from_the_execution_key_it_is_blocked_before_a_single_request(venue):
    v, s = venue()
    api = client(s)
    for problems in (["it can read /etc/kt/exec/kalshi-exec.key"], ["it runs as root, who can read every file"]):
        with pytest.raises(td.Blocked, match="not kept from the execution key.*Nothing was requested"):
            td.run(api, ticker=T, isolation=lambda: problems, exec_active=lambda: False, **FAST)
    assert v.n == 0 and s.connections == 0


@pytest.mark.parametrize("running,why", [(True, "a kt-exec unit"), (None, "could not tell")])
def test_beside_a_running_kt_exec_unit_or_when_that_cannot_be_told_it_does_not_start(venue, running, why):
    v, s = venue()
    with pytest.raises(td.Blocked, match=why):
        td.run(client(s), ticker=T, isolation=lambda: [], exec_active=lambda: running, **FAST)
    assert v.n == 0


def test_kt_exec_active_reads_systemd_s_list_and_says_none_when_it_cannot(monkeypatch):
    class R:
        def __init__(self, code, out):
            self.returncode, self.stdout = code, out
    monkeypatch.setattr(td.shutil, "which", lambda n: "/usr/bin/systemctl")
    assert td.kt_exec_active(run=lambda *a, **k: R(0, "kt-exec-sender@p1.service loaded active running\n")) is True
    assert td.kt_exec_active(run=lambda *a, **k: R(0, "")) is False
    assert td.kt_exec_active(run=lambda *a, **k: R(1, "")) is None
    monkeypatch.setattr(td.shutil, "which", lambda n: None)
    assert td.kt_exec_active() is None


def test_one_run_at_a_time_on_the_machine_and_no_file_is_made(tmp_path):
    name = b"\0kt-timing-diagnostic-test-" + str(os.getpid()).encode()
    held = td.single_instance(name)
    try:
        with pytest.raises(td.Blocked, match="another timing diagnostic is running"):
            td.single_instance(name)
    finally:
        held.close()
    td.single_instance(name).close()                                   # freed with the first
    assert td.LOCK_NAME.startswith(b"\0")                              # abstract: nothing on disk


# ------------------------------------------------------------------------------------------- bounds
@pytest.mark.parametrize("samples,interval,why", [
    (0, 2.0, "samples must be 1 to 30"), (31, 2.0, "samples must be 1 to 30"),
    (5, 0.5, "interval must be 1 to 10"), (5, 11.0, "interval must be 1 to 10"),
    (30, 3.0, "take longer than 90 s")])
def test_bounds_refuse_before_any_request(venue, samples, interval, why):
    v, s = venue()
    with pytest.raises(td.Blocked, match=why):
        td.run(client(s), ticker=T, samples=samples, interval_s=interval, **KEPT, **FAST)
    assert v.n == 0


def test_the_bounds_count_requests_tokens_and_time_at_the_documented_default_cost():
    b = td.bounds(20, 2.0, True)
    assert b["requests_at_most"] == 20 * 6 + 2 and b["one_at_a_time"]
    assert b["assumed_tokens"] == dict(per_request=10, read_bucket_in_all=1210, read_bucket_per_s=30.0, of_basic_read_per_s=200,
                                       balance_requests=1, source="the documented default cost; endpoint_costs not read")
    assert td.bounds(30, 1.0, False)["assumed_tokens"]["read_bucket_per_s"] == 60.0 == td.MAX_TOKENS_PER_S
    assert td.MAX_SECONDS == 90 and td.CEILING_MS == 300 and td.READS_PER_SAMPLE == 6


def test_a_crypto_ticker_is_blocked_before_anything_is_asked(venue):
    v, s = venue()
    with pytest.raises(td.Blocked, match="crypto-related"):
        td.run(client(s), ticker="KXBTC15M-27JAN041515-15", **KEPT, **FAST)
    assert v.n == 0


def test_a_market_whose_terms_say_crypto_stops_the_run_after_its_first_read(venue):
    v, s = venue(category="Crypto")
    r = run(client(s))
    assert r["stopped"]["kind"] == "not_an_unrelated_market" and r["samples"] == 0
    assert [p for _, p, _ in v.seen] == ["/trade-api/v2/markets/" + T, "/trade-api/v2/events/KXRAINNYC-27JAN31", "/trade-api/v2/series/KXRAINNYC"]


def test_only_the_data_key_s_client_on_a_pool(venue):
    v, s = venue()
    with pytest.raises(td.Blocked, match="data key alone"):
        run(client(s, role="execution"))

    class TwoKeys:                                                    # anything carrying an execution key
        key_role, execution = "data", object()
    with pytest.raises(td.Blocked, match="data key alone"):
        run(TwoKeys())
    plain = kc.KalshiClient("prod", ACCOUNT, KEY_ID, lambda m: "sig", transport=lambda *a, **k: (200, b"{}"), key_role="data")
    with pytest.raises(td.Blocked, match="connection pool only"):
        run(plain)
    assert v.n == 0


# ------------------------------------------------------------------------------------------- a run
def test_a_run_makes_six_gets_a_sample_on_kept_connections_then_the_key_list_and_reports_no_account_detail(venue):
    v, s = venue()
    api = client(s)
    r = run(api, samples=4)
    assert r["stopped"] is None and r["samples"] == 4 and r["requests"] == 4 * 6 + 1
    assert {m for m, _, _ in v.seen} == {"GET"} and all(k == KEY_ID for _, _, k in v.seen)   # GETs only, the data key's
    assert [p for _, p, _ in v.seen[:6]] == ["/trade-api/v2/markets/" + T, "/trade-api/v2/events/KXRAINNYC-27JAN31",
                                             "/trade-api/v2/series/KXRAINNYC", "/trade-api/v2/portfolio/positions",
                                             "/trade-api/v2/portfolio/orders", "/trade-api/v2/portfolio/orders"]
    assert v.seen[-1][1] == "/trade-api/v2/api_keys" and "/trade-api/v2/portfolio/balance" not in [p for _, p, _ in v.seen]
    assert r["first_order_reads"]["balance"] == "not read (no --balance-once)"
    assert s.connections == 1 and r["connections"] == dict(opened=1, reused=24, reconnections=0, read_retried=0, retired=0)
    assert r["cold_setup_ms"]["n"] == 1 and r["cold_request_ms"]["n"] == 1 and r["warm_request_ms"]["n"] == 24
    assert r["six_reads_ms"]["n"] == 4 and r["local_ms_per_sample"]["n"] == 4 and r["pool_wait_ms"]["n"] == 25
    assert set(r["by_path"]) == {"/markets/{ticker}", "/events/{event}", "/series/{series}", "/portfolio/positions", "/portfolio/orders", "/api_keys"}
    assert r["writes_attempted"] == 0 and r["records_written"] == 0 and r["measured"] is True and r["statuses"] == [200]
    assert r["derived"]["label"].startswith("DERIVED") and r["derived"]["ceiling_ms"] == 300
    assert "not a network round trip" in r["notes"][0]
    text = json.dumps(r)
    for secret in (ACCOUNT, KEY_ID, BALANCE, KEY_LISTED, "4242.42", "position_fp"):
        assert secret not in text                                      # nothing the exchange answered, no account detail
    assert api._transport.counts["requests"] == 25                     # the pool's own records were read, never cleared


def test_the_balance_is_read_once_only_when_asked_after_a_pause_and_never_beside_a_kt_exec_unit(venue):
    v, s = venue()
    slept = []
    r = td.run(client(s), ticker=T, samples=2, interval_s=1.0, balance_once=True, sleep=slept.append, **KEPT)
    assert [p for _, p, _ in v.seen].count("/trade-api/v2/portfolio/balance") == 1 and r["requests"] == 2 * 6 + 2
    assert slept[-1] == td.BALANCE_PAUSE_S > 1.0 and BALANCE not in json.dumps(r)
    states = iter([False, True])                                       # free at the start, a sender started meanwhile
    v2, s2 = venue()
    r = td.run(client(s2), ticker=T, samples=2, interval_s=1.0, balance_once=True, isolation=lambda: [],
               exec_active=lambda: next(states), **FAST)
    assert r["first_order_reads"]["balance"] == "not read: a kt-exec unit is running"
    assert "/trade-api/v2/portfolio/balance" not in [p for _, p, _ in v2.seen]


def test_the_first_429_stops_it_and_nothing_is_asked_again(venue):
    v, s = venue(rate_limit_at=9)                                      # the third read of the second sample
    r = run(client(s))
    assert r["stopped"]["kind"] == "rate_limited" and r["samples"] == 1 and v.n == 9
    assert "api_keys" not in json.dumps(r["first_order_reads"])         # nothing more after it, not even the key list


def test_any_other_failure_stops_it_too(venue):
    v, s = venue()
    api = client(s)
    s.close()                                                          # the exchange stops answering
    r = run(api)
    assert r["stopped"]["kind"] == "ExchangeError" and r["samples"] == 0 and r["requests"] == 0


def test_an_order_list_in_pages_stops_the_run_so_its_bounds_hold(venue):
    v, s = venue(paged=True)
    r = run(client(s))
    assert r["stopped"]["kind"] == "more_requests_than_planned" and r["samples"] == 1 and v.n == 8


def test_connections_closed_by_the_exchange_are_counted_as_reconnections(venue):
    v, s = venue()
    s.close_after_answer = 2                                           # every connection closes after two answers
    r = run(client(s), samples=2)
    assert r["stopped"] is None and r["connections"]["opened"] == s.connections > 1
    assert r["connections"]["reconnections"] == s.connections - 1 and r["cold_setup_ms"]["n"] == s.connections


def test_it_never_runs_past_its_time(venue):
    v, s = venue()
    now = [0.0]

    def mono():
        return now[0]

    def sleep(x):
        now[0] += 86.0                                                 # a machine that stalls: 86 s pass at the first wait
    r = td.run(client(s), ticker=T, samples=3, interval_s=1.0, mono=mono, sleep=sleep, **KEPT)
    assert r["stopped"]["kind"] == "duration" and r["samples"] == 1 and v.n == 6


def test_the_module_has_no_order_capability_and_opens_no_ledger():
    tree = ast.parse(inspect.getsource(td))
    names = {n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute)} | {n.id for n in ast.walk(tree) if isinstance(n, ast.Name)}
    for forbidden in ("create_order", "cancel_order", "Ledger", "bind_permit", "open_write_gate", "stop_set", "set_meta", "journal"):
        assert forbidden not in names, forbidden
    text = inspect.getsource(td)
    assert '"POST"' not in text and "'POST'" not in text and "ledger" not in {n.id for n in ast.walk(tree) if isinstance(n, ast.Name)}


# ------------------------------------------------------------------------------------------- the command
def cfg_file(tmp_path, **switches):
    path = tmp_path / "local.toml"
    lines = [f'state_dir = "{tmp_path / "state"}"']
    for table, (key, val) in switches.items():
        lines.append(f"[{table}]\n{key} = {val}")
    path.write_text("\n".join(lines) + "\n")
    return str(path)


def test_the_command_is_off_by_default_and_needs_production_reads_and_never_loads_execution_settings(tmp_path, capsys, monkeypatch):
    called = []
    monkeypatch.setattr(kc, "connect", lambda *a, **k: called.append(k) or pytest.fail("connected"))
    assert cli._read_cfg(None)["timing_diagnostic"] == {"enabled": False}
    assert cli.main(["--config", cfg_file(tmp_path), "timing-diagnostic", "--ticker", T]) == 2
    assert "timing diagnostic is off" in capsys.readouterr().out
    assert cli.main(["--config", cfg_file(tmp_path, timing_diagnostic=("enabled", "true")), "timing-diagnostic", "--ticker", T]) == 2
    assert "production read access is disabled" in capsys.readouterr().out
    with pytest.raises(ValueError, match="must be true or false"):
        cli._read_cfg(cfg_file(tmp_path, timing_diagnostic=("enabled", '"true"')))
    a = cli.parser().parse_args(["timing-diagnostic", "--ticker", T])
    assert cli.needs_execution_settings(a) is False and called == []


def test_the_command_checks_isolation_and_bounds_before_it_loads_the_data_key(tmp_path, capsys, monkeypatch):
    monkeypatch.setattr(kc, "connect", lambda *a, **k: pytest.fail("the data key was loaded"))
    conf = cfg_file(tmp_path, timing_diagnostic=("enabled", "true"), production=("read_enabled", "true"))
    monkeypatch.setattr(td, "isolation_problems", lambda: ["it can read /etc/kt/exec/kalshi-exec.key"])
    assert cli.main(["--config", conf, "timing-diagnostic", "--ticker", T]) == 2
    assert "BLOCKED: this process is not kept from the execution key" in capsys.readouterr().out
    monkeypatch.setattr(td, "isolation_problems", lambda: [])
    monkeypatch.setattr(td, "kt_exec_active", lambda: False)
    assert cli.main(["--config", conf, "timing-diagnostic", "--ticker", T, "--samples", "99"]) == 2
    assert "samples must be 1 to 30" in capsys.readouterr().out
    assert cli.main(["--config", conf, "timing-diagnostic", "--ticker", "KXBTCD-27JAN0417"]) == 2
    assert "crypto-related" in capsys.readouterr().out


def test_the_command_runs_on_the_pool_prints_the_report_and_writes_nothing(tmp_path, capsys, monkeypatch, venue):
    v, s = venue()
    api = client(s)
    asked = []
    monkeypatch.setattr(kc, "connect", lambda env, **k: asked.append((env, k)) or api)
    monkeypatch.setattr(td, "isolation_problems", lambda: [])
    monkeypatch.setattr(td, "kt_exec_active", lambda: False)
    monkeypatch.setattr(td.time, "sleep", lambda s: None)
    conf = cfg_file(tmp_path, timing_diagnostic=("enabled", "true"), production=("read_enabled", "true"))
    assert cli.main(["--config", conf, "timing-diagnostic", "--ticker", T, "--samples", "2", "--interval", "1"]) == 0
    out = capsys.readouterr().out
    assert asked == [("prod", dict(subaccount=0, role="data", pooled=True))]
    assert "TIMING DIAGNOSTIC: complete; 0 writes attempted; nothing recorded" in out and json.loads(out[:out.rindex("}") + 1])["samples"] == 2
    assert os.listdir(tmp_path / "state") == [] and api._transport._idle == []       # nothing written; the pool closed
    held = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    held.bind(td.LOCK_NAME)                                            # the run let its name go
    held.close()
