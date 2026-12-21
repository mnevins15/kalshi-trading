"""kt-exec-key: the owner's tool for the Kalshi EXECUTION key, the one key that may trade (exactly `read` and
`write::trade`). Installed by deploy/bootstrap.sh as /usr/local/lib/kt-admin/kt_exec_key.py and run, as root, only
through /usr/local/sbin/kt-exec-key (a clean environment, the system's own Python). docs/EXECUTION_KEY.md explains it.

    sudo kt-exec-key status     what is on this server: key ids, fingerprints, file modes (never a secret)
    sudo kt-exec-key new        make the execution keypair HERE and print its PUBLIC key, for the website's form
    sudo kt-exec-key install    after registering that public key on the website: type the Key ID it shows
    sudo kt-exec-key register   register it through the API instead, with exactly read + write::trade and the
                                configuration's subaccount lock (for when the website's form does not offer that)
    sudo kt-exec-key revoke     delete the installed execution key at Kalshi, then from this server
    sudo kt-exec-key remove     delete the execution key from this server only

It is NOT part of the engine. The engine never imports this file, never sees an administrative key, and cannot create,
change or delete a key: its client allows GETs and one POST, the order.

How secrets are kept:
  - The execution key's private half is made here and written once, to /etc/kt/exec/ (the engine's user only, 600).
    It is never shown, typed, copied or sent. Kalshi receives only the public half.
  - `register` and `revoke` need an administrative key (scope `write`: creating and deleting keys needs it). This tool
    makes a temporary one IN MEMORY: you register its public half on the website, it signs at most four requests
    (one list, the one write, one list to verify, and its own deletion), and it is gone when this process ends. Its
    private half is never written anywhere, never shown and never typed.
  - Nothing secret is taken from arguments (there are none), the environment (the wrapper clears it) or the terminal.
    What it prints is public: public keys, key ids, fingerprints, the exchange's HTTP status.
  - Each write is shown first and needs a typed word; it is sent once and never retried. An uncertain answer is
    settled by reading the key list once, never by sending again.

Written for the server's Python (Ubuntu 24.04: 3.12) and the distribution's python3-cryptography.
"""
from __future__ import annotations

import base64
import datetime
import grp
import hashlib
import http.client
import json
import os
import pwd
import re
import secrets
import ssl
import subprocess
import sys
import time
import tomllib

HOST = "external-api.kalshi.com"          # the engine's production host (kalshi_client.HOSTS["prod"]; a test keeps them equal)
KEYS_PATH = "/trade-api/v2/api_keys"
EXEC_SCOPES = ("read", "write::trade")     # exactly these (the engine's keyscope.EXECUTION_SCOPES; a test keeps them equal)
KEY_ID = re.compile(r"^[0-9A-Za-z-]{8,80}$")
ADMIN_NAME = "kt-admin-temporary"
MAX_BODY = 1 << 20

USAGE = """usage: sudo kt-exec-key status|new|install|register|revoke|remove
It takes no other argument: nothing secret is ever typed on a command line."""


class Refused(Exception):
    """Stop here. What was already done has been said."""


class World:
    """Everything outside this file. Tests replace it; nothing here is configurable from outside."""
    etc = "/etc/kt"

    def is_root(self) -> bool:
        return os.geteuid() == 0

    def is_tty(self) -> bool:
        return sys.stdin.isatty() and sys.stdout.isatty()

    def ask(self, prompt: str) -> str:
        return input(prompt)

    def say(self, text: str = "") -> None:
        print(text, flush=True)

    def now(self) -> float:
        return time.time()

    def chown(self, path: str, user: str, group: str) -> None:
        os.chown(path, pwd.getpwnam(user).pw_uid, grp.getgrnam(group).gr_gid)

    def request(self, method: str, path: str, headers: dict, body: bytes | None):
        """ONE HTTPS request: no retry, no redirect, no proxy."""
        conn = http.client.HTTPSConnection(HOST, 443, timeout=15, context=ssl.create_default_context())
        try:
            conn.request(method, path, body=body, headers=headers)
            r = conn.getresponse()
            return r.status, r.read(MAX_BODY)
        finally:
            conn.close()

    def restart_engine(self) -> None:
        """The engine service restarts disarmed, as after every start (and its unit cannot read /etc/kt/exec)."""
        subprocess.run(["systemctl", "try-restart", "kt.service"], check=False)


