"""What becomes of a run that is going, or is started again, when its permission changes: `kt shadow run` on the stepped timeline
of `vtime.py`, with the server of `test_blind.py`. Every time, price and permission here is made up.

  * no published candle of a minute from before the run's permission is ever asked for, however the run came by it;
  * a closed interval named for the recent past costs a going run those minutes, and no others;
  * a permission that was taken back and given again, or a closed interval that came and went, ends what ran before it, whether
    or not the process happened to look in between;
  * one moment at which the permission cannot be read stops the process, and never the run;
  * the guide's steps after a restart of the machine work as they are written where a closed interval is on record, and the
    preview of a run sends nobody to fetch what nothing may ask for."""
from __future__ import annotations

import errno
import json
import os
import sqlite3
import time

import pytest
from test_blind import T0, at, keys, server  # noqa: F401 - two fixtures
from vtime import NS

from kalshi_trading import guards, permissions
from kalshi_trading import ledger as L
from kalshi_trading.modes import shadow
from kalshi_trading.strategy_a import ladder

MIN, DAY = 60, 86_400
ANOTHER = "a permission it stood on was revoked, and given again: that is another one"


def first_second(s) -> int:
    """The first second whose data a run may ask for under the permission for visible paper that is now in force."""
    led = L.Ledger(s.control, readonly=True, clock=s.vt)
    try:
        return permissions.require(led, "paper").first_s()
    finally:
        led.close()


def compared(s) -> dict:
    """The hourly ladder's markets on record, by the time each closed: what became of the comparison with the exchange's
    published candles."""
    db = sqlite3.connect(f"file:{s.state}/shadow/ladder.db?mode=ro", uri=True)
    try:
        return {time.strftime("%H:%M", time.gmtime(close_s)): note if at_s is None else "answered"
                for close_s, at_s, note in db.execute("SELECT close_s, last_answered_s, note FROM markets ORDER BY close_s")}
    finally:
        db.close()


def on_record(s) -> tuple:
    """(whether the owner's authorization of the run still stands, why the run is over)."""
    led = L.Ledger(os.path.join(s.state, "shadow.db"), readonly=True, clock=s.vt)
    try:
        return shadow.active(led) is not None, led.get_meta("shadow_ended")
    finally:
        led.close()


def the_machine_starts_again(s) -> None:
    s.boot.again()
    s.here()
    permissions.RUN_DIR, guards.BOOT_ID_PATH = s.boot.run, s.boot.id_path


BEFORE = "from before this run's permission: never asked"


@pytest.mark.parametrize("how", ["given when the run began", "given again after a restart of the machine", "after a closed interval"])
def test_no_published_candle_from_before_its_permission_is_asked_for(server, how):  # noqa: F811
    """A market's ladder is compared with the candles the exchange publishes of its strikes, two minutes after its close. The
    markets read under an earlier permission, or in the first minute of this one, are settled unasked; the next ones are not."""
    s = server(blind_run=False, until="2027-06-15T06:00")
    if how == "given when the run began":
        began = T0
        assert s.run(T0 + 19 * MIN + 30) == 0                                     # 20:17:30
    elif how == "after a closed interval":
        assert s.run(T0 + 18 * MIN) == 0                                          # 20:16:00: the market of 20:15 is not compared yet
        s.here()
        s.boot.give(s.control, "diagnostic", clock=s.vt, closed=[((T0 + 19 * MIN) * 1000, (T0 + 22 * MIN) * 1000)])
        s.vt.set((T0 + 22 * MIN + 5) * NS)
        began, asked = T0 + 22 * MIN, len(s.world.candle_requests)
        assert asked == 0 and s.run(T0 + 49 * MIN + 30) == 0                      # 20:47:30
    else:
        assert s.run(T0 + 33 * MIN + 20) == 0                                     # 20:31:20: the market of 20:30 is not compared yet
        asked = len(s.world.candle_requests)
        the_machine_starts_again(s)
        s.vt.set((T0 + 40 * MIN) * NS)
        assert s.run(T0 + 41 * MIN) == 2 and "a restart ends a permission" in s.seen[-1][3]
        s.boot.give(s.control, "paper", clock=s.vt, hours=100)
        began = T0 + 40 * MIN                                                     # 20:38:00
        assert s.run(T0 + 79 * MIN + 30) == 0                                     # 21:17:30
    assert first_second(s) == began
    requests = [(start - 60, when) for _strikes, start, _end, when in s.world.candle_requests]
    assert requests and all(first >= (began if when >= began else T0) for first, when in requests), (began - T0, [(a - T0, w - T0) for a, w in requests])
    assert compared(s) == {"given when the run began": {"20:00": BEFORE, "20:15": "answered"},
                           "after a closed interval": {"20:00": BEFORE, "20:15": BEFORE, "20:45": "answered"},                    # (that of 20:30 touches the interval: nothing of it is followed)
                           "given again after a restart of the machine": {"20:00": BEFORE, "20:15": "answered", "20:30": BEFORE, "20:45": BEFORE,
                                                                          "21:00": "answered", "21:15": "answered"}}[how]


