"""The owner-run provisioning helper (deploy/admin/kt_exec_key.py), offline. A fake exchange stands in for Kalshi: it
checks every request's signature against the public keys registered with it, and the owner's website step is simulated
by registering the public key the helper printed. Nothing is provisioned and no request leaves the test."""
import ast
import base64
import importlib.util
import json
import os
import pathlib
import re
import shutil
import subprocess
import uuid

import pytest

RUN = subprocess.run                     # kept before the guard below replaces it for the helper
ROOT = pathlib.Path(__file__).resolve().parents[1]
HELPER = ROOT / "deploy" / "admin" / "kt_exec_key.py"
DATA_KID = "data-key-00000001"


def load():
    spec = importlib.util.spec_from_file_location("kt_exec_key_under_test", HELPER)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


kx = load()

# Making a key needs the `cryptography` package. CI installs no live extras, so these tests skip there; on the
# server the helper runs on Ubuntu's python3-cryptography, which the set-up installs.
needs_crypto = pytest.mark.skipif(importlib.util.find_spec("cryptography") is None,
                                  reason="making a key needs the cryptography package (not installed: no live extras)")


ABSENT = object()       # the listing leaves the `subaccount` field out (the documentation: absent or null = unrestricted)
ECHO = object()         # the listing reports the lock the request asked for


@pytest.fixture(autouse=True)
def nothing_real(monkeypatch):
    """Even run without the suite's conftest (as on the server's own Python), the helper cannot reach the network or
    restart a service: every test goes through FakeWorld, and these two stand guard behind it."""
    def refuse(*a, **k):
        raise AssertionError("a real connection or command was attempted")
    monkeypatch.setattr(kx.http.client, "HTTPSConnection", refuse)
    monkeypatch.setattr(kx.subprocess, "run", refuse)


class FakeKalshi:
    """The API-keys endpoints as documented: list, create (needs `write`), delete (needs `write`), signed requests."""

    def __init__(self, *, data_key=True, grant=None, lock=ECHO, key_type="ed25519", name=None, list_lag=0):
        self.keys, self.calls, self.grant, self.lock = {}, [], grant, lock
        self.key_type, self.rename, self.list_lag = key_type, name, list_lag
        self.post_fault = None          # "before": raise without creating; "after": create, then raise; or an HTTP status
        self.delete_faults = {}         # key id or "*" -> "before" (raise, nothing deleted), "after" (delete, then raise),
                                        # or an HTTP status (answered, nothing deleted)
        self.self_delete = True         # False: a key may not delete itself (the documentation does not say)
        self.list_faults = []           # HTTP statuses for the next GET /api_keys, in order
        self.interrupt = None           # (method, "before"|"after"): Ctrl-C while that request is in flight
        self.hidden = {}                # a new key's id -> how many more listings leave it out
        if data_key:
            self.keys[DATA_KID] = dict(name="kt-data", scopes=["read"], subaccount=None, pub=None)

    def website(self, public_pem, name, scopes=("read", "write"), subaccount=None):
        kid = str(uuid.uuid4())
        self.keys[kid] = dict(name=name, scopes=list(scopes), subaccount=subaccount, pub=public_pem)
        return kid

    def add(self, kid, name, scopes, subaccount=None):
        self.keys[kid] = dict(name=name, scopes=list(scopes), subaccount=subaccount, pub=None)
        return kid

    def _verify(self, headers, method, path):
        from cryptography.hazmat.primitives import serialization
        k = self.keys.get(headers.get("KALSHI-ACCESS-KEY"))
        if not k or not k["pub"]:
            return None
        pub = serialization.load_pem_public_key(k["pub"].encode())
        msg = (headers["KALSHI-ACCESS-TIMESTAMP"] + method + path).encode()
        try:
            pub.verify(base64.b64decode(headers["KALSHI-ACCESS-SIGNATURE"]), msg)
        except Exception:  # noqa: BLE001
            return None
        return k

    def listing(self):
        out = []
        for i, k in self.keys.items():
            if self.hidden.get(i, 0) > 0:
                self.hidden[i] -= 1
                continue
            e = dict(api_key_id=i, name=k["name"], scopes=k["scopes"])
            if k["subaccount"] is not ABSENT:
                e["subaccount"] = k["subaccount"]
            if k["pub"]:
                e["key_type"] = k.get("key_type", "ed25519")
            out.append(e)
        return {"api_keys": out}

    def __call__(self, method, path, headers, body):
        self.calls.append((method, path, json.loads(body) if body else None))
        if self.interrupt == (method, "before"):
            raise KeyboardInterrupt
        status, data = self._answer(method, path, headers, body)
        if self.interrupt == (method, "after"):
            raise KeyboardInterrupt
        return status, data

    def _answer(self, method, path, headers, body):
        caller = self._verify(headers, method, path)
        if caller is None:
            return 401, b'{"error":{"code":"unauthorized"}}'
        if method == "GET" and path == "/trade-api/v2/api_keys":
            if self.list_faults:
                return self.list_faults.pop(0), b'{"error":{"code":"made_up"}}'
            return 200, json.dumps(self.listing()).encode()
        if "write" not in caller["scopes"]:
            return 403, b'{"error":{"code":"insufficient_scope","message":"the calling API key lacks the write scope"}}'
        if method == "POST" and path == "/trade-api/v2/api_keys":
            if self.post_fault == "before":
                raise TimeoutError()
            if isinstance(self.post_fault, int):
                return self.post_fault, b'{"error":{"code":"made_up"}}'
            b = json.loads(body)
            kid = str(uuid.uuid4())
            lock = b.get("subaccount", ABSENT) if self.lock is ECHO else self.lock
            self.keys[kid] = dict(name=self.rename or b["name"], scopes=list(self.grant or b.get("scopes") or ["read", "write"]),
                                  subaccount=lock, pub=b["public_key"], key_type=self.key_type)
            self.hidden[kid] = self.list_lag
            if self.post_fault == "after":
                raise ConnectionResetError()
            return 201, json.dumps({"api_key_id": kid}).encode()
        if method == "DELETE" and path.startswith("/trade-api/v2/api_keys/"):
            target = path.rsplit("/", 1)[1]
            fault = self.delete_faults.get(target, self.delete_faults.get("*"))
            if target == headers.get("KALSHI-ACCESS-KEY") and not self.self_delete:
                return 403, b'{"error":{"code":"forbidden","message":"a key cannot delete itself"}}'
            if fault == "before":
                raise TimeoutError()
            if isinstance(fault, int):
                return fault, b'{"error":{"code":"made_up"}}'
            if target not in self.keys:
                return 404, b"{}"
            del self.keys[target]
            if fault == "after":
                raise TimeoutError()
            return 204, b""
        return 404, b"{}"

    def count(self, method, path=None):
        return sum(1 for m, p, _ in self.calls if m == method and (path is None or p == path))

    def deleted(self):
        return [p.rsplit("/", 1)[1] for m, p, _ in self.calls if m == "DELETE"]

    def named(self, prefix):
        return [i for i, k in self.keys.items() if k["name"].startswith(prefix)]


