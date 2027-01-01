"""The feed check's OPTIONS ROUTE (Prompt 24): default off, for the diagnostic alone, opened only while the owner's
grant of the options venue's data for diagnostic use holds, names a region that covers the server's declared region
and has not expired. The adapter's own lock is never touched: `deribit.ENABLED` stays False and the venue's host stays
in `sources.BLOCKED_HOSTS` in every test here, and observe, paper and pilot runs still refuse the options input.

Every transport is a fake (conftest forbids every socket); every trade, grant, region and time is made up. A
successful fake answer here proves the wiring only: what the venue serves an Ohio server, and on what terms, is
unknown until a person with the right checks it there (docs/DATA_SOURCES.md, the Ohio checklist)."""
from __future__ import annotations

import json
import os
import queue
import threading
import time
import urllib.parse

import pytest
from conftest import Clock
from test_deribit import NEAR, trade
from test_feed_check import PERMISSION, Approved, World, files, start
from test_series import permit_for

from kalshi_trading import cli, guards, importer
from kalshi_trading import ledger as L
from kalshi_trading.modes import feed_check as fc
from kalshi_trading.modes import series, shadow
from kalshi_trading.strategy_a import deribit, sources

DAY = 86_400_000
ROUTE = {"enabled": True, "server_region": "US-OH"}
BASIS = "made up, in a test: a written answer naming diagnostic use from Ohio"


class OptionsWs:
    """Where the options stream's connection stands: it answers the heartbeat setting, a test request and the
    subscription as JSON-RPC does, and then sends a notice of one made-up screen trade every 200 ms."""

    def __init__(self, world, host, path, headers):
        self.world, self.host, self.path, self.headers = world, host, path, dict(headers)
        self.sent, self.q, self.closed, self.n, self.next_ms, self.on = [], queue.Queue(), False, 0, None, False

    def send_text(self, text):
        cmd = json.loads(text)
        self.sent.append(cmd)
        if cmd["method"] == "public/subscribe":
            self.q.put(json.dumps({"jsonrpc": "2.0", "id": cmd["id"], "result": list(cmd["params"]["channels"])}))
            self.on = True
        elif cmd["method"] in ("public/set_heartbeat", "public/test"):
            self.q.put(json.dumps({"jsonrpc": "2.0", "id": cmd["id"], "result": "ok"}))

    def recv(self, timeout):
        try:
            return self.q.get_nowait()
        except queue.Empty:
            pass
        now = self.world.clock()
        if not self.on or (self.next_ms is not None and now < self.next_ms):
            time.sleep(min(timeout, 0.02))
            return None
        self.next_ms, self.n = now + 200, self.n + 1
        row = trade(now - 30, 900_000 + self.n)
        if self.world.drop_iv_at == self.n:
            del row["iv"]
        return json.dumps({"jsonrpc": "2.0", "method": "subscription", "params": {"channel": deribit.CHANNEL, "data": [row]}})

    def ping(self):
        pass

    def close(self):
        self.closed = True


class RouteWorld(World):
    """test_feed_check's world, with the options venue's stream, instrument list and history (an answer of no trades
    for every window, as a venue with nothing in it would give, or `status` for every request when set)."""

    def __init__(self, tmp_path):
        super().__init__(tmp_path)
        self.options_ws, self.options_gets, self.status, self.drop_iv_at = [], [], None, None
        self.history_delay_s = 0.0                                               # a venue slow to answer the history (made up)

    def connect(self, host, path, headers=None):
        if host != deribit.HOST:
            return super().connect(host, path, headers)
        ws = OptionsWs(self, host, path, headers or {})
        self.options_ws.append(ws)
        return ws

    def get(self, host, path, timeout):
        if host != deribit.HOST:
            return super().get(host, path, timeout)
        method, _, query = path.partition("?")
        self.options_gets.append((method, dict(urllib.parse.parse_qsl(query))))
        if self.status is not None:
            return self.status, b'{"error": {"message": "made up"}}'
        if method == f"/api/v2/{deribit.INSTRUMENTS_METHOD}":
            return 200, json.dumps({"result": [{"instrument_name": f"BTC-{NEAR}-90000-C", "creation_timestamp": 1}]}).encode()
        assert method == f"/api/v2/{deribit.HISTORY_METHOD}", method
        time.sleep(self.history_delay_s)
        return 200, json.dumps({"result": {"trades": [], "has_more": False}}).encode()


