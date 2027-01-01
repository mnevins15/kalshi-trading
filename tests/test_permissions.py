"""The five separate permissions (`permissions.py`, 31T part 3): closed by default, one a use, none implying another; what
ends one (its end, a revocation, a restart, a closed interval); what a restored, copied or changed ledger opens (nothing);
and that every gate of the engine asks for exactly its own. Every permission, statement and time here is made up; the
transports are fakes, and no test grants anything outside its own folder.

`this_boot` (conftest.ThisBoot) is one boot of a made-up server: a boot id, its own record of what was given, and processes
that were not started offline, so that the release acknowledgment opens nothing, as on the server."""
from __future__ import annotations

import json
import os
import re
import select
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
from datetime import datetime

import pytest
from conftest import Clock, FakeTerminal, grant_all
from test_series import FakeWorld, jan, permit_for

from kalshi_trading import cli, fivepm, guards, permissions
from kalshi_trading import importer as im
from kalshi_trading import ledger as L
from kalshi_trading.live_loop import LiveLoop
from kalshi_trading.modes import backfill, feed_check, options_diagnostic, pilot, series, shadow, warmup
from kalshi_trading.strategy_a import live, store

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
    with pytest.raises(permissions.NotPermitted, match="on record already: revoke it first"):
        permissions.give(control, rec, permissions.phrase(rec))                  # used: the same line gives nothing twice
    rows = control.db.execute("SELECT kind, body FROM journal WHERE kind LIKE 'permission_%'").fetchall()
    assert [r[0] for r in rows] == ["permission_given"] and json.loads(rows[0][1])["id"] == rec["id"]


def test_what_the_owner_reads_holds_every_term_and_declares_no_eligibility(control, this_boot):
    spans = [(NOW + HOUR, NOW + 2 * HOUR), (NOW + 3 * HOUR, NOW + 4 * HOUR)]
    for use in USES:
        rec = this_boot.terms(control, use, from_ts=NOW + 60_000, closed=spans, research=this_boot.STATEMENT, basis=BASIS, by="A. Owner")
        text = "\n".join(permissions.lines(rec))
        for said in (permissions.OPENS[use], permissions.FACTS, BASIS, "Given by: A. Owner", "Begins:  2027-01-05 15:02:00 UTC", "Ends:    2027-01-06 03:01:00 UTC, or at a restart",
                     "Closed:  2027-01-05 16:01:00 UTC to 2027-01-05 17:01:00 UTC", "Closed:  2027-01-05 18:01:00 UTC to 2027-01-05 19:01:00 UTC",
                     "Always closed: whatever this says: 7 to 29 December 2026", "the 5 pm events", this_boot.STATEMENT["name"], this_boot.STATEMENT["sha256"],
                     f"kt permit revoke {use}"):
            assert said in text, (use, said)
        shown = {k for k, v in rec.items() if k in ("facts", "opens", "basis", "by") and v in text}
        assert shown == {"facts", "opens", "basis", "by"}
        assert set(rec) == {"form", "id", "use", "facts", "opens", "basis", "research", "from_ts", "until_ts", "closed", "by", "ts", "boot", "digest"}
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

    def meanwhile(control, use):
        real(control, use)
        if control is here and not tried:                                        # the first has just been checked, and is not written yet
            tried.append(True)
            with pytest.raises(sqlite3.OperationalError, match="locked"):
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
                          (a, False, "one of its closed intervals, until 2027-01-05 18:01:00 UTC"), (b - 1, False, "one of its closed intervals"), (b, True, None),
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
    assert row == {"use": "paper", "id": rec["id"], "ts": NOW, "by": "owner", "why": BASIS, "on_this_boots_record": True}
    assert permissions.revoke(control, "paper", by="owner", why=BASIS)["this_boot"] is True          # once more: still closed
    with pytest.raises(permissions.NotPermitted, match="none is on record, so there is nothing to revoke"):
        permissions.revoke(control, "history", by="owner", why=BASIS)
    this_boot.give(control, "paper")                                              # a new one is a new decision, with its own id
    assert open_now(control) == ["paper", "pilot"]


