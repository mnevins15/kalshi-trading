"""Kalshi's request limits at the Basic tier, every request the BTC pilot makes from its preview to its last
reconciliation, and a small timing model of an order's way to its handoff. Nothing here makes a request: a fake Basic
account (`FakeBasicAccount`) stands in front of the tests' stand-in exchange (tests/test_request_budget.py).

DOCUMENTED (https://docs.kalshi.com/getting_started/rate_limits, read for this repository on 22 December 2026):
  - token buckets that refill continuously; Basic: Read 200 tokens a second, bucket of 600 (three seconds of budget);
    Write 100 tokens a second, bucket of 100 (one second);
  - most requests cost 10 tokens; the authoritative costs of the others are at GET /account/endpoint_costs (not read);
  - the balance (GET /portfolio/balance) has its own limit, not drawn from the Read budget: one request a second at
    Basic and Advanced, its bucket holding one second (no burst);
  - an empty bucket answers 429 {"error": {"code": "too_many_requests"}} with no Retry-After and no penalty; the
    documentation advises exponential backoff (the pilot HALTS instead: it never waits to send);
  - a malformed order is still charged.
ASSUMED here (not documented; the stricter reading where there is one):
  - every bucket is the ACCOUNT's, shared by both keys (the page speaks of "your account's Read bucket"; per key is
    not excluded): `SHARED_ACROSS_KEYS`;
  - a candlestick request costs 50 tokens (research's handoff; Kalshi's page names no cost for it); every other
    request the pilot makes costs the default 10;
  - public endpoints charging the IP's budget first: not modelled (every request of the pilot is signed).

The first bottleneck of an order is not the token budget but its latency: the six reads before every order, two more
before the market's first, each on its own new HTTPS connection (`kalshi_client.https_transport`), in one thread.
`handoff_ms` models it; the Stage A record's measured `latency_ms` (`kt status`) is the input it needs from the server."""
from __future__ import annotations

import json
import threading
from dataclasses import dataclass

from ..exchange import hand_over

PREFIX = "/trade-api/v2"
SOURCE = "https://docs.kalshi.com/getting_started/rate_limits"


@dataclass(frozen=True)
class Limits:
    read_per_s: float = 200.0
    read_bucket: float = 600.0
    write_per_s: float = 100.0
    write_bucket: float = 100.0
    balance_per_s: float = 1.0
    balance_bucket: float = 1.0


BASIC = Limits()                       # documented
DEFAULT_COST = 10                      # documented: "most requests"
CANDLES_COST = 50                      # ASSUMED (research's handoff)
SHARED_ACROSS_KEYS = True              # ASSUMED: the account's buckets, both keys drawing on them
BALANCE_SHARED_ACROSS_KEYS = SHARED_ACROSS_KEYS

# Every request of the pilot, by phase, as this code makes it: (key, method, route). Checked against the calls the
# real pilot makes from its preview to its end (tests/test_request_budget.py) and, request by request, against the
# strict stand-in (tests/test_pilot_keys.py).
TERMS = [("data", "GET", "/markets/{t}"), ("data", "GET", "/events/{e}"), ("data", "GET", "/series/{s}")]
FLAT = [("data", "GET", "/portfolio/positions"), ("data", "GET", "/portfolio/orders"),        # resting: the subaccount's,
        ("data", "GET", "/portfolio/orders")]                                                 # and every subaccount's
