"""31T: the exchange's own records of Stage B's one order, kept in Stage B's record, and the proof checked with them later.

The attempt is made by the EXACT candidate 6db626c, which the owner may install and run Stage B on before this commit: its
own `src`, `tests` and `deploy`, taken from this clone with `git archive`, run in a process of its own, on a disposable
server with its own strict stand-in exchange (nothing leaves the process, every key is made up). What that process left, the
sender's whole state folder and the stand-in's orders, fills and settlements, is then read by this commit's code in the three
orders an update can come in: before the market settles, after it with the candidate's own recheck, and after the
settlement has left the exchange's list. What the exchange would not serve any more is never made up here.

The acceptance of the archive in a settlement's place is OFF (`stage_b_evidence.ARCHIVE_ACCEPTED`). The cases that show what it
would do are marked with `accepted` and switch it on inside the test alone."""
import gc
import json
import os
import shutil
import signal
import sqlite3
import subprocess
import sys
import time
from decimal import Decimal as D
from pathlib import Path

import pytest

from strict_kalshi import ABSENT, StrictKalshi
from test_prodcheck_review import DATA, EXEC, EXEC_NAME, Host
from kalshi_trading import cli, kalshi_client as kc, keyscope, ledger as L, stage_b_evidence as ev, stage_b_record as sbr
from kalshi_trading.exchange import ExchangeError, RateLimited
from kalshi_trading.modes import prodcheck, stage_b_recovery as rec

ROOT = Path(__file__).resolve().parents[1]
BASE = "6db626cb136a2dd05a74ae477dcc516fe916ba88"      # the 30T candidate
T = "KXHIGHNY-27JAN01-T50"                             # the stand-in's unrelated market

COMMON = r'''
import gc, json, os, shutil, sys
from pathlib import Path
old, out = Path(sys.argv[1]).resolve(), Path(sys.argv[2])
import kalshi_trading
assert old in Path(kalshi_trading.__file__).resolve().parents, "not the candidate's own code"
from decimal import Decimal as D
'''
# What the candidate does on its own: the attempt, and the recheck the owner runs once the market has settled.
MAKE = COMMON + r'''
import pytest
from test_prodcheck_review import Host


def made(name, *, asks=((D("0.10"), D("5")),), count="1", settled=None, view=None):
    mp = pytest.MonkeyPatch()
    (out / name / "host").mkdir(parents=True)
    h = Host(out / name / "host", mp)
    k = h.k
    k.asks[h.T] = list(asks)
    h.switch(True); h.on(); h.stops(False)
    rc, p = h.preview_now("0.15", count=count)
    assert rc == 0, p
    rc, text, err = h.execute("kt-exec", p["approval_phrase"])
    h.stops(True); h.off(); h.switch(False)
    said = [("execute", rc, text + err)]
    if settled:
        k.settled[h.T] = settled
        k.view = view
        rc, text, err = h.run("kt-exec", "prodcheck", "recheck")
        said.append(("recheck", rc, text + err))
    gc.collect()
    shutil.copytree(h.new_dir, out / name / "sender")
    shutil.copy(h.pointer, out / name / "pointer.json")
    (out / name / "venue.json").write_text(json.dumps(dict(orders=k.orders, fills=k.fills, settled=k.settled, said=said), default=str))
    mp.undo()
    shutil.rmtree(out / name / "host")


def without(*fields):
    return lambda route, rows: [{a: b for a, b in r.items() if a not in fields} for r in rows] if route == "/portfolio/settlements" else rows


made("open")
made("settled", settled="yes")
made("lost", settled="no")
made("partial", asks=((D("0.10"), D("1")), (D("0.12"), D("1"))), count="3", settled="yes")
made("no payout", settled="yes", view=without("revenue_dollars"))
made("no counts", settled="yes", view=without("yes_count_fp", "fee_cost"))
'''
# The candidate again, on a record this commit's code has written to (a rollback): its own recheck and status of it.
BACK = COMMON + r'''
import time
from strict_kalshi import ABSENT, StrictKalshi
from kalshi_trading import kalshi_client as kc, keyscope, ledger as L, stage_b_record as sbr
from kalshi_trading.modes import prodcheck, stage_b_recovery as rec
sbr.POINTER = str(out / "pointer.json")
v = json.loads((out / "venue.json").read_text())
k = StrictKalshi(lambda: int(time.time() * 1000))
k.orders, k.fills, k.settled = [dict(o) for o in v["orders"]], v["fills"], v["settled"]
sign = k.add_key("data-key-0001", name="kt-data", scopes=("read",), lock=ABSENT)
api = kc.KalshiClient("prod", "prod-key-" + keyscope.fingerprint("data-key-0001") + "-sub0", "data-key-0001", sign, transport=k)
led = L.Ledger(str(out / "sender" / "prodcheck.db"), writer=True)
r = rec.recheck(api, led, by="the candidate, after a rollback")
print(json.dumps(dict(verdict=r["verdict"], passed=prodcheck.stage_b_passed(led), proof=rec.proof_state(led)["proof"]["proven"], halted=led.halted())))
led.close()
'''


def _clone_has_base() -> bool:
    return subprocess.run(["git", "-C", str(ROOT), "cat-file", "-e", f"{BASE}^{{commit}}"], capture_output=True).returncode == 0


@pytest.fixture(scope="module")
def candidate(tmp_path_factory):
    """The candidate's own tree, unpacked: (run(driver source, folder) -> its output)."""
    if not _clone_has_base():
        assert not os.environ.get("CI"), "this clone has no history back to the candidate: CI fetches it (fetch-depth: 0)"
        pytest.skip("this clone has no history back to the candidate 6db626c")
    top = tmp_path_factory.mktemp("cand")
    old = top / "old"
    old.mkdir()
    arch = subprocess.run(["git", "-C", str(ROOT), "archive", "--format=tar", BASE, "src", "tests", "deploy", "config"], capture_output=True, check=True)
    subprocess.run(["tar", "-x", "-C", str(old)], input=arch.stdout, check=True)

    def run(source, folder):
        driver = top / "driver.py"
        driver.write_text(source)
        env = {k: v for k, v in os.environ.items() if not k.startswith(("KALSHI", "PYTEST"))}
        env["PYTHONPATH"] = os.pathsep.join([str(old / "src"), str(old / "tests")])
        r = subprocess.run([sys.executable, "-B", "-s", str(driver), str(old), str(folder)], cwd=str(old / "tests"), env=env,
                           capture_output=True, text=True, timeout=300)
        assert r.returncode == 0, r.stdout[-3000:] + r.stderr[-3000:]
        return r.stdout
    return run


@pytest.fixture(scope="module")
def made(candidate, tmp_path_factory):
    out = tmp_path_factory.mktemp("made")
    candidate(MAKE, out)
    return out


class After:
    """What the candidate left, in the hands of this commit's code: a copy of the sender's state folder with the pointer that
    names it as Stage B's record, and the stand-in exchange holding the same orders, fills and settlements."""

    def __init__(self, made, name, tmp_path, monkeypatch):
        self.dir = tmp_path / "sender"
        shutil.copytree(made / name / "sender", self.dir)
        pointer = dict(json.loads((made / name / "pointer.json").read_text()), authoritative=str(self.dir / "prodcheck.db"))
        (tmp_path / "pointer.json").write_text(json.dumps(pointer))
        monkeypatch.setattr(sbr, "POINTER", str(tmp_path / "pointer.json"))
        self.venue = json.loads((made / name / "venue.json").read_text())
        self.k = StrictKalshi(lambda: int(time.time() * 1000))
        self.k.orders, self.k.fills, self.k.settled = self.venue["orders"], self.venue["fills"], self.venue["settled"]
        for o in self.k.orders:
            o["sub"] = None if o["sub"] is None else int(o["sub"])
        self.k.add_key(EXEC, name=EXEC_NAME, scopes=("read", "write::trade"), lock=0)
        self.use(DATA)
        self.led = L.Ledger(str(self.dir / "prodcheck.db"), writer=True)

    def use(self, kid):
        sign = self.k.add_key(kid, name="kt-data", scopes=("read",), lock=ABSENT)
        self.api = kc.KalshiClient("prod", f"prod-key-{keyscope.fingerprint(DATA)}-sub0", kid, sign, transport=self.k)

    def said(self, what):
        return next((rc, text) for name, rc, text in self.venue["said"] if name == what)

    def settle(self, result="yes"):
        self.k.settled[T] = result

    def months_later(self, where="archive"):
        """The order and its fills are in the archive, and the market with its settled position too; its settlement is nowhere."""
        for o in self.k.orders:
            self.k.archived[o["order_id"]] = "archive"
        if T in self.k.settled:
            self.k.handed_off[T] = where
            self.k.cutoffs["market_positions_last_updated_ts"] = "2030-02-01T00:00:00Z"

    def check(self, **kw):
        n = len(self.k.log)
        r = rec.recheck(self.api, self.led, by="test", **kw)
        self.asked = [(path, q.get("settlement_status")) for _k, method, path, q, _b, _s in self.k.log[n:]]
        assert all(method == "GET" and kid == self.api.key_id for kid, method, *_ in self.k.log[n:]), "only reads, with the data key"
        return r

    def kept(self):
        return {x["item"]: x["kept"] for x in ev.held(self.led, rec._proven(self.led)[1])}

    def pilot(self):
        """What the BTC pilot's preview and arm would be told."""
        self.led.close()
        try:
            return prodcheck.recheck_before_pilot(self.api, str(self.dir), moment="preview")["verdict"]
        except prodcheck.CheckRefused as e:
            return str(e)
        finally:
            self.led = L.Ledger(str(self.dir / "prodcheck.db"), writer=True)


@pytest.fixture
def after(made, tmp_path, monkeypatch):
    opened = []

    def make(name):
        w = After(made, name, tmp_path / f"{len(opened)}", monkeypatch)
        opened.append(w)
        return w
    yield make
    for w in opened:
        w.led.close()


@pytest.fixture
def accepted(monkeypatch):
    """A TEST'S HYPOTHESIS, not the build: the archive is accepted in a settlement's place."""
    monkeypatch.setattr(ev, "ARCHIVE_ACCEPTED", True)


def test_the_archive_is_not_accepted_in_this_build():
    """Changed only by a reviewed commit, after the owner has authorized it on evidence from the exchange itself."""
    assert ev.ARCHIVE_ACCEPTED is False
    src = (ROOT / "src/kalshi_trading").rglob("*.py")
    assert [p.name for p in src if "ARCHIVE_ACCEPTED =" in p.read_text()] == ["stage_b_evidence.py"]


# ------------------------------------------------------------------------------------- what the candidate itself keeps
def test_what_the_candidate_keeps_of_a_settled_fill_and_what_it_cannot(after):
    """Its one recheck after the settlement stores the exchange's whole settlement row; of the position, only the count."""
    w = after("settled")
    assert [rc for _n, rc, _t in w.venue["said"]] == [0, 0]
    row = ev.settlement_row(w.led, T)
    assert row == w.k._settlement(w.k.keys[DATA], 0, T, "yes") and {*ev.SETTLEMENT_STATES, "settled_time", "event_ticker"} <= set(row)
    assert w.kept() == {"order": False, "fill": True, "position": False, "settlement": True, "settled position": False, "market": False}
    assert set(rec.proof(w.led)) == {"proven", "intent_id", "order_id", "ticker", "position", "filled", "cost", "fee", "ts"}
    assert json.loads(w.led.fills()[0]["raw"])["fill_id"] == w.k.fills[0]["fill_id"]
    assert after("open").kept()["settlement"] is False              # not rechecked since it settled: it has nothing of it


def test_a_settlement_the_candidate_cannot_read_is_not_stored_by_it_and_is_stored_by_this_build(after):
    """Without its payout the candidate says INCOMPLETE and stores nothing: the row must still be listed when this build reads.
    This build stores the row as it came, and does not call the settlement kept: it does not say what was paid."""
    w = after("no payout")
    assert w.said("recheck")[0] == 1 and "INCOMPLETE" in w.said("recheck")[1] and not w.kept()["settlement"]
    w.k.view = lambda route, rows: [{a: b for a, b in r.items() if a != "revenue_dollars"} for r in rows] if route == "/portfolio/settlements" else rows
    r = w.check()
    assert r["verdict"] == "incomplete" and not w.kept()["settlement"] and "revenue_dollars" not in ev.settlement_row(w.led, T)
    assert [x["lacks"] for x in r["kept"] if x["item"] == "settlement"] == [["revenue_dollars"]]
    w.k.view = None                                                 # a later reading has it: that one is used
    assert w.check()["verdict"] == "valid" and w.kept()["settlement"] and ev.settlement_row(w.led, T)["revenue_dollars"] == "1.0000"
    assert len(ev.entries(w.led, ev.SETTLEMENT)) == 2


def test_missing_counts_and_fees_pass_the_candidate_and_not_this_build(after):
    w = after("no counts")
    assert w.said("recheck")[0] == 0 and "VALID" in w.said("recheck")[1]        # it looks at the result and the payout only
    w.months_later()
    r = w.check()
    assert r["verdict"] == "incomplete" and "does not state yes_count_fp, fee_cost" in r["incomplete"][0]
    w = after("no counts")                                          # the same record, while the list still shows all of it
    assert w.check()["verdict"] == "valid" and ev.settlement_row(w.led, T)["yes_count_fp"] == "1.00"


# ------------------------------------------------------------------------------------------ the three orders of an update
ALL = {"order": True, "fill": True, "position": True, "settlement": True, "settled position": True, "market": True}


@pytest.mark.parametrize("result", ["yes", "no"])
def test_updated_before_the_market_settles_everything_is_kept(after, result):
    w = after("open")
    r = w.check()
    assert r["verdict"] == "valid" and w.kept() == dict(ALL, settlement=False, market=False, **{"settled position": False})
    w.settle(result)
    r = w.check()
    assert r["verdict"] == "valid" and w.kept() == ALL and r["kept_now"] == 3 and "could_not_be_kept" not in r
    for e in ev.entries(w.led):                                     # whole, as served, with where and when it was read
        assert e["sha256"] == ev._sha(e["record"]) and e["path"].startswith("GET /") and 0 <= w.led.now() - e["read_ms"] < 120_000 and e["by"] == "test"
    again = w.check()                                               # asked for each time: what is shown first may not be the last word
    assert again["kept_now"] == 0 and again["kept_fingerprint"] == r["kept_fingerprint"] and ("/portfolio/positions", "settled") in w.asked
    w.months_later()
    late = w.check()
    assert late["verdict"] == "incomplete" and late["archive"]["agrees"] and [x["state"] for x in late["archive"]["lines"]] == ["agrees"] * 5
    assert late["incomplete"] == [f"the settlement of {T} is not in the settlement list now. This record kept it ({result}, "
                                  f"{'1.0000' if result == 'yes' else '0.0000'}), which is what the proof stands on. The archive agrees with it on every "
                                  "figure compared, and is not accepted in its place"]
    assert prodcheck.stage_b_passed(w.led) and "is incomplete: the settlement of" in w.pilot()      # nothing is undone; the pilot is refused


def test_updated_after_the_settlement_with_the_candidates_own_recheck(after):
    """What the candidate kept is what this build needs: still listed, or already gone."""
    w = after("settled")
    assert w.check()["verdict"] == "valid" and w.kept() == dict(ALL, position=False)
    w = after("settled")
    w.months_later()
    r = w.check()
    assert r["verdict"] == "incomplete" and r["archive"]["agrees"] and "not accepted in its place" in w.pilot()
    assert ("/historical/positions", None) in w.asked and ("/historical/cutoff", None) in w.asked


def test_updated_after_the_settlement_left_the_list_unseen_it_stays_unproven_for_good(after, accepted):
    """The candidate was not asked while it was listed. Nothing stands in for it, the archive accepted or not."""
    w = after("open")
    w.settle()
    w.months_later()
    r = w.check()
    assert r["verdict"] == "incomplete" and not w.kept()["settlement"] and "archive" not in r
    assert "its settlement is not listed yet, or it has left the list before this record could keep it" in r["incomplete"][0]
    assert ev.entries(w.led, ev.MARKET)[0]["record"]["result"] == "yes" and "is incomplete" in w.pilot()


@pytest.mark.parametrize("name", ["settled", "partial", "lost"])
def test_if_the_archive_were_accepted_the_kept_settlement_and_the_archive_together_would_do(after, accepted, name):
    w = after(name)
    before = rec.recheck(w.api, w.led, by="test", extra=False)
    w.months_later()
    r = w.check()
    assert before["verdict"] == r["verdict"] == "valid" and r["evidence_digest"] == before["evidence_digest"] and w.pilot() == "valid"


