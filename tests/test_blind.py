"""Blind observation (`modes/blind.py`, `blind_log.py`; 31T part 3).

THE DECISIVE TEST IS NON-INTERFERENCE: two servers get the same inputs at the same instants. On one the rule answers loudly,
with a value and a signal every second; on the other it answers nothing, and the markets end the other way. Everything anyone
on this side can see of the two is then the same, byte for byte, except for the ciphertext: what every command prints, its
exit code, every file with its name, size and mode, every row of every ledger, what systemd and the watcher are told, and THE
MOMENT of each of these. It is played to a market's result, through a failure of the strategy process, a restart inside a
market, a revocation, a closed interval, the end of the window, a withdrawn grant, the STOP switch and a full disk. An
ordinary observe run shown the same way differs at once (`test_the_comparison_sees...`), so the comparison can fail.

WORK TAKES TIME HERE (`Server.spend`), unlike in the other tests on this timeline: the loud rule needs longer for its answer,
and a record longer the more is in it. Both end before the venues send (a tenth of a second into each second), as their threads
would receive at the same instants on a host.

Everything is made up: the venues and the clock (`btc_world.py`, `vtime.py`), the rule (the suite's scripted stand-in), the
keys, the permissions. The commands, the run, the ledgers and the sealing are the production code. The approved strategy's own
records are in `test_blind_private.py`."""
from __future__ import annotations

import copy
import errno
import gc
import hashlib
import itertools
import json
import os
import re
import sqlite3
import sys
import time
import uuid
import zlib
from types import SimpleNamespace

import pytest
from btc_world import World, window_average
from conftest import ThisBoot, grant_all
from test_series import Approved
from test_vtime_run import DIGEST, utc, write
from vtime import MS, NS, Halt, VTime, attach

from kalshi_trading import blind_log, cli, guards, permissions, watch, watch_facts
from kalshi_trading import ledger as L
from kalshi_trading.modes import blind, series, shadow, shadow_run
from kalshi_trading.strategy_a import client, pump, store

T0 = utc(2027, 6, 14, 19, 58)                       # a made-up Monday after the 5 pm block. The market that closes at 20:00 is first
END_OF_ONE = T0 + 205                               # listed after its open; its result is published at 20:01:00 and its record made then
A_WHOLE_ONE = T0 + 1110                             # 20:16:30: the market of 20:00 was seen from its listing to its result
WORDS = ("SENTINEL", "61803", "424242", "313131", "0.7700", "0.9300", "414141", "12345.67", "271828")       # what only an answer or a result holds
START, PACK, WRITE, PAUSE, REPLACE = shadow_run.start, blind_log.pack, blind_log.SealedLog._write, blind.pause, os.replace


