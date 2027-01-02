"""The Coinbase warm-up exception (`modes/warmup.py`): PROPOSED, NOT ADOPTED, disabled by default.

Every candle here is made up and the venue is a script (`backfill_demo.Venue`); nothing is fetched (conftest forbids
every socket). The tests that use the exception set `warmup.ADOPTED` for themselves (`adopted`): the build ships it
False, and the first test shows what that leaves in force."""
import json
import os
import shutil
from datetime import datetime, timezone

import pytest
from conftest import grant_all

from kalshi_trading import cli, guards
from kalshi_trading import ledger as L
from kalshi_trading.modes import backfill, backfill_demo, pilot, pilot_live, series, warmup
from kalshi_trading.strategy_a import live, store

DAY = 86_400
SAID = "Coinbase Exchange market data terms, read on 2 January 2027: public candles, for my own internal use"
ARCHIVED = "MADE UP FOR A TEST: the official evaluation of 30 December 2026 is complete and archived by research"
SCOPE = "MADE UP FOR A TEST: the venue's answer covers fresh BTC-USD one-minute candles of these dates for this use"


def at(*ymdhms) -> int:
    return int(datetime(*ymdhms, tzinfo=timezone.utc).timestamp())


NOW = at(2027, 1, 3, 12, 0, 30)          # made up: four days after the release
F = at(2027, 1, 4, 15, 0, 20)            # a hypothetical forward start, the next afternoon
W0, W1 = at(2026, 12, 7), at(2026, 12, 30)   # the protected window [W0, W1)


def flat(first_s: int, end_s: int) -> list:
    return [[t, 99.0, 101.0, 100.0, 100.5] for t in range(first_s, end_s, 60)]


THIS_BOOT, OTHER_BOOT = "11111111-2222-4333-8444-555555555555", "99999999-8888-4777-8666-555555555555"


@pytest.fixture
def adopted(monkeypatch, tmp_path_factory):
    """As if a reviewed change had adopted the exception. Every other gate still applies. The machine's boot is a
    made-up one, so that a test can reboot it or restore a snapshot onto another (`OTHER_BOOT`); its runtime record
    (/run, emptied at every boot) a folder apart from the state folder."""
    monkeypatch.setattr(warmup, "ADOPTED", True)
    monkeypatch.setattr(warmup, "boot_id", lambda: THIS_BOOT)
    run = tmp_path_factory.mktemp("run")
    os.chmod(run, 0o700)
    monkeypatch.setattr(warmup, "RUN_DIR", str(run))
    return run


@pytest.fixture
def online(monkeypatch):
    monkeypatch.delenv("KT_OFFLINE")


class World:
    """A state folder: a control ledger (released or not), a clock moved by hand, a made-up venue holding every minute
    from 6 to 30 December 2026 (the whole window and its edges) unless told otherwise."""

    def __init__(self, tmp_path, *, now=NOW, released=True, venue_from=at(2026, 12, 6), venue_days=25, record=None, **faults):
        self.state = str(tmp_path)
        os.makedirs(self.state, exist_ok=True)
        self.clock = backfill_demo.Clock(now)
        control = L.Ledger(os.path.join(self.state, "control.db"), clock=lambda: guards.EARLIEST_ACK_MS + 1)
        if released:
            guards.ack_release(control, guards.RELEASE_STATEMENT, "owner", read_completed_ms=guards.READ_SCHEDULED_MS, evidence="made up, in a test")
            grant_all(control)
        control.close()
        self.record = backfill_demo.made_up_minutes(venue_from, venue_days) if record is None else record
        self.venue = backfill_demo.Venue(self.record, **faults)
        self.spot, self.lifted, self.stop = (os.path.join(self.state, n) for n in ("spot-minutes.db", warmup.STORE, "STOP"))

    def control(self):
        return L.Ledger(os.path.join(self.state, "control.db"), clock=self.clock)

    def with_control(self, call, *args, **kw):
        c = self.control()
        try:
            return call(c, *args, **kw)
        finally:
            c.close()

    def approve(self, f=F):
        p = self.with_control(warmup.preview, forward_start_s=f, evaluation_archived=ARCHIVED, permission_scope=SCOPE)
        return self.with_control(warmup.approve, run_id=p["run_id"], approval=p["approval_phrase"])

    def _bf(self, call, **kw):
        control, led = self.control(), L.Ledger(os.path.join(self.state, "backfill.db"), clock=self.clock)
        try:
            return call(control, led, **kw)
        finally:
            control.close()
            led.close()

    def backfill(self, **kw):
        p = self._bf(lambda c, led, **k: backfill.preview(c, led, self.spot, **k), **{**dict(enabled=True, permission=SAID, warmup_exception=True), **kw})
        self._bf(backfill.arm, enabled=True, run_id=p["run_id"], approval=p["approval_phrase"])
        return p

    def run(self, **kw):
        return backfill.run(**{**dict(state_dir=self.state, enabled=True, stop_file=self.stop, get=self.venue.get, clock=self.clock, sleep=self.clock.sleep), **kw})

    def held(self, path=None) -> dict:
        st = store.MinuteStore(path or self.lifted, readonly=True)
        try:
            return {r[0]: r[1:] for r in st.load(0)}
        finally:
            st.close()

    def policy_parts(self, f=F):
        """The parts of the interval the owner's policy already lets this engine fetch, stored as that backfill would."""
        st = store.MinuteStore(self.spot)
        for r in warmup.interval(f)["fetched_under_the_existing_policy"]["ranges"]:
            st.put(flat(*r["range_s"]), "rest", NOW)
        st.close()


def forged(control, **change):
    """An approval written straight into the control ledger, digest and all: what `current` must still refuse."""
    iv = warmup.interval(F)
    rec = dict(run_id="warmup-forged", product=warmup.PRODUCT, venue=warmup.VENUE, granularity_s=60, source=warmup.SOURCE, forward_start_s=F,
               interval_first_s=iv["first_minute_s"], interval_end_s=iv["end_s"], first_s=W0, end_s=W1, minutes_expected=iv["minutes_expected"],
               minutes_held_under_the_exception=33_120, preview_hash="0" * 64, evaluation_archived_stated_by_the_owner=ARCHIVED,
               data_permission_scope_stated_by_the_owner=SCOPE, approved_ts=NOW * 1000)
    rec.update(change)
    rec["record_hash"] = warmup._hash(rec)
    control.set_meta(warmup.META, json.dumps(rec, sort_keys=True))
    return rec