@pytest.fixture
def gates(monkeypatch):
    monkeypatch.delenv("KT_OFFLINE")                                              # sockets stay forbidden by conftest; the transports are fakes
    monkeypatch.setattr(shadow, "parity_blocker", lambda artifacts_dir, pin: None)
    monkeypatch.setattr(fc, "MIN_SECONDS", 3)
    monkeypatch.setattr(fc, "GRACE_S", 1)
    # TEST ONLY (Prompt 26): these runs last a few seconds of a fake venue, so the PROVISIONAL sample minimums stand at
    # one of each, never none; the rule itself and the real minimums are tested in test_feed_reading.py
    monkeypatch.setattr(fc, "ENOUGH", {name: {what: 1 for what in need} for name, need in fc.ENOUGH.items()})
    monkeypatch.setattr(deribit, "MIN_START_GAP_S", 0.0)                         # TEST ONLY: the start-up load's pacing and windows
    monkeypatch.setattr(deribit, "MAX_WINDOW_MS", 2 * DAY)                       # have their own tests (test_deribit); here, one request
    yield
    assert deribit.ENABLED is False and deribit.HOST in sources.BLOCKED_HOSTS     # the adapter's lock, untouched by every test here


def grant(w, *, regions=("US-OH",), expires_ms=None, uses=("diagnostic",), clock=None):
    led = L.Ledger(w.control, **({} if clock is None else {"clock": clock}))
    try:
        now = led.now()
        return guards.grant_data(led, "deribit", list(uses), basis=BASIS, by="owner", regions=list(regions),
                                 expires_ts=now + 3 * DAY if expires_ms is None else expires_ms)
    finally:
        led.close()


def withdraw(w, why="made up: the basis was withdrawn"):
    led = L.Ledger(w.control)
    try:
        guards.withdraw_data(led, "deribit", by="owner", why=why)
    finally:
        led.close()


def ends_when(done, *, at_least_s=5):
    """`halt` and `on_ready_extra` for `start`: the check ends once it has run `at_least_s` seconds AND `done(adapter)`
    holds for the options adapter, or at the `seconds` given to `start`, whichever comes first. The adapter asks one
    step a second (the instrument list, then the start-up load), so how long its answers take depends on the machine:
    a fixed wall time stood in for them before and was too short on CI's runner (the requests were sent, their answers
    not yet handled). `done` is called in the pump's thread, where the answers and the notices are handled, after the
    second's messages."""
    halt, first = threading.Event(), []

    def extra(a):
        def each(second):
            first[:1] = first[:1] or [second]
            if second - first[0] >= at_least_s and a.options is not None and done(a.options):
                halt.set()
        a.run.after.append(each)
    return dict(halt=halt, on_ready_extra=extra)


def loaded(*, at_least_s=5, batches=10):
    """Until the start-up load has been answered and handed over (`bootstrapped`) and the stream has delivered
    `batches` notices."""
    return ends_when(lambda o: o.bootstrapped and o.counts["stream batches"] >= batches, at_least_s=at_least_s)


def nothing_of_the_venue(w):
    return w.options_ws == [] and w.options_gets == []


# ------------------------------------------------------------------------------------------------ refused: nothing opened
def test_default_off_the_venue_is_disabled_and_never_opened_whatever_is_granted(tmp_path, gates):
    w = RouteWorld(tmp_path)
    grant(w)
    rep = start(w, seconds=3)                                                     # no route: the configuration's default
    assert nothing_of_the_venue(w) and rep["options_route"].startswith("off (the default)")
    assert rep["options_input"] == fc.OPTIONS_OFF
    st = rep["source_states"]
    assert st["deribit"]["state"] == st["deribit_history"]["state"] == "disabled" and st["deribit"]["reachability"] == "not attempted"
    assert st["kraken"]["state"] == st["bitstamp"]["state"] == "usable for diagnosis only"
    assert st["coinbase"]["state"] == "incomplete or stale" and st["coinbase"]["why"] == ["fields the rule reads were missing: match.size x1"]
    assert st["coinbase"]["reachability"] == "reached" and st["coinbase"]["data_quality"] == "incomplete or stale"


