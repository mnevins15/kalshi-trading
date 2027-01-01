"""Venue-independent real-time feed infrastructure.

What is here: the connection state machine (reconnect with backoff, snapshot
before live, sequence-gap detection and resync), an order-book builder, a
signed-trade normalizer, clock-drift monitoring, cross-feed synchronization
and rolling warm-up tracking. All of it is exercised with synthetic input.

What is deliberately NOT here: venue wire parsers and sockets. Which channel,
field and timestamp each reference input uses is defined by the private
strategy handoff, which has not been imported; writing parsers before that
would mean guessing the model's inputs. `VENUES` lists each source and why it
is blocked. Nothing in this module opens a network connection.
"""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal

from .engine import Health
from .money import ZERO, dec

DISCONNECTED, CONNECTING, SYNCING, LIVE = "DISCONNECTED", "CONNECTING", "SYNCING", "LIVE"


@dataclass(frozen=True)
class Backoff:
    base_ms: int = 500
    cap_ms: int = 30_000
    factor: int = 2

    def delay(self, attempt: int) -> int:
        return min(self.cap_ms, self.base_ms * self.factor ** max(attempt - 1, 0))


class FeedAdapter:
    """Connection + continuity state machine for one feed. Subclasses normalize payloads."""

    source = "generic"

    def __init__(self, name: str, *, max_age_ms: int, warmup_ms: int = 0, needs_snapshot: bool = False,
                 sequenced: bool = True, backoff: Backoff = Backoff()):
        self.name, self.max_age_ms, self.warmup_ms = name, max_age_ms, warmup_ms
        self.needs_snapshot, self.sequenced, self.backoff = needs_snapshot, sequenced, backoff
        self.state = DISCONNECTED
        self.attempt = self.reconnects = self.resyncs = self.dropped = 0
        self.last_seq = self.last_recv = self.live_since = None
        self.fault = ""
        self.out: list[dict] = []          # normalized events ready for the strategy

    # ---- connection lifecycle --------------------------------------------------
    def connecting(self) -> int:
        """Called before each (re)connect attempt; returns the delay to wait first."""
        self.attempt += 1
        self.state = CONNECTING
        return 0 if self.attempt == 1 else self.backoff.delay(self.attempt - 1)

    def connected(self, now: int):
        self.state = SYNCING if self.needs_snapshot else LIVE
        self.last_seq = None
        self.attempt = 0
        if self.state == LIVE:
            self.live_since, self.fault = now, ""

    def disconnected(self, now: int, why: str = "disconnected"):
        if self.state != DISCONNECTED:
            self.reconnects += 1
        self.state, self.fault, self.live_since = DISCONNECTED, f"{self.name}: {why}", None

    def snapshot(self, seq: int | None, payload, now: int):
        if self.state not in (SYNCING, LIVE):
            return
        self._apply_snapshot(payload)
        self.state, self.last_seq, self.last_recv, self.live_since, self.fault = LIVE, seq, now, now, ""
        self._emit(now, now, seq)

    def message(self, seq: int | None, payload, recv_ts: int, source_ts: int | None = None):
        """One sequenced update. Anything not provably continuous is dropped and forces a resync."""
        if self.state != LIVE:
            self.dropped += 1
            return
        if self.last_recv is not None and recv_ts < self.last_recv:
            return self._break(recv_ts, "out-of-order message")
        if self.sequenced and seq is not None and self.last_seq is not None:
            if seq <= self.last_seq:
                self.dropped += 1          # duplicate / replayed message: ignore, continuity intact
                return
            if seq != self.last_seq + 1:
                return self._break(recv_ts, f"sequence gap {self.last_seq}->{seq}")
        self.last_seq, self.last_recv = seq, recv_ts
        self._apply(payload)
        self._emit(recv_ts, source_ts if source_ts is not None else recv_ts, seq)

    def _break(self, now: int, why: str):
        self.resyncs += 1
        self.fault = f"{self.name}: {why}"
        self.live_since = None
        # A snapshot feed can heal by resyncing; a pure stream must reconnect.
        self.state = SYNCING if self.needs_snapshot else DISCONNECTED
        self.dropped += 1

    # ---- health ----------------------------------------------------------------
    def status(self, now: int) -> Health:
        if self.state != LIVE:
            return Health(False, self.fault or f"{self.name}: {self.state.lower()}")
        if self.last_recv is None:
            return Health(False, f"{self.name}: no data")
        if now - self.last_recv > self.max_age_ms:
            return Health(False, f"{self.name}: stale by {now - self.last_recv}ms")
        if now - self.live_since < self.warmup_ms:
            return Health(False, f"{self.name}: warm-up incomplete ({now - self.live_since}/{self.warmup_ms}ms)")
        return Health(True)

    # ---- payload hooks ---------------------------------------------------------
    def _apply_snapshot(self, payload):
        self._payload = payload

    def _apply(self, payload):
        self._payload = payload

    def _normalized(self) -> dict:
        return dict(self._payload)

    def _emit(self, recv_ts, source_ts, seq):
        self.out.append(dict(self._normalized(), recv_ts=recv_ts, source_ts=source_ts, source=self.name, seq=seq))

    def drain(self) -> list[dict]:
        out, self.out = self.out, []
        return out