def test_a_partial_fill_at_two_prices_is_held_whole(after):
    w = after("partial")
    i = w.led.intents()[0]
    assert (i["status"], D(i["filled_count"]), D(i["actual_cost"])) == (L.PARTIAL, 2, D("0.22")) and w.check()["verdict"] == "valid"
    assert len(ev.entries(w.led, ev.FILL)) == 2 == len(w.led.fills())


def test_of_several_readings_of_the_settlement_the_fullest_is_used_and_of_equals_the_last(after):
    w = after("settled")
    full = ev.settlement_row(w.led, T)
    readings = [{k: v for k, v in full.items() if k != "fee_cost"}, dict(full, settled_time="2030-01-01T00:21:00Z"), {"ticker": T, "market_result": "yes"}]
    with w.led.tx():
        for r in readings:
            w.led.journal(ev.KIND, dict(v=1, what=ev.SETTLEMENT, tier="live", path="", query={}, read_ms=w.led.now(), by="test", sha256=ev._sha(r), record=r))
    assert ev.settlement_row(w.led, T) == readings[1]


# ------------------------------------------------------------------------- the day it settles, when something else goes wrong
LISTS = ("/portfolio/orders", "/historical/orders", "/portfolio/fills", "/historical/fills")


@pytest.mark.parametrize("path", LISTS)
def test_a_list_that_fails_on_the_day_does_not_cost_the_settlement(after, path):
    """Nothing is concluded, and the one record that is archived nowhere is kept all the same. (The candidate stops at the
    failed list and never asks for it.)"""
    w = after("open")
    w.settle()
    w.k.faults[("*", "GET", path)] = 503
    r = w.check()
    assert r["verdict"] == "incomplete" and "could not be read in full" in r["incomplete"][0] and not w.led.halted()
    assert {k: w.kept()[k] for k in ("settlement", "settled position", "market")} == {"settlement": True, "settled position": True, "market": True}
    w.months_later()
    w.k.faults.clear()
    assert w.check()["archive"]["agrees"]


@pytest.mark.parametrize("path", LISTS)
def test_after_a_refusal_for_the_rate_limit_nothing_more_is_asked_and_the_owner_is_told(after, path):
    w = after("open")
    w.settle()
    w.k.faults[("*", "GET", path)] = 429
    r = w.check()
    assert r["verdict"] == "incomplete" and w.asked[-1][0] == path and not w.kept()["settlement"]
    assert len(r["could_not_be_kept"]) == 1 and "refused a request for its rate limit" in r["could_not_be_kept"][0] and "Run this again" in r["could_not_be_kept"][0]
    w.k.faults.clear()
    assert w.check()["verdict"] == "valid" and w.kept() == dict(ALL, position=False)     # never read while the market was open


AFTER = ("/portfolio/positions", f"/markets/{T}")          # the settled position, then the market's own record


@pytest.mark.parametrize("path, unread", [(AFTER[0], ["settled position", "market"]), (AFTER[1], ["market"])])
def test_a_refusal_for_the_rate_limit_after_the_settlement_ends_the_asking_too(after, path, unread):
    """The proof needs neither record, so the verdict stands; what was not read is named, and is read at the next check."""
    w = after("open")
    w.settle()
    w.k.faults[("*", "GET", path)] = 429
    r = w.check()
    assert r["verdict"] == "valid" and w.asked[-1][0] == path and w.kept()["settlement"]
    assert [x.split(":")[0] for x in r["could_not_be_kept"]] == [f"the {x} record" for x in unread]
    assert all("not read, because the exchange refused a request for its rate limit" in x for x in r["could_not_be_kept"])
    w.k.faults.clear()
    assert w.check()["verdict"] == "valid" and w.kept()["settled position"] and w.kept()["market"]


@pytest.mark.parametrize("path", ["/portfolio/positions", "/historical/positions", f"/markets/{T}", f"/historical/markets/{T}", "/historical/cutoff"])
def test_a_refusal_for_the_rate_limit_ends_the_comparison_with_the_archive(after, path):
    """Weeks later, the settlement listed no more: every figure that is left is a missing one, and none is asked for."""
    w = after("open")
    w.settle()
    assert w.check()["verdict"] == "valid"
    w.months_later()
    assert w.check()["verdict"] == "incomplete"
    whole = [x[0] for x in w.asked]
    assert path in whole
    w.k.faults[("*", "GET", path)] = 429
    r = w.check()
    assert r["verdict"] == "incomplete" and w.asked[-1][0] == path and len(w.asked) <= len(whole) and not r["archive"]["agrees"] and not w.led.halted()
    left = [x for x in r["archive"]["lines"] if "not read, because the exchange refused a request for its rate limit" in x["say"]]
    assert bool(left) is (path != whole[-1])


KEY = "The exchange refuses this key there: find out today why (your API keys page), then run this again"


@pytest.mark.parametrize("orders_fail", [False, True])
@pytest.mark.parametrize("fault,say,then", [(503, "the settlement: ExchangeError", "Run this again in a minute"), (401, "the settlement: ExchangeError", KEY),
                                            (403, "the settlement: ExchangeError", KEY),
                                            (429, "the settlement: not read, because the exchange refused", "Run this again in a minute")])
def test_a_settlement_that_cannot_be_read_is_named_as_still_to_be_kept(after, fault, say, then, orders_fail):
    """Also when everything else was read: this line is what tells the owner to come back the same day, or to see to the key first."""
    w = after("open")
    w.settle()
    if orders_fail:
        w.k.faults[("*", "GET", "/portfolio/orders")] = 503          # then it is asked for by itself
    w.k.faults[("*", "GET", "/portfolio/settlements")] = fault
    r = w.check()
    assert r["verdict"] == "incomplete" and len(r["could_not_be_kept"]) == 1 and r["could_not_be_kept"][0].startswith(say)
    assert then in r["could_not_be_kept"][0] and r["could_not_be_kept"][0].endswith("once the exchange lists the settlement no more, nothing can stand in for it")
    assert [x[0] for x in w.asked].count("/portfolio/settlements") == 1 and w.asked[-1][0] == "/portfolio/settlements" and not w.kept()["settlement"]


@pytest.mark.parametrize("change, lacks", [(dict(revenue_dollars=""), "revenue_dollars"), (dict(revenue_dollars="abc"), "revenue_dollars"),
                                           (dict(revenue_dollars="NaN"), "revenue_dollars"), (dict(market_result=""), "market_result"),
                                           (dict(market_result="maybe"), "market_result")])
def test_a_settlement_whose_words_cannot_be_used_is_not_called_kept_and_takes_nothing_from_a_whole_one(after, change, lacks):
    """The owner stops once the line says `kept`, and that day may be the only one on which the settlement can be read."""
    w = after("open")
    w.settle()
    damaged = lambda route, rows: [dict(r, **change) for r in rows] if route == "/portfolio/settlements" else rows  # noqa: E731
    w.k.view = damaged
    r = w.check()
    assert r["verdict"] in ("incomplete", "invalid") and not w.kept()["settlement"] and [x["lacks"] for x in r["kept"] if x["item"] == "settlement"] == [[lacks]]
    w = after("open")                                                # day one whole, and a damaged reading after it
    w.settle()
    assert w.check()["verdict"] == "valid"
    good = ev.settlement_row(w.led, T)
    w.k.view = damaged
    assert w.check()["verdict"] != "valid" and w.kept()["settlement"] and ev.settlement_row(w.led, T) == good


def other(rows):
    """Another settlement of the same market beside the one that is right."""
    return [dict(r, market_result="no", revenue_dollars="0.0000") for r in rows]


SEVERAL = "its list showed more than one settlement of this market, and they do not say the same, or another reading says otherwise"


@pytest.mark.parametrize("first", ["right", "wrong"])
def test_two_settlements_that_do_not_say_the_same_are_neither_kept_nor_judged(after, first):
    """Which of them is right nobody can say here. Weeks later neither stands for the settlement: no verdict against a correct proof."""
    w = after("open")
    w.settle()
    w.k.view = lambda route, rows: rows if route != "/portfolio/settlements" else rows + other(rows) if first == "right" else other(rows) + rows
    r = w.check()
    assert r["verdict"] == "incomplete" and not w.kept()["settlement"] and ev.settlement_kept(w.led, T) == (None, True)
    assert [x["why"] for x in r["kept"] if x["item"] == "settlement"] == [SEVERAL]
    stored = len(ev.entries(w.led))
    assert w.check()["verdict"] == "incomplete" and len(ev.entries(w.led)) == stored       # the same reading is stored once
    w.k.view = None
    w.months_later()
    r = w.check()
    assert r["verdict"] == "incomplete" and "none of them counts" in r["incomplete"][0] and not w.led.halted() and prodcheck.stage_b_passed(w.led)


def test_two_settlements_alike_that_say_something_else_replace_none_that_was_kept(after):
    """A market listed twice is no answer, whatever it says: a proof that was right is not lost to it for good. Weeks later, listed
    no more, nothing counts; listed again as it was first, all is as before; and one that says the other thing alone contradicts."""
    w = after("open")
    w.settle("yes")
    assert w.check()["verdict"] == "valid"
    w.k.view = lambda route, rows: other(rows) * 2 if route == "/portfolio/settlements" else rows
    r = w.check()
    assert r["verdict"] == "incomplete" and ev.settlement_kept(w.led, T) == (None, True) and [x["why"] for x in r["kept"] if x["item"] == "settlement"] == [SEVERAL]
    w.k.view = None
    w.months_later()
    r = w.check()                                                    # (the market's own record says what the first day said)
    assert r["verdict"] == "incomplete" and "or another reading says otherwise: none of them counts" in r["incomplete"][0] and r["material"] == []
    assert "is incomplete: " in w.pilot() and not w.led.halted() and prodcheck.stage_b_passed(w.led)
    del w.k.handed_off[T]
    assert w.check()["verdict"] == "valid" and w.kept()["settlement"] and ev.settlement_kept(w.led, T)[0]["market_result"] == "yes"
    w.k.view = lambda route, rows: other(rows) if route == "/portfolio/settlements" else rows
    assert w.check()["verdict"] == "invalid" and w.led.halted()


def test_the_record_says_how_often_one_list_showed_the_very_same_row(after):
    """Stored once, with the number where it is not one. As often as before is the same reading; once alone is another one."""
    w, listed = after("open"), lambda: [(e.get("times"), "nth" in e) for e in ev.entries(w.led, ev.SETTLEMENT)]
    w.settle("yes")
    for n, stored in ((1, [None]), (2, [None, 2]), (2, [None, 2]), (3, [None, 2, 3]), (1, [None, 2, 3, None]), (1, [None, 2, 3, None])):
        w.k.view = lambda route, rows, n=n: rows * n if route == "/portfolio/settlements" else rows
        assert w.check()["verdict"] == ("valid" if n == 1 else "incomplete")
        assert listed() == [(x, False) for x in stored]
    assert w.kept()["settlement"]


def test_two_settlements_alike_count_where_nothing_was_kept_before_or_it_said_the_same(after):
    w = after("open")
    w.settle("yes")
    w.k.view = lambda route, rows: other(rows) * 2 if route == "/portfolio/settlements" else rows
    w.check()
    assert ev.settlement_kept(w.led, T)[0]["market_result"] == "no" and w.led.settlements() == []
    w = after("open")
    w.settle("yes")
    assert w.check()["verdict"] == "valid"
    w.k.view = lambda route, rows: [*rows, *(dict(r, extra_field="x") for r in rows)] if route == "/portfolio/settlements" else rows
    w.check()
    assert ev.settlement_kept(w.led, T)[0]["market_result"] == "yes" and w.kept()["settlement"]
    w.k.view = lambda route, rows: [less("revenue_dollars")(r) for r in rows] * 2 if route == "/portfolio/settlements" else rows
    assert w.check()["verdict"] == "incomplete"                      # two that say nothing take nothing from it either
    assert ev.settlement_kept(w.led, T)[0]["market_result"] == "yes" and w.kept()["settlement"]


@pytest.mark.parametrize("order", [1, -1], ids=["the whole one first", "the whole one last"])
def test_two_settlements_of_which_one_does_not_say_how_the_market_ended_count_nowhere(after, order):
    """What the other one would have said nobody knows: it is no second voice for the first."""
    w = after("open")
    w.settle("yes")
    w.k.view = lambda route, rows: [*rows, *(less("revenue_dollars")(r) for r in rows)][::order] if route == "/portfolio/settlements" else rows
    assert w.check()["verdict"] == "incomplete" and ev.settlement_kept(w.led, T) == (None, True) and not w.kept()["settlement"] and w.led.settlements() == []


def test_a_settlement_listed_twice_alike_is_one(after):
    w = after("open")
    w.settle()
    w.k.view = lambda route, rows: rows + [dict(r, extra_field="x") for r in rows] if route == "/portfolio/settlements" else rows
    w.check()
    assert w.kept()["settlement"] and [(e["nth"], e["of"]) for e in ev.entries(w.led, ev.SETTLEMENT)] == [(1, 2), (2, 2)]
    w.k.view = None                                                  # one of them alone is another reading, and is stored as that
    assert w.check()["verdict"] == "valid" and ["nth" in e for e in ev.entries(w.led, ev.SETTLEMENT)] == [True, True, False]


def test_the_pages_of_one_list_are_one_reading(after):
    """Two unlike settlements of the market on two pages are one list that gives both, and never a first reading and a newer one."""
    w = after("open")
    w.settle()
    good = w.k._settlement(w.k.keys[DATA], 0, T, "yes")
    w.k.raw[("GET", "/portfolio/settlements")] = lambda q: (200, json.dumps(
        {"settlements": [dict(good, market_result="no")], "cursor": "more"} if not q.get("cursor") else {"settlements": [good], "cursor": ""}).encode())
    r = w.check()
    assert r["verdict"] == "incomplete" and not w.kept()["settlement"] and len(ev.entries(w.led, ev.SETTLEMENT)) == 2
    assert [(e["nth"], e["of"]) for e in ev.entries(w.led, ev.SETTLEMENT)] == [(1, 2), (2, 2)]


@pytest.mark.parametrize("first", [dict(revenue=0, revenue_dollars="0.0000"), dict(market_result="no", revenue=0, revenue_dollars="0.0000"),
                                   dict(revenue_dollars="1.0001")], ids=["nothing paid yet", "the other result", "another payout"])
def test_what_is_listed_first_of_a_settlement_can_be_corrected_by_the_owners_reinstatement(after, first):
    """Kalshi does not say that the first words are the last. The proof is invalid while they stand against it, and the review
    then shows both settlements; only the owner's reinstatement puts the one listed now in the record."""
    w = after("open")
    w.settle()
    w.k.view = lambda route, rows: [dict(r, **first) for r in rows] if route == "/portfolio/settlements" else rows
    assert w.check()["verdict"] == "invalid" and w.led.halted()
    wrong = w.led.settlements()[0]
    shown = rec.review(w.api, w.led)                                 # as long as it reads so, there is no way back
    assert shown["cannot_reinstate"] and shown.get("approval_phrase") is None
    w.k.view = None
    assert w.check()["verdict"] == "invalid" and [tuple(s) for s in w.led.settlements()] == [tuple(wrong)]
    shown = rec.review(w.api, w.led)
    assert shown["cannot_reinstate"] == [] and shown["plan"]["settlement"] == dict(now=["yes", "1.0000"], on_record=[wrong["result"], wrong["payout"]])
    rec.reinstate(w.api, w.led, shown["approval_phrase"])
    [now] = w.led.settlements()
    assert (now["result"], D(now["payout"])) == ("yes", D(1)) and json.loads(now["raw"])["revenue_dollars"] == "1.0000"
    was = json.loads(w.led.db.execute("SELECT body FROM journal WHERE kind=? ORDER BY id DESC LIMIT 1", (rec.REINSTATED,)).fetchone()["body"])["settlement_before"]
    assert was == dict(wrong)
    w.led.clear_halt("owner")
    assert w.check()["verdict"] == "valid" and prodcheck.stage_b_passed(w.led) and w.pilot() == "valid"


def test_nothing_is_reinstated_while_the_settlement_counts_more_than_the_orders_fills(after):
    """It paid what the order's own contract earns, and counts a second one: the record as the plan would leave it contradicts it still."""
    w = after("open")
    w.settle()
    w.k.view = lambda route, rows: [dict(r, yes_count_fp="2.00") for r in rows] if route == "/portfolio/settlements" else rows
    assert w.check()["verdict"] == "invalid"
    shown = rec.review(w.api, w.led)
    assert len(shown["cannot_reinstate"]) == 1 and "counts 2.00 YES and 0.00 NO" in shown["cannot_reinstate"][0] and "approval_phrase" not in shown
    w.k.view = None
    assert rec.review(w.api, w.led)["cannot_reinstate"] == []