class Paths:
    def __init__(self, etc: str):
        self.etc = etc
        self.dir = os.path.join(etc, "exec")
        self.key = os.path.join(self.dir, "kalshi-exec.key")          # kt:kt 600, the installed private key
        self.env = os.path.join(self.dir, "env")                      # root:kt 640, read by the `kt` command
        self.record = os.path.join(self.dir, "installed.json")        # root:kt 640, public facts only
        self.pending = os.path.join(self.dir, "pending.key")          # kt:kt 600, made by `new`, not yet registered
        self.pending_pub = os.path.join(self.dir, "pending.pub")      # root:kt 640, its public half
        self.data_env = os.path.join(etc, "env")                      # the read-only DATA key's settings (kt-set-key)
        self.conf = os.path.join(etc, "local.toml")


# ---------------------------------------------------------------------------------------------------- keys and files
def _crypto():
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ed25519
    return serialization, ed25519


def new_key():
    """Ed25519: the documentation's recommended key type, and the website form's default."""
    return _crypto()[1].Ed25519PrivateKey.generate()


def public_pem(key) -> str:
    ser = _crypto()[0]
    return key.public_key().public_bytes(ser.Encoding.PEM, ser.PublicFormat.SubjectPublicKeyInfo).decode()


def public_fingerprint(key) -> str:
    ser = _crypto()[0]
    der = key.public_key().public_bytes(ser.Encoding.DER, ser.PublicFormat.SubjectPublicKeyInfo)
    return "sha256:" + hashlib.sha256(der).hexdigest()[:32]


def id_fingerprint(key_id: str) -> str:
    """As the engine records a key (its account binding and `kt status`)."""
    return hashlib.sha256(key_id.encode()).hexdigest()[:12]


def load_private(path: str):
    ser = _crypto()[0]
    with open(path, "rb") as fh:
        return ser.load_pem_private_key(fh.read(), password=None)


def write_new(world: World, path: str, data: bytes, mode: int, owner: tuple[str, str]) -> None:
    """Create a file that must not exist yet, with exactly `mode`, and hand it to `owner`."""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, mode)
    try:
        os.fchmod(fd, mode)
        view = memoryview(data)
        while view:
            view = view[os.write(fd, view):]
        os.fsync(fd)
    finally:
        os.close(fd)
    world.chown(path, *owner)


def replace(world: World, path: str, data: bytes, mode: int, owner: tuple[str, str]) -> None:
    tmp = path + ".new"
    if os.path.lexists(tmp):
        os.unlink(tmp)
    write_new(world, tmp, data, mode, owner)
    os.replace(tmp, path)


def ensure_dir(world: World, p: Paths) -> None:
    if not os.path.isdir(p.etc) or os.path.islink(p.etc):
        raise Refused(f"{p.etc} is missing: run deploy/bootstrap.sh first")
    if os.path.islink(p.dir):
        raise Refused(f"{p.dir} is a link; nothing was changed")
    if not os.path.isdir(p.dir):
        os.mkdir(p.dir, 0o750)
    os.chmod(p.dir, 0o750)
    world.chown(p.dir, "root", "kt")


def read_env(path: str) -> dict:
    out = {}
    if os.path.exists(path):
        with open(path) as fh:
            for line in fh:
                name, sep, value = line.strip().partition("=")
                if sep and name:
                    out[name] = value
    return out


def configured_subaccount(p: Paths) -> int:
    try:
        with open(p.conf, "rb") as fh:
            v = tomllib.load(fh).get("account", {}).get("subaccount", 0)
    except FileNotFoundError:
        return 0
    if not isinstance(v, int) or isinstance(v, bool) or not 0 <= v <= 63:
        raise Refused(f"[account] subaccount in {p.conf} must be a whole number from 0 to 63")
    return v


def data_key_id(p: Paths) -> str | None:
    return read_env(p.data_env).get("KALSHI_PROD_KEY_ID") or None


def confirm(world: World, word: str, what: str) -> None:
    if world.ask(f"Type {word} to {what}, anything else to stop: ").strip() != word:
        raise Refused(f"stopped at your word; {what} was not done")


