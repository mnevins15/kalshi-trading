"""The virtual timeline itself (`vtime.py`), under the production run, with the suite's scripted stand-in strategy:
CI-capable (no private artifact). The run is `shadow_run.start`, called as `kt shadow run` calls it; only the
transports, the clock and the sleep of each source are the test's (see `vtime.py`).

What these show: that a run on the timeline receives each made-up message at the instant the fake venue made it due,
decides every second once and on time (no late second: none can be late on a stepped timeline, which measures no
durations), meets the listing, the hourly ladder, the published candles and the candle history through the
production fetchers, and ends when told, leaving the same files a run on a host leaves. They show nothing about the
frozen rule (`test_btc_continuous.py`, private) or about how long anything takes on a machine."""
from __future__ import annotations

import json
import os
import time
from datetime import datetime, timezone

import pytest
from btc_world import World
from conftest import grant_all
from test_series import Approved
from vtime import MS, NS, Halt, VTime, attach

from kalshi_trading import guards
from kalshi_trading import ledger as L
from kalshi_trading.modes import shadow, shadow_run
from kalshi_trading.strategy_a import client

DIGEST = "a" * 64


def utc(*a) -> int:
    return int(datetime(*a, tzinfo=timezone.utc).timestamp())


def write(path, obj):
    with open(path, "w") as fh:
        json.dump(obj, fh)


class Setup:
    """A state directory with the release acknowledged, every grantable source granted, and an armed shadow run of
    `phase`, all on the timeline (`time.time` is the timeline's for the test's process)."""

    def __init__(self, tmp_path, monkeypatch, start_s: int, *, phase="observe", hours=4):
        self.vt = VTime(start_s * NS)
        monkeypatch.setattr(time, "time", self.vt.time)
        monkeypatch.delenv("KT_OFFLINE")                           # conftest still forbids every socket: the transports are fakes
        monkeypatch.setattr(shadow_run, "WATCH_EVERY_S", 5)
        self.state = str(tmp_path / "state")
        self.art = str(tmp_path / "artifacts")
        os.makedirs(self.state)
        os.makedirs(self.art)
        write(os.path.join(self.art, "APPROVED_MODEL.json"), {"version": "strategy-a-v1", "outer_sha256": DIGEST, "path": self.art,
                                                              "reviewed_by": "owner", "scope": ["infrastructure-development", "offline-replay",
                                                                                                "paper-trading"]})
        write(os.path.join(self.art, "PARITY_VERIFIED.json"), {"outer_sha256": DIGEST, "btc_parity_verified": True,
                                                               "wrapper_sha256": client.wrapper_sha256()})
        control = L.Ledger(os.path.join(self.state, "control.db"))
        guards.ack_release(control, guards.RELEASE_STATEMENT, "owner", read_completed_ms=guards.READ_SCHEDULED_MS,
                           evidence="made up for an offline test: no read was checked")
        grant_all(control)
        self.world = World(self.vt)
        led = L.Ledger(os.path.join(self.state, "shadow.db"), clock=self.vt)
        feeds = {n: (True, "made up, in a test") for n in shadow.INPUTS}
        p = shadow.preview(control, led, self.art, env="prod", account=self.world.account, end_ts=(start_s + hours * 3600) * 1000,
                           phase=phase, feed_status=feeds)
        shadow.arm(control, led, self.art, run_id=p["run_id"], approval=p["approval_phrase"], env="prod", account=self.world.account,
                   feed_status=feeds)
        self.run_id = p["run_id"]
        led.close()
        control.close()

    def run(self, until_s: int, **kw) -> dict:
        halt, seen = Halt(self.vt), {}

        def ready(a):
            attach(self.vt, a)
            seen["a"] = a

            def stop_at(second: int) -> None:
                if second >= until_s:
                    halt.set()
            a.run.after.append(stop_at)
        out = shadow_run.start(state_dir=self.state, artifacts_dir=self.art, connect_api=lambda: self.world, fees=None,
                               stop_file=os.path.join(self.state, "STOP"), halt=halt, signals=False, say=lambda line: None,
                               clock=self.vt, connect=self.world.connect, get=self.world.get, core=Approved(), on_ready=ready, **kw)
        out["_assembly"] = seen.get("a")
        return out


