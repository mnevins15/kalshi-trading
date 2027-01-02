"""The five separate permissions (`permissions.py`, 31T part 3): closed by default, one a use, none implying another; what
ends one (its end, a revocation, a restart, a closed interval); what a restored, copied or changed ledger opens (nothing);
and that every gate of the engine asks for exactly its own. Every permission, statement and time here is made up; the
transports are fakes, and no test grants anything outside its own folder.

`this_boot` (conftest.ThisBoot) is one boot of a made-up server: a boot id, its own record of what was given, and processes
that were not started offline, so that the release acknowledgment opens nothing, as on the server."""
from __future__ import annotations

import contextlib
import errno
import json
import os
import re
import select
import shutil
import signal
import sqlite3
import subprocess
import sys
import threading
import time
import types
from datetime import datetime

import pytest
from conftest import Clock, FakeTerminal, grant_all
from test_series import FakeWorld, control_file, iso, jan, permit_for

from kalshi_trading import cli, fivepm, guards, permissions
from kalshi_trading import importer as im
from kalshi_trading import ledger as L
from kalshi_trading.exchange import ExchangeError
from kalshi_trading.live_loop import LiveLoop
from kalshi_trading.modes import backfill, feed_check, options_diagnostic, pilot, series, shadow, warmup
from kalshi_trading.strategy_a import live, roll, store

HOUR, DAY = 3_600_000, 86_400_000
NOW = jan(15, 1) * 1000                              # 5 January 2027, 15:01:00 UTC, made up
USES = permissions.USES
ALL = ("diagnostic", "history", "paper", "pilot")    # every one that can stand at the same time
BTC = "KXBTC15M-27JAN051500-00"
BASIS = "made up, in a test: what the owner read, and when"


@pytest.fixture
def clock():
    return Clock(NOW)


@pytest.fixture
def control(tmp_path, clock):
    led = L.Ledger(str(tmp_path / "control.db"), clock=clock)
    yield led
    led.close()


def opens(control, use) -> bool:
    try:
        p = permissions.require(control, (use,))
    except permissions.NotPermitted:
        assert permissions.problem(control, use) and not permissions.state(control)[use]["open"]
        return False
    assert p.uses == (use,) and not p.released and permissions.problem(control, use) is None and permissions.state(control)[use]["open"]
    return True


def open_now(control) -> list:
    return [u for u in USES if opens(control, u)]


def counts(led) -> tuple:
    return (led.db.execute("SELECT COUNT(*) FROM meta").fetchone()[0], led.db.execute("SELECT COUNT(*) FROM journal").fetchone()[0])


# ------------------------------------------------------------------------------------------------ closed by default
def test_every_permission_is_closed_until_it_is_given_and_none_implies_another(control, this_boot):
    assert open_now(control) == []
    for u, seen in permissions.state(control).items():
        assert seen == {"open": False, "why": "none is on record"}, u
    assert permissions.state(None) == permissions.state(control)                 # no control ledger at all: the same
    with pytest.raises(guards.NotReleased, match="BTC modes are sealed"):         # a gate that names no use: the acknowledgment alone
        permissions.require(control)
    for use in USES:
        this_boot.give(control, use)
        assert open_now(control) == [use]
        with pytest.raises(guards.NotReleased):
            permissions.require(control)                                         # and no permission opens it
        for other in USES:
            if other != use:
                with pytest.raises(permissions.NotPermitted, match=re.escape(permissions.NAMES[other]) + ": none is on record"):
                    permissions.require(control, (use, other))                   # two are needed: both must be given
        this_boot.revoke(control, use)
        assert open_now(control) == []
        control.db.execute("DELETE FROM meta WHERE k=?", (f"permission:{use}",))


def test_a_closed_gate_says_so_in_one_line_and_names_the_old_acknowledgment_only_where_it_could_still_open(control, this_boot, monkeypatch):
    """What `kt pilot gates` shows on the owner's server, and what it shows in a process that was started offline
    (`tests/systemd/check_update.sh` reads the second: its machine has KT_OFFLINE=1 for the stand-in venue)."""
    for offline, words in ((False, "BTC modes are sealed: no permission"),
                           (True, "BTC modes are sealed: no owner acknowledgment that the official read occurred; and no permission")):
        monkeypatch.setattr(guards, "STARTED_OFFLINE", offline)
        with pytest.raises(permissions.NotPermitted) as e:
            permissions.require(control, permissions.VISIBLE)
        assert str(e.value) == words + (" is in force for it (kt permit status): visible paper: none is on record; the pilot: none is on record")


def test_a_use_this_build_does_not_know_is_a_fault_and_opens_nothing(control, this_boot):
    this_boot.give(control, *ALL)
    for uses in (("observe",), ("paper", "live"), ("",), ("all",), ("*",), (None,)):
        with pytest.raises(ValueError, match="no such permission"):
            permissions.require(control, uses)
    assert permissions.named("paper") == ("paper",) and permissions.named(("pilot", "paper", "pilot")) == ("pilot", "paper")
    assert permissions.for_data(("observe",)) == ("paper",) == permissions.for_data(("paper",))      # what shows results needs the visible one
    assert permissions.for_data(("observe",), blind=True) == ("blind",)
    assert permissions.for_data(("paper", "pilot")) == ("paper", "pilot") and permissions.for_data(("diagnostic",)) == ("diagnostic",)
    assert permissions.for_data(("history",)) == ("history",)
    for uses in (("paper",), ("paper", "pilot"), ("diagnostic",), ("observe", "paper")):
        with pytest.raises(ValueError, match="only an observe run can be blind"):
            permissions.for_data(uses, blind=True)


# ------------------------------------------------------------------------------------------------ giving one
def test_the_terms_are_refused_unless_they_say_everything_and_a_refusal_writes_nothing(control, this_boot):
    before = counts(control)
    ok = dict(basis=BASIS, by="owner", until_ts=NOW + HOUR, research=this_boot.STATEMENT)
    window = guards.PROTECTED_START_MS
    cases = [
        (dict(until_ts=None), "say when it ends"), (dict(until_ts=NOW), "say when it ends"), (dict(until_ts=NOW + 31 * DAY + 1), "within 31 days"),
        (dict(until_ts=True), "say when it ends"), (dict(until_ts=float(NOW + HOUR)), "say when it ends"),
        (dict(from_ts=NOW - 1), "begins now or within 7 days"), (dict(from_ts=NOW + 7 * DAY + 1, until_ts=NOW + 8 * DAY), "begins now or within 7 days"),
        (dict(basis="because"), "state why"), (dict(basis=" " * 40), "state why"), (dict(by="  "), "the owner's name"),
        (dict(closed=[(NOW + 2, NOW + 1)]), "a closed interval is two times"), (dict(closed=[(NOW, NOW)]), "a closed interval"), (dict(closed=[(NOW,)]), "a closed interval"),
        (dict(closed=[(NOW - 120 * DAY - 1, NOW)]), "no earlier than 120 days ago.*Is its date right\\? No command takes one back"),      # a date of the wrong year
        (dict(closed=[(NOW, NOW + HOUR + 1)]), "no later than the permission it is named with"),
        (dict(closed=[(NOW - DAY, NOW + 1_800_000), (NOW + 1_800_000, NOW + HOUR)]), "its whole time lies in a closed interval"),
        (dict(research=None), "name research's statement"), (dict(research={"name": "x", "sha256": "5e" * 32}), "name research's statement"),
        (dict(research={"name": "part1.pdf", "sha256": "5E" * 32}), "SHA-256"), (dict(research={"name": "part1.pdf", "sha256": "5e" * 31}), "SHA-256"),
        (dict(research={"name": "part1.pdf"}), "SHA-256")]
    for kw, why in cases:
        with pytest.raises(permissions.NotPermitted, match=why):
            permissions.terms(control, "paper", **{**ok, **kw})
    for use, most in permissions.MOST_MS.items():
        permissions.terms(control, use, **{**ok, "until_ts": NOW + most})
        with pytest.raises(permissions.NotPermitted, match=f"within {most // DAY} days"):
            permissions.terms(control, use, **{**ok, "until_ts": NOW + most + 1})
    for use in ("diagnostic", "history"):                                        # these touch nothing research proposed: no statement needed
        assert permissions.terms(control, use, **{**ok, "research": None})["research"] is None
    control._clock.t = window - HOUR                                              # before the protected window: none reaches into it
    with pytest.raises(guards.IsolationError, match="protected"):
        permissions.terms(control, "diagnostic", **{**ok, "until_ts": window + HOUR})
    with pytest.raises(guards.IsolationError, match="protected"):
        permissions.terms(control, "diagnostic", **{**ok, "from_ts": window + 1, "until_ts": window + HOUR})
    assert counts(control) == before and os.listdir(this_boot.run) == []
    control._clock.t = NOW
    os.rmdir(this_boot.run)                                                       # this boot cannot record it: said before anything is shown to be typed back
    with pytest.raises(permissions.NotPermitted, match="this boot's own record cannot be written.*Nothing was recorded"):
        permissions.terms(control, "paper", **ok)
    assert counts(control) == before


def test_it_is_recorded_only_when_the_line_shown_is_typed_within_five_minutes_and_nothing_was_changed(control, this_boot, clock):
    before = counts(control)
    rec = this_boot.terms(control, "paper")
    line = permissions.phrase(rec)
    assert re.fullmatch(r"PERMIT paper [0-9a-f]{16}", line) and re.fullmatch(FakeTerminal.PERMIT, line)
    for typed in ("", "yes", line[:-1], line.lower(), line.replace("paper", "pilot"), line + " now", "PERMIT paper " + "0" * 16):
        with pytest.raises(permissions.NotPermitted, match="not the one shown"):
            permissions.give(control, rec, typed)
    for changed in (dict(until_ts=rec["until_ts"] + 1), dict(use="pilot"), dict(closed=[]) | dict(from_ts=NOW + 1), dict(by="someone else"),
                    dict(opens=permissions.OPENS["pilot"]), dict(facts="The read was eligible."), dict(revoked={"ts": NOW})):
        with pytest.raises(permissions.NotPermitted, match="not the terms this build made"):
            permissions.give(control, {**rec, **changed}, line)
    for wait in (permissions.CONFIRM_WITHIN_MS + 1, -1):
        clock.t = NOW + wait
        with pytest.raises(permissions.NotPermitted, match="more than five minutes"):
            permissions.give(control, rec, line)
    clock.t = NOW
    this_boot.again()                                                             # the machine restarted while it was being read
    with pytest.raises(permissions.NotPermitted, match="this boot's own record cannot be written"):
        permissions.give(control, rec, line)
    assert counts(control) == before and open_now(control) == []
    rec = this_boot.terms(control, "paper")
    clock.t = NOW + permissions.CONFIRM_WITHIN_MS
    permissions.give(control, rec, f"  {permissions.phrase(rec)}  ")              # spaces around a pasted line are no reason to refuse
    assert open_now(control) == ["paper"]
    with pytest.raises(permissions.NotPermitted, match=r"was given on this boot already, and stands: revoke it first \(kt permit revoke paper\)"):
        permissions.give(control, rec, permissions.phrase(rec))                  # used: the same line gives nothing twice
    rows = control.db.execute("SELECT kind, body FROM journal WHERE kind LIKE 'permission_%'").fetchall()
    assert [r[0] for r in rows] == ["permission_given"] and json.loads(rows[0][1])["id"] == rec["id"]


def test_what_the_owner_reads_holds_every_term_and_declares_no_eligibility(control, this_boot):
    spans = [(NOW + HOUR, NOW + 2 * HOUR), (NOW + 3 * HOUR, NOW + 4 * HOUR)]
    this_boot.give(control, "history", closed=[(NOW - HOUR, NOW)])
    this_boot.revoke(control, "history")
    for use in USES:
        rec = this_boot.terms(control, use, from_ts=NOW + 60_000, closed=spans, research=this_boot.STATEMENT, basis=BASIS, by="A. Owner")
        assert rec["closed_before"] == [[NOW - HOUR, NOW]]                       # the one already on record
        text = "\n".join(permissions.lines(rec))
        for said in (permissions.OPENS[use], permissions.FACTS, BASIS, "Given by: A. Owner", "Begins:  2027-01-05 15:02:00 UTC", "Ends:    2027-01-06 03:01:00 UTC, or at a restart",
                     "Closed:  2027-01-05 16:01:00 UTC to 2027-01-05 17:01:00 UTC", "Closed:  2027-01-05 18:01:00 UTC to 2027-01-05 19:01:00 UTC",
                     "Closed already, on record here:  2027-01-05 14:01:00 UTC to 2027-01-05 15:01:00 UTC", permissions.CLOSED_MEANS, permissions.CLOSED_COSTS,
                     "Always closed: whatever this says: 7 to 29 December 2026", "the 5 pm events", this_boot.STATEMENT["name"], this_boot.STATEMENT["sha256"],
                     f"kt permit revoke {use}"):
            assert said in text, (use, said)
        shown = {k for k, v in rec.items() if k in ("facts", "opens", "basis", "by") and v in text}
        assert shown == {"facts", "opens", "basis", "by"}
        assert set(rec) == {"form", "id", "use", "facts", "opens", "basis", "research", "from_ts", "until_ts", "closed", "closed_before", "by", "ts", "boot",
                            "digest"}
    for said in ("no command takes it back", "seven days after", "about 64 days after"):      # what it costs is part of what is confirmed
        assert said in permissions.CLOSED_MEANS + permissions.CLOSED_COSTS
    for text in (permissions.FACTS, *permissions.OPENS.values()):
        assert "eligible read" not in text and guards.RELEASE_STATEMENT not in text
    assert "ineligible" in permissions.FACTS and "declares no research eligibility" in permissions.FACTS and "no evidence of a right to any data" in permissions.FACTS
    assert "completed under a documented protocol deviation. Not strictly compliant with the registration of December 13, 2026." in permissions.FACTS
    with pytest.raises(permissions.NotPermitted, match="name research's statement"):  # the three that touch research's proposal name what they rest on
        permissions.terms(control, "blind", basis=BASIS, by="owner", until_ts=NOW + HOUR)


def test_a_blind_permission_and_one_that_shows_results_never_stand_together(control, this_boot, clock):
    this_boot.give(control, "blind")
    for use in ("paper", "pilot"):
        with pytest.raises(permissions.NotPermitted, match="cannot stand beside blind observation: the rule's results would be seen"):
            this_boot.give(control, use)
    this_boot.give(control, "diagnostic", "history")                             # these show no result
    assert open_now(control) == ["diagnostic", "history", "blind"]
    this_boot.revoke(control, "blind")
    this_boot.give(control, "paper", hours=2)
    with pytest.raises(permissions.NotPermitted, match="blind observation cannot stand beside visible paper"):
        this_boot.give(control, "blind")
    clock.t = NOW + 2 * HOUR                                                      # it ended: nothing stands beside it any more
    this_boot.give(control, "blind")
    assert open_now(control) == ["diagnostic", "history", "blind"]
    this_boot.revoke(control, "blind")
    this_boot.give(control, "paper", from_ts=clock.t + HOUR, hours=3)             # one that is to begin later stands already
    with pytest.raises(permissions.NotPermitted, match="cannot stand beside visible paper"):
        this_boot.give(control, "blind")


# ------------------------------------------------------------------------------------------------ what ends one
def test_of_two_given_at_the_same_moment_the_second_sees_the_first(tmp_path, clock, this_boot, monkeypatch):
    """Two terminals, a blind permission and a visible one, both lines already typed: whichever is written first, the other is
    checked after it, because the check is part of the write."""
    path = str(tmp_path / "control.db")
    here, there = L.Ledger(path, clock=clock), L.Ledger(path, clock=clock)
    there.db.execute("PRAGMA busy_timeout = 0")
    blind, paper = this_boot.terms(here, "blind"), this_boot.terms(there, "paper")
    real, tried = permissions._conflicts, []

    def meanwhile(use, around):
        real(use, around)
        if use == "blind" and not tried:                                         # the first has just been checked, and is not written yet
            tried.append(True)
            with pytest.raises(permissions.NotPermitted, match="the control ledger could not be written .*locked.*it is NOT in force, and nothing was recorded"):
                permissions.give(there, paper, permissions.phrase(paper))
    monkeypatch.setattr(permissions, "_conflicts", meanwhile)
    permissions.give(here, blind, permissions.phrase(blind))
    assert tried
    with pytest.raises(permissions.NotPermitted, match="cannot stand beside"):
        permissions.give(there, paper, permissions.phrase(paper))
    st = permissions.state(here)
    assert {u for u, v in st.items() if v["open"]} == {"blind"} and there.get_meta("permission:paper") is None
    here.close(), there.close()


def test_it_begins_and_ends_to_the_millisecond_and_is_closed_in_its_closed_intervals(control, this_boot, clock):
    a, b = NOW + 2 * HOUR, NOW + 3 * HOUR
    this_boot.give(control, "diagnostic", from_ts=NOW + HOUR, until_ts=NOW + 5 * HOUR, closed=[(a, b)])
    for at, want, why in ((NOW, False, "it begins at 2027-01-05 16:01:00 UTC"), (NOW + HOUR - 1, False, "it begins at"), (NOW + HOUR, True, None), (a - 1, True, None),
                          (a, False, "this is one of the closed intervals, until 2027-01-05 18:01:00 UTC"), (b - 1, False, "one of the closed intervals"), (b, True, None),
                          (NOW + 5 * HOUR - 1, True, None), (NOW + 5 * HOUR, False, "it ended at 2027-01-05 20:01:00 UTC"), (NOW + 50 * DAY, False, "it ended at")):
        clock.t = at
        assert opens(control, "diagnostic") is want, at - NOW
        if why:
            assert why in permissions.problem(control, "diagnostic")
    clock.t = NOW + HOUR
    p = permissions.require(control, "diagnostic")
    assert (p.ts, p.until, p.closed) == (NOW + HOUR, NOW + 5 * HOUR, ((a, b),))
    assert permissions.state(control)["diagnostic"] == {"open": True, "given": "2027-01-05 15:01:00 UTC", "begins": "2027-01-05 16:01:00 UTC",
                                                        "ends": "2027-01-05 20:01:00 UTC", "closed_intervals": ["2027-01-05 17:01:00 UTC to 2027-01-05 18:01:00 UTC"]}


