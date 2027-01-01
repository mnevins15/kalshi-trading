"""The execution binding against a strict stand-in for Kalshi (strict_kalshi.py): which key signs which request, in
which order, and every way the binding can fail to be proven. The real client, the real Stage A and Stage B code;
only the exchange is simulated. Offline: no credential is real and no request leaves the process.

The owner's scenario: the account-wide read-only DATA key looks up both keys (ids, scopes, locks) in the account's
key list; the EXECUTION key, locked to subaccount 0 with exactly read and write::trade, makes one permitted portfolio
read of its own, and signs nothing else but the one order. A key locked to a subaccount is refused the key list and
the account limits here (the documentation does not say it may read them), and it cannot see an order made on the
website (strict reading). Whatever cannot be proven blocks, and nothing broader is ever tried in its place."""
import json
import re
from decimal import Decimal as D

import pytest

from kalshi_trading import kalshi_client as kc, keyscope, ledger as L
from kalshi_trading.engine import PermitError
from kalshi_trading.exchange import OrderRequest
from kalshi_trading.fees import FeeBook, FeeSchedule
from kalshi_trading.modes import prodcheck, prodread

from conftest import Clock, stage_b_on
from strict_kalshi import ABSENT, StrictKalshi

DATA, EXEC = "data-key-0001", "exec-key-0001"
EXEC_NAME = "kt-execution-20261221T1800Z-ab12"
EXEC_SCOPES = ("read", "write::trade")
WHO = {DATA: "data", EXEC: "execution"}

# The documented sequence (docs/EXECUTION_KEY.md, "Who signs each request"): (signing key, method, path, query).
BINDING = [("data", "GET", "/api_keys", {}), ("execution", "GET", "/portfolio/balance", {"subaccount": "0"})]
TERMS = [("data", "GET", "/markets/{T}", {}), ("data", "GET", "/events/KXHIGHNY-27JAN01", {}), ("data", "GET", "/series/KXHIGHNY", {}),
         ("data", "GET", "/portfolio/positions", {"ticker": "{T}", "subaccount": "0", "limit": "200"}),
         ("data", "GET", "/portfolio/orders", {"ticker": "{T}", "status": "resting", "limit": "200", "subaccount": "0"}),
         ("data", "GET", "/portfolio/orders", {"ticker": "{T}", "status": "resting", "limit": "200"}),   # every subaccount
         ("data", "GET", "/exchange/status", {}),                                                        # the exchange takes orders
         ("data", "GET", "/portfolio/balance", {"subaccount": "0", "exchange_index": "0"})]              # the market's shard
STAGE_A_EXECUTION = BINDING + [
    ("data", "GET", "/portfolio/orders", {"limit": "1"}),                                   # identity, account-wide
    ("data", "GET", "/account/limits", {}),
    ("data", "GET", "/markets/{T}", {}), ("data", "GET", "/events/KXHIGHNY-27JAN01", {}), ("data", "GET", "/series/KXHIGHNY", {}),
    ("data", "GET", "/markets/{T}", {}), ("data", "GET", "/events/KXHIGHNY-27JAN01", {}), ("data", "GET", "/series/KXHIGHNY", {}),
    ("data", "GET", "/portfolio/positions", {"ticker": "{T}", "subaccount": "0", "limit": "200"}),
    ("data", "GET", "/portfolio/orders", {"ticker": "{T}", "status": "resting", "limit": "200", "subaccount": "0"}),
    ("data", "GET", "/portfolio/orders", {"ticker": "{T}", "status": "resting", "limit": "200"}),
    ("data", "GET", "/portfolio/fills", {"ticker": "{T}", "limit": "200", "subaccount": "0"})] + [("data", "GET", "/markets/{T}", {})] * 5
