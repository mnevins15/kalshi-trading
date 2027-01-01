"""The BTC pilot on two keys (modes/pilot_keys.py) against the strict stand-in for Kalshi (strict_kalshi.py): the real
clients and signatures, the real Stage A of both keys, the real order engine with the pilot's key guard. Only the
exchange is simulated; no credential is real and nothing leaves the process.

What is shown: which key signs every request of the pilot, in which order; that the binding is proven from the
exchange at the preview, the arm and immediately before the market's first order, and locally (no request) before
every later order; and that every way it can fail -- an absent, null or wrong lock, an unexpected scope, another
account, a forbidden or missing key list, a 401 or 403 from either key, a rotation of either key, a stale or failed
Stage A, a changed identity, a rate limit -- blocks before anything is reserved or sent, halts, and is never retried
or worked around with a broader key or request. A lost acknowledgement is never resent, and every reconciliation is
the data key's."""
import json
import os
import sqlite3
from datetime import datetime, timezone
from decimal import Decimal as D

import pytest

from kalshi_trading import kalshi_client as kc, keyscope, ledger as L, pilot_record
from kalshi_trading.engine import PermitError, WritePermit
from kalshi_trading.exchange import ExchangeError
from kalshi_trading.fees import FeeBook, FeeSchedule
from kalshi_trading.modes import pilot, pilot_keys, prodread
from kalshi_trading.strategy import Decision
from kalshi_trading.strategy_a import lookback

from conftest import Clock
from strict_kalshi import ABSENT, StrictKalshi

DATA, EXEC, DATA2, EXEC2 = "data-key-0001", "exec-key-0001", "data-key-0002", "exec-key-0002"

@pytest.fixture(autouse=True)
def _lookback_lifted(monkeypatch):
    """These made-up worlds open the pilot's sources seconds before its market, so no look-back of the frozen rule could
    be covered there (`strategy_a/lookback.py`, tested on its own in `test_lookback.py`). It is lifted here, and nothing
    else, so that the rest of the pilot's path is exercised."""
    monkeypatch.setattr(lookback, "REQUIRED", {})

EXEC_NAME = "kt-execution-20270104T1800Z-ab12"
WHO = {DATA: "data", EXEC: "execution", DATA2: "data", EXEC2: "execution"}
BTC, EVENT = "KXBTC15M-27JAN051515-00", "KXBTC15M-27JAN051515"     # made up, after the protected window, not a 5 pm market
UNRELATED = "KXHIGHNY-27JAN01-T50"                                    # Stage A's unrelated, non-crypto market
T0 = int(datetime(2027, 1, 5, 15, 1, tzinfo=timezone.utc).timestamp() * 1000)
CLOSE = int(datetime(2027, 1, 5, 15, 15, tzinfo=timezone.utc).timestamp() * 1000)

# (signing key, method, path, query) for each part of the pilot's sequence.
TERMS = [("data", "GET", f"/markets/{BTC}", {}), ("data", "GET", f"/events/{EVENT}", {}), ("data", "GET", "/series/KXBTC15M", {}),
         ("data", "GET", "/portfolio/positions", {"ticker": BTC, "subaccount": "0", "limit": "200"}),
         ("data", "GET", "/portfolio/orders", {"ticker": BTC, "status": "resting", "limit": "200", "subaccount": "0"}),
         ("data", "GET", "/portfolio/orders", {"ticker": BTC, "status": "resting", "limit": "200"})]     # every subaccount
BINDING = [("data", "GET", "/api_keys", {}), ("execution", "GET", "/portfolio/balance", {"subaccount": "0"})]
IDENTITY = [("data", "GET", "/portfolio/orders", {"limit": "1"})]                                   # account-wide
ORDER = [("execution", "POST", "/portfolio/events/orders", {})]


def reconciled(order_id):
    return [("data", "GET", f"/portfolio/orders/{order_id}", {}),
            ("data", "GET", "/portfolio/fills", {"order_id": order_id, "limit": "200", "subaccount": "0"})]