@pytest.mark.parametrize("case", ["no grant", "the health check's grant", "withdrawn", "expired", "other region", "no server region", "route switched off"])
def test_without_a_grant_that_holds_here_the_route_opens_nothing_of_the_venue_and_the_rest_runs(tmp_path, gates, case):
    w = RouteWorld(tmp_path)
    route = dict(ROUTE)
    if case == "the health check's grant":
        grant(w, uses=("health",))
    elif case == "withdrawn":
        grant(w)
        withdraw(w)
    elif case == "expired":                                                       # made three days ago, ended a second ago
        now = int(time.time() * 1000)
        grant(w, clock=lambda: now - 3 * DAY, expires_ms=now - 1000)
    elif case == "other region":
        grant(w, regions=("US-NY",))
    elif case == "no server region":
        grant(w)
        route["server_region"] = ""
    elif case == "route switched off":
        grant(w)
        route["enabled"] = False
    rep = start(w, seconds=3, options_route=route)
    assert nothing_of_the_venue(w)
    why = {"no grant": "no grant on record", "the health check's grant": "does not cover diagnostic use", "withdrawn": "the grant was withdrawn", "expired": "the grant expired",
           "other region": "holds in US-NY, not in this server's declared region US-OH",
           "no server region": "this server declares no region it runs in", "route switched off": "the options route is off"}[case]
    st = rep["source_states"]["deribit"]
    assert st["state"] == ("disabled" if case == "route switched off" else "ungranted") and why in st["why"][0], st
    assert rep["options_route"]["attached"] is False and why in rep["options_route"]["refused"]
    assert rep["source_states"]["kraken"]["state"] == "usable for diagnosis only"              # the other sources ran as before
    assert rep["can_send_orders"] is False and rep["qualifies_nothing"] is True


# ------------------------------------------------------------------------------------------------ a granted route
def test_a_granted_route_opens_the_venue_for_the_diagnostic_alone_and_counts_it(tmp_path, gates):
    w = RouteWorld(tmp_path)                                                      # both STOPs set (it runs only so), and it changes neither
    exec_stop = tmp_path / "kt-exec" / "STOP"
    assert os.path.exists(w.stops[0]) and str(exec_stop) == w.stops[1] and exec_stop.exists()
    grant(w, regions=("US",))                                                     # a country covers the server's subdivision
    w.drop_iv_at = 3
    before = files(w.state_dir)
    rep = start(w, seconds=30, options_route=ROUTE, **loaded())
    # the stream: one connection with no header, the heartbeat set and the one channel subscribed
    assert [(ws.host, ws.path, ws.headers) for ws in w.options_ws] == [(deribit.HOST, deribit.WS_PATH, {})] and w.options_ws[0].closed
    assert [c["method"] for c in w.options_ws[0].sent][:2] == ["public/set_heartbeat", "public/subscribe"]
    # the requests: the instrument list, then the start-up load, never touching the protected window
    methods = [m for m, _ in w.options_gets]
    assert methods[0] == f"/api/v2/{deribit.INSTRUMENTS_METHOD}" and methods.count(f"/api/v2/{deribit.HISTORY_METHOD}") >= 1
    hist = [q for m, q in w.options_gets if m.endswith(deribit.HISTORY_METHOD)]
    assert all(int(q["start_timestamp"]) >= guards.PROTECTED_END_MS for q in hist)
    # what it reported: the route attached, the venue counted, its missing field named, nothing qualified
    assert rep["options_route"]["attached"] is True and rep["options_route"]["server_region"] == "US-OH"
    assert "observe, paper and pilot runs still refuse" in rep["options_route"]["note"]
    d = rep["sources"]["deribit"]
    assert d["data_messages"] >= 10 and d["missing_fields"] == {"trade.iv": 1} and d["events"]["connected"] == 1
    st = rep["source_states"]["deribit"]
    assert st["reachability"] == "reached" and st["state"] == "incomplete or stale" and any("trade.iv x1" in x for x in st["why"])
    assert isinstance(rep["options_input"], dict) and rep["options_input"]["history reads"] >= 1
    assert rep["can_send_orders"] is False and rep["qualifies_nothing"] is True
    assert any(b.startswith("input options:") for b in rep["paper_phase_blockers"])  # the paper gate still sees no observed options
    # nothing a gate reads was written, nothing left behind, both STOPs stand
    after = files(w.state_dir)
    assert {k: v for k, v in after.items() if k != "shadow.lock"} == before
    assert os.path.exists(os.path.join(w.state_dir, "STOP")) and exec_stop.exists() and not os.path.exists(os.path.join(w.state_dir, "shadow.db"))
    text = json.dumps(rep)
    for word in ("key-id", "acct-1", "KXBTC15M-", "KXBTCD-", NEAR):
        assert word not in text, word


