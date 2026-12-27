"""The hourly ladder against the PRIVATE handoff. Skipped where the handoff, its approval or the strategy environment
is absent (CI has none of them). The handoff's scenario is SYNTHETIC: nothing here is a market, and no test opens a
connection (conftest forbids it).

 1. The engine's restatement of the rule's choice of event and strikes (`ladder.hour_ladder`, `ladder.window`,
    `ladder.listing_problem`) against the frozen code's own, on made-up listings.
 2. The handoff's scenario with its ladder played as ORDER BOOKS on the ladder's own connection in place of candle
    files handed whole: the rule, reading books at each minute's end, reaches the handoff's own expected decisions and
    ledger; then the exchange "publishes" candles of which three differ from the books that were read (the handoff's
    own changed-candle fixture), and the record, the comparison and the re-pricing say exactly that.
 3. The delay study's own checks, at one delay.
"""
import bisect
import glob
import json
import os
import random
from datetime import datetime, timezone
from decimal import Decimal

import pytest
from kit import MS, NS

from kalshi_trading import cli, qualify
from kalshi_trading.modes import pilot_live, pilot_run
from kalshi_trading.modes import series_rehearsal as sr
from kalshi_trading.money import TickTable
from kalshi_trading.strategy import require_scope
from kalshi_trading.strategy_a import client, ladder, roll

D = Decimal
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ART = os.path.join(ROOT, "artifacts")
HAVE = (bool(glob.glob(os.path.join(ROOT, "artifacts", "IMPORT_RECORD-*.json")))
        and os.path.exists(os.path.join(ROOT, "artifacts", "PARITY_VERIFIED.json"))
        and os.path.exists(os.path.join(ROOT, ".venv-strategy", "bin", "python")))
pytestmark = pytest.mark.skipif(not HAVE, reason="the private handoff, its approval or the strategy environment is not present")
A, B = "SYN15M-A", "SYN15M-B"