class World:
    def __init__(self, tmp_path, *, exec_lock=0, exec_scopes=("read", "write::trade"), data_lock=ABSENT, data_scopes=("read",)):
        self.clock = Clock(T0)
        self.k = StrictKalshi(self.clock)
        self.k.add_market({"ticker": BTC, "event_ticker": EVENT, "status": "active", "title": "Bitcoin price up in 15 minutes?",
                           "close_time": "2027-01-05T15:15:00Z", "price_ranges": [{"start": "0.0000", "end": "1.0000", "step": "0.0100"}]},
                          {"event_ticker": EVENT, "series_ticker": "KXBTC15M", "title": "Bitcoin in 15 minutes"},
                          {"ticker": "KXBTC15M", "category": "Crypto", "fee_type": "quadratic", "fee_multiplier": 1})
        self.k.asks[BTC] = [(D("0.50"), D("10"))]
        self.k.website_order("KXOTHER-27JAN01-T1", status="executed")    # the account's latest order: its identity, as Stage B leaves it
        self.signers = {DATA: self.k.add_key(DATA, name="kt-data", scopes=data_scopes, lock=data_lock),
                        EXEC: self.k.add_key(EXEC, name=EXEC_NAME, scopes=exec_scopes, lock=exec_lock)}
        self.state = str(tmp_path / "state")
        os.makedirs(self.state)
        self.fees = FeeBook([FeeSchedule("KXHIGHNY", D("0.07"), "made up for this test", "n/a", verified=True),
                             FeeSchedule("KXBTC15M", D("0.07"), "made up for this test", "n/a", verified=True)], membership_confirmed=True)
        self.stop = os.path.join(self.state, "STOP")
        self.api = self.client()
        self.journal: list = []
        self.led = self.session = self.guard = None

    def client(self, data=DATA, ex=EXEC, subaccount=0):
        clock = lambda: self.clock.t / 1000  # noqa: E731
        d = kc.KalshiClient("prod", f"prod-key-{keyscope.fingerprint(data)}-sub{subaccount}", data, self.signers[data], transport=self.k,
                            clock=clock, subaccount=subaccount)
        e = kc.KalshiClient("prod", f"prod-key-{keyscope.fingerprint(ex)}-sub{subaccount}", ex, self.signers[ex], transport=self.k,
                            clock=clock, subaccount=subaccount, key_role="execution", data_key_id=data)
        return kc.TwoKeyClient(d, e)

    def stage_a(self, role, api=None, *, must_pass=True):
        """`kt prod read-check --key <role>` on the unrelated market, into <state>/prodcheck.db."""
        api = api or self.api
        led = L.Ledger(os.path.join(self.state, "prodcheck.db"), writer=True, clock=self.clock)
        try:
            client = api.data if role == "data" else api
            r = prodread.read_check(client, led, self.fees, account=client.account, ticker=UNRELATED, sleep=lambda s: None)
        finally:
            led.close()
        if must_pass:
            assert r["passed"], [c for c in r["checks"] if not c["ok"]]
        return r

    def both_stage_a(self, api=None):
        self.stage_a("data", api)
        self.stage_a("execution", api)

    def edit(self, role, **fields):
        """Change fields of a Stage A record on disk (what another run of the check, or a tampering, would leave)."""
        led = L.Ledger(os.path.join(self.state, "prodcheck.db"), writer=True, clock=self.clock)
        rec = json.loads(led.get_meta(f"{prodread.META_KEY}:{role}"))
        rec.update(fields)
        led.set_meta(f"{prodread.META_KEY}:{role}", json.dumps(rec))
        led.close()

    def records(self, api=None, **kw):
        return pilot_keys.records(self.state, api or self.api, clock=self.clock, **kw)

    def arm(self, api=None):
        """What `kt pilot run` does at the arm (`pilot_live.start`, `on_ready`): the binding proven, the permit bound,
        the write gate opened on the execution key's own Stage A, the guard handed to the order engine."""
        api = api or self.api
        local = self.records(api, until_ms=CLOSE)
        proof = pilot_keys.prove(api, local, moment="arm")
        self.led = L.Ledger(os.path.join(self.state, "pilot.db"), writer=True, clock=self.clock)
        permit = WritePermit(api.env, api.account, "pilot", frozenset([BTC]), authorization_run_id="pilot-test0001")
        api.bind_permit(permit)
        api.open_write_gate(local["execution"], self.clock())
        self.guard = pilot_keys.Guard(api, self.state, local, journal=lambda kind, p: self.journal.append((kind, p)), clock=self.clock)
        stored = dict(run_id="pilot-test0001", ticker=BTC, end_ts=CLOSE, account=api.account)
        # what `pilot.arm` writes once the authorization is consumed (P2): without it the record refuses every reservation
        pilot_record.armed(self.led, run_id=stored["run_id"], ticker=BTC, account=api.account, env=api.env, preview_hash="made-up",
                           caps={"pilot": pilot.PILOT_TOTAL_CAP, "market": pilot.PER_MARKET_CAP}, ts=self.clock(), rehearsal=False)
        self.session = pilot.session(api, self.led, self.fees, permit, stored, stop_file=self.stop, model_pin="pin",
                                     required_margin=pilot.REQUIRED_MARGIN, expected_user_id=local["user_id"], pre_send=self.guard)
        return proof

    def decide(self, limit="0.55", fair="0.70"):
        self.clock.t += 1000                                     # the next second: one order a second at most
        return self.session.on_decision(Decision(self.clock.t, BTC, {}, None, side="yes", count=D("1"), limit=D(limit), fair_value=D(fair)))

    def signed(self, since=0):
        return [(WHO.get(kid, kid), m, p, q) for kid, m, p, q, _b, _s in self.k.log[since:]]

    def by_exec(self, since=0):
        return [(m, p) for kid, m, p, *_ in self.k.log[since:] if WHO.get(kid) == "execution"]

    def blocked(self):
        return [(b["reason"], b["detail"]) for b in self.led.blocked()]