def ask_key_id(world: World, prompt: str, *, not_equal: dict) -> str:
    kid = world.ask(prompt).strip()
    if not KEY_ID.match(kid):
        raise Refused("that does not look like a Key ID; nothing was changed")
    for name, other in not_equal.items():
        if other and kid == other:
            raise Refused(f"that is the {name}'s Key ID; nothing was changed")
    return kid


# ---------------------------------------------------------------------------------------------------- the exchange
class Admin:
    """A temporary administrative key that lives in this process's memory only."""

    def __init__(self, world: World):
        self.world, self.key, self.key_id, self.requests = world, new_key(), None, 0

    def _call(self, method: str, path: str, body: dict | None = None):
        ts = str(int(self.world.now() * 1000))
        sig = base64.b64encode(self.key.sign((ts + method + path).encode())).decode()
        headers = {"KALSHI-ACCESS-KEY": self.key_id, "KALSHI-ACCESS-TIMESTAMP": ts, "KALSHI-ACCESS-SIGNATURE": sig,
                   "Accept": "application/json"}
        raw = None
        if body is not None:
            raw = json.dumps(body, separators=(",", ":")).encode()
            headers["Content-Type"] = "application/json"
        self.requests += 1
        return self.world.request(method, path, headers, raw)

    def listing(self) -> list[dict]:
        try:
            status, data = self._call("GET", KEYS_PATH)
        except (OSError, http.client.HTTPException) as e:
            raise Refused(f"the key list could not be read ({type(e).__name__}); nothing more was sent") from e
        if status != 200:
            raise Refused(f"the key list could not be read (HTTP {status}{_why(data)}); nothing more was sent")
        try:
            keys = json.loads(data)["api_keys"]
            assert isinstance(keys, list) and all(isinstance(k, dict) for k in keys)
        except Exception as e:  # noqa: BLE001 - an unreadable list proves nothing
            raise Refused("the key list could not be parsed; nothing more was sent") from e
        return keys

    def delete_self(self) -> None:
        """Best effort, once. The private half dies with this process whatever happens."""
        if self.key_id is None:
            return
        try:
            status, data = self._call("DELETE", f"{KEYS_PATH}/{self.key_id}")
        except (OSError, http.client.HTTPException) as e:
            status, data = None, type(e).__name__.encode()
        if status in (200, 204):
            self.world.say(f"The temporary administrative key ({self.key_id}) is deleted at Kalshi.")
        else:
            self.world.say(f"!! The temporary administrative key could not delete itself ({status or data.decode()}). Delete the key "
                           f"named {ADMIN_NAME} (Key ID {self.key_id}) on the website's API keys page now. It is already "
                           "useless: its private half existed only in this process.")
        self.key = None


def _why(data: bytes) -> str:
    try:
        err = json.loads(data).get("error") or {}
        text = " ".join(str(err.get(k, "")) for k in ("code", "message")).strip()
    except Exception:  # noqa: BLE001
        text = ""
    return f": {text[:160]}" if text else ""


def start_admin(world: World, p: Paths, data_kid: str, *, refuse_ids: dict) -> tuple[Admin, list[dict]]:
    admin = Admin(world)
    world.say(f"""
A TEMPORARY ADMINISTRATIVE KEY was made in this process's memory. Its private half is never shown or saved.
On the Kalshi website, open your account's API keys page and choose "Create New API Key":
  - name it {ADMIN_NAME}
  - paste the public key below into the public key field (key type Ed25519)
  - if the form offers permissions, keep full access (read and write): creating or deleting a key needs it
It is deleted again at the end of this command, and is useless after it whatever happens.

{public_pem(admin.key)}""")
    try:
        admin.key_id = ask_key_id(world, "Key ID the website shows for it: ", not_equal=refuse_ids)
    except BaseException:
        world.say(f"If you registered {ADMIN_NAME} on the website, delete it there. It is useless already: its private "
                  "half existed only in this process.")
        raise
    try:
        keys = admin.listing()
        mine = [k for k in keys if k.get("api_key_id") == admin.key_id]
        scopes = mine[0].get("scopes") if len(mine) == 1 else None
        if not isinstance(scopes, list) or "write" not in scopes:
            raise Refused(f"the administrative key's scopes are {scopes!r}; creating or deleting a key needs full access (write)")
        if data_kid not in {k.get("api_key_id") for k in keys}:
            raise Refused("the account this key belongs to does not list the data key installed on this server: it was "
                          "registered on another Kalshi login. Nothing was sent")
    except BaseException:
        admin.delete_self()
        raise
    return admin, keys