class FakeWorld(kx.World):
    """The server, the terminal and the owner. `answers` are what the owner types, in order; "<admin>" means: register
    the temporary key's printed public key on the (fake) website, then type the id it shows."""

    def __init__(self, tmp, exchange, answers=(), *, root=True, tty=True, admin_scopes=("read", "write"),
                 admin_name=None, admin_lock=None):
        self.etc = str(tmp / "etc-kt")
        self.exchange, self.answers, self.root, self.tty = exchange, list(answers), root, tty
        self.admin_scopes, self.out, self.chowns, self.restarts, self.t = admin_scopes, [], [], 0, 1_900_000_000.0
        self.admin_name, self.admin_lock, self.pauses = admin_name or kx.ADMIN_NAME, admin_lock, []
        self.users = {"kt", "kt-strategy", "kt-deploy"}          # a server before the sender's migration

    def is_root(self):
        return self.root

    def is_tty(self):
        return self.tty

    def say(self, text=""):
        self.out.append(text)

    def ask(self, prompt):
        self.out.append(prompt)
        if not self.answers:
            raise EOFError          # as input() does when the terminal has nothing more
        a = self.answers.pop(0)
        if a is KeyboardInterrupt:
            raise KeyboardInterrupt  # Ctrl-C at this prompt
        if a == "<admin>":
            pems = re.findall(r"-----BEGIN PUBLIC KEY-----.*?-----END PUBLIC KEY-----\n", self.text(), re.S)
            return self.exchange.website(pems[-1], self.admin_name, self.admin_scopes, self.admin_lock)
        if a == "<registered, not typed>":   # the owner registers it on the website, then types another id
            pems = re.findall(r"-----BEGIN PUBLIC KEY-----.*?-----END PUBLIC KEY-----\n", self.text(), re.S)
            self.exchange.website(pems[-1], self.admin_name, self.admin_scopes, self.admin_lock)
            return self.answers.pop(0)
        return a

    def sleep(self, seconds):
        self.pauses.append(seconds)

    def now(self):
        self.t += 1
        return self.t

    def chown(self, path, user, group):
        self.chowns.append((os.path.basename(path), user, group))

    def user_exists(self, name):
        return name in self.users

    def request(self, method, path, headers, body):
        return self.exchange(method, path, headers, body)

    def restart_engine(self):
        self.restarts += 1

    def text(self):
        return "\n".join(self.out)


def server(tmp, *, data_key=True, subaccount=None):
    etc = tmp / "etc-kt"
    etc.mkdir(parents=True)
    if data_key:
        (etc / "env").write_text(f"KALSHI_PROD_KEY_ID={DATA_KID}\nKALSHI_PROD_PRIVATE_KEY_FILE=/etc/kt/kalshi.key\n")
    if subaccount is not None:
        (etc / "local.toml").write_text(f"[account]\nsubaccount = {subaccount}\n")
    return etc


def mode(path):
    return oct(os.stat(path).st_mode & 0o777)


def no_secret(world, tmp=None):
    """No private key on the terminal or in any request; on disk only in the two files meant to hold one."""
    text = world.text()
    assert "PRIVATE KEY" not in text and "BEGIN OPENSSH" not in text, "a private key reached the terminal"
    assert "PRIVATE KEY" not in json.dumps(world.exchange.calls), "a private key was sent"
    if tmp is not None:
        for f in pathlib.Path(tmp).rglob("*"):
            if f.is_file() and b"PRIVATE KEY" in f.read_bytes():
                assert f.name in ("kalshi-exec.key", "pending.key"), f


def blocked(world):
    """The steps left for the owner, as printed at the end ([] when none)."""
    text = world.text()
    if "BLOCKED until you do this" not in text:
        return []
    return [line.strip()[2:] for line in text.split("BLOCKED until you do this", 1)[1].splitlines()[1:]
            if line.strip().startswith("- ")]


