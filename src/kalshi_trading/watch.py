"""The independent watcher (`kt watch run`): it looks, it tells someone, and it can ask for the STOP switches. Nothing else.

It runs as a user of its own (kt-watch, deploy/systemd/kt-watch.service), apart from every process it watches, and
shares no process, lock or ledger with them. It needs no configuration, no network and no key, and it can open neither
state folder. What it looks at, every few seconds:
  * the FACTS each engine user publishes of its own ledgers (`watch_facts.py`): yes or no, and times, nothing more;
  * systemd's record of each unit: whether it runs, and when it last answered its watchdog;
  * the free disk space, and whether the clock is synchronised.
Nothing of it is trusted to be fresh. Each fact carries its time on the machine's monotonic clock (which a change of the
wall clock does not move) and the boot it was written in. Too old, from the future, malformed or missing is a condition
of its own. It never reads as "all is well", and never as "that is over": what a look could not judge stays as it was.

THE STOP SWITCHES. It can ask for both and can clear neither. That is the operating system's doing, not this file's: it
creates an empty file in /run/kt-watch-stop, a folder it cannot even list; systemd sees it and, as the owner of the state
folder, runs the one command that creates STOP there (deploy/systemd/kt-watch-stop@.path, kt-watch-stop@.service). A
STOP that is set stays as it is. Each cause asks until the switch is seen set, and not again while that cause lasts: an
owner who removes a STOP knowingly is told so, not overruled. A switch that is not confirmed is an alert of its own, and
is asked for again, within a bound.

THE ALERTS are a closed list (`KINDS`): a code, a fixed sentence, and a subject from a closed list (`SUBJECTS`). They never
hold a number of orders, fills or signals, a market, a side, a price, a value, a result or an account, so they can be
read during a blind observation. `watch_out.py` keeps and sends them; without a recipient, and this build has none, they
stay on the machine: in the journal and in `kt watch status`.
"""
from __future__ import annotations

import json
import os
import pwd
import signal
import stat
import subprocess
import time
from dataclasses import dataclass

from .watch_out import Courier, FakeRecipient, Store, make_id, utc, write_whole

LOOK_EVERY_S = 5
SIDES = ("kt", "kt-exec")                    # the engine's user and the isolated sender's: each owns one state folder and one STOP
SOURCES = ("kalshi", "kalshi_index", "coinbase", "kraken", "bitstamp")

# ---- how old is too old, how little is too little (the owner's to change: docs/RUNBOOK.md, "The watcher")
FACTS_MAX_AGE_MS = 30_000                    # written every 5 s
SENDER_ANSWER_MS = 30_000                    # it answers its watchdog every 5 s; systemd ends it after 60 s
ENGINE_ANSWER_MS = 75_000                    # every 30 s; systemd restarts it after 120 s
FEED_OWNER_ANSWER_MS = 30_000                # every 5 s; systemd restarts it after 120 s
FEED_STALE_MS = 120_000                      # the feed owner itself reconnects after 15 to 30 s
FEED_STATUS_MS = 180_000                     # the feed owner writes its status once a minute
PAST_END_MS = 120_000
CLOCK_STEP_MS = 2_000
CLOCK_ASK_EVERY_MS = 600_000                 # asking starts a service of systemd's, so not at every look
DISK_LOW_MB, DISK_FULL_MB, FEW_FILES = 2_000, 200, 1_000                     # (kt-server-check's own limit is the first)

ENDED_AFTER_MS = 60_000                      # a condition is over once it has been gone this long: no alert for every flicker
OUTBOX_MOST, RECENT_MOST = 200, 20
STARTED_AGAIN_MS = 600_000                   # a watcher that restarts over and over says so once in this long
CONFIRM_WITHIN_MS = 30_000                   # a STOP asked for and not seen set by then is an alert
ASK_FAST_MS, ASK_SLOW_MS = 60_000, 300_000   # for a minute systemd tries every 5 s; after that, a minute in every five


@dataclass(frozen=True)
class Kind:
    """One alert: its fixed sentence, whether its cause also asks for both STOP switches, and how long it must last first."""
    text: str
    stop: bool = False
    hold_ms: int = 0


