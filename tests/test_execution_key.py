"""The two keys (`keyscope.py`): the read-only DATA key and the EXECUTION key, which holds exactly read and
write::trade. Every test here is offline: the in-process mock exchange, or the real client on a fake transport. No key
is provisioned, no credential is real (the key files are made here and thrown away), and no request leaves the test."""
import json
import os
from decimal import Decimal as D

import pytest

from conftest import FakeTerminal
from kalshi_trading import cli, keyscope, kalshi_client as kc, ledger as L
from kalshi_trading.engine import PermitError
from kalshi_trading.exchange import ExchangeError, MockExchange, RateLimited
from kalshi_trading.fees import FeeBook, FeeSchedule
from kalshi_trading.modes import prodcheck, prodread

from conftest import Clock, stage_b_on

PC = "KXHIGHNY-TEST-1"
EXEC = ["read", "write::trade"]
KEY_VARS = ("KALSHI_PROD_KEY_ID", "KALSHI_PROD_PRIVATE_KEY_FILE", "KALSHI_PROD_PRIVATE_KEY_PEM",
            "KALSHI_PROD_EXEC_KEY_ID", "KALSHI_PROD_EXEC_PRIVATE_KEY_FILE",
            "KALSHI_PROD_PRIVATE_KEY_CREDENTIAL", "KALSHI_PROD_EXEC_PRIVATE_KEY_CREDENTIAL", "CREDENTIALS_DIRECTORY")


def rig(path, env="prod"):
    path.mkdir(parents=True, exist_ok=True)
    clock = Clock()
    ex = MockExchange(clock=clock)                    # by default: the execution key of an account that also holds a data key
    ex.env = env
    ex.add_market(PC, category="Climate and Weather", title="Highest temperature in NYC today?")
    ex.set_book(PC, yes_asks=[(D("0.10"), D("5"))])
    led = L.Ledger(str(path / "prodcheck.db"), writer=True, clock=clock)
    book = FeeBook([FeeSchedule("KXHIGHNY", D("0.07"), "t", "n/a", verified=True)], membership_confirmed=True)
    stage_b_on(led, path)
    return ex, led, book, clock


def stage_a(ex, led, book):
    return prodread.read_check(ex, led, book, account="acct", ticker=PC, sleep=lambda s: None)


def detail(r, name="key_scopes"):
    return next(c for c in r["checks"] if c["check"] == name)["detail"]


def preview(ex, led, book, count="1"):
    return prodcheck.preview(ex, led, book, ticker=PC, side="yes", count=count, limit="0.15", account="acct")


def execute(ex, led, book, p, tmp_path):
    return prodcheck.execute(ex, led, book, run_id=p["run_id"], approval=p["approval_phrase"], account="acct",
                             stop_file=str(tmp_path / "STOP"))


def as_data_key(ex):
    ex.key_role, ex.key_id, ex.data_key_id = "data", "mock-data-key", None


# ------------------------------------------------------------------------------------------------ the scope rule itself
@pytest.mark.parametrize("scopes", [["read", "write::trade"], ["write::trade", "read"]])
def test_the_execution_key_holds_exactly_read_and_trade(scopes):
    keyscope.check(keyscope.EXECUTION, scopes)


@pytest.mark.parametrize("scopes, why", [
    (["read"], r"missing \['write::trade'\]"),                                          # omitted: it could not trade
    (["write::trade"], r"missing \['read'\]"),                                          # omitted: it could not reconcile
    ([], "no scopes at all"),
    (["read", "write"], r"missing \['write::trade'\]; not allowed \['write'\]"),        # full access, what a key made without scopes gets
    (["read", "write::trade", "write"], r"not allowed \['write'\]"),                    # broader than asked for
    (["read", "write::trade", "write::transfer"], r"not allowed \['write::transfer'\]"),  # any other write scope (made-up name)
    (["read", "write::trade", "admin"], r"not allowed \['admin'\]"),                    # unknown
    (["read", "write::trade", "read::portfolio"], r"not allowed \['read::portfolio'\]"),
    (["READ", "write::trade"], r"missing \['read'\]; not allowed \['READ'\]"),          # no case folding, no guessing
])
def test_an_execution_key_with_any_other_set_of_scopes_is_refused(scopes, why):
    with pytest.raises(keyscope.KeyScopeError, match=why):
        keyscope.check(keyscope.EXECUTION, scopes)


def test_the_data_key_holds_read_scopes_only():
    keyscope.check(keyscope.DATA, ["read"])
    keyscope.check(keyscope.DATA, ["read", "read::portfolio_balance", "read::block_trade_accept"])   # documented children of read
    with pytest.raises(keyscope.KeyScopeError, match="the read scope itself"):
        keyscope.check(keyscope.DATA, ["read::portfolio_balance"])                                  # cannot read markets
    for bad in (["read", "write::trade"], ["read", "write"], ["write"], ["read", "read::not-in-the-docs"]):
        with pytest.raises(keyscope.KeyScopeError, match="read scopes only"):
            keyscope.check(keyscope.DATA, bad)
    with pytest.raises(keyscope.KeyScopeError, match="no scopes at all"):
        keyscope.check(keyscope.DATA, [])
    with pytest.raises(keyscope.KeyScopeError, match="unknown key role"):
        keyscope.check("admin", ["read"])