# ------------------------------------------------------------------------------------------------ the rules of use
def test_it_takes_no_argument_and_needs_root_and_a_terminal(tmp_path):
    etc = server(tmp_path)
    ex = FakeKalshi()
    for argv in ([], ["register", "--key", "abc"], ["new", "x"], ["--help"], ["delete"]):
        w = FakeWorld(tmp_path, ex)
        assert kx.main(argv, w) == 2 and "usage" in w.text()
    w = FakeWorld(tmp_path, ex, root=False)
    assert kx.main(["status"], w) == 2 and "sudo" in w.text()
    for cmd in ("new", "install", "register", "revoke", "remove"):
        w = FakeWorld(tmp_path, ex, tty=False)
        assert kx.main([cmd], w) == 2 and "terminal" in w.text()
    assert kx.main(["status"], FakeWorld(tmp_path, ex, tty=False)) == 0       # status reads only public facts
    assert not (etc / "exec").exists() and ex.calls == []


@needs_crypto
def test_new_keeps_the_private_half_here_for_the_engine_user_only_and_prints_only_the_public_half(tmp_path):
    etc = server(tmp_path)
    w = FakeWorld(tmp_path, FakeKalshi())
    assert kx.main(["new"], w) == 0
    d = etc / "exec"
    assert mode(d) == "0o750" and mode(d / "pending.key") == "0o600" and mode(d / "pending.pub") == "0o640"
    assert ("pending.key", "kt", "kt") in w.chowns and ("exec", "root", "kt") in w.chowns
    assert "BEGIN PUBLIC KEY" in w.text() and "write::trade" in w.text()
    no_secret(w)
    first = (d / "pending.key").read_bytes()
    w2 = FakeWorld(tmp_path, FakeKalshi())
    assert kx.main(["new"], w2) == 0 and (d / "pending.key").read_bytes() == first    # shown again, never replaced
    assert "still waiting" in w2.text() and (d / "pending.pub").read_text() in w2.text()
    assert w.exchange.calls == [] and w2.exchange.calls == []                           # `new` contacts nobody


@needs_crypto
def test_install_binds_the_key_id_the_owner_types_and_nothing_else(tmp_path):
    etc = server(tmp_path)
    ex = FakeKalshi()
    assert kx.main(["install"], FakeWorld(tmp_path, ex, ["x"])) == 2                    # nothing made yet
    kx.main(["new"], FakeWorld(tmp_path, ex))
    for bad in ("not an id!", "short", DATA_KID):
        w = FakeWorld(tmp_path, ex, [bad, "INSTALL"])
        assert kx.main(["install"], w) == 2 and not (etc / "exec" / "env").exists()
    w = FakeWorld(tmp_path, ex, ["exec-key-12345678", "no"])
    assert kx.main(["install"], w) == 2 and "stopped at your word" in w.text() and not (etc / "exec" / "env").exists()
    w = FakeWorld(tmp_path, ex, ["exec-key-12345678", "INSTALL"])
    assert kx.main(["install"], w) == 0
    d = etc / "exec"
    assert (d / "env").read_text() == f"KALSHI_PROD_EXEC_KEY_ID=exec-key-12345678\nKALSHI_PROD_EXEC_PRIVATE_KEY_FILE={d / 'kalshi-exec.key'}\n"
    assert mode(d / "env") == "0o640" and mode(d / "kalshi-exec.key") == "0o600" and not (d / "pending.key").exists()
    assert ("env.new", "root", "kt") in w.chowns and w.restarts == 1 and "--key execution" in w.text()   # owned before it is renamed into place
    rec = json.loads((d / "installed.json").read_text())
    assert rec["registered_via"] == "website" and "exec-key-12345678" not in json.dumps(rec)
    no_secret(w)
    assert kx.main(["new"], FakeWorld(tmp_path, ex)) == 2                               # never over an installed key
    assert kx.main(["install"], FakeWorld(tmp_path, ex, ["exec-key-99999999", "INSTALL"])) == 2
    assert ex.calls == []


@needs_crypto
def test_after_the_sender_migration_the_private_key_is_root_s_alone_and_its_settings_are_the_sender_s(tmp_path):
    """With the user kt-exec (deploy/admin/kt-exec-migrate), the key tool writes the private half root:root 0600 (systemd
    hands it to the sender's unit alone) and its settings root:kt-exec 0640; the engine's user kt is given neither."""
    etc = server(tmp_path)
    ex = FakeKalshi()
    w = FakeWorld(tmp_path, ex)
    w.users.add("kt-exec")
    assert kx.main(["new"], w) == 0
    assert ("pending.key", "root", "root") in w.chowns and ("pending.pub", "root", "kt-exec") in w.chowns
    assert ("exec", "root", "kt-exec") in w.chowns and not any(u == "kt" or g == "kt" for _, u, g in w.chowns)
    w = FakeWorld(tmp_path, ex, ["exec-key-12345678", "INSTALL"])
    w.users.add("kt-exec")
    assert kx.main(["install"], w) == 0
    assert ("env.new", "root", "kt-exec") in w.chowns and ("installed.json.new", "root", "kt-exec") in w.chowns
    assert not any(u == "kt" or g == "kt" for _, u, g in w.chowns)
    assert mode(etc / "exec" / "kalshi-exec.key") == "0o600"
    no_secret(w)