def ready(tmp_path, **kw) -> World:
    w = World(tmp_path, **kw)
    w.both_stage_a()
    return w


# ------------------------------------------------------------------------------------------------ the documented sequence
def test_every_request_of_the_pilot_is_signed_by_its_own_key_in_order(tmp_path):
    w = World(tmp_path)
    w.stage_a("data")
    n = len(w.k.log)
    w.stage_a("execution")
    rec_data, rec_exec = prodread.latest(_ro(w), "data"), prodread.latest(_ro(w), "execution")
    assert (rec_data["key_scopes"], rec_data["key_subaccount_lock"]) == (["read"], None)          # read-only, account-wide
    assert (rec_exec["key_scopes"], rec_exec["key_subaccount_lock"], rec_exec["data_key_lock"]) == (["read", "write::trade"], 0, "absent")
    assert w.signed(n)[:2] == BINDING                                                   # Stage A of the execution key: Stage B's own order
    n = len(w.k.log)
    local = w.records(until_ms=CLOSE)                                                   # the local half asks nothing
    assert len(w.k.log) == n and local["user_id"] == "user-A" and local["binding"]["key_subaccount_lock"] == 0
    pilot_keys.prove(w.api, local, moment="preview")
    assert w.signed(n) == BINDING + IDENTITY
    n = len(w.k.log)
    proof = w.arm()
    assert proof["moment"] == "arm" and w.signed(n) == BINDING + IDENTITY + IDENTITY   # the arm's proof, then the engine's identity read
    n = len(w.k.log)
    first = w.decide()
    assert first.status == L.FILLED
    o1 = w.led.intent(first.intent_id)["order_id"]
    assert w.signed(n) == TERMS + BINDING + ORDER + reconciled(o1)                      # the binding again, immediately before the first order
    n = len(w.k.log)
    second = w.decide()
    o2 = w.led.intent(second.intent_id)["order_id"]
    assert second.status == L.FILLED and w.signed(n) == TERMS + ORDER + reconciled(o2)  # no key list and no balance read for any later order
    assert w.guard.local_checks == 2 and w.guard.first_order_proven
    # The execution key: its own balance read at Stage A, the preview, the arm and the first order; the two orders. Nothing else, ever.
    assert w.by_exec() == [("GET", "/portfolio/balance")] * 4 + [("POST", "/portfolio/events/orders")] * 2
    assert [k for k, _p in w.journal] == ["key_binding_proven"] and w.journal[0][1]["moment"] == "first_order"
    assert EXEC not in json.dumps(w.journal) and DATA not in json.dumps(w.journal) and "user-A" not in json.dumps(w.journal)   # fingerprints only
    assert w.session.engine.unsettled() == [] and w.blocked() == []


def _ro(w):
    return L.Ledger(os.path.join(w.state, "prodcheck.db"), readonly=True, clock=w.clock)


