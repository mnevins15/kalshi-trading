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
import sqlite3
import subprocess
import sys
import time
from decimal import Decimal as D
from pathlib import Path

import pytest

from strict_kalshi import ABSENT, StrictKalshi
from test_prodcheck_review import DATA, EXEC, EXEC_NAME, Host
from kalshi_trading import kalshi_client as kc, keyscope, ledger as L, stage_b_evidence as ev, stage_b_record as sbr
from kalshi_trading.exchange import ExchangeError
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


@pytest.mark.parametrize("fault,say", [(503, "the settlement: ExchangeError"), (429, "the settlement: not read, because the exchange refused")])
def test_a_settlement_that_cannot_be_read_is_named_as_still_to_be_kept(after, fault, say):
    w = after("open")
    w.settle()
    w.k.faults[("*", "GET", "/portfolio/orders")] = 503              # then it is asked for by itself
    w.k.faults[("*", "GET", "/portfolio/settlements")] = fault
    r = w.check()
    assert r["verdict"] == "incomplete" and len(r["could_not_be_kept"]) == 1 and r["could_not_be_kept"][0].startswith(say)
    assert w.asked[-1][0] == "/portfolio/settlements" and not w.kept()["settlement"]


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
    assert r["verdict"] == "incomplete" and say in r["incomplete"][0] and not w.led.halted() and w.kept()["settlement"]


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
    """Two records that differ only in the settlement the candidate kept show two codes."""
    w, other = after("settled"), after("open")
    for x in (w, other):
        x.led.db.execute("UPDATE fills SET raw='{}'")               # the two attempts' own ids aside
    assert ev.fingerprint(w.led, w.led.intents()[0]) != ev.fingerprint(other.led, other.led.intents()[0])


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
    assert {(e["by"], e["what"]) for e in ev.entries(w.led)} == {("reinstate-proof", x) for x in (ev.ORDER, ev.FILL, ev.SETTLEMENT)}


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
    assert rc == 1 and "  settlement       NOT KEPT WHOLE: read " in out and "; it does not state revenue_dollars\n" in out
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
    rc, out, err = h.run("kt-exec", "status")
    assert '"verdict": "incomplete"' in out and code in out         # the archive shows the same records: the code stays
    h.k.settled_position = {"fees_paid_dollars": "0.0300"}
    h.run("kt-exec", "prodcheck", "recheck")
    rc, out, err = h.run("kt-exec", "status")
    assert code not in out                                          # a record that differs is kept beside it: another code