# ------------------------------------------------------------------------------------------------ register through the API
@needs_crypto
def test_register_sends_one_signed_request_for_exactly_read_and_trade_then_verifies_and_deletes_the_temporary_key(tmp_path):
    etc = server(tmp_path, subaccount=0)
    ex = FakeKalshi()
    w = FakeWorld(tmp_path, ex, ["<admin>", "REGISTER"])
    assert kx.main(["register"], w) == 0, w.text()
    posts = [b for m, p, b in ex.calls if m == "POST"]
    assert len(posts) == 1 and set(posts[0]) == {"name", "public_key", "scopes", "subaccount"}
    assert posts[0]["scopes"] == ["read", "write::trade"] and posts[0]["subaccount"] == 0
    assert posts[0]["public_key"] == ex.keys[[k for k in ex.keys if ex.keys[k]["name"] == posts[0]["name"]][0]]["pub"]
    assert [m for m, _, _ in ex.calls] == ["GET", "POST", "GET", "DELETE"]               # list, the write, verify, the admin key's own deletion
    assert not any(k["name"] == kx.ADMIN_NAME for k in ex.keys.values())                 # the temporary key is gone at the exchange
    new_id = [i for i, k in ex.keys.items() if k["name"] == posts[0]["name"]][0]
    admin_id = ex.deleted()[0]
    assert admin_id not in (new_id, DATA_KID) and ex.calls[-1][1].endswith("/" + admin_id)   # it deletes itself, nothing else
    d = etc / "exec"
    assert f"KALSHI_PROD_EXEC_KEY_ID={new_id}\n" in (d / "env").read_text() and mode(d / "kalshi-exec.key") == "0o600"
    assert json.loads((d / "installed.json").read_text())["subaccount_lock_reported"] == 0
    assert blocked(w) == [] and "Nothing is left to do on the website." in w.text()
    no_secret(w, tmp_path)


@needs_crypto
def test_register_refuses_before_any_write_when_the_temporary_key_is_not_an_administrator_of_this_account(tmp_path):
    server(tmp_path)
    ex = FakeKalshi()
    w = FakeWorld(tmp_path, ex, ["<admin>", "REGISTER"], admin_scopes=("read",))
    assert kx.main(["register"], w) == 2 and "needs full access (write)" in w.text()
    assert ex.count("POST") == 0 and ex.count("DELETE") == 1                             # it still tries to delete itself, once
    assert ex.named(kx.ADMIN_NAME) and len(blocked(w)) == 1 and "if it is still listed" in blocked(w)[0]   # read-only: it cannot
    other = FakeKalshi(data_key=False)                                                   # registered on another login
    w = FakeWorld(tmp_path, other, ["<admin>", "REGISTER"])
    assert kx.main(["register"], w) == 2 and "another Kalshi login" in w.text()
    assert other.count("POST") == 0 and other.keys == {} and blocked(w) == []
    assert not (tmp_path / "etc-kt" / "exec" / "env").exists()


@needs_crypto
def test_the_owner_can_stop_before_the_one_write_and_the_temporary_key_is_still_deleted(tmp_path):
    server(tmp_path)
    ex = FakeKalshi()
    w = FakeWorld(tmp_path, ex, ["<admin>", "register"])                                 # not the exact word
    assert kx.main(["register"], w) == 2 and ex.count("POST") == 0 and ex.count("DELETE") == 1
    assert list(ex.keys) == [DATA_KID]


@pytest.mark.parametrize("fault, installed", [("after", True), ("before", False)])
@needs_crypto
def test_an_uncertain_answer_is_never_sent_again_and_the_list_decides(tmp_path, fault, installed):
    etc = server(tmp_path)
    ex = FakeKalshi()
    ex.post_fault = fault
    w = FakeWorld(tmp_path, ex, ["<admin>", "REGISTER"])
    assert kx.main(["register"], w) == (0 if installed else 2)
    assert ex.count("POST") == 1 and "NOT sent again" in w.text()
    assert (etc / "exec" / "env").exists() is installed
    assert ex.count("DELETE") == 1                                                       # the temporary key's own, nothing else
    if installed:                                                                        # found by its unique name at once
        assert ex.count("GET") == 2 and w.pauses == [] and blocked(w) == []
    else:                                                                                # not made: three reads, a pause apart
        assert ex.count("GET") == 1 + kx.SETTLE_READS and w.pauses == [kx.SETTLE_PAUSE] * (kx.SETTLE_READS - 1)
        assert not (etc / "exec" / "pending.key").exists()                               # whatever it made is useless
        assert len(blocked(w)) == 1 and "kt-execution-" in blocked(w)[0] and "If the website lists" in blocked(w)[0]
    no_secret(w, tmp_path)


@pytest.mark.parametrize("lag, installed", [(1, True), (kx.SETTLE_READS - 1, True), (kx.SETTLE_READS, False)])
@needs_crypto
def test_a_key_list_that_lags_behind_the_write_is_read_again_a_few_times_and_never_written_again(tmp_path, lag, installed):
    etc = server(tmp_path, subaccount=0)
    ex = FakeKalshi(list_lag=lag)
    w = FakeWorld(tmp_path, ex, ["<admin>", "REGISTER"])
    assert kx.main(["register"], w) == (0 if installed else 2), w.text()
    assert ex.count("POST") == 1 and (etc / "exec" / "env").exists() is installed
    reads = min(lag + 1, kx.SETTLE_READS)
    assert ex.count("GET") == 1 + reads and w.pauses == [kx.SETTLE_PAUSE] * (reads - 1)
    if not installed:
        made = ex.named("kt-execution-")
        assert len(made) == 1 and not (etc / "exec" / "pending.key").exists()           # made, never installed, useless
        assert "the key list shows 0 keys with that id" in w.text() and made[0] not in ex.deleted()
        assert len(blocked(w)) == 1 and ex.keys[made[0]]["name"] in blocked(w)[0]


