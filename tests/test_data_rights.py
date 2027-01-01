"""Data rights per source and per use (`guards.DATA_USES`, Prompt 23 section 3). No grant is assumed and none is
implied by a public endpoint or a successful connection. A source with no grant on record for a run's use is refused
before anything is opened or asked; a grant withdrawn refuses that source's next connection or request and ends a
running run at its next second; there is no wildcard, and a host this build blocks cannot be granted. The feed check
attaches the granted subset only, and qualifies nothing. Every transport here is a fake; every grant is made up."""
from __future__ import annotations

import json
import os
import re
import time

import pytest
from conftest import grant_all
from test_feed_check import World, files, start
from test_series import Approved, FakeWorld, permit_for, without_options

from kalshi_trading import cli, guards
from kalshi_trading import ledger as L
from kalshi_trading.modes import backfill, series, shadow
from kalshi_trading.modes import series_rehearsal as sr
from kalshi_trading.strategy_a import live, sources

BASIS = "made up, in a test: no real agreement is named here"
GRANTABLE = [s for s in guards.DATA_SUBJECTS if s != "deribit"]


def control(path, *, released=True):
    led = L.Ledger(path, clock=lambda: guards.EARLIEST_ACK_MS + 1)
    if released and led.get_meta("release_ack") is None:
        guards.ack_release(led, guards.RELEASE_STATEMENT, "owner", read_completed_ms=guards.READ_SCHEDULED_MS, evidence="made up, in a test")
    return led


def withdraw(path, *subjects):
    led = control(path)
    try:
        for s in subjects:
            guards.withdraw_data(led, s, by="owner", why="made up, in a test: withdrawn")
    finally:
        led.close()


def only(path, grants: dict):
    """Replace every grant: `grants` maps a source to its uses; every other grantable source is withdrawn."""
    led = control(path)
    try:
        for s in GRANTABLE:
            if s in grants:
                guards.grant_data(led, s, grants[s], basis=BASIS, by="owner")
            else:
                guards.withdraw_data(led, s, by="owner", why="made up, in a test: not granted")
    finally:
        led.close()


@pytest.fixture
def gates(monkeypatch):
    monkeypatch.delenv("KT_OFFLINE")                                              # sockets stay forbidden by conftest; the transports are fakes
    monkeypatch.setattr(shadow, "parity_blocker", lambda artifacts_dir, pin: None)


class Connect:
    def __init__(self):
        self.calls = []

    def __call__(self, host, path, headers=None):
        self.calls.append(host)
        raise ConnectionRefusedError("a fake: nothing is opened")


