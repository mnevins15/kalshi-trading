"""Five separate permissions for BTC activity, each closed until the owner gives it (31T, part 3).

    diagnostic   `kt feed-check` and `kt feed-check --options-health`: counts of messages, never a value of the rule
    history      `kt backfill`: the spot venue's one-minute candles of earlier days
    blind        an observe run whose record of the rule is sealed and whose every other output is health only
    paper        an observe or a paper run whose results can be read
    pilot        the pilot's evaluator, preview, arming and sender, for the one market of the pilot's own approval

WHY THEY EXIST. Every BTC gate used to ask for one thing, the release acknowledgment (`guards.RELEASE_STATEMENT`), which
states that the December read was an ELIGIBLE read. That read, E-021, was inconclusive with documented departures, and the
owner holds it ineligible for that form. So the form opens nothing on a machine that can reach a venue
(`guards.RELEASE_CLOSED`), and it is not reworded here. What can open a gate is a permission for exactly what the gate guards.

WHAT ONE IS. The owner's own decision for one use, until a stated moment, with the facts as research reported them (`FACTS`)
written into it. It declares no research eligibility and no result, and it says so. It is not evidence of a right to any data:
the per-source grants (`guards.grant_data`) are asked beside it, as are the approval of the model, parity, the protected
dates, the 5 pm exclusion, the STOP switches and every approval of a run, a preview or an order. It replaces none of them.

CLOSED BY DEFAULT. No record: closed. None of them implies another. A gate that names no use is opened by none of them. A
record that cannot be read, was changed, or is of another form: closed. The wording the owner read is part of the record: a
build that words a permission differently closes the earlier ones, and the owner reads and gives them again.

WHAT CLOSES ONE. Its end, which every permission has. A revocation. A restart of the machine (the owner, 24 December 2026:
"a reboot should end an approval"). And, for as long as it lasts, a closed interval. From that moment every new connection
and every request is refused, and a run that is going ends at its next second, for good (while its strategy process is slow
to answer, when it has answered: `client.Core` waits 120 s at most). It does so too when the permission was given again
meanwhile, or the closed interval has passed by then (`Pass.follows`). An armed pilot looks for itself (`Pass.ended`).

CLOSED FOR A MOMENT IS NOT THE END OF ONE. When the records cannot be read, or the machine's clock stands before the
permission's beginning, nothing is open at that moment, as ever; but nobody took the permission back. Then the refusal is
`CannotTell`: a run stops as for a fault and may be started again, and a source asks once more at its next turn.

A CLOSED INTERVAL BELONGS TO THE MACHINE, NOT TO ONE PERMISSION. The owner names it when giving one (`--closed`). It goes on
ONE list in the control ledger (`CLOSED`), written with that permission, and every permission keeps it, those given later too:
nothing runs in it, and no candle and no market of it is asked for, then or ever after. The list only grows; no command takes
anything from it. Its cost is part of what the owner confirms: the rule has no value until seven days after it.

BLIND AND VISIBLE ARE NEVER IN FORCE TOGETHER. Whether another one stands is read from this boot's own record, which holds every
permission given on this boot, whichever ledger it was written into. Two that exclude each other, found there, are both closed.

A RESTORED LEDGER OPENS NOTHING. The record in the control ledger counts only together with this boot's own record of the same
permission (`RUN_DIR`, in memory: emptied at every boot, in no backup and on no disk snapshot). A ledger from a backup, a ledger
of another machine, or a machine started from a disk snapshot has none. An older copy of this ledger, put back after a
revocation during the same boot, finds the revocation there. NOT CLAIMED: whoever can act as the user `kt` on the running
machine can write both records, as they could write the acknowledgment before; and a machine brought back with its memory (not a
start from disk) is the same boot.

ORDER OF WRITING. Given: this boot's file, which is what opens it, is the last thing made inside the ledger's own write, just
before that is committed. Stopped in between, there is at most a file without a record, which opens nothing. Revoked: this
boot's file first, then the ledger; and where the revocation cannot be written there, the file that opened it is taken away.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import stat
import uuid
from datetime import datetime, timezone

from . import guards

USES = ("diagnostic", "history", "blind", "paper", "pilot")
NAMES = {"diagnostic": "feed diagnostics", "history": "history", "blind": "blind observation", "paper": "visible paper", "pilot": "the pilot"}
VISIBLE = ("paper", "pilot")                 # the rule's results can be seen under these: never beside a blind observation
NEEDS_RESEARCH = ("blind", "paper", "pilot")   # these touch research's proposed confirmation: its statement must be named
FORM = 1
DAY_MS = 86_400_000
# PROVISIONAL: how long one may last at most. The run or approval it stands behind has limits of its own, and keeps them.
MOST_MS = {"diagnostic": 7 * DAY_MS, "history": 7 * DAY_MS, "blind": 31 * DAY_MS, "paper": 31 * DAY_MS, "pilot": 7 * DAY_MS}
AHEAD_MS = 7 * DAY_MS                         # and how far ahead its beginning may lie: none is given on facts that are weeks old by then
CONFIRM_WITHIN_MS = 300_000                  # shown, then confirmed within five minutes, as every other approval here
CLOSED = "permission:closed"                  # the ledger's one list of closed intervals, which every permission keeps
CLOSED_BACK_MS = 120 * DAY_MS                 # one may begin this long ago at most: a date of the wrong year is refused, two months named whole are not
STATED_LEAST = guards.GRANT_BASIS_MIN

RUN_DIR = "/run/kt-permit"                   # THIS BOOT'S RECORD (deploy/systemd/tmpfiles-kt.conf: 2750 kt:kt). The sender reads it, and cannot write it

FACTS = ("Research closed the December read (E-021) with the label \"E-021 completed under a documented protocol deviation. Not "
         "strictly compliant with the registration of December 13, 2026.\" Its registered reading was inconclusive. The owner "
         "holds it ineligible for the release acknowledgment. This permission is not that acknowledgment: it declares no "
         "research eligibility and no result, and it is no evidence of a right to any data.")
_CONFIRMATION = ("Research has proposed (1 January 2027, a draft) a blind confirmation over 29 December 2026 to 17 February 2027.")
OPENS = {
    "diagnostic": ("`kt feed-check` and `kt feed-check --options-health`, for the sources you granted to each (data grants for "
                   "`diagnostic` and for `health`), with both STOP switches set. It counts messages. The rule is handed no history of "
                   "earlier days, so it has no value in any second. It opens no observation, no history, no paper and no order."),
    "history": ("`kt backfill`: one-minute BTC-USD candles of earlier days from Coinbase, under that command's own authorization. It "
                "opens no stream, runs no strategy and sends no order."),
    "blind": ("an observe run authorized as blind. What the rule answers goes into a sealed record this machine cannot open. Every "
              "other output is the health of the feeds: no value, signal, result, profit or count of the rule. It opens no visible "
              f"observation, no paper and no order. {_CONFIRMATION}"),
    "paper": ("an observe run or a paper run whose results you can read, under that run's own authorization. It opens no blind "
              f"observation and no order. {_CONFIRMATION} Results you can read end blindness for the days they cover."),
    "pilot": ("the pilot's evaluator, preview, arming and sender, beside the visible paper permission and under the pilot's own "
              "approval, its one market and its limits. By itself it sends nothing, arms nothing and raises no limit. "
              f"{_CONFIRMATION} It asks that real-money BTC activity be declared in its registration beforehand."),
}
ALWAYS_CLOSED = ("whatever this says: 7 to 29 December 2026 (the protected window with its buffers) and the 5 pm events with the "
                 "four 15-minute markets that depend on each")


class NotPermitted(guards.NotReleased):
    """No permission for this use is in force, and no release acknowledgment opens the gate. Nothing was opened or asked."""


class CannotTell(NotPermitted):
    """The gate is closed at this moment because what would open it cannot be read, or the machine's clock stands before its
    beginning. Nobody ended it: whoever asks again later may find it open."""


def _utc(ms: int) -> str:
    return datetime.fromtimestamp(int(ms) / 1000, timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")


def _key(use: str) -> str:
    return f"permission:{use}"


def _is_ms(v) -> bool:
    return isinstance(v, int) and not isinstance(v, bool) and v > 0


def _said(text) -> str:
    return " ".join(str(text or "").split())


def named(uses) -> tuple:
    """`uses` as a tuple of known uses, each once. An unknown one is a fault of the caller, never an open gate."""
    uses = (uses,) if isinstance(uses, str) else tuple(uses)
    wrong = [u for u in uses if u not in USES]
    if wrong:
        raise ValueError(f"no such permission: {wrong[0]!r} (one of {', '.join(USES)})")
    return tuple(dict.fromkeys(uses))


def for_data(uses, *, blind: bool = False) -> tuple:
    """The permissions an activity needs, from the data uses it needs (`guards.DATA_USES`). Observing in the open shows
    the rule's results as paper does, so it needs the same permission; blind, it needs its own."""
    table = {"diagnostic": "diagnostic", "history": "history", "observe": "blind" if blind else "paper", "paper": "paper", "pilot": "pilot"}
    if blind and tuple(uses) != ("observe",):
        raise ValueError("only an observe run can be blind")
    return named(table[u] for u in uses)