# ---------------------------------------------------------------------------------------------------- the commands
def cmd_status(world: World, p: Paths) -> None:
    env = read_env(p.env)
    world.say(f"execution key folder: {p.dir} ({_mode(p.dir)})")
    if env.get("KALSHI_PROD_EXEC_KEY_ID"):
        kid = env["KALSHI_PROD_EXEC_KEY_ID"]
        world.say(f"installed: Key ID {kid} (fingerprint {id_fingerprint(kid)}), private key {_mode(p.key)}, settings {_mode(p.env)}")
        if os.path.exists(p.key):
            world.say(f"  public key fingerprint {public_fingerprint(load_private(p.key))}")
        if os.path.exists(p.record):
            with open(p.record) as fh:
                rec = json.load(fh)
            world.say("  " + ", ".join(f"{k}={rec[k]}" for k in sorted(rec)))
    else:
        world.say("installed: none")
    if os.path.exists(p.pending):
        world.say(f"waiting to be registered: a keypair made by `new` ({_mode(p.pending)}); its public key:\n")
        with open(p.pending_pub) as fh:
            world.say(fh.read())
    world.say("Whether Kalshi gives this key exactly read and write::trade is checked by the engine, from Kalshi's own "
              "list: kt prod read-check --key execution --ticker <market>")


def _mode(path: str) -> str:
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return "missing"
    try:
        owner, group = pwd.getpwuid(st.st_uid).pw_name, grp.getgrgid(st.st_gid).gr_name
    except KeyError:
        owner, group = str(st.st_uid), str(st.st_gid)
    return f"{oct(st.st_mode & 0o777)[2:]} {owner}:{group}"


def _make_pending(world: World, p: Paths):
    key = new_key()
    ser = _crypto()[0]
    pem = key.private_bytes(ser.Encoding.PEM, ser.PrivateFormat.PKCS8, ser.NoEncryption())
    for path in (p.pending, p.pending_pub):
        if os.path.lexists(path):
            os.unlink(path)
    write_new(world, p.pending, pem, 0o600, ("kt", "kt"))
    write_new(world, p.pending_pub, public_pem(key).encode(), 0o640, ("root", "kt"))
    return key


def _pending(p: Paths):
    if not os.path.exists(p.pending):
        return None
    key = load_private(p.pending)
    with open(p.pending_pub) as fh:
        if fh.read() != public_pem(key):
            raise Refused(f"{p.pending_pub} does not match {p.pending}; run `sudo kt-exec-key remove` and start again")
    return key


def _refuse_if_installed(p: Paths) -> None:
    if os.path.exists(p.key) or os.path.exists(p.env):
        raise Refused("an execution key is already installed (`sudo kt-exec-key status`). Remove or revoke it first; "
                      "nothing is ever overwritten")


def cmd_new(world: World, p: Paths) -> None:
    _refuse_if_installed(p)
    ensure_dir(world, p)
    key = _pending(p)
    if key is None:
        key = _make_pending(world, p)
        world.say("A new execution keypair was made on this server. Its private half stays here (readable by the engine's "
                  "user only) and is never shown.")
    else:
        world.say("A keypair made earlier is still waiting to be registered; here is its public key again.")
    world.say(f"""
On the Kalshi website, open your account's API keys page and choose "Create New API Key":
  - name it kt-execution
  - paste this public key into the public key field (key type Ed25519)
  - permissions: exactly "read" and "write::trade" (trading), nothing else. If the form does not let you choose
    exactly those, cancel and use `sudo kt-exec-key register` instead: the engine refuses any other set.

{public_pem(key)}
public key fingerprint {public_fingerprint(key)}
Then run: sudo kt-exec-key install""")


