"""`kt shadow run` (`modes/shadow_run.py`): the process that holds an armed shadow run, and the commands around it.
Everything is offline: the transports are the fakes of test_series.py, the authorization is armed in a made-up world
whose clock says January 2027, and the "strategy" is the scripted stand-in behind a test double.
"""
import fcntl
import json
import os
import signal
import sqlite3
import threading
import time

import pytest
from kit import Interrupted, signal_that_can_start_no_thread
from test_series import BTC, Approved, FakeWorld, jan
from test_shadow_auth import World

from kalshi_trading import cli, fivepm, guards, watch, watch_facts
from kalshi_trading import ledger as L
from kalshi_trading.modes import series, shadow, shadow_run
from kalshi_trading.modes import series_rehearsal as sr


def armed(tmp_path, monkeypatch=None, **kw):
    """A world in which an observe-phase shadow run is armed (bound to env "prod", account "acct"), and fake
    transports whose clock begins at 15:01:00 on 5 January 2027."""
    w = World(tmp_path / "w")
    p = w.preview(phase="observe", **kw)
    w.arm(p)
    fw = FakeWorld(tmp_path / "fw")
    fw.account = "acct"
    if monkeypatch is not None:
        monkeypatch.delenv("KT_OFFLINE")                                          # sockets stay forbidden by conftest; the transports are fakes
        monkeypatch.setattr(shadow_run, "WATCH_EVERY_S", 1)
    return w, fw, os.path.dirname(w.art)


def go(w, fw, state, until=lambda a: False, *, timeout_s=15.0, notes=None, calls=None, after=None, **kw):
    """`shadow_run.start` on the fakes. `until(a)` is polled from another thread and stops the run (as a signal would);
    `after(a)` is called once the run is ready."""
    halt = threading.Event()
    errors = []

    def ready(a):
        deadline = time.monotonic() + timeout_s

        def loop():
            try:
                while time.monotonic() < deadline and not halt.is_set() and not until(a):
                    time.sleep(0.05)
            except BaseException as err:  # noqa: BLE001
                errors.append(err)
            finally:
                halt.set()
        threading.Thread(target=loop, daemon=True).start()
        if after is not None:
            after(a)

    def connect_api():
        if calls is not None:
            calls.append("connect")
        return fw
    opts = dict(state_dir=state, artifacts_dir=w.art, connect_api=connect_api, fees=None, stop_file=os.path.join(state, "STOP"),
                notify=(notes.append if notes is not None else None), halt=halt, signals=False, clock=fw.clock, connect=fw.connect, get=fw.get,
                core=Approved(), on_ready=ready)
    out = shadow_run.start(**{**opts, **kw})
    if errors:
        raise errors[0]
    return out


def journal(state):
    led = L.Ledger(os.path.join(state, "shadow.db"), readonly=True)
    try:
        return [(r["kind"], json.loads(r["body"])) for r in led.db.execute("SELECT kind, body FROM journal ORDER BY id")]
    finally:
        led.close()