def test_a_revocation_closes_it_at_once_and_says_who_and_why(control, this_boot):
    rec = this_boot.give(control, "paper")
    this_boot.give(control, "pilot")
    for kw in (dict(by="", why=BASIS), dict(by="owner", why="no")):
        with pytest.raises(permissions.NotPermitted, match="the owner's name and the reason"):
            permissions.revoke(control, "paper", **kw)
    assert open_now(control) == ["paper", "pilot"]
    assert permissions.revoke(control, "paper", by="owner", why=BASIS) == {"this_boot": True, "ledger": True}
    assert open_now(control) == ["pilot"] and permissions.problem(control, "paper") == "it was revoked"
    assert sorted(os.listdir(this_boot.run))[-1] == f"revoked-{rec['id']}"
    row = json.loads(control.db.execute("SELECT body FROM journal WHERE kind='permission_revoked'").fetchone()[0])
    assert row == {"use": "paper", "ids": [rec["id"]], "ts": NOW, "by": "owner", "why": BASIS, "on_this_boots_record": True}
    assert permissions.revoke(control, "paper", by="owner", why=BASIS)["this_boot"] is True          # once more: still closed
    with pytest.raises(permissions.NotPermitted, match="none is on record, so there is nothing to revoke"):
        permissions.revoke(control, "history", by="owner", why=BASIS)
    this_boot.give(control, "paper")                                              # a new one is a new decision, with its own id
    assert open_now(control) == ["paper", "pilot"]


def _full(path, text):
    raise OSError(28, "No space left on device")


def test_a_revocation_works_whatever_is_broken(tmp_path, control, this_boot, clock, monkeypatch):
    """On this boot its own file closes it; where that cannot be written, what opened it is taken away; and the ledger says so
    too. Each of the two is enough for every gate, and only the first for an armed pilot: the answer says which were done."""
    def revoke(led, use="history"):
        return permissions.revoke(led, use, by="owner", why=BASIS)
    rec = this_boot.give(control, "history")
    with monkeypatch.context() as m:                                              # this boot's folder is gone: nothing it holds opens anything
        m.setattr(permissions, "RUN_DIR", str(this_boot.tmp / "gone"))
        assert not opens(control, "history") and revoke(control) == {"this_boot": True, "ledger": True}
    assert os.listdir(this_boot.run) == [f"given-{rec['id']}"] and not opens(control, "history")    # back, it opens nothing: the ledger's own word closes it
    # a full file system, on which no file can be made: what opened it is taken away
    assert revoke(control) == {"this_boot": True, "ledger": True}
    rec = this_boot.give(control, "history")
    p = permissions.require(control, "history")
    with monkeypatch.context() as m:
        m.setattr(permissions, "_new_file", _full)
        assert revoke(control) == {"this_boot": True, "ledger": True}
    assert not [x for x in os.listdir(this_boot.run) if rec["id"] in x] and not opens(control, "history")
    assert p.ended(NOW) == "this boot's record of the permission for history is gone, or was changed"       # and an armed pilot would see it
    # nothing can be written or taken away there: the ledger alone closes it, and an armed pilot is not ended by that
    rec = this_boot.give(control, "history")
    p = permissions.require(control, "history")
    with monkeypatch.context() as m:
        m.setattr(permissions, "_new_file", _full)
        m.setattr(permissions.os, "unlink", lambda path: (_ for _ in ()).throw(OSError(30, "Read-only file system")))
        assert revoke(control) == {"this_boot": False, "ledger": True}
    assert not opens(control, "history") and p.ended(NOW) is None
    assert json.loads(control.db.execute("SELECT body FROM journal WHERE kind='permission_revoked' ORDER BY rowid DESC").fetchone()[0])["on_this_boots_record"] is False
    assert revoke(control)["this_boot"] is True and p.ended(NOW) == "the permission for history was revoked"            # once it can be
    # no ledger, or one that cannot be written: closed on this boot all the same
    for led, said in ((None, {"this_boot": True, "ledger": False}), (L.Ledger(control.path, readonly=True, clock=clock), {"this_boot": True, "ledger": False})):
        rec = this_boot.give(control, "history")
        assert revoke(led) == said
        assert permissions.problem(control, "history") == "it was revoked on this boot" and os.path.exists(os.path.join(this_boot.run, f"revoked-{rec['id']}"))
        if led is not None:
            led.close()
    # whatever the ledger holds in its place, and whatever another ledger of this machine gave: every one of this use given on this boot is closed
    other = L.Ledger(str(tmp_path / "other.db"), clock=clock)
    made = this_boot.give(other, "history")
    was = set(os.listdir(this_boot.run))
    for raw in ("not json", "[1]", "{}", json.dumps({"id": "../../etc/passwd", "use": "history"})):
        control.set_meta("permission:history", raw)
        assert not opens(control, "history")
        assert revoke(control) == {"this_boot": True, "ledger": True}
        assert not opens(control, "history") and permissions.problem(other, "history") == "it was revoked on this boot"
    assert set(os.listdir(this_boot.run)) == was | {f"revoked-{made['id']}"}     # nothing was written outside the record
    # the folder is there and cannot be looked at: another ledger's may stand in it, so it is not said to be closed
    mine = this_boot.give(control, "history")
    this_boot.give(other, "diagnostic")
    with monkeypatch.context() as m:
        m.setattr(permissions.os, "listdir", lambda path: (_ for _ in ()).throw(OSError(24, "Too many open files")))
        assert revoke(control) == {"this_boot": False, "ledger": True}
        with pytest.raises(permissions.NotPermitted, match="feed diagnostics: none is on record in this ledger, and this boot's own record cannot be looked at"):
            revoke(control, "diagnostic")
    assert permissions.problem(control, "history") == "it was revoked" and opens(other, "diagnostic")
    assert f"revoked-{mine['id']}" in os.listdir(this_boot.run)                   # what it could do it did; once the folder can be looked at, all of it is
    assert revoke(control, "diagnostic") == {"this_boot": True, "ledger": True} and not opens(other, "diagnostic")
    other.close()


def test_one_that_was_never_finished_is_revoked_and_given_again(control, this_boot):
    """A file of this boot without a record in the ledger, as a crash leaves it: it opens nothing, and it does not stand in
    the way for longer than the owner needs to revoke it. So does a file that cannot be read."""
    rec = this_boot.terms(control, "paper")
    permissions._put_given(rec, ())
    assert permissions.problem(control, "paper") == "none is on record" and open_now(control) == []
    with pytest.raises(permissions.NotPermitted, match="was given on this boot already, and stands: revoke it first"):
        this_boot.terms(control, "paper")
    assert this_boot.revoke(control, "paper") == {"this_boot": True, "ledger": True} and control.get_meta("permission:paper") is None
    this_boot.give(control, "paper")
    with open(os.path.join(this_boot.run, "given-permit-" + "9" * 16), "w") as fh:          # another that cannot be read: it may be any of them
        fh.write("{}")
    assert open_now(control) == [] and "a file of this boot's own record cannot be read" in permissions.problem(control, "paper")
    assert ("`kt permit revoke` closes it, together with the permission you name, so name one that nothing needs. A restart closes it too"
            in permissions.problem(control, "paper"))
    with pytest.raises(permissions.NotPermitted, match="cannot be read .*so nothing is given. `kt permit revoke diagnostic` closes a file of it"):
        this_boot.terms(control, "diagnostic")
    this_boot.revoke(control, "paper")
    this_boot.give(control, "paper")
    assert open_now(control) == ["paper"]
    for name in ("given-permit-" + "9" * 15, "given-permit-XYZ", "revoked-", "given-permit-" + "8" * 16 + ".new", "STOP"):   # other files are nothing to it
        open(os.path.join(this_boot.run, name), "w").close()
    assert open_now(control) == ["paper"]


def test_a_clock_behind_the_giving_of_a_permission_says_later_and_nothing_else_is_judged_by_it(control, this_boot, clock):
    """Visible paper stood for an hour and ended by itself, and then the blind observation was given on the same boot. A clock that
    falls back into that hour finds both: it is the clock that is wrong, and whoever asks is told that nobody can tell."""
    this_boot.give(control, "paper", hours=1)
    clock.t += HOUR + 60_000
    given = clock.t
    this_boot.give(control, "blind")
    assert opens(control, "blind")
    for behind in (1, 30 * 60_000, HOUR):
        clock.t = given - behind
        with pytest.raises(permissions.CannotTell, match="blind observation: it was given at .* UTC, and this machine's clock is behind that"):
            permissions.require(control, "blind")
        assert permissions.state(control)["blind"]["open"] is False
    clock.t = given + 1_000
    assert opens(control, "blind")


def test_what_was_taken_back_stays_on_record_when_another_is_given(control, this_boot, clock):
    ids = []
    for _ in range(2):
        ids.append(this_boot.give(control, "paper")["id"])
        assert permissions.taken_back(control) == set(ids[:-1])
        this_boot.revoke(control, "paper")
        clock.t += 1_000
    this_boot.give(control, "paper")
    assert permissions.taken_back(control) == set(ids) and len(set(ids)) == 2


def test_a_restart_of_the_machine_ends_every_permission_and_a_restart_of_a_service_ends_none(tmp_path, clock, this_boot):
    path = str(tmp_path / "control.db")
    led = L.Ledger(path, clock=clock)
    this_boot.give(led, *ALL)
    led.close()
    again = L.Ledger(path, readonly=True, clock=clock)                           # another process, the same boot
    assert open_now(again) == list(ALL)
    this_boot.again()
    assert open_now(again) == []
    for u in ALL:
        assert permissions.problem(again, u) == "it was given before this machine last started, or on another one: a restart ends a permission"
    again.close()
    led = L.Ledger(path, clock=clock)
    this_boot.give(led, "paper")                                                  # no revocation is needed first: a restart ended it
    assert open_now(led) == ["paper"]
    with open(guards.BOOT_ID_PATH, "w") as fh:                                    # a boot that cannot be identified: nothing is in force
        fh.write("not a boot id\n")
    assert permissions.problem(led, "paper") == "this boot of the machine cannot be identified"
    with pytest.raises(permissions.NotPermitted, match="this boot's own record cannot be written"):
        this_boot.give(led, "diagnostic")
    led.close()


# ------------------------------------------------------------------------------------------------ restored, copied, changed
def _copy(path, to) -> str:
    """A whole copy of a ledger, as a backup has one (its write-ahead log folded in)."""
    db = L.Ledger(path, clock=Clock(NOW))
    db.db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    db.close()
    shutil.copy(path, to)
    return str(to)


def _put_back(copy, path):
    for side in ("-wal", "-shm"):
        if os.path.exists(path + side):
            os.remove(path + side)
    shutil.copy(copy, path)


def test_a_restored_or_copied_ledger_opens_nothing(tmp_path, clock, this_boot):
    path = str(tmp_path / "control.db")
    led = L.Ledger(path, clock=clock)
    before = _copy(path, tmp_path / "before.db")
    this_boot.give(led, "paper")
    given = _copy(path, tmp_path / "given.db")
    this_boot.revoke(led, "paper")
    this_boot.give(led, "diagnostic")
    led.close()

    def now_open(where=path):
        x = L.Ledger(where, readonly=True, clock=clock)
        try:
            return open_now(x), {u: permissions.problem(x, u) for u in USES}
        finally:
            x.close()
    _put_back(given, path)                                                        # the same boot, a copy from before the revocation
    assert now_open() == ([], {**{u: "none is on record" for u in USES}, "paper": "it was revoked on this boot"})
    _put_back(before, path)                                                       # a copy from before it was given
    assert now_open()[0] == []
    _put_back(given, path)
    kept = this_boot.run
    this_boot.again()                                                             # the machine starts again, or is restored from a snapshot
    assert now_open()[1]["paper"].startswith("it was given before this machine last started, or on another one")
    with open(guards.BOOT_ID_PATH, "w") as fh:                                    # even if a boot had the same id: nothing was given in its /run
        fh.write("00000001-0000-4000-8000-000000000001\n")
    assert now_open()[1]["paper"] == "this boot has no record of it being given here: a restored or copied ledger opens nothing"
    os.rename(this_boot.run, this_boot.run + "-empty")                            # and with no record of this boot at all
    assert now_open()[1]["paper"].startswith("this boot's own record of it cannot be read")
    assert sorted(x.split("-")[0] for x in os.listdir(kept)) == ["given", "given", "revoked"]


def test_a_ledger_of_another_machine_and_a_record_written_by_hand_open_nothing(tmp_path, clock, this_boot, control):
    rec = this_boot.give(control, "pilot")
    good = control.get_meta("permission:pilot")
    forged = dict(rec, id="permit-" + "ab" * 8)
    forged["digest"] = permissions.digest(forged)                                 # everything right in it but that it was never given here
    control.set_meta("permission:pilot", json.dumps(forged))
    assert permissions.problem(control, "pilot") == "this boot has no record of it being given here: a restored or copied ledger opens nothing"
    elsewhere = dict(rec, boot="99999999-0000-4000-8000-999999999999")
    elsewhere["digest"] = permissions.digest(elsewhere)
    control.set_meta("permission:pilot", json.dumps(elsewhere))
    assert "on another one" in permissions.problem(control, "pilot")
    # each field of the record changed: with the digest left as it was, and with one made anew
    for k, v in (("until_ts", rec["until_ts"] + 1), ("from_ts", rec["from_ts"] + 1), ("closed", [[NOW, NOW + 1]]), ("use", "paper"), ("basis", BASIS + "."), ("by", "x"),
                 ("research", dict(rec["research"], name="another.pdf")), ("ts", NOW - 1), ("facts", "The read was eligible."), ("opens", permissions.OPENS["paper"]),
                 ("form", 2), ("id", "permit-" + "cd" * 8), ("research", None), ("until_ts", str(rec["until_ts"])), ("closed", None), ("boot", None)):
        changed = dict(rec, **{k: v})
        for text in (json.dumps(changed), json.dumps(dict(changed, digest=permissions.digest(changed)))):
            control.set_meta("permission:pilot", text)
            assert open_now(control) == [], (k, v)
    for k in rec:
        control.set_meta("permission:pilot", json.dumps({x: y for x, y in rec.items() if x != k}))
        assert not opens(control, "pilot"), k
    for raw in ("", "not json", "null", "[]", "5", '"PERMIT"'):
        control.set_meta("permission:pilot", raw)
        assert not opens(control, "pilot")
    control.set_meta("permission:paper", good)                                    # a good record under another use's name
    assert not opens(control, "paper")
    control.set_meta("permission:pilot", good)                                    # and the record itself, put back: in force still
    assert open_now(control) == ["pilot"]
    # this boot's record alone opens nothing, and a changed one closes
    mark = os.path.join(this_boot.run, f"given-{rec['id']}")
    with open(mark, "w") as fh:
        fh.write("0" * 64 + "\n")
    assert not opens(control, "pilot")
    os.remove(mark)
    os.symlink("/etc/hostname", mark)
    assert not opens(control, "pilot")


def test_a_record_this_build_would_not_make_opens_nothing_whatever_its_digest_and_this_boots_mark_say(control, this_boot):
    """As after an update that changed a text or a limit: what the owner confirmed is then not what this build would open.
    Everything about the record is right but the one thing named, its own digest and this boot's mark included."""
    def on_record(under="paper", **changed) -> dict:
        rec = {**this_boot.terms(control, "paper"), **changed}
        rec["digest"] = permissions.digest(rec)
        control.set_meta(f"permission:{under}", json.dumps(rec, sort_keys=True))
        permissions._put_given(rec, ())
        return rec

    def away(rec):
        control.db.execute("DELETE FROM meta WHERE k='permission:paper'")
        os.unlink(os.path.join(this_boot.run, f"given-{rec['id']}"))
    rec = on_record()
    assert open_now(control) == ["paper"]                                         # written like this, a right one does open
    away(rec)
    for changed in (dict(facts=permissions.FACTS + " And more."), dict(opens=permissions.OPENS["paper"] + " And more."), dict(until_ts=NOW + 31 * DAY + 1),
                    dict(until_ts=NOW), dict(from_ts=NOW - 1), dict(from_ts=NOW + 7 * DAY + 1, until_ts=NOW + 8 * DAY), dict(form=2), dict(closed=[[2, 1]]), dict(closed=None),
                    dict(closed_before=[[2, 1]]), dict(closed_before=None), dict(basis="because"), dict(by=" "), dict(research=None), dict(research={"name": "part1.pdf", "sha256": "5e" * 31})):
        rec = on_record(**changed)
        assert open_now(control) == [] and "under another build's words or limits, was changed, or cannot be read: read the terms and give it again" in permissions.problem(
            control, "paper"), changed
        with pytest.raises(permissions.NotPermitted, match="not the terms this build made"):
            permissions.give(control, rec, permissions.phrase(rec))
        away(rec)
    on_record(under="pilot", opens=permissions.OPENS["pilot"])                    # the visible paper's, put in the pilot's place
    assert open_now(control) == [] and "was changed, or cannot be read" in permissions.problem(control, "pilot")


def test_this_boots_record_is_written_once_follows_no_link_and_is_read_by_the_group(control, this_boot, monkeypatch):
    old = os.umask(0o077)                                                         # as sudo may leave it
    try:
        trap, real = os.path.join(this_boot.tmp, "elsewhere"), permissions._new_file
        for name, late in (("given-{}", False), ("given-{}.new", False), ("given-{}", True)):      # planted before, or in the middle of the write
            rec = this_boot.terms(control, "paper")
            link = os.path.join(this_boot.run, name.format(rec["id"]))
            if late:
                monkeypatch.setattr(permissions, "_new_file", lambda path, text, link=link: (real(path, text), os.symlink(trap, link)))
            else:
                os.symlink(trap, link)
            with pytest.raises(permissions.NotPermitted, match="could not be written .*it is NOT in force|cannot be read .*so nothing is given"):
                permissions.give(control, rec, permissions.phrase(rec))
            monkeypatch.setattr(permissions, "_new_file", real)
            assert not os.path.exists(trap) and not opens(control, "paper") and control.get_meta("permission:paper") is None
            if os.path.lexists(link):
                os.unlink(link)
            assert os.listdir(this_boot.run) == []                                # no draft is left either
        rec = this_boot.give(control, "diagnostic")
    finally:
        os.umask(old)
    st = os.stat(os.path.join(this_boot.run, f"given-{rec['id']}"))
    assert st.st_mode & 0o777 == 0o640 and st.st_nlink == 1
    for bad in ("permit-XYZ", "../x", "permit-" + "a" * 17, ""):
        with pytest.raises(permissions.NotPermitted):
            permissions._name(bad, "given")