# ------------------------------------------------------------------------------------------------ two rules, two endings
class Said(Approved):
    """The stand-in, answering in the shape of the real process: the fields the hourly ladder reads are the same in every
    variant, what the rule says is the variant's. `said` keeps each answer, for the comparison with what was sealed."""
    FAULT, fails_at = "the strategy process died", None
    TAKES_MS, spend = 3, staticmethod(lambda ms: None)           # how long an answer takes, and where that time passes (`Server.run`)

    def __init__(self):
        super().__init__({})
        self.said: dict = {}

    def rule(self, t: int) -> dict | None:
        raise NotImplementedError

    def step(self, ts: int):
        t, fresh = ts // 1000, self.stepped is None or ts // 1000 > self.stepped
        if self.fails_at is not None and t >= self.fails_at:
            self.fault = self.FAULT
        self.spend(self.TAKES_MS)
        rows = super().step(ts)
        if rows is None or not fresh:
            return rows
        for ticker, row in list(rows.items()):
            opens, closes = self.markets[ticker]
            said = self.rule(t)
            if said is None:                                     # it answers, and has nothing to say of this market
                del rows[ticker]
                continue
            row.update(strike_from_the_frame=float(window_average(opens)), hourly_close_s=-(-closes // 3600) * 3600, minute_read_end_s=t // 60 * 60, **said)
            self.said[(ticker, t)] = json.loads(json.dumps(row))
        return rows


class Loud(Said):
    FAULT = "SENTINEL-FAULT: S3=0.61803 at the second of a yes at 0.7700"
    TAKES_MS = 47

    def rule(self, t):
        return dict(S3=0.61803, ladder_value=0.424242, flow_30=-313131.5, side="yes" if t % 2 else "no", limit="0.7700", fair="0.9300", value_blocker=None,
                    reason="SENTINEL-REASON", S3_took_the_realized_value=t % 3 == 0)

    def step(self, ts):
        self.refusals.append({"second": ts // 1000, "why": "SENTINEL-REFUSAL"})
        return super().step(ts)

    def ask(self, req, timeout=None):
        return {"contract": {"markets": 7, "mismatches": ["SENTINEL-CONTRACT"], "settled_at": 414141.4}, "markets": []} if req.get("op") == "contract" else {"ok": True}


class Quiet(Said):
    FAULT = "another sentence"

    def rule(self, t):
        return None if t % 3 == 0 else dict(S3=None, ladder_value=None, flow_30=None, side=None, limit=None, fair=None, value_blocker="no value",
                                            reason="nothing", S3_took_the_realized_value=False, eligible=False)


class Silent(Said):
    def rule(self, t):
        return None


class Otherwise(World):
    """The same venues and prices, whose markets end the other way and at another value."""

    def market(self, open_s, now_s):
        m = super().market(open_s, now_s)
        if m["result"]:
            m.update(result={"yes": "no", "no": "yes"}[m["result"]], expiration_value="12345.67")
        return m


class Never(World):
    """The same venues, whose markets never get a result."""

    def __init__(self, vt):
        super().__init__(vt, result_after_s=10 ** 9)


class Reader:
    """Stands where the second strategy process stands (the frozen reader of a finished market's stream). `asked` keeps what
    it was handed, the messages themselves as their number."""

    def __init__(self, seconds_it_could_read: int, error: str | None = None):
        self.n, self.error, self.asked = seconds_it_could_read, error, []

    def request(self, req, timeout=None):
        self.asked.append(dict(req, ws=len(req["ws"])))
        if self.error is not None:
            raise client.WorkerFault(self.error)
        (ticker,) = req["markets"]
        return {"fills": {ticker: []}, "book": {ticker: {"arrival": 1, "seconds": 898, "ok": self.n, "unavailable": 898 - self.n, "closed": 0, "first_not_ok": [271828]}}}


LOUD = (World, Loud, Reader(898), Reader(0, "SENTINEL-READER: 0.61803"))
QUIET = (Otherwise, Quiet, Reader(3), Reader(0, "other words"))


# ------------------------------------------------------------------------------------------------ a server
class Server:
    """A made-up server on a timeline of its own, whose owner gave one permission and types the commands. `seen` is every
    command typed with all it printed; `visible` is that and everything else there is to see."""

    def __init__(self, folder, mp, capsys, keys, kind=LOUD, *, blind_run=True, until="2027-06-14T22:00", given_before_s=0):
        folder.mkdir()
        self.folder, self.state, self.art, self.mp, self.capsys = str(folder), str(folder / "state"), str(folder / "artifacts"), mp, capsys
        world, self.core, self.reader, self.failing_reader = copy.deepcopy(kind)
        self.vt, self.ids = VTime((T0 - given_before_s) * NS), itertools.count(1)
        (folder / "boot").mkdir()
        self.boot, self.world, self.told, self.seen = ThisBoot(folder / "boot", mp), world(self.vt), [], []
        self.moments: list = []                                  # of everything that can be seen from outside, in ns of the timeline
        self.undumped: list = []                                 # each time the process asked to leave no memory on the disk: what was there by then
        mp.delenv("KT_OFFLINE", raising=False)                   # conftest still forbids every socket: the transports are fakes
        self.here()
        os.makedirs(self.state)
        os.makedirs(self.art)
        write(os.path.join(self.art, "APPROVED_MODEL.json"), {"version": "strategy-a-v1", "outer_sha256": DIGEST, "path": self.art, "reviewed_by": "owner",
                                                              "scope": ["infrastructure-development", "offline-replay", "paper-trading"]})
        write(os.path.join(self.art, "PARITY_VERIFIED.json"), {"outer_sha256": DIGEST, "btc_parity_verified": True, "wrapper_sha256": client.wrapper_sha256()})
        self.cfg = self.configured(keys.public)
        self.control = os.path.join(self.state, "control.db")
        led = L.Ledger(self.control)
        grant_all(led)
        self.boot.give(led, "blind" if blind_run else "paper")
        led.close()
        self.vt.set(T0 * NS)
        said = self.kt("shadow", "preview", "--phase", "observe", "--until", until, "--resume-after-restart", *(["--blind"] if blind_run else []))
        assert said == 0, self.seen[-1]
        self.preview = json.JSONDecoder().raw_decode(self.seen[-1][2])[0]
        self.run_id = self.preview["run_id"]
        assert self.arm() == 0, self.seen[-1]

    def here(self) -> None:
        """What happens from now on happens on this server (a test has two of them, and takes turns)."""
        if vars(self.mp).get("server") is self:                  # (what a test replaces for a while, `no_room`, stays replaced)
            return
        self.mp.server, set_ = self, self.mp.setattr
        set_(uuid, "uuid4", lambda: uuid.UUID(int=(n := next(self.ids)) << 64 | n))         # the same ids on both: nothing has to be replaced before comparing
        set_(time, "time", self.vt.time)
        set_(guards, "BOOT_ID_PATH", self.boot.id_path)
        set_(guards, "undumpable", lambda: self.undumped.append(sorted(os.listdir(os.path.join(self.state, "shadow"))) if os.path.isdir(os.path.join(self.state, "shadow")) else []))
        set_(permissions, "RUN_DIR", self.boot.run)
        set_(cli, "_connect", lambda cfg, env, **kw: self.world)
        set_(cli, "_sd_notify", lambda said: (self.told.append(said), self.moment(said)))
        set_(blind_log, "pack", self.packing)
        set_(blind_log.SealedLog, "_write", lambda log, name, data: self.writing(log, name, data))
        set_(blind, "pause", self.pausing)
        set_(os, "replace", self.replacing)

    # ---- time passes where a host would need some
    def spend(self, ms: float) -> None:
        if not self.vt.live:
            with self.vt.cv:
                self.vt._t += int(ms * MS)
                self.vt.cv.notify_all()

    def moment(self, what: str) -> None:
        self.moments.append((what, self.vt.now_ns()))

    def packing(self, text, brief):
        if brief.get("kind") != "start":                         # (before the sources start: their polls keep the phase an open run's have)
            self.spend(len(text) / 20_000)                       # the loud rule's whole market: some 20 ms
        return PACK(text, brief)

    def writing(self, log, name, data):
        self.spend(0 if log.count == 0 else 1)
        self.moment(name)
        return WRITE(log, name, data)

    def replacing(self, src, dst):
        self.moment(os.path.basename(dst))
        return REPLACE(src, dst)

    def pausing(self, clock):
        if self.vt.live:
            return PAUSE(clock)
        self.vt.set((self.vt.now_ns() // NS + 1) * NS)

    def arm(self) -> int:
        return self.kt("shadow", "arm", "--run-id", self.run_id, "--approve", self.preview["approval_phrase"])

    def configured(self, key: str | None) -> str:
        path = os.path.join(self.folder, "local.toml")
        with open(path, "w") as fh:
            fh.write(f'state_dir = "{self.state}"\nartifacts_dir = "{self.art}"\n[production]\nread_enabled = true\n'
                     + (f'[blind]\nseal_public_key = "{key}"\n' if key else ""))
        return path

    def kt(self, *words) -> int:
        """One command, as it is typed; everything it prints is kept."""
        self.here()
        self.capsys.readouterr()
        code = cli.main(["--config", self.cfg, *words])
        out, err = self.capsys.readouterr()
        self.seen.append((words, code, out, err))
        return code

    def run(self, until_s: int, *, core=None, reader=None, each=None) -> int:
        """`kt shadow run` in this process, to `until_s` of the timeline (the harness stops it then, as SIGTERM would)."""
        gc.collect()                                             # the ledgers this harness left open are closed now and not by chance later: the size of a `-wal` is compared
        halt, core = Halt(self.vt), core or self.core()
        self.last_core, core.spend = core, self.spend

        def ready(a):
            attach(self.vt, a)
            self.a = a

            def every(second):
                if each is not None:
                    each(second)
                if second >= until_s:
                    self.status, self.report = a.status(), a.run.report()
                    halt.set()
            a.seen.append(every)                                 # where whoever looks or types is: at a moment of their own, not after the rule's answer
        def say(line):
            self.moment(line)
            print(line, flush=True)
        self.mp.setattr(shadow_run, "start", lambda **kw: START(**kw, halt=halt, signals=False, clock=self.vt, connect=self.world.connect, get=self.world.get,
                                                                core=core, sim=series.InlineSim(reader or self.reader), on_ready=ready, say=say))
        return self.kt("shadow", "run")

    def ended(self) -> str:
        return json.JSONDecoder().raw_decode(self.seen[-1][2][self.seen[-1][2].index("{\n"):])[0]["ended"]

    LOOKS = (("shadow", "status"), ("shadow", "report"), ("shadow", "report", "--markets"), ("shadow", "check", "--phase", "observe", "--blind"), ("shadow", "check"),
             ("status",), ("permit", "status"), ("exposure",), ("pilot", "gates"), ("ladder", "report"), ("backfill", "status"))

    def visible(self) -> dict:
        """Everything there is to see of this server, as text and numbers. The one thing left out is the ciphertext, with what
        is made of it or for it: a record's own fresh key and the digest of the record before it."""
        self.here()
        for words in self.LOOKS:
            self.kt(*words)
        now = SimpleNamespace(wall_ms=self.vt, mono_ms=lambda: 1, boot_id=lambda: "this boot")
        w = self.world
        out = dict(commands=self.seen, moments=self.moments, told_to_systemd=self.told, told_to_the_watcher=watch_facts.facts("kt", self.state, now), disk=self.disk(),
                   asked_of_the_venues=[sorted([ws.name, ws.sent] for ws in w.sockets), sorted(w.listings, key=json.dumps), w.coinbase_gets, w.candle_requests])
        return json.loads(json.dumps(out, sort_keys=True, default=str).replace(self.folder, "<server>"))

    def disk(self) -> dict:
        found = [(os.path.join(root, name), name in folders) for root, folders, files in list(os.walk(self.state)) for name in folders + files]
        sizes = {path: (oct(os.lstat(path).st_mode), None if folder else os.lstat(path).st_size) for path, folder in found}
        return {os.path.relpath(path, self.state): (*sizes[path], None if folder else content(path)) for path, folder in found}

    def sealed(self) -> str:
        return os.path.join(self.state, "shadow", f"{self.run_id}.sealed")

    def records(self, keys, *, wrong: dict | None = None) -> list[dict]:
        """The sealed log, opened with the private key: every record in order, and nothing wrong in it but `wrong` (where -> what it begins with)."""
        got = list(blind_log.read_log(self.sealed(), keys.private))
        said = but_for_the_count({n: why for n, _r, why in got if why is not None}, self.sealed())
        assert set(said) == set(wrong or {}) and all(said[n].startswith(w) for n, w in (wrong or {}).items()), said
        return [r for _n, r, _why in got if r is not None]


def but_for_the_count(said: dict, folder) -> dict:
    """What the reader of a sealed log names, without the number of its last record, which it gives every time: here, the right one."""
    numbers = [int(n[:6]) for n in os.listdir(folder) if re.fullmatch(r"[0-9]{6}\.sealed", n)]
    why = said.pop("the end of the log").removesuffix(f"The last record here is number {max(numbers, default=0)}: compare it with `records_sealed`, as "
                                                      "`kt shadow status` gave it when the run was over")
    assert why == "" or why.endswith(". "), why
    return dict(said, **({"the end of the log": why[:-2]} if why else {}))


def content(path: str):
    with open(path, "rb") as fh:
        data = fh.read()
    if path.endswith(".sealed"):
        return {k: v for k, v in json.loads(data[:blind_log.HEADER_BYTES]).items() if k not in ("ephemeral", "previous")}
    if path.endswith(("-wal", "-shm")):                         # SQLite's own, with random salts: what they hold is in the dump of their database
        return [w for w in WORDS if w.encode() in data]
    if data.startswith(b"SQLite format 3"):
        db = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        try:
            return list(db.iterdump())
        finally:
            db.close()
    return data.decode()


@pytest.fixture(scope="module")
def keys():
    """A key pair made for this test run, and never written anywhere."""
    pytest.importorskip("cryptography")
    from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey
    private_key = X25519PrivateKey.generate()
    return SimpleNamespace(private=private_key.private_bytes_raw().hex(), public=private_key.public_key().public_bytes_raw().hex())


@pytest.fixture
def server(tmp_path, monkeypatch, capsys, keys):
    made = itertools.count()
    return lambda kind=LOUD, **kw: Server(tmp_path / "abcdefgh"[next(made)], monkeypatch, capsys, keys, kind, **kw)


def same(one: Server, other: Server) -> dict:
    """Nothing tells the two apart, and nothing of an answer or a result is in what is seen of either."""
    a, b = one.visible(), other.visible()
    assert [c[:2] for c in a["commands"]] == [c[:2] for c in b["commands"]]
    for x, y in zip(a["commands"], b["commands"], strict=True):
        assert x == y, x[0]
    assert sorted(a["disk"]) == sorted(b["disk"])
    for name in a["disk"]:
        assert a["disk"][name] == b["disk"][name], name
    assert a == b
    for words in (WORDS, (str(r) for r in one.last_core.said)):
        assert [w for w in words if w in json.dumps(a)] == []
    return a


# ------------------------------------------------------------------------------------------------ non-interference
def test_nothing_visible_tells_what_the_rule_answered_or_how_a_market_ended_and_the_key_opens_all_of_it(server, keys):
    loud, quiet, open_one = (server(kind, blind_run=b, given_before_s=120) for kind, b in ((LOUD, True), (QUIET, True), (LOUD, False)))
    for s in (loud, quiet, open_one):                            # (each permission two minutes old, so that the open run's first market can be compared)
        assert s.run(A_WHOLE_ONE) == 0 and s.ended() == "stopped", s.seen[-1]
    same(loud, quiet)
    with open(os.path.join(loud.state, "shadow", "status.json")) as fh:
        st = json.load(fh)
    assert tuple(st) == blind.SHOWN[:6] + tuple(k for k in st if k not in blind.SHOWN[:6]) and set(st) == set(blind.SHOWN)
    assert st["markets_begun"] == 5 and st["records_sealed"] == 7 and st["stopped"] is True and st["a_record_could_not_be_sealed"] is False
    assert loud.report == blind.identity(loud.a.run) and set(loud.status) == set(blind.SHOWN) - {"at_s", "stopped"}
    assert list(loud.a.run.finished) == [] and loud.a.run.contract is None and len(open_one.a.run.finished) == 2        # a blind run keeps no report
    assert {os.stat(os.path.join(loud.sealed(), n)).st_size for n in os.listdir(loud.sealed())} == {blind_log.FILE_BYTES}
    assert loud.world.candle_requests == [] != open_one.world.candle_requests             # no published candle is fetched to compare a ladder value with

    # What was sealed is what an ordinary observe run of the same world shows, to the last field.
    got, (folder, _dirs, files) = loud.records(keys), next(os.walk(os.path.join(open_one.state, "shadow")))
    assert [r["kind"] for r in got] == ["start", *["market"] * 5, "end"] and "ladder.db" in files
    shown = series.read_markets(os.path.join(folder, f"{open_one.run_id}.markets.jsonl"))
    markets = [r for r in got if r["kind"] == "market"]
    assert [r["cut_short"] for r in markets] == [False, False, True, True, True] and len(shown) == 2
    for r, rep in zip(markets, shown, strict=False):
        assert r["report"] == rep and r["ticker"] == rep["ticker"]
        assert rep["result"] in ("yes", "no") and rep["listed"]["expiration_value"] and rep["inputs"]["seconds_with_a_value"] > 0
        assert r["contract_check"] == {"markets": 7, "mismatches": ["SENTINEL-CONTRACT"], "settled_at": 414141.4}
    assert [x[0] - T0 - 120 for x in markets[1]["seconds"]] == list(range(900)) and markets[1]["report"]["qualification"]["schedule"]["expected"] == 898
    rows = {(r["ticker"], x[0]): dict(zip(r["columns"], x, strict=True)) for r in markets for x in r["seconds"]}
    in_life = {k: v for k, v in loud.last_core.said.items() if any(k[0] == r["ticker"] for r in markets)}
    assert {k: v["row"] for k, v in rows.items()} == in_life and len(in_life) > 1000
    assert all(v["health"][0] in (True, False) and v["options"][0] is False and 0 <= v["late_ms"] < 300 for v in rows.values())
    assert any(v["ladder_read"] is not None and v["ladder_read"]["read"] for v in rows.values())
    with open(os.path.join(open_one.state, "shadow", "status.json")) as fh:
        whole = json.load(fh)
    last, alike = got[-1]["status"], ("counts", "feed", "strategy_process", "spot_record", "five_pm_exclusion")
    assert got[-1]["failure"] is None and {k: last[k] for k in alike} == {k: whole[k] for k in alike} and last["counts"]["markets_settled"] == 2
    assert got[0]["model_pin"] == loud.last_core.MODEL_PIN and got[0]["wrapper_sha256"] == client.wrapper_sha256() and got[0]["parity_verified"] is True
    assert got[0]["records_before"] == {"counted": None, "found": 0} and {type(r["written_at_s"]) for r in got} == {int}
    # a record is made when it is known and written at the start of a later second, whose number alone is outside the seal
    assert all(r["written_at_s"] * 1000 <= r["made_at_ms"] < r["written_at_s"] * 1000 + 1000 for r in got[:1])
    assert all(1000 < r["written_at_s"] * 1000 + 1000 - r["made_at_ms"] <= 2000 for r in got[1:])
    moments = [(what, ns % NS // MS) for what, ns in loud.moments if what.endswith(".sealed") or what == "status.json"]
    assert len(moments) > 20 and all(ms <= 12 for _what, ms in moments[1:]), moments                 # all but the first, which is before anything is asked
    # every quote a ladder read was made of, as the open run keeps it in its ladder record (a blind one has no such file)
    db, read = sqlite3.connect(f"file:{os.path.join(folder, 'ladder.db')}?mode=ro", uri=True), {r["ticker"]: {} for r in markets}
    for market, end_s, tickers in db.execute("SELECT market, end_s, tickers FROM reads"):
        kept = {t: list(q) for t, *q in db.execute("SELECT ticker, bid, ask, state FROM quotes WHERE end_s = ?", (end_s,))}
        read[market].setdefault(str(end_s), {}).update({t: kept[t] for t in (x if isinstance(x, str) else x[0] for x in json.loads(tickers)) if t in kept})
    db.close()
    assert {r["ticker"]: r["ladder_quotes"] for r in markets} == read and "ladder.db" not in os.listdir(os.path.join(loud.state, "shadow"))
    quotes = [q for of_market in read.values() for of_minute in of_market.values() for q in of_minute.values()]
    assert len(quotes) > 50 and {len(q) for q in quotes} == {3} and any(q[2] == "two-sided" for q in quotes), quotes[:3]
    # the second strategy process is handed the messages of each finished market and never an order, whatever the rule said
    assert [r["orders"] for r in loud.reader.asked] == [{r["ticker"]: []} for r in markets[:2]] and loud.reader.asked == quiet.reader.asked
    assert all(r["ws"] > 100 for r in loud.reader.asked)
    # and the other server's log tells the other story
    (_first, second) = [r for r in quiet.records(keys) if r["kind"] == "market" and not r["cut_short"]]
    assert second["report"]["result"] != markets[1]["report"]["result"] and second["report"]["listed"]["expiration_value"] == "12345.67"


def test_what_a_blind_run_writes_at_the_start_of_a_second_leaves_the_rule_its_time(server, keys, monkeypatch):
    """The account of the spot minutes is the slow part of a status (77 ms with 63 days on hand, and a server is slower). It is
    made after the rule's answer, so no second is decided late for it, and the log's line does without."""
    short, s, coverage = server(), server(), store.MinuteStore.coverage
    monkeypatch.setattr(store.MinuteStore, "coverage", lambda self, now_s, **kw: (vars(monkeypatch)["server"].spend(400), coverage(self, now_s, **kw))[1])

    def run(one, until_s):                                       # {the second a status was written in: the minutes it shows}
        shown, path = {}, os.path.join(one.state, "shadow", "status.json")

        def look(_second=None):
            with open(path) as fh:
                st = json.load(fh)
            shown[st["at_s"] - T0] = st["spot_record"]["minutes"]
        assert one.run(until_s, each=look) == 0
        look()
        return shown
    assert run(short, T0 + 100) == {1: 0, 61: 0, 101: 1}         # the last one counts anew: the minute 19:58 came after the one before it
    assert run(s, T0 + 190) == {1: 0, 61: 0, 121: 2, 181: 3, 191: 3}
    late = [dict(zip(r["columns"], x, strict=True))["late_ms"] for r in s.records(keys) if r["kind"] == "market" for x in r["seconds"]]
    usual = pump.GRACE_MS + Loud.TAKES_MS
    assert len(late) == 190 and set(late) == {usual, usual + 1} and late.count(usual + 1) == 1, set(late)      # (the one in which a record was written)
    assert s.status["seconds_decided_late"] == 0


def test_every_market_begun_has_one_record_whatever_happened_in_it(server, keys):
    """So the number of files says how many markets were listed and how often the process began and ended, and nothing else.
    Here no market ever gets a result: the first is given up after the wait, and the second process fails on it; the others
    are cut off by the end. There are as many files as where two of the five had their result (the test above)."""
    s = server((Never, Quiet, Reader(3), Reader(0, "other words")))
    assert s.run(A_WHOLE_ONE, reader=s.failing_reader) == 0
    got = s.records(keys)
    markets = [r for r in got if r["kind"] == "market"]
    assert [r["kind"] for r in got] == ["start", *["market"] * 5, "end"] and len({r["ticker"] for r in markets}) == 5
    assert [(r["cut_short"], r["report"]["result"]) for r in markets] == [(False, None), *[(True, None)] * 4]
    with open(os.path.join(s.state, "shadow", "status.json")) as fh:
        st = json.load(fh)
    assert (st["markets_begun"], st["records_sealed"], st["markets_the_second_process_failed_on"]) == (5, 7, 1) and len(os.listdir(s.sealed())) == 7


def test_the_comparison_sees_an_ordinary_observe_run_apart(server):
    """What makes the tests here able to fail: an ordinary observe run, shown the same way, tells the two rules apart at once,
    and holds the answers' own numbers."""
    loud, quiet = server(blind_run=False), server(QUIET, blind_run=False)
    for s in (loud, quiet):
        assert s.run(END_OF_ONE) == 0
    a, b = loud.visible(), quiet.visible()
    differ = {name for name in a["disk"] if a["disk"][name] != b["disk"][name]}
    assert {"shadow/status.json", "shadow/ladder.db", f"shadow/{loud.run_id}.markets.jsonl"} <= differ
    assert [x[0] for x, y in zip(a["commands"], b["commands"], strict=True) if x != y] == [["shadow", "status"], ["shadow", "report"],
                                                                                          ["shadow", "report", "--markets"], ["shadow", "check"], ["ladder", "report"]]
    assert "SENTINEL" in json.dumps(a) and "12345.67" in json.dumps(b)


def test_a_rule_that_never_says_anything_looks_the_same(server):
    loud, silent = server(), server((Otherwise, Silent, Reader(3), None))
    for s in (loud, silent):
        assert s.run(END_OF_ONE) == 0
    assert silent.last_core.said == {} and len(loud.last_core.said) > 200
    same(loud, silent)


def at(when_s: int, do):
    """Done once, in the run's own thread, at that second."""
    done = []

    def each(second):
        if second >= when_s and not done:
            done.append(second)
            do()
    return each


def the_strategy_fails(s):
    core = s.core()
    core.fails_at = END_OF_ONE - 10
    assert s.run(END_OF_ONE + 60, core=core) == 3
    assert s.seen[-1][3] == ("SHADOW RUN FAILED: BlindFault: the blind observation ended on SeriesFault; what it said is in the sealed record only\n")
    assert s.run(END_OF_ONE + 30) == 0 and s.ended() == "stopped"          # as systemd starts it again
    return [("SeriesFault", f"the strategy process failed: {core.FAULT}"), None]


def the_second_strategy_process_fails(s):
    assert s.run(END_OF_ONE, reader=s.failing_reader) == 0
    with open(os.path.join(s.state, "shadow", "status.json")) as fh:
        assert json.load(fh)["markets_the_second_process_failed_on"] == 1
    return [None]


def a_restart_inside_a_market(s):
    assert s.run(T0 + 60) == 0
    s.vt.set((T0 + 80) * NS)
    assert s.run(END_OF_ONE + 30) == 0
    assert json.loads(s.seen[-1][2].splitlines()[0])["began"] == "after a restart"
    return [None, None]


def its_permission_is_revoked(s):
    assert s.run(END_OF_ONE + 60, each=at(END_OF_ONE, lambda: s.boot.revoke(s.control, "blind", clock=s.vt))) == 0
    assert s.ended() == blind.PERMISSION_OVER and s.vt() // 1000 - END_OF_ONE <= 2
    assert s.run(END_OF_ONE + 90) == 2 and "ShadowBlocked" in s.seen[-1][3]               # over for good
    return ["NotPermitted"]


def its_permission_comes_to_a_closed_interval(s):
    s.here()
    s.boot.give(s.control, "diagnostic", clock=s.vt, closed=[(END_OF_ONE * 1000, (END_OF_ONE + 3600) * 1000)])           # (an interval named with any permission shuts all)
    assert s.run(END_OF_ONE + 60) == 0
    assert s.ended() == blind.PERMISSION_OVER and s.vt() // 1000 - END_OF_ONE <= 1
    return ["NotPermitted"]


def its_window_ends(s):
    assert s.run(END_OF_ONE + 60) == 0 and s.ended() == blind.WINDOW_OVER
    return ["ShadowBlocked"]


def a_sources_grant_is_withdrawn(s):
    def withdraw():
        led = L.Ledger(s.control)
        guards.withdraw_data(led, "coinbase", by="owner", why="made up, in a test")
        led.close()
    assert s.run(END_OF_ONE + 60, each=at(END_OF_ONE, withdraw)) == 2
    assert s.seen[-1][3] == "REFUSED/ERROR: IsolationError: the blind observation ended on DataNotGranted; what it said is in the sealed record only\n"
    return ["DataNotGranted"]


def the_stop_switch_is_set(s):
    assert s.run(END_OF_ONE + 60, each=at(END_OF_ONE, lambda: write(os.path.join(s.state, "STOP"), "stop"))) == 0
    assert "STOP" in s.ended()
    return [None]


def no_room(s, mp, *calls, from_s=T0 + 150):
    """These calls fail on this server from that second on, as on a full disk; to be undone with `mp`."""
    s.here()
    def full(real):
        def call(*a, **kw):
            if s.vt.time() >= from_s:
                raise OSError(errno.ENOSPC, "No space left on device", "SENTINEL-PATH")
            return real(*a, **kw)
        return call
    for owner, name in calls:
        mp.setattr(owner, name, full(getattr(owner, name)))


def _ended_for_want_of_room(s):
    assert s.seen[-1][3] == ("SHADOW RUN FAILED: BlindFault: the blind observation ended on SealError: a file of its own could not be written. Look at the "
                             "disk (df -h) and at who owns the state folder. The end of its sealed log is missing\n"), s.seen[-1]
    assert blind_log.UNFINISHED not in os.listdir(s.sealed())


def the_disk_is_full(s):
    with s.mp.context() as mp:
        no_room(s, mp, (os, "fsync"), (os, "replace"))
        assert s.run(END_OF_ONE + 60) == 3                       # it ends; it never goes on unrecorded
    _ended_for_want_of_room(s)
    assert s.vt.time() < END_OF_ONE
    s.vt.set((END_OF_ONE + 30) * NS)                             # there is room again: the next process goes on after the last whole record,
    assert s.run(END_OF_ONE + 60) == 0                           # and where it began the log says that the one before it recorded no end
    return [NO_END, None]


def a_market_s_record_cannot_be_written(s):
    with s.mp.context() as mp:
        no_room(s, mp, (blind_log.SealedLog, "_write"))
        assert s.run(END_OF_ONE + 60) == 3
    _ended_for_want_of_room(s)
    assert s.vt.time() < END_OF_ONE
    with open(os.path.join(s.state, "shadow", "status.json")) as fh:
        last = json.load(fh)
    assert (last["a_record_could_not_be_sealed"], last["records_sealed"], last["stopped"]) == (True, 1, True)
    return [NO_END]


def its_last_records_cannot_be_written(s):
    with s.mp.context() as mp:
        no_room(s, mp, (blind_log.SealedLog, "_write"), from_s=END_OF_ONE)
        assert s.run(END_OF_ONE) == 3                            # stopped in order, and yet no success: what it had left is lost
    _ended_for_want_of_room(s)
    return [NO_END]


NO_END = "no last record"
WRONG = {"the_disk_is_full": {"000002.sealed": "a process began here, and the one before it recorded no end"}}
AT_THE_END = {"the end of the log": "the last record is no end record"}
WITHOUT_A_WHOLE_MARKET = (the_disk_is_full, a_market_s_record_cannot_be_written)


@pytest.mark.parametrize("play", [the_strategy_fails, the_second_strategy_process_fails, a_restart_inside_a_market, its_permission_is_revoked,
                                  its_permission_comes_to_a_closed_interval, its_window_ends, a_sources_grant_is_withdrawn, the_stop_switch_is_set,
                                  the_disk_is_full, a_market_s_record_cannot_be_written, its_last_records_cannot_be_written], ids=lambda f: f.__name__)
def test_nothing_tells_them_apart_when(play, server, keys):
    kw = dict(until="2027-06-14T20:01:25") if play is its_window_ends else {}
    both = [server(kind, **kw) for kind in (LOUD, QUIET)]
    for s in both:
        endings = play(s)
        wrong = dict(WRONG.get(play.__name__, {}), **(AT_THE_END if endings[-1] == NO_END else {}))
        got = s.records(keys, wrong=wrong)                       # one chain, whatever happened, and each process's last record says what did
        assert [r["kind"] for r in got].count("start") == len(endings)
        for r, why in zip((r for r in got if r["kind"] == "end"), (w for w in endings if w != NO_END), strict=True):
            assert r["failure"] is None if why is None else r["failure"] == list(why) if isinstance(why, tuple) else r["failure"][0] == why, (r["failure"], why)
        assert any(r["kind"] == "market" and not r["cut_short"] for r in got) is (play not in WITHOUT_A_WHOLE_MARKET)
    same(*both)


def test_a_blind_run_s_process_leaves_no_memory_on_the_disk_or_does_not_start(server):
    """Before it has made, opened or asked anything, and in every process of the run. Its strategy process is the frozen one, whose
    unit says it (tests/test_deploy.py)."""
    s, open_one = server(), server(blind_run=False)
    for until in (T0 + 20, T0 + 60):
        assert s.run(until) == 0 and open_one.run(until) == 0
        s.vt.set((until + 20) * NS)
        open_one.vt.set((until + 20) * NS)
    assert len(s.undumped) == 2 and s.undumped[0] == [] and open_one.undumped == []                     # an open run shows all it has anyway
    refused = server()

    def not_taken():
        raise OSError(errno.EPERM, "SENTINEL")
    with refused.mp.context() as mp:
        refused.here()
        mp.setattr(guards, "undumpable", not_taken)
        assert refused.run(T0 + 20) == 2
    assert refused.seen[-1][3] == ("REFUSED/ERROR: ShadowBlocked: this process could not be kept from leaving its memory on the disk (PermissionError): a blind "
                                   "observation does not start without that. Nothing was started, opened or asked\n")
    assert refused.world.sockets == [] and refused.world.listings == [] and not os.path.exists(refused.sealed())
    assert refused.run(T0 + 20) == 0 and refused.ended() == "stopped"                                    # the run is still on record


@pytest.mark.parametrize("blind_run", [True, False], ids=["blind", "visible"])
def test_a_permission_that_closes_ends_the_run_for_good_on_a_full_disk_too(server, blind_run):
    """The last status cannot be written then. That never takes the place of the reason the run is over for, which is on record;
    and it is no success either: the command fails, and a blind run says where to look."""
    s = server(blind_run=blind_run)
    with s.mp.context() as mp:
        no_room(s, mp, (os, "replace"), (blind_log.SealedLog, "_write"), from_s=T0 + 90)
        assert s.run(END_OF_ONE, each=at(T0 + 100, lambda: s.boot.revoke(s.control, "blind" if blind_run else "paper", clock=s.vt))) == 3
    said = s.seen[-1][3]
    assert ("SealError: a file of its own could not be written. Look at the disk (df -h)" if blind_run else "SHADOW RUN FAILED: OSError: [Errno 28]") in said, said
    assert ("SENTINEL" in said) is not blind_run and s.vt.time() < T0 + 103
    led = L.Ledger(os.path.join(s.state, "shadow.db"), readonly=True, clock=s.vt)
    ended = led.get_meta("shadow_ended")
    assert shadow.active(led) is None and ended.startswith(blind.PERMISSION_OVER if blind_run else "its permission closed: "), ended
    led.close()
    assert s.run(END_OF_ONE) == 2                                # which systemd never tries again


@pytest.mark.parametrize("blind_run", [True, False], ids=["blind", "visible"])
def test_a_last_status_that_cannot_be_written_is_a_failure_when_nothing_else_ended_the_run(server, blind_run):
    s = server(blind_run=blind_run)
    with s.mp.context() as mp:
        no_room(s, mp, (os, "replace"), from_s=T0 + 70)          # after the last status it writes as it goes
        assert s.run(T0 + 90) == 3
    said = s.seen[-1][3]
    assert said.startswith("SHADOW RUN FAILED: BlindFault: the blind observation ended on OSError: a file of its own could not be written." if blind_run else
                           "SHADOW RUN FAILED: OSError: [Errno 28]") and ("SENTINEL" in said) is not blind_run, said


def test_a_market_lost_while_the_process_ends_is_a_failure_and_the_log_has_no_end(server, keys):
    """The markets under way are recorded last of all. When one of them cannot be, nobody is told that the log is whole."""
    s = server()

    def pack(text, brief):
        if brief["kind"] == "market":
            raise MemoryError("SENTINEL-PACK")
        return PACK(text, brief)
    with s.mp.context() as mp:
        mp.setattr(blind_log, "pack", pack)
        assert s.run(T0 + 90) == 3                               # before the end of any market
    said = s.seen[-1][3]
    assert said.startswith("SHADOW RUN FAILED: BlindFault: the blind observation ended on SealError: a file of its own could not be written."), said
    assert "The end of its sealed log is missing" in said and "SENTINEL" not in said, said
    with open(os.path.join(s.state, "shadow", "status.json")) as fh:
        st = json.load(fh)
    assert (st["a_record_could_not_be_sealed"], st["records_sealed"], st["stopped"]) == (True, 1, True) and st["markets_begun"] >= 1
    assert [r["kind"] for r in s.records(keys, wrong={"the end of the log": "the last record is no end record"})] == ["start"]


def test_a_record_the_disk_refused_once_is_not_dropped_and_the_run_is_over_all_the_same(server, keys):
    """A log that ends in order holds everything: what could not be written comes before the end, or there is no end."""
    s, refused = server(), []

    def once(log, name, data):
        if log.count == 1 and not refused:
            refused.append(name)
            raise OSError(28, "SENTINEL-DISK")
        return s.writing(log, name, data)
    with s.mp.context() as mp:
        mp.setattr(blind_log.SealedLog, "_write", once)
        assert s.run(A_WHOLE_ONE) == 3
    said, got = s.seen[-1][3], s.records(keys)
    assert refused == ["000002.sealed"] and s.vt.time() < T0 + 210
    assert "ended on SealError: a file of its own could not be written" in said and "is missing" not in said and "SENTINEL" not in said, said
    with open(os.path.join(s.state, "shadow", "status.json")) as fh:
        begun = json.load(fh)["markets_begun"]
    assert [r["kind"] for r in got] == ["start", *["market"] * begun, "end"] and [r["cut_short"] for r in got[1:-1]] == [False, *[True] * (begun - 1)]
    assert got[-1]["failure"] == ["SealError", "a sealed record could not be written (OSError)"]


@pytest.mark.parametrize("what", ["the folder", "the first record"])
def test_a_log_that_cannot_be_written_is_no_beginning_and_asks_nothing_of_any_source(server, what):
    both = [server(kind) for kind in (LOUD, QUIET)]
    for s in both:
        if what == "the folder":
            os.makedirs(os.path.dirname(s.sealed()), exist_ok=True)
            write(s.sealed(), "a file where the folder belongs")
            assert s.run(END_OF_ONE) == 3 and "SealError: the sealed log's folder cannot be used (FileExistsError)" in s.seen[-1][3]
            os.unlink(s.sealed())
        else:
            with s.mp.context() as mp:
                no_room(s, mp, (blind_log.SealedLog, "_write"), from_s=0)
                assert s.run(END_OF_ONE) == 3 and "SealError: a sealed record could not be written (OSError)" in s.seen[-1][3]
            assert os.listdir(s.sealed()) == []
        assert s.world.sockets == [] and s.world.coinbase_gets == [] and s.world.listings == []
        led = L.Ledger(os.path.join(s.state, "shadow.db"), readonly=True)
        assert led.get_meta("shadow_started") is None and shadow.active(led) is not None
        led.close()
        assert s.run(T0 + 30) == 0                               # so the same authorization may be tried again
        assert json.loads(s.seen[-1][2].splitlines()[0])["began"] == "now"
    same(*both)


# ------------------------------------------------------------------------------------------------ the closed list
# What is inside the fields that have an inside: counts of minutes, requests and policy exclusions. One more of them is a decision: is it a fact
# of the feeds, the machine, the process or the clock, and of nothing the rule answered?
NESTED = {
    "feed": "ok source",
    "candle_history": "requests_answered minutes_stored minutes_the_venue_does_not_have stream_minutes_replaced_or_confirmed stream_minutes_kept_as_built "
                      "unreadable_answers rows_refused_as_protected waiting_for_an_answer",
    "five_pm_exclusion": "policy counts.fifteen_minute_markets_excluded counts.listing_requests_narrowed counts.listing_records_discarded "
                         "counts.listing_answers_refused counts.messages_discarded counts.subscription_names_withheld counts.candle_records_discarded "
                         "counts.names_and_close_times_that_disagree",
    "spot_record": "minutes first_minute last_minute from_the_venues_history from_the_stream_not_yet_checked from_the_stream_and_absent_from_the_history "
                   "absent_at_the_venue runs_still_missing minutes_still_missing seven_day_window_whole minutes_in_the_last_seven_days of whole_days_on_hand "
                   "whole_days_the_clock_reads seasonal_profile stream_minutes_checked_against_the_history stream_minutes_that_differed_from_the_history "
                   "of_those_with_a_different_close largest_close_difference_bp stream_minutes_the_history_does_not_have candles_the_venue_revised "
                   "of_those_revised_with_a_different_close largest_revision_of_a_close_bp candles_confirmed_by_a_second_request "
                   "the_history.days_the_clock_reads the_history.and_one_minute the_history.first_day the_history.last_day the_history.days_on_hand "
                   "the_history.days_with_every_minute the_history.days_whole_but_for_minutes_the_venue_does_not_have "
                   "the_history.minutes_the_venue_has_no_candle_for the_history.minutes_not_returned_and_asked_only_once the_history.days_with_minutes_missing "
                   "the_history.minutes_missing the_history.days_not_on_hand the_history.days_with_more_minutes_without_a_candle_than_accepted "
                   "the_history.minutes_without_a_candle_accepted_in_a_day the_history.days_inside_the_protected_window "
                   "the_history.the_minute_before_the_first_day the_history.complete the_history.complete_possible_from the_history.note"}


def inside(x: dict) -> set:
    return {k + (f".{deeper}" if deeper else "") for k, v in x.items() for deeper in (inside(v) if isinstance(v, dict) else [""])}


def test_every_field_that_is_shown_is_one_of_these(server):
    s = server()
    s.world.down = {"kraken": [(T0 + 50, T0 + 200)]}             # silent from then on: the feed is unhealthy, and the reason quotes the silence
    assert s.run(T0 + 100) == 0
    assert s.a.run.last_health.reason.startswith("kraken: silent for ")
    assert s.status["feed"] == {"ok": False, "source": "kraken"} and s.status["seconds_the_feed_was_unhealthy"] > 1
    f = s.status                                                # as `kt shadow status` has it, and every value in it accounted for
    assert {k: v for k, v in f.items() if not isinstance(v, (dict, list))} == dict(
        run_id=s.run_id, phase="observe", series="KXBTC15M", blind=True, what_this_is=blind.NOTE, can_send_orders=False, seconds=f["seconds"],
        seconds_decided_late=0, seconds_the_feed_was_unhealthy=f["seconds_the_feed_was_unhealthy"], options_input="not attached", hourly_ladder_connected=True,
        markets_begun=3, markets_the_second_process_failed_on=0, records_sealed=1, a_record_could_not_be_sealed=False,
        sealed_to_key_sha256=hashlib.sha256(bytes.fromhex(s.preview["blind"]["sealed_to"])).hexdigest())
    assert f["sources_ended"] == [] and set(f["reconnections"]) == {"kraken"} and f["connections"]["kraken"] == 1 + f["reconnections"]["kraken"]
    assert {k: v for k, v in f["connections"].items() if k != "kraken"} == dict.fromkeys(("kalshi", "coinbase", "bitstamp"), 1)
    assert set(watch.SOURCES) <= set(f["last_data_ms"]) <= set(blind.NAMES)
    assert {k: inside(f[k]) for k in NESTED} == {k: set(names.split()) for k, names in NESTED.items()}
    assert set(f) == {*NESTED, "last_data_ms", "connections", "reconnections", "sources_ended", *(k for k, v in f.items() if not isinstance(v, (dict, list)))}


def test_a_status_file_that_holds_more_is_shown_without_it(server):
    """Nothing in this build writes more into it. Should anything ever, no command and no end of a run passes it on."""
    s = server(until="2027-06-14T19:59:30")
    path, replace = os.path.join(s.state, "shadow", "status.json"), s.replacing

    def more(src, dst):
        with open(src) as fh:
            whole = json.load(fh)
        with open(src, "w") as fh:
            json.dump(dict(whole, counts={"SENTINEL": 5}, markets_running=["SENTINEL"], paper={"SENTINEL": 1}), fh)
        return replace(src, dst)
    s.here()
    s.mp.setattr(os, "replace", more)
    assert s.run(T0 + 300) == 0 and s.ended() == blind.WINDOW_OVER
    with open(path) as fh:
        assert "SENTINEL" in fh.read()
    for printed in (s.seen[-1][2], s.kt("shadow", "status") or s.seen[-1][2]):
        assert "SENTINEL" not in printed and '"records_sealed"' in printed, printed


def test_the_report_command_says_that_it_is_blind_and_how_many_records_there_are(server):
    s = server()

    def says(*words):
        assert s.kt("shadow", "report", *words) == 0
        return json.loads(s.seen[-1][2])

    def whole(n):
        return dict(run_id=s.run_id, blind=True, what_this_is=blind.NOTE, sealed_records_on_disk=n, folder=s.sealed(), can_send_orders=False)
    assert says() == says("--markets") == whole(0)               # armed, and not begun
    assert s.run(T0 + 30) == 0
    n = s.status["markets_begun"] + 2                            # its beginning, each market it was stopped in, its end
    assert n == len(os.listdir(s.sealed())) and says() == says("--markets") == whole(n)
    led = L.Ledger(os.path.join(s.state, "shadow.db"))
    led.set_meta("shadow_run", json.dumps({"run_id": "shadow-another"}))
    led.close()
    assert says("--run-id", s.run_id, "--markets") == whole(n)   # asked for by its id when it is no longer the run on record


def test_a_reason_given_in_words_is_shown_as_the_name_of_a_source_and_an_error_as_its_type():
    for reason, name in (("coinbase: silent for 16.2 s, last price 61803", "coinbase"), ("kalshi_hourly: a strike SENTINEL is missing", "kalshi_hourly"),
                         ("options input: not attached to this run", "options"), ("deribit: late", "options"), ("clock: stepped back", "clock"),
                         ("the machine's clock is 400 ms off", "clock"), ("SENTINEL: 0.61803", "other"), ("", "other"), (None, "other")):
        assert blind.source_of(reason) == name, reason
    for e, kind in ((series.SeriesFault("SENTINEL 0.61803"), blind.BlindFault), (guards.NotReleased("SENTINEL"), guards.NotReleased),
                    (permissions.NotPermitted("SENTINEL"), guards.NotReleased), (guards.DataNotGranted("SENTINEL"), guards.IsolationError),
                    (shadow.ShadowBlocked("SENTINEL"), shadow.ShadowBlocked), (KeyError("SENTINEL"), blind.BlindFault), (OSError(28, "SENTINEL"), blind.BlindFault),
                    (sqlite3.OperationalError("database or disk is full SENTINEL"), blind.BlindFault), (blind_log.SealError("SENTINEL"), blind.BlindFault)):
        for ended in (True, False):                              # whether the process's last record, which has the error's own words, is on the disk
            out = blind.closed(e, SimpleNamespace(ended=ended))
            assert type(out) is kind and "SENTINEL" not in str(out) and type(e).__name__ in str(out) and out.__cause__ is None and out.__context__ is None
            own = isinstance(e, (OSError, sqlite3.Error, blind_log.SealError))
            assert ("a file of its own could not be written" in str(out)) is own and ("df -h" in str(out)) is (own or not ended), (e, str(out))
            assert ("is in the sealed record only" in str(out)) is (ended and not own) and ("what it said is lost" in str(out)) is (not ended and not own)
            assert ("the end of its sealed log" in str(out).lower()) is not ended


# ------------------------------------------------------------------------------------------------ the sealed log by itself
@pytest.fixture
def log(tmp_path, keys):
    return lambda name="run-1", key=None: blind_log.SealedLog(str(tmp_path / f"{name}.sealed"), name, key or keys.public, lambda: 1_800_000_000_000)


def put(log, *kinds):
    for k in kinds:
        log.add(blind_log.pack(json.dumps({"kind": k, "n": log.count + 1}), {"kind": k}))


NO_END_BEFORE = ("a process began here, and the one before it recorded no end: it was stopped hard, or its last records are missing. What it had not "
                 "sealed yet is lost")


def problems(folder, keys, **kw):
    return but_for_the_count({n: why for n, _r, why in blind_log.read_log(str(folder), keys.private, **kw) if why is not None}, folder)


def test_every_record_has_the_same_size_and_one_too_large_says_so_only_inside(log, tmp_path, keys):
    import random
    s, noise = log(), random.Random(1).randbytes(2 * blind_log.FILE_BYTES).hex()
    put(s, "start")
    s.add(blind_log.pack(json.dumps({"kind": "market", "x": "y" * 50_000_000}), {"kind": "market"}))        # very large, and small once compressed
    s.add(blind_log.pack(json.dumps({"kind": "market", "x": noise}), {"kind": "market", "ticker": "T"}))
    put(s, "end")
    folder = tmp_path / "run-1.sealed"
    assert {os.stat(folder / n).st_size for n in os.listdir(folder)} == {blind_log.FILE_BYTES} and os.stat(folder).st_mode & 0o777 == 0o700
    assert {os.stat(folder / n).st_mode & 0o777 for n in os.listdir(folder)} == {0o600}
    got = list(blind_log.read_log(str(folder), keys.private))
    assert got[1][1]["x"] == "y" * 50_000_000 and got[1][2] is None
    assert got[2][2] == "too large for a file: only its size and digest were sealed" and got[2][1]["ticker"] == "T"
    text = json.dumps({"kind": "market", "x": noise}).encode()
    assert got[2][1]["too_large"]["bytes"] == len(text) and got[2][1]["too_large"]["sha256"] == hashlib.sha256(text).hexdigest()


def test_a_record_is_on_the_disk_before_it_has_its_name_and_its_name_before_it_counts(log, tmp_path, keys, monkeypatch):
    seen, fsync, folder, made = [], os.fsync, tmp_path / "run-1.sealed", []

    def flush(fd):
        seen.append((os.path.basename(os.readlink(f"/proc/self/fd/{fd}")), sorted(os.listdir(folder)), made[0].count if made else None))
        fsync(fd)
    monkeypatch.setattr(os, "fsync", flush)
    made.append(log())
    put(made[0], "start", "end")
    assert seen == [(tmp_path.name, [], None), ("next.tmp", ["next.tmp"], 0), ("run-1.sealed", ["000001.sealed"], 1),
                    ("next.tmp", ["000001.sealed", "next.tmp"], 1), ("run-1.sealed", ["000001.sealed", "000002.sealed"], 2)]
    heads = [json.loads((folder / f"00000{n}.sealed").read_bytes()[:blind_log.HEADER_BYTES]) for n in (1, 2)]
    assert heads[0]["ephemeral"] != heads[1]["ephemeral"]        # a key of its own for each record
    assert set(heads[0]) == {"form", "run_id", "number", "written_at_s", "key_sha256", "ephemeral", "previous"}         # all that is in the clear
    assert heads[0]["written_at_s"] == 1_800_000_000             # a whole second: the exact one is inside

    def full(fd):
        raise OSError(errno.ENOSPC, "No space left on device", str(folder))
    monkeypatch.setattr(os, "fsync", full)
    with pytest.raises(blind_log.SealError, match=r"^a sealed record could not be written \(OSError\)$"):           # the kind of error, and no path
        put(made[0], "late")
    assert sorted(os.listdir(folder)) == ["000001.sealed", "000002.sealed"] and made[0].count == 2                  # nothing half written stays

    def the_folder_fails(fd):                                    # the record is whole and has its name; whether the name would outlast a power cut is not known
        if os.path.isdir(f"/proc/self/fd/{fd}"):
            raise OSError(errno.EIO, "Input/output error", str(folder))
        fsync(fd)
    monkeypatch.setattr(os, "fsync", the_folder_fails)
    with pytest.raises(blind_log.SealError, match=r"^a sealed record could not be written \(OSError\)$"):
        put(made[0], "market")
    assert sorted(os.listdir(folder))[-1] == "000003.sealed" and made[0].count == 3                                # so it counts, and the next one does not meet its name
    monkeypatch.setattr(os, "fsync", fsync)
    put(made[0], "end")
    assert [r and (r["kind"], r["n"]) for _n, r, _why in blind_log.read_log(str(folder), keys.private)] == [("start", 1), ("end", 2), ("market", 3), ("end", 4), None]


def test_a_record_whose_folder_cannot_be_flushed_ends_the_run_and_is_sealed_once(server, keys, monkeypatch):
    """It has its name by then, and counts. The process ends over it, and its end record follows: not the same market once more."""
    s, real, fails = server(), blind_log._flush, []

    def flush(folder):
        if fails and folder.endswith(".sealed"):
            fails.clear()
            raise OSError(errno.EIO, "Input/output error", folder)
        return real(folder)
    monkeypatch.setattr(blind_log, "_flush", flush)
    assert s.run(A_WHOLE_ONE, each=at(END_OF_ONE - 30, lambda: fails.append(1))) == 3 and "a file of its own could not be written" in s.seen[-1][3]
    got = s.records(keys)
    assert [(r["kind"], r.get("cut_short")) for r in got] == [("start", None), ("market", False), *[("market", True)] * 3, ("end", None)]      # (three more were followed)
    assert len({r["ticker"] for r in got[1:-1]}) == 4 and len(got[1]["seconds"]) > 100 and got[-1]["failure"][0] == "SealError"


def test_a_wrong_key_and_an_altered_missing_moved_or_foreign_record_are_each_named(log, tmp_path, keys):
    from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey
    other = X25519PrivateKey.generate()
    put(log(), "start", "market", "market", "end")
    folder = tmp_path / "run-1.sealed"
    whole = {n: (folder / n).read_bytes() for n in sorted(os.listdir(folder))}
    assert sorted(whole) == [f"00000{i}.sealed" for i in range(1, 5)] and problems(folder, keys) == {}

    def back():
        for n in os.listdir(folder):
            os.unlink(folder / n)
        for n, data in whole.items():
            (folder / n).write_bytes(data)
    wrong = SimpleNamespace(private=other.private_bytes_raw().hex())
    assert set(problems(folder, wrong)) == {*whole, "the end of the log"} and "sealed to another key" in problems(folder, wrong)["000001.sealed"]
    for where in (100, blind_log.HEADER_BYTES - 5, blind_log.HEADER_BYTES + 5, blind_log.FILE_BYTES - 1):       # the header, its padding, the body, the tag
        data = bytearray(whole["000002.sealed"])
        data[where] ^= 1
        (folder / "000002.sealed").write_bytes(bytes(data))
        why = problems(folder, keys)
        assert set(why) == {"000002.sealed", "000003.sealed"} and "altered" in why["000002.sealed"], (where, why)
        assert why["000003.sealed"] == "it does not follow the record before it"
        back()
    (folder / "000002.sealed").write_bytes(whole["000002.sealed"][:-1])
    assert "bytes long" in problems(folder, keys)["000002.sealed"]
    back()
    os.unlink(folder / "000002.sealed")
    assert problems(folder, keys) == {"000002.sealed": "missing", "000003.sealed": "it does not follow the record before it"}
    back()
    (folder / "000002.sealed").write_bytes(whole["000003.sealed"])
    (folder / "000003.sealed").write_bytes(whole["000002.sealed"])
    why = problems(folder, keys)
    assert why["000002.sealed"].startswith("out of its place: it was sealed as record 3") and why["000003.sealed"].startswith("out of its place: it was sealed as record 2")
    back()
    os.unlink(folder / "000004.sealed")                          # the last one: the chain cannot show it, the missing end record does
    assert problems(folder, keys) == {"the end of the log": "the last record is no end record: the process was stopped hard, or what came after is missing"}
    back()
    put(log("run-2"), "start", "end")
    (folder / "000002.sealed").write_bytes((tmp_path / "run-2.sealed" / "000002.sealed").read_bytes())
    assert "of another run" in problems(folder, keys)["000002.sealed"]
    back()
    (folder / "next.tmp").write_bytes(b"x")
    assert problems(folder, keys) == {"next.tmp": "not a record of this log"}
    assert set(problems(folder, keys, run_id="run-9")) == {"next.tmp", *whole}


def test_what_is_lost_between_two_processes_is_named_where_the_second_began(log, tmp_path, keys):
    """A machine that lost its last seconds (a power cut, a copy put back) goes on in the same log. Nobody can say what was in
    them, and whoever opens it is told that they were there."""
    def began(s, **before):
        s.add(blind_log.pack(json.dumps({"kind": "start", "records_before": before}), {}))

    folder = tmp_path / "run-1.sealed"
    s = log()
    began(s, counted=None, found=0)
    put(s, "market", "end")
    began(s, counted=3, found=3)                                 # one process after the other, each to its end: nothing wrong
    put(s, "end")
    assert problems(folder, keys) == {}
    for n in (4, 5):                                             # the second process's files are gone, and the last status still counts five
        os.unlink(folder / f"00000{n}.sealed")
    s = log()
    began(s, counted=5, found=3)
    put(s, "end")
    assert problems(folder, keys) == {"000004.sealed": "the run had sealed 5 records before this process began, and 3 were here"}
    os.unlink(folder / "000005.sealed")
    os.unlink(folder / "000004.sealed")
    os.unlink(folder / "000003.sealed")                          # the first one's end as well
    s = log()
    began(s, counted=5, found=2)
    put(s, "end", "market")                                      # and a record after the end, which no process writes
    assert problems(folder, keys) == {"000003.sealed": f"the run had sealed 5 records before this process began, and 2 were here; {NO_END_BEFORE}",
                                      "000005.sealed": "no process had begun here: a beginning is missing",
                                      "the end of the log": "the last record is no end record: the process was stopped hard, or what came after is missing"}
    # The same loss when nobody began again after it: the log ends well, two records early. Only its last number tells.
    t = log("run-8")
    began(t, counted=None, found=0)
    put(t, "market", "end")
    began(t, counted=3, found=3)
    put(t, "end")
    for n in (4, 5):
        os.unlink(tmp_path / "run-8.sealed" / f"00000{n}.sealed")
    *_, (where, record, said) = blind_log.read_log(t.folder, keys.private)
    assert problems(t.folder, keys) == {} and (where, record) == ("the end of the log", None)
    assert said == "The last record here is number 3: compare it with `records_sealed`, as `kt shadow status` gave it when the run was over"
    for before in ([5], 5, "5", {"counted": "5"}, {}, None):     # of someone else's making: read without a fault
        t = log(f"run-9{len(str(before))}")
        began(t) if before is None else t.add(blind_log.pack(json.dumps({"kind": "start", "records_before": before}), {}))
        put(t, "end")
        assert problems(t.folder, keys) == {}


def test_each_process_records_what_its_run_had_sealed_before_it(tmp_path, keys):
    """As the run's last status counted it, and as the folder holds it. Another run's status says nothing of this one."""
    permit, status = SimpleNamespace(run_id="run-1", phase="observe", blind=True, seal_key=keys.public, start_ts=0, end_ts=1), tmp_path / "status.json"

    def process():
        s = blind.Sealer(str(tmp_path), permit, lambda: 0)
        s.start()
        return s.before
    assert process() == {"counted": None, "found": 0}
    for i, left in enumerate(("", "[]", '{"run_id": "run-1"}', '{"run_id": "run-2", "records_sealed": 7}', '{"run_id": "run-1", "records_sealed": 7}'), 1):
        status.write_text(left)
        assert process() == {"counted": 7 if i == 5 else None, "found": i}, left
    got = [r["records_before"] for _n, r, _why in blind_log.read_log(str(tmp_path / "run-1.sealed"), keys.private) if r is not None]
    assert got == [{"counted": None, "found": i} for i in range(5)] + [{"counted": 7, "found": 5}]


def test_a_long_run_of_missing_records_is_one_line_and_an_unreadable_one_stops_nothing(log, tmp_path, keys, monkeypatch):
    folder = tmp_path / "run-1.sealed"
    put(log(), "start", *["market"] * 6, "end")
    for n in (3, 4, 5):
        os.unlink(folder / f"00000{n}.sealed")
    assert problems(folder, keys) == {"000003.sealed to 000005.sealed": "missing", "000006.sealed": "it does not follow the record before it"}
    os.rename(folder / "000008.sealed", folder / "900000.sealed")
    os.unlink(folder / "000002.sealed")
    os.mkdir(folder / "000002.sealed")
    others = ("000000.sealed", "\u0660\u0660\u0660\u0660\u0660\u0667.sealed", "0000007.sealed")           # none is a record's name: 7 in digits of another script
    for name in others:
        (folder / name).write_bytes(b"x")
    got = problems(folder, keys)
    assert got == {**dict.fromkeys(others, "not a record of this log"),
                   "000002.sealed": "cannot be read (IsADirectoryError)", "000003.sealed to 000005.sealed": "missing",
                   "000006.sealed": "it does not follow the record before it", "000008.sealed to 899999.sealed": "missing",
                   "900000.sealed": "out of its place: it was sealed as record 8; it does not follow the record before it"}


def test_what_someone_else_sealed_to_the_same_key_is_named_and_not_trusted(log, tmp_path, keys, monkeypatch):
    """Whoever knows the public key can seal: such a file opens, and is told by what is in it."""
    folder = tmp_path / "run-1.sealed"
    s = log()
    nested, endless = zlib.compress(("[" * 1_000_000).encode(), 9), zlib.compress(b'{"x": "' + b"y" * (1 << 20) + b'"}', 6)
    monkeypatch.setattr(blind_log, "MOST_BYTES", 1 << 19)
    for packed in (b"not compressed at all", nested, endless, zlib.compress(b'{"kind": "start"}')[:-4], zlib.compress(b'{"kind": "start"}') + b"more",
                   *(blind_log.pack(text, {}) for text in ('[["kind", "end"]]', '[1, 2]', '5', '{"kind": '))):       # no record: lists, a number, half of one
        s.add(packed)
    got = problems(folder, keys)
    assert [got[f"00000{i}.sealed"].split(":")[0] for i in range(1, 10)] == ["altered or foreign"] * 9 and "the end of the log" in got, got


def test_it_goes_on_after_its_last_record_and_never_on_another_log(log, tmp_path, keys):
    from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey
    folder = tmp_path / "run-1.sealed"
    put(log(), "start", "market")
    (folder / blind_log.UNFINISHED).write_bytes(b"half of a record")        # of a process that was stopped while it wrote
    s = log()
    assert s.count == 2
    put(s, "start", "end")
    assert sorted(os.listdir(folder)) == [f"00000{i}.sealed" for i in range(1, 5)]
    assert problems(folder, keys) == {"000003.sealed": NO_END_BEFORE}       # the reader is told what was stopped, and nothing else is wrong
    raw = bytes.fromhex(keys.private)                            # a private key is as good in the form in which some programs write it
    unclamped = bytes([raw[0] | 7]) + raw[1:31] + bytes([raw[31] | 0x80])
    assert problems(folder, SimpleNamespace(private=unclamped.hex())) == {"000003.sealed": NO_END_BEFORE}
    with pytest.raises(blind_log.SealError, match="of another run or key"):
        log(key=X25519PrivateKey.generate().public_key().public_bytes_raw().hex())
    with pytest.raises(blind_log.SealError, match="of another run or key"):
        blind_log.SealedLog(str(folder), "run-2", keys.public, lambda: 0)
    last = (folder / "000004.sealed").read_bytes()
    (folder / "000004.sealed").write_bytes(last[:1000])
    with pytest.raises(blind_log.SealError, match="is not whole"):
        log()
    (folder / "000004.sealed").write_bytes(last)
    os.unlink(folder / "000002.sealed")
    with pytest.raises(blind_log.SealError, match="a gap in its numbers"):
        log()
    os.symlink(tmp_path / "elsewhere", folder / blind_log.UNFINISHED)      # nothing is ever written through a link, and no record is overwritten
    (folder / "000002.sealed").write_bytes(b"x")
    s = log()
    s._write("000005.sealed", b"whole")
    assert not (tmp_path / "elsewhere").exists() and (folder / "000005.sealed").read_bytes() == b"whole"
    with pytest.raises(FileExistsError):
        s._write("000005.sealed", b"again")


# ------------------------------------------------------------------------------------------------ what is refused
def test_without_a_phase_or_a_key_to_seal_to_nothing_is_opened_or_asked(tmp_path, monkeypatch, capsys):
    """No key pair is needed for this one: it is what happens without one."""
    monkeypatch.setattr(cli, "_connect", lambda *a, **k: pytest.fail("a connection was attempted"))
    path, state = tmp_path / "c.toml", tmp_path / "state"

    def kt(setting, *words):
        path.write_text(f'state_dir = "{state}"\nartifacts_dir = "{tmp_path}"\n[production]\nread_enabled = true\n{setting}')
        code = cli.main(["--config", str(path), "shadow", *words])
        return code, capsys.readouterr().err
    a_key, until = '[blind]\nseal_public_key = "' + "ab" * 31 + '2b"\n', ("--until", "2027-06-14T22:00")
    for words in (("check", "--blind"), ("preview", "--blind", *until), ("check", "--blind", "--phase", "paper")):
        code, err = kt(a_key, *words)
        assert code == 2 and "ShadowBlocked: only an observe run can be blind" in err, err
    for setting, why in (("", "there is none"), ('[blind]\nseal_public_key = ""\n', "it is not 64 characters of 0-9 and a-f"),
                         ('[blind]\nseal_public_key = "' + "ab" * 32 + '"\n', "its last byte is 80 or more"),
                         ('[blind]\nseal_public_key = "' + "AB" * 32 + '"\n', "it is not 64 characters")):
        for words in (("check", "--blind", "--phase", "observe"), ("preview", "--blind", "--phase", "observe", *until)):
            code, err = kt(setting, *words)
            assert code == 2 and "needs a public key to seal to" in err and why in err and "Nothing was started" in err, err
    with monkeypatch.context() as mp:
        for name in [n for n in sys.modules if n.startswith("cryptography")]:
            mp.delitem(sys.modules, name)
        mp.setitem(sys.modules, "cryptography", None)
        code, err = kt(a_key, "preview", "--blind", "--phase", "observe", *until)
        assert code == 2 and "the `cryptography` package is not installed here" in err, err
    assert not os.path.exists(state / "control.db") and not os.path.exists(state / "shadow.db")
    for setting in ('[blind]\nseal_private_key = "SENTINEL"\n', "[blind]\nseal_public_key = 5\n", '[[blind]]\nseal_public_key = "SENTINEL"\n'):
        code, err = kt(setting, "status")
        assert code == 2 and "[blind] holds one setting, seal_public_key" in err and "SENTINEL" not in err, err


def test_a_point_that_gives_no_secret_is_not_a_usable_key():
    pytest.importorskip("cryptography")
    assert blind_log.key_problem("00" * 32) == "it is not a usable X25519 public key"       # all zero: every agreement with it is known to everyone


def test_the_key_of_the_preview_is_the_key_of_the_run(server, keys):
    s = server()
    shown = s.preview["blind"]
    assert shown["sealed_to"] == keys.public and shown["sealed_to_key_sha256"] == hashlib.sha256(bytes.fromhex(keys.public)).hexdigest()
    assert shown["visible_fields"] == list(blind.SHOWN) and "kalshi_hourly_candles" not in s.preview["sources_it_connects_to"]
    assert "A BLIND OBSERVATION ONLY" in s.seen[0][2] and s.preview["what_it_does"].startswith("BLIND OBSERVATION ONLY")
    other = "09" + "00" * 31                                     # a usable point, and not the one that was approved
    for key, why in ((other, "the configuration does not name the key this blind observation was approved with"), (None, "the configuration does not name the key")):
        s.configured(key)
        assert s.run(T0 + 30) == 2 and f"ShadowBlocked: {why}" in s.seen[-1][3] and s.world.sockets == []
    s.configured(keys.public)
    assert s.run(T0 + 30) == 0                                   # the key put back: the same authorization goes on
    s.configured(other)
    assert s.run(T0 + 60) == 2 and "the configuration does not name the key" in s.seen[-1][3]           # and after a restart the same
    s.configured(keys.public)
    assert s.run(T0 + 60) == 0
    # armed with another key than previewed: refused, and that authorization is as unused as before
    assert s.kt("disarm") == 0
    assert s.kt("shadow", "preview", "--phase", "observe", "--until", "2027-06-14T22:00", "--blind") == 0
    s.preview = json.JSONDecoder().raw_decode(s.seen[-1][2])[0]
    s.run_id = s.preview["run_id"]
    s.configured(other)
    assert s.arm() == 2 and "names another sealing key than this preview showed: preview again" in s.seen[-1][3]
    s.configured(None)
    exchange, s.world = s.world, None                            # refused before the exchange is connected to
    assert s.arm() == 2 and "needs a public key to seal to" in s.seen[-1][3]
    s.world = exchange
    s.configured(keys.public)
    assert s.arm() == 0


def test_blind_and_visible_permissions_open_nothing_of_each_other(server, keys):
    s = server()
    led = L.Ledger(s.control)
    with pytest.raises(permissions.NotPermitted, match="cannot stand beside"):
        s.boot.give(led, "paper")
    led.close()
    assert s.kt("shadow", "preview", "--phase", "observe", "--until", "2027-06-14T22:00") == 2 and "release:" in s.seen[-1][3]       # a visible one, under blind
    seen = server(blind_run=False)
    assert seen.kt("shadow", "preview", "--phase", "observe", "--until", "2027-06-14T22:00", "--blind") == 2 and "release:" in seen.seen[-1][3]


def test_no_other_way_leads_into_a_blind_run_or_out_of_one(server, keys, tmp_path, monkeypatch):
    """A blind authorization takes the blind path whole, or the run is refused before a source is opened: the run's own class,
    folder, approval and history are the observe run's, and a run handed the permission or the seal alone is none."""
    def armed(s):
        led = L.Ledger(os.path.join(s.state, "shadow.db"), readonly=True)
        try:
            return shadow.active(led)
        finally:
            led.close()

    def but(permit, **changed):
        return shadow.ShadowPermit(**{**{f: getattr(permit, f) for f in permit.__dataclass_fields__}, **changed})

    def live(permit, **kw):
        return series.live_run(permit=permit, control_path=s.control, shadow_ledger=None, artifacts_dir=s.art, state_dir=s.state, api=s.world, fees=None,
                               halt=Halt(s.vt), clock=s.vt, connect=s.world.connect, get=s.world.get, core=s.core(), **kw)
    s = server(blind_run=False)                                  # where visible paper is in force, half a blind authorization is no visible one
    for changed, why in ((dict(seal_key=keys.public), "only an observe run without the pilot's evaluator can be blind"),
                         (dict(blind=True), "sealed: .*blind observation"), (dict(blind=1), "sealed: .*blind observation")):
        with pytest.raises((shadow.ShadowBlocked, guards.NotReleased), match=why):
            live(but(armed(s), **changed))
    assert s.world.sockets == []
    s = server()
    permit = armed(s)
    assert permit.blind is True and permit.seal_key == keys.public and permit.evaluator is False
    from kalshi_trading.importer import REAL_MONEY
    for kw in (dict(run_class=series.SeriesRun), dict(run_kw={"label": "x"}), dict(folder="elsewhere"), dict(use=REAL_MONEY), dict(earliest_minute_s=T0 - 60)):
        with pytest.raises((shadow.ShadowBlocked, ValueError, guards.NotReleased)):
            live(permit, **kw)
    with pytest.raises(shadow.ShadowBlocked, match="evaluator"):
        live(permit, evaluator={"socket_path": "x", "publish_dir": "y"})
    for changed in (dict(seal_key=None), dict(blind=False), dict(evaluator=True), dict(blind=1),           # half a blind authorization,
                    dict(blind=False, seal_key=None)):                                                      # and one for a run in the clear
        with pytest.raises((shadow.ShadowBlocked, guards.NotReleased, ValueError)):
            live(but(permit, **changed))
    assert s.world.sockets == [] and not os.path.exists(s.sealed())
    plain = series.SeriesRun

    class InTheClear(plain):                                     # it is given the seal, and would keep its reports as any run does
        def __init__(self, **kw):
            super().__init__(**kw)
            self.sealer = None
    monkeypatch.setattr(series, "SeriesRun", InTheClear)
    with pytest.raises(shadow.ShadowBlocked, match="for a run that seals what it records, and for no other"):
        live(permit)
    monkeypatch.setattr(series, "SeriesRun", plain)
    assert s.world.sockets == [] == s.world.listings == s.world.coinbase_gets and os.listdir(s.sealed()) == []
    hub = series.live.RawHub(max_silence_ms=series.live.PILOT_SILENCE_MS)
    sealer = blind.Sealer(str(tmp_path / "alone"), permit, s.vt)
    for kw in (dict(permits=("blind",)), dict(permit=permit), dict(sealer=sealer), dict(permits=("blind",), sealer=sealer, sink=print),
               dict(permits=("blind",), sealer=sealer, label="x"), dict(permits=("blind",), sealer=sealer, detail=print)):
        with pytest.raises(shadow.ShadowBlocked, match="a blind observation"):
            series.SeriesRun(core=s.core(), view=None, hub=hub, clock=s.vt, series=series.roll.Series("SYN15M"), phase="observe", **kw)
    with pytest.raises(shadow.ShadowBlocked, match="only an observe run can be blind"):
        shadow.permits_for("paper", blind=True)
    with pytest.raises(shadow.ShadowBlocked, match="only an observe run can be blind"):
        shadow.permits_for("observe", evaluator=True, blind=True)
    control, led = L.Ledger(s.control), L.Ledger(os.path.join(s.state, "shadow.db"))
    made = led.db.execute("SELECT count(*) FROM authorizations").fetchone()[0]
    for key, why in ((None, "there is none"), ("AB" * 32, "it is not 64 characters")):                      # asked for without the command line's own check
        with pytest.raises(shadow.ShadowBlocked, match=f"needs a public key to seal to, .*: {why}"):
            shadow.preview(control, led, s.art, env="prod", account=s.world.account, end_ts=(T0 + 3600) * 1000, phase="observe", blind=True, seal_key=key)
    assert led.db.execute("SELECT count(*) FROM authorizations").fetchone()[0] == made
    control.close()
    led.close()


def test_a_visible_run_is_recorded_as_the_build_before_this_one_recorded_it(server):
    s = server(blind_run=False)
    led = L.Ledger(os.path.join(s.state, "shadow.db"), readonly=True)
    record = json.loads(led.get_meta("shadow_run"))
    led.close()
    assert "blind" not in record and "seal_key" not in record
    assert "blind" not in s.preview and "blind" not in json.loads(s.seen[1][2])
