"""The pilot's evaluator: an independent, read-only consumer of the continuous feed owner's input (owner's approval of
23 December 2026: "a continuous read-only input path", "a single continuous read-only feed owner with separate shadow
and pilot consumers").

THE FEED OWNER is `kt shadow run` (user kt, the data key only). It owns every venue subscription, the hub, the 5 pm
policy, the ladder and the spot record; nothing is subscribed twice, and nothing here opens a connection. Each
second, in the pump's thread, after the hub is drained:

  1. THE EVALUATOR (this file), when configured (`[pilot] evaluator = true`; off by default, shown in the shadow
     preview). Its own strategy process (a second `client.Core`, started for real-money use, so an approval that does
     not cover it refuses it) and its own views, handed the IDENTICAL drained events in the identical order (the same
     objects: receipt and wall stamps, connection numbers, the 5 pm screen already applied) and stepped at the same
     second, FIRST, so that nothing the shadow consumer does delays it. Its own input coverage
     (`lookback.InputCoverage`, from the feed owner's start: it has received every connection from its first message).
     Its own book mirror. It shares the hub's facts and changes none of them: its coverage is added to the health its
     own market run reads (`EvaluatorHub`), never to the hub's.
  2. THE SHADOW CONSUMER (`series.SeriesRun`), as before.

It holds no key and no ledger of money. Until an armed sender (`modes/sender.py`, another user) connects to it, it
only observes. A sender's `hello` names one market; the evaluator accepts it only for a market the listing shows, not
yet open, not excluded by the 5 pm policy, with its own coverage reaching the market's first decision second, its
strategy process unfaulted, and no other market handed over. From then on that market has a market run of its own
(`pilot_run.MarketRun`: the same rule, the same 300 ms decision check, the same ladder and safeguards, a paper ledger
with the pilot's caps), whose eligible decisions are offered to the link (`LiveSession`): at most one instruction a
second, sent at once or not at all, never repeated, never held back. The shadow consumer's paper path for that
market closes at the hand-over and does not reopen (`SeriesRun.close_paper`): the paper and live order paths of one
market never both run. Observation goes on.

What a shadow authorization can do here: observe. It cannot reach the sender's socket except as the client of an
armed sender, and an armed sender exists only after its own preview, approval and arm (`modes/sender.py`)."""
from __future__ import annotations

import json
import os
import time
from collections import deque
from decimal import Decimal

from .. import fivepm, guards
from ..engine import Health
from ..strategy_a import live, lookback
from . import link, pilot_run

MS = 1_000_000


class EvaluatorHub:
    """The shared hub as the evaluator's market run reads it: the same facts (silence, gaps, connections, the break
    latch), its own checks added to the health, and nothing to drain (the evaluator was handed the drained events)."""

    def __init__(self, hub, checks):
        self._hub, self._checks = hub, list(checks)

    def __getattr__(self, name):
        return getattr(self._hub, name)

    def drain(self) -> list:
        return []

    def status(self, now: int) -> Health:
        h = self._hub.status(now)
        if not h.ok:
            return h
        for check in self._checks:
            h = check(now)
            if not h.ok:
                return h
        return Health(True)


STATUS = {"FILLED": "filled", "PARTIAL": "partial", "ZERO_FILL": "missed", "REJECTED": "rejected", "UNSENT": "unsent",
          "BLOCKED": "blocked", "UNKNOWN": "unresolved"}