@pytest.mark.parametrize("where", ["the draft", "the link", "after it"])
def test_a_give_that_is_killed_at_any_point_leaves_it_closed(tmp_path, this_boot, clock, where):
    """A process of its own, killed (SIGKILL) while it writes what opens the permission: before the file has its name, and
    after. The ledger has not taken the record, so nothing is open; revoked and given again, it is."""
    path = str(tmp_path / "control.db")
    L.Ledger(path, clock=clock).close()

    def die(*a, **kw):
        os.kill(os.getpid(), signal.SIGKILL)
    pid = os.fork()
    if pid == 0:
        try:
            led = L.Ledger(path, clock=clock)
            rec = this_boot.terms(led, "paper")
            if where == "the draft":
                permissions._new_file = die
            elif where == "the link":
                permissions.os.link = die
            else:
                real = permissions._put_given
                permissions._put_given = lambda *a: (real(*a), die())
            permissions.give(led, rec, permissions.phrase(rec))
        finally:
            os._exit(1)
    assert os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1]) == -signal.SIGKILL
    led = L.Ledger(path, clock=clock)
    assert open_now(led) == [] and permissions.problem(led, "paper") == "none is on record" and counts(led)[1] == 0
    made = [x for x in os.listdir(this_boot.run) if x.startswith("given-") and not x.endswith(".new")]
    assert len(made) == (1 if where == "after it" else 0)
    if made:
        with pytest.raises(permissions.NotPermitted, match="stands: revoke it first"):
            this_boot.give(led, "paper")
        this_boot.revoke(led, "paper")
    this_boot.give(led, "paper")
    assert open_now(led) == ["paper"]
    led.close()


def test_a_ledger_that_does_not_take_it_leaves_nothing_behind_on_this_boot(control, this_boot, monkeypatch):
    """The commit itself fails, after this boot's file was made: the file goes again, and the owner is told what happened."""
    real = control.tx

    @contextlib.contextmanager
    def fails():
        with real() as db:
            yield db
            raise sqlite3.OperationalError("disk I/O error")
    before = counts(control)
    with monkeypatch.context() as m:
        m.setattr(control, "tx", fails)
        with pytest.raises(permissions.NotPermitted, match="the control ledger could not be written .*disk I/O error.*: it is NOT in force, and nothing was recorded"):
            this_boot.give(control, "paper", closed=[(NOW, NOW + 1)])
    assert os.listdir(this_boot.run) == [] and counts(control) == before and open_now(control) == []
    this_boot.give(control, "paper")
    assert open_now(control) == ["paper"] and permissions.closed_intervals(control) == []


def test_blind_and_visible_exclude_each_other_whichever_ledger_each_was_written_into(tmp_path, this_boot, clock):
    """Two state folders on one machine: what stands is read from this boot's own record, which both share."""
    here, there = (L.Ledger(str(tmp_path / f"{n}.db"), clock=clock) for n in ("here", "there"))
    early = {u: this_boot.terms(there, u) for u in ("paper", "pilot")}             # terms shown before, and confirmed after
    this_boot.give(here, "blind")
    for use in ("paper", "pilot"):
        with pytest.raises(permissions.NotPermitted, match="cannot stand beside blind observation: the rule's results would be seen. Revoke blind first"):
            this_boot.terms(there, use)
        with pytest.raises(permissions.NotPermitted, match="cannot stand beside blind observation"):
            permissions.give(there, early[use], permissions.phrase(early[use]))
    with pytest.raises(permissions.NotPermitted) as e:                            # and the gate of an ordinary run says what to do about it
        permissions.require(there, "paper")
    assert str(e.value).endswith("Blind observation was given on this boot: nothing whose results can be read runs beside it. A blind run is the observe run previewed with --blind")
    this_boot.give(there, "diagnostic")
    assert (open_now(here), open_now(there)) == (["blind"], ["diagnostic"])
    # both there all the same, as two writes that saw nothing of each other would leave them: each closes the other, whichever ledger is asked
    monkey = this_boot.terms(here, "history")                                     # any good record of this boot; its use and words are changed below
    rec = {**monkey, "use": "paper", "opens": permissions.OPENS["paper"], "research": this_boot.STATEMENT}
    rec["digest"] = permissions.digest(rec)
    there.set_meta("permission:paper", json.dumps(rec, sort_keys=True))
    permissions._put_given(rec, ())
    assert permissions.problem(there, "paper") == "blind observation was given on this boot too, and each excludes the other: revoke one of them"
    assert permissions.problem(here, "blind") == "visible paper was given on this boot too, and each excludes the other: revoke one of them"
    assert (open_now(here), open_now(there)) == ([], ["diagnostic"])
    this_boot.revoke(here, "paper")                                               # from either ledger: it is this boot's record that closes it
    assert (open_now(here), open_now(there)) == (["blind"], ["diagnostic"]) and permissions.problem(there, "paper") == "it was revoked on this boot"
    here.close(), there.close()


# ------------------------------------------------------------------------------------------------ a closed interval belongs to the machine
def test_a_closed_interval_is_kept_by_every_permission_and_for_good(tmp_path, this_boot, clock):
    """Named once, with any one of them: those given before it, those given after it and those of the next boot keep it,
    whatever becomes of the one it was named with."""
    path = str(tmp_path / "control.db")
    control = L.Ledger(path, clock=clock)
    older = _copy(path, tmp_path / "older.db")
    a, b = NOW + 2 * HOUR, NOW + 3 * HOUR
    this_boot.give(control, "history")
    early = permissions.require(control, "history")                               # a pass from before it was named, as an armed pilot holds one
    this_boot.give(control, "diagnostic", closed=[(a, b)])
    later = this_boot.give(control, "paper")
    assert later["closed"] == [] and later["closed_before"] == [[a, b]]

    def open_at(ms) -> list:
        clock.t = ms
        try:
            return open_now(control)
        finally:
            clock.t = NOW
    assert open_at(a - 1) == ["diagnostic", "history", "paper"] == open_at(b) and open_at(a) == [] == open_at(b - 1)
    assert early.closed == () and [early.ended(x) for x in (a - 1, a, b - 1, b, b + HOUR)] == [None, *["a closed interval began at 2027-01-05 17:01:00 UTC"] * 4]
    this_boot.revoke(control, "diagnostic")
    assert open_at(a) == [] and permissions.closed_intervals(control) == ["2027-01-05 17:01:00 UTC to 2027-01-05 18:01:00 UTC"]
    this_boot.again()                                                             # the next boot: nothing is given, and the list is still on record
    assert permissions.closed_intervals(control) == ["2027-01-05 17:01:00 UTC to 2027-01-05 18:01:00 UTC"]
    this_boot.give(control, "paper", closed=[(b, b + HOUR), (a - 60_000, a + 1)])         # touching, and overlapping: one interval
    assert permissions.closed_intervals(control) == ["2027-01-05 17:00:00 UTC to 2027-01-05 19:01:00 UTC"]
    assert open_at(a - 60_001) == ["paper"] == open_at(b + HOUR) and open_at(a - 60_000) == [] == open_at(b + HOUR - 1)
    # an older copy of the ledger put back during this boot: this boot's own files still hold it
    control.close()
    _put_back(older, path)
    control = L.Ledger(path, clock=clock)
    assert control.get_meta("permission:closed") is None and permissions.closed_intervals(control) == ["2027-01-05 17:00:00 UTC to 2027-01-05 19:01:00 UTC"]
    this_boot.revoke(control, "paper")                                            # and so does the file of one that was revoked
    assert permissions.closed_intervals(control) == ["2027-01-05 17:00:00 UTC to 2027-01-05 19:01:00 UTC"]
    rec = this_boot.give(control, "history")
    assert rec["closed_before"] == [[a - 60_000, b + HOUR]] == json.loads(control.get_meta("permission:closed"))["spans"]
    assert open_at(a) == [] and open_at(b + HOUR) == ["history"]
    # a list that cannot be read: nothing is open, and nothing is given
    good = control.get_meta("permission:closed")
    for raw in ("not json", "[]", "{}", json.dumps({"form": 1, "spans": [[2, 1]]}), json.dumps({"form": 1, "spans": [[1, "2"]]}), json.dumps({"form": 2, "spans": []}), ""):
        control.set_meta("permission:closed", raw)
        assert open_now(control) == [] and permissions.problem(control, "history") == "the list of closed intervals on record cannot be read, so nothing is open"
        with pytest.raises(permissions.NotPermitted, match="the list of closed intervals on record cannot be read, so nothing is given"):
            this_boot.terms(control, "diagnostic")
        assert permissions.closed_intervals(control) == ["the list on record cannot be read, so nothing is open"]
    control.set_meta("permission:closed", good)
    assert open_now(control) == ["history"]
    control.close()


def test_what_opens_by_itself_later_is_said(control, this_boot, clock):
    """A permission that is not open now and will open without anything more from the owner: the time is shown."""
    this_boot.give(control, "diagnostic", from_ts=NOW + HOUR, until_ts=NOW + 9 * HOUR, closed=[(NOW + HOUR, NOW + 2 * HOUR), (NOW + 2 * HOUR, NOW + 3 * HOUR)])
    this_boot.give(control, "paper", until_ts=NOW + 3 * HOUR)
    this_boot.give(control, "pilot", closed=[(NOW - DAY, NOW - DAY + 1)])
    st = permissions.state(control)
    assert st["diagnostic"]["open"] is False and st["diagnostic"]["opens_by_itself"] == "2027-01-05 18:01:00 UTC"       # its beginning lies in one, which leads into the next
    assert st["paper"]["open"] is True and "opens_by_itself" not in st["paper"] and "opens_by_itself" not in st["history"]
    clock.t = NOW + 90 * 60_000
    st = permissions.state(control)
    assert st["paper"]["open"] is False and "opens_by_itself" not in st["paper"]      # its end is the interval's: it never opens again
    assert st["pilot"]["opens_by_itself"] == "2027-01-05 18:01:00 UTC" and st["history"] == {"open": False, "why": "none is on record"}
    this_boot.revoke(control, "pilot")
    assert "opens_by_itself" not in permissions.state(control)["pilot"]


@contextlib.contextmanager
def _cannot_be_read(what, control, this_boot, clock):
    """One moment at which something the gate looks at is not to be had; afterwards all is as it was."""
    with pytest.MonkeyPatch.context() as m:
        def fails(name, err, only=""):
            real = getattr(os, name)

            def call(path, *a, **kw):
                if str(path).startswith(this_boot.run) and only in str(path):
                    raise OSError(err, os.strerror(err))
                return real(path, *a, **kw)
            m.setattr(permissions.os, name, call)
        if what == "the folder, for want of a descriptor":
            fails("listdir", errno.EMFILE)
        elif what == "the folder, for an error of the disk":
            fails("lstat", errno.EIO)
        elif what == "its own file, for want of a descriptor":
            fails("open", errno.EMFILE, "given-")
        elif what == "which boot this is":
            m.setattr(guards, "BOOT_ID_PATH", this_boot.id_path + "-none")
        elif what == "the time, which stands before its beginning":
            m.setattr(clock, "t", NOW - 60_000)
        elif what == "the list of closed intervals":
            control.set_meta("permission:closed", "not json")
        elif what == "the ledger":
            os.rename(control.path, control.path + "-away")
        yield
        if what == "the list of closed intervals":
            control.db.execute("DELETE FROM meta WHERE k='permission:closed'")
        if what == "the ledger":
            os.rename(control.path + "-away", control.path)


CANNOT_BE_READ = {
    "the folder, for want of a descriptor": "this boot's own record of it cannot be read (FOLDER)",
    "the folder, for an error of the disk": "this boot's own record of it cannot be read (FOLDER)",
    "its own file, for want of a descriptor": "a file of this boot's own record cannot be read (FOLDER)",
    "which boot this is": "this boot of the machine cannot be identified",
    "the time, which stands before its beginning": "it was given at 2027-01-05 15:01:00 UTC, and this machine's clock is behind that",
    "the list of closed intervals": "the list of closed intervals on record cannot be read, so nothing is open",
    "the ledger": "no control ledger to read an acknowledgment or a permission from",
}


def test_what_cannot_be_read_at_a_moment_closes_the_gate_and_is_not_taken_for_the_end_of_a_permission(control, this_boot, clock):
    """`CannotTell`, which is a `NotPermitted`: nothing is open, and nobody took the permission back. What did end it, or never
    gave one, is never called that, and neither is a gate that needs two uses of which one is closed for good."""
    this_boot.every_ledger_reads(clock)
    this_boot.give(control, "paper", until_ts=NOW + 5 * HOUR)
    this_boot.give(control, "pilot", from_ts=NOW + HOUR, until_ts=NOW + 4 * HOUR)

    def refused(*uses) -> tuple:
        with pytest.raises(guards.NotReleased) as e:
            permissions.require_file(control.path, uses)
        return type(e.value), str(e.value)
    for what, why in CANNOT_BE_READ.items():
        assert permissions.require_file(control.path, "paper").uses == ("paper",), what
        with _cannot_be_read(what, control, this_boot, clock):
            kind, said = refused("paper")
            assert kind is permissions.CannotTell and why.replace("FOLDER", this_boot.run) in said, (what, said)
            assert refused("paper", "pilot")[0] is permissions.CannotTell, what
            if what != "the ledger":                                              # (the ledger says of `history` that none is on record)
                assert refused("paper", "history")[0] is permissions.NotPermitted, what
    assert permissions.require_file(control.path, "paper").uses == ("paper",) and open_now(control) == ["paper"]
    assert refused("paper", "pilot")[0] is permissions.CannotTell                 # the one that begins later begins by itself
    this_boot.give(control, "diagnostic", closed=[(NOW + 10 * 60_000, NOW + 20 * 60_000)])
    given = os.path.join(this_boot.run, f"given-{json.loads(control.get_meta('permission:paper'))['id']}")

    def moved(ms):
        clock.t = ms
        return refused("paper")
    over = {"a closed interval": moved(NOW + 10 * 60_000), "its end": moved(NOW + 5 * HOUR)}
    clock.t = NOW
    os.rename(given, given + "-away")
    over["no record of it on this boot"] = refused("paper")
    os.rename(given + "-away", given)
    good = control.get_meta("permission:paper")
    control.set_meta("permission:paper", good.replace("made up, in a test", "another reason, in a test"))
    over["a record that was changed"] = refused("paper")
    control.set_meta("permission:paper", good)
    assert permissions.require_file(control.path, "paper")
    this_boot.revoke(control, "paper")
    over["revoked"], over["one of two revoked"] = refused("paper"), refused("paper", "pilot")
    this_boot.give(control, "paper")
    this_boot.again()
    over["a restart of the machine"] = refused("paper")
    assert {what: kind for what, (kind, _said) in over.items()} == dict.fromkeys(over, permissions.NotPermitted)


def test_what_ran_under_one_look_goes_on_under_the_next_only_when_nothing_closed_it_in_between(control, this_boot, clock):
    """`Pass.follows`: the gate was open at both looks, and a run may be busy for longer than it takes to close and open it."""
    def look(ms=0):
        clock.t += ms
        return permissions.require(control, ("paper", "pilot"))
    this_boot.give(control, "paper", "pilot")
    first, again = look(), look(1_000)
    assert again.follows(first) is None and again.follows(again) is None
    a = clock.t
    this_boot.give(control, "diagnostic", closed=[(a + 200, a + 500)])            # shorter than the second between two looks
    before, after = look(), look(1_000)
    said = f"a closed interval has passed since it last looked, {permissions._span(a + 200, a + 500)}"
    assert after.follows(before) == said == after.follows(again)                  # also when the earlier look did not know of it yet
    assert look(1).follows(after) is None and look(60_000).follows(after) is None                 # it is behind the later look: nothing more to say
    clock.t = a + 500
    at_its_end = look()
    assert at_its_end.follows(before) == said and look(1_000).follows(at_its_end) is None
    this_boot.revoke(control, "diagnostic")
    this_boot.give(control, "diagnostic", closed=[(NOW - DAY, NOW - DAY + HOUR)])                 # a time that was over long before
    assert look(1_000).follows(at_its_end) is None
    for use in ("pilot", "paper"):
        last = look(1_000)
        this_boot.revoke(control, use)
        this_boot.give(control, use)
        assert look().follows(last) == "a permission it stood on was revoked, and given again: that is another one", use
    (this_boot.tmp / "old").mkdir()                                               # the old acknowledgment, offline: it names no permission and keeps no interval
    old = L.Ledger(this_boot.from_before(lambda: control_file(this_boot.tmp / "old")), readonly=True, clock=clock)
    one, two = this_boot.from_before(lambda: [permissions.require(old, "paper") for _ in range(2)])
    assert one.released and one.given == () and two.follows(one) is None
    old.close()