# ------------------------------------------------------------------------------------------------ the local half
@pytest.mark.parametrize("role,fields,why", [
    ("execution", {"key_subaccount_lock": None}, "predates the two-key binding"),            # a missing lock is not 0
    ("execution", {"key_subaccount_lock": True}, "predates the two-key binding"),            # nor is a boolean
    ("execution", {"key_subaccount_lock": 1}, "does not show the integer lock 0"),
    ("execution", {"subaccount": 1}, "does not show the integer lock 0"),
    ("execution", {"key_scopes": ["read", "write::trade", "write"]}, "stage A on record"),
    ("execution", {"key_scopes": ["read"]}, "stage A on record"),
    ("execution", {"data_key_fingerprint": keyscope.fingerprint(DATA2)}, "proven with another data key"),
    ("execution", {"data_key_lock": "int"}, "must be account-wide"),
    ("execution", {"data_key_scopes": ["read", "read::portfolio_balance"]}, "list the data key with different scopes"),
    ("execution", {"env": "demo"}, "has not passed for this environment"),
    ("execution", {"passed": False}, "has not passed for this environment"),
    ("execution", {"ts": T0 - 24 * 3_600_000 - 1}, "older than 24 hours"),
    ("data", {"key_subaccount_lock": 0}, "must be account-wide"),
    ("data", {"key_scopes": ["read", "write::trade"]}, "stage A on record"),
    ("data", {"key_fingerprint": keyscope.fingerprint(DATA2)}, "the data key's Stage A on record checked another key"),
    ("data", {"passed": False}, "has not passed for this environment"),
])
def test_the_local_binding_refuses_every_mismatch_and_asks_the_exchange_nothing(tmp_path, role, fields, why):
    w = ready(tmp_path)
    w.records()                                                                        # as recorded, it binds
    w.edit(role, **fields)
    n = len(w.k.log)
    with pytest.raises(pilot_keys.BindingRefused, match=why):
        w.records()
    assert len(w.k.log) == n


def test_the_local_binding_needs_both_keys_subaccount_0_the_pinned_identity_and_records_lasting_until_the_close(tmp_path):
    w = ready(tmp_path)
    with pytest.raises(pilot_keys.BindingRefused, match="this client holds the data key alone"):
        w.records(w.api.data)
    with pytest.raises(pilot_keys.BindingRefused, match="subaccount 0"):
        pilot_keys.split(w.client(subaccount=1))
    # each record must still be within 24 hours when the market closes, so that no order of it comes after either expires
    w.edit("data", ts=CLOSE - 24 * 3_600_000)
    w.records()                                                                        # fine now ...
    with pytest.raises(pilot_keys.BindingRefused, match="data key's Stage A turns 24 hours old before the market closes"):
        w.records(until_ms=CLOSE)                                                      # ... but not for this market
    w.edit("data", ts=T0)
    led = L.Ledger(os.path.join(w.state, "prodcheck.db"), writer=True, clock=w.clock)
    led.db.execute("DELETE FROM meta WHERE k='exchange_user_id'")
    led.close()
    with pytest.raises(pilot_keys.BindingRefused, match="identity is not pinned"):
        w.records()
    os.remove(os.path.join(w.state, "prodcheck.db"))
    with pytest.raises(pilot_keys.BindingRefused, match="no read-only production check is on record"):
        w.records()
    assert w.by_exec() == [("GET", "/portfolio/balance")]                              # Stage A's own read; nothing since


# ------------------------------------------------------------------------------------------------ the exchange's half
def _rekey(w, kid, **change):
    k = w.k.keys[kid]
    for name, value in change.items():
        setattr(k, name, value)


@pytest.mark.parametrize("change,why", [
    ((EXEC, {"lock": ABSENT}), "subaccount"),                       # the lock taken away: absent is not 0
    ((EXEC, {"lock": None}), "subaccount"),                         # null is not 0 either
    ((EXEC, {"lock": 1}), "subaccount"),
    ((EXEC, {"scopes": ["read", "write::trade", "write"]}), "scope"),
    ((EXEC, {"scopes": ["read", "write::trade", "read::portfolio_balance"]}), "scope"),
    ((EXEC, {"scopes": ["read"]}), "scope"),
    ((DATA, {"scopes": ["read", "write::trade"]}), "scope"),
    ((DATA, {"lock": 0}), "could not read the account's key list"),   # a locked data key is refused the list itself (strict reading)
    ((EXEC, {"user": "user-B"}), "not in the account's key list"),  # the execution key belongs to another Kalshi login
])
def test_the_proof_refuses_absent_null_and_wrong_locks_unexpected_scopes_and_another_account(tmp_path, change, why):
    w = ready(tmp_path)
    local = w.records()
    kid, fields = change
    _rekey(w, kid, **fields)
    n = len(w.k.log)
    for moment in pilot_keys.MOMENTS:
        with pytest.raises(pilot_keys.BindingRefused, match=why):
            pilot_keys.prove(w.api, local, moment=moment)
    # the data key's list showed it, so the execution key was never asked: nothing it would sign was tried in its place
    assert w.signed(n) == [BINDING[0]] * 3 and w.by_exec(n) == []


