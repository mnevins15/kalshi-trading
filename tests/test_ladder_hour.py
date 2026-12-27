"""A whole hour of the hourly ladder through the connection runner, on MADE-UP messages with the scripted stand-in.

Five 15-minute markets one after the other, each with its own strike (the index at its open), across the hour's
rollover: four look to the event closing at 13:00, the fifth to the one closing at 14:00, which opens at 13:00 sharp.
The exchange's side of the ladder is made up here (`Hourly`): 41 strikes an event, a listing a minute, a snapshot for
every strike a connection has just been told it carries, each book's bid moving a cent every 97 seconds, and the
"published candles" answered afterwards from what each book showed at each minute's last instant. On the way:

  12:07:00   one change is stamped by the exchange 5 ms before the minute's end and received 400 ms after it
  12:20:30   the ladder's connection is down for 40 seconds, across a minute's end
  12:33:10   the listing poll first shows a strike that had been open all along, inside the third market's window
  12:36:59   a message is lost on the ladder's connection; a new connection follows three seconds later
  12:47:30   a strike opens inside the hour, inside the fourth market's window
  13:00:00   the next hour's event opens, at the very minute the fifth market first reads it

What is shown: the ten strikes around each market's own strike are held before the rule reads them and are read at
every minute's end from what had been received by then; a read that was not whole, or held a strike in its first
minute, blocks the orders decided on it and nothing else; the record, the published candles and the comparison of the
two say exactly what was made to differ. Nothing here is a market, and no test opens a connection (conftest forbids it).
"""
import json
from decimal import Decimal

import pytest
from kit import MS, NS, T0

from kalshi_trading import qualify
from kalshi_trading.modes import pilot_live, series, standin
from kalshi_trading.modes import series_rehearsal as sr
from kalshi_trading.money import TickTable
from kalshi_trading.strategy_a import ladder, live

D = Decimal
OPEN = T0 + 3000                                     # 12:00:00 UTC on 18 November 2026: outside the protected window
H13, H14 = OPEN + 3600, OPEN + 7200
EV13, EV14 = "SYNLAD-H13", "SYNLAD-H14"
MARKETS = [f"{standin.SERIES}-{x}" for x in "ABCDE"]
K = dict(zip(MARKETS, (50100.0, 50400.0, 49800.0, 51200.0, 50600.0)))       # each market's strike: the index at its open
GRID = [45000 + 250 * i for i in range(41)]          # 45000 ... 55000
LATE_OPEN = (51500, OPEN + 2850)                     # this strike of the 13:00 event opens at 12:47:30
LATE_LISTED = (48750, OPEN + 1990)                   # this one was open all along; the listing poll shows it from 12:33:10
DOWN = (OPEN + 1230, OPEN + 1270)                    # 12:20:30 to 12:21:10: no connection to the ladder
BREAK_S = OPEN + 2219                                # 12:36:59: a message is lost. The engine asks for fresh books on the same connection;
                                                     # this exchange does not send them, and the engine ends the connection ten seconds later
LATE_CHANGE = (50000, OPEN + 420)                    # this strike's ask falls a cent just before 12:07:00, and the engine hears of it after
# second of each market -> (side, limit, modelled value). In B the last two fall in the minute read without a
# connection; in C the third falls in the seconds after the listing named a strike no book was held for; in D it
# falls in the minute whose window holds the strike that had just opened.
SCRIPT = {60: ("yes", "0.55", "0.60"), 61: ("yes", "0.55", "0.60"), 200: ("no", "0.50", "0.55"), 365: ("yes", "0.55", "0.60"), 366: ("no", "0.50", "0.55")}
NOT_WHOLE, YOUNG = live.SAFEGUARD_KINDS["ladder"], live.SAFEGUARD_KINDS["young"]


def tk(event, k):
    return f"{event}-T{k:.2f}"


