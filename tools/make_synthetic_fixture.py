"""Deterministic SYNTHETIC fixture generator. No market data of any kind is used.

Timestamps are in 2030 and the ticker is not a real Kalshi ticker.
Usage: python tools/make_synthetic_fixture.py > fixtures/synthetic/basic.json
"""
import json
import random
from decimal import Decimal

OPEN = 1893456000000      # 2030-01-01T00:00:00Z
N = 900
rng = random.Random(20300101)
strike = Decimal("1000")
spot = Decimal("1000")
prob = Decimal("0.50")
events, seq = [], {"spot": 0, "hourly": 0, "book": 0}


def emit(source, ts, lag, **payload):
    seq[source] += 1
    events.append(dict(recv_ts=ts, source_ts=ts - lag, source=source, seq=seq[source], **payload))


for i in range(N):
    ts = OPEN + i * 1000
    spot += Decimal(rng.randint(-12, 13))
    emit("spot", ts, 50, price=str(spot), size="1", taker_side=rng.choice(["buy", "sell"]))
    if i % 30 == 0:
        target = min(max(Decimal("0.5") + (spot - strike) / 200, Decimal("0.05")), Decimal("0.95"))
        prob = ((prob + target) / 2).quantize(Decimal("0.01"))
        emit("hourly", ts, 400, prob=str(prob))
    fair = min(max(Decimal("0.5") + (spot - strike) / 200, Decimal("0.04")), Decimal("0.96"))
    stale = Decimal(rng.randint(-9, 9)) / 100     # book lags fair value, which creates synthetic "edge"
    ya = min(max((fair + stale + Decimal("0.01")).quantize(Decimal("0.01")), Decimal("0.02")), Decimal("0.98"))
    na = min(max((1 - fair - stale + Decimal("0.01")).quantize(Decimal("0.01")), Decimal("0.02")), Decimal("0.98"))
    emit("book", ts, 20, yes_ask=str(ya), yes_size=str(rng.randint(0, 3)), no_ask=str(na), no_size=str(rng.randint(0, 3)))

fx = dict(
    label="SYNTHETIC fixture -- generated numbers, not market data, not Strategy A",
    market=dict(ticker="SYNTH15M-TEST-A", strike=str(strike), open_ts=OPEN, close_ts=OPEN + N * 1000,
                result="yes" if spot >= strike else "no"),
    events=events)
print(json.dumps(fx, indent=0))