def test_the_proof_refuses_a_revoked_or_unmatched_key_a_forbidden_or_missing_list_a_rate_limit_and_a_leftover(tmp_path):
    cases = [
        ("revoked execution key", lambda w: w.k.delete_key(EXEC), "not in the account's key list", [BINDING[0]]),
        ("forbidden list", lambda w: w.k.faults.update({(DATA, "GET", "/api_keys"): 403}), "could not read the account's key list", [BINDING[0]]),
        ("missing list", lambda w: w.k.faults.update({(DATA, "GET", "/api_keys"): 404}), "could not read the account's key list", [BINDING[0]]),
        ("rate limited list", lambda w: w.k.faults.update({(DATA, "GET", "/api_keys"): 429}), "could not read the account's key list", [BINDING[0]]),
        ("revoked data key", lambda w: w.k.delete_key(DATA), "could not read the account's key list", [BINDING[0]]),
        ("leftover admin key", lambda w: w.k.add_key("admin-1", name=keyscope.ADMIN_NAME, scopes=["read", "write"]), "clean-up is not confirmed", [BINDING[0]]),
        ("own read refused", lambda w: w.k.faults.update({(EXEC, "GET", "/portfolio/balance"): 403}), "own read failed", BINDING),
        ("own read rate limited", lambda w: w.k.faults.update({(EXEC, "GET", "/portfolio/balance"): 429}), r"own read with its rate limit \(HTTP 429\)", BINDING),
        ("private half does not match", lambda w: w.signers.update({EXEC: lambda m: "bad"}), "own read failed", BINDING),
    ]
    for name, do, why, asked in cases:
        w = ready(tmp_path / name.replace(" ", "-"))
        local = w.records()
        do(w)
        api = w.client() if name == "private half does not match" else w.api
        n = len(w.k.log)
        with pytest.raises(pilot_keys.BindingRefused, match=why):
            pilot_keys.prove(api, local, moment="first_order")
        assert w.signed(n) == asked, name                                           # once each: nothing retried, nothing broader tried


def test_a_changed_identity_refuses_the_preview_the_arm_and_the_engine(tmp_path):
    w = ready(tmp_path)
    led = L.Ledger(os.path.join(w.state, "prodcheck.db"), writer=True, clock=w.clock)
    led.set_meta("exchange_user_id", "user-Z")                                       # not the account the data key reads
    led.close()
    local = w.records()
    for moment in ("preview", "arm"):
        with pytest.raises(pilot_keys.BindingRefused, match="identity as the data key reads it is another"):
            pilot_keys.prove(w.api, local, moment=moment)
    led = L.Ledger(os.path.join(w.state, "pilot.db"), writer=True, clock=w.clock)
    permit = WritePermit("prod", w.api.account, "pilot", frozenset([BTC]))
    with pytest.raises(PermitError, match="identity does not match"):
        pilot.session(w.api, led, w.fees, permit, dict(run_id="r", ticker=BTC, end_ts=CLOSE, account=w.api.account), stop_file=w.stop,
                      model_pin="pin", required_margin=pilot.REQUIRED_MARGIN, expected_user_id="user-Z")


# ------------------------------------------------------------------------------------------------ after the arm
def test_a_permission_change_after_the_arm_blocks_the_first_order_before_anything_is_reserved(tmp_path):
    for name, fields in (("broader", {"scopes": ["read", "write::trade", "write"]}), ("relocked", {"lock": 1}), ("unlocked", {"lock": ABSENT})):
        w = ready(tmp_path / name)
        w.arm()
        _rekey(w, EXEC, **fields)
        n = len(w.k.log)
        out = w.decide()
        assert out.status == "BLOCKED" and out.reason.startswith("key_binding"), name
        assert w.signed(n) == TERMS + [BINDING[0]] and w.led.intents() == []            # nothing reserved, journalled as sent, or sent
        assert w.led.halted().startswith("key_binding") and w.session.stopped == "fault"
        n = len(w.k.log)
        assert w.decide().reason == "pilot_stopped:fault" and len(w.k.log) == n          # later seconds ask nothing at all
        assert w.by_exec() == [("GET", "/portfolio/balance")] * 2                        # Stage A, the arm: never an order