def test_a_whole_and_timely_options_stream_is_usable_for_diagnosis_only(tmp_path, gates):
    w = RouteWorld(tmp_path)
    grant(w)
    rep = start(w, seconds=30, options_route=ROUTE, **loaded())
    st = rep["source_states"]["deribit"]
    assert rep["options_input"]["bootstrapped"] is True, rep["options_input"]
    assert st["state"] == "usable for diagnosis only" and st["data_quality"] == "whole and on time for the check", st
    assert rep["qualifies_nothing"] is True and rep["can_send_orders"] is False


def test_a_slow_start_up_load_is_waited_for_and_an_unfinished_one_is_never_called_usable(tmp_path, gates):
    """CI's failure of the two tests above, made on purpose: the venue answers the history 6 s late. A check that ends
    first reports the load as not done and the input as incomplete, never usable; one that waits for it (`loaded`)
    sees it handed over. Nothing is assumed from the time alone either way."""
    w = RouteWorld(tmp_path)
    grant(w)
    w.history_delay_s = 6.0
    rep = start(w, seconds=5, options_route=ROUTE)
    st = rep["source_states"]["deribit"]
    assert rep["options_input"]["bootstrapped"] is False and rep["options_input"]["history reads"] == 0
    assert st["state"] == "incomplete or stale" and "the options record's start-up load did not complete" in st["why"], st
    w = RouteWorld(tmp_path / "waits")
    grant(w)
    w.history_delay_s = 6.0
    rep = start(w, seconds=30, options_route=ROUTE, **loaded())
    assert rep["options_input"]["bootstrapped"] is True and rep["options_input"]["history reads"] >= 1
    assert rep["source_states"]["deribit"]["state"] == "usable for diagnosis only" and rep["seconds_run"] < 30
    assert rep["qualifies_nothing"] is True and rep["can_send_orders"] is False


@pytest.mark.parametrize("status,state,word", [(403, "denied", "denied by the venue (HTTP 403)"),
                                               (451, "denied", "denied by the venue (HTTP 451)"),
                                               (503, "transient fault", "HTTP 503")])
def test_a_refused_or_failing_history_is_told_apart(tmp_path, gates, status, state, word):
    w = RouteWorld(tmp_path)
    grant(w)
    w.status = status
    rep = start(w, seconds=30, options_route=ROUTE, **ends_when(lambda o: o.counts["history reads failed"] >= 1, at_least_s=4))
    st = rep["source_states"]["deribit_history"]
    assert st["state"] == state and any(word in x for x in st["why"]), st
    assert rep["source_states"]["deribit"]["reachability"] == "reached"           # the stream was reached; reaching is not quality


