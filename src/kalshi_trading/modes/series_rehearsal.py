"""The read-only series run (`modes/series.py`) played from a SCENARIO, offline: no socket, no thread but the
simulator's, no exchange, nothing that can send an order.

  Play              stands where the sources' threads stand: puts a scenario's messages in the connection runner's
                    inbox with the scenario's own stamps, and answers subscription commands as the exchange's
                    documentation says it answers them
  Rehearsal         a whole run on a clock moved by hand, with switches for the faults a test wants
  against_handoff   one market of a run against the handoff's own expected output, decision for decision and order
                    for order
  rehearse          `kt shadow rehearse`: the approved Strategy A on its handoff's synthetic two-market scenario
  rehearse_standin  `kt shadow rehearse --stand-in`: made-up messages and the scripted stand-in (CI, a new server)

A rehearsal shows that the parts are connected and that the run's rules hold. It says nothing about any market.
"""
from __future__ import annotations

import json
import os
import queue
import re
import time
import uuid
from decimal import Decimal

from .. import guards, qualify
from ..money import TickTable
from ..strategy_a import live, pump, roll, sources
from . import pilot_run
from .series import MS, NS, Assembly, InlineSim, SeriesRun, SimThread, assemble

REHEARSAL_LABEL = ("REHEARSAL of the read-only series run on the handoff's SYNTHETIC scenario -- not a market, no exchange, "
                   "nothing that can send an order")
STANDIN_LABEL = ("REHEARSAL of the read-only series run on MADE-UP messages with the SCRIPTED STAND-IN -- not Strategy A, "
                 "not a market, nothing that can send an order")
PRIMARY = "S3, one second (the registered primary accounting)"
PRICE_UNIT = Decimal("0.0001")
CHANNEL_OF = {"orderbook_snapshot": "orderbook_delta", "orderbook_delta": "orderbook_delta", "trade": "trade", live.INDEX_TYPE: "cfbenchmarks_value"}
NUMBERED = re.compile(r'"sid"\s*:\s*(\d+)\s*,\s*"seq"\s*:\s*(\d+)')


class PlayClock:
    """A timeline moved by whoever plays a scenario. `step` moves the machine's wall clock away from it."""

    def __init__(self, ns: int = 0):
        self.t, self.step = ns, 0

    def now_ns(self) -> int:
        return self.t

    def wall_ns(self) -> int:
        return self.t + self.step

    def __call__(self) -> int:
        return self.t // MS

    def stepped_ms(self) -> int:
        return self.step // MS


class Answers:
    """The exchange's side of one connection's subscription commands, made up from its documentation (read
    2026-12-20): the first `subscribe` to a channel is answered `subscribed` with that channel's sid, the same command
    again `ok` with every market the subscription then holds. Nothing here has met the host."""

    def __init__(self, sids: dict | None = None):
        self.sids = dict(sids or {})
        self.markets: dict[str, list] = {}

    def to(self, cmd: dict) -> str | None:
        params = cmd.get("params") if isinstance(cmd.get("params"), dict) else {}
        channel = (params.get("channels") or [None])[0]
        if cmd.get("cmd") != "subscribe" or channel is None:
            return None
        tickers = [str(t) for t in params.get("market_tickers") or []]
        if channel not in self.markets:
            self.markets[channel] = tickers
            sid = self.sids.setdefault(channel, max(self.sids.values(), default=0) + 1)
            return json.dumps({"id": cmd["id"], "type": "subscribed", "msg": {"channel": channel, "sid": sid}})
        self.markets[channel] += [t for t in tickers if t not in self.markets[channel]]
        return json.dumps({"id": cmd["id"], "sid": self.sids[channel], "type": "ok", "msg": {"market_tickers": list(self.markets[channel])}})