def test_nothing_is_reinstated_while_the_markets_own_record_says_another_result(after):
    """Else the next check would say the same again: the review names it, and the exchange's two records are read again later."""
    w = after("open")
    w.settle()
    real = w.k._market_now
    w.k._market_now = lambda m: dict(real(m), result="no")
    assert w.check()["verdict"] == "invalid"
    shown = rec.review(w.api, w.led)
    assert shown["cannot_reinstate"] == [f"{T} settled yes in its settlement, and the exchange's own record of the market says no"] and "approval_phrase" not in shown
    w.k._market_now = real
    rec.reinstate(w.api, w.led, rec.review(w.api, w.led)["approval_phrase"])
    w.led.clear_halt("owner")
    assert w.check()["verdict"] == "valid"


# waiting could cost the proof: the settlement may leave the exchange's list, and then it counts no more
NO_RESULT_YET = ("has given this record no result yet. `prodcheck recheck` reads it: run it TODAY, and every day until it has. This settlement counts only while "
                 "the exchange lists it")


@pytest.mark.parametrize("fault", [503, 429])
def test_a_settlement_is_not_replaced_while_the_markets_own_record_says_nothing(after, fault):
    """Day one: yes, 1.0000, and valid, the market's own record not readable. Day two the list shows no, 0.0000. Which of the two is
    right that record alone can say: until it was read, now or before, the review offers no phrase, and names what it could not read."""
    w = after("open")
    w.settle("yes")
    w.k.faults[("*", "GET", f"/markets/{T}")] = fault
    assert w.check()["verdict"] == "valid"
    w.k.view = lambda route, rows: other(rows) if route == "/portfolio/settlements" else rows
    assert w.check()["verdict"] == "invalid"
    shown = rec.review(w.api, w.led)
    assert len(shown["cannot_reinstate"]) == 1 and NO_RESULT_YET in shown["cannot_reinstate"][0] and "approval_phrase" not in shown
    assert [x.split(" record: ")[0] for x in shown["now"]["could_not_be_read"]] == ["the market"]
    w.k.faults.clear()
    shown = rec.review(w.api, w.led)                                 # it says yes, and the settlement listed now no
    assert shown["cannot_reinstate"] == [f"{T} settled no in its settlement, and the exchange's own record of the market says yes"] and "could_not_be_read" not in shown["now"]
    w.check()                                                        # which keeps what it says
    w.k.faults[("*", "GET", f"/markets/{T}")] = fault
    shown = rec.review(w.api, w.led)
    assert ["said yes when this record last kept it" in x for x in shown["cannot_reinstate"]] == [True] and "approval_phrase" not in shown
    w.k.view = None                                                  # the right one again: nothing is replaced, and its own record said the same
    shown = rec.review(w.api, w.led)
    assert shown["cannot_reinstate"] == [] and "settlement" not in shown["plan"]
    rec.reinstate(w.api, w.led, shown["approval_phrase"])
    w.led.clear_halt("owner")
    assert [(s["result"], D(s["payout"])) for s in w.led.settlements()] == [("yes", D(1))] and w.pilot() == "valid"


def unfinished(w, fault, **first):
    """A settlement list whose first page shows this and whose second one cannot be read."""
    good = w.k._settlement(w.k.keys[DATA], 0, T, "yes")
    w.k.raw[("GET", "/portfolio/settlements")] = lambda q: (fault, b"{}") if q.get("cursor") else (200, json.dumps(dict(settlements=[dict(good, **first)], cursor="more")).encode())


@pytest.mark.parametrize("fault", [503, 429])
def test_a_list_that_was_not_read_to_its_end_is_stored_and_does_not_count(after, fault):
    """What the page that failed would have shown nobody knows. So nothing is held against the first one, now or later, and the owner
    is told that the settlement is not kept."""
    w = after("open")
    w.settle("yes")
    unfinished(w, fault, **dict(market_result="no", revenue_dollars="0.0000", revenue=0))
    r = w.check()
    assert r["verdict"] == "incomplete" and not w.kept()["settlement"] and ev.settlement_kept(w.led, T) == (None, False)
    assert [x["why"] for x in r["kept"] if x["item"] == "settlement"] == ["its list could not be read to its end, so that what it showed does not count"]
    assert [(e["record"]["market_result"], e["part"]) for e in ev.entries(w.led, ev.SETTLEMENT)] == [("no", True)] and any(x.startswith("the settlement: ") for x in r["could_not_be_kept"])
    stored = len(ev.entries(w.led))
    w.check()
    assert len(ev.entries(w.led)) == stored                          # the same once more is not another reading
    w.k.raw.clear()
    said = w.pilot()                                                 # which of the two is right the market's own record says: read that day, but not after a 429
    assert said == "valid" if fault == 503 else "this record was shown another settlement of" in said
    assert w.check()["verdict"] == "valid" and w.pilot() == "valid" and w.kept()["settlement"]
    unfinished(w, fault, **dict(market_result="no", revenue_dollars="0.0000", revenue=0))
    assert w.check()["verdict"] == "incomplete" and w.kept()["settlement"] and ev.settlement_row(w.led, T)["market_result"] == "yes"
    w.k.raw.clear()
    w.months_later()                                                 # listed no more: the whole one stands for it, and no unfinished list
    r = w.check()
    assert r["verdict"] == "incomplete" and r["material"] == [] and not w.led.halted() and prodcheck.stage_b_passed(w.led)


def test_a_settlement_is_kept_once_a_whole_list_shows_it_also_where_an_unfinished_one_did_before(after):
    """The same row, and another reading: what did not count then counts now. A later unfinished list takes nothing from it, also not
    from the line that the owner is shown."""
    w = after("open")
    w.settle("yes")
    unfinished(w, 503)
    assert w.check()["verdict"] == "incomplete" and not w.kept()["settlement"]
    w.k.raw.clear()
    assert w.check()["verdict"] == "valid" and w.kept()["settlement"]
    part, whole = ev.entries(w.led, ev.SETTLEMENT)
    assert part["sha256"] == whole["sha256"] and (part.get("part"), whole.get("part")) == (True, None)
    unfinished(w, 503, yes_count_fp="2.00")
    r = w.check()
    [line] = [x for x in r["kept"] if x["item"] == "settlement"]
    assert r["verdict"] == "incomplete" and len(ev.entries(w.led, ev.SETTLEMENT)) == 3
    assert line["kept"] and line["sha256"] == whole["sha256"][:12] and line["versions"] == 1 and "why" not in line


def test_what_counts_as_another_settlement(after):
    """Another result, or another payout: on a whole list and on an unfinished one alike. One that gives only one of the two says
    otherwise by that one, and one that gives neither says nothing."""
    says = lambda result, payout: dict(market_result=result, revenue_dollars=payout)  # noqa: E731
    four = [says("yes", "1.0000"), says("no", "1.0000"), says("yes", "0.0000"), says("no", "0.0000")]
    for gone, otherwise in ((["revenue_dollars"], [False, True, False, True]), (["market_result"], [False, False, True, True]), (["revenue_dollars", "market_result"], [False] * 4)):
        w = after("open")
        w.settle("yes")
        w.k.view = lambda route, rows, gone=gone: [{k: v for k, v in r.items() if k not in gone} for r in rows] if route == "/portfolio/settlements" else rows
        w.check()
        assert ev.settlement_seen(w.led, T) and [ev.said_otherwise(w.led, T, r) for r in four] == otherwise
    for whole in (False, True):
        w = after("open")
        w.settle("yes")
        if not whole:
            unfinished(w, 503)
        w.check()
        assert bool(ev.settlement_row(w.led, T)) is whole
        assert [ev.said_otherwise(w.led, T, r) for r in four] == [False, True, True, True]
        assert not ev.said_otherwise(w.led, "KXHIGHNY-27JAN02-T50", four[3])
        assert ev.said_otherwise(w.led, "KXHIGHNY-27JAN02-T50", four[3], [four[0]]) and not ev.said_otherwise(w.led, "KXHIGHNY-27JAN02-T50", four[3], [four[3]])


def listed(w, how, own):
    """A day on which the settlement list shows this, and the market's own record says `own`, or cannot be read."""
    no = lambda r: [dict(x, revenue=0) for x in other(r)]            # noqa: E731 - it pays nothing by both of its fields
    rows = {"yes": lambda r: r, "no": no, "yes x2": lambda r: r * 2, "no x2": lambda r: no(r) * 2, "no x3": lambda r: no(r) * 3,
            "no x2, a field more": lambda r: [dict(x, extra_field="x") for x in no(r)] * 2, "unlike": lambda r: r + no(r), "none": lambda r: [],
            "yes, no payout, x2": lambda r: [less("revenue_dollars", "revenue")(x) for x in r] * 2,
            "no, no payout": lambda r: [less("revenue_dollars", "revenue")(x) for x in no(r)], "no, damaged, x2": lambda r: [less("fee_cost")(x) for x in no(r)] * 2}
    w.k.raw.clear()
    w.k.faults.clear()
    w.k.view = None
    broke_off = {"no, unfinished": dict(market_result="no", revenue_dollars="0.0000", revenue=0), "yes, half of it paid, unfinished": dict(revenue_dollars="0.5000", revenue=50)}
    if how in broke_off:
        unfinished(w, 503, **broke_off[how])
    else:
        w.k.view = lambda route, r: rows[how](r) if route == "/portfolio/settlements" else r
    if own is None:
        w.k.faults[("*", "GET", f"/markets/{T}")] = 503
    else:
        assert own == "yes"


KEPT_BY_ITSELF, NONE_KEPT = "one of the two was kept by itself, and the other is a contradiction", "none of them was"


@pytest.mark.parametrize("who", ["the owner, the market's own record not readable", "the owner", "the pilot"])
@pytest.mark.parametrize("days, before", [
    (("no x2", "yes x2", "no"), NONE_KEPT), (("yes x2", "no x2", "yes"), NONE_KEPT), (("yes x2", "unlike", "no"), NONE_KEPT), (("no x2", "yes"), KEPT_BY_ITSELF),
    (("no, unfinished", "yes"), NONE_KEPT), (("no, unfinished", "yes x2", "no"), NONE_KEPT), (("yes, half of it paid, unfinished", "yes"), NONE_KEPT),
    (("no, no payout", "yes"), NONE_KEPT), (("unlike", "yes"), NONE_KEPT), (("unlike", "no"), NONE_KEPT)], ids=lambda x: " / ".join(x) if isinstance(x, tuple) else "")
def test_once_two_settlements_differ_the_one_listed_counts_only_beside_the_markets_own_record(after, days, before, who):
    """The market settled yes, and the attempt bought yes: a settlement of no that pays nothing fits its fills as well. Whatever came
    first, and on whatever list, no check calls the one listed now right while nothing says which of the two is: the pilot's own
    never reads that record, and the owner's says so where it could not. Once it is read, it decides, for the pilot as well."""
    w = after("open")
    w.settle("yes")
    own, last, contradicts = "yes" if who == "the owner" else None, days[-1], before == KEPT_BY_ITSELF
    for how in days[:-1]:
        listed(w, how, None)
        assert ": " in w.pilot() if who == "the pilot" else w.check()["verdict"] == "incomplete"
        assert not w.led.halted()
    listed(w, last, own)
    if who == "the pilot":
        said = w.pilot()
        assert ("is invalid" in said) if contradicts else "this record was shown another settlement of" in said and "`prodcheck recheck` reads it" in said, said
    else:
        r = w.check()
        assert r["verdict"] == ("invalid" if contradicts or (own, last) == ("yes", "no") else "valid" if own else "incomplete"), r
        if r["verdict"] == "incomplete":
            assert len(r["incomplete"]) == 1 and "this record was shown another settlement of" in r["incomplete"][0] and r["material"] == []
            assert [x.split(" record: ")[0] for x in r["could_not_be_kept"]] == ["the market"]
    assert bool(w.led.halted()) is (contradicts or (own, last) == ("yes", "no"))
    if not w.led.halted():                                           # the owner's check, where that record can be read: it decides, either way
        listed(w, last, "yes")
        assert w.check()["verdict"] == ("valid" if last == "yes" else "invalid")
        listed(w, last, None)
        assert (w.pilot() == "valid") is (last == "yes")


def test_what_the_markets_own_record_said_last_counts_whichever_of_its_two_lists_answered(after):
    """Day one: valid, by the live market's record. Day two that one is not found, the archive's says another result, and the list of
    settlements breaks off. Day three is as the first: what the live record says is on record as the last reading again, and not taken for
    known, so that the pilot's own check, which never reads it, goes by it too."""
    w = after("open")
    w.settle("yes")
    market = lambda: [(e["tier"], e["record"]["result"]) for e in ev.entries(w.led, ev.MARKET)]  # noqa: E731
    assert w.check()["verdict"] == "valid" and w.pilot() == "valid" and market() == [("live", "yes")]
    row = dict(w.k._market_now(w.k.market), result="no")
    unfinished(w, 503)
    w.k.faults[("*", "GET", f"/markets/{T}")] = 404
    w.k.raw[("GET", f"/historical/markets/{T}")] = lambda q: (200, json.dumps(dict(market=row)).encode())
    assert w.check()["verdict"] == "incomplete" and market() == [("live", "yes"), ("archive", "no")]
    w.k.raw.clear()
    w.k.faults.clear()
    assert "said no when this record last kept it" in w.pilot()      # which concludes nothing, and names the owner's check
    for _ in range(2):
        assert w.check()["verdict"] == "valid" and w.pilot() == "valid" and market() == [("live", "yes"), ("archive", "no"), ("live", "yes")]


@pytest.mark.parametrize("again", [("no x3",), ("no x2, a field more",), ("no x2", "no x3"), ("no, damaged, x2", "no x2"), ("unlike", "no x2"), ("no x2", "no, no payout", "no x2")], ids=" / ".join)
def test_however_often_several_contradict_it_a_settlement_that_was_kept_is_not_replaced(after, again):
    """Kept right, and then a list that shows the market more than once with the other result, and again in other words. None of them
    is an answer. Listed no more, nothing counts and nothing is concluded; listed right again, all is as on the first day."""
    w = after("open")
    w.settle("yes")
    assert w.check()["verdict"] == "valid"
    for how in ("no x2", *again):
        listed(w, how, None)
        r = w.check()
        assert r["verdict"] == "incomplete" and r["material"] == [] and ev.settlement_kept(w.led, T) == (None, True), (how, r)
        listed(w, "none", None)                                      # (this market's own position reads zero, as of a settled one)
        assert w.check()["verdict"] == "incomplete" and "is incomplete: " in w.pilot()
    assert not w.led.halted() and prodcheck.stage_b_passed(w.led)
    listed(w, "yes", "yes")
    assert w.check()["verdict"] == "valid" and w.pilot() == "valid" and w.kept()["settlement"] and ev.settlement_kept(w.led, T)[0]["market_result"] == "yes"
    listed(w, "yes, no payout, x2", "yes")                           # two that do not say how it ended take nothing from it, now as before
    assert w.check()["verdict"] == "incomplete" and w.kept()["settlement"] and ev.settlement_kept(w.led, T)[0]["market_result"] == "yes"


@pytest.mark.parametrize("who", ["owner", "pilot"])
@pytest.mark.parametrize("seen", ["a list that was not read to its end", "that list alone", "the market's own record"])
def test_a_position_that_still_shows_once_the_market_has_settled_is_an_earlier_state(after, seen, who):
    """Nothing of the settlement is kept, and yet this record saw that the market had settled. Then the exchange's lists are behind: no
    settlement, and the position as it was. That one proves nothing any more, whatever it agrees with."""
    w = after("open")
    w.settle("yes")
    if seen == "the market's own record":                            # the position read zero, and the settlement was not listed yet
        w.k.view = lambda route, rows: [] if route == "/portfolio/settlements" else rows
    else:
        unfinished(w, 503, yes_count_fp="2.00")
    if seen == "that list alone":
        w.k.faults[("*", "GET", f"/markets/{T}")] = 503
    assert w.check()["verdict"] == "incomplete" and ev.settlement_row(w.led, T) is None and w.led.settlements() == []
    assert ev.market_result(w.led, T) == (None if seen == "that list alone" else "yes")
    w.k.faults.clear()
    w.k.raw.clear()
    w.k.view = None
    del w.k.settled[T]
    if who == "owner":
        w.asked.clear()
        r = w.check()
        assert r["verdict"] == "incomplete" and r["material"] == [] and len(r["incomplete"]) == 1 and r["incomplete"][0].startswith(
            f"this record saw before that {T} has settled, and its settlement is not in the settlement list now: a position that still shows would be an earlier state; "
            "check again later")
        assert w.asked[-1][0] == f"/markets/{T}"                     # what stays readable only for a while is read all the same
    else:
        assert "would be an earlier state; check again later" in w.pilot()
    assert prodcheck.stage_b_passed(w.led) and not w.led.halted()    # nothing was concluded
    w.settle("yes")
    assert w.pilot() == "valid" and w.check()["verdict"] == "valid" and w.kept()["settlement"]


