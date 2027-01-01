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
"a reboot should end an approval"). And, for as long as it lasts, each of its closed intervals: nothing runs in one, and no
candle of one is asked for. A run that is going when its permission closes ends within a second, for good.

A RESTORED LEDGER OPENS NOTHING. The record in the control ledger counts only together with this boot's own record of the same
permission (`RUN_DIR`, in memory: emptied at every boot, in no backup and no snapshot). A ledger from a backup, a ledger of
another machine, or a whole machine restored from a snapshot has none. An older copy of this ledger, put back after a
revocation during the same boot, finds the revocation there. NOT CLAIMED: whoever can act as the user `kt` on the running
machine can write both records, as they could write the acknowledgment before.

ORDER OF WRITING. Given: the ledger first, then this boot's record, which is what opens it. Revoked: this boot's record first,
then the ledger. Stopped in between, both are closed.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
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
STATED_LEAST = guards.GRANT_BASIS_MIN

RUN_DIR = "/run/kt-permit"                   # THIS BOOT'S RECORD (deploy/systemd/tmpfiles-kt.conf: 2750 kt:kt). The sender reads it, and cannot write it

FACTS = ("Research closed the December read (E-021) with the label \"E-021 completed under a documented protocol deviation. Not "
         "strictly compliant with the registration of December 13, 2026.\" Its registered reading was inconclusive. The owner "
         "holds it ineligible for the release acknowledgment. This permission is not that acknowledgment: it declares no "
         "research eligibility and no result, and it is no evidence of a right to any data.")
