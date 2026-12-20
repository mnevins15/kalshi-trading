"""The shadow authorization (which cannot send an order), what the owner's model approval covers, and recovery into
a disarmed state. Everything is offline; shadow's "exchange" here is the in-process paper mock and its messages are
made up."""
import fcntl
import json
import os
from datetime import datetime, timezone
from decimal import Decimal

import pytest

from conftest import Clock
from kalshi_trading import cli, engine, guards
from kalshi_trading import importer as im
from kalshi_trading import kalshi_client as kc
from kalshi_trading import ledger as L
from kalshi_trading.engine import Engine, PermitError, WritePermit
from kalshi_trading.exchange import MockExchange, OrderRequest
from kalshi_trading.fees import FeeBook, FeeSchedule
from kalshi_trading.live_loop import LoopBlocked
from kalshi_trading.modes import pilot, pilot_run, shadow, standin
from kalshi_trading.money import TickTable
from kalshi_trading.strategy import ModelNotAvailable, approval_scope, require_scope
from kalshi_trading.strategy_a import client, live

D = Decimal
DIGEST = "a" * 64
BTC = "KXBTC15M-27JAN051515-00"                 # a made-up market name after the protected window


def ms(*a):
    return int(datetime(*a, tzinfo=timezone.utc).timestamp() * 1000)


T0_MS = ms(2027, 1, 5, 15, 0)


def write(path, obj):
    with open(path, "w") as fh:
        json.dump(obj, fh)


class World:
    """An artifacts directory, a control ledger and a shadow ledger in which every shadow gate can be met or not."""

    def __init__(self, tmp, *, released=True, scope=im.LIMITED_SCOPE, parity="ok", now=T0_MS - 30_000):
        self.art = str(tmp / "artifacts")
        os.makedirs(self.art)
        self.clock = Clock(now)
        if scope is not None:
            write(os.path.join(self.art, "APPROVED_MODEL.json"), {"version": "strategy-a-v1", "outer_sha256": DIGEST, "path": self.art,
                                                                  "reviewed_by": "owner", "scope": list(scope)})
        if parity:
            write(os.path.join(self.art, "PARITY_VERIFIED.json"), {"outer_sha256": DIGEST, "btc_parity_verified": True,
                                                                   "wrapper_sha256": client.wrapper_sha256() if parity == "ok" else "an older wrapper"})
        self.control = L.Ledger(str(tmp / "control.db"), clock=self.clock)
        if released:
            guards.ack_release(self.control, guards.RELEASE_STATEMENT, "owner")
        self.led = L.Ledger(str(tmp / "shadow.db"), clock=self.clock)
        self.feeds = {name: (True, "checked in this test") for name in shadow.INPUTS}

    def preview(self, **kw):
        kw.setdefault("feed_status", self.feeds)
        return shadow.preview(self.control, self.led, self.art, env="prod", account="acct", end_ts=kw.pop("end_ts", T0_MS + 7_200_000), **kw)

    def arm(self, p, **kw):
        kw.setdefault("feed_status", self.feeds)
        kw.setdefault("approval", p["approval_phrase"])
        kw.setdefault("account", "acct")
        kw.setdefault("env", "prod")
        return shadow.arm(self.control, self.led, self.art, run_id=p["run_id"], **kw)


# ------------------------------------------------------------------------------------------ gates
def test_shadow_needs_release_scope_parity_and_every_input_all_at_once(tmp_path):
    w = World(tmp_path / "ok")
    assert shadow.readiness(w.control, w.art, w.feeds) == dict(
        ready=True, blockers=[], inputs=[dict(input=n, carries=shadow.INPUTS[n][0], ready=True, detail="checked in this test") for n in shadow.INPUTS],
        model_pin=shadow.approved_pin(w.art), approval_scope=list(im.LIMITED_SCOPE), can_send_orders=False)
    cases = [(World(tmp_path / "sealed", released=False), "release:"),                       # a date alone enables nothing: it is January 2027 here
             (World(tmp_path / "nopin", scope=None, parity=None), "model: Strategy A artifact not imported and approved"),
             (World(tmp_path / "scope", scope=("infrastructure-development", "offline-replay")), "does not cover paper trading"),
             (World(tmp_path / "noscope", scope=()), "it covers: nothing"),
             (World(tmp_path / "noparity", parity=None), "parity: replay equivalence with the reference is not verified"),
             (World(tmp_path / "oldwrap", parity="old"), "parity: the wrapper changed since parity was verified")]
    for world, why in cases:
        with pytest.raises(shadow.ShadowBlocked, match=why):
            world.preview()
        assert world.led.armed() == [] and world.control.exposures() == []
    for name in shadow.INPUTS:                                                               # any one input missing blocks; there is no fallback
        feeds = dict(w.feeds)
        del feeds[name]
        with pytest.raises(shadow.ShadowBlocked, match=f"input {name}:"):
            w.preview(feed_status=feeds)
    assert "fall back silently" in shadow.INPUTS["options"][1] and "8-28 December 2026 can never be read" in shadow.INPUTS["warmup"][1]
    assert set(shadow.INPUTS) == {"kalshi", "kalshi_rest", "kalshi_hourly", "coinbase", "kraken", "bitstamp", "coinbase_candles", "options", "warmup"}
    assert w.led.armed() == []