@pytest.mark.parametrize("listing, why", [
    (None, "could not be read"), ([], "could not be read"), ({}, "could not be read"), ({"api_keys": {}}, "could not be read"),
    ({"api_keys": []}, "not in the account's key list"),
    ({"api_keys": [{"api_key_id": "other", "scopes": EXEC}]}, "not in the account's key list"),
    ({"api_keys": [{"api_key_id": "k", "scopes": EXEC}, {"api_key_id": "k", "scopes": EXEC}]}, "more than once"),
    ({"api_keys": [{"api_key_id": "k"}]}, "no readable scope list"),                    # the field is omitted
    ({"api_keys": [{"api_key_id": "k", "scopes": None}]}, "no readable scope list"),
    ({"api_keys": [{"api_key_id": "k", "scopes": []}]}, "no readable scope list"),
    ({"api_keys": [{"api_key_id": "k", "scopes": "read write::trade"}]}, "no readable scope list"),
    ({"api_keys": [{"api_key_id": "k", "scopes": ["read", 7]}]}, "no readable scope list"),
])
def test_a_key_list_that_does_not_plainly_show_the_key_and_its_scopes_is_refused(listing, why):
    with pytest.raises(keyscope.KeyScopeError, match=why):
        keyscope.scopes_in_listing(listing, "k")


def test_the_binding_records_fingerprints_scopes_and_locks_and_never_a_key_id():
    ex = MockExchange()
    rec = keyscope.verify_execution(ex)
    assert rec == dict(key_role="execution", key_fingerprint=keyscope.fingerprint("mock-exec-key"), key_scopes=EXEC,
                       key_subaccount_lock=0, data_key_fingerprint=keyscope.fingerprint("mock-data-key"),
                       data_key_scopes=["read"], data_key_lock="absent", same_account_as=[keyscope.fingerprint("mock-data-key")],
                       listed_by="data", execution_read=True)
    assert "mock-exec-key" not in json.dumps(rec) and "mock-data-key" not in json.dumps(rec)
    assert ex.api_key_reads == 1 and ex.execution_reads == 1


def test_the_binding_refuses_the_wrong_client_a_missing_key_and_one_key_under_two_names():
    ex = MockExchange()
    with pytest.raises(keyscope.KeyScopeError, match="holds the execution key; the data key is needed"):
        keyscope.verify(ex, keyscope.DATA)
    with pytest.raises(keyscope.KeyScopeError, match="does not list keys itself"):
        keyscope.verify(ex, keyscope.EXECUTION)                                     # never the execution key's own list
    ex.key_role = "data"
    with pytest.raises(keyscope.KeyScopeError, match="needs both keys"):
        keyscope.verify_execution(ex)
    assert ex.api_key_reads == 0 and ex.execution_reads == 0                        # refused before anything was read
    ex.key_role = "execution"
    ex.api_keys = [k for k in MockExchange().api_keys if k["api_key_id"] != "mock-data-key"]
    with pytest.raises(keyscope.KeyScopeError, match="data key is not shown once in the list it read itself"):
        keyscope.verify_execution(ex)
    ex.api_keys = [k for k in MockExchange().api_keys if k["api_key_id"] != "mock-exec-key"]   # made on another login, or deleted
    with pytest.raises(keyscope.KeyScopeError, match="not in the account's key list as the data key reads it"):
        keyscope.verify_execution(ex)
    assert ex.execution_reads == 0                                                  # it signed nothing: the list did not show it
    ex.data_key_id = "mock-exec-key"
    with pytest.raises(keyscope.KeyScopeError, match="the same key"):
        keyscope.verify_execution(ex)
    ex.data_key_id = None
    with pytest.raises(keyscope.KeyScopeError, match="data key is not configured"):
        keyscope.verify_execution(ex)
    with pytest.raises(keyscope.KeyScopeError, match="unknown key role"):
        keyscope.verify(ex, "admin")
    assert ex.execution_reads == 0


ABSENT = object()


@pytest.mark.parametrize("lock, configured, why", [
    (0, 0, None), (3, 3, None),
    (ABSENT, 0, "the field is absent"), (None, 0, r"not locked to a subaccount \(null"),     # a missing lock is not 0
    (3, 0, "locked to subaccount 3, and this configuration uses subaccount 0"),
    (0, 2, "locked to subaccount 0, and this configuration uses subaccount 2"),
    ("0", 0, "unreadable"), (True, 1, "unreadable"), (False, 0, "unreadable"), (-1, 0, "unreadable"), (64, 0, "unreadable"),
    (0.0, 0, "unreadable"), ([0], 0, "unreadable")])
def test_the_execution_key_must_be_reported_locked_to_the_configured_subaccount(lock, configured, why):
    ex = MockExchange()
    ex.subaccount = configured
    if lock is ABSENT:
        ex.api_keys[0].pop("subaccount")
    else:
        ex.api_keys[0]["subaccount"] = lock
    if why is None:
        assert keyscope.verify_execution(ex)["key_subaccount_lock"] == lock
    else:
        with pytest.raises(keyscope.KeyScopeError, match=why):
            keyscope.verify_execution(ex)
        assert ex.execution_reads == 0