class LiveSession:
    """The evaluator's half of the live path, for the one market handed over: an eligible decision becomes one
    instruction to the sender, sent at once or not at all. `mono_of(ts_ms)` is the decision second on CLOCK_MONOTONIC;
    the deadline sent is that plus the ceiling, so it is anchored to the scheduled second, not to any later moment."""

    def __init__(self, ep: link.Endpoint, hello: dict, *, mono_of, mono_now=time.monotonic_ns):
        self.ep, self.hello, self.session = ep, hello, hello["session"]
        self.mono_of, self.mono_now, self.ceiling_ms = mono_of, mono_now, int(hello["ceiling_ms"])
        self.stopped: str | None = None
        self.sent: dict[int, dict] = {}
        self.outcomes: dict[int, dict] = {}
        self.not_sent: deque = deque(maxlen=2000)
        self.counts = {"offered": 0, "sent": 0, "late_at_the_evaluator": 0, "not_sent_unhealthy": 0, "not_sent_stopped": 0,
                       "not_sent_link_closed": 0, "outcomes": 0}

    def _not(self, d, why: str, key: str) -> None:
        self.counts[key] += 1
        self.not_sent.append({"decision_ts": d.ts, "side": d.side, "why": why})

    def offer(self, d, health: Health, now_ms: int) -> None:
        self.counts["offered"] += 1
        if self.stopped is not None:
            return self._not(d, f"stopped: {self.stopped}", "not_sent_stopped")
        if self.ep.closed is not None:
            return self._not(d, f"the link ended: {self.ep.closed}", "not_sent_link_closed")
        if not health.ok:
            return self._not(d, f"feed unhealthy at the decision: {health.reason}", "not_sent_unhealthy")
        if d.ts in self.sent:
            return None
        deadline = self.mono_of(d.ts) + self.ceiling_ms * MS
        if self.mono_now() > deadline:                    # never sent late: a stale signal is not waited for
            return self._not(d, "past the deadline at the evaluator", "late_at_the_evaluator")
        msg = {"v": link.VERSION, "type": "order", "session": self.session, "run_id": self.hello["run_id"], "ticker": d.ticker,
               "decision_ts": int(d.ts), "decided_ms": int(now_ms), "deadline_mono_ns": int(deadline), "side": d.side,
               "count": str(d.count), "limit": str(d.limit), "fair_value": str(d.fair_value)}
        if self.ep.send(msg):
            self.sent[d.ts] = msg
            self.counts["sent"] += 1
        else:
            self._not(d, f"the link ended: {self.ep.closed}", "not_sent_link_closed")
            self.stopped = self.stopped or "the link ended"

    def fault(self, now_ms: int, why: str) -> None:
        if self.stopped is None:
            self.stopped = "fault"
            self.ep.send({"v": link.VERSION, "type": "fault", "session": self.session, "why": str(why)[:300]})

    def on_message(self, msg: dict) -> None:
        if msg["type"] == "outcome":
            self.outcomes[msg["decision_ts"]] = msg
            self.counts["outcomes"] += 1
        elif msg["type"] == "stopped":
            self.stopped = self.stopped or f"the sender stopped the pilot: {msg['why']}"[:300]

    def opportunities(self) -> dict:
        """The orders as the sender reported them, in the shape of `measure.engine_opportunities`. The sender's own
        ledger is the record; this is what the evaluator was told."""
        out = {}
        for ts, msg in self.sent.items():
            o = self.outcomes.get(ts)
            out[(msg["ticker"], ts, msg["side"])] = dict(
                status=STATUS.get(o["status"], "unresolved") if o else "unresolved", side=msg["side"], count=msg["count"], limit=msg["limit"],
                filled=o["filled"] if o else "0", avg_price=o["avg_price"] if o else None, fee=o["fee"] if o else None, decision_ts=ts,
                intent_id=o["intent_id"] if o else None, reason=o["reason"] if o else "no outcome reported")
        return out

    def summary(self) -> dict:
        return dict(self.counts, stopped=self.stopped, link_closed=self.ep.closed, run_id=self.hello["run_id"],
                    not_sent=list(self.not_sent)[-20:])


