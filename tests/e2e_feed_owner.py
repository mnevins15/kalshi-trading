"""The feed owner's side of the BTC pilot for tests/test_sender_e2e.py, in a process of its own.

It does what the shadow run does for the isolated sender, with stand-in inputs:
- it publishes the evidence the sender reads (`evaluator.publish`, with the copy of the control ledger);
- it plays the evaluator's half of the link: the accept, a heartbeat every second, and the instructions, which the
  evaluator's own `LiveSession` builds (the deadline is the scheduled second + 300 ms on the same clock arithmetic).

A plan can also send what the real evaluator never would: a forged session token, a repeat of an instruction, a
break in the market's life, or a STOP switch set just before an instruction. It decides nothing about prices: every
instruction is one contract at 0.55 with a fair value of 0.60, at the seconds the plan names, of YES unless the plan
names the other side for it ("side": "no": the limit and the fair value are then NO's, as the rule gives them).

"until_sent": n on an instruction: when the sender answers that this machine was too slow for it (it is then never sent),
a new instruction is given at a later second, n times at most; the rest of the plan moves as far. The clock is real and
the sender's 300 ms are not the test's to change: what a test of one sent order needs is one that was in time.

    python -I -B tests/e2e_feed_owner.py <spec.json>          (offline only: KT_OFFLINE=1, a test clock offset)
"""
import json
import os
import sys
import threading
import time
from decimal import Decimal

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(HERE), "src"))

from kalshi_trading import cli, guards  # noqa: E402
from kalshi_trading.engine import Health  # noqa: E402
from kalshi_trading.modes import evaluator as evm, link, pilot_live  # noqa: E402
from kalshi_trading.strategy import Decision  # noqa: E402

MS = 1_000_000
TOO_SLOW = ("handoff_late", "late_at_the_sender")              # the sender's own reasons for an instruction it sent nothing for: past its deadline