def _install(world: World, p: Paths, key_id: str, how: str, subaccount: int, lock) -> None:
    os.replace(p.pending, p.key)
    os.unlink(p.pending_pub)
    replace(world, p.env, (f"KALSHI_PROD_EXEC_KEY_ID={key_id}\nKALSHI_PROD_EXEC_PRIVATE_KEY_FILE={p.key}\n").encode(),
            0o640, ("root", "kt"))
    rec = dict(key_fingerprint=id_fingerprint(key_id), registered_via=how, requested_scopes="read write::trade",
               configured_subaccount=subaccount, subaccount_lock_reported=lock,
               installed_utc=datetime.datetime.fromtimestamp(world.now(), datetime.timezone.utc).strftime("%Y-%m-%dT%H:%MZ"))
    replace(world, p.record, json.dumps(rec, sort_keys=True).encode(), 0o640, ("root", "kt"))
    world.restart_engine()
    world.say(f"""
Installed: Key ID {key_id} (fingerprint {id_fingerprint(key_id)}) in {p.dir}, readable by the engine's user only.
The engine service cannot read that folder, and nothing uses the key until you run a Stage B command yourself.
Next, read-only: kt prod read-check --key execution --ticker <the unrelated market you chose>
It reads Kalshi's own list of this key's scopes and refuses anything but exactly read and write::trade.""")


def cmd_install(world: World, p: Paths) -> None:
    _refuse_if_installed(p)
    key = _pending(p)
    if key is None:
        raise Refused("no keypair is waiting: run `sudo kt-exec-key new` first")
    kid = ask_key_id(world, "Key ID the website shows for the public key you registered: ",
                     not_equal={"data key": data_key_id(p)})
    world.say(f"Key ID {kid} (fingerprint {id_fingerprint(kid)}) with public key {public_fingerprint(key)}")
    confirm(world, "INSTALL", "install it")
    _install(world, p, kid, "website", configured_subaccount(p), None)


def cmd_register(world: World, p: Paths) -> None:
    _refuse_if_installed(p)
    data_kid = data_key_id(p)
    if not data_kid:
        raise Refused("the read-only data key is not installed (sudo kt-set-key): it is how the account is recognised")
    sub = configured_subaccount(p)
    ensure_dir(world, p)
    key = _pending(p) or _make_pending(world, p)
    admin, keys = start_admin(world, p, data_kid, refuse_ids={"data key": data_kid})
    try:
        name = f"kt-execution-{datetime.datetime.fromtimestamp(world.now(), datetime.timezone.utc):%Y%m%dT%H%MZ}-{secrets.token_hex(2)}"
        if any(k.get("name") == name for k in keys):
            raise Refused("a key with this name already exists; run the command again")
        body = {"name": name, "public_key": public_pem(key), "scopes": list(EXEC_SCOPES), "subaccount": sub}
        world.say(f"""
ONE request will be sent, once:  POST {KEYS_PATH}
  name        {name}
  scopes      {', '.join(EXEC_SCOPES)}   (nothing else)
  subaccount  {sub}   (the key is locked to it)
  public key  {public_fingerprint(key)}   (the keypair made on this server)""")
        confirm(world, "REGISTER", "send it")
        new_id = _post_once(world, admin, body)
        entry = _settle(world, admin, name, new_id)
        problems = _check_new(entry, sub)
        if problems:
            os.unlink(p.pending)
            os.unlink(p.pending_pub)
            raise Refused(f"Kalshi made key {entry.get('api_key_id')} but reports {problems}. It was NOT installed, and its "
                          f"private half is deleted, so it is useless; delete the key named {name} on the website")
        _install(world, p, entry["api_key_id"], "api", sub, entry.get("subaccount"))
    finally:
        admin.delete_self()


def _post_once(world: World, admin: Admin, body: dict) -> str | None:
    """The one write. Returns the new key's id, or None when the answer is uncertain (the list then decides)."""
    try:
        status, data = admin._call("POST", KEYS_PATH, body)
    except (OSError, http.client.HTTPException) as e:
        world.say(f"No clear answer ({type(e).__name__}). It is NOT sent again; the key list is read once instead.")
        return None
    if status in (400, 401, 403, 404, 409, 422):
        raise Refused(f"Kalshi refused the registration (HTTP {status}{_why(data)}); no key was made")
    try:
        new_id = json.loads(data)["api_key_id"] if status in (200, 201) else None
    except Exception:  # noqa: BLE001
        new_id = None
    if not isinstance(new_id, str) or not KEY_ID.match(new_id):
        world.say(f"An unclear answer (HTTP {status}). It is NOT sent again; the key list is read once instead.")
        return None
    return new_id