def test_a_revocation_works_whatever_is_broken(control, this_boot, clock, monkeypatch):
    rec = this_boot.give(control, "history")
    monkeypatch.setattr(permissions, "RUN_DIR", str(this_boot.tmp / "gone"))      # this boot's record cannot be written
    assert permissions.revoke(control, "history", by="owner", why=BASIS) == {"this_boot": False, "ledger": True}
    monkeypatch.setattr(permissions, "RUN_DIR", this_boot.run)
    assert os.listdir(this_boot.run) == [f"given-{rec['id']}"] and not opens(control, "history")    # the ledger's own word closes it
    for raw in ("not json", "[1]", "{}", json.dumps({"id": "../../etc/passwd", "use": "history"})):
        control.set_meta("permission:history", raw)
        assert not opens(control, "history")
        assert permissions.revoke(control, "history", by="owner", why=BASIS) == {"this_boot": False, "ledger": True}
        assert not opens(control, "history")
    assert os.listdir(this_boot.run) == [f"given-{rec['id']}"]                    # nothing was written outside the record, and nothing in it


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
        permissions._mark(rec["id"], "given", rec["digest"] + "\n")
        return rec
    on_record()
    assert open_now(control) == ["paper"]                                         # written like this, a right one does open
    control.db.execute("DELETE FROM meta WHERE k='permission:paper'")
    for changed in (dict(facts=permissions.FACTS + " And more."), dict(opens=permissions.OPENS["paper"] + " And more."), dict(until_ts=NOW + 31 * DAY + 1),
                    dict(until_ts=NOW), dict(from_ts=NOW - 1), dict(from_ts=NOW + 7 * DAY + 1, until_ts=NOW + 8 * DAY), dict(form=2), dict(closed=[[2, 1]]), dict(closed=None),
                    dict(basis="because"), dict(by=" "), dict(research=None), dict(research={"name": "part1.pdf", "sha256": "5e" * 31})):
        rec = on_record(**changed)
        assert open_now(control) == [] and "was changed, or is of another form" in permissions.problem(control, "paper"), changed
        with pytest.raises(permissions.NotPermitted, match="not the terms this build made"):
            permissions.give(control, rec, permissions.phrase(rec))
        control.db.execute("DELETE FROM meta WHERE k='permission:paper'")
    on_record(under="pilot", opens=permissions.OPENS["pilot"])                    # the visible paper's, put in the pilot's place
    assert open_now(control) == [] and "was changed, or is of another form" in permissions.problem(control, "pilot")


def test_this_boots_record_is_written_once_follows_no_link_and_is_read_by_the_group(control, this_boot):
    old = os.umask(0o077)                                                         # as sudo may leave it
    try:
        rec = this_boot.terms(control, "paper")
        trap = os.path.join(this_boot.tmp, "elsewhere")
        os.symlink(trap, os.path.join(this_boot.run, f"given-{rec['id']}"))
        with pytest.raises(permissions.NotPermitted, match="could not be written .*it is NOT in force"):
            permissions.give(control, rec, permissions.phrase(rec))
        assert not os.path.exists(trap) and not opens(control, "paper")
        rec = this_boot.give(control, "diagnostic")
    finally:
        os.umask(old)
    st = os.stat(os.path.join(this_boot.run, f"given-{rec['id']}"))
    assert st.st_mode & 0o777 == 0o640 and st.st_nlink == 1
    for bad in ("permit-XYZ", "../x", "permit-" + "a" * 17, ""):
        with pytest.raises(permissions.NotPermitted):
            permissions._name(bad, "given")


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
    assert p.revocations == tuple(os.path.join(this_boot.run, f"revoked-{json.loads(control.get_meta('permission:' + u))['id']}") for u in ("paper", "pilot"))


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
        assert (p.ts, p.until, sorted(p.closed), len(p.revocations)) == (NOW + 2 * HOUR, NOW + 10 * HOUR, [tuple(a), tuple(b)], 2)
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
            assert why is not None and ("one of its closed intervals, until 2027-01-05 17:00:00 UTC" in why or name == "warmup_exception"), (name, why)
    clock.t = b
    asked = []

    def get(host, path, timeout):
        asked.append(path)
        return 200, b"[]"
    for first, end, ok in ((jan(15, 30), jan(16), True), (jan(15, 30), jan(16, 1), False), (jan(16, 59), jan(17, 5), False), (jan(17), jan(17, 5), True)):
        fetch = live.candle_fetch(gates.path, lambda f=first, e=end: (f, e), earliest_s=0, get=get, permits=("history",))
        if ok:
            assert json.loads(fetch())["asked"] == [first, end]
        else:
            n = len(asked)
            with pytest.raises(live.SourceBlocked, match="touches a closed interval"):
                fetch()
            assert len(asked) == n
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
            with pytest.raises(live.SourceBlocked, match="touches a closed interval"):
                fetch()
            assert len(strikes) == n
    clock.t = jan(18, 30) * 1000
    for kw, ok in ((dict(from_s=jan(15), until_s=jan(16)), True), (dict(from_s=jan(15), until_s=jan(16, 1)), False), (dict(from_s=jan(16, 59), until_s=jan(17, 5)), False),
                   (dict(from_s=jan(17), until_s=jan(17, 5)), True)):
        call = lambda kw=kw: backfill.preview(gates.led, gates.bf, str(gates.tmp / "spot-minutes.db"), enabled=True, permission=BASIS, open_hours=1, **kw)  # noqa: E731
        if ok:
            assert call()["can_send_orders"] is False
        else:
            with pytest.raises(backfill.BackfillBlocked, match="touches a closed interval"):
                call()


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