@pytest.mark.parametrize("status", [500, 503, 429])
@needs_crypto
def test_a_key_list_that_cannot_be_read_after_the_write_installs_nothing_and_says_what_may_be_left(tmp_path, status):
    etc = server(tmp_path)
    ex = FakeKalshi()
    w = FakeWorld(tmp_path, ex, ["<admin>", "REGISTER"])
    real = ex._answer

    def answer(method, path, headers, body):     # the list read after the write fails
        if method == "GET" and ex.count("POST"):
            return status, b'{"error":{"code":"made_up"}}'
        return real(method, path, headers, body)
    ex._answer = answer
    assert kx.main(["register"], w) == 2 and f"HTTP {status}" in w.text()
    assert ex.count("POST") == 1 and ex.count("GET") == 2                                # one failed read: nothing more is sent
    assert not (etc / "exec" / "env").exists() and not (etc / "exec" / "pending.key").exists()
    assert len(blocked(w)) == 1 and "kt-execution-" in blocked(w)[0]
    no_secret(w, tmp_path)


@pytest.mark.parametrize("status", [400, 403, 409])
@needs_crypto
def test_a_refusal_by_the_exchange_installs_nothing(tmp_path, status):
    etc = server(tmp_path)
    ex = FakeKalshi()
    ex.post_fault = status
    w = FakeWorld(tmp_path, ex, ["<admin>", "REGISTER"])
    assert kx.main(["register"], w) == 2 and f"HTTP {status}" in w.text() and ex.count("POST") == 1
    assert not (etc / "exec" / "env").exists() and (etc / "exec" / "pending.key").exists()      # kept for another attempt


@pytest.mark.parametrize("grant", [["read", "write"], ["read"], ["read", "write::trade", "write::transfer"]])
@needs_crypto
def test_a_key_the_exchange_reports_with_other_scopes_is_not_installed_and_its_private_half_is_destroyed(tmp_path, grant):
    etc = server(tmp_path)
    ex = FakeKalshi(grant=grant)
    w = FakeWorld(tmp_path, ex, ["<admin>", "REGISTER", "DELETE"])
    assert kx.main(["register"], w) == 2 and "NOT installed" in w.text() and f"scopes {grant!r}, not exactly" in w.text()
    d = etc / "exec"
    assert not (d / "env").exists() and not (d / "pending.key").exists() and not (d / "kalshi-exec.key").exists()
    assert ex.count("POST") == 1
    assert not ex.named("kt-execution-") and len(ex.deleted()) == 2 and blocked(w) == []    # deleted at the owner's word
    no_secret(w, tmp_path)


@needs_crypto
def test_a_lock_the_exchange_does_not_report_is_refused_not_recorded(tmp_path):
    """Was `..._is_recorded_as_such` (c4f1721): a key whose listing has no `subaccount` field was installed and the
    missing lock recorded. The documentation reads an absent lock as unrestricted, and a missing lock is not a lock to
    subaccount 0: such a key is now refused before it is installed."""
    etc = server(tmp_path, subaccount=0)
    ex = FakeKalshi(lock=ABSENT)
    w = FakeWorld(tmp_path, ex, ["<admin>", "REGISTER", "no"])
    assert kx.main(["register"], w) == 2 and "no subaccount lock (the field is absent" in w.text()
    assert not any((etc / "exec" / n).exists() for n in ("env", "kalshi-exec.key", "installed.json", "pending.key"))
    assert len(ex.named("kt-execution-")) == 1 and len(blocked(w)) == 1                     # left for the owner, useless


@pytest.mark.parametrize("delete", [True, False])
@pytest.mark.parametrize("fake, why", [
    (dict(grant=["read", "write"]), "scopes ['read', 'write'], not exactly"),
    (dict(lock=ABSENT), "no subaccount lock (the field is absent"),     # a missing lock is not a lock to subaccount 0
    (dict(lock=None), "no subaccount lock (null: unrestricted"),
    (dict(lock=3), "a lock 3, not 0"),
    (dict(lock="0"), "a lock '0', not 0"),
    (dict(lock=False), "a lock False, not 0"),
    (dict(key_type="rsa"), "key type 'rsa', not ed25519"),
    (dict(name="kt-execution"), "the name 'kt-execution', not kt-execution-"),
])
@needs_crypto
def test_a_key_the_exchange_reports_otherwise_is_not_installed_and_is_deleted_only_at_the_owners_word(tmp_path, fake, why, delete):
    etc = server(tmp_path, subaccount=0)
    ex = FakeKalshi(**fake)
    w = FakeWorld(tmp_path, ex, ["<admin>", "REGISTER", "DELETE" if delete else "no"])
    assert kx.main(["register"], w) == 2 and "NOT installed" in w.text() and why in w.text(), w.text()
    d = etc / "exec"
    assert not any((d / n).exists() for n in ("env", "pending.key", "pending.pub", "kalshi-exec.key", "installed.json"))
    assert ex.count("POST") == 1
    made = [c for c in ex.calls if c[0] == "POST"][0]                                    # the one write
    new = [i for i, k in ex.keys.items() if k["pub"] == made[2]["public_key"]]
    if delete:                                                                           # deleted at Kalshi: this run made it
        assert new == [] and len(ex.deleted()) == 2 and blocked(w) == []
    else:                                                                                # left: useless, and named for the owner
        assert len(new) == 1 and len(ex.deleted()) == 1 and len(blocked(w)) == 1 and new[0] in blocked(w)[0]
    assert DATA_KID in ex.keys
    no_secret(w, tmp_path)