PREVIEW = BINDING + TERMS
EXECUTE = BINDING + TERMS + [
    ("data", "GET", "/portfolio/orders", {"limit": "1"}),                                   # identity, account-wide: readable before the approval is used
    ("data", "GET", "/portfolio/orders", {"limit": "1"}),                                   # engine start: identity, pinned or halted on
    ("data", "GET", "/markets/{T}", {}), ("data", "GET", "/events/KXHIGHNY-27JAN01", {}), ("data", "GET", "/series/KXHIGHNY", {}),  # engine
    ("data", "GET", "/portfolio/positions", {"ticker": "{T}", "subaccount": "0", "limit": "200"}),                                                     # drift
    ("data", "GET", "/portfolio/orders", {"ticker": "{T}", "status": "resting", "limit": "200", "subaccount": "0"}),
    ("data", "GET", "/portfolio/orders", {"ticker": "{T}", "status": "resting", "limit": "200"}),
    ("execution", "POST", "/portfolio/events/orders", {}),                                                                             # THE order
    ("data", "GET", "/portfolio/orders/{O}", {}),                                                                                      # reconcile
    ("data", "GET", "/portfolio/fills", {"order_id": "{O}", "limit": "200", "subaccount": "0"}),
    ("data", "GET", "/portfolio/positions", {"ticker": "{T}", "subaccount": "0", "limit": "200"})]


class World:
    def __init__(self, tmp_path, *, exec_lock=0, exec_scopes=EXEC_SCOPES, data_lock=ABSENT, data_scopes=("read",),
                 exec_user=None, data_user=None):
        self.clock = Clock()
        self.k = StrictKalshi(self.clock)
        self.T = self.k.ticker
        self.k.asks[self.T] = [(D("0.10"), D("5"))]
        self.sign_data = self.k.add_key(DATA, user=data_user, name="kt-data", scopes=data_scopes, lock=data_lock)
        self.sign_exec = self.k.add_key(EXEC, user=exec_user, name=EXEC_NAME, scopes=exec_scopes, lock=exec_lock)
        self.api = self.client()
        self.led = L.Ledger(str(tmp_path / "prodcheck.db"), writer=True, clock=self.clock)
        stage_b_on(self.led, tmp_path)
        self.fees = FeeBook([FeeSchedule("KXHIGHNY", D("0.07"), "made up for this test", "n/a", verified=True)],
                            membership_confirmed=True)
        self.stop = str(tmp_path / "STOP")

    def client(self, sign_data=None, sign_exec=None, subaccount=0):
        clock = lambda: self.clock.t / 1000  # noqa: E731
        data = kc.KalshiClient("prod", f"prod-key-{keyscope.fingerprint(DATA)}-sub{subaccount}", DATA, sign_data or self.sign_data,
                               transport=self.k, clock=clock, subaccount=subaccount)
        ex = kc.KalshiClient("prod", f"prod-key-{keyscope.fingerprint(EXEC)}-sub{subaccount}", EXEC, sign_exec or self.sign_exec,
                             transport=self.k, clock=clock, subaccount=subaccount, key_role="execution", data_key_id=DATA)
        return kc.TwoKeyClient(data, ex)

    def stage_a(self):
        return prodread.read_check(self.api, self.led, self.fees, account=self.api.account, ticker=self.T, sleep=lambda s: None)

    def preview(self, count="1", limit="0.15"):
        return prodcheck.preview(self.api, self.led, self.fees, ticker=self.T, side="yes", count=count, limit=limit,
                                 account=self.api.account)

    def execute(self, p):
        return prodcheck.execute(self.api, self.led, self.fees, run_id=p["run_id"], approval=p["approval_phrase"],
                                 account=self.api.account, stop_file=self.stop)

    def signed(self, since=0):
        """(signing key, method, path, query) of every request from `since`, the order's body left out."""
        return [(WHO.get(kid, kid), m, p, q) for kid, m, p, q, _b, _s in self.k.log[since:]]

    def expect(self, table, order_id="ord-1"):
        def fill(x):
            return x.replace("{T}", self.T).replace("{O}", order_id)
        return [(who, m, fill(p), {k: fill(v) for k, v in q.items()}) for who, m, p, q in table]

    def by_exec(self):
        return [(m, p) for kid, m, p, *_ in self.k.log if kid == EXEC]

    def check(self, r, name):
        return next(c for c in r["checks"] if c["check"] == name)


def failed(r):
    return " ".join(f"{c['check']}: {c['detail']}" for c in r["checks"] if not c["ok"])