# ------------------------------------------------------------------------------------------------ the record
def test_a_grant_names_one_source_and_each_use_and_states_its_basis(tmp_path):
    led = control(str(tmp_path / "control.db"))
    for subject, uses, kw, why in (("binance", ["observe"], {}, "unknown source"), ("coinbase", [], {}, "name each use"),
                                   ("coinbase", ["all"], {}, "no wildcard"), ("coinbase", ["*"], {}, "no wildcard"),
                                   ("coinbase", ["live"], {}, "no wildcard"), ("coinbase", ["observe"], dict(basis="yes"), "state the basis"),
                                   ("coinbase", ["observe"], dict(by=" "), "owner's name"), ("deribit", ["observe"], {}, "blocked in this build")):
        with pytest.raises(guards.DataNotGranted, match=why):
            guards.grant_data(led, subject, uses, **{"basis": BASIS, "by": "owner", **kw})
    assert set(guards.grants_state(led).values()) == {"none"}
    assert led.db.execute("SELECT COUNT(*) FROM journal WHERE kind LIKE 'data_%'").fetchone()[0] == 0
    rec = guards.grant_data(led, "coinbase", ["paper", "observe", "observe"], basis=BASIS, by="owner")
    assert rec["uses"] == ["observe", "paper"]                                    # in the order of DATA_USES, each once
    state = guards.grants_state(led)
    assert state["coinbase"] == ["observe", "paper"] and state["kraken"] == "none" and BASIS not in json.dumps(state)
    rows = led.db.execute("SELECT kind, body FROM journal WHERE kind LIKE 'data_%'").fetchall()
    assert [k for k, _ in rows] == ["data_grant"] and BASIS not in rows[0][1]     # the journal says who and what, never the basis
    assert guards.missing_grants(led, ["coinbase"], ["observe", "paper"]) == []
    assert guards.missing_grants(led, ["coinbase"], ["pilot"]) == ["coinbase for pilot use: the grant on record does not cover pilot use"]
    guards.grant_data(led, "coinbase", ["diagnostic"], basis=BASIS, by="owner")  # a later grant replaces the earlier one: nothing adds up
    assert guards.grants_state(led)["coinbase"] == ["diagnostic"]
    assert guards.missing_grants(led, ["coinbase"], ["observe"]) == ["coinbase for observe use: the grant on record does not cover observe use"]
    with pytest.raises(guards.DataNotGranted, match="the reason"):
        guards.withdraw_data(led, "coinbase", by="owner", why="no")
    guards.withdraw_data(led, "coinbase", by="owner", why="made up, in a test: the agreement ended")
    assert guards.grants_state(led)["coinbase"] == "withdrawn"
    assert guards.missing_grants(led, ["coinbase"], ["diagnostic"]) == ["coinbase for diagnostic use: the grant was withdrawn"]
    for raw, why in (("not json", "cannot be read"), (json.dumps([1]), "cannot be read"),
                     (json.dumps(dict(form=0, subject="kraken", uses=["observe"], basis=BASIS, by="owner")), "another form"),
                     (json.dumps(dict(form=guards.GRANT_FORM, subject="kraken", uses=["observe"], basis="", by="owner")), "no basis"),
                     (json.dumps(dict(form=guards.GRANT_FORM, subject="kraken", uses="observe", basis=BASIS, by="owner")), "does not cover")):
        led.set_meta("data_grant:kraken", raw)                                    # a record no build writes: it grants nothing
        assert why in guards.grant_problem(raw, "observe")
        with pytest.raises(guards.DataNotGranted, match="kraken for observe use"):
            guards.require_grants(led, ["kraken"], ["observe"])
    led.close()


def test_every_source_a_run_attaches_reads_named_subjects_and_kalshi_s_stream_needs_the_index_s_grant_too():
    assert set(guards.SOURCE_SUBJECTS) == set(series.RUN_SOURCES) | {"deribit"} and set(sources.SOURCES) <= set(guards.SOURCE_SUBJECTS)
    assert {s for subs in guards.SOURCE_SUBJECTS.values() for s in subs} == set(guards.DATA_SUBJECTS)
    assert guards.SOURCE_SUBJECTS["kalshi"] == ("kalshi", "brti") and guards.SOURCE_SUBJECTS["kalshi_hourly"] == ("kalshi",)
    assert guards.DATA_USES == ("diagnostic", "observe", "paper", "pilot", "history")


# ------------------------------------------------------------------------------------------------ before anything opens
@pytest.mark.parametrize("subject", GRANTABLE)
def test_an_observe_run_without_one_sources_grant_opens_and_asks_nothing(tmp_path, gates, subject):
    w = FakeWorld(tmp_path)
    withdraw(w.control, subject)
    with pytest.raises(guards.DataNotGranted, match=rf"\b{subject} for observe use: the grant was withdrawn"):
        w.run(permit_for(), lambda a: True, artifacts=str(tmp_path / "artifacts"))
    assert (w.sockets, w.gets, w.listings, w.headers, w.candles, w.assembly) == ([], [], [], 0, [], None)
    assert not os.path.exists(os.path.join(w.state, "shadow"))
    w.shadow.close()


def test_a_sealed_window_is_refused_as_such_whatever_the_grants(tmp_path, gates):
    w = FakeWorld(tmp_path, released=False)
    led = control(w.control, released=False)
    grant_all(led)
    led.close()
    with pytest.raises(guards.NotReleased):
        w.run(permit_for(), lambda a: True, artifacts=str(tmp_path / "artifacts"))
    assert (w.sockets, w.gets, w.listings, w.headers) == ([], [], [], 0)
    w.shadow.close()


