"""BTC shadow mode: read-only, after release only.

This build ships the readiness gate, not the feed adapters: the reference
inputs are defined in the private handoff, which has not been imported.
Every dependency is therefore reported as a blocker and the model stays
unarmed. There is no fallback input and no substitute model.
"""
from __future__ import annotations

import json
import os

from .. import guards
from ..strategy import approved_pin

# Dependencies named by the owner. Exact symbols, sources and timestamps come from STRATEGY.md after import.
REQUIRED_FEEDS = (
    ("brti_strike_and_settlement_windows", "BRTI reference rate for strike and settlement windows"),
    ("kalshi_15m_book", "Kalshi KXBTC15M order book"),
    ("kalshi_hourly_book", "Kalshi hourly BTC book"),
    ("spot_trades_signed", "spot trades with aggressor signing"),
    ("options_feature", "the exact live options feature"),
    ("historical_warmup", "fresh post-release warm-up history for rolling windows"),
)


def parity_record(artifacts_dir: str) -> dict | None:
    p = os.path.join(artifacts_dir, "PARITY_VERIFIED.json")
    if not os.path.exists(p):
        return None
    with open(p) as fh:
        return json.load(fh)


def readiness(control_ledger, artifacts_dir: str, feed_status: dict | None = None) -> dict:
    """List every blocker. `feed_status` maps feed name -> (ok, detail) from implemented adapters."""
    blockers = []
    try:
        guards.require_release(control_ledger)
    except guards.NotReleased as e:
        blockers.append(f"release: {e}")
    pin = approved_pin(artifacts_dir)
    if pin is None:
        blockers.append("model: Strategy A artifact not imported and approved")
    par = parity_record(artifacts_dir)
    if par is None or pin is None or par.get("outer_sha256") != pin.get("outer_sha256") or not par.get("btc_parity_verified"):
        blockers.append("parity: replay equivalence with the reference is not verified for the pinned model")
    feeds = []
    for name, desc in REQUIRED_FEEDS:
        ok, detail = (feed_status or {}).get(name, (False, "adapter not implemented: reference mapping unavailable until import"))
        feeds.append(dict(feed=name, description=desc, ready=bool(ok), detail=detail))
        if not ok:
            blockers.append(f"feed {name}: {detail}")
    return dict(ready=not blockers, blockers=blockers, feeds=feeds, model_pin=pin)


def require_ready(control_ledger, artifacts_dir: str, feed_status: dict | None = None) -> dict:
    r = readiness(control_ledger, artifacts_dir, feed_status)
    if not r["ready"]:
        raise guards.IsolationError("shadow mode blocked:\n  - " + "\n  - ".join(r["blockers"]))
    return r