# ------------------------------------------------------------------------------------------ the run
def test_the_armed_run_begins_once_observes_read_only_and_stops_cleanly(tmp_path, monkeypatch):
    w, fw, state = armed(tmp_path, monkeypatch)
    notes, calls, lines = [], [], []
    monkeypatch.setattr(shadow_run, "LOG_EVERY_S", 1)
    st = go(w, fw, state, lambda a: a.run.counts["seconds"] >= 2 and a.run.counts["markets_begun"] == 1 and a.backfill.counts["minutes_stored"] > 0,
            notes=notes, calls=calls, say=lines.append)
    said = [json.loads(x) for x in lines]                                         # what the journal shows: the beginning, then a line now and then
    lacks = said[0].pop("spot_minutes_nobody_asks_for")                           # nothing was downloaded first, and this run never asks for what came before its history
    assert lacks == dict(minutes=7 * 1440, first="2026-12-29 15:00:00 UTC", last="2027-01-05 14:59:00 UTC", the_rule_has_no_value_before="2027-01-12 15:01:00 UTC",
                         of_those_in_the_protected_window=9 * 60,
                         note=lacks["note"]) and "`kt backfill` does, before the run is started" in lacks["note"]
    assert journal(state)[-2][1]["spot_minutes_nobody_asks_for"] == lacks
    assert said[0] == {"shadow_run": st["run_id"], "phase": "observe", "series": "KXBTC15M", "began": "now", "until_ts": shadow.active(w.led).end_ts,
                       "can_send_orders": False}
    assert len(said) >= 3 and all(x["can_send_orders"] is False and x["shadow_run"] == st["run_id"] for x in said)
    assert said[-1]["counts"]["seconds"] >= 2 and said[-1]["markets_running"] == [BTC] and said[-1]["sources_ended"] == []
    assert st["ended"] == "stopped" and st["restart"] is False and st["phase"] == "observe" and st["can_send_orders"] is False
    assert st["counts"]["markets_begun"] == 1 and st["markets_left_unreported"] == [BTC] and st["what_this_is"] == series.OBSERVE_NOTE
    assert calls == ["connect"] and notes[0] == "READY=1" and notes[-1] == "STOPPING=1" and set(notes[1:-1]) <= {"WATCHDOG=1"}
    kinds = [k for k, _ in journal(state)]
    assert kinds[-2:] == ["shadow_process_started", "shadow_process_stopped"] and journal(state)[-2][1]["restart"] is False
    assert all(ws.closed for ws in fw.sockets) and len(fw.sockets) == 5
    # What is on record afterwards, read from files only.
    s = shadow_run.status(state, jan(15, 2))
    assert s["shadow_run"]["phase"] == "observe" and s["a_process_has_begun_it"] is True and s["ended"] is None and s["can_send_orders"] is False
    assert s["last_status_written"]["stopped"] is True and s["last_status_written"]["counts"]["markets_begun"] == 1
    assert s["last_status_written"]["connections"]["ended"] == {} and s["spot_record"]["minutes"] > 0
    rep = shadow_run.report(state)
    five = rep.pop("five_pm_exclusion")                                         # the 5 pm policy, and the process's own counts of it
    assert rep == {"markets": 0, "run_id": s["shadow_run"]["run_id"], "runs_with_reports_on_disk": [], "can_send_orders": False}
    assert five["policy"] == fivepm.POLICY and five["registered_block_utc"] == ["2026-12-16T00:00:00Z", "2027-03-10T00:00:00Z"]
    assert five["counts_in_the_last_status_written"] == {k: 0 for k in fivepm.COUNTS} == s["last_status_written"]["five_pm_exclusion"]["counts"]
    # The same run is not begun a second time: its authorization did not say it may resume, so it is over.
    with pytest.raises(shadow.ShadowBlocked, match="did not allow resuming after a restart; it is ended"):
        go(w, fw, state, calls=calls)
    assert calls == ["connect"] and shadow.active(w.led) is None and len(fw.sockets) == 5          # nothing connected for the second start
    with pytest.raises(shadow.ShadowBlocked, match="no shadow run is authorized"):
        go(w, fw, state, calls=calls)
    assert shadow_run.status(state, jan(15, 2))["ended"].startswith("restart")


def test_a_start_that_fails_before_anything_is_attached_is_not_the_runs_one_beginning(tmp_path, monkeypatch):
    """The owner arms a run that may not resume, starts the process, and something local fails first: the strategy
    process, the spot record. Nothing was connected and nothing read, so the same authorization can still begin."""
    w, fw, state = armed(tmp_path, monkeypatch)
    real, calls = series.reload_minutes, []

    def fails_once(core, minute_store, now_s):
        calls.append(now_s)
        if len(calls) == 1:
            raise RuntimeError("the strategy process went away while it was given the spot record")
        return real(core, minute_store, now_s)
    monkeypatch.setattr(series, "reload_minutes", fails_once)
    with pytest.raises(RuntimeError, match="went away"):
        go(w, fw, state)
    assert w.led.get_meta("shadow_started") is None and shadow.active(w.led) is not None and fw.sockets == [] and fw.listings == [] and fw.gets == []
    assert journal(state)[-1][0] == "shadow_process_failed_before_it_began" and "went away" in journal(state)[-1][1]["error"]
    assert shadow_run.status(state, jan(15, 2))["a_process_has_begun_it"] is False
    st = go(w, fw, state, lambda a: a.run.counts["seconds"] >= 1)                  # the second start is the beginning, not a restart
    assert st["restart"] is False and st["ended"] == "stopped" and w.led.get_meta("shadow_started") is not None
    with pytest.raises(shadow.ShadowBlocked, match="did not allow resuming after a restart; it is ended"):
        go(w, fw, state)                                                          # and from then on the rule is the same as ever