@pytest.mark.parametrize("before", ["two rows alike", "a list that was not read to its end"])
def test_over_another_settlement_that_only_the_evidence_holds_a_reinstatement_needs_the_markets_own_record_too(after, before):
    """Day one the list shows yes, in a way that leaves the record's table empty. Day two it shows no, and the proof is invalidated. The
    table holds that no by then: what was shown first counts all the same, and which is right the market's own record alone can say."""
    no = lambda rows: [dict(r, revenue=0) for r in other(rows)]      # noqa: E731
    w = after("open")
    w.settle("yes")
    w.k.faults[("*", "GET", f"/markets/{T}")] = 503
    if before == "two rows alike":
        w.k.view = lambda route, rows: rows * 2 if route == "/portfolio/settlements" else rows
    else:
        unfinished(w, 503)
    assert w.check()["verdict"] == "incomplete" and w.led.settlements() == []
    w.k.raw.clear()
    w.k.view = lambda route, rows: (no(rows) if route == "/portfolio/settlements" else
                                    rows + [dict(r, fill_id="a-fill-of-nobody", trade_id="a-trade-of-nobody") for r in rows] if route == "/portfolio/fills" else rows)
    assert w.check()["verdict"] == "invalid" and [s["result"] for s in w.led.settlements()] == ["no"]
    w.k.view = lambda route, rows: no(rows) if route == "/portfolio/settlements" else rows
    shown = rec.review(w.api, w.led)
    assert len(shown["cannot_reinstate"]) == 1 and NO_RESULT_YET in shown["cannot_reinstate"][0] and "approval_phrase" not in shown
    w.k.faults.clear()
    shown = rec.review(w.api, w.led)
    assert shown["cannot_reinstate"] == [f"{T} settled no in its settlement, and the exchange's own record of the market says yes"] and "approval_phrase" not in shown
    w.k.view = None
    shown = rec.review(w.api, w.led)
    assert shown["cannot_reinstate"] == [] and shown["plan"]["settlement"] == dict(now=["yes", "1.0000"], on_record=["no", "0.0000"])
    rec.reinstate(w.api, w.led, shown["approval_phrase"])
    w.led.clear_halt("owner")
    assert [s["result"] for s in w.led.settlements()] == ["yes"] and w.pilot() == "valid" and w.check()["verdict"] == "valid"


def test_a_reinstatement_does_without_the_markets_own_record_where_no_settlement_ever_said_otherwise(after):
    """It is asked for only to say which of two is right. A fill nobody made invalidated the proof, and every settlement said the same."""
    w = after("open")
    w.settle("yes")
    w.k.faults[("*", "GET", f"/markets/{T}")] = 503
    w.k.view = lambda route, rows: rows + [dict(r, fill_id="a-fill-of-nobody", trade_id="a-trade-of-nobody") for r in rows] if route == "/portfolio/fills" else rows
    assert w.check()["verdict"] == "invalid" and [s["result"] for s in w.led.settlements()] == ["yes"] and ev.market_result(w.led, T) is None
    w.k.view = None
    shown = rec.review(w.api, w.led)
    assert shown["cannot_reinstate"] == [] and [x.split(" record: ")[0] for x in shown["now"]["could_not_be_read"]] == ["the market"]
    rec.reinstate(w.api, w.led, shown["approval_phrase"])
    w.led.clear_halt("owner")
    assert w.pilot() == "valid" and w.check()["verdict"] == "valid"


@pytest.mark.parametrize("more", [{}, dict(extra_field="x")], ids=["alike", "alike in what counts"])
def test_a_settlement_that_only_the_evidence_holds_is_held_against_a_later_one(after, more):
    """Listed in two rows that say the same: the client takes a list that is not as documented for no answer, and the record keeps
    the rows. Both checks then hold what is listed later against them, and the review can put it on record."""
    alike = lambda route, rows: rows + [dict(r, **more) for r in rows] if route == "/portfolio/settlements" else rows  # noqa: E731
    for check in ("owner", "pilot"):
        w = after("open")
        w.settle("yes")
        w.k.view, real = alike, w.k._market_now
        assert w.check()["verdict"] == "incomplete" and w.kept()["settlement"] and w.led.settlements() == []
        w.k.view = lambda route, rows: other(rows) if route == "/portfolio/settlements" else rows
        w.k._market_now = lambda m, real=real: dict(real(m), result="no")
        if check == "pilot":
            assert "invalid" in w.pilot()
        else:
            assert w.check()["verdict"] == "invalid"
        assert f"the settlement of {T} reads differently now than the record holds it" in rec.current_invalidation(w.led)["reasons"]
    w.led.db.execute("DELETE FROM settlements")                      # (the check put the other one in the table: as if only the evidence held one still)
    w.k.view = None
    w.k._market_now = real
    w.check()
    w.led.db.execute("DELETE FROM settlements")
    shown = rec.review(w.api, w.led)
    assert shown["cannot_reinstate"] == []
    assert rec.reinstate(w.api, w.led, shown["approval_phrase"])["reinstated"] and [s["result"] for s in w.led.settlements()] == ["yes"]


def test_a_settlement_that_only_the_evidence_holds_counts_also_on_a_day_when_the_orders_lists_fail(after):
    """The settlement is asked for and judged all the same on such a day: against what is on record, wherever it is."""
    w = after("open")
    w.settle("yes")
    w.k.view = lambda route, rows: rows * 2 if route == "/portfolio/settlements" else rows
    assert w.check()["verdict"] == "incomplete" and w.led.settlements() == [] and ev.settlement_row(w.led, T)["market_result"] == "yes"
    w.k.view = lambda route, rows: other(rows) if route == "/portfolio/settlements" else rows
    w.k.faults[("*", "GET", "/portfolio/orders")] = 503
    r = w.check()
    assert r["verdict"] == "invalid" and f"the settlement of {T} reads differently now than the record holds it" in r["material"]


def test_a_review_replaces_a_settlement_that_only_the_evidence_holds(after):
    """Invalidated for another reason on a day when the list showed a wrong settlement in two rows alike: the record's table holds none."""
    w = after("open")
    w.settle("yes")
    w.k.view = lambda route, rows: (other(rows) * 2 if route == "/portfolio/settlements" else
                                    rows + [dict(r, fill_id="a-fill-of-nobody", trade_id="a-trade-of-nobody") for r in rows] if route == "/portfolio/fills" else rows)
    assert w.check()["verdict"] == "invalid" and w.led.settlements() == [] and ev.settlement_row(w.led, T)["market_result"] == "no"
    w.k.view = None
    shown = rec.review(w.api, w.led)
    assert shown["cannot_reinstate"] == [] and shown["plan"]["settlement"] == dict(now=["yes", "1.0000"], on_record=["no", "0.0000"])
    assert rec.reinstate(w.api, w.led, shown["approval_phrase"])["reinstated"] and [s["result"] for s in w.led.settlements()] == ["yes"]
    w.led.clear_halt("owner")                                        # a step of its own
    assert w.pilot() == "valid" and w.check()["verdict"] == "valid"


@pytest.mark.parametrize("path", ["/portfolio/positions", f"/markets/{T}"])
def test_after_a_refusal_for_the_rate_limit_beside_the_settlement_nothing_more_is_asked_either(after, path):
    """A follow-up reads the settlement first. Its own check then is shown none: it asks for the settled position, and then for the market."""
    w = after("open")
    w.settle("yes")
    f = only_its_first_read_shows_the_settlement(w, path)
    assert [x.split(" record: ")[0] for x in f["could_not_be_kept"]] == ["the settled position", "the market"][path.startswith("/markets/"):]


@pytest.mark.parametrize("path", ["/historical/positions", f"/markets/{T}", "/historical/cutoff"])
def test_after_a_refusal_for_the_rate_limit_in_the_archive_nothing_more_is_asked_either(after, path):
    """The same follow-up where the settlement is on record already: its own check then holds that one against the archive."""
    w = after("open")
    w.settle("yes")
    assert w.check()["verdict"] == "valid"
    assert not only_its_first_read_shows_the_settlement(w, path)["could_not_be_kept"]          # all of it was kept on the first day


def only_its_first_read_shows_the_settlement(w, path) -> dict:
    """The check inside a follow-up whose first read alone is shown the settlement, and whose read of `path` is then refused
    for the rate limit: that refusal is the last answer it gets, and the only one of its kind."""
    w.k.log.clear()
    shown = []
    w.k.view = lambda route, rows: rows if route != "/portfolio/settlements" else (shown.append(1), rows if len(shown) == 1 else [])[1]
    w.k.faults[("*", "GET", path)] = 429
    f = prodcheck.follow_up(w.api, w.led, w.led.intents()[0]["order_id"])["proof_recheck"]
    assert f["verdict"] == "incomplete" and w.k.log[-1][2].endswith(path) and [x[5] for x in w.k.log].count(429) == 1 and w.k.log[-1][5] == 429
    return f


def test_a_refusal_for_the_rate_limit_at_the_position_says_nothing_of_a_settlement_that_was_asked_for(after):
    """The market is open: its list of settlements was read and shows none. What could not be read then is the position."""
    w = after("open")
    w.k.faults[("*", "GET", "/portfolio/positions")] = 429
    r = w.check()
    assert r["verdict"] == "incomplete" and ["the position on" in x for x in r["incomplete"]] == [True] and "could_not_be_kept" not in r
    assert w.asked[-1][0] == "/portfolio/positions" and [x[0] for x in w.asked].count("/portfolio/positions") == 1


def test_a_settlement_on_the_first_of_two_pages_counts_once_both_were_read(after):
    w = after("open")
    w.settle("yes")
    good = w.k._settlement(w.k.keys[DATA], 0, T, "yes")
    w.k.raw[("GET", "/portfolio/settlements")] = lambda q: (200, json.dumps(dict(settlements=[] if q.get("cursor") else [good], cursor="" if q.get("cursor") else "more")).encode())
    assert w.check()["verdict"] == "valid" and w.kept()["settlement"] and ["part" in e for e in ev.entries(w.led, ev.SETTLEMENT)] == [False]


def test_a_reinstatement_that_is_cut_off_leaves_the_settlement_on_record_as_it_was(after, monkeypatch):
    w = after("open")
    w.settle()
    w.k.view = lambda route, rows: [dict(r, revenue_dollars="0.0000") for r in rows] if route == "/portfolio/settlements" else rows
    w.check()
    w.k.view = None
    phrase, before = rec.review(w.api, w.led)["approval_phrase"], [tuple(s) for s in w.led.settlements()]
    with monkeypatch.context() as m:
        m.setattr(w.led, "journal", lambda *a: (_ for _ in ()).throw(sqlite3.OperationalError("disk I/O error (made up)")))
        with pytest.raises(sqlite3.OperationalError):
            rec.reinstate(w.api, w.led, phrase)
    assert [tuple(s) for s in w.led.settlements()] == before and rec.current_invalidation(w.led)


def test_an_order_that_names_another_account_ends_the_reading_and_leaves_nothing_of_it_in_the_record(after):
    """The data key is the attempt's, and yet the order's own record says otherwise: then nothing it read is this attempt's evidence."""
    w = after("open")
    w.settle()
    w.led.db.execute("INSERT INTO meta(k,v) VALUES('exchange_user_id','somebody') ON CONFLICT(k) DO UPDATE SET v='somebody'")
    r = w.check()
    assert r["verdict"] == "invalid" and "a user id other than the one this record pinned" in r["material"][0] and w.led.halted()
    assert {x[0] for x in w.asked} <= set(LISTS) and ev.entries(w.led) == [] and not w.kept()["settlement"]
    assert r["could_not_be_kept"][0].startswith("the settlement: not asked for, because the order's own record names another account")


def test_the_code_is_a_new_one_with_every_row_that_is_stored_and_what_reads_the_same_is_not_stored_again(after):
    """One list may show a record twice, not alike, or a row without a market. And a record may read as it did before."""
    w = after("open")
    w.settle()
    twice = lambda route, rows: rows + [dict(r, last_update_time="2030-01-01T00:00:01Z") for r in rows] if route == "/portfolio/orders" else rows  # noqa: E731
    nameless = lambda route, rows: rows + [dict(a=1), dict(a=2)] if route == "/historical/orders" else rows  # noqa: E731
    codes, counts = [], []
    for view in (None, twice, twice, None, nameless, nameless, None, twice):
        w.k.view = view
        r = w.check()
        codes.append(r["kept_fingerprint"])
        counts.append(len(ev.entries(w.led)))
    added = [b - a for a, b in zip(counts, counts[1:])]
    assert added == [2, 0, 1, 2, 0, 0, 2]                            # (the nameless rows are another record, and the last reading of it stays)
    assert all((a != b) is bool(n) for a, b, n in zip(codes, codes[1:], added)) and len(set(codes)) == 5


@pytest.mark.parametrize("path", LISTS)
def test_what_is_read_on_a_day_when_a_list_failed_is_judged_that_day(after, path):
    """It is in the record, so it may not wait there for a later check that reads something else: the settlement against the
    record's fills and against what the record held of it, and the market's own record against the settlement."""
    for paid, own, say in ((dict(revenue_dollars="2.0000"), None, f"{T} settled yes and paid 2.0000; the record's fills make 1.00"),
                           ({}, "no", f"{T} settled yes in its settlement, and the exchange's own record of the market says no")):
        w = after("open")
        w.settle("yes")
        w.k.faults[("*", "GET", path)] = 503
        w.k.view = lambda route, rows, paid=paid: [dict(r, **paid) for r in rows] if route == "/portfolio/settlements" else rows
        if own:
            real = w.k._market_now
            w.k._market_now = lambda m, real=real, own=own: dict(real(m), result=own)
        r = w.check()
        assert r["verdict"] == "invalid" and r["material"] == [say] and r["incomplete"] and w.led.halted() and w.kept()["settlement"]
        w.k.faults.clear()
        assert "invalid" in w.pilot()


def test_a_settlement_first_read_on_a_day_when_a_list_failed_is_what_later_ones_are_held_against(after):
    """Settled no pays nothing, which the record's one YES fill does not contradict: only the other reading after it does."""
    w = after("open")
    w.settle("yes")
    w.k.faults[("*", "GET", "/portfolio/orders")] = 503
    w.k.view = lambda route, rows: other(rows) if route == "/portfolio/settlements" else rows
    w.k._market_now = lambda m, real=w.k._market_now: dict(real(m), result="no")
    assert w.check()["verdict"] == "incomplete" and [(s["result"], D(s["payout"])) for s in w.led.settlements()] == [("no", D(0))]
    w.k.faults.clear()
    w.k.view = None
    assert "invalid" in w.pilot()                                    # the pilot's own check, which reads the settlement and no record of the market
    assert rec.current_invalidation(w.led)["reasons"] == [f"the settlement of {T} reads differently now than the record holds it"]


def test_a_result_of_the_market_that_was_only_kept_concludes_nothing_and_holds_the_pilot_back(after):
    """Kept while the settlement was not listed yet. The pilot's check asks for no record of the market, so a difference may be an
    old word of the exchange's: it waits for the owner's check, which reads the record again, and what that says now counts."""
    w = after("open")
    w.settle("yes")
    real = w.k._market_now
    w.k._market_now = lambda m: dict(real(m), result="no")
    w.k.view = lambda route, rows: [] if route in ("/portfolio/settlements", "/portfolio/positions") else rows
    r = w.check()
    assert r["verdict"] == "incomplete" and "The market's own record says it settled no" in r["incomplete"][0] and ev.market_result(w.led, T) == "no"
    w.k.view, w.k._market_now = None, real
    assert w.check()["verdict"] == "valid" and ev.market_result(w.led, T) == "yes" and w.pilot() == "valid"
    w = after("open")
    w.settle("yes")
    w.k._market_now = lambda m, real=w.k._market_now: dict(real(m), result="no")
    w.k.view = lambda route, rows: [] if route in ("/portfolio/settlements", "/portfolio/positions") else rows
    w.check()
    w.k.view = None
    said = w.pilot()
    assert "is incomplete" in said and "said no when this record last kept it. It was not read now: run `prodcheck recheck`" in said
    assert rec.current_invalidation(w.led) is None and not w.led.halted() and prodcheck.stage_b_passed(w.led)
    w.k.faults[("*", "GET", f"/markets/{T}")] = 503                     # nor does the owner's conclude anything while it cannot read it
    assert w.check()["verdict"] == "incomplete" and not w.led.halted()
    w.k.faults.clear()
    assert w.check()["verdict"] == "invalid" and "says no" in rec.current_invalidation(w.led)["reasons"][0]


