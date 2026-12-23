"""How far back each live input of the frozen rule reads at a decision second, and whether the process deciding it
has received that input unbroken that far back.

Owner, 22 December 2026: "Require fresh continuous input coverage for all needed lookbacks, including the preceding
ladder minute, with no unobserved feed gap. If coverage cannot be established, block and report the missing handoff
capability."

THE LOOK-BACKS, from the frozen code (pinned against its text by `tests/test_lookback_private.py`):
  kalshi          the index on Kalshi's stream: the 1-hour mean's sixty 60-second moves end at t, t - 60 s, ...,
                  t - 3600 s (`e018/struct.py: level_features`, `grid = np.arange(0, 61) * 60`); the 15-minute mean's
                  fifteen and the strike's sixty values [open - 60 s, open) (`replay/table.py: KalshiPass`) lie inside
                  it. Where a grid point is missing the frozen rule reads the spot candles' mean for that window
                  instead: a decision made so because THIS process started late is not the input a continuous record
                  gives, and is blocked here, never decided on the fallback.
  coinbase, kraken, bitstamp
                  the venues' common signed taker flow over the last 30 seconds (`e021/policy.py: flow_30`).
  kalshi_hourly   the hourly ladder's quote at the end of the last whole minute (`live.HourlyQuotes`): its books held
                  unbroken from the start of that minute (the preceding ladder minute).
The spot minutes (63 days) and the option trades (24 hours) are not here: they are read again from the venues'
histories by the process itself (`store.Backfill`, `strategy_a/deribit.py`), and their own gates judge them.

WHAT "UNBROKEN" MEANS HERE. A source is received unbroken from the first data message after its latest break: an end
of its connection (`live.BreakLatch`, noted by its reader), a break in Kalshi's numbering (`RawHub.gaps`), a break in
the hourly ladder's numbering (`pump.LadderFeed.breaks`). Pings and answers are not data (`sources.is_data`). The
first message is seen at the second it is first noticed, never earlier: the coverage claimed is never more than the
coverage had.

THE BOUNDARY SAMPLE. The index's value at a grid point g is the last one received at or before g, used only if it is
no more than 5000 ms old (`strategy_a/chain.py`: `idx_sec` is NaN when `idx_age_ms > 5000`; the frozen
`e018/struct.index_seconds` the same; `replay/table.py`'s row: `idx_age_ms = (T - idx_t) // MS`). So the value at
t - 3600 s is one received in (t - 3605.001 s, t - 3600 s], and a process must have been receiving the index unbroken
from t - 3605.001 s (`BOUNDARY_MS`) for its value there to be the one a continuous record gives. The venues' flow
counts trades received in (t - 30 s, t] and the ladder's quote is the book at the minute's end: neither reads before
its window.

THE HAND-OVER. The pilot's decisions are made by the evaluator of the continuous read-only feed owner
(`modes/evaluator.py`), which receives every source from the feed owner's start, so its coverage is what it has
received since then, broken by nothing: `InputCoverage` per decision, and `evaluator_blockers` for its published
coverage before an arm. A process that receives its sources only from its own start is judged by `handover_blockers`;
no attestation, elapsed time or shortened window stands in for the coverage itself.
"""
from __future__ import annotations

from ..engine import Health

INDEX_S = 3600                    # e018/struct.level_features: the 1-hour mean's grid, t - 3600 s ... t
FLOW_S = 30                       # e021/policy.py: flow_30, the last 30 seconds
INDEX_AGE_MS = 5000               # chain.py idx_sec / e018/struct.index_seconds: a value older than 5000 ms is NaN
BOUNDARY_MS = {"kalshi": INDEX_AGE_MS + 1}   # the boundary sample of the hour's first grid point: received in (g - 5.001 s, g]
LADDER = "kalshi_hourly"
REQUIRED = {"kalshi": INDEX_S, "coinbase": FLOW_S, "kraken": FLOW_S, "bitstamp": FLOW_S, LADDER: None}
WHAT = {"kalshi": "the index (the 1-hour and 15-minute means on the 60-second grid, and the strike's sixty values)",
        "coinbase": "Coinbase's trades (the 30-second flow)", "kraken": "Kraken's trades (the 30-second flow)",
        "bitstamp": "Bitstamp's trades (the 30-second flow)", LADDER: "the hourly ladder's books (the quote at the end of the last whole minute)"}
