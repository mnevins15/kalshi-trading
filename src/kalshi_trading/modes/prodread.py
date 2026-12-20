"""Stage A: authenticated READ-ONLY production connectivity check.

Verifies that the API key works, that live responses from this account parse
with this build's parsers, and measures request latency. It binds no write
permit, so it cannot send an order, and it never touches the strategy, BTC
feeds, crypto markets or research data (same import rule as prodcheck).

A passing result is recorded in the check ledger; Stage B (the one-shot real
order) refuses to start without a recent pass for the same account.
"""
from __future__ import annotations

import json
import time

from .. import guards
from .. import ledger as L
from ..fees import FeeBook, FeeScheduleMissing
from ..money import ZERO

META_KEY = "stage_a"
MAX_AGE_MS = 24 * 3600 * 1000


class StageARequired(Exception):
    pass


def read_check(api, ledger: L.Ledger, fees: FeeBook, *, account: str, ticker: str, expected_user_id: str | None = None,
               samples: int = 5, sleep=time.sleep, timer=time.perf_counter) -> dict:
    """`ticker` is one owner-chosen, unrelated, non-crypto market used for metadata and latency."""
    if api.env not in ("prod", "mock"):
        raise guards.IsolationError("Stage A runs against production only")
    if getattr(api, "_permit", None) is not None:
        raise guards.IsolationError("Stage A must run on a client with no write permit")
    if guards.is_crypto_ticker(ticker):                   # refused before any request about it
        raise guards.IsolationError(f"{ticker} looks crypto-related; choose an unrelated market")
    guards.assert_ticker_allowed(ticker)
    checks, info = [], {}

    def check(name, fn):
        try:
            detail = fn()
            checks.append(dict(check=name, ok=True, detail=detail))
        except Exception as e:  # noqa: BLE001 - every failure is reported, none is fatal to the report
            checks.append(dict(check=name, ok=False, detail=f"{type(e).__name__}: {e}"))

    def balance():
        b = api.get_balance()
        if b < ZERO:
            raise ValueError("negative balance")
        info["balance"] = str(b)
        return "authenticated; balance retrieved and parsed"

    def identity():
        uid = api.account_identity() if hasattr(api, "account_identity") else None
        info["exchange_user_id_seen"] = bool(uid)
        if uid and expected_user_id and uid != expected_user_id:
            raise ValueError("exchange user id differs from the configured expected_user_id")
        if uid:
            pinned = ledger.get_meta("exchange_user_id")
            if pinned and pinned != uid:
                raise ValueError("exchange user id differs from the one pinned in this ledger")
            ledger.set_meta("exchange_user_id", uid)
            return "exchange-confirmed user id read from an existing order and pinned"
        return "account has no orders yet, so the exchange exposes no user id; it will be pinned at the first order"

    def limits():
        lim = api.get_limits() if hasattr(api, "get_limits") else {}
        info["usage_tier"] = lim.get("usage_tier")
        return f"usage tier: {lim.get('usage_tier', 'not reported')}"

    def market():
        m = api.get_market(ticker)
        guards.assert_unrelated_market(m.ticker, series=m.series, category=m.category, title=m.title)
        info.update(market_status=m.status, series=m.series, category=m.category, fee_type=m.fee_type,
                    fee_multiplier=m.fee_multiplier, tick_ranges=len(m.ticks.ranges))
        return f"status={m.status} series={m.series} category={m.category} fee={m.fee_type} x{m.fee_multiplier}"

    def fee_rule():
        m = api.get_market(ticker)
        try:
            r = fees.rule_for_market(m, env=api.env)
        except FeeScheduleMissing as e:
            info["fee_rule_ready"] = False
            return f"not ready for Stage B: {e}"            # informational: Stage A itself does not need a fee rule
        info["fee_rule_ready"] = True
        return f"rule {r.series} x{r.multiplier} agrees with the exchange and is verified"

    def account_state():
        pos, resting = api.get_position(ticker), api.resting_orders(ticker)
        fills, _ = api.get_fills(ticker=ticker)
        info.update(flat=(pos == ZERO and not resting), fills_parsed=len(fills))
        return f"position={pos} resting_orders={len(resting)} fills_parsed={len(fills)}"

    def latency():
        ping = getattr(api, "ping_market", None) or api.get_market
        ms = []
        for i in range(samples):
            t0 = timer()
            ping(ticker)
            ms.append(round((timer() - t0) * 1000, 1))
            if i < samples - 1:
                sleep(0.5)
        ms.sort()
        info["latency_ms"] = dict(min=ms[0], median=ms[len(ms) // 2], max=ms[-1], samples=len(ms))
        return f"GET round-trip ms min/median/max = {ms[0]}/{ms[len(ms) // 2]}/{ms[-1]} over {len(ms)} requests"

    for name, fn in (("balance", balance), ("identity", identity), ("limits", limits), ("market_metadata", market),
                     ("fee_rule", fee_rule), ("account_state", account_state), ("latency", latency)):
        check(name, fn)
    required = {"balance", "identity", "market_metadata", "account_state", "latency"}
    passed = all(c["ok"] for c in checks if c["check"] in required)
    record = dict(env=api.env, account=account, ts=ledger.now(), passed=passed, ticker=ticker,
                  checks=[dict(check=c["check"], ok=c["ok"]) for c in checks], latency_ms=info.get("latency_ms"),
                  writes_attempted=0)
    ledger.set_meta(META_KEY, json.dumps(record))           # the balance itself is not stored
    with ledger.tx():
        ledger.journal("stage_a", record)
    return dict(record, checks=checks, info=info,
                note="clock: authentication succeeded, so this machine is within Kalshi's 30-second signature window")


def latest(ledger: L.Ledger) -> dict | None:
    raw = ledger.get_meta(META_KEY)
    return json.loads(raw) if raw else None


def require_stage_a(ledger: L.Ledger, *, env: str, account: str) -> dict:
    rec = latest(ledger)
    if not rec or not rec.get("passed") or rec.get("env") != env or rec.get("account") != account:
        raise StageARequired("Stage A (read-only production check) has not passed for this environment and account")
    if not (0 <= ledger.now() - rec["ts"] <= MAX_AGE_MS):
        raise StageARequired("Stage A result is older than 24 hours; run the read-only check again")
    return rec