def test_a_contradiction_on_the_day_keeps_the_settlement_too(after):
    """The order's two copies cannot both be right: the proof is invalidated, and what the market paid is on record."""
    w = after("open")
    w.settle()
    w.k.archived[w.k.orders[-1]["order_id"]] = "both"
    w.k.view = lambda route, rows: [dict(r, fill_count_fp="0.00") for r in rows] if route == "/historical/orders" else rows
    assert w.check()["verdict"] == "invalid" and w.led.halted() and w.kept()["settlement"]


def test_the_markets_own_result_is_held_against_its_settlement_on_the_day_too(after):
    """What the field means is documented, so a difference is a contradiction; and it is seen while both can still be read."""
    w = after("open")
    w.settle("yes")
    real = w.k._market_now
    w.k._market_now = lambda m: dict(real(m), result="no")
    r = w.check()
    assert r["verdict"] == "invalid" and r["material"] == [f"{T} settled yes in its settlement, and the exchange's own record of the market says no"]
    assert w.led.halted() and not prodcheck.stage_b_passed(w.led)


@pytest.mark.parametrize("cost,say", [("0.3000", "gives a cost of 0.3000 for YES and 0.0000 for NO; the record's fills make 0.1 and 0"),
                                      (None, "does not state yes_total_cost_dollars")])
def test_a_settlements_cost_is_held_against_the_fills_on_the_day(after, cost, say):
    """While the owner can still ask Kalshi about it, and not first against the archive, weeks later."""
    w = after("open")
    w.settle()
    w.k.view = lambda route, rows: [dict(r, yes_total_cost_dollars=cost) for r in rows] if route == "/portfolio/settlements" else rows
    r = w.check()
    assert r["verdict"] == "incomplete" and say in r["incomplete"][0] and not w.led.halted() and w.kept()["settlement"] is (cost is not None)


@pytest.mark.parametrize("fees,verdict", [("0", "valid"), ("1", "valid"), ("0.5", "incomplete"), ("2", "incomplete")])
def test_a_settlements_cost_agrees_with_the_fills_cost_with_or_without_their_fees(after, fees, verdict):
    """Kalshi calls it the "total cost basis of all YES contracts", and does not say whether the fees are in it."""
    w = after("open")
    w.settle()
    cost, fee = (sum(D(f[k]) * (D(f["count_fp"]) if k == "yes_price_dollars" else 1) for f in w.k.fills) for k in ("yes_price_dollars", "fee_cost"))
    assert fee > D("0.001")
    w.k.view = lambda route, rows: [dict(r, yes_total_cost_dollars=str(cost + D(fees) * fee)) for r in rows] if route == "/portfolio/settlements" else rows
    r = w.check()
    assert r["verdict"] == verdict and ("gives a cost of" in str(r["incomplete"])) == (verdict != "valid") and not w.led.halted()


@pytest.mark.parametrize("change,say", [(dict(market_result=ABSENT), "does not state its result now"), (dict(market_result=None), "does not state its result now"),
                                        (dict(market_result=""), "does not state its result now"), (dict(revenue=99), "and 99 cents by another")])
def test_a_settlement_that_is_not_whole_yet_is_waited_for_and_is_no_contradiction(after, change, say):
    """It concludes nothing either way; the next reading that is whole does."""
    w = after("open")
    w.settle()
    w.k.view = lambda route, rows: [{k: v for k, v in dict(r, **change).items() if v is not ABSENT} for r in rows] if route == "/portfolio/settlements" else rows
    r = w.check()
    assert r["verdict"] == "incomplete" and say in r["incomplete"][0] and not w.led.halted() and prodcheck.stage_b_passed(w.led)
    w.k.view = None
    assert w.check()["verdict"] == "valid"


@pytest.mark.parametrize("dollars, cents, agree", [("0.9960", "99", True), ("0.9960", "100", False), ("0.9999", "99", True), ("1.0000", "99", False), ("1.0000", "100", True)])
def test_a_payout_in_cents_is_the_one_in_dollars_without_its_fraction(dollars, cents, agree):
    """Documented as "rounded down to a whole cent": rounded to the nearest one it would be another figure."""
    r = rec._nothing_read()
    raw = dict(yes_count_fp=dollars, no_count_fp="0.00", fee_cost="0.0100", yes_total_cost_dollars=str(D(dollars) / 10), no_total_cost_dollars="0.0000", revenue=cents)
    rec._settlement(r, dict(result="yes", payout=D(dollars), raw=raw), [dict(side="yes", count=dollars, price="0.10", fee="0.0100")], None, T)
    assert r["material"] == [] and [f"{cents} cents by another" in x for x in r["incomplete"]] == ([] if agree else [True])


def test_while_an_invalidation_stands_the_check_says_whether_it_could_read_everything(after):
    w = after("open")
    w.settle()
    rec.invalidate(w.led, ["made up by this test"], {}, by="test")
    r = w.check()
    assert r["verdict"] == "invalid" and r["note"].startswith("the records agree now, but the invalidation stands") and r["note"].endswith(rec.ONLY_WHILE_LISTED)
    w.k.faults[("*", "GET", "/portfolio/fills")] = 503
    r = w.check()
    assert r["verdict"] == "invalid" and r["note"].startswith("not everything could be read now, so nothing new is concluded: the invalidation stands")


@pytest.mark.parametrize("sig", [signal.SIGINT, signal.SIGTERM, signal.SIGHUP])
def test_a_recheck_that_is_ended_keeps_what_it_had_read(tmp_path, monkeypatch, handlers, sig):
    """Ctrl-C, a stop, or the page with the terminal that goes away, just after the settlement's list had answered. The record is
    whole and its writer lock free: the same command, run again, goes on."""
    h = Host(tmp_path, monkeypatch)
    h.attempt("0.15")
    h.k.settled[T], fell = "yes", []
    for s in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        signal.signal(s, lambda n, _f: fell.append(n))                 # what this process would have died of, had the command not taken it

    def view(route, rows):
        if route == "/portfolio/positions":
            signal.raise_signal(sig)
        return rows
    h.k.view = view
    rc, out, err = h.run("kt-exec", "prodcheck", "recheck")
    assert rc == 1 and f"STOPPED ({sig.name}) before it could say what it found. Run this again; if the market has settled, today." in out and fell == []
    assert ("owner: kt prodcheck recheck", ev.SETTLEMENT) in on_record(h)
    h.k.view = None
    signal.raise_signal(sig)
    assert fell == [sig]                                               # the process's own handlers are back
    assert h.run("kt-exec", "prodcheck", "recheck")[0] == 0


def test_what_is_kept_is_only_ever_said_of_the_attempts_own_records(after):
    """Another order of the market and rows that nobody can read are stored as they came, and named as no record of the attempt."""
    w = after("settled")
    w.k.orders.clear()                                               # the lists show another order of the market, and the attempt's not
    w.k._order(w.k.user, 0, T, "another order", "canceled", D("1.00"), D(0))
    w.k.raw[("GET", "/portfolio/settlements")] = lambda q: (200, json.dumps({"settlements": ["not a record", {"ticker": None}], "cursor": ""}).encode())
    w.led.db.execute("DELETE FROM settlements")                      # as if the candidate had kept none
    r = w.check()
    assert len(ev.entries(w.led, ev.ORDER)) == 1 and r["kept_unreadable"] == 2 == len(ev.entries(w.led, ev.SETTLEMENT))
    assert w.kept() == {"order": False, "fill": True, "position": False, "settlement": False, "settled position": False, "market": False}


def test_a_record_that_reads_as_it_did_before_something_else_is_kept_as_its_last_reading(after):
    w = after("open")
    w.settle()
    w.check()
    first = ev.entries(w.led, ev.SETTLED_POSITION)[-1]["record"]
    for figure, kept in ((dict(realized_pnl_dollars="0.0000"), 2), ({}, 3), ({}, 3)):
        w.k.settled_position = figure
        w.check()
        assert len(ev.entries(w.led, ev.SETTLED_POSITION)) == kept
    assert ev.entries(w.led, ev.SETTLED_POSITION)[-1]["record"] == first


@pytest.mark.parametrize("body", [b"<html>try again</html>", b"[]", b"\xff\xfe"])
def test_an_answer_about_the_archives_dates_that_is_none_is_a_missing_figure(after, body):
    """Not a crash of the command, in the archive's comparison and in the recovery that shows the dates."""
    w = after("settled")
    w.months_later()
    w.k.raw[("GET", "/historical/cutoff")] = lambda q: (200, body)
    r = w.check()
    assert r["verdict"] == "incomplete" and any(x["what"] == "the archive's dates" and "could not be read" in x["say"] for x in r["archive"]["lines"])
    look = rec.inspect(w.api, w.led)
    assert isinstance(look.records, ExchangeError) and look.code is None


# --------------------------------------------------------------------------------------------- contradictions and gaps
def outside_fill(w, side="yes", count="1.00"):
    """Something else bought in the same market (on the website, say), listed with its own order."""
    o = w.k.website_order(T, status="executed", count=count)
    o.update(fill_count_fp=count, remaining_count_fp="0.00", taker_fees_dollars="0.0100", taker_fill_cost_dollars="0.1000", outcome_side=side)
    w.k.fills.append(dict(w.k.fills[0], fill_id="outside-1", order_id=o["order_id"], outcome_side=side, count_fp=count))


def test_something_else_bought_on_the_losing_side_is_seen_in_what_the_settlement_counts(after):
    """It pays nothing either way, so the payout alone (all the candidate compares) does not show it."""
    w = after("lost")
    outside_fill(w)
    r = w.check()
    assert r["verdict"] == "invalid" and "counts 2.00 YES and 0.00 NO; the record's fills make 1" in r["material"][0]
    assert w.led.halted() and not prodcheck.stage_b_passed(w.led)
    assert all(e["record"].get("order_id") != "outside-1" for e in ev.entries(w.led))


@pytest.mark.parametrize("apart,verdict", [("0.0100", "incomplete"), ("-0.0100", "incomplete"), ("0.00009", "valid")])
def test_a_settlements_fee_that_rounding_does_not_explain_is_named_and_concludes_nothing(after, apart, verdict):
    w = after("open")
    w.settle()
    w.k.view = lambda route, rows: [dict(r, fee_cost=str(D(r["fee_cost"]) + D(apart))) for r in rows] if route == "/portfolio/settlements" else rows
    r = w.check()
    assert r["verdict"] == verdict and not w.led.halted() and w.kept()["settlement"]
    assert (verdict == "valid") == (r["incomplete"] == []) and ("Why they differ is not known" in str(r["incomplete"])) == (verdict != "valid")


def test_an_outside_fill_in_another_market_is_neither_kept_nor_counted(after):
    w = after("settled")
    o = w.k.website_order("KXOTHER-27JAN01-T9", status="executed")
    w.k.fills.append(dict(w.k.fills[0], fill_id="other-1", order_id=o["order_id"], ticker=o["ticker"]))
    assert w.check()["verdict"] == "valid" and {e["record"]["ticker"] for e in ev.entries(w.led)} == {T}


def test_a_result_that_differs_from_the_settlement_kept_invalidates_the_proof_even_with_the_archive_off(after):
    w = after("settled")
    w.months_later()
    w.k.settled[T] = "no"
    r = w.check()
    assert r["verdict"] == "invalid" and "settled yes in the settlement this record kept" in r["material"][0] and "now says no" in r["material"][0]
    assert w.led.halted() and rec.current_invalidation(w.led) is not None


@pytest.mark.parametrize("figure,say", [(dict(fees_paid_dollars="0.0300"), "the fees paid: 0.0300 in the archive"),
                                        (dict(realized_pnl_dollars="0.0000"), "the profit or loss before fees: 0.0000 in the archive")])
def test_a_figure_of_the_archive_that_differs_is_named_and_only_counts_once_it_is_accepted(after, monkeypatch, figure, say):
    """What these fields hold after a settlement is not documented: until it has been seen, a difference proves nothing."""
    w = after("settled")
    w.months_later()
    w.k.settled_position = figure
    r = w.check()
    assert r["verdict"] == "incomplete" and say in r["incomplete"][0] and not w.led.halted()
    monkeypatch.setattr(ev, "ARCHIVE_ACCEPTED", True)
    assert w.check()["verdict"] == "invalid" and w.led.halted()


def test_an_archived_position_that_is_not_the_one_kept_while_it_was_live_is_named(after, accepted):
    """Field by field, whatever the field: here one whose meaning after a settlement is not documented."""
    w = after("open")
    w.settle()
    w.check()
    w.months_later()
    w.k.settled_position = dict(market_exposure_dollars="0.1000")
    r = w.check()
    assert r["verdict"] == "invalid" and "these fields differ: market_exposure_dollars" in r["material"][0]


def test_a_gap_between_the_live_list_and_the_archive_is_never_read_as_an_answer(after, accepted):
    w = after("settled")
    w.months_later("neither")
    r = w.check()
    assert r["verdict"] == "incomplete" and "neither the live list nor the archive shows it now" in r["incomplete"][0] and not w.led.halted()
    w.k.handed_off[T] = "archive"                                   # it arrives
    assert w.check()["verdict"] == "valid"


def test_a_settlement_missing_while_its_position_is_still_live_is_waited_for(after, accepted):
    w = after("settled")
    w.k.view = lambda route, rows: [] if route == "/portfolio/settlements" else rows
    r = w.check()
    assert r["verdict"] == "incomplete" and "it is still in the live list, so its settlement should be listed too" in r["incomplete"][0]


@pytest.mark.parametrize("path", ["/historical/positions", "/historical/cutoff", "/portfolio/positions", f"/historical/markets/{T}"])
def test_an_archive_that_cannot_be_read_is_a_missing_figure(after, accepted, path):
    w = after("settled")
    w.months_later()
    w.k.faults[("*", "GET", path)] = 503
    r = w.check()
    assert r["verdict"] == "incomplete" and "could not be read" in r["incomplete"][0] and not w.led.halted()
    w.k.faults.clear()
    assert w.check()["verdict"] == "valid"


def test_an_archived_copy_that_leaves_an_optional_field_out_is_no_contradiction(after):
    """While the order is in both tiers: `subaccount_number` is documented as optional. (The candidate called that invalid.)"""
    w = after("open")
    w.k.archived[w.k.orders[-1]["order_id"]] = "both"
    for gone in ("/historical/orders", "/portfolio/orders"):
        w.k.view = lambda route, rows, gone=gone: [{a: b for a, b in r.items() if a != "subaccount_number"} for r in rows] if route == gone else rows
        assert w.check()["verdict"] == "valid", gone
    w.k.view = lambda route, rows: [dict(r, subaccount_number=3) for r in rows] if route == "/historical/orders" else rows
    assert w.check()["verdict"] == "invalid"                        # both state it, and differ


# ------------------------------------------------------------------------------- an open market, other keys, old copies
def test_a_market_that_is_still_open_needs_no_settlement_however_old_the_order(after):
    """Untouched and open: the order and its fills are in the archive by then, the position is live."""
    w = after("open")
    w.months_later()
    assert w.check()["verdict"] == "valid" and w.pilot() == "valid" and ev.entries(w.led, ev.ORDER)[0]["tier"] == "archive"


def test_a_new_data_key_reads_the_same_account_and_two_new_keys_prove_nothing(after):
    w = after("settled")
    w.check()
    w.k.delete_key(DATA)
    w.use("data-key-0002")
    assert w.check()["verdict"] == "valid"                          # its own key list shows the attempt's execution key
    w.k.delete_key(EXEC)
    w.k.add_key("exec-key-0002", name=EXEC_NAME, scopes=("read", "write::trade"), lock=0)
    n, kept = len(w.k.log), ev.fingerprint(w.led, w.led.intents()[0])
    with pytest.raises(rec.Refused, match="does not show the attempt's execution key"):
        w.check()
    assert [p for _k, _m, p, *_ in w.k.log[n:]] == ["/api_keys"] and ev.fingerprint(w.led, w.led.intents()[0]) == kept


def test_a_record_restored_from_before_the_capture_shows_another_code_and_does_not_hold_it(after, tmp_path):
    w = after("open")
    w.led.close()
    shutil.copytree(w.dir, tmp_path / "backup")
    w.led = L.Ledger(str(w.dir / "prodcheck.db"), writer=True)
    w.settle()
    code = w.check()["kept_fingerprint"]
    w.months_later()
    assert w.check()["archive"]["agrees"] and ev.settlement_row(w.led, T)
    w.led.close()
    shutil.rmtree(w.dir)
    shutil.copytree(tmp_path / "backup", w.dir)
    w.led = L.Ledger(str(w.dir / "prodcheck.db"), writer=True)
    r = w.check()
    assert r["verdict"] == "incomplete" and r["kept_fingerprint"] != code and not w.kept()["settlement"]