_CONFIRMATION = ("Research has proposed (1 January 2027, a draft) a blind confirmation over 29 December 2026 to 17 February 2027.")
OPENS = {
    "diagnostic": ("`kt feed-check` and `kt feed-check --options-health`, for the sources granted for diagnostic use, with both STOP "
                   "switches set. It counts messages. The rule is handed no history, so it has no value in any second. It opens no "
                   "observation, no history, no paper and no order."),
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


# ------------------------------------------------------------------------------------------- this boot's own record
def _name(permit_id: str, what: str) -> str:
    if not re.fullmatch(r"permit-[0-9a-f]{16}", str(permit_id)):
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


def _mark(permit_id: str, what: str, text: str) -> None:
    """One file of this boot's record, written once and never replaced. Raises OSError when it cannot be. Readable by the
    group (the sender), whatever this process's umask."""
    fd = os.open(_name(permit_id, what), os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o640)
    try:
        os.fchmod(fd, 0o640)
        os.write(fd, text.encode())
        os.fsync(fd)
    finally:
        os.close(fd)


def _marks(permit_id: str) -> tuple[str | None, bool] | None:
    """(the digest this boot recorded when the permission was given, or None; revoked on this boot), or None when this
    boot's record cannot be read: then no permission is in force."""
    if not _folder(os.R_OK | os.X_OK):
        return None
    try:
        with open(_name(permit_id, "given")) as fh:
            given = fh.read(200).strip() or None
    except FileNotFoundError:
        given = None
    except (OSError, ValueError):
        return None
    return given, os.path.lexists(_name(permit_id, "revoked"))


# ------------------------------------------------------------------------------------------- reading one
def digest(rec: dict) -> str:
    """Of everything the owner was shown. The revocation, which comes later, is not part of it."""
    return hashlib.sha256(json.dumps({k: v for k, v in rec.items() if k not in ("digest", "revoked")}, sort_keys=True).encode()).hexdigest()


def _well_formed(rec, use: str) -> bool:
    closed = rec.get("closed") if isinstance(rec, dict) else None
    return (isinstance(rec, dict) and rec.get("form") == FORM and rec.get("use") == use and rec.get("facts") == FACTS and rec.get("opens") == OPENS[use]
            and isinstance(rec.get("id"), str) and all(_is_ms(rec.get(k)) for k in ("ts", "from_ts", "until_ts"))
            and rec["ts"] <= rec["from_ts"] <= rec["ts"] + AHEAD_MS and rec["from_ts"] < rec["until_ts"] <= rec["from_ts"] + MOST_MS[use]
            and isinstance(closed, list) and all(isinstance(c, list) and len(c) == 2 and _is_ms(c[0]) and _is_ms(c[1]) and c[0] < c[1] for c in closed)
            and len(_said(rec.get("basis"))) >= STATED_LEAST and bool(_said(rec.get("by")))
            and (use not in NEEDS_RESEARCH or _research_problem(rec.get("research")) is None) and rec.get("digest") == digest(rec))


def _look(control, use: str, now_ms: int | None = None) -> tuple[dict | None, str, str]:
    """(the record, its state, why it is not open). The state is `open`; `later` or `interval` (given and alive, and
    not open at this moment); or `shut`."""
    raw = control.get_meta(_key(use)) if control is not None else None
    if not raw:
        return None, "shut", "none is on record"
    try:
        rec = json.loads(raw)
    except (TypeError, ValueError):
        rec = None
    if not _well_formed(rec, use):
        return None, "shut", "the one on record cannot be read, was changed, or is of another form"
    now = control.now() if now_ms is None else int(now_ms)
    if rec.get("revoked"):
        return rec, "shut", "it was revoked"
    boot = guards.boot_id()
    if boot is None:
        return rec, "shut", "this boot of the machine cannot be identified"
    if rec.get("boot") != boot:
        return rec, "shut", "it was given before this machine last started, or on another one: a restart ends a permission"
    marks = _marks(rec["id"])
    if marks is None:
        return rec, "shut", f"this boot's own record of it cannot be read ({RUN_DIR})"
    given, revoked = marks
    if revoked:
        return rec, "shut", "it was revoked on this boot"
    if given != rec["digest"]:
        return rec, "shut", "this boot has no record of it being given here: a restored or copied ledger opens nothing"
    if now >= rec["until_ts"]:
        return rec, "shut", f"it ended at {_utc(rec['until_ts'])}"
    if now < rec["from_ts"]:
        return rec, "later", f"it begins at {_utc(rec['from_ts'])}"
    for a, b in rec["closed"]:
        if a <= now < b:
            return rec, "interval", f"this is one of its closed intervals, until {_utc(b)}"
    return rec, "open", ""


def problem(control, use: str, now_ms: int | None = None) -> str | None:
    """Why no permission for `use` is in force at this moment, in words; None when one is."""
    _rec, state, why = _look(control, *named(use), now_ms)
    return None if state == "open" else why


_MADE_HERE = object()


class Pass:
    """What `require` returns, and nothing else makes: at that moment the gate was open, for these uses. `ts` is the moment
    it opened, `until` when it ends (None: the acknowledgment has no end), `closed` its closed intervals. `revocations` are
    the files of this boot's record whose appearance ends it: what an armed pilot looks for beside the STOP switches."""

    __slots__ = ("uses", "ts", "released", "until", "closed", "revocations")

    def __init__(self, made_here, uses: tuple, ts: int, released: bool, until: int | None = None, closed: tuple = (), revocations: tuple = ()):
        if made_here is not _MADE_HERE:
            raise TypeError("a pass is made by permissions.require alone")
        for k, v in (("uses", uses), ("ts", int(ts)), ("released", released), ("until", until), ("closed", closed), ("revocations", revocations)):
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
                return f"the {self.words()} has a closed interval in that time, {_utc(a)} to {_utc(b)}"
        return None

    def first_s(self, now_ms: int) -> int:
        """The first second whose data a RUN under this pass may ask for: none from before it opened, and none from before the
        end of a closed interval that has passed. Earlier minutes are `kt backfill`'s alone, under the history permission."""
        return max(-(-t // 1000) for t in (self.ts, *(b for a, b in self.closed if a <= now_ms)))

    def words(self) -> str:
        return "release acknowledgment" if self.released else "permission for " + " and ".join(NAMES[u] for u in self.uses)


def require(control, uses=()) -> Pass:
    """THE GATE OF EVERY BTC ACTIVITY, read afresh at every call (every connection, request, start, preview and arming, and
    every second of a run). Open when the release acknowledgment is on record and meets every rule, which no machine that
    can reach a venue can show today, or when a permission is in force for EACH of `uses`. A caller that names no use is
    opened by the acknowledgment alone. Raises `guards.NotReleased` (`NotPermitted`)."""
    uses = named(uses)
    try:
        return Pass(_MADE_HERE, uses, guards.require_release(control)["ts"], True)
    except guards.NotReleased as e:
        if not uses:
            raise
        sealed = f"{e}; and no" if guards.STARTED_OFFLINE else "BTC modes are sealed: no"   # its words, never the exception: that would hold every caller's frame
    seen = {u: _look(control, u) for u in uses}
    shut = [f"{NAMES[u]}: {why}" for u, (_rec, state, why) in seen.items() if state != "open"]
    if shut:
        raise NotPermitted(f"{sealed} permission is in force for it (kt permit status): " + "; ".join(shut))
    recs = [rec for rec, _state, _why in seen.values()]
    return Pass(_MADE_HERE, uses, max(r["from_ts"] for r in recs), False, min(r["until_ts"] for r in recs),
                tuple(tuple(c) for r in recs for c in r["closed"]), tuple(_name(r["id"], "revoked") for r in recs))


def require_file(control_path: str, uses=()) -> Pass:
    """`require`, read from the control ledger's FILE: for any thread, at any moment."""
    from .ledger import Ledger, LedgerError
    try:
        control = Ledger(control_path, readonly=True)
    except LedgerError as e:
        raise guards.NotReleased(f"BTC modes are sealed: no control ledger to read an acknowledgment or a permission from ({e})") from e
    try:
        return require(control, uses)
    finally:
        control.close()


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
    statement the decision rests on ({"name", "sha256"}): it is the owner's word, and this engine does not read it."""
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
    spans = [list(c) for c in closed]
    if not all(len(c) == 2 and _is_ms(c[0]) and _is_ms(c[1]) and c[0] < c[1] for c in spans):
        raise NotPermitted("a closed interval is two times, the first before the second")
    if use in NEEDS_RESEARCH:
        why = _research_problem(research)
        if why is not None:
            raise NotPermitted(f"{NAMES[use]}: {why}")
    _conflicts(control, use)
    boot = guards.boot_id()
    if boot is None or not _folder(os.R_OK | os.W_OK | os.X_OK):
        raise NotPermitted(f"this boot's own record cannot be written ({RUN_DIR}), so nothing can be in force here. Nothing was recorded")
    rec = dict(form=FORM, id="permit-" + uuid.uuid4().hex[:16], use=use, facts=FACTS, opens=OPENS[use], basis=said,
               research=None if research is None else {"name": _said(research.get("name")), "sha256": str(research.get("sha256"))},
               from_ts=int(start), until_ts=int(until_ts), closed=spans, by=who, ts=now, boot=boot)
    rec["digest"] = digest(rec)
    assert _well_formed(rec, use)
    return rec


def _conflicts(control, use: str) -> None:
    """One permission a use, and never a blind one beside a visible one: seeing the rule's results is what blind excludes."""
    for other in USES:
        if _look(control, other)[1] == "shut":
            continue
        if other == use:
            raise NotPermitted(f"a permission for {NAMES[use]} is on record already: revoke it first (kt permit revoke {use})")
        if "blind" in (use, other) and (use in VISIBLE or other in VISIBLE):
            raise NotPermitted(f"{NAMES[use]} cannot stand beside {NAMES[other]}: the rule's results would be seen. Revoke {other} first")


def phrase(rec: dict) -> str:
    return f"PERMIT {rec['use']} {rec['digest'][:16]}"


def give(control, rec: dict, typed: str) -> None:
    """Record a permission the owner was shown (`terms`) and confirmed by typing its line. Everything is checked again."""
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
    _store(control, use, rec, "permission_given", rec, _conflicts)
    try:
        _mark(rec["id"], "given", rec["digest"] + "\n")        # this is what opens it; stopped before it, it stays closed
    except OSError as e:
        raise NotPermitted(f"it is in the ledger, and this boot's own record could not be written ({type(e).__name__}): it is NOT in force") from None


def revoke(control, use: str, *, by: str, why: str) -> dict:
    """Close one, now: the next connection, request, preview or arming it stood behind is refused, and a run under it ends
    within a second. {"this_boot": written there too, "ledger": True}. Whatever state the record is in, it is closed."""
    (use,) = named(use)
    who, said = _said(by), _said(why)
    if not who or len(said) < STATED_LEAST:
        raise NotPermitted("a revocation needs the owner's name and the reason (--why \"...\")")
    raw = control.get_meta(_key(use))
    if not raw:
        raise NotPermitted(f"{NAMES[use]}: none is on record, so there is nothing to revoke")
    try:
        rec = json.loads(raw)
    except (TypeError, ValueError):
        rec = None
    rec = rec if isinstance(rec, dict) else {"form": FORM, "use": use, "could_not_be_read": True}
    here = False
    if isinstance(rec.get("id"), str):
        try:
            _mark(rec["id"], "revoked", "revoked\n")
            here = True
        except FileExistsError:
            here = True
        except (OSError, NotPermitted):                        # the ledger's own word still closes it, and a restart does
            here = False
    done = {"ts": control.now(), "by": who, "why": said}
    _store(control, use, dict(rec, revoked=done), "permission_revoked", {"use": use, "id": rec.get("id"), **done, "on_this_boots_record": here})
    return {"this_boot": here, "ledger": True}


def _store(control, use: str, rec: dict, kind: str, body: dict, first=None) -> None:
    with control.tx() as db:                                   # the record and its line in the journal, both or neither
        if first is not None:                                  # inside the same write: of two given at the same moment, the second sees the first
            first(control, use)
        db.execute("INSERT INTO meta(k,v) VALUES(?,?) ON CONFLICT(k) DO UPDATE SET v=excluded.v", (_key(use), json.dumps(rec, sort_keys=True)))
        control.journal(kind, body)


def state(control) -> dict:
    """What `kt status` and `kt permit status` show of each use: whether it is open now, why not, and its times. Not the
    owner's own words."""
    out = {}
    for u in USES:
        rec, now, why = _look(control, u)
        out[u] = {"open": now == "open"} if now == "open" else {"open": False, "why": why}
        if rec is not None:
            out[u].update(given=_utc(rec["ts"]), begins=_utc(rec["from_ts"]), ends=_utc(rec["until_ts"]))
            if rec["closed"]:
                out[u]["closed_intervals"] = [f"{_utc(a)} to {_utc(b)}" for a, b in rec["closed"]]
    return out


def lines(rec: dict) -> list[str]:
    """The terms in words, in the order the owner reads them. Every field of the record but its id and digests is here."""
    out = [f"PERMISSION: {NAMES[rec['use']]} ({rec['use']})", "", "It opens:", "  " + rec["opens"], "", "The facts it is given on:", "  " + rec["facts"], "",
           f"Begins:  {_utc(rec['from_ts'])}", f"Ends:    {_utc(rec['until_ts'])}, or at a restart of this machine, or when you revoke it (kt permit revoke {rec['use']})"]
    out += [f"Closed:  {_utc(a)} to {_utc(b)}: nothing runs then, and no candle of it is asked for" for a, b in rec["closed"]]
    out += [f"Always closed: {ALWAYS_CLOSED}.", "", f"Your reason: {rec['basis']}"]
    if rec["research"] is not None:
        out += [f"Research's statement, as you named it (this engine has not read it): {rec['research']['name']}", f"  SHA-256 {rec['research']['sha256']}"]
    return out + [f"Given by: {rec['by']}"]