def test_each_phase_needs_its_own_use_and_the_pilot_s_feed_owner_the_pilot_use_as_well(tmp_path, gates, monkeypatch):
    without_options(monkeypatch)                                                  # as if the paper phase could start (it cannot in this build)
    w = FakeWorld(tmp_path)
    only(w.control, {s: ["observe"] for s in GRANTABLE})
    paper = dict(artifacts=str(tmp_path / "artifacts"), core=Approved(), sim=series.InlineSim(None), fees=sr._rehearsal_fees("KXBTC15M"))
    with pytest.raises(guards.DataNotGranted, match="for paper use: the grant on record does not cover paper use"):
        w.run(permit_for("paper"), lambda a: True, **paper)
    only(w.control, {s: ["observe", "paper"] for s in GRANTABLE})
    with pytest.raises(guards.DataNotGranted, match="for pilot use: the grant on record does not cover pilot use"):
        w.run(permit_for("paper"), lambda a: True, evaluator={"socket_path": str(tmp_path / "no.sock"), "publish_dir": str(tmp_path / "no")}, **paper)
    only(w.control, {s: ["diagnostic"] for s in GRANTABLE})
    with pytest.raises(guards.DataNotGranted, match="for observe use"):           # a diagnostic grant is not an observe grant
        w.run(permit_for(), lambda a: True, artifacts=str(tmp_path / "artifacts"))
    assert (w.sockets, w.gets, w.listings, w.headers, w.candles, w.assembly) == ([], [], [], 0, [], None)
    w.shadow.close()


def test_the_check_every_connection_and_request_asks_reads_the_grant_afresh(tmp_path, gates):
    """`series.source_check` is what the live run hands each source: the authorization's window, the release, then the
    grant, read from the file at each call. Withdrawn, the next attempt is refused before the transport is touched."""
    path = str(tmp_path / "control.db")
    led = control(path)
    grant_all(led, uses=["observe"])
    led.close()
    permit = permit_for()
    clock = lambda: permit.start_ts + 1000                                       # noqa: E731
    connect = Connect()
    with pytest.raises(ConnectionRefusedError):                                   # granted: the fake transport is reached
        live.opener("kraken", path, connect=connect, check=series.source_check(permit, clock, path, "kraken", ("observe",)))()
    withdraw(path, "kraken")
    with pytest.raises(guards.DataNotGranted, match="kraken for observe use: the grant was withdrawn"):
        live.opener("kraken", path, connect=connect, check=series.source_check(permit, clock, path, "kraken", ("observe",)))()
    with pytest.raises(guards.DataNotGranted, match="brti for observe use"):     # Kalshi's stream carries the index: it needs both grants
        withdraw(path, "brti")
        series.source_check(permit, clock, path, "kalshi", ("observe",))()
    series.source_check(permit, clock, path, "kalshi_hourly", ("observe",))()    # the ladder's connection carries books only
    assert connect.calls == ["ws.kraken.com"]
    os.rename(path, path + ".away")                                              # no control ledger: refused as sealed, before any grant is read
    with pytest.raises(guards.NotReleased, match="no control ledger"):
        series.source_check(permit, clock, path, "coinbase", ("observe",))()


def test_a_grant_withdrawn_while_a_run_is_up_ends_it_at_its_next_second(tmp_path, gates):
    w = FakeWorld(tmp_path)
    seen = {}

    def until(a):
        if "at" not in seen and a.run.counts["seconds"] >= 2:
            withdraw(w.control, "kraken")
            seen.update(at=time.monotonic(), sockets=len(w.sockets), seconds=a.run.counts["seconds"])
        if "at" in seen:
            seen["last_seconds"] = a.run.counts["seconds"]
        return False                                                              # never: the run must end by itself
    with pytest.raises(guards.DataNotGranted, match="kraken for observe use: the grant was withdrawn"):
        w.run(permit_for(), until, artifacts=str(tmp_path / "artifacts"), timeout_s=20)
    assert time.monotonic() - seen["at"] < 5                                     # its next second, plus the time to stop and close
    assert seen["last_seconds"] - seen["seconds"] <= 2                            # no more than the second in hand and the next
    assert len(w.sockets) == seen["sockets"] and all(ws.closed for ws in w.sockets)
    w.shadow.close()