def test_rotating_either_key_or_a_failed_stage_a_during_the_run_voids_the_arm_and_a_refresh_does_not(tmp_path):
    w = ready(tmp_path / "refresh")
    w.arm()
    assert w.decide().status == L.FILLED
    w.both_stage_a(w.client())                                                        # the same keys checked again (a command of its own: a new client)
    assert w.decide().status == L.FILLED
    for name in ("execution", "data", "failed"):
        w = ready(tmp_path / name)
        w.arm()
        assert w.decide().status == L.FILLED
        if name == "execution":                                                        # a new execution key, and its Stage A
            w.signers[EXEC2] = w.k.add_key(EXEC2, name="kt-execution-20270105T1500Z-cd34", scopes=["read", "write::trade"], lock=0)
            w.k.delete_key(EXEC)
            w.stage_a("execution", w.client(ex=EXEC2))
            why = "of the execution key has not passed for this environment, key and subaccount"   # another key: another binding
        elif name == "data":                                                           # a new data key, and its Stage A
            w.signers[DATA2] = w.k.add_key(DATA2, name="kt-data-2", scopes=["read"])
            w.stage_a("data", w.client(data=DATA2))
            why = "of the data key has not passed for this environment, key and subaccount"
        else:                                                                          # the check run again during an outage
            w.k.faults[("*", "GET", "/account/limits")] = 503
            w.k.faults[("*", "GET", f"/markets/{UNRELATED}")] = 503
            w.stage_a("execution", w.client(), must_pass=False)
            why = "has not passed"
        n = len(w.k.log)
        out = w.decide()
        assert out.status == "BLOCKED" and out.reason.startswith("key_binding") and why in out.reason, name
        assert w.signed(n) == TERMS and len(w.led.intents()) == 1 and w.led.halted().startswith("key_binding")
        with pytest.raises(pilot_keys.BindingRefused):
            w.guard.check()                                                            # and the pilot's watchdog sees it within 5 seconds


def test_a_401_or_403_on_any_answer_to_either_key_stops_the_next_order(tmp_path):
    # The execution key deleted after the first order: the next order's POST is answered 401 (nothing is made); the one
    # after it is blocked before it is reserved, and the pilot stops.
    w = ready(tmp_path / "revoked")
    w.arm()
    assert w.decide().status == L.FILLED
    w.k.delete_key(EXEC)
    out = w.decide()
    assert out.status == L.REJECTED and "401" in out.reason and w.guard.void and "HTTP 401 to the execution key" in w.guard.void
    n = len(w.k.log)
    out = w.decide()
    assert out.status == "BLOCKED" and out.reason.startswith("key_binding") and w.signed(n) == TERMS
    assert w.session.stopped == "fault" and [i["status"] for i in w.led.intents()] == [L.FILLED, L.REJECTED]
    assert w.by_exec()[-2:] == [("POST", "/portfolio/events/orders")] * 2                # the rejected POST was not sent again
    # A 403 to a data-key read between orders (another thread's: a listing poll, a candle check) voids it too.
    w = ready(tmp_path / "forbidden")
    w.arm()
    assert w.decide().status == L.FILLED
    w.k.faults[(DATA, "GET", "/portfolio/balance")] = 403
    with pytest.raises(ExchangeError):
        w.api.get_balance()
    assert "HTTP 403 to the data key" in w.guard.void
    n = len(w.k.log)
    out = w.decide()
    assert out.reason.startswith("key_binding") and w.signed(n) == TERMS and w.by_exec(n) == []


def test_rate_limits_halt_and_nothing_is_retried(tmp_path):
    for name, fault, reason in (("list", (DATA, "GET", "/api_keys"), "key_binding"),
                                ("own-read", (EXEC, "GET", "/portfolio/balance"), "key_binding"),
                                ("order", (EXEC, "POST", "/portfolio/events/orders"), None)):
        w = ready(tmp_path / name)
        w.arm()
        w.k.faults[fault] = 429
        n = len(w.k.log)
        out = w.decide()
        if reason:
            assert out.status == "BLOCKED" and out.reason.startswith(reason) and w.led.intents() == [], name
        else:                                                                          # a 429 on the order: rejected, halted
            assert out.status == L.REJECTED and w.led.halted() == "rate_limited"
        asked = w.signed(n)
        assert asked.count(BINDING[0]) == 1 and asked.count(ORDER[0]) <= 1, name        # one attempt each
        n = len(w.k.log)
        assert w.decide().reason == "pilot_stopped:fault" and len(w.k.log) == n