class BookAdapter(FeedAdapter):
    """Builds a two-sided book from a snapshot plus absolute-size deltas; emits top of book."""

    source = "order book"

    def __init__(self, name, **kw):
        super().__init__(name, needs_snapshot=True, **kw)
        self.levels = {"yes": {}, "no": {}}

    def _apply_snapshot(self, payload):
        self.levels = {s: {dec(p): dec(q) for p, q in payload.get(s, []) if dec(q) > ZERO} for s in ("yes", "no")}

    def _apply(self, payload):
        side, price, size = payload["side"], dec(payload["price"]), dec(payload["size"])
        if size > ZERO:
            self.levels[side][price] = size
        else:
            self.levels[side].pop(price, None)

    def _normalized(self) -> dict:
        out = {}
        for s in ("yes", "no"):
            best = min(self.levels[s]) if self.levels[s] else None
            out[f"{s}_ask"] = str(best) if best is not None else "0.99"
            out[f"{s}_size"] = str(self.levels[s][best]) if best is not None else "0"
        return out


class SignedTradeAdapter(FeedAdapter):
    """Normalizes spot prints to a signed size (+ taker buy, - taker sell). Unsigned prints are a fault."""

    source = "spot trades"

    def _apply(self, payload):
        side = payload.get("taker_side")
        if side not in ("buy", "sell"):
            raise ValueError(f"{self.name}: trade without an aggressor side cannot be signed")
        size = dec(payload["size"])
        self._payload = dict(payload, signed_size=str(size if side == "buy" else -size))


class ClockDriftMonitor:
    """Tracks local-vs-venue clock offset from timestamps carried on messages or responses."""

    def __init__(self, max_drift_ms: int = 250, window: int = 21):
        self.max_drift_ms, self.window = max_drift_ms, window
        self.samples: list[int] = []

    def observe(self, local_ms: int, server_ms: int, rtt_ms: int = 0):
        self.samples = (self.samples + [local_ms - rtt_ms // 2 - server_ms])[-self.window:]

    @property
    def offset_ms(self) -> int | None:
        return sorted(self.samples)[len(self.samples) // 2] if self.samples else None

    def status(self) -> Health:
        off = self.offset_ms
        if off is None:
            return Health(False, "clock: no offset samples")
        if abs(off) > self.max_drift_ms:
            return Health(False, f"clock: drift {off}ms exceeds {self.max_drift_ms}ms")
        return Health(True)


class Synchronizer:
    """Merges normalized events from several adapters into one receive-ordered stream."""

    def __init__(self, adapters: list[FeedAdapter], drift: ClockDriftMonitor | None = None, max_skew_ms: int = 5_000):
        self.adapters, self.drift, self.max_skew_ms = adapters, drift, max_skew_ms

    def drain(self) -> list[dict]:
        events = [e for a in self.adapters for e in a.drain()]
        return sorted(events, key=lambda e: (e["recv_ts"], e["source"], e["seq"] if e["seq"] is not None else -1))

    def status(self, now: int) -> Health:
        for a in self.adapters:
            h = a.status(now)
            if not h.ok:
                return h
        newest = [a.last_recv for a in self.adapters]
        if max(newest) - min(newest) > self.max_skew_ms:
            return Health(False, f"feeds out of sync by {max(newest) - min(newest)}ms")
        return self.drift.status() if self.drift else Health(True)


class RollingWindow:
    """Completeness tracker for a rolling history window (e.g. volatility warm-up).

    Reports complete only when samples cover the whole window with no hole
    larger than `max_gap_ms`. A fresh start is never assumed to be warm.
    `realized_variance` is a GENERIC sum of squared log returns for synthetic
    tests; the reference volatility definition comes from the handoff.
    """

    def __init__(self, window_ms: int, max_gap_ms: int):
        self.window_ms, self.max_gap_ms = window_ms, max_gap_ms
        self.samples: list[tuple[int, Decimal]] = []
        self.continuous_since: int | None = None

    def add(self, ts: int, value):
        if self.samples and ts - self.samples[-1][0] > self.max_gap_ms:
            self.continuous_since = ts
        if self.continuous_since is None:
            self.continuous_since = ts
        self.samples.append((ts, dec(value)))
        self.samples = [s for s in self.samples if s[0] > ts - self.window_ms - self.max_gap_ms]

    def complete(self, now: int) -> bool:
        return (self.continuous_since is not None and bool(self.samples)
                and now - self.samples[-1][0] <= self.max_gap_ms and now - self.continuous_since >= self.window_ms)

    def realized_variance(self, now: int) -> Decimal | None:
        if not self.complete(now):
            return None
        pts = [v for t, v in self.samples if t > now - self.window_ms]
        return sum(((b / a).ln() ** 2 for a, b in zip(pts, pts[1:])), ZERO)


BLOCKED = "BLOCKED: venue parser not written; channel, fields and timestamp convention come from the handoff"
VENUES = {
    "kalshi_15m_book": dict(source="Kalshi KXBTC15M order book (WebSocket, authenticated)", status=BLOCKED),
    "kalshi_hourly_ladder": dict(source="Kalshi hourly BTC strike ladder (WebSocket, authenticated)", status=BLOCKED),
    "brti": dict(source="CF Benchmarks BRTI; also carried on Kalshi's authenticated cfbenchmarks-value channel",
                 status=BLOCKED + "; licensing/entitlement must be confirmed"),
    "coinbase_trades": dict(source="Coinbase Exchange public matches channel", status=BLOCKED),
    "kraken_trades": dict(source="Kraken public trade channel", status=BLOCKED),
    "bitstamp_trades": dict(source="Bitstamp public live trades channel", status=BLOCKED),
    "deribit_options": dict(source="Deribit public options market data",
                            status=BLOCKED + "; US accessibility of the public API is unconfirmed"),
    "realized_vol_warmup": dict(source="derived from spot history collected fresh, under the owner's permission", status=BLOCKED),
}