STOPPING = " Both STOP switches are asked for."
KINDS = {
    # ---- these ask for the STOP switches
    "ORDER_UNKNOWN": Kind("How an order ended is not known ({subject}). Nothing is sent again." + STOPPING, stop=True),
    "SENDER_SILENT": Kind("A run is armed and its sender is not running or does not answer." + STOPPING, stop=True, hold_ms=10_000),
    "SENDER_NOT_SEEN": Kind("A run is armed, and whether its sender is running cannot be told: the service manager does not answer." + STOPPING, stop=True, hold_ms=30_000),
    "RUN_PAST_END": Kind("A run is still armed after its end time." + STOPPING, stop=True),
    "OVER_LIMIT": Kind("A record charges more to a spending limit than the limit allows ({subject}). This must never happen." + STOPPING, stop=True),
    "ORDERS_NOT_SEEN": Kind("The state of orders cannot be seen ({subject}) while something could be sending." + STOPPING, stop=True, hold_ms=30_000),
    "CANNOT_RECORD": Kind("The disk is full or refuses to be written while something could be sending." + STOPPING, stop=True, hold_ms=10_000),
    # ---- these only tell; each has a beginning and an end
    "RECORD_HALTED": Kind("A record is halted ({subject}): nothing new is sent from it until you have looked."),
    "ENGINE_SILENT": Kind("The engine service is not running or does not answer.", hold_ms=30_000),
    "FEED_OWNER_SILENT": Kind("An observation is open and its feed process is not running or does not answer.", hold_ms=180_000),
    "FEED_STALE": Kind("No new data from {subject}, while another source still delivers.", hold_ms=30_000),
    "ALL_FEEDS_STALE": Kind("An observation is open and no source delivers new data.", hold_ms=30_000),
    "FEED_AGES_UNKNOWN": Kind("An observation is open and how old its data is cannot be told.", hold_ms=180_000),
    "FACTS_STALE": Kind("The health facts are missing or too old ({subject}).", hold_ms=30_000),
    "FACTS_BAD": Kind("The health facts cannot be relied on ({subject}): unreadable, malformed or dated wrongly.", hold_ms=30_000),
    "PART_NOT_RUNNING": Kind("A part of the watcher is not running ({subject}): its health facts, or a request for its STOP switch, may not get through.", hold_ms=30_000),
    "SYSTEMD_SILENT": Kind("The service manager does not answer: no process's heartbeat can be judged.", hold_ms=30_000),
    "DISK_LOW": Kind("The disk is filling up.", hold_ms=30_000),
    "DISK_FULL": Kind("The disk is full or refuses to be written."),
    "CLOCK_NOT_SYNCHRONISED": Kind("The machine's clock is not synchronised, or that cannot be told.", hold_ms=1_200_000),
    "STOP_NOT_CONFIRMED": Kind("The STOP switch of {subject} was asked for and is NOT confirmed set. Stop it by hand: sudo kt-emergency-stop"),
    # ---- these happen, once
    "CUTOFF_REACHED": Kind("A run reached its spending cutoff and has stopped for good."),
    "STOP_SET": Kind("The STOP switch of {subject} is now set."),
    "STOP_REMOVED": Kind("The STOP switch of {subject} was removed."),
    "CLOCK_STEPPED": Kind("The machine's clock was changed."),
    "WATCHER_STARTED": Kind("The watcher started."),
    "MACHINE_RESTARTED": Kind("The machine restarted. No order process starts by itself after a restart."),
    "ALERTS_DROPPED": Kind("Too many alerts were waiting and the oldest were dropped: read the journal on the machine."),
}
SUBJECTS = {"": "", "kt": "the engine", "kt-exec": "the sender", "kalshi": "Kalshi", "kalshi_index": "the index on Kalshi", "coinbase": "Coinbase",
            "kraken": "Kraken", "bitstamp": "Bitstamp"}


# ---- the facts: what may be said, and how it is read -------------------------------------------------------------------
FORM = "kt-watch-facts-1"
_TIME = (int, type(None))
FIELDS = {                                   # every field there is, and the only types it may have
    "form": (str,), "side": (str,), "boot_id": (str,), "written_ms": (int,), "mono_ms": (int,),
    "stop": (bool, type(None)),              # this side's STOP switch; None: it could not be looked at
    "orders": (bool,),                       # a ledger that can hold a real order is in use on this side
    "readable": (bool,),                     # and every one of them was read
    "unknown": (bool,), "halted": (bool,), "approval": (bool,), "run": (bool,), "run_until_ms": _TIME, "cutoff": (bool,), "over_limit": (bool,),
    "observing": (bool,), "feeds_at_ms": _TIME, "feeds": (dict,),
}


def read_small(path: str, most: int, *, uid: int | None = None) -> bytes:
    """All of a plain file of at most `most` bytes, and of that owner where one is given. Another user's process may have put
    anything there: a link is not followed, a pipe is not waited for, and whatever is not such a file is an error."""
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_size > most or (uid is not None and st.st_uid != uid):
            raise ValueError("not a small plain file of its owner")
        return os.read(fd, most)
    finally:
        os.close(fd)