# ------------------------------------------------------------------------------------------ the default: the owner's policy
def test_the_build_does_not_adopt_it_and_the_owners_policy_and_4_march_stay_in_force(tmp_path, capsys, monkeypatch):
    assert warmup.ADOPTED is False
    w = World(tmp_path)
    w.policy_parts()
    c = w.control()
    try:
        with pytest.raises(warmup.WarmupBlocked, match="not adopted in this build"):
            warmup.preview(c, forward_start_s=F, evaluation_archived=ARCHIVED, permission_scope=SCOPE)
        forged(c)                                                     # even a well-formed approval on record changes nothing
        assert warmup.current(c) is None and warmup.why_not(c) == "not adopted in this build: the owner's date policy is in force"
        monkeypatch.delenv("KT_OFFLINE")                              # offline refuses first; online it is the exception that refuses
        with pytest.raises(backfill.BackfillBlocked, match="no warm-up exception is in force .not adopted"):
            led = L.Ledger(os.path.join(w.state, "backfill.db"), clock=w.clock)
            try:
                backfill.preview(c, led, w.spot, enabled=True, permission=SAID, warmup_exception=True)
            finally:
                led.close()
    finally:
        c.close()
        monkeypatch.setenv("KT_OFFLINE", "1")
    assert warmup.for_process(w.state, F + 10 * DAY) is None
    st = store.MinuteStore(w.spot)
    with pytest.raises(guards.IsolationError, match="inside the protected December 2026 window"):
        st.put(flat(at(2026, 12, 15), at(2026, 12, 15, 0, 1)), "rest", NOW)
    h = st.history(F)
    assert not h["complete"] and h["days_inside_the_protected_window"] == 23 and h["complete_possible_from"] == "2027-03-04"
    assert "days_held_under_the_warm_up_exception" not in h       # the policy's own report, as it always was
    st.close()
    ev = backfill.history_evidence(w.state, F)
    assert "first unbroken on 2027-03-04" in ev["blockers"][0]
    assert backfill.status(w.state, F)["warm_up_exception"] == dict(adopted_in_this_build=False, in_force=False,
                                                                     why_not="not adopted in this build: the owner's date policy is in force")
    assert not os.path.exists(w.lifted)
    # the operator's commands: the arithmetic works, everything else is refused
    cfg = tmp_path / "kt.toml"
    cfg.write_text(f'state_dir = "{w.state}"\nartifacts_dir = "{tmp_path / "artifacts"}"\n[backfill]\nenabled = true\n')
    assert cli.main(["--config", str(cfg), "warmup", "plan", "--forward-start", "2027-01-04T15:00:20"]) == 0
    out = capsys.readouterr().out
    assert '"minutes_expected": 91621' in out and "NOT adopted in this build" in out
    assert cli.main(["--config", str(cfg), "warmup", "preview", "--forward-start", "2027-01-04T15:00", "--evaluation-archived", ARCHIVED,
                     "--permission-scope", SCOPE]) == 2
    assert "not adopted in this build" in capsys.readouterr().err
    assert cli.main(["--config", str(cfg), "warmup", "status"]) == 0
    assert "adopted in this build: NO" in capsys.readouterr().out
    assert cli.main(["--config", str(cfg), "backfill", "preview", "--permission", SAID, "--warmup-exception", "--since", "2026-12-07T00:00"]) == 2
    assert "no range is named" in capsys.readouterr().err


# ------------------------------------------------------------------------------------------ the interval
def test_the_interval_is_63_complete_days_the_minute_before_them_and_the_completed_minutes_of_the_start_day():
    iv = warmup.interval(F)                                           # 2027-01-04T15:00:20Z
    assert (iv["first_minute"], iv["last_minute"], iv["minutes_expected"]) == ("2026-11-01T23:59Z", "2027-01-04T14:59Z", 91_621)
    assert iv["made_of"] == dict(the_minute_before_the_63_days=1, complete_utc_days=63, minutes_of_those_days=90_720,
                                 completed_minutes_of_the_forward_starts_own_day=900)
    held = iv["held_under_the_exception"]
    assert (held["first_minute"], held["last_minute"], held["range_s"], held["minutes"], held["requests_expected"]) == \
        ("2026-12-07T00:00Z", "2026-12-29T23:59Z", [W0, W1], 33_120, 111)
    assert [r["range_s"] for r in iv["fetched_under_the_existing_policy"]["ranges"]] == [[at(2026, 11, 1, 23, 59), W0], [W1, at(2027, 1, 4, 15)]]
    assert iv["fetched_under_the_existing_policy"]["minutes"] == 50_401 + 8_100 and 33_120 + 50_401 + 8_100 == 91_621
    for f in (at(2027, 1, 4, 15, 0, 0), at(2027, 1, 4, 15, 0, 59)):       # only COMPLETED minutes: the end is the start's minute
        assert warmup.interval(f)["end_s"] == at(2027, 1, 4, 15)
    later = warmup.interval(at(2027, 2, 20))                            # a later start needs less of the window
    assert later["held_under_the_exception"]["range_s"] == [at(2026, 12, 18, 23, 59), W1] and later["held_under_the_exception"]["minutes"] == 15_841
    assert later["minutes_expected"] == 1 + 63 * 1440 and later["fetched_under_the_existing_policy"]["ranges"][0]["range_s"] == [W1, at(2027, 2, 20)]
    edge = warmup.interval(at(2027, 2, 8, 12))                          # its 63 days begin on the window's first day
    assert edge["held_under_the_exception"]["minutes"] == 33_120 and edge["fetched_under_the_existing_policy"]["ranges"][0]["minutes"] == 1
    assert warmup.interval(at(2027, 3, 3, 23, 59, 59))["held_under_the_exception"]["minutes"] == 1     # 23:59 on 29 December only
    with pytest.raises(warmup.WarmupBlocked, match="not needed"):
        warmup.interval(at(2027, 3, 4))                                  # the policy alone gives the whole history from then
    with pytest.raises(warmup.WarmupBlocked, match="after the official read"):
        warmup.interval(at(2026, 12, 29, 23, 59, 59))
    assert warmup.NOT_NEEDED_FROM_S == at(2027, 3, 4) and warmup.WINDOW_FIRST_S == W0 and warmup.WINDOW_END_S == W1


# ------------------------------------------------------------------------------------------ the owner's approval
def test_the_approval_takes_the_release_both_statements_a_start_ahead_and_the_exact_phrase_once(tmp_path, adopted):
    with pytest.raises(guards.NotReleased):
        World(tmp_path / "sealed", released=False).approve()
    w = World(tmp_path)
    c = w.control()
    try:
        for kw, why in ((dict(evaluation_archived="archived"), "evaluation-archived"), (dict(permission_scope="ok"), "permission-scope"),
                        (dict(forward_start_s=NOW - 60), "the forward start has passed"), (dict(forward_start_s=NOW + 8 * DAY), "at most 7 days ahead")):
            with pytest.raises(warmup.WarmupBlocked, match=why):
                warmup.preview(c, **{**dict(forward_start_s=F, evaluation_archived=ARCHIVED, permission_scope=SCOPE), **kw})
        p = warmup.preview(c, forward_start_s=F, evaluation_archived=ARCHIVED, permission_scope=SCOPE)
        assert p["interval"]["minutes_expected"] == 91_621 and p["can_send_orders"] is False and "never" not in p["approval_phrase"]
        assert warmup.current(c) is None                                  # a preview approves nothing
        with pytest.raises(warmup.WarmupBlocked, match="does not match this exact preview"):
            warmup.approve(c, run_id=p["run_id"], approval=p["approval_phrase"] + "0")
        w.clock.sleep(301)
        with pytest.raises(warmup.WarmupBlocked, match="expired"):
            warmup.approve(c, run_id=p["run_id"], approval=p["approval_phrase"])
        p = warmup.preview(c, forward_start_s=F, evaluation_archived=ARCHIVED, permission_scope=SCOPE)
        lift = warmup.approve(c, run_id=p["run_id"], approval=p["approval_phrase"])
        assert (lift.forward_start_s, lift.first_s, lift.end_s) == (F, W0, W1) and warmup.current(c) == lift
        with pytest.raises(warmup.WarmupBlocked):
            warmup.approve(c, run_id=p["run_id"], approval=p["approval_phrase"])          # once
        with pytest.raises(warmup.WarmupBlocked, match="already approved"):
            warmup.preview(c, forward_start_s=F, evaluation_archived=ARCHIVED, permission_scope=SCOPE)
        assert warmup.revoke(c, "a test") == lift.run_id and warmup.current(c) is None and "was revoked" in warmup.why_not(c)
        assert warmup.revoke(c, "again") is None
        # a start that passes between preview and approval is refused: never a look back
        p = warmup.preview(c, forward_start_s=w.clock.now_s() + 120, evaluation_archived=ARCHIVED, permission_scope=SCOPE)
        w.clock.sleep(200)
        with pytest.raises(warmup.WarmupBlocked, match="the forward start has passed"):
            warmup.approve(c, run_id=p["run_id"], approval=p["approval_phrase"])
        # a record changed after approval, or written for anything else, is not in force
        for change, why in ((dict(first_s=W0 - DAY), "not the one its forward start needs"), (dict(product="ETH-USD"), "another product"),
                            (dict(venue="Kraken"), "another product, venue or source"), (dict(source="research_recordings"), "another product, venue or source")):
            forged(c, **change)
            assert warmup.current(c) is None and why in warmup.why_not(c)
        rec = forged(c)
        c.set_meta(warmup.META, json.dumps(dict(rec, end_s=W1 + 60), sort_keys=True))          # digest no longer matches
        assert warmup.current(c) is None and "its own digest" in warmup.why_not(c)
    finally:
        c.close()


