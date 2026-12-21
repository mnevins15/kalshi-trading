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


class FakeKalshi:
    """The API-keys endpoints as documented: list, create (needs `write`), delete (needs `write`), signed requests."""

    def __init__(self, *, data_key=True, grant=None, lock_reported=True):
        self.keys, self.calls, self.grant, self.lock_reported = {}, [], grant, lock_reported
        self.post_fault = None          # "before": raise without creating; "after": create, then raise; or an HTTP status
        if data_key:
            self.keys[DATA_KID] = dict(name="kt-data", scopes=["read"], subaccount=None, pub=None)

    def website(self, public_pem, name, scopes=("read", "write")):
        kid = str(uuid.uuid4())
        self.keys[kid] = dict(name=name, scopes=list(scopes), subaccount=None, pub=public_pem)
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
        return {"api_keys": [dict(api_key_id=i, name=k["name"], scopes=k["scopes"],
                                  **({"subaccount": k["subaccount"]} if self.lock_reported else {})) for i, k in self.keys.items()]}

    def __call__(self, method, path, headers, body):
        self.calls.append((method, path, json.loads(body) if body else None))
        caller = self._verify(headers, method, path)
        if caller is None:
            return 401, b'{"error":{"code":"unauthorized"}}'
        if method == "GET" and path == "/trade-api/v2/api_keys":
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
            self.keys[kid] = dict(name=b["name"], scopes=list(self.grant or b.get("scopes") or ["read", "write"]),
                                  subaccount=b.get("subaccount"), pub=b["public_key"])
            if self.post_fault == "after":
                raise ConnectionResetError()
            return 201, json.dumps({"api_key_id": kid}).encode()
        if method == "DELETE" and path.startswith("/trade-api/v2/api_keys/"):
            target = path.rsplit("/", 1)[1]
            if target not in self.keys:
                return 404, b"{}"
            del self.keys[target]
            return 204, b""
        return 404, b"{}"

    def count(self, method, path=None):
        return sum(1 for m, p, _ in self.calls if m == method and (path is None or p == path))


class FakeWorld(kx.World):
    """The server, the terminal and the owner. `answers` are what the owner types, in order; "<admin>" means: register
    the temporary key's printed public key on the (fake) website, then type the id it shows."""

    def __init__(self, tmp, exchange, answers=(), *, root=True, tty=True, admin_scopes=("read", "write")):
        self.etc = str(tmp / "etc-kt")
        self.exchange, self.answers, self.root, self.tty = exchange, list(answers), root, tty
        self.admin_scopes, self.out, self.chowns, self.restarts, self.t = admin_scopes, [], [], 0, 1_900_000_000.0

    def is_root(self):
        return self.root

    def is_tty(self):
        return self.tty

    def say(self, text=""):
        self.out.append(text)

    def ask(self, prompt):
        self.out.append(prompt)
        a = self.answers.pop(0)
        if a == "<admin>":
            pems = re.findall(r"-----BEGIN PUBLIC KEY-----.*?-----END PUBLIC KEY-----\n", self.text(), re.S)
            return self.exchange.website(pems[-1], kx.ADMIN_NAME, self.admin_scopes)
        return a

    def now(self):
        self.t += 1
        return self.t

    def chown(self, path, user, group):
        self.chowns.append((os.path.basename(path), user, group))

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


def no_secret(world):
    text = world.text()
    assert "PRIVATE KEY" not in text and "BEGIN OPENSSH" not in text, "a private key reached the terminal"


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
    d = etc / "exec"
    assert f"KALSHI_PROD_EXEC_KEY_ID={new_id}\n" in (d / "env").read_text() and mode(d / "kalshi-exec.key") == "0o600"
    assert json.loads((d / "installed.json").read_text())["subaccount_lock_reported"] == 0
    no_secret(w)


@needs_crypto
def test_register_refuses_before_any_write_when_the_temporary_key_is_not_an_administrator_of_this_account(tmp_path):
    server(tmp_path)
    ex = FakeKalshi()
    w = FakeWorld(tmp_path, ex, ["<admin>", "REGISTER"], admin_scopes=("read",))
    assert kx.main(["register"], w) == 2 and "needs full access (write)" in w.text()
    assert ex.count("POST") == 0 and ex.count("DELETE") == 1                             # it still tries to delete itself
    other = FakeKalshi(data_key=False)                                                   # registered on another login
    w = FakeWorld(tmp_path, other, ["<admin>", "REGISTER"])
    assert kx.main(["register"], w) == 2 and "another Kalshi login" in w.text()
    assert other.count("POST") == 0 and other.keys == {}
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
    assert ex.count("DELETE") == 1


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
    w = FakeWorld(tmp_path, ex, ["<admin>", "REGISTER"])
    assert kx.main(["register"], w) == 2 and "NOT installed" in w.text()
    d = etc / "exec"
    assert not (d / "env").exists() and not (d / "pending.key").exists() and not (d / "kalshi-exec.key").exists()
    assert ex.count("POST") == 1


@needs_crypto
def test_a_lock_the_exchange_does_not_report_is_recorded_as_such(tmp_path):
    etc = server(tmp_path, subaccount=0)
    ex = FakeKalshi(lock_reported=False)
    assert kx.main(["register"], FakeWorld(tmp_path, ex, ["<admin>", "REGISTER"])) == 0
    assert json.loads((etc / "exec" / "installed.json").read_text())["subaccount_lock_reported"] is None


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
    no_secret(w)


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
    for path in (ROOT / "src").rglob("*.py"):
        assert "kt_exec_key" not in path.read_text() and "kt-admin" not in path.read_text(), path
    assert kx.HOST == kalshi_client.HOSTS["prod"] and set(kx.EXEC_SCOPES) == set(keyscope.EXECUTION_SCOPES)
    wrapper = (ROOT / "deploy" / "bin" / "kt-exec-key").read_text()
    assert "/usr/bin/env -i PATH=" in wrapper and "/usr/bin/python3 -I -B /usr/local/lib/kt-admin/kt_exec_key.py" in wrapper


@pytest.mark.skipif(not shutil.which("python3.12"), reason="no Python 3.12 here (the server's version)")
def test_the_helper_compiles_on_the_servers_python():
    subprocess.run(["python3.12", "-I", "-c", "import ast,sys; ast.parse(open(sys.argv[1]).read(), feature_version=(3, 12))", str(HELPER)],
                   check=True)
    subprocess.run(["python3.12", "-I", "-B", "-m", "py_compile", str(HELPER)], check=True)
