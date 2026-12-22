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

THE HAND-OVER. The pilot's process opens its sources only after the read-only shadow run has stopped (one process
holds them at a time; `modes/pilot_live.py`), and the shadow run reports its eighth market only after that market has
closed. Nothing carries what the shadow run received over to the pilot's process. So the pilot's process can have
received nothing from before it started, and `handover_blockers` refuses a pilot whose first decision reads further
back than that. With at most one quarter-hour between the eighth market and the pilot's (the owner's limit), the
index's hour can never be covered: that is the missing hand-over capability, reported, not worked around.
"""
from __future__ import annotations

from ..engine import Health

INDEX_S = 3600                    # e018/struct.level_features: the 1-hour mean's grid, t - 3600 s ... t
FLOW_S = 30                       # e021/policy.py: flow_30, the last 30 seconds
LADDER = "kalshi_hourly"
REQUIRED = {"kalshi": INDEX_S, "coinbase": FLOW_S, "kraken": FLOW_S, "bitstamp": FLOW_S, LADDER: None}
WHAT = {"kalshi": "the index (the 1-hour and 15-minute means on the 60-second grid, and the strike's sixty values)",
        "coinbase": "Coinbase's trades (the 30-second flow)", "kraken": "Kraken's trades (the 30-second flow)",
        "bitstamp": "Bitstamp's trades (the 30-second flow)", LADDER: "the hourly ladder's books (the quote at the end of the last whole minute)"}
HEARD = {"kalshi": "kalshi_index"}  # the hub's key for a source's data, where it differs from the source's own name
MISSING_CAPABILITY = ("missing hand-over capability: nothing carries what the shadow run received (the index's seconds, the hourly books, the "
                      "venues' trades) over to the pilot's process with a proof that nothing between them was missed, and the pilot's process "
                      "receives its sources only from its own start")


def needed_from(source: str, t_s: int, required=None) -> int:
    """The first second that a decision at second `t_s` reads of `source`, received unbroken from then to `t_s`."""
    look = (REQUIRED if required is None else required)[source]
    if look is None:                                                   # the ladder: the start of the last whole minute
        return (t_s // 60 - 1) * 60
    return t_s - look


def first_coverable(source: str, observable_from_s: int, required=None) -> int:
    """The first decision second whose look-back of `source` begins at or after `observable_from_s`."""
    look = (REQUIRED if required is None else required)[source]
    if look is None:
        return (-(-observable_from_s // 60) + 1) * 60
    return observable_from_s + look


def handover_blockers(first_s: int, last_s: int, observable_from_s: int, *, required=None) -> list[str]:
    """Why a process that can receive its sources only from `observable_from_s` cannot cover the market's decision
    seconds `first_s` to `last_s`: one line for every source whose look-back at the market's first second reaches
    before it, then the missing capability. Asks nothing; reads no clock."""
    required = REQUIRED if required is None else required
    short = []
    for source in required:
        need = needed_from(source, first_s, required)
        if need < observable_from_s:
            gap = observable_from_s - need
            covered_from = first_coverable(source, observable_from_s, required)   # the first decision second it could cover
            tail = ("no second of this market" if covered_from > last_s
                    else f"its seconds from {covered_from} on (the {covered_from - first_s} s before are not)")
            short.append(f"{WHAT.get(source, source)}: the market's first decision at {first_s} reads it from {need}, {gap} s before this "
                         f"process can receive anything ({observable_from_s}); it could cover {tail}")
    if not short:
        return []
    return [f"input coverage: {line}" for line in short] + [f"input coverage: {MISSING_CAPABILITY}. The frozen rule's candle fallback "
                                                            "is never used in its place, and no window is shortened"]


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
            need = needed_from(source, t, self.required) * 1000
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