def test_a_grant_withdrawn_while_it_runs_ends_the_check_within_a_second_and_nothing_more_is_asked(tmp_path, gates):
    w = RouteWorld(tmp_path)
    grant(w)
    seen = {}

    def later(a):
        def once(second):
            if "at" not in seen and w.options_ws and w.options_gets:
                withdraw(w)
                seen["at"], seen["gets"], seen["ws"] = time.monotonic(), len(w.options_gets), len(w.options_ws)
        a.run.after.append(once)
    rep = start(w, seconds=20, options_route=ROUTE, on_ready_extra=later)
    took = time.monotonic() - seen["at"]
    assert took < 2.0 and "withdrawn or expired while it ran" in rep["ended"] and rep["seconds_run"] < 20
    assert len(w.options_ws) == seen["ws"] and len(w.options_gets) <= seen["gets"] + 1   # at most the one in flight
    assert rep["qualifies_nothing"] is True
    for name in ("deribit", "deribit_history"):                 # the inputs whose grant went: ungranted, with why
        st = rep["source_states"][name]
        assert st["state"] == "ungranted" and any("stopped holding while the check ran" in x for x in st["why"]), (name, st)
    assert rep["source_states"]["kraken"]["state"] != "ungranted"   # a source whose grant still holds is not marked


def test_a_grant_that_expires_while_it_runs_ends_the_check(tmp_path, gates):
    w = RouteWorld(tmp_path)
    grant(w, expires_ms=int(time.time() * 1000) + 2_500)
    rep = start(w, seconds=20, options_route=ROUTE)
    assert "withdrawn or expired while it ran" in rep["ended"] and "the grant expired" in rep["ended"] and rep["seconds_run"] < 10
    assert rep["source_states"]["deribit"]["state"] == "ungranted"
    assert any("the grant expired" in x for x in rep["source_states"]["deribit"]["why"])


def test_a_reconnect_after_withdrawal_is_refused_at_the_connection(tmp_path, monkeypatch):
    """The route's check stands at every connection and request: the transports built for it ask it first."""
    monkeypatch.delenv("KT_OFFLINE")
    w = RouteWorld(tmp_path)
    grant(w)
    o = series.options_inputs(w.control, check=lambda: None, now_ms=w.clock(), connect=w.connect, get=w.get, route=ROUTE)
    assert set(o) == {"opener", "ask", "ask_instruments", "gate", "start_ms", "refuse"}
    o["gate"]()
    o["opener"]()
    assert len(w.options_ws) == 1
    withdraw(w)
    with pytest.raises(guards.DataNotGranted, match="withdrawn"):
        o["opener"]()
    with pytest.raises(guards.DataNotGranted, match="withdrawn"):
        o["ask_instruments"]({"currency": "BTC", "kind": "option", "expired": "false"})
    assert len(w.options_ws) == 1 and w.options_gets == []
    grant(w, regions=("CA",))                                                     # granted again, for another country: still refused
    with pytest.raises(guards.DataNotGranted, match="not in this server's declared region"):
        o["gate"]()


# ------------------------------------------------------------------------------------------------ never beyond the diagnostic
@pytest.mark.parametrize("phase,data_use,kw", [("observe", None, {}), ("paper", None, {}), ("observe", "diagnostic", {"use": importer.REAL_MONEY}),
                                               ("paper", None, {"evaluator": object()}), ("paper", "diagnostic", {})])
def test_the_route_is_refused_to_every_run_but_the_feed_check(tmp_path, gates, phase, data_use, kw):
    w = RouteWorld(tmp_path)
    grant(w)
    with pytest.raises(guards.IsolationError, match="the feed check's alone"):
        series.live_run(permit=permit_for(phase), control_path=w.control, shadow_ledger=None, artifacts_dir=w.art, state_dir=str(tmp_path / "s"),
                        api=w, fees=None, halt=threading.Event(), clock=w.clock, connect=w.connect, get=w.get, core=Approved(),
                        data_use=data_use, options_route=ROUTE, **kw)
    assert nothing_of_the_venue(w) and w.sockets == []


def test_observe_and_paper_still_refuse_the_options_input_with_a_route_grant_on_record(tmp_path, gates):
    w = RouteWorld(tmp_path)
    grant(w)
    with pytest.raises(deribit.AdapterDisabled):                                  # the paper phase: the adapter's lock, as before
        series.live_run(permit=permit_for("paper"), control_path=w.control, shadow_ledger=None, artifacts_dir=w.art, state_dir=str(tmp_path / "s"),
                        api=w, fees=None, halt=threading.Event(), clock=w.clock, connect=w.connect, get=w.get, core=Approved())
    assert nothing_of_the_venue(w)
    led = L.Ledger(w.control, readonly=True)
    try:
        assert guards.missing_grants(led, ("deribit",), ("observe", "paper", "pilot")) == [
            f"deribit for {u} use: the grant on record does not cover {u} use" for u in ("observe", "paper", "pilot")]
    finally:
        led.close()