# ------------------------------------------------------------------------------------------------ the documented sequence
def test_each_request_is_signed_by_its_own_key_in_the_documented_order(tmp_path):
    w = World(tmp_path)
    w.k.website_order("KXOTHER-27JAN01-T1", status="executed")      # an older order made on the website, elsewhere
    r = w.stage_a()
    assert r["passed"], failed(r)
    assert w.signed() == w.expect(STAGE_A_EXECUTION)
    assert w.led.get_meta("exchange_user_id") == "user-A"           # identity from the website order, by the data key
    n = len(w.k.log)
    p = w.preview()
    assert w.signed(n) == w.expect(PREVIEW)
    n = len(w.k.log)
    out = w.execute(p)
    assert w.signed(n) == w.expect(EXECUTE, out["order_id"])
    assert out["status"] == L.FILLED and out["fill_confirmed"] and out["position_reconciled"] is True
    # The execution key signed its own balance read at each of the three looks, and the one order; nothing else, ever.
    assert w.by_exec() == [("GET", "/portfolio/balance")] * 3 + [("POST", "/portfolio/events/orders")]
    body = next(b for kid, m, _p, _q, b, _s in w.k.log if m == "POST")
    assert body == {"ticker": w.T, "side": "bid", "price": "0.1500", "count": "1.00", "time_in_force": "immediate_or_cancel",
                    "self_trade_prevention_type": "taker_at_cross", "client_order_id": body["client_order_id"], "subaccount": 0}
    rec = prodread.latest(w.led, "execution")
    assert (rec["key_subaccount_lock"], rec["execution_read"], rec["data_key_lock"]) == (0, True, "absent")
    assert EXEC not in json.dumps(rec) and DATA not in json.dumps(rec)      # fingerprints only


def test_the_execution_client_signs_nothing_but_its_balance_read_and_the_order(tmp_path):
    w = World(tmp_path)
    ex = w.api.execution
    for call in (ex.list_api_keys, ex.get_limits, ex.account_identity, ex.ws_headers, lambda: ex.get_market(w.T),
                 lambda: ex.get_position(w.T), lambda: ex.resting_orders(w.T), lambda: ex.get_fills(ticker=w.T),
                 lambda: ex.get_order("ord-1"), lambda: ex.get_settlement(w.T), lambda: ex.ping_market(w.T)):
        with pytest.raises(PermitError, match="execution key"):
            call()
    assert w.k.log == [] and ex.requests_made == 0                  # refused before signing: nothing reached the exchange
    with pytest.raises(PermitError, match="no write permit"):
        ex.create_order(OrderRequest(w.T, "bid", D("0.15"), D("1"), "kt-x"))
    assert w.k.log == []


# ------------------------------------------------------------------------------------------------ the lock
@pytest.mark.parametrize("lock, why", [
    (0, None),
    (ABSENT, "the field is absent"), (None, r"null: unrestricted"),           # a missing lock is not a lock to 0
    (1, "locked to subaccount 1, and this configuration uses subaccount 0"),
    ("0", "unreadable"), (True, "unreadable"), (0.0, "unreadable"), (-1, "unreadable")])
def test_only_a_lock_reported_as_the_number_zero_passes(tmp_path, lock, why):
    w = World(tmp_path, exec_lock=lock)
    r = w.stage_a()
    if why is None:
        assert r["passed"], failed(r)
        return
    assert not r["passed"] and re.search(why, failed(r)), failed(r)
    assert "not attempted" in w.check(r, "execution_read")["detail"]
    assert w.by_exec() == []                                         # an unproven key signs nothing
    with pytest.raises(prodcheck.CheckRefused, match="has not passed"):
        w.preview()
    assert w.by_exec() == []


@pytest.mark.parametrize("may_list, why", [(False, "could not read the account's key list"), (True, "account-wide data key")])
def test_a_data_key_locked_to_a_subaccount_cannot_vouch_for_the_execution_key(tmp_path, may_list, why):
    """Refused the list (the strict reading), or shown it: either way it may not see the account's website orders."""
    w = World(tmp_path, data_lock=0)
    w.k.restricted_may_list_keys = may_list
    r = w.stage_a()
    assert not r["passed"] and why in failed(r) and w.by_exec() == []


# ------------------------------------------------------------------------------------------------ accounts and keys
@pytest.mark.parametrize("who", ["execution key on another login", "data key on another login"])
def test_two_keys_from_two_logins_are_refused_and_the_execution_key_signs_nothing(tmp_path, who):
    w = World(tmp_path, **({"exec_user": "user-B"} if who.startswith("execution") else {"data_user": "user-B"}))
    r = w.stage_a()
    assert not r["passed"] and "not in the account's key list as the data key reads it" in failed(r), failed(r)
    assert w.by_exec() == []