def test_the_shadow_window_must_be_short_in_the_future_and_outside_the_protected_days(tmp_path):
    w = World(tmp_path)
    for end in (T0_MS - 60_000, T0_MS + shadow.MAX_WINDOW_MS + 1):
        with pytest.raises(shadow.ShadowBlocked, match="within 31 days"):
            w.preview(end_ts=end)
    early = World(tmp_path / "early", released=False, now=ms(2026, 12, 29, 12))             # inside the padded protected days
    write_release = dict(statement=guards.RELEASE_STATEMENT, by="owner", ts=early.clock.t)
    early.control.set_meta("release_ack", json.dumps(write_release))                         # even with an acknowledgment forced into the file
    with pytest.raises(guards.IsolationError, match="protected"):
        early.preview(end_ts=ms(2027, 1, 5))


# ------------------------------------------------------------------------------------------ the authorization
def test_shadow_preview_and_arm_need_the_exact_fresh_phrase_once(tmp_path):
    w = World(tmp_path)
    p = w.preview()
    assert p["can_send_orders"] is False and p["kind"] == "shadow" and p["series"] == "KXBTC15M" and p["resume_after_restart"] is False
    assert p["approval_phrase"] == f"SHADOW {p['run_id']} {p['preview_hash'][:16]}" and p["expires_ts"] == w.clock.t + 300_000
    assert p["inputs"] == sorted(shadow.INPUTS) and p["model_pin"] == "strategy-a-v1 outer=" + DIGEST[:16] and "cannot" not in p["what_it_does"]
    assert "send, amend or cancel any order" in p["what_it_cannot_do"]
    for bad in ("", "SHADOW " + p["run_id"] + " " + "0" * 16, pilot.phrase(p["run_id"], p["preview_hash"]), p["approval_phrase"].lower()):
        with pytest.raises(shadow.ShadowBlocked, match="does not match this exact preview"):
            w.arm(p, approval=bad)
    with pytest.raises(shadow.ShadowBlocked, match="does not match this preview/account/environment"):
        w.arm(p, account="someone-else")
    with pytest.raises(shadow.ShadowBlocked, match="does not match this preview/account/environment"):
        w.arm(p, env="demo")
    feeds = dict(w.feeds, options=(False, "no cleared options source"))                      # every gate is checked again at arm
    with pytest.raises(shadow.ShadowBlocked, match="input options: no cleared options source"):
        w.arm(p, feed_status=feeds)
    with pytest.raises(pilot.PilotBlocked, match="unknown pilot run id"):                    # a shadow authorization is not a pilot authorization
        pilot.arm(MockExchange(), w.control, w.led, w.art, run_id=p["run_id"], approval=pilot.phrase(p["run_id"], p["preview_hash"]), account="acct")
    assert len(w.led.armed()) == 1 and shadow.active(w.led) is None and w.control.exposures() == []
    permit = w.arm(p)
    assert type(permit) is shadow.ShadowPermit and permit.CAN_SEND_ORDERS is False and not isinstance(permit, WritePermit)
    assert (permit.run_id, permit.env, permit.account, permit.series, permit.start_ts, permit.end_ts) == (p["run_id"], "prod", "acct", "KXBTC15M", w.clock.t, T0_MS + 7_200_000)
    assert shadow.active(w.led) == permit and w.led.armed() == []
    ex = [dict(r) for r in w.control.exposures()]                                            # the observed interval is exposed for future research
    assert len(ex) == 1 and (ex[0]["start_ts"], ex[0]["end_ts"], ex[0]["scope"]) == (w.clock.t, permit.end_ts, "KXBTC15M") and "exposed" in ex[0]["note"]
    with pytest.raises(shadow.ShadowBlocked, match="already used"):
        w.arm(p)
    with pytest.raises(shadow.ShadowBlocked, match="already authorized"):
        w.preview()
    assert len(w.control.exposures()) == 1