# ------------------------------------------------------------------------------------------------ the grant itself
def test_a_route_grant_must_name_its_region_and_a_near_expiry_and_only_the_two_uses_of_its_routes(tmp_path):
    w = RouteWorld(tmp_path)
    now = int(time.time() * 1000)
    led = L.Ledger(w.control, clock=Clock(now))                                 # one fixed instant: the 7-day bound is exact
    try:
        def refused(match, **kw):
            args = dict(uses=["diagnostic"], basis=BASIS, by="owner", regions=["US-OH"], expires_ts=now + DAY)
            args.update(kw)
            uses = args.pop("uses")
            with pytest.raises(guards.DataNotGranted, match=match):
                guards.grant_data(led, "deribit", uses, **args)
        refused("blocked in this build", uses=["observe"])
        refused("blocked in this build", uses=["diagnostic", "paper"])
        refused("blocked in this build", uses=["pilot"])
        refused("blocked in this build", uses=["health", "observe"])
        refused("name each use", uses=["healthy"])
        for uses in (["diagnostic"], ["health"], ["diagnostic", "health"]):     # the same terms for the health check's own use
            refused("name each region", uses=uses, regions=None)
            refused("name each region", uses=uses, regions=["Ohio"])
            refused("name each region", uses=uses, regions=["us-oh"])
            refused("expiry no more than 7 days", uses=uses, expires_ts=None)
            refused("expiry no more than 7 days", uses=uses, expires_ts=now + 7 * DAY + 1)
            refused("must be in the future", uses=uses, expires_ts=now)
        assert led.get_meta("data_grant:deribit") is None                       # nothing recorded by a refusal
        rec = guards.grant_data(led, "deribit", ["diagnostic"], basis=BASIS, by="owner", regions=["US-OH", "US"], expires_ts=now + 7 * DAY)
        assert rec["regions"] == ["US", "US-OH"] and rec["expires_ts"] == now + 7 * DAY and rec["uses"] == ["diagnostic"]
        with pytest.raises(guards.DataNotGranted, match="only a route's grant names regions"):
            guards.grant_data(led, "coinbase", ["diagnostic"], basis=BASIS, by="owner", regions=["US"])
        assert guards.grants_state(led)["deribit"] == ["diagnostic"]
        for subject in guards.DATA_SUBJECTS:                                    # `health` is a use of this venue's data alone
            if subject != "deribit":
                with pytest.raises(guards.DataNotGranted, match="name each use, one or more of diagnostic, observe, paper, pilot, history "):
                    guards.grant_data(led, subject, ["health"], basis=BASIS, by="owner")
        rec = guards.grant_data(led, "deribit", ["health"], basis=BASIS, by="owner", regions=["US-OH"], expires_ts=now + 7 * DAY)
        assert rec["uses"] == ["health"] == guards.grants_state(led)["deribit"]  # one record a source: this one replaced the other
        with pytest.raises(guards.DataNotGranted, match="does not cover diagnostic use"):
            guards.require_route(led, "deribit", "diagnostic", "US-OH")
    finally:
        led.close()


def test_region_codes_cover_their_own_subdivisions_only():
    assert guards.region_covers("US", "US-OH") and guards.region_covers("US-OH", "US-OH")
    assert not guards.region_covers("US-OH", "US") and not guards.region_covers("US-NY", "US-OH") and not guards.region_covers("U", "US-OH")