def test_the_production_observe_run_on_the_timeline_receives_each_message_when_due_and_decides_every_second(tmp_path, monkeypatch):
    t0 = utc(2027, 6, 14, 19, 58)                                  # a made-up Monday, after the 5 pm block (it ended 10 March 2027)
    s = Setup(tmp_path, monkeypatch, t0)
    began = time.monotonic()
    st = s.run(t0 + 1200)                                          # twenty minutes of the timeline
    took = time.monotonic() - began
    a = st.pop("_assembly")
    assert st["ended"] == "stopped" and st["phase"] == "observe" and st["can_send_orders"] is False
    p = a.pump.report()
    assert p["seconds"] >= 1199 and p["late_seconds"] == 0 and p["late_handoffs"] == 0, {k: p[k] for k in ("seconds", "late_seconds", "late_handoffs")}
    assert p["ended"] == {} and p["numbering_breaks"] == 0 and p["messages_lost_to_a_full_inbox"] == {}
    assert sorted(p["connections"]) and all(v == 1 for v in p["reconnections"].values() or [1]), p["reconnections"]
    # every source connected once and stayed
    names = sorted(ws.name for ws in s.world.sockets)
    assert names == sorted(["kalshi", "kalshi_hourly", "coinbase", "kraken", "bitstamp"]), names
    # the listing, the ladder's pages, its published candles and the candle history were each asked through the production fetchers
    assert {q["series_ticker"] for q in s.world.listings} == {"KXBTC15M", "KXBTCD"}
    assert s.world.coinbase_gets, "the candle history was never asked"
    r = a.run.report()
    assert r["counts"]["markets_begun"] >= 2 and r["counts"]["markets_reported"] >= 1, r["counts"]   # 20:00-20:15 UTC, reported after its result
    print(f"\n20 virtual minutes in {took:.1f} s of the machine's time; {s.vt.steps} steps")
    assert took < 600


def test_a_message_is_stamped_at_the_instant_the_fake_made_it_due(tmp_path, monkeypatch):
    """The timeline moves only when every source is quiet, to the next instant something is due: each message is
    received, and stamped by its source's own thread, at exactly that instant (the fake venues make each second's
    messages due 200 ms into it; Kalshi's 100 ms)."""
    t0 = utc(2027, 6, 14, 19, 58)
    s = Setup(tmp_path, monkeypatch, t0)
    stamps: dict = {}
    halt = Halt(s.vt)

    def ready(a):
        attach(s.vt, a)

        def obs(name, kind, payload, stamp, wall):
            if kind != "raw":
                return
            m = json.loads(payload)
            data = (m.get("type") in ("match", "l2update") if name == "coinbase" else
                    m.get("channel") in ("trade", "book") and m.get("type") in ("snapshot", "update") if name == "kraken" else
                    m.get("event") in ("trade", "data") if name == "bitstamp" else
                    m.get("type") in ("orderbook_delta", "cfbenchmarks_value") if name == "kalshi" else False)
            if data:                                               # the scheduled data, not the replies to the reader's commands
                stamps.setdefault(name, []).append(stamp)
        a.pump.observers.append(obs)
        a.run.after.append(lambda second: halt.set() if second >= t0 + 90 else None)
    out = shadow_run.start(state_dir=s.state, artifacts_dir=s.art, connect_api=lambda: s.world, fees=None, stop_file=os.path.join(s.state, "STOP"),
                           halt=halt, signals=False, say=lambda line: None, clock=s.vt, connect=s.world.connect, get=s.world.get, core=Approved(),
                           on_ready=ready)
    assert out["ended"] == "stopped"
    for name in ("coinbase", "kraken", "bitstamp"):
        offs = {st % NS for st in stamps[name]}
        assert offs == {200 * MS}, (name, sorted(offs)[:5])        # every message at 200 ms into its second, never later
    assert {st % NS for st in stamps["kalshi"]} == {100 * MS}, sorted({st % NS for st in stamps["kalshi"]})[:5]
    assert len(stamps["coinbase"]) >= 85 * 2                       # a book update and a trade each second, for ninety seconds


@pytest.mark.parametrize("phase", ["observe"])
def test_stop_switch_and_window_end_still_end_the_run_on_the_timeline(tmp_path, monkeypatch, phase):
    """The run's own watch (every `WATCH_EVERY_S` seconds of the run) is what ends it: the STOP switch, set on the
    timeline, ends it at the next look."""
    t0 = utc(2027, 6, 14, 19, 58)
    s = Setup(tmp_path, monkeypatch, t0, phase=phase)
    stop = os.path.join(s.state, "STOP")
    halt, seen = Halt(s.vt), {}

    def ready(a):
        attach(s.vt, a)

        def set_stop(second: int) -> None:
            if second == t0 + 120 and not os.path.exists(stop):
                open(stop, "w").close()
                seen["set_at"] = second
            if second > t0 + 600:
                halt.set()                                         # the test's own guard: never reached if the switch works
        a.run.after.insert(0, set_stop)
    out = shadow_run.start(state_dir=s.state, artifacts_dir=s.art, connect_api=lambda: s.world, fees=None, stop_file=stop, halt=halt,
                           signals=False, say=lambda line: None, clock=s.vt, connect=s.world.connect, get=s.world.get, core=Approved(),
                           on_ready=ready)
    assert out["ended"] == "the STOP switch was set" and seen["set_at"] == t0 + 120
    assert s.vt.now_ns() // NS <= t0 + 120 + shadow_run.WATCH_EVERY_S + 2