def test_an_authorization_that_allows_it_resumes_after_a_restart(tmp_path, monkeypatch):
    w, fw, state = armed(tmp_path, monkeypatch, resume_after_restart=True)
    first = go(w, fw, state, lambda a: a.run.counts["seconds"] >= 1)
    second = go(w, fw, state, lambda a: a.run.counts["seconds"] >= 1)
    assert (first["restart"], second["restart"]) == (False, True) and second["run_id"] == first["run_id"] and shadow.active(w.led) is not None
    assert [p["restart"] for k, p in journal(state) if k == "shadow_process_started"] == [False, True]
    # ... but only while every gate is still met: without verified parity the resumed start is refused too.
    os.remove(os.path.join(w.art, "PARITY_VERIFIED.json"))
    with pytest.raises(shadow.ShadowBlocked, match="parity"):
        go(w, fw, state)


def test_the_stop_switch_a_disarm_and_the_end_of_the_window_each_end_the_run(tmp_path, monkeypatch):
    # the STOP switch
    w, fw, state = armed(tmp_path / "stop", monkeypatch, resume_after_restart=True)

    def later(fn):
        return lambda a: threading.Timer(1.2, fn).start()
    st = go(w, fw, state, after=later(lambda: open(os.path.join(state, "STOP"), "w").close()))
    assert st["ended"] == "the STOP switch was set" and journal(state)[-1] == ("shadow_process_stopped", {"run_id": st["run_id"], "why": "the STOP switch was set"})
    with pytest.raises(shadow.ShadowBlocked, match="the STOP switch is set: nothing starts while it exists"):
        go(w, fw, state)
    # `kt disarm` from another process: the run's record says it is ended
    w, fw, state = armed(tmp_path / "disarm")

    def disarm():
        led = L.Ledger(os.path.join(state, "shadow.db"), clock=fw.clock)
        shadow.end(led, "disarm")
        led.close()
    st = go(w, fw, state, after=later(disarm))
    assert st["ended"] == "the run was ended (`kt disarm`), or its window is over"
    # the window: four seconds after this process begins
    w, fw, state = armed(tmp_path / "window", end_ts=jan(15, 1, 4) * 1000)
    notes = []
    st = go(w, fw, state, notes=notes)
    assert st["ended"] == "the authorization's window is over" and st["stopped"] is True and notes[-1] == "STOPPING=1"
    assert st["counts"]["seconds"] <= 4 and all(ws.closed for ws in fw.sockets)


def test_a_signal_stops_the_run_cleanly(tmp_path, monkeypatch):
    w, fw, state = armed(tmp_path, monkeypatch)
    old = {sig: signal.getsignal(sig) for sig in (signal.SIGTERM, signal.SIGINT)}
    try:
        st = go(w, fw, state, signals=True, after=lambda a: threading.Timer(0.8, os.kill, (os.getpid(), signal.SIGTERM)).start())
    finally:
        for sig, handler in old.items():
            signal.signal(sig, handler)
    assert st["ended"] == "stopped by a signal" and st["stopped"] is True and all(ws.closed for ws in fw.sockets)
    with open(os.path.join(state, "shadow", "status.json")) as fh:
        last = json.load(fh)
    assert last["stopped"] is True                                                # the last status was written on the way out
    # What the watcher is told of this very run (watch_facts.py), at its last second: it is open, and when each source last gave data.
    # None had yet, in a second: that counts from the start of the process, so a run that has just begun is no outage.
    told = dict(observing=False, feeds_at_ms=None, feeds={})
    watch_facts._observation(told, state, last["at_s"] * 1000)
    assert told["observing"] is True and told["feeds_at_ms"] == last["at_s"] * 1000 and told["feeds"] == last["last_data_ms"]
    assert set(told["feeds"]) == set(watch.SOURCES) and all(abs(last["at_s"] * 1000 - v) <= 2_000 for v in told["feeds"].values())