# ------------------------------------------------------------------------------------------- closed intervals
def _spans(v) -> list | None:
    """`v` as a list of closed intervals [a, b), in milliseconds; None when it is not one."""
    if not isinstance(v, (list, tuple)) or not all(isinstance(c, (list, tuple)) for c in v):
        return None
    return [list(c) for c in v] if all(len(c) == 2 and _is_ms(c[0]) and _is_ms(c[1]) and c[0] < c[1] for c in v) else None


def _merged(*lists) -> tuple:
    """All of them as one list in order: none touches the next."""
    out: list = []
    for a, b in sorted(tuple(c) for spans in lists for c in spans):
        if out and a <= out[-1][1]:
            out[-1] = (out[-1][0], max(b, out[-1][1]))
        else:
            out.append((a, b))
    return tuple(out)


def _held(control) -> tuple | None:
    """The ledger's list; None when it cannot be read: then no permission is in force."""
    raw = control.get_meta(CLOSED) if control is not None else None
    if raw is None:
        return ()
    try:
        rec = json.loads(raw)
    except (TypeError, ValueError):
        return None
    spans = _spans(rec.get("spans")) if isinstance(rec, dict) and rec.get("form") == FORM else None
    return None if spans is None else _merged(spans)


def _span(a: int, b: int) -> str:
    return f"{_utc(a)} to {_utc(b)}"


