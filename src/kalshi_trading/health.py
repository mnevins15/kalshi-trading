"""Feed health: freshness, sequence continuity, ordering and warm-up. No silent fallback."""
from __future__ import annotations

from .engine import Health


class FeedMonitor:
    def __init__(self, name: str, *, max_age_ms: int, warmup_ms: int = 0, sequenced: bool = True):
        self.name, self.max_age_ms, self.warmup_ms, self.sequenced = name, max_age_ms, warmup_ms, sequenced
        self.last_recv = self.last_seq = self.continuous_since = None
        self.fault = ""

    def observe(self, recv_ts: int, seq: int | None = None):
        if self.last_recv is not None and recv_ts < self.last_recv:
            self._break(recv_ts, f"{self.name}: out-of-order message")
        if self.sequenced and seq is not None and self.last_seq is not None and seq != self.last_seq + 1:
            self._break(recv_ts, f"{self.name}: sequence gap {self.last_seq}->{seq}")
        if self.last_recv is not None and recv_ts - self.last_recv > self.max_age_ms:
            self.continuous_since = recv_ts          # a stale stretch restarts warm-up
        if self.continuous_since is None:
            self.continuous_since = recv_ts
        self.last_recv, self.last_seq = recv_ts, seq

    def _break(self, recv_ts, why):
        self.fault = why                              # sticky until an operator resets the feed
        self.continuous_since = recv_ts

    def status(self, now: int) -> Health:
        if self.fault:
            return Health(False, self.fault)
        if self.last_recv is None:
            return Health(False, f"{self.name}: no data")
        if now - self.last_recv > self.max_age_ms:
            return Health(False, f"{self.name}: stale by {now - self.last_recv}ms")
        if now - self.continuous_since < self.warmup_ms:
            return Health(False, f"{self.name}: warm-up incomplete ({now - self.continuous_since}/{self.warmup_ms}ms)")
        return Health(True)


def combined(monitors, now: int) -> Health:
    for m in monitors:
        h = m.status(now)
        if not h.ok:
            return h
    return Health(True)
