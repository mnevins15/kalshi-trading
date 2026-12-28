"""The local fake exchange for tests/systemd/stage_b_operator.sh (CI only, run as root on the disposable machine).

    python -I stage_b_venue.py FOLDER DATA_KEY_PEM EXEC_KEY_PEM

It is the strict stand-in for Kalshi's REST API (tests/strict_kalshi.py) served over TLS on 127.0.0.1
(tests/local_venue.py), with a certificate a throw-away authority made for the exchange's own host name. It verifies
every request's Ed25519 signature against the public halves of the two disposable keys given: the data key (scope read,
no subaccount lock) and the execution key (read and write::trade, locked to subaccount 0), in an account with no orders,
no fills and no position. Its market is the unrelated KXHIGHNY one, with 5 YES contracts offered at 0.10; a second,
made-up BTC market (YES offered at 0.50) serves only the pilot's recovery at the end of the operator script.

FOLDER gets `ca.pem` (the authority the engine is told to trust), `port`, and `state.json`, rewritten after every
request: each request with the key that signed it (by role), its method, path and status, then the orders and fills.
While `FOLDER/hold` exists, an order is made and filled as usual but its answer is held back until the file is
removed: the test stops the engine meanwhile. While `FOLDER/hold-get` exists and holds part of a path, a read of such a
path is held, before it is answered, until the file is removed (tests/systemd/stage_b_review.sh interrupts a review
there). While `FOLDER/behind` exists, every read is behind every order made so far, as Kalshi documents that a read can
be: the order shows ended with nothing filled, no list shows its fill and the position reads as if there were none.

HOSTS. Every read must name the read host and the order the trading host; anything else is answered 421, does nothing
and is listed under `misrouted` in the state. The one exception is for the upgrade rehearsals, which run OLDER builds
that send their reads to the trading host: while `FOLDER/transition-reads` exists, a read that names the trading host
is answered, as Kalshi's trading host still does during its transition, and listed under `reads_at_the_trading_host`.
A rehearsal removes the file before it judges the commit under test. Nothing here reaches beyond this machine."""
from __future__ import annotations

import json
import os
import sys
import threading
import time
from decimal import Decimal

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path[:0] = [os.path.join(HERE, ".."), os.path.join(HERE, "..", "..", "src")]

from cryptography.hazmat.primitives import serialization  # noqa: E402
from local_venue import HOST, READ_HOST, LocalServer, host_of, tls_material  # noqa: E402
from strict_kalshi import PREFIX, StrictKalshi  # noqa: E402

ROLES = {"ci-data-key": "data", "ci-exec-key": "execution"}
BTC = "KXBTC15M-31JAN051515-15"          # made up, far ahead (tests/systemd/pilot_order.py names the same one)


def main(folder: str, data_pem: str, exec_pem: str) -> None:
    os.makedirs(folder, exist_ok=True)
    os.chmod(folder, 0o755)
    venue = StrictKalshi(lambda: int(time.time() * 1000))
    venue.asks[venue.ticker] = [(Decimal("0.10"), Decimal("5"))]
    event = BTC.rsplit("-", 1)[0]
    venue.add_market({"ticker": BTC, "event_ticker": event, "status": "active", "title": "Bitcoin price up in 15 minutes?",
                      "close_time": "2031-01-05T20:15:00Z", "price_ranges": [{"start": "0.0000", "end": "1.0000", "step": "0.0100"}]},
                     {"event_ticker": event, "series_ticker": "KXBTC15M", "title": "Bitcoin in 15 minutes"},
                     {"ticker": "KXBTC15M", "category": "Crypto", "fee_type": "quadratic", "fee_multiplier": 1})
    venue.asks[BTC] = [(Decimal("0.50"), Decimal("5"))]
    for kid, pem, name, scopes, lock in (("ci-data-key", data_pem, "kt-data", ("read",), None),
                                         ("ci-exec-key", exec_pem, "kt-exec", ("read", "write::trade"), 0)):
        with open(pem, "rb") as fh:
            public = serialization.load_pem_private_key(fh.read(), None).public_key()
        venue.add_key(kid, name=name, scopes=scopes, public_key=public, **({} if lock is None else {"lock": lock}))
    tls = tls_material(os.path.join(folder, "tls"))
    with open(tls["ca"], "rb") as src, open(os.path.join(folder, "ca.pem"), "wb") as dst:
        dst.write(src.read())
    os.chmod(os.path.join(folder, "ca.pem"), 0o644)
    hold, state, lock = os.path.join(folder, "hold"), os.path.join(folder, "state.json"), threading.Lock()
    hold_get, behind = os.path.join(folder, "hold-get"), os.path.join(folder, "behind")
    transition = os.path.join(folder, "transition-reads")

    def write_state():
        st = {"requests": [{"key": ROLES.get(k, k), "method": m, "path": p, "status": s} for k, m, p, _q, _b, s in venue.log],
              "orders": [StrictKalshi._public(o) for o in venue.orders], "fills": venue.fills,
              # which host each request named: every GET the read host, the order the trading host; `misrouted` stays empty
              "routes": [{"method": m, "host": h, "path": p} for m, h, p in venue.routes],
              "misrouted": [{"method": m, "host": h, "path": p} for m, h, p in venue.misrouted],
              "reads_at_the_trading_host": len(venue.reads_at_the_trading_host)}
        st["posts"] = sum(1 for r in st["requests"] if r["method"] == "POST")
        with open(state + ".tmp", "w") as fh:
            json.dump(st, fh, indent=1)
        os.replace(state + ".tmp", state)

    def serve(method, path, headers, body, conn_no):
        h = {k.upper(): v for k, v in headers.items()}
        try:
            part = open(hold_get).read().strip() if method == "GET" else ""
        except OSError:
            part = ""
        if part and part in path.split("?")[0]:
            print(f"venue: a read of {part} is held while {hold_get} exists", flush=True)
            while os.path.exists(hold_get):
                time.sleep(0.05)
            print("venue: the read hold was lifted; answering now (the client may be gone)", flush=True)
        with lock:
            venue.transition_reads = os.path.exists(transition)                       # an older build's rehearsal only
            venue.lag = {o["order_id"]: dict(order_stale=True, fills_hidden=True) for o in venue.orders} if os.path.exists(behind) else {}
            status, data = venue(method, host_of(headers), path, h, body or None)     # the host the request named
            write_state()
        if method == "POST" and path.split("?")[0] == PREFIX + "/portfolio/events/orders" and os.path.exists(hold):
            print(f"venue: order made ({status}); its answer is held back while {hold} exists", flush=True)
            while os.path.exists(hold):
                time.sleep(0.05)
            print("venue: the hold was lifted; answering now (the client may be gone)", flush=True)
        return status, data, {}

    server = LocalServer(serve, tls=tls)
    with lock:
        write_state()
    with open(os.path.join(folder, "port.tmp"), "w") as fh:
        fh.write(f"{server.port}\n")
    os.replace(os.path.join(folder, "port.tmp"), os.path.join(folder, "port"))
    print(f"venue: serving {READ_HOST} (reads) and {HOST} (the order) on 127.0.0.1:{server.port}, keys {sorted(venue.keys)}", flush=True)
    while True:
        time.sleep(3600)


if __name__ == "__main__":
    main(*sys.argv[1:4])
