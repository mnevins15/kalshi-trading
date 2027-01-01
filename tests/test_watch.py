"""The independent watcher (`watch.py`, `watch_facts.py`, `watch_out.py`): what it raises, what it asks for, and what it can
never do.

What these tests are: the real watcher, the real facts step over real ledgers, temporary folders, invented clocks, scripted
answers of systemd, and a folder that plays the recipient. Root's part of a STOP request is played by running the very command
of deploy/systemd/kt-watch-stop@.service on the temporary folder. What they are not: a run under systemd. Its sandboxes, the
.path units, the folders' owners and the real heartbeats are tests/systemd/watcher.sh's, on a disposable machine.
"""
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
import types
from decimal import Decimal

import pytest

from conftest import Clock, Rig
from kalshi_trading import cli, stage_b_record, watch, watch_facts, watch_out
from kalshi_trading import ledger as L

REPO = os.path.normpath(os.path.join(os.path.dirname(__file__), ".."))
S = 1000
WALL = 1_900_000_000_000                     # the invented wall clock's start (2030): far from every protected date
PARTS = {side: (f"kt-watch-facts@{side}.service", f"kt-watch-stop@{side}.path") for side in ("kt", "kt-exec")}      # the watcher's own
ALIVE = {name: "active" for name in ("kt.service", *PARTS["kt"], *PARTS["kt-exec"])}


def stop_command(side: str, lib: str) -> str:
    """What kt-watch-stop@<side>.service runs to set the switch, on the temporary folder instead of /var/lib."""
    with open(os.path.join(REPO, "deploy", "systemd", "kt-watch-stop@.service")) as fh:
        line = next(x for x in fh if x.startswith("ExecStart="))
    cmd = re.fullmatch(r"ExecStart=/bin/sh -c '(.*)'\n", line)[1]
    return cmd.replace("%i", side).replace("/var/lib", lib)


class World(watch.World):
    """The real one, on temporary folders, with an invented clock and a systemd that answers what the test says."""

    def __init__(self, tmp, sides=("kt", "kt-exec"), lib=None):
        self.LIB, self.FACTS, self.REQUESTS = str(lib or tmp / "lib"), str(tmp / "facts"), str(tmp / "requests")
        for side in sides:
            os.makedirs(os.path.join(self.LIB, side, "state"))
            os.makedirs(os.path.join(self.FACTS, side))
        os.makedirs(os.path.join(self.LIB, "kt-watch"))
        os.makedirs(self.REQUESTS)
        self.t, self.drift, self.boot = 100 * S, WALL, "boot-1"
        self.states, self.answered, self.systemd, self.clock, self.room = dict(ALIVE), {}, True, True, ""
        self.asks = 0

    def mono_ms(self):
        return self.t

    def wall_ms(self):
        return self.t + self.drift

    def boot_id(self):
        return self.boot

    def uid(self, side):
        return os.getuid()

    def units(self):
        if not self.systemd:
            return None
        blocks = [f"Id={n}\nActiveState={s}\nActiveEnterTimestampMonotonic=1000000\nWatchdogTimestampMonotonic={self.answered.get(n, self.t) * 1000}"
                  for n, s in self.states.items()]
        return watch.parse_units("\n\n".join(blocks) + "\n")

    def clock_ok(self):
        return self.clock

    def disk(self):
        return self.room

    def ask(self, side):
        super().ask(side)
        self.asks += 1

    def state(self, side="kt-exec"):
        return os.path.join(self.LIB, side, "state")

    def switch(self, side="kt-exec"):
        return os.path.join(self.state(side), "STOP")


