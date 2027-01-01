"""What the watcher (`watch.py`) keeps of its own, and how it tells: its record, the courier, and the simulated recipient.

An alert is written down before it is sent, sent until the recipient accepts it, and carries an id by which the recipient
drops a second copy. So it arrives at least once, across a restart of the watcher or of the machine.

NO RECIPIENT EXISTS IN THIS BUILD but the simulated one, a folder on the same machine, and that only under KT_OFFLINE=1.
Nothing here opens a connection, and there is no setting that would.
"""
from __future__ import annotations

import hashlib
import json
import os
import threading
import time
from datetime import datetime, timezone

from .guards import offline

FORM = "kt-watch-1"                          # the record's shape: one of another shape (another build's) is not read
BEAT_EVERY_MS = 60_000                       # the sign of life
SILENT_AFTER_MS = 300_000                    # the recipient's own rule: no new one for this long is its alarm
RETRY_FIRST_MS, RETRY_MOST_MS = 5_000, 300_000


def utc(ms: int) -> str:
    return datetime.fromtimestamp(ms // 1000, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def make_id(*parts) -> str:
    return hashlib.sha256("|".join(map(str, parts)).encode()).hexdigest()[:16]


def write_whole(path: str, text: str, mode: int) -> None:
    """Replace the file in one step, synced first: a reader, or a restart, finds the old text or the new one, never a part."""
    new, folder = path + ".new", os.path.dirname(path)
    try:
        fd = os.open(new, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, mode)
        try:
            os.fchmod(fd, mode)
            data = text.encode()
            while data:
                data = data[os.write(fd, data):]
            os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(new, path)
        fd = os.open(folder, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    except OSError:
        try:
            os.unlink(new)
        except OSError:
            pass
        raise


class Store:
    """The watcher's record: one small file, replaced whole. Kept on disk, and when the disk refuses it, in /run, which is
    memory: a full disk silences nothing, and a watcher that restarts still finds what it had told. Of two copies the later
    counts. Only if both places refuse it is it in this process alone."""

    def __init__(self, folder: str = "/var/lib/kt-watch", in_memory: str = "/run/kt-watch/kept"):
        self.paths = [os.path.join(folder, "watch.json"), os.path.join(in_memory, "watch.json")]
        self.number = 0
        self.disk_refused = False

    def load(self) -> dict:
        best: dict = {}
        for path in self.paths:
            try:
                with open(path, encoding="utf-8") as fh:
                    rec = json.load(fh)
            except (OSError, ValueError):
                continue
            if isinstance(rec, dict) and rec.get("form") == FORM and rec["number"] > best.get("number", -1):
                best = rec
        self.number = best.get("number", 0)
        return best

    def save(self, rec: dict) -> None:
        self.number += 1
        for n, path in enumerate(self.paths):
            try:
                if n:
                    os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
                write_whole(path, json.dumps(dict(rec, form=FORM, number=self.number), sort_keys=True), 0o600)
                self.disk_refused = n > 0
                return
            except OSError:
                continue
        self.disk_refused = True


class Courier(threading.Thread):
    """Carries the alerts to the recipient in a thread of its own: a slow, failing or hung recipient delays no look and no
    STOP. The sign of life goes out from here too, and only while the watcher's own looks go on (`alive`). So a hung
    watcher, a hung way out and a dead machine all end the same way: the recipient hears nothing, and it says so.

    A recipient is anything with `send(message: dict)`. It returns once the message is accepted, raises when it is not, and
    never waits longer than a few seconds."""

    def __init__(self, recipient, world, *, alive, messages=()):
        super().__init__(name="courier", daemon=True)
        self.recipient, self.world, self.alive = recipient, world, alive
        self.lock, self.halt = threading.Lock(), threading.Event()
        self.items: list[dict] = []
        self.next_beat_ms = 0
        self.put(messages)

    def put(self, messages) -> None:
        with self.lock:
            self.items += [dict(message=m, tries=0, due_ms=0) for m in messages]

    def waiting(self) -> list[dict]:
        with self.lock:
            return [i["message"] for i in self.items]

    def keep_latest(self, most: int) -> bool:
        """At most this many wait; True when older ones were dropped for it."""
        with self.lock:
            over = len(self.items) - most
            self.items = self.items[max(0, over):]
            return over > 0

    def run(self) -> None:
        while not self.halt.wait(1.0):
            self.turn()

    def turn(self) -> None:
        now = self.world.mono_ms()
        if now >= self.next_beat_ms and self.alive():
            wall = self.world.wall_ms()
            sent = self._send(dict(kind="beat", id=make_id("beat", wall, now), at=utc(wall)))
            self.next_beat_ms = now + (BEAT_EVERY_MS if sent else RETRY_FIRST_MS)
        with self.lock:                                          # the least tried of those due, then the oldest: one that is never accepted holds up no other
            item = min((i for i in self.items if i["due_ms"] <= now), key=lambda i: i["tries"], default=None)
        if item is None:
            return
        sent = self._send(item["message"])
        with self.lock:
            if sent:
                self.items = [i for i in self.items if i is not item]
            else:
                item["due_ms"] = self.world.mono_ms() + min(RETRY_MOST_MS, RETRY_FIRST_MS * 2 ** min(item["tries"], 10))
                item["tries"] += 1

    def _send(self, message: dict) -> bool:
        try:
            self.recipient.send(message)
        except Exception:  # noqa: BLE001 - whatever went wrong there, here it is only "not accepted": tried again later
            return False
        return True


class FakeRecipient:
    """The far end, played by a folder on this machine, for tests and rehearsals: refused unless the process is offline
    (KT_OFFLINE=1). It does what a real one must do. It keeps each alert once, however often it is sent, and it raises its
    OWN alarm, by its OWN clock, when no NEW sign of life has come for five minutes (the same one again is not new)."""

    def __init__(self, folder: str, clock_ms=None):
        if not offline():
            raise RuntimeError("the simulated recipient is for offline use only (KT_OFFLINE=1), and this build has no other")
        self.folder, self.clock_ms = folder, clock_ms or (lambda: time.time_ns() // 1_000_000)
        os.makedirs(folder, exist_ok=True)
        if self._beat() is None:
            self._note_beat("none yet")                          # its wait for the first sign of life starts here

    def _beat(self) -> dict | None:
        try:
            with open(os.path.join(self.folder, "beat.json"), encoding="utf-8") as fh:
                return json.load(fh)
        except (OSError, ValueError):
            return None

    def _note_beat(self, beat_id: str) -> None:
        write_whole(os.path.join(self.folder, "beat.json"), json.dumps(dict(id=beat_id, received_ms=self.clock_ms())), 0o600)

    def send(self, message: dict) -> None:
        if message["kind"] == "beat":
            if (self._beat() or {}).get("id") != message["id"]:
                self._note_beat(message["id"])
            return
        path = os.path.join(self.folder, f"alert-{message['id']}.json")
        if not os.path.exists(path):
            write_whole(path, json.dumps(dict(message, received_ms=self.clock_ms()), sort_keys=True), 0o600)

    def alerts(self) -> list[dict]:
        out = []
        for name in os.listdir(self.folder):
            if name.startswith("alert-") and name.endswith(".json"):
                with open(os.path.join(self.folder, name), encoding="utf-8") as fh:
                    out.append(json.load(fh))
        return sorted(out, key=lambda m: (m["received_ms"], m["at"], m["id"]))

    def watcher_silent(self) -> bool:
        """The dead-man rule. True: the machine, its network or the watcher is down, and the owner must be told from HERE."""
        return self.clock_ms() - (self._beat() or {"received_ms": 0})["received_ms"] > SILENT_AFTER_MS