@pytest.mark.parametrize("sig", [signal.SIGTERM, signal.SIGINT], ids=lambda s: s.name)
def test_a_signal_waits_for_no_lock_that_the_thread_it_interrupts_may_hold(tmp_path, monkeypatch, handlers, sig):
    """A second signal finds the first one's handler where the run's event is being set, in that event's own lock. Handled there
    by setting it again, the run waited for itself for ever: no end record, and nothing but SIGKILL ended it."""
    w, fw, state = armed(tmp_path, monkeypatch)
    seconds = []
    halt = Interrupted(sig, lambda: len(seconds) >= 2)
    st = go(w, fw, state, signals=True, halt=halt, after=lambda a: a.run.after.append(seconds.append))
    assert halt.returned and st["ended"] == "stopped by a signal" and st["stopped"] is True and all(ws.closed for ws in fw.sockets) and len(seconds) <= 4


def test_a_signal_whose_handler_can_start_no_thread_ends_the_run_all_the_same(tmp_path, monkeypatch, handlers):
    """At the next look of the run at itself, five seconds away at most."""
    w, fw, state = armed(tmp_path, monkeypatch)
    seconds = []

    def second(s):
        seconds.append(s)
        if len(seconds) == 2:
            signal_that_can_start_no_thread(signal.SIGTERM)
    st = go(w, fw, state, signals=True, after=lambda a: a.run.after.append(second))
    assert st["ended"] == "stopped by a signal" and st["stopped"] is True and all(ws.closed for ws in fw.sockets) and len(seconds) <= 2 + shadow_run.WATCH_EVERY_S


