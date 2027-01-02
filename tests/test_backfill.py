"""The candle backfill (`modes/backfill.py`): a separate mode with its own authorization, and the record's handling of
what the venue's history returns (`store.read_answer`, `revise`, `history`). Every candle is made up and the venue is a
script (`backfill_demo.Venue`); nothing is fetched (conftest forbids every socket)."""
import json
import os
import types
from datetime import datetime, timezone

import pytest
from conftest import grant_all

from kalshi_trading import cli, guards
from kalshi_trading import ledger as L
from kalshi_trading.modes import backfill, backfill_demo
from kalshi_trading.strategy_a import live, store

DAY = 86_400
SAID = "Coinbase Exchange market data terms, read on 2 January 2027: public candles, for my own internal use"


def at(*ymdhms) -> int:
    return int(datetime(*ymdhms, tzinfo=timezone.utc).timestamp())


NOW = at(2027, 1, 2, 12, 0, 30)                      # made up: three days after the protected window


def flat(first_s: int, end_s: int) -> list:
    """One made-up candle a minute, the same every minute: for tests of what is on hand, not of prices."""
    return [[t, 99.0, 101.0, 100.0, 100.5] for t in range(first_s, end_s, 60)]


class World:
    """A state folder with a control ledger (released or not), a clock moved by hand and a made-up venue that holds
    `venue_days` whole days from `venue_from` (by default from four days before today, which is inside the protected
    window: a venue has those minutes, and they must never be taken)."""

    def __init__(self, tmp_path, *, now=NOW, released=True, venue_from=None, venue_days=5, **faults):
        self.state = str(tmp_path)
        os.makedirs(self.state, exist_ok=True)
        self.clock = backfill_demo.Clock(now)
        control = L.Ledger(os.path.join(self.state, "control.db"), clock=lambda: guards.EARLIEST_ACK_MS + 1)
        if released:
            guards.ack_release(control, guards.RELEASE_STATEMENT, "owner", read_completed_ms=guards.READ_SCHEDULED_MS, evidence="made up, in a test")
            grant_all(control)
        control.close()
        self.record = backfill_demo.made_up_minutes(now // DAY * DAY - 4 * DAY if venue_from is None else venue_from, venue_days)
        self.venue = backfill_demo.Venue(self.record, **faults)
        self.spot, self.stop = os.path.join(self.state, "spot-minutes.db"), os.path.join(self.state, "STOP")

    def _with(self, call, **kw):
        control = L.Ledger(os.path.join(self.state, "control.db"), clock=self.clock)
        led = L.Ledger(os.path.join(self.state, "backfill.db"), clock=self.clock)
        try:
            return call(control, led, **kw)
        finally:
            control.close()
            led.close()

    def preview(self, **kw):
        return self._with(lambda c, led, **k: backfill.preview(c, led, self.spot, **k), **{**dict(enabled=True, permission=SAID), **kw})

    def arm(self, p, **kw):
        return self._with(backfill.arm, **{**dict(enabled=True, run_id=p["run_id"], approval=p["approval_phrase"]), **kw})

    def run(self, **kw):
        return backfill.run(**{**dict(state_dir=self.state, enabled=True, stop_file=self.stop, get=self.venue.get, clock=self.clock, sleep=self.clock.sleep), **kw})

    def authorizations(self) -> int:
        path = os.path.join(self.state, "backfill.db")
        if not os.path.exists(path):
            return 0
        led = L.Ledger(path, readonly=True)
        try:
            return led.db.execute("SELECT COUNT(*) FROM authorizations").fetchone()[0]
        finally:
            led.close()

    def kept(self) -> dict:
        st = store.MinuteStore(self.spot, readonly=True)
        try:
            return {r[0]: r[1:] for r in st.load(0)}
        finally:
            st.close()

    def absent(self) -> list:
        st = store.MinuteStore(self.spot, readonly=True)
        try:
            return [tuple(r) for r in st.db.execute("SELECT t, tries FROM absent ORDER BY t")]
        finally:
            st.close()


@pytest.fixture
def online(monkeypatch):
    """KT_OFFLINE lifted: sockets stay forbidden by conftest, and every 'request' goes to the made-up venue."""
    monkeypatch.delenv("KT_OFFLINE")


# ------------------------------------------------------------------------------------------ what may be asked at all
def test_a_plan_is_arithmetic_and_refuses_what_no_process_is_handed(tmp_path):
    spot = str(tmp_path / "spot-minutes.db")
    pl = backfill.plan(spot, NOW)                                   # usable before release: it asks nothing
    assert (pl["first_minute_s"], pl["end_minute_s"]) == (at(2026, 10, 30), at(2027, 1, 2, 11)) and store.LOAD_DAYS == 64 and store.CLOCK_DAYS == 63
    assert pl["ranges_asked"] == [[at(2026, 10, 30), at(2026, 12, 7)], [at(2026, 12, 30), at(2027, 1, 2, 11)]]
    assert pl["minutes_of_the_protected_window_stepped_around"] == 23 * 1440 and pl["minutes_missing_from_the_record"] == pl["minutes_in_the_ranges"] == 38 * 1440 + 3 * 1440 + 660
    assert pl["requests_expected"] == -(-38 * 1440 // 299) + -(-(3 * 1440 + 660) // 299) and pl["the_history_now"]["note"] == "no record yet"
    assert not os.path.exists(spot)                                 # a plan creates nothing
    for kw, why in ((dict(days=65), "days must be 1 to 64"), (dict(days=0), "days must be 1 to 64"), (dict(days=2, check_days=3), "among the days asked for"),
                    (dict(from_s=at(2026, 12, 30) + 30), "whole minutes"), (dict(from_s=at(2026, 10, 29, 23, 59)), "never handed an earlier minute"),
                    (dict(until_s=at(2027, 1, 2, 11, 1)), "the present belongs to the live record"), (dict(from_s=at(2027, 1, 2, 11)), "the range is empty")):
        with pytest.raises(backfill.BackfillBlocked, match=why):
            backfill.plan(spot, NOW, **kw)
    # with a record: only what it lacks, and a second pass over the newest days if asked for
    st = store.MinuteStore(spot)
    st.put(flat(at(2026, 12, 30), at(2026, 12, 31)), "rest", NOW)
    st.close()
    pl = backfill.plan(spot, NOW, days=3, check_days=1)
    assert pl["minutes_missing_from_the_record"] == 2 * 1440 + 660 and pl["minutes_to_ask_a_second_time_for_revisions"] == 1440
    assert pl["the_history_now"]["days_on_hand"] == 1 and pl["the_history_now"]["complete_possible_from"] == "2027-03-04"


def test_nothing_is_authorized_offline_sealed_disabled_inside_the_window_or_without_the_owners_statement(tmp_path, monkeypatch):
    worlds = []

    def world(name, **kw):
        worlds.append(World(tmp_path / name, **kw))
        return worlds[-1]
    with pytest.raises(backfill.BackfillBlocked, match="KT_OFFLINE"):               # every test runs with KT_OFFLINE=1
        world("offline").preview(days=3)
    monkeypatch.delenv("KT_OFFLINE")
    with pytest.raises(guards.NotReleased):
        world("sealed", released=False).preview(days=3)
    w = world("ok")
    with pytest.raises(backfill.BackfillBlocked, match="disabled in configuration"):
        w.preview(enabled=False, days=3)
    for said in ("", "ok", "      permitted       "):
        with pytest.raises(backfill.BackfillBlocked, match="state the basis on which this use of the venue's market data is permitted"):
            w.preview(permission=said, days=3)
    for kw, why in ((dict(pace_ms=499), "the pace must be"), (dict(open_hours=73), "stays open 1 to 72 hours"), (dict(days=65), "days must be 1 to 64"),
                    (dict(from_s=at(2026, 12, 10), until_s=at(2026, 12, 11)), "every minute of that range lies inside the protected window")):
        with pytest.raises(backfill.BackfillBlocked, match=why):
            w.preview(**kw)
    # A release on record and a clock inside the window (a machine whose clock is wrong): refused on the clock alone.
    with pytest.raises(guards.IsolationError):
        world("clock", now=at(2026, 12, 29, 12)).preview(days=1)
    assert all(x.authorizations() == 0 and x.venue.requests == 0 for x in worlds)


def test_the_approval_is_for_one_exact_preview_once_and_within_five_minutes(tmp_path, online):
    w = World(tmp_path / "a")
    p = w.preview(days=3, check_days=1)
    assert p["can_send_orders"] is False and p["host"] == "api.exchange.coinbase.com" and p["credentials"].startswith("none") and p["kind"] == "backfill"
    assert p["data_permission_stated_by_the_owner"] == SAID and "has not verified it" in p["data_permission_note"]
    assert (p["first_minute_s"], p["end_minute_s"]) == (at(2026, 12, 30), at(2027, 1, 2, 11)) and p["ranges_asked"] == [[at(2026, 12, 30), at(2027, 1, 2, 11)]]
    assert p["approval_phrase"] == f"BACKFILL {p['run_id']} {p['preview_hash'][:16]}" and p["requests_at_most"] == 2 * p["requests_expected"] + 20
    assert p["expires_ts"] - w.clock() == 300_000 and p["open_until_ts"] - w.clock() == 24 * 3_600_000 and w.venue.requests == 0
    with pytest.raises(backfill.BackfillBlocked, match="does not match this exact preview"):
        w.arm(p, approval=f"BACKFILL {p['run_id']} {'0' * 16}")
    with pytest.raises(backfill.BackfillBlocked, match="unknown backfill run id"):
        w.arm(p, run_id="backfill-0000000000000000")
    with pytest.raises(backfill.BackfillBlocked, match="disabled in configuration"):
        w.arm(p, enabled=False)
    permit = w.arm(p)
    assert permit.CAN_SEND_ORDERS is False and (permit.first_s, permit.end_s, permit.check_days) == (at(2026, 12, 30), at(2027, 1, 2, 11), 1)
    assert permit.max_requests == p["requests_at_most"] and permit.end_ts == p["open_until_ts"]
    with pytest.raises(backfill.BackfillBlocked):                                    # single use
        w.arm(p)
    with pytest.raises(backfill.BackfillBlocked, match="already authorized on this ledger"):
        w.preview(days=3)
    control = L.Ledger(os.path.join(w.state, "control.db"), readonly=True)           # what was fetched is recorded as held by the trading engine
    exposed = [dict(r) for r in control.exposures()]
    control.close()
    assert len(exposed) == 1 and exposed[0]["scope"] == "BTC-USD spot minutes (Coinbase Exchange)"
    assert (exposed[0]["start_ts"], exposed[0]["end_ts"]) == (at(2026, 12, 30) * 1000, at(2027, 1, 2, 11) * 1000)
    # five minutes
    late = World(tmp_path / "late")
    p = late.preview(days=3)
    late.clock.sleep(300)
    with pytest.raises(backfill.BackfillBlocked, match="authorization expired"):
        late.arm(p)
    # two previews made side by side: the second cannot take the first one's place, nor begin its count of requests anew
    two = World(tmp_path / "two")
    first, second = two.preview(days=1), two.preview(days=2)
    two.arm(first)
    with pytest.raises(backfill.BackfillBlocked, match="already authorized on this ledger"):
        two.arm(second)
    assert w.venue.requests == late.venue.requests == two.venue.requests == 0        # no preview and no arming asked anything of any host


# ------------------------------------------------------------------------------------------ the run
def test_a_run_asks_only_what_was_authorized_steps_around_the_window_and_ends_itself(tmp_path, online):
    w = World(tmp_path, venue_from=at(2026, 12, 5), venue_days=29)                   # the venue holds every day of the window too
    with pytest.raises(backfill.BackfillBlocked, match="no backfill authorization is armed and open"):
        w.run()
    p = w.preview(from_s=at(2026, 12, 6), until_s=at(2026, 12, 31), check_days=1)
    assert p["ranges_asked"] == [[at(2026, 12, 6), at(2026, 12, 7)], [at(2026, 12, 30), at(2026, 12, 31)]]
    assert p["minutes_of_the_protected_window_stepped_around"] == 23 * 1440 and p["requests_expected"] == 15
    w.arm(p)
    rep = w.run()
    assert rep["ended"] == "complete" and rep["can_send_orders"] is False and rep["authorization_still_open"] is False
    assert rep["requests_sent"] == w.venue.requests == len(w.venue.asked) == 15 <= p["requests_at_most"]
    assert all(store.outside_window(a, b) == [(a, b)] and at(2026, 12, 6) <= a and b <= at(2026, 12, 31) and 0 < (b - a) // 60 <= 299 for a, b in w.venue.asked)
    want = {t: v for t, v in w.record.items() if at(2026, 12, 6) <= t < at(2026, 12, 7) or at(2026, 12, 30) <= t < at(2026, 12, 31)}
    kept = w.kept()
    assert kept == want and len(kept) == 2880 and not any(store.protected_minute(t) for t in kept) and w.absent() == []
    c = rep["counts"]
    # the venue sent candles before a start it was given (29 December, 23:57 to 23:59): rows of the window, dropped and
    # counted, never stored. The candle of 7 December 00:00 was not even sent: no request named that instant
    assert c["rows_of_the_protected_window"] == 2 * 3 and w.venue.sent["rows_at_the_end"] == 0
    assert c["minutes_stored"] == 2880 and c["candles_asked_a_second_time"] == 1440 == c["candles_confirmed"]
    with open(os.path.join(w.state, "backfill", p["run_id"] + ".json")) as fh:
        assert json.load(fh)["ended"] == "complete"
    with pytest.raises(backfill.BackfillBlocked, match="no backfill authorization is armed and open"):
        w.run()                                                                      # it ended with the run: nothing stays armed
    s = backfill.status(w.state, w.clock.now_s())
    assert s["can_send_orders"] is False and s["authorization"]["open"] is False and s["authorization"]["ended"] == "complete" and s["last_run"]["ended"] == "complete"
    assert s["authorization"]["requests_sent"] == 15 and s["what_the_pilots_history_gate_says"] != "complete"
    text = backfill.render(s)
    assert "can never send an order" in text and "closed (complete)" in text and "the pilot's history gate: NOT met" in text


def test_every_request_passes_the_gates_again(tmp_path, online, monkeypatch):
    w = World(tmp_path / "w")
    p = w.preview(days=3)
    assert p["requests_expected"] == 17
    w.arm(p)
    with pytest.raises(backfill.BackfillBlocked, match="disabled in configuration"):
        w.run(enabled=False)
    seen = []

    def after(n, act):
        seen.clear()

        def on_request(did):
            seen.append(did)
            if len(seen) == n:
                act()
        return on_request
    rep = w.run(on_request=after(3, lambda: open(w.stop, "w").close()))             # the STOP switch, set while it runs
    assert rep["ended"] == "refused" and "the STOP switch is set" in rep["why"] and rep["requests_sent"] == 3 == w.venue.requests
    assert rep["authorization_still_open"] is True
    rep = w.run()                                                                    # and it stays set: nothing is asked
    assert rep["ended"] == "refused" and rep["requests_sent"] == 3 == w.venue.requests
    os.remove(w.stop)
    rep = w.run(on_request=after(2, lambda: monkeypatch.setenv("KT_OFFLINE", "1")))  # the offline switch
    assert rep["ended"] == "refused" and "KT_OFFLINE=1" in rep["why"] and rep["requests_sent"] == 5 == w.venue.requests
    with pytest.raises(backfill.BackfillBlocked, match="KT_OFFLINE"):
        w.run()
    monkeypatch.delenv("KT_OFFLINE")
    control = os.path.join(w.state, "control.db")                                    # the acknowledgment's file gone while it runs

    def lose_the_record():
        for name in os.listdir(w.state):
            if name.startswith("control.db"):
                os.rename(os.path.join(w.state, name), os.path.join(w.state, "away-" + name))
    rep = w.run(on_request=after(2, lose_the_record))
    assert rep["ended"] == "refused" and "no control ledger to read" in rep["why"] and rep["requests_sent"] == 7 == w.venue.requests and not os.path.exists(control)
    with pytest.raises(L.LedgerError):
        w.run()                                                                      # no control ledger: the run does not begin
    for name in os.listdir(w.state):
        if name.startswith("away-"):
            os.rename(os.path.join(w.state, name), os.path.join(w.state, name[5:]))
    rep = w.run()                                                                    # every gate met again: it goes on where it stopped
    assert rep["ended"] == "complete" and rep["requests_sent"] == 17 == w.venue.requests and w.kept() == {t: v for t, v in w.record.items() if p["first_minute_s"] <= t < p["end_minute_s"]}
    asked = [m for a, b in w.venue.asked for m in range(a, b, 60)]
    assert len(asked) == len(set(asked)) == 3 * 1440 + 660                           # stopping and going on asked no minute twice


def test_the_authorization_closes_at_its_time_and_a_new_one_goes_on_from_the_record(tmp_path, online):
    now = at(2027, 2, 10, 12, 0, 30)
    w = World(tmp_path, now=now, venue_from=at(2027, 1, 26), venue_days=16)
    p = w.preview(days=14, pace_ms=60_000, open_hours=1)                             # 70 requests at one a minute: an hour is not enough
    assert p["requests_expected"] == 70 and p["about_this_long_s"] == 70 * 60
    w.arm(p)
    rep = w.run()
    assert rep["ended"] == "refused" and "the backfill authorization is closed" in rep["why"] and rep["requests_sent"] == 60 == w.venue.requests
    assert rep["authorization_still_open"] is False and len(w.kept()) == 60 * 299
    with pytest.raises(backfill.BackfillBlocked, match="no backfill authorization is armed and open"):
        w.run()
    again = w.preview(days=14)                                 # a new preview, an hour on: only what the record lacks, and the hour that has settled since
    assert again["end_minute_s"] == p["end_minute_s"] + 3_600 and again["minutes_missing_from_the_record"] == 14 * 1440 + 660 - 60 * 299 + 60
    assert again["requests_expected"] == 11
    w.arm(again)
    rep = w.run()
    assert rep["ended"] == "complete" and rep["requests_sent"] == 11 and w.venue.requests == 71
    assert w.kept() == {t: v for t, v in w.record.items() if p["first_minute_s"] <= t < again["end_minute_s"]}


def test_the_count_of_requests_is_kept_across_processes_and_never_given_back(tmp_path, online):
    w = World(tmp_path, fail=range(1, 1000))                                         # a venue that answers every request with an error
    p = w.preview(from_s=at(2027, 1, 1), until_s=at(2027, 1, 1, 1))
    assert p["requests_expected"] == 1 and p["requests_at_most"] == 22
    w.arm(p)
    for sent in (5, 10, 15, 20):
        rep = w.run()                                                                # five failures in a row end a run; each was sent, and counted
        assert rep["ended"] == "failed" and "5 requests failed in a row" in rep["why"] and rep["requests_sent"] == sent == w.venue.requests
    rep = w.run()
    assert rep["ended"] == "refused" and "the authorization's 22 requests are used up" in rep["why"] and rep["requests_sent"] == 22 == w.venue.requests
    w.venue.fail = set()                                                             # the venue recovers; the authorization does not
    rep = w.run()
    assert rep["ended"] == "refused" and rep["requests_sent"] == 22 == w.venue.requests and w.kept() == {} and w.absent() == []
    assert backfill.status(w.state, w.clock.now_s())["authorization"]["requests_sent"] == 22


def test_a_rate_limit_ends_the_run_and_failed_requests_make_no_minute_absent(tmp_path, online):
    w = World(tmp_path, fail=(2, 3), limit=6)
    p = w.preview(days=3)
    w.arm(p)
    rep = w.run()
    assert rep["ended"] == "rate limited" and rep["requests_sent"] == 6 == w.venue.requests and rep["counts"]["requests_answered"] == 3
    assert rep["authorization_still_open"] is True and w.absent() == [] and len(w.kept()) == 3 * 299
    rep = w.run()                                                                    # the owner starts it again, later
    assert rep["ended"] == "complete" and rep["requests_sent"] == 6 + 14 and w.absent() == []
    assert w.kept() == {t: v for t, v in w.record.items() if p["first_minute_s"] <= t < p["end_minute_s"]}


def test_a_process_that_dies_mid_run_loses_nothing_and_two_cannot_run_at_once(tmp_path, online):
    w = World(tmp_path)
    p = w.preview(days=3)
    w.arm(p)
    calls = {"n": 0}

    def dies(host, path, timeout):
        calls["n"] += 1
        if calls["n"] == 6:
            raise KeyboardInterrupt                                                  # between a request and its answer
        return w.venue.get(host, path, timeout)
    with pytest.raises(KeyboardInterrupt):
        w.run(get=dies)
    assert len(w.kept()) == 5 * 299 and w.venue.requests == 5
    holder = L.Ledger(os.path.join(w.state, "backfill.db"), writer=True)             # another process is filling
    with pytest.raises(L.SingleWriterError):
        w.run()
    holder.close()
    rep = w.run()
    assert rep["ended"] == "complete" and rep["requests_sent"] == 6 + 12             # the request that was never answered stays counted
    assert w.venue.requests == 17 and w.absent() == [] and w.kept() == {t: v for t, v in w.record.items() if p["first_minute_s"] <= t < p["end_minute_s"]}


def test_only_the_authorized_host_is_asked_and_only_for_whole_minutes_outside_the_window(tmp_path, online):
    w = World(tmp_path)
    p = w.preview(days=3)
    w.arm(p)
    seen = []

    def get(host, path, timeout):
        seen.append((host, path))
        return w.venue.get(host, path, timeout)
    assert w.run(get=get)["ended"] == "complete"
    assert {h for h, _ in seen} == {"api.exchange.coinbase.com"} and all(path.startswith("/products/BTC-USD/candles?granularity=60&start=") for _, path in seen)
    assert seen[0][1].endswith("start=2027-01-02T06:01:00Z&end=2027-01-02T10:59:59Z")           # the newest minutes first, 299 of them: first second, last second
    # the guarded request itself refuses what a planner must never ask, whoever asks
    control = os.path.join(w.state, "control.db")
    for asked, why in (((at(2026, 12, 29, 23), at(2026, 12, 30, 1)), "touches the protected window"), ((at(2026, 12, 6, 23), at(2026, 12, 7, 0, 1)), "touches the protected window"),
                       ((at(2026, 12, 31), at(2026, 12, 31) + 300 * 60), "not a range of 1 to 299"),
                       ((at(2026, 12, 31) + 1, at(2026, 12, 31) + 61), "not a range of 1 to 299"), ((at(2026, 12, 30), at(2026, 12, 30, 0, 5)), None)):
        fetch = live.candle_fetch(control, lambda: asked, earliest_s=at(2026, 12, 1), get=get)        # noqa: B023 - called at once
        if why is None:
            assert json.loads(fetch())["asked"] == list(asked)
        else:
            with pytest.raises(live.SourceBlocked, match=why):
                fetch()
    with pytest.raises(live.SourceBlocked, match="begins before the history is allowed to begin"):
        live.candle_fetch(control, lambda: (at(2026, 12, 30), at(2026, 12, 30, 1)), earliest_s=at(2026, 12, 31), get=get)()


def test_disarm_ends_a_backfill_and_revokes_one_not_yet_armed(tmp_path, online, capsys):
    w = World(tmp_path / "state")
    cfg = tmp_path / "kt.toml"
    cfg.write_text(f'state_dir = "{w.state}"\nartifacts_dir = "{tmp_path / "artifacts"}"\n')
    p = w.preview(days=3)
    assert cli.main(["--config", str(cfg), "disarm"]) == 0
    with pytest.raises(backfill.BackfillBlocked, match="revoked"):
        w.arm(p)
    w.arm(w.preview(days=3))
    assert cli.main(["--config", str(cfg), "disarm"]) == 0
    capsys.readouterr()
    with pytest.raises(backfill.BackfillBlocked, match="no backfill authorization is armed and open"):
        w.run()
    assert w.venue.requests == 0
    led = L.Ledger(os.path.join(w.state, "backfill.db"), readonly=True, clock=w.clock)
    assert backfill.active(led) is None
    led.close()
    assert cli.main(["--config", str(cfg), "status"]) == 0                           # the spot record and the backfill ledger do not confuse the status


# ------------------------------------------------------------------------------------------ what comes back
def test_an_answer_is_read_strictly_and_everything_left_out_is_counted():
    a = at(2027, 1, 1)
    good = lambda t, close=90_010.0: [t, 90_000.0, 90_020.0, 90_005.0, close, 1.5]   # noqa: E731
    candles = [good(a + 600), good(a + 540), good(a + 540),                           # newest first, as the venue sends; one minute twice, equal
               good(a + 480), good(a + 480, 90_011.0),                                # one minute twice, differently
               [a + 420, 90_020.0, 90_000.0, 90_005.0, 90_010.0, 1.5],                # low above high
               [a + 360, 90_000.0, 90_020.0, 90_025.0, 90_010.0, 1.5],                # open above the high
               [a + 300, 0.0, 90_020.0, 90_005.0, 90_010.0, 1.5],                     # a price of zero
               [a + 270, 90_000.0, 90_020.0, 90_005.0, 90_010.0, 0.2],                # stamped 30 s into a minute: never rounded to one
               [a + 240.5, 90_000.0, 90_020.0, 90_005.0, 90_010.0, 0.2],              # not a whole second
               [float(a + 180), "90000.0", "90020.0", "90005.0", "90010.0", "1.5"],    # a whole second written as a float, prices as text: a candle
               [True, 1, 2, 1, 2, 1], [a + 120, 90_000.0], "candle", None,            # not candles
               good(a - 60), good(a + 660),                                           # before the start, and the candle that begins at the end
               good(at(2026, 12, 29, 23, 59))]                                        # of the protected window
    x, y, rows, counts, unusable = store.read_answer(json.dumps({"asked": [a, a + 660], "candles": candles}))
    assert (x, y) == (a, a + 660) and [r[0] for r in rows] == [a + 180, a + 540, a + 600] and rows[0] == [a + 180, 90_000.0, 90_020.0, 90_005.0, 90_010.0]
    assert counts == {"rows_that_cannot_be_read": 5, "rows_not_on_a_whole_minute": 1, "rows_of_the_protected_window": 1, "rows_outside_what_was_asked": 2,
                      "rows_with_prices_no_candle_can_have": 3, "rows_repeated_in_an_answer": 1, "minutes_with_two_different_candles_in_one_answer": 1}
    assert unusable == {a + 300, a + 360, a + 420, a + 480}
    for raw in ("[]", "{}", json.dumps({"asked": [a], "candles": []}), json.dumps({"asked": [a, a + 60], "candles": {}}), "not json"):
        with pytest.raises(ValueError):
            store.read_answer(raw)


def test_a_minute_not_returned_is_asked_for_once_more_a_minute_later_before_it_counts_as_absent(tmp_path):
    first, end = at(2027, 1, 1), at(2027, 1, 1, 2)
    record = backfill_demo.made_up_minutes(first, 1)
    gone = [first + 600, first + 660, first + 5_400]
    for t in gone:
        del record[t]
    venue, clock = backfill_demo.Venue(record, miss_once=[first + 1_200]), backfill_demo.Clock(NOW)
    st = store.MinuteStore(str(tmp_path / "m.db"))
    job = backfill.Fill(st, backfill.BackfillPermit("t", first, end, clock(), clock() + 3_600_000, 2_000, 100))
    ended, why = backfill.drive(job, lambda: venue.answer(*job.request()), now_s=clock.now_s, sleep=clock.sleep, pace_ms=2_000, closes_s=NOW + 3_600)
    assert (ended, why) == ("complete", "")
    # one request for the two hours; then, sixty seconds or more after it, each run of minutes not returned once more,
    # with the two minutes on each side of it: the second answer holds candles, or it confirms nothing
    assert venue.asked == [(first, end), (first + 5_280, first + 5_580), (first + 1_080, first + 1_380), (first + 480, first + 840)]
    rows = {r[0]: r[1:] for r in st.db.execute("SELECT t, asked_s, tries FROM absent")}
    assert sorted(rows) == gone and all(tries == 2 and asked >= NOW + 60 for asked, tries in rows.values())
    assert first + 1_200 in {r[0] for r in st.load(first, end)} and len(st.load(first, end)) == 120 - 3      # left out of one answer, there in the next: kept, never absent
    assert job.counts["minutes_noted_as_not_returned"] == 4 and job.counts["minutes_the_venue_has_no_candle_for"] == 3 and job.counts["minutes_stored"] == 117
    st.close()
    # an authorization that closes before the second request can be made: stopped, and the minutes are NOT called absent
    st = store.MinuteStore(str(tmp_path / "n.db"))
    venue, clock = backfill_demo.Venue(record), backfill_demo.Clock(NOW)
    job = backfill.Fill(st, backfill.BackfillPermit("t", first, end, clock(), clock() + 30_000, 2_000, 100))
    ended, why = backfill.drive(job, lambda: venue.answer(*job.request()), now_s=clock.now_s, sleep=clock.sleep, pace_ms=2_000, closes_s=NOW + 30)
    assert ended == "stopped" and "closes before the minutes not returned can be asked for once more" in why
    assert [r[0] for r in st.db.execute("SELECT tries FROM absent")] == [1, 1, 1] and st.history(first + DAY)["minutes_not_returned_and_asked_only_once"] == 3
    st.close()


def test_a_candle_the_venue_changed_is_kept_in_both_copies_and_the_later_one_is_handed(tmp_path):
    t = at(2027, 1, 1)
    st = store.MinuteStore(str(tmp_path / "m.db"))
    st.put([[t, 99.0, 101.0, 100.0, 100.5], [t + 60, 99.0, 101.0, 100.0, 100.5]], "rest", NOW)
    st.put([[t + 120, 99.0, 101.0, 100.0, 100.5]], "stream", NOW)
    res = st.revise([[t, 99.0, 101.0, 100.0, 100.5], [t + 60, 99.0, 101.5, 100.0, 100.75], [t + 120, 99.0, 101.0, 100.0, 100.25], [t + 180, 99.0, 101.0, 100.0, 100.5]], NOW + 500)
    assert res["confirmed"] == 1 and res["revised"] == [t + 60] and res["took_the_streams_place"] == 1 and [r[0] for r in res["new"]] == [t + 180]
    assert st.revisions() == [dict(t=t + 60, was=[99.0, 101.0, 100.0, 100.5], was_received_s=NOW, now=[99.0, 101.5, 100.0, 100.75], received_s=NOW + 500)]
    assert st.load(t) == [[t, 99.0, 101.0, 100.0, 100.5], [t + 60, 99.0, 101.5, 100.0, 100.75], [t + 120, 99.0, 101.0, 100.0, 100.25], [t + 180, 99.0, 101.0, 100.0, 100.5]]
    n = st.notes()
    assert n["candles_the_venue_revised"] == "1" and n["of_those_revised_with_a_different_close"] == "1" and n["candles_confirmed_by_a_second_request"] == "1"
    assert n["stream_minutes_checked_against_the_history"] == "1" and n["stream_minutes_that_differed_from_the_history"] == "1"
    assert st.revise([[t + 60, 99.0, 101.5, 100.0, 100.75]], NOW + 900) == {"new": [], "took_the_streams_place": 0, "confirmed": 1, "revised": []}     # asked a third time: nothing new
    with pytest.raises(guards.IsolationError):
        st.revise([[at(2026, 12, 20), 99.0, 101.0, 100.0, 100.5]], NOW)
    assert st.revisions(t + 120) == [] and len(st.revisions(t, t + 120)) == 1 and st.coverage(NOW)["candles_the_venue_revised"] == 1
    st.close()


def test_the_whole_mode_on_a_made_up_venue_with_every_fault_at_once(tmp_path, capsys):
    cfg, out = tmp_path / "kt.toml", tmp_path / "demo.json"
    cfg.write_text(f'state_dir = "{tmp_path / "state"}"\nartifacts_dir = "{tmp_path / "no-artifacts"}"\n')
    assert cli.main(["--config", str(cfg), "backfill", "demo", "--no-clock", "--out", str(out)]) == 0
    text, rep = capsys.readouterr().out, json.loads(out.read_text())
    checks = [c for part in ("summer", "winter", "nothing") for c in rep[part]["checks"]]
    assert rep["result"] == "PASS" and len(checks) == 25 and all(c["result"] == "PASS" for c in checks), [c for c in checks if c["result"] != "PASS"]
    assert rep["frozen_clock"] is None and rep["result_covers"].startswith("the record's handling only")
    assert "DEVELOPMENT ONLY: made-up minutes and a made-up venue" in text and "RESULT: PASS" in text and "left out (--no-clock)" in text
    assert rep["winter"]["the_history"]["complete_possible_from"] == "2027-03-04" and rep["summer"]["the_history"]["complete"] is True
    # With the clock part asked for and no approved handoff to run it on: NOT RUN, which is not a pass.
    assert cli.main(["--config", str(cfg), "backfill", "demo", "--out", str(out)]) == 1
    text, rep = capsys.readouterr().out, json.loads(out.read_text())
    assert rep["frozen_clock"]["result"] == "NOT RUN" and rep["result"] == "FAIL"
    assert all(c["result"] == "PASS" for part in ("summer", "winter", "nothing") for c in rep[part]["checks"])
    assert "a venue that answers with nothing" in text and "the run stopped itself after three answers that held no candle" in text
    assert "the frozen clock on the record: NOT RUN" in text and "RESULT: FAIL" in text


# ------------------------------------------------------------------------------------------ the history the clock reads
def test_the_history_is_the_63_whole_days_before_today_and_the_one_minute_before_them(tmp_path):
    day0 = at(2027, 6, 1)                                                            # "today" begins here: far from the window
    now = day0 + 13 * 3_600 + 5
    st = store.MinuteStore(str(tmp_path / "spot-minutes.db"))
    h = st.history(now)
    assert (h["days_the_clock_reads"], h["first_day"], h["last_day"], h["days_on_hand"], h["complete"]) == (63, "2027-03-30", "2027-05-31", 0, False)
    assert h["the_minute_before_the_first_day"] == "missing" and h["complete_possible_from"] == "2027-06-01" and h["days_with_minutes_missing"] == 63
    st.put(flat(day0 - 63 * DAY, day0), "rest", now)
    h = st.history(now)
    assert h["days_on_hand"] == h["days_with_every_minute"] == 63 and h["the_minute_before_the_first_day"] == "missing" and not h["complete"]
    assert backfill.history_evidence(str(tmp_path), now)["blockers"] == [
        "63 of the 63 whole days the frozen clock reads are on hand (2027-03-30 to 2027-05-31); the minute before the first of them is missing"]
    st.put(flat(day0 - 63 * DAY - 60, day0 - 63 * DAY), "rest", now)
    assert st.history(now)["complete"] and st.history(day0)["complete"] and st.history(day0 + DAY - 1)["complete"]
    assert backfill.history_evidence(str(tmp_path), now)["blockers"] == []
    h = st.history(now + DAY)                                                        # a day on: the day that ended since is part of it
    assert not h["complete"] and h["days_on_hand"] == 62 and h["days_not_on_hand"] == ["2027-06-01"] and h["minutes_missing"] == 1440
    lost = day0 - 20 * DAY + 600
    st.db.execute("DELETE FROM minutes WHERE t=?", (lost,))
    st.db.commit()
    h = st.history(now)
    assert not h["complete"] and (h["days_on_hand"], h["days_with_minutes_missing"], h["minutes_missing"], h["days_not_on_hand"]) == (62, 1, 1, ["2027-05-12"])
    assert "1 day(s) lack 1 minute(s) (kt backfill)" in backfill.history_evidence(str(tmp_path), now)["blockers"][0]
    st.not_in_the_history([lost], now)                                               # asked once and not returned: not yet a minute the venue lacks
    h = st.history(now)
    assert not h["complete"] and h["minutes_not_returned_and_asked_only_once"] == 1 and h["minutes_the_venue_has_no_candle_for"] == 0
    st.not_in_the_history([lost], now + 61)                                          # twice: the venue has no candle for it, and the day counts as whole
    h = st.history(now)
    assert h["complete"] and h["days_whole_but_for_minutes_the_venue_does_not_have"] == 1 and h["minutes_the_venue_has_no_candle_for"] == 1 and h["days_with_every_minute"] == 62
    st.close()
    assert backfill.history_evidence(str(tmp_path / "nowhere"), now) == dict(blockers=["no spot-minute record exists (spot-minutes.db is not there)"], history=None)
    os.makedirs(tmp_path / "broken")
    (tmp_path / "broken" / "spot-minutes.db").write_text("not a database")
    assert backfill.history_evidence(str(tmp_path / "broken"), now)["blockers"][0].startswith("the spot-minute record could not be read")


def test_the_whole_history_cannot_exist_before_4_march_2027(tmp_path):
    st = store.MinuteStore(str(tmp_path / "spot-minutes.db"))
    with st.db:                                                                      # every minute there can ever be, from the window's end on
        st.db.executemany("INSERT INTO minutes VALUES (?,?,?,?,?,'rest',?)", [(*r, NOW) for r in flat(at(2026, 12, 30), at(2027, 3, 5))])
    with pytest.raises(guards.IsolationError):
        st.put(flat(at(2026, 12, 29, 23, 59), at(2026, 12, 30)), "rest", NOW)        # the minute before them can never be stored
    for now, complete, on_hand, protected, minute in ((at(2027, 3, 2, 12), False, 62, 1, "inside the protected window"),
                                                      (at(2027, 3, 3, 0, 0, 30), False, 63, 0, "inside the protected window"),
                                                      (at(2027, 3, 3, 23, 59, 59), False, 63, 0, "inside the protected window"),
                                                      (at(2027, 3, 4), True, 63, 0, "on hand"), (at(2027, 3, 4, 23, 59, 59), True, 63, 0, "on hand"),
                                                      (at(2027, 3, 5, 6), True, 63, 0, "on hand")):
        h = st.history(now)
        assert (h["complete"], h["days_on_hand"], h["days_inside_the_protected_window"], h["the_minute_before_the_first_day"]) == (complete, on_hand, protected, minute), now
        assert h["complete_possible_from"] == ("2027-03-04" if not complete else datetime.fromtimestamp(now, timezone.utc).strftime("%Y-%m-%d"))
    st.close()
    assert backfill.history_evidence(str(tmp_path), at(2027, 3, 3, 12))["blockers"] == [
        "63 of the 63 whole days the frozen clock reads are on hand (2026-12-30 to 2027-03-02); the minute before the first of them is inside the protected window; "
        "the history is first unbroken on 2027-03-04"]
    ev = backfill.history_evidence(str(tmp_path), at(2027, 1, 10, 12))["blockers"]
    assert ev == ["11 of the 63 whole days the frozen clock reads are on hand (2026-11-08 to 2027-01-09); 23 of them lie inside the protected window, which is never read; "
                  "the minute before the first of them is missing; the history is first unbroken on 2027-03-04; 29 day(s) lack 41760 minute(s) (kt backfill)"]


# ------------------------------------------------------------------------------------------ the operator's commands
def test_the_operators_commands_read_files_and_refuse_to_ask_anything_offline(tmp_path, capsys):
    state = tmp_path / "state"
    cfg = tmp_path / "kt.toml"
    cfg.write_text(f'state_dir = "{state}"\nartifacts_dir = "{tmp_path / "artifacts"}"\n')
    assert cli.main(["--config", str(cfg), "backfill", "plan"]) == 0
    out = capsys.readouterr().out
    assert '"minutes_missing_from_the_record"' in out and "A plan only: nothing was asked of any host" in out
    assert cli.main(["--config", str(cfg), "backfill", "status"]) == 0
    out = capsys.readouterr().out
    assert "authorization: none on record" in out and "the history: no record" in out and "the pilot's history gate: NOT met" in out
    assert cli.main(["--config", str(cfg), "backfill", "status", "--json"]) == 0 and json.loads(capsys.readouterr().out)["can_send_orders"] is False
    for words in (["preview", "--permission", SAID], ["arm", "--run-id", "backfill-x", "--approve", "BACKFILL backfill-x 0000000000000000"], ["run"]):
        assert cli.main(["--config", str(cfg), "backfill", *words]) == 2            # disabled in configuration, unknown, nothing armed
        assert "REFUSED" in capsys.readouterr().err
    enabled = tmp_path / "enabled.toml"
    enabled.write_text(cfg.read_text() + "[backfill]\nenabled = true\n")
    assert cli.main(["--config", str(enabled), "backfill", "preview", "--permission", SAID]) == 2 and "KT_OFFLINE" in capsys.readouterr().err
    assert not os.path.exists(state / "spot-minutes.db")


# ------------------------------------------------------------------------------------------ findings of the independent review
def at_minute(state, t):
    st = store.MinuteStore(os.path.join(state, "spot-minutes.db"), readonly=True)
    try:
        return st.db.execute("SELECT tries, asked_s FROM absent WHERE t=?", (t,)).fetchone()
    finally:
        st.close()


def test_a_run_goes_on_only_under_the_authorization_it_was_started_under(tmp_path, online):
    """A run sleeps between two requests; meanwhile its authorization is ended and ANOTHER one is armed. The old
    process must not go on under the new one, count its requests into it, or end it."""
    w = World(tmp_path)
    a = w.preview(days=3)
    w.arm(a)
    made = {}

    def swap(did):
        if w.venue.requests == 2 and not made:
            led = L.Ledger(os.path.join(w.state, "backfill.db"), clock=w.clock)       # what `kt disarm` does to it
            assert backfill.end(led, "disarm") == a["run_id"]
            led.close()
            made["b"] = w.preview(days=1)
            w.arm(made["b"])
    rep = w.run(on_request=swap)
    b = made["b"]
    assert rep["run_id"] == a["run_id"] and rep["ended"] == "refused" and "the backfill authorization is closed" in rep["why"]
    assert rep["requests_sent"] == 2 == w.venue.requests and rep["authorization_still_open"] is False      # not "open" because another one is
    s = backfill.status(w.state, w.clock.now_s())["authorization"]
    assert s["run_id"] == b["run_id"] and s["open"] is True and s["requests_sent"] == 0                     # the new one: untouched, its count its own
    led = L.Ledger(os.path.join(w.state, "backfill.db"), readonly=True, clock=w.clock)
    assert backfill.active(led).run_id == b["run_id"] and led.get_meta(backfill.REQUESTS + a["run_id"]) == "2"
    assert backfill.end(led, "complete", run_id=a["run_id"]) is None                                       # and nothing ends it but its own run or a disarm
    led.close()
    rep = w.run()
    assert rep["run_id"] == b["run_id"] and rep["ended"] == "complete" and rep["requests_sent"] == b["requests_expected"]
    assert w.venue.requests == 2 + b["requests_expected"]


def test_arming_records_what_may_be_held_first_and_then_arms_in_one_step(tmp_path, online):
    w = World(tmp_path / "a", venue_from=at(2026, 12, 5), venue_days=29)
    p = w.preview(from_s=at(2026, 12, 6), until_s=at(2026, 12, 31))

    class Broken:                                                # a control ledger whose record of exposure cannot be written
        def __init__(self, real):
            self.real = real

        def __getattr__(self, name):
            return getattr(self.real, name)

        def record_exposure(self, *a, **k):
            raise OSError("disk full")
    with pytest.raises(OSError):
        w._with(lambda c, led: backfill.arm(Broken(c), led, enabled=True, run_id=p["run_id"], approval=p["approval_phrase"]))
    led = L.Ledger(os.path.join(w.state, "backfill.db"), readonly=True, clock=w.clock)
    assert backfill.active(led) is None and [r["run_id"] for r in led.armed()] == [p["run_id"]]              # nothing armed; the authorization is unused
    led.close()
    w.arm(p)                                                     # and can still be armed once the record can be written
    control = L.Ledger(os.path.join(w.state, "control.db"), readonly=True)
    rows = [(r["start_ts"] // 1000, r["end_ts"] // 1000, r["note"]) for r in control.exposures()]
    control.close()
    assert [r[:2] for r in rows] == [(at(2026, 12, 6), at(2026, 12, 7)), (at(2026, 12, 30), at(2026, 12, 31))]      # one row a range: none spans the window
    assert all(p["run_id"] in note and "authorized to be fetched" in note for *_, note in rows)
    assert not any(guards.is_protected_ts(t * 1000) for a_, b_, _ in rows for t in (a_, b_ - 1))
    # the ledger's own guarantee that the arming rests on: what `then` writes is stored with the use, or nothing is used
    led = L.Ledger(str(tmp_path / "l.db"))
    which = dict(run_id="r", kind="k", preview_hash="h", account="acct", env="e")
    led.create_authorization(**which, expires_ts=led.now() + 60_000, preview={})

    def fails(db):
        db.execute("INSERT INTO meta(k,v) VALUES('written-with-the-use','1')")
        raise RuntimeError("no")
    with pytest.raises(RuntimeError):
        led.consume_authorization(**which, then=fails)
    assert led.get_meta("written-with-the-use") is None and len(led.armed()) == 1
    led.authorization_usable(**which)                           # still usable, and looking changes nothing
    led.consume_authorization(**which, then=lambda db: db.execute("INSERT INTO meta(k,v) VALUES('written-with-the-use','1')"))
    assert led.get_meta("written-with-the-use") == "1" and led.armed() == []
    with pytest.raises(L.AuthorizationError, match="already used"):
        led.authorization_usable(**which)
    led.close()


@pytest.mark.parametrize("reading", backfill_demo.Venue.READINGS)
def test_no_request_names_an_instant_of_the_window_however_the_venue_reads_the_end_of_a_range(tmp_path, online, reading):
    from urllib.parse import parse_qs, urlsplit
    w = World(tmp_path, venue_from=at(2026, 12, 5), venue_days=29, reading=reading)       # the venue holds every day of the window too
    p = w.preview(from_s=at(2026, 12, 6), until_s=at(2026, 12, 31))
    w.arm(p)
    rep = w.run()
    assert rep["ended"] == "complete" and len(w.venue.paths) == 10
    for path in w.venue.paths:
        q = parse_qs(urlsplit(path).query)
        first, last = (int(datetime.strptime(q[k][0], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).timestamp()) for k in ("start", "end"))
        assert first % 60 == 0 and last % 60 == 59 and 0 < last + 1 - first <= 299 * 60                    # the first second and the LAST second of whole minutes
        assert not guards.is_protected_ts(first * 1000) and not guards.is_protected_ts(last * 1000)
    assert any(path.endswith("&end=2026-12-06T23:59:59Z") for path in w.venue.paths)                         # the range that ends where the window begins
    want = {t: v for t, v in w.record.items() if at(2026, 12, 6) <= t < at(2026, 12, 7) or at(2026, 12, 30) <= t < at(2026, 12, 31)}
    assert w.kept() == want and w.absent() == []                 # the same record under every reading: no minute lost at the end of a request
    if reading == backfill_demo.Venue.READINGS[2]:               # a venue that sends the next candle anyway: dropped, counted, never stored
        assert w.venue.sent["rows_at_the_end"] == 10 and rep["counts"]["rows_of_the_protected_window"] == 3 + 1
    else:                                                        # otherwise the candle of 7 December 00:00 is not even sent
        assert w.venue.sent["rows_at_the_end"] == 0 and rep["counts"]["rows_of_the_protected_window"] == 3


def test_a_venue_that_answers_with_nothing_never_becomes_a_history(tmp_path, online):
    w = World(tmp_path, venue_days=0)                            # every request is answered: 200, and an empty list
    w.arm(w.preview(days=3))
    rep = w.run()
    assert rep["ended"] == "stopped" and rep["why"].startswith("3 answers in a row held no candle") and rep["requests_sent"] == 3
    assert rep["authorization_still_open"] is True and rep["counts"]["answers_that_held_no_candle"] == 3
    assert rep["counts"]["minutes_noted_as_not_returned"] == 3 * 299 and rep["counts"]["minutes_the_venue_has_no_candle_for"] == 0
    ends = []
    for _ in range(12):                                          # started again and again
        try:
            ends.append(w.run()["ended"])
        except backfill.BackfillBlocked:
            break
    assert ends[-1] == "incomplete" and set(ends[:-1]) == {"stopped"}                                        # and when all was asked twice, it ended itself
    assert w.kept() == {} and all(tries == 1 for _, tries in w.absent()) and len(w.absent()) == 3 * 1440 + 660
    s = backfill.status(w.state, w.clock.now_s() + 4 * DAY)
    assert s["authorization"]["open"] is False and s["authorization"]["ended"] == "incomplete" and s["last_run"]["ended"] == "incomplete"
    assert "the second time by an answer that held no candle at all" in s["last_run"]["why"]
    assert s["the_history"]["days_on_hand"] == 0 and s["the_history"]["minutes_the_venue_has_no_candle_for"] == 0 and s["what_the_pilots_history_gate_says"] != "complete"
    text = backfill.render(s)
    assert "closed (incomplete)" in text and "answers that held no candle at all" in text and "the pilot's history gate: NOT met" in text


def test_a_second_answer_confirms_an_absence_only_if_it_holds_a_candle(tmp_path):
    first, end = at(2027, 1, 1), at(2027, 1, 1, 0, 10)
    record = backfill_demo.made_up_minutes(first, 1)

    def fill(name, venue_record):
        venue, clock = backfill_demo.Venue(venue_record), backfill_demo.Clock(NOW)
        st = store.MinuteStore(str(tmp_path / name))
        job = backfill.Fill(st, backfill.BackfillPermit("t", first, end, clock(), clock() + 3_600_000, 2_000, 100))
        ended, why = backfill.drive(job, lambda: venue.answer(*job.request()), now_s=clock.now_s, sleep=clock.sleep, pace_ms=2_000, closes_s=NOW + 3_600)
        rows = [tuple(r) for r in st.db.execute("SELECT t, tries FROM absent ORDER BY t")]
        st.close()
        return ended, why, venue.asked, rows, job
    # the venue holds the first three of the ten minutes: the second request reaches two of them, and with them in its answer the seven are absent
    ended, why, asked, rows, job = fill("some.db", {t: v for t, v in record.items() if t < first + 180})
    assert (ended, why) == ("complete", "") and asked == [(first, end), (first + 60, end)]
    assert rows == [(t, 2) for t in range(first + 180, end, 60)] and job.counts["minutes_the_venue_has_no_candle_for"] == 7
    # the venue holds none of them: the second answer is as empty as the first, and confirms nothing
    ended, why, asked, rows, job = fill("none.db", {})
    assert ended == "incomplete" and why.startswith("10 minute(s) were not returned twice, the second time by an answer that held no candle at all")
    assert asked == [(first, end), (first, end)] and rows == [(t, 1) for t in range(first, end, 60)]
    assert job.counts["minutes_asked_twice_and_not_confirmed_as_absent"] == 10 and job.counts["minutes_the_venue_has_no_candle_for"] == 0


def test_a_day_that_is_mostly_notes_is_not_a_day_of_history(tmp_path):
    day0 = at(2027, 6, 1)
    now = day0 + 3_600
    st = store.MinuteStore(str(tmp_path / "spot-minutes.db"))
    st.put(flat(day0 - 63 * DAY - 60, day0), "rest", now)
    assert st.history(now)["complete"]
    hole = [day0 - 10 * DAY + 60 * i for i in range(store.ABSENT_DAY_MOST)]             # an hour without a candle, asked for twice: accepted
    with st.db:
        st.db.executemany("DELETE FROM minutes WHERE t=?", [(t,) for t in hole])
    st.not_in_the_history(hole, now)
    st.not_in_the_history(hole, now + 61)
    h = st.history(now)
    assert h["complete"] and h["days_whole_but_for_minutes_the_venue_does_not_have"] == 1 and h["minutes_the_venue_has_no_candle_for"] == 60
    more = hole[-1] + 60                                                                 # one minute more: every minute still answered for, and the day NOT on hand
    with st.db:
        st.db.execute("DELETE FROM minutes WHERE t=?", (more,))
    st.not_in_the_history([more], now)
    st.not_in_the_history([more], now + 61)
    h = st.history(now)
    assert not h["complete"] and h["days_on_hand"] == 62 and h["days_with_more_minutes_without_a_candle_than_accepted"] == 1
    assert h["days_with_minutes_missing"] == 0 and h["days_not_on_hand"] == ["2027-05-22"] and h["minutes_without_a_candle_accepted_in_a_day"] == 60
    st.close()
    ev = backfill.history_evidence(str(tmp_path), now)["blockers"]
    assert ev == ["62 of the 63 whole days the frozen clock reads are on hand (2027-03-30 to 2027-05-31); "
                  "1 day(s) hold more minutes without a candle than the 60 a day that are accepted without a look"]
    assert "NOT on hand although every minute was answered for: 1 day(s)" in backfill.render(backfill.status(str(tmp_path), now))


def test_the_tolerance_accounts_for_a_minute_without_a_candle_and_never_makes_it_one(tmp_path):
    """A day of the history counts as ON HAND with up to `ABSENT_DAY_MOST` minutes the venue has no candle for (asked
    twice, never returned). That accounts for such a minute; it never makes it a candle. It is not stored, not filled
    from its neighbours and not handed to a strategy process, so the live chain lays it out as an empty row, and the
    frozen rule gives every window that holds it no value (`kt backfill demo`, "one minute missing", shows that with
    the frozen code). While it lies in the seven days the longest mean reads, the pilot's history gate stays shut."""
    day0 = at(2027, 6, 1)
    now = day0 + 3_600
    st = store.MinuteStore(str(tmp_path / "spot-minutes.db"))
    st.put(flat(day0 - 63 * DAY - 60, now - 60), "rest", now)
    assert st.history(now)["complete"] and backfill.history_evidence(str(tmp_path), now)["blockers"] == []
    gone = day0 - 3 * DAY + 11 * 3_600 + 7 * 60                                      # 29 May 2027 11:07: inside the seven days
    with st.db:
        st.db.execute("DELETE FROM minutes WHERE t=?", (gone,))
    st.not_in_the_history([gone], now)
    assert st.absent_in_the_longest_window(now) == [] and not st.history(now)["complete"]   # asked once: simply missing, and the history says so
    st.not_in_the_history([gone], now + 61)                                           # asked twice: the venue has no candle for it
    h = st.history(now)
    assert h["complete"] and h["minutes_the_venue_has_no_candle_for"] == 1 and h["days_whole_but_for_minutes_the_venue_does_not_have"] == 1
    # accounted for, and still no candle: nothing stored, nothing taken from its neighbours, nothing handed to a process
    assert st.db.execute("SELECT COUNT(*) FROM minutes WHERE t=?", (gone,)).fetchone()[0] == 0
    assert [r[0] for r in st.load(gone - 120, gone + 180)] == [gone - 120, gone - 60, gone + 60, gone + 120]
    assert st.coverage(now)["seven_day_window_whole"] is False and st.missing(gone - 60, gone + 120) == []      # noted, so not "missing" either
    assert st.absent_in_the_longest_window(now) == [gone]
    assert backfill.history_evidence(str(tmp_path), now)["blockers"] == [
        "1 minute(s) of the seven days the frozen clock's longest mean reads have no candle at the venue (the newest 2027-05-29 11:07 UTC): "
        "that mean has no value until 2027-06-05 11:09 UTC, and nothing fills them"]
    # the 10,080 returns of the last closed minute need the minute before them: the empty row counts until the minute
    # whose window starts two minutes after it, and not one minute longer
    last = gone + (store.WEEK_MIN + 1) * 60
    assert st.absent_in_the_longest_window(last) == [gone] and st.absent_in_the_longest_window(last + 59) == [gone]
    assert st.absent_in_the_longest_window(last + 60) == []
    # a day with one minute more than the tolerance is not on hand at all; the tolerance never stretches
    more = [day0 - 30 * DAY + 60 * i for i in range(store.ABSENT_DAY_MOST + 1)]
    with st.db:
        st.db.executemany("DELETE FROM minutes WHERE t=?", [(t,) for t in more])
    st.not_in_the_history(more, now)
    st.not_in_the_history(more, now + 61)
    assert not st.history(now)["complete"] and all(st.db.execute("SELECT 1 FROM minutes WHERE t=?", (t,)).fetchone() is None for t in more)
    # when the venue does return it, it is a candle again and the note goes
    st.put(flat(gone, gone + 60), "rest", now + 120)
    assert st.absent_in_the_longest_window(now) == [] and [r[0] for r in st.load(gone, gone + 60)] == [gone]
    st.close()


def test_a_run_never_spins_on_a_minute_it_has_given_up(tmp_path):
    """Not returned once, then sent twice as two different candles: the minute is given up, and the run ENDS. (It used
    to wait a second for it, for ever, without another look at any gate.)"""
    first, end = at(2027, 1, 1), at(2027, 1, 1, 2)
    record = backfill_demo.made_up_minutes(first, 1)
    bad = first + 1_800
    venue, clock = backfill_demo.Venue(record, miss_once=[bad], twice_always=[bad]), backfill_demo.Clock(NOW)
    st = store.MinuteStore(str(tmp_path / "m.db"))
    job = backfill.Fill(st, backfill.BackfillPermit("t", first, end, clock(), clock() + 3_600_000, 2_000, 100))
    slept = []

    def sleep(seconds):
        slept.append(seconds)
        assert len(slept) < 200, "the run does not end"
        clock.sleep(seconds)
    ended, why = backfill.drive(job, lambda: venue.answer(*job.request()), now_s=clock.now_s, sleep=sleep, pace_ms=2_000, closes_s=NOW + 3_600)
    assert (ended, why) == ("incomplete", "1 minute(s) whose rows could not be used are still missing") and job.left == {bad}
    assert venue.asked == [(first, end), (bad - 120, bad + 180), (bad - 120, bad + 180)] and clock.now_s() - NOW < 120
    assert [tuple(r) for r in st.db.execute("SELECT t, tries FROM absent")] == [(bad, 1)] and bad not in {r[0] for r in st.load(first, end)}
    st.close()


def test_a_run_that_waits_looks_at_its_gates_every_few_seconds(tmp_path, online):
    w = World(tmp_path, miss_once=[at(2027, 1, 1, 12)])           # one minute to ask for once more, sixty seconds on
    w.arm(w.preview(from_s=at(2027, 1, 1), until_s=at(2027, 1, 2), pace_ms=60_000))
    began, waits = w.clock.now_s(), []

    def sleep(seconds):
        waits.append(seconds)
        w.clock.sleep(seconds)
        if w.venue.requests == 5 and w.clock.now_s() - began >= 4 * 60 + 12 and not os.path.exists(w.stop):
            open(w.stop, "w").close()                              # the STOP switch, set while the run waits for the minute to be due
    rep = w.run(sleep=sleep)
    assert rep["ended"] == "refused" and "the STOP switch is set" in rep["why"] and rep["requests_sent"] == 5 == w.venue.requests
    assert max(waits) <= backfill.WAIT_SLICE_S and w.clock.now_s() - began <= 4 * 60 + 15      # seconds after the switch, not a minute
    os.remove(w.stop)
    rep = w.run()
    assert rep["ended"] == "complete" and at_minute(w.state, at(2027, 1, 1, 12)) is None and len(w.kept()) == 1440


def test_a_second_look_seconds_after_the_first_is_not_a_second_request(tmp_path):
    """With a second pass over the newest days, a minute the venue did not return was looked at again two seconds
    later, and those two looks used to make it absent. Now only a request a minute or more after the first counts."""
    first, end = at(2027, 1, 1), at(2027, 1, 1, 2)
    record = backfill_demo.made_up_minutes(first, 1)
    gone = first + 3_600
    del record[gone]
    venue, clock = backfill_demo.Venue(record), backfill_demo.Clock(NOW)
    st = store.MinuteStore(str(tmp_path / "m.db"))
    job = backfill.Fill(st, backfill.BackfillPermit("t", first, end, clock(), clock() + 3_600_000, 2_000, 100, 1))
    seen, on_answer = [], job.on_answer

    def watched(raw, now_s):
        did = on_answer(raw, now_s)
        seen.append((did["kind"], now_s - NOW, tuple(st.db.execute("SELECT tries, asked_s FROM absent WHERE t=?", (gone,)).fetchone())))
        return did
    job.on_answer = watched
    ended, why = backfill.drive(job, lambda: venue.answer(*job.request()), now_s=clock.now_s, sleep=clock.sleep, pace_ms=2_000, closes_s=NOW + 3_600)
    assert (ended, why) == ("complete", "")
    assert seen == [("fill", 0, (1, NOW)), ("check", 2, (1, NOW)), ("again", 60, (2, NOW + 60))]
    st.close()


def test_what_goes_wrong_under_a_run_is_said_in_its_report(tmp_path, online, monkeypatch):
    import http.client
    import sqlite3
    w = World(tmp_path)
    p = w.preview(days=3)
    w.arm(p)
    calls = {"n": 0}

    def cut_short(host, path, timeout):                          # not an OSError: it used to end the process with no report
        calls["n"] += 1
        if calls["n"] in (2, 3):
            raise http.client.IncompleteRead(b"[[")
        if calls["n"] == 4:
            return 200, b"[" * 200_000                           # brackets without end
        return w.venue.get(host, path, timeout)
    put, puts = store.MinuteStore._put, {"n": 0}

    def locked(self, rows, source, received_s):
        puts["n"] += 1
        if puts["n"] == 3:
            raise sqlite3.OperationalError("database is locked")
        return put(self, rows, source, received_s)
    monkeypatch.setattr(store.MinuteStore, "_put", locked)
    rep = w.run(get=cut_short)
    assert rep["ended"] == "failed" and rep["why"] == "an error that is not a failed request stopped the run (OperationalError: database is locked)"
    assert rep["requests_sent"] == 6 and rep["counts"]["requests_answered"] == 3 and rep["authorization_still_open"] is True
    assert len(w.kept()) == 2 * 299                              # the third answer was not stored in part: all of it or none
    with open(os.path.join(w.state, "backfill", p["run_id"] + ".json")) as fh:
        assert json.load(fh)["ended"] == "failed"
    rep = w.run()                                                # the owner looks, and starts it again
    assert rep["ended"] == "complete" and w.kept() == {t: v for t, v in w.record.items() if p["first_minute_s"] <= t < p["end_minute_s"]}


def test_an_answer_with_numbers_no_candle_has_is_counted_and_never_ends_the_reader():
    a = at(2027, 1, 1)
    raw = ('{"asked": [%d, %d], "candles": [[Infinity, 1, 2, 1, 2, 1], [-Infinity, 1, 2, 1, 2, 1], [NaN, 1, 2, 1, 2, 1], [%d, %s, 2, 1, 2, 1], '
           '[%d, true, true, true, true, 1], [%d, 1e999, 1e999, 1e999, 1e999, 1], {"0": %d}, [%d, 90000.0, 90020.0, 90005.0, 90010.0, 1.5]]}'
           % (a, a + 600, a, "9" * 400, a + 60, a + 120, a + 180, a + 240))
    x, y, rows, counts, unusable = store.read_answer(raw)
    assert rows == [[a + 240, 90000.0, 90020.0, 90005.0, 90010.0]] and unusable == {a + 120}
    assert counts["rows_that_cannot_be_read"] == 6 and counts["rows_with_prices_no_candle_can_have"] == 1
    for raw in ('{"asked": [1e999, 5], "candles": []}', '{"asked": [null, 5], "candles": []}', "[" * 200_000):
        with pytest.raises(ValueError):
            store.read_answer(raw)


def test_the_switch_is_the_boolean_true_and_a_run_reads_it_again_before_every_request(tmp_path, online, capsys):
    w = World(tmp_path / "state")
    p = w.preview(days=3)
    for not_true in ("true", 1, "false", None):
        with pytest.raises(backfill.BackfillBlocked, match="disabled in configuration"):
            w.arm(p, enabled=not_true)
    w.arm(p)
    cfg = tmp_path / "kt.toml"
    cfg.write_text(f'state_dir = "{w.state}"\nartifacts_dir = "{tmp_path / "artifacts"}"\n[backfill]\nenabled = true\n')
    assert cli._switch(str(cfg), "backfill", "enabled") is True

    def off(did):
        if w.venue.requests == 2:
            cfg.write_text(cfg.read_text().replace("enabled = true", "enabled = false"))
    rep = w.run(enabled=lambda: cli._switch(str(cfg), "backfill", "enabled"), on_request=off)       # as `kt backfill run` hands it
    assert rep["ended"] == "refused" and "disabled in configuration" in rep["why"] and rep["requests_sent"] == 2 == w.venue.requests
    cfg.write_text(cfg.read_text().replace("enabled = false", 'enabled = "true"'))                   # quoted: not a switch at all
    with pytest.raises(backfill.BackfillBlocked, match=r"the configuration could not be read \(ValueError\)"):
        w.run(enabled=lambda: cli._switch(str(cfg), "backfill", "enabled"))                          # a run does not begin on it
    assert cli.main(["--config", str(cfg), "backfill", "status"]) == 2
    assert "[backfill] enabled must be true or false, written without quotes; it is 'true'" in capsys.readouterr().err
    cfg.write_text(cfg.read_text().replace('enabled = "true"', "enabled = true"))

    def lose(did):
        if w.venue.requests == 4:
            os.remove(cfg)                                         # the file gone while a run is under way: nothing is switched on by its absence
    rep = w.run(enabled=lambda: cli._switch(str(cfg), "backfill", "enabled"), on_request=lose)
    assert rep["ended"] == "refused" and "the configuration could not be read (FileNotFoundError)" in rep["why"] and w.venue.requests == 4


def test_status_shows_an_armed_backfill(tmp_path, online, capsys):
    w = World(tmp_path / "state")
    cfg = tmp_path / "kt.toml"
    cfg.write_text(f'state_dir = "{w.state}"\nartifacts_dir = "{tmp_path / "artifacts"}"\n')

    def status() -> dict:
        assert cli.main(["--config", str(cfg), "status"]) == 0
        return json.loads(capsys.readouterr().out)
    st = status()
    assert st["candle_backfill_enabled_in_config"] is False and all(v["backfill_run"] is None for v in st["ledgers"].values())
    p = w.preview(days=3)
    w.arm(p)
    led = L.Ledger(os.path.join(w.state, "backfill.db"))
    permit = json.loads(led.get_meta("backfill_run"))
    for closes, shown in ((4 * 10**12, {"run_id": p["run_id"], "end_ts": 4 * 10**12, "can_send_orders": False}), (1, None)):
        led.set_meta("backfill_run", json.dumps(dict(permit, end_ts=closes)))       # `kt status` reads with the machine's own clock
        assert status()["ledgers"]["backfill.db"]["backfill_run"] == shown
    led.close()


def test_a_time_typed_with_an_offset_keeps_its_offset():
    assert cli._utc_ms("2027-01-01T00:00:00") == cli._utc_ms("2027-01-01T00:00:00+00:00") == cli._utc_ms("2027-01-01T00:00:00Z") == at(2027, 1, 1) * 1000
    assert cli._utc_ms("2026-12-31T19:00:00-05:00") == at(2027, 1, 1) * 1000 and cli._utc_ms("2027-01-01") == at(2027, 1, 1) * 1000


@pytest.mark.parametrize("closed", [(), ((60, 70),), ((60, 70), (140, 150)), ((60, 70), (140, 150), (200, 210))], ids=["none", "one", "two", "three"])
def test_the_second_look_at_the_newest_days_leaves_out_no_minute_between_two_closed_intervals(tmp_path, closed):
    """`--check-days 1`, with closed intervals given in minutes before the end of the range, all inside one request's width: every
    other minute of the day is asked for a second time, once, and none of an interval is."""
    end, first = NOW // 60 * 60, NOW // 60 * 60 - 2 * DAY
    spans = tuple(sorted(((end - b * 60) * 1000, (end - a * 60) * 1000) for a, b in closed))
    open_ = [t for t in range(first, end, 60) if not any(a <= t * 1000 < b for a, b in spans)]
    st, asked = store.MinuteStore(str(tmp_path / "spot-minutes.db")), []
    st.put([[t, 89_995.0, 90_005.0, 89_999.0, 90_000.0] for t in open_], "rest", end + 5)
    fill = backfill.Fill(st, types.SimpleNamespace(first_s=first, end_s=end, check_days=1), *([backfill.Around(spans)] if spans else []))
    for now in range(end + 7_200, end + 7_300, 2):
        fill.plan(now)
        if (want := fill.request()) is None:
            break
        asked += range(*want, 60)
        fill.on_answer(json.dumps({"asked": list(want), "candles": [[t, 89_995.0, 90_005.0, 89_999.0, 90_000.0, 1.5] for t in range(*want, 60)]}), now + 1)
    assert fill.done() and sorted(asked) == [t for t in open_ if t >= end - DAY]
    st.close()


def test_two_processes_on_one_record_never_act_on_what_the_other_has_since_changed(tmp_path):
    """The history mode and a live run can share the spot-minute record. A write takes the record's lock BEFORE it
    reads what is there, so the second writer waits and then sees the first one's rows."""
    import sqlite3
    path, t = str(tmp_path / "spot-minutes.db"), at(2027, 1, 1)
    one, two = store.MinuteStore(path), store.MinuteStore(path)
    two.db.execute("PRAGMA busy_timeout = 50")
    row = [t, 99.0, 101.0, 100.0, 100.5]
    with one._writing():                                         # the first is in the middle of a write
        assert one._put([row], "rest", NOW) == [row]
        for write in (lambda: two.put([row], "stream", NOW), lambda: two.revise([row], NOW), lambda: two.not_in_the_history([t + 60], NOW)):
            with pytest.raises(sqlite3.OperationalError, match="locked"):       # the second waits (here: fifty milliseconds), it does not read and go on
                write()
    assert two.put([[t, 99.0, 101.0, 100.0, 100.75]], "rest", NOW + 1) == []    # then it sees the first one's candle: no second row, no error
    assert one.load(t) == [row] and one.notes().get("second_copies_from_the_rest_that_differed") == "1"
    one.close()
    two.close()


def test_the_three_warm_up_dates_reported_to_the_owner_are_the_store_s_own(tmp_path):
    """The dates of OPS_HANDOFF_COMPARISON.md section 6, read from the engine's own arithmetic on made-up candles. With
    nothing of [7 December, 30 December) ever stored, the seven-day mean is first whole at the decision second
    2027-01-06T00:01:00Z (the minute before its first return is 2026-12-30T00:00Z), and the 63-day history is first
    complete on 2027-03-04: its first day is 2026-12-31 and the minute before that day is 2026-12-30T23:59Z."""
    st = store.MinuteStore(str(tmp_path / "dates.db"))
    first = at(2026, 12, 30)                                                  # the first minute this engine may hold
    with pytest.raises(guards.IsolationError):
        st.put(flat(first - 60, first), "rest", first)                       # 23:59 on 29 December: never stored
    st.put(flat(first, at(2027, 3, 4)), "rest", at(2027, 3, 4))
    week = lambda t: st.coverage(t)["seven_day_window_whole"]                 # noqa: E731
    assert not week(at(2027, 1, 6, 0, 0, 59))                                 # its first return would need 23:59 on 29 December
    assert week(at(2027, 1, 6, 0, 1, 0))
    for t in (at(2027, 1, 6, 0, 1), at(2027, 3, 3, 23, 59, 59)):
        h = st.history(t)
        assert not h["complete"] and h["complete_possible_from"] == "2027-03-04"
    assert st.history(at(2027, 3, 3, 12))["the_minute_before_the_first_day"] == "inside the protected window"
    h = st.history(at(2027, 3, 4))
    assert h["complete"] and (h["first_day"], h["last_day"], h["the_minute_before_the_first_day"]) == ("2026-12-31", "2027-03-03", "on hand")
    st.close()