SAID = {"revoked": "it was revoked", "ended": "it ended at", "a closed interval": "one of its closed intervals"}


@pytest.fixture
def online(monkeypatch):
    monkeypatch.delenv("KT_OFFLINE")
    monkeypatch.setattr(shadow, "parity_blocker", lambda artifacts_dir, pin: None)


@pytest.mark.parametrize("how", sorted(SAID))
def test_an_observe_run_ends_within_a_second_of_its_permission_closing(tmp_path, online, this_boot, how):
    w = this_boot.from_before(lambda: FakeWorld(tmp_path))                        # (the old acknowledgment in it opens nothing here)
    this_boot.every_ledger_reads(w.clock)
    with pytest.raises(permissions.NotPermitted, match="visible paper: none is on record"):
        w.run(permit_for(), lambda a: True, artifacts=str(tmp_path / "artifacts"))
    assert (w.sockets, w.gets, w.listings) == ([], [], [])
    _given_for(this_boot, w, "paper", how)
    close, seen = _closes(this_boot, w, "paper", how), {}

    def until(a):
        if "at" not in seen and a.run.counts["seconds"] >= 2:
            close()
            seen.update(at=w.clock(), sockets=len(w.sockets))
        return False                                                              # never: the run must end by itself
    with pytest.raises(permissions.NotPermitted, match=SAID[how]):
        w.run(permit_for(), until, artifacts=str(tmp_path / "artifacts"), timeout_s=20)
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
    if how != "revoked":                                                          # given anew with an end, or an interval, a few seconds ahead
        this_boot.revoke(path, "paper", clock=fw.clock)
        t = fw.clock()
        this_boot.give(path, "paper", clock=fw.clock, **(dict(until_ts=t + 4_000) if how == "ended" else dict(closed=[(t + 4_000, t + HOUR)])))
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
        x = Pilot(tmp_path / str(i), this_boot, *uses)
        with pytest.raises(pilot.PilotBlocked, match="release: BTC modes are sealed"):
            x.w.preview()
        assert x.w.ex.create_calls == 0
    x = Pilot(tmp_path / "both", this_boot, "paper", "pilot")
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
        x = Pilot(tmp_path / str(i), this_boot, "paper", "pilot", **kw)
        with pytest.raises(pilot.PilotBlocked, match="ends at|has a closed interval"):
            x.w.preview()
        assert x.w.ex.create_calls == 0
    x = Pilot(tmp_path / "reaches", this_boot, "paper", "pilot", until_ts=jan(15, 16, 5) * 1000)      # to the millisecond of the close: enough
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
    assert x.w.ex.create_calls == 1 and out["orders_sent"] == 1 and out["pilot_stopped"] == "permission_revoked"
    assert out["reconciled"] and not out["unresolved"]
    with pytest.raises(pilot.PilotBlocked):                                       # given again or not: that run is over
        x.w.run(p)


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
    assert seen["n"] == 1 and w.ex.create_calls == 0 and out["orders_sent"] == 0 and out["pilot_stopped"] == "permission_revoked"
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
    assert rc == 0 and {u: x["open"] for u, x in json.loads(out).items()} == {u: False for u in USES}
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
    assert not any(x["open"] for x in json.loads(kt("permit", "status")[1]).values())
    rc, out = give(*GIVE)
    assert rc == 0 and out.startswith("given: feed diagnostics, until 2027-01-06 00:00:00 UTC or this machine's next restart. It starts and arms nothing.")
    assert not re.search(FakeTerminal.PERMIT, out)                                # the line is on the terminal alone
    st = json.loads(kt("permit", "status")[1])
    assert st["diagnostic"]["open"] is True and [u for u in USES if st[u]["open"]] == ["diagnostic"]
    full = json.loads(kt("status")[1])
    assert full["permissions"] == st and BASIS not in json.dumps(full) and full["release_acknowledged"] is False
    rc, out = kt("permit", "revoke", "diagnostic", "--by", "owner", "--why", BASIS)
    assert rc == 0 and out.startswith("revoked: feed diagnostics. What it opened is refused from now on")
    assert json.loads(kt("permit", "status")[1])["diagnostic"]["why"] == "it was revoked"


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
