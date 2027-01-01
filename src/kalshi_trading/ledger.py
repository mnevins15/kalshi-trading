"""Transactional durable ledger (SQLite, WAL, synchronous=FULL).

Holds: intents with budget reservations, fills, settlements, single-use
authorizations, halt state, blocked signals, measurement opportunities and
an append-only journal.

Budget rule: every intent charges its full reservation (max purchase cost at
the economic limit + fee ceiling) against each of its budget scopes from the
moment it is journaled. The charge only ever shrinks to the *actual* cost
once the exchange confirms a terminal status. Nothing else (profit, netting,
settlement, a new process) gives budget back, and a scope's cap is immutable.
"""
from __future__ import annotations

import fcntl
import json
import os
import sqlite3
from decimal import Decimal

from .fees import PRECISION
from .money import ZERO, dec, floor_to

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta(k TEXT PRIMARY KEY, v TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS journal(id INTEGER PRIMARY KEY AUTOINCREMENT, ts INTEGER, kind TEXT, body TEXT);
CREATE TABLE IF NOT EXISTS budgets(scope TEXT PRIMARY KEY, cap TEXT NOT NULL, created_ts INTEGER);
CREATE TABLE IF NOT EXISTS intents(
  intent_id TEXT PRIMARY KEY, client_order_id TEXT UNIQUE NOT NULL,
  run_id TEXT, mode TEXT, env TEXT, account TEXT, model_pin TEXT,
  ticker TEXT, side TEXT, count TEXT, economic_limit TEXT, book_side TEXT, wire_price TEXT,
  max_cost TEXT, expected_fee TEXT, fee_ceiling TEXT, reserved TEXT, charged TEXT,
  status TEXT, decision_ts INTEGER, created_ts INTEGER, send_ts INTEGER, ack_ts INTEGER,
  exchange_ts INTEGER, terminal_ts INTEGER, order_id TEXT,
  filled_count TEXT DEFAULT '0', actual_cost TEXT DEFAULT '0', actual_fee TEXT DEFAULT '0',
  detail TEXT DEFAULT '');
CREATE TABLE IF NOT EXISTS charges(intent_id TEXT, scope TEXT, PRIMARY KEY(intent_id, scope));
CREATE TABLE IF NOT EXISTS fills(
  fill_id TEXT PRIMARY KEY, order_id TEXT, intent_id TEXT, ticker TEXT, side TEXT,
  count TEXT, price TEXT, fee TEXT, ts INTEGER, raw TEXT);
CREATE TABLE IF NOT EXISTS settlements(ticker TEXT PRIMARY KEY, result TEXT, payout TEXT, ts INTEGER, raw TEXT);
CREATE TABLE IF NOT EXISTS authorizations(
  run_id TEXT PRIMARY KEY, kind TEXT, preview_hash TEXT, account TEXT, env TEXT,
  expires_ts INTEGER, created_ts INTEGER, consumed_ts INTEGER, revoked_ts INTEGER, preview TEXT);
CREATE TABLE IF NOT EXISTS blocked(
  id INTEGER PRIMARY KEY AUTOINCREMENT, ts INTEGER, run_id TEXT, ticker TEXT, side TEXT,
  decision_ts INTEGER, reason TEXT, detail TEXT);
CREATE TABLE IF NOT EXISTS opportunities(
  ledger_kind TEXT, run_id TEXT, ticker TEXT, decision_ts INTEGER, side TEXT, intent_id TEXT, body TEXT,
  PRIMARY KEY(ledger_kind, run_id, ticker, decision_ts, side));
CREATE TABLE IF NOT EXISTS exposure(
  id INTEGER PRIMARY KEY AUTOINCREMENT, start_ts INTEGER, end_ts INTEGER, scope TEXT, note TEXT);
"""

# Statuses. Non-terminal ones keep the full reservation and block new orders.
RESERVED, SENT, ACKED, UNKNOWN = "RESERVED", "SENT", "ACKED", "UNKNOWN"
FILLED, PARTIAL, ZERO_FILL, REJECTED, UNSENT = "FILLED", "PARTIAL", "ZERO_FILL", "REJECTED", "UNSENT"
RESOLVED_ABSENT = "RESOLVED_ABSENT"      # closed by the owner on evidence from outside the order lists: nothing of it filled
NON_TERMINAL = (RESERVED, SENT, ACKED, UNKNOWN)
ACK_FILL = "ack_fill:"           # meta key + intent id: the filled count the order's own answer reported, if it reported one
ACK_REFUSED = "ack_refused:"     # meta key + intent id: the documented code its own answer refused it with, where the engine still halted
FEE_RATE = "fee_rate:"           # meta key + intent id: the rate of the fee rule it was placed under (`fees.FeeSchedule.rate`)
STATED_FILL = "stated_fill:"     # meta key + intent id: what the exchange's written statement to the owner says of the order (`resolution.py`)
ANSWER, STATEMENT = "its own answer", "Kalshi's written statement"      # the two things `answered` can go by
TERMINAL = (FILLED, PARTIAL, ZERO_FILL, REJECTED, UNSENT, RESOLVED_ABSENT)
RATE_STEP = Decimal("1e-12")     # a rate worked out from a stored fee is cut here: the division's own rounding never makes it too high

# What makes an SQLite file one of this engine's ledgers. Other SQLite files live in the same state folder (the
# spot-minute record), so a ledger is known by its tables and never by its name.
LEDGER_TABLES = frozenset(("meta", "journal", "budgets", "intents", "authorizations"))


class LedgerError(Exception):
    pass


class SingleWriterError(LedgerError):
    pass


class CapExceeded(LedgerError):
    def __init__(self, scope, cap, charged, wanted):
        super().__init__(f"cap exceeded on {scope}: charged {charged} + {wanted} > cap {cap}")
        self.scope, self.cap, self.charged, self.wanted = scope, cap, charged, wanted


class AuthorizationError(LedgerError):
    pass


def is_ledger(path: str) -> bool:
    """Whether the file holds a ledger's tables. READ-ONLY: nothing is created or changed in the file. A file that is
    not SQLite, or cannot be read, raises LedgerError: the caller decides what an unreadable file means."""
    try:
        db = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        try:
            names = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        finally:
            db.close()
    except sqlite3.Error as e:
        raise LedgerError(f"not readable as an SQLite file: {e}") from e
    return LEDGER_TABLES <= names


class Ledger:
    def __init__(self, path: str, *, writer: bool = False, readonly: bool = False, clock=None):
        if writer and readonly:
            raise LedgerError("writer and readonly are exclusive")
        self.path = str(path)
        self.is_writer = writer
        self.readonly = readonly
        self._clock = clock or (lambda: int(__import__("time").time() * 1000))
        self._lock_fh = None
        if writer:
            os.makedirs(os.path.dirname(os.path.abspath(self.path)), exist_ok=True)
            self._lock_fh = open(self.path + ".lock", "a+")
            try:
                fcntl.flock(self._lock_fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as e:
                self._lock_fh.close()
                self._lock_fh = None
                raise SingleWriterError(f"another writer holds {self.path}.lock") from e
        if readonly:
            if not os.path.exists(self.path):
                raise LedgerError(f"ledger not found: {self.path}")
            self.db = sqlite3.connect(f"file:{self.path}?mode=ro", uri=True, isolation_level=None)
        else:
            self.db = sqlite3.connect(self.path, isolation_level=None, timeout=5)
            self.db.execute("PRAGMA journal_mode=WAL")
            self.db.execute("PRAGMA synchronous=FULL")
            self.db.executescript(SCHEMA)
        self.db.row_factory = sqlite3.Row

    def now(self) -> int:
        return self._clock()

    def close(self):
        try:
            self.db.close()
        finally:
            if self._lock_fh:
                fcntl.flock(self._lock_fh, fcntl.LOCK_UN)
                self._lock_fh.close()
                self._lock_fh = None

    def tx(self) -> sqlite3.Connection:
        """`with ledger.tx() as db:`, one write, stored whole or not at all, whatever stops it.

        It is begun here, and the connection itself ends it: sqlite3's own `with` is one step of the library, which commits, or
        takes the write back after an error or a COMMIT that failed. A signal's handler runs between Python's steps and never
        inside one, so no signal can come between the write's last statement and its end. Written in Python (as this was,
        with `contextlib`), the end has such a place: a write left open there holds the file's write lock, every later write
        of the command is refused (its own disarming too), and what it reads on this connection is not what the file holds."""
        if self.db.in_transaction:
            raise sqlite3.OperationalError("a write is already open on this ledger; one is not started inside another")
        try:
            self.db.execute("BEGIN IMMEDIATE")
            return self.db
        except BaseException:
            if self.db.in_transaction:
                self.db.execute("ROLLBACK")
            raise

    # ---- meta / journal / halt -------------------------------------------------
    def get_meta(self, k, default=None):
        r = self.db.execute("SELECT v FROM meta WHERE k=?", (k,)).fetchone()
        return r["v"] if r else default

    def set_meta(self, k, v):
        with self.tx() as db:
            db.execute("INSERT INTO meta(k,v) VALUES(?,?) ON CONFLICT(k) DO UPDATE SET v=excluded.v", (k, str(v)))

    def note_acknowledged_fill(self, intent_id: str, filled) -> None:
        """The filled count the order's own answer reported (`engine.acknowledged_fill`), stored before the intent is
        marked ACKED. It never establishes a fill. It only keeps a smaller reading of the exchange's records from being
        final while those records are behind the answer (`acknowledged_fill`)."""
        self.set_meta(ACK_FILL + intent_id, filled)

    def acknowledged_fill(self, intent_id: str) -> Decimal | None:
        v = self.get_meta(ACK_FILL + intent_id)
        return None if v is None else dec(v)

    def note_refusal(self, intent_id: str, code: str) -> None:
        """The documented code (`finality.REFUSALS`) of a direct answer that refused the order, stored before the intent
        is marked UNKNOWN: the sender halts on it all the same, and the owner's recovery may close the order with it."""
        self.set_meta(ACK_REFUSED + intent_id, code)

    def refusal(self, intent_id: str) -> str | None:
        return self.get_meta(ACK_REFUSED + intent_id)

    def statement(self, intent_id: str) -> dict | None:
        v = self.get_meta(STATED_FILL + intent_id)
        return None if v is None else json.loads(v)

    def answered(self, intent_id: str) -> tuple[Decimal | None, str]:
        """The filled count the exchange gave of this order apart from its lists, and in what: its own direct answer to
        the order or, where that is not on record, its written statement to the owner. (None, "") without either."""
        told, stated = self.acknowledged_fill(intent_id), self.statement(intent_id)
        if told is not None:
            return told, ANSWER
        return (None, "") if stated is None else (dec(stated["filled"]), STATEMENT)

    def set_meta_dropping(self, k, v, drop: tuple[str, ...]):
        """`k` set to `v` and every key of `drop` removed, in one transaction (a new run's record, and the markers
        that belonged to the run before it)."""
        with self.tx() as db:
            db.execute("INSERT INTO meta(k,v) VALUES(?,?) ON CONFLICT(k) DO UPDATE SET v=excluded.v", (k, str(v)))
            for d in drop:
                db.execute("DELETE FROM meta WHERE k=?", (d,))

    def journal(self, kind: str, body: dict):
        self.db.execute("INSERT INTO journal(ts,kind,body) VALUES(?,?,?)",
                        (self.now(), kind, json.dumps(body, sort_keys=True, default=str)))

    def halt(self, reason: str):
        """Durable halt. First reason wins; later reasons are journaled."""
        with self.tx() as db:
            if not self.get_meta("halt"):
                db.execute("INSERT INTO meta(k,v) VALUES('halt',?) ON CONFLICT(k) DO UPDATE SET v=excluded.v", (reason,))
            self.journal("halt", {"reason": reason})

    def halted(self) -> str | None:
        return self.get_meta("halt") or None

    def clear_halt(self, by: str):
        if self.unresolved():
            raise LedgerError("cannot clear halt while intents are unresolved")
        with self.tx() as db:
            db.execute("DELETE FROM meta WHERE k='halt'")
            self.journal("halt_cleared", {"by": by})

    def rebind(self, new_binding: str, by: str) -> str:
        """Deliberate re-binding after a credential change. Revokes every outstanding authorization."""
        if not by.strip():
            raise LedgerError("rebind needs the owner's name")
        if self.unresolved():
            raise LedgerError("cannot rebind while intents are unresolved")
        old = self.get_meta("binding")
        if old and old.split("|")[0] != new_binding.split("|")[0]:
            raise LedgerError("a ledger can never be moved to a different environment")
        revoked = self.revoke_authorizations()
        with self.tx() as db:
            db.execute("INSERT INTO meta(k,v) VALUES('binding',?) ON CONFLICT(k) DO UPDATE SET v=excluded.v", (new_binding,))
            self.journal("rebind", {"old": old, "new": new_binding, "by": by, "revoked": revoked})
        return old

    # ---- budgets ---------------------------------------------------------------
    def ensure_budget(self, scope: str, cap: Decimal):
        with self.tx() as db:
            r = db.execute("SELECT cap FROM budgets WHERE scope=?", (scope,)).fetchone()
            if r is None:
                db.execute("INSERT INTO budgets(scope,cap,created_ts) VALUES(?,?,?)", (scope, str(cap), self.now()))
                self.journal("budget_created", {"scope": scope, "cap": str(cap)})
            elif dec(r["cap"]) != cap:
                raise LedgerError(f"budget {scope} already exists with cap {r['cap']}; caps are immutable")

    def budget_cap(self, scope: str) -> Decimal | None:
        r = self.db.execute("SELECT cap FROM budgets WHERE scope=?", (scope,)).fetchone()
        return dec(r["cap"]) if r else None

    def charged(self, scope: str) -> Decimal:
        rows = self.db.execute(
            "SELECT i.charged FROM intents i JOIN charges c ON c.intent_id=i.intent_id WHERE c.scope=?", (scope,))
        return sum((dec(r["charged"]) for r in rows), ZERO)

    # ---- intents ---------------------------------------------------------------
    def reserve(self, intent: dict, scopes: list[str], *, fee_rate: Decimal | None = None):
        """Atomically check every scope's cap and journal the intent with its reservation, and the rate of its fee rule."""
        reserved = dec(intent["reserved"])
        with self.tx() as db:
            for s in scopes:
                cap = self.budget_cap(s)
                if cap is None:
                    raise LedgerError(f"unknown budget scope {s}")
                used = self.charged(s)
                if used + reserved > cap:
                    raise CapExceeded(s, cap, used, reserved)
            row = dict(intent, status=RESERVED, charged=str(reserved), created_ts=self.now())
            cols = ",".join(row)
            db.execute(f"INSERT INTO intents({cols}) VALUES({','.join('?' * len(row))})",
                       [str(v) if isinstance(v, Decimal) else v for v in row.values()])
            for s in scopes:
                db.execute("INSERT INTO charges(intent_id,scope) VALUES(?,?)", (intent["intent_id"], s))
            if fee_rate is not None:
                db.execute("INSERT INTO meta(k,v) VALUES(?,?)", (FEE_RATE + intent["intent_id"], str(fee_rate)))
            self.journal("intent_reserved", {**row, "scopes": scopes})

    def fee_rate(self, row) -> Decimal | None:
        """The rate of the fee rule an order was placed under (`fees.FeeSchedule.rate`). A row of a build that did not store
        it gives the lowest one its expected fee can come from, so that no complete order waits for a fee it does not owe:
        that is the fee at the limit, rounded up to a direct member's balance unit. None: not known."""
        v = self.get_meta(FEE_RATE + row["intent_id"])
        if v is not None:
            return dec(v)
        if row["expected_fee"] is None:
            return None
        count, cost = dec(row["count"]), dec(row["max_cost"])                 # the cost at the limit
        return max(ZERO, floor_to((dec(row["expected_fee"]) - PRECISION["direct"]) * count / (cost * (count - cost)), RATE_STEP))

    def update_intent(self, intent_id: str, *, fills=(), **fields):
        """`fills`: the exchange's fills (`exchange.Fill`) a final outcome stands on, stored with it or not at all."""
        with self.tx() as db:
            for f in fills:                                  # plain INSERT: one already here would be counted twice, and raises
                db.execute("INSERT INTO fills(fill_id,order_id,intent_id,ticker,side,count,price,fee,ts,raw) VALUES(?,?,?,?,?,?,?,?,?,?)",
                           (f.fill_id, f.order_id, intent_id, f.ticker, f.side, str(f.count), str(f.price), str(f.fee), f.ts,
                            json.dumps(f.raw, default=str)))
            sets = ",".join(f"{k}=?" for k in fields)
            vals = [str(v) if isinstance(v, Decimal) else v for v in fields.values()]
            cur = db.execute(f"UPDATE intents SET {sets} WHERE intent_id=?", vals + [intent_id])
            if cur.rowcount != 1:
                raise LedgerError(f"intent {intent_id} not found")
            self.journal("intent_update", {"intent_id": intent_id, **fields})

    def mark_unsent(self, intent_id: str, *, detail: str, block: dict, halt: str | None = None) -> None:
        """An order PROVEN not sent (its last check refused it at the transport, `modes/handoff.py`), in ONE transaction:
        the intent becomes UNSENT with nothing charged (its reservation released), the signal is recorded as blocked,
        and a fault halts the ledger. A crash leaves all of it or none of it (then the intent is still SENT, which the
        recovery reconciles read-only, as any order that may have gone)."""
        with self.tx() as db:
            row = db.execute("SELECT status FROM intents WHERE intent_id=?", (intent_id,)).fetchone()
            if row is None or row["status"] not in (RESERVED, SENT):
                raise LedgerError(f"intent {intent_id} is not an order about to be written ({row['status'] if row else 'absent'})")
            fields = dict(status=UNSENT, filled_count="0", actual_cost="0", actual_fee="0", charged="0", terminal_ts=self.now(), detail=detail)
            db.execute(f"UPDATE intents SET {','.join(f'{k}=?' for k in fields)} WHERE intent_id=?", [*fields.values(), intent_id])
            self.journal("intent_update", {"intent_id": intent_id, **fields})
            db.execute("INSERT INTO blocked(ts,run_id,ticker,side,decision_ts,reason,detail) VALUES(?,?,?,?,?,?,?)",
                       (self.now(), block["run_id"], block["ticker"], block["side"], block["decision_ts"], block["reason"], block.get("detail", "")))
            if halt:
                if not self.get_meta("halt"):
                    db.execute("INSERT INTO meta(k,v) VALUES('halt',?) ON CONFLICT(k) DO UPDATE SET v=excluded.v", (halt,))
                self.journal("halt", {"reason": halt})

    def intent(self, intent_id):
        return self.db.execute("SELECT * FROM intents WHERE intent_id=?", (intent_id,)).fetchone()

    def intents(self, where="1=1", args=()):
        return self.db.execute(f"SELECT * FROM intents WHERE {where} ORDER BY created_ts, intent_id", args).fetchall()

    def unresolved(self):
        return self.intents(f"status IN ({','.join('?' * len(NON_TERMINAL))})", NON_TERMINAL)

    # ---- fills / settlements ---------------------------------------------------
    def add_fill(self, f: dict) -> bool:
        """Insert a fill; returns False for a duplicate fill_id (deduplicated)."""
        with self.tx() as db:
            cur = db.execute(
                "INSERT OR IGNORE INTO fills(fill_id,order_id,intent_id,ticker,side,count,price,fee,ts,raw) "
                "VALUES(?,?,?,?,?,?,?,?,?,?)",
                (f["fill_id"], f["order_id"], f.get("intent_id"), f["ticker"], f["side"], str(f["count"]),
                 str(f["price"]), str(f["fee"]), f.get("ts"), json.dumps(f.get("raw"), default=str)))
            return cur.rowcount == 1

    def fills(self, where="1=1", args=()):
        return self.db.execute(f"SELECT * FROM fills WHERE {where} ORDER BY ts, fill_id", args).fetchall()

    def add_settlement(self, ticker, result, payout, ts, raw=None) -> bool:
        with self.tx() as db:
            cur = db.execute("INSERT OR IGNORE INTO settlements(ticker,result,payout,ts,raw) VALUES(?,?,?,?,?)",
                             (ticker, result, str(payout), ts, json.dumps(raw, default=str)))
            return cur.rowcount == 1

    def settlements(self):
        return self.db.execute("SELECT * FROM settlements ORDER BY ticker").fetchall()

    # ---- single-use authorizations --------------------------------------------
    def create_authorization(self, *, run_id, kind, preview_hash, account, env, expires_ts, preview: dict, check=None):
        """`check(db)`, if given, runs first inside the same transaction: if it raises, nothing is stored (Stage B's
        switch, `stage_b_switch.require`, checked where no transition can land between it and the write)."""
        with self.tx() as db:
            if check is not None:
                check(db)
            db.execute(
                "INSERT INTO authorizations(run_id,kind,preview_hash,account,env,expires_ts,created_ts,preview) "
                "VALUES(?,?,?,?,?,?,?,?)",
                (run_id, kind, preview_hash, account, env, expires_ts, self.now(), json.dumps(preview, sort_keys=True)))
            self.journal("authorization_created", {"run_id": run_id, "kind": kind, "preview_hash": preview_hash})

    def _usable_authorization(self, db, *, run_id, kind, preview_hash, account, env):
        r = db.execute("SELECT * FROM authorizations WHERE run_id=?", (run_id,)).fetchone()
        if r is None:
            raise AuthorizationError("no such authorization")
        if r["consumed_ts"] is not None:
            raise AuthorizationError("authorization already used")
        if r["revoked_ts"] is not None:
            raise AuthorizationError("authorization revoked (disarmed)")
        if (r["kind"], r["preview_hash"], r["account"], r["env"]) != (kind, preview_hash, account, env):
            raise AuthorizationError("authorization does not match this preview/account/environment")
        if self.now() >= r["expires_ts"]:
            raise AuthorizationError("authorization expired")
        return r

    def authorization_usable(self, *, run_id, kind, preview_hash, account, env) -> None:
        """Raises exactly as `consume_authorization` would, and changes nothing: for a caller that must write
        something elsewhere before it consumes. Never in place of consuming, which checks again."""
        self._usable_authorization(self.db, run_id=run_id, kind=kind, preview_hash=preview_hash, account=account, env=env)

    def consume_authorization(self, *, run_id, kind, preview_hash, account, env, then=None, check=None) -> dict:
        """Atomic single use. Any mismatch, expiry, revocation or reuse raises. `check(db)`, if given, runs inside the
        same transaction before the authorization is marked used: if it raises, nothing is used. `then(db)`, if given,
        runs inside the same transaction once the authorization is marked used: what it writes is stored with the use
        or not at all, and if it raises, nothing is used."""
        with self.tx() as db:
            r = self._usable_authorization(db, run_id=run_id, kind=kind, preview_hash=preview_hash, account=account, env=env)
            if check is not None:
                check(db)
            cur = db.execute("UPDATE authorizations SET consumed_ts=? WHERE run_id=? AND consumed_ts IS NULL",
                             (self.now(), run_id))
            if cur.rowcount != 1:
                raise AuthorizationError("authorization already used")
            self.journal("authorization_consumed", {"run_id": run_id})
            if then is not None:
                then(db)
            return json.loads(r["preview"])

    def revoke_authorizations(self) -> int:
        with self.tx() as db:
            cur = db.execute("UPDATE authorizations SET revoked_ts=? WHERE consumed_ts IS NULL AND revoked_ts IS NULL",
                             (self.now(),))
            self.journal("disarm", {"revoked": cur.rowcount})
            return cur.rowcount

    def revoke_authorization(self, run_id: str, why: str) -> int:
        """One approval revoked if it is still open (not used, not revoked): 1, or 0 if it was not."""
        with self.tx() as db:
            n = db.execute("UPDATE authorizations SET revoked_ts=? WHERE run_id=? AND consumed_ts IS NULL AND revoked_ts IS NULL",
                           (self.now(), run_id)).rowcount
            self.journal("authorization_revoked", {"run_id": run_id, "why": why, "revoked": n})
            return n

    def stage_b_switch(self, change) -> tuple[dict | None, int]:
        """One transition of Stage B's recorded switch (`stage_b_switch.py`), in ONE transaction: every approval still
        open revoked, the switch recorded with the next generation, and both journaled. `change(current or None)`
        returns the new value (without generation and time), or None to change nothing. Returns (the switch now, the
        number of approvals revoked)."""
        key = "stage_b_switch"
        with self.tx() as db:
            r = db.execute("SELECT v FROM meta WHERE k=?", (key,)).fetchone()
            current = json.loads(r["v"]) if r else None
            new = change(current)
            if new is None:
                return current, 0
            new = dict(new, generation=int((current or {}).get("generation") or 0) + 1, ts=self.now())
            n = db.execute("UPDATE authorizations SET revoked_ts=? WHERE consumed_ts IS NULL AND revoked_ts IS NULL",
                           (self.now(),)).rowcount
            db.execute("INSERT INTO meta(k,v) VALUES(?,?) ON CONFLICT(k) DO UPDATE SET v=excluded.v",
                       (key, json.dumps(new, sort_keys=True)))
            self.journal("stage_b_switch", {"state": new["state"], "generation": new["generation"], "revoked": n,
                                            "by": new.get("by")})
            return new, n

    def armed(self) -> list:
        return self.db.execute(
            "SELECT run_id, kind, expires_ts FROM authorizations WHERE consumed_ts IS NULL AND revoked_ts IS NULL "
            "AND expires_ts > ?", (self.now(),)).fetchall()

    # ---- blocked signals / opportunities / exposure ---------------------------
    def block(self, *, run_id, ticker, side, decision_ts, reason, detail=""):
        with self.tx() as db:
            db.execute("INSERT INTO blocked(ts,run_id,ticker,side,decision_ts,reason,detail) VALUES(?,?,?,?,?,?,?)",
                       (self.now(), run_id, ticker, side, decision_ts, reason, detail))

    def blocked(self):
        return self.db.execute("SELECT * FROM blocked ORDER BY id").fetchall()

    def put_opportunity(self, kind, run_id, ticker, decision_ts, side, intent_id, body: dict):
        with self.tx() as db:
            db.execute("INSERT OR REPLACE INTO opportunities VALUES(?,?,?,?,?,?,?)",
                       (kind, run_id, ticker, decision_ts, side, intent_id, json.dumps(body, sort_keys=True, default=str)))

    def put_opportunities(self, kind, run_id, rows):
        """Many opportunities in one transaction. rows: (ticker, decision_ts, side, intent_id, body)."""
        with self.tx() as db:
            db.executemany("INSERT OR REPLACE INTO opportunities VALUES(?,?,?,?,?,?,?)",
                           [(kind, run_id, t, ts, side, intent, json.dumps(body, sort_keys=True, default=str)) for t, ts, side, intent, body in rows])

    def opportunities(self, kind=None):
        q = "SELECT * FROM opportunities" + (" WHERE ledger_kind=?" if kind else "") + " ORDER BY ticker, decision_ts, side"
        return self.db.execute(q, (kind,) if kind else ()).fetchall()

    def record_exposure(self, start_ts, end_ts, scope, note):
        with self.tx() as db:
            db.execute("INSERT INTO exposure(start_ts,end_ts,scope,note) VALUES(?,?,?,?)", (start_ts, end_ts, scope, note))

    def exposures(self):
        return self.db.execute("SELECT * FROM exposure ORDER BY id").fetchall()