def test_a_hand_edited_route_grant_beyond_its_limits_holds_nothing(tmp_path):
    """A record written around `grant_data` (a copied or edited control ledger) is judged by the same rules when read."""
    w = RouteWorld(tmp_path)
    led = L.Ledger(w.control)
    now = led.now()
    try:
        base = dict(form=guards.GRANT_FORM, subject="deribit", uses=["diagnostic"], basis=BASIS, by="owner", ts=now)
        for rec, why in ((dict(base, regions=["US-OH"]), "no expiry, or one more than 7 days"),
                         (dict(base, regions=["US-OH"], expires_ts=now + 8 * DAY), "no expiry, or one more than 7 days"),
                         (dict(base, expires_ts=now + DAY), "names no region"),
                         (dict(base, regions=["US-OH"], expires_ts=now + DAY, uses=["diagnostic", "observe"]), None)):
            for use in ("diagnostic", "health"):
                rec = dict(rec, uses=[use if u in ("diagnostic", "health") else u for u in rec["uses"]])
                led.set_meta("data_grant:deribit", json.dumps(rec))
                got = guards.route_problem(led.get_meta("data_grant:deribit"), use, "US-OH", now)
                assert (got is None) if why is None else (why in got), (rec, got)
                if "observe" in rec["uses"]:                                      # observe can never hold while the host is blocked
                    assert "blocked in this build" in guards.grant_problem(json.dumps(rec), "observe", now)
    finally:
        led.close()


def test_the_grant_command_takes_regions_and_an_expiry(tmp_path, monkeypatch, capsys):
    cfg = tmp_path / "kt.toml"
    cfg.write_text(f'state_dir = "{tmp_path / "state"}"\nartifacts_dir = "{tmp_path / "art"}"\n')
    os.makedirs(tmp_path / "state")
    from test_series import control_file
    control_file(tmp_path / "state")
    soon = time.strftime("%Y-%m-%dT%H:%MZ", time.gmtime(time.time() + 2 * 86400))
    rc = cli.main(["--config", str(cfg), "data-grant", "deribit", "--use", "diagnostic", "--basis", BASIS, "--by", "owner",
                   "--region", "US-OH", "--expires", soon])
    out = capsys.readouterr().out
    assert rc == 0 and "deribit for diagnostic use in US-OH until" in out and "opens nothing by itself" in out
    rc = cli.main(["--config", str(cfg), "data-grant", "deribit", "--use", "health", "--basis", BASIS, "--by", "owner",
                   "--region", "US-OH", "--expires", soon])
    assert rc == 0 and "deribit for health use in US-OH until" in capsys.readouterr().out
    rc = cli.main(["--config", str(cfg), "data-grant", "kraken", "--use", "health", "--basis", BASIS, "--by", "owner"])
    assert rc != 0 and "kraken: name each use" in capsys.readouterr().err
    rc = cli.main(["--config", str(cfg), "data-grant", "deribit", "--use", "observe", "--basis", BASIS, "--by", "owner",
                   "--region", "US-OH", "--expires", soon])
    assert rc != 0 and "blocked in this build" in capsys.readouterr().err
    rc = cli.main(["--config", str(cfg), "data-grant", "deribit", "--use", "diagnostic", "--basis", BASIS, "--by", "owner"])
    assert rc != 0 and "name each region" in capsys.readouterr().err


@pytest.mark.parametrize("table, other", [("options_diagnostic", "options_health"), ("options_health", "options_diagnostic")])
def test_each_configuration_switch_is_off_by_default_and_must_be_a_true_boolean(tmp_path, table, other):
    assert cli._read_cfg(None)[table] == {"enabled": False, "server_region": ""}
    assert cli._options_route(cli._read_cfg(None), table) is None
    p = tmp_path / "kt.toml"
    p.write_text(f'[{table}]\nenabled = "true"\nserver_region = "US-OH"\n')
    with pytest.raises(ValueError, match="must be true or false"):
        cli._read_cfg(str(p))
    p.write_text(f'[{table}]\nenabled = true\nserver_region = "US-OH"\n')
    assert cli._options_route(cli._read_cfg(str(p)), table) == {"enabled": True, "server_region": "US-OH"}
    assert cli._options_route(cli._read_cfg(str(p)), other) is None               # a file written before this table existed has it off


def test_both_configuration_templates_ship_both_routes_off_and_name_no_region():
    import tomllib
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    for rel in ("deploy/etc/local.toml", "config/example.toml"):
        with open(os.path.join(root, rel), "rb") as fh:
            conf = tomllib.load(fh)
        assert conf["options_diagnostic"] == conf["options_health"] == {"enabled": False, "server_region": ""}, rel
