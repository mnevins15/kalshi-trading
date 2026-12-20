"""Write the regression golden for the SYNTHETIC fixture.

This is a self-generated golden for the toy adapter. It guards against
accidental changes in the pipeline; it is NOT reference parity for Strategy A.
Usage: PYTHONPATH=src python tools/make_synthetic_expected.py > fixtures/synthetic/basic.expected.json
"""
import json

from kalshi_trading.modes import replay

fx = replay.load_fixture("fixtures/synthetic/basic.json")
m = fx["market"]
strat = replay.load_strategy("synthetic", m)
events = sorted(fx["events"], key=lambda e: (e["recv_ts"], e["seq"]))
decisions = replay.decisions_for(fx)
fills = {f"{m['ticker']}|{d.ts}|{d.side}": replay.simulate_fill(d, replay.book_at(events, d.ts + replay.REGISTERED_DELAY_MS),
                                                               strat.reference_fee)
         for d in decisions if d.skip is None}
print(json.dumps(dict(label="SYNTHETIC self-golden (not Strategy A reference parity)",
                      decisions=[d.as_dict() for d in decisions], fills=fills), indent=0))