def test_an_armed_pilot_finds_everything_that_ends_what_it_stands_on(control, this_boot, clock):
    """`Pass.ended`, which reads this boot's own record alone: the ledger is closed here, and nothing below needs it."""
    this_boot.give(control, "paper", until_ts=NOW + 5 * HOUR)
    recs = {"paper": json.loads(control.get_meta("permission:paper")), "pilot": this_boot.give(control, "pilot", until_ts=NOW + 4 * HOUR)}
    p = permissions.require(control, ("paper", "pilot"))
    other = L.Ledger(str(this_boot.tmp / "another.db"), clock=clock)
    control.close()
    assert p.ended(NOW) is None and p.ended(NOW + 4 * HOUR - 1) is None
    assert p.ended(NOW + 4 * HOUR) == "the permission for visible paper and the pilot ended at 2027-01-05 19:01:00 UTC"
    mine = {u: os.path.join(this_boot.run, f"given-{r['id']}") for u, r in recs.items()}
    whole = open(mine["pilot"]).read()
    for broken in (None, "", "{}", whole.replace(recs["pilot"]["digest"], "0" * 64)):
        os.remove(mine["pilot"])
        if broken is not None:
            with open(mine["pilot"], "w") as fh:
                fh.write(broken)
        else:
            open(mine["pilot"] + ".new", "w").close()                              # (a draft is no file of it)
        assert p.ended(NOW) == "this boot's record of the permission for the pilot is gone, or was changed", broken
        if broken is None:
            os.remove(mine["pilot"] + ".new")
            open(mine["pilot"], "w").close()
    with open(mine["pilot"], "w") as fh:
        fh.write(whole)
    assert p.ended(NOW) is None
    with open(os.path.join(this_boot.run, "given-permit-" + "7" * 16), "w") as fh:          # one that cannot be read: it may be any of them, so nothing stands
        fh.write("{}")
    assert p.ended(NOW) == "a file of this boot's record of the permissions cannot be read"
    os.remove(os.path.join(this_boot.run, "given-permit-" + "7" * 16))
    this_boot.give(other, "diagnostic", closed=[(NOW + HOUR, NOW + 2 * HOUR)])      # named since, with another one, in another ledger even
    assert p.ended(NOW + HOUR - 1) is None and p.ended(NOW + HOUR) == "a closed interval began at 2027-01-05 16:01:00 UTC" == p.ended(NOW + 3 * HOUR)
    this_boot.give(other, "history", closed=[(NOW - DAY, NOW)])                     # one that was over when it looked ends nothing
    assert p.ended(NOW + HOUR - 1) is None
    this_boot.revoke(other, "history")
    blind = {**this_boot.terms(other, "history"), "use": "blind"}
    permissions._put_given(blind, ())                                             # forced in: a blind permission beside these
    assert p.ended(NOW) == "a permission was given that excludes visible paper"
    os.remove(os.path.join(this_boot.run, f"given-{blind['id']}"))
    this_boot.revoke(other, "paper")
    assert p.ended(NOW) == "the permission for visible paper was revoked"
    os.rename(this_boot.run, this_boot.run + "-gone")
    assert p.ended(NOW) == "this boot's own record of the permissions cannot be read"
    other.close()


# ------------------------------------------------------------------------------------------------ the old form, closed
def test_the_old_acknowledgment_opens_nothing_in_a_process_that_was_not_started_offline(tmp_path, clock, monkeypatch, capsys):
    path = str(tmp_path / "control.db")
    led = L.Ledger(path, clock=clock)
    guards.ack_release(led, guards.RELEASE_STATEMENT, "owner", read_completed_ms=guards.READ_SCHEDULED_MS, evidence="made up, in a test")
    assert permissions.require(led).released and permissions.require(led, USES).released          # offline: the rehearsals of a later, eligible read
    monkeypatch.setattr(guards, "STARTED_OFFLINE", False)                         # the same record, read on a server
    assert guards.release_problem(led.get_meta("release_ack")) == guards.RELEASE_CLOSED
    for uses in ((), *((u,) for u in USES)):
        with pytest.raises(guards.NotReleased):
            permissions.require(led, uses)
    with pytest.raises(guards.NotReleased, match="ineligible for it"):
        guards.ack_release(led, guards.RELEASE_STATEMENT, "owner", read_completed_ms=guards.READ_SCHEDULED_MS, evidence="made up, in a test")
    led.close()


def test_the_old_acknowledgment_is_never_written_into_the_servers_own_records(tmp_path, monkeypatch):
    """Nothing here would open on it, but a build from before this one, put back later, would. So a rehearsal on the server
    (`kt-offline`) cannot leave one in the engine's ledger: not by its path, nor by any other way to the same file."""
    server, folder = tmp_path / "var-lib-kt", tmp_path / "a-rehearsal"
    (server / "state").mkdir(parents=True)
    folder.mkdir()
    os.symlink(server / "state", tmp_path / "a-way-round")
    monkeypatch.setattr(guards, "SERVER_RECORDS", str(server) + "/")

    def ack(path) -> str | None:
        led = L.Ledger(str(path), clock=Clock(NOW))
        try:
            guards.ack_release(led, guards.RELEASE_STATEMENT, "owner", read_completed_ms=NOW - DAY, evidence="made up, in a test of the old form")
        except guards.NotReleased as e:
            assert led.get_meta("release") is None and counts(led)[1] == 0
            return str(e)
        finally:
            led.close()
        return None
    monkeypatch.chdir(server / "state")
    for path in (server / "state" / "control.db", tmp_path / "a-way-round" / "control.db", server / "state" / ".." / "state" / "control.db", "control.db"):
        assert "never written into the server's own records" in (ack(path) or ""), path
    assert ack(folder / "control.db") is None                                     # a rehearsal's own folder takes it
    assert guards.SERVER_RECORDS != "/var/lib/kt/" and os.listdir(folder)


def test_a_real_process_of_the_server_refuses_the_old_form_and_one_made_offline_opens_nothing_there(tmp_path):
    """Two real processes on one ledger: one started offline records the old form; one started as on the server (no
    KT_OFFLINE) refuses it on both sides, and its status shows every permission closed. Neither contacts anything."""
    cfg = tmp_path / "kt.toml"
    (tmp_path / "state").mkdir()
    cfg.write_text(f'state_dir = "{tmp_path / "state"}"\nartifacts_dir = "{tmp_path / "artifacts"}"\n')
    base = {k: v for k, v in os.environ.items() if not k.startswith(("KT_", "KALSHI_"))} | {"PYTHONPATH": SRC}

    def kt(*argv, **env):
        return subprocess.run([sys.executable, "-m", "kalshi_trading", "--config", str(cfg), *argv], env=base | env, capture_output=True, text=True, timeout=60,
                              stdin=subprocess.DEVNULL)
    ack = ("ack-release", "--by", "owner", "--read-completed", "2026-12-30T00:41:00Z", "--evidence", "made up, in a test: nothing was read", "--statement", guards.RELEASE_STATEMENT)
    out = kt(*ack, KT_OFFLINE="1")
    assert out.returncode == 0, out.stdout + out.stderr
    assert json.loads(kt("status", KT_OFFLINE="1").stdout)["release_acknowledged"] is True
    st = json.loads(kt("status").stdout)
    assert st["release_acknowledged"] is False and "closed in this build" in st["release_problem"]
    assert {u: p["open"] for u, p in st["permissions"].items()} == {u: False for u in USES}
    out = kt(*ack)
    assert out.returncode == 2 and "closed in this build" in out.stdout + out.stderr
    out = kt("permit", "give", "diagnostic", "--until", "2030-01-01T00:00:00Z", "--basis", BASIS, "--by", "owner")
    assert out.returncode == 2 and "given" not in out.stdout                      # no terminal, and no record of this boot to write
    assert kt("permit", "status").returncode == 0


SRC = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src")
CTTY = "import fcntl, os, sys, termios; fcntl.ioctl(0, termios.TIOCSCTTY, 0); os.execv(sys.executable, [sys.executable] + sys.argv[1:])"


def at_a_terminal(argv, env, answer, timeout=60.0) -> tuple[int, str]:
    """One command on a real terminal of its own. Once it shows its line, `answer(line)` is typed, and Enter."""
    master, slave = os.openpty()
    try:
        p = subprocess.Popen([sys.executable, "-c", CTTY, "-m", "kalshi_trading", *argv], stdin=slave, stdout=slave, stderr=slave, env=env, start_new_session=True)
    finally:
        os.close(slave)
    shown, typed, end = bytearray(), False, time.monotonic() + timeout
    try:
        while time.monotonic() < end:
            if select.select([master], [], [], 0.2)[0]:
                try:
                    b = os.read(master, 65536)
                except OSError:
                    break
                if not b:
                    break
                shown.extend(b)
            elif p.poll() is not None:
                break
            line = re.search(rb"(PERMIT [a-z]+ [0-9a-f]{16}).*give nothing\): ", bytes(shown), re.S)
            if line and not typed:
                typed = True
                os.write(master, answer(line.group(1).decode()).encode() + b"\r")
        else:
            p.kill()
        return p.wait(timeout=20), shown.decode("utf-8", "replace").replace("\r\n", "\n")
    finally:
        os.close(master)


def test_given_at_a_real_terminal_it_holds_for_every_process_of_this_boot_and_for_no_other_boot(tmp_path):
    """The command itself, in processes of their own, with this machine's real boot id and clock (offline, and with the
    test's own folder as this boot's record)."""
    cfg = tmp_path / "kt.toml"
    for folder in ("state", "run", "another"):
        (tmp_path / folder).mkdir()
    cfg.write_text(f'state_dir = "{tmp_path / "state"}"\nartifacts_dir = "{tmp_path / "artifacts"}"\n')
    base = {k: v for k, v in os.environ.items() if not k.startswith(("KT_", "KALSHI_"))} | {"PYTHONPATH": SRC}
    here = base | {"KT_OFFLINE": "1", "KT_TEST_PERMIT_DIR": str(tmp_path / "run")}

    def status(env):
        out = subprocess.run([sys.executable, "-m", "kalshi_trading", "--config", str(cfg), "permit", "status"], env=env, capture_output=True, text=True, timeout=60,
                             stdin=subprocess.DEVNULL)
        return out.returncode, (json.loads(out.stdout) if out.returncode == 0 else out.stdout + out.stderr)
    until = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + 7200))
    give = ["--config", str(cfg), "permit", "give", "diagnostic", "--until", until, "--basis", BASIS, "--by", "owner"]
    code, text = at_a_terminal(give, here, lambda line: line[:-1])               # one character short
    assert code == 2 and "the line typed is not the one shown: nothing was recorded" in text
    assert status(here)[1]["diagnostic"] == {"open": False, "why": "none is on record"}
    code, text = at_a_terminal(give, here, lambda line: line)
    assert code == 0 and "given: feed diagnostics" in text and permissions.FACTS[:60] in text, text
    line = re.search(r"PERMIT diagnostic [0-9a-f]{16}", text).group(0)
    assert text.count(line) == 1                                                  # shown once; what was typed is never echoed
    code, st = status(here)
    assert code == 0 and st["diagnostic"]["open"] is True and [u for u in USES if st[u]["open"]] == ["diagnostic"]
    code, st = status(here | {"KT_TEST_PERMIT_DIR": str(tmp_path / "another")})    # the same ledger where this boot has no record of it
    assert code == 0 and st["diagnostic"]["why"].startswith("this boot has no record of it being given here")
    code, st = status(base)                                                       # a process of the server: this build's own folder, which holds nothing of it
    assert code == 0 and st["diagnostic"]["open"] is False
    code, said = status(base | {"KT_TEST_PERMIT_DIR": str(tmp_path / "run")})      # and the test's folder is refused there
    assert code == 2 and "KT_TEST_PERMIT_DIR is for offline tests only" in said
    code, text = at_a_terminal(["--config", str(cfg), "permit", "revoke", "diagnostic", "--by", "owner", "--why", BASIS], here, lambda line: line)
    assert code == 0 and "revoked: feed diagnostics" in text and status(here)[1]["diagnostic"]["why"] == "it was revoked"


# ------------------------------------------------------------------------------------------------ every gate asks for its own
class Reached(Exception):
    """The gate let the call pass: the next thing it does was reached."""


class Gates:
    """A state folder in which every precondition but the permission is met by a made-up record or a stand-in, so that what
    refuses is the permission, and what does not refuse reaches the next step. Each method: None when its permission gate
    opened, the refusal's text otherwise."""

    def __init__(self, tmp_path, monkeypatch, this_boot, clock):
        self.tmp, self.clock, self.path = tmp_path, clock, str(tmp_path / "control.db")
        self.art = str(tmp_path / "artifacts")
        os.makedirs(self.art)
        digest = "ab" * 32
        with open(os.path.join(self.art, "APPROVED_MODEL.json"), "w") as fh:
            json.dump({"version": "strategy-a-v1", "outer_sha256": digest, "path": self.art, "reviewed_by": "owner", "scope": list(im.LIMITED_SCOPE)}, fh)
        im.approve_real_money(self.art, digest, im.REAL_MONEY_STATEMENT.format(d16=digest[:16]), "owner")
        monkeypatch.setattr(shadow, "parity_blocker", lambda artifacts_dir, pin: None)
        monkeypatch.setattr(warmup, "ADOPTED", True)                              # a hypothetical: so that its own permission gate is reached
        monkeypatch.delenv("KT_OFFLINE")                                          # the transports are fakes, and conftest forbids every socket
        this_boot.every_ledger_reads(clock)
        self.led = L.Ledger(self.path, clock=clock)
        grant_all(self.led)
        self.stops = [str(tmp_path / "STOP"), str(tmp_path / "exec-STOP")]
        for p in self.stops:
            open(p, "w").close()
        self.feeds = {name: (True, "made up") for name in shadow.INPUTS}
        self.sh = L.Ledger(str(tmp_path / "shadow.db"), clock=clock)
        self.bf = L.Ledger(str(tmp_path / "backfill.db"), clock=clock)

    def close(self):
        for led in (self.led, self.sh, self.bf):
            led.close()

    @staticmethod
    def refused(call, *later):
        """The permission gate's refusal, or None when the call got past it (and then failed on one of `later`, or not)."""
        try:
            call()
        except guards.NotReleased as e:
            return str(e)
        except (Reached, guards.DataNotGranted, *later) as e:
            return str(e) if "release: " in str(e) else None
        return None

    # the activities, each through the function its command calls
    def feed_check(self):
        why = feed_check.refusal(state_dir=str(self.tmp), artifacts_dir=self.art, seconds=60, permission=BASIS, stop_files=self.stops)
        return why if why and why.startswith("release:") else None

    def options_health(self):
        why = options_diagnostic.refusal(control_path=self.path, seconds=60, permission=BASIS, stop_files=self.stops, route={"enabled": True, "server_region": "US-OH"})
        return why if why and why.startswith("release:") else None

    def backfill_preview(self):
        return self.refused(lambda: backfill.preview(self.led, self.bf, str(self.tmp / "spot-minutes.db"), enabled=True, permission=BASIS, open_hours=1),
                            backfill.BackfillBlocked)

    def warmup_exception(self):
        why = warmup.why_not(self.led)
        return why if why == "no permission for history is in force" else None

    def observe_preview(self, **kw):
        return self.refused(lambda: shadow.preview(self.led, self.sh, self.art, env="prod", account="acct", end_ts=self.clock() + HOUR, feed_status=self.feeds,
                                                   **{"phase": "observe", **kw}), shadow.ShadowBlocked)

    def paper_preview(self):
        return self.observe_preview(phase="paper")

    def paper_readiness_with_the_pilots_evaluator(self):
        b = shadow.readiness(self.led, self.art, self.feeds, permits=shadow.permits_for("paper", evaluator=True))["blockers"]
        return next((x for x in b if x.startswith("release:")), None)

    def pilot_gates(self):
        return next((x for x in pilot.gates(self.led, self.art, feed_status=self.feeds) if x.startswith("release:")), None)

    def pilot_standing(self):
        return self.refused(lambda: pilot.standing(self.led, self.clock(), self.clock() + 900_000), pilot.PilotBlocked)

    def live_run(self, phase="observe", **kw):
        class Permit:
            blind = kw.pop("blind", False)

            def require_live(self, now):
                raise Reached("the run's own authorization")
        Permit.phase = phase
        return self.refused(lambda: series.live_run(permit=Permit(), control_path=self.path, shadow_ledger=None, artifacts_dir=self.art, state_dir=str(self.tmp),
                                                    api=None, fees=None, halt=None, **kw))

    def observe_run(self):
        return self.live_run()

    def blind_run(self):
        return self.live_run(blind=True)

    def diagnostic_run(self):
        return self.live_run(data_use="diagnostic")

    def paper_run(self):
        return self.live_run("paper")

    def paper_run_with_the_pilots_evaluator(self):
        return self.live_run("paper", evaluator={"socket_path": "x", "publish_dir": "y"})

    def pilots_own_run(self):
        return self.live_run("paper", use=im.REAL_MONEY)


NEEDS = {
    "feed_check": ("diagnostic",), "options_health": ("diagnostic",), "diagnostic_run": ("diagnostic",),
    "backfill_preview": ("history",), "warmup_exception": ("history",),
    "blind_run": ("blind",),
    "observe_preview": ("paper",), "paper_preview": ("paper",), "observe_run": ("paper",), "paper_run": ("paper",),
    "paper_readiness_with_the_pilots_evaluator": ("paper", "pilot"), "paper_run_with_the_pilots_evaluator": ("paper", "pilot"),
    "pilot_gates": ("paper", "pilot"), "pilot_standing": ("paper", "pilot"), "pilots_own_run": ("paper", "pilot"),
}


@pytest.fixture
def gates(tmp_path, monkeypatch, this_boot, clock):
    g = Gates(tmp_path, monkeypatch, this_boot, clock)
    yield g
    g.close()


@pytest.mark.parametrize("given", [(), *((u,) for u in USES), ("paper", "pilot"), ALL, ("diagnostic", "history", "blind")], ids=lambda g: "+".join(g) or "none")
def test_each_permission_opens_exactly_the_gates_of_its_own_activity(gates, this_boot, given):
    if given:
        this_boot.give(gates.led, *given)
    for name, needs in NEEDS.items():
        why = getattr(gates, name)()
        assert (why is None) is (set(needs) <= set(given)), (name, given, why)
        if why is not None:
            short = [u for u in needs if u not in given]
            assert "sealed" in why or why == "no permission for history is in force", (name, why)
            assert all(permissions.NAMES[u] in why for u in short), (name, why)
    # every connection and every request names what it stands on, and a call that names nothing is never opened
    for u in USES:
        assert (gates.refused(lambda u=u: live.gates_open(gates.path, None, (u,))) is None) is (u in given)
        assert (gates.refused(lambda u=u: live.opener("coinbase", gates.path, connect=_reach, permits=(u,))()) is None) is (u in given)
    for call in (lambda: live.gates_open(gates.path), lambda: live.opener("coinbase", gates.path, connect=_reach)(),
                 lambda: live.open_source("kraken", gates.led, connect=_reach),
                 lambda: LiveLoop(strategy=None, sync=None, ticker=BTC, sink=None, control_ledger=gates.led)):
        assert "sealed" in gates.refused(call)