class Bench:
    """One watcher with its surroundings. `go(seconds)` lets invented time pass, 5 seconds at a time, as the units would:
    the facts first, then root's part of a request, then the watcher's look and the courier."""

    def __init__(self, tmp, sides=("kt", "kt-exec"), recipient=True, lib=None):
        self.tmp, self.w = tmp, World(tmp, sides, lib)
        self.recipient = watch_out.FakeRecipient(str(tmp / "recipient"), self.w.wall_ms) if recipient else None
        self.said, self.facts_on, self.root_on, self.can_be_set = [], set(sides), True, set(sides)
        self.start()

    def start(self):
        store = watch_out.Store(os.path.join(self.w.LIB, "kt-watch"), str(self.tmp / "run" / "kept"))
        self.watcher = watch.Watcher(self.w, store, self.recipient, out=self.said.append, status_path=str(self.tmp / "status.json"))

    def publish(self):
        for side in sorted(self.facts_on):
            watch_facts.loop(side, lib=self.w.LIB, out=self.w.FACTS, world=self.w, sleep=lambda s: None, passes=1)

    def root(self):
        for side in self.w.sides():
            if side in self.can_be_set and self.w.asked(side) and subprocess.run(["/bin/sh", "-c", stop_command(side, self.w.LIB)],
                                                                                 capture_output=True).returncode == 0:
                os.unlink(os.path.join(self.w.REQUESTS, side))

    def go(self, seconds=5):
        for _ in range(max(1, seconds // 5)):
            self.w.t += 5 * S
            self.publish()
            if self.root_on:
                self.root()
            self.watcher.step()
            if self.watcher.courier is not None:
                for _ in range(4):
                    self.watcher.courier.turn()
        return self

    def told(self, state=None):
        return [(m["code"], m["subject"]) for m in map(json.loads, self.said) if state is None or m["state"] == state]

    def codes(self):
        return {c for c, _ in self.told()} - {"WATCHER_STARTED"}

    def both_set(self):
        return all(os.path.exists(self.w.switch(s)) for s in self.w.sides())


@pytest.fixture
def bench(tmp_path):
    return Bench(tmp_path)


def ledger(path, t) -> L.Ledger:
    return L.Ledger(path, writer=True, clock=lambda: t)


def put_run(b, *, end_in_s=3600, name="pilot.db", **meta):
    """A pilot's ledger with an armed run, as `modes/pilot.py` records one."""
    led = ledger(os.path.join(b.w.state(), name), b.w.wall_ms())
    led.set_meta("pilot_armed", json.dumps(dict(run_id="pl-SECRET", ticker="KXBTC15M-SECRET", armed_ts=b.w.wall_ms(),
                                                end_ts=b.w.wall_ms() + end_in_s * S, rehearsal=False)))
    for k, v in meta.items():
        led.set_meta(k, v)
    led.close()


ORDER = dict(intent_id="i1", client_order_id="c1", run_id="r", ticker="X", side="yes", count="1", economic_limit="0.05", reserved="0.08")


def say_run(b, **meta):
    led = ledger(os.path.join(b.w.state(), "pilot.db"), b.w.wall_ms())
    for k, v in meta.items():
        led.set_meta(k, v)
    led.close()


# ---- quiet ------------------------------------------------------------------------------------------------------------
def test_a_quiet_machine_says_only_that_the_watcher_started(bench):
    bench.go(300)
    assert bench.told() == [("WATCHER_STARTED", "")] and bench.w.asks == 0
    st, code = watch.status(str(bench.tmp / "status.json"), bench.w)
    assert code == 0 and st["watching"] and st["open"] == [] and st["stop_switches"] == {"the engine": "not set", "the sender": "not set"}


def test_todays_server_with_nothing_armed_is_alert_only(bench):
    """Both STOPs set, the engine's old Stage B record superseded and halted by the migration, no run: no condition at all."""
    for side in bench.w.sides():
        open(bench.w.switch(side), "w").close()
    old = os.path.join(bench.w.state("kt"), "prodcheck.db")
    led = ledger(old, WALL)
    led.halt("superseded by the sender's ledger")
    led.set_meta(stage_b_record.META, json.dumps(dict(role=stage_b_record.SUPERSEDED, id="x")))
    led.close()
    bench.go(300)
    assert bench.codes() == set() and bench.w.asks == 0


# ---- lost heartbeats ------------------------------------------------------------------------------------------------
SENDER = "kt-exec-sender@run1.service"


@pytest.mark.parametrize("how", ["no answer", "gone", "failed", "systemd silent"])
def test_a_lost_sender_while_a_run_is_armed_sets_both_switches(bench, how):
    put_run(bench)
    bench.w.states[SENDER] = "active"
    bench.go(60)
    assert bench.codes() == set() and not bench.both_set()
    if how == "no answer":
        bench.w.answered[SENDER] = bench.w.t
    elif how == "gone":
        del bench.w.states[SENDER]
    elif how == "failed":
        bench.w.states[SENDER] = "failed"
    else:
        bench.w.systemd = False
    bench.go(55)
    which = {"SENDER_NOT_SEEN" if how == "systemd silent" else "SENDER_SILENT"}
    assert which == bench.codes() & {"SENDER_SILENT", "SENDER_NOT_SEEN"} and bench.both_set()
    asked = bench.w.asks
    bench.go(600)
    assert bench.w.asks == asked == 2, "asked once for each switch, seen set, and not again"


def test_a_short_silence_of_the_service_manager_ends_no_healthy_run(bench):
    """It does not answer for 25 seconds, while D-Bus is restarted, say: nobody has seen the sender gone. Longer, and the run is
    ended, because nobody could tell if it were; and that is what the alert says, not that the sender is gone."""
    put_run(bench)
    bench.w.states[SENDER] = "active"
    bench.go(60)
    for _ in range(3):
        bench.w.systemd = False
        bench.go(25)
        bench.w.systemd = True
        bench.go(5)
    assert bench.codes() == set() and bench.w.asks == 0
    bench.w.systemd = False
    bench.go(45)
    assert bench.told("began") == [("SENDER_NOT_SEEN", ""), ("SYSTEMD_SILENT", "")] and bench.both_set()
    bench.w.systemd = True
    bench.go(70)
    assert bench.told("ended") == [("SENDER_NOT_SEEN", ""), ("SYSTEMD_SILENT", "")] and bench.w.asks == 2


def test_a_sender_seen_gone_before_the_service_manager_fell_silent_is_told_as_soon_as_it_answers(bench):
    put_run(bench)
    bench.w.states[SENDER] = "active"
    bench.go(60)
    del bench.w.states[SENDER]
    bench.go(10)
    bench.w.systemd = False
    bench.go(15)
    assert bench.codes() == set()
    bench.w.systemd = True
    bench.go(5)
    assert bench.told("began") == [("SENDER_SILENT", "")]


@pytest.mark.parametrize("late_s", [0, 20])
def test_a_sender_that_ends_as_it_should_raises_nothing(bench, late_s):
    """It stops its ledger first and its process after, and the facts on hand may be from before both: for one look, or for
    longer than the wait when the facts come late."""
    put_run(bench)
    bench.w.states[SENDER] = "active"
    bench.go(30)
    bench.w.t += 1 * S
    say_run(bench, pilot_stopped="expiry")
    del bench.w.states[SENDER]
    bench.watcher.step()                                          # the facts here still say "armed"
    bench.facts_on = set()
    bench.go(late_s) if late_s else None                          # ... and here
    bench.facts_on = {"kt", "kt-exec"}
    bench.go(300)
    assert bench.codes() == set() and bench.w.asks == 0


@pytest.mark.parametrize("state", ["activating", "deactivating"])
def test_a_sender_that_starts_or_ends_is_not_judged_by_its_answers(bench, state):
    put_run(bench)
    bench.w.states[SENDER], bench.w.answered[SENDER] = state, 0
    bench.go(80)
    assert "SENDER_SILENT" not in bench.codes() and bench.w.asks == 0


def test_a_lost_sender_without_a_run_is_no_cause(bench):
    bench.w.states[SENDER] = "failed"
    bench.go(300)
    assert bench.codes() == set()


@pytest.mark.parametrize("how", ["no answer", "gone"])
def test_a_lost_engine_is_told_and_asks_for_nothing(bench, how):
    bench.go(30)
    if how == "gone":
        bench.w.states["kt.service"] = "failed"
    else:
        bench.w.answered["kt.service"] = bench.w.t
    bench.go(120)
    assert bench.told("began") == [("ENGINE_SILENT", "")] and bench.w.asks == 0
    bench.w.states["kt.service"], bench.w.answered = "active", {}
    bench.go(70)
    assert bench.told("ended") == [("ENGINE_SILENT", "")]


@pytest.mark.parametrize("side", ["kt", "kt-exec"])
@pytest.mark.parametrize("part", [0, 1])
@pytest.mark.parametrize("state", ["failed", "inactive", "activating"])
def test_a_part_of_the_watcher_that_is_down_is_told_before_it_is_needed(bench, side, part, state):
    """Without it the facts of that side do not come, or its switch would not be set. That a STOP does not get through is otherwise
    noticed only when one is asked for."""
    bench.go(60)
    bench.w.states[PARTS[side][part]] = state
    bench.go(25)
    assert bench.codes() == set(), "it may just be starting again"
    bench.go(10)
    assert bench.told("began") == [("PART_NOT_RUNNING", side)] and bench.w.asks == 0
    bench.w.states[PARTS[side][part]] = "active"
    bench.go(70)
    assert bench.told("ended") == [("PART_NOT_RUNNING", side)]


def test_the_parts_of_a_side_that_is_not_there_are_not_missed(tmp_path):
    b = Bench(tmp_path, sides=("kt",))
    for name in PARTS["kt-exec"]:
        b.w.states[name] = "inactive"
    b.go(300)
    assert b.codes() == set()


def test_a_side_is_there_when_its_state_folder_is(tmp_path):
    """The same question its parts ask (ConditionPathExists). The watcher's user may not enter the sender's folder (a real user
    and the real modes: further below): to be refused the answer is not to be told that there is none."""
    w = World(tmp_path, sides=("kt",))
    assert w.sides() == ["kt"]
    os.mkdir(os.path.join(w.LIB, "kt-exec"))
    assert w.sides() == ["kt"], "its parts are left out of this too"
    os.symlink("state", os.path.join(w.LIB, "kt-exec", "state"))  # points at itself: an error for everyone that is not "no such file"
    assert w.sides() == ["kt", "kt-exec"]


def test_a_condition_that_comes_and_goes_is_one_alert(bench):
    for state, seconds in [("failed", 40), ("active", 30), ("failed", 10), ("active", 55), ("failed", 40)]:
        bench.w.states["kt.service"] = state
        bench.go(seconds)
    assert bench.told("began") == [("ENGINE_SILENT", "")] and bench.told("ended") == []
    bench.w.states["kt.service"] = "active"
    bench.go(70)
    assert bench.told("ended") == [("ENGINE_SILENT", "")]


# ---- an order whose outcome is not known ---------------------------------------------------------------------------
def real_order(b, fault=None, side="kt-exec", name="prodcheck.db"):
    """One order through the real engine and the mock exchange, in the real ledger the watcher's facts come from."""
    rig = Rig(b.w.state(side), name=name, mode="prodcheck", clock=Clock(b.w.wall_ms()))
    if fault:
        rig.ex.inject.append(fault)
    out = rig.buy()
    rig.ledger.close()
    return out


def test_an_unknown_order_sets_both_switches_and_says_nothing_of_it(bench):
    out = real_order(bench, "lost_ack")
    assert out.status == L.UNKNOWN
    path = os.path.join(bench.w.state(), "prodcheck.db")
    before = open(path, "rb").read()
    bench.go(5)
    assert ("ORDER_UNKNOWN", "kt-exec") in bench.told("began")
    assert bench.w.asks == 2, "both are asked for in the same look"
    bench.go(5)
    assert bench.both_set(), "set five seconds later: the units' pace here"
    bench.go(60)
    assert {("STOP_SET", "kt"), ("STOP_SET", "kt-exec"), ("RECORD_HALTED", "kt-exec")} <= set(bench.told()) and bench.w.asks == 2
    assert open(path, "rb").read() == before, "the ledger was only read"
    everything = "".join(bench.said) + json.dumps(bench.recipient.alerts()) + open(bench.tmp / "status.json").read() + "".join(
        open(os.path.join(bench.w.FACTS, s, "facts.json")).read() for s in bench.w.sides())
    for secret in (out.intent_id, "SYNTH", "0.40", "0.30", "acct", "lost", "ambiguous"):
        assert secret not in everything, secret


def test_an_order_under_way_is_not_reported_and_one_left_open_is(bench):
    led = ledger(os.path.join(bench.w.state(), "prodcheck.db"), bench.w.wall_ms())
    led.ensure_budget("total", Decimal("5"))
    led.reserve(ORDER, ["total"])
    led.close()
    facts = watch_facts.facts("kt-exec", bench.w.state(), bench.w)
    assert facts["orders"] and not facts["unknown"] and "i1" not in json.dumps(facts)
    bench.go(25)
    assert "ORDER_UNKNOWN" not in bench.codes() and bench.w.asks == 0
    bench.go(15)
    assert ("ORDER_UNKNOWN", "kt-exec") in bench.told("began")


@pytest.mark.parametrize("seen_in", ["the ledger", "its record only"])
@pytest.mark.parametrize("later_ms, unknown", [(3, False), (watch.CLOCK_STEP_MS, False), (watch.CLOCK_STEP_MS + 1, True), (3_600_000, True)])
def test_an_order_made_while_the_ledgers_are_read_is_under_way(bench, seen_in, later_ms, unknown):
    """A facts pass takes the time before it reads, so a healthy order that begins meanwhile is dated after it. One dated further
    ahead is by a clock that was changed: how old it is, nobody can say."""
    at = bench.w.wall_ms() + later_ms
    led = ledger(os.path.join(bench.w.state(), "prodcheck.db"), at)
    if seen_in == "the ledger":
        led.ensure_budget("total", Decimal("5"))
        led.reserve(ORDER, ["total"])
    else:
        stage_b_record.witness(bench.w.state(), run_id="r", intent_id="i1", client_order_id="c1", ts=at)
    led.close()
    assert watch_facts.facts("kt-exec", bench.w.state(), bench.w)["unknown"] is unknown


@pytest.mark.parametrize("ledger_left", [True, False])
def test_an_order_its_record_saw_and_the_ledger_lacks_is_unknown(bench, ledger_left):
    if ledger_left:
        ledger(os.path.join(bench.w.state(), "prodcheck.db"), WALL).close()
    stage_b_record.witness(bench.w.state(), run_id="r", intent_id="i1", client_order_id="c1", ts=bench.w.wall_ms())
    assert not watch_facts.facts("kt-exec", bench.w.state(), bench.w)["unknown"], "written a moment before its reservation: not yet"
    bench.go(40)
    assert ("ORDER_UNKNOWN", "kt-exec") in bench.told("began") and bench.both_set()


def test_a_filled_order_is_quiet(bench):
    assert real_order(bench).status == L.FILLED
    bench.go(120)
    assert bench.codes() == set()


# ---- cutoff, limit, end -----------------------------------------------------------------------------------------------
def test_the_cutoff_is_told_once_without_a_figure_and_needs_no_stop(bench):
    """The ledger has stopped itself, for good and single use: a STOP would add nothing, and would end an observation. Nor does it
    stay open for as long as that ledger is kept: the status would no longer show by its exit that something new has happened."""
    put_run(bench, pilot_stopped="cap")
    bench.go(60)
    assert bench.told() == [("WATCHER_STARTED", ""), ("CUTOFF_REACHED", "")] and bench.told("once") == bench.told() and bench.w.asks == 0
    assert open_now(bench) == set() and watch.status(str(bench.tmp / "status.json"), bench.w)[1] == 0
    bench.facts_on = {"kt"}                                       # not repeated when its facts were missing, or unreadable, for a while
    bench.go(25)
    bench.facts_on = {"kt", "kt-exec"}
    bench.go(5)
    os.rename(path := os.path.join(bench.w.state(), "pilot.db"), path + ".aside")
    open(path, "w").write("this is not a ledger" * 100)
    bench.go(25)
    os.replace(path + ".aside", path)
    bench.go(5)
    bench.start()                                                 # nor after a restart of the watcher, or of the machine
    bench.go(60)
    machine_restarts(bench)
    bench.go(60)
    assert bench.told().count(("CUTOFF_REACHED", "")) == 1
    os.unlink(path)                                               # a later run has a ledger of its own, and a cutoff of its own
    put_run(bench)
    bench.w.states[SENDER] = "active"
    bench.go(30)
    say_run(bench, pilot_stopped="cap")
    bench.go(30)
    assert bench.told().count(("CUTOFF_REACHED", "")) == 2 and bench.w.asks == 0


def test_more_charged_than_the_limit_sets_both_switches(bench):
    led = ledger(os.path.join(bench.w.state(), "pilot.db"), bench.w.wall_ms())
    led.ensure_budget("total", Decimal("0.08"))
    led.reserve(ORDER, ["total"])
    led.update_intent("i1", status=L.FILLED, charged="0.09")
    led.close()
    bench.go(10)
    assert ("OVER_LIMIT", "kt-exec") in bench.told("began") and bench.both_set()


def test_a_run_still_armed_after_its_end_sets_both_switches(bench):
    put_run(bench, end_in_s=60)
    bench.w.states[SENDER] = "active"
    bench.go(60 + 120)
    assert bench.codes() == set()
    bench.go(10)
    assert bench.told("began") == [("RUN_PAST_END", "")] and bench.both_set()


# ---- a partial outage of the feeds ------------------------------------------------------------------------------------
class Feeds:
    """An open observation and its feed owner's status, as modes/series.py writes it: in the first second, when no source
    has given anything yet, and then once a minute."""

    def __init__(self, b):
        self.b = b
        led = ledger(os.path.join(b.w.state("kt"), "shadow.db"), b.w.wall_ms())
        from kalshi_trading.modes.shadow import ShadowPermit
        import dataclasses
        fields = {f.name: None for f in dataclasses.fields(ShadowPermit)}
        led.set_meta("shadow_run", json.dumps(dict(fields, end_ts=b.w.wall_ms() + 86_400 * S)))
        led.close()
        os.makedirs(os.path.join(b.w.state("kt"), "shadow"))
        b.w.states["kt-shadow.service"] = "active"
        self.began, self.n = b.w.wall_ms(), 0
        self.silent: dict[str, int] = {}

    def go(self, seconds, **kw):
        for _ in range(seconds // 5):
            at = self.b.w.wall_ms()
            if self.n % 12 == 0:
                last = {s: self.began if self.n == 0 else self.silent.get(s, at - 200) for s in watch.SOURCES}
                with open(os.path.join(self.b.w.state("kt"), "shadow", "status.json"), "w") as fh:
                    json.dump(dict(at_s=at // 1000, last_data_ms=last, paper=dict(frozen_pnl="12.34", orders_decided_by_the_rule=7)), fh)
            self.n += 1
            self.b.go(5)


def test_a_partial_outage_names_the_silent_source_only_and_stops_nothing(bench):
    f = Feeds(bench)
    f.go(300)
    assert bench.codes() == set()
    f.silent["coinbase"] = bench.w.wall_ms()
    f.go(300)
    assert bench.told("began") == [("FEED_STALE", "coinbase")]
    f.silent["kraken"] = bench.w.wall_ms()
    f.go(300)
    assert bench.told("began") == [("FEED_STALE", "coinbase"), ("FEED_STALE", "kraken")]
    f.silent = {s: bench.w.wall_ms() for s in watch.SOURCES}
    f.go(300)
    assert bench.told("began")[2:] == [("ALL_FEEDS_STALE", "")]
    f.silent = {}
    f.go(300)
    assert ("ALL_FEEDS_STALE", "") in bench.told("ended") and bench.w.asks == 0
    assert watch.status(str(bench.tmp / "status.json"), bench.w)[1] == 0
    everything = "".join(bench.said) + open(bench.tmp / "status.json").read() + open(os.path.join(bench.w.FACTS, "kt", "facts.json")).read()
    assert "12.34" not in everything and "orders_decided" not in everything and "pnl" not in everything


def test_an_observation_that_has_just_begun_is_no_outage_and_a_source_that_never_gives_data_is_one(bench):
    f = Feeds(bench)
    f.silent["bitstamp"] = f.began
    f.go(120)
    assert bench.codes() == set()
    f.go(120)
    assert bench.told("began") == [("FEED_STALE", "bitstamp")]


@pytest.mark.parametrize("how", ["never written", "no ages in it", "old"])
def test_ages_that_cannot_be_told_are_a_condition_of_their_own(bench, how):
    f = Feeds(bench)
    path = os.path.join(bench.w.state("kt"), "shadow", "status.json")
    if how == "no ages in it":                                    # an earlier build's feed owner
        open(path, "w").write(json.dumps(dict(at_s=bench.w.wall_ms() // 1000)))
    elif how == "old":
        f.go(5)
    bench.go(600)
    assert bench.told("began") == [("FEED_AGES_UNKNOWN", "")] and bench.w.asks == 0


@pytest.mark.parametrize("how", ["garbage", "a permit of another build", "a directory"])
def test_an_observation_whose_ledger_cannot_be_read_is_not_quiet(bench, how):
    """Nobody can say that no observation is open. Its feed process is gone too."""
    f = Feeds(bench)
    f.go(120)
    path = os.path.join(bench.w.state("kt"), "shadow.db")
    if how == "a permit of another build":
        led = ledger(path, bench.w.wall_ms())
        led.set_meta("shadow_run", json.dumps(dict(json.loads(led.get_meta("shadow_run")), a_field_of_another_build=1)))
        led.close()
    else:
        os.rename(path, path + ".aside")
        os.mkdir(path) if how == "a directory" else open(path, "wb").write(b"garbage" * 1000)
    bench.w.states["kt-shadow.service"] = "failed"
    f.go(300)
    facts = bench.w.facts("kt")[0]
    assert facts["readable"] and facts["observing"] and (facts["feeds"], facts["feeds_at_ms"]) == ({}, None)
    assert open_now(bench) == {("FEED_AGES_UNKNOWN", ""), ("FEED_OWNER_SILENT", "")} and bench.w.asks == 0


def test_a_lost_feed_owner_is_told_and_asks_for_nothing(bench):
    f = Feeds(bench)
    f.go(60)
    bench.w.states["kt-shadow.service"] = "failed"
    bench.go(240)
    assert ("FEED_OWNER_SILENT", "") in bench.told("began") and bench.w.asks == 0


# ---- a full disk --------------------------------------------------------------------------------------------------------
@pytest.fixture
def small_disk(tmp_path, monkeypatch):
    """mount(options) -> a file system of its own with /var/lib's part of the layout on it: what is full is then the kernel's
    to say, not simulated. The watcher's two limits are scaled to it (2,000 and 200 MB become 2 and 0.2)."""
    where = tmp_path / "small"
    where.mkdir()
    monkeypatch.setattr(watch, "DISK_LOW_MB", 2)
    monkeypatch.setattr(watch, "DISK_FULL_MB", 0.2)
    monkeypatch.setattr(watch, "FEW_FILES", 0)
    mounted = []

    def mount(options):
        if os.getuid() != 0:
            pytest.skip("mounting a small file system needs root")
        if subprocess.run(["mount", "-t", "tmpfs", "-o", options, "tmpfs", str(where)], capture_output=True).returncode != 0:
            pytest.skip("this machine allows no mount")
        mounted.append(where)
        b = Bench(tmp_path, lib=where)
        b.w.disk = lambda: watch.World.disk(b.w)                  # the real question, asked of the small disk
        put_run(b)
        b.w.states[SENDER] = "active"
        return b
    yield mount
    for m in mounted:
        subprocess.run(["umount", str(m)], check=True)


def fill(path, leave_mb: float = 0.0) -> None:
    """Write until the file system refuses (or until so much is left)."""
    with open(path, "ab", buffering=0) as fh:
        for size in (65_536, 4_096, 1):
            try:
                while (v := os.statvfs(path)).f_bavail * v.f_frsize / 1e6 > leave_mb or not leave_mb:
                    fh.write(b"x" * size)
            except OSError:
                continue


def test_a_full_disk_silences_nothing_and_stops_what_could_be_sending(small_disk, tmp_path):
    b = small_disk("size=6m")
    disk = b.w.LIB
    b.go(120)
    assert b.codes() == set()
    fill(f"{disk}/filler", leave_mb=1.5)
    b.go(120)
    assert b.told("began") == [("DISK_LOW", "")] and b.w.asks == 0
    fill(f"{disk}/filler")
    with pytest.raises(OSError, match="No space left"):
        watch_out.write_whole(f"{disk}/x", "x" * 100, 0o600)
    b.go(80)
    assert {"DISK_FULL", "CANNOT_RECORD"} <= b.codes()
    assert b.both_set(), "an empty file needs no room"
    assert {"DISK_FULL", "CANNOT_RECORD"} <= {m["code"] for m in b.recipient.alerts()}, "told although nothing could be written to the disk"
    kept = json.load(open(tmp_path / "run" / "kept" / "watch.json"))
    assert {e["code"] for e in kept["episodes"]} >= {"DISK_FULL", "CANNOT_RECORD"}
    told = len(b.said)
    b.start()                                                     # restarted while the disk is still full: it knows what it had told
    b.go(30)
    assert len(b.said) == told and b.w.asks == 2
    os.unlink(f"{disk}/filler")
    b.go(200)
    assert {"DISK_FULL", "CANNOT_RECORD", "DISK_LOW"} <= {c for c, _ in b.told("ended")}
    assert json.load(open(f"{disk}/kt-watch/watch.json"))["number"] > kept["number"], "back on the disk"


def test_a_switch_that_cannot_be_created_is_told_and_asked_for_again_within_a_bound(small_disk, tmp_path):
    """No file at all can be made on this disk any more (its inodes are used up): the one case in which STOP fails too."""
    b = small_disk("size=6m,nr_inodes=60")
    b.go(30)
    n = 0
    with pytest.raises(OSError):
        while True:
            open(f"{b.w.LIB}/f{n}", "w").close()
            n += 1
    b.go(60)
    assert "CANNOT_RECORD" in b.codes() and not b.both_set()
    b.go(40)
    assert {("STOP_NOT_CONFIRMED", "kt"), ("STOP_NOT_CONFIRMED", "kt-exec")} <= set(b.told("began"))
    assert ("STOP_NOT_CONFIRMED", "kt-exec") in {(m["code"], m["subject"]) for m in b.recipient.alerts()}
    asked = b.w.asks
    b.go(900)
    assert asked == 2 and b.w.asks == 2 + 2 * 3, "a request stands for a minute; the next comes five minutes after it"
    for i in range(n):
        os.unlink(f"{b.w.LIB}/f{i}")
    b.go(400)
    assert b.both_set() and {("STOP_NOT_CONFIRMED", "kt"), ("STOP_NOT_CONFIRMED", "kt-exec")} <= set(b.told("ended"))


def test_a_disk_that_refuses_writes_simulated(bench, monkeypatch):
    """The same, where no file system may be mounted: every write under /var/lib/kt-watch is refused as a full disk refuses it."""
    put_run(bench)
    bench.w.states[SENDER] = "active"
    bench.go(60)
    real = watch_out.os.open

    def refuse(path, *a, **k):
        if str(path).startswith(os.path.join(bench.w.LIB, "kt-watch")):
            raise OSError(28, "No space left on device")
        return real(path, *a, **k)
    monkeypatch.setattr(watch_out.os, "open", refuse)
    bench.go(100)
    assert {"DISK_FULL", "CANNOT_RECORD"} <= {m["code"] for m in bench.recipient.alerts()} and bench.both_set()


@pytest.mark.parametrize("free_mb, files, files_free, want", [
    (2_000, 10**7, 10**6, ""), (1_999, 10**7, 10**6, "DISK_LOW"), (199, 10**7, 10**6, "DISK_FULL"), (50_000, 10**7, 999, "DISK_FULL"),
    (50_000, 0, 0, ""), (None, 0, 0, "DISK_FULL")])
def test_how_full_the_disk_is(bench, monkeypatch, free_mb, files, files_free, want):
    """The worst of the folders counts, and one that cannot be asked about counts as full (no count of files: some file
    systems have none)."""
    def statvfs(path):
        bad = path.endswith("/kt-exec")
        if bad and free_mb is None:
            raise OSError("no answer")
        mb, n, free = (free_mb, files, files_free) if bad else (90_000, 10**7, 10**6)
        return types.SimpleNamespace(f_bavail=mb * 1000, f_frsize=1000, f_files=n, f_favail=free)
    monkeypatch.setattr(watch.os, "statvfs", statvfs)
    assert watch.World.disk(bench.w) == want


def test_a_full_disk_with_nothing_that_could_be_sending_is_told_only(bench):
    bench.go(30)
    bench.w.room = "DISK_FULL"
    bench.go(120)
    assert bench.told("began") == [("DISK_FULL", "")] and bench.w.asks == 0


# ---- restarts -------------------------------------------------------------------------------------------------------------
def test_a_restarted_watcher_repeats_nothing_and_forgets_nothing(bench):
    real_order(bench, "lost_ack")
    bench.root_on = False
    bench.go(5)
    assert bench.told("began")[0] == ("ORDER_UNKNOWN", "kt-exec") and not bench.both_set()
    said = len(bench.said)
    bench.start()                                                 # it ended before the switches were seen set
    bench.root_on = True
    bench.go(15)
    assert bench.both_set() and [m["code"] for m in map(json.loads, bench.said[said:])] == ["STOP_SET", "STOP_SET"]
    asks = bench.w.asks
    bench.start()
    bench.go(600)
    assert bench.w.asks == asks and bench.told("began").count(("ORDER_UNKNOWN", "kt-exec")) == 1


def test_a_watcher_that_restarts_over_and_over_says_so_once_in_ten_minutes(bench):
    for _ in range(10):
        bench.start()
        bench.go(30)
    assert bench.told().count(("WATCHER_STARTED", "")) == 1
    bench.go(600)
    bench.start()
    assert bench.told().count(("WATCHER_STARTED", "")) == 2


def test_after_a_restart_of_the_machine_old_facts_are_not_believed(bench):
    put_run(bench)
    bench.w.states[SENDER] = "active"
    bench.go(60)
    assert bench.codes() == set()
    bench.facts_on = set()                                        # /run is empty after a real one; here the old files stay, which is worse
    del bench.w.states[SENDER]
    bench.w.boot, bench.w.t, bench.w.drift = "boot-2", 90 * S, bench.w.drift + bench.w.t + 60 * S
    bench.start()
    assert bench.told()[-2:] == [("MACHINE_RESTARTED", ""), ("WATCHER_STARTED", "")]
    bench.go(5)
    assert bench.watcher.last == {"kt": None, "kt-exec": None}, "facts of an earlier boot count as none"
    bench.facts_on = {"kt", "kt-exec"}
    bench.go(30)
    assert ("SENDER_SILENT", "") in bench.told("began") and bench.both_set(), "the sender's record still says armed, and nothing runs it"


def test_a_restarted_process_that_is_watched_is_a_short_silence(bench):
    bench.go(30)
    bench.w.states["kt.service"] = "activating"
    bench.go(15)
    bench.w.states["kt.service"] = "active"
    bench.go(120)
    assert bench.codes() == set()


# ---- facts that cannot be relied on -------------------------------------------------------------------------------------
def test_a_stale_file_is_never_read_as_all_is_well(bench):
    put_run(bench)
    bench.w.states[SENDER] = "active"
    bench.go(60)
    bench.facts_on = {"kt"}                                       # the sender's side stops saying how it stands, while it is sending
    bench.go(70)
    assert {("FACTS_STALE", "kt-exec"), ("ORDERS_NOT_SEEN", "kt-exec")} <= set(bench.told("began")) and bench.both_set()
    assert ("FACTS_STALE", "kt") not in bench.told()


@pytest.mark.parametrize("could, why", [
    (False, {}), (False, dict(halted=True, cutoff=True, observing=True, orders=True)),
    (True, dict(approval=True)), (True, dict(run=True)), (True, dict(unknown=True)),
    (True, "a side never heard of"), (True, "systemd does not answer"),
    (True, "kt-exec-sender@pl-1.service"), (True, "kt-exec-run-120000-77.service"), (False, "kt-shadow.service")])
def test_what_could_be_sending(bench, could, why):
    """An approval counts, though nothing runs yet: the owner can use it at any moment. What cannot be told counts too."""
    bench.publish()
    last = {s: bench.w.facts(s)[0] for s in watch.SIDES}
    if isinstance(why, dict):
        last["kt-exec"] = dict(last["kt-exec"], **why)
    elif why == "a side never heard of":
        last["kt-exec"] = None
    elif why == "systemd does not answer":
        bench.w.systemd = False
    else:
        bench.w.states[why] = "active"
    look = watch.Look(bench.w.wall_ms(), bench.w.mono_ms(), {}, bench.w.units(), "", True)
    assert watch.could_send(look, last) is could
    if isinstance(why, str) and why.endswith(".service"):
        bench.w.states[why] = "failed"
        assert not watch.could_send(watch.Look(0, 0, {}, bench.w.units(), "", True), last)


def test_facts_missing_from_the_start_count_as_could_be_sending(bench):
    bench.facts_on = {"kt"}
    bench.go(60)
    assert ("ORDERS_NOT_SEEN", "kt-exec") in bench.told("began") and bench.both_set()


def test_stale_facts_of_a_side_without_orders_stop_nothing(bench):
    bench.go(30)
    bench.facts_on = {"kt-exec"}
    bench.go(120)
    assert bench.told("began") == [("FACTS_STALE", "kt")] and bench.w.asks == 0


def open_now(b):
    return {(o["code"], o["subject"]) for o in watch.status(str(b.tmp / "status.json"), b.w)[0]["open"]}


def lose(b, how, side="kt-exec"):
    """One side's facts stop saying how it stands, in one of three ways. Returns what puts that right again."""
    path, facts = os.path.join(b.w.state(side), "prodcheck.db"), os.path.join(b.w.FACTS, side, "facts.json")
    if how == "its ledger cannot be read":
        os.rename(path, path + ".aside")
        open(path, "wb").write(b"garbage" * 1000)
        return lambda: os.replace(path + ".aside", path)
    b.facts_on.discard(side)
    if how == "its file is broken":
        watch_out.write_whole(facts, "[" * 16_384, 0o640)         # nested so deep that the reader of JSON itself gives up
    return lambda: b.facts_on.add(side)


@pytest.mark.parametrize("how", ["its facts stop", "its ledger cannot be read", "its file is broken"])
def test_an_alert_stays_open_while_nobody_can_see_whether_it_is_over(bench, how):
    """An order's outcome is as unknown as before when only its facts are gone: nothing "has ended", and nothing begins again
    when they are back. What it was told for is over only when facts say so."""
    real_order(bench, "lost_ack")
    put_run(bench, end_in_s=-600)
    bench.go(60)
    was = {("ORDER_UNKNOWN", "kt-exec"), ("RECORD_HALTED", "kt-exec"), ("SENDER_SILENT", ""), ("RUN_PAST_END", "")}
    assert was <= set(bench.told("began")) and bench.both_set()
    put_right = lose(bench, how)
    bench.go(600)
    assert bench.told("ended") == [] and was <= open_now(bench)
    assert ("ORDERS_NOT_SEEN", "kt-exec") in open_now(bench), "a cause of its own, which has asked for both switches itself"
    for side in bench.w.sides():
        os.unlink(bench.w.switch(side))                           # the owner, knowingly
    bench.go(30)
    asks = bench.w.asks
    put_right()
    bench.go(300)
    assert bench.w.asks == asks and not bench.both_set(), "the facts are back, and the same causes ask for nothing again"
    assert all(bench.told("began").count(k) == 1 for k in was) and was <= open_now(bench)
    say_run(bench, pilot_stopped="fault")
    bench.go(70)
    assert {("SENDER_SILENT", ""), ("RUN_PAST_END", "")} <= set(bench.told("ended")) and ("ORDER_UNKNOWN", "kt-exec") in open_now(bench)


def test_one_sides_broken_file_ends_no_look_at_the_other(bench):
    real_order(bench, "lost_ack")
    lose(bench, "its file is broken", side="kt")
    assert bench.w.facts("kt") == (None, "FACTS_BAD")
    bench.go(40)
    assert {("ORDER_UNKNOWN", "kt-exec"), ("FACTS_BAD", "kt")} <= set(bench.told("began")) and bench.both_set()


def test_whatever_goes_wrong_while_one_sides_file_is_read_is_that_sides_alone(bench, monkeypatch):
    real = watch.read_facts

    def read(path, *, side, **k):
        if side == "kt":
            raise RuntimeError("something nobody thought of")
        return real(path, side=side, **k)
    monkeypatch.setattr(watch, "read_facts", read)
    bench.publish()
    assert bench.w.facts("kt") == (None, "FACTS_BAD") and bench.w.facts("kt-exec")[1] == ""


def test_facts_that_come_late_over_and_over_hide_no_lost_sender(bench):
    """Each pass of the facts step takes 20 s on a machine in trouble, and its facts are dated when it began: good for two looks,
    too old for the next three. No look in between says that the sender is there, so its wait is not begun again."""
    put_run(bench)
    bench.w.states[SENDER] = "active"
    bench.go(30)
    del bench.w.states[SENDER]
    bench.facts_on = set()
    for _ in range(4):
        began = bench.w.t
        bench.go(20)
        now, bench.w.t, bench.facts_on = bench.w.t, began, {"kt", "kt-exec"}
        bench.publish()
        bench.w.t, bench.facts_on = now, set()
        bench.go(5)
    assert ("SENDER_SILENT", "") in bench.told("began") and bench.both_set()


@pytest.mark.parametrize("unit", [SENDER, "kt-exec-run-20270101T000000-77.service"])
def test_old_facts_vouch_for_nothing_once_a_process_that_may_send_has_lived(bench, unit):
    """The sender's facts have been missing for an hour; the last ones said: nothing approved, nothing armed. A process that may
    send lives for 20 seconds and is gone. Whether it lost an order, nobody can see."""
    ledger(os.path.join(bench.w.state(), "prodcheck.db"), WALL).close()
    bench.go(60)
    bench.facts_on = {"kt"}
    bench.go(3600)
    assert bench.told("began") == [("FACTS_STALE", "kt-exec")] and bench.w.asks == 0
    bench.w.states[unit] = "active"
    bench.go(20)
    del bench.w.states[unit]
    bench.go(60)
    assert ("ORDERS_NOT_SEEN", "kt-exec") in bench.told("began") and bench.both_set()
    bench.go(600)
    assert ("ORDERS_NOT_SEEN", "kt-exec") in open_now(bench), "and it does not end while they are still not seen"
    bench.facts_on = {"kt", "kt-exec"}
    bench.go(70)
    assert open_now(bench) == set()
    bench.facts_on = {"kt"}                                       # missing once more, and nothing has lived since the last good ones
    asks = bench.w.asks
    bench.go(300)
    assert open_now(bench) == {("FACTS_STALE", "kt-exec")} and bench.w.asks == asks


@pytest.mark.parametrize("side", ["kt-exec", "kt"])
def test_a_ledger_that_appears_and_cannot_be_read_is_not_judged_by_older_facts(bench, side):
    """Until then no ledger of that side could hold an order, by its last good facts. Something could be sending: a sender runs,
    or nobody can say whether one does."""
    bench.go(30)
    bench.w.states[SENDER], bench.w.systemd = "active" if side == "kt-exec" else "inactive", side == "kt-exec"
    bench.go(5)
    open(os.path.join(bench.w.state(side), "pilot.db"), "w").write("this is not a ledger" * 100)
    bench.go(60)
    assert ("ORDERS_NOT_SEEN", side) in bench.told("began") and bench.both_set()


def test_a_service_manager_that_does_not_answer_ends_no_alert(bench):
    """The same for what is read from systemd: an engine that was gone is not back because nobody can be asked."""
    Feeds(bench).go(60)
    bench.w.states["kt.service"] = bench.w.states["kt-shadow.service"] = "failed"
    bench.go(240)
    was = {("ENGINE_SILENT", ""), ("FEED_OWNER_SILENT", "")}
    assert was <= open_now(bench)
    bench.w.systemd = False
    bench.go(300)
    assert was <= open_now(bench) and bench.told("ended") == []
    bench.w.systemd = True
    bench.go(300)
    assert was <= open_now(bench) and all(bench.told("began").count(k) == 1 for k in was)
    bench.w.states["kt.service"] = "active"
    bench.go(70)
    assert ("ENGINE_SILENT", "") in bench.told("ended")


@pytest.mark.parametrize("how", ["the feed owner's status is old", "the engine's facts stop"])
def test_a_silent_source_has_not_come_back_because_its_age_cannot_be_told(bench, how):
    f = Feeds(bench)
    f.go(60)
    f.silent["coinbase"] = bench.w.wall_ms()
    f.go(300)
    assert bench.told("began") == [("FEED_STALE", "coinbase")]
    if how == "the engine's facts stop":
        bench.facts_on = {"kt-exec"}
    bench.go(600)                                                 # (the bench's own time: the status is not written again)
    assert ("FEED_STALE", "coinbase") in open_now(bench) and ("FEED_STALE", "coinbase") not in bench.told("ended")
    f.silent, bench.facts_on = {}, {"kt", "kt-exec"}
    f.n = 12                                                      # written again at once
    f.go(70)
    assert ("FEED_STALE", "coinbase") in bench.told("ended")


def test_without_the_senders_folder_alerts_end_as_they_should(tmp_path):
    """A side that is not there is not one that could not be looked at."""
    b = Bench(tmp_path, sides=("kt",))
    led = ledger(os.path.join(b.w.state("kt"), "pilot.db"), b.w.wall_ms())
    led.set_meta("pilot_armed", json.dumps(dict(run_id="r", ticker="X", armed_ts=1, end_ts=b.w.wall_ms() - 600 * S, rehearsal=False)))
    f = Feeds(b)
    f.silent["kraken"] = f.began
    f.go(300)
    assert {("RUN_PAST_END", ""), ("SENDER_SILENT", ""), ("FEED_STALE", "kraken")} <= open_now(b)
    led.set_meta("pilot_stopped", "fault")
    led.close()
    f.silent = {}
    f.go(180)
    assert open_now(b) == set()


def good(w, side="kt-exec", **change):
    f = watch_facts.facts(side, w.state(side), w)
    f.update(change)
    return f


BAD = {"not JSON": "{", "a list": "[]", "one field too many": dict(pnl="1.00"), "a number for yes": dict(unknown=0), "a text for a time": dict(run_until_ms="5"),
       "another side's": dict(side="kt"), "an unknown source": dict(feeds={"deribit": 5}), "a value for an age": dict(feeds={"coinbase": "91000.5"}),
       "another form": dict(form="kt-watch-facts-0"), "from the future": dict(mono_ms=10**12)}


@pytest.mark.parametrize("what", [*BAD, "a field too few", "too large", "a link", "a pipe", "another user's"])
def test_facts_that_are_not_exactly_facts_are_refused(bench, what):
    path, w = os.path.join(bench.w.FACTS, "kt-exec", "facts.json"), bench.w
    f = good(w)
    if what in BAD:
        open(path, "w").write(BAD[what] if isinstance(BAD[what], str) else json.dumps({**f, **BAD[what]}))
    elif what == "a field too few":
        del f["unknown"]
        open(path, "w").write(json.dumps(f))
    elif what == "too large":
        open(path, "w").write(json.dumps(f) + " " * 20_000)
    elif what == "a link":
        open(path + ".real", "w").write(json.dumps(f))
        os.symlink(path + ".real", path)
    elif what == "a pipe":
        os.mkfifo(path)                                           # opened, it would hold a careless reader for ever
    else:
        open(path, "w").write(json.dumps(f))
        w.uid = lambda side: os.getuid() + 1
    assert w.facts("kt-exec") == (None, "FACTS_BAD")


def test_good_facts_are_read(bench):
    watch_out.write_whole(os.path.join(bench.w.FACTS, "kt-exec", "facts.json"), json.dumps(good(bench.w)), 0o640)
    assert bench.w.facts("kt-exec") == (good(bench.w), "")
    bench.w.boot = "boot-2"                                       # the same file after a restart of the machine, whatever its time
    assert bench.w.facts("kt-exec") == (None, "FACTS_STALE")
    bench.w.boot = "boot-1"
    bench.w.t += watch.FACTS_MAX_AGE_MS + 1
    assert bench.w.facts("kt-exec") == (None, "FACTS_STALE")


@pytest.mark.parametrize("what", ["garbage", "a directory", "a run without an end"])
def test_a_ledger_that_cannot_be_read_is_never_quiet(bench, what):
    path = os.path.join(bench.w.state(), "pilot.db")
    if what == "garbage":
        open(path, "w").write("this is not a ledger" * 100)
    elif what == "a directory":
        os.mkdir(path)
    else:
        ledger(path, WALL).close()
        say_run(bench, pilot_armed="{}")
    f = watch_facts.facts("kt-exec", bench.w.state(), bench.w)
    assert f["orders"] and not f["readable"]
    bench.w.states[SENDER] = "active"
    bench.go(70)
    assert {("FACTS_BAD", "kt-exec"), ("ORDERS_NOT_SEEN", "kt-exec")} <= set(bench.told("began")) and bench.both_set()


def test_simulated_ledgers_are_never_opened(bench):
    """Replay and demo write at the top of the state folder too, paper and rehearsals below it: none of them is an order."""
    for name in ("replay-1.db", "demo.db", "demo-sim-1.db", "paper/p.db", "rehearsal/r/pilot.db"):
        path = os.path.join(bench.w.state("kt"), name)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        open(path, "w").write("opening this would fail")
    f = watch_facts.facts("kt", bench.w.state("kt"), bench.w)
    assert f["readable"] and not f["orders"]


@pytest.mark.parametrize("what", ["a pipe", "a link", "too large", "nested too deep", "not ours to read", "a list"])
def test_nothing_in_place_of_the_status_holds_its_reader(bench, what):
    """`kt-server-check` reads it, and every update ends with that check. The folder is the watcher's own user's."""
    path = str(bench.tmp / "status.json")
    bench.go(5)
    assert watch.status(path, bench.w)[1] == 0
    good_one = open(path).read()
    os.unlink(path)
    if what == "a pipe":                                          # (with a good status in it: also what would not hold its reader is not read)
        os.mkfifo(path)
        os.write(os.open(path, os.O_RDWR | os.O_NONBLOCK), good_one.encode())
    elif what == "a link":
        (bench.tmp / "elsewhere").write_text(good_one)
        os.symlink(str(bench.tmp / "elsewhere"), path)
    elif what == "not ours to read":
        os.mkdir(path)
    else:
        open(path, "w").write({"too large": good_one + " " * 65_536, "nested too deep": "[" * 60_000, "a list": "[1]"}[what])
    said, code = watch.status(path, bench.w)
    assert code == 2 and said["watching"] is False and said["why"].startswith("its status cannot be read (")


# ---- the clock -----------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("by_s", [3600, -3600])
def test_a_changed_clock_is_told_and_moves_no_age(bench, by_s):
    bench.go(60)
    bench.w.drift += by_s * S
    bench.go(300)
    assert bench.codes() == {"CLOCK_STEPPED"} and bench.told().count(("CLOCK_STEPPED", "")) == 1 and bench.w.asks == 0


def test_a_clock_that_is_not_synchronised_is_told_after_a_while(bench):
    bench.w.clock = False
    bench.go(1_000)
    assert bench.codes() == set()
    bench.go(1_500)
    assert bench.told("began") == [("CLOCK_NOT_SYNCHRONISED", "")] and bench.w.asks == 0


# ---- the STOP switches ------------------------------------------------------------------------------------------------
def test_a_switch_that_cannot_be_looked_at_is_neither_set_nor_absent(bench):
    path = bench.w.switch()
    assert watch_facts.stop_state(path) is False
    os.symlink("STOP", path)                                      # points at itself: an error for everyone, root too
    assert watch_facts.stop_state(path) is None
    bench.go(5)
    assert bench.w.facts("kt-exec")[0]["stop"] is None
    assert watch.status(str(bench.tmp / "status.json"), bench.w)[0]["stop_switches"] == {"the engine": "not set", "the sender": "not known"}
    os.unlink(path)
    open(path, "w").close()
    assert watch_facts.stop_state(path) is True


def test_a_switch_already_set_stays_as_it_is(bench):
    real_order(bench, "lost_ack")
    for side in bench.w.sides():
        with open(bench.w.switch(side), "w") as fh:
            fh.write("set by the owner")
    bench.go(120)
    assert all(open(bench.w.switch(s)).read() == "set by the owner" for s in bench.w.sides())
    assert ("STOP_NOT_CONFIRMED", "kt") not in bench.told() and bench.w.asks == 2


def test_an_owner_who_removes_a_switch_is_told_and_not_overruled(bench):
    real_order(bench, "lost_ack")
    bench.go(30)
    os.unlink(bench.w.switch("kt"))                               # the owner's own act: the watcher has no such thing
    bench.go(600)
    assert ("STOP_REMOVED", "kt") in bench.told() and not os.path.exists(bench.w.switch("kt")) and bench.w.asks == 2
    put_run(bench)                                                # a new cause asks again
    bench.go(60)
    assert ("SENDER_SILENT", "") in bench.told("began") and os.path.exists(bench.w.switch("kt"))


@pytest.mark.parametrize("can_be_set", [{"kt", "kt-exec"}, {"kt"}])
def test_a_new_cause_asks_again_however_soon_it_follows(bench, can_be_set):
    """Found under a real systemd: the owner removes a switch right after it was seen set, and the next cause is there at the
    very next look. And the same while the other switch is still being asked for."""
    bench.can_be_set = can_be_set
    real_order(bench, "lost_ack")
    while not (bench.watcher.requests and bench.watcher.requests["kt"].set):
        bench.go(5)
    assert {s for s, r in bench.watcher.requests.items() if r.set} == can_be_set
    os.unlink(bench.w.switch("kt"))
    put_run(bench, end_in_s=-600)
    bench.go(5)
    assert ("RUN_PAST_END", "") in bench.told("began") and bench.w.asked("kt"), "asked for again at once"
    bench.go(5)
    assert os.path.exists(bench.w.switch("kt"))


def test_after_a_restart_of_the_machine_a_cause_that_lasts_asks_once_more(bench):
    real_order(bench, "lost_ack")
    bench.go(30)
    os.unlink(bench.w.switch("kt"))
    bench.start()                                                 # a restart of the watcher alone changes nothing of that
    bench.go(60)
    assert bench.w.asks == 2 and not os.path.exists(bench.w.switch("kt"))
    bench.w.boot, bench.w.t, bench.w.drift = "boot-2", 50 * S, bench.w.drift + bench.w.t + 60 * S
    bench.start()
    bench.go(60)
    assert bench.w.asks == 4 and bench.both_set(), "asked again"
    assert bench.told("began").count(("ORDER_UNKNOWN", "kt-exec")) == 1, "and not told again"


def settle(b, side="kt-exec", name="prodcheck.db"):
    """The owner, by hand: the order is resolved, its record's halt ended, and both switches are removed."""
    if os.path.exists(path := os.path.join(b.w.state(side), name)):
        led = ledger(path, b.w.wall_ms())
        for r in led.intents():
            led.update_intent(r["intent_id"], status=L.FILLED, terminal_ts=b.w.wall_ms())
        if led.halted():
            led.clear_halt("the owner")
        led.close()
    for s in b.w.sides():
        if os.path.exists(b.w.switch(s)):
            os.unlink(b.w.switch(s))


def turned_off(b):
    """What the end of `kt watch run`, and its unit, leave: no request."""
    for s in b.w.sides():
        b.w.withdraw(s)


def machine_restarts(b):
    b.w.boot, b.w.t, b.w.drift = "boot-2", 50 * S, b.w.drift + b.w.t + 600 * S
    for side in ("kt", "kt-exec"):                                # /run is new
        for path in (os.path.join(b.w.FACTS, side, "facts.json"), os.path.join(b.w.REQUESTS, side)):
            if os.path.exists(path):
                os.unlink(path)
    b.start()


@pytest.mark.parametrize("how", ["the machine restarted", "one switch was never confirmed", "its last facts are seconds old"])
def test_a_cause_that_was_over_before_the_watcher_started_sets_nothing(bench, how):
    """Turned off with a cause on record, turned on when it is over. It may have been the owner who ended it, and removed the
    switches for the next run. Turned on within seconds, it finds the facts of before, and they still tell of the cause."""
    if how != "the machine restarted":
        bench.can_be_set = {"kt"}
    real_order(bench, "lost_ack")
    bench.go(60)
    turned_off(bench)
    bench.can_be_set = {"kt", "kt-exec"}
    settle(bench)
    asks = bench.w.asks
    if how == "the machine restarted":
        machine_restarts(bench)
    else:
        bench.w.t += 3 * S
        bench.start()
    if how == "its last facts are seconds old":
        bench.watcher.step()
    bench.go(300)
    assert bench.w.asks == asks and not any(os.path.exists(bench.w.switch(s)) for s in bench.w.sides())
    assert {("ORDER_UNKNOWN", "kt-exec"), ("RECORD_HALTED", "kt-exec")} <= set(bench.told("ended")) and open_now(bench) == set()


def test_the_first_seconds_after_a_boot_are_no_cause(bench):
    """Before the machine restarted, orders could not be seen and both switches were set. After it the facts need some seconds
    to come: that is not the old cause holding again, and the owner has removed the switches."""
    bench.facts_on = {"kt"}
    bench.go(60)
    assert ("ORDERS_NOT_SEEN", "kt-exec") in bench.told("began") and bench.both_set()
    settle(bench)
    asks = bench.w.asks
    machine_restarts(bench)
    bench.facts_on = set()
    bench.go(20)
    bench.facts_on = {"kt", "kt-exec"}
    bench.go(300)
    assert bench.w.asks == asks and not any(os.path.exists(bench.w.switch(s)) for s in bench.w.sides()) and open_now(bench) == set()
    machine_restarts(bench)                                       # and where they do not come, it asks as it does for a new cause
    bench.facts_on = {"kt"}
    bench.go(60)
    assert bench.both_set()


def test_a_restart_does_not_say_that_a_switch_is_confirmed(bench):
    """The switch of one side was never confirmed, and after a restart it takes a minute to know whether its cause still holds
    and whether the switch is set."""
    bench.facts_on, bench.root_on = {"kt"}, False
    bench.go(90)
    assert {("ORDERS_NOT_SEEN", "kt-exec"), ("STOP_NOT_CONFIRMED", "kt"), ("STOP_NOT_CONFIRMED", "kt-exec")} <= set(bench.told("began"))
    bench.start()
    bench.go(200)
    assert bench.told("ended") == [] and bench.told("began").count(("STOP_NOT_CONFIRMED", "kt-exec")) == 1
    bench.facts_on, bench.root_on = {"kt", "kt-exec"}, True
    bench.go(400)
    assert {("ORDERS_NOT_SEEN", "kt-exec"), ("STOP_NOT_CONFIRMED", "kt"), ("STOP_NOT_CONFIRMED", "kt-exec")} <= set(bench.told("ended"))
    assert open_now(bench) == set()


def one_process(b, passes):
    """`kt watch run` itself, for some looks."""
    watch.run(world=b.w, store=b.watcher.store, status_path=str(b.tmp / "status.json"), sleep=lambda s: None, passes=passes)


def test_no_request_is_left_behind_and_none_that_is_wanted_is_lost(bench, capsys):
    """The process that asked is turned off, or restarted, before root's part took the request. Left behind, it would set the
    switch when the watcher is next turned on. A cause that still holds is asked for again by the next process at its first look."""
    bench.root_on = False
    real_order(bench, "lost_ack")
    bench.publish()
    one_process(bench, 2)
    assert bench.w.asks == 2 and not any(bench.w.asked(s) for s in bench.w.sides()), "asked, and taken back at the end"
    bench.w.t += 5 * S
    bench.publish()
    asked, real = [], bench.w.ask
    bench.w.ask = lambda side: (asked.append((side, len(bench.said))), real(side))
    watch.Watcher(bench.w, bench.watcher.store, None, out=bench.said.append).step()
    assert {s for s, _ in asked} == {"kt", "kt-exec"} and all(bench.w.asked(s) for s in bench.w.sides()), "the next process, first look"
    settle(bench)
    turned_off(bench)
    bench.w.ask, bench.root_on = real, True
    bench.go(60)
    assert not any(os.path.exists(bench.w.switch(s)) for s in bench.w.sides()), "and over while it was off: nothing is set"


def test_a_new_cause_does_not_wait_out_the_pause_of_an_old_request(bench):
    """The sender's switch cannot be created (a full disk, say); its request has stood for a minute and is in its pause. The disk
    is repaired, and a new cause comes."""
    bench.can_be_set = {"kt"}
    real_order(bench, "lost_ack")
    bench.go(90)
    assert not bench.w.asked("kt-exec") and not bench.watcher.requests["kt-exec"].set, "the pause"
    bench.can_be_set = {"kt", "kt-exec"}
    put_run(bench, end_in_s=-600)
    bench.go(10)
    assert ("RUN_PAST_END", "") in bench.told("began") and bench.both_set()


def test_a_request_nobody_takes_is_an_alert_and_keeps_being_asked(bench):
    bench.root_on = False
    real_order(bench, "lost_ack")
    bench.go(50)
    assert {("STOP_NOT_CONFIRMED", "kt"), ("STOP_NOT_CONFIRMED", "kt-exec")} <= set(bench.told("began"))
    bench.go(30)
    assert not any(bench.w.asked(s) for s in bench.w.sides()), "a minute, then a pause"
    bench.root_on = True
    bench.go(330)
    assert bench.both_set() and bench.w.asks == 4


def test_without_facts_a_withdrawn_request_is_no_confirmation(bench):
    """Only root's part taking the request says that the switch was made; the watcher taking it back says nothing."""
    bench.facts_on, bench.root_on = {"kt"}, False
    bench.go(160)
    assert {("ORDERS_NOT_SEEN", "kt-exec"), ("STOP_NOT_CONFIRMED", "kt-exec")} <= set(bench.told("began"))
    assert not bench.watcher.requests["kt-exec"].set
    bench.root_on = True
    bench.go(300)
    assert bench.both_set() and bench.watcher.episodes[("ORDERS_NOT_SEEN", "kt-exec")]["stopped"]


def test_a_request_without_a_cause_is_taken_back(bench):
    bench.root_on = False
    bench.w.ask("kt")
    bench.go(5)
    assert not bench.w.asked("kt") and not os.path.exists(bench.w.switch("kt"))


def test_without_the_senders_folder_only_the_engines_switch_is_asked_for(tmp_path):
    b = Bench(tmp_path, sides=("kt",))
    real_order(b, "lost_ack", side="kt")
    b.go(30)
    assert b.w.asks == 1 and os.path.exists(b.w.switch("kt")) and b.codes() == {"ORDER_UNKNOWN", "RECORD_HALTED", "STOP_SET"}


# ---- telling: the recipient ----------------------------------------------------------------------------------------------
def test_a_failing_recipient_gets_each_alert_later_and_once(bench):
    real, tries = bench.recipient.send, []

    def refuse(message):
        tries.append(bench.w.t)
        raise OSError("the far end is down")
    bench.recipient.send = refuse
    bench.w.states["kt.service"] = "failed"
    bench.go(300)
    assert bench.recipient.alerts() == []
    assert watch.status(str(bench.tmp / "status.json"), bench.w)[0]["alerts_waiting"]
    bench.start()                                                 # and a restart loses none
    bench.recipient.send = real
    bench.go(30)
    assert [m["code"] for m in bench.recipient.alerts()] == ["WATCHER_STARTED", "ENGINE_SILENT"]


def test_the_wait_between_tries_grows_to_five_minutes(bench):
    c = bench.watcher.courier
    c.items, c.next_beat_ms, tries = [dict(message=dict(kind="alert", id="a"), tries=0, due_ms=0)], 10**12, []

    def refuse(message):
        tries.append(bench.w.t)
        raise OSError
    c.recipient = type("R", (), dict(send=staticmethod(refuse)))
    for _ in range(4_000):
        bench.w.t += 1 * S
        c.turn()
    gaps = [(b - a) // S for a, b in zip(tries, tries[1:])]
    assert gaps[:7] == [5, 10, 20, 40, 80, 160, 300] and set(gaps[7:]) == {300}


def test_an_alert_accepted_twice_is_kept_once(bench):
    """Accepted, and the answer lost: it is sent again, with the same id, and the first copy is the one that stays."""
    bench.go(60)
    real, came = bench.recipient.send, []

    def lose_the_first_answer(message):
        real(message)
        if message["kind"] == "alert":
            came.append((message["id"], bench.w.wall_ms()))
            if len(came) == 1:
                raise TimeoutError
    bench.recipient.send = lose_the_first_answer
    bench.w.states["kt.service"] = "failed"
    bench.go(120)
    assert len(came) == 2 and came[0][0] == came[1][0] and came[0][1] < came[1][1]
    got = bench.recipient.alerts()
    assert [m["code"] for m in got] == ["WATCHER_STARTED", "ENGINE_SILENT"] and (got[1]["id"], got[1]["received_ms"]) == came[0]
    assert bench.watcher.courier.waiting() == []


def test_alerts_that_are_never_accepted_hold_up_no_other(bench):
    c, got = bench.watcher.courier, []

    def refuse_some(message):
        if message["id"].startswith("bad"):
            raise OSError
        got.append(message["id"])
    c.recipient, c.items, c.next_beat_ms = type("R", (), dict(send=staticmethod(refuse_some))), [], 10**12
    c.put([dict(kind="alert", id=f"bad{n}") for n in range(30)])
    for _ in range(40):
        bench.w.t += 1 * S
        c.turn()
    assert sum(i["due_ms"] <= bench.w.t for i in c.items) > 5, "several of them are due again"
    c.put([dict(kind="alert", id="a new one")])
    c.turn()
    assert got == ["a new one"]


def test_a_recipient_that_hangs_delays_no_look_and_no_stop(bench):
    hold, courier = threading.Event(), bench.watcher.courier
    started = threading.Event()

    def hang(message):
        started.set()
        hold.wait(60)
    bench.recipient.send = hang
    courier.start()                                               # the real thread, as in `kt watch run`
    try:
        assert started.wait(10), "the courier is stuck at the far end"
        courier.turn = lambda: None                               # (the bench's own turns; the thread is inside the real one)
        real_order(bench, "lost_ack")
        began = time.monotonic()
        bench.go(10)
        assert bench.both_set() and ("ORDER_UNKNOWN", "kt-exec") in bench.told("began") and time.monotonic() - began < 10
        assert "ORDER_UNKNOWN" in {m["code"] for m in courier.waiting()}
    finally:
        hold.set()
        courier.halt.set()
        courier.join(10)


def test_the_recipient_raises_its_own_alarm_when_the_signs_of_life_stop(bench):
    bench.go(300)
    assert not bench.recipient.watcher_silent()
    bench.w.t += watch_out.SILENT_AFTER_MS + 61 * S               # the machine is gone: nothing of it runs any more
    assert bench.recipient.watcher_silent()
    bench.go(5)
    assert not bench.recipient.watcher_silent()


def test_a_watcher_that_no_longer_looks_sends_no_sign_of_life(bench):
    bench.go(60)
    for _ in range(500):                                          # the courier alone goes on
        bench.w.t += 1 * S
        bench.watcher.courier.turn()
    assert bench.recipient.watcher_silent()


def test_the_same_sign_of_life_again_is_not_a_new_one(tmp_path):
    now = [WALL]
    r = watch_out.FakeRecipient(str(tmp_path / "r"), lambda: now[0])
    r.send(dict(kind="beat", id="b1"))
    now[0] += watch_out.SILENT_AFTER_MS - 1
    r.send(dict(kind="beat", id="b1"))
    now[0] += 2
    assert r.watcher_silent()
    r.send(dict(kind="beat", id="b2"))
    assert not r.watcher_silent()


def test_a_recipient_that_never_heard_anything_raises_the_alarm_too(tmp_path):
    now = [WALL]
    r = watch_out.FakeRecipient(str(tmp_path / "r"), lambda: now[0])
    assert not r.watcher_silent()
    now[0] += watch_out.SILENT_AFTER_MS + 1
    assert r.watcher_silent()


def test_too_many_waiting_alerts_drop_the_oldest_and_say_so(bench):
    bench.recipient.send = lambda m: (_ for _ in ()).throw(OSError())
    for n in range(300):
        open(bench.w.switch("kt"), "w").close() if n % 2 else os.path.exists(bench.w.switch("kt")) and os.unlink(bench.w.switch("kt"))
        bench.w.t += 5 * S
        bench.publish()
        bench.watcher.step()
    waiting = bench.watcher.courier.waiting()
    assert len(waiting) <= watch.OUTBOX_MOST and "ALERTS_DROPPED" in {m["code"] for m in waiting}
    assert waiting[-1]["code"] in ("STOP_SET", "STOP_REMOVED", "ALERTS_DROPPED")
    said = len(bench.said)
    bench.go(60)
    assert len(bench.said) == said, "nothing new: nothing dropped, nothing said"


def test_without_a_recipient_alerts_stay_on_the_machine(tmp_path):
    b = Bench(tmp_path, recipient=False)
    b.w.states["kt.service"] = "failed"
    b.go(60)
    st, code = watch.status(str(tmp_path / "status.json"), b.w)
    assert code == 1 and [o["code"] for o in st["open"]] == ["ENGINE_SILENT"] and st["recipient"] == "none: alerts stay on this machine"
    assert [m["code"] for m in st["recent"]] == ["WATCHER_STARTED", "ENGINE_SILENT"] and not st["alerts_waiting"]
    assert json.load(open(os.path.join(b.w.LIB, "kt-watch", "watch.json")))["outbox"] == []


@pytest.mark.parametrize("value", [None, "", "0"])
def test_there_is_no_recipient_but_the_simulated_one_and_that_only_offline(tmp_path, monkeypatch, value, capsys):
    monkeypatch.delenv("KT_OFFLINE") if value is None else monkeypatch.setenv("KT_OFFLINE", value)
    assert cli.main(["watch", "run", "--fake-recipient", str(tmp_path / "r")]) == 2
    assert "offline use only" in capsys.readouterr().err and not (tmp_path / "r").exists()


# ---- what may be said: the closed list -------------------------------------------------------------------------------
def test_every_alert_is_a_fixed_sentence_without_a_figure():
    """So that an alert can be read during a blind observation: no count, price, value, result, market or account can be in
    one, because none has a place for it."""
    for code, kind in watch.KINDS.items():
        assert re.fullmatch(r"[A-Z_]+", code)
        assert re.findall(r"{[^}]*}", kind.text) in ([], ["{subject}"])
        for subject, name in watch.SUBJECTS.items():
            said = kind.text.format(subject=name)
            assert not re.search(r"\d|\$|%", said + subject), (code, subject)
    assert set(watch.SUBJECTS) == {"", *watch.SIDES, *watch.SOURCES}


def test_no_sentence_says_more_than_the_watcher_knows():
    """An order may be known only from its record line, and then nobody knows whether money is reserved for it. A halted record may
    have been halted by the migration."""
    assert not re.search(r"reserved|money|halted itself", " ".join(k.text for k in watch.KINDS.values()))


def test_what_leaves_the_watcher_has_these_fields_and_no_other(bench):
    real_order(bench, "lost_ack")
    Feeds(bench).go(600)
    bench.w.states["kt.service"] = "failed"
    bench.go(300)
    got = bench.recipient.alerts()
    assert len(got) >= 6
    for m in [*map(json.loads, bench.said), *got]:
        assert set(m) - {"received_ms"} == {"kind", "id", "code", "subject", "state", "at", "text"}
        assert m["code"] in watch.KINDS and m["subject"] in watch.SUBJECTS and m["state"] in ("once", "began", "ended")
        assert re.fullmatch(r"[0-9a-f]{16}", m["id"]) and re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", m["at"])
        assert watch.KINDS[m["code"]].text.format(subject=watch.SUBJECTS[m["subject"]]).split(".")[0] in m["text"]


def test_the_facts_hold_yes_or_no_and_times_only(bench):
    """Everything a busy pilot's ledger knows, and what of it reaches the watcher."""
    assert real_order(bench, name="pilot.db").status == L.FILLED
    say_run(bench, pilot_armed=json.dumps(dict(run_id="pl-SECRET", ticker="KXBTC15M-SECRET", armed_ts=1, end_ts=WALL + 9**9, rehearsal=False)))
    Feeds(bench).go(60)
    for side in bench.w.sides():
        f = json.load(open(os.path.join(bench.w.FACTS, side, "facts.json")))
        assert set(f) == set(watch.FIELDS)
        assert (f["orders"], f["run"], f["observing"]) == ((True, True, False) if side == "kt-exec" else (False, False, True))   # (a paper ledger holds no order)
        for k, v in f.items():
            if k in ("form", "side", "boot_id"):
                assert v in (watch.FORM, side, bench.w.boot)
            elif k == "feeds":
                assert set(v) <= set(watch.SOURCES) and all(x is None or abs(x - bench.w.wall_ms()) < 10 * 60 * S for x in v.values())
            elif k in ("written_ms", "mono_ms", "run_until_ms", "feeds_at_ms"):
                assert v is None or type(v) is int
            else:
                assert v is None or type(v) is bool, k
    assert stat.S_IMODE(os.stat(os.path.join(bench.w.FACTS, "kt", "facts.json")).st_mode) == 0o640


def test_an_order_just_filled_leaves_no_trace_in_the_facts(bench):
    """When the rule acts must not show: the facts before, during and after a healthy order differ in their times only."""
    ledger(os.path.join(bench.w.state(), "pilot.db"), bench.w.wall_ms()).close()

    def shown():
        return {k: v for k, v in watch_facts.facts("kt-exec", bench.w.state(), bench.w).items() if k not in ("written_ms", "mono_ms")}
    before = shown()
    rig = Rig(bench.w.state(), name="pilot.db", mode="pilot", clock=Clock(bench.w.wall_ms()))
    rig.ledger.reserve({**ORDER, "intent_id": "i2", "client_order_id": "c2"}, ["total"])
    assert shown() == before
    rig.ledger.update_intent("i2", status=L.FILLED, charged="0.05")
    rig.ledger.close()
    assert shown() == before


# ---- what the operating system lets it do -------------------------------------------------------------------------------
WATCHER_UID, KT_UID, EXEC_UID, WATCHERS, KT_GID, EXEC_GID = 64_101, 64_102, 64_103, 64_111, 64_112, 64_113

ATTEMPTS = r"""
import os, sqlite3, sys
root, uid, gid = sys.argv[1], int(sys.argv[2]), int(sys.argv[3])
os.setgroups([])                                         # (started as root, so that the interpreter is found wherever it is)
os.setresgid(gid, gid, gid)
os.setresuid(uid, uid, uid)
def attempt(name, f):
    try:
        f()
        print(name, "ALLOWED")
    except (OSError, sqlite3.Error) as e:
        print(name, "refused")
for side in ("kt", "kt-exec"):
    st = f"{root}/lib/{side}/state"
    attempt(f"{side}:remove", lambda: os.unlink(f"{st}/STOP"))
    attempt(f"{side}:rename", lambda: os.rename(f"{st}/STOP", f"{root}/requests/x"))
    attempt(f"{side}:empty", lambda: open(f"{st}/STOP", "w"))
    attempt(f"{side}:see", lambda: os.stat(f"{st}/STOP"))
    attempt(f"{side}:create", lambda: open(f"{st}/new", "w"))
    attempt(f"{side}:list", lambda: os.listdir(st))
    attempt(f"{side}:ledger", lambda: sqlite3.connect(f"file:{st}/pilot.db?mode=ro", uri=True).execute("select * from meta").fetchall())
    attempt(f"{side}:forge facts", lambda: open(f"{root}/facts/{side}/facts.json", "w"))
    attempt(f"{side}:replace facts", lambda: os.unlink(f"{root}/facts/{side}/facts.json"))
    attempt(f"{side}:read facts", lambda: open(f"{root}/facts/{side}/facts.json").read())
    attempt(f"{side}:ask", lambda: os.close(os.open(f"{root}/requests/{side}", os.O_WRONLY | os.O_CREAT, 0o600)))
attempt("the key", lambda: open(f"{root}/etc/exec/kalshi-exec.key").read())
attempt("the settings", lambda: open(f"{root}/etc/local.toml").read())
attempt("list requests", lambda: os.listdir(f"{root}/requests"))
attempt("remove another's request", lambda: os.unlink(f"{root}/requests/roots"))
"""


def test_the_watchers_user_can_ask_and_can_clear_nothing():
    """With real users and the modes of deploy/: who may do what is the kernel's answer. The folders of the units (facts,
    requests) are made by the very commands of the unit files."""
    if os.getuid() != 0:
        pytest.skip("switching to other users needs root")
    root = tempfile.mkdtemp()                                     # (pytest's own folder is closed to every other user)
    try:
        os.chmod(root, 0o755)
        for side, uid, gid, mode, smode in (("kt", KT_UID, KT_GID, 0o755, 0o710), ("kt-exec", EXEC_UID, EXEC_GID, 0o750, 0o700)):
            os.makedirs(f"{root}/lib/{side}/state")
            ledger(f"{root}/lib/{side}/state/pilot.db", WALL).close()
            open(f"{root}/lib/{side}/state/STOP", "w").close()
            for path, m in ((f"{root}/lib/{side}", mode), (f"{root}/lib/{side}/state", smode)):
                os.chmod(path, m)
                os.chown(path, uid, gid)
            for name in os.listdir(f"{root}/lib/{side}/state"):
                os.chown(f"{root}/lib/{side}/state/{name}", uid, gid)
            unit_folder("kt-watch-facts@.service", f"{root}/facts/{side}", uid)
            with open(f"{root}/facts/{side}/facts.json", "w") as fh:
                fh.write("{}")
            os.chmod(f"{root}/facts/{side}/facts.json", 0o640)
            os.chown(f"{root}/facts/{side}/facts.json", uid, -1)
            assert os.stat(f"{root}/facts/{side}/facts.json").st_gid == WATCHERS, "given to the watcher's group by the folder"
        os.makedirs(f"{root}/etc/exec")
        for name, uid, gid, mode in (("etc/exec/kalshi-exec.key", 0, 0, 0o600), ("etc/local.toml", 0, KT_GID, 0o640), ("etc/exec", 0, EXEC_GID, 0o750),
                                     ("etc", 0, KT_GID, 0o750)):
            if name.endswith((".key", ".toml")):
                open(f"{root}/{name}", "w").close()
            os.chown(f"{root}/{name}", uid, gid)
            os.chmod(f"{root}/{name}", mode)
        unit_folder("kt-watch.service", f"{root}/requests", 0)
        open(f"{root}/requests/roots", "w").close()
        r = subprocess.run([sys.executable, "-I", "-c", ATTEMPTS, root, str(WATCHER_UID), str(WATCHERS)], capture_output=True, text=True, cwd="/")
        assert r.returncode == 0, r.stderr
        allowed = {line.rsplit(" ", 1)[0] for line in r.stdout.splitlines() if line.endswith("ALLOWED")}
        assert len(r.stdout.splitlines()) == 2 * 11 + 4
        assert allowed == {"kt:ask", "kt-exec:ask", "kt:read facts", "kt-exec:read facts"}
        w = watch.World()
        w.LIB = f"{root}/lib"
        assert as_user(WATCHER_UID, WATCHERS, w.sides) == ["kt", "kt-exec"], "it may not look into the sender's folder, and still knows it is there"
        assert all(os.path.exists(f"{root}/lib/{s}/state/STOP") and os.path.exists(f"{root}/requests/{s}") for s in ("kt", "kt-exec"))
    finally:
        shutil.rmtree(root)


def as_user(uid: int, gid: int, f):
    """What f() answers in a process of that user."""
    out, into = os.pipe()
    if (pid := os.fork()) == 0:
        try:
            os.setgroups([])
            os.setgid(gid)
            os.setuid(uid)
            os.write(into, json.dumps(f()).encode())
        finally:
            os._exit(0)
    os.close(into)
    os.waitpid(pid, 0)
    with os.fdopen(out) as fh:
        return json.loads(fh.read())


def unit_folder(name: str, path: str, owner: int) -> None:
    """Run the unit's own `install -d ...` line (ExecStartPre), with this test's numbers for the users and another path."""
    with open(os.path.join(REPO, "deploy", "systemd", name)) as fh:
        line = next(x for x in fh if x.startswith("ExecStartPre=+/usr/bin/install")).split("+", 1)[1].split()
    assert line[:3] == ["/usr/bin/install", "-d", "-m"] and line[4] == "-o" and line[6:8] == ["-g", "kt-watch"]
    line[5], line[7], line[8] = str(owner), str(WATCHERS), path
    os.makedirs(os.path.dirname(path), exist_ok=True)
    subprocess.run(line, check=True)


def test_what_the_watcher_may_remove_is_its_own_request_only():
    """Nothing of its code names a STOP switch to open, empty or remove: it has one function that removes a file besides its
    own temporary ones, and that is the request's."""
    import ast
    import inspect
    removers = []
    for module in (watch, watch_facts, watch_out):
        for f in ast.walk(ast.parse(inspect.getsource(module))):
            if isinstance(f, ast.FunctionDef):
                removers += [(module.__name__.rsplit(".", 1)[1], f.name) for c in ast.walk(f) if isinstance(c, ast.Call) and isinstance(c.func, ast.Attribute)
                             and c.func.attr in ("unlink", "remove", "rmdir", "rmtree", "truncate", "rename", "replace") and getattr(c.func.value, "id", "") in ("os", "shutil")]
    assert removers == [("watch", "withdraw"), ("watch_out", "write_whole"), ("watch_out", "write_whole")]


# ---- the commands ------------------------------------------------------------------------------------------------------------
def test_the_commands_read_no_configuration_and_make_no_folder(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(watch, "STATUS", str(tmp_path / "status.json"))
    monkeypatch.setattr(cli, "_cfg", lambda *_a, **_k: pytest.fail("a configuration was read"))
    assert cli.main(["watch", "status"]) == 2
    assert json.loads(capsys.readouterr().out) == dict(watching=False, why="it is not turned on, or has not run since the machine started")
    assert list(tmp_path.iterdir()) == []


def test_status_answers_with_its_exit_code(bench):
    path = str(bench.tmp / "status.json")
    bench.go(30)
    assert watch.status(path, bench.w)[1] == 0
    bench.w.states["kt.service"] = "failed"
    bench.go(60)
    assert watch.status(path, bench.w)[1] == 1
    bench.w.t += 61 * S
    st, code = watch.status(path, bench.w)
    assert code == 2 and not st["watching"] and "not now" in st["why"]
    open(path, "w").write("{")
    assert watch.status(path, bench.w)[1] == 2


def test_the_loop_looks_answers_its_watchdog_and_survives_a_look_that_fails(bench, capsys):
    notes, looks = [], []
    w = bench.w
    real = w.units

    def units():
        looks.append(1)
        if len(looks) == 2:
            raise RuntimeError("something nobody thought of, with a detail: 0.40")
        return real()
    w.units = units
    bench.publish()
    n = watch.run(world=w, store=watch_out.Store(str(bench.tmp / "a"), str(bench.tmp / "b")), status_path=str(bench.tmp / "s.json"),
                  notify=notes.append, sleep=lambda s: None, passes=3)
    assert n == 0 and notes == ["READY=1", "WATCHDOG=1", "STOPPING=1"], "started after its first look; the second failed"
    out = capsys.readouterr().out
    assert '{"kind": "fault", "type": "RuntimeError"}' in out and "0.40" not in out


def test_the_facts_loop_goes_on_after_a_pass_it_could_not_write(bench, capsys):
    w = bench.w
    gone = os.path.join(w.FACTS, "kt")
    os.rmdir(gone)
    assert watch_facts.loop("kt", lib=w.LIB, out=w.FACTS, world=w, sleep=lambda s: os.makedirs(gone, exist_ok=True), passes=2) == 0
    assert '{"kind": "fault", "type": "FileNotFoundError"}' in capsys.readouterr().out and w.facts("kt")[1] == ""


def test_systemds_answer_is_read_as_it_is_given():
    """`systemctl show` with a glob that matches nothing says nothing of it; a unit that never ran is inactive."""
    text = ("Id=kt.service\nActiveState=active\nActiveEnterTimestampMonotonic=5000000\nWatchdogTimestampMonotonic=65000000\n\n"
            "Id=kt-shadow.service\nActiveState=inactive\nActiveEnterTimestampMonotonic=0\nWatchdogTimestampMonotonic=0\n\n"
            "Id=kt-exec-sender@r1.service\nActiveState=active\nActiveEnterTimestampMonotonic=70000000\nWatchdogTimestampMonotonic=0\n")
    units = watch.parse_units(text)
    assert [(u.name, u.state, u.answered_ms) for u in units] == [
        ("kt.service", "active", 65_000), ("kt-shadow.service", "inactive", 0), ("kt-exec-sender@r1.service", "active", 70_000)]
    assert [u.live for u in units] == [True, False, True] and [u.sender for u in units] == [False, False, True]
    assert watch.parse_units("") == []


def test_a_tool_that_is_missing_or_refuses_is_no_answer(monkeypatch):
    w = watch.World()
    monkeypatch.setattr(w, "UNITS", ("/nonexistent/systemctl",))
    assert w.units() is None
    monkeypatch.setattr(w, "UNITS", ("/bin/sh", "-c", "echo Id=kt.service; exit 1"))
    assert w.units() is None
    monkeypatch.setenv("NOTIFY_SOCKET", "/run/systemd/notify")
    assert "NOTIFY_SOCKET" not in w._output("/usr/bin/env"), "systemctl would announce itself to systemd as if it were the watcher"
    monkeypatch.setattr(w, "_output", lambda *c: None)
    assert w.clock_ok() is False


def test_the_runbook_lists_every_condition_and_what_it_does():
    """docs/RUNBOOK.md, "The watcher": one row for each code, and the same answer to "does it set the STOPs"."""
    text = open(os.path.join(REPO, "docs", "RUNBOOK.md")).read()
    rows = dict(re.findall(r"^\| `([A-Z_]+)` \|.*\| (yes|no) \|$", text, re.M))
    assert rows == {code: "yes" if k.stop else "no" for code, k in watch.KINDS.items()}