def test_its_record_holds_the_approved_minutes_of_the_window_and_nothing_else(tmp_path, adopted):
    w = World(tmp_path, now=at(2027, 2, 19, 12))
    lift = w.approve(at(2027, 2, 20))                                   # holds [18 Dec 23:59, 30 Dec)
    st = warmup.open_record(w.lifted, lift)
    try:
        assert st.put(flat(at(2026, 12, 18, 23, 59), at(2026, 12, 19)), "rest", NOW) == [[at(2026, 12, 18, 23, 59), 99.0, 101.0, 100.0, 100.5]]
        for rows, why in ((flat(at(2026, 12, 10), at(2026, 12, 10, 0, 1)), "not one the warm-up exception"),       # inside the window, outside the approval
                          (flat(W1, W1 + 60), "not one the warm-up exception"),                                        # outside the window
                          (flat(at(2026, 11, 20), at(2026, 11, 20, 0, 1)), "not one the warm-up exception")):
            with pytest.raises(guards.IsolationError, match=why):
                st.put(rows, "rest", NOW)
        with pytest.raises(guards.IsolationError, match="only the venue's own candle history"):
            st.put(flat(at(2026, 12, 20), at(2026, 12, 20, 0, 1)), "stream", NOW)                     # no other origin, no file, no stream
    finally:
        st.close()
    with pytest.raises(warmup.WarmupBlocked, match="kept in warmup-exception.db only"):
        warmup.open_record(os.path.join(w.state, "spot-minutes.db"), lift)
    main = store.MinuteStore(w.spot)
    with pytest.raises(guards.IsolationError, match="inside the protected December 2026 window"):
        main.put(flat(at(2026, 12, 20), at(2026, 12, 20, 0, 1)), "rest", NOW)            # the ordinary record never holds one
    main.close()
    c = w.control()
    try:
        warmup.revoke(c, "a new start")
    finally:
        c.close()
    other = w.approve(at(2027, 2, 21))                                  # holds [19 Dec 23:59, 30 Dec): a part of the first
    with pytest.raises(warmup.WarmupBlocked, match="made under another approval"):
        warmup.open_record(w.lifted, other)                                  # never reused or widened for another approval
    assert w.held() == {at(2026, 12, 18, 23, 59): [99.0, 101.0, 100.0, 100.5]}
    # the status commands say so, and the pilot's history gate is blocked by it rather than reading it
    st = warmup.status(w.state, at(2027, 2, 21))
    assert st["in_force"] and "made under another approval" in st["record_refused"] and "REFUSED" in warmup.render(st)
    store.MinuteStore(w.spot).close()
    assert "made under another approval" in backfill.status(w.state, at(2027, 2, 21))["warm_up_exception_record_refused"]
    assert "made under another approval" in backfill.history_evidence(w.state, at(2027, 2, 21))["blockers"][0]