BINDING = [("data", "GET", "/api_keys"), ("execution", "GET", "/portfolio/balance")]
IDENTITY = [("data", "GET", "/portfolio/orders")]                                             # the newest order, account-wide
FEE_CHANGES = [("data", "GET", "/series/fee_changes"), ("data", "GET", "/events/fee_changes")]   # the market's scheduled fee
# changes (`pilot.fee_terms`): at the preview and the arm only, never at a decision; one page each when they fit one
SHARD_READY = [("data", "GET", "/exchange/status"), ("data", "GET", "/portfolio/balance")]   # the market's exchange shard takes orders, and
# the money on it (`pilot.funded`): the preview's last requests, and the arming process's own before its hand-over; never at a
# decision. The second is a balance request: one a second
PREVIEW = TERMS + BINDING + IDENTITY + TERMS + FEE_CHANGES + FLAT + SHARD_READY    # 16: `pilot_live.preview`, then `pilot.preview`
ARM = BINDING + IDENTITY + TERMS + FEE_CHANGES + FLAT                # 11: the proof at the arm, then `pilot.arm`
# Stage B's proof checked against the exchange's records, at the sender's preview and again at its arm, never at a
# decision (`prodcheck.recheck_before_pilot`, `stage_b_recovery.recheck`): the order's lists, live and archived, its
# fills, live and archived, the settlement, and while there is none the position. Six when each list fits one page and
# the data key is the one the attempt's preview proved; at most eleven (two pages a list, the key list, no position
# once settled, or the order's own read when it is listed in neither: then no fills are read).
STAGE_B_RECHECK = [("data", "GET", "/portfolio/orders"), ("data", "GET", "/historical/orders"), ("data", "GET", "/portfolio/fills"),
                   ("data", "GET", "/historical/fills"), ("data", "GET", "/portfolio/settlements"), ("data", "GET", "/portfolio/positions")]
STAGE_B_RECHECK_AT_MOST = 11
SENDER_PREVIEW = STAGE_B_RECHECK + PREVIEW                           # 22: the production path (`sender.preview`)
SENDER_START = SHARD_READY                                           # 2: `sender.run`, before its hand-over
SENDER_ARM = STAGE_B_RECHECK + ARM                                   # 17: the production path (`sender.run`, at its arm)
ENGINE_START = IDENTITY                                              # 1: the order engine pins the identity when made
BEFORE_EVERY_ORDER = TERMS + FLAT                                    # 6: the terms, the position, the resting orders
FIRST_ORDER_PROOF = BINDING                                          # 2: before the market's first order only
ORDER = [("execution", "POST", "/portfolio/events/orders")]
AFTER_EVERY_ORDER = [("data", "GET", "/portfolio/orders/{id}"), ("data", "GET", "/portfolio/fills")]   # 2, or more on retry
AT_THE_END = [("data", "GET", "/portfolio/settlements"), ("data", "GET", "/portfolio/positions")]     # the settlement, the report
LISTING_EVERY_S = 15                   # the KXBTC15M listing (`series.assemble`)
LADDER_LISTING_EVERY_S = 60            # the KXBTCD listing (one page or more)
CANDLE_REQUESTS_PER_MARKET = 2         # the published candles of the strikes read: twice after the close (`ladder.Backcheck`)


def bucket_of(method: str, path: str) -> tuple[str, float]:
    """(bucket, cost) of one request."""
    route = path.split("?", 1)[0].removeprefix(PREFIX)
    if route == "/portfolio/balance":
        return "balance", 1.0
    if method == "POST":
        return "write", float(DEFAULT_COST)
    if route.endswith("/candlesticks"):
        return "read", float(CANDLES_COST)
    return "read", float(DEFAULT_COST)


class Bucket:
    """A token bucket that refills continuously, full at first."""

    def __init__(self, per_s: float, size: float, now_s: float):
        self.per_s, self.size, self.level, self.t = per_s, size, size, now_s

    def take(self, cost: float, now_s: float) -> bool:
        self.level = min(self.size, self.level + max(0.0, now_s - self.t) * self.per_s)
        self.t = max(self.t, now_s)
        if self.level + 1e-9 >= cost:
            self.level -= cost
            return True
        return False