def test_the_candidate_can_open_the_record_again_after_a_rollback(after, candidate):
    w = after("open")
    w.settle()
    assert w.check()["verdict"] == "valid" and len(ev.entries(w.led)) == 5
    w.led.close()
    (w.dir.parent / "venue.json").write_text(json.dumps(dict(orders=w.k.orders, fills=w.k.fills, settled=w.k.settled)))
    said = json.loads(candidate(BACK, w.dir.parent))
    w.led = L.Ledger(str(w.dir / "prodcheck.db"), writer=True)
    assert said == dict(verdict="valid", passed=True, proof=True, halted=None) and len(ev.entries(w.led)) == 5


# ------------------------------------------------------------------------------------------- keeping changes nothing else
def test_the_pilots_own_check_asks_for_nothing_more_than_before(after):
    w = after("open")
    w.settle()
    w.check(extra=False)
    five = [("/portfolio/orders", None), ("/historical/orders", None), ("/portfolio/fills", None), ("/historical/fills", None),
            ("/portfolio/settlements", None)]
    assert w.asked == five and w.kept()["settlement"] and not w.kept()["market"]        # what it reads anyway is kept
    n = len(w.k.log)
    assert w.pilot() == "valid" and [p for _k, _m, p, *_ in w.k.log[n:]] == [p for p, _ in five]
    w.months_later()
    n = len(w.k.log)
    assert "is incomplete" in w.pilot() and [p for _k, _m, p, *_ in w.k.log[n:]] == [p for p, _ in five]


def test_the_code_covers_what_the_candidate_itself_stored(after):
    """Two records that differ only in the settlement, or only in the fills, that the candidate kept show two codes."""
    w, other = after("settled"), after("open")
    for x in (w, other):
        x.led.db.execute("UPDATE fills SET raw='{}'")               # the two attempts' own ids aside
    code = ev.fingerprint(w.led, w.led.intents()[0])
    assert code != ev.fingerprint(other.led, other.led.intents()[0])
    w.led.db.execute("""UPDATE fills SET raw='{"another": "fill"}'""")      # and so do two that differ only in the fills
    assert ev.fingerprint(w.led, w.led.intents()[0]) != code


def test_the_markets_record_is_kept_once_it_has_a_result_and_not_before(after):
    w = after("open")
    w.k.view = lambda route, rows: [] if route == "/portfolio/settlements" else rows
    seen = ev.Seen(w.led.now)
    with seen.reading(w.api):
        w.api.market_record(T)
        assert seen.store(w.led, ticker=T, by="test") == 0
        w.settle()
        w.api.market_record(T)
    assert seen.store(w.led, ticker=T, by="test") == 1 and ev.entries(w.led, ev.MARKET)[0]["record"]["result"] == "yes"
    assert w.api._keep_rows is None                                 # noted only inside the block


def test_what_cannot_be_read_beside_the_settlement_is_named_and_changes_no_verdict(after):
    w = after("open")
    w.settle()
    w.k.faults[("*", "GET", f"/markets/{T}")] = 503
    r = w.check()
    assert r["verdict"] == "valid" and r["could_not_be_kept"] == [f"the market record: ExchangeError: read /markets/{T} returned HTTP 503"]
    w.k.faults.clear()
    assert w.check()["kept_now"] == 1 and w.kept()["market"]


def test_a_row_nobody_can_read_is_kept_before_it_is_judged(after):
    w = after("open")
    w.settle()
    odd = ["not a record", {"ticker": T, "market_result": "scalar", "value_dollars": "0.3700"}]
    w.k.raw[("GET", "/portfolio/settlements")] = lambda q: (200, json.dumps({"settlements": odd, "cursor": ""}).encode())
    assert w.check()["verdict"] == "incomplete"
    assert [e["record"] for e in ev.entries(w.led, ev.SETTLEMENT)] == odd


def test_the_order_command_keeps_its_own_records_and_a_full_disk_there_changes_nothing(tmp_path, monkeypatch):
    for n, broken in enumerate((False, True)):
        (tmp_path / str(n)).mkdir()
        with monkeypatch.context() as mp:
            h = Host(tmp_path / str(n), mp)
            if broken:
                mp.setattr(ev.Seen, "store", lambda *a, **k: (_ for _ in ()).throw(sqlite3.OperationalError("database or disk is full")))
            rc, out = h.attempt()
            assert rc == 0 and '"fill_confirmed": true' in out and '"proven": true' in out, out
            led = L.Ledger(str(h.new_db), readonly=True)
            try:
                kinds = [e["what"] for e in ev.entries(led)]
                assert (kinds, "could not be kept (OperationalError): run `prodcheck recheck`" in out) == (
                    ([], True) if broken else ([ev.ORDER, ev.FILL, ev.POSITION], False))
                assert prodcheck.stage_b_passed(led)
            finally:
                led.close()


def on_record(h) -> dict:
    """What a migrated server's Stage B record holds as evidence: which command kept what."""
    gc.collect()
    led = L.Ledger(str(h.new_db), readonly=True)
    try:
        return {(e["by"], e["what"]) for e in ev.entries(led)}
    finally:
        led.close()


def test_a_follow_up_says_that_it_keeps_nothing_and_which_command_does(tmp_path, monkeypatch):
    """With Stage B off it reads the exchange alone. Two guides told the owner to run it on the day the market settles."""
    h = Host(tmp_path, monkeypatch)
    assert h.attempt()[0] == 0
    oid, before = h.k.orders[-1]["order_id"], on_record(h)
    for settled, when in ((False, "on the day the market settles, run this: "), (True, "the market has settled. Run this TODAY: ")):
        if settled:
            h.k.settled[h.T] = "yes"
        for user, first in (("kt-exec", ""), ("kt", "If this is Stage B's order: ")):      # the engine's user cannot read the sender's record
            rc, out, err = h.run(user, "prodcheck", "status", "--order-id", oid)
            f = json.loads(out)
            assert rc == 0 and f["settled"] is settled and f["KEPT"].startswith("NOTHING of this"), err
            assert f["TO_DO"].startswith(first + when + "sudo kt-exec-run prodcheck recheck . It keeps the market's settlement")
    assert on_record(h) == before and not [w for _, w in before if w == ev.SETTLEMENT]
    h.switch(True)                                                   # as when Stage B is on, it uses the record: then it keeps what it read
    rc, out, err = h.run("kt-exec", "prodcheck", "status", "--order-id", oid)
    f = json.loads(out)
    assert rc == 0 and f["proof_recheck"]["verdict"] == "valid" and "KEPT" not in f and ("follow-up", ev.SETTLEMENT) in on_record(h), err


def test_a_follow_up_names_a_command_only_where_that_command_has_something_to_keep(tmp_path, monkeypatch):
    """Another order of the account: `recheck` keeps the attempt's market alone. And a settlement that is kept is done with."""
    h = Host(tmp_path, monkeypatch)
    assert h.attempt()[0] == 0
    mine, website = h.k.orders[-1], h.k.orders[0]
    h.k.settled[h.T] = h.k.settled[website["ticker"]] = "yes"
    rc, out, err = h.run("kt-exec", "prodcheck", "status", "--order-id", website["order_id"])
    f = json.loads(out)
    assert rc == 0 and f["ticker"] == website["ticker"] and f["KEPT"].startswith("NOTHING of this") and "TO_DO" not in f, err
    assert h.run("kt-exec", "prodcheck", "recheck")[0] == 0
    rc, out, err = h.run("kt-exec", "prodcheck", "status", "--order-id", mine["order_id"])
    assert rc == 0 and json.loads(out)["TO_DO"] == "nothing: this settlement is kept whole in Stage B's record already", err


SETTLED, TODAY, AGAIN = "/portfolio/settlements", "the market has settled. Run this TODAY: sudo kt-exec-run prodcheck recheck . ", (
    "Stage B's proof is invalidated. Run these TODAY: sudo kt-exec-run prodcheck recheck , and then sudo kt-exec-run prodcheck review-proof . ")


def only(route, change):
    return lambda asked, rows: [change(dict(r)) for r in rows] if asked == route else rows


def less(*fields):
    return lambda r: {k: v for k, v in r.items() if k not in fields}


@pytest.mark.parametrize("day_one, kept, then", [
    (dict(view=only(SETTLED, lambda r: dict(r, revenue_dollars="0.0000", revenue=0))), "kept      ", AGAIN),           # another one is on record, and it invalidated the proof
    (dict(view=only(SETTLED, less("yes_count_fp", "no_count_fp", "fee_cost"))), "NOT KEPT WHOLE", TODAY),
    (dict(view=only(SETTLED, less("no_total_cost_dollars"))), "NOT KEPT WHOLE", TODAY),
    (dict(view=only(SETTLED, lambda r: dict(r, fee_cost="0.5000"))), "kept      ", TODAY),                            # whole, and not as it is listed now
    (dict(later=only(SETTLED, lambda r: dict(r, fee_cost="0.5000"))), "kept      ", TODAY),                           # as the order's fills make it, and not as it is listed now
    (dict(faults={("*", "GET", "/historical/fills"): 503}), "kept      ", "nothing: this settlement is kept whole"),
    (dict(result="no"), "kept      ", AGAIN),                                                                         # the market's own record said otherwise that day
    (dict(view=only(SETTLED, lambda r: dict(r, market_result="no", revenue_dollars="0.0000", revenue=0)), result="no"), "kept      ", TODAY),      # it read `valid`, and was corrected since
    ({}, "kept      ", "nothing: this settlement is kept whole")], ids=["another", "no counts", "no cost", "another fee", "another fee now", "a list failed", "the market said no", "corrected since", "the same"])
def test_a_follow_up_says_nothing_is_to_be_done_only_where_that_is_true(tmp_path, monkeypatch, day_one, kept, then):
    """Day one: the owner's check. Another day, Stage B off as the guides leave it: the follow-up, which shows the settlement as it
    is listed now. What it says of the record, it holds against that very settlement."""
    h = Host(tmp_path, monkeypatch)
    assert h.attempt()[0] == 0
    h.k.settled[h.T], real = "yes", h.k._market_now
    h.k.view = day_one.get("view")
    h.k.faults.update(day_one.get("faults", {}))
    if "result" in day_one:
        h.k._market_now = lambda m: dict(real(m), result=day_one["result"])
    out = h.run("kt-exec", "prodcheck", "recheck")[1]
    [line] = [x for x in out.splitlines() if x.startswith("  settlement ")]
    assert line.split("settlement       ")[1].startswith(kept), line
    h.k.view, h.k._market_now = day_one.get("later"), real
    h.k.faults.clear()
    rc, out, err = h.run("kt-exec", "prodcheck", "status", "--order-id", h.k.orders[-1]["order_id"])
    f = json.loads(out)
    assert rc == 0 and (f["result"], D(f["payout"])) == ("yes", D(1)) and f["TO_DO"].startswith(then), f["TO_DO"]
    assert (rec.ONLY_WHILE_LISTED in f["TO_DO"]) is (then == AGAIN)


def test_a_follow_up_calls_nothing_done_while_which_of_two_settlements_is_right_was_never_read(tmp_path, monkeypatch):
    """The one that is listed is on record, whole, and fits the order's fills. So did another one that the list showed beside it before."""
    h = Host(tmp_path, monkeypatch)
    assert h.attempt()[0] == 0
    h.k.settled[h.T] = "yes"
    h.k.faults[("*", "GET", f"/markets/{h.T}")] = 503
    for view in (lambda route, rows: rows + [dict(r, revenue=0) for r in other(rows)] if route == SETTLED else rows, None):
        h.k.view = view
        rc, out, err = h.run("kt-exec", "prodcheck", "recheck")
        assert rc == 1 and "INCOMPLETE" in out, out + err
    follow = lambda: json.loads(h.run("kt-exec", "prodcheck", "status", "--order-id", h.k.orders[-1]["order_id"])[1])["TO_DO"]  # noqa: E731
    assert follow().startswith(TODAY)
    h.k.faults.clear()
    assert h.run("kt-exec", "prodcheck", "recheck")[0] == 0 and follow() == "nothing: this settlement is kept whole in Stage B's record already"


@pytest.mark.parametrize("figure", [dict(fee_cost="0.5000"), dict(no_total_cost_dollars="0.9000"), dict(revenue=99)], ids=["fee", "cost", "cents"])
def test_a_follow_up_names_the_day_while_a_settlement_that_does_not_fit_is_listed(tmp_path, monkeypatch, figure):
    """The one that is listed is on record, whole. The owner's check says INCOMPLETE over it all the same, and the right one may be
    listed later that day."""
    h = Host(tmp_path, monkeypatch)
    assert h.attempt()[0] == 0
    h.k.settled[h.T], h.k.view = "yes", only(SETTLED, lambda r: dict(r, **figure))
    rc, out, err = h.run("kt-exec", "prodcheck", "recheck")
    assert rc == 1 and "INCOMPLETE" in out and "  settlement       kept      " in out, out + err
    f = json.loads(h.run("kt-exec", "prodcheck", "status", "--order-id", h.k.orders[-1]["order_id"])[1])
    assert f["settled"] and f["TO_DO"].startswith(TODAY), f["TO_DO"]


@pytest.mark.parametrize("other_side", [dict(no_count_fp="1.00", no_total_cost_dollars="0.9000"), dict(no_count_fp="1.00")], ids=["count and cost", "count"])
def test_a_follow_up_does_not_call_done_what_an_earlier_version_kept_without_judging_it(tmp_path, monkeypatch, other_side):
    """30T stores a settlement with a fill of the other side in it, and says `valid`. This version's check does not."""
    h = Host(tmp_path, monkeypatch)
    assert h.attempt()[0] == 0
    h.k.settled[h.T], h.k.view = "yes", only(SETTLED, lambda r: dict(r, **other_side))
    led = L.Ledger(str(h.new_dir / "prodcheck.db"))
    assert led.add_settlement(h.T, "yes", "1.0000", led.now(), raw=dict(h.k._settlement(h.k.keys[DATA], 0, h.T, "yes"), **other_side))
    led.close()
    f = json.loads(h.run("kt-exec", "prodcheck", "status", "--order-id", h.k.orders[-1]["order_id"])[1])
    assert f["settled"] and f["TO_DO"].startswith(TODAY), f["TO_DO"]
    rc, out, err = h.run("kt-exec", "prodcheck", "recheck")
    assert rc == 1 and "INVALID" in out


@pytest.mark.parametrize("kept", [True, False])
def test_a_follow_up_once_the_settlement_is_listed_no_more(tmp_path, monkeypatch, kept):
    """It is shown none. What is on record says whether that is the day to wait for, one that has passed, or one that was missed."""
    h = Host(tmp_path, monkeypatch)
    assert h.attempt()[0] == 0
    h.k.settled[h.T] = "yes"
    h.k.view = None if kept else only(SETTLED, less("no_total_cost_dollars"))
    assert h.run("kt-exec", "prodcheck", "recheck")[0] == (0 if kept else 1)
    h.k.view = lambda route, rows: [] if route in (SETTLED, "/portfolio/positions") else rows
    rc, out, err = h.run("kt-exec", "prodcheck", "status", "--order-id", h.k.orders[-1]["order_id"])
    f = json.loads(out)
    assert rc == 0 and not f["settled"] and "settlement_row" not in f, err
    assert f["TO_DO"].startswith("nothing can be captured now: Stage B's record keeps this market's settlement whole already" if kept else TODAY), f["TO_DO"]


def test_a_follow_up_of_an_invalidated_proof_names_no_day_while_the_market_is_open(tmp_path, monkeypatch):
    h = Host(tmp_path, monkeypatch)
    assert h.attempt()[0] == 0
    h.k.view = only("/portfolio/fills", lambda r: dict(r, count_fp="2.00"))
    assert h.run("kt-exec", "prodcheck", "recheck")[0] == 1
    h.k.view = None
    rc, out, err = h.run("kt-exec", "prodcheck", "status", "--order-id", h.k.orders[-1]["order_id"])
    f = json.loads(out)
    assert rc == 0 and not f["settled"] and f["TO_DO"].startswith(AGAIN.replace("these TODAY", "these")) and "TODAY" not in f["TO_DO"], err