# ------------------------------------------------------------------------------------------ fetching under it
def test_its_backfill_asks_only_for_the_window_minutes_it_holds_and_keeps_them_in_its_own_record(tmp_path, adopted, online):
    w = World(tmp_path)
    w.approve()
    with pytest.raises(backfill.BackfillBlocked, match="no range is named"):
        w._bf(lambda c, led, **k: backfill.preview(c, led, w.spot, **k), enabled=True, permission=SAID, warmup_exception=True, from_s=W0)
    p = w.backfill()
    assert p["ranges_asked"] == [[W0, W1]] and p["warm_up_exception"]["minutes"] == 33_120 and p["requests_expected"] == 111
    assert p["warm_up_exception"]["held_in"] == warmup.STORE and p["can_send_orders"] is False
    rep = w.run()
    assert rep["ended"] == "complete" and rep["warm_up_exception"] and rep["requests_sent"] == w.venue.requests == 111
    assert all(W0 <= a < b <= W1 and 0 < (b - a) // 60 <= 299 for a, b in w.venue.asked)
    held = w.held()
    assert held == {t: v for t, v in w.record.items() if W0 <= t < W1} and len(held) == 33_120
    assert not os.path.exists(w.spot) or not w.held(w.spot)                # nothing of the window in the ordinary record
    c = rep["counts"]
    assert c["rows_of_the_protected_window"] == 0 and c["rows_outside_what_was_asked"] > 0 and c["minutes_stored"] == 33_120
    control = L.Ledger(os.path.join(w.state, "control.db"), readonly=True)
    try:
        ex = [dict(r) for r in control.exposures()]
    finally:
        control.close()
    assert [(e["start_ts"], e["end_ts"]) for e in ex] == [(W0 * 1000, W1 * 1000)] and "under the warm-up exception" in ex[0]["scope"]


def test_a_closed_interval_on_record_anywhere_in_its_range_ends_it_at_the_preview(tmp_path, adopted, online, this_boot):
    """Its range is asked for whole or not at all: no preview is made, and nothing is left to approve."""
    w = this_boot.from_before(lambda: World(tmp_path))
    w.with_control(this_boot.give, "history", closed=[((W1 - 60) * 1000, (W1 + 3600) * 1000)])
    w.approve()
    with pytest.raises(backfill.BackfillBlocked, match="the minutes that the exception's forward start needs touch a closed interval on record: nothing can be asked"):
        w.backfill()
    assert w._bf(lambda c, led: led.db.execute("SELECT count(*) FROM authorizations").fetchone()[0]) == 0 and w.venue.requests == 0


@pytest.mark.parametrize("reading", backfill_demo.Venue.READINGS)
def test_its_requests_end_where_the_window_ends_however_the_venue_reads_the_end_and_partial_answers_change_nothing(tmp_path, adopted, online, reading):
    from urllib.parse import parse_qs, urlsplit
    bad, off, short = at(2026, 12, 11, 8, 0), at(2026, 12, 14, 9, 30), [at(2026, 12, 20, 3, m) for m in range(0, 40, 3)]
    w = World(tmp_path, reading=reading, bad_once=[bad], off_minute=[off], miss_once=short)     # an answer with a bad row, an odd row, a dozen left out
    w.approve()
    w.backfill()
    rep = w.run()
    assert rep["ended"] == "complete"
    for path in w.venue.paths:
        q = parse_qs(urlsplit(path).query)
        first, last = (int(datetime.strptime(q[k][0], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).timestamp()) for k in ("start", "end"))
        assert W0 <= first and last < W1 and first % 60 == 0 and last % 60 == 59      # whole minutes of the window, never past its end
    assert any(path.endswith("&end=2026-12-29T23:59:59Z") for path in w.venue.paths)
    assert w.held() == {t: v for t, v in w.record.items() if W0 <= t < W1}               # the same record under every reading
    assert not os.path.exists(w.spot) or not w.held(w.spot)
    c = rep["counts"]
    # what came along from before W0 (three candles of 6 December), and the candle of 30 December 00:00 if this venue
    # sends it: outside what the exception holds, dropped and counted, never stored anywhere
    assert c["rows_outside_what_was_asked"] >= 3 and c["rows_of_the_protected_window"] == 0
    assert c["rows_with_prices_no_candle_can_have"] == 1 and c["rows_not_on_a_whole_minute"] == 1 and c["minutes_noted_as_not_returned"] == len(short)


def test_every_request_checks_that_the_exception_is_still_in_force(tmp_path, adopted, online, monkeypatch):
    w = World(tmp_path)
    w.approve()
    w.backfill()

    def revoke_after_three(did):
        if w.venue.requests == 3:
            c = w.control()
            try:
                warmup.revoke(c, "stopped by the owner")
            finally:
                c.close()
    rep = w.run(on_request=revoke_after_three)
    assert rep["ended"] == "refused" and "not in force" in rep["why"] and rep["requests_sent"] == 3 == w.venue.requests
    w2 = World(tmp_path / "two")
    w2.approve()
    w2.backfill()
    rep = w2.run(on_request=lambda did: monkeypatch.setattr(warmup, "ADOPTED", False) if w2.venue.requests == 2 else None)
    assert rep["ended"] == "refused" and "not adopted" in rep["why"] and w2.venue.requests == 2
    with pytest.raises(backfill.BackfillBlocked, match="not in force"):
        w2.run()                                                          # and nothing starts again under it


def test_gaps_duplicates_revisions_and_a_failed_request_are_handled_as_everywhere(tmp_path, adopted, online):
    gap, dup, two, rev = at(2026, 12, 29, 23, 0), at(2026, 12, 28, 6, 0), at(2026, 12, 27, 6, 0), at(2026, 12, 29, 12, 0)
    w = World(tmp_path, miss_once=[gap], repeat=[dup], twice_once=[two], fail=[4],
              later={rev: [1.0, 3.0, 2.0, 2.5]})
    w.approve()
    w.backfill(check_days=1)
    rep = w.run()
    c = rep["counts"]
    assert rep["ended"] == "complete"
    held = w.held()
    assert held[gap] == w.record[gap] and held[dup] == w.record[dup] and held[two] == w.record[two]     # asked again, never filled
    assert held[rev] == [1.0, 3.0, 2.0, 2.5] and c["candles_the_venue_revised"] == 1                    # the later copy is handed
    st = warmup.open_record(w.lifted, w.with_control(warmup.current), readonly=True)
    try:
        assert [r["t"] for r in st.revisions()] == [rev] and st.missing(W0, W1) == []
    finally:
        st.close()
    assert c["rows_repeated_in_an_answer"] == 1 and c["minutes_with_two_different_candles_in_one_answer"] == 1
    assert (c["candles_asked_a_second_time"], c["candles_confirmed"], c["minutes_noted_as_not_returned"]) == (1440, 1439, 1)
    # 111 to fill, the gap and the two-copy minute asked once more, the failed request asked again, 5 for the day checked
    assert rep["requests_sent"] == w.venue.requests == 111 + 2 + 1 + 5 and c["requests_answered"] == w.venue.requests - 1


def test_a_run_that_fails_loses_nothing_and_a_new_authorization_goes_on_from_its_record(tmp_path, adopted, online):
    w = World(tmp_path, fail=range(30, 36))                               # five failures in a row end the first run
    w.approve()
    w.backfill()
    rep = w.run()
    assert rep["ended"] == "failed" and rep["counts"]["minutes_stored"] == 29 * 299 and rep["authorization_still_open"]
    kept = w.held()
    w.venue.fail = set()
    with pytest.raises(backfill.BackfillBlocked, match="already authorized"):
        w.backfill()                                                      # one at a time: the open one is ended first, as `kt disarm` does
    w._bf(lambda c, led: backfill.end(led, "the run failed"))
    p = w.backfill()
    assert p["minutes_missing_from_the_record"] == 33_120 - len(kept) and p["requests_expected"] == 111 - 29
    rep = w.run()
    assert rep["ended"] == "complete" and rep["counts"]["minutes_stored"] == 33_120 - len(kept)
    assert w.held() == {t: v for t, v in w.record.items() if W0 <= t < W1}


# ------------------------------------------------------------------------------------------ readiness
def demo(tmp_path, **faults):
    """The interval of F on hand: the policy's parts stored as its backfill would, the window's part fetched under the
    exception from the made-up venue."""
    w = World(tmp_path, **faults)
    w.policy_parts()
    w.approve()
    w.backfill()
    return w, w.run()


def test_a_hypothetical_earlier_start_on_made_up_minutes(tmp_path, adopted, online, monkeypatch):
    """With the exception, the whole history the frozen clock reads is on hand at a forward start on 4 January 2027,
    and a process started then is handed exactly the interval's minutes; without it, 4 March 2027 stays the first day."""
    w, rep = demo(tmp_path)
    assert rep["ended"] == "complete"
    ev = backfill.history_evidence(w.state, F)
    assert ev["blockers"] == [] and ev["history"]["complete"] and ev["history"]["days_held_under_the_warm_up_exception"] == 23
    assert ev["history"]["first_day"] == "2026-11-02" and ev["history"]["the_minute_before_the_first_day"] == "on hand"
    assert "first unbroken on 2027-03-04" in backfill.history_evidence(w.state, F - 1)["blockers"][0]    # before its start: the policy's view
    got = []

    class Core:
        def on_event(self, ev):
            got.extend(ev["rows"])
    lifted = warmup.for_process(w.state, F)
    main = store.MinuteStore(w.spot, readonly=True)
    try:
        assert series.reload_minutes(Core(), main, F, lifted=lifted) == warmup.interval(F)["minutes_expected"] == 91_621
        assert main.coverage(F, lifted=lifted)["seven_day_window_whole"] and not main.coverage(F)["seven_day_window_whole"]
        with pytest.raises(warmup.WarmupBlocked, match="at or after its forward start"):
            warmup.hand_over_rows(main, lifted, main.load_from(F), F // 60 * 60, F - 1)
    finally:
        lifted.close()
        main.close()
    ts = [r[0] for r in got]
    assert ts == list(range(at(2026, 11, 1, 23, 59), at(2027, 1, 4, 15), 60))         # every minute once, in order: nothing filled
    assert warmup.for_process(w.state, F - 1) is None
    s = warmup.status(w.state, F)
    assert s["in_force"] and s["at_the_forward_start"]["complete"] and s["record"] == dict(minutes_held=33_120, minutes_the_venue_has_no_candle_for=0,
                                                                                         minutes_missing=0, of=33_120)
    monkeypatch.setattr(warmup, "ADOPTED", False)                                           # the build as shipped: the same files
    h = backfill.history_evidence(w.state, F)
    assert not h["history"]["complete"] and "first unbroken on 2027-03-04" in h["blockers"][0]


def test_one_missing_required_minute_is_never_made_ready_by_the_downloads_tolerances(tmp_path, adopted, online):
    hole = at(2026, 12, 20, 12, 34)
    w = World(tmp_path, record={t: v for t, v in backfill_demo.made_up_minutes(at(2026, 12, 6), 25).items() if t != hole})
    w.policy_parts()
    w.approve()
    w.backfill()
    asked = []

    def get(host, path, timeout):
        status, body = w.venue.get(host, path, timeout)
        a, b = w.venue.asked[-1]
        if a <= hole < b:
            asked.append((a, b))
            if len(asked) == 2:
                return 200, b"[]"                     # the second request for it answers with nothing: that confirms nothing
        return status, body
    rep = w.run(get=get)
    assert rep["ended"] == "incomplete" and rep["minutes_not_confirmed_as_absent"] == [hole] and len(asked) == 2
    assert asked[1] == (hole - 120, hole + 180)                           # asked once more with two minutes on each side, as everywhere
    ev = backfill.history_evidence(w.state, F)
    assert not ev["history"]["complete"] and ev["history"]["minutes_missing"] == 1 and "lack 1 minute(s)" in ev["blockers"][0]
    assert hole not in w.held()
    # the same minute confirmed as one the venue has no candle for: an empty row to the rule, accepted in a day, and the
    # seven-day mean still has no value while it is in the window
    w2 = World(tmp_path / "confirmed", record={t: v for t, v in backfill_demo.made_up_minutes(at(2026, 12, 6), 25).items() if t != at(2026, 12, 29, 12)})
    w2.policy_parts()
    w2.approve()
    w2.backfill()
    assert w2.run()["ended"] == "complete"
    ev = backfill.history_evidence(w2.state, F)
    assert ev["history"]["complete"] and len(ev["blockers"]) == 1 and "have no candle at the venue" in ev["blockers"][0]
    assert ev["history"]["minutes_the_venue_has_no_candle_for"] == 1 and at(2026, 12, 29, 12) not in w2.held()


def test_a_valid_warm_up_is_not_readiness_of_the_options_input_the_ladder_the_release_or_the_pilot(tmp_path, adopted, online):
    w, rep = demo(tmp_path)
    assert rep["ended"] == "complete"
    ev = pilot_live.evidence(w.state, F)
    assert ev["gate_kw"]["history_blockers"] == []                    # the history gate is met; nothing else follows from it
    c = L.Ledger(os.path.join(w.state, "control.db"), readonly=True)
    try:
        blockers = pilot.gates(c, str(tmp_path / "artifacts"), account_reconciled=True, **ev["gate_kw"])
    finally:
        c.close()
    assert blockers and not any("whole days the frozen clock reads" in b for b in blockers)
    s = warmup.status(w.state, F)
    assert {"the options input", "the hourly ladder", "parity", "the owner's permissions"} <= set(s["not_decided_by_the_warm_up"])
    text = warmup.render(s)
    assert "NOT decided by the warm-up" in text and "can never send an order" in text
    for price in {str(v[3]) for v in w.record.values()}:                     # counts and dates only: no price is shown
        assert price not in text and price not in json.dumps(s)


# ------------------------------------------------------------------------------------------ everything else stays as it was
def test_every_other_guard_of_the_protected_window_is_unchanged_while_the_exception_is_in_force(tmp_path, adopted, online):
    w = World(tmp_path)
    lift = w.approve()
    assert w.with_control(warmup.current) == lift
    with pytest.raises(guards.IsolationError):
        guards.assert_ts_allowed(at(2026, 12, 15) * 1000)
    with pytest.raises(guards.IsolationError):
        guards.assert_ticker_allowed("KXBTC15M-26DEC151215-15")
    raw = json.dumps({"asked": [W0, W0 + 120], "candles": [[W0, 1.0, 2.0, 1.5, 1.6, 1.0], [W0 + 60, 1.0, 2.0, 1.5, 1.6, 1.0]]})
    assert store.read_answer(raw)[2] == [] and store.read_answer(raw)[3]["rows_of_the_protected_window"] == 2     # the ordinary reader
    assert [r[0] for r in store.read_answer(raw, lift)[2]] == [W0, W0 + 60]                                       # only the exception's own
    fetch = live.candle_fetch(os.path.join(w.state, "control.db"), lambda: (W0, W0 + 120), earliest_s=0, get=w.venue.get)
    with pytest.raises(guards.IsolationError, match="touches the protected window"):
        fetch()                                                           # any other candle request: refused as before
    fetch = live.candle_fetch(os.path.join(w.state, "control.db"), lambda: (W1 - 60, W1 + 60), earliest_s=0, get=w.venue.get, held=lift)
    with pytest.raises(guards.IsolationError, match="not wholly among the minutes"):
        fetch()                                                           # and under it, nothing beyond what it holds
    assert w.venue.requests == 0
    st = store.MinuteStore(w.spot)
    try:
        with pytest.raises(guards.IsolationError):
            st.put(flat(W0, W0 + 60), "rest", NOW)
        assert st.history(F)["days_inside_the_protected_window"] == 23      # read without the exception's record: the policy's view
    finally:
        st.close()


def test_disarm_ends_a_run_under_it_revokes_an_unused_preview_and_leaves_its_record_alone(tmp_path, adopted, online, capsys):
    w = World(tmp_path)
    w.approve()
    w.backfill()
    w.run(on_request=lambda did: open(w.stop, "w").close() if w.venue.requests == 2 else None)     # STOP set mid-run
    c = w.control()
    try:
        unused = warmup.revoke(c, "to preview anew") and warmup.preview(c, forward_start_s=F + 3600, evaluation_archived=ARCHIVED, permission_scope=SCOPE)
    finally:
        c.close()
    os.remove(w.stop)
    cfg = tmp_path / "kt.toml"
    cfg.write_text(f'state_dir = "{w.state}"\nartifacts_dir = "{tmp_path / "artifacts"}"\n')
    assert cli.main(["--config", str(cfg), "disarm"]) == 0
    out = capsys.readouterr().out
    assert "warmup-exception.db: not a ledger, left alone" in out and "candle backfill" in out and "ended" in out
    c = w.control()
    try:
        with pytest.raises(warmup.WarmupBlocked, match="revoked"):
            warmup.approve(c, run_id=unused["run_id"], approval=unused["approval_phrase"])
    finally:
        c.close()
    assert len(w.held()) == 2 * 299                                         # what it had fetched is kept, read by nothing while not in force


# ------------------------------------------------------------------------------------------ edges checked on 22 December 2026
def handed(w, now_s, *, starting=False):
    """The minutes a strategy process started at `now_s` is handed (`series.reload_minutes`), by their times. With
    `starting`, as the run itself asks (`series.live_run`): its use of the exception is put on record first."""
    got = []

    class Core:
        def on_event(self, ev):
            got.extend(r[0] for r in ev["rows"])
    lifted = warmup.for_process(w.state, now_s, starting=starting)
    main = store.MinuteStore(w.spot, readonly=True)
    try:
        series.reload_minutes(Core(), main, now_s, lifted=lifted)
    finally:
        main.close()
        if lifted is not None:
            lifted.close()
    return got


def test_the_newest_completed_minute_is_never_asked_for_before_it_has_ended(tmp_path, adopted, online):
    """The interval ends with the last minute COMPLETED by the start, never the one the start falls in. No path asks
    for a minute before it has ended: the live run's own warm-up asks SETTLE_S (5 s) after its end at the earliest,
    `kt backfill` an hour after, and the exception's own backfill an hour after the window's last minute."""
    base = at(2027, 1, 4, 15)
    for f in (base, base + 2, base + 4, base + 5, base + 6, base + 30, base + 59):
        iv = warmup.interval(f)
        assert iv["end_s"] == base <= f and iv["last_minute"] == "2027-01-04T14:59Z", f
    # the live run's own warm-up (`store.Backfill`), every earlier minute on hand: 14:59 is asked for from 15:00:05 on
    st = store.MinuteStore(str(tmp_path / "spot-minutes.db"))
    try:
        st.put(flat(base - 3600, base - 60), "rest", base)
        bf = store.Backfill(st, type("Hub", (), {"on_slow": lambda *a, **k: None})(), earliest_s=base - 3600)
        for now in (base - 30, base - 1, base, base + 1, base + 4):
            bf.plan(now)
            assert bf.request() is None, now
        bf.plan(base + store.Backfill.SETTLE_S)
        assert bf.request() == (base - 60, base)
    finally:
        st.close()
    # `kt backfill`, under the owner's policy: only minutes that ended an hour or more ago
    with pytest.raises(backfill.BackfillBlocked, match="ended 3600 s ago or more"):
        backfill.plan(str(tmp_path / "spot-minutes.db"), base + 3599, until_s=base)
    assert backfill.plan(str(tmp_path / "spot-minutes.db"), base + 3600, until_s=base)["end_minute_s"] == base
    # the exception's own backfill: its newest minute is 29 December 23:59, asked for from 30 December 01:00 on
    w = World(tmp_path / "w", now=W1 + 1800)
    lift = w.approve(W1 + 7200)
    with pytest.raises(backfill.BackfillBlocked, match="ended 3600 s ago or more"):
        w.backfill()
    with pytest.raises(backfill.BackfillBlocked, match="ended 3600 s ago or more"):
        backfill.plan(w.lifted, W1 + 3599, lift=lift)
    assert backfill.plan(w.lifted, W1 + 3600, lift=lift)["ranges_asked"] == [[W0, W1]]
    assert w.venue.requests == 0


def test_a_forward_start_at_utc_midnight_and_the_second_before_it(tmp_path, adopted, online):
    mid = at(2027, 1, 5)
    iv = warmup.interval(mid)
    assert (iv["first_minute"], iv["last_minute"], iv["minutes_expected"]) == ("2026-11-02T23:59Z", "2027-01-04T23:59Z", 1 + 63 * 1440)
    assert iv["made_of"]["completed_minutes_of_the_forward_starts_own_day"] == 0
    assert [r["range_s"] for r in iv["fetched_under_the_existing_policy"]["ranges"]] == [[at(2026, 11, 2, 23, 59), W0], [W1, mid]]
    before = warmup.interval(mid - 1)                     # 23:59:59: the 63 days before 4 January, and 1,439 minutes of it
    assert (before["first_minute"], before["last_minute"], before["minutes_expected"]) == ("2026-11-01T23:59Z", "2027-01-04T23:58Z", 1 + 63 * 1440 + 1439)
    w = World(tmp_path)
    w.policy_parts(mid)
    w.approve(mid)
    w.backfill()
    assert w.run()["ended"] == "complete"
    assert warmup.for_process(w.state, mid - 1) is None and "first unbroken on 2027-03-04" in backfill.history_evidence(w.state, mid - 1)["blockers"][0]
    ev = backfill.history_evidence(w.state, mid)
    assert ev["blockers"] == [] and ev["history"]["complete"]
    assert (ev["history"]["first_day"], ev["history"]["last_day"], ev["history"]["the_minute_before_the_first_day"]) == ("2026-11-03", "2027-01-04", "on hand")
    assert handed(w, mid) == list(range(at(2026, 11, 2, 23, 59), mid, 60))   # exactly the interval, every minute once


def test_a_delayed_start_is_handed_only_what_its_own_start_needs(tmp_path, adopted, online):
    """A start later than the approved one works, within the 15 minutes an unused approval lasts, and is handed the
    minimum ITS start needs. Later the same day: the same minutes of the window, and the completed minutes since,
    fetched under the owner's policy. On a later UTC day: fewer minutes of the window; the older ones the record holds
    are not handed over. Two hours late, with no start under it, the approval has lapsed: nothing of the window."""
    w = World(tmp_path / "same-day")
    late = F + 14 * 60                                     # 15:14:20 on 4 January, fourteen minutes late
    w.policy_parts(F + 2 * 3600)
    w.approve(F)
    w.backfill()
    assert w.run()["ended"] == "complete"
    assert backfill.history_evidence(w.state, late)["history"]["complete"]
    got = handed(w, late)
    assert got == list(range(at(2026, 11, 1, 23, 59), at(2027, 1, 4, 15, 14), 60)) and len(got) == warmup.interval(late)["minutes_expected"]
    two_hours = F + 2 * 3600
    assert not [t for t in handed(w, two_hours, starting=True) if W0 <= t < W1]
    assert "lapsed unused at 2027-01-04T15:15:20Z" in warmup.why_not(w.control(), now_ms=two_hours * 1000)
    assert backfill.history_evidence(w.state, two_hours)["blockers"]
    # Approved for 23:50 on 20 February (the window from 18 December 23:59 held); started at 00:04 on 21 February.
    w = World(tmp_path / "next-day", now=at(2027, 2, 19, 12))
    f, late = at(2027, 2, 20, 23, 50), at(2027, 2, 21, 0, 4)
    lift = w.approve(f)
    assert (lift.first_s, lift.end_s) == (at(2026, 12, 18, 23, 59), W1)
    w.policy_parts(late)
    w.backfill()
    assert w.run()["ended"] == "complete" and len(w.held()) == 15_841
    assert warmup.needed_from(late) == at(2026, 12, 19, 23, 59) and store.MinuteStore.load_from(late) == at(2026, 12, 19)
    got = handed(w, late, starting=True)                   # the forward run starts: its use is on record from now on
    assert got == list(range(at(2026, 12, 19, 23, 59), at(2027, 2, 21, 0, 4), 60)) == list(range(warmup.needed_from(late), late // 60 * 60, 60))
    assert len(got) == warmup.interval(late)["minutes_expected"] == 1 + 63 * 1440 + 4
    assert not set(got) & set(range(at(2026, 12, 18, 23, 59), at(2026, 12, 19, 23, 59), 60))   # held, and not handed over
    ev = backfill.history_evidence(w.state, late)
    assert ev["blockers"] == [] and ev["history"]["complete"] and ev["history"]["days_held_under_the_warm_up_exception"] == 10
    # from 4 March on no start needs a minute of the window, and none is handed, even while the approval is in force
    m = at(2027, 3, 4)
    assert warmup.current(w.control(), now_ms=m * 1000) == lift                 # used: it did not lapse
    assert warmup.needed_from(m) == W1 + 23 * 3600 + 59 * 60 and not [t for t in handed(w, m) if t < W1]


def test_restart_expiry_and_revocation_never_bring_back_a_stale_approval(tmp_path, adopted, online, capsys, monkeypatch):
    import shutil
    import time
    w = World(tmp_path)
    # `kt recover` is the real command and reads the machine's clock. Here the machine's clock is this world's made-up
    # one, as it would be on a server; left to the real date, the restart would lapse the approval on 4 January 2027.
    monkeypatch.setattr(time, "time", lambda: w.clock.t)
    monkeypatch.setattr(time, "time_ns", lambda: int(w.clock.t * 1_000_000_000))
    cfg = tmp_path / "kt.toml"
    cfg.write_text(f'state_dir = "{w.state}"\nartifacts_dir = "{tmp_path / "artifacts"}"\n')

    def restart():
        assert cli.main(["--config", str(cfg), "recover"]) == 0          # what the service runs at every start
        return capsys.readouterr().out

    def preview(f=F):
        return w.with_control(warmup.preview, forward_start_s=f, evaluation_archived=ARCHIVED, permission_scope=SCOPE)
    # a preview not yet approved: the restart revokes it; its phrase is refused afterwards
    p = preview()
    restart()
    with pytest.raises(warmup.WarmupBlocked, match="revoked"):
        w.with_control(warmup.approve, run_id=p["run_id"], approval=p["approval_phrase"])
    # an expired preview stays expired across a restart (the restart leaves it expired, or revokes it: either way refused)
    p = preview()
    w.clock.sleep(301)
    restart()
    with pytest.raises(warmup.WarmupBlocked, match="expired|revoked"):
        w.with_control(warmup.approve, run_id=p["run_id"], approval=p["approval_phrase"])
    assert w.with_control(warmup.current) is None
    # the seven-day planning horizon, to the second (provisional, as the five minutes are)
    now = w.clock.now_s()
    assert preview(now + warmup.LEAD_MOST_S)["interval"]["forward_start_s"] == now + warmup.LEAD_MOST_S
    w.with_control(lambda c: c.revoke_authorizations())
    with pytest.raises(warmup.WarmupBlocked, match="at most 7 days ahead"):
        preview(now + warmup.LEAD_MOST_S + 1)
    # an approval in force: a restart neither renews nor widens it, and ends a backfill under it for good
    lift = w.approve()
    rec = w.with_control(warmup.on_record)
    w.backfill()
    out = restart()
    assert "candle backfill" in out and "ended (restart)" in out and "warm-up exception" not in out
    assert w.with_control(warmup.current) == lift and w.with_control(warmup.on_record) == rec
    with pytest.raises(backfill.BackfillBlocked, match="no backfill authorization is armed"):
        w.run()
    snapshot = tmp_path / "control-before-the-revocation.db"
    shutil.copy(os.path.join(w.state, "control.db"), snapshot)            # what a server snapshot taken now holds
    # revoked: not brought back by a restart, by its phrase, or by its record written back as it was
    w.with_control(warmup.revoke, "the owner withdrew it")
    restart()
    assert w.with_control(warmup.current) is None and "was revoked" in w.with_control(warmup.why_not)
    w.with_control(lambda c: c.set_meta(warmup.META, json.dumps(rec, sort_keys=True)))
    assert w.with_control(warmup.current) is None and "was revoked" in w.with_control(warmup.why_not)
    assert warmup.for_process(w.state, F) is None and backfill.history_evidence(w.state, F)["blockers"]
    # A server restored from a snapshot taken BEFORE the revocation: the disk as it was, on a new instance, booted
    # afresh. Its record of the approval is intact and unrevoked, and it is still never in force: it was made on
    # another boot. The first restart there revokes it for good, so that the restored ledger says so too.
    shutil.copy(snapshot, os.path.join(w.state, "control.db"))
    monkeypatch.setattr(warmup, "boot_id", lambda: OTHER_BOOT)
    assert w.with_control(warmup.current) is None and "another boot" in w.with_control(warmup.why_not)
    assert warmup.for_process(w.state, F, starting=True) is None and backfill.history_evidence(w.state, F)["blockers"]
    assert f"warm-up exception {lift.run_id} revoked for good: the approval {lift.run_id} was made on another boot" in restart()
    assert "was revoked" in w.with_control(warmup.why_not) and "warm-up exception" not in restart()
    # That same old file copied back by hand onto the SAME running machine, without a reboot: the boot binding cannot
    # see it, and this boot's runtime record (outside every ledger, never in a snapshot or backup) still says revoked.
    # Before this record existed, this was the one limit: the approval came back.
    monkeypatch.setattr(warmup, "boot_id", lambda: THIS_BOOT)
    shutil.copy(snapshot, os.path.join(w.state, "control.db"))
    assert w.with_control(warmup.current) is None and "was revoked on this boot" in w.with_control(warmup.why_not)
    assert warmup.for_process(w.state, F, starting=True) is None and backfill.history_evidence(w.state, F)["blockers"]
    assert f"warm-up exception {lift.run_id} revoked for good" in restart()          # and the copied ledger then says so too
    assert "was revoked" in w.with_control(warmup.why_not) and "was revoked on this boot" not in w.with_control(warmup.why_not)
    # a build that does not adopt the exception revokes an approval on record at its first restart, for good
    lift2 = w.approve()
    assert lift2.run_id != lift.run_id
    monkeypatch.setattr(warmup, "ADOPTED", False)
    assert f"warm-up exception {lift2.run_id} revoked for good" in restart()
    monkeypatch.setattr(warmup, "ADOPTED", True)                           # adopted again by a later build: still revoked
    assert w.with_control(warmup.current) is None and "was revoked" in w.with_control(warmup.why_not)
    assert "warm-up exception" not in restart()                           # nothing left to revoke


@pytest.mark.parametrize("machine_days", (-400, 400), ids=("the-machines-clock-400-days-behind", "the-machines-clock-400-days-ahead"))
def test_a_run_judges_the_exceptions_lapse_by_its_own_clock_whatever_the_machines_clock_says(tmp_path, adopted, online, monkeypatch, machine_days):
    """`backfill.run` is handed a clock, and the exception's lapse is judged by that one: at the run's start and before
    every request. On a server the run's clock IS the machine's, so nothing differs there. Here the machine's clock is
    moved 400 days either way under a run on the made-up clock, and the run ends the same way both times: complete
    before the lapse, refused once the made-up clock is past it.

    Why this test exists: until 1 January 2027 the run asked the control ledger's own clock, the machine's. Every test
    of a run under the exception therefore passed only while the real date was before the made-up approval's lapse, and
    eight tests of December's hypothetical began to fail on 30 December 2026."""
    import time
    real = time.time
    monkeypatch.setattr(time, "time", lambda: real() + machine_days * DAY)
    w = World(tmp_path / "in-time", now=F - 600)                             # made-up clock: ten minutes before the forward start
    w.approve()
    w.policy_parts(F + 3600)
    w.backfill()
    assert w.run()["ended"] == "complete"

    w = World(tmp_path / "lapsed", now=F - 600)
    w.approve()
    w.policy_parts(F + 3600)
    w.backfill()
    w.clock.sleep(F + 900 - w.clock.now_s())                                 # made-up clock: 15 minutes past the start, unused
    with pytest.raises(backfill.BackfillBlocked, match="lapsed unused at 2027-01-04T15:15:20Z"):
        w.run()                                                              # its own authorization is still open: the lapse refuses it
    assert w.venue.requests == 0                                             # refused before anything was asked


def test_an_unused_approval_lapses_15_minutes_after_its_forward_start_and_a_used_one_does_not(tmp_path, adopted, online, capsys):
    """The owner, 22 December 2026: an unused approval expires 15 minutes after its approved forward start, the earlier
    limits kept (the preview's five minutes, the seven-day horizon, the forward start ahead). Used means a strategy
    process started under it: its use is put on record before a minute of the window is handed."""
    w = World(tmp_path / "unused")
    p = w.with_control(warmup.preview, forward_start_s=F, evaluation_archived=ARCHIVED, permission_scope=SCOPE)
    assert p["lapses_unused_at"] == "2027-01-04T15:15:20Z" and "restored from a snapshot" in p["holds_on"]
    lift = w.with_control(warmup.approve, run_id=p["run_id"], approval=p["approval_phrase"])
    w.policy_parts(F + 3600)
    w.backfill()
    assert w.run()["ended"] == "complete"
    c = w.control()
    try:
        assert warmup.current(c, now_ms=(F + 899) * 1000) == lift            # 14 min 59 s after the start: in force
        assert warmup.current(c, now_ms=(F + 900) * 1000) is None            # 15 minutes: lapsed
        assert warmup.why_not(c, now_ms=(F + 900) * 1000).endswith("lapsed unused at 2027-01-04T15:15:20Z: no strategy process "
                                                                         "started under it within 15 minutes of its forward start")
    finally:
        c.close()
    assert warmup.for_process(w.state, F - 1, starting=True) is None        # before its start: not used, nothing on record
    assert warmup.use_on_record(w.control(), lift.run_id) is None
    assert not [t for t in handed(w, F + 900, starting=True) if W0 <= t < W1]     # a start at 15 minutes: the owner's policy only
    assert warmup.use_on_record(w.control(), lift.run_id) is None
    s = warmup.status(w.state, F + 900)
    assert not s["in_force"] and s["approval"]["used_by_a_process_started_at"] is None and s["approval"]["made_on_this_boot"]
    w.clock.sleep(F + 900 - w.clock.now_s())
    # what `kt recover` and `kt disarm` call on the control ledger (their wiring: the reboot test below, through the CLI)
    gone = w.with_control(warmup.revoke_ended, "restart")
    assert gone[0] == lift.run_id and "lapsed unused" in gone[1] and w.with_control(warmup.revoke_ended, "restart") is None
    w.clock.sleep(-3600)                                                     # a clock set back afterwards changes nothing: revoked
    assert w.with_control(warmup.current) is None and "was revoked" in w.with_control(warmup.why_not)

    w = World(tmp_path / "used")
    lift = w.approve(F)
    w.policy_parts(F + DAY)
    w.backfill()
    assert w.run()["ended"] == "complete"
    first = handed(w, F + 600, starting=True)                                # the forward run starts ten minutes late
    assert [t for t in first if W0 <= t < W1] and warmup.use_on_record(w.control(), lift.run_id) == dict(
        run_id=lift.run_id, process_start_s=F + 600, boot_id=THIS_BOOT)
    later = F + DAY
    assert warmup.current(w.control(), now_ms=later * 1000) == lift          # a day later: in force, it was used
    again = handed(w, later, starting=True)                                  # a restart of the forward run: what its own start needs
    assert again == list(range(warmup.needed_from(later), later // 60 * 60, 60))
    assert warmup.use_on_record(w.control(), lift.run_id)["process_start_s"] == F + 600   # the use is written once, never moved
    w.clock.sleep(later - w.clock.now_s())
    assert w.with_control(warmup.revoke_ended, "restart") is None and w.with_control(warmup.current) == lift
    assert warmup.status(w.state, later)["approval"]["used_by_a_process_started_at"] == "2027-01-04T15:10:20Z"


def test_the_use_is_on_record_before_a_minute_is_handed_or_nothing_is_handed(tmp_path, adopted, online, monkeypatch):
    import sqlite3
    w = World(tmp_path)
    lift = w.approve(F)
    w.policy_parts(F + 3600)
    w.backfill()
    assert w.run()["ended"] == "complete"

    def full(*a, **k):
        raise sqlite3.OperationalError("database or disk is full")
    monkeypatch.setattr(warmup, "record_use", full)
    with pytest.raises(sqlite3.OperationalError):
        warmup.for_process(w.state, F + 60, starting=True)
    monkeypatch.undo()
    monkeypatch.setattr(warmup, "ADOPTED", True)
    monkeypatch.setattr(warmup, "boot_id", lambda: THIS_BOOT)
    assert warmup.use_on_record(w.control(), lift.run_id) is None
    import inspect
    src = inspect.getsource(series.live_run)
    assert "warmup.for_process(state_dir, clock() // 1000, control_path=control_path, starting=True)" in src
    assert src.index("starting=True") < src.index("reload_minutes(core, minutes, now_s, lifted=lifted)")


def test_a_reboot_ends_an_approval_and_a_machine_whose_boot_cannot_be_read_makes_none(tmp_path, adopted, online, monkeypatch, capsys):
    w = World(tmp_path)
    lift = w.approve(F)
    monkeypatch.setattr(warmup, "boot_id", lambda: OTHER_BOOT)               # rebooted (no restore): the same disk, a new boot
    assert w.with_control(warmup.current) is None and "another boot" in w.with_control(warmup.why_not)
    assert warmup.status(w.state, F)["approval"]["made_on_this_boot"] is False
    cfg = tmp_path / "kt.toml"
    cfg.write_text(f'state_dir = "{w.state}"\nartifacts_dir = "{tmp_path / "artifacts"}"\n')
    assert cli.main(["--config", str(cfg), "disarm"]) == 0 and f"warm-up exception {lift.run_id} revoked for good" in capsys.readouterr().out
    monkeypatch.setattr(warmup, "boot_id", lambda: THIS_BOOT)                # even the old boot id again: revoked
    assert w.with_control(warmup.current) is None and "was revoked" in w.with_control(warmup.why_not)
    monkeypatch.setattr(warmup, "boot_id", lambda: None)
    with pytest.raises(warmup.WarmupBlocked, match="boot cannot be identified"):
        w.with_control(warmup.preview, forward_start_s=F, evaluation_archived=ARCHIVED, permission_scope=SCOPE)
    monkeypatch.setattr(warmup, "boot_id", lambda: THIS_BOOT)
    p = w.with_control(warmup.preview, forward_start_s=F, evaluation_archived=ARCHIVED, permission_scope=SCOPE)
    monkeypatch.setattr(warmup, "boot_id", lambda: None)
    with pytest.raises(warmup.WarmupBlocked, match="boot cannot be identified"):
        w.with_control(warmup.approve, run_id=p["run_id"], approval=p["approval_phrase"])
    monkeypatch.undo()                                                       # this machine's own: read, and well formed
    import re
    assert re.fullmatch(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", warmup.boot_id() or "")
    assert warmup.ADOPTED is False



def test_a_restart_of_the_machine_ends_the_permission_and_the_approval_and_the_ledger_then_says_so_of_both(tmp_path, adopted, this_boot, monkeypatch):
    """Found by the December rehearsal once it ran under the owner's permissions (31T): a restart ends the permission for
    history as well, and only that reason was read, so `kt recover` left the approval on record as it was. (It was never
    in force again: it names its own boot.)"""
    w = World(tmp_path, released=False)
    control = os.path.join(w.state, "control.db")
    this_boot.give(control, "history", clock=w.clock)
    lift = w.approve(F)
    assert w.with_control(warmup.current) == lift and w.with_control(warmup.revoke_ended, "restart") is None
    this_boot.again()
    monkeypatch.setattr(warmup, "boot_id", lambda: OTHER_BOOT)
    assert w.with_control(warmup.why_not) == "no permission for history is in force"
    gone = w.with_control(warmup.revoke_ended, "restart")
    assert gone[0] == lift.run_id and "another boot" in gone[1]
    this_boot.give(control, "history", clock=w.clock)                         # permitted again: the approval stays revoked
    assert w.with_control(warmup.current) is None and "was revoked" in w.with_control(warmup.why_not)


def test_a_ledger_copied_or_restored_onto_the_running_machine_never_brings_an_approval_back(tmp_path, adopted, monkeypatch):
    """The same-boot rollback (owner, 23 December 2026: a restored or copied ledger never authorizes by itself)."""
    w = World(tmp_path / "a")
    lift = w.approve(F)
    assert w.with_control(warmup.current) == lift and warmup.status(w.state, F)["approval"]["in_this_boot_s_runtime_record"] == "approved"
    copy = tmp_path / "control-with-an-approval.db"
    shutil.copy(os.path.join(w.state, "control.db"), copy)
    # 1. revoked, then the copy written back on the same boot: still revoked (above, through restart and the CLI)
    w.with_control(warmup.revoke, "the owner withdrew it")
    shutil.copy(copy, os.path.join(w.state, "control.db"))
    assert w.with_control(warmup.current) is None and "revoked on this boot" in w.with_control(warmup.why_not)
    # 2. the copy put into another state folder on the same boot, as if it were that folder's own ledger: refused too
    other = World(tmp_path / "b")
    shutil.copy(copy, os.path.join(other.state, "control.db"))
    assert other.with_control(warmup.current) is None and "revoked on this boot" in other.with_control(warmup.why_not)
    # 3. an approval this boot never made (its runtime record has no marker for it): a ledger from elsewhere, same boot id
    shutil.rmtree(adopted)
    os.mkdir(adopted, 0o700)                                                   # as if this boot's record never saw it (a fresh /run)
    assert w.with_control(warmup.current) is None and "is not in this boot's runtime record" in w.with_control(warmup.why_not)
    assert warmup.status(w.state, F)["approval"]["in_this_boot_s_runtime_record"] == "absent"
    why3 = w.with_control(warmup.why_not)
    assert w.with_control(warmup.revoke_ended, "restart") == (lift.run_id, why3)              # the next restart revokes it for good
    assert "was revoked" in w.with_control(warmup.why_not)
    # 4. a marker written for another record (a forged ledger with the same run id and another digest): refused
    w2 = World(tmp_path / "c")
    lift2 = w2.approve(F)
    rec = w2.with_control(warmup.on_record)
    forged = dict(rec, minutes_expected=rec["minutes_expected"] + 1)
    body = {k: v for k, v in forged.items() if k != "record_hash"}
    forged["record_hash"] = warmup._hash(body)
    w2.with_control(lambda c: c.set_meta(warmup.META, json.dumps(forged, sort_keys=True)))
    assert w2.with_control(warmup.current) is None and "is not in this boot's runtime record" in w2.with_control(warmup.why_not)
    assert lift2.run_id != lift.run_id


def test_without_this_boot_s_runtime_record_no_approval_is_made_and_none_is_in_force(tmp_path, adopted, monkeypatch):
    w = World(tmp_path)
    lift = w.approve(F)
    monkeypatch.setattr(warmup, "RUN_DIR", str(tmp_path / "no-such-folder"))   # an install without it, or /run unreadable
    assert w.with_control(warmup.current) is None and "cannot be read" in w.with_control(warmup.why_not)
    assert warmup.status(w.state, F)["approval"]["in_this_boot_s_runtime_record"] is None
    assert "cannot be read" in warmup.render(warmup.status(w.state, F))
    w.with_control(warmup.revoke, "to approve afresh")
    p = w.with_control(warmup.preview, forward_start_s=F, evaluation_archived=ARCHIVED, permission_scope=SCOPE)
    with pytest.raises(warmup.WarmupBlocked, match="runtime record .* cannot be written"):
        w.with_control(warmup.approve, run_id=p["run_id"], approval=p["approval_phrase"])
    link = tmp_path / "run-link"
    os.symlink(adopted, link)                                                  # a link in its place is not this boot's record
    monkeypatch.setattr(warmup, "RUN_DIR", str(link))
    assert not warmup._runtime_ok()
    with pytest.raises(warmup.WarmupBlocked, match="cannot be written"):
        w.with_control(warmup.approve, run_id=p["run_id"], approval=p["approval_phrase"])
    assert lift.run_id
    # the build as it is: not adopted, so nothing of this is read at all
    monkeypatch.setattr(warmup, "ADOPTED", False)
    assert w.with_control(warmup.why_not).startswith("not adopted in this build")