class FakeBasicAccount:
    """A transport in front of another (the tests' strict stand-in): each request draws on the account's buckets
    first, and an empty bucket answers 429 as Kalshi documents it, without the request reaching the exchange. An
    order's last check (`handoff`) runs before anything is drawn: an order refused there draws nothing. `latency_ms`
    advances the test clock by each request's time, so that a run's timing follows from its requests."""

    takes_handoff = True

    def __init__(self, inner, clock, *, limits: Limits = BASIC, shared: bool = SHARED_ACROSS_KEYS, latency_ms: float = 0.0):
        self.inner, self.clock, self.limits, self.shared, self.latency_ms = inner, clock, limits, shared, latency_ms
        self.buckets: dict = {}
        self.log: list[dict] = []
        self._lock = threading.Lock()

    def _bucket(self, who: str, name: str, now_s: float) -> Bucket:
        lim = self.limits
        rate = {"read": (lim.read_per_s, lim.read_bucket), "write": (lim.write_per_s, lim.write_bucket),
                "balance": (lim.balance_per_s, lim.balance_bucket)}[name]
        return self.buckets.setdefault((who, name), Bucket(*rate, now_s))

    def __call__(self, method, host, path, headers, body, handoff=None):
        if handoff is not None:
            hand_over(handoff)
        kid = headers.get("KALSHI-ACCESS-KEY")
        name, cost = bucket_of(method, path)
        with self._lock:
            now_s = self.clock() / 1000
            ok = self._bucket("account" if self.shared else kid, name, now_s).take(cost, now_s)
            self.log.append(dict(t_ms=self.clock(), key=kid, method=method, route=path.split("?", 1)[0].removeprefix(PREFIX), bucket=name, cost=cost, ok=ok))
        if hasattr(self.clock, "t") and self.latency_ms:
            self.clock.t += self.latency_ms
        if not ok:
            return 429, json.dumps({"error": {"code": "too_many_requests", "message": "made up by the fake Basic account"}}).encode()
        return self.inner(method, host, path, headers, body)


# ------------------------------------------------------------------------------------------- one market, second by second
def simulate_market(order_seconds, *, life_s: int = 900, limits: Limits = BASIC, ladder_pages: int = 1, arm_lead_s: float = 2.0,
                    candles_at_s=(900 + 60, 900 + 600), arm=None, money_before_arm_s: float = 1.25) -> dict:
    """The pilot's requests over one market on the account's buckets (shared by both keys), from the arming process's
    start to the end: the look at the market's exchange shard `money_before_arm_s` before the arm (what the sender
    waits out: `BalanceSpacing.wait_out`), the arm `arm_lead_s` before the open, the engine made at the open, an order
    at each second of `order_seconds` (the first with its proof), the listing polls, and the candle requests after the
    close. Returns the lowest level each bucket reached and every request a bucket would have refused (each one a
    429: the pilot halts). Requests of one second are made one after another within it. The arm is the sender's
    (`SENDER_ARM`, with Stage B's proof checked again) unless `arm` names another."""
    begins = -arm_lead_s - money_before_arm_s
    buckets = {"read": Bucket(limits.read_per_s, limits.read_bucket, begins), "write": Bucket(limits.write_per_s, limits.write_bucket, begins),
               "balance": Bucket(limits.balance_per_s, limits.balance_bucket, begins)}
    low = {k: b.level for k, b in buckets.items()}
    refused: list = []
    sent = {"read": 0, "write": 0, "balance": 0}

    def ask(seq, t, what):
        for key, method, route in seq:
            name, cost = bucket_of(method, PREFIX + route.replace("{t}", "X"))
            if route.endswith("/candlesticks"):
                name, cost = "read", float(CANDLES_COST)
            b = buckets[name]
            if not b.take(cost, t):
                refused.append(dict(t_s=t, what=what, key=key, route=route, bucket=name))
            low[name] = min(low[name], b.level)
            sent[name] += 1
            t += 0.001
        return t

    events = [(begins, "shard", SENDER_START), (-arm_lead_s, "arm", SENDER_ARM if arm is None else arm), (0.0, "engine", ENGINE_START)]
    events += [(float(s), "listing", [("data", "GET", "/markets")]) for s in range(0, life_s, LISTING_EVERY_S)]
    events += [(float(s), "ladder listing", [("data", "GET", "/markets")] * ladder_pages) for s in range(0, life_s, LADDER_LISTING_EVERY_S)]
    first = True
    for s in sorted(set(order_seconds)):
        if 0 <= s < life_s:
            seq = BEFORE_EVERY_ORDER + (FIRST_ORDER_PROOF if first else []) + ORDER + AFTER_EVERY_ORDER
            events.append((float(s) + 0.05, "order", seq))
            first = False
    events += [(float(t), "candles", [("data", "GET", "/markets/candlesticks")]) for t in candles_at_s]
    events.append((float(life_s) + 1, "end", AT_THE_END))
    for t, what, seq in sorted(events, key=lambda e: e[0]):
        ask(seq, t, what)
    return dict(lowest=low, refused=refused, requests=sent, limits=limits)