def _reach(host, path, headers=None):
    raise Reached(host)


def test_every_activity_names_its_permission_in_the_code_that_opens_sources():
    """No call of a guarded transport in the package leaves out what it stands on: one that did could be opened by nothing."""
    root = os.path.dirname(os.path.dirname(live.__file__))
    from test_data_rights import args
    found = {}
    for folder, _dirs, names in os.walk(root):
        for n in names:
            if n.endswith(".py"):
                with open(os.path.join(folder, n)) as fh:
                    text = fh.read()
                text = re.sub(r"(?<!`)``?[^`\n]+`", "", text)                          # not what a docstring names
                for m in re.finditer(r"\blive\.(opener|open_source|listing_fetch|candle_fetch|ladder_candle_fetch|gates_open)\(|(?<!def )\b(options_inputs)\(|"
                                     r"(?<!def )(?<!\.)\b(gates_open|open_source)\(", text):
                    found.setdefault((n, m.group(1) or m.group(2) or m.group(3)), []).append(args(text, m.end()))
    assert set(found) >= {("series.py", "opener"), ("series.py", "listing_fetch"), ("series.py", "candle_fetch"), ("series.py", "ladder_candle_fetch"),
                          ("series.py", "gates_open"), ("series.py", "options_inputs"), ("backfill.py", "candle_fetch"), ("backfill.py", "gates_open"),
                          ("options_diagnostic.py", "options_inputs"), ("live.py", "gates_open"), ("live.py", "open_source")}
    for (n, fn), calls in found.items():
        for a in calls:
            assert re.search(r"\bpermits\b|\bPERMITS\b", a), f"{n}: {fn}({a[:80]})"


# ------------------------------------------------------------------------------------------------ the pass
def test_a_pass_is_made_by_the_gate_alone_and_is_not_changed(control, this_boot):
    this_boot.give(control, "paper", until_ts=NOW + 4 * HOUR, closed=[(NOW + HOUR, NOW + 2 * HOUR)])
    this_boot.give(control, "pilot", until_ts=NOW + 3 * HOUR)
    p = permissions.require(control, ("paper", "pilot"))
    for made in (lambda: permissions.Pass(object(), ("paper",), NOW, True), lambda: permissions.Pass(None, ("paper",), NOW, True)):
        with pytest.raises(TypeError, match="made by permissions.require alone"):
            made()
    for k in ("released", "until", "uses", "another"):
        with pytest.raises(AttributeError):
            setattr(p, k, True)
    permissions.shown(p)                                                           # what the exchange client asks to be shown
    for other in (None, control, "a pass", {"released": True}):
        with pytest.raises((guards.NotReleased, AttributeError)):
            permissions.shown(other)
    assert p.until == NOW + 3 * HOUR and p.words() == "permission for visible paper and the pilot"     # the earlier end counts
    assert p.gap(NOW, NOW + HOUR) is None and p.gap(NOW + 2 * HOUR, NOW + 3 * HOUR) is None
    assert "has a closed interval in that time" in p.gap(NOW, NOW + HOUR + 1) and "has a closed interval" in p.gap(NOW + 2 * HOUR - 1, NOW + 3 * HOUR)
    assert "ends at 2027-01-05 18:01:00 UTC, before 2027-01-05 18:01:00 UTC" in p.gap(NOW + 2 * HOUR, NOW + 3 * HOUR + 1)
    a, b = (NOW + HOUR) // 1000, (NOW + 2 * HOUR) // 1000
    assert [p.touches_closed(*x) for x in ((a - 60, a), (a - 60, a + 1), (a, b), (b - 1, b + 60), (b, b + 60))] == [False, True, True, True, False]
    assert p.first_s(NOW) == NOW // 1000 and p.first_s(NOW + HOUR - 1) == NOW // 1000 and p.first_s(NOW + 2 * HOUR) == b
    assert p.given == tuple((u, r["id"], r["digest"]) for u, r in ((u, json.loads(control.get_meta("permission:" + u))) for u in ("paper", "pilot")))


# ------------------------------------------------------------------------------------------------ closed intervals, protected dates, 5 pm
def test_a_gate_that_needs_two_opens_at_the_later_closes_at_the_earlier_and_keeps_the_closed_intervals_of_both(control, this_boot, clock):
    a, b = [NOW + 3 * HOUR, NOW + 4 * HOUR], [NOW + 5 * HOUR, NOW + 6 * HOUR]
    for first, second in (("paper", "pilot"), ("pilot", "paper")):                # whichever of the two it is
        this_boot.give(control, first, until_ts=NOW + 20 * HOUR, closed=[a])
        this_boot.give(control, second, from_ts=NOW + 2 * HOUR, until_ts=NOW + 10 * HOUR, closed=[b])
        with pytest.raises(permissions.NotPermitted, match="it begins at"):
            permissions.require(control, ("paper", "pilot"))
        clock.t = NOW + 2 * HOUR
        p = permissions.require(control, ("paper", "pilot"))
        assert (p.ts, p.until, p.closed, len(p.given)) == (NOW + 2 * HOUR, NOW + 10 * HOUR, (tuple(a), tuple(b)), 2)
        assert p.first_s(clock.t) == (NOW + 2 * HOUR) // 1000
        clock.t = NOW
        for use in (first, second):
            this_boot.revoke(control, use)