@pytest.mark.parametrize("lock, ok", [(ABSENT, True), (None, True), (0, False), (5, False), ("x", False)])
def test_the_data_key_must_be_account_wide_for_the_binding(lock, ok):
    ex = MockExchange()
    if lock is not ABSENT:
        ex.api_keys[1]["subaccount"] = lock
    if ok:
        assert keyscope.verify_execution(ex)["data_key_lock"] == ("absent" if lock is ABSENT else "null")
    else:
        with pytest.raises(keyscope.KeyScopeError, match="account-wide|unreadable"):
            keyscope.verify_execution(ex)
    # its own Stage A keeps the older rule: account-wide, or locked to the configured subaccount
    entry = dict(ex.api_keys[1])
    if lock in (ABSENT, None, 0):
        assert keyscope.subaccount_lock(entry, "mock-data-key", 0) == (None if lock in (ABSENT, None) else 0)
    else:
        with pytest.raises(keyscope.KeyScopeError):
            keyscope.subaccount_lock(entry, "mock-data-key", 0)


@pytest.mark.parametrize("fault", [ExchangeError("read /api_keys returned HTTP 500"), ExchangeError("read /api_keys returned HTTP 403"),
                                   RateLimited("rate limited on read"), OSError("connection reset"), TimeoutError(),
                                   ValueError("Expecting value")])
def test_a_key_list_that_cannot_be_read_refuses_after_one_attempt(fault):
    ex = MockExchange()
    ex.api_keys_fault = fault
    with pytest.raises(keyscope.KeyScopeError, match="could not read the account's key list"):
        keyscope.verify_execution(ex)
    assert ex.api_key_reads == 1 and ex.execution_reads == 0                        # never retried, nothing else tried


# ------------------------------------------------------------------------------------------------ the real client
def real(transport):
    """Both keys, each its own signer: the transport sees which key signed each request."""
    data = kc.KalshiClient("prod", "acct-data", "data-kid", lambda m: "sig-data", transport=transport, clock=lambda: 1.0)
    execution = kc.KalshiClient("prod", "acct", "kid", lambda m: "sig-exec", transport=transport, clock=lambda: 1.0,
                                key_role="execution", data_key_id="data-kid")
    return kc.TwoKeyClient(data, execution)


@pytest.mark.parametrize("status, body", [(404, b"{}"), (500, b"oops"), (429, b""), (403, b"{}"), (200, b"<html>not json</html>"),
                                          (200, json.dumps({"api_keys": [{"api_key_id": "kid", "scopes": ["read", "write"], "subaccount": 0},
                                                                         {"api_key_id": "data-kid", "scopes": ["read"]}]}).encode()),
                                          (200, json.dumps({"api_keys": [{"api_key_id": "kid", "scopes": EXEC},
                                                                         {"api_key_id": "data-kid", "scopes": ["read"]}]}).encode())])
def test_the_real_client_reads_the_key_list_once_with_the_data_key_and_accepts_only_the_exact_answer(status, body):
    calls = []

    def tr(method, host, path, headers, raw):
        calls.append((method, host, path, raw, headers.get("KALSHI-ACCESS-KEY"), headers.get("KALSHI-ACCESS-SIGNATURE")))
        return status, body
    with pytest.raises(keyscope.KeyScopeError):
        keyscope.verify_execution(real(tr))
    assert calls == [("GET", "external-api-read.kalshi.com", "/trade-api/v2/api_keys", None, "data-kid", "sig-data")]   # a read: the read host


def test_no_client_can_create_change_or_delete_a_key():
    """The engine's client allows GETs and one POST, the order. Key administration is not in it, on either key."""
    for role in keyscope.ROLES:
        c = kc.KalshiClient("prod", "acct", "kid", lambda m: "sig", transport=lambda *a: pytest.fail("a request was attempted"),
                            key_role=role, data_key_id="data-kid")
        for method, path in (("POST", "/trade-api/v2/api_keys"), ("POST", "/trade-api/v2/api_keys/generate"),
                             ("DELETE", "/trade-api/v2/api_keys/kid"), ("PUT", "/trade-api/v2/api_keys/kid")):
            with pytest.raises(PermitError):
                c._call(method, path, body={"name": "x", "scopes": ["write"]})


def test_the_data_key_client_never_writes_whatever_is_on_record():
    c = kc.KalshiClient("prod", "acct", "kid", lambda m: "sig", transport=lambda *a: pytest.fail("a request was attempted"))
    assert c.key_role == "data"
    good = dict(env="prod", account="acct", ts=1000, passed=True, key_role="execution", key_scopes=EXEC,
                key_fingerprint=keyscope.fingerprint("kid"), key_subaccount_lock=0, execution_read=True)
    with pytest.raises(PermitError, match="data key"):
        c.open_write_gate(good)
    with pytest.raises(PermitError, match="data key"):
        c.create_order(None)
    with pytest.raises(PermitError, match="unknown key role"):
        kc.KalshiClient("prod", "acct", "kid", lambda m: "sig", key_role="admin")


# ------------------------------------------------------------------------------------------------ credentials
@pytest.fixture
def no_keys(monkeypatch):
    for v in KEY_VARS:
        monkeypatch.delenv(v, raising=False)
    return monkeypatch