def test_a_later_beginning_of_the_spot_history_costs_no_market_its_comparison(server):  # noqa: F811
    """`--history-from` is about Coinbase's minutes alone. A market that an earlier run read under the same permission is compared
    like any other, and nobody asks for its strikes' candles but the run that goes on now."""
    s = server(blind_run=False, given_before_s=2 * MIN)
    assert s.run(T0 + 18 * MIN) == 0 and compared(s) == {"20:00": "answered", "20:15": None}                      # 20:16:00: a minute too early
    s.vt.set((T0 + 18 * MIN + 20) * NS)
    s.preview, _note = preview_of_a_run(s, "--history-from", "2027-06-14T20:16")
    s.run_id = s.preview["run_id"]
    assert s.preview["candle_history_from_s"] == T0 + 18 * MIN > first_second(s) and s.arm() == 0 and s.run(T0 + 20 * MIN) == 0
    assert compared(s)["20:15"] == "answered"


@pytest.mark.parametrize("named_s", [5 * MIN, 36 * MIN, 36 * MIN + 1], ids=["long before they are asked for", "as they are planned", "between the plan and the request"])
def test_a_closed_interval_named_for_the_recent_past_costs_a_going_run_those_minutes_alone(server, named_s):  # noqa: F811
    """The owner names 19:59 to 20:01, with another permission, at 20:03 or in the two seconds before a request for those minutes
    goes out at 20:34:02. The poller that asks Coinbase for the minutes goes on, and asks for every later one."""
    s, a, b = server(blind_run=False), T0 + MIN, T0 + 3 * MIN
    assert s.run(T0 + 45 * MIN, each=at(T0 + named_s, lambda: s.boot.give(s.control, "diagnostic", clock=s.vt, closed=[(a * 1000, b * 1000)]))) == 0
    assert s.status["pump"]["ended"] == {} and s.ended() == "stopped"
    assert [(x, y) for x, y, when in s.world.coinbase_gets if when > T0 + 5 * MIN] == [(b, b + 30 * MIN - 1)]       # half an hour of stream-built minutes, checked
    assert on_record(s) == (True, None)


@pytest.mark.parametrize("named_s", [5, 18, 19])
def test_a_closed_interval_named_while_a_request_for_strike_candles_is_planned_ends_no_source(server, named_s):  # noqa: F811
    """20:17:00: the request for the market of 20:15 is planned, and the poller makes it at 20:17:20. In between, as late as in the
    last second, the owner names a minute of that market. It is never compared, and the one of 20:30 is."""
    s, when = server(blind_run=False, until="2027-06-15T06:00"), T0 + 19 * MIN + named_s
    name = at(when, lambda: s.boot.give(s.control, "diagnostic", clock=s.vt, closed=[((T0 + 7 * MIN) * 1000, (T0 + 8 * MIN) * 1000)]))
    assert s.run(T0 + 34 * MIN + 30, each=name) == 0
    assert s.status["pump"]["ended"] == {} and compared(s) == {"20:00": BEFORE, "20:15": "a closed interval: never asked", "20:30": "answered"}