def main(path: str) -> int:
    if not guards.offline():
        raise SystemExit("offline tests only")
    with open(path) as fh:
        spec = json.load(fh)
    plan = spec["plan"]
    clock, _ = cli._clocks()
    open_s, close_s = spec["open_ms"] // 1000, spec["close_ms"] // 1000
    out = {"got": [], "orders": [], "accepted": False, "error": None}
    snap = {"started_ms": clock() - 4 * 3600_000, "pid": os.getpid(), "fault": None, "model_pin": spec["model_pin"],
            "received_unbroken_from_ms": spec["coverage"], "latest_break_ms": None, "restarts": 0, "handed_over": None}
    quit_ = threading.Event()
    lock = threading.Lock()                                    # the publisher thread and the hand-over both publish

    def save():
        with open(spec["result"] + ".tmp", "w") as fh:
            json.dump(out, fh)
        os.replace(spec["result"] + ".tmp", spec["result"])

    def publish():
        with lock:
            _publish()

    def _publish():
        now = clock()
        ev = pilot_live.shadow_evidence(spec["feed_state"], now // 1000)
        evm.publish(spec["published"], now_ms=now, owner={"pid": os.getpid(), "boot_id": "e2e", "started_ms": snap["started_ms"], "run_id": "shadow-x"},
                    evaluator=dict(snap), shadow_ev=ev, history=spec["history"], control_path=os.path.join(spec["feed_state"], "control.db"))

    def publisher():
        while not quit_.is_set():
            publish()
            quit_.wait(2.0)

    publish()
    threading.Thread(target=publisher, daemon=True).start()
    with open(spec["result"] + ".ready", "w") as fh:            # the evidence is out: the test may preview now
        fh.write("1")

    end = time.monotonic() + spec.get("connect_within_s", 60)
    ep = None
    while ep is None and time.monotonic() < end and not os.path.exists(spec["result"] + ".quit"):
        if os.path.exists(spec["socket"]):
            try:
                ep = link.connect(spec["socket"], timeout_s=2.0)
            except OSError:
                ep = None
        if ep is None:
            time.sleep(0.1)
    if ep is None:
        out["error"] = "no sender to connect to"
        save()
        quit_.set()
        return 0
    hello = [m for m in ep.wait(10) if m.get("type") == "hello"]
    out["got"] += hello
    if not hello:
        out["error"] = "no hello"
        save()
        return 1
    hello = hello[0]
    if plan.get("refuse_handover"):
        ep.send({"v": link.VERSION, "type": "refuse", "why": plan["refuse_handover"]})
        out["got"] += ep.wait(5)
        save()
        quit_.set()
        return 0
    snap["handed_over"] = hello["ticker"]
    ep.send({"v": link.VERSION, "type": "accept", "session": hello["session"],
             "evaluator": {"started_ms": snap["started_ms"], "pid": os.getpid(), "model_pin": spec["model_pin"],
                           "received_unbroken_from_ms": spec["coverage"]}})
    out["accepted"] = True
    publish()
    live = evm.LiveSession(ep, hello, mono_of=lambda ts: ts * MS - clock.offset_ns)
    breaks = {open_s + k for k in plan.get("break_at", [])}
    io = threading.Lock()                                      # one reader-writer at a time; read before every write,
                                                               # as the evaluator's own tick does (it polls, then offers)

    def drain():
        for m in ep.poll():
            out["got"].append(m)
            live.on_message(m)

    def heartbeat():
        while not quit_.is_set() and ep.closed is None:
            s = clock() // 1000
            b = {"source": "e2e", "ts_ms": s * 1000, "kind": "gap", "why": "a gap the plan injected"} if s in breaks else None
            with io:
                drain()
                if ep.closed is None:
                    ep.send({"v": link.VERSION, "type": "health", "session": hello["session"], "second": int(s), "ok": b is None,
                             "why": None if b is None else "a break inside the market's life", "break": b, "mono_ns": time.monotonic_ns()})
            quit_.wait(1.0 - (time.time() % 1.0) + 0.05)
    threading.Thread(target=heartbeat, daemon=True).start()

    def outcome_of(ts: int, within_s: float = 15.0) -> dict:
        end = time.monotonic() + within_s
        while time.monotonic() < end and ep.closed is None:
            with io:
                drain()
            for m in list(out["got"]):
                if m["type"] == "outcome" and m["decision_ts"] == ts:
                    return m
            time.sleep(0.005)
        return {}

    def planned():
        moved, at = 0, {}                                      # by how many seconds the plan has moved; where each instruction of it was given last
        for o in plan.get("orders", []):
            for again in range(o.get("until_sent", 0) + 1):
                at[o["at"]] = o["at"] + moved
                yield dict(o, at=at[o["at"]], **({"repeat_of": at[o["repeat_of"]]} if o.get("repeat_of") is not None else {}))
                if again == o.get("until_sent", 0) or not str(outcome_of((open_s + at[o["at"]]) * 1000).get("reason") or "").startswith(TOO_SLOW):
                    break
                # two seconds on, not one: the next first order is proven anew, and its balance read keeps a second from the last one
                moved = max(moved + 2, clock() // 1000 + 1 - open_s - o["at"])

    for o in planned():
        at_ms = (open_s + o["at"]) * 1000
        while clock() < at_ms + o.get("decided_after_ms", 20) and ep.closed is None:
            with io:
                drain()
            time.sleep(0.002)
        if ep.closed is not None:
            break
        io.acquire()
        drain()
        if ep.closed is not None:
            io.release()
            break
        if o.get("stop_first"):
            open(os.path.join(spec["feed_state"], "STOP"), "a").close()
        d = Decision(ts=at_ms, ticker=hello["ticker"], gates={}, skip=None, side=o.get("side", "yes"), count=Decimal("1"),
                     limit=Decimal(o.get("limit", "0.55")), fair_value=Decimal(o.get("fair", "0.60")))
        if o.get("repeat_of") is not None:
            msg = dict(live.sent[(open_s + o["repeat_of"]) * 1000])
            ep.send(msg)
        elif o.get("forge") == "token":
            msg = {"v": link.VERSION, "type": "order", "session": link.token(), "run_id": hello["run_id"], "ticker": hello["ticker"],
                   "decision_ts": at_ms, "decided_ms": clock(), "deadline_mono_ns": at_ms * MS - clock.offset_ns + 300 * MS,
                   "side": "yes", "count": "1", "limit": "0.55", "fair_value": "0.60"}
            ep.send(msg)
        else:
            live.offer(d, Health(True), clock())
            msg = live.sent.get(at_ms)
        io.release()
        out["orders"].append(msg)
        save()
    # The outcomes, then the end: the evaluator closes the link once it has heard what it waited for.
    want = plan.get("outcomes", len(plan.get("orders", []))) + max(0, len(out["orders"]) - len(plan.get("orders", [])))   # one more for each given again
    end = time.monotonic() + plan.get("wait_s", 15)
    while time.monotonic() < end and ep.closed is None:
        with io:
            got = ep.wait(0.2)
        for m in got:
            out["got"].append(m)
            live.on_message(m)
        if plan.get("until_stopped"):
            if any(m["type"] == "stopped" for m in out["got"]):
                break
        elif len([m for m in out["got"] if m["type"] in ("outcome", "stopped")]) >= max(want, 1) and not plan.get("hold"):
            break
        if os.path.exists(spec["result"] + ".quit"):
            break
    out["closed_by_sender"] = ep.closed
    quit_.set()
    ep.close("the evaluator is done")
    save()
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1]))