def test_the_lock_is_required_as_an_explicit_whole_number_equal_to_the_configured_subaccount():
    entry = dict(api_key_id="exec-key-12345678", name="kt-execution-x", scopes=["write::trade", "read"], key_type="ed25519")
    assert kx._check_new(dict(entry, subaccount=0), 0, "kt-execution-x") == ""
    assert kx._check_new(dict(entry, subaccount=5), 5, "kt-execution-x") == ""
    for lock in (ABSENT, None, 1, "0", 0.0, True, False, -1, 64, [0]):
        e = dict(entry) if lock is ABSENT else dict(entry, subaccount=lock)
        assert "lock" in kx._check_new(e, 0, "kt-execution-x"), lock
    assert "absent" in kx._check_new(dict(entry), 0, "kt-execution-x")
    assert "null" in kx._check_new(dict(entry, subaccount=None), 0, "kt-execution-x")


# ------------------------------------------------------------------------------------------------ revoke and remove
@needs_crypto
def test_revoke_deletes_the_installed_key_at_kalshi_and_here(tmp_path):
    etc = server(tmp_path)
    ex = FakeKalshi()
    assert kx.main(["register"], FakeWorld(tmp_path, ex, ["<admin>", "REGISTER"])) == 0
    exec_id = [i for i, k in ex.keys.items() if k["name"].startswith("kt-execution-")][0]
    w = FakeWorld(tmp_path, ex, ["<admin>", "REVOKE"])
    assert kx.main(["revoke"], w) == 0, w.text()
    assert exec_id not in ex.keys and list(ex.keys) == [DATA_KID]                         # the data key is untouched
    assert not any((etc / "exec" / n).exists() for n in ("env", "kalshi-exec.key", "installed.json"))
    assert blocked(w) == [] and "Nothing is left to do on the website." in w.text()
    no_secret(w, tmp_path)


def installed_exec(tmp_path, ex, name="kt-execution-20270101T0000Z-ab12", scopes=("read", "write::trade")):
    """An execution key as `register` leaves it: at the (fake) exchange and installed here."""
    etc = server(tmp_path)
    kid = ex.add("exec-key-12345678", name, scopes, 0)
    d = etc / "exec"
    d.mkdir()
    (d / "env").write_text(f"KALSHI_PROD_EXEC_KEY_ID={kid}\nKALSHI_PROD_EXEC_PRIVATE_KEY_FILE={d / 'kalshi-exec.key'}\n")
    (d / "kalshi-exec.key").write_text("a stand-in for the private key file\n")
    (d / "installed.json").write_text("{}")
    return etc, kid


@pytest.mark.parametrize("fault, gone", [("after", True), ("before", False), (500, False), (404, False)])
@needs_crypto
def test_an_uncertain_deletion_is_never_sent_again_and_the_list_confirms_it_or_the_owner_is_told(tmp_path, fault, gone):
    ex = FakeKalshi()
    etc, kid = installed_exec(tmp_path, ex)
    ex.delete_faults[kid] = fault
    w = FakeWorld(tmp_path, ex, ["<admin>", "REVOKE"])
    kx.main(["revoke"], w)
    assert ex.deleted().count(kid) == 1 and "NOT sent again" in w.text()                 # one DELETE, then reads only
    assert (kid not in ex.keys) is gone
    assert not (etc / "exec" / "env").exists() and not (etc / "exec" / "kalshi-exec.key").exists()   # removed here either way
    if gone:
        assert "no longer in the key list: deleted" in w.text() and blocked(w) == []
    else:
        assert "it was NOT deleted" in w.text() and w.pauses == [kx.SETTLE_PAUSE] * (kx.SETTLE_READS - 1)
        assert len(blocked(w)) == 1 and kid in blocked(w)[0] and "kt-exec-key remove" in blocked(w)[0]


@pytest.mark.parametrize("name, scopes", [
    ("research-collector", ["read"]),                    # a research key
    ("kt-data", ["read"]),                               # a data key under another id
    ("my-bot", ["read", "write::trade"]),                # the right scopes, but not made for this engine
    ("kt-execution-old", ["read", "write"]),             # this engine's name, with more than it may have
    ("kt-executionX", ["read", "write::trade"]),
])
@needs_crypto
def test_revoke_never_deletes_a_key_not_made_for_this_engines_execution_role(tmp_path, name, scopes):
    ex = FakeKalshi()
    server(tmp_path)
    other = ex.add("other-key-0000001", name, scopes)
    w = FakeWorld(tmp_path, ex, [other, "<admin>", "REVOKE"])
    assert kx.main(["revoke"], w) == 2 and "nothing was deleted" in w.text()
    assert other in ex.keys and other not in ex.deleted() and DATA_KID in ex.keys
    assert len(ex.deleted()) == 1 and ex.deleted()[0] not in (other, DATA_KID)          # the temporary key's own, only
    assert not ex.named(kx.ADMIN_NAME) and blocked(w) == []


@needs_crypto
def test_revoke_refuses_the_data_keys_id_before_any_request(tmp_path):
    ex = FakeKalshi()
    server(tmp_path)
    w = FakeWorld(tmp_path, ex, [DATA_KID])
    assert kx.main(["revoke"], w) == 2 and "data key" in w.text() and ex.calls == []