# ------------------------------------------------------------------------------------------- this boot's own record
# `given-<id>`: what the owner confirmed and every closed interval known at that moment, as JSON. It is what opens a permission.
# `revoked-<id>`: that one is over. Only its being there counts. Files of any other name are nothing to this module.
_FILE = re.compile(r"(given|revoked)-(permit-[0-9a-f]{16})")
_FILE_MOST = 262_144


def _name(permit_id: str, what: str) -> str:
    if not _FILE.fullmatch(f"{what}-{permit_id}"):
        raise NotPermitted("a permission's id is not one this build makes")
    return os.path.join(run_dir(), f"{what}-{permit_id}")


def run_dir() -> str:
    """`RUN_DIR`; for the offline tests that run real processes, the folder `KT_TEST_PERMIT_DIR` names. Like every other
    test switch, it is refused unless the process is offline."""
    other = os.environ.get("KT_TEST_PERMIT_DIR", "").strip()
    if not other:
        return RUN_DIR
    if not guards.offline():
        raise guards.IsolationError("KT_TEST_PERMIT_DIR is for offline tests only")
    return other


def _folder(mode: int) -> bool:
    try:
        st = os.lstat(run_dir())
    except OSError:
        return False
    return stat.S_ISDIR(st.st_mode) and os.access(run_dir(), mode)


def _new_file(path: str, text: str) -> None:
    """Made here or not at all: no file is replaced and no link followed. Readable by the group (the sender), whatever this
    process's umask. Raises OSError."""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o640)
    try:
        os.fchmod(fd, 0o640)
        data = text.encode()
        if os.write(fd, data) != len(data):
            raise OSError("written short")
        os.fsync(fd)
    finally:
        os.close(fd)


def _put_given(rec: dict, closed: tuple) -> None:
    """What opens a permission. It gets its name whole, in one step: whoever looks finds all of it or nothing. Raises OSError
    when it could not be made, and then none is there."""
    name = _name(rec["id"], "given")
    draft = name + ".new"
    try:
        _new_file(draft, json.dumps({"digest": rec["digest"], "use": rec["use"], "until": rec["until_ts"], "closed": [list(c) for c in closed]}) + "\n")
        os.link(draft, name)                                   # fails where anything of that name is, a link included
    finally:
        try:
            os.unlink(draft)
        except OSError:                                        # nothing reads it, and a restart empties the folder
            pass