@pytest.mark.parametrize("scopes, why", [
    (("read", "write"), r"not allowed \['write'\]"), (("read", "write::trade", "write"), r"not allowed \['write'\]"),
    (("read", "write::trade", "write::transfer"), r"not allowed \['write::transfer'\]"),
    (("read",), r"missing \['write::trade'\]"), (("write::trade",), r"missing \['read'\]"),
    (("read", "write::trade", "read::portfolio_balance"), r"not allowed \['read::portfolio_balance'\]")])
def test_any_other_set_of_scopes_is_refused(tmp_path, scopes, why):
    w = World(tmp_path, exec_scopes=scopes)
    r = w.stage_a()
    assert not r["passed"] and re.search(why, failed(r)), failed(r)
    assert w.by_exec() == []


@pytest.mark.parametrize("fault", [403, 404, 401, 500, 429, TimeoutError("read timed out")])
def test_a_key_list_the_data_key_cannot_read_blocks_and_nothing_else_is_tried(tmp_path, fault):
    w = World(tmp_path)
    w.k.faults[(DATA, "GET", "/api_keys")] = fault
    r = w.stage_a()
    assert not r["passed"] and "could not read the account's key list" in failed(r), failed(r)
    assert w.by_exec() == []                                          # never asked to list keys in the data key's place
    assert sum(1 for kid, m, p, *_ in w.k.log if p == "/api_keys") == 1        # once, not retried


def test_the_execution_key_never_asks_for_the_key_list_or_the_account_limits(tmp_path):
    """The exchange here refuses both to a locked key, as it might; the binding never needs either."""
    w = World(tmp_path)
    assert w.stage_a()["passed"]
    out = w.execute(w.preview())
    assert out["fill_confirmed"]
    asked = {p for kid, m, p, *_ in w.k.log if kid == EXEC}
    assert asked == {"/portfolio/balance", "/portfolio/events/orders"}
    assert all(s == 200 for kid, m, p, *_q, s in w.k.log if kid == EXEC and m == "GET")    # and was never refused anything


# ------------------------------------------------------------------------------------------------ revocation and 403s
def test_a_key_deleted_after_the_preview_is_refused_before_the_order(tmp_path):
    w = World(tmp_path)
    assert w.stage_a()["passed"]
    p = w.preview()
    w.k.delete_key(EXEC)                                              # revoked on the website
    n = len(w.k.log)
    with pytest.raises(prodcheck.CheckRefused, match="not in the account's key list as the data key reads it"):
        w.execute(p)
    assert w.signed(n) == w.expect(BINDING[:1])                       # the list said so; the execution key signed nothing
    assert all(m != "POST" for _k, m, *_ in w.k.log)


@pytest.mark.parametrize("status, why", [(401, "HTTP 401"), (403, "HTTP 403"), (500, "HTTP 500"), (429, "rate limit (HTTP 429)")])
def test_the_execution_keys_own_read_refused_blocks_and_nothing_broader_is_tried(tmp_path, status, why):
    """A key deleted while the list still shows it (401), refused (403), or an exchange fault: no order, no retry,
    no other key or request in its place. A 429 is the balance limit, and a 500 the exchange's own fault: each is said as
    that (nothing against the key; run the command again later), and it refuses all the same."""
    w = World(tmp_path)
    assert w.stage_a()["passed"]
    p = w.preview()
    w.k.faults[(EXEC, "GET", "/portfolio/balance")] = status
    n = len(w.k.log)
    with pytest.raises(prodcheck.CheckRefused, match="own read") as e:
        w.execute(p)
    assert why in str(e.value) and ("own read failed" in str(e.value)) == (status in (401, 403))
    assert ("says nothing against the key" in " ".join(str(e.value).split())) == (status in (429, 500))
    assert "no other key or request is tried in its place" in str(e.value)
    assert w.signed(n) == w.expect(BINDING)                           # the list, the one own read; then nothing at all
    assert all(m != "POST" for _k, m, *_ in w.k.log)
    with pytest.raises(prodcheck.CheckRefused):
        w.execute(p)                                                  # the preview's approval is not reusable by retrying