# ------------------------------------------------------------------------------------------------ the feed check
def test_the_feed_check_attaches_the_granted_subset_only_and_names_the_rest(tmp_path, gates, monkeypatch):
    from kalshi_trading.modes import feed_check as fc
    monkeypatch.setattr(fc, "MIN_SECONDS", 3)
    monkeypatch.setattr(fc, "GRACE_S", 1)
    w = World(tmp_path)
    path = os.path.join(w.state_dir, "control.db")
    only(path, {s: ["observe", "paper", "pilot", "history"] for s in GRANTABLE})  # every use but the diagnostic's
    before = files(w.state_dir)
    with pytest.raises(fc.FeedCheckBlocked, match="data rights: feed check: no source has a data grant for diagnostic use"):
        start(w, seconds=4)
    assert w.calls == 0 and w.sockets == [] and w.gets == [] and w.listings == [] and files(w.state_dir) == before
    only(path, {"coinbase": ["diagnostic"], "kraken": ["diagnostic"], "kalshi": ["observe"]})
    before = files(w.state_dir)
    rep = start(w, seconds=4)
    assert sorted({ws.host for ws in w.sockets}) == ["ws-feed.exchange.coinbase.com", "ws.kraken.com"]
    assert w.listings == [] and w.gets == [] and w.candles == [] and w.headers == 0  # nothing of Kalshi listed, signed or asked
    assert rep["sources_left_out_without_a_grant"] == ["kalshi", "kalshi_rest", "kalshi_hourly", "kalshi_hourly_rest", "kalshi_hourly_candles",
                                                       "bitstamp", "coinbase_candles"]
    assert set(rep["sources"]) == {"coinbase", "kraken"} and rep["sources"]["coinbase"]["messages"] > 0 and rep["sources"]["kraken"]["messages"] > 0
    assert rep["can_send_orders"] is False and rep["qualifies_nothing"] is True and rep["first_blocking_reason"] is not None
    assert {k: v for k, v in files(w.state_dir).items() if k != "shadow.lock"} == before   # nothing a gate reads was written
    with pytest.raises(fc.FeedCheckBlocked, match="data rights:"):
        withdraw(path, "coinbase", "kraken")
        start(w, seconds=4)


# ------------------------------------------------------------------------------------------------ the backfill
def test_the_candle_backfill_needs_the_history_use_and_stops_at_a_withdrawal(tmp_path, gates):
    from test_backfill import SAID
    from test_backfill import World as BackfillWorld
    w = BackfillWorld(tmp_path)
    path = os.path.join(w.state, "control.db")
    only(path, {"coinbase_candles": ["observe"]})
    with pytest.raises(guards.DataNotGranted, match="coinbase_candles for history use"):
        w.preview()
    only(path, {"coinbase_candles": ["history"]})
    w.arm(w.preview(permission=SAID))
    sent = []

    def on_request(did):
        sent.append(did)
        if len(sent) == 2:
            withdraw(path, "coinbase_candles")
    rep = w.run(on_request=on_request)
    assert rep["ended"] == "refused" and "coinbase_candles for history use: the grant was withdrawn" in rep["why"]
    assert rep["requests_sent"] == 2 == w.venue.requests                          # the request after the withdrawal was never sent