def stuck_for(s, seconds):
    """The run's own thread hangs (a slow answer of the strategy process) while everything beside it goes on."""
    for _ in range(4 * seconds):
        s.spend(250)
        s.vt.quiet()


@pytest.mark.parametrize("what", ["taken back and given again", "a closed interval"])
def test_a_second_that_takes_longer_than_the_change_ends_the_run_all_the_same(server, what):  # noqa: F811
    s = server(blind_run=False)

    def change():
        if what == "a closed interval":
            s.boot.give(s.control, "diagnostic", clock=s.vt, closed=[(s.vt() + 2_000, s.vt() + 6_000)])
        else:
            s.boot.revoke(s.control, "paper", clock=s.vt)
            s.spend(300)
            s.boot.give(s.control, "paper", clock=s.vt)
        stuck_for(s, 10)
    assert s.run(T0 + 3 * MIN, each=at(T0 + 100, change)) == 0
    said = ANOTHER if what == "taken back and given again" else "a closed interval has passed since it last looked, 2027-06-14 19:59:42 UTC to 2027-06-14 19:59:46 UTC"
    assert s.ended() == f"its permission closed: {said}" and s.vt() // 1000 < T0 + 2 * MIN
    assert on_record(s) == (False, f"its permission closed: {said}")
    assert s.run(T0 + 4 * MIN) == 2 and "no shadow run is authorized on this ledger" in s.seen[-1][3]      # for good


@pytest.mark.parametrize("blind_run, restarted", [(True, False), (False, False), (False, True)], ids=["blind", "visible", "visible, after a restart of the machine"])
def test_a_run_that_was_down_while_its_permission_was_given_again_is_over(server, blind_run, restarted):  # noqa: F811
    """After a restart of the machine the run stands on the permission given since, and from then on on no other."""
    s, use = server(blind_run=blind_run), "blind" if blind_run else "paper"
    assert s.run(T0 + 100) == 0
    if restarted:
        s.vt.set((T0 + 105) * NS)
        the_machine_starts_again(s)
        s.boot.give(s.control, use, clock=s.vt)
        assert s.run(T0 + 150) == 0 and on_record(s)[0] is True
    s.here()
    s.boot.revoke(s.control, use, clock=s.vt)
    s.vt.set((T0 + 160) * NS)
    s.boot.give(s.control, use, clock=s.vt)
    sockets = len(s.world.sockets)
    assert s.run(T0 + 200) == 2 and f"{ANOTHER}. This run is over: preview again" in s.seen[-1][3]         # exit 2: the unit does not try again
    assert len(s.world.sockets) == sockets and on_record(s) == (False, f"start ({ANOTHER})")
    assert s.run(T0 + 200) == 2 and "no shadow run is authorized on this ledger" in s.seen[-1][3]


@pytest.mark.parametrize("blind_run", [True, False], ids=["blind", "visible"])
@pytest.mark.parametrize("revoked", [True, False], ids=["revoked", "not revoked"])
def test_a_restart_of_the_machine_does_not_undo_a_revocation(server, blind_run, revoked):  # noqa: F811
    """A restart ends every permission, and a run that may resume goes on under the one given next: unless the owner had taken back
    the one it stood on. That was said to end it for good, and the process was not there to see it. One it never stood on ends nothing."""
    s, use, why = server(blind_run=blind_run), "blind" if blind_run else "paper", "a permission it stood on was revoked before this machine last started"
    assert s.run(T0 + 100) == 0
    s.here()
    s.boot.give(s.control, "diagnostic", clock=s.vt)
    for taken in ("diagnostic", use) if revoked else ("diagnostic",):
        s.boot.revoke(s.control, taken, clock=s.vt)
    s.vt.set((T0 + 160) * NS)
    the_machine_starts_again(s)
    s.boot.give(s.control, use, clock=s.vt)
    sockets = len(s.world.sockets)
    assert s.run(T0 + 220) == (2 if revoked else 0) and (len(s.world.sockets) == sockets) is revoked
    assert on_record(s) == ((False, f"start ({why})") if revoked else (True, None))
    assert (f"{why}. This run is over: preview again" in s.seen[-1][3]) is revoked