def test_a_failed_own_read_at_stage_a_is_recorded_and_opens_nothing(tmp_path):
    w = World(tmp_path)
    w.k.faults[(EXEC, "GET", "/portfolio/balance")] = 403
    r = w.stage_a()
    assert not r["passed"] and "own read failed" in w.check(r, "execution_read")["detail"]
    with pytest.raises(prodcheck.CheckRefused, match="has not passed"):
        w.preview()


# ------------------------------------------------------------------------------------------------ website orders
def test_account_and_subaccount_are_proven_without_the_execution_key_seeing_website_orders(tmp_path):
    w = World(tmp_path)
    web = w.k.website_order("KXOTHER-27JAN01-T1", status="executed")
    # what the restricted key itself would see: nothing of the website order (strict reading of the documentation)
    probe = kc.KalshiClient("prod", "probe", EXEC, w.sign_exec, transport=w.k, clock=lambda: w.clock.t / 1000)
    assert probe._get("/portfolio/orders", {"limit": 1}) == {"orders": [], "cursor": ""}
    w.k.log.clear()
    r = w.stage_a()
    assert r["passed"], failed(r)
    assert w.led.get_meta("exchange_user_id") == web["user_id"]       # identity: the account-wide data key saw it
    assert r["key_subaccount_lock"] == 0 and r["execution_read"] is True     # subaccount: the exchange's own list, and its own read
    p = w.preview()
    out = w.execute(p)
    assert out["fill_confirmed"]
    ours = w.api.find_order_by_client_id(w.T, out["client_order_id"])      # our order carries subaccount 0 explicitly
    assert ours is not None and ours.order_id == out["order_id"]


def test_a_resting_website_order_on_the_market_is_seen_account_wide_and_refuses(tmp_path):
    w = World(tmp_path)
    assert w.stage_a()["passed"]
    w.k.website_order(w.T, status="resting")                         # the owner's own resting order, placed on the website
    assert w.api.data.resting_orders(w.T) == []                      # invisible to a read naming subaccount 0
    with pytest.raises(prodcheck.CheckRefused, match="resting order"):
        w.preview()                                                   # but the account-wide read sees it
    assert all(m != "POST" for _k, m, *_ in w.k.log)


# ------------------------------------------------------------------------------------------------ the last look
@pytest.mark.parametrize("change, why", [
    (lambda w: w.k.keys[EXEC].__setattr__("lock", ABSENT), "field is absent"),
    (lambda w: w.k.keys[EXEC].__setattr__("lock", None), r"null: unrestricted"),
    (lambda w: w.k.keys[EXEC].__setattr__("scopes", ["read", "write"]), r"not allowed \['write'\]"),
    (lambda w: w.k.keys[DATA].__setattr__("scopes", ["read", "read::portfolio_balance"]), "differ from the preview"),
    (lambda w: w.k.add_key("admin-1", name="kt-admin-temporary", scopes=["read", "write"]), "clean-up is not confirmed"),
])
def test_every_check_is_repeated_just_before_the_one_order(tmp_path, change, why):
    w = World(tmp_path)
    assert w.stage_a()["passed"]
    p = w.preview()
    change(w)
    with pytest.raises(prodcheck.CheckRefused, match=why):
        w.execute(p)
    assert all(m != "POST" for _k, m, *_ in w.k.log)


def test_a_key_the_helper_left_behind_blocks_and_an_unrelated_key_does_not(tmp_path):
    w = World(tmp_path)
    w.k.add_key("research-1", name="research-collector", scopes=["read"])          # someone else's key: none of our business
    w.k.add_key("hand-made", name="my phone", scopes=["read", "write"])
    assert w.stage_a()["passed"]
    w.k.add_key("left-1", name="kt-execution-20261220T0900Z-0001", scopes=list(EXEC_SCOPES), lock=0)
    r = w.stage_a()
    assert not r["passed"] and "clean-up is not confirmed: the account still lists kt-execution-20261220T0900Z-0001" in failed(r)
    assert not any(m == "DELETE" for _k, m, *_ in w.k.log)            # the engine never deletes anything