# ------------------------------------------------------------------------------------------------ the commands
def test_the_commands_record_and_withdraw_one_source_and_status_shows_the_uses_only(tmp_path, capsys):
    cfg = {"state_dir": str(tmp_path), "artifacts_dir": str(tmp_path)}
    control(str(tmp_path / "control.db")).close()
    p = cli.parser()
    for argv in (["data-grant", "coinbase", "--basis", BASIS, "--by", "owner"],                   # no use named
                 ["data-grant", "coinbase", "--use", "all", "--basis", BASIS, "--by", "owner"],  # no wildcard
                 ["data-grant", "binance", "--use", "observe", "--basis", BASIS, "--by", "owner"]):
        with pytest.raises(SystemExit):
            p.parse_args(["--config", "kt.toml", *argv])
    a = p.parse_args(["--config", "kt.toml", "data-grant", "coinbase", "--use", "observe", "--use", "diagnostic", "--basis", BASIS, "--by", "owner"])
    assert cli.needs_execution_settings(a) is False
    assert a.fn(a, cfg) == 0 and "coinbase for diagnostic, observe use" in capsys.readouterr().out
    a = p.parse_args(["--config", "kt.toml", "data-grant", "deribit", "--use", "observe", "--basis", BASIS, "--by", "owner"])
    with pytest.raises(guards.DataNotGranted, match="blocked in this build"):
        a.fn(a, cfg)
    led = L.Ledger(str(tmp_path / "control.db"), readonly=True)
    state = guards.grants_state(led)
    led.close()
    assert state["coinbase"] == ["diagnostic", "observe"] and state["deribit"] == "none"
    a = p.parse_args(["--config", "kt.toml", "data-withdraw", "coinbase", "--by", "owner", "--why", "made up, in a test: ended"])
    assert a.fn(a, cfg) == 0 and "withdrawn" in capsys.readouterr().out
    led = L.Ledger(str(tmp_path / "control.db"), readonly=True)
    assert guards.grants_state(led)["coinbase"] == "withdrawn"
    led.close()


# ------------------------------------------------------------------------------------------------ no other way in
def args(text: str, i: int) -> str:
    """The arguments of the call whose "(" ends at `i`: up to its matching ")"."""
    depth, j = 1, i
    while depth:
        depth += {"(": 1, ")": -1}.get(text[j], 0)
        j += 1
    return text[i:j - 1]


def test_every_guarded_transport_in_the_package_is_handed_a_check_that_reads_the_grants():
    """No caller of the guarded transports outside the live run and the backfill, and each hands a check that reads
    the grants: the live run's `check_for` (`series.source_check`), the backfill's `check` (`guards.grants_hold`)."""
    root = os.path.dirname(os.path.dirname(live.__file__))
    pat = re.compile(r"\blive\.(opener|open_source|listing_fetch|candle_fetch|ladder_candle_fetch|gates_open)\(")
    callers = {}
    for d, _, fs in os.walk(root):
        for f in fs:
            if f.endswith(".py"):
                text = open(os.path.join(d, f)).read()
                n = len(pat.findall(text))
                if n:
                    callers[os.path.relpath(os.path.join(d, f), root)] = text
    assert sorted(callers) == [os.path.join("modes", "backfill.py"), os.path.join("modes", "series.py")]
    ser = callers[os.path.join("modes", "series.py")]
    calls = [args(ser, m.end()) for m in re.finditer(r"\blive\.(opener|listing_fetch|candle_fetch|ladder_candle_fetch)\(", ser)]
    assert len(calls) == 7                                                        # three openers (one for the three venues), four fetches
    for text in calls:
        assert re.search(r"\bcheck=check_for\(", text) and re.search(r"\bpermits=permits\b", text), text[:160]   # the grants, and the run's permissions
    assert "live.gates_open(control_path, check, permits)" in ser and "options_inputs(control_path, check=check_for(\"deribit\")" in ser
    (options,) = [args(ser, m.end()) for m in re.finditer(r"= options_inputs\(", ser)]
    assert "permits=permits" in " ".join(options.split())
    body = ser[ser.index("def source_check("):ser.index("def data_uses(")]
    assert body.index("permit.require_live(") < body.index("guards.grants_hold(")
    bf = callers[os.path.join("modes", "backfill.py")]
    check = bf[bf.index("        def check():"):bf.index("        fetch = live.candle_fetch(")]
    assert "guards.grants_hold(control_path, guards.SOURCE_SUBJECTS[SOURCE], (\"history\",), PERMITS)" in check
    (fetch,) = [args(bf, m.end()) for m in re.finditer(r"\blive\.candle_fetch\(", bf)]
    assert "check=check" in fetch and "permits=PERMITS" in fetch and backfill.PERMITS == ("history",)
    assert "guards.require_grants(control_ledger, guards.SOURCE_SUBJECTS[SOURCE], (\"history\",))" in bf
    assert backfill.SOURCE == "coinbase_candles"