def _settle(world: World, admin: Admin, name: str, new_id: str | None) -> dict:
    keys = admin.listing()
    if new_id is not None:
        found = [k for k in keys if k.get("api_key_id") == new_id]
    else:
        found = [k for k in keys if k.get("name") == name]
    if len(found) != 1:
        raise Refused(f"the key list shows {len(found)} keys {'with that id' if new_id else 'named ' + name}; nothing was "
                      f"installed. If a key named {name} appears on the website later, delete it")
    return found[0]


def _check_new(entry: dict, sub: int) -> str:
    out = []
    scopes = entry.get("scopes")
    if not isinstance(scopes, list) or sorted(scopes) != sorted(EXEC_SCOPES):
        out.append(f"scopes {scopes!r}, not exactly {list(EXEC_SCOPES)}")
    lock = entry.get("subaccount")
    if lock is not None and lock != sub:
        out.append(f"a lock to subaccount {lock!r}, not {sub}")
    return "; ".join(out)


def cmd_revoke(world: World, p: Paths) -> None:
    env = read_env(p.env)
    target = env.get("KALSHI_PROD_EXEC_KEY_ID") or ask_key_id(world, "Key ID of the execution key to delete at Kalshi: ",
                                                              not_equal={"data key": data_key_id(p)})
    data_kid = data_key_id(p)
    if not data_kid:
        raise Refused("the read-only data key is not installed (sudo kt-set-key): it is how the account is recognised")
    if target == data_kid:
        raise Refused("that is the data key's Key ID; this command deletes only the execution key")
    admin, keys = start_admin(world, p, data_kid, refuse_ids={"data key": data_kid, "execution key": target})
    try:
        if target not in {k.get("api_key_id") for k in keys}:
            world.say(f"Key {target} is not in the account's key list: there is nothing to delete at Kalshi.")
        else:
            world.say(f"ONE request will be sent, once:  DELETE {KEYS_PATH}/{target}")
            confirm(world, "REVOKE", "delete it at Kalshi")
            try:
                status, data = admin._call("DELETE", f"{KEYS_PATH}/{target}")
            except (OSError, http.client.HTTPException) as e:
                status, data = None, type(e).__name__.encode()
            if status in (200, 204):
                world.say(f"Key {target} is deleted at Kalshi.")
            else:
                world.say(f"!! Kalshi did not confirm the deletion ({status or data.decode()}{_why(data) if status else ''}). "
                          f"It is NOT sent again: look for Key ID {target} on the website's API keys page and delete it there.")
        _remove_local(world, p)
    finally:
        admin.delete_self()


def _remove_local(world: World, p: Paths) -> None:
    gone = []
    for path in (p.key, p.env, p.record, p.pending, p.pending_pub, p.env + ".new", p.record + ".new"):
        if os.path.lexists(path):
            os.unlink(path)
            gone.append(os.path.basename(path))
    world.restart_engine()
    world.say(f"Removed from this server: {', '.join(gone) or 'nothing (none was there)'}.")


def cmd_remove(world: World, p: Paths) -> None:
    kid = read_env(p.env).get("KALSHI_PROD_EXEC_KEY_ID")
    confirm(world, "REMOVE", "delete the execution key from this server")
    _remove_local(world, p)
    world.say("This server can no longer use it. It still exists at Kalshi until it is deleted there: on the website's "
              f"API keys page{f' (Key ID {kid})' if kid else ''}, or with `sudo kt-exec-key revoke` before removing.")


COMMANDS = {"status": cmd_status, "new": cmd_new, "install": cmd_install, "register": cmd_register,
            "revoke": cmd_revoke, "remove": cmd_remove}


def main(argv=None, world: World | None = None) -> int:
    world = world or World()
    argv = list(sys.argv[1:] if argv is None else argv)
    if len(argv) != 1 or argv[0] not in COMMANDS:
        world.say(USAGE)
        return 2
    if not world.is_root():
        world.say("kt-exec-key: run it with sudo")
        return 2
    if argv[0] != "status" and not world.is_tty():
        world.say("kt-exec-key: run it from a terminal, typed by you (it never reads from a pipe or a file)")
        return 2
    os.umask(0o077)
    try:
        COMMANDS[argv[0]](world, Paths(world.etc))
    except Refused as e:
        world.say(f"REFUSED: {e}")
        return 2
    except (KeyboardInterrupt, EOFError):
        world.say("\nstopped; nothing more was done")
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