@pytest.mark.parametrize("blind_run", [True, False], ids=["blind", "visible"])
def test_a_run_that_was_down_through_a_closed_interval_goes_on_after_it(server, blind_run):  # noqa: F811
    """Nothing of it ran in the interval. A start inside it is refused and ends nothing."""
    s = server(blind_run=blind_run)
    assert s.run(T0 + 100) == 0
    s.here()
    s.boot.give(s.control, "diagnostic", clock=s.vt, closed=[((T0 + 120) * 1000, (T0 + 600) * 1000)])
    s.vt.set((T0 + 300) * NS)
    sockets = len(s.world.sockets)
    assert s.run(T0 + 400) == 2 and "this is one of the closed intervals, until 2027-06-14 20:08:00 UTC" in s.seen[-1][3]
    assert len(s.world.sockets) == sockets and on_record(s) == (True, None)
    s.vt.set((T0 + 600) * NS)
    assert s.run(T0 + 700) == 0 and s.ended() == "stopped" and len(s.world.sockets) > sockets


def test_a_run_whose_record_does_not_say_what_it_was_armed_under_is_over(server):  # noqa: F811
    s = server(blind_run=False)
    led = L.Ledger(os.path.join(s.state, "shadow.db"), clock=s.vt)
    led.db.execute("DELETE FROM meta WHERE k = ?", (shadow.STANDS_ON,))
    led.close()
    why = "nothing on record says which permission it was armed under"
    assert s.run(T0 + 30) == 2 and f"{why}. This run is over: preview again" in s.seen[-1][3]
    assert s.world.sockets == [] and on_record(s) == (False, f"start ({why})")


def no_descriptor(s):
    real, calls = os.listdir, []

    def listdir(path="."):
        if str(path) == s.boot.run:
            calls.append(path)
            raise OSError(errno.EMFILE, os.strerror(errno.EMFILE))
        return real(path)
    s.mp.setattr(os, "listdir", listdir)
    return lambda: (s.mp.setattr(os, "listdir", real), calls.clear())


def ledger_away(s):
    os.rename(s.control, s.control + "-away")
    return lambda: os.rename(s.control + "-away", s.control)


def clock_back(s):
    s.mp.setattr(time, "time", lambda: s.vt.time() - 120)
    return lambda: s.mp.setattr(time, "time", s.vt.time)


UNREAD = {"no free descriptor": (no_descriptor, "this boot's own record of it cannot be read"), "the ledger is away": (ledger_away, "no control ledger to read"),
          "the clock stepped back": (clock_back, "it was given at 2027-06-14 19:58:00 UTC, and this machine's clock is behind that")}