# ------------------------------------------------------------------------------------------- the time to the handoff
@dataclass(frozen=True)
class Assumptions:
    """Inputs of one timing row, in milliseconds. Every one is an ASSUMPTION until measured on the server; the
    round trip (`rtt_ms`) is what the Stage A record's `latency_ms` measures (a whole request, about 3 round trips)."""
    rtt_ms: float
    server_ms: float = 5.0             # the exchange's own time to answer a read
    decision_ms: float = 30.0          # the second's start to its decision: the pump's 10 ms grace, routing, the rule
    commits_ms: float = 4.0            # the reservation and the SENT marker: two SQLite commits with fsync
    sign_ms: float = 2.0               # one signature
    rtts_per_new_connection: int = 2   # TCP and TLS 1.3, before a request's own round trip


def handoff_ms(a: Assumptions, *, first: bool, keep_alive: bool = False) -> float:
    """When an order reaches its last check, from its scheduled second: the decision, the reads (each a new HTTPS
    connection today: TCP, TLS and the request), the commits, the signature and the order's own connection."""
    reads = len(BEFORE_EVERY_ORDER) + (len(FIRST_ORDER_PROOF) if first else 0)
    per_read = (1 if keep_alive else 1 + a.rtts_per_new_connection) * a.rtt_ms + a.server_ms
    connect = 0 if keep_alive else a.rtts_per_new_connection * a.rtt_ms
    return a.decision_ms + reads * per_read + a.commits_ms + a.sign_ms + connect


def table(rtts=(2, 5, 10, 15, 25), ceiling_ms: int = 300) -> list[dict]:
    rows = []
    for rtt in rtts:
        a = Assumptions(rtt_ms=rtt)
        later, first = handoff_ms(a, first=False), handoff_ms(a, first=True)
        rows.append(dict(rtt_ms=rtt, later_order_ms=round(later), first_order_ms=round(first),
                         later_within=later <= ceiling_ms, first_within=first <= ceiling_ms,
                         later_with_keep_alive_ms=round(handoff_ms(a, first=False, keep_alive=True)),
                         first_with_keep_alive_ms=round(handoff_ms(a, first=True, keep_alive=True))))
    return rows


def largest_rtt_within(ceiling_ms: int = 300, *, first: bool, keep_alive: bool = False) -> float:
    """The largest round trip (whole ms) at which an order still reaches its handoff within the ceiling."""
    rtt = 0
    while handoff_ms(Assumptions(rtt_ms=rtt + 1), first=first, keep_alive=keep_alive) <= ceiling_ms:
        rtt += 1
    return rtt


# ------------------------------------------------------------------------------------------- forty synthetic seconds, before and after
BEFORE = "before: the pilot's own process, one new HTTPS connection a request (`kalshi_client.https_transport`)"
AFTER = "after: the evaluator decides, the isolated sender checks and sends, over pooled connections (`https_pool`)"


def forty_cases() -> list[tuple[int, bool]]:
    """The forty synthetic seconds of tests/test_handoff.py: (decided this many ms after the second, whether the
    market's three reads take `slow_market_ms` in all this second)."""
    return [(10 + (i * 37) % 271, i % 5 == 4) for i in range(40)]