def test_a_lost_acknowledgement_is_never_resent_and_the_engine_reads_nothing_to_settle_it(tmp_path):
    w = ready(tmp_path)
    w.arm()
    w.k.lose_ack_after_create = True                                                  # the order is made; its answer never arrives
    out = w.decide()
    assert out.status == L.UNKNOWN and "ambiguous submit" in w.led.halted() and w.session.stopped == "fault"
    w.k.lose_ack_after_create = False
    n = len(w.k.log)
    assert w.decide().reason == "pilot_stopped:fault" and len(w.k.log) == n            # never resent, not even with the same id
    row = w.led.intents()[0]
    assert w.session.engine.unsettled() == [row["intent_id"]] and len(w.k.log) == n    # still open: `kt pilot recover` is the owner's
    assert row["status"] == L.UNKNOWN and D(row["charged"]) == D(row["reserved"])
    assert w.by_exec().count(("POST", "/portfolio/events/orders")) == 1


def test_a_failure_while_the_orders_records_are_read_resends_nothing_and_leaves_it_open(tmp_path):
    w = ready(tmp_path)
    w.arm()
    w.k.faults[(DATA, "GET", "/portfolio/fills")] = 503
    out = w.decide()                                                                   # the order was acknowledged; its fills could not be read
    row = w.led.intents()[0]
    assert out.status == row["status"] == L.ACKED and row["order_id"] and "its records could not be read: ExchangeError" in out.reason
    assert w.led.halted() == out.reason and w.session.stopped == "fault"
    n = len(w.k.log)
    out = w.decide()
    assert out.status == "BLOCKED" and out.reason == "pilot_stopped:fault" and len(w.k.log) == n   # the pilot is over, and asks nothing
    del w.k.faults[(DATA, "GET", "/portfolio/fills")]
    assert w.session.engine.unsettled() == [row["intent_id"]] and len(w.k.log) == n   # readable again: still the owner's recovery to settle
    row = w.led.intents()[0]
    assert row["status"] == L.ACKED and D(row["charged"]) == D(row["reserved"]) and w.led.acknowledged_fill(row["intent_id"]) == 1
    assert w.led.fills() == [] and w.by_exec().count(("POST", "/portfolio/events/orders")) == 1


def test_a_check_ledger_that_cannot_be_read_voids_the_arm_and_blocks_before_any_reservation(tmp_path, monkeypatch):
    w = ready(tmp_path)
    w.arm()

    def broken(*a, **k):
        raise sqlite3.DatabaseError("database disk image is malformed")
    monkeypatch.setattr(pilot_keys.L, "Ledger", broken)
    n = len(w.k.log)
    with pytest.raises(pilot_keys.BindingRefused, match="could not be read .DatabaseError."):
        w.guard.check()
    monkeypatch.undo()
    with pytest.raises(pilot_keys.BindingRefused, match="could not be read"):
        w.guard.check()                                                               # stays void once the file reads again
    assert len(w.k.log) == n
    out = w.decide()
    assert out.status == "BLOCKED" and out.reason.startswith("key_binding") and "could not be read" in out.reason
    assert w.signed(n) == TERMS and w.led.intents() == [] and w.led.halted().startswith("key_binding")   # nothing reserved or sent