def read_facts(path: str, *, side: str, uid: int, boot_id: str, clock) -> tuple[dict | None, str]:
    """(the facts, "") or (None, the condition to report): a plain small file of that side's own user, holding exactly the
    fields above, written in this boot and no longer ago than it may be (`clock`: the monotonic one, asked after the read)."""
    try:
        f = json.loads(read_small(path, 16_384, uid=uid))
    except FileNotFoundError:
        return None, "FACTS_STALE"
    except (OSError, ValueError):
        return None, "FACTS_BAD"
    if (not isinstance(f, dict) or set(f) != set(FIELDS) or any(type(f[k]) not in t for k, t in FIELDS.items()) or f["form"] != FORM
            or f["side"] != side or not set(f["feeds"]) <= set(SOURCES) or any(type(v) is not int for v in f["feeds"].values())):
        return None, "FACTS_BAD"
    if f["boot_id"] != boot_id:
        return None, "FACTS_STALE"           # from before the machine restarted
    age = clock() - f["mono_ms"]
    if age < 0:
        return None, "FACTS_BAD"             # from the future, which a file of this boot cannot be
    return (f, "") if age <= FACTS_MAX_AGE_MS else (None, "FACTS_STALE")


# ---- one look ------------------------------------------------------------------------------------------------------
@dataclass(frozen=True)
class Unit:
    name: str
    state: str                               # systemd's ActiveState
    answered_ms: int                         # the later of its start and its last answer to the watchdog, on the monotonic clock

    @property
    def live(self) -> bool:
        return self.state in ("active", "activating", "deactivating", "reloading")

    @property
    def sender(self) -> bool:
        return self.name.startswith("kt-exec-sender@")

    @property
    def may_send(self) -> bool:
        """A process of the sender's side that could be sending an order: the pilot's sender, or one of the owner's commands."""
        return self.sender or self.name.startswith("kt-exec-run-")