def stream_sids(rows) -> dict:
    """channel -> sid, as a scenario's own Kalshi stream numbers its subscriptions: the made-up answers use the same."""
    out: dict = {}
    for _, _, raw in rows:
        if len(out) == 3:
            break
        try:
            d = json.loads(raw)
        except ValueError:
            continue
        channel = CHANNEL_OF.get(d.get("type")) if isinstance(d, dict) else None
        if channel is not None and isinstance(d.get("sid"), int):
            out.setdefault(channel, d["sid"])
    return out


class Play:
    """Stands where the sources' threads stand. No thread is started and nothing is opened: what a source's thread
    would have put in the pump's inbox is put there, with the stamp the caller gives it; a reader is marked as having
    a connection, so that the pump's `send` reaches its queue; and the commands found in that queue are answered as
    the exchange's documentation says it answers (`Answers`). The answers go straight to the subscriber and not into
    the stream, so that the stream a scenario supplies is played exactly as it is.

    A request for fresh books after a break in the numbering (`get_snapshot`) is recorded and, by default, not
    answered: the scenario's stream is played as it is, and the engine's own bound then ends the connection. With
    `resnap` on, it is answered as the documentation says the exchange answers it: a whole book of each market named,
    on the book subscription and numbered in it, from every message of the scenario (those a test kept from arriving
    included); the scenario's later messages on that subscription are numbered on from there."""

    def __init__(self, a: Assembly, sids: dict | None = None):
        self.a, self.pump, self.sids = a, a.pump, sids or {}
        self.answers: dict = {}                          # source -> (its connection, Answers)
        self.named: dict = {}                            # (source, connection) -> the markets its opening commands named
        self.commands: list[dict] = []                   # every command a subscriber had sent, opening ones included
        self.silent: set = set()                         # sources whose commands the "exchange" does not answer (a test's fault)
        self.resnap = False                              # answer requests for fresh books (see above)
        self.truth = live.BookMirror()                   # the exchange's own books: every message of the scenario
        self.truth.CHECKS_NUMBERING = False
        self.shift: dict = {}                            # (source, connection, sid) -> how many numbers the answers took
        self.last_seq: dict = {}                         # (source, connection, sid) -> the last number put
        self.resnapped: list = []                        # (source, connection, ticker, stamp) of each fresh book sent

    def saw(self, name: str, raw) -> None:
        """A message of the scenario, whether or not it is then kept from arriving: the exchange's books know it."""
        if name == "kalshi" and isinstance(raw, str):
            self.truth.on_raw(raw)

    def put(self, name: str, stamp: int, payload=None, *, kind: str = "raw", gen: int = 1, wall: int | None = None, answer: bool = False) -> None:
        """`answer`: a message of the exchange's own answer, numbered already (not shifted)."""
        src = self.pump.sources[name]
        if kind == "raw":
            payload = src.screened(payload)              # as the source's own thread does: the 5 pm policy's screen first
            if payload is None:
                return
            m = NUMBERED.search(payload[:240]) if isinstance(payload, str) else None
            if m is not None:
                key = (name, gen, int(m.group(1)))
                shift = 0 if answer else self.shift.get(key, 0)
                if shift:
                    payload = payload[:m.start(2)] + str(int(m.group(2)) + shift) + payload[m.end(2):]
                self.last_seq[key] = int(m.group(2)) + shift
        src._count += 1
        self.pump.inbox.put((stamp, src.index, src._count, kind, name, gen, payload, stamp if wall is None else wall))

    def up(self, name: str, stamp: int, gen: int = 1) -> None:
        """Connection number `gen` of source `name` is up. A Kalshi connection opens naming the markets wanted at that
        moment, as `live.open_source` does."""
        src = self.pump.sources[name]
        src.gen = gen
        if isinstance(src, pump.Reader):
            src._live, src._why = True, None
        named = None
        if name in self.a.subs:
            named = self.named[(name, gen)] = tuple(self.a.subs[name].tickers())
        self.put(name, stamp, named, kind="connected", gen=gen)

    def down(self, name: str, stamp: int, gen: int = 1, why: str = "closed by the server") -> None:
        src = self.pump.sources[name]
        if isinstance(src, pump.Reader):
            src._live = False
        self.put(name, stamp, why, kind="closed", gen=gen)

    def answer(self, now_ns: int) -> None:
        """After a round: the exchange's answers to what the subscribers asked of it."""
        for name, sub in self.a.subs.items():
            if sub.gen is None:
                continue
            src = self.pump.sources[name]
            number = self.pump.conn.get((name, sub.gen), sub.gen)
            if self.answers.get(name, (None,))[0] != sub.gen:    # a new connection: its opening commands were sent as it came up
                self.answers[name] = (sub.gen, Answers(self.sids.get(name)))
                for cmd in sources.subscriptions(name, tickers=list(self.named.get((name, sub.gen), ()))):
                    self._reply(name, sub, cmd, now_ns, number, True)
            while True:
                try:
                    gen, text = src._out.get_nowait()
                except queue.Empty:
                    break
                if gen == sub.gen:
                    self._reply(name, sub, json.loads(text), now_ns, number, False)

    def _reply(self, name: str, sub, cmd: dict, now_ns: int, number: int, opening: bool) -> None:
        self.commands.append({"source": name, "connection": sub.gen, "at_ms": now_ns // MS, "opening": opening, "cmd": cmd})
        params = cmd.get("params") if isinstance(cmd.get("params"), dict) else {}
        if cmd.get("cmd") == "update_subscription" and params.get("action") == "get_snapshot":
            if self.resnap and name not in self.silent:
                sid = (params.get("sids") or [None])[0]
                for n, ticker in enumerate(params.get("market_tickers") or []):
                    book = self.truth.books.get(ticker)
                    if book is None or sid is None:
                        continue
                    key = (name, sub.gen, sid)
                    seq = self.last_seq.get(key, 0) + 1
                    msg = {"market_ticker": ticker, **{f"{side}_dollars_fp": [[f"{p:.4f}", f"{q:.2f}"] for p, q in sorted(book[side].items())] for side in ("yes", "no")}}
                    # Written compact, in the shape of the scenario's own snapshots: the frozen fill reader reads the
                    # text and finds a snapshot only in that shape. No `sending_ts_ms` is made up for it (the
                    # documentation calls it optional); the frozen reader then times the snapshot by the latest
                    # exchange stamp it has seen (tests/test_book_text_private.py shows the two read the same).
                    self.put(name, now_ns + 1 + n, json.dumps({"type": "orderbook_snapshot", "sid": sid, "seq": seq, "msg": msg}, separators=(",", ":")),
                             gen=sub.gen, answer=True)
                    self.shift[key] = self.shift.get(key, 0) + 1         # the scenario's later messages are numbered on from it
                    self.resnapped.append((name, sub.gen, ticker, now_ns + 1 + n))
            return
        text = None if name in self.silent else self.answers[name][1].to(cmd)
        if text is not None:
            sub.on_message(text, now_ns, number)


def hand_whole(core, scenario: dict) -> None:
    """A scenario's slow inputs (spot minutes, the ladder's listing and candles, option trades), given whole before
    the first second: files on hand, as research had them, not arrivals."""
    for kind, payload in (("minutes", {"rows": scenario.get("spot_minutes")}), ("ladder_listing", {"markets": scenario.get("ladder_listing")})):
        if next(iter(payload.values())):
            core.on_event({"source": kind, **payload})
    for rows in (scenario.get("option_trades") or {}).values():
        core.on_event({"source": "option_trades", "rows": rows})
    for event, rows in (scenario.get("ladder_candles") or {}).items():
        core.on_event({"source": "ladder_candles", "event": event, "rows": rows})


class Rehearsal:
    """A series run played from a SCENARIO through the connection runner, on a clock moved by hand: listing ->
    subscriptions -> one strategy process -> every market's decisions -> (paper phase) the frozen simulation and a
    capped paper pilot per market -> results from the listing -> one report per market.

    It shows that the parts are connected and that the rules of `SeriesRun` hold. It says nothing about any market,
    and what it shows about the exchange's subscription answers is this engine's reading of the documentation."""

    def __init__(self, scenario: dict, *, core, view, series: str, label: str, phase: str = "paper", state_dir: str | None = None, sim=None,
                 fees=None, ticks: TickTable | None = None, lag_ms: int = 40, result_wait_s: int = 60, run_id: str | None = None,
                 from_s: int | None = None, status_path: str | None = None, also_readers=(), also_pollers=(), run_class=None,
                 run_kw: dict | None = None, **assembly):
        if guards.is_crypto_ticker(series):
            raise guards.IsolationError("a rehearsal uses a synthetic, non-crypto series")
        self.sc, self.core, self.label, self.lag_ms = scenario, core, label, lag_ms
        t0 = scenario["t0_ns"]
        self.events = sorted((t0 + round(at * 1e9), rank, n, name, conn, raw) for rank, (key, name) in enumerate(pilot_run.STREAMS)
                             for n, (at, conn, raw) in enumerate(scenario.get(key, [])))
        self.first_s, self.last_s = -(-self.events[0][0] // NS), self.events[-1][0] // NS
        self.i = 0
        if from_s is not None:                           # a process that began later: what was handed to an earlier one is not there for it
            self.first_s = from_s
            while self.i < len(self.events) and self.events[self.i][0] <= (from_s - 1) * NS + lag_ms * MS:
                self.i += 1
        streams = [name for key, name in pilot_run.STREAMS if scenario.get(key)]
        watch = {s: live.PILOT_SILENCE_MS[s] for s in streams if s in live.PILOT_SILENCE_MS}
        if any(f'"{live.INDEX_TYPE}"' in raw for _, _, raw in scenario.get("kalshi_ws", [])):
            watch["kalshi_index"] = live.PILOT_SILENCE_MS["kalshi_index"]
        self.clock = PlayClock((self.first_s - 1) * NS + lag_ms * MS)
        self.reports: list = []
        self.details: dict = {}
        hub = live.RawHub(max_silence_ms=watch, options_required=phase == "paper")
        self.run = (run_class or SeriesRun)(core=core, view=view, hub=hub, clock=self.clock, series=roll.Series(series), phase=phase, state_dir=state_dir,
                                            fees=fees, ticks_of=None if ticks is None else (lambda listed: ticks), sim=sim, sink=self.reports.append,
                                            result_wait_s=result_wait_s, run_id=run_id or "series-rehearsal-" + uuid.uuid4().hex[:10], label=label,
                                            detail=self._detail, **(run_kw or {}))
        # A live run takes the listing every 15 s and calls a minute without one a fault. A scenario with fewer
        # listings than that is played at its own pace, and the report says so.
        at = [e[0] for e in self.events if e[3] == "kalshi_rest"]
        widest = max((b - a for a, b in zip(at, at[1:])), default=0) // MS
        self.listing_silence_ms = None if widest <= 15_000 else widest + 60_000
        # `also_readers` and `also_pollers` name sources the scenario has no messages for; a test plays them itself (`self.play`).
        self.a = assemble(self.run, self.clock, openers={n: None for n in [*streams, *also_readers] if n != "kalshi_rest"},
                          fetchers={n: None for n in [*(["kalshi_rest"] if "kalshi_rest" in streams else []), *also_pollers]},
                          listing_silence_ms=self.listing_silence_ms, status_path=status_path, **assembly)
        self.play = Play(self.a, {"kalshi": stream_sids(scenario.get("kalshi_ws", []))})
        self.conn: dict = {}                             # source -> the scenario's number of its present connection
        self.gen: dict = {}                              # source -> the source's own count of its connections
        self.drop: dict = {}                             # faults a test can switch on: source -> [(from s, to s)] never received,
        self.options_down = False                        # the options poll failing,
        if phase == "paper":                             # (the clock's `step`: the machine's wall clock moved)
            self.a.pump.before_tick.append(self._options)
        hand_whole(core, scenario)
        assert self.a.pump.round() == 0 and self.a.pump.next_s == self.first_s

    def _options(self, second: int) -> None:
        """The options input is part of a scenario, given whole: the poll is said to have succeeded each second."""
        if not self.options_down:
            self.run.hub.options_polled(second * 1000 + self.lag_ms)

    def _detail(self, ticker: str, result: dict, run) -> None:
        self.details[ticker] = {"market": dict(run.market), "result": result, "record": list(run.loop.record)}

    def step(self, s: int) -> None:
        """Everything the sources would have handed over by the time second `s` is decided, then that second."""
        now = s * NS + self.lag_ms * MS
        while self.i < len(self.events) and self.events[self.i][0] <= now:
            stamp, _, _, name, conn, raw = self.events[self.i]
            self.i += 1
            self.play.saw(name, raw)
            if any(a <= stamp / NS < b for a, b in self.drop.get(name, ())):
                continue                                 # a feed interruption: the message never arrives
            if self.conn.get(name) != conn:              # the scenario numbers a new connection: the source's thread says so first
                if name in self.conn:
                    self.play.down(name, stamp - 2, self.gen[name])
                self.conn[name], self.gen[name] = conn, self.gen.get(name, 0) + 1
                self.play.up(name, stamp - 1, self.gen[name])
            self.play.put(name, stamp, raw, gen=self.gen[name], wall=stamp + self.clock.step)
        self.clock.t = now
        self.a.pump.round()
        self.play.answer(now)

    def run_all(self, hook=None, *, until_s: int | None = None) -> dict:
        for s in range(self.first_s, (self.last_s if until_s is None else until_s) + 1):
            if hook is not None:
                hook(self, s)
            self.step(s)
        return self.finish()

    def finish(self, *, wait_s: float = 120.0) -> dict:
        """Seconds beyond the last one played, without input, until every market that has closed is reported: a result
        the listing never gave is waited for as a live run waits for it (`result_wait_s`), and a simulation running in
        a thread of its own is given real time to come back. Markets still open are left as a stopped process leaves
        them."""
        s, deadline = self.clock.t // NS, time.monotonic() + wait_s
        while True:
            closed = [e for e in self.run.live.values() if e["market"]["close_ts"] // 1000 <= s]
            if not closed:
                break
            if all(e.get("closing") for e in closed):    # only the simulator is awaited
                if time.monotonic() > deadline:
                    break
                time.sleep(0.01)
            s += 1
            self.step(s)
        left = self.run.close()
        return dict(self.a.status(), label=self.label, markets=list(self.reports), markets_left_unreported=left, first_second=self.first_s,
                    last_second=s, subscription_commands=[dict(c, cmd=dict(c["cmd"])) for c in self.play.commands],
                    listing_silence_allowed_ms=self.listing_silence_ms or 60_000,
                    how_it_was_played="messages put in the connection runner's inbox with the scenario's stamps; no thread, no socket; the "
                                      "exchange's subscription answers made up from its documentation")

    def close(self) -> None:
        self.run.close()


def against_handoff(expected: dict, market: dict, r: dict, record: list) -> dict:
    """One market of a rehearsal against the handoff's own expected output for its scenario: every second's decision
    (the order, or the reason there is none) and every order of the registered one-second ledger (limit, fill, cost,
    fee, arrival, status). The earliest difference of each kind is named. Parity itself is `kt parity`'s finding, column
    by column; this shows that the run over a series reaches the same decisions and the same ledger through the
    connection runner and one shared strategy process."""
    ticker, open_ts = market["ticker"], market["open_ts"]
    ps = expected["per_second"]
    want = {s: i for i, (t, s) in enumerate(zip(ps["ticker"], ps["second"])) if t == ticker}
    got = {(d.ts - open_ts) // 1000: d for d, _ in record}
    same, first = 0, None
    for s in sorted(set(want) | set(got)):
        d, i = got.get(s), want.get(s)
        if d is None:
            ok, exp, was = False, "a decision", "none"
        elif i is None:                                  # the handoff has no row at this second: neither may the run
            ok, exp, was = (d.skip or "").startswith("no row"), "no row", d.skip or f"{d.side} at {d.limit}"
        elif ps["side"][i] is None:
            ok, exp, was = d.skip == ps["reason"][i], ps["reason"][i], d.skip or f"{d.side} at {d.limit}"
        else:
            exp = (ps["side"][i], Decimal(str(ps["limit_px"][i])) * PRICE_UNIT, Decimal(str(ps["quantity"][i])))
            ok = d.skip is None and (d.side, d.limit, d.count) == exp
            exp, was = f"{exp[0]} {exp[2]} at {exp[1]}", d.skip or f"{d.side} {d.count} at {d.limit}"
        same += ok
        if not ok and first is None:
            first = {"second": s, "expected": exp, "got": was}
    led = expected["ledgers"][PRIMARY]
    rows = [i for i, t in enumerate(led["ticker"]) if t == ticker]
    frozen = r.get("frozen") or {}
    fills_same, first_fill, keys = 0, None, set()
    for i in rows:
        key = (ticker, led["t_ms"][i], ("yes", "no")[led["side"][i]])
        keys.add(key)
        o = frozen.get(key)
        filled = Decimal(led["got_hundredths"][i]) / 100
        exp = dict(limit=Decimal(led["limit_px"][i]) * PRICE_UNIT, filled=filled, cost=Decimal(led["cost_micro"][i]) / 1_000_000,
                   fee=Decimal(led["fee_direct_micro"][i]) / 1_000_000, arrival_ms=led["a_ms"][i], status=led["status"][i], flagged=led["flagged"][i])
        was = None if o is None else dict(limit=Decimal(o["limit"]), filled=Decimal(o["filled"]),
                                          cost=Decimal(o["avg_price"]) * Decimal(o["filled"]) if o["avg_price"] is not None else Decimal(0),
                                          fee=Decimal(o["fee"]), arrival_ms=o["arrival_ms"], status=o["frozen_status"], flagged=o["flagged"])
        if was == exp:
            fills_same += 1
        elif first_fill is None:
            first_fill = {"second": (led["t_ms"][i] - open_ts) // 1000, "side": key[2], "expected": {k: str(v) for k, v in exp.items()},
                          "got": None if was is None else {k: str(v) for k, v in was.items()}}
    extra = sorted(k for k in frozen if k not in keys)
    if extra and first_fill is None:
        first_fill = {"second": (extra[0][1] - open_ts) // 1000, "side": extra[0][2], "expected": None, "got": "an order the handoff's ledger does not have"}
    ok = first is None and first_fill is None and same == len(set(want) | set(got)) and fills_same == len(rows) and not extra
    return dict(result="PASS" if ok else "FAIL", seconds_compared=len(set(want) | set(got)), seconds_identical=same, earliest_different_decision=first,
                orders_in_the_handoffs_ledger=len(rows), orders_in_the_runs_frozen_ledger=len(frozen), orders_identical=fills_same,
                earliest_different_order=first_fill)


def rehearsal_problems(out: dict, *, phase: str) -> list[str]:
    """Why a rehearsal did not show what it is for. An empty list is a pass."""
    problems = []
    if not out["markets"]:
        problems.append("no market was reported")
    if out["markets_left_unreported"]:
        problems.append(f"markets begun and not reported: {out['markets_left_unreported']}")
    if out["strategy_process"]["fault"]:
        problems.append(f"the strategy process failed: {out['strategy_process']['fault']}")
    for sub in out["subscriptions"].values():
        if sub["faults"]:
            problems.append(f"{sub['source']}: subscription faults: {sub['faults'][:2]}")
    for m in out["markets"]:
        if not m["result_known"]:
            problems.append(f"{m['ticker']}: the listing gave no result")
        if phase == "paper":
            if m.get("note"):
                problems.append(f"{m['ticker']}: {m['note']}")
            else:                                    # from the structured record; the sentence in `frozen_ledger` is for a person
                for why in qualify.frozen_ledger_problems(m.get("frozen_available"), (m.get("qualification") or {}).get("frozen_orders")):
                    problems.append(f"{m['ticker']}: {why}" + (f" ({m['frozen_ledger']})" if m.get("frozen_available") is not True else ""))
    for ticker, c in (out.get("against_the_handoff") or {}).items():
        if c["result"] != "PASS":
            problems.append(f"{ticker}: differs from the handoff's expected output: decision {c['earliest_different_decision']}, order {c['earliest_different_order']}")
    return problems


def _rehearsal_fees(series: str):
    from ..fees import FeeBook, FeeSchedule
    return FeeBook([FeeSchedule(series, Decimal("0.07"), "synthetic mock schedule (rehearsal)", "n/a")], membership="direct")


def rehearse_standin(state_dir: str, *, n_markets: int = 3, phase: str = "paper", threaded: bool = False, hook=None) -> dict:
    """`kt shadow rehearse --stand-in`: the same path with the scripted stand-in, where the private handoff is absent."""
    from . import standin
    core = standin.ScriptedCore()
    sim = None
    if phase == "paper":
        sim = SimThread(standin.StandInSimulator()) if threaded else InlineSim(core.worker)
        if threaded:
            sim.start()
    try:
        r = Rehearsal(standin.series_scenario(n_markets), core=core, view=lambda market: standin.ScriptedView(market, core), series=standin.SERIES,
                      label=STANDIN_LABEL, phase=phase, state_dir=state_dir if phase == "paper" else None, sim=sim,
                      fees=_rehearsal_fees(standin.SERIES), ticks=TickTable.linear_cent())
        out = r.run_all(hook)
        out["problems"] = rehearsal_problems(out, phase=phase)
        return out
    finally:
        if sim is not None:
            sim.close()


def rehearse(artifacts_dir: str, state_dir: str, *, repo_root: str | None = None, phase: str = "paper", threaded: bool = True, hook=None) -> dict:
    """`kt shadow rehearse`: the approved, parity-verified Strategy A, ONE strategy process for both markets of its
    handoff's synthetic scenario, through the connection runner. In the paper phase the frozen simulation runs as it
    would live, in a second strategy process on a thread of its own, and the outcome is compared with the handoff's
    own expected output, decision for decision and order for order."""
    from ..strategy import require_scope
    from ..strategy_a import client
    pin = require_scope(artifacts_dir, "offline-replay")
    path = pin["path"] if os.path.isabs(pin["path"]) else os.path.join(repo_root or ".", pin["path"])
    sc = pilot_run.handoff_scenario(path)
    with open(os.path.join(path, "fixtures", "scenario", "expected.json")) as fh:
        expected = json.load(fh)
    ticks = TickTable.from_rows([{"start": Decimal(a) * PRICE_UNIT, "end": Decimal(b) * PRICE_UNIT, "step": Decimal(s) * PRICE_UNIT} for a, b, s in sc["price_grid"]])
    series = sorted(sc["markets"])[0].rsplit("-", 1)[0]
    core = client.Core(artifacts_dir, repo_root=repo_root, use="offline-replay")
    sim = None
    try:
        if phase == "paper":
            if threaded:
                worker, _ = client.start_verified(artifacts_dir, repo_root=repo_root, use="offline-replay")
                sim = SimThread(worker)
                sim.start()
            else:
                sim = InlineSim(core.worker)
        r = Rehearsal(sc, core=core, view=lambda market: client.StrategyA(market, core=core), series=series, label=REHEARSAL_LABEL, phase=phase,
                      state_dir=state_dir if phase == "paper" else None, sim=sim, fees=_rehearsal_fees(series), ticks=ticks)
        out = r.run_all(hook)
        out["model_pin"] = core.MODEL_PIN
        if phase == "paper":
            out["against_the_handoff"] = {t: against_handoff(expected, d["market"], d["result"], d["record"]) for t, d in sorted(r.details.items())}
            out["markets_in_the_handoffs_scenario"] = sorted(sc["markets"])
        out["problems"] = rehearsal_problems(out, phase=phase)
        if phase == "paper" and sorted(r.details) != sorted(sc["markets"]):
            out["problems"].append(f"markets compared with the handoff: {sorted(r.details)}, of {sorted(sc['markets'])}")
        return out
    finally:
        if sim is not None:
            sim.close()
        core.close()


def render(out: dict) -> str:
    """A rehearsal's outcome as the text `kt shadow rehearse` prints."""
    c, p = out["counts"], out["pump"]
    lines = [f"MODE: {out['label']}"]
    if out.get("model_pin"):
        lines.append(f"MODEL PIN: {out['model_pin']}")
    lines.append(f"series {out['series']}   phase {out['phase']}   run {out['run_id']}   can send orders: {out['can_send_orders']}")
    lines.append(f"seconds {c['seconds']}; markets begun {c['markets_begun']}, reported {c['markets_reported']}, with a result {c['markets_settled']}; "
                 f"seconds without a market {c['seconds_without_a_market']}; seconds the feed was unhealthy {c['seconds_the_feed_was_unhealthy']}")
    for m in out["markets"]:
        i = m["inputs"]
        if "orders_decided_by_the_rule" in m:
            same = m["paper_vs_frozen_on_the_same_orders"] or {}
            lines.append(f"  {m['ticker']}: result {m['result']}; {m['seconds_decided']} seconds; {m['orders_decided_by_the_rule']} orders by the rule; "
                         f"frozen ledger: {m['frozen_ledger']}; paper pilot stopped: {m['paper_stopped']}; paper against frozen on the same orders: "
                         f"{same.get('identical_fill_and_price')} of {same.get('orders_given_to_both')} identical; "
                         f"frozen {m['frozen_pnl']}, pilot {m['pilot_pnl']}, frozen minus pilot from all causes {m['frozen_minus_pilot_all_causes']}, "
                         f"of which the caps {(m['cap_effect'] or {}).get('dollars')}; frozen orders with an unknown outcome "
                         f"{m['frozen_orders_with_an_unknown_outcome']}")
            lines.append(f"    launch criteria ({qualify.RULES}; no permission to trade): {qualify.summary(m.get('qualification'))}")
        else:
            lines.append(f"  {m['ticker']}: result {m['result']}; seconds {i['seconds']}, with a row {i['seconds_with_a_row']}, eligible {i['eligible_seconds']}, "
                         f"with a value {i['seconds_with_a_value']}, with a ladder value {i['seconds_with_a_ladder_value']}, with flow {i['seconds_with_flow']}, "
                         f"feed unhealthy {i['seconds_the_feed_was_unhealthy']}" + (f"; {m['note']}" if m.get("note") else ""))
    for ticker, cmp in (out.get("against_the_handoff") or {}).items():
        lines.append(f"  against the handoff's expected output, {ticker}: {cmp['result']}; decisions {cmp['seconds_identical']} of {cmp['seconds_compared']} identical; "
                     f"orders {cmp['orders_identical']} of {cmp['orders_in_the_handoffs_ledger']} identical")
    if out["phase"] == "paper":
        t = out["paper"]
        lines.append(f"sums (made-up input; not a market result): orders by the rule {t['orders_decided_by_the_rule']}; frozen {t['frozen_pnl']}; "
                     f"pilot {t['pilot_pnl']}; frozen minus pilot from all causes {t['frozen_minus_pilot_all_causes']}; frozen orders with an "
                     f"unknown outcome {t['frozen_orders_with_an_unknown_outcome']} (in no sum)")
    else:
        lines.append(out["what_this_is"])
    lines.append(f"connections {p['connections']}; reconnections {p['reconnections']}; late seconds {p['late_seconds']}; late hand-offs {p['late_handoffs']}; "
                 f"numbering breaks {p['numbering_breaks']}; subscription commands sent {len(out['subscription_commands'])}")
    lines.append(out["how_it_was_played"])
    lines += ["REHEARSAL FAILED: " + x for x in out["problems"]] or ["REHEARSAL PASSED"]
    return "\n".join(lines)