@pytest.mark.parametrize("blind_run", [True, False], ids=["blind", "visible"])
@pytest.mark.parametrize("what", list(UNREAD))
def test_one_moment_at_which_the_permission_cannot_be_read_stops_the_process_and_not_the_run(server, keys, what, blind_run):  # noqa: F811
    """Exit 3, as for any fault: systemd starts it again after 30 seconds, and the same run goes on."""
    s, (breaks, why), back = server(blind_run=blind_run), UNREAD[what], []
    assert s.run(T0 + 100, each=at(T0 + 60, lambda: back.append(breaks(s)))) == 3
    for undo in back:
        undo()
    said = s.seen[-1][3]
    assert s.vt() // 1000 <= T0 + 62 and on_record(s) == (True, None)
    if blind_run:
        assert said.strip() == ("SHADOW RUN FAILED: BlindFault: the blind observation ended on GateUnread: whether its permission still stands could not be read "
                                "at that moment (`kt permit status`). Nobody ended the run: one whose preview lets it resume may be started again")
        last = s.records(keys)[-1]
        assert last["kind"] == "end" and last["failure"][0] == "CannotTell" and why in last["failure"][1]        # the whole of it is in the sealed record
    else:
        assert said.startswith("SHADOW RUN FAILED: GateUnread: BTC modes are sealed") and why in said
    s.vt.set((s.vt() // 1000 + 30) * NS)
    assert s.run(s.vt() // 1000 + 20) == 0 and s.ended() == "stopped"
    assert json.loads(L.Ledger(os.path.join(s.state, "shadow.db"), readonly=True).get_meta("shadow_run"))["run_id"] == s.run_id


def preview_of_a_run(s, *more) -> tuple[dict, str]:
    """(the preview of a new observation, the note under it, in one line)."""
    use = ["--blind"] if s.preview.get("blind") else []
    assert s.kt("disarm") == 0 and s.kt("resume", "--confirm", "REMOVE-STOP") == 0
    assert s.kt("shadow", "preview", "--phase", "observe", *use, "--until", "2027-06-15T06:00", "--resume-after-restart", *more) == 0, s.seen[-1]
    out = s.seen[-1][2]
    return json.JSONDecoder().raw_decode(out)[0], " ".join(out[out.index("\nNOTE, before you arm this") :].split()) if "\nNOTE, before you arm this" in out else ""


def with_backfills(s) -> None:
    with open(s.cfg, "a") as fh:
        fh.write("[backfill]\nenabled = true\n")


ONLY_BACKFILL = "Only kt backfill asks for them, from an hour and two minutes after this run's permission began. Run it first, then preview this again."
WHY = "the venue's written answer of 1 June 2027, read on 2 June (made up)"


@pytest.mark.parametrize("days_ago", [None, 3, 40])
def test_the_steps_after_a_restart_of_the_machine_work_as_written_with_a_closed_interval_on_record(server, days_ago):  # noqa: F811
    """Permissions, an hour and two minutes, `kt backfill preview`, then the run's own preview. The interval is three days ago
    (inside the rule's seven), or forty (inside the sixty-three of its clock)."""
    s, a = server(until="2027-06-15T06:00"), T0 - (days_ago or 0) * DAY
    with_backfills(s)
    if days_ago:
        s.boot.give(s.control, "diagnostic", clock=s.vt, closed=[(a * 1000, (a + 3600) * 1000)])
    assert s.run(T0 + 100) == 0
    s.vt.set((T0 + 600) * NS)
    the_machine_starts_again(s)
    s.boot.give(s.control, "history", "blind", clock=s.vt, hours=100)
    s.vt.set((T0 + 600 + 62 * MIN) * NS)
    assert s.kt("backfill", "preview", "--permission", WHY) == 0, s.seen[-1]
    p = json.JSONDecoder().raw_decode(s.seen[-1][2])[0]
    edges = [x for span in p["ranges_asked"] for x in span]
    assert p["minutes_of_closed_intervals_stepped_around"] == (60 if days_ago else 0) and edges[1:-1] == ([a, a + 3600] if days_ago else [])
    lacks, note = preview_of_a_run(s)
    lacks = lacks["spot_minutes_nobody_asks_for"]
    assert ONLY_BACKFILL in note and lacks.get("of_those_in_a_closed_interval") == (60 if days_ago == 3 else None)
    assert note.endswith("60 of them lie in a closed interval: nothing ever asks for those, and the rule waits until seven days after its end." if days_ago == 3
                         else ONLY_BACKFILL)


def test_a_preview_sends_nobody_to_fetch_what_only_a_closed_interval_lacks(server):  # noqa: F811
    from kalshi_trading.strategy_a import store
    s, a, b = server(until="2027-06-15T06:00"), T0 - 3 * DAY, T0 - 3 * DAY + 3600
    with_backfills(s)
    s.boot.give(s.control, "diagnostic", clock=s.vt, closed=[(a * 1000, b * 1000)])
    st = store.MinuteStore(os.path.join(s.state, "spot-minutes.db"))
    st.put([[t, 60000.0, 60010.0, 60005.0, 60006.0] for t in range(T0 - 65 * DAY, T0, 60) if not a <= t < b], "rest", T0)
    st.close()
    p, note = preview_of_a_run(s)
    assert p["spot_minutes_nobody_asks_for"]["minutes"] == 60 == p["spot_minutes_nobody_asks_for"]["of_those_in_a_closed_interval"]
    assert note == ("NOTE, before you arm this: 60 minutes of the rule's last seven days (2027-06-11 19:58:00 UTC to 2027-06-11 20:57:00 UTC) are on no record, and this "
                    "run never asks for them: the rule would have no value before 2027-06-18 20:59:00 UTC. 60 of them lie in a closed interval: nothing ever asks for "
                    "those, and the rule waits until seven days after its end.")
    s.boot.give(s.control, "history", clock=s.vt, hours=100)
    s.vt.set((T0 + 62 * MIN) * NS)
    assert s.kt("backfill", "preview", "--permission", WHY, "--until", "2027-06-14T19:58") == 0
    assert json.JSONDecoder().raw_decode(s.seen[-1][2])[0]["minutes_missing_from_the_record"] == 0


def test_a_ledger_from_a_backup_has_forgotten_the_closed_intervals_named_since(server):  # noqa: F811
    """What the guide says to do after one is put back: name them again, before anything else."""
    s, a = server(until="2027-06-15T06:00"), T0 - 3 * DAY
    with_backfills(s)
    src, dst = sqlite3.connect(s.control), sqlite3.connect(s.control + ".bak")
    src.backup(dst)
    src.close(), dst.close()
    interval = [(a * 1000, (a + 3600) * 1000)]
    s.boot.give(s.control, "diagnostic", clock=s.vt, closed=interval)

    def on_record_now():
        assert s.kt("permit", "status") == 0
        return json.loads(s.seen[-1][2])["closed_intervals_every_permission_keeps"]
    named = on_record_now()
    assert named == ["2027-06-11 19:58:00 UTC to 2027-06-11 20:58:00 UTC"]
    the_machine_starts_again(s)
    for end in ("-wal", "-shm"):
        if os.path.exists(s.control + end):
            os.unlink(s.control + end)
    os.replace(s.control + ".bak", s.control)
    assert on_record_now() == []
    s.boot.give(s.control, "history", clock=s.vt, hours=100, closed=interval)
    assert on_record_now() == named
    s.vt.set((T0 + 62 * MIN) * NS)
    assert s.kt("backfill", "preview", "--permission", WHY) == 0
    assert json.JSONDecoder().raw_decode(s.seen[-1][2])[0]["minutes_of_closed_intervals_stepped_around"] == 60


@pytest.mark.parametrize("disarmed", [True, False], ids=["disarmed first, as the guide says", "not disarmed"])
def test_a_ledger_from_a_backup_has_forgotten_a_revocation_since(server, disarmed):  # noqa: F811
    """Why the guide puts `kt disarm` before the next permission: the run that the revocation had ended would go on under it. (No
    order can come of a run, and none runs without a permission that is in force.)"""
    s = server(blind_run=False)
    assert s.run(T0 + 100) == 0
    s.here()
    src, dst = sqlite3.connect(s.control), sqlite3.connect(s.control + ".bak")
    src.backup(dst)
    src.close(), dst.close()
    s.boot.revoke(s.control, "paper", clock=s.vt)
    the_machine_starts_again(s)
    for end in ("-wal", "-shm"):
        if os.path.exists(s.control + end):
            os.unlink(s.control + end)
    os.replace(s.control + ".bak", s.control)
    if disarmed:
        assert s.kt("disarm") == 0
    s.boot.give(s.control, "paper", clock=s.vt)
    sockets = len(s.world.sockets)
    assert s.run(T0 + 220) == (2 if disarmed else 0) and (len(s.world.sockets) == sockets) is disarmed
    assert on_record(s) == ((False, "disarm") if disarmed else (True, None))


def test_the_note_of_a_market_never_asked_for_is_the_one_the_record_keeps():
    """(What the tests above read is a sentence of the code's own.)"""
    import inspect
    assert f'"{BEFORE}"' in inspect.getsource(ladder.Backcheck)