# The two earlier forty-case results, reconciled (Prompt 16). tests/test_handoff.py counted 11 of 40 late at its
# handoff; `run_cases` on the earlier path at a 10 ms round trip sent none. Same forty cases (`forty_cases`), same
# 10 ms round trip, same 300 ms ceiling; each step adds ONE difference to the step before it. SIMULATED throughout.
RECONCILIATION = (
    ("A", "tests/test_handoff.py's trace: six reads of 10 ms each (the market's three 200 ms in all every fifth second), "
          "nothing else on its clock: no time for the exchange's own work, the commits, the signature or any connection; no proof",
     dict(server_ms=0.0, commits_ms=0.0, sign_ms=0.0, rtts_per_new_connection=0), dict(pooled=False, first_order_proof=False, balance_spacing_ms=0)),
    ("B", "+ the exchange's own work: 5 ms a read",
     dict(commits_ms=0.0, sign_ms=0.0, rtts_per_new_connection=0), dict(pooled=False, first_order_proof=False, balance_spacing_ms=0)),
    ("C", "+ the reservation and SENT commits (4 ms) and the order's signature (2 ms)",
     dict(rtts_per_new_connection=0), dict(pooled=False, first_order_proof=False, balance_spacing_ms=0)),
    ("D", "+ the first-order proof (the key list and the execution key's balance) before the market's first SENT order, asked "
          "again after every late one (a late order sent nothing, so the market is still unproven)",
     dict(rtts_per_new_connection=0), dict(pooled=False, first_order_proof=True, balance_spacing_ms=0)),
    ("E", "+ the balance's own limit, one request a second: a proof inside that second is not asked (not_yet)",
     dict(rtts_per_new_connection=0), dict(pooled=False, first_order_proof=True, balance_spacing_ms=1000)),
    ("F", "+ a new HTTPS connection for every request, two round trips before each (the earlier path, `run_cases(pooled=False)`)",
     dict(), dict(pooled=False, first_order_proof=True, balance_spacing_ms=1000)),
    ("G", "the pooled path instead of F: kept connections per key, 1 ms to the isolated sender (`run_cases(pooled=True)`)",
     dict(), dict(pooled=True, first_order_proof=True, balance_spacing_ms=1000)),
)
OUTCOME_LETTER = {"sent": "S", "late": "L", "not_yet": "N"}


def reconcile_forty(rtt_ms: float = 10.0) -> list[dict]:
    """The steps of `RECONCILIATION` on `forty_cases()`: per step its counts, each case's one primary outcome (S sent,
    L late at the handoff, N not yet: its proof's balance read would break the one-a-second limit), and the cases whose
    outcome changed from the step before. SIMULATED: nothing here is measured."""
    out, prev = [], None
    for step, change, assume, kw in RECONCILIATION:
        r = run_cases(forty_cases(), Assumptions(rtt_ms=rtt_ms, **assume), **kw)
        letters = "".join(OUTCOME_LETTER[x["status"]] for x in r["rows"])
        out.append(dict(step=step, change=change, simulated=True, sent=r["sent"], late=r["late"], not_yet=r["not_yet"],
                        first_order_attempts=r["first_order_attempts"], worst_at_handoff_ms=r["worst_at_handoff_ms"],
                        outcomes=letters, changed=[i for i, (x, y) in enumerate(zip(prev, letters)) if x != y] if prev else None))
        prev = letters
    return out


