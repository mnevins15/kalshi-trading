"""One strategy process for a run over several markets (`client.Core`) and each market's view of it
(`client.StrategyA`). The process here is a scripted stand-in: nothing private is needed. The real process is run the
same way, two markets at once, in tests/test_strategy_a.py."""
from decimal import Decimal

import pytest

from kalshi_trading.strategy_a import client

D = Decimal
T = 1_795_000_000                                         # a whole second of November 2026 (made up)
NS = 10**9


class Scripted:
    """Stands where `client.Worker` stands: answers `step` with a row for each market it was told is open."""

    hello = {"config_digest": "c" * 64, "model_digest": "m" * 64, "wrapper": "strategy-a-wrapper-test", "margin": 0.02}

    def __init__(self, open_markets=("M-A", "M-B")):
        self.open, self.asked, self.closed, self.fail = list(open_markets), [], 0, None

    def request(self, obj, timeout=None):
        self.asked.append(obj)
        if self.fail:
            raise client.WorkerFault(self.fail)
        if obj["op"] == "step":
            return {"rows": [self.row(ticker, obj["t"]) for ticker in self.open]}
        if obj["op"] == "ladder_listing" and obj["markets"] == "a tie":
            return {"refused": "two events close and opened at the same instants", "hourly_events": 3}
        return {"ok": True}

    @staticmethod
    def row(ticker, t):
        order = ticker == "M-A"                           # the rule wants YES in A and nothing in B
        return {"ticker": ticker, "t_s": t, "second": t - T, "eligible": True, "gate_flow": True, "gate_ladder": order, "S3": 0.47, "mid": 0.4,
                "side": "yes" if order else None, "quantity": 1 if order else None, "limit_px": 4500 if order else None,
                "reason": "order" if order else "ladder: no value", "seen_from_open": True}

    def close(self):
        self.closed += 1


def core_of(tmp_path, worker=None):
    worker = worker or Scripted()
    return client.Core(str(tmp_path), worker=worker, pin={"version": "test", "outer_sha256": "a" * 64}), worker


def raw(source, at_ns, text="{}"):
    return {"source": source, "recv_ns": at_ns, "wall_ns": at_ns, "conn": 1, "raw": text}


def steps(worker):
    return [r for r in worker.asked if r["op"] == "step"]


def test_one_process_prices_a_second_once_and_each_market_reads_its_own_row(tmp_path):
    core, w = core_of(tmp_path)
    a, b, c = (client.StrategyA({"ticker": t}, core=core) for t in ("M-A", "M-B", "M-NOT-OPEN"))
    assert a.worker is b.worker is w and a.MODEL_PIN == b.MODEL_PIN and "wrapper-test" in a.MODEL_PIN and a.required_margin == D("0.02")
    b.on_event(raw("coinbase", T * NS + 5))               # received just after second T: belongs to second T + 1
    a.on_event(raw("kalshi", T * NS - 7))
    a.on_event(raw("kraken", T * NS - 9))
    c.on_event(raw("kalshi", T * NS))                     # stamped exactly at the second: read at it
    da = a.decide(T * 1000)
    db, dc = b.decide(T * 1000), c.decide(T * 1000)
    assert len(steps(w)) == 1                             # the second was priced once, for all three
    sent = steps(w)[0]
    assert sent["t"] == T and [(e[0], e[1]) for e in sent["events"]] == [("kraken", T * NS - 9), ("kalshi", T * NS - 7), ("kalshi", T * NS)]
    assert [e[0] for e in core.pending] == ["coinbase"]   # the later message waits for its own second
    assert (da.side, da.count, da.limit, da.fair_value, da.skip) == ("yes", D(1), D("0.45"), D("0.47"), None)
    assert da.gates == {"eligible": True, "flow": True, "ladder": True} and da.features["second"] == 0 and da.ticker == "M-A"
    assert (db.side, db.skip, db.ticker) == (None, "ladder: no value", "M-B") and db.features["S3"] == 0.47
    assert dc.skip.startswith("no row") and dc.gates == {"row": False}
    assert a.rows is b.rows is core.rows and set(core.rows) == {"M-A", "M-B"}
    a.decide(T * 1000 + 1000)
    assert len(steps(w)) == 2 and [e[0] for e in steps(w)[1]["events"]] == ["coinbase"] and core.pending == []
    assert b.decide(T * 1000 + 1000).skip == "ladder: no value" and len(steps(w)) == 2


def test_a_second_asked_for_out_of_order_is_a_fault_for_every_market(tmp_path):
    core, w = core_of(tmp_path)
    a, b = (client.StrategyA({"ticker": t}, core=core) for t in ("M-A", "M-B"))
    assert a.decide((T + 5) * 1000).side == "yes"
    back = b.decide((T + 4) * 1000)
    assert back.skip == f"fault: second {T + 4} asked for after second {T + 5}" and back.gates == {"strategy_process": False}
    assert a.decide((T + 6) * 1000).skip.startswith("fault:") and a.fault == b.fault == core.fault
    assert len(steps(w)) == 1                             # nothing more was asked of the process
    assert a.on_event({"source": "minutes", "rows": []}) is None and len(w.asked) == 1


def test_a_request_the_process_declines_changes_nothing_and_is_recorded(tmp_path):
    core, w = core_of(tmp_path)
    a = client.StrategyA({"ticker": "M-A"}, core=core)
    assert a.on_event({"source": "ladder_listing", "markets": [], "received_s": T}) == {"ok": True} and core.refusals == []
    got = a.on_event({"source": "ladder_listing", "markets": "a tie", "received_s": T})
    assert got["refused"].startswith("two events") and core.refusals == [{"what": "ladder_listing", "why": got["refused"]}]
    assert core.fault is None and a.decide(T * 1000).side == "yes"       # a refusal is not a fault: the listing before stays in force
    assert w.asked[1] == {"op": "ladder_listing", "markets": "a tie", "received_s": T}     # passed on untouched, less its name
    with pytest.raises(ValueError, match="does not read"):
        a.on_event({"source": "kraken_futures", "raw": "{}"})


def test_a_failed_process_ends_decisions_for_good_and_a_view_never_closes_what_it_shares(tmp_path):
    core, w = core_of(tmp_path)
    a, b = (client.StrategyA({"ticker": t}, core=core) for t in ("M-A", "M-B"))
    assert a.decide(T * 1000).side == "yes"
    w.fail = "the strategy process ended"
    assert a.decide((T + 1) * 1000).skip == "fault: the strategy process ended"
    w.fail = None                                         # even if the process answered again, the run stays faulted
    asked = len(w.asked)
    assert b.decide((T + 1) * 1000).skip.startswith("fault:") and b.decide((T + 2) * 1000).skip.startswith("fault:") and len(w.asked) == asked
    a.close()
    b.close()
    assert w.closed == 0                                  # the run owns the process, not a market's view
    core.close()
    assert w.closed == 1


def test_a_strategy_on_its_own_owns_and_closes_its_process(tmp_path):
    w = Scripted()
    s = client.StrategyA({"ticker": "M-A"}, str(tmp_path), worker=w, pin={"version": "test", "outer_sha256": "a" * 64})
    assert s.decide(T * 1000).side == "yes" and s.core.worker is w and s.use == "offline-replay" and s.APPROVED
    s.close()
    assert w.closed == 1