HEARD = {"kalshi": "kalshi_index"}  # the hub's key for a source's data, where it differs from the source's own name
MISSING_CAPABILITY = ("missing hand-over capability in this route: nothing carries what the shadow run received (the index's seconds, the hourly "
                      "books, the venues' trades) over to the pilot's own process with a proof that nothing between them was missed, and that "
                      "process receives its sources only from its own start; the route that covers it keeps the inputs in one process: the feed "
                      "owner's own evaluator, with the isolated sender (modes/evaluator.py, modes/sender.py)")


def needed_from(source: str, t_s: int, required=None) -> int:
    """The first second that a decision at second `t_s` reads of `source`, received unbroken from then to `t_s`."""
    look = (REQUIRED if required is None else required)[source]
    if look is None:                                                   # the ladder: the start of the last whole minute
        return (t_s // 60 - 1) * 60
    return t_s - look


def needed_from_ms(source: str, t_s: int, required=None) -> int:
    """The first millisecond a decision at second `t_s` reads of `source`, its boundary sample included: a process
    received the source unbroken over the look-back if it did so from this moment on."""
    return needed_from(source, t_s, required) * 1000 - BOUNDARY_MS.get(source, 0)


def first_coverable(source: str, observable_from_s: int, required=None) -> int:
    """The first decision second whose look-back of `source`, its boundary sample included, begins at or after
    `observable_from_s`."""
    look = (REQUIRED if required is None else required)[source]
    if look is None:
        return (-(-observable_from_s // 60) + 1) * 60
    return -(-(observable_from_s * 1000 + look * 1000 + BOUNDARY_MS.get(source, 0)) // 1000)


def _ms(ms: int) -> str:
    s, r = divmod(int(ms), 1000)
    return f"{s}.{r:03d} s"


def handover_blockers(first_s: int, last_s: int, observable_from_s: int, *, required=None) -> list[str]:
    """Why a process that can receive its sources only from `observable_from_s` cannot cover the market's decision
    seconds `first_s` to `last_s`: one line for every source whose look-back at the market's first second reaches
    before it, then the missing capability. Asks nothing; reads no clock."""
    required = REQUIRED if required is None else required
    short = []
    for source in required:
        need = needed_from_ms(source, first_s, required)
        if need < observable_from_s * 1000:
            gap = observable_from_s * 1000 - need
            covered_from = first_coverable(source, observable_from_s, required)   # the first decision second it could cover
            tail = ("no second of this market" if covered_from > last_s
                    else f"its seconds from {covered_from} on (the {covered_from - first_s} s before are not)")
            short.append(f"{WHAT.get(source, source)}: the market's first decision at {first_s} reads it from {_ms(need)}, {_ms(gap)} before this "
                         f"process can receive anything ({observable_from_s}); it could cover {tail}")
    if not short:
        return []
    return [f"input coverage: {line}" for line in short] + [f"input coverage: {MISSING_CAPABILITY}. The frozen rule's candle fallback "
                                                            "is never used in its place, and no window is shortened"]


def evaluator_blockers(first_s: int, last_s: int, since_ms: dict | None, *, required=None) -> list[str]:
    """Why the evaluator's coverage, as it stands (`InputCoverage.report()["received_unbroken_from_ms"]`: per source,
    the first data message after its latest break, or None), does not cover the market's first decision second
    `first_s`: one line per source. Every later decision reads less far back than the first, so covering the first
    covers them all, until a new break, which the evaluator's own per-decision check sees. No evidence, no coverage."""
    required = REQUIRED if required is None else required
    if not isinstance(since_ms, dict):
        return ["input coverage: the evaluator's coverage is not known (no evaluator is running, or it published nothing)"]
    out = []
    for source in required:
        need, since = needed_from_ms(source, first_s, required), since_ms.get(source)
        if since is None:
            out.append(f"{WHAT.get(source, source)}: nothing received unbroken by the evaluator")
        elif int(since) > need:
            covered_from = first_coverable(source, -(-int(since) // 1000), required)
            tail = ("no second of this market" if covered_from > last_s
                    else f"its seconds from {covered_from} on (the {covered_from - first_s} s before are not)")
            out.append(f"{WHAT.get(source, source)}: the market's first decision at {first_s} reads it from {_ms(need)}; the evaluator has "
                       f"received it unbroken only from {_ms(int(since))}, {_ms(int(since) - need)} short; it could cover {tail}")
    return [f"input coverage: {line}" for line in out]


class InputCoverage:
    """`check(now_ms) -> Health`, one of the hub's checks in the pilot's process: unhealthy while any required source
    has not been received unbroken over the look-back of the second being decided. In the market's life a break also
    trips the break latch, which stops the pilot for good; before the market, a break only restarts that source's
    coverage, and every decision whose look-back reaches back past it is blocked."""

    def __init__(self, hub, *, ladder=None, required=None):
        self.hub, self.ladder = hub, ladder
        self.required = dict(REQUIRED if required is None else required)
        self.since: dict = {s: None for s in self.required}          # ms of the first data message after the latest break
        self.broke: dict = {s: None for s in self.required}          # ms of the latest break taken into account
        self._gaps = len(getattr(hub, "gaps", []) or [])
        self._ladder_breaks = 0 if ladder is None else ladder.breaks
        self.restarts = {s: 0 for s in self.required}

    def _heard(self, source: str):
        if source == LADDER:
            heard = None if self.ladder is None else self.ladder.heard_ns
            return None if heard is None else heard // 1_000_000
        return self.hub.last.get(HEARD.get(source, source))

    def _break(self, source: str, at_ms: int) -> None:
        if self.broke[source] is None or at_ms > self.broke[source]:
            self.broke[source] = at_ms
            if self.since[source] is not None:
                self.restarts[source] += 1
            self.since[source] = None

    def update(self, now_ms: int) -> None:
        latch = self.hub.latch
        for source in self.since:
            b = latch.latest(source, now_ms + 1)
            if b is not None:
                self._break(source, b)
        gaps = self.hub.gaps
        if "kalshi" in self.since and len(gaps) > self._gaps:
            self._gaps = len(gaps)
            self._break("kalshi", max(g["recv_ms"] for g in gaps[-5:]))
        if LADDER in self.since and self.ladder is not None and self.ladder.breaks > self._ladder_breaks:
            self._ladder_breaks = self.ladder.breaks
            self._break(LADDER, now_ms)
        for source in self.since:
            if self.since[source] is None:
                heard = self._heard(source)
                if heard is not None and (self.broke[source] is None or heard > self.broke[source]):
                    self.since[source] = now_ms                        # noticed now: never earlier than it was had

    def short(self, now_ms: int) -> list[str]:
        self.update(now_ms)
        t = now_ms // 1000
        out = []
        for source, since in self.since.items():
            need = needed_from_ms(source, t, self.required)
            if since is None:
                out.append(f"{source}: nothing received unbroken" + ("" if self.broke[source] is None else f" since its break at {self.broke[source]}"))
            elif since > need:
                out.append(f"{source}: received unbroken from {since}, {since - need} ms short of {need}")
        return out

    def check(self, now_ms: int) -> Health:
        out = self.short(now_ms)
        if out:
            return Health(False, "input coverage: " + "; ".join(out) + ": the decision is blocked (the frozen rule's fallback is never "
                                 "used for a look-back this process did not receive)")
        return Health(True)

    def report(self) -> dict:
        return dict(received_unbroken_from_ms=dict(self.since), latest_break_ms=dict(self.broke), restarts=dict(self.restarts),
                    look_back_s={s: ("the start of the last whole minute" if v is None else v) for s, v in self.required.items()})