def iso(s):
    from datetime import datetime, timezone
    return datetime.fromtimestamp(s, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def index_at(s):
    """The made-up index: a straight line from each market's strike to the next one's."""
    knots = [(OPEN - 3600, K[MARKETS[0]])] + [(OPEN + 900 * i, K[m]) for i, m in enumerate(MARKETS)] + [(OPEN + 99_999, K[MARKETS[-1]])]
    for (a, x), (b, y) in zip(knots, knots[1:]):
        if a <= s <= b:
            return round(x + (y - x) * (s - a) / (b - a), 2)
    raise ValueError(s)


def scenario():
    """The stand-in's five markets, with two things made as they are live: a 15-minute market's strike is in the
    listing only from its open, and the index is on Kalshi's stream once a second."""
    sc = standin.series_scenario(5, t0_s=OPEN)
    opens = {m: OPEN + 900 * i for i, m in enumerate(MARKETS)}
    rest = []
    for at, conn, raw in sc["kalshi_rest"]:
        d = json.loads(raw)
        for row in d["markets"]:
            row["floor_strike"] = K[row["ticker"]] if OPEN + at >= opens[row["ticker"]] else ""
        rest.append([at, conn, json.dumps(d)])
    sc["kalshi_rest"] = rest
    first, last = int(min(e[0] for e in sc["kalshi_ws"])), int(max(e[0] for e in sc["kalshi_ws"]))
    for n, s in enumerate(range(first, last + 1), start=1):
        sc["kalshi_ws"].append([s + 0.1, 1, json.dumps({"type": live.INDEX_TYPE, "sid": 7, "seq": n, "msg": {
            "index_id": "SYNIDX", "data": {"value": f"{index_at(OPEN + s):.2f}"}}})])
    sc["kalshi_ws"].sort(key=lambda e: e[0])
    return sc


class LadderCore(standin.ScriptedCore):
    """The stand-in, saying of each second what the frozen code says of it: the hour of the ladder it looks to, the
    minute it read, and the strike its window is taken around (none in a market's first three seconds)."""

    def step(self, ts):
        fresh = self.stepped is None or ts // 1000 > self.stepped
        rows = super().step(ts)
        if rows and fresh:
            t = ts // 1000
            for ticker, r in rows.items():
                r.update(hourly_close_s=-(-self.markets[ticker][1] // 3600) * 3600, minute_read_end_s=t // 60 * 60,
                         strike_from_the_frame=None if r["second"] < 3 else K[ticker], has_ladder=True)
        return rows


class Hourly:
    """The exchange's side of the hourly ladder, made up, and the hook that plays it into the connection runner."""

    def __init__(self, r):
        self.r, self.play, self.a = r, r.play, r.a
        self.strikes = {}
        for event, close_s, open_s in ((EV13, H13, H13 - 7200), (EV14, H14, H13)):       # the 14:00 event opens as the 13:00 one closes
            for i, k in enumerate(GRID):
                self.strikes[tk(event, k)] = {"event": event, "strike": k, "close_s": close_s, "i": i,
                                              "open_s": LATE_OPEN[1] if (event, k) == (EV13, LATE_OPEN[0]) else open_s,
                                              "shown_s": LATE_LISTED[1] if (event, k) == (EV13, LATE_LISTED[0]) else 0}
        self.gen, self.seq, self.snapped, self.answered = 0, 0, set(), set()
        self.drops = 0                                       # new connections the engine asked for
        self.sent = {"listings": 0, "snapshots": 0, "changes": 0, "candle_answers": 0, "candles": 0}
        self.wanted_at = {}                                  # second -> the strikes held then (a probe)

    # ---- what the exchange shows
    def raised(self, ticker, s):
        """Whether the strike's bid stands a cent higher at second `s`: every 97 seconds it changes, each strike at its own."""
        return ((s + 13 * self.strikes[ticker]["i"]) // 97) % 2 == 1

    def levels(self, ticker, s):
        """The book at the last instant of second `s`: None before the strike has a quote (two seconds after it opens)
        and from its close; else ([yes levels], [no levels])."""
        m = self.strikes[ticker]
        if s < m["open_s"] + 2 or s >= m["close_s"]:
            return None
        bid = D("0.90") - D("0.02") * m["i"]
        yes = [[f"{bid:.4f}", "10.00"]] + ([[f"{bid + D('0.01'):.4f}", "5.00"]] if self.raised(ticker, s) else [])
        no = [[f"{1 - bid - D('0.04'):.4f}", "10.00"]]
        if (m["event"], m["strike"]) == (EV13, LATE_CHANGE[0]) and s >= LATE_CHANGE[1]:
            no.append([f"{1 - bid - D('0.03'):.4f}", "5.00"])                         # a better NO bid: the YES ask a cent lower
        return yes, no

    def quote(self, ticker, s):
        """(bid, ask) at the last instant of second `s`, or None: what a candle ending then would close on."""
        got = self.levels(ticker, s)
        return None if got is None else (max(p for p, _ in got[0]), f"{1 - max(D(p) for p, _ in got[1]):.4f}")

    def listing(self, s):
        return json.dumps({"markets": [{"ticker": t, "event_ticker": m["event"], "floor_strike": m["strike"], "open_time": iso(m["open_s"]),
                                        "close_time": iso(m["close_s"])} for t, m in self.strikes.items() if m["shown_s"] <= s], "cursor": ""})

    # ---- the hook: what the ladder's sources would have handed over in the second before `s`
    def __call__(self, r, s):
        base, play, out = s * NS, self.play, []
        if s == r.first_s:
            self.gen = 1
            play.up("kalshi_hourly", base - 900 * MS, 1)
            play.up("kalshi_hourly_rest", base - 899 * MS)
            play.up("kalshi_hourly_candles", base - 898 * MS)
        if s == r.first_s or s % 60 == 10:
            play.put("kalshi_hourly_rest", base - 850 * MS, self.listing(s))
            self.sent["listings"] += 1
        if s == DOWN[0] + 1:
            play.down("kalshi_hourly", base - 500 * MS, self.gen)
            self.snapped = set()
        drops = sum(1 for e in self.a.pump.log if e["source"] == "kalshi_hourly" and e["what"] == "dropped")
        asked = drops > self.drops                           # the engine asked for a new connection: this exchange gives one at once
        self.drops = drops
        if s == DOWN[1] + 1 or asked:
            if asked:
                play.down("kalshi_hourly", base - 501 * MS, self.gen, "dropped by the engine")
            self.gen, self.seq, self.snapped = self.gen + 1, 0, set()
            play.up("kalshi_hourly", base - 500 * MS, self.gen)
        sub = self.a.subs["kalshi_hourly"]
        self.wanted_at[s] = tuple(sub.wanted)
        up = not DOWN[0] < s <= DOWN[1]
        if up and s == LATE_CHANGE[1] + 1:                   # sent 5 ms before the minute's end by the exchange's stamp, received 400 ms after it
            bid = D("0.90") - D("0.02") * GRID.index(LATE_CHANGE[0])
            out.append((base - 600 * MS, {"market_ticker": tk(EV13, LATE_CHANGE[0]), "side": "no", "price_dollars": f"{1 - bid - D('0.03'):.4f}",
                                          "delta_fp": "5.00", "ts_ms": LATE_CHANGE[1] * 1000 - 5}, "orderbook_delta"))
        if up and sub.gen == self.gen:
            for n, t in enumerate(sorted(sub.ever["orderbook_delta"] - self.snapped)):     # a strike the connection now carries: its book as it stood a second ago
                got = self.levels(t, s - 1)
                out.append((base - 550 * MS + n, {"market_ticker": t, **({} if got is None else {"yes_dollars_fp": got[0], "no_dollars_fp": got[1]})},
                            "orderbook_snapshot"))
                self.snapped.add(t)
                self.sent["snapshots"] += 1
        if up:
            n = 0
            for t in sorted(self.snapped):                   # what changed in each book during this second
                was, now = self.levels(t, s - 1), self.levels(t, s)
                if now is None or was == now:
                    continue
                for side, a, b in (("yes", [] if was is None else was[0], now[0]), ("no", [] if was is None else was[1], now[1])):
                    if (t, side) == (tk(EV13, LATE_CHANGE[0]), "no") and s == LATE_CHANGE[1]:
                        continue                             # that one change is sent apart, late
                    for price, qty in b:
                        if [price, qty] not in a:
                            out.append((base - 300 * MS + n, {"market_ticker": t, "side": side, "price_dollars": price, "delta_fp": qty, "ts_ms": s * 1000 - 300}, "orderbook_delta"))
                            n += 1
                    for price, qty in a:
                        if [price, qty] not in b:
                            out.append((base - 300 * MS + n, {"market_ticker": t, "side": side, "price_dollars": price, "delta_fp": "-" + qty, "ts_ms": s * 1000 - 300}, "orderbook_delta"))
                            n += 1
        if s == BREAK_S:                                     # a message is lost: the next one's number shows it
            self.seq += 1
            out.append((base - 500 * MS, {"market_ticker": sorted(self.snapped)[0], "side": "yes", "price_dollars": "0.0100", "delta_fp": "1.00"}, "orderbook_delta"))
        for stamp, msg, kind in sorted(out, key=lambda x: x[0]):
            self.seq += 1
            play.put("kalshi_hourly", stamp, json.dumps({"type": kind, "sid": 1, "seq": self.seq, "msg": msg}), gen=self.gen)
            self.sent["changes"] += kind == "orderbook_delta"
        want = self.a.backcheck.request()                    # the published candles, answered from what each book showed at each minute's last instant
        if want is not None and (want["market"], want["round"]) not in self.answered:
            self.answered.add((want["market"], want["round"]))
            markets = []
            for t in want["tickers"]:
                rows = []
                for e in range(want["start_ts"], want["end_ts"] + 1, 60):
                    q = self.quote(t, e)
                    if q is not None:                        # no candle for a minute at whose end the strike had no quote
                        rows.append({"end_period_ts": e, "yes_bid": {"close_dollars": q[0]}, "yes_ask": {"close_dollars": q[1]}, "price": {"close_dollars": None},
                                     "volume_fp": "0.00"})
                markets.append({"market_ticker": t, "candlesticks": rows})
                self.sent["candles"] += len(rows)
            play.put("kalshi_hourly_candles", base - 200 * MS, json.dumps({"asked": want, "answer": {"markets": markets}}))
            self.sent["candle_answers"] += 1


def expected_window(world, market, e):
    """The rule's ten for `market` at minute end `e`, worked out apart from the engine: among the strikes of its
    hour's event that the listing had shown by then and that were open at that minute, five at or below its strike
    and five above."""
    event = EV14 if market == MARKETS[4] else EV13
    rows = sorted((m["strike"], t) for t, m in world.strikes.items() if m["event"] == event and m["open_s"] <= e and m["shown_s"] <= e)
    return [t for k, t in rows if k <= K[market]][-5:] + [t for k, t in rows if k > K[market]][:5]


def test_a_whole_hour_of_the_ladder_is_read_recorded_and_compared(tmp_path):
    state = tmp_path / "state"
    store = ladder.QuoteStore(str(state / "shadow" / "ladder.db"))
    core = LadderCore(SCRIPT)
    r = sr.Rehearsal(scenario(), core=core, view=lambda market: standin.ScriptedView(market, core), series=standin.SERIES, label="TEST", phase="paper",
                     state_dir=str(state), sim=sr.InlineSim(core.worker), fees=sr._rehearsal_fees(standin.SERIES), ticks=TickTable.linear_cent(),
                     also_readers=("kalshi_hourly",), also_pollers=("kalshi_hourly_rest", "kalshi_hourly_candles"), ladder_series="SYNLAD", ladder_store=store)
    world = Hourly(r)
    out = r.run_all(world, until_s=OPEN + 4500 + 170)
    assert sr.rehearsal_problems(out, phase="paper") == [] and [m["ticker"] for m in out["markets"]] == MARKETS and out["can_send_orders"] is False
    reports = {m["ticker"]: m for m in out["markets"]}
    a, b, c, d, e = (reports[m] for m in MARKETS)

    # ---- the strikes held: around each market's strike and the index, never the whole ladder
    held = world.wanted_at[OPEN + 600]                                              # 12:10:00, inside the first market
    assert set(expected_window(world, MARKETS[0], OPEN + 600)) <= set(held) and 10 < len(held) < 30 and all(t.startswith(EV13) for t in held)
    assert max(len(w) for w in world.wanted_at.values()) < 82                       # of 82 strikes listed, at no second were all held
    assert any(t.startswith(EV14) for t in world.wanted_at[H13 - 100]) and not any(t.startswith(EV14) for t in world.wanted_at[H13 - 130])     # held from two minutes before it opens

    # ---- every minute's read, market by market: the ten around ITS strike among the contracts actually listed and open
    reads = {(x["market"], x["end_s"]): x for x in store.reads()}
    assert len(reads) == 75 and store.sizes()["reads"] == 75
    for i, m in enumerate(MARKETS):
        for e_s in range(OPEN + 900 * i, OPEN + 900 * (i + 1), 60):
            x = reads[(m, e_s)]
            assert [t for t, _ in x["tickers"]] == expected_window(world, m, e_s) and len(x["tickers"]) == 10 and x["below"] == 5 and x["strike"] == K[m]
            assert x["hour_s"] == (H14 if i == 4 else H13) and x["event"] == (EV14 if i == 4 else EV13)
    not_whole = {k: x for k, x in reads.items() if not x["whole"]}
    assert sorted(not_whole) == [(MARKETS[1], OPEN + 1260), (MARKETS[2], OPEN + 2220)]                  # 12:21:00 and 12:37:00, and no other
    assert set(not_whole[(MARKETS[1], OPEN + 1260)]["unknown"].values()) == {"no connection to the hourly ladder"}
    assert set(not_whole[(MARKETS[2], OPEN + 2220)]["unknown"].values()) == {"no book snapshot on this connection yet"}
    assert all(len(x["unknown"]) == 10 for x in not_whole.values())
    young = {k: x["young"] for k, x in reads.items() if x["young"]}
    assert young == {(MARKETS[3], OPEN + 2880): [tk(EV13, 51500)],                  # 12:48:00: the strike that opened at 12:47:30
                     (MARKETS[4], H13): expected_window(world, MARKETS[4], H13)}    # 13:00:00: the whole event had just opened
    # the strike that opened inside the hour: outside the window before it opens, in it (and not handed) at its first minute's end, handed after
    assert tk(EV13, 51500) not in [t for t, _ in reads[(MARKETS[3], OPEN + 2820)]["tickers"]]
    assert tk(EV13, 51500) in [t for t, _ in reads[(MARKETS[3], OPEN + 2940)]["tickers"]] and reads[(MARKETS[3], OPEN + 2940)]["young"] == []
    assert store.quote(tk(EV13, 51500), OPEN + 2820)["state"] == "empty" and tuple(store.quote(tk(EV13, 51500), OPEN + 2880))[:3] == (*world.quote(tk(EV13, 51500), OPEN + 2880), "two-sided")
    # the strike the listing showed late: the window moves to it at the first minute's end after the poll that showed it
    assert tk(EV13, 48750) not in [t for t, _ in reads[(MARKETS[2], OPEN + 1980)]["tickers"]] and tk(EV13, 48750) in [t for t, _ in reads[(MARKETS[2], OPEN + 2040)]["tickers"]]

    # ---- what each market's report says of it
    for m in out["markets"]:
        assert m["inputs"]["seconds"] == 900 and m["inputs"]["seconds_the_ladder_read_was_judged"] == 897           # no strike in a market's first three seconds
        assert m["orders_decided_by_the_rule"] == 5 and m["frozen_ledger"] == "5 orders through the frozen one-second code"
        assert m["inputs"]["seconds_the_feed_was_unhealthy"] == 0 and m["unhealthy_seconds_in_market"] == 0
    # B: the minute read without a connection. C: the minute after the lost message, and the fifty seconds from the
    # listing that named the late strike (12:33:10) to the end of that minute: from then on the rule's window held a
    # strike for which no book had been read at 12:33:00. The read is judged again when the listing changes.
    assert [m["inputs"]["seconds_the_ladder_read_was_whole"] for m in out["markets"]] == [897, 837, 787, 897, 897]
    assert [m["inputs"]["seconds_the_ladder_read_held_a_strike_in_its_first_minute"] for m in out["markets"]] == [0, 0, 0, 60, 57]
    assert b["inputs"]["why_the_ladder_read_was_not_whole"] == {"no connection to the hourly ladder": 60}
    assert c["inputs"]["why_the_ladder_read_was_not_whole"] == {"no book snapshot on this connection yet": 60, "not among the strikes held": 50}
    # the orders decided on those reads are blocked, recorded with their kind, and measured; the rule's own orders and the frozen ledger are not touched
    assert [m["safeguard_blocks_by_kind"] for m in out["markets"]] == [{}, {NOT_WHOLE: 2}, {NOT_WHOLE: 1}, {YOUNG: 1}, {}]
    assert [m["pilot"]["contracts"] for m in out["markets"]] == ["5", "3", "4", "4", "5"] and [m["frozen"]["contracts"] for m in out["markets"]] == ["5"] * 5
    assert list(c["safeguard_blocks_by_reason"]) == ["the hourly ladder was not read whole at the minute's end: 1 of the rule's 10 strikes had no known book "
                                                     "(not among the strikes held)"]
    assert list(b["safeguard_blocks_by_reason"]) == ["the hourly ladder was not read whole at the minute's end: 10 of the rule's 10 strikes had no known book "
                                                     "(no connection to the hourly ladder)"]
    cause = b["frozen_minus_pilot_by_cause"]
    assert set(cause) == {f"safeguard: {NOT_WHOLE}", "sent by the pilot"} and cause[f"safeguard: {NOT_WHOLE}"]["decisions"] == 2
    assert cause[f"safeguard: {NOT_WHOLE}"]["filled_in_the_frozen_ledger"] == 2 and D(cause[f"safeguard: {NOT_WHOLE}"]["pilot_pnl"]) == 0
    # the difference from all causes is the safeguard's here; nothing of it is the caps' (measure.cap_effect)
    assert sum(D(x["frozen_minus_pilot"]) for x in cause.values()) == D(b["frozen_minus_pilot_all_causes"]) == D(cause[f"safeguard: {NOT_WHOLE}"]["frozen_pnl"])
    assert all(m["cap_effect"]["decisions_blocked_by_the_caps"] == 0 == D(m["cap_effect"]["dollars"]) for m in out["markets"])
    assert d["frozen_minus_pilot_by_cause"][f"safeguard: {YOUNG}"]["decisions"] == 1 and D(d["frozen_minus_pilot_all_causes"]) == D(d["frozen_minus_pilot_by_cause"][f"safeguard: {YOUNG}"]["frozen_pnl"])
    assert D(a["frozen_minus_pilot_all_causes"]) == D(e["frozen_minus_pilot_all_causes"]) == 0
    assert D(c["frozen_minus_pilot_all_causes"]) == D(c["frozen_minus_pilot_by_cause"][f"safeguard: {NOT_WHOLE}"]["frozen_pnl"])
    assert out["paper"]["safeguard_blocks_by_kind"] == {NOT_WHOLE: 3, YOUNG: 1}
    total = series.summarize(out["markets"])
    assert total["paper"]["safeguard_blocks_by_kind"] == {NOT_WHOLE: 3, YOUNG: 1} and total["paper"]["safeguard_blocks"] == 4
    assert {k: total["totals"][k] for k in series.LADDER_COUNTS} == {
        "seconds_the_ladder_read_was_judged": 4485, "seconds_the_ladder_read_was_whole": 4315, "seconds_with_a_ladder_value_from_a_read_that_was_not_whole": 170,
        "seconds_the_ladder_read_held_a_strike_in_its_first_minute": 117}
    by_cause = total["paper"]["frozen_minus_pilot_by_cause"]
    assert by_cause[f"safeguard: {NOT_WHOLE}"]["decisions"] == 3 and by_cause[f"safeguard: {YOUNG}"]["decisions"] == 1 and by_cause["sent by the pilot"]["decisions"] == 21
    assert sum(D(x["frozen_minus_pilot"]) for x in by_cause.values()) == D(total["paper"]["frozen_minus_pilot_all_causes"])
    assert D(total["paper"]["cap_effect"]["dollars"]) == 0 == total["paper"]["cap_effect"]["decisions_blocked_by_the_caps"]

    # ---- the run's own account of the ladder
    lad = out["hourly_ladder"]
    cov = lad["coverage"]
    assert (cov["market_minutes_judged"], cov["market_minutes_whole"], cov["market_minutes_not_whole"]) == (75, 73, 2)
    assert (cov["strikes_read"], cov["strikes_read_unknown"], cov["strikes_read_in_their_first_minute"], cov["market_minutes_with_a_strike_in_its_first_minute"]) == (750, 20, 11, 2)
    assert cov["why_not_whole"] == {"no connection to the hourly ladder": 1, "no book snapshot on this connection yet": 1}
    assert cov["states_of_the_books_read"] == {"two-sided": 750 - 20 - 11}
    heard = cov["the_ladders_connection_was_last_heard_before_a_minute_end"]
    assert sum(heard.values()) == cov["minute_ends_read"] and heard["no connection"] == 1
    assert set(heard) == {"no connection", "up to 1000 ms", "up to 5000 ms", "up to 15000 ms"}       # a quiet book is not a fault
    # D5: after the break the connection went on being heard; its books were in doubt, and fresh ones were asked for on it
    asked = [c for c in r.play.commands if c["source"] == "kalshi_hourly" and c["cmd"]["cmd"] == "update_subscription"]
    assert len(asked) == 1 and asked[0]["connection"] == 2 and asked[0]["cmd"]["params"]["action"] == "get_snapshot"
    carried = set(r.play.named[("kalshi_hourly", 2)]) | {t for c in r.play.commands if c["source"] == "kalshi_hourly" and c["connection"] == 2
                                                         and c["cmd"]["cmd"] == "subscribe" and c["at_ms"] < BREAK_S * 1000 for t in c["cmd"]["params"]["market_tickers"]}
    assert sorted(asked[0]["cmd"]["params"]["market_tickers"]) == sorted(carried)        # every book the connection carried: all of them still open
    rec = out["subscriptions"]["kalshi_hourly"]["recoveries"]
    n = len(carried)
    assert len(rec) == 1 and rec[0]["result"] == f"the connection was ended: {n} of {n} books had no fresh snapshot 10000 ms after a break in the numbering"
    assert lad["numbering_breaks"] == 1 and lad["connections_that_ended_with_books_held"] == 1 and lad["errors"] == []
    assert lad["reader"]["rows_kept_back_in_a_strikes_first_minute"] > 0 and lad["reader"]["books_held_ahead_of_their_open"] > 0
    came_up = [x["connection"] for x in r.a.pump.log if x["source"] == "kalshi_hourly" and x["what"] == "connected"]
    assert came_up == [1, 2, 3] and out["pump"]["reconnections_asked"] == 1 and out["subscriptions"]["kalshi_hourly"]["faults"] == []
    assert [x["detail"].startswith(f"{n} of {n} books had no fresh snapshot") for x in r.a.pump.log if x["source"] == "kalshi_hourly" and x["what"] == "dropped"] == [True]
    # the published candles: each market's once two minutes after its close, and the first market's once more an hour after
    pub = lad["published_candles"]
    assert (pub["requests_planned"], pub["requests_answered"], pub["markets_given_up"], pub["candles_refused_as_protected"]) == (6, 6, 0, 0)
    assert world.sent["candle_answers"] == 6 and pub["candles_stored"] == store.sizes()["candles"] == 767 and pub["waiting_for_an_answer"] is False
    assert (pub["candles_seen_again"], pub["candles_seen_again_and_different"]) == (150, 0)
    assert [(m, x["answered"]) for m, x in store.markets().items()] == [(MARKETS[0], 2), (MARKETS[1], 1), (MARKETS[2], 1), (MARKETS[3], 1), (MARKETS[4], 1)]

    # ---- the comparison with what the exchange "published"
    rep = ladder.reconcile(store)
    assert (rep["market_minutes"], rep["market_minutes_read_whole"], rep["market_minutes_not_fetched_yet"], rep["market_minutes_compared"]) == (75, 73, 0, 75)
    assert rep["strikes"] == {"equal": 718, "no live quote, candle published": 20, "ask differs": 1} and rep["strikes_compared"] == 739
    assert rep["by_state_of_the_live_book"] == {
        "two-sided": {"equal": 718, "ask differs": 1}, "unknown: no connection to the hourly ladder": {"no live quote, candle published": 10},
        "unknown: no book snapshot on this connection yet": {"no live quote, candle published": 10}}
    assert rep["market_minutes_with_every_strike_equal"] == 71 and rep["market_minutes_with_the_two_strikes_around_K_equal"] == 72
    # the one quote that differs: at 12:07:00 the nearest strike below the first market's own, by a cent, and why
    assert rep["by_position_from_K"]["-1"] == {"equal": 71, "ask differs": 1, "no live quote, candle published": 2}
    assert rep["by_position_from_K"]["2"] == {"equal": 71, "no live quote, candle published": 2}       # one fewer: the strike in its first minute is counted apart
    assert rep["difference_of_the_ask"] == {"up to 0.01 dollars": 1} and rep["difference_of_the_bid"] == {}
    assert rep["when_the_live_book_showed_the_candle"] == {"up to 500 ms after the minute's end": 1}
    assert rep["differing_strikes_equal_when_read_by_the_exchanges_stamps"] == 1 and rep["that_change_had_arrived_within"]["1 s"] == 1
    assert rep["examples"][0]["ticker"] == tk(EV13, 50000) and rep["examples"][0]["minute_end"] == LATE_CHANGE[1] and rep["examples"][0]["market"] == MARKETS[0]
    # the first-minute convention, counted: the strike that opened inside the hour had a published candle (research had a
    # row the rule here did not); the event that opened at 13:00:00 had none for that minute (the rule here had what research had)
    assert rep["market_minutes_with_a_strike_in_its_first_minute"] == 2 and rep["strikes_in_their_first_minute_whose_row_was_kept_back"] == {
        "candle published with a quote: research had a row the rule here did not, equal to the book then": 1, "no candle published (as the rule here had it)": 10}
    # the listing as a researcher sees it afterwards names a strike the poll had not shown: four of the third market's minutes read other strikes
    assert rep["market_minutes_where_the_listing_as_last_seen_gives_other_strikes"] == 4
    assert rep["candles_fetched_more_than_once"] == 150 and rep["candles_that_changed_between_fetches"] == 0

    # ---- what the pilot's gates read of it: the two markets whose ladder was not read whole are not healthy markets; the
    # comparison shows no strike handed to the rule without a published quote, but a completed comparison does not
    # qualify a ladder whose quotes differ: the one ask a cent off and the strike given no row in its first minute block
    # until the owner says how much difference to accept (a provisional setting, 0)
    store.flush()
    blockers, shown = pilot_live.ladder_evidence(str(state), out["markets"])
    assert blockers == ["hourly ladder: 1 of the 739 strike(s) compared had a minute-end quote other than the exchange's published "
                        "candle; 1 strike(s) in their first minute were given no row where the exchange published a quote"
                        ". 0 accepted: a completed comparison does not qualify a ladder whose quotes differ, and how much difference is "
                         "acceptable is the owner's decision (a provisional setting)"]
    assert shown["strikes"] == rep["strikes"] and shown["market_minutes_compared"] == 75
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(pilot_live, "LADDER_DIFFERENCES_ACCEPTED", 2)
        assert pilot_live.ladder_evidence(str(state), out["markets"])[0] == []
        mp.setattr(pilot_live, "LADDER_DIFFERENCES_ACCEPTED", 1)
        assert len(pilot_live.ladder_evidence(str(state), out["markets"])[0]) == 1
    faults = {m["ticker"]: pilot_live._market_faults(m) for m in out["markets"]}
    LOOK_BACK = "decision second(s) from its first eligible decision"
    # the launch criteria's own faults are taken apart here and asserted below: a scripted stand-in has no spot history
    # and no frozen reader of the book, so none of its markets can count (`qualify.py`)
    criteria = {m["ticker"]: qualify.faults(m, "paper") for m in out["markets"]}
    assert all([part for part, _ in qualify.judge(m, "paper")] == ["model", "history", "book"] for m in out["markets"])
    assert {t: [f for f in fs if LOOK_BACK not in f and f not in criteria[t]] for t, fs in faults.items()} == {
        MARKETS[0]: [], MARKETS[1]: ["the hourly ladder was not read whole in 60 second(s)"],
        MARKETS[2]: ["the hourly ladder was not read whole in 110 second(s)"], MARKETS[3]: [], MARKETS[4]: []}
    # the stricter qualification (Prompt 17): the rehearsal's process starts 27 s before the first market, so the index's
    # hour is not received unbroken for any second of the first four markets; and it plays no venue's trades, so the
    # fifth lacks Coinbase's 30 s of flow. None of its markets counts toward the eight; their paper records are as before
    assert all(any(LOOK_BACK in f for f in faults[t]) for t in MARKETS)
    lbs = [m["inputs"]["look_backs"] for m in out["markets"]]
    assert [lb["with_every_look_back_received"] for lb in lbs] == [0] * 5 and [lb["decision_seconds"] for lb in lbs] == [900] * 5
    assert [lb["first_short"]["why"].split(":")[0] for lb in lbs] == ["kalshi"] * 4 + ["coinbase"]

    # ---- and what the strategy environment would be given to re-price it
    ex = ladder.export(store)
    assert sorted(ex["markets"]) == MARKETS and sorted(ex["hours"]) == [str(H13), str(H14)]
    assert all(len(ex["markets"][m]["minutes"]) == 15 and len(ex["markets"][m]["seconds"]) == 897 for m in MARKETS)
    handed = {m: [len(x["handed"]) for x in ex["markets"][m]["minutes"]] for m in MARKETS}
    assert handed[MARKETS[0]] == [10] * 15 and handed[MARKETS[1]] == [10] * 6 + [0] + [10] * 8 and handed[MARKETS[2]] == [10] * 7 + [0] + [10] * 7
    assert handed[MARKETS[3]] == [10, 10, 10, 9] + [10] * 11 and handed[MARKETS[4]] == [0] + [10] * 14
    assert len(ex["hours"][str(H13)]["listing"]) == 41 and len(ex["hours"][str(H14)]["listing"]) == 41
    json.dumps(ex)
    store.close()