def _read_given(permit_id: str) -> dict | None:
    """One `given` file, or None when it cannot be read as one. Raises FileNotFoundError when there is none."""
    try:
        fd = os.open(_name(permit_id, "given"), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    except FileNotFoundError:
        raise
    except OSError:
        return None
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return None
        raw = os.read(fd, _FILE_MOST + 1)
    except OSError:
        return None
    finally:
        os.close(fd)
    try:
        f = json.loads(raw) if len(raw) <= _FILE_MOST else None
    except (ValueError, RecursionError):
        return None
    good = (isinstance(f, dict) and re.fullmatch(r"[0-9a-f]{64}", str(f.get("digest"))) and f.get("use") in USES
            and _is_ms(f.get("until")) and _spans(f.get("closed")) is not None)
    return f if good else None


def _this_boot() -> dict | None:
    """Every permission given on this boot, whichever ledger it was written into: {id: (its `given` file, or None when that
    cannot be read; whether it was revoked)}. None when the folder itself cannot be read: then no permission is in force."""
    if not _folder(os.R_OK | os.X_OK):
        return None
    try:
        found = [m.groups() for m in map(_FILE.fullmatch, os.listdir(run_dir())) if m]
    except OSError:
        return None
    revoked, out = {i for what, i in found if what == "revoked"}, {}
    for what, i in found:
        if what == "given":
            try:
                out[i] = (_read_given(i), i in revoked)
            except FileNotFoundError:                          # taken away since the folder was listed: not given any more
                pass
    return out


def _unreadable(files: dict) -> bool:
    return any(f is None and not revoked for f, revoked in files.values())


def _excludes(a: str, b: str) -> bool:
    """Seeing the rule's results is what blind observation excludes."""
    return (a == "blind" and b in VISIBLE) or (b == "blind" and a in VISIBLE)


def _standing(files: dict, now: int) -> set:
    """The uses given on this boot that are neither revoked nor ended (one that begins later stands already)."""
    return {f["use"] for f, revoked in files.values() if f is not None and not revoked and now < f["until"]}


def _beside(use: str, files: dict, now: int) -> str | None:
    """A use that stands on this boot and excludes this one."""
    return next((u for u in sorted(_standing(files, now)) if _excludes(use, u)), None)


def _shut_here(permit_id: str) -> bool:
    """Close one on this boot, whatever is broken: its revocation is written, and where that cannot be, what opened it is
    taken away. True when one of the two is so."""
    try:
        _new_file(_name(permit_id, "revoked"), "revoked\n")
    except OSError:                                            # there already; or made and not filled, which does as well; or not made
        pass
    try:
        if os.path.lexists(_name(permit_id, "revoked")):
            return True
        os.unlink(_name(permit_id, "given"))
    except FileNotFoundError:
        return True
    except OSError:
        return False
    return True


# ------------------------------------------------------------------------------------------- reading one
def digest(rec: dict) -> str:
    """Of everything the owner was shown. The revocation, which comes later, is not part of it."""
    return hashlib.sha256(json.dumps({k: v for k, v in rec.items() if k not in ("digest", "revoked")}, sort_keys=True).encode()).hexdigest()


def _well_formed(rec, use: str) -> bool:
    return (isinstance(rec, dict) and rec.get("form") == FORM and rec.get("use") == use and rec.get("facts") == FACTS and rec.get("opens") == OPENS[use]
            and isinstance(rec.get("id"), str) and all(_is_ms(rec.get(k)) for k in ("ts", "from_ts", "until_ts"))
            and rec["ts"] <= rec["from_ts"] <= rec["ts"] + AHEAD_MS and rec["from_ts"] < rec["until_ts"] <= rec["from_ts"] + MOST_MS[use]
            and _spans(rec.get("closed")) is not None and _spans(rec.get("closed_before")) is not None
            and len(_said(rec.get("basis"))) >= STATED_LEAST and bool(_said(rec.get("by")))
            and (use not in NEEDS_RESEARCH or _research_problem(rec.get("research")) is None) and rec.get("digest") == digest(rec))


def _around(control, now_ms: int | None = None) -> tuple:
    """What each permission is held against at one moment: (that moment, this boot's record or None, every closed interval on
    record or None). None: it cannot be read."""
    now = int(now_ms) if now_ms is not None else 0 if control is None else control.now()
    files, held = _this_boot(), _held(control)
    closed = None if files is None or held is None else _merged(held, *(f["closed"] for f, _revoked in files.values() if f is not None))
    return now, files, closed


def _look(control, use: str, around: tuple) -> tuple[dict | None, str, str]:
    """(the record, its state, why it is not open). The state is `open`; `later` or `interval` (given and alive, and
    not open at this moment); `unread` (what would show whether it is open cannot be read); or `shut`."""
    raw = control.get_meta(_key(use)) if control is not None else None
    if not raw:
        return None, "shut", "none is on record"
    try:
        rec = json.loads(raw)
    except (TypeError, ValueError):
        rec = None
    if not _well_formed(rec, use):
        return None, "shut", ("the one on record was given under another build's words or limits, was changed, or cannot be read: read the "
                              "terms and give it again")
    now, files, closed = around
    if rec.get("revoked"):
        return rec, "shut", "it was revoked"
    boot = guards.boot_id()
    if boot is None:
        return rec, "unread", "this boot of the machine cannot be identified"
    if rec.get("boot") != boot:
        return rec, "shut", "it was given before this machine last started, or on another one: a restart ends a permission"
    if files is None:
        return rec, "unread", f"this boot's own record of it cannot be read ({RUN_DIR})"
    given, revoked = files.get(rec["id"], (None, False))
    if revoked:
        return rec, "shut", "it was revoked on this boot"
    if _unreadable(files):
        return rec, "unread", (f"a file of this boot's own record cannot be read ({RUN_DIR}): `kt permit revoke` closes it, together with the "
                               "permission you name, so name one that nothing needs. A restart closes it too")
    if given is None or (given["digest"], given["use"]) != (rec["digest"], use):
        return rec, "shut", "this boot has no record of it being given here: a restored or copied ledger opens nothing"
    if now >= rec["until_ts"]:
        return rec, "shut", f"it ended at {_utc(rec['until_ts'])}"
    if closed is None:
        return rec, "unread", "the list of closed intervals on record cannot be read, so nothing is open"
    if now < rec["ts"]:                                        # and nothing else is judged by such a clock
        return rec, "later", f"it was given at {_utc(rec['ts'])}, and this machine's clock is behind that"
    other = _beside(use, files, now)
    if other is not None:
        return rec, "shut", f"{NAMES[other]} was given on this boot too, and each excludes the other: revoke one of them"
    if now < rec["from_ts"]:
        return rec, "later", f"it begins at {_utc(rec['from_ts'])}"
    for a, b in closed:
        if a <= now < b:
            return rec, "interval", f"this is one of the closed intervals, until {_utc(b)}"
    return rec, "open", ""


def problem(control, use: str, now_ms: int | None = None) -> str | None:
    """Why no permission for `use` is in force at this moment, in words; None when one is."""
    _rec, state, why = _look(control, *named(use), _around(control, now_ms))
    return None if state == "open" else why


_MADE_HERE = object()


class Pass:
    """What `require` returns, and nothing else makes: at the moment `at` the gate was open, for these uses. `ts` is the moment
    it opened, `until` when it ends (None: the acknowledgment has no end), `closed` every closed interval on record. `given`
    names the permissions it stands on, which an armed pilot looks up again and again (`ended`)."""

    __slots__ = ("uses", "ts", "released", "until", "closed", "at", "given")

    def __init__(self, made_here, uses: tuple, ts: int, released: bool, until: int | None = None, closed: tuple = (), at: int = 0, given: tuple = ()):
        if made_here is not _MADE_HERE:
            raise TypeError("a pass is made by permissions.require alone")
        for k, v in (("uses", uses), ("ts", int(ts)), ("released", released), ("until", until), ("closed", closed), ("at", int(at)), ("given", given)):
            object.__setattr__(self, k, v)

    def __setattr__(self, name, value):
        raise AttributeError("a pass is not changed")

    def touches_closed(self, first_s: int, end_s: int) -> bool:
        """Whether the seconds [first_s, end_s) touch a closed interval: their data is not asked for."""
        return any(first_s * 1000 < b and a < end_s * 1000 for a, b in self.closed)

    def gap(self, first_ms: int, end_ms: int) -> str | None:
        """Why this pass does not reach over all of [first_ms, end_ms), or None when it does: nothing is authorized for a
        time in which it could not run."""
        if self.until is not None and end_ms > self.until:
            return f"the {self.words()} ends at {_utc(self.until)}, before {_utc(end_ms)}"
        for a, b in self.closed:
            if first_ms < b and a < end_ms:
                return f"the {self.words()} has a closed interval in that time, {_span(a, b)}"
        return None

    def over(self) -> tuple:
        """The closed intervals that lie behind it: what an exchange lists of them is not taken in (`live.listing_fetch`)."""
        return tuple((a, b) for a, b in self.closed if a <= self.at)

    def first_s(self, now_ms: int | None = None) -> int:
        """The first second whose data a RUN under this pass may ask for: none from before it opened, and none from before the
        end of a closed interval that has passed. Earlier minutes are `kt backfill`'s alone, under the history permission."""
        now = self.at if now_ms is None else now_ms
        return max(-(-t // 1000) for t in (self.ts, *(b for a, b in self.closed if a <= now)))

    def follows(self, last: "Pass") -> str | None:
        """Why what was going at the look `last` does not go on under this one, or None when it does. The gate was open at
        both. But a permission that was taken back and given again in between is another one, and a closed interval may be
        shorter than the second a run was busy with."""
        if self.given != last.given:
            return "a permission it stood on was revoked, and given again: that is another one"
        gone = next((c for c in self.closed if last.at < c[1] <= self.at), None)
        return None if gone is None else f"a closed interval has passed since it last looked, {_span(*gone)}"

    def ended(self, now_ms: int) -> str | None:
        """Why what this pass stands on is over, or None while it stands. Read from this boot's record alone: no ledger is
        opened, so it is quick, and it finds a revocation whatever became of the ledger. An armed pilot asks it at every turn
        and again just before an order's first byte, beside the STOP switches (`modes/sender.py`, `modes/handoff.py`)."""
        if self.released:
            return None
        files = _this_boot()
        if files is None:
            return "this boot's own record of the permissions cannot be read"
        for use, permit_id, was in self.given:
            f, revoked = files.get(permit_id, (None, False))
            if revoked:
                return f"the permission for {NAMES[use]} was revoked"
            if f is None or f["digest"] != was:
                return f"this boot's record of the permission for {NAMES[use]} is gone, or was changed"
            if _beside(use, files, now_ms) is not None:
                return f"a permission was given that excludes {NAMES[use]}"
        if _unreadable(files):
            return "a file of this boot's record of the permissions cannot be read"
        if now_ms >= self.until:
            return f"the {self.words()} ended at {_utc(self.until)}"
        for a, b in _merged(self.closed, *(f["closed"] for f, _revoked in files.values() if f is not None)):
            if a <= now_ms and self.at < b:                      # over again by now, perhaps: the sender waits seconds for an order's answer
                return f"a closed interval began at {_utc(a)}"
        return None

    def words(self) -> str:
        return "release acknowledgment" if self.released else "permission for " + " and ".join(NAMES[u] for u in self.uses)


def require(control, uses=()) -> Pass:
    """THE GATE OF EVERY BTC ACTIVITY, read afresh at every call (every connection, request, start, preview and arming, and
    every second of a run). Open when the release acknowledgment is on record and meets every rule, which no machine that
    can reach a venue can show today, or when a permission is in force for EACH of `uses`. A caller that names no use is
    opened by the acknowledgment alone. Raises `guards.NotReleased`: `NotPermitted`, or `CannotTell` where nothing but a record
    that cannot be read, or the clock, keeps it closed at this moment."""
    uses = named(uses)
    try:
        return Pass(_MADE_HERE, uses, guards.require_release(control)["ts"], True, at=control.now())
    except guards.NotReleased as e:
        if not uses:
            raise
        sealed = f"{e}; and no" if guards.STARTED_OFFLINE else "BTC modes are sealed: no"   # its words, never the exception: that would hold every caller's frame
    around = now, files, closed = _around(control)
    seen = {u: _look(control, u, around) for u in uses}
    shut = [f"{NAMES[u]}: {why}" for u, (_rec, state, why) in seen.items() if state != "open"]
    if shut:
        blind = "blind" in _standing(files or {}, now) and any(_excludes("blind", u) for u in uses)
        nobodys = all(state in ("open", "unread", "later") for _rec, state, _why in seen.values())
        raise (CannotTell if nobodys else NotPermitted)(f"{sealed} permission is in force for it (kt permit status): " + "; ".join(shut) + (
            ". Blind observation was given on this boot: nothing whose results can be read runs beside it. A blind run is the "
            "observe run previewed with --blind" if blind else ""))
    recs = [(u, rec) for u, (rec, _state, _why) in seen.items()]
    return Pass(_MADE_HERE, uses, max(r["from_ts"] for _u, r in recs), False, min(r["until_ts"] for _u, r in recs), closed, now,
                tuple((u, r["id"], r["digest"]) for u, r in recs))


def read_file(control_path: str, look):
    """`look(control)` on the control ledger's FILE, opened for this one look: for any thread, at any moment (a ledger object
    belongs to the thread that made it). A file that is not there, or cannot be read at this moment, opens nothing and ends
    nothing (`CannotTell`)."""
    from .ledger import Ledger, LedgerError
    try:
        control = Ledger(control_path, readonly=True)
        try:
            return look(control)
        finally:
            control.close()
    except (LedgerError, sqlite3.Error) as e:
        raise CannotTell(f"BTC modes are sealed: no control ledger to read an acknowledgment or a permission from ({type(e).__name__}: {e})") from e


def require_file(control_path: str, uses=()) -> Pass:
    """`require`, read from the control ledger's FILE (`read_file`)."""
    return read_file(control_path, lambda control: require(control, uses))


def shown(by) -> None:
    """The exchange client's own last check before it names a BTC market to the exchange: the caller shows the pass it was
    given just now, or the control ledger, whose release acknowledgment is then read."""
    if not isinstance(by, Pass):
        guards.require_release(by)


# ------------------------------------------------------------------------------------------- giving and revoking
def _research_problem(r) -> str | None:
    if not isinstance(r, dict) or len(_said(r.get("name"))) < 4:
        return "name research's statement (its file's name) that this decision rests on"
    if not re.fullmatch(r"[0-9a-f]{64}", str(r.get("sha256") or "")):
        return "give the SHA-256 of research's statement: 64 characters of 0-9 and a-f, as research sent it"
    return None


def terms(control, use: str, *, basis: str, by: str, until_ts: int, from_ts: int | None = None, closed=(), research: dict | None = None) -> dict:
    """The permission exactly as it would be recorded, for the owner to read. Nothing is written. `research` names the
    statement the decision rests on ({"name", "sha256"}): it is the owner's word, and this engine does not read it. Without
    `from_ts` it begins at this moment, when its terms are shown."""
    (use,) = named(use)
    now = control.now()
    start = now if from_ts is None else from_ts
    if not _is_ms(start) or not now <= start <= now + AHEAD_MS:
        raise NotPermitted(f"a permission begins now or within {AHEAD_MS // DAY_MS} days")
    if not _is_ms(until_ts) or not start < until_ts <= start + MOST_MS[use]:
        raise NotPermitted(f"say when it ends: after it begins, and within {MOST_MS[use] // DAY_MS} days of that ({NAMES[use]})")
    for ts in (start, until_ts):
        guards.assert_ts_allowed(ts, "a permission")
    said, who = _said(basis), _said(by)
    if len(said) < STATED_LEAST:
        raise NotPermitted("state why you give it, in your own words: what you read or were told, by whom and when (--basis \"...\")")
    if not who:
        raise NotPermitted("a permission needs the owner's name")
    spans = _spans(closed)
    if spans is None:
        raise NotPermitted("a closed interval is two times, the first before the second")
    if any(a < now - CLOSED_BACK_MS or b > until_ts for a, b in spans):
        raise NotPermitted(f"a closed interval begins no earlier than {CLOSED_BACK_MS // DAY_MS} days ago, and ends no later than the permission it is "
                           "named with. Is its date right? No command takes one back")
    if use in NEEDS_RESEARCH:
        why = _research_problem(research)
        if why is not None:
            raise NotPermitted(f"{NAMES[use]}: {why}")
    boot = guards.boot_id()
    if boot is None or not _folder(os.R_OK | os.W_OK | os.X_OK):
        raise NotPermitted(f"this boot's own record cannot be written ({RUN_DIR}), so nothing can be in force here. Nothing was recorded")
    around = _around(control)
    _conflicts(use, around)
    if any(a <= start and until_ts <= b for a, b in _merged(spans, around[2])):
        raise NotPermitted("its whole time lies in a closed interval, so it would never be open")
    rec = dict(form=FORM, id="permit-" + uuid.uuid4().hex[:16], use=use, facts=FACTS, opens=OPENS[use], basis=said,
               research=None if research is None else {"name": _said(research.get("name")), "sha256": str(research.get("sha256"))},
               from_ts=int(start), until_ts=int(until_ts), closed=[list(c) for c in _merged(spans)], closed_before=[list(c) for c in around[2]],
               by=who, ts=now, boot=boot)
    rec["digest"] = digest(rec)
    assert _well_formed(rec, use)
    return rec


def _conflicts(use: str, around: tuple) -> None:
    """One permission a use, and never a blind one beside a visible one, whichever ledger either was written into."""
    now, files, closed = around
    if files is None or _unreadable(files):
        raise NotPermitted(f"this boot's own record cannot be read ({RUN_DIR}), so nothing is given. `kt permit revoke {use}` closes a file of it that "
                           "cannot be read, and so does a restart")
    if closed is None:
        raise NotPermitted("the list of closed intervals on record cannot be read, so nothing is given")
    if use in _standing(files, now):
        raise NotPermitted(f"a permission for {NAMES[use]} was given on this boot already, and stands: revoke it first (kt permit revoke {use})")
    other = _beside(use, files, now)
    if other is not None:
        raise NotPermitted(f"{NAMES[use]} cannot stand beside {NAMES[other]}: the rule's results would be seen. Revoke {other} first")


def phrase(rec: dict) -> str:
    return f"PERMIT {rec['use']} {rec['digest'][:16]}"


def _write(db, key: str, value: dict) -> None:
    db.execute("INSERT INTO meta(k,v) VALUES(?,?) ON CONFLICT(k) DO UPDATE SET v=excluded.v", (key, json.dumps(value, sort_keys=True)))


def give(control, rec: dict, typed: str) -> None:
    """Record a permission the owner was shown (`terms`) and confirmed by typing its line. Everything is checked again, inside
    the one write that stores it with its closed intervals and its line in the journal: of two given at the same moment, the
    second sees the first. What opens it is made last, so that a command stopped at any point leaves it closed."""
    use = rec.get("use") if isinstance(rec, dict) else None
    if use not in USES or not _well_formed(rec, use) or rec.get("revoked"):
        raise NotPermitted("these are not the terms this build made")
    if _said(typed) != phrase(rec):
        raise NotPermitted("the line typed is not the one shown: nothing was recorded")
    now = control.now()
    if not rec["ts"] <= now <= rec["ts"] + CONFIRM_WITHIN_MS:
        raise NotPermitted("more than five minutes passed since the terms were shown: nothing was recorded. Ask for them again")
    if rec["boot"] != guards.boot_id() or not _folder(os.R_OK | os.W_OK | os.X_OK):
        raise NotPermitted(f"this boot's own record cannot be written ({RUN_DIR}): nothing was recorded")
    made = False
    try:
        with control.tx() as db:
            around = _around(control)
            _conflicts(use, around)
            closed = _merged(around[2], rec["closed"])
            _write(db, _key(use), rec)
            if closed:
                _write(db, CLOSED, {"form": FORM, "spans": [list(c) for c in closed]})
            control.journal("permission_given", rec)
            _put_given(rec, closed)
            made = True
    except BaseException as e:
        if made:                                               # the ledger did not take it: it opened nothing, and is not left to stand in the way
            try:
                os.unlink(_name(rec["id"], "given"))
            except OSError:
                pass
        if isinstance(e, (OSError, sqlite3.Error)):
            what = "this boot's own record" if isinstance(e, OSError) else "the control ledger"
            raise NotPermitted(f"{what} could not be written ({type(e).__name__}: {e}): it is NOT in force, and nothing was recorded") from None
        raise


def revoke(control, use: str, *, by: str, why: str) -> dict:
    """Close one, now: the next connection, request, preview or arming it stood behind is refused, a run under it ends at its
    next second, and an armed pilot ends. Every one of this use that was given on this boot is closed, whichever ledger it was
    written into, and every file of this boot's record that cannot be read. Where the folder of that record is there and cannot
    be looked at, another ledger's may stand in it: it is not said to be closed.

    {"this_boot": closed on this boot, which is what an armed pilot sees, "ledger": written there}. Where `this_boot` is False,
    an armed pilot is NOT ended by this; where `ledger` is False, this boot's record closes it and a restart ends it."""
    (use,) = named(use)
    who, said = _said(by), _said(why)
    if not who or len(said) < STATED_LEAST:
        raise NotPermitted("a revocation needs the owner's name and the reason (--why \"...\")")
    raw = rec = None
    try:                                                       # a ledger that cannot be opened (None) or read keeps none open: it is closed on this boot
        raw = None if control is None else control.get_meta(_key(use))
        rec = json.loads(raw) if raw else None
    except (TypeError, ValueError, sqlite3.Error):
        pass
    files = _this_boot()
    ids = {i for i, (f, _revoked) in (files or {}).items() if f is None or f["use"] == use}
    if isinstance(rec, dict) and _FILE.fullmatch(f"given-{rec.get('id')}"):
        ids.add(rec["id"])
    unseen = files is None and os.path.lexists(run_dir())
    if not raw and not ids:
        raise NotPermitted(f"{NAMES[use]}: none is on record" + (
            f" in this ledger, and this boot's own record cannot be looked at ({RUN_DIR}): one of another ledger may stand there. "
            "A restart of this machine ends it" if unseen else ", so there is nothing to revoke"))
    here = all([_shut_here(i) for i in sorted(ids)]) and not unseen         # each of them, whatever became of the one before
    if control is None:
        return {"this_boot": here, "ledger": False}
    done = {"ts": control.now(), "by": who, "why": said}
    try:
        with control.tx() as db:                               # the record and its line in the journal, both or neither
            if raw:
                _write(db, _key(use), dict(rec if isinstance(rec, dict) else {"form": FORM, "use": use, "could_not_be_read": True}, revoked=done))
            control.journal("permission_revoked", {"use": use, "ids": sorted(ids), **done, "on_this_boots_record": here})
        wrote = True
    except sqlite3.Error:
        wrote = False
    return {"this_boot": here, "ledger": wrote}


def taken_back(control) -> set:
    """Every permission that was revoked, by its id, from the ledger's journal: it stays there when another is given."""
    return {i for (body,) in control.db.execute("SELECT body FROM journal WHERE kind = 'permission_revoked'") for i in json.loads(body)["ids"]}


def _opens_at(rec: dict, closed: tuple, now: int) -> int | None:
    """When one that is given and not open yet opens by itself; None when it never does before its end."""
    t = max(now, rec["from_ts"])
    for a, b in closed:                                        # in order, and none touches the next
        if a <= t < b:
            t = b
    return t if t < rec["until_ts"] else None


def state(control) -> dict:
    """What `kt status` and `kt permit status` show of each use: whether it is open now, why not, its times, and when it opens
    by itself if it is to. Not the owner's own words."""
    out, around = {}, _around(control)
    for u in USES:
        rec, how, why = _look(control, u, around)
        out[u] = {"open": True} if how == "open" else {"open": False, "why": why}
        if rec is not None:
            out[u].update(given=_utc(rec["ts"]), begins=_utc(rec["from_ts"]), ends=_utc(rec["until_ts"]))
            if rec["closed"]:
                out[u]["closed_intervals"] = [_span(a, b) for a, b in rec["closed"]]
            at = _opens_at(rec, around[2], around[0]) if how in ("later", "interval") else None
            if at is not None:
                out[u]["opens_by_itself"] = _utc(at)
    return out


def closed_spans(control) -> tuple | None:
    """Every closed interval on record, which every permission keeps ([from, until) in milliseconds); None: it cannot be read."""
    held = _held(control)
    return None if held is None else _merged(held, *(f["closed"] for f, _revoked in (_this_boot() or {}).values() if f is not None))


def closed_intervals(control) -> list[str]:
    """`closed_spans`, in words."""
    spans = closed_spans(control)
    return ["the list on record cannot be read, so nothing is open"] if spans is None else [_span(a, b) for a, b in spans]


CLOSED_MEANS = ("In a closed time nothing of BTC runs on this machine under any permission, and no candle or market of it is asked for, "
                "then or later. Every later permission keeps it, and no command takes it back. What is on record here already stays, and the "
                "rule goes on reading it: name a closed time before its data comes in.")
CLOSED_COSTS = ("What it costs: the rule has no value until seven days after a closed time ends, and no market counts for the launch until "
                "about 64 days after it.")


def lines(rec: dict) -> list[str]:
    """The terms in words, in the order the owner reads them. Every field of the record but its id and digests is here."""
    out = [f"PERMISSION: {NAMES[rec['use']]} ({rec['use']})", "", "It opens:", "  " + rec["opens"], "", "The facts it is given on:", "  " + rec["facts"], "",
           f"Begins:  {_utc(rec['from_ts'])}", f"Ends:    {_utc(rec['until_ts'])}, or at a restart of this machine, or when you revoke it (kt permit revoke {rec['use']})"]
    out += [f"Closed:  {_span(a, b)}" for a, b in rec["closed"]]
    out += [f"Closed already, on record here:  {_span(a, b)}" for a, b in rec["closed_before"]]
    out += [CLOSED_MEANS, CLOSED_COSTS] if rec["closed"] or rec["closed_before"] else []
    out += [f"Always closed: {ALWAYS_CLOSED}.", "", f"Your reason: {rec['basis']}"]
    if rec["research"] is not None:
        out += [f"Research's statement, as you named it (this engine has not read it): {rec['research']['name']}", f"  SHA-256 {rec['research']['sha256']}"]
    return out + [f"Given by: {rec['by']}"]