# ------------------------------------------------------------------------------------------------ the temporary key
@needs_crypto
def test_an_id_the_owner_types_is_never_deleted_unless_this_process_has_proven_it_is_its_own_key(tmp_path):
    server(tmp_path)
    ex = FakeKalshi()
    research = ex.add("research-key-0001", "research-collector", ["read", "write"])
    for typed in (research, "exec-key-99999999"):                  # an unrelated key, or a mistyped id
        w = FakeWorld(tmp_path, ex, ["<registered, not typed>", typed, "REGISTER"])
        assert kx.main(["register"], w) == 2 and "HTTP 401" in w.text()
        assert ex.count("DELETE") == 0 and ex.count("POST") == 0 and research in ex.keys
        assert len(blocked(w)) == 1 and blocked(w)[0].startswith(f"If you registered {kx.ADMIN_NAME}")
        no_secret(w, tmp_path)


@pytest.mark.parametrize("kw, why", [
    (dict(admin_name="temp"), "not kt-admin-temporary"),
    (dict(admin_lock=0), "locked to a subaccount"),
])
@needs_crypto
def test_the_temporary_key_must_be_the_named_unrestricted_administrator_and_then_deletes_itself(tmp_path, kw, why):
    server(tmp_path)
    ex = FakeKalshi()
    w = FakeWorld(tmp_path, ex, ["<admin>", "REGISTER"], **kw)
    assert kx.main(["register"], w) == 2 and why in w.text()
    assert ex.count("POST") == 0 and len(ex.deleted()) == 1 and list(ex.keys) == [DATA_KID]   # proven, so it deletes itself
    assert blocked(w) == []


@pytest.mark.parametrize("how", ["refused", "timeout", 500])
@needs_crypto
def test_a_temporary_key_that_cannot_confirm_its_own_deletion_leaves_a_blocking_step(tmp_path, how):
    from kalshi_trading import keyscope
    etc = server(tmp_path, subaccount=0)
    ex = FakeKalshi()
    if how == "refused":
        ex.self_delete = False
    else:
        ex.delete_faults["*"] = "before" if how == "timeout" else how
    w = FakeWorld(tmp_path, ex, ["<admin>", "REGISTER"])
    assert kx.main(["register"], w) == 0                                                 # installed; the clean-up is not
    admin = ex.named(kx.ADMIN_NAME)
    assert len(admin) == 1 and ex.deleted() == admin                                     # one try, never again
    assert len(blocked(w)) == 1 and admin[0] in blocked(w)[0] and "Nothing is left" not in w.text()
    exec_id = ex.named("kt-execution-")[0]
    with pytest.raises(keyscope.KeyScopeError, match="clean-up is not confirmed"):     # and the engine refuses the key until it is
        keyscope.verify_pair(ex.listing(), data_key_id=DATA_KID, exec_key_id=exec_id, subaccount=0)
    del ex.keys[admin[0]]                                                                # the owner deletes it on the website
    rec = keyscope.verify_pair(ex.listing(), data_key_id=DATA_KID, exec_key_id=exec_id, subaccount=0)
    assert rec["key_subaccount_lock"] == 0 and rec["key_scopes"] == ["read", "write::trade"]


# ------------------------------------------------------------------------------------------------ stopped part-way
def _step(world):
    return "; ".join(blocked(world))


@pytest.mark.parametrize("stop, made, sent, step", [
    ("admin prompt", False, 0, "If you registered kt-admin-temporary"),
    ("register prompt", False, 0, None),
    ("POST before", False, 1, "If the website lists a key named kt-execution-"),
    ("POST after", True, 1, "If the website lists a key named kt-execution-"),
    ("settle read", True, 1, "If the website lists a key named kt-execution-"),
    ("delete prompt", True, 1, "Delete the key named kt-execution-"),
])
@needs_crypto
def test_a_register_stopped_at_any_point_says_exactly_what_may_be_left_and_installs_nothing(tmp_path, stop, made, sent, step):
    etc = server(tmp_path, subaccount=0)
    ex = FakeKalshi(lock=None if stop == "delete prompt" else ECHO)
    answers = {"admin prompt": [KeyboardInterrupt], "register prompt": ["<admin>", KeyboardInterrupt],
               "delete prompt": ["<admin>", "REGISTER", KeyboardInterrupt]}.get(stop, ["<admin>", "REGISTER"])
    if stop.startswith("POST"):
        ex.interrupt = ("POST", stop.split()[1])
    if stop == "settle read":
        real = ex._answer

        def answer(method, path, headers, body):        # Ctrl-C while the list is read after the write
            if method == "GET" and ex.count("POST"):
                raise KeyboardInterrupt
            return real(method, path, headers, body)
        ex._answer = answer
    w = FakeWorld(tmp_path, ex, answers)
    assert kx.main(["register"], w) == 2 and "stopped by you." in w.text()
    d = etc / "exec"
    assert not (d / "env").exists() and not (d / "kalshi-exec.key").exists() and not (d / "installed.json").exists()
    assert ex.count("POST") == sent and bool(ex.named("kt-execution-")) is made
    if sent:                                                                             # the write may have happened:
        assert not (d / "pending.key").exists() and not (d / "pending.pub").exists()    # its private half is destroyed
    else:
        assert (d / "pending.key").exists()                                              # nothing sent: kept for another try
    if stop == "admin prompt":
        assert ex.calls == [] and ex.deleted() == []
    else:
        assert len(ex.deleted()) == 1 and not ex.named(kx.ADMIN_NAME)                    # the temporary key still deletes itself
    if step is None:
        assert blocked(w) == [] and "Nothing is left to do on the website." in w.text()
    else:
        assert len(blocked(w)) == 1 and step in _step(w)
    no_secret(w, tmp_path)