def test_a_shadow_preview_expires_and_disarm_revokes_it(tmp_path):
    w = World(tmp_path)
    p = w.preview()
    w.clock.t += shadow.ARM_WITHIN_MS
    with pytest.raises(shadow.ShadowBlocked, match="expired"):
        w.arm(p)
    p2 = w.preview()
    assert w.led.revoke_authorizations() == 2
    with pytest.raises(shadow.ShadowBlocked, match="revoked"):
        w.arm(p2)
    assert shadow.active(w.led) is None and w.control.exposures() == []


# ------------------------------------------------------------------------------------------ it cannot send an order
def test_nothing_that_sends_orders_accepts_a_shadow_permit(tmp_path):
    w = World(tmp_path)
    permit = w.arm(w.preview())
    assert "shadow" not in engine.MODE_ENVS and not hasattr(permit, "check") and not hasattr(permit, "tickers")
    fees = FeeBook([FeeSchedule("KXBTC15M", D("0.07"), "synthetic", "n/a")])
    ex = MockExchange(clock=w.clock)
    ex.add_market(BTC)
    for mode in list(engine.MODE_ENVS) + ["shadow"]:
        led = L.Ledger(str(tmp_path / f"{mode}.db"), writer=True, clock=w.clock)
        with pytest.raises(PermitError):
            Engine(ledger=led, api=ex, mode=mode, account="acct", fees=fees, scopes={"x": D("5")}, permit=permit,
                   stop_file=str(tmp_path / "STOP"), run_id="r", model_pin="m")
        led.close()

    class Lookalike(shadow.ShadowPermit):                                                    # a subclass that grows the missing parts is refused too
        mode, tickers, max_orders, used, authorization_run_id = "pilot", frozenset([BTC]), None, 0, "x"

        def check(self, *a, **k):
            return None
    fake = Lookalike("r", "mock", "acct", "KXBTC15M", 0, 10**15, "m")
    led = L.Ledger(str(tmp_path / "fake.db"), writer=True, clock=w.clock)
    with pytest.raises(PermitError, match="only under a WritePermit"):
        Engine(ledger=led, api=ex, mode="pilot", account="acct", fees=fees, scopes={}, permit=fake, stop_file=str(tmp_path / "STOP"), run_id="r", model_pin="m")
    led.close()
    c = kc.KalshiClient("prod", "acct", "key-id", lambda m: "sig", transport=lambda *a: pytest.fail("a request was attempted"), clock=lambda: 1.0)
    for bad in (permit, fake):
        with pytest.raises(PermitError, match="only a WritePermit"):
            c.bind_permit(bad)
    req = OrderRequest(BTC, "bid", D("0.55"), D(1), "kt-x")
    with pytest.raises(PermitError, match="no write permit bound"):                          # a client that was never given a WritePermit cannot write
        c.create_order(req)
    assert ex.create_calls == 0


def test_the_read_only_facade_passes_reads_and_refuses_everything_else():
    ex = MockExchange()
    ex.add_market("SYNTH-1")
    ro = shadow.ReadOnlyApi(ex)
    assert ro.env == "mock" and ro.get_market("SYNTH-1").ticker == "SYNTH-1" and ro.get_balance() == D("100") and ro.get_position("SYNTH-1") == 0
    assert ro.get_fills(ticker="SYNTH-1") == ([], None) and ro.resting_orders("SYNTH-1") == [] and ro.get_settlement("SYNTH-1") is None
    for name in ("create_order", "bind_permit", "open_write_gate", "cancel_order", "amend_order", "set_book", "settle", "external_fill", "_call", "inject"):
        with pytest.raises(PermitError, match="shadow is read-only"):
            getattr(ro, name)
    assert not any(n in shadow.READS for n in ("create_order", "bind_permit", "open_write_gate")) and ex.create_calls == 0