def test_the_local_check_asks_nothing_and_the_execution_key_never_signs_market_data_or_reconciliation(tmp_path):
    w = ready(tmp_path)
    w.arm()
    n = len(w.k.log)
    for _ in range(50):                                                               # the watchdog's check, every 5 seconds of the run
        w.guard.check()
    assert len(w.k.log) == n
    ex = w.api.execution
    for call in (ex.ws_headers, ex.list_api_keys, ex.account_identity, lambda: ex.get_market(BTC), lambda: ex.get_fills(order_id="x"),
                 lambda: ex.get_order("x"), lambda: ex.get_settlement(BTC), lambda: ex.markets_text({"series_ticker": "KXHIGHNY"}),
                 lambda: ex.candles_text([UNRELATED], T0 // 1000, T0 // 1000 + 60)):   # (a BTC listing is refused earlier still: the release)
        with pytest.raises(PermitError, match="execution key"):
            call()
    assert len(w.k.log) == n and w.api.data.ws_headers()["KALSHI-ACCESS-KEY"] == DATA


# ------------------------------------------------------------------------------------------------ what was answered is kept
def test_what_the_exchange_answered_to_each_order_of_a_pilot_is_kept_beside_its_ledger_and_changes_nothing(tmp_path):
    """The pilot's session has every answer to an order written down as it came (`order_answers`), for the owner alone: a
    fill, a refusal with the exchange's own words, an answer that never came. No read leaves a line, and the orders end
    exactly as they do without it: filled, refused, unknown and halted, each sent once."""
    import stat

    from kalshi_trading import order_answers as oa
    w = ready(tmp_path)
    w.arm()
    w.session.engine.sleep = lambda s: None                      # the lookups of an order without an answer
    assert not os.path.exists(os.path.join(w.state, oa.NAME)) and len(w.k.log) > 0       # the arm's reads left none
    first = w.decide()
    w.k.raw[("POST", "/portfolio/events/orders")] = lambda query: (400, b'{"error": {"code": "insufficient_balance", "message": "made up"}}')
    second = w.decide()
    w.k.raw.clear()
    w.k.lose_ack_after_create = True
    third = w.decide()
    assert [first.status, second.status, third.status] == [L.FILLED, L.REJECTED, L.UNKNOWN] and w.led.halted()
    rows = oa.entries(w.state)
    assert [(r["mode"], r["ticker"], r["http_status"], r["code"], r["no_answer"]) for r in rows] == [
        ("pilot", BTC, 201, "", ""), ("pilot", BTC, 400, "insufficient_balance", ""), ("pilot", BTC, None, "", "TimeoutError")]
    assert [r["client_order_id"] for r in rows] == [w.led.intent(x.intent_id)["client_order_id"] for x in (first, second, third)]
    assert stat.S_IMODE(os.stat(os.path.join(w.state, oa.NAME)).st_mode) == 0o600
    assert sum(1 for _k, m, *_ in w.k.log if m == "POST") == 3 and w.decide().status == "BLOCKED" and len(oa.entries(w.state)) == 3
    text = open(os.path.join(w.state, oa.NAME)).read()
    assert EXEC not in text and DATA not in text and "user-A" not in text


# ------------------------------------------------------------------------------------------------ the last check
def test_a_first_order_refused_at_its_last_check_sent_nothing_so_the_next_is_proven_again(tmp_path):
    """The market's first order is proven (key list, balance), then refused at its handoff (here: late). It never
    left, so the next attempt is again the market's first and is proven again from the exchange, a second later (the
    balance's one request a second); once an order may have left, later orders carry the local half alone. The
    refused attempt is UNSENT on the strict stand-in: no POST reached it, nothing is charged."""
    from kalshi_trading.modes import handoff
    w = ready(tmp_path)
    w.arm()
    refuse = {"n": 1}

    def last_check(sig, intent_id):
        if refuse["n"]:
            refuse["n"] -= 1
            raise handoff.Refused("late", "handed over 340 ms after its second (made up)")
    w.session.engine.handoff = last_check
    n = len(w.k.log)
    first = w.decide()
    assert first.status == L.UNSENT and D(w.led.intent(first.intent_id)["charged"]) == 0 and w.led.halted() is None
    assert w.signed(n) == TERMS + BINDING                                                # proven; then refused before the write
    n = len(w.k.log)
    second = w.decide()
    o2 = w.led.intent(second.intent_id)["order_id"]
    assert second.status == L.FILLED and w.signed(n) == TERMS + BINDING + ORDER + reconciled(o2)   # proven again: never skipped
    n = len(w.k.log)
    third = w.decide()
    o3 = w.led.intent(third.intent_id)["order_id"]
    assert third.status == L.FILLED and w.signed(n) == TERMS + ORDER + reconciled(o3)
    assert w.guard.proofs == 2 and [k for k, _p in w.journal] == ["key_binding_proven"] * 2
    assert [(b["reason"]) for b in w.led.blocked()] == ["handoff_late"]
    assert sum(1 for kid, m, *_ in w.k.log if m == "POST") == 2