def parse_units(text: str) -> list[Unit]:
    """`systemctl show`: one block of KEY=value lines for each unit, times in microseconds."""
    out = []
    for block in text.split("\n\n"):
        p = dict(line.split("=", 1) for line in block.splitlines() if "=" in line)
        if "Id" in p:
            times = [int(p[k]) for k in ("ActiveEnterTimestampMonotonic", "WatchdogTimestampMonotonic") if p.get(k, "").isdigit()]
            out.append(Unit(p["Id"], p.get("ActiveState", ""), max(times, default=0) // 1000))
    return out


@dataclass
class Look:
    """What one pass saw. What could not be read says so; nothing is filled in."""
    wall_ms: int
    mono_ms: int                             # after everything below was read
    facts: dict                              # side -> (facts or None, why not)
    units: list | None                       # None: systemd did not answer
    disk: str                                # "", DISK_LOW or DISK_FULL
    clock_ok: bool


PARTS = {s: (f"kt-watch-facts@{s}.service", f"kt-watch-stop@{s}.path") for s in SIDES}      # its own, for each side: the facts, and the way to the switch


class World:
    """Everything outside this process, in one place."""
    FACTS, REQUESTS, LIB = "/run/kt-watch-facts", "/run/kt-watch-stop", "/var/lib"
    UNITS = ("systemctl", "show", "--no-pager", "-p", "Id,ActiveState,ActiveEnterTimestampMonotonic,WatchdogTimestampMonotonic",
             "kt.service", "kt-shadow.service", "kt-exec-sender@*", "kt-exec-run-*", *(name for names in PARTS.values() for name in names))

    def wall_ms(self) -> int:
        return time.time_ns() // 1_000_000

    def mono_ms(self) -> int:
        return time.monotonic_ns() // 1_000_000

    def boot_id(self) -> str:
        with open("/proc/sys/kernel/random/boot_id", encoding="ascii") as fh:
            return fh.read().strip()

    def sides(self) -> list[str]:
        """The engine's side always; the sender's once its state folder exists (kt-exec-migrate makes it), which is also what
        the parts of each side ask for. This user may not enter the folder above it, and is then refused the answer: only
        "there is none" means that there is none."""
        def there(side: str) -> bool:
            try:
                os.stat(os.path.join(self.LIB, side, "state"))
            except FileNotFoundError:
                return False
            except OSError:
                pass
            return True
        return [s for s in SIDES if s == "kt" or there(s)]

    def uid(self, side: str) -> int:
        try:
            return pwd.getpwnam(side).pw_uid
        except KeyError:
            return -1

    def facts(self, side: str) -> tuple[dict | None, str]:
        try:
            return read_facts(os.path.join(self.FACTS, side, "facts.json"), side=side, uid=self.uid(side), boot_id=self.boot_id(), clock=self.mono_ms)
        except Exception:  # noqa: BLE001 - whatever that side put there: it is that side's, and ends no look at the other
            return None, "FACTS_BAD"

    def _output(self, *cmd: str) -> str | None:
        try:                                                     # an environment of its own: with this unit's, the tool would speak to systemd in its name
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=10, stdin=subprocess.DEVNULL, env=dict(PATH="/usr/bin:/bin", LC_ALL="C"))
        except (OSError, subprocess.SubprocessError):
            return None
        return r.stdout if r.returncode == 0 else None

    def units(self) -> list[Unit] | None:
        out = self._output(*self.UNITS)
        return None if out is None else parse_units(out)

    def clock_ok(self) -> bool:
        return (self._output("timedatectl", "show", "-p", "NTPSynchronized", "--value") or "").strip() == "yes"

    def disk(self) -> str:
        """The worst of the folders that matter. One that cannot be asked about counts as full: nothing vouches for it."""
        low = False
        for name in ("kt-watch", *self.sides()):
            try:
                v = os.statvfs(os.path.join(self.LIB, name))
            except OSError:
                return "DISK_FULL"
            mb = v.f_bavail * v.f_frsize / 1e6
            if mb < DISK_FULL_MB or (v.f_files and v.f_favail < FEW_FILES):
                return "DISK_FULL"
            low |= mb < DISK_LOW_MB
        return "DISK_LOW" if low else ""

    # ---- the request for a STOP switch: a file that is there or not. No function here touches a switch.
    def ask(self, side: str) -> None:
        os.close(os.open(os.path.join(self.REQUESTS, side), os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW, 0o600))

    def asked(self, side: str) -> bool:
        return os.path.lexists(os.path.join(self.REQUESTS, side))

    def withdraw(self, side: str) -> None:
        try:
            os.unlink(os.path.join(self.REQUESTS, side))
        except OSError:
            pass


# ---- what holds now ------------------------------------------------------------------------------------------------
def could_send(look: Look, last: dict) -> bool:
    """Whether anything on this machine could be sending an order, as far as can be told. What cannot be told counts as yes:
    systemd that does not answer, and a side that has not once said how it stands."""
    if look.units is None or any(u.live and u.may_send for u in look.units):
        return True
    return any(f is None or f["approval"] or f["run"] or f["unknown"] for f in last.values())


# What is read from the facts of one side, and so cannot be judged while that side's facts are missing, too old or unreadable.
OF_THE_LEDGERS = ("ORDER_UNKNOWN", "RECORD_HALTED", "OVER_LIMIT")            # (the side is the subject)
OF_A_RUN = ("SENDER_SILENT", "SENDER_NOT_SEEN", "RUN_PAST_END")
OF_THE_AGES = tuple(("FEED_STALE", s) for s in SOURCES) + (("ALL_FEEDS_STALE", ""),)
OF_AN_OBSERVATION = (*OF_THE_AGES, ("FEED_AGES_UNKNOWN", ""), ("FEED_OWNER_SILENT", ""))
OF_SYSTEMD = (("SENDER_SILENT", ""), ("FEED_OWNER_SILENT", ""), ("ENGINE_SILENT", ""), *(("PART_NOT_RUNNING", s) for s in SIDES))


def conditions(look: Look, last: dict, no_sender_since_ms: int | None) -> tuple[set[tuple[str, str]], set[tuple[str, str]]]:
    """(Every condition that holds at this look, every one that it could not judge for one of the sides at least), as (code,
    subject). What could not be judged, and is not seen to hold, neither holds nor is over. `last`: each side's latest good facts
    since this process started, None when there are none that still say something. Whether a condition has lasted long enough to
    be told is not decided here."""
    out: set[tuple[str, str]] = set()
    unseen: set[tuple[str, str]] = set()
    units = {u.name: u for u in look.units or ()}
    senders = [u for u in units.values() if u.live and u.sender]
    sending = could_send(look, last)

    def silent(u: Unit | None, limit_ms: int) -> bool:
        return u is None or u.state != "active" or look.mono_ms - u.answered_ms > limit_ms

    for side in SIDES:
        f, why = look.facts.get(side, (None, ""))                # (a side that is not there at all is not looked at)
        was = last.get(side)
        if f is None or not f["readable"]:
            unseen |= {(code, side) for code in OF_THE_LEDGERS}
            if side in look.facts:
                out.add((why or "FACTS_BAD", side))
                if f is not None or was is None or was["orders"]:        # (a ledger that cannot be read is one that can hold an order)
                    unseen |= {(code, "") for code in OF_A_RUN}
                    if sending:
                        out.add(("ORDERS_NOT_SEEN", side))
        if f is None:
            if side == "kt":                                     # the observations are the engine's
                unseen |= set(OF_AN_OBSERVATION)
            continue
        out |= {(code, side) for name, code in (("unknown", "ORDER_UNKNOWN"), ("halted", "RECORD_HALTED"), ("over_limit", "OVER_LIMIT")) if f[name]}
        if f["run"]:
            if f["run_until_ms"] is None or look.wall_ms > f["run_until_ms"] + PAST_END_MS:
                out.add(("RUN_PAST_END", ""))
            # Gone is judged on facts written after the sender was first seen gone: a run that ends as it should stops its
            # ledger first and its process after. A sender that is still starting, or ending, is not judged by its answers.
            gone = not senders and no_sender_since_ms is not None and f["mono_ms"] > no_sender_since_ms
            if look.units is None:
                out.add(("SENDER_NOT_SEEN", ""))
            elif gone or any(u.state == "active" and silent(u, SENDER_ANSWER_MS) for u in senders):
                out.add(("SENDER_SILENT", ""))
        if f["observing"]:
            stale = _stale_feeds(f, look.wall_ms)
            if stale is None:
                out.add(("FEED_AGES_UNKNOWN", ""))
                unseen |= set(OF_THE_AGES)
            else:
                out |= {("ALL_FEEDS_STALE", "")} if stale == set(f["feeds"]) else {("FEED_STALE", s) for s in stale}
            if look.units is not None and silent(units.get("kt-shadow.service"), FEED_OWNER_ANSWER_MS):
                out.add(("FEED_OWNER_SILENT", ""))
    if look.units is None:
        out.add(("SYSTEMD_SILENT", ""))
        unseen |= set(OF_SYSTEMD)
    else:
        if silent(units.get("kt.service"), ENGINE_ANSWER_MS):
            out.add(("ENGINE_SILENT", ""))
        out |= {("PART_NOT_RUNNING", side) for side in look.facts if any(n not in units or units[n].state != "active" for n in PARTS[side])}
    if look.disk:
        out.add((look.disk, ""))
    if look.disk == "DISK_FULL" and sending:
        out.add(("CANNOT_RECORD", ""))
    if not look.clock_ok:
        out.add(("CLOCK_NOT_SYNCHRONISED", ""))
    return out, unseen


def _stale_feeds(f: dict, wall_ms: int) -> set[str] | None:
    """The sources that gave no data for too long, by the feed owner's own clock and at the time of its own status. None: how
    old the data is cannot be told."""
    at = f["feeds_at_ms"]
    if at is None or not f["feeds"] or not -CLOCK_STEP_MS <= wall_ms - at <= FEED_STATUS_MS:
        return None
    return {s for s, last in f["feeds"].items() if at - last > FEED_STALE_MS}


# ---- the watcher -----------------------------------------------------------------------------------------------------
@dataclass
class Request:
    """One STOP switch asked for: since when, when last, when that was taken, whether it stands now, and whether it was seen set."""
    first_ms: int
    asked_ms: int | None = None
    taken_ms: int | None = None
    stands: bool = False
    set: bool = False


class Watcher:
    """One `step()` every few seconds: look, decide, ask for STOP if it must, write down, tell.

    An EPISODE is one condition from when it is told until it has been gone for a minute: one alert at its start and one at
    its end, whatever happens in between, a restart of this process included (episodes are in the record)."""

    def __init__(self, world: World, store: Store, recipient=None, *, out=print, status_path: str | None = None):
        self.world, self.store, self.out, self.status_path = world, store, out, status_path
        rec, self.boot, now, wall = store.load(), world.boot_id(), world.mono_ms(), world.wall_ms()
        same_boot = rec.get("boot_id") == self.boot
        self.episodes: dict[tuple[str, str], dict] = {}          # told, and not yet over
        for e in rec.get("episodes", ()):                        # (a switch asked for before the machine restarted is asked for again)
            if e.get("code") in KINDS and e.get("subject") in SUBJECTS:
                self.episodes[(e["code"], e["subject"])] = dict(e, stopped=bool(e.get("stopped")) and same_boot, gone_ms=None)
        self.first_seen: dict[tuple[str, str], int] = {}         # holding, and not yet for as long as its kind asks: since when
        self.held: set[tuple[str, str]] = set()                  # ... and those this process has itself seen hold for that long
        self.stops = {s: v for s, v in (rec.get("stops") or {}).items() if s in SIDES and type(v) is bool}
        self.cutoffs = {s for s in rec.get("cutoffs") or () if s in SIDES}       # the sides whose cutoff has been told
        self.recent = [m for m in rec.get("recent", ()) if isinstance(m, dict)]
        self.courier = None if recipient is None else Courier(recipient, world, alive=self.alive, messages=rec.get("outbox", ()))
        self.last: dict[str, dict | None] = {}
        self.may_send_ms: int | None = None                      # when a process that may send was last seen alive
        self.no_sender_since_ms: int | None = None
        self.requests: dict[str, Request] = {}                   # by side: how far asking for its STOP has come ...
        self.asking: set[tuple[str, str]] = set()                # ... and the causes it is asked for
        self.not_confirmed: set[tuple[str, str]] = set()
        self.clock_ok, self.clock_asked_ms, self.offset_ms = True, None, wall - now
        self.began_ms = now
        self.looked_ms, self.saved, self.saved_ms = now, None, now
        self.started_ms = rec.get("started_ms", 0)
        news = [self._message("MACHINE_RESTARTED", "", wall)] if rec and not same_boot else []
        if news or not 0 <= wall - self.started_ms < STARTED_AGAIN_MS:
            self.started_ms = wall
            news.append(self._message("WATCHER_STARTED", "", wall))
        self._tell(news, now)

    def alive(self) -> bool:
        return self.world.mono_ms() - self.looked_ms <= 2 * FACTS_MAX_AGE_MS

    def step(self) -> None:
        w, now = self.world, self.world.mono_ms()
        if self.clock_asked_ms is None or now - self.clock_asked_ms >= CLOCK_ASK_EVERY_MS:
            self.clock_ok, self.clock_asked_ms = w.clock_ok(), now
        facts = {s: w.facts(s) for s in w.sides()}               # the facts first and the units after them: see `conditions`
        # Facts from before this process began are none of its own: what they say may have been put right while it was off. The
        # next ones are seconds away.
        facts = {s: (None, "FACTS_STALE") if f is not None and f["mono_ms"] < self.began_ms else (f, why) for s, (f, why) in facts.items()}
        units = w.units()
        disk = "DISK_FULL" if self.store.disk_refused else w.disk()
        look = Look(w.wall_ms(), w.mono_ms(), facts, units, disk, self.clock_ok)
        for side, (f, _) in facts.items():
            self.last[side] = f if f is not None and f["readable"] else self.last.get(side)
        if units is not None and any(u.live and u.may_send for u in units):
            self.may_send_ms = look.mono_ms
        if units is not None and any(u.live and u.sender for u in units):
            self.no_sender_since_ms = None
        elif units is not None and self.no_sender_since_ms is None:
            self.no_sender_since_ms = look.mono_ms
        holding, unseen = conditions(look, self._still_said(), self.no_sender_since_ms)
        if any(KINDS[k[0]].stop and not e["stopped"] and k not in self.held and e["gone_ms"] is None for k, e in self.episodes.items()):
            unseen |= {("STOP_NOT_CONFIRMED", s) for s in SIDES}         # back from the record, and its cause is not judged yet
        news = self._changes(look) + self._episodes(holding | self.not_confirmed, unseen, look)
        self.not_confirmed = self._ask_for_stops(look)           # before anything is written down or told: neither may delay it
        self._tell(news, look.mono_ms)
        self.looked_ms = look.mono_ms
        self._write_status(look)

    def _still_said(self) -> dict[str, dict | None]:
        """Each side's latest good facts, but for those of the sender's side from before a process that may send was last seen
        alive: what it did since is not in them, so until newer ones come that side counts as never heard of."""
        return {s: None if s == "kt-exec" and f is not None and self.may_send_ms is not None and f["mono_ms"] <= self.may_send_ms else f
                for s, f in self.last.items()}

    def _changes(self, look: Look) -> list[dict]:
        """What happened since the last look: a STOP switch set or removed (by whomever), a run ended at its cutoff, the clock
        changed. A cutoff stays in the run's ledger for as long as that is there, so it is an event and not a condition: told
        once, also when it was there before the watcher, and again only after facts without it."""
        news = []
        for side, f in [(s, f) for s, (f, _) in look.facts.items() if f is not None]:
            if f["stop"] is not None:
                if self.stops.get(side, f["stop"]) != f["stop"]:
                    news.append(self._message("STOP_SET" if f["stop"] else "STOP_REMOVED", side, look.wall_ms))
                self.stops[side] = f["stop"]
            if f["cutoff"] and side not in self.cutoffs:
                news.append(self._message("CUTOFF_REACHED", "", look.wall_ms))
                self.cutoffs.add(side)
            elif f["readable"] and not f["cutoff"]:
                self.cutoffs.discard(side)
        offset = look.wall_ms - look.mono_ms
        if abs(offset - self.offset_ms) > CLOCK_STEP_MS:
            news.append(self._message("CLOCK_STEPPED", "", look.wall_ms))
        self.offset_ms = offset
        return news

    def _episodes(self, holding: set, unseen: set, look: Look) -> list[dict]:
        """What begins and what ends at this look. What it could not judge (`unseen`, and not `holding`) does neither: an open alert
        stays open, and a wait that has begun, for the start of one or for its end, goes on and is not begun again. An alert that
        came back from the record is not told again, but this process must see its condition hold as if it were new before it
        counts as `held`."""
        news = []
        order = sorted(holding, key=lambda k: (list(KINDS).index(k[0]), k[1]))         # what asks for a STOP is told first
        waiting = {k: since for k, since in self.first_seen.items() if k in unseen}
        self.first_seen = waiting | {k: self.first_seen.get(k, look.mono_ms) for k in order if k not in self.held}
        for key in [k for k in order if k in self.first_seen and look.mono_ms - self.first_seen[k] >= KINDS[k[0]].hold_ms]:
            del self.first_seen[key]
            self.held.add(key)
            if key not in self.episodes:
                self.episodes[key] = dict(code=key[0], subject=key[1], began_ms=look.wall_ms, stopped=False, gone_ms=None)
                news.append(self._message(*key, look.wall_ms, "began"))
        for key, e in list(self.episodes.items()):
            if key in holding:
                e["gone_ms"] = None
            elif key not in unseen:
                e["gone_ms"] = look.mono_ms if e["gone_ms"] is None else e["gone_ms"]
                if look.mono_ms - e["gone_ms"] >= ENDED_AFTER_MS:
                    del self.episodes[key]
                    self.held.discard(key)
                    news.append(self._message(*key, e["began_ms"], "ended", at_ms=look.wall_ms))
        return news

    def _message(self, code: str, subject: str, began_ms: int, state: str = "once", at_ms: int | None = None) -> dict:
        text = KINDS[code].text.format(subject=SUBJECTS[subject])
        if state == "ended":
            text = "This has ended: " + text.replace(STOPPING, " The STOP switches stay as they are.")
        return dict(kind="alert", id=make_id(code, subject, began_ms, state), code=code, subject=subject, state=state,
                    at=utc(began_ms if at_ms is None else at_ms), text=text)

    def _ask_for_stops(self, look: Look) -> set[tuple[str, str]]:
        """Ask for each STOP switch until it is seen set, for every cause that wants it and has not had it. Returns the ones
        not confirmed in time. Either of two signs confirms one: facts of that side written AFTER the request show it set;
        or, where the facts do not say, the request was taken, which root's part does only after the switch was created.

        A cause that came back from the record, after a restart, asks for nothing until this process has itself seen it hold:
        it may have been over for days, and in the first seconds after a boot nothing has said how it stands.

        A request stands for a minute at most, and systemd tries it every 5 seconds; then there is a pause, and the next one
        comes five minutes after the last. So it keeps trying, and a machine in trouble is not worn out by it."""
        causes = {k: e for k, e in self.episodes.items() if KINDS[k[0]].stop and not e["stopped"] and k in self.held}
        if set(causes) - self.asking:                            # a new cause begins anew, whatever came of the requests for an earlier one
            self.requests = {}
        self.asking = set(causes)
        if not causes:
            self.requests = {}
            for side in look.facts:
                if self.world.asked(side):
                    self.world.withdraw(side)                    # only the request: a switch that is set stays set
            return set()
        now, late = look.mono_ms, set()
        for side, (f, _) in look.facts.items():
            r = self.requests.setdefault(side, Request(first_ms=now))
            says, there = None if f is None else f["stop"], self.world.asked(side)
            if r.stands and not there and r.taken_ms is None:
                r.taken_ms = now
            if says is None:
                r.set |= r.taken_ms is not None
            elif r.asked_ms is not None and f["mono_ms"] > r.asked_ms:
                r.set |= says
            # taken, and facts written after that still say "not set" (someone removed it at once, or it went elsewhere)
            in_vain = r.taken_ms is not None and says is False and f["mono_ms"] > r.taken_ms and now - r.first_ms <= ASK_FAST_MS
            if r.set:
                self.world.withdraw(side)
            elif r.asked_ms is None or now - r.asked_ms >= ASK_SLOW_MS or in_vain:
                try:
                    self.world.ask(side)
                    r.asked_ms, r.taken_ms, r.stands = now, None, True
                except OSError:
                    pass                                         # not even the request could be made: tried again at the next look
            elif there and now - r.asked_ms > ASK_FAST_MS:
                self.world.withdraw(side)                        # nothing took it in a minute: the pause
                r.stands = False
            if not r.set and now - r.first_ms > CONFIRM_WITHIN_MS:
                late.add(("STOP_NOT_CONFIRMED", side))
        if all(r.set for r in self.requests.values()):
            for e in causes.values():
                e["stopped"] = True
        return late

    def _tell(self, news: list[dict], now_ms: int) -> None:
        """Written down first, then handed to the courier and the journal. The record is also written once a minute when
        nothing changed: that is how a disk that no longer takes writes is noticed."""
        if self.courier is not None and news and self.courier.keep_latest(OUTBOX_MOST - len(news) - 1):
            news = news + [self._message("ALERTS_DROPPED", "", self.world.wall_ms())]
        self.recent = (self.recent + news)[-RECENT_MOST:]
        rec = dict(boot_id=self.boot, started_ms=self.started_ms, stops=dict(self.stops), cutoffs=sorted(self.cutoffs), recent=self.recent,
                   outbox=[] if self.courier is None else self.courier.waiting() + news,
                   episodes=[{k: v for k, v in e.items() if k != "gone_ms"} for e in self.episodes.values()])
        if rec != self.saved or now_ms - self.saved_ms >= 60_000:
            self.store.save(rec)
            self.saved, self.saved_ms = rec, now_ms
        if self.courier is not None:
            self.courier.put(news)
        for m in news:
            self.out(json.dumps(m, sort_keys=True))

    def _write_status(self, look: Look) -> None:
        if self.status_path is None:
            return
        words = {True: "set", False: "not set", None: "not known"}
        st = dict(boot_id=self.boot, mono_ms=look.mono_ms, as_of=utc(look.wall_ms),
                  open=[dict(code=e["code"], subject=e["subject"], since=utc(e["began_ms"]), asks_for_stop=KINDS[e["code"]].stop) for e in self.episodes.values()],
                  stop_switches={SUBJECTS[s]: words[None if f is None else f["stop"]] for s, (f, _) in look.facts.items()},
                  recipient="none: alerts stay on this machine" if self.courier is None else "a simulated one on this machine (offline)",
                  alerts_waiting=self.courier is not None and bool(self.courier.waiting()), recent=self.recent)
        try:
            write_whole(self.status_path, json.dumps(st, sort_keys=True), 0o644)
        except OSError:
            pass                                                 # `kt watch status` then says that there is no fresh status


STATUS = "/run/kt-watch/status.json"


def run(*, fake_recipient: str | None = None, notify=lambda m: None, world: World | None = None, store: Store | None = None,
        status_path: str = STATUS, sleep=time.sleep, passes: int | None = None) -> int:
    """`kt watch run`: until it is told to end. It reports itself started after its first look. A look that fails is said, and
    the next one is made; but the watchdog is not answered for it, so a watcher that can no longer look is restarted, and
    meanwhile its signs of life stop."""
    ending = []
    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            signal.signal(sig, lambda *_: ending.append(True))
        except ValueError:                                       # not the main thread (tests)
            pass

    def say(line: str) -> None:
        print(line, flush=True)
    w = Watcher(world or World(), store or Store(), None if fake_recipient is None else FakeRecipient(fake_recipient), out=say, status_path=status_path)
    if w.courier is not None:
        w.courier.start()
    n, started = 0, False
    while not ending and (passes is None or n < passes):
        try:
            w.step()
            notify("WATCHDOG=1" if started else "READY=1")
            started = True
        except Exception as e:  # noqa: BLE001 - one look; what went wrong is named by its type only
            say(json.dumps(dict(kind="fault", type=type(e).__name__)))
        n += 1
        for _ in range(LOOK_EVERY_S):
            if not ending:
                sleep(1)
    notify("STOPPING=1")
    for side in SIDES:                                           # a request is this process's own: the next one asks again if it sees a cause
        w.world.withdraw(side)
    return 0


def status(path: str = STATUS, world: World | None = None) -> tuple[dict, int]:
    """`kt watch status`: what the watcher last wrote, with 0 (watching, nothing open), 1 (watching, something open) or 2 (no
    sign of a running watcher: nothing is known)."""
    w = world or World()
    try:
        st = json.loads(read_small(path, 65_536))
        fresh = st["boot_id"] == w.boot_id() and 0 <= w.mono_ms() - st["mono_ms"] <= 2 * FACTS_MAX_AGE_MS
        shown = {k: st[k] for k in ("as_of", "open", "stop_switches", "recipient", "alerts_waiting", "recent")}
    except FileNotFoundError:
        return dict(watching=False, why="it is not turned on, or has not run since the machine started"), 2
    except Exception as e:  # noqa: BLE001 - whatever is there in its place: nobody can say what the watcher sees
        return dict(watching=False, why=f"its status cannot be read ({type(e).__name__})"), 2
    if not fresh:
        return dict(shown, watching=False, why="its status is old: what follows is how it was then, not now"), 2
    return dict(shown, watching=True), 1 if shown["open"] else 0