def test_an_invalidated_proof_can_be_reinstated_only_while_the_settlement_is_listed_and_every_place_says_so(tmp_path, monkeypatch):
    """The exchange first listed the settlement otherwise than it stays. The review of that day cannot reinstate; the next day's can;
    and once the list shows it no more, none can. An owner who is not told of a day takes his time."""
    h = Host(tmp_path, monkeypatch)
    assert h.attempt()[0] == 0
    h.k.settled[h.T] = "yes"
    h.k.view = only(SETTLED, lambda r: dict(r, revenue_dollars="0.0000", revenue=0))
    rc, out, err = h.run("kt-exec", "prodcheck", "recheck")
    assert rc == 1 and "INVALID" in out and out.rstrip().endswith(rec.ONLY_WHILE_LISTED + ".")
    rc, out, err = h.run("kt-exec", "prodcheck", "review-proof")
    assert rc == 1 and "It cannot be reinstated now: " in out and out.rstrip().endswith(rec.ONLY_WHILE_LISTED + ".")
    h.k.view = None
    rc, out, err = h.run("kt-exec", "prodcheck", "recheck")
    r = json.loads(out[out.index("{"):out.rindex("}") + 1])
    assert rc == 1 and r["material"] == [f"the settlement of {T} reads differently now than the record holds it"] and r["note"].endswith(rec.ONLY_WHILE_LISTED)
    rc, out, err = h.run("kt-exec", "prodcheck", "review-proof")
    assert rc == 0 and "cannot be reinstated" not in out
    h.k.view = lambda route, rows: [] if route in (SETTLED, "/portfolio/positions") else rows
    rc, out, err = h.run("kt-exec", "prodcheck", "review-proof")
    assert rc == 1 and "is not in the settlement list now" in out and "cannot be reinstated now" in out


@pytest.mark.parametrize("guide", ["PRODUCTION_SETUP.md", "SERVER_SETUP.md", "RUNBOOK.md", "EXECUTION_KEY.md"])
def test_every_guide_names_the_day_of_a_reinstatement(guide):
    text = " ".join((ROOT / "docs" / guide).read_text().split())
    assert "review-proof" in text and "only while Kalshi lists the settlement" in text


RECORD = {"no database": lambda p: p.write_bytes(b"no database at all"), "empty": lambda p: p.write_bytes(b""),
          "cut off": lambda p: p.write_bytes(p.read_bytes()[:3000]), "zeros in it": lambda p: p.write_bytes(p.read_bytes()[:4096] + bytes(len(p.read_bytes()) - 4096)),
          "another make": lambda p: _sql(p, "ALTER TABLE intents RENAME TO intents_old"), "no such table": lambda p: _sql(p, "DROP TABLE journal"),
          "gone": lambda p: p.unlink()}


def _sql(path, text):
    db = sqlite3.connect(path)
    db.execute(text)
    db.commit()
    db.close()


@pytest.mark.parametrize("user", ["kt-exec", "kt"])
@pytest.mark.parametrize("state", RECORD)
def test_a_follow_up_shows_what_the_exchange_says_whatever_this_machines_record_is_like(tmp_path, monkeypatch, state, user):
    """It is the one command the guides name for a record that is missing or in doubt."""
    h = Host(tmp_path, monkeypatch)
    assert h.attempt()[0] == 0
    h.k.settled[h.T] = "yes"
    gc.collect()
    record = h.new_db if user == "kt-exec" else h.old_dir / "prodcheck.db"        # each user's own: the engine's is the one from before the migration
    for more in ("-wal", "-shm"):
        Path(f"{record}{more}").unlink(missing_ok=True)
    RECORD[state](record)
    rc, out, err = h.run(user, "prodcheck", "status", "--order-id", h.k.orders[-1]["order_id"])
    f = json.loads(out)
    assert rc == 0 and (f["ticker"], f["filled"], f["settled"]) == (h.T, "1.00", True) and f["KEPT"].startswith("NOTHING of this"), err
    assert f["TO_DO"].startswith("If this is Stage B's order: the market has settled. Run this TODAY: ")
    whole = state == "gone" or (state, user) == ("no such table", "kt")           # the engine's holds no attempt: nothing more of it is looked at
    assert ("RECORD" in f) is not whole and "Do not edit, move or delete it" in f.get("RECORD", "Do not edit, move or delete it")


@pytest.mark.parametrize("state", RECORD)
def test_with_stage_b_still_on_a_damaged_record_costs_the_follow_up_nothing_either(tmp_path, monkeypatch, state):
    """It then uses the record, and what is broken inside it shows only as it is used."""
    h = Host(tmp_path, monkeypatch)
    assert h.attempt()[0] == 0
    h.k.settled[h.T] = "yes"
    h.switch(True)
    gc.collect()
    for more in ("-wal", "-shm"):
        Path(f"{h.new_db}{more}").unlink(missing_ok=True)
    RECORD[state](h.new_db)
    rc, out, err = h.run("kt-exec", "prodcheck", "status", "--order-id", h.k.orders[-1]["order_id"])
    f = json.loads(out)
    assert rc == 0 and (f["ticker"], f["filled"], f["settled"]) == (h.T, "1.00", True) and f["KEPT"].startswith("NOTHING of this"), err
    assert "Run this TODAY: sudo kt-exec-run prodcheck recheck" in f["TO_DO"] and ("RECORD" in f) is (state != "gone")


@pytest.mark.parametrize("column, kept", [("fills SET count", False), ("intents SET filled_count", True)])
def test_with_stage_b_on_a_figure_in_the_record_that_is_none_costs_the_follow_up_nothing_either(tmp_path, monkeypatch, column, kept):
    """Damage that no look at the record as a whole finds: it shows once the follow-up reckons with it. `kept`: the very settlement it
    shows is on record whole, and fits the order's fills: of a damaged record it is not said all the same that nothing is to be done."""
    h = Host(tmp_path, monkeypatch)
    assert h.attempt()[0] == 0
    h.k.settled[h.T] = "yes"
    if kept:
        assert h.run("kt-exec", "prodcheck", "recheck")[0] == 0
    h.switch(True)
    gc.collect()
    _sql(h.new_db, f"UPDATE {column} = 'x'")
    rc, out, err = h.run("kt-exec", "prodcheck", "status", "--order-id", h.k.orders[-1]["order_id"])
    f = json.loads(out)
    assert rc == 0 and (f["ticker"], f["filled"], f["settled"]) == (h.T, "1.00", True) and f["KEPT"] == "NOTHING of this", err
    assert f["TO_DO"].startswith(TODAY) and f["RECORD"] == "this machine's own record of Stage B cannot be read (MoneyError). Do not edit, move or delete it"


def test_a_damaged_record_is_not_said_to_keep_the_settlement_either_once_that_is_listed_no_more(tmp_path, monkeypatch):
    h = Host(tmp_path, monkeypatch)
    assert h.attempt()[0] == 0
    h.k.settled[h.T] = "yes"
    assert h.run("kt-exec", "prodcheck", "recheck")[0] == 0          # kept whole, and damaged since
    h.switch(True)
    gc.collect()
    _sql(h.new_db, "UPDATE fills SET count = 'x'")
    h.k.view = lambda route, rows: [] if route in (SETTLED, "/portfolio/positions") else rows
    rc, out, err = h.run("kt-exec", "prodcheck", "status", "--order-id", h.k.orders[-1]["order_id"])
    f = json.loads(out)
    assert rc == 0 and not f["settled"] and f["RECORD"].startswith("this machine's own record of Stage B cannot be read"), err
    assert f["TO_DO"].startswith(TODAY)


def test_with_stage_b_on_a_follow_up_of_another_order_of_the_account_says_nothing_against_the_record(tmp_path, monkeypatch):
    """One made by hand on the website, say: the record does not know it, and nothing is wrong with the record."""
    h = Host(tmp_path, monkeypatch)
    assert h.attempt()[0] == 0
    h.switch(True)
    mine, before = h.k.orders[-1], on_record(h)
    by_hand = h.k._order(mine["user"], None, "KXOTHER-27JAN01-T1", "by-hand", "canceled", D(1), D(0))
    rc, out, err = h.run("kt-exec", "prodcheck", "status", "--order-id", by_hand["order_id"])
    f = json.loads(out)
    assert rc == 0 and f["ticker"] == "KXOTHER-27JAN01-T1" and f["KEPT"].startswith("NOTHING of this: it read the exchange alone"), err
    assert "RECORD" not in f and "TO_DO" not in f and on_record(h) == before


def test_with_stage_b_on_a_follow_up_neither_uses_nor_writes_a_ledger_that_is_not_the_record(tmp_path, monkeypatch):
    """The pointer names the other user's ledger, as after a migration that was taken back. This one then is a copy of the record."""
    h = Host(tmp_path, monkeypatch)
    assert h.attempt()[0] == 0
    h.switch(True)
    h.k.settled[h.T] = "yes"
    h.pointer.write_text(json.dumps(dict(authoritative=str(h.old_db), id="r-1", by="test", ts=1)) + "\n")
    before = on_record(h)
    rc, out, err = h.run("kt-exec", "prodcheck", "status", "--order-id", h.k.orders[-1]["order_id"])
    f = json.loads(out)
    assert rc == 0 and f["settled"] is True and f["KEPT"].startswith("NOTHING of this: it read the exchange alone"), err
    assert "proof_recheck" not in f and "RECORD" not in f and on_record(h) == before


@pytest.mark.parametrize("status", [503, 429])
def test_with_stage_b_on_a_follow_up_whose_read_fails_asks_for_nothing_more(tmp_path, monkeypatch, status):
    """Its second look, at the exchange alone, is for a record that is broken here, and not for an exchange that does not answer."""
    h = Host(tmp_path, monkeypatch)
    assert h.attempt()[0] == 0
    h.k.settled[h.T] = "yes"
    h.switch(True)
    h.k.faults[("*", "GET", SETTLED)] = status
    n = len(h.k.log)
    rc, out, err = h.run("kt-exec", "prodcheck", "status", "--order-id", h.k.orders[-1]["order_id"])
    assert rc == 2 and h.k.log[-1][2].endswith(SETTLED) and [x[5] for x in h.k.log[n:]].count(status) == 1, out + err


@pytest.mark.parametrize("fault", [503, 429])
@pytest.mark.parametrize("on", [True, False], ids=["Stage B on", "Stage B off"])
def test_a_follow_up_whose_read_fails_says_that_nothing_of_it_is_kept_and_which_command_keeps_it(tmp_path, monkeypatch, on, fault):
    """Its list of settlements showed the market's on the first page, and the second page failed: there is no answer, nothing is on
    record, and the exchange does not list it for ever. The owner is not left with the error alone."""
    h = Host(tmp_path, monkeypatch)
    assert h.attempt()[0] == 0
    h.k.settled[h.T] = "yes"
    h.switch(on)
    good, before = h.k._settlement(h.k.keys[DATA], 0, h.T, "yes"), on_record(h)
    h.k.raw[("GET", SETTLED)] = lambda q: (fault, b"{}") if q.get("cursor") else (200, json.dumps(dict(settlements=[good], cursor="more")).encode())
    rc, out, err = h.run("kt-exec", "prodcheck", "status", "--order-id", h.k.orders[-1]["order_id"])
    assert rc == 2 and out == ("This read of the exchange failed: count on NOTHING of it being kept. If this is Stage B's order and its market may have settled, "
                               "run this TODAY: sudo kt-exec-run prodcheck recheck\n") and ("503" if fault == 503 else "rate limited") in err and on_record(h) == before, out + err
    h.k.raw.clear()
    h.switch(False)
    assert h.run("kt-exec", "prodcheck", "recheck")[0] == 0 and ("owner: kt prodcheck recheck", ev.SETTLEMENT) in on_record(h)
    rc, out, err = h.run("kt-exec", "prodcheck", "status", "--order-id", h.k.orders[-1]["order_id"])
    assert rc == 0 and json.loads(out)["settled"] is True, err       # an answer, and then nothing but the answer


@pytest.mark.parametrize("on", [True, False], ids=["Stage B on", "Stage B off"])
def test_a_follow_up_of_an_order_that_the_exchange_does_not_show_names_the_command_that_needs_no_order_id(tmp_path, monkeypatch, on):
    """A slip in the id, or an order that has left its list: the settlement of its market may be listed, and is not for ever."""
    h = Host(tmp_path, monkeypatch)
    assert h.attempt()[0] == 0
    h.k.settled[h.T] = "yes"
    h.switch(on)
    rc, out, err = h.run("kt-exec", "prodcheck", "status", "--order-id", "an-order-of-nobody")
    assert rc == 2 and out.startswith("The exchange shows no order of this id now: count on NOTHING of it being kept. If this is Stage B's order and its market "
                                      "may have settled, run this TODAY: sudo kt-exec-run prodcheck recheck\n") and "order not found on the exchange" in out + err
    h.switch(False)
    assert h.run("kt-exec", "prodcheck", "recheck")[0] == 0 and ("owner: kt prodcheck recheck", ev.SETTLEMENT) in on_record(h)


@pytest.mark.parametrize("fault", [404, 503, 429])
def test_with_stage_b_on_a_damaged_record_is_named_also_where_the_exchange_gives_no_answer_to_say_it_beside(tmp_path, monkeypatch, fault):
    """Stage B's own order is not shown any more (404), or its read fails: what is wrong with the record, and that it is to be left as
    it is, is said all the same."""
    h = Host(tmp_path, monkeypatch)
    assert h.attempt()[0] == 0
    h.switch(True)
    gc.collect()
    _sql(h.new_db, "UPDATE intents SET filled_count = 'x'")
    mine = h.k.orders[-1]["order_id"]
    h.k.faults[("*", "GET", f"/portfolio/orders/{mine}")] = fault
    rc, out, err = h.run("kt-exec", "prodcheck", "status", "--order-id", mine)
    assert rc == 2 and out.startswith("RECORD: this machine's own record of Stage B cannot be read (MoneyError). Do not edit, move or delete it\n" +
                                      ("The exchange shows no order of this id now" if fault == 404 else "This read of the exchange failed") + ": count on NOTHING"), out + err


def test_the_command_that_keeps_a_settlement_is_named_as_this_machine_runs_it_and_only_where_a_read_failed(capsys):
    for cfg, run in ((dict(pilot=dict(sender_state_dir="/made/up")), "sudo kt-exec-run prodcheck recheck"), (dict(pilot={}), "kt prodcheck recheck")):
        for why in (ExchangeError("made up"), RateLimited(429, "made up"), prodcheck.OrderNotShown("made up")):
            with pytest.raises(type(why)), cli._or_says_what_keeps_it(cfg):
                raise why
            assert capsys.readouterr().out.endswith("run this TODAY: " + run + "\n")
        with pytest.raises(prodcheck.CheckRefused), cli._or_says_what_keeps_it(cfg):
            raise prodcheck.CheckRefused("another order of the account")
        with cli._or_says_what_keeps_it(cfg):
            pass
        assert capsys.readouterr().out == ""


def test_with_stage_b_on_a_follow_up_of_an_attempt_that_is_not_proven_says_that_it_keeps_nothing(tmp_path, monkeypatch):
    """The order was answered, and the position could not be read after it, so there is no proof. Its follow-up shows the settlement
    and stores none of it: the owner is told so, and which two commands to run that day."""
    h = Host(tmp_path, monkeypatch)
    real = h.k._create
    h.k._create = lambda k, doc: (real(k, doc), h.k.faults.update({("*", "GET", "/portfolio/positions"): 503}))[0]
    h.attempt()
    h.k.faults.clear()
    h.k.settled[h.T] = "yes"
    before = on_record(h)
    h.switch(True)
    rc, out, err = h.run("kt-exec", "prodcheck", "status", "--order-id", h.k.orders[-1]["order_id"])
    f = json.loads(out)
    assert rc == 0 and f["settled"] and "proof_recheck" not in f and f["KEPT"] == "NOTHING of this" and on_record(h) == before, err
    assert f["TO_DO"].startswith(TODAY) and "run `sudo kt-exec-run prodcheck recover` the same day as well" in f["TO_DO"]
    h.switch(False)
    h.run("kt-exec", "prodcheck", "recheck")
    assert ("owner: kt prodcheck recheck", ev.SETTLEMENT) in on_record(h)