def keyfile(tmp_path, name, mode=0o600):
    pytest.importorskip("cryptography")        # CI installs no live extras
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ed25519
    p = tmp_path / name
    p.write_bytes(ed25519.Ed25519PrivateKey.generate().private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
    os.chmod(p, mode)
    return str(p)


def test_under_systemd_each_key_comes_from_the_unit_s_own_credential_folder_before_any_file(tmp_path, no_keys):
    """The isolated sender's unit gets both keys by LoadCredential=: the credential named is read from
    $CREDENTIALS_DIRECTORY, in place of the key files the settings name (which kt-exec cannot open after the migration).
    systemd's own modes pass: 0400 of this user, or 0440 of root (an ACL grants this user read access). Anything else
    is refused, and the two roles are still two keys."""
    mp = no_keys
    creds = tmp_path / "credentials"
    creds.mkdir(mode=0o500)
    os.chmod(creds, 0o750)
    data_cred = keyfile(creds, "kalshi-data.key", 0o400)
    exec_cred = keyfile(creds, "kalshi-exec.key", 0o440)                  # as systemd shows an ACL's mask
    elsewhere = keyfile(tmp_path, "data-file.key")
    mp.setenv("KALSHI_PROD_KEY_ID", "data-kid")
    mp.setenv("KALSHI_PROD_PRIVATE_KEY_FILE", elsewhere)
    mp.setenv("KALSHI_PROD_EXEC_KEY_ID", "exec-kid")
    mp.setenv("KALSHI_PROD_EXEC_PRIVATE_KEY_FILE", "/etc/kt/exec/kalshi-exec.key")   # not readable after the migration: not used
    mp.setenv("KALSHI_PROD_PRIVATE_KEY_CREDENTIAL", "kalshi-data.key")
    mp.setenv("KALSHI_PROD_EXEC_PRIVATE_KEY_CREDENTIAL", "kalshi-exec.key")
    with pytest.raises(PermitError, match="names no credential of this unit"):        # no folder: not under systemd
        kc.Credentials.from_environment("prod")
    mp.setenv("CREDENTIALS_DIRECTORY", str(creds))
    d = kc.Credentials.from_environment("prod")
    e = kc.Credentials.from_environment("prod", role="execution")
    assert (d.key_file, e.key_file) == (os.path.realpath(data_cred), os.path.realpath(exec_cred))
    c = kc.connect("prod", role="execution")
    assert (c.key_id, c.data_key_id) == ("exec-kid", "data-kid")
    for bad in ("../kalshi-data.key", "a/b", "..", ""):
        mp.setenv("KALSHI_PROD_EXEC_PRIVATE_KEY_CREDENTIAL", bad)
        if bad:
            with pytest.raises(PermitError, match="names no credential"):
                kc.Credentials.from_environment("prod", role="execution")
    mp.setenv("KALSHI_PROD_EXEC_PRIVATE_KEY_CREDENTIAL", "missing.key")
    with pytest.raises(PermitError, match="not in this unit's credential folder"):
        kc.Credentials.from_environment("prod", role="execution")
    mp.setenv("KALSHI_PROD_EXEC_PRIVATE_KEY_CREDENTIAL", "kalshi-data.key")            # one key under both names
    with pytest.raises(PermitError, match="the data key's file"):
        kc.Credentials.from_environment("prod", role="execution")
    mp.setenv("KALSHI_PROD_EXEC_PRIVATE_KEY_CREDENTIAL", "kalshi-exec.key")
    for mode, what in ((0o444, "others may read"), (0o460, "group may write")):
        os.chmod(exec_cred, mode)
        with pytest.raises(PermitError, match="this unit's alone"):
            kc.Credentials.from_environment("prod", role="execution")
    os.chmod(exec_cred, 0o400)
    os.chmod(creds, 0o755)                                                             # the folder too
    with pytest.raises(PermitError, match="this unit's alone"):
        kc.Credentials.from_environment("prod", role="execution")
    os.chmod(creds, 0o500)
    link = creds / "link.key"
    os.chmod(creds, 0o700)
    link.symlink_to(elsewhere)
    os.chmod(creds, 0o500)
    mp.setenv("KALSHI_PROD_EXEC_PRIVATE_KEY_CREDENTIAL", "link.key")
    with pytest.raises(PermitError, match="no link"):
        kc.Credentials.from_environment("prod", role="execution")
    with pytest.raises(PermitError, match="production key only"):
        kc.Credentials._credential("demo", "execution")
    os.chmod(creds, 0o700)


def test_commands_that_do_not_use_the_execution_key_lose_its_credential_name_too(no_keys):
    env = {"KALSHI_PROD_EXEC_PRIVATE_KEY_CREDENTIAL": "kalshi-exec.key", "KALSHI_PROD_PRIVATE_KEY_CREDENTIAL": "kalshi-data.key"}
    a = cli.parser().parse_args(["status"])
    assert cli.execution_settings(a, env) == []
    assert env == {"KALSHI_PROD_PRIVATE_KEY_CREDENTIAL": "kalshi-data.key"}        # the data key stays; the execution key's name goes


def test_the_execution_key_comes_only_from_its_own_file_and_is_never_the_data_key(tmp_path, no_keys):
    mp = no_keys
    with pytest.raises(PermitError, match="no execution key is installed"):
        kc.Credentials.from_environment("prod", role="execution")
    mp.setenv("KALSHI_PROD_EXEC_KEY_ID", "exec-kid")
    mp.setenv("KALSHI_PROD_PRIVATE_KEY_PEM", "-----BEGIN PRIVATE KEY-----\nAAAA\n-----END PRIVATE KEY-----")
    with pytest.raises(PermitError, match="no execution key is installed"):           # key text in a variable is never the execution key
        kc.Credentials.from_environment("prod", role="execution")
    with pytest.raises(PermitError, match="production only"):
        kc.Credentials.from_environment("demo", role="execution")
    mp.setenv("KALSHI_PROD_EXEC_PRIVATE_KEY_FILE", keyfile(tmp_path, "loose.key", 0o644))
    with pytest.raises(PermitError, match="chmod 600"):
        kc.Credentials.from_environment("prod", role="execution")
    exec_file, data_file = keyfile(tmp_path, "exec.key"), keyfile(tmp_path, "data.key")
    mp.setenv("KALSHI_PROD_EXEC_PRIVATE_KEY_FILE", exec_file)
    mp.setenv("KALSHI_PROD_KEY_ID", "exec-kid")                                         # one id under both names
    with pytest.raises(PermitError, match="the data key's id"):
        kc.Credentials.from_environment("prod", role="execution")
    mp.setenv("KALSHI_PROD_KEY_ID", "data-kid")
    mp.setenv("KALSHI_PROD_PRIVATE_KEY_FILE", exec_file)                                # one file under both names
    with pytest.raises(PermitError, match="the data key's file"):
        kc.Credentials.from_environment("prod", role="execution")
    mp.setenv("KALSHI_PROD_PRIVATE_KEY_FILE", data_file)
    mp.delenv("KALSHI_PROD_PRIVATE_KEY_PEM")
    c = kc.connect("prod", role="execution")
    assert isinstance(c, kc.TwoKeyClient) and (c.key_role, c.key_id, c.data_key_id) == ("execution", "exec-kid", "data-kid")
    assert (c.data.key_role, c.execution.key_role, c.subaccount) == ("data", "execution", 0)
    assert c.account == f"prod-key-{keyscope.fingerprint('exec-kid')}-sub0"           # its own binding: a different key, a different account string
    d = kc.connect("prod")
    assert (d.key_role, d.key_id, d.data_key_id) == ("data", "data-kid", None) and d.account != c.account
    with pytest.raises(PermitError, match="unknown key role"):
        kc.Credentials.from_environment("prod", role="admin")
    mp.delenv("KALSHI_PROD_KEY_ID")                                                      # no data key: no execution binding
    with pytest.raises(PermitError, match="only beside the read-only data key"):
        kc.connect("prod", role="execution")


# ------------------------------------------------------------------------------------------------ Stage A, per key
def test_each_key_has_its_own_stage_a_and_the_data_keys_opens_no_write(tmp_path):
    ex, led, book, _ = rig(tmp_path)
    as_data_key(ex)
    r = stage_a(ex, led, book)
    assert r["passed"] and r["key_role"] == "data" and r["key_scopes"] == ["read"] and r["same_account_as"] == []
    assert prodread.latest(led, "data")["passed"] and prodread.latest(led, "execution") is None
    with pytest.raises(prodread.StageARequired, match="of the execution key has not passed"):
        prodread.require_stage_a(led, env="prod", account="acct")
    with pytest.raises(prodcheck.CheckRefused, match="execution key only"):
        preview(ex, led, book)                                                      # a client holding the data key
    ex.key_role, ex.key_id, ex.data_key_id = "execution", "mock-exec-key", "mock-data-key"
    with pytest.raises(prodcheck.CheckRefused, match="of the execution key has not passed"):
        preview(ex, led, book)                                                      # the execution key, never checked yet
    r = stage_a(ex, led, book)
    assert r["passed"] and r["key_scopes"] == EXEC and r["same_account_as"] == [keyscope.fingerprint("mock-data-key")]
    p = preview(ex, led, book)
    assert p["key_fingerprint"] == keyscope.fingerprint("mock-exec-key") and p["key_scopes"] == EXEC and p["subaccount"] == 0
    assert ex.create_calls == 0 and "mock-exec-key" not in json.dumps(p)


@pytest.mark.parametrize("scopes", [["read", "write"], ["read", "write::trade"], ["write"]])
def test_a_data_key_that_can_write_fails_its_stage_a(tmp_path, scopes):
    ex, led, book, _ = rig(tmp_path)
    as_data_key(ex)
    ex.api_keys[1]["scopes"] = scopes
    r = stage_a(ex, led, book)
    assert not r["passed"] and "read scopes only" in detail(r)


@pytest.mark.parametrize("change, why", [
    (lambda ex: ex.api_keys[0].update(scopes=["read"]), r"missing \['write::trade'\]"),
    (lambda ex: ex.api_keys[0].pop("scopes"), "no readable scope list"),
    (lambda ex: ex.api_keys[0].update(scopes=["read", "write"]), r"not allowed \['write'\]"),
    (lambda ex: ex.api_keys[0].update(scopes=["read", "write::trade", "write"]), r"not allowed \['write'\]"),
    (lambda ex: ex.api_keys[0].update(scopes=["read", "write::trade", "write::new_thing"]), "not allowed"),
    (lambda ex: ex.api_keys[0].pop("subaccount"), "field is absent"),
    (lambda ex: ex.api_keys[0].update(subaccount=None), r"null: unrestricted"),
    (lambda ex: ex.api_keys[1].update(subaccount=0), "account-wide data key"),
    (lambda ex: ex.api_keys.pop(1), "data key is not shown once"),
    (lambda ex: ex.api_keys.pop(0), "not in the account's key list as the data key reads it"),
    (lambda ex: ex.api_keys.append({"api_key_id": "left-1", "name": "kt-admin-temporary", "scopes": ["read", "write"]}),
     "clean-up is not confirmed"),
    (lambda ex: setattr(ex, "data_key_id", None), "not configured"),
    (lambda ex: setattr(ex, "api_keys_fault", ExchangeError("read /api_keys returned HTTP 503")), "could not read the account's key list"),
    (lambda ex: setattr(ex, "execution_read_fault", ExchangeError("read /portfolio/balance returned HTTP 401")), "own read failed"),
    (lambda ex: setattr(ex, "execution_read_fault", ExchangeError("read /portfolio/balance returned HTTP 403")), "own read failed"),
])
def test_stage_a_and_stage_b_refuse_an_execution_key_that_is_not_exactly_right(tmp_path, change, why):
    import re
    ex, led, book, _ = rig(tmp_path)
    assert stage_a(ex, led, book)["passed"]                     # a passing Stage A first, so the preview reaches the key
    change(ex)
    with pytest.raises(prodcheck.CheckRefused, match=why):
        preview(ex, led, book)
    r = stage_a(ex, led, book)
    assert not r["passed"]
    failed = " ".join(c["detail"] for c in r["checks"] if not c["ok"])
    assert re.search(why, failed), failed
    if "own read" not in why:                                   # the execution key signs nothing the list did not prove
        assert "not attempted" in detail(r, "execution_read") or "not configured" in why
    assert ex.create_calls == 0 and led.intents() == []


# ------------------------------------------------------------------------------------------------ Stage B
def test_the_record_the_server_holds_from_before_key_roles_opens_no_write(tmp_path):
    """The server's Stage A passed on the read-only key before keys had roles. That record stays, and counts for
    nothing that writes."""
    ex, led, book, clock = rig(tmp_path)
    old = dict(env="prod", account="acct", ts=clock.t, passed=True, ticker=PC)
    led.set_meta(prodread.META_KEY, json.dumps(old))
    with pytest.raises(prodcheck.CheckRefused, match="of the execution key has not passed"):
        preview(ex, led, book)
    led.set_meta(prodread.META_KEY + ":execution", json.dumps(old))                    # even filed under the role's name
    with pytest.raises(prodcheck.CheckRefused, match="does not say which key"):
        preview(ex, led, book)
    assert ex.create_calls == 0


def test_a_stale_stage_a_refuses_at_the_preview_and_again_at_the_order(tmp_path):
    ex, led, book, clock = rig(tmp_path)
    stage_a(ex, led, book)
    clock.t += prodread.MAX_AGE_MS + 1
    with pytest.raises(prodcheck.CheckRefused, match="older than 24 hours"):
        preview(ex, led, book)
    stage_a(ex, led, book)
    clock.t += prodread.MAX_AGE_MS - 60_000                     # 23 h 59 min: the preview is still allowed
    p = preview(ex, led, book)
    clock.t += 120_000                                          # two minutes on, inside the preview's five: the check is now 24 h 1 min old
    with pytest.raises(prodcheck.CheckRefused, match="older than 24 hours"):
        execute(ex, led, book, p, tmp_path)
    assert ex.create_calls == 0 and led.intents() == []


def test_a_stage_a_of_another_execution_key_does_not_count(tmp_path):
    ex, led, book, _ = rig(tmp_path)
    stage_a(ex, led, book)
    ex.key_id = "mock-exec-key-2"                               # a second key with the same two scopes, on the same account
    ex.api_keys.append({"api_key_id": "mock-exec-key-2", "name": "kt-execution-2", "scopes": EXEC, "subaccount": 0})
    with pytest.raises(prodcheck.CheckRefused, match="clean-up is not confirmed: the account still lists kt-execution-mock"):
        preview(ex, led, book)                                  # the first one is still on the account
    ex.api_keys.pop(0)                                          # deleted: now the record is simply of another key
    with pytest.raises(prodcheck.CheckRefused, match="checked another execution key"):
        preview(ex, led, book)
    assert ex.create_calls == 0


def _rotate(ex, which):
    """A new key of the same kind replaces the old one on the account (the old one deleted, as the helper requires)."""
    i = 0 if which == "execution" else 1
    new = dict(ex.api_keys[i], api_key_id=f"mock-{which}-key-2")
    ex.api_keys[i] = new
    if which == "execution":
        ex.key_id = new["api_key_id"]
    else:
        ex.data_key_id = new["api_key_id"]


@pytest.mark.parametrize("name, change, why", [
    ("broadened", lambda ex: ex.api_keys[0].update(scopes=["read", "write"]), "execution key refused"),
    ("narrowed", lambda ex: ex.api_keys[0].update(scopes=["read"]), "execution key refused"),
    ("unknown", lambda ex: ex.api_keys[0].update(scopes=["read", "write::trade", "write::new_thing"]), "execution key refused"),
    ("list-fails", lambda ex: setattr(ex, "api_keys_fault", OSError("connection reset")), "could not read the account's key list"),
    ("list-forbidden", lambda ex: setattr(ex, "api_keys_fault", ExchangeError("read /api_keys returned HTTP 403")),
     "could not read the account's key list"),
    ("data-key-gone", lambda ex: ex.api_keys.pop(1), "data key is not shown once"),
    ("revoked", lambda ex: ex.api_keys.pop(0), "not in the account's key list as the data key reads it"),
    ("revoked-list-lags", lambda ex: setattr(ex, "execution_read_fault", ExchangeError("read /portfolio/balance returned HTTP 401")),
     "own read failed"),
    ("own-read-forbidden", lambda ex: setattr(ex, "execution_read_fault", ExchangeError("read /portfolio/balance returned HTTP 403")),
     "own read failed"),
    ("rotated", lambda ex: _rotate(ex, "execution"), "differ from the preview"),
    ("data-key-rotated", lambda ex: _rotate(ex, "data"), "differ from the preview"),
    ("data-key-scope-added", lambda ex: ex.api_keys[1].update(scopes=["read", "read::portfolio_balance"]), "differ from the preview"),
    ("subaccount", lambda ex: setattr(ex, "subaccount", 3), "locked to subaccount 0, and this configuration uses subaccount 3"),
    ("lock-moved", lambda ex: ex.api_keys[0].update(subaccount=2), "locked to subaccount 2, and this configuration uses subaccount 0"),
    ("lock-null", lambda ex: ex.api_keys[0].update(subaccount=None), r"null: unrestricted"),
    ("lock-absent", lambda ex: ex.api_keys[0].pop("subaccount"), "field is absent"),
    ("leftover", lambda ex: ex.api_keys.append({"api_key_id": "left-2", "name": "kt-execution-20261221T0000Z-ab12", "scopes": EXEC,
                                                "subaccount": 0}), "clean-up is not confirmed"),
])
def test_the_key_is_read_again_just_before_the_one_order_and_any_change_refuses(tmp_path, name, change, why):
    ex, led, book, _ = rig(tmp_path)
    stage_a(ex, led, book)
    p = preview(ex, led, book)
    change(ex)
    reads, own = ex.api_key_reads, ex.execution_reads
    with pytest.raises(prodcheck.CheckRefused, match=why):
        execute(ex, led, book, p, tmp_path)
    assert ex.create_calls == 0 and led.intents() == [] and ex.api_key_reads == reads + 1     # read once, not retried
    # the execution key's own read comes only after the list proved the binding, once, and is never retried
    assert ex.execution_reads == own + (1 if "own read" in why or "differ" in why else 0)


def test_an_uncertain_outcome_on_the_execution_key_is_never_resent_and_its_budget_stays_spent(tmp_path):
    ex, led, book, _ = rig(tmp_path)
    stage_a(ex, led, book)
    p = preview(ex, led, book, count="2")
    ex.inject.append("lost_ack")                                # the order filled; its answer never arrived
    r = execute(ex, led, book, p, tmp_path)
    assert ex.create_calls == 1 and r["status"] == L.UNKNOWN and r["submitted"] is None and r["fill_confirmed"] is False
    assert r["position_reconciled"] is None and "how the order ended is not proven yet" in r["position_note"]
    assert "it is never sent again" in r["note"] and led.halted() and len(led.unresolved()) == 1
    assert (r["filled"], r["cost"], r["fee"], r["net_pnl"]) == (None, None, None, None)      # it did fill, and nothing here knows: no figure, not a zero
    held = led.charged(prodcheck.SCOPE)
    assert held > 0 and held <= prodcheck.HARD_CEILING           # the reservation stays charged until the owner resolves it
    with pytest.raises(prodcheck.CheckRefused):
        execute(ex, led, book, p, tmp_path)                      # the single-use approval was spent with the attempt
    with pytest.raises(prodcheck.CheckRefused, match="already contains an order"):
        preview(ex, led, book)                                   # and this ledger never holds a second check
    assert ex.create_calls == 1 and led.charged(prodcheck.SCOPE) == held


def test_stop_refuses_the_one_order_and_nothing_rearms(tmp_path):
    ex, led, book, _ = rig(tmp_path)
    stage_a(ex, led, book)
    p = preview(ex, led, book)
    (tmp_path / "STOP").write_text("owner\n")
    r = execute(ex, led, book, p, tmp_path)
    assert ex.create_calls == 0 and not r["submitted"]
    with pytest.raises(prodcheck.CheckRefused):
        execute(ex, led, book, p, tmp_path)
    assert ex.create_calls == 0


# ------------------------------------------------------------------------------------------------ the commands
def test_commands_read_with_the_data_key_and_load_the_execution_key_only_for_stage_b(tmp_path, capsys, no_keys, monkeypatch):
    cfg = tmp_path / "c.toml"
    cfg.write_text(f'state_dir = "{tmp_path / "state"}"\nartifacts_dir = "{tmp_path / "art"}"\n'
                   "[production]\nread_enabled = true\n[prodcheck]\nenabled = true\n")
    seen = []

    def fake_connect(env, repo_root=None, subaccount=0, role="data", *, execution_signs=True, clock=None):
        seen.append((env, role) if execution_signs else (env, role, "its private half not loaded"))
        raise PermitError(f"stopped here ({role})")
    monkeypatch.setattr(kc, "connect", fake_connect)
    monkeypatch.setattr(cli, "_terminal", FakeTerminal())             # the owner's terminal: a preview goes on to its key
    base = ["--config", str(cfg)]
    bound = L.Ledger(str(tmp_path / "bound.db"), writer=True)
    bound.set_meta("binding", "prod|prod-key-aaaaaaaaaaaa-sub0")
    bound.close()
    os.makedirs(tmp_path / "state", exist_ok=True)
    (tmp_path / "state" / "STOP").touch()
    assert cli.main(base + ["prodcheck", "on"]) == 0 and seen == []       # Stage B's switch recorded on: no key loaded
    stated = ("--filled", "0", "--answered-at", "2026-12-28T12:00:00Z", "--statement", "Kalshi support, made-up ticket 4711: nothing filled.")
    for argv in (["prod", "read-check", "--ticker", PC],
                 ["prod", "read-check", "--ticker", PC, "--key", "execution"],
                 ["prodcheck", "preview", "--ticker", PC, "--side", "yes", "--count", "1", "--limit", "0.1"],
                 ["prodcheck", "execute"],                                # no approval armed: refused before any key
                 ["prodcheck", "status", "--order-id", "x"],
                 ["rebind", "--db", str(tmp_path / "bound.db"), "--env", "prod", "--by", "owner", "--confirm", "REBIND", "--key", "execution"],
                 ["resolve-unknown", "--db", str(tmp_path / "bound.db"), "--intent", "i", *stated],
                 ["resolve-unknown", "--db", str(tmp_path / "bound.db"), "--intent", "i", *stated, "--key", "execution"]):
        assert cli.main(base + argv) == 2
    # Read-only commands on a ledger bound to the execution key's account name it, and read with the data key: the
    # execution key's private half is not loaded for them (the pilot's follow-up, Stage B's too).
    assert seen == [("prod", "data"), ("prod", "execution"), ("prod", "execution"), ("prod", "data"),
                    ("prod", "execution", "its private half not loaded"), ("prod", "data"), ("prod", "execution", "its private half not loaded")]
    with pytest.raises(SystemExit):
        cli.main(base + ["prod", "read-check", "--ticker", PC, "--key", "admin"])


def test_a_read_only_command_on_the_execution_keys_ledger_never_loads_its_private_half(tmp_path, no_keys):
    """`kt resolve-unknown` and `kt rebind` with `--key execution` (the pilot's follow-up, and Stage B's): the account is
    named by the execution key's id, every read is the data key's, and the execution key's private file is not read
    at all. Shown with a file that is not a key: loading it would fail."""
    no_keys.setenv("KALSHI_PROD_KEY_ID", "data-key-id")
    no_keys.setenv("KALSHI_PROD_PRIVATE_KEY_FILE", str(keyfile(tmp_path, "data.key")))
    not_a_key = tmp_path / "exec.key"
    not_a_key.write_text("not a private key at all\n")
    os.chmod(not_a_key, 0o600)
    no_keys.setenv("KALSHI_PROD_EXEC_KEY_ID", "exec-key-id")
    no_keys.setenv("KALSHI_PROD_EXEC_PRIVATE_KEY_FILE", str(not_a_key))
    with pytest.raises(ValueError):
        kc.connect("prod", role="execution")                     # the commands that sign with it do read it
    api = kc.connect("prod", role="execution", execution_signs=False)
    assert api.account == f"prod-key-{keyscope.fingerprint('exec-key-id')}-sub0" and api.data_key_id == "data-key-id"
    sent = []
    api.data._transport = api.execution._transport = lambda *a: sent.append(a) or (200, b"{}")
    with pytest.raises(PermitError, match="private half was not loaded"):
        api.execution_read()                                     # it cannot sign even its own read
    assert sent == [] and api.get_balance is not None


def test_status_shows_each_keys_stage_a_and_the_older_record_apart(tmp_path, capsys):
    cfg = tmp_path / "c.toml"
    cfg.write_text(f'state_dir = "{tmp_path / "state"}"\nartifacts_dir = "{tmp_path / "art"}"\n')
    (tmp_path / "state").mkdir()
    led = L.Ledger(str(tmp_path / "state" / "prodcheck.db"), writer=True)
    led.set_meta(prodread.META_KEY, json.dumps(dict(env="prod", account="prod-key-aaaaaaaaaaaa-sub0", ts=1, passed=True)))
    led.close()
    assert cli.main(["--config", str(cfg), "status"]) == 0
    out = capsys.readouterr().out
    got = json.loads(out[out.index("{"):])["stage_a_last_result"]
    assert got["data"] is None and got["execution"] is None
    assert got["before_key_roles"]["passed"] is True and "opens no write" in got["before_key_roles"]["note"]