class Evaluator:
    """See the module's text. Everything here runs in the pump's thread, except `on_break` (the readers' threads)."""

    def __init__(self, *, core, view, hub, clock, series, permit, control_ledger, parity_verified: bool, state_dir: str, fees, ticks_of,
                 socket_path: str, ladder_cov=None, ladder_feed=None, mono_of=None, mono_now=time.monotonic_ns, result_wait_s: int = 900,
                 after_close_s: int = 2, required=None, permits=()):
        self.core, self.view, self.hub, self.clock, self.series = core, view, hub, clock, series
        self.permit, self.control_ledger, self.parity_verified, self.permits = permit, control_ledger, parity_verified, permits
        self.state_dir, self.fees, self.ticks_of, self.socket_path = state_dir, fees, ticks_of, socket_path
        self.ladder_cov = ladder_cov
        self.required = None if required is None else dict(required)   # the frozen look-backs (`lookback.REQUIRED`); a test's own for a synthetic series
        self.coverage = lookback.InputCoverage(hub, ladder=ladder_feed, required=self.required)
        self.hub_view = EvaluatorHub(hub, [self.coverage.check])
        offset = getattr(clock, "offset_ns", None)
        self.mono_of = mono_of or ((lambda ts_ms: int(ts_ms) * MS - offset) if offset is not None
                                   else (lambda ts_ms: mono_now() - (clock() - int(ts_ms)) * MS))
        self.mono_now = mono_now
        self.result_wait_s, self.after_close_s = result_wait_s, after_close_s
        self.mirror = live.BookMirror()
        self.started_ms = clock()
        self.fault: str | None = None
        self.ep: link.Endpoint | None = None
        self.hello: dict | None = None
        self.session: LiveSession | None = None
        self.run: pilot_run.MarketRun | None = None
        self.market: dict | None = None
        self.on_handover = None                          # `ticker -> None`: the shadow consumer closes its paper path for it
        self.held_back = lambda: None                    # why the feed owner hands no market over yet (its paper run still waits), or None
        self.rows: dict = {}
        self.ladder_reads: dict = {}
        self.reports: deque = deque(maxlen=20)
        self.decided: deque = deque(maxlen=2)          # (ticker, [(decision, health ok)]) of the latest markets handed over
        self.log: deque = deque(maxlen=500)
        self.counts = {"seconds": 0, "hellos": 0, "handovers": 0, "hellos_refused": 0, "heartbeats": 0, "breaks_told": 0, "connect_failed": 0}
        self._next_try_ms = 0
        latch = getattr(hub, "latch", None)
        if latch is not None and hasattr(latch, "listeners"):
            latch.listeners.append(self.on_break)
        os.makedirs(state_dir, exist_ok=True)

    # ---- input ------------------------------------------------------------------------------------
    def on_events(self, evs) -> None:
        for ev in evs:
            if ev["source"] == "kalshi":
                self.mirror.hold(ev["recv_ns"], ev["conn"], ev["raw"])
            self.core.on_event(ev)

    def tick(self, now_ms: int, evs) -> None:
        second = now_ms - now_ms % 1000
        self.on_events(evs)
        rows = None if self.fault else self.core.step(second)
        if rows is None and self.fault is None:
            self.fault = f"the evaluator's strategy process failed: {getattr(self.core, 'fault', None)}"
            self.log.append({"ts": now_ms, "what": "fault", "why": self.fault})
        self.rows = rows or {}
        self.ladder_reads = {} if self.ladder_cov is None else {
            t: v for t, v in ((t, self.ladder_cov.verdict(r)) for t, r in self.rows.items()) if v is not None}
        self.mirror.advance(second * MS)
        self.coverage.update(now_ms)
        self._link(now_ms)
        if self.run is not None:
            m = self.market
            if self.fault and self.session is not None:
                self.session.fault(now_ms, self.fault)
            if m["open_ts"] <= second < m["close_ts"]:
                self.run.tick(now_ms)
            self._heartbeat(second)
            self._end(second // 1000)
        self.counts["seconds"] += 1

    def ladder_block(self, d) -> tuple[str, str] | None:
        from ..strategy_a import ladder
        v = self.ladder_reads.get(d.ticker)
        return None if v is None else ladder.Coverage.block(v)

    # ---- the link -----------------------------------------------------------------------------------
    def _link(self, now_ms: int) -> None:
        if self.ep is None:
            if self.run is None and now_ms >= self._next_try_ms and os.path.exists(self.socket_path):
                try:
                    self.ep = link.connect(self.socket_path)
                except OSError as e:                     # a socket left by an ended sender: tried again in 5 s
                    self.counts["connect_failed"] += 1
                    self.log.append({"ts": now_ms, "what": "connect_failed", "why": type(e).__name__})
                    self.ep, self._next_try_ms = None, now_ms + 5000
            if self.ep is None:
                return
        for msg in self.ep.poll():
            if self.hello is None:
                self._on_hello(msg, now_ms)
            elif self.session is not None:
                self.session.on_message(msg)
        if self.ep is not None and self.ep.closed is not None and self.session is None:
            self.log.append({"ts": now_ms, "what": "link_closed", "why": self.ep.closed})
            self.ep, self.hello = None, None             # no market was handed over: wait for another armed sender
            self._next_try_ms = now_ms + 5000

    def _refuse(self, why: str, now_ms: int) -> None:
        self.counts["hellos_refused"] += 1
        self.log.append({"ts": now_ms, "what": "refused", "why": why})
        self.ep.send({"v": link.VERSION, "type": "refuse", "why": why[:500]})
        self.ep.close("refused: " + why[:200])

    def handover_blockers(self, hello: dict, now_ms: int) -> list[str]:
        """Why this evaluator does not take the market a sender names, now."""
        why = []
        if self.fault:
            why.append(self.fault)
        if self.held_back() is not None:
            why.append(self.held_back())
        if self.run is not None:
            why.append("another market is handed over to this evaluator")
        listed = self.series.markets.get(hello["ticker"])
        if listed is None:
            why.append("the listing does not show this market")
        elif (listed["open_s"] * 1000, listed["close_s"] * 1000) != (hello["open_ts"], hello["close_ts"]):
            why.append("the sender's open and close are not the listing's")
        if now_ms >= hello["open_ts"]:
            why.append("the market has opened: a hand-over is made before the open, never during the market")
        if fivepm.market_excluded(hello["close_ts"] // 1000):
            why.append("the 5 pm policy excludes this market")
        if guards.is_crypto_ticker(hello["ticker"]):              # a BTC market: the feed owner's own authorization covers it, now
            try:
                if self.permit is None:
                    raise guards.IsolationError("none")
                self.permit.require_live(now_ms, hello["ticker"])
            except Exception as e:  # noqa: BLE001 - whatever the reason, no hand-over
                why.append(f"the feed owner's authorization does not cover this market ({e})")
        why += lookback.evaluator_blockers(hello["open_ts"] // 1000, hello["close_ts"] // 1000 - 1, self.coverage.since, required=self.required)
        if getattr(self.hub, "options_required", True):           # the model's options input: shown ready now, never assumed
            check = getattr(self.hub, "options_health", None)
            h = check(now_ms) if check is not None else Health(False, "this hub cannot show it")
            if not h.ok:
                why.append(f"the options input is not shown ready ({h.reason})")
        return why

    def _on_hello(self, msg: dict, now_ms: int) -> None:
        self.counts["hellos"] += 1
        if msg["type"] != "hello":
            return self._refuse("the first line was not a hello", now_ms)
        why = self.handover_blockers(msg, now_ms)
        if why:
            return self._refuse("; ".join(why), now_ms)
        market = {"ticker": msg["ticker"], "open_ts": msg["open_ts"], "close_ts": msg["close_ts"]}
        listed = self.series.markets[msg["ticker"]]
        ticks = self.ticks_of(listed)
        if ticks is None:
            return self._refuse("the listing gives no price grid for this market", now_ms)
        strategy = self.view(market)
        folder = os.path.join(self.state_dir, "paper")
        os.makedirs(folder, exist_ok=True)
        run_id = f"{msg['run_id']}-{msg['ticker']}"
        try:
            paper = pilot_run.paper_session(folder, run_id, market, clock=self.clock, fees=self.fees, ticks=ticks, model_pin=strategy.MODEL_PIN,
                                            required_margin=strategy.required_margin, stop_file=os.path.join(self.state_dir, "STOP"))
        except Exception as e:  # noqa: BLE001 - no fee rule or price grid: no hand-over
            return self._refuse(f"no simulated pilot ledger: {type(e).__name__}: {e}", now_ms)
        self.hello, self.market = msg, market
        self.session = LiveSession(self.ep, msg, mono_of=self.mono_of, mono_now=self.mono_now)
        self.run = pilot_run.MarketRun(strategy=strategy, market=market, paper=paper, clock=self.clock, hub=self.hub_view,
                                       control_ledger=self.control_ledger, parity_verified=self.parity_verified, shadow_permit=self.permit,
                                       frozen_sim=None, extra_safeguard=self.ladder_block, live_session=self.session, permits=self.permits)
        self.run.mirror = self.mirror
        if self.on_handover is not None:
            self.on_handover(msg["ticker"])
        self.counts["handovers"] += 1
        self.ep.send({"v": link.VERSION, "type": "accept", "session": msg["session"],
                      "evaluator": {"started_ms": self.started_ms, "pid": os.getpid(), "model_pin": str(getattr(self.core, "MODEL_PIN", "")),
                                    "received_unbroken_from_ms": dict(self.coverage.since)}})
        self.log.append({"ts": now_ms, "what": "handed_over", "ticker": msg["ticker"], "run_id": msg["run_id"]})

    def on_break(self, b: dict) -> None:
        """A reader's thread noted a break on the latch: told to the sender at once, as the order's last check in one
        process would have seen it at once. The evaluator's own ticks see it too."""
        s = self.session
        if s is None or self.market is None or s.ep.closed is not None:
            return
        second = b["ts_ms"] - b["ts_ms"] % 1000
        if s.ep.send({"v": link.VERSION, "type": "health", "session": s.session, "second": int(second), "ok": False,
                      "why": f"{b['source']} connection ended ({b['kind']})", "break": dict(b), "mono_ns": int(self.mono_now())}):
            self.counts["breaks_told"] += 1

    def _heartbeat(self, second: int) -> None:
        s = self.session
        if s is None or s.ep.closed is not None:
            return
        h = self.hub_view.status(self.clock())
        m = self.market
        b = self.hub.latch.first_within(m["open_ts"], m["close_ts"]) if getattr(self.hub, "latch", None) is not None else None
        if s.ep.send({"v": link.VERSION, "type": "health", "session": s.session, "second": int(second), "ok": bool(h.ok and b is None and s.stopped is None),
                      "why": None if h.ok and b is None else (h.reason or "a break inside the market's life")[:300], "break": b,
                      "mono_ns": int(self.mono_now())}):
            self.counts["heartbeats"] += 1

    # ---- the end of the market ----------------------------------------------------------------------
    def _end(self, s: int) -> None:
        m = self.market
        close_s = m["close_ts"] // 1000
        if s < close_s + self.after_close_s:
            return
        listed = self.series.markets.get(m["ticker"]) or {}
        result = listed.get("result") if listed.get("result") in ("yes", "no") else None
        if result is None and s < close_s + self.result_wait_s:
            return
        self.decided.append((m["ticker"], [(d.as_dict(), h.ok) for d, h in self.run.loop.record]))
        try:
            rep = self.run.finish(result, actual_label="actual (as the sender reported it; the sender's ledger is the record)",
                                  frozen_note="the frozen ledger of this market is the shadow consumer's run of the same market")
        finally:
            self.run.paper.ledger.close()
        if self.session.ep.closed is None:
            self.session.ep.send({"v": link.VERSION, "type": "done", "session": self.session.session, "result": result})
            self.session.ep.close("the market was reported")
        out = {k: rep[k] for k in ("run_id", "ticker", "result", "model_pin", "seconds_decided", "orders_decided_by_the_rule", "skips_by_reason",
                                   "feed_faults", "unhealthy_seconds_in_market", "connection_break_in_market", "live", "paper_stopped")}
        out["safeguard_blocks"] = len(rep["safeguard_blocks"])
        out["measurement"] = {k: v for k, v in rep["measurement"].items() if k != "rows"}
        self.reports.append(out)
        path = os.path.join(self.state_dir, f"{self.hello['run_id']}.report.json")
        with open(path + ".tmp", "w") as fh:
            json.dump(out, fh, default=str, sort_keys=True)
        os.replace(path + ".tmp", path)
        self.log.append({"ts": s * 1000, "what": "market_reported", "ticker": m["ticker"]})
        self.run = self.session = self.market = self.hello = None
        self.ep = None

    # ---- what the arm reads ---------------------------------------------------------------------------
    def snapshot(self) -> dict:
        """What the feed owner publishes of the evaluator (`publish`): its start, its strategy process, its coverage."""
        return dict(started_ms=self.started_ms, pid=os.getpid(), fault=self.fault, model_pin=str(getattr(self.core, "MODEL_PIN", "")),
                    received_unbroken_from_ms=dict(self.coverage.since), latest_break_ms=dict(self.coverage.broke),
                    restarts=dict(self.coverage.restarts), handed_over=None if self.market is None else self.market["ticker"])


EVIDENCE = "evidence.json"
CONTROL_SNAPSHOT = "control.snapshot.db"
PUBLISH_EVERY_S = 30            # how often the feed owner writes what the sender's preview and arm read
FRESH_WITHIN_S = 90             # older evidence is no evidence


def snapshot_control(control_path: str, folder: str) -> dict:
    """A consistent copy of the feed owner's control ledger (the permissions, the approvals, the safety
    record) for the sender, who cannot read the feed owner's folder: SQLite's own backup, in rollback-journal mode so
    that a reader needs no write access anywhere, written atomically at `0640`. Returns its digest and size, which the
    evidence names: the sender uses this copy only if it is the one the evidence it read names."""
    import hashlib
    import sqlite3
    path = os.path.join(folder, CONTROL_SNAPSHOT)
    tmp = path + ".tmp"
    if os.path.exists(tmp):
        os.remove(tmp)
    src = sqlite3.connect(f"file:{control_path}?mode=ro", uri=True)
    try:
        dst = sqlite3.connect(tmp)
        try:
            src.backup(dst)
            dst.execute("PRAGMA journal_mode=DELETE")
        finally:
            dst.close()
    finally:
        src.close()
    os.chmod(tmp, 0o640)
    with open(tmp, "rb") as fh:
        data = fh.read()
        os.fsync(fh.fileno())
    os.replace(tmp, path)
    return {"sha256": hashlib.sha256(data).hexdigest(), "bytes": len(data)}


def publish(folder: str, *, now_ms: int, owner: dict, evaluator: dict | None, shadow_ev: dict, history: dict,
            control_path: str | None = None) -> str:
    """Write the evidence the sender reads (atomically; readable by the sender's group, `0640` in a setgid folder).
    Data-quality claims of the feed owner, computed from its own records by the same functions as before: the eight
    markets, the ladder comparison, the spot history, the evaluator's coverage; and, with `control_path`, a copy of
    the control ledger (`snapshot_control`), first. The sender's own checks are about money and authorization; it
    cannot see the input and does not claim to."""
    os.makedirs(folder, exist_ok=True)
    control = snapshot_control(control_path, folder) if control_path else None
    doc = dict(written_ms=int(now_ms), owner=owner, evaluator=evaluator, control_snapshot=control,
               shadow={k: shadow_ev.get(k) for k in ("healthy", "blockers", "feed_status", "run_id", "markets_read", "last_market", "last_close_ts",
                                                     "rules")},      # `rules`: the launch criteria the eight were judged under (`qualify.RULES`)
               history={k: history.get(k) for k in ("blockers", "history")})
    path = os.path.join(folder, EVIDENCE)
    tmp = path + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o640)
    with os.fdopen(fd, "w") as fh:
        json.dump(doc, fh, default=str, sort_keys=True)
        fh.flush()
        os.fsync(fh.fileno())
    os.chmod(tmp, 0o640)
    os.replace(tmp, path)
    return path


def read_evidence(folder: str, now_ms: int) -> tuple[dict | None, list[str]]:
    """(the published evidence, why it cannot be used). Missing, unreadable or older than `FRESH_WITHIN_S`: none."""
    path = os.path.join(folder, EVIDENCE)
    try:
        with open(path) as fh:
            doc = json.load(fh)
    except FileNotFoundError:
        return None, ["the feed owner has published no evidence (is the shadow run running with the evaluator configured?)"]
    except (OSError, ValueError) as e:
        return None, [f"the feed owner's evidence cannot be read ({type(e).__name__})"]
    age = int(now_ms) - int(doc.get("written_ms") or 0)
    if age < 0 or age > FRESH_WITHIN_S * 1000:
        return None, [f"the feed owner's evidence is {age // 1000} s old (more than {FRESH_WITHIN_S}): not current"]
    if not isinstance(doc.get("evaluator"), dict):
        return None, ["the feed owner runs no evaluator: the pilot's decisions would have no independent consumer ([pilot] evaluator = true)"]
    return doc, []


__all__ = ["Evaluator", "EvaluatorHub", "LiveSession", "publish", "read_evidence", "snapshot_control"]