def iso(s):
    return datetime.fromtimestamp(s, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# ------------------------------------------------------------------------------------------ 1. the window, restated
def made_up_listings(n, seed=20261121):
    """Listings of one to three events over two hours: strikes that open at different times (some after the minute
    read), events that close together (the later-opened one is the hour's ladder; two that opened together are
    refused), a strike exactly at K, K below and above every strike, an hour with no event."""
    rnd = random.Random(seed)
    base = 1795003200                                    # 18 November 2026, 12:00:00 UTC: outside the protected window
    cases = []
    for i in range(n):
        hours = [base + 3600, base + 7200]
        rows = []
        for e in range(rnd.choice((1, 1, 2, 2, 3))):
            close_s = rnd.choice(hours)
            opened = close_s - rnd.choice((3600, 3600, 7200, 5400))
            grid = [40000 + 250 * j for j in range(rnd.randint(2, 30))]
            for k in rnd.sample(grid, rnd.randint(max(1, len(grid) // 2), len(grid))):
                open_s = opened + rnd.choice((0, 0, 0, 0, 60, 600, 1800, 3000))
                rows.append({"event_ticker": f"SYNLAD-{i}E{e}", "ticker": f"SYNLAD-{i}E{e}-T{k:.2f}", "floor_strike": float(k), "open_time": iso(open_s),
                             "close_time": iso(close_s)})
        rnd.shuffle(rows)
        hour_s = rnd.choice(hours + [base + 10800]) if rnd.random() < 0.15 else rnd.choice(sorted({r["close_time"] for r in rows}))
        hour_s = hour_s if isinstance(hour_s, int) else int(datetime.strptime(hour_s, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).timestamp())
        strikes = sorted({r["floor_strike"] for r in rows})
        k = rnd.choice([rnd.choice(strikes), rnd.uniform(strikes[0], strikes[-1]), rnd.uniform(strikes[0], strikes[-1]), rnd.uniform(39000, 48000),
                        strikes[0] - 1, strikes[-1] + 1, rnd.choice(strikes) + 0.01])
        cases.append({"listing": rows, "hour_s": hour_s, "minute_end_s": base + 60 * rnd.randint(-10, 115), "k": k})
    return cases


def test_the_rules_window_as_the_engine_restates_it_is_the_frozen_codes_own(tmp_path):
    cases = made_up_listings(400)
    (tmp_path / "cases.json").write_text(json.dumps(cases))
    rep = client.run_ladder_study("windows", ART, str(tmp_path / "out.json"), repo_root=ROOT, cases=str(tmp_path / "cases.json"))
    answers = rep["answers"]
    assert len(answers) == len(cases) and rep["network_removed_for_the_run"] is True and rep["model_pin"].startswith("strategy-a-v1 outer=43df7dbed5b592de")
    seen = {"refused": 0, "no event": 0, "ten": 0, "fewer": 0, "none open": 0, "two events at the hour": 0}
    for c, frozen in zip(cases, answers):
        listing = roll.Ladder("SYNLAD")
        listing.on_listing(json.dumps({"markets": c["listing"]}), c["minute_end_s"] * NS)
        assert len(listing.strikes) == len(c["listing"])
        problem = ladder.listing_problem(listing.strikes)
        if "refused" in frozen:
            assert problem == ladder.NOT_DEFINED, (c, frozen)
            seen["refused"] += 1
            continue
        assert problem is None, (c, frozen)
        event, rows = ladder.hour_ladder(listing.strikes, c["hour_s"])
        got, below = ladder.window(rows, c["k"], c["minute_end_s"])
        assert event == frozen["event"], (c, frozen)
        assert [[t, k] for k, t, _ in got] == frozen["read"] and below == frozen["below"], (c, frozen, got)
        seen["no event" if event is None else ("none open" if not got else ("ten" if len(got) == 10 else "fewer"))] += 1
        seen["two events at the hour"] += len({m["event"] for m in listing.strikes.values() if m["close_s"] == c["hour_s"]}) > 1
    assert all(n >= 10 for n in seen.values()), seen           # every kind of case was met, many times


# ------------------------------------------------------------------------------------------ 2. books in place of candles
LEAD_S = 20                                              # each book comes to show its minute's closing quote this long before the minute's end


class Books:
    """The exchange's side of the scenario's hourly ladder, made up from the scenario's own candle rows, and the hook
    that plays it. Each strike's book shows, from 20 seconds before a minute's end, the quote its candle for that
    minute closes on, and goes on showing it until 20 seconds before the next minute's end for which it has a candle:
    so the book at each minute's last instant IS the scenario's candle. A strike gets its first snapshot when it first
    has a quote. Where the scenario has no candle for any strike (one minute: research's files had a hole there), the
    ladder's connection is down across that minute's end, which is how a live engine comes to have no row. Afterwards
    the "exchange" answers the requests for published candles from `published`."""

    def __init__(self, r, listing, candles, published):
        self.r, self.play, self.a = r, r.play, r.a
        self.listing = json.dumps({"markets": listing, "cursor": ""})
        self.quotes, self.ends = {}, {}
        for c in candles:
            self.quotes[(c["ticker"], int(c["end_period_ts"]))] = (c["yes_bid"]["close_dollars"], c["yes_ask"]["close_dollars"])
            self.ends.setdefault(c["ticker"], []).append(int(c["end_period_ts"]))
        for ends in self.ends.values():
            ends.sort()
        every = sorted({e for _, e in self.quotes})
        self.holes = [e for e in range(every[0], every[-1], 60) if e not in set(every)]
        self.published = published
        self.gen, self.seq, self.snapped, self.answered = 0, 0, set(), set()
        self.sent = {"snapshots": 0, "changes": 0, "candle_answers": 0, "candles": 0}

    def shown(self, ticker, s):
        """(bid, ask) the strike's book shows at the last instant of second `s`; None before its first quote."""
        ends = self.ends.get(ticker, [])
        i = bisect.bisect_right(ends, (s + LEAD_S) // 60 * 60)
        return None if i == 0 else self.quotes[(ticker, ends[i - 1])]

    @staticmethod
    def levels(q):
        bid, ask = q
        return ([[bid, "10.00"]] if D(bid) > 0 else []), ([[f"{1 - D(ask):.4f}", "10.00"]] if D(ask) < 1 else [])

    def __call__(self, r, s):
        base, play, out = s * NS, self.play, []
        if s == r.first_s:
            self.gen = 1
            play.up("kalshi_hourly", base - 900 * MS, 1)
            play.up("kalshi_hourly_rest", base - 899 * MS)
            play.up("kalshi_hourly_candles", base - 898 * MS)
        if s == r.first_s or s % 60 == 10:
            play.put("kalshi_hourly_rest", base - 850 * MS, self.listing)
        sub = self.a.subs["kalshi_hourly"]
        if s in self.holes:                                  # down from 0.3 s before the minute's end ...
            play.down("kalshi_hourly", base - 300 * MS, self.gen)
            self.snapped = set()
        elif s - 1 in self.holes:                            # ... to 0.3 s after it
            self.gen, self.seq = self.gen + 1, 0
            play.up("kalshi_hourly", base - 700 * MS, self.gen)
        elif sub.gen == self.gen:
            for n, t in enumerate(sorted(sub.ever["orderbook_delta"] - self.snapped)):
                q = self.shown(t, s - 1)
                if q is None:
                    continue                                 # no quote yet: its first snapshot comes with its first quote
                yes, no = self.levels(q)
                out.append((base - 600 * MS + n, {"market_ticker": t, "yes_dollars_fp": yes, "no_dollars_fp": no}, "orderbook_snapshot"))
                self.snapped.add(t)
                self.sent["snapshots"] += 1
            n = 0
            for t in sorted(self.snapped):
                was, now = self.shown(t, s - 1), self.shown(t, s)
                if was == now or any(stamp >= base - 600 * MS and msg["market_ticker"] == t for stamp, msg, _ in out):
                    continue
                for side, a, b in zip(("yes", "no"), self.levels(was), self.levels(now)):
                    for price, qty in b:
                        if [price, qty] not in a:
                            out.append((base - 300 * MS + n, {"market_ticker": t, "side": side, "price_dollars": price, "delta_fp": qty, "ts_ms": s * 1000 - 300}, "orderbook_delta"))
                            n += 1
                    for price, qty in a:
                        if [price, qty] not in b:
                            out.append((base - 300 * MS + n, {"market_ticker": t, "side": side, "price_dollars": price, "delta_fp": "-" + qty, "ts_ms": s * 1000 - 300}, "orderbook_delta"))
                            n += 1
        for stamp, msg, kind in sorted(out, key=lambda x: x[0]):
            self.seq += 1
            play.put("kalshi_hourly", stamp, json.dumps({"type": kind, "sid": 1, "seq": self.seq, "msg": msg}), gen=self.gen)
            self.sent["changes"] += kind == "orderbook_delta"
        want = self.a.backcheck.request()
        if want is not None and (want["market"], want["round"]) not in self.answered:
            self.answered.add((want["market"], want["round"]))
            markets = []
            for t in want["tickers"]:
                rows = [{k: v for k, v in self.published[(t, e)].items() if k != "ticker"} for e in range(want["start_ts"], want["end_ts"] + 1, 60) if (t, e) in self.published]
                markets.append({"market_ticker": t, "candlesticks": rows})
                self.sent["candles"] += len(rows)
            play.put("kalshi_hourly_candles", base - 200 * MS, json.dumps({"asked": want, "answer": {"markets": markets}}))
            self.sent["candle_answers"] += 1


def test_books_read_at_each_minutes_end_reach_the_handoffs_own_decisions_and_ledger_and_the_comparison_measures_what_was_published(tmp_path, capsys):
    pin = require_scope(ART, "offline-replay")
    path = pin["path"] if os.path.isabs(pin["path"]) else os.path.join(ROOT, pin["path"])
    sc = pilot_run.handoff_scenario(path)
    with open(os.path.join(path, "fixtures", "scenario", "expected.json")) as fh:
        expected = json.load(fh)
    t0 = sc["t0_ns"] // NS
    # The ladder leaves the files handed whole: its listing goes to the listing poll, its candles become books.
    listing = sc.pop("ladder_listing")
    candles = [c for rows in sc.pop("ladder_candles").values() for c in rows]
    # What the exchange "publishes" afterwards: the scenario's candles, with the handoff's own changed-candle fixture
    # applied (three strikes of the minute ending 10:42:00 close on other quotes than the books showed).
    change = next(x for x in sc["later_changes"] if "patch_candles" in x)
    changed = {(c["ticker"], int(c["end_period_ts"])): c for rows in change["patch_candles"].values() for _, c in rows}
    published = {(c["ticker"], int(c["end_period_ts"])): c for c in candles}
    assert len(changed) == 3 and all(k in published and published[k] != c for k, c in changed.items()) and {e for _, e in changed} == {t0 + 720}
    published.update(changed)

    state = tmp_path / "state"
    store = ladder.QuoteStore(str(state / "shadow" / "ladder.db"))
    ticks = TickTable.from_rows([{"start": D(a) * sr.PRICE_UNIT, "end": D(b) * sr.PRICE_UNIT, "step": D(s) * sr.PRICE_UNIT} for a, b, s in sc["price_grid"]])
    core = client.Core(ART, repo_root=ROOT, use="offline-replay")
    sim = sr.InlineSim(core.worker)                      # the frozen simulation in the same strategy process, when each market is reported
    try:
        r = sr.Rehearsal(sc, core=core, view=lambda market: client.StrategyA(market, core=core), series="SYN15M", label="TEST on the handoff's SYNTHETIC scenario",
                         phase="paper", state_dir=str(state), sim=sim, fees=sr._rehearsal_fees("SYN15M"), ticks=ticks,
                         also_readers=("kalshi_hourly",), also_pollers=("kalshi_hourly_rest", "kalshi_hourly_candles"), ladder_series="SYNBTCD", ladder_store=store)
        world = Books(r, listing, candles, published)
        assert world.holes == [t0 + 540]                                              # the scenario has no candle of any strike for the minute ending 10:39:00
        out = r.run_all(world, until_s=t0 + 1800 + 130)
        against = {t: sr.against_handoff(expected, d["market"], d["result"], d["record"]) for t, d in sorted(r.details.items())}
    finally:
        sim.close()
        core.close()
    assert sr.rehearsal_problems(out, phase="paper") == [] and [m["ticker"] for m in out["markets"]] == [A, B] and out["can_send_orders"] is False

    # ---- decision for decision and order for order, the handoff's own expected output: from books, not from candle files
    want = {A: 192, B: 134}
    for ticker, c in against.items():
        assert c["result"] == "PASS" and c["seconds_compared"] == 900 == c["seconds_identical"] and c["earliest_different_decision"] is None, c
        assert c["orders_in_the_handoffs_ledger"] == want[ticker] == c["orders_in_the_runs_frozen_ledger"] == c["orders_identical"] and c["earliest_different_order"] is None, c
    totals = expected["ledgers"][sr.PRIMARY]["totals"]
    assert D(out["paper"]["frozen_pnl"]) == D(str(totals["net_dollars_direct_member"])) and out["paper"]["frozen_orders"] == totals["orders"] == 326
    a, b = out["markets"]
    assert a["safeguard_blocks"] == b["safeguard_blocks"] == 0 and a["paper_stopped"] == b["paper_stopped"] == "cap"

    # ---- what the rule was handed is the scenario's candles, read from the books at each minute's last instant
    reads = {(x["market"], x["end_s"]): x for x in store.reads()}
    assert sorted(reads) == [(A, t0 + 60 * i) for i in range(15)] + [(B, t0 + 900 + 60 * i) for i in range(15)]
    grid = [f"SYNBTCD-H11-T{48000 + 250 * i:.2f}" for i in range(17)]
    for (market, e), x in reads.items():
        assert [t for t, _ in x["tickers"]] == (grid[3:13] if market == A else grid[4:14]) and x["below"] == 5 and x["young"] == [] and x["hour_s"] == t0 + 1800
        assert x["strike"] == sc["contract"]["strike_A" if market == A else "strike_B_and_settlement_of_A"]
        if e == t0 + 540:
            assert not x["whole"] and set(x["unknown"].values()) == {"no connection to the hourly ladder"} and len(x["unknown"]) == 10
            assert all(store.quote(t, e) is None for t in grid)
        else:
            assert x["whole"] and x["unknown"] == {}
            for t, _ in x["tickers"]:
                q = store.quote(t, e)
                assert (q["bid"], q["ask"]) == world.quotes[(t, e)] and q["state"] == "two-sided"
    # a market's report: the ladder judged in every second with a strike, whole in all but the minute without a candle, where the rule has no value either
    assert (a["inputs"]["seconds_the_ladder_read_was_judged"], a["inputs"]["seconds_the_ladder_read_was_whole"]) == (898, 838)
    assert (b["inputs"]["seconds_the_ladder_read_was_judged"], b["inputs"]["seconds_the_ladder_read_was_whole"]) == (888, 888)       # no strike in B's first ten seconds
    assert a["inputs"]["seconds_with_a_ladder_value"] == 838 and b["inputs"]["seconds_with_a_ladder_value"] == 888
    assert a["inputs"]["seconds_with_a_ladder_value_from_a_read_that_was_not_whole"] == 0 == b["inputs"]["seconds_with_a_ladder_value_from_a_read_that_was_not_whole"]
    assert a["inputs"]["why_the_ladder_read_was_not_whole"] == {"no connection to the hourly ladder": 60}
    lad = out["hourly_ladder"]
    assert lad["connections_that_ended_with_books_held"] == 1 and lad["numbering_breaks"] == 0 and lad["errors"] == []
    assert lad["reader"]["rows_kept_back_in_a_strikes_first_minute"] == 0 and lad["reader"]["books_held_ahead_of_their_open"] == 0

    # ---- the published candles, fetched after each market's close, against what was read
    pub = lad["published_candles"]
    assert (pub["requests_planned"], pub["requests_answered"], pub["candles_seen_again"], pub["candles_refused_as_protected"]) == (2, 2, 0, 0)
    assert pub["candles_stored"] == 140 + 150 == store.sizes()["candles"]              # ten strikes, fourteen and fifteen minutes with a candle
    rep = ladder.reconcile(store)
    assert (rep["market_minutes"], rep["market_minutes_read_whole"], rep["market_minutes_not_fetched_yet"], rep["market_minutes_compared"]) == (30, 29, 0, 30)
    assert rep["strikes"] == {"equal": 287, "both differ": 3, "no live quote, no candle": 10} and rep["strikes_compared"] == 300
    assert rep["market_minutes_with_every_strike_equal"] == 28 and rep["market_minutes_with_the_two_strikes_around_K_equal"] == 28
    assert rep["by_position_from_K"]["-1"] == {"equal": 28, "both differ": 1, "no live quote, no candle": 1} == rep["by_position_from_K"]["1"]
    assert rep["by_position_from_K"]["2"] == {"equal": 28, "both differ": 1, "no live quote, no candle": 1} and rep["by_position_from_K"]["3"] == {"equal": 29, "no live quote, no candle": 1}
    assert rep["market_minutes_where_the_listing_as_last_seen_gives_other_strikes"] == 0 and rep["market_minutes_with_a_strike_in_its_first_minute"] == 0
    assert {x["minute_end"] for x in rep["examples"]} == {t0 + 720} and {x["ticker"] for x in rep["examples"]} == {t for t, _ in changed}
    assert sum(rep["difference_of_the_bid"].values()) == 3 == sum(rep["difference_of_the_ask"].values()) and rep["candles_that_changed_between_fetches"] == 0
    # the pilot's gate reads the same record: a strike handed to the rule without a published quote would block, and so
    # do quotes that differ: a completed comparison does not qualify them; how many to accept is the owner's setting (0)
    store.flush()
    blockers, shown = pilot_live.ladder_evidence(str(state), out["markets"])
    assert blockers == ["hourly ladder: 3 of the 300 strike(s) compared had a minute-end quote other than the exchange's published candle"
                        ". 0 accepted: a completed comparison does not qualify a ladder whose quotes differ, and how much difference is "
                         "acceptable is the owner's decision (a provisional setting)"] and shown["strikes"] == rep["strikes"]
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(pilot_live, "LADDER_DIFFERENCES_ACCEPTED", 3)
        assert pilot_live.ladder_evidence(str(state), out["markets"])[0] == []
    LOOK_BACK = "decision second(s) from its first eligible decision"
    fa, fb = pilot_live._market_faults(a), pilot_live._market_faults(b)
    ca, cb = qualify.faults(a, "paper"), qualify.faults(b, "paper")              # the launch criteria's own faults, asserted apart (below)
    assert [f for f in fa if LOOK_BACK not in f and f not in ca] == ["the hourly ladder was not read whole in 60 second(s)"]
    assert [f for f in fb if LOOK_BACK not in f and f not in cb] == []
    # the stricter qualification (Prompt 17): the rehearsal starts 139 s before the first market; neither of its two markets
    # had the index's hour received unbroken, so neither counts toward the eight (their records are diagnostic)
    assert any(LOOK_BACK in f for f in fa) and any(LOOK_BACK in f for f in fb)

    # ---- the launch criteria (qualify.py, Prompt 26) on the same two markets, from the REAL strategy process's own rows
    # and the frozen fill code's own states. The handoff's scenario carries about eleven days of spot minutes, not the
    # sixty-three whole UTC days and the minute before them: the frozen code gives a finite value on that history (the
    # registered method allows it), and the launch criteria count no second of it. Neither market counts.
    qa, qb = a["qualification"], b["qualification"]
    day = t0 // 86400 * 86400
    need_a = 63 * 1440 + 1 + (t0 - day) // 60                 # sixty-three whole days, the minute before them, the day's own so far
    assert need_a == 91351
    for q, need, held in ((qa, need_a, 16470), (qb, need_a + 15, 16485)):
        assert (q["rules"], q["phase"]) == (qualify.RULES, "paper")
        assert q["schedule"]["expected"] == 898 and q["schedule"]["left_out"] == {"seconds 898 to 899: after the frozen rule's last decision second (897)": 2}
        m = q["model"]
        assert (m["expected"], m["decided_by_this_run"], m["with_a_row"], m["on_time"], m["on_a_whole_history"], m["covered"]) == (898, 898, 898, 898, 0, 0)
        h = q["history"]["at_open"]                             # the wrapper's own count of the minutes the frozen clock read there
        assert (h["minutes_needed"], h["minutes_held"]) == (need, held)
        assert h["first_minute_missing_s"] == day - 63 * 86400 - 60 and q["history"]["scheduled_seconds_on_a_whole_history"] == 0
        assert q["options"]["current"] == 898 and q["options"]["first_not_current"] is None
        # the frozen fill code itself read the book at every scheduled second, whatever the number of orders: the
        # handoff's stream is in the exchange's own text (no change went the slow way, none lacked the exchange's stamp)
        fb_ = q["frozen_book"]
        assert (fb_["expected"], fb_["readable"], fb_["unavailable"], fb_["closed"], fb_["first_not_readable"]) == (898, 898, 0, 0, None)
        assert (fb_["tape"]["snapshots"], fb_["tape"]["changes_without_a_stamp"], fb_["tape"]["slow_path"], fb_["tape"]["sequence_gaps"]) == (2, 0, 0, 0)
    assert qa["model"]["with_a_finite_value"] == 898 and qa["model"]["not_covered"] == {"the spot history the value was computed on was not whole": 898}
    # B's strike is A's settlement, known ten seconds into B: no value in those seconds by the frozen rule's own design
    # (LAUNCH_CRITERIA.md, "where the criteria are stricter than the frozen rule")
    assert qb["model"]["with_a_finite_value"] == 888 and qb["model"]["not_covered"] == {
        "no finite value in [0, 1]": 10, "the spot history the value was computed on was not whole": 888}
    assert qa["frozen_orders"] == {"unit": "orders given to the frozen one-second code", "attempted": 192, "readable": 192, "filled": 154, "partial": 4,
                                   "readable_no_fill": 34, "unavailable": 0, "closed": 0, "accepted_unavailable": 0}
    assert qb["frozen_orders"] == {"unit": "orders given to the frozen one-second code", "attempted": 134, "readable": 134, "filled": 129, "partial": 0,
                                   "readable_no_fill": 5, "unavailable": 0, "closed": 0, "accepted_unavailable": 0}
    assert (qa["decisions"]["with_a_side"], qa["decisions"]["abstained"], qb["decisions"]["with_a_side"], qb["decisions"]["abstained"]) == (192, 706, 134, 764)
    assert [part for part, _ in qualify.judge(a, "paper")] == ["model", "history"] == [part for part, _ in qualify.judge(b, "paper")]
    assert len(ca) == 2 == len(cb) and "on a whole history 0" in ca[0] and "16470 of the 91351 minutes" in ca[1] and "16485 of the 91366 minutes" in cb[1]
    assert set(ca) <= set(fa) and set(cb) <= set(fb)                              # and the pilot's gate gives the judge's reasons for both

    # ---- and re-priced by the frozen code in the strategy environment: the rows handed against the candles published
    store.close()
    cfg = tmp_path / "kt.toml"
    cfg.write_text(f'state_dir = "{state}"\nartifacts_dir = "{ART}"\n')
    capsys.readouterr()
    assert cli.main(["--config", str(cfg), "ladder", "revalue", "--out", str(tmp_path / "revalue.json")]) == 0
    said = capsys.readouterr().out
    assert "the record reproduced the run's own numbers: PASS (1786 seconds checked, 0 did not)" in said and "MODEL PIN: strategy-a-v1 outer=43df7dbed5b592de" in said
    assert "decisions: as handed 326, as published 326; the same 326; only as handed 0; only as published 0; changed 0" in said
    assert f"{A}: ladder value differs in 60 of 898 seconds; decisions that differ 0" in said and "not a fill simulation" in said
    with open(tmp_path / "revalue.json") as fh:
        rv = json.load(fh)
    with open(state / "shadow" / "ladder-export.json") as fh:                         # the export the command made on the way
        ex = json.load(fh)
    assert sorted(ex["markets"]) == [A, B] and [len(m["minutes"]) for m in ex["markets"].values()] == [15, 15] and len(ex["hours"][str(t0 + 1800)]["listing"]) == 17
    assert [len(x["handed"]) for x in ex["markets"][A]["minutes"]] == [10] * 9 + [0] + [10] * 5
    assert rv["reproduced"] == {"seconds_checked": 1786, "seconds_that_did_not_reproduce": 0, "earliest": None, "result": "PASS"}      # the record gives back the run's own numbers
    assert (rv["markets"], rv["seconds"], rv["published_side_notes"]) == (2, 1786, {})
    lv = rv["ladder_value"]
    assert (lv["seconds_with_one_as_handed"], lv["seconds_with_one_as_published"], lv["both"], lv["only_as_handed"], lv["only_as_published"]) == (1726, 1726, 1726, 0, 0)
    # the handoff's own word on its changed candle: sixty rows differ (the seconds that read that minute) and no decision does
    assert change["first_second_that_may_differ_s"] == t0 + 720
    told = next(x for x in expected["later_changes"] if x["name"] == change["name"])
    assert told["rows_that_differ"] == 60 and told["decisions_that_differ"] == []
    assert lv["both_and_equal"] == 1726 - 60 and sum(lv["difference_by_size"].values()) == 60 and lv["largest_difference"] > 0
    assert rv["by_market"] == [{"market": A, "seconds": 898, "seconds_where_the_ladder_value_differs": 60, "decisions_as_handed": 192, "decisions_as_published": 192,
                                "decisions_that_differ": 0}]
    dec = rv["decisions"]
    assert (dec["seconds_judged"], dec["as_handed"], dec["as_published"], dec["same"], dec["only_as_handed"], dec["only_as_published"], dec["changed"]) == (1786, 326, 326, 326, 0, 0, 0)
    assert dec["if_filled_in_full_at_the_limit"]["published_minus_handed"] == 0 and dec["if_filled_in_full_at_the_limit"]["markets_without_a_result_left_out"] == 0
    assert rv["network_removed_for_the_run"] is True and rv["model_pin"].startswith("strategy-a-v1 outer=43df7dbed5b592de")


# ------------------------------------------------------------------------------------------ 3. the delay study's own checks
def test_the_delay_study_checks_itself_against_complete_reruns_of_the_chain(tmp_path, capsys):
    """DEVELOPMENT ONLY, on the handoff's SYNTHETIC scenario, at one made-up delay (the whole study is `kt ladder
    sensitivity`). The numbers say how the study behaves, nothing about any market."""
    cfg = tmp_path / "kt.toml"
    cfg.write_text(f'state_dir = "{tmp_path / "state"}"\nartifacts_dir = "{ART}"\n')
    assert cli.main(["--config", str(cfg), "ladder", "sensitivity", "--delays", "30"]) == 0
    said = capsys.readouterr().out
    assert said.startswith("DEVELOPMENT ONLY: the handoff's SYNTHETIC scenario") and "the study's own checks: PASS" in said and "no number here is evidence about any market" in said
    with open(tmp_path / "state" / "rehearsal" / "ladder-sensitivity.json") as fh:
        rep = json.load(fh)
    assert rep["self_checks"] == "PASS" and rep["delays_s"] == [30] and "SYNTHETIC" in rep["what"]
    base = rep["without_a_delay"]
    assert base["equals_the_handoffs_ledger"] is True and (base["seconds"], base["seconds_with_a_ladder_value"], base["orders_decided"]) == (1796, 1726, 326)
    late, stale = rep["late"][0], rep["stale"][0]
    # rows handed 30 s late: the rule has no ladder value in the first 30 seconds of every minute, and nothing else changes
    assert late["seconds_waiting_for_their_minute"] == 900 and late["a_waiting_second_had_a_ladder_value_or_an_order"] is False
    assert late["a_second_that_was_not_waiting_differs"] is False and late["seconds_whose_ladder_value_changed"] == 0 and late["decisions_gained"] == 0
    assert (late["seconds_with_a_ladder_value"], late["orders_decided"], late["decisions_lost"]) == (866, 138, 188)
    # rows on time showing the quote of 30 s earlier: every second keeps a value, and the value moves
    assert (stale["seconds_with_a_ladder_value"], stale["seconds_that_lost_their_ladder_value"]) == (1726, 0) and stale["seconds_whose_ladder_value_changed"] > 0
    assert (stale["orders_decided"], stale["decisions_lost"], stale["decisions_gained"], stale["decisions_changed"]) == (186, 152, 12, 0)
    check = rep["revalue_against_complete_reruns"]
    assert check["result"] == "PASS" and check["seconds_where_the_handed_run_differs_from_the_chain"] == 0 == check["seconds_where_the_published_run_differs_from_the_chain"]
    assert check["decisions"] == {"as_handed": 326, "as_published": 186, "same": 174, "only_as_handed": 152, "only_as_published": 12, "changed": 0}