def test_the_engines_own_commands_work_beside_a_running_shadow_run_and_its_spot_record(tmp_path, monkeypatch, capsys):
    """The run keeps its spot-minute record in the state folder, next to the ledgers. The engine service looks at that
    folder every thirty seconds (its heartbeat), at every start (recovery), and so do `kt status` and `kt disarm`.
    None of them may die of the record, change it, or end a run for it."""
    w, fw, state = armed(tmp_path, monkeypatch, resume_after_restart=True)
    path = cfg_file(tmp_path, state, w.art)
    cfg = cli._cfg(path)
    live = []

    def minutes_on_disk(a):
        if a.backfill.counts["minutes_stored"] > 0 and not live:
            live.append(cli._status(cfg))                                         # what the service's heartbeat does, while the run is going
        return bool(live)
    st = go(w, fw, state, minutes_on_disk)
    assert json.loads(capsys.readouterr().out.splitlines()[0])["began"] == "now"   # the run's own line for the journal
    run_id, record = st["run_id"], os.path.join(state, "spot-minutes.db")
    assert live[0]["not_ledgers"] == ["spot-minutes.db"] and live[0]["unreadable"] == {} and sorted(live[0]["ledgers"]) == ["control.db", "shadow.db"]

    def minutes():
        db = sqlite3.connect(f"file:{record}?mode=ro", uri=True)
        try:
            return (sorted(r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")),
                    db.execute("SELECT count(*), min(t), max(t) FROM minutes").fetchone())
        finally:
            db.close()
    before = minutes()
    assert before[0] == ["absent", "minutes", "notes", "revisions"] and before[1][0] > 0
    monkeypatch.setattr(L.Ledger, "now", lambda self: fw.clock())                 # the commands' own ledgers on the made-up January clock

    class A:
        interval = 1
    assert cli.cmd_service(A(), cfg, sleep=lambda s: None, beats=2) == 0          # a restart of the engine service: recovery, then beats
    out = capsys.readouterr().out
    assert out.startswith("RECOVERY: nothing is armed") and "spot-minutes.db: not a ledger, left alone" in out
    assert "shadow.db: revoked 0 outstanding authorization(s)\n" in out          # this run's owner let it survive a restart
    beats = [json.loads(x) for x in out.splitlines() if x.startswith("{")]
    assert [b["shadow_runs"] for b in beats] == [[run_id], [run_id]] and all(b["unreadable"] == [] and "status_error" not in b for b in beats)
    assert cli.main(["--config", path, "status"]) == 0
    assert json.loads(capsys.readouterr().out)["ledgers"]["shadow.db"]["shadow_run"]["run_id"] == run_id
    assert cli.main(["--config", path, "disarm"]) == 0                            # the owner's disarm ends the run; the record stays as it is
    out = capsys.readouterr().out
    assert f"shadow.db: revoked 0 outstanding authorization(s); shadow run {run_id} ended (disarm)" in out
    assert "spot-minutes.db: not a ledger, left alone" in out and "INCOMPLETE" not in out
    assert minutes() == before and shadow_run.status(state, jan(15, 2))["spot_record"]["minutes"] == before[1][0]


# ------------------------------------------------------------------------------------------ refusals, all before anything connects
def test_nothing_starts_without_an_armed_run_the_gates_the_lock_and_the_same_credentials(tmp_path, monkeypatch):
    calls = []
    # nothing armed: no ledger at all, and a ledger with no run
    w = World(tmp_path / "none")
    fw = FakeWorld(tmp_path / "fw")
    state = os.path.dirname(w.art)
    with pytest.raises(shadow.ShadowBlocked, match="no shadow run is authorized"):
        go(w, fw, state, calls=calls)
    empty = tmp_path / "a-state-folder-with-nothing-in-it"
    empty.mkdir()
    with pytest.raises(shadow.ShadowBlocked, match="no shadow run is authorized"):
        go(w, fw, str(empty), calls=calls)
    assert sorted(os.listdir(empty)) == ["shadow.lock"]                           # no ledger was made in order to refuse
    # another process holds the lock
    w, fw, state = armed(tmp_path / "lock")
    with open(os.path.join(state, "shadow.lock"), "a+") as held:
        fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with pytest.raises(shadow.ShadowBlocked, match="another shadow process holds the lock"):
            go(w, fw, state, calls=calls)
    # the key, subaccount or environment is not the one the authorization is bound to
    for attr, other in (("account", "prod:another-key:0"), ("env", "demo")):
        w, fw, state = armed(tmp_path / attr)
        setattr(fw, attr, other)
        seen = []
        with pytest.raises(shadow.ShadowBlocked, match="bound to another key, subaccount or environment"):
            go(w, fw, state, calls=seen)
        assert seen == ["connect"] and w.led.get_meta("shadow_started") is None and fw.sockets == []      # the client was built; nothing was opened
        assert shadow.active(w.led) is not None                                   # the run itself is untouched: the right key can still begin it
    # a gate that is no longer met: the wrapper changed after the run was armed
    w, fw, state = armed(tmp_path / "parity")
    with open(os.path.join(w.art, "PARITY_VERIFIED.json")) as fh:
        par = json.load(fh)
    with open(os.path.join(w.art, "PARITY_VERIFIED.json"), "w") as fh:
        json.dump(dict(par, wrapper_sha256="an older wrapper"), fh)
    with pytest.raises(shadow.ShadowBlocked, match="the wrapper changed since parity was verified"):
        go(w, fw, state, calls=calls)
    # no release on record (a run cannot be armed like this; the start checks all the same)
    w, fw, state = armed(tmp_path / "sealed")
    w.control.db.execute("DELETE FROM meta WHERE k='release_ack'")
    with pytest.raises(shadow.ShadowBlocked, match="release:"):
        go(w, fw, state, calls=calls)
    assert calls == [] and fw.sockets == [] and fw.listings == [] and fw.gets == []


def test_offline_the_run_can_be_started_and_every_source_refuses(tmp_path, monkeypatch):
    w, fw, state = armed(tmp_path)                                                # KT_OFFLINE=1, as in every test and in CI
    monkeypatch.setattr(shadow_run, "WATCH_EVERY_S", 1)
    st = go(w, fw, state, lambda a: len(a.pump.ended) == 9)
    assert len(st["pump"]["ended"]) == 9 and all("KT_OFFLINE=1" in why for why in st["pump"]["ended"].values())
    assert fw.sockets == [] and fw.listings == [] and fw.gets == [] and st["feed"]["ok"] is False


# ------------------------------------------------------------------------------------------ the record on disk
def test_the_report_sums_what_a_run_wrote_and_reads_files_only(tmp_path):
    w, fw, state = armed(tmp_path)
    run_id = shadow.active(w.led).run_id
    out = sr.rehearse_standin(str(tmp_path / "r"), n_markets=3, phase="observe")
    log = series.MarketLog(os.path.join(state, "shadow", f"{run_id}.markets.jsonl"))
    for m in out["markets"]:
        log(m)
    r = shadow_run.report(state)
    assert r["run_id"] == run_id and r["phase"] == "observe" and r["totals"]["markets"] == 3 and r["what_this_is"] == series.OBSERVE_NOTE
    assert r["runs_with_reports_on_disk"] == [run_id] and "each_market" not in r and "paper" not in r
    assert [m["ticker"] for m in shadow_run.report(state, run_id, markets=True)["each_market"]] == [m["ticker"] for m in out["markets"]]
    assert shadow_run.report(state, "another-run")["markets"] == 0
    with pytest.raises(ValueError, match="a run id is letters"):
        shadow_run.report(state, "../../etc/passwd")
    assert shadow_run.status(str(tmp_path / "r"), 0) == {"shadow_run": None, "can_send_orders": False}


# ------------------------------------------------------------------------------------------ the commands
def cfg_file(tmp_path, state, art, *, read=False) -> str:
    path = tmp_path / "c.toml"
    path.write_text(f'state_dir = "{state}"\nartifacts_dir = "{art}"\n' + ("[production]\nread_enabled = true\n" if read else ""))
    return str(path)


def test_the_commands_rehearse_offline_and_refuse_to_run_what_is_not_armed_or_not_enabled(tmp_path, capsys, monkeypatch):
    state = tmp_path / "state"
    state.mkdir()
    base = ["--config", cfg_file(tmp_path, state, tmp_path / "artifacts")]
    assert cli.main(base + ["shadow", "rehearse", "--stand-in"]) == 0
    out = capsys.readouterr().out
    assert "SCRIPTED STAND-IN" in out and "not Strategy A" in out and "REHEARSAL PASSED" in out and "can send orders: False" in out
    assert out.count("6 of 6 identical") == 3 and "orders by the rule 18" in out
    assert cli.main(base + ["shadow", "rehearse", "--stand-in", "--phase", "observe"]) == 0
    out = capsys.readouterr().out
    assert "OBSERVATION ONLY" in out and "REHEARSAL PASSED" in out and "orders by the rule" not in out and "pilot" not in out
    assert cli.main(base + ["shadow", "rehearse"]) == 2                           # no approved artifact here: the real one refuses
    assert "REFUSED/ERROR" in capsys.readouterr().err
    # run: production reads are off in this config; with them on, there is still nothing armed, and no client is built
    monkeypatch.setattr(cli, "_connect", lambda *a, **k: pytest.fail("a connection was attempted"))
    assert cli.main(base + ["shadow", "run"]) == 2
    assert "REFUSED: production read access is disabled" in capsys.readouterr().out
    on = ["--config", cfg_file(tmp_path, state, tmp_path / "artifacts", read=True)]
    assert cli.main(on + ["shadow", "run"]) == 2
    assert "ShadowBlocked: no shadow run is authorized" in capsys.readouterr().err
    assert cli.main(on + ["shadow", "report"]) == 0
    assert json.loads(capsys.readouterr().out)["note"] == "no shadow run is on record"
    assert cli.main(on + ["shadow", "status"]) == 0
    assert json.loads(capsys.readouterr().out) == {"can_send_orders": False, "shadow_run": None}
    assert not os.path.exists(state / "shadow.db") and not os.path.exists(state / "shadow")          # refusals and reads made nothing


def test_the_observe_phase_has_its_own_gates_on_the_command_line(tmp_path, capsys, monkeypatch):
    w = World(tmp_path / "w")                                                     # released, approved, parity verified; the inputs are not ready
    state = os.path.dirname(w.art)
    off, on = ["--config", cfg_file(tmp_path, state, w.art)], ["--config", cfg_file(tmp_path / "w", state, w.art, read=True)]
    assert cli.main(off + ["shadow", "check"]) == 1                               # the paper phase waits for every input
    out = capsys.readouterr().out
    assert "SHADOW (paper phase): BLOCKED, model unarmed" in out and "input options:" in out
    assert cli.main(off + ["shadow", "check", "--phase", "observe"]) == 0         # observing is how the inputs are checked
    assert "SHADOW (observe phase): ready" in capsys.readouterr().out
    assert cli.main(off + ["shadow", "preview", "--until", "2027-01-15T00:00", "--phase", "observe"]) == 2
    assert "REFUSED: production read access is disabled" in capsys.readouterr().out
    assert cli.main(off + ["shadow", "preview", "--until", "2027-01-15T00:00"]) == 2          # paper: refused at its gates, before the switch is even read
    assert "shadow mode blocked (paper phase)" in capsys.readouterr().err
    # with production reads enabled the preview is made with the key's binding and can be armed; here the "client" is a stand-in
    monkeypatch.setattr(cli, "_connect", lambda cfg, env: type("Api", (), {"env": env, "account": "acct"})())
    monkeypatch.setattr(L.Ledger, "now", lambda self: w.clock())                  # the command's own ledgers on the made-up January clock
    assert cli.main(on + ["shadow", "preview", "--until", "2027-01-05T17:00", "--phase", "observe", "--history-from", "2026-12-10T00:00"]) == 2
    assert "protected" in capsys.readouterr().err                                 # the candle history may never begin inside the protected window
    assert cli.main(on + ["shadow", "preview", "--until", "2027-01-05T17:00", "--phase", "observe", "--history-from", "2027-01-01T00:00"]) == 0
    out = capsys.readouterr().out
    p = json.loads(out[:out.index("\nThis authorizes")])
    assert p["phase"] == "observe" and p["candle_history_from_s"] == jan(0) - 4 * 86_400 and "OBSERVATION ONLY" in out and "shadow run" in out
    lacks = p["spot_minutes_nobody_asks_for"]                                     # no spot record here: of the last seven days, all that came before that history
    assert (lacks["first"], lacks["last"], lacks["minutes"]) == ("2026-12-29 14:58:00 UTC", "2026-12-31 23:59:00 UTC", 2 * 1440 + 9 * 60 + 2)
    assert lacks["of_those_in_the_protected_window"] == 9 * 60 + 2 and "\n542 of them lie in the protected window: nothing ever asks for those" in out
    assert f"NOTE, before you arm this: {lacks['minutes']} minutes" in out[out.index("\nThis authorizes"):] and "no value before 2027-01-08 00:01:00 UTC" in out
    assert cli.main(on + ["shadow", "preview", "--until", "2027-01-05T17:00", "--history-from", "2027-01-01T00:00"]) == 2
    capsys.readouterr()
    assert cli.main(on + ["shadow", "arm", "--run-id", p["run_id"], "--approve", "SHADOW wrong"]) == 2
    assert "approval does not match this exact preview" in capsys.readouterr().err
    assert cli.main(on + ["shadow", "arm", "--run-id", p["run_id"], "--approve", p["approval_phrase"]]) == 0          # the stored preview's phase decides the gates
    assert json.loads(capsys.readouterr().out) == {"armed": p["run_id"], "phase": "observe", "until_ts": jan(17) * 1000, "can_send_orders": False}
    assert cli.main(on + ["shadow", "preview", "--until", "2027-01-05T17:00", "--phase", "observe"]) == 2
    assert "already authorized" in capsys.readouterr().err                        # one run at a time on a ledger
    led = L.Ledger(os.path.join(state, "shadow.db"), readonly=True)
    assert int(led.get_meta("candle_history_from_s")) == jan(0) - 4 * 86_400 and guards.is_crypto_ticker(shadow.active(led).series)
    led.close()


@pytest.mark.parametrize("machine_days", (-400, 400), ids=("the-machines-clock-400-days-behind", "the-machines-clock-400-days-ahead"))
def test_the_status_judges_a_runs_window_by_the_time_it_is_handed_whatever_the_machines_clock_says(tmp_path, monkeypatch, machine_days):
    """`shadow_run.status(state, now_s)` is handed a time, and the run's window is judged by that one, like the rest of
    its answer. The command hands the machine's clock, so nothing differs on a server.

    Why this test exists: until 1 January 2027 the window was judged by the machine's clock whatever was handed. A test
    of a made-up run on 5 January 2027 passed only while the real date was earlier, and the server's own safety check
    runs one test with the same fault (`PilotWorld.ledger`): it would have begun to fail on that day."""
    real = time.time
    monkeypatch.setattr(time, "time", lambda: real() + machine_days * 86_400)
    w, fw, state = armed(tmp_path)
    end_s = shadow.active(w.led).end_ts // 1000
    s = shadow_run.status(state, end_s - 1)
    assert s["shadow_run"]["phase"] == "observe" and s["can_send_orders"] is False and s["ended"] is None
    assert shadow_run.status(state, end_s)["shadow_run"] is None               # over at its end, to the second


# ------------------------------------------------------------------------------------------ the pilot's evaluator
def test_the_pilots_evaluator_is_shown_in_the_preview_bound_to_the_authorization_and_refused_when_they_disagree(tmp_path):
    w = World(tmp_path / "w")
    with pytest.raises(shadow.ShadowBlocked, match="paper-phase"):
        w.preview(phase="observe", evaluator=True)
    p = w.preview(phase="paper", evaluator=True)
    assert p["pilot_evaluator"] == dict(configured=True, can_send_orders=False, holds_a_key=False, what=shadow.EVALUATOR_NOTE)
    assert p["can_send_orders"] is False
    permit = w.arm(p)
    assert permit.evaluator is True and permit.CAN_SEND_ORDERS is False
    state = os.path.dirname(w.art)
    calls = []

    def start(evaluator):
        return shadow_run.start(state_dir=state, artifacts_dir=w.art, connect_api=lambda: calls.append("connect"), fees=None,
                                stop_file=os.path.join(state, "STOP"), signals=False, evaluator=evaluator, clock=w.clock)
    with pytest.raises(shadow.ShadowBlocked, match="configuration has none"):
        start(None)
    assert calls == []                                            # refused before anything is asked of any host
    # A run armed without it, and a configuration that asks for it: refused as well.
    w2 = World(tmp_path / "w2")
    w2.arm(w2.preview(phase="paper"))
    state = os.path.dirname(w2.art)
    with pytest.raises(shadow.ShadowBlocked, match="did not show one"):
        shadow_run.start(state_dir=state, artifacts_dir=w2.art, connect_api=lambda: calls.append("connect"), fees=None,
                         stop_file=os.path.join(state, "STOP"), signals=False, evaluator={"socket_path": "s", "publish_dir": "p"}, clock=w2.clock)
    assert calls == []
    # An authorization stored before the evaluator existed reads as one without it.
    raw = json.loads(w2.led.get_meta("shadow_run"))
    raw.pop("evaluator")
    assert shadow.ShadowPermit(**raw).evaluator is False


def test_the_configuration_switch_is_off_by_default_and_only_the_word_true_turns_it_on(tmp_path):
    assert cli._evaluator(cli._read_cfg(None)) is None
    path = tmp_path / "c.toml"
    path.write_text('[pilot]\nevaluator = "true"\n')
    with pytest.raises(ValueError, match="evaluator must be true or false"):
        cli._read_cfg(str(path))
    path.write_text('[pilot]\nevaluator = true\n')
    assert cli._evaluator(cli._read_cfg(str(path))) == {"socket_path": cli.PILOT_SOCKET, "publish_dir": cli.PILOT_PUBLISHED}