def test_with_every_permission_given_the_protected_dates_and_the_five_pm_events_stay_closed(gates, this_boot, clock):
    this_boot.give(gates.led, *ALL)
    asked = []

    def get(host, path, timeout):
        asked.append(path)
        raise Reached(path)
    window = guards.PROTECTED_START_MS // 1000
    fetch = live.candle_fetch(gates.path, lambda: (window, window + 60), earliest_s=0, get=get, permits=("history",))
    with pytest.raises(live.SourceBlocked, match="protected window"):
        fetch()
    for first in (window, guards.PROTECTED_END_MS // 1000, clock() // 1000 - 3600):    # no run reaches back into it, nor before its permission began
        with pytest.raises(shadow.ShadowBlocked, match="begins no earlier than its permission"):
            shadow.preview(gates.led, gates.sh, gates.art, env="prod", account="acct", end_ts=clock() + HOUR, feed_status=gates.feeds, phase="observe", history_from_s=first)
    close_s = jan(22)                                                             # 17:00 New York on 5 January 2027: the 5 pm event
    parts = fivepm.Policy().narrow({"series_ticker": "KXBTCD", "min_close_ts": close_s - 1800, "max_close_ts": close_s + 1800})
    assert parts and all(not int(q["min_close_ts"]) <= close_s <= int(q["max_close_ts"]) for q in parts)
    assert fivepm.market_excluded(close_s) and fivepm.excluded_closes(jan(20), jan(23)) == [jan(21, 15), jan(21, 30), jan(21, 45), jan(22)]
    assert asked == []


def test_a_closed_interval_is_refused_at_every_gate_and_no_candle_of_one_is_asked_for(gates, this_boot, clock):
    a, b = jan(16) * 1000, jan(17) * 1000
    this_boot.give(gates.led, *ALL, closed=[(a, b)])
    for name, needs in NEEDS.items():
        if "blind" not in needs and name not in ("backfill_preview", "pilot_standing", "observe_preview", "paper_preview"):   # these look ahead (below)
            assert getattr(gates, name)() is None, name
    clock.t = a
    for name, needs in NEEDS.items():
        if "blind" not in needs:
            why = getattr(gates, name)()
            assert why is not None and ("one of the closed intervals, until 2027-01-05 17:00:00 UTC" in why or name == "warmup_exception"), (name, why)
    clock.t = b
    asked = []

    def get(host, path, timeout):
        asked.append(path)
        return 200, b"[]"
    for first, end, ok in ((jan(15, 30), jan(16), True), (jan(15, 30), jan(16, 1), False), (jan(16, 59), jan(17, 5), False), (jan(17), jan(17, 5), True)):
        fetch, of_a_run = [live.candle_fetch(gates.path, lambda f=first, e=end: (f, e), earliest_s=0, get=get, permits=("history",), steps_around=x) for x in (False, True)]
        if ok:
            assert json.loads(fetch())["asked"] == json.loads(of_a_run())["asked"] == [first, end]
        else:
            n = len(asked)
            with pytest.raises(live.SourceBlocked, match="touches a closed interval"):
                fetch()
            assert of_a_run() == "{}" and len(asked) == n       # a run's plan leaves it out from its next second on: no source ends over it
    strikes, told = [], []

    class Api:
        def candles_text(self, tickers, start_ts, end_ts, *, control_ledger):
            strikes.append((start_ts, end_ts))
            return "{}"
    for first, end, ok in ((jan(15, 30), jan(16), True), (jan(15, 30), jan(16, 1), False), (jan(17), jan(17, 5), False), (jan(17, 1), jan(17, 5), True)):   # a candle is named by its END
        told.append(dict(market=BTC, tickers=["KXBTCD-27JAN0513-T100000"], start_ts=first, end_ts=end, round=0))
        fetch = live.ladder_candle_fetch(gates.path, Api(), lambda: told[-1], permits=("paper",))
        n = len(strikes)
        if ok:
            assert json.loads(fetch())["asked"]["start_ts"] == first and strikes[n:] == [(first, end)]
        else:
            assert fetch() == "{}" and len(strikes) == n
    clock.t = jan(18, 30) * 1000
    for first, end, asked, around in ((jan(15), jan(16), [[jan(15), jan(16)]], 0), (jan(15), jan(16, 1), [[jan(15), jan(16)]], 1), (jan(16, 59), jan(17, 5), [[jan(17), jan(17, 5)]], 1),
                                      (jan(17), jan(17, 5), [[jan(17), jan(17, 5)]], 0), (jan(15), jan(17, 5), [[jan(15), jan(16)], [jan(17), jan(17, 5)]], 60), (jan(16), jan(17), None, 60)):
        call = lambda: backfill.preview(gates.led, gates.bf, str(gates.tmp / "spot-minutes.db"), enabled=True, permission=BASIS, open_hours=1, from_s=first, until_s=end)  # noqa: E731
        if asked is None:
            with pytest.raises(backfill.BackfillBlocked, match="every minute of that range lies inside the protected window or a closed interval on record: nothing can be asked"):
                call()
            continue
        p = call()
        assert p["ranges_asked"] == asked and p["minutes_of_closed_intervals_stepped_around"] == around and p["minutes_of_the_protected_window_stepped_around"] == 0
        assert p["minutes_missing_from_the_record"] == sum(b - a for a, b in asked) // 60 and p["can_send_orders"] is False


class Listings:
    """The exchange client's listing read: what was asked, and answers made up for it."""

    def __init__(self, *pages, then=None):
        self.pages, self.then, self.asked = list(pages), then, []

    def markets_text(self, query, *, control_ledger):
        assert isinstance(control_ledger, permissions.Pass) and not control_ledger.released
        self.asked.append(dict(query))
        n = int(query.get("cursor") or 0)
        if self.then is not None:
            self.then(n)
        return json.dumps({"markets": self.pages[n], "cursor": str(n + 1) if n + 1 < len(self.pages) else ""})


def _row(ticker, opens, closes, **more):
    return {"ticker": ticker, "event_ticker": ticker, "open_time": None if opens is None else iso(opens), "close_time": None if closes is None else iso(closes), **more}


def test_a_listing_asks_for_nothing_from_before_the_permission_and_takes_in_nothing_of_a_closed_interval(gates, this_boot, clock):
    """A market's result is in its listing. One that closed before the permission began, or in a closed interval that has
    passed, is neither asked for nor taken in; a strike still open after the interval is one of now."""
    this_boot.give(gates.led, "paper")                                            # at 15:01:00
    series_, ladder_ = roll.Series("KXBTC15M"), roll.Ladder("KXBTCD")
    clock.t = jan(15, 5) * 1000
    quarter = [_row(f"KXBTC15M-{n}", jan(15, 15 * n), jan(15, 15 * n + 15)) for n in range(3)]
    api = Listings(quarter)
    text = live.listing_fetch(gates.path, api, lambda: series_.query(jan(15, 5)), permits=("paper",))()
    assert api.asked[0]["min_close_ts"] == jan(15, 1) > series_.query(jan(15, 5))["min_close_ts"]
    assert json.loads(text)["markets"] == quarter                                 # nothing is taken out where no interval has passed
    # an interval of twenty minutes, 16:00 to 16:20: still ahead at 15:58, when the market that will reach into it is needed
    this_boot.give(gates.led, "diagnostic", closed=[(jan(16) * 1000, jan(16, 20) * 1000)])
    listed = [_row("KXBTC15M-BEFORE", jan(15, 45), jan(16)), _row("KXBTC15M-IN", jan(16), jan(16, 15)), _row("KXBTC15M-PARTLY", jan(16, 15), jan(16, 30)),
              _row("KXBTC15M-LATER", jan(16, 30), jan(16, 45)), _row("KXBTC15M-UNSAID", None, jan(16, 45))]
    clock.t = jan(15, 58) * 1000
    api = Listings(listed)
    assert json.loads(live.listing_fetch(gates.path, api, lambda: series_.query(jan(15, 58)), permits=("paper",))())["markets"] == listed
    # and passed since. At 16:40 no close before 16:25 is asked for any more, and the market of 16:15 was open in it all the same
    for minute, asked in ((22, 20), (40, 25)):
        clock.t = jan(16, minute) * 1000
        api = Listings(listed)
        fetch = live.listing_fetch(gates.path, api, lambda minute=minute: series_.query(jan(16, minute)), permits=("paper",))
        assert [m["ticker"] for m in json.loads(fetch())["markets"]] == ["KXBTC15M-BEFORE", "KXBTC15M-LATER"]  # not one that was open in it, nor one that does not say
        assert api.asked[0]["min_close_ts"] == jan(16, asked)
    clock.t = jan(16, 22) * 1000
    # the hourly strikes: none that closed in it; those of the next close are taken in, though they were open during it
    hours = [_row(f"KXBTCD-{h}-{k}", jan(h) - 86_400, jan(h)) for h in (16, 17, 18) for k in range(2)] + [_row("KXBTCD-ODD", jan(15), jan(16, 20))]
    api = Listings(hours[:3], hours[3:])
    text = live.listing_fetch(gates.path, api, lambda: ladder_.query(jan(16, 22)), pages=True, permits=("paper",))()
    assert [m["ticker"] for m in json.loads(text)["markets"]] == [f"KXBTCD-{h}-{k}" for h in (16, 17, 18) for k in range(2)]
    assert [q["min_close_ts"] for q in api.asked] == [jan(16, 20)] * 2
    # an answer that cannot be held against the interval is discarded whole
    for bad in (_row("KXBTC15M-X", jan(16, 30), None), {"ticker": "KXBTC15M-X", "close_time": 5, "open_time": []}, "a string", None):
        api = Listings([_row("KXBTC15M-LATER", jan(16, 30), jan(16, 45)), bad])
        for kind, pages in ((series_, False), (ladder_, True)):
            with pytest.raises(ExchangeError, match="could not be held against the closed intervals on record; it was discarded unread") as e:
                live.listing_fetch(gates.path, api, lambda kind=kind: kind.query(jan(16, 22)), pages=pages, permits=("paper",))()
            assert "KXBTC15M-X" not in str(e.value)
    # a day later nothing listed can be of that interval: the answer is handed on as it came
    clock.t = jan(18) * 1000 + DAY
    this_boot.revoke(gates.led, "paper")
    this_boot.give(gates.led, "paper")
    api = Listings([{"ticker": "KXBTC15M-AS-IT-CAME", "close_time": "unreadable"}])
    now_s = clock() // 1000
    assert "AS-IT-CAME" in live.listing_fetch(gates.path, api, lambda: series_.query(now_s), permits=("paper",))()


def test_every_page_of_a_listing_asks_the_gate_again(gates, this_boot, clock):
    """Revoked while the first page was on its way: the second is not asked for. So with the part behind a 5 pm event."""
    clock.t = jan(16, 22) * 1000
    for close in (lambda: this_boot.revoke(gates.led, "paper"), lambda: setattr(clock, "t", clock.t + 13 * HOUR)):
        this_boot.give(gates.led, "paper")
        api = Listings([_row("KXBTCD-17-1", jan(15), jan(17))], [_row("KXBTCD-17-2", jan(15), jan(17))], then=lambda n, close=close: close())
        now_s = clock() // 1000
        with pytest.raises(permissions.NotPermitted, match="it was revoked|it ended at"):
            live.listing_fetch(gates.path, api, lambda: roll.Ladder("KXBTCD").query(now_s), pages=True, permits=("paper",))()
        assert len(api.asked) == 1 and "cursor" not in api.asked[0]
    this_boot.revoke(gates.led, "paper")
    clock.t = jan(21, 30) * 1000 + DAY                                            # the 5 pm event of 6 January closes at 22:00: the request is split around it
    this_boot.give(gates.led, "paper")
    now_s, api = clock() // 1000, Listings([], then=lambda n: this_boot.revoke(gates.led, "paper"))
    assert len(fivepm.Policy().narrow(roll.Ladder("KXBTCD").query(now_s))) == 2
    with pytest.raises(permissions.NotPermitted, match="it was revoked"):
        live.listing_fetch(gates.path, api, lambda: roll.Ladder("KXBTCD").query(now_s), pages=True, policy=fivepm.Policy(), permits=("paper",))()
    assert len(api.asked) == 1


def test_the_options_history_asks_for_no_window_that_touches_a_closed_interval(gates, this_boot, clock):
    """The venue is a fake, and its route is one only a test opens."""
    this_boot.give(gates.led, "diagnostic", closed=[(jan(14) * 1000, jan(14, 30) * 1000)])
    guards.grant_data(gates.led, "deribit", ["diagnostic"], basis="made up, in a test", by="owner", regions=["US"], expires_ts=NOW + 7 * DAY)
    asked = []

    def get(host, path, timeout):
        asked.append(path)
        return 200, b"{}"
    inputs = series.options_inputs(gates.path, check=None, now_ms=NOW, get=get, connect=_reach, permits=("diagnostic",),
                                   route={"enabled": True, "server_region": "US-OH"})
    ask = inputs["ask"]
    for first, end, ok in ((jan(13), jan(14), True), (jan(13), jan(14, 1), False), (jan(14, 29), jan(15), False), (jan(14, 30), jan(15), True)):
        params = {"currency": "BTC", "kind": "option", "start_timestamp": first * 1000, "end_timestamp": end * 1000, "count": 1000}
        n = len(asked)
        if ok:
            ask(params)
            assert len(asked) == n + 1
        else:
            with pytest.raises(guards.IsolationError, match="options history: the window touches a closed interval on record; nothing is asked"):
                ask(params)
            assert len(asked) == n


def test_nothing_is_authorized_for_a_time_its_permission_does_not_cover(gates, this_boot, clock):
    """A run, a backfill or a pilot that could not go on to its end is refused at its preview, and again when it is armed."""
    this_boot.give(gates.led, *ALL, until_ts=NOW + 6 * HOUR, closed=[(NOW + 2 * HOUR, NOW + 3 * HOUR)])

    def observe(end_ts, phase="observe"):
        return shadow.preview(gates.led, gates.sh, gates.art, env="prod", account="acct", end_ts=end_ts, feed_status=gates.feeds, phase=phase)
    for end, why in ((NOW + 2 * HOUR + 1, "has a closed interval in that time"), (NOW + 7 * HOUR, "ends at 2027-01-05 21:01:00 UTC, before 2027-01-05 22:01:00 UTC")):
        for phase in ("observe", "paper"):
            with pytest.raises(shadow.ShadowBlocked, match=why):
                observe(end, phase)
    with pytest.raises(backfill.BackfillBlocked, match="has a closed interval in that time.*--open-hours"):
        backfill.preview(gates.led, gates.bf, str(gates.tmp / "spot-minutes.db"), enabled=True, permission=BASIS, open_hours=3)
    for now, end, why in ((NOW, NOW + 2 * HOUR + 1, "closed interval"), (NOW + 5 * HOUR, NOW + 6 * HOUR + 1, "ends at")):
        with pytest.raises(pilot.PilotBlocked, match=why):
            pilot.standing(gates.led, now, end)
    assert pilot.standing(gates.led, NOW, NOW + 2 * HOUR).uses == ("paper", "pilot")
    # approved inside it, and the permission replaced by a shorter one before the arming: refused there, and nothing is armed
    p = observe(NOW + 2 * HOUR)
    this_boot.revoke(gates.led, "paper")
    this_boot.give(gates.led, "paper", until_ts=NOW + HOUR)
    with pytest.raises(shadow.ShadowBlocked, match="ends at 2027-01-05 16:01:00 UTC, before"):
        shadow.arm(gates.led, gates.sh, gates.art, run_id=p["run_id"], approval=p["approval_phrase"], env="prod", account="acct", feed_status=gates.feeds)
    assert shadow.active(gates.sh) is None and gates.led.exposures() == []


@pytest.mark.parametrize("how", ["revoked", "restart"])
def test_what_a_connection_or_request_asks_first_is_refused_by_the_permission_alone(tmp_path, control, clock, this_boot, how):
    """`guards.grants_hold` and `route_holds`, which every connection and request calls in its own thread: with every grant
    standing, a permission that ended since refuses it."""
    path = str(tmp_path / "control.db")
    grant_all(control)
    this_boot.every_ledger_reads(clock)
    guards.grant_data(control, "deribit", ["diagnostic"], basis="made up, in a test", by="owner", regions=["US"], expires_ts=NOW + 7 * DAY)
    first_asked = {"paper": lambda: guards.grants_hold(path, ("coinbase", "kraken"), ("observe",), ("paper",)),
                   "history": lambda: guards.grants_hold(path, ("coinbase_candles",), ("history",), ("history",)),
                   "diagnostic": lambda: guards.route_holds(path, "deribit", "diagnostic", "US-OH", ("diagnostic",))}
    for use, ask in first_asked.items():
        with pytest.raises(permissions.NotPermitted, match="none is on record"):
            ask()
        this_boot.give(control, use)
        assert ask() is None
        this_boot.revoke(control, use) if how == "revoked" else this_boot.again()
        with pytest.raises(permissions.NotPermitted, match="it was revoked" if how == "revoked" else "a restart ends a permission"):
            ask()
        control.db.execute("DELETE FROM meta WHERE k=?", (f"permission:{use}",))


@pytest.mark.parametrize("what", ["the ledger is away", "the ledger is no ledger", "this boot's own record is away", "the boot cannot be told"])
def test_a_source_that_cannot_read_its_gate_is_asked_nothing_and_not_told_that_it_was_closed(tmp_path, control, clock, this_boot, online, monkeypatch, what):
    """The same calls, and the opening of a source, at a moment at which the record itself cannot be read: refused before anything is
    looked up or connected, by the class that says so (`CannotTell`), which a source's thread takes as an attempt that failed."""
    path = str(tmp_path / "control.db")
    grant_all(control)
    this_boot.every_ledger_reads(clock)
    guards.grant_data(control, "deribit", ["diagnostic"], basis="made up, in a test", by="owner", regions=["US"], expires_ts=NOW + 7 * DAY)
    this_boot.give(control, "history", "diagnostic", "paper")
    connected = []
    asks = [lambda: guards.grants_hold(path, ("coinbase", "kraken"), ("observe",), ("paper",)),
            lambda: guards.grants_hold(path, ("coinbase_candles",), ("history",), ("history",)),
            lambda: guards.route_holds(path, "deribit", "diagnostic", "US-OH", ("diagnostic",)),
            live.opener("coinbase", path, connect=lambda *a, **kw: connected.append(a) or types.SimpleNamespace(send_text=len), permits=("paper",))]
    assert [ask() for ask in asks][:3] == [None] * 3 and len(connected) == 1
    control.close()
    if what == "the ledger is away":
        os.rename(path, path + ".away")
    elif what == "the ledger is no ledger":
        for end in ("-wal", "-shm"):
            if os.path.exists(path + end):
                os.unlink(path + end)
        with open(path, "wb") as fh:
            fh.write(b"made up: what a disk left of it " * 400)
    elif what == "this boot's own record is away":
        os.rename(this_boot.run, str(tmp_path / "away"))
    else:
        monkeypatch.setattr(guards, "BOOT_ID_PATH", str(tmp_path / "nowhere"))
    for ask in asks:
        with pytest.raises(permissions.CannotTell, match="BTC modes are sealed: "):
            ask()
    assert len(connected) == 1


def test_a_backfill_is_not_armed_for_a_range_its_present_permission_keeps_closed(gates, this_boot, clock):
    clock.t = jan(18, 30) * 1000
    this_boot.give(gates.led, "history")
    p = backfill.preview(gates.led, gates.bf, str(gates.tmp / "spot-minutes.db"), enabled=True, permission=BASIS, open_hours=1, from_s=jan(15), until_s=jan(17))
    this_boot.revoke(gates.led, "history")
    this_boot.give(gates.led, "history", closed=[(jan(16) * 1000, jan(16, 30) * 1000)])   # replaced since by one that keeps half an hour of it closed
    with pytest.raises(backfill.BackfillBlocked, match="the range approved touches a closed interval of the permission now in force: preview again"):
        backfill.arm(gates.led, gates.bf, run_id=p["run_id"], approval=p["approval_phrase"], enabled=True)
    assert backfill.active(gates.bf) is None


# ------------------------------------------------------------------------------------------------ runs that are going
def _closes(this_boot, w, use, how):
    """A call that closes `use` while a run goes on: a revocation in the ledger, or the clock reaching its end or a closed
    interval (given beforehand, two seconds ahead)."""
    if how == "revoked":
        return lambda: this_boot.revoke(w.control, use, clock=w.clock)
    return lambda: None


def _given_for(this_boot, w, use, how, **kw):
    t = w.clock()
    if how == "ended":
        kw["until_ts"] = t + 4_000
    if how == "a closed interval":
        kw["closed"] = [(t + 4_000, t + HOUR)]
    return this_boot.give(w.control, use, clock=w.clock, **kw)


SAID = {"revoked": "it was revoked", "ended": "it ended at", "a closed interval": "one of the closed intervals"}


@pytest.fixture
def online(monkeypatch):
    monkeypatch.delenv("KT_OFFLINE")
    monkeypatch.setattr(shadow, "parity_blocker", lambda artifacts_dir, pin: None)


@pytest.mark.parametrize("how", sorted(SAID))
def test_an_observe_run_ends_within_a_second_of_its_permission_closing(tmp_path, online, this_boot, how, monkeypatch):
    w = this_boot.from_before(lambda: FakeWorld(tmp_path))                        # (the old acknowledgment in it opens nothing here)
    this_boot.every_ledger_reads(w.clock)
    with pytest.raises(permissions.NotPermitted, match="visible paper: none is on record"):
        w.run(permit_for(), lambda a: True, artifacts=str(tmp_path / "artifacts"))
    assert (w.sockets, w.gets, w.listings) == ([], [], [])
    _given_for(this_boot, w, "paper", how)
    close, seen, looks, real = _closes(this_boot, w, "paper", how), {}, [], series.SeriesRun.tick

    def tick(run, now_ms):                                                        # (each of the run's seconds, by whether its look at the permission let it go on)
        looks.append(None)
        real(run, now_ms)
        looks[-1] = now_ms // 1000
    monkeypatch.setattr(series.SeriesRun, "tick", tick)
    asked = []
    monkeypatch.setattr(permissions, "require_file", lambda path, uses, real=permissions.require_file: (asked.append(threading.current_thread().name), real(path, uses))[1])

    def until(a):
        if "at" not in seen and a.run.counts["seconds"] >= 2:
            close()
            seen.update(at=w.clock(), sockets=len(w.sockets))
        return False                                                              # never: the run must end by itself
    with pytest.raises(permissions.NotPermitted, match=SAID[how]):
        w.run(permit_for(), until, artifacts=str(tmp_path / "artifacts"), timeout_s=20)
    handled = [s for s in looks if s is not None]
    assert looks[-1] is None and looks.count(None) == 1 and w.assembly.run.counts["seconds"] == len(handled) >= 2     # the look that refused was the last thing it did
    assert asked.count(threading.current_thread().name) >= len(looks)             # every second has one of its own
    assert w.clock() - seen["at"] < 8_000 and all(ws.closed for ws in w.sockets) and len(w.sockets) == seen["sockets"]
    assert w.gets == []                                                           # no minute from before the permission began: none has ended since
    w.shadow.close()


def test_a_run_asks_for_no_minute_from_before_its_permission_began(tmp_path, online, this_boot):
    """Its authorization would let it read back to 14:50. The permission was given at 15:01, and the run begins at 15:05."""
    class Later(FakeWorld):
        def timeline(self, begin_s):
            return super().timeline(jan(15, 5))
    w = this_boot.from_before(lambda: Later(tmp_path))
    path = str(tmp_path / "control.db")
    this_boot.every_ledger_reads(w.clock)
    this_boot.give(path, "paper", clock=Clock(jan(15, 1) * 1000))
    assert w.shadow.get_meta("candle_history_from_s") == str(jan(14, 50))
    w.run(permit_for(), lambda a: a.run.counts["seconds"] >= 2 and a.backfill.counts["minutes_stored"] > 0, artifacts=str(tmp_path / "artifacts"))
    asked = [datetime.fromisoformat(p.split("start=")[1].split("&")[0].replace("Z", "+00:00")).timestamp() for _h, p in w.gets]
    assert asked and min(asked) == jan(15, 1)
    w.shadow.close()


def test_the_minutes_nobody_will_ask_for_are_named_from_the_record(tmp_path):
    """`shadow.left_out`: of the rule's last seven days, what is on no record and came before the first second this run may ask
    for. The first of them is the oldest minute a value needs; a minute Coinbase itself left out is on record as such."""
    path, now_s = str(tmp_path / "spot-minutes.db"), jan(15, 1) + 30 + 3 * 86_400   # 8 January
    oldest = (now_s // 60 - store.WEEK_MIN - 1) * 60
    assert shadow.left_out(path, oldest, now_s) is None and shadow.left_out(path, oldest - 3_600, now_s) is None       # it may ask for all of them itself
    assert shadow.left_out(path, oldest + 1, now_s) == dict(minutes=1, first=permissions._utc(oldest * 1000), last=permissions._utc(oldest * 1000),
                                                            the_rule_has_no_value_before=permissions._utc((oldest + 60 * (store.WEEK_MIN + 2)) * 1000),
                                                            note="on no record, and this run never asks for them: `kt backfill` does, before the run is started")
    st = store.MinuteStore(path)
    st.put([[t, 96990.0, 97010.0, 97000.0, 97005.0, 2.5] for t in range(oldest, jan(14, 30), 60) if t not in (jan(9, 7), jan(14, 4), jan(14, 5))], "rest", now_s)
    st.close()
    got = shadow.left_out(path, jan(14, 30), now_s)
    assert (got["minutes"], got["first"], got["last"]) == (3, "2027-01-05 09:07:00 UTC", "2027-01-05 14:05:00 UTC")
    assert got["the_rule_has_no_value_before"] == "2027-01-12 14:07:00 UTC"       # seven days and two minutes after the last of them began
    assert shadow.left_out(path, jan(14, 5), now_s)["minutes"] == 2 and shadow.left_out(path, jan(9, 7), now_s) is None
    # in the first days of January the seven days reach into the protected window, whose minutes nothing ever asks for
    early = shadow.left_out(str(tmp_path / "none.db"), jan(0), jan(0) + 59)
    assert (early["first"], early["minutes"], early["of_those_in_the_protected_window"]) == ("2026-12-28 23:59:00 UTC", 7 * 1440 + 1, 1441)
    assert early["note"].endswith(", except for those of the protected window, which nothing ever asks for")
    assert "of_those_in_the_protected_window" not in shadow.left_out(str(tmp_path / "none.db"), jan(0), jan(0) + 86_400 + 60) and "protected" not in got["note"]
    # those of a closed interval neither: counted apart, and nobody is sent to fetch what nothing may ask for
    shut = (jan(9, 7) * 1000 + 30_000, jan(14, 4) * 1000 + 1)
    got = shadow.left_out(path, jan(14, 30), now_s, [shut])
    assert (got["minutes"], got["of_those_in_a_closed_interval"], got["last"]) == (3, 2, "2027-01-05 14:05:00 UTC")
    assert got["note"].endswith("`kt backfill` does, before the run is started, except for those of a closed interval, which nothing ever asks for")
    got = shadow.left_out(path, jan(14, 30), now_s, [(shut[0], jan(14, 6) * 1000)])
    assert got["of_those_in_a_closed_interval"] == got["minutes"] == 3 and got["note"] == "on no record, and nothing ever asks for them: they lie in a closed interval"
    both = shadow.left_out(str(tmp_path / "none.db"), jan(0), jan(0) + 59, [(guards.PROTECTED_END_MS - HOUR, guards.PROTECTED_END_MS + HOUR)])
    assert (both["of_those_in_the_protected_window"], both["of_those_in_a_closed_interval"]) == (1441, 60)                 # a minute of both is counted once
    assert both["note"].endswith(", except for those of the protected window and of a closed interval, which nothing ever asks for")


def test_a_ledger_put_in_the_place_of_the_runs_own_ends_the_run(tmp_path, online, this_boot):
    """Its own open handle still reads the file that is no longer there, in which the permission stands. The run asks by the path."""
    w = this_boot.from_before(lambda: FakeWorld(tmp_path))
    this_boot.every_ledger_reads(w.clock)
    older = _copy(w.control, tmp_path / "older.db")                               # a backup from before it was given
    this_boot.give(w.control, "paper", clock=w.clock)
    seen = {}

    def until(a):
        if "at" not in seen and a.run.counts["seconds"] >= 2:
            kept = _copy(w.control, tmp_path / "as-it-was.db")
            os.replace(older, w.control)
            led = L.Ledger(kept, readonly=True, clock=w.clock)
            seen.update(at=w.clock(), before=permissions.problem(led, "paper"))
            led.close()
        return False
    with pytest.raises(permissions.NotPermitted, match="visible paper: none is on record"):
        w.run(permit_for(), until, artifacts=str(tmp_path / "artifacts"), timeout_s=20)
    assert seen["before"] is None and w.clock() - seen["at"] < 8_000 and all(ws.closed for ws in w.sockets)
    w.shadow.close()


def test_a_run_hands_its_candle_check_the_closed_intervals_on_record(tmp_path, online, this_boot):
    """The published candles of a market's strikes are asked for after its close: never those of a closed interval, one named
    while the run went on included."""
    w = this_boot.from_before(lambda: FakeWorld(tmp_path))
    this_boot.every_ledger_reads(w.clock)
    t = w.clock() // 1000 * 1000
    a, b = t - 3 * HOUR, t - 2 * HOUR
    this_boot.give(w.control, "paper", clock=w.clock, closed=[(a, b)])
    seen = {}

    def until(x):
        if x.run.counts["seconds"] >= 1 and not seen:
            seen["first"] = [x.backcheck.withheld(*r) for r in ((a // 1000 - 60, a // 1000), (a // 1000, a // 1000 + 1), (b // 1000, b // 1000 + 60))]
            this_boot.give(w.control, "diagnostic", clock=w.clock, closed=[(b, b + HOUR)])
            seen["until"] = x.run.counts["seconds"] + 2
        return bool(seen) and x.run.counts["seconds"] >= seen["until"]
    w.run(permit_for(), until, artifacts=str(tmp_path / "artifacts"))
    assert seen["first"] == [False, True, False] and w.assembly.backcheck.withheld(b // 1000, b // 1000 + 60) is True
    w.shadow.close()


@pytest.mark.parametrize("how", sorted(SAID))
def test_a_shadow_run_whose_permission_closes_is_over_for_good_and_ends_cleanly(tmp_path, monkeypatch, this_boot, how):
    import test_shadow_run as tsr
    from kalshi_trading.modes import shadow_run
    monkeypatch.setattr(shadow, "parity_blocker", lambda artifacts_dir, pin: None)
    base = tsr.World(tmp_path / "w", released=False)
    this_boot.every_ledger_reads(base.clock)
    grant_all(base.control)
    this_boot.give(base.control, "paper", hours=3)
    p = base.preview(phase="observe")
    base.arm(p)
    fw = this_boot.from_before(lambda: FakeWorld(tmp_path / "fw"))
    fw.account = "acct"
    monkeypatch.delenv("KT_OFFLINE")
    monkeypatch.setattr(shadow_run, "WATCH_EVERY_S", 1)
    state = os.path.dirname(base.art)
    path = os.path.join(state, "control.db")
    this_boot.every_ledger_reads(fw.clock)
    t = fw.clock()
    if how == "a closed interval":                                                # named since it was armed, with another permission, a few seconds ahead
        this_boot.give(path, "diagnostic", clock=fw.clock, closed=[(t + 4_000, t + HOUR)])
    if how == "ended":                                                            # the preview lets no run outlast its permission: made here by hand
        this_boot.revoke(path, "paper", clock=fw.clock)
        this_boot.give(path, "paper", clock=fw.clock, until_ts=t + 4_000)
        led = L.Ledger(os.path.join(state, "shadow.db"), clock=fw.clock)
        shadow.stands_on(led, p["run_id"], permissions.require_file(path, "paper"))
        led.close()
    seen = {}

    def until(a):
        if how == "revoked" and "at" not in seen and a.run.counts["seconds"] >= 2:
            this_boot.revoke(path, "paper", clock=fw.clock)
            seen["at"] = True
        return False
    t0 = time.monotonic()
    status = tsr.go(base, fw, state, until, timeout_s=25)
    assert time.monotonic() - t0 < 15 and status is not None                     # it returned: the service ends with 0 and is not started again
    kinds = [k for k, _b in tsr.journal(state)]
    assert kinds.count("shadow_process_started") == 1 and kinds.count("shadow_ended") == 1 and kinds[-1] == "shadow_process_stopped"
    ended = next(b for k, b in tsr.journal(state) if k == "shadow_ended")
    assert "its permission closed" in json.dumps(ended) and SAID[how] in json.dumps(ended)
    led = L.Ledger(os.path.join(state, "shadow.db"), readonly=True, clock=fw.clock)
    assert shadow.active(led) is None
    led.close()
    n = len(fw.sockets)
    if how == "revoked":                                                          # a new permission does not bring the old run back
        this_boot.give(path, "paper", clock=fw.clock)
    with pytest.raises(shadow.ShadowBlocked):
        tsr.go(base, fw, state)
    assert len(fw.sockets) == n


def test_a_permission_that_closes_just_before_the_run_begins_refuses_the_start_and_ends_no_authorization(tmp_path, monkeypatch, this_boot):
    """Revoked between the start's own checks and the run's gate. Nothing began, so nothing is over: the refusal is the whole
    answer (exit 2, which the unit never retries), and the authorization stands as it did."""
    import test_shadow_run as tsr
    monkeypatch.setattr(shadow, "parity_blocker", lambda artifacts_dir, pin: None)
    base = tsr.World(tmp_path / "w", released=False)
    this_boot.every_ledger_reads(base.clock)
    grant_all(base.control)
    this_boot.give(base.control, "paper", hours=3)
    base.arm(base.preview(phase="observe"))
    fw = this_boot.from_before(lambda: FakeWorld(tmp_path / "fw"))
    fw.account = "acct"
    monkeypatch.delenv("KT_OFFLINE")
    state = os.path.dirname(base.art)
    path = os.path.join(state, "control.db")
    this_boot.every_ledger_reads(fw.clock)
    real, late = series.live_run, []

    def revoked_first(**kw):
        late.append(this_boot.revoke(path, "paper", clock=fw.clock))
        return real(**kw)
    monkeypatch.setattr(series, "live_run", revoked_first)
    with pytest.raises(permissions.NotPermitted, match="it was revoked"):
        tsr.go(base, fw, state)
    assert late and fw.sockets == [] and "shadow_ended" not in [k for k, _b in tsr.journal(state)]
    led = L.Ledger(os.path.join(state, "shadow.db"), readonly=True, clock=fw.clock)
    assert shadow.active(led) is not None
    led.close()


def test_after_a_restart_of_the_machine_a_run_that_may_resume_waits_for_its_permission_to_be_given_again(tmp_path, monkeypatch, this_boot):
    """The run's own authorization outlives the restart (its preview said so); its permission does not. The unit that starts
    at boot is refused before anything is asked, and is not started again (a refusal). Given again by hand, the same run goes
    on, once it is started by hand."""
    import test_shadow_run as tsr
    monkeypatch.setattr(shadow, "parity_blocker", lambda artifacts_dir, pin: None)
    base = tsr.World(tmp_path / "w", released=False)
    this_boot.every_ledger_reads(base.clock)
    grant_all(base.control)
    this_boot.give(base.control, "paper", hours=3)
    p = base.preview(phase="observe", resume_after_restart=True)
    base.arm(p)
    fw = this_boot.from_before(lambda: FakeWorld(tmp_path / "fw"))
    fw.account = "acct"
    monkeypatch.delenv("KT_OFFLINE")
    state = os.path.dirname(base.art)
    path = os.path.join(state, "control.db")
    this_boot.every_ledger_reads(fw.clock)

    def two_seconds(a):
        return a.run.counts["seconds"] >= 2
    tsr.go(base, fw, state, two_seconds)                                          # it runs, and its process is stopped with the machine
    n, kinds = len(fw.sockets), [k for k, _b in tsr.journal(state)]
    assert n and kinds.count("shadow_process_started") == 1 and "shadow_ended" not in kinds
    this_boot.again()
    with pytest.raises(guards.IsolationError, match="a restart ends a permission"):   # exit 2, which the unit never retries
        tsr.go(base, fw, state)
    assert (len(fw.sockets), [k for k, _b in tsr.journal(state)].count("shadow_process_started")) == (n, 1)
    led = L.Ledger(os.path.join(state, "shadow.db"), readonly=True, clock=fw.clock)
    assert shadow.active(led) is not None                                         # still the owner's authorization, and nothing runs under it
    led.close()
    this_boot.give(path, "paper", clock=fw.clock)
    tsr.go(base, fw, state, two_seconds)
    started = [b for k, b in tsr.journal(state) if k == "shadow_process_started"]
    assert len(fw.sockets) > n and [b["restart"] for b in started] == [False, True]


@pytest.mark.parametrize("how", sorted(SAID))
def test_the_feed_check_runs_under_its_own_permission_and_stops_when_it_closes(tmp_path, online, this_boot, monkeypatch, how):
    import test_feed_check as tfc
    monkeypatch.setattr(feed_check, "MIN_SECONDS", 3)
    monkeypatch.setattr(feed_check, "GRACE_S", 1)
    w = this_boot.from_before(lambda: tfc.World(tmp_path))
    w.control = os.path.join(w.state_dir, "control.db")
    this_boot.every_ledger_reads(w.clock)
    with pytest.raises(feed_check.FeedCheckBlocked, match="release: .*feed diagnostics: none is on record"):
        tfc.start(w)
    assert w.calls == 0 and w.sockets == [] and w.gets == []
    _given_for(this_boot, w, "diagnostic", how)
    timer = None
    if how == "revoked":
        timer = threading.Timer(3.0, _closes(this_boot, w, "diagnostic", how))
        timer.start()
    t0 = time.monotonic()
    rep = tfc.start(w, seconds=40)
    if timer is not None:
        timer.join()
    assert time.monotonic() - t0 < 20 and all(ws.closed for ws in w.sockets) and w.sockets
    said = json.dumps(rep)
    assert "its permission ended, was revoked or came to a closed interval while it ran, and it stopped at once" in said
    assert rep["qualifies_nothing"] is True and rep["can_send_orders"] is False and rep["first_blocking_reason"] is not None
    assert rep["diagnostic_result"]["success"] is False and any("its permission ended, was revoked or came" in x for x in rep["diagnostic_result"]["why_not"])


def test_a_feed_check_that_cannot_read_its_permission_stops_and_does_not_say_that_it_was_closed(tmp_path, online, this_boot, monkeypatch):
    import test_feed_check as tfc
    monkeypatch.setattr(feed_check, "MIN_SECONDS", 3)
    monkeypatch.setattr(feed_check, "GRACE_S", 1)
    w = this_boot.from_before(lambda: tfc.World(tmp_path))
    w.control = os.path.join(w.state_dir, "control.db")
    this_boot.every_ledger_reads(w.clock)
    _given_for(this_boot, w, "diagnostic", "revoked")
    timer = threading.Timer(3.0, lambda: monkeypatch.setattr(guards, "BOOT_ID_PATH", str(tmp_path / "nowhere")))
    timer.start()
    rep = tfc.start(w, seconds=40)
    timer.join()
    said = json.dumps(rep)
    assert "whether its permission still stands could not be read while it ran, and it stopped at once" in said and "revoked or came to" not in said
    assert all(ws.closed for ws in w.sockets) and w.sockets and rep["diagnostic_result"]["success"] is False and rep["seconds_run"] < 20


def test_a_diagnostic_hands_the_rule_no_history_and_a_visible_run_does(tmp_path, online, this_boot):
    w = this_boot.from_before(lambda: FakeWorld(tmp_path))
    this_boot.every_ledger_reads(w.clock)
    os.makedirs(w.state, exist_ok=True)
    st = store.MinuteStore(os.path.join(w.state, "spot-minutes.db"))
    st.put([[t, 99.0, 101.0, 100.0, 100.5] for t in range(jan(13), jan(15), 60)], "rest", jan(15))
    kept = len(st.load(0))
    st.close()
    assert kept == 120
    this_boot.give(w.control, "diagnostic", "paper", clock=w.clock)
    for kw, handed in ((dict(data_use="diagnostic"), 0), (dict(), kept)):
        w.run(permit_for(), lambda a: a.run.counts["seconds"] >= 1, artifacts=str(tmp_path / "artifacts"), **kw)
        assert w.assembly.spot_minutes_handed_over_at_start == handed, kw
    w.shadow.close()


def test_a_backfill_stops_at_the_request_after_its_permission_closes(tmp_path, online, this_boot):
    import test_backfill as tb
    w = tb.World(tmp_path / "state", released=False)
    this_boot.every_ledger_reads(w.clock)
    path = os.path.join(w.state, "control.db")
    led = L.Ledger(path, clock=w.clock)
    grant_all(led)
    led.close()
    with pytest.raises(permissions.NotPermitted, match="history: none is on record"):
        w.preview()
    this_boot.give(path, "history", clock=w.clock)
    w.arm(w.preview(open_hours=6))
    sent = []

    def on_request(did):
        sent.append(did)
        if len(sent) == 2:
            this_boot.revoke(path, "history", clock=w.clock)
    rep = w.run(on_request=on_request)
    assert rep["ended"] == "refused" and "history: it was revoked" in rep["why"] and rep["requests_sent"] == 2 == w.venue.requests


def test_a_backfill_fetches_everything_but_the_closed_intervals_named_before_or_while_it_goes_on(tmp_path, online, this_boot):
    """The one named while it goes on ends it at the request that touches it, and nothing of that is sent. Its authorization
    stays open, and the next start steps around both."""
    import test_backfill as tb
    w = tb.World(tmp_path / "state", released=False)
    this_boot.every_ledger_reads(w.clock)
    path, t = os.path.join(w.state, "control.db"), lambda *day: tb.at(2026, 12, *day)
    led = L.Ledger(path, clock=w.clock)
    grant_all(led)
    led.close()
    first, second = (t(31, 10) * 1000, t(31, 11) * 1000), (t(30, 5, 30) * 1000 + 1, t(30, 6, 10) * 1000 + 1)      # the second ends a thousandth into the minute 06:10
    this_boot.give(path, "history", clock=w.clock, closed=[first])
    p = w.preview(days=5, check_days=3, open_hours=6)                             # from 28 December on: two days of the protected window, and the interval
    assert (p["minutes_of_the_protected_window_stepped_around"], p["minutes_of_closed_intervals_stepped_around"]) == (2 * 1440, 60)
    assert p["minutes_to_ask_a_second_time_for_revisions"] == 3 * 1440 - 60       # those of the last three days, without the interval's
    p = w.preview(days=3, open_hours=6)
    assert p["ranges_asked"] == [[t(30), t(31, 10)], [t(31, 11), tb.at(2027, 1, 2, 11)]] and p["minutes_of_closed_intervals_stepped_around"] == 60
    w.arm(p)
    sent = []

    def on_request(did):
        sent.append(did)
        if len(sent) == 2:
            this_boot.give(path, "diagnostic", clock=w.clock, closed=[second])
    rep = w.run(on_request=on_request)
    assert rep["ended"] == "refused" and "closed interval" in rep["why"] and rep["authorization_still_open"] is True and 2 < rep["requests_sent"] == w.venue.requests
    rep = w.run()
    assert rep["ended"] == "complete" and len(w.venue.asked) == w.venue.requests
    shut = {*range(t(31, 10), t(31, 11), 60), *range(t(30, 5, 30), t(30, 6, 11), 60)}
    assert not any(t_ in shut for a, b in w.venue.asked for t_ in range(a, b, 60))
    assert set(w.kept()) == set(range(t(30), tb.at(2027, 1, 2, 11), 60)) - shut and len(shut) == 101


@pytest.mark.parametrize("record", ["with a record", "no record"])
def test_the_plan_command_steps_around_the_closed_intervals_and_plans_nothing_without_their_list(kt, this_boot, clock, record, monkeypatch):
    path, now_s = os.path.join(kt.state, "control.db"), jan(15, 1)
    monkeypatch.setattr(time, "time", lambda: float(now_s))
    if record == "with a record":
        st = store.MinuteStore(os.path.join(kt.state, "spot-minutes.db"))
        st.put([[t, 1.0, 2.0, 1.5, 1.6] for t in range(jan(6), jan(7), 60)], "rest", now_s)
        st.close()

    def plan():
        rc, out = kt("backfill", "plan", "--since", "2027-01-05T00:00:00Z", "--until", "2027-01-05T12:00:00Z")
        return rc, json.loads(out[:out.rindex("}") + 1]) if rc == 0 else out
    missing = 12 * 60 - (60 if record == "with a record" else 0)
    rc, p = plan()                                                                # no ledger at all: nothing was ever closed
    assert rc == 0 and (p["ranges_asked"], p["minutes_missing_from_the_record"]) == ([[jan(0), jan(12)]], missing) and not os.path.exists(path)
    this_boot.give(path, "diagnostic", clock=clock, closed=[(jan(9) * 1000, jan(9, 30) * 1000)])
    rc, p = plan()
    assert rc == 0 and p["ranges_asked"] == [[jan(0), jan(9)], [jan(9, 30), jan(12)]] and p["minutes_of_closed_intervals_stepped_around"] == 30
    assert p["minutes_missing_from_the_record"] == missing - 30
    led = L.Ledger(path, clock=clock)
    led.set_meta(permissions.CLOSED, "not a list")
    led.close()
    rc, out = plan()
    assert rc == 2 and "the list of closed intervals on record cannot be read (kt permit status), and no request is planned without it" in out


# ------------------------------------------------------------------------------------------------ the pilot and its sender
@pytest.fixture
def sender_gates(monkeypatch):
    from kalshi_trading.modes import prodcheck
    monkeypatch.setattr(shadow, "parity_blocker", lambda artifacts_dir, pin: None)
    monkeypatch.setattr(prodcheck, "stage_b_passed", lambda led: True)
    monkeypatch.setattr(prodcheck, "recheck_before_pilot", lambda api, state_dir, *, moment, clock=None: {"verdict": "valid", "stand_in": moment})
    monkeypatch.setattr(guards, "undumpable", lambda: None)
    monkeypatch.setattr(series, "options_inputs", lambda *a, **kw: None)


class Pilot:
    """The sender's own world (`test_sender.World`), its gates standing on two permissions instead of the old form."""

    def __init__(self, tmp_path, this_boot, *uses, **kw):
        import test_sender as ts
        self.ts, self.boot = ts, this_boot
        self.w = this_boot.from_before(lambda: ts.World(tmp_path))
        this_boot.every_ledger_reads(self.w.clock)
        if uses:
            this_boot.give(self.w.control, *uses, clock=self.w.clock, **kw)
            self.w.publish()                                                      # the published folder holds a copy of the control ledger

    def go(self, p, script, **kw):
        ts, w = self.ts, self.w
        peer = ts.Peer(w, **{"hold": True, **kw})
        t, box = ts.start(w, p, peer)
        script(peer)
        return ts.finish(w, t, box, peer)

    def order(self, peer, second, *, wait=True):
        self.ts.at_open(self.w, second)
        peer.todo.put(dict(second_s=self.w.open_s + second))
        end = time.monotonic() + 10
        n = len(peer.outcomes())
        while wait and len(peer.outcomes()) == n and time.monotonic() < end and peer.ep.closed is None:
            time.sleep(0.02)

    def authorization(self, p):
        led = L.Ledger(os.path.join(self.w.state, "pilot.db"), readonly=True)
        try:
            return dict(led.db.execute("SELECT consumed_ts, revoked_ts FROM authorizations WHERE run_id=?", (p["run_id"],)).fetchone())
        finally:
            led.close()


def test_the_pilot_needs_both_its_own_and_the_visible_paper_permission_and_sends_under_them(tmp_path, sender_gates, this_boot):
    for i, uses in enumerate(((), ("paper",), ("pilot",), ("diagnostic", "history"))):
        x = Pilot(tmp_path / str(i), this_boot.again(), *uses)                     # (each a boot of its own: a machine has one record of what was given)
        with pytest.raises(pilot.PilotBlocked, match="release: BTC modes are sealed"):
            x.w.preview()
        assert x.w.ex.create_calls == 0
    x = Pilot(tmp_path / "both", this_boot.again(), "paper", "pilot")
    p = x.w.preview()

    def script(peer):
        x.order(peer, 1)
        peer.todo.put(lambda pr: {"v": x.ts.link.VERSION, "type": "done", "session": pr.hello["session"], "result": None})
    box = x.go(p, script)
    assert "error" not in box, box.get("error")
    assert box["out"]["orders_sent"] == 1 == x.w.ex.create_calls and box["out"]["reconciled"]


@pytest.mark.parametrize("use", ["paper", "pilot"])
def test_a_revocation_between_the_preview_and_the_arming_arms_nothing_and_spends_nothing(tmp_path, sender_gates, this_boot, use):
    x = Pilot(tmp_path, this_boot, "paper", "pilot")
    p = x.w.preview()
    this_boot.revoke(x.w.control, use, clock=x.w.clock)                           # the published copy of the ledger does not know it yet
    box = x.go(p, lambda peer: None)
    assert isinstance(box.get("error"), pilot.PilotBlocked) and "it was revoked on this boot" in str(box["error"])
    assert x.w.ex.create_calls == 0 and x.authorization(p)["consumed_ts"] is None


def test_the_preview_is_refused_when_a_permission_does_not_reach_the_market_s_close(tmp_path, sender_gates, this_boot):
    for i, kw in enumerate((dict(until_ts=jan(15, 16) * 1000), dict(closed=[(jan(15, 10) * 1000, jan(15, 12) * 1000)]))):
        x = Pilot(tmp_path / str(i), this_boot.again(), "paper", "pilot", **kw)
        with pytest.raises(pilot.PilotBlocked, match="ends at|has a closed interval"):
            x.w.preview()
        assert x.w.ex.create_calls == 0
    x = Pilot(tmp_path / "reaches", this_boot.again(), "paper", "pilot", until_ts=jan(15, 16, 5) * 1000)      # to the millisecond of the close: enough
    assert x.w.preview()["run_id"]


def test_the_arm_itself_refuses_a_permission_that_no_longer_reaches_the_pilots_end(gates, this_boot, clock, monkeypatch):
    """`pilot.arm`, whoever calls it: the owner approved the preview, then replaced the permission by a shorter one."""
    monkeypatch.setattr(pilot, "gates", lambda *a, **kw: [])
    run_id, end = "pilot-made-up", NOW + 2 * HOUR
    p = dict(run_id=run_id, ticker=BTC, end_ts=end, rehearsal=False, five_pm_exclusion={"policy": fivepm.POLICY})
    led = L.Ledger(str(gates.tmp / "pilot.db"), clock=clock)
    h = pilot._hash(p)
    led.create_authorization(run_id=run_id, kind=pilot.KIND, preview_hash=h, account="acct", env="prod", expires_ts=NOW + 300_000, preview=p)

    class Api:
        env = "prod"

        def __getattr__(self, name):
            raise Reached(name)

    def arm():
        pilot.arm(Api(), gates.led, led, gates.art, run_id=run_id, approval=pilot.phrase(run_id, h), account="acct")
    this_boot.give(gates.led, "paper", "pilot", until_ts=end)
    with pytest.raises(Reached):                                                  # they reach its end: the next thing asked is the market
        arm()
    this_boot.revoke(gates.led, "pilot")
    this_boot.give(gates.led, "pilot", until_ts=end - 1)
    with pytest.raises(pilot.PilotBlocked, match="ends at 2027-01-05 17:00:59 UTC, before"):
        arm()
    assert led.db.execute("SELECT consumed_ts FROM authorizations").fetchone()[0] is None and led.get_meta("pilot_armed") is None
    led.close()


def test_a_revocation_ends_an_armed_pilot_and_no_later_instruction_is_sent(tmp_path, sender_gates, this_boot):
    x = Pilot(tmp_path, this_boot, "paper", "pilot")
    p = x.w.preview()

    def script(peer):
        x.order(peer, 1)
        this_boot.revoke(x.w.control, "pilot", clock=x.w.clock)
        x.order(peer, 2)
    box = x.go(p, script)
    out = box["out"]
    assert x.w.ex.create_calls == 1 and out["orders_sent"] == 1 and out["pilot_stopped"] == "permission_ended"
    assert out["reconciled"] and not out["unresolved"]
    with pytest.raises(pilot.PilotBlocked):                                       # given again or not: that run is over
        x.w.run(p)


@pytest.mark.parametrize("what", ["its own file is taken away", "a closed interval is named", "one that cannot be read"])
def test_an_armed_pilot_ends_by_whatever_closes_it_on_this_boot(tmp_path, sender_gates, this_boot, what, monkeypatch):
    """The revocation's own file could not be written (a full disk), so what opened it was taken away; or a closed interval was
    named since, with a permission that has nothing to do with the pilot; or this boot's record holds what cannot be read."""
    x = Pilot(tmp_path, this_boot, "paper", "pilot")
    p = x.w.preview()

    def script(peer):
        x.order(peer, 1)
        t = x.w.clock()
        if what == "its own file is taken away":
            monkeypatch.setattr(permissions, "_new_file", _full)
            assert this_boot.revoke(x.w.control, "pilot", clock=x.w.clock) == {"this_boot": True, "ledger": True}
        elif what == "a closed interval is named":
            this_boot.give(x.w.control, "diagnostic", clock=x.w.clock, closed=[(t + 1_000, t + HOUR)])
        else:
            open(os.path.join(this_boot.run, "given-permit-" + "7" * 16), "w").close()
        x.order(peer, 3)
    out = x.go(p, script)["out"]
    assert x.w.ex.create_calls == 1 and out["orders_sent"] == 1 and out["pilot_stopped"] == "permission_ended"
    said = {"its own file is taken away": "this boot's record of the permission for the pilot is gone, or was changed", "a closed interval is named": "a closed interval began at ",
            "one that cannot be read": "a file of this boot's record of the permissions cannot be read"}[what]
    assert said in json.dumps(out, default=str), out
    assert out["reconciled"] and not out["unresolved"]


def test_a_revocation_while_an_order_s_checks_run_leaves_it_unsent(tmp_path, sender_gates, this_boot):
    """The last look before an order's first byte finds it, whatever the loop has seen so far."""
    x = Pilot(tmp_path, this_boot, "paper", "pilot")
    p = x.w.preview()
    w = x.w
    real, seen = w.ex.get_market, {"n": 0}

    def get_market(ticker):
        m = real(ticker)
        if w.clock() >= w.open_s * 1000 + 900 and not seen["n"]:
            seen["n"] += 1
            this_boot.revoke(w.control, "paper", clock=w.clock)
        return m
    w.ex.get_market = get_market
    box = x.go(p, lambda peer: x.order(peer, 1))
    out = box["out"]
    assert seen["n"] == 1 and w.ex.create_calls == 0 and out["orders_sent"] == 0 and out["pilot_stopped"] == "permission_ended"
    assert not out["unresolved"]


# ------------------------------------------------------------------------------------------------ the commands
@pytest.fixture
def kt(tmp_path, this_boot, clock, monkeypatch, capsys):
    state = tmp_path / "state"
    state.mkdir()
    cfg = tmp_path / "kt.toml"
    cfg.write_text(f'state_dir = "{state}"\nartifacts_dir = "{tmp_path / "artifacts"}"\n')
    this_boot.every_ledger_reads(clock)
    monkeypatch.setattr(cli, "_clocks", lambda: (clock, None))     # `permit give` and `revoke` hold their ledger with the run's own clock
    term = FakeTerminal()
    monkeypatch.setattr(cli, "_terminal", term)

    def run(*argv, typed=None):
        term.shown.clear()
        term.typed[:] = [] if typed is None else [typed]
        rc = cli.main(["--config", str(cfg), *argv])
        out = capsys.readouterr()
        return rc, out.out + out.err
    run.term, run.state, run.cfg = term, str(state), str(cfg)
    return run


GIVE = ("permit", "give", "diagnostic", "--until", "2027-01-06T00:00:00Z", "--basis", BASIS, "--by", "owner")


def test_the_command_shows_the_terms_on_the_terminal_and_records_only_the_line_typed_back(kt, monkeypatch, clock):
    rc, out = kt("permit", "status")
    st = json.loads(out)
    assert rc == 0 and st.pop("closed_intervals_every_permission_keeps") == [] and st.pop("control_ledger") == (
        f"NOT THERE ({os.path.join(kt.state, 'control.db')}): no permission and no closed interval can be read. If anything was ever given on this machine, look at "
        "the disk first")
    assert {u: x["open"] for u, x in st.items()} == {u: False for u in USES}
    assert not os.path.exists(os.path.join(kt.state, "control.db"))               # looking makes nothing
    rc, out = kt(*GIVE)                                                            # nothing typed
    assert rc == 2 and "nothing was typed" in out
    line = kt.term.phrase("PERMIT")
    assert line and line not in out and "PERMISSION: feed diagnostics" in "".join(kt.term.shown)
    rc, out = kt(*GIVE, typed=line)                                                # another run's line: each showing has its own
    assert rc == 2 and "not the one shown" in out

    def give(*argv, edit=lambda x: x, wait=0):
        """Types back what this very run shows."""
        ask = kt.term.ask_hidden

        def typed(prompt, **kw):
            clock.t += wait
            kt.term.typed.append(edit(kt.term.phrase("PERMIT")))
            return ask(prompt, **kw)
        monkeypatch.setattr(kt.term, "ask_hidden", typed)
        try:
            return kt(*argv)
        finally:
            monkeypatch.setattr(kt.term, "ask_hidden", ask)
    rc, out = give(*GIVE, edit=lambda x: x[:-1] + ("0" if x[-1] != "0" else "1"))
    assert rc == 2 and "not the one shown" in out
    rc, out = give(*GIVE, wait=permissions.CONFIRM_WITHIN_MS + 1)
    assert rc == 2 and "more than five minutes" in out
    assert not any(json.loads(kt("permit", "status")[1])[u]["open"] for u in USES)
    rc, out = give(*GIVE)
    assert rc == 0 and out.startswith("given: feed diagnostics, until 2027-01-06 00:00:00 UTC or this machine's next restart. It starts and arms nothing.")
    assert not re.search(FakeTerminal.PERMIT, out)                                # the line is on the terminal alone
    st = json.loads(kt("permit", "status")[1])
    assert st["diagnostic"]["open"] is True and [u for u in USES if st[u]["open"]] == ["diagnostic"] and st.pop("closed_intervals_every_permission_keeps") == []
    full = json.loads(kt("status")[1])
    assert full["permissions"] == st and BASIS not in json.dumps(full) and full["release_acknowledged"] is False
    rc, out = kt("permit", "revoke", "diagnostic", "--by", "owner", "--why", BASIS)
    assert rc == 0 and out == ("revoked: feed diagnostics. Every new connection and request it stood behind is refused from now on. A feed check that is going ends at "
                               "its next second.\n")
    assert json.loads(kt("permit", "status")[1])["diagnostic"]["why"] == "it was revoked"


@pytest.mark.parametrize("use", USES)
def test_what_the_revoke_command_says_of_a_run_is_true_of_that_permission(kt, this_boot, clock, use):
    this_boot.give(os.path.join(kt.state, "control.db"), use, clock=clock)
    rc, out = kt("permit", "revoke", use, "--by", "owner", "--why", BASIS)
    assert rc == 0 and out.startswith(f"revoked: {permissions.NAMES[use]}. ")
    a_run = ("A run under it ends at its next second, for good, and so does an armed pilot. A run whose process is down cannot go on either: given again, the "
             "permission is another one, and the run needs a new preview." in out)
    assert a_run is (use in ("blind", "paper", "pilot"))
    assert ("with this permission given again, `kt backfill run` goes on where it stopped. `kt disarm` ends it." in out) is (use == "history")


def test_the_revoke_command_says_what_it_closed_and_ends_0_only_when_that_is_everything(kt, this_boot, clock, monkeypatch):
    path = os.path.join(kt.state, "control.db")

    def revoke():
        return kt("permit", "revoke", "pilot", "--by", "owner", "--why", BASIS)
    this_boot.give(path, "pilot", clock=clock)
    with monkeypatch.context() as m:                                              # this boot's record can be neither written nor changed
        m.setattr(permissions, "_shut_here", lambda permit_id: False)
        rc, out = revoke()
    assert rc == 1 and out.startswith("the pilot: revoked in the ledger, so every new connection, request, preview and run is refused.")
    assert "an armed pilot is NOT ended by this. Use the emergency stop (sudo kt-emergency-stop)" in out
    rc, out = revoke()                                                            # again, once it can
    assert rc == 0 and out.startswith("revoked: the pilot.")
    this_boot.give(path, "pilot", clock=clock)
    for side in ("", "-wal", "-shm"):
        if os.path.exists(path + side):
            os.remove(path + side)
    with open(path, "wb") as fh:                                                  # a ledger that is not one any more
        fh.write(b"not a database, whatever its name says" * 200)
    with monkeypatch.context() as m:
        m.setattr(permissions, "_shut_here", lambda permit_id: False)
        rc, out = revoke()
    assert rc == 1 and "the control ledger cannot be opened (DatabaseError): closing it on this boot's own record alone" in out
    assert "the pilot: NOT REVOKED. Neither this boot's own record nor the ledger could be written" in out and "sudo kt-emergency-stop" in out
    assert not [x for x in os.listdir(this_boot.run) if x.startswith("revoked-") and len(os.listdir(this_boot.run)) == 1]
    rc, out = revoke()
    assert rc == 1 and "the pilot: CLOSED ON THIS BOOT, as a revocation is" in out and "`kt permit status`" in out
    assert "run `kt disarm` before you give any permission: a run that stood on this one could go on under a new one" in out
    (given, done) = (sorted(x for x in os.listdir(this_boot.run) if x.startswith(w)) for w in ("given-", "revoked-"))
    assert {x[6:] for x in given} == {x[8:] for x in done}                        # every one of them, in this boot's own record


def test_the_command_takes_no_phrase_no_wildcard_and_no_terminal_less_run(kt, this_boot):
    for argv in (("permit", "give", "all", *GIVE[3:]), ("permit", "give", "observe", *GIVE[3:]), ("permit", "give", "diagnostic"), ("permit", "give", "diagnostic", *GIVE[5:]),
                 ("permit", "revoke"), ("permit",), (*GIVE, "--approve", "PERMIT diagnostic " + "0" * 16), (*GIVE, "--yes")):
        with pytest.raises(SystemExit):
            kt(*argv)
    kt.term.refuse = "its input and output are not a terminal (test)"
    rc, out = kt(*GIVE)
    assert rc == 2 and "needs your terminal" in out
    kt.term.refuse = None
    rc, out = kt("permit", "give", "paper", *GIVE[3:])                            # no statement of research named
    assert rc == 2 and "name research's statement" in out
    rc, out = kt(*GIVE, "--closed", "2027-01-05T18:00:00Z", "2027-01-05T17:00:00Z")
    assert rc == 2 and "a closed interval is two times" in out
    rc, out = kt("permit", "give", "paper", *GIVE[3:], "--research-file", "a statement.pdf", "--research-sha256", "5e" * 32, "--closed", "2027-01-05T18:00:00Z",
                 "2027-01-05T19:00:00Z", "--from", "2027-01-05T16:00:00Z")
    shown = "".join(kt.term.shown)
    assert rc == 2 and "a statement.pdf" in shown and "Closed:  2027-01-05 18:00:00 UTC to 2027-01-05 19:00:00 UTC" in shown and "Begins:  2027-01-05 16:00:00 UTC" in shown
    rc, out = kt("permit", "revoke", "pilot", "--by", "owner", "--why", BASIS)
    assert rc == 2 and "none is on record" in out
    assert cli.needs_execution_settings(cli.parser().parse_args(["--config", "kt.toml", "permit", "status"])) is False


def test_the_shadow_command_asks_for_the_pilots_permission_too_when_the_evaluator_is_configured(kt, this_boot, clock):
    def release_line(*argv):
        rc, out = kt("shadow", *argv)
        assert rc in (1, 2)
        return next((x for x in json.loads(out[:out.rindex("}") + 1])["blockers"] if x.startswith("release:")), None) if argv[0] == "check" else out
    assert "visible paper: none is on record" in release_line("check", "--phase", "observe")
    this_boot.give(os.path.join(kt.state, "control.db"), "paper", clock=clock)
    assert release_line("check", "--phase", "observe") is None and release_line("check", "--phase", "paper") is None
    with open(kt.cfg, "a") as fh:
        fh.write("[pilot]\nenabled = false\nevaluator = true\n")
    assert release_line("check", "--phase", "observe") is None                    # an observe run has no evaluator
    assert release_line("check", "--phase", "paper").endswith("(kt permit status): the pilot: none is on record")
    out = release_line("preview", "--until", "2027-01-05T17:00:00Z", "--phase", "paper")      # refused before anything connects
    assert "the pilot: none is on record" in out and "shadow mode blocked (paper phase)" in out


def test_the_services_heartbeat_names_the_open_permissions_and_nothing_else_of_them(kt, this_boot, clock, capsys):
    path = os.path.join(kt.state, "control.db")
    this_boot.give(path, "diagnostic", "history", clock=clock)

    class A:
        interval = 30
    assert cli.cmd_service(A(), cli._cfg(kt.cfg), sleep=lambda s: None, beats=1) == 0
    beat = next(json.loads(x) for x in capsys.readouterr().out.splitlines() if x.startswith("{"))
    assert beat["permissions_open"] == ["diagnostic", "history"] and beat["release_acknowledged"] is False and BASIS not in json.dumps(beat)
    assert beat["permissions_that_open_by_themselves"] == {}
    led = L.Ledger(path, clock=clock)
    this_boot.give(led, "paper", from_ts=(later := guards.parse_utc_ms("2027-01-06T00:00Z")))
    led.close()
    assert cli.cmd_service(A(), cli._cfg(kt.cfg), sleep=lambda s: None, beats=1) == 0
    beat = next(json.loads(x) for x in capsys.readouterr().out.splitlines() if x.startswith("{"))
    assert beat["permissions_open"] == ["diagnostic", "history"] and later > clock()
    assert beat["permissions_that_open_by_themselves"] == {"paper": "2027-01-06 00:00:00 UTC"}