@pytest.mark.parametrize("stop", ["revoke prompt", "DELETE before", "DELETE after"])
@needs_crypto
def test_a_revoke_stopped_part_way_sends_nothing_more_and_says_what_may_be_left(tmp_path, stop):
    ex = FakeKalshi()
    etc, kid = installed_exec(tmp_path, ex)
    answers = ["<admin>", KeyboardInterrupt] if stop == "revoke prompt" else ["<admin>", "REVOKE"]
    if stop.startswith("DELETE"):
        real = ex._answer

        def answer(method, path, headers, body):        # Ctrl-C while the execution key's DELETE is in flight
            if method == "DELETE" and path.endswith("/" + kid):
                if stop == "DELETE before":
                    raise KeyboardInterrupt
                real(method, path, headers, body)
                raise KeyboardInterrupt
            return real(method, path, headers, body)
        ex._answer = answer
    w = FakeWorld(tmp_path, ex, answers)
    assert kx.main(["revoke"], w) == 2 and "stopped by you." in w.text()
    assert ex.deleted().count(kid) == (0 if stop == "revoke prompt" else 1)
    assert (kid in ex.keys) is (stop != "DELETE after")
    assert not ex.named(kx.ADMIN_NAME)                                                   # the temporary key deleted itself
    assert (etc / "exec" / "env").exists()                                               # stopped: nothing removed here
    if stop == "revoke prompt":
        assert blocked(w) == []
    else:
        assert len(blocked(w)) == 1 and kid in blocked(w)[0] and "kt-exec-key remove" in blocked(w)[0]


@needs_crypto
def test_remove_deletes_only_this_servers_copy_and_says_how_to_revoke(tmp_path):
    etc = server(tmp_path)
    ex = FakeKalshi()
    kx.main(["new"], FakeWorld(tmp_path, ex))
    kx.main(["install"], FakeWorld(tmp_path, ex, ["exec-key-12345678", "INSTALL"]))
    assert kx.main(["remove"], FakeWorld(tmp_path, ex, ["no"])) == 2 and (etc / "exec" / "env").exists()
    w = FakeWorld(tmp_path, ex, ["REMOVE"])
    assert kx.main(["remove"], w) == 0 and not (etc / "exec" / "env").exists() and not (etc / "exec" / "kalshi-exec.key").exists()
    assert "exec-key-12345678" in w.text() and "website" in w.text() and ex.calls == [] and (etc / "env").exists()


# ------------------------------------------------------------------------------------------------ kept apart from the engine
def test_the_helper_is_apart_from_the_engine_and_agrees_with_it():
    from kalshi_trading import kalshi_client, keyscope
    tree = ast.parse(HELPER.read_text())
    imported = {a.name.split(".")[0] for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
    imported |= {n.module.split(".")[0] for n in ast.walk(tree) if isinstance(n, ast.ImportFrom) and n.module}
    assert "kalshi_trading" not in imported
    assert not [n for n in ast.walk(tree) if isinstance(n, ast.Attribute) and n.attr in ("environ", "getenv", "environb")]
    assert not [n for n in ast.walk(tree) if isinstance(n, ast.Name) and n.id in ("getpass",)]
    for path in (ROOT / "src").rglob("*.py"):                       # the engine knows the temporary key only by its name,
        text = path.read_text()                                     # to refuse while one is left on the account
        assert "kt_exec_key" not in text and "/kt-admin" not in text, path
        assert path.name == "keyscope.py" or "kt-admin" not in text, path
    assert kx.HOST == kalshi_client.HOSTS["prod"] and set(kx.EXEC_SCOPES) == set(keyscope.EXECUTION_SCOPES)
    # the helper's key-list read goes to the read host, its create and delete to the trading host (Kalshi, 24 December 2026)
    assert kx.READ_HOST == kalshi_client.READ_HOSTS["prod"] != kx.HOST
    assert (kx.host_for("GET"), kx.host_for("POST"), kx.host_for("DELETE")) == (kx.READ_HOST, kx.HOST, kx.HOST)
    with pytest.raises(ValueError):
        kx.host_for("PUT")
    assert kx.ADMIN_NAME == keyscope.ADMIN_NAME and kx.EXEC_NAME == keyscope.EXECUTION_NAME
    wrapper = (ROOT / "deploy" / "bin" / "kt-exec-key").read_text()
    assert "/usr/bin/env -i PATH=" in wrapper and "/usr/bin/python3 -I -B /usr/local/lib/kt-admin/kt_exec_key.py" in wrapper


@pytest.mark.skipif(not shutil.which("python3.12"), reason="no Python 3.12 here (the server's version)")
def test_the_helper_compiles_on_the_servers_python():
    RUN(["python3.12", "-I", "-c", "import ast,sys; ast.parse(open(sys.argv[1]).read(), feature_version=(3, 12))", str(HELPER)],
        check=True)
    RUN(["python3.12", "-I", "-B", "-c", "import sys; compile(open(sys.argv[1]).read(), sys.argv[1], 'exec')", str(HELPER)],
        check=True)