def run_cases(cases, a: Assumptions, *, pooled: bool, ipc_ms: float = 1.0, slow_market_ms: float = 200.0, ceiling_ms: int = 300,
              idle_close_ms: float | None = None, balance_spacing_ms: int = 1000, first_order_proof: bool = True) -> dict:
    """One market's orders, one a second, the same cases and the same assumptions through either path. SIMULATED:
    every time here is an assumption (`Assumptions`), none a measurement.

    Each second: the decision at `decided` ms; on the sender's path the instruction's way to it (`ipc_ms`); the six
    reads (the market's three take `slow_market_ms` in all when the case says so); before the market's first SENT
    order the proof (the data key's key list, the execution key's balance); the reservation and the SENT marker; the
    signature; the order's connection. A request on a new connection pays `rtts_per_new_connection` round trips first;
    a pooled one pays them only when its pool has no connection used within `idle_close_ms` (None: the server keeps
    idle connections longer than a second). The order's last check comes then: on time if within `ceiling_ms` of its
    second. As in the code: an order refused late sent nothing, so the next one is proven again; a proof whose balance
    read would come within `balance_spacing_ms` of the last one is not asked: that signal is blocked (`not_yet`).
    `first_order_proof=False` leaves the proof out, as tests/test_handoff.py's trace did (`reconcile_forty`)."""
    new = a.rtts_per_new_connection * a.rtt_ms
    last_used: dict[str, float | None] = {"data": None, "execution": None}
    last_balance: float | None = None
    proven = False
    rows = []
    for i, (decided, slow) in enumerate(cases):
        second = i * 1000.0
        t = second + decided + (ipc_ms if pooled else 0.0)
        received = t
        setup = 0.0

        def request(role: str, t: float, own_ms: float | None = None) -> tuple[float, float]:
            fresh = not pooled or last_used[role] is None or (idle_close_ms is not None and t - last_used[role] > idle_close_ms)
            cost = (new if fresh else 0.0) + (a.rtt_ms + a.server_ms if own_ms is None else own_ms)
            if pooled:
                last_used[role] = t + cost
            return t + cost, (new if fresh else 0.0)

        for k, (role, _m, _r) in enumerate(BEFORE_EVERY_ORDER):
            own = (slow_market_ms / len(TERMS)) if (slow and k < len(TERMS)) else None
            t, s = request(role, t, own)
            setup += s
        first = first_order_proof and not proven
        status = None
        if first:
            t, s = request("data", t)                                  # the key list
            setup += s
            if last_balance is not None and t - last_balance < balance_spacing_ms:
                status = "not_yet"                                     # blocked, recorded; a later signal makes the proof
            else:
                last_balance = t
                t, s = request("execution", t)                         # the execution key's own balance read
                setup += s
        if status is None:
            t += a.commits_ms + a.sign_ms
            fresh = not pooled or last_used["execution"] is None or (idle_close_ms is not None and t - last_used["execution"] > idle_close_ms)
            if fresh:
                t += new                                               # the order's connection, opened before its last check
                setup += new
            at = t - second
            status = "sent" if at <= ceiling_ms else "late"
            if status == "sent":
                proven = True
                if pooled:
                    last_used["execution"] = t + a.rtt_ms + a.server_ms
        rows.append(dict(second=i, decided_ms=decided, slow_market=slow, first=first, status=status, at_handoff_ms=round(t - second, 1),
                         in_the_sender_ms=round(t - received, 1) if pooled else None, connection_setup_ms=round(setup, 1)))
    sent = [r for r in rows if r["status"] == "sent"]
    late = [r for r in rows if r["status"] == "late"]
    firsts = [r for r in rows if r["first"]]
    later = [r for r in rows if not r["first"]]
    return dict(path=AFTER if pooled else BEFORE, simulated=True, assumptions=dict(a.__dict__, ipc_ms=ipc_ms if pooled else 0.0,
                slow_market_ms=slow_market_ms, idle_close_ms=idle_close_ms), cases=len(rows), sent=len(sent), late=len(late),
                not_yet=sum(r["status"] == "not_yet" for r in rows), first_order_attempts=len(firsts),
                first_order_sent_at_case=next((r["second"] for r in firsts if r["status"] == "sent"), None),
                later_sent=sum(r["status"] == "sent" for r in later), later_late=sum(r["status"] == "late" for r in later),
                worst_at_handoff_ms=max(r["at_handoff_ms"] for r in rows if r["status"] != "not_yet"),
                connection_setup_ms=round(sum(r["connection_setup_ms"] for r in rows), 1),
                in_the_sender_ms_worst=max((r["in_the_sender_ms"] for r in rows if r["in_the_sender_ms"] is not None), default=None),
                rows=rows)