@pytest.mark.parametrize("path", LISTS)
def test_the_recovery_names_the_settlement_that_only_the_record_still_holds(tmp_path, monkeypatch, path):
    """The answer was lost, the order filled in part, and on the day of the settlement one list failed: no plan was made, and the
    owner's check kept the settlement. Listed no more, it makes no plan either; the owner is told that it is there."""
    h = Host(tmp_path, monkeypatch)
    h.k.asks[h.T] = [(D("0.15"), D("1"))]
    h.k.lose_ack_after_create = True
    h.k.faults[("*", "GET", "/portfolio/fills")] = 503
    assert h.attempt(count="2")[0] != 0
    h.k.faults.clear()
    h.k.settled[h.T] = "yes"
    h.k.faults[("*", "GET", path)] = 503
    assert h.run("kt-exec", "prodcheck", "recheck")[0] == 1
    h.k.faults.clear()
    shown = lambda: json.loads((out := h.run("kt-exec", "prodcheck", "recover")[1])[out.index("{"):out.rindex("}") + 1])  # noqa: E731
    d = shown()
    assert d["plan"] and "settlement_kept" not in d                  # still listed: that one makes the plan
    del h.k.settled[h.T]
    h.k.handed_off[h.T] = "archive"
    d = shown()
    assert not d.get("plan") and d["settlement_kept"].startswith("this record keeps the market's settlement as the exchange listed it earlier (yes, 1.0000)")


@pytest.mark.parametrize("where", ["while it is stored", "once an invalidation is on record"])
def test_what_a_recheck_that_is_ended_says_is_true_wherever_it_was(tmp_path, monkeypatch, handlers, where):
    """Ctrl-C inside the transaction that stores what was read, which then keeps nothing, and just after the proof was invalidated."""
    h = Host(tmp_path, monkeypatch)
    assert h.attempt()[0] == 0
    h.k.settled[h.T], before, fired = "yes", on_record(h), []
    name, mod = ("keep", ev) if where == "while it is stored" else ("invalidate", rec)
    if mod is rec:
        h.k._market_now = lambda m, real=h.k._market_now: dict(real(m), result="no")
    real = getattr(mod, name)

    def then(*a, **k):
        r = real(*a, **k)
        if not fired:
            fired.append(1)
            signal.raise_signal(signal.SIGINT)
        return r
    monkeypatch.setattr(mod, name, then)
    rc, out, err = h.run("kt-exec", "prodcheck", "recheck")
    assert rc == 1 and out.strip().endswith("STOPPED (SIGINT) before it could say what it found. Run this again; if the market has settled, today.")
    assert h.write(lambda led: bool(rec.current_invalidation(led))) is (mod is rec) and (on_record(h) == before) is (mod is ev)
    assert h.run("kt-exec", "prodcheck", "recheck")[0] == (1 if mod is rec else 0)


@pytest.mark.parametrize("bad_day", [False, True])
def test_the_settlement_of_an_attempt_that_is_not_proven_is_kept_too_and_closes_nothing(tmp_path, monkeypatch, bad_day):
    """Its answer was lost and it filled in part: then only the settlement can show that this was all, and the exchange
    archives none. The owner's command keeps it that day, also where a list of the order fails; `recover` alone closes."""
    h = Host(tmp_path, monkeypatch)
    h.k.asks[h.T] = [(D("0.15"), D("1"))]
    h.k.lose_ack_after_create = True
    h.k.faults[("*", "GET", "/portfolio/fills")] = 503
    assert h.attempt(count="2")[0] != 0
    h.k.faults.clear()
    h.k.settled[h.T] = "yes"
    oid = h.k.orders[-1]["order_id"]
    rc, out, err = h.run("kt-exec", "prodcheck", "status", "--order-id", oid)
    say = json.loads(out)["TO_DO"]
    assert "Run this TODAY: sudo kt-exec-run prodcheck recheck . " in say and "Where Stage B is not proven yet, run `sudo kt-exec-run prodcheck recover` the same day" in say
    if bad_day:
        h.k.faults[("*", "GET", "/historical/fills")] = 503
    before, n = h.write(lambda led: [tuple(r) for r in led.intents()]), len(h.k.log)
    rc, out, err = h.run("kt-exec", "prodcheck", "recheck")
    r = json.loads(out[out.index("{"):out.rindex("}") + 1])
    assert rc == 1 and r["verdict"] == "no_proof" and "  settlement       kept" in out and "prodcheck recover" in out, out + err
    assert {m for _k, m, *_ in h.k.log[n:]} == {"GET"} and not [p for _k, _m, p, *_ in h.k.log[n:] if p.endswith(("/orders", "/fills"))]
    assert h.write(lambda led: [tuple(x) for x in led.intents()]) == before and h.write(lambda led: led.halted()) and not h.write(prodcheck.stage_b_passed)
    assert {w for by, w in on_record(h) if "recheck" in by} == {ev.SETTLEMENT, ev.SETTLED_POSITION, ev.MARKET}
    rc, out, err = h.run("kt-exec", "status")
    assert r["kept_fingerprint"] in out
    h.k.faults.clear()
    n = len(h.k.log)
    with pytest.raises(prodcheck.CheckRefused):                      # the pilot's own check asks the exchange for nothing where there is no proof
        gc.collect()
        prodcheck.recheck_before_pilot(h.connect("prod"), str(h.new_dir), moment="preview")
    assert len(h.k.log) == n
    rc, out, err = h.run("kt-exec", "prodcheck", "recover")          # the same day: it shows how it ended, and no proof comes of it
    d = json.loads(out[out.index("{"):out.rindex("}") + 1])
    assert d["plan"] and rec.SETTLED_FIRST in json.dumps(d)


@pytest.mark.parametrize("whole", [True, False])
def test_no_proof_is_made_from_an_open_position_once_the_settlement_was_read(tmp_path, monkeypatch, whole):
    """The settlement was kept as evidence while nothing was proven. A later answer without it, and with the position still
    open, is an earlier state of the exchange's lists."""
    h = Host(tmp_path, monkeypatch)
    h.k.lose_ack_after_create = True
    h.k.faults[("*", "GET", "/portfolio/fills")] = 503
    assert h.attempt()[0] != 0
    h.k.faults.clear()
    look = lambda: h.write(lambda led: rec.inspect(h.connect("prod"), led))  # noqa: E731
    assert look().proof                                              # as long as the record knows of no settlement
    h.k.settled[h.T] = "yes"
    if whole:
        assert h.run("kt-exec", "prodcheck", "recheck")[0] == 1
    else:                                                            # a row of a list that was not read to its end is a row of it all the same
        good = h.k._settlement(h.k.keys[DATA], 0, h.T, "yes")
        h.k.raw[("GET", SETTLED)] = lambda q: (503, b"{}") if q.get("cursor") else (200, json.dumps(dict(settlements=[good], cursor="more")).encode())
        assert h.run("kt-exec", "prodcheck", "recheck")[0] == 1
        h.k.raw.clear()
    del h.k.settled[h.T]
    assert look().proof is None and look().unproven == rec.SETTLED_FIRST and h.write(lambda led: led.settlements()) == []


def test_a_follow_up_keeps_nothing_it_read_from_what_may_be_another_account(after):
    """The settlement is read first. It is kept only once the data key is shown to read the attempt's account."""
    w = after("open")
    w.settle()
    w.k.delete_key(DATA)
    w.k.delete_key(EXEC)
    w.k.add_key("exec-key-0002", name=EXEC_NAME, scopes=("read", "write::trade"), lock=0)
    w.use("data-key-0002")
    f = prodcheck.follow_up(w.api, w.led, w.led.intents()[0]["order_id"])
    assert f["proof_recheck"]["verdict"] == "refused" and "does not show the attempt's execution key" in f["proof_recheck"]["why"][0]
    assert ev.entries(w.led) == [] and not w.kept()["settlement"]


def test_the_settlement_a_follow_up_read_first_is_kept_although_its_second_reading_failed(after, monkeypatch):
    w = after("open")
    w.settle()
    real, asked = w.api.get_settlement, []

    def once(ticker):
        asked.append(ticker)
        if len(asked) > 1:
            raise ExchangeError("made up by this test")
        return real(ticker)
    monkeypatch.setattr(w.api, "get_settlement", once)
    f = prodcheck.follow_up(w.api, w.led, w.led.intents()[0]["order_id"])
    assert f["proof_recheck"]["verdict"] == "incomplete" and len(asked) == 2 and w.kept()["settlement"]


def test_a_settlement_that_only_the_first_read_of_a_follow_up_shows_makes_an_open_position_count_no_more(after):
    """One answer that says `settled` and calls the proof valid by the position as it was before would contradict itself: the second
    list is behind, and so is the position."""
    w = after("open")
    w.settle("yes")
    paid, real, asked = dict(w.k.settled), w.api.get_settlement, []
    del w.k.settled[T]                                               # as the lists were before it settled

    def first_alone(ticker):
        asked.append(ticker)
        w.k.settled.update(paid if len(asked) == 1 else {})
        try:
            return real(ticker)
        finally:
            w.k.settled.clear()
    w.api.get_settlement = first_alone
    w.k.log.clear()
    f = prodcheck.follow_up(w.api, w.led, w.led.intents()[0]["order_id"])
    assert len(asked) == 2 and f["settled"] is True and f["proof_recheck"]["verdict"] == "incomplete", f
    assert f["proof_recheck"]["incomplete"] == [f"this record saw before that {T} has settled, and its settlement is not in the settlement list now: a position that "
                                                "still shows would be an earlier state; check again later"]
    assert w.kept()["settlement"] and [x[2].endswith(f"/markets/{T}") for x in w.k.log].count(True) == 1      # and the market's own record is asked for once, not twice
    assert prodcheck.stage_b_passed(w.led) and not w.led.halted()
    del w.api.get_settlement
    assert w.check()["verdict"] == "incomplete" and "is incomplete: " in w.pilot()              # kept now: an open position counts no more, on any later day
    w.settle("yes")
    assert w.check()["verdict"] == "valid" and w.pilot() == "valid"


@pytest.mark.parametrize("own", [None, "yes"])
def test_a_follow_up_whose_two_reads_show_two_settlements_calls_neither_right_by_itself(after, own):
    """Nothing of the first one is on record yet when the second one is judged: what this very command was shown counts as well."""
    w, asked = after("open"), []
    w.settle("yes")
    listed(w, "yes", own)
    w.k.view = lambda route, rows: rows if route != SETTLED else (asked.append(1), rows if len(asked) > 1 else [dict(r, revenue=0) for r in other(rows)])[1]
    f = prodcheck.follow_up(w.api, w.led, w.led.intents()[0]["order_id"])
    assert len(asked) == 2 and f["settled"] is True and f["proof_recheck"]["verdict"] == ("valid" if own else "incomplete"), f
    if own is None:
        assert ["this record was shown another settlement of" in x for x in f["proof_recheck"]["incomplete"]] == [True] and w.pilot() != "valid"
    assert [e["record"]["market_result"] for e in ev.entries(w.led, ev.SETTLEMENT)] == ["no", "yes"]


def test_what_one_check_reads_twice_is_kept_once(after):
    """A follow-up reads the settlement, and its recheck reads it again: one record."""
    w = after("open")
    w.settle()
    assert prodcheck.follow_up(w.api, w.led, w.led.intents()[0]["order_id"])["proof_recheck"]["verdict"] == "valid"
    assert len([x for x in w.k.log if x[2].endswith("/portfolio/settlements")]) == 2
    assert [e["what"] for e in ev.entries(w.led)].count(ev.SETTLEMENT) == 1


def test_what_is_kept_already_is_not_called_unread_when_a_later_reading_fails(after):
    w = after("settled")
    assert w.check()["verdict"] == "valid" and w.kept()["settled position"] and w.kept()["market"]
    w.k.faults[("*", "GET", f"/markets/{T}")] = w.k.faults[("*", "GET", "/portfolio/positions")] = 503
    r = w.check()
    assert (r["verdict"], r.get("could_not_be_kept") or []) == ("valid", [])


def test_a_follow_up_that_read_the_settlement_and_was_then_refused_for_the_rate_limit_names_the_other_two(after):
    w = after("open")
    w.settle()
    w.k.faults[("*", "GET", "/historical/fills")] = 429
    f = prodcheck.follow_up(w.api, w.led, w.led.intents()[0]["order_id"])["proof_recheck"]
    assert f["verdict"] == "incomplete" and w.kept()["settlement"] and w.k.log[-1][2].endswith("/historical/fills")
    assert [x.split(" record: ")[0] for x in f["could_not_be_kept"]] == ["the settled position", "the market"]


def test_the_recheck_of_a_follow_up_names_what_it_could_not_read(after):
    w = after("open")
    w.settle()
    w.k.faults[("*", "GET", f"/markets/{T}")] = 503
    f = prodcheck.follow_up(w.api, w.led, w.led.intents()[0]["order_id"])
    assert f["proof_recheck"]["verdict"] == "valid" and f["proof_recheck"]["could_not_be_kept"][0].startswith("the market record: ") and w.kept()["settlement"]


def test_a_reinstatement_keeps_the_rows_it_judged_and_a_refused_one_keeps_nothing(after):
    w = after("open")
    w.settle()
    rec.invalidate(w.led, ["made up by this test"], {}, by="test")
    shown = rec.review(w.api, w.led)
    assert shown["cannot_reinstate"] == [] and ev.entries(w.led) == []                  # a review writes nothing at all
    with pytest.raises(rec.Refused, match="not the one the review shows now"):
        rec.reinstate(w.api, w.led, "REINSTATE nothing")
    assert ev.entries(w.led) == []
    assert rec.reinstate(w.api, w.led, shown["approval_phrase"])["reinstated"] and w.kept()["settlement"]
    assert {(e["by"], e["what"]) for e in ev.entries(w.led)} == {("reinstate-proof", x) for x in (ev.ORDER, ev.FILL, ev.SETTLEMENT, ev.SETTLED_POSITION, ev.MARKET)}


def test_a_recovery_that_is_applied_keeps_the_rows_it_judged(tmp_path, monkeypatch):
    """`prodcheck recover --apply` after a lost answer: another plan's code changes nothing and keeps nothing."""
    h = Host(tmp_path, monkeypatch)
    h.k.lose_ack_after_create = True
    h.k.faults[("*", "GET", "/portfolio/fills")] = 503
    assert h.attempt()[0] != 0
    h.k.faults.clear()
    before = on_record(h)
    gc.collect()
    led, api = L.Ledger(str(h.new_db), writer=True), h.connect("prod")
    try:
        code = rec.inspect(api, led).code
        assert code and {(e["by"], e["what"]) for e in ev.entries(led)} == before
        with pytest.raises(rec.Refused, match="makes another plan"):
            rec.apply(api, led, plan="0" * len(code), by="test")
        assert {(e["by"], e["what"]) for e in ev.entries(led)} == before
        rec.apply(api, led, plan=code, by="test")
        assert {(e["by"], e["what"]) for e in ev.entries(led)} - before == {("recover --apply", x) for x in (ev.ORDER, ev.FILL, ev.POSITION)}
    finally:
        led.close()


def test_the_owner_sees_what_is_kept_and_what_is_not(tmp_path, monkeypatch):
    h = Host(tmp_path, monkeypatch)
    assert h.attempt()[0] == 0
    rc, out, err = h.run("kt-exec", "prodcheck", "recheck")
    assert rc == 0 and "VALID" in out and "  settlement       NOT KEPT" in out and "  position         kept" in out and "Code of everything kept: " in out
    h.k.settled[h.T] = "yes"
    h.k.view = lambda route, rows: [{k: v for k, v in r.items() if k != "revenue_dollars"} for r in rows] if route == "/portfolio/settlements" else rows
    rc, out, err = h.run("kt-exec", "prodcheck", "recheck")
    assert rc == 1 and "  settlement       NOT KEPT WHOLE: read " in out and "; it gives no usable revenue_dollars\n" in out
    h.k.view = None
    rc, out, err = h.run("kt-exec", "prodcheck", "recheck")
    assert rc == 0 and "NOT KEPT" not in out and "VALID: the order, its fills and the market's settlement or position" in out
    assert [x for x in out.splitlines() if x.startswith("  settled position")][0].endswith("; kept as it came, compared with nothing")
    code = out.split("Code of everything kept: ")[1][:12]
    rc, out, err = h.run("kt-exec", "status")
    assert code in out and '"verdict": "valid"' in out
    h.k.handed_off[h.T] = "archive"
    rc, out, err = h.run("kt-exec", "prodcheck", "recheck")
    assert rc == 1 and "INCOMPLETE" in out and "is not accepted in its place" in out
    later = out.split("Code of everything kept: ")[1][:12]           # the archive's own copies are kept beside the others: another code
    rc, out, err = h.run("kt-exec", "status")
    assert '"verdict": "incomplete"' in out and later in out and code not in out
    assert "Code of everything kept: " + later in h.run("kt-exec", "prodcheck", "recheck")[1]      # nothing new was read: the code stays
    h.k.settled_position = {"fees_paid_dollars": "0.0300"}
    h.run("kt-exec", "prodcheck", "recheck")
    rc, out, err = h.run("kt-exec", "status")
    assert later not in out                                         # a record that differs is kept beside it: another code