# ------------------------------------------------------------------------------------------------ the Stage A record
def test_only_the_execution_keys_own_recent_stage_a_counts(tmp_path):
    w = World(tmp_path)
    d = prodread.read_check(w.api.data, w.led, w.fees, account=w.api.data.account, ticker=w.T, sleep=lambda s: None)
    assert d["passed"] and d["key_role"] == "data"
    with pytest.raises(prodcheck.CheckRefused, match="of the execution key has not passed"):
        w.preview()                                                   # the data key's Stage A is not the execution key's
    assert w.stage_a()["passed"]
    w.clock.t += prodread.MAX_AGE_MS + 1
    with pytest.raises(prodcheck.CheckRefused, match="older than 24 hours"):
        w.preview()
    assert all(m != "POST" for _k, m, *_ in w.k.log)


def test_a_stage_a_made_with_another_data_key_does_not_count(tmp_path):
    w = World(tmp_path)
    assert w.stage_a()["passed"]
    w.k.delete_key(DATA)                                              # the data key replaced by a new one
    new = w.k.add_key("data-key-0002", name="kt-data", scopes=["read"])
    w.api = kc.TwoKeyClient(kc.KalshiClient("prod", "d2", "data-key-0002", new, transport=w.k, clock=lambda: w.clock.t / 1000),
                            w.api.execution)
    with pytest.raises(prodcheck.CheckRefused, match="another execution key, data key"):
        w.preview()


# ------------------------------------------------------------------------------------------------ uncertainty
def test_an_order_whose_answer_is_lost_is_never_sent_again_and_the_data_key_finds_it(tmp_path):
    w = World(tmp_path)
    assert w.stage_a()["passed"]
    p = w.preview(count="2")
    w.k.lose_ack_after_create = True
    out = w.execute(p)
    assert out["status"] == L.UNKNOWN and out["submitted"] is None and w.led.halted()
    assert [m for _k, m, *_ in w.k.log].count("POST") == 1
    with pytest.raises(prodcheck.CheckRefused):
        w.execute(p)
    w.k.lose_ack_after_create = False
    row = w.led.intents()[0]
    found = w.api.find_order_by_client_id(w.T, row["client_order_id"])      # read-only, by the data key
    assert found is not None and found.filled == D("2")
    assert [m for _k, m, *_ in w.k.log].count("POST") == 1 and w.led.charged(prodcheck.SCOPE) > 0


# ------------------------------------------------------------------------------------------------ real signatures
def test_real_ed25519_signatures_tell_the_exchange_which_key_signed(tmp_path, monkeypatch):
    """With real key files read through the engine's own credential loader: the exchange verifies each request against
    the public key registered for the key id it names, so one key cannot act for the other."""
    pytest.importorskip("cryptography")
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ed25519
    keys = {}
    for kid in (DATA, EXEC):
        priv = ed25519.Ed25519PrivateKey.generate()
        path = tmp_path / f"{kid}.pem"
        path.write_bytes(priv.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                            serialization.NoEncryption()))
        path.chmod(0o600)
        keys[kid] = (priv, str(path))
    for v in ("KALSHI_PROD_PRIVATE_KEY_PEM",):
        monkeypatch.delenv(v, raising=False)
    monkeypatch.setenv("KALSHI_PROD_KEY_ID", DATA)
    monkeypatch.setenv("KALSHI_PROD_PRIVATE_KEY_FILE", keys[DATA][1])
    monkeypatch.setenv("KALSHI_PROD_EXEC_KEY_ID", EXEC)
    monkeypatch.setenv("KALSHI_PROD_EXEC_PRIVATE_KEY_FILE", keys[EXEC][1])
    w = World(tmp_path)
    for kid in (DATA, EXEC):
        w.k.keys[kid].public_key = keys[kid][0].public_key()
    dc = kc.Credentials.from_environment("prod", role="data")
    ec = kc.Credentials.from_environment("prod", role="execution")
    w.api = w.client(dc.signer(), ec.signer())
    r = w.stage_a()
    assert r["passed"], failed(r)
    assert w.execute(w.preview())["fill_confirmed"]
    assert {s for *_x, s in w.k.log} == {200, 201}
    # the execution key's id signed with the data key's private half: the exchange refuses it, and nothing is sent
    w2 = World(tmp_path / "swap")
    for kid in (DATA, EXEC):
        w2.k.keys[kid].public_key = keys[kid][0].public_key()
    w2.api = w2.client(dc.signer(), dc.signer())
    r = w2.stage_a()
    assert not r["passed"] and "HTTP 401" in w2.check(r, "execution_read")["detail"]
    assert [s for kid, m, p, *_q, s in w2.k.log if kid == EXEC] == [401]