# ------------------------------------------------------------------------------------------ a shadow run (paper only)
class Double(standin.ScriptedStrategy):
    """TEST DOUBLE that claims to be the real strategy, so the gates behind that claim can be exercised offline."""
    IS_REAL = True


def shadow_run(tmp_path, w, permit, *, strategy=Double, parity_verified=True, control="yes", ticker=BTC):
    sc = standin.scenario(ticker=ticker, t0_s=T0_MS // 1000)
    market = {"ticker": ticker, "open_ts": T0_MS, "close_ts": T0_MS + 900_000}
    fees = FeeBook([FeeSchedule(ticker.split("-")[0], D("0.07"), "synthetic", "n/a")])
    paper = pilot_run.paper_session(str(tmp_path / "paper"), "shadow-test", market, clock=w.clock, fees=fees, ticks=TickTable.linear_cent(),
                                    model_pin="test double", required_margin=D("0.02"), stop_file=str(tmp_path / "STOP"))
    try:
        run = pilot_run.MarketRun(strategy=strategy(market), market=market, paper=paper, clock=w.clock, control_ledger=w.control if control == "yes" else None,
                                  parity_verified=parity_verified, shadow_permit=permit)
    except Exception:
        paper.ledger.close()
        raise
    return run, sc


def drive(run, sc, clock, until_s=None):
    events = sorted((sc["t0_ns"] + round(at * 1e9), n, conn, raw) for n, (at, conn, raw) in enumerate(sc["kalshi_ws"]))
    i = 0
    for t in range(-(-events[0][0] // 10**9), (until_s or events[-1][0] // 10**9) + 1):
        while i < len(events) and events[i][0] <= t * 10**9:
            run.on_raw("kalshi", events[i][3], events[i][0], conn=events[i][2])
            i += 1
        clock.t = t * 1000 + 40
        run.hub.options_polled(clock.t)
        run.tick(clock.t)


def test_a_shadow_run_records_paper_ledgers_only_and_holds_no_exchange(tmp_path):
    w = World(tmp_path)
    permit = w.arm(w.preview())
    run, sc = shadow_run(tmp_path, w, permit)
    assert run.actual is None and type(run.paper.engine.api) is MockExchange and run.paper.engine.mode == "replay"
    drive(run, sc, w.clock)
    w.clock.t = T0_MS + 900_000
    out = run.finish("yes")
    assert out["actual"] is None and out["actual_stopped"] is None and out["measurement"]["actual"] is None
    assert out["measurement"]["execution_drag_total"] is None and out["measurement"]["actual_label"] == "none"
    filled = {(k[1] - T0_MS) // 1000: o["status"] for k, o in out["paper"].items()}
    assert filled == {s: "filled" for s in (60, 61, 62, 200, 201, 202)} == {(k[1] - T0_MS) // 1000: o["status"] for k, o in out["frozen"].items()}
    assert {r["ledger_kind"] for r in run.paper.ledger.opportunities()} == {"decision", "frozen_sim", "sim_pilot"}
    assert run.paper.ledger.get_meta("binding") == "mock|paper"
    run.paper.ledger.close()


def test_a_btc_market_cannot_be_run_without_the_permit_the_release_the_real_strategy_and_parity(tmp_path):
    w = World(tmp_path)
    permit = w.arm(w.preview())
    with pytest.raises(guards.IsolationError, match="needs a shadow authorization or an armed pilot"):
        shadow_run(tmp_path / "a", w, None)
    with pytest.raises(LoopBlocked, match="synthetic adapter is refused"):
        shadow_run(tmp_path / "b", w, permit, strategy=standin.ScriptedStrategy)             # the stand-in can never touch a BTC market
    with pytest.raises(LoopBlocked, match="parity is not verified"):
        shadow_run(tmp_path / "c", w, permit, parity_verified=False)
    with pytest.raises(guards.NotReleased):
        shadow_run(tmp_path / "d", w, permit, control="none")
    with pytest.raises(shadow.ShadowBlocked, match="covers KXBTC15M markets only"):
        shadow_run(tmp_path / "e", w, permit, ticker="KXETH15M-27JAN051515-00")
    with pytest.raises(guards.IsolationError, match="protected window"):
        permit.require_live(w.clock.t, "KXBTC15M-26DEC201500-00")
    over = shadow.ShadowPermit("r", "prod", "acct", "KXBTC15M", w.clock.t, T0_MS + 100_000, "m")
    run, sc = shadow_run(tmp_path / "f", w, over)
    with pytest.raises(shadow.ShadowBlocked, match="window is over"):                        # the run stops where its authorization ends
        drive(run, sc, w.clock)
    assert w.clock.t == T0_MS + 100_000 + 40 and [(k[1] - T0_MS) // 1000 for k in sorted(pilot_run.measure.engine_opportunities(run.paper.ledger))] == [60, 61, 62]
    run.paper.ledger.close()


# ------------------------------------------------------------------------------------------ restarts
def test_resuming_after_a_restart_is_the_owners_choice_for_each_authorization(tmp_path):
    w = World(tmp_path / "no")
    permit = w.arm(w.preview())
    assert permit.resume_after_restart is False
    with pytest.raises(shadow.ShadowBlocked, match="did not allow resuming"):
        shadow.resume(w.control, w.led, w.art, w.feeds)
    assert shadow.active(w.led) is None and w.led.get_meta("shadow_ended").startswith("restart")
    with pytest.raises(shadow.ShadowBlocked, match="no shadow run"):
        shadow.resume(w.control, w.led, w.art, w.feeds)

    w = World(tmp_path / "yes")
    p = w.preview(resume_after_restart=True)
    assert p["resume_after_restart"] is True                                                 # shown to the owner in the preview they approve
    permit = w.arm(p)
    assert shadow.resume(w.control, w.led, w.art, w.feeds) == permit
    with pytest.raises(shadow.ShadowBlocked, match="input kraken:"):                         # every gate again; a missing input is not papered over
        shadow.resume(w.control, w.led, w.art, {k: v for k, v in w.feeds.items() if k != "kraken"})
    assert shadow.active(w.led) == permit                                                    # still authorized; it can resume when the input is back
    w.clock.t = permit.end_ts
    with pytest.raises(shadow.ShadowBlocked, match="no shadow run"):
        shadow.resume(w.control, w.led, w.art, w.feeds)
    assert shadow.end(w.led, "disarm") is True and shadow.end(w.led, "disarm") is False


def _cfg(tmp_path):
    state = tmp_path / "state"
    state.mkdir(exist_ok=True)
    path = tmp_path / "c.toml"
    path.write_text(f'state_dir = "{state}"\nartifacts_dir = "{tmp_path}/artifacts"\n')
    return str(path), cli._cfg(str(path))


def test_recovery_leaves_nothing_armed_and_disarm_ends_shadow_as_well(tmp_path, capsys):
    path, cfg = _cfg(tmp_path)
    state = cfg["state_dir"]
    clock = Clock(T0_MS)
    # a pilot ledger that was armed when the process died, with an unused authorization next to it
    led = L.Ledger(os.path.join(state, "pilot.db"), clock=clock)
    led.create_authorization(run_id="pilot-x", kind="pilot", preview_hash="h", account="a", env="prod", expires_ts=T0_MS + 10**9, preview={})
    led.set_meta("pilot_armed", json.dumps({"run_id": "pilot-y", "ticker": BTC}))
    led.close()
    for name, resume in (("shadow.db", False), ("shadow2.db", True)):
        s = L.Ledger(os.path.join(state, name))                                              # the real clock: `kt recover` reads with it
        s.set_meta("shadow_run", json.dumps(dict(run_id="shadow-" + name, env="prod", account="a", series="KXBTC15M", start_ts=0, end_ts=4 * 10**12,
                                                 model_pin="m", resume_after_restart=resume)))
        s.close()
    assert cli.main(["--config", path, "recover"]) == 0
    out = capsys.readouterr().out
    assert "RECOVERY: nothing is armed" in out and "nothing was sent or read from any exchange" in out
    assert "pilot.db: revoked 1 outstanding authorization(s); armed pilot stopped for good (restart)" in out
    assert "shadow.db: revoked 0 outstanding authorization(s); shadow run shadow-shadow.db ended (restart)" in out
    assert "shadow2.db: revoked 0 outstanding authorization(s)\n" in out                    # its owner allowed it to survive a restart
    led = L.Ledger(os.path.join(state, "pilot.db"))
    assert led.get_meta("pilot_stopped") == "restart" and led.armed() == []
    led.close()
    st = cli._status(cfg)
    assert st["ledgers"]["shadow.db"]["shadow_run"] is None and st["ledgers"]["shadow2.db"]["shadow_run"]["run_id"] == "shadow-shadow2.db"
    assert st["ledgers"]["pilot.db"]["pilot_stopped"] == "restart" and st["model_approval_scope"] == [] and st["release_acknowledged"] is False
    assert cli.main(["--config", path, "recover"]) == 0                                      # idempotent
    assert "armed pilot stopped" not in capsys.readouterr().out
    assert cli.main(["--config", path, "disarm"]) == 0                                       # the owner's disarm ends every shadow run and sets STOP
    assert "shadow2.db: revoked 0 outstanding authorization(s); shadow run shadow-shadow2.db ended (disarm)" in capsys.readouterr().out
    assert os.path.exists(os.path.join(state, "STOP")) and cli._status(cfg)["ledgers"]["shadow2.db"]["shadow_run"] is None


def test_the_service_recovers_first_beats_and_sends_nothing(tmp_path, capsys):
    path, cfg = _cfg(tmp_path)
    led = L.Ledger(os.path.join(cfg["state_dir"], "pilot.db"))
    led.set_meta("pilot_armed", json.dumps({"run_id": "pilot-y", "ticker": BTC}))
    led.close()

    class A:
        interval = 30
    slept = []
    assert cli.cmd_service(A(), cfg, sleep=slept.append, beats=2) == 0
    lines = capsys.readouterr().out.splitlines()
    assert lines[0].startswith("RECOVERY: nothing is armed") and lines[-1] == "service stopped cleanly; nothing was armed"
    beats = [json.loads(x) for x in lines if x.startswith("{")]
    assert [b["heartbeat"] for b in beats] == [0, 1] and len(slept) == 60
    assert all(b["trading"].startswith("none: this build's service reads no feed and sends no order") and b["armed"] == 0 and b["shadow_runs"] == [] for b in beats)
    led = L.Ledger(os.path.join(cfg["state_dir"], "pilot.db"))
    assert led.get_meta("pilot_stopped") == "restart"                                        # recovery ran before the first beat
    led.close()
    with open(os.path.join(cfg["state_dir"], "service.lock"), "a+") as held:                 # a second instance is refused
        fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
        assert cli.cmd_service(A(), cfg, sleep=slept.append, beats=1) == 2
    assert "REFUSED: another service instance holds the lock" in capsys.readouterr().out


def test_the_shadow_and_pilot_commands_refuse_before_anything_connects(tmp_path, capsys, monkeypatch):
    path, cfg = _cfg(tmp_path)
    monkeypatch.setattr(cli, "_connect", lambda *a, **k: pytest.fail("a connection was attempted"))
    base = ["--config", path]
    assert cli.main(base + ["shadow", "preview", "--until", "2027-01-15T00:00"]) == 2
    err = capsys.readouterr().err
    assert "shadow mode blocked" in err and "release:" in err and "input options:" in err
    assert cli.main(base + ["shadow", "arm", "--run-id", "shadow-x", "--approve", "SHADOW shadow-x 0000"]) == 2
    assert "shadow mode blocked" in capsys.readouterr().err
    assert cli.main(base + ["shadow", "status"]) == 0
    assert json.loads(capsys.readouterr().out) == {"can_send_orders": False, "shadow_run": None}
    assert cli.main(base + ["shadow", "check"]) == 1
    assert "SHADOW: BLOCKED, model unarmed   (shadow can never send an order)" in capsys.readouterr().out
    assert cli.main(base + ["pilot", "gates"]) == 1
    out = capsys.readouterr().out
    assert "PILOT: BLOCKED, disarmed" in out and "stage B:" in out and "release:" in out


def test_the_stand_in_rehearsal_runs_from_the_command_line(tmp_path, capsys):
    path, cfg = _cfg(tmp_path)
    assert cli.main(["--config", path, "pilot", "rehearse", "--stand-in"]) == 0
    out = capsys.readouterr().out
    assert "SCRIPTED STAND-IN -- not Strategy A, not a market" in out and "MODEL PIN: SCRIPTED STAND-IN (not Strategy A)" in out
    assert "sent to the MOCK exchange 6" in out and "STATUS: RECONCILED" in out and "MOCK exchange (rehearsal) -- not real execution" in out
    assert "frozen ledger: 6 orders through the frozen one-second code" in out and "REHEARSAL FAILED" not in out
    assert "'orders_given_to_both': 6, 'identical_fill_and_price': 6, 'first_difference': None" in out
    assert cli.main(["--config", path, "pilot", "rehearse"]) == 2                            # no approved artifact here: the real one refuses
    assert "not approved" in capsys.readouterr().err


def test_a_rehearsal_whose_frozen_ledger_is_unavailable_fails(tmp_path, capsys, monkeypatch):
    """A live run goes on when the frozen simulation cannot be had (the measurement must not take trading down), but
    a rehearsal that could not compare its three ledgers must not look like a success."""
    from kalshi_trading.modes import standin

    def broken(self, req, timeout=None):
        raise RuntimeError("the simulation is not available")
    monkeypatch.setattr(standin.StandInSimulator, "request", broken)
    path, cfg = _cfg(tmp_path)
    assert cli.main(["--config", path, "pilot", "rehearse", "--stand-in"]) == 1
    out = capsys.readouterr().out
    assert "frozen ledger: unavailable: RuntimeError: the simulation is not available" in out
    assert "REHEARSAL FAILED: the frozen ledger is unavailable" in out and "STATUS: RECONCILED" in out


# ------------------------------------------------------------------------------------------ what the owner's approval covers
def _imported(tmp_path):
    art = str(tmp_path / "artifacts")
    os.makedirs(art, exist_ok=True)
    write(os.path.join(art, f"IMPORT_RECORD-{DIGEST[:16]}.json"), {"outer_sha256": DIGEST, "status": "EXTRACTED_PENDING_REVIEW", "extracted_to": art})
    return art


def test_the_limited_approval_covers_development_replay_and_paper_trading_and_nothing_else(tmp_path):
    art = _imported(tmp_path)
    assert approval_scope(art) == ()
    words = "I approve pinning the verified Strategy A model digest for infrastructure development, offline replay and paper trading."
    pin = im.approve(art, DIGEST, "owner", statement=words, recorded_by="engineering session", at=1)
    assert pin["scope"] == ["infrastructure-development", "offline-replay", "paper-trading"] and pin["owner_statement"] == words
    assert pin["not_authorized"] == ["release of the protected test window", "real-money trading of Strategy A"]
    assert pin["recorded_by"] == "engineering session" and pin["reviewed_by"] == "owner"
    assert approval_scope(art) == im.LIMITED_SCOPE
    for use in im.LIMITED_SCOPE:
        assert require_scope(art, use)["outer_sha256"] == DIGEST
    with pytest.raises(ModelNotAvailable, match="does not cover 'real-money-trading'"):
        require_scope(art, im.REAL_MONEY)
    with pytest.raises(FileExistsError):                                                     # an approval is never silently replaced
        im.approve(art, DIGEST, "owner")
    control = L.Ledger(str(tmp_path / "control.db"), clock=Clock(T0_MS))
    assert "release:" in " ".join(pilot.gates(control, art))                                 # approving a model releases nothing
    blockers = pilot.gates(control, art)
    assert any(b.startswith("model: approved for infrastructure development, offline replay and paper trading only") for b in blockers)


def test_real_money_is_a_separate_record_with_its_own_exact_statement(tmp_path):
    art = _imported(tmp_path)
    statement = im.REAL_MONEY_STATEMENT.format(d16=DIGEST[:16])
    with pytest.raises(im.ImportRejected, match="no limited approval to extend"):
        im.approve_real_money(art, DIGEST, statement, "owner")
    im.approve(art, DIGEST, "owner", at=1)
    for bad in ("", "yes, trade it", statement + " and more", im.REAL_MONEY_STATEMENT.format(d16="b" * 16)):
        with pytest.raises(im.ImportRejected, match="does not match the required text exactly"):
            im.approve_real_money(art, DIGEST, bad, "owner")
    with pytest.raises(im.ImportRejected, match="different digest"):
        im.approve_real_money(art, "b" * 64, im.REAL_MONEY_STATEMENT.format(d16="b" * 16), "owner")
    with pytest.raises(im.ImportRejected, match="owner's name"):
        im.approve_real_money(art, DIGEST, statement, " ")
    assert approval_scope(art) == im.LIMITED_SCOPE and not os.path.exists(os.path.join(art, "REAL_MONEY_APPROVAL.json"))
    # Writing the words into the first record does not do it either: real money is only ever read from the separate record.
    with open(os.path.join(art, "APPROVED_MODEL.json")) as fh:
        pin = json.load(fh)
    write(os.path.join(art, "APPROVED_MODEL.json"), dict(pin, scope=pin["scope"] + [im.REAL_MONEY]))
    assert im.REAL_MONEY not in approval_scope(art)
    write(os.path.join(art, "REAL_MONEY_APPROVAL.json"), {"outer_sha256": "b" * 64, "scope": [im.REAL_MONEY]})     # another artifact's record
    assert im.REAL_MONEY not in approval_scope(art)
    os.remove(os.path.join(art, "REAL_MONEY_APPROVAL.json"))
    rec = im.approve_real_money(art, DIGEST, statement, "owner", at=2)
    assert rec["scope"] == [im.REAL_MONEY] and approval_scope(art)[-1] == im.REAL_MONEY and require_scope(art, im.REAL_MONEY)
    control = L.Ledger(str(tmp_path / "control.db"), clock=Clock(T0_MS))
    blockers = pilot.gates(control, art)
    assert not any(b.startswith("model: approved for") for b in blockers)
    # ...and it arms nothing: every other gate is still there
    for start in ("release:", "parity:", "input options:", "shadow:", "safety:", "account:", "stage B:"):
        assert any(b.startswith(start) for b in blockers), start


def test_the_command_line_records_the_limited_approval_and_says_what_it_is_not(tmp_path, capsys):
    art = _imported(tmp_path)
    cfg = tmp_path / "c.toml"
    cfg.write_text(f'state_dir = "{tmp_path}/state"\nartifacts_dir = "{art}"\n')
    base = ["--config", str(cfg)]
    assert cli.main(base + ["approve-model", "--digest", DIGEST, "--reviewed-by", "owner", "--statement", "approved for paper trading", "--recorded-by", "session"]) == 0
    out = capsys.readouterr().out
    assert "ONLY" in out and "does not release the\nprotected window" in out and "does not permit real-money trading" in out
    assert cli.main(base + ["approve-model", "--digest", DIGEST, "--reviewed-by", "owner", "--real-money", "--statement", "go"]) == 2
    assert "does not match the required text exactly" in capsys.readouterr().err
    assert cli.main(base + ["status"]) == 0
    assert json.loads(capsys.readouterr().out)["model_approval_scope"] == list(im.LIMITED_SCOPE)


def test_the_execution_safeguards_only_ever_block(tmp_path):
    from kalshi_trading.engine import Health
    from kalshi_trading.strategy import Decision
    d = Decision(1000, "SYN-1", {}, None, "yes", D(1), D("0.55"), D("0.60"), {"seen_from_open": True})
    assert live.safeguards(d, now_ms=1040, health=Health(True)) == (d, None)
    for kw, feats, why in ((dict(now_ms=1301), {}, "decided 301 ms after its second"),
                           (dict(now_ms=1040), {"seen_from_open": False}, "not observed from its open"),
                           (dict(now_ms=1040), {"kalshi_hole_in_market": True}, "silent for more than an hour"),
                           (dict(now_ms=1040, health=Health(False, "kraken: silent")), {}, "kraken: silent")):
        dd = Decision(1000, "SYN-1", {}, None, "yes", D(1), D("0.55"), D("0.60"), feats)
        out, blocked = live.safeguards(dd, **{"health": Health(True), **kw})
        assert out.side is None and out.count is None and out.limit is None and out.skip.startswith("safeguard: ") and why in blocked["why"]
        assert (out.fair_value, out.ts, out.ticker) == (dd.fair_value, dd.ts, dd.ticker)       # the rule's own numbers are untouched
        assert blocked == {"ts": 1000, "ticker": "SYN-1", "side": "yes", "limit": "0.55", "count": "1", "why": blocked["why"]}
    skip = Decision(1000, "SYN-1", {}, "no_edge")
    assert live.safeguards(skip, now_ms=99_999, health=Health(False, "x")) == (skip, None)      # nothing to block
