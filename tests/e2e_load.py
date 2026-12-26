"""A stand-in for the feed side's use of the machine, for tests/test_sender_e2e.py. NOT the feed owner and NOT the
frozen chain: a load of a known shape, so that the sender's timing can be measured beside it.

On the run's own timeline (the offline tests' clock offset), from 5 ms past every second it is busy for `burst_ms`.
That is when the shadow consumer and the evaluator tick (`strategy_a/pump.py`), the very moment the sender works on
that second's instruction. Between bursts it decodes made-up venue messages (Coinbase trades, Kalshi book deltas) at
`rate` a second. It stops at `until_s` on CLOCK_MONOTONIC, or on SIGTERM, and prints what it did.

    python -I -B tests/e2e_load.py <until_monotonic_s> <offset_ms> <burst_ms> <rate>
"""
import json
import signal
import sys
import time

MESSAGES = [json.dumps({"type": "match", "trade_id": i, "product_id": "BTC-USD", "price": f"{97000 + i % 100}.50", "size": "0.00120000",
                        "side": "buy" if i % 2 else "sell", "time": "2027-03-05T00:15:01.123456Z"}) for i in range(200)]
MESSAGES += [json.dumps({"type": "orderbook_delta", "sid": 7, "seq": i, "msg": {"market_ticker": "KXBTC15M-27MAR041930-30",
                                                                              "price_dollars": f"0.{i % 98 + 1:02d}00", "delta_fp": "5.00", "side": "yes"}})
             for i in range(200)]


def main() -> int:
    until_s, offset_ms, burst_ms, rate = float(sys.argv[1]), int(sys.argv[2]), float(sys.argv[3]), float(sys.argv[4])
    burst_ns, start_ns = int(burst_ms * 1_000_000), 5_000_000
    per_tick = max(1, int(rate / 100))                            # decoded every 10 ms
    i = bursts = decoded = 0
    stop = []
    signal.signal(signal.SIGTERM, lambda *_: stop.append(1))
    while time.monotonic() < until_s and not stop:
        into = (time.time_ns() + offset_ms * 1_000_000) % 1_000_000_000
        if start_ns <= into < start_ns + burst_ns:
            end = time.monotonic_ns() + (start_ns + burst_ns - into)
            x = 0
            while time.monotonic_ns() < end and not stop:
                x += 1
            bursts += 1
            continue
        t0 = time.monotonic()
        for _ in range(per_tick):
            m = json.loads(MESSAGES[i % len(MESSAGES)])
            decoded += 1 if m.get("type") else 0
            i += 1
        time.sleep(max(0.0, 0.01 - (time.monotonic() - t0)))
    print(json.dumps({"bursts": bursts, "decoded": decoded}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
