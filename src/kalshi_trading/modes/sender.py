"""The isolated sender of the BTC pilot (owner, 23 December 2026; docs/EXECUTION_KEY.md section 9).

One short-lived process, run as its own user (kt-exec) by `sudo kt-pilot-start <run>` and by nothing else, with no
restart. It is the only process of the BTC pilot that loads the execution key's private half. It decides nothing:
the pilot's evaluator, inside the feed owner (`modes/evaluator.py`: the shadow run, user kt, no key), decides each
second with the frozen rule and sends an instruction over the local link (`modes/link.py`). The sender enforces its
own authorization on every instruction, independently of the evaluator, and transmits the order itself. It never
hands a signature, a header, a request or a key to anyone: the evaluator is told outcomes only.

  1. Before anything connects: the pilot enabled; the approval read from its one-time file, and the file removed;
     the process non-dumpable (`guards.undumpable`: no core dump, and no other process, its own user's included,
     can open its /proc entries);
     every STOP switch unset (its own and the feed owner's; one that cannot be examined counts as set); its own lock
     and its ledger's single writer; an unused authorization made by THIS sender's preview, for this exact preview;
     every gate that needs no network (the release, the model approved for real money, parity, the safety check, the
     feed owner's published evidence no older than 90 s: the eight clean markets, the ladder comparison, the spot
     history, the evaluator's own coverage; Stage B on the sender's own record); the arm not too late.
  2. Both keys' local binding (their Stage A records, the keys the preview showed); the account's available balance on
     the market's own exchange shard covering the pilot's whole cap, and the exchange taking orders there (the data
     key, two requests: `pilot.funded`), the balance's second waited out; then the listener on the link's socket, for
     the feed owner's uid alone (and its systemd unit, where configured).
  3. The evaluator connects; the sender says `hello` (the run, the market, its open and close, a fresh session
     token); the evaluator makes its own hand-over checks (the market listed with these times and not open, the 5 pm
     policy, its own coverage of every look-back from the market's first second) and accepts, naming its model.
  4. ARMED, once: the binding proven again from the exchange (the data key's key list and identity, the execution
     key's own balance read), every gate again, the market still on the exchange shard the preview named, the
     authorization consumed, the write permit bound to this one market, the write gate opened on the execution key's
     own Stage A record. From here on a balance request never
     waits (`BalanceSpacing.wait_s = 0`): the first order's proof is blocked instead, and a later signal makes it.
  5. Each instruction, in this order: the session token, the run and the market; a whole second of the market's open
     life, not before the arm, later than the last instruction; a side, a count, a limit and a fair value of the
     rule's form; the moment it was decided within the ceiling of its second; the deadline it carries agreeing with
     the sender's own mapping of the same second within `link.CLOCK_AGREEMENT_MS` (the earlier is kept). A violation
     of any of these ends the pilot. Then the deadline: an instruction that arrives past it is recorded, never sent.
     Then the capped session (one contract a second at most, $5 for the market and $5 for the pilot including fees,
     the rule's own limit, its margin after expected fees) and the engine (STOP, halts, unresolved orders, the
     market's terms, the fee rule, the account read by the data key, the first order's proof, the durable reservation
     and SENT marker), and last, in the transport, with the connection open, the request signed and not one byte
     written, the order's last check (`modes/handoff.py`): every STOP switch, a break or an unhealthy feed as the
     evaluator last reported it, the market, the authorization, the keys, and the deadline on CLOCK_MONOTONIC.
  6. It ends at the first of: a cap, a fault, STOP, `kt disarm`, a violation, a break or an unhealthy feed reported
     after the hand-over (latched: no later healthy line undoes it), no health line for `link.HEARTBEAT_STALE_MS`,
     the evaluator's fault, the link ending, a 401 or 403 on either key, the market's close. Then the permit covers
     no market, the authorization is revoked, everything sent is reconciled READ-ONLY by the data key, the report is
     written and the process exits. An order that may have been written and has no answer stays UNKNOWN; nothing is
     ever resent. A new process finds the ledger used and refuses: nothing re-arms, budgets never reset.

What it trusts: the feed owner's data-quality claims (its published evidence and its health lines). It cannot see
the input and does not claim to; its own checks are about money, time and authorization.

Files: its own state folder (pilot.db, prodcheck.db, its STOP, the balance stamp, its reports); the feed owner's
published folder (its evidence, and the copy of its control ledger that evidence names: the release and the approvals,
read-only; the pilot's exposure is recorded in the sender's own ledger); whether the feed owner's STOP exists; the
verified handoff (the model's approval records, read only, as the strategy sandbox reads them)."""
from __future__ import annotations

import _thread
import fcntl
import json
import os
import signal
import stat
import threading
import time
from decimal import Decimal, InvalidOperation

from .. import fivepm, guards, qualify
from .. import ledger as L
from ..engine import Health, NotYet
from ..fees import FeeScheduleMissing, exchange_terms
from ..kalshi_client import owner_balance_spacing
from ..strategy import Decision
from ..strategy_a import lookback
from ..strategy_a.pump import SteadyClock
from . import evaluator as evm
from . import handoff, link, pilot, pilot_keys, pilot_live

MS = 1_000_000
DISABLED = pilot_live.DISABLED
BALANCE_STAMP = "balance.stamp"
HANDOVER_WITHIN_S = 30.0          # how long the armed sender waits for the evaluator (it tries to connect every few seconds)
POLL_S = 0.02
WATCH_EVERY_S = pilot_live.WATCH_EVERY_S
APPROVAL_MAX = 200
DECIMAL_MAX = 32                  # characters of a count, a limit or a fair value


# ----------------------------------------------------------------------------------- what it reads without a network
def read_approval(path: str) -> str:
    """The phrase, from the one-time file `kt-pilot-start` wrote for this process (root asked the owner for it), and
    the file removed at once, whatever follows. Only a small regular file of this user's, readable by it alone, is
    read; a link is not followed."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    except OSError as e:
        raise pilot.PilotBlocked(f"the approval file cannot be read ({type(e).__name__}): `sudo kt-pilot-start <run>` writes it") from None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid() or st.st_mode & 0o077 or st.st_size > APPROVAL_MAX:
            raise pilot.PilotBlocked("the approval file is not a small regular file of this user's, readable by it alone")
        text = os.read(fd, APPROVAL_MAX + 1).decode("utf-8", "replace")
    finally:
        os.close(fd)
        try:
            os.unlink(path)
        except OSError:
            pass
    return text.strip()


def evidence(state_dir: str, published_dir: str, now_ms: int) -> dict:
    """What the gates read without a network: the feed owner's published evidence (the eight markets, the ladder, the
    spot history, the evaluator) and the sender's own Stage B record. Missing or stale evidence blocks."""
    from . import prodcheck
    path, stage_b = os.path.join(state_dir, "prodcheck.db"), False
    if os.path.exists(path) and L.is_ledger(path):
        led = L.Ledger(path, readonly=True)
        try:
            stage_b = prodcheck.stage_b_passed(led)
        finally:
            led.close()
    doc, why = evm.read_evidence(published_dir, now_ms)
    if doc is None:
        lines = [f"the feed owner's published evidence: {w}" for w in why] or ["the feed owner's published evidence is missing"]
        shadow_ev = dict(healthy=False, blockers=lines, feed_status=None, run_id=None, markets_read=0, last_close_ts=None, last_market=None)
        return dict(shadow=shadow_ev, history=None, evaluator=None, owner=None, published_ms=None,
                    gate_kw=dict(feed_status=None, shadow_blockers=lines, stage_b_passed=stage_b, history_blockers=list(lines)))
    shadow_ev = dict(doc.get("shadow") or {})
    fs = shadow_ev.get("feed_status")
    if isinstance(fs, dict):
        fs = {k: tuple(v) if isinstance(v, list) else v for k, v in fs.items()}
    if shadow_ev.get("rules") != qualify.RULES:
        # The eight markets were judged by the feed owner. If it judged them under other launch criteria than this
        # sender's (an older build still running beside a newer one), its verdict is not this build's: refused, whole.
        said = str(shadow_ev.get("rules"))[:40]
        line = (f"the feed owner judged its markets under other launch criteria ({said!r}) than this sender's ({qualify.RULES!r}): "
                "both must run the same build; nothing of that verdict is used")
        shadow_ev.update(healthy=False, blockers=[line] + list(shadow_ev.get("blockers") or []))
        fs = None
    shadow_ev["feed_status"] = fs
    hist = doc.get("history") or {}
    return dict(shadow=shadow_ev, history=hist.get("history"), evaluator=doc.get("evaluator"), owner=doc.get("owner"),
                published_ms=doc.get("written_ms"), control_snapshot=doc.get("control_snapshot"),
                gate_kw=dict(feed_status=fs, shadow_blockers=shadow_ev.get("blockers"), stage_b_passed=stage_b,
                             history_blockers=hist.get("blockers")))


def stage_b_checked(api, state_dir: str, moment: str, clock) -> dict:
    """Stage B's proof checked against the exchange's records now, with the data key (`prodcheck.recheck_before_pilot`),
    before the pilot relies on it: at the preview and again at the arm, never in a decision's path. The record's own
    pass cannot see a later fill; this can, and anything but `valid` refuses."""
    from . import prodcheck
    try:
        return prodcheck.recheck_before_pilot(api, state_dir, moment=moment, clock=clock)
    except prodcheck.CheckRefused as e:
        raise pilot.PilotBlocked(f"stage B: {e}") from e


def evaluator_blockers(ev: dict, close_ms: int, *, holding: str | None = None) -> list[str]:
    """Why the published evaluator cannot take this market: none running, its strategy process faulted, another
    market held, or its coverage (`lookback.evaluator_blockers`) not reaching the market's first second."""
    e = ev.get("evaluator")
    if not isinstance(e, dict):
        return ["the pilot's evaluator is not running in the feed owner (`[pilot] evaluator = true` on its shadow run, shown in its preview)"]
    out = []
    if e.get("fault"):
        out.append(f"the pilot's evaluator: its strategy process faulted ({str(e['fault'])[:200]})")
    if e.get("handed_over") not in (None, holding):
        out.append(f"the pilot's evaluator already holds a market ({str(e['handed_over'])[:80]}) until it is reported; nothing is armed meanwhile")
    first_s = int(close_ms) // 1000 - pilot.MARKET_LIFE_MS // 1000
    out += lookback.evaluator_blockers(first_s, int(close_ms) // 1000 - 1, e.get("received_unbroken_from_ms"))
    return out


def pin_blocker(stored: dict, evaluator: dict | None) -> str | None:
    """The evaluator must run the model the preview showed (the approved pin's outer digest)."""
    want = stored.get("model_pin")
    sha = want.get("outer_sha256") if isinstance(want, dict) else None
    got = str((evaluator or {}).get("model_pin") or "")
    if not sha:
        return "the preview shows no approved model pin"
    if f"outer={str(sha)[:16]}" not in got:
        return "the evaluator runs another model than the one the preview showed"
    return None


def avg_price(row) -> str | None:
    """The average price of an order's fills, from the sender's own ledger, as `measure.opportunity_from_intent`
    gives it: what the evaluator's account of a market needs once the market's result is listed. None when nothing
    was filled or the cost is not recorded (then the evaluator's account shows no price, as before)."""
    if row is None or row["filled_count"] is None or row["actual_cost"] is None:
        return None
    try:                                                         # never a reason for the sender to fail after an order
        filled = Decimal(str(row["filled_count"]))
        return str(Decimal(str(row["actual_cost"])) / filled) if filled > 0 else None
    except (InvalidOperation, ValueError):
        return None


class _Control:
    """The feed owner's control ledger, read only (the permissions, the approvals), with the pilot's
    exposure recorded in the sender's own ledger: the sender writes nothing of the feed owner's."""

    def __init__(self, ro: L.Ledger, own: L.Ledger):
        self._ro, self._own = ro, own

    def __getattr__(self, name):
        return getattr(self._ro, name)

    def record_exposure(self, *a, **k):
        return self._own.record_exposure(*a, **k)


CONTROL_COPY = "control-snapshot.sqlite"      # the sender's own copy; not *.db, so no command takes it for a ledger of its own


def evidence_and_control(state_dir: str, published_dir: str, now_ms: int, kw: dict) -> tuple[dict, L.Ledger]:
    """The published evidence, and the feed owner's control ledger as that evidence names it: the copy the feed owner
    writes beside it (`evaluator.snapshot_control`), used only if its digest is the one the evidence gives, then copied
    into the sender's own folder and opened read-only there. The two are written in turn every 30 s; a pair caught
    between two writes is read again once. No copy, or none that matches: refused (no permission is shown)."""
    import hashlib
    for attempt in (1, 2):
        ev = evidence(state_dir, published_dir, now_ms)
        if ev["published_ms"] is None:                           # no usable evidence: say why, before anything else
            pilot_live._refuse(ev["gate_kw"]["shadow_blockers"])
        want = ev.get("control_snapshot")
        if not isinstance(want, dict) or not isinstance(want.get("sha256"), str):
            raise pilot.PilotBlocked("the feed owner's control ledger is not shown with its evidence: the permissions and the approvals "
                                     "cannot be read (is the shadow run publishing?)")
        try:
            with open(os.path.join(published_dir, evm.CONTROL_SNAPSHOT), "rb") as fh:
                data = fh.read(64 * 1024 * 1024)
        except OSError as e:
            raise pilot.PilotBlocked(f"the feed owner's control ledger cannot be read ({type(e).__name__})") from None
        if hashlib.sha256(data).hexdigest() == want["sha256"]:
            break
        if attempt == 2:
            raise pilot.PilotBlocked("the feed owner's control ledger is not the one its evidence names: refused")
    path = os.path.join(state_dir, CONTROL_COPY)
    fd = os.open(path + ".tmp", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as fh:
        fh.write(data)
    os.replace(path + ".tmp", path)
    return ev, L.Ledger(path, readonly=True, **kw)


# ----------------------------------------------------------------------------------- the feed as the evaluator reports it
class FeedView:
    """The sender's view of the feed: the evaluator's health lines and when each arrived (CLOCK_MONOTONIC). It
    latches: once a line says not ok, or names a break, the feed is unhealthy for the rest of this process. With no
    line for `link.HEARTBEAT_STALE_MS` it is unhealthy too (the loop then ends the pilot)."""

    def __init__(self, mono, *, stale_ms: int = link.HEARTBEAT_STALE_MS):
        self.mono, self.stale_ns = mono, int(stale_ms) * MS
        self.last_ns: int | None = None
        self.void: str | None = None
        self.breaks: list[dict] = []
        self.lines = 0

    def on_health(self, msg: dict) -> None:
        self.lines += 1
        self.last_ns = self.mono()
        b = msg.get("break")
        if isinstance(b, dict) and isinstance(b.get("ts_ms"), int) and not isinstance(b.get("ts_ms"), bool):
            self.breaks.append({k: b.get(k) for k in ("source", "ts_ms", "kind", "why")})
        if (not msg["ok"] or b is not None) and self.void is None:
            self.void = f"the feed owner reported the feed not healthy at {msg['second']}: {msg.get('why') or 'a break'}"[:300]

    def latch(self, why: str) -> None:
        if self.void is None:
            self.void = str(why)[:300]

    def stale(self) -> str | None:
        if self.last_ns is None:
            return "no health line has come from the evaluator"
        age = self.mono() - self.last_ns
        return None if age <= self.stale_ns else f"the evaluator's last health line came {age / 1e6:.0f} ms ago (more than {self.stale_ns // MS} ms)"

    def status(self, now_ms: int | None = None) -> Health:
        if self.void is not None:
            return Health(False, self.void)
        why = self.stale()
        return Health(False, why) if why else Health(True)

    def first_within(self, lo_ms: int, hi_ms: int) -> dict | None:
        hits = [b for b in self.breaks if lo_ms <= b["ts_ms"] < hi_ms]
        return dict(min(hits, key=lambda b: b["ts_ms"])) if hits else None


# ----------------------------------------------------------------------------------- one instruction
def _decimal(text: str) -> Decimal | None:
    if not isinstance(text, str) or len(text) > DECIMAL_MAX:
        return None
    try:
        d = Decimal(text)
    except (InvalidOperation, ValueError):
        return None
    return d if d.is_finite() else None


def order_violation(msg: dict, *, session: str, run_id: str, ticker: str, open_ms: int, close_ms: int, armed_ms: int,
                    last_ts: int | None, ceiling_ms: int) -> str | None:
    """Why an instruction is not one the armed sender can act on, or None. Any reason here ends the pilot."""
    if not link.same(msg["session"], session):
        return "an instruction with another session token"
    if msg["run_id"] != run_id or msg["ticker"] != ticker:
        return "an instruction for another run or market"
    ts = msg["decision_ts"]
    if ts % 1000:
        return "a decision second that is not a whole second"
    if not open_ms <= ts < close_ms:
        return "a decision second outside the market's open life"
    if ts < armed_ms:
        return "a decision second from before the arm"
    if last_ts is not None and ts <= last_ts:
        return "a decision second not later than the last instruction's (a repeat, or an earlier signal)"
    if msg["side"] not in ("yes", "no"):
        return "a side that is neither yes nor no"
    count, limit, fair = _decimal(msg["count"]), _decimal(msg["limit"]), _decimal(msg["fair_value"])
    if count is None or count <= 0 or count.as_tuple().exponent < -2:
        return "a count that is not a positive number of contracts"
    if limit is None or not 0 < limit < 1:
        return "a limit outside the open interval from 0 to 1"
    if fair is None or not 0 <= fair <= 1:
        return "a fair value outside 0 to 1"
    if not ts <= msg["decided_ms"] <= ts + ceiling_ms:
        return "an instruction decided outside its second's window"
    return None


# ----------------------------------------------------------------------------------- the preview (READ-ONLY)
def revoke_preview(state_dir: str, run_id: str, why: str) -> int:
    """The preview's approval revoked at once (its phrase could not be shown on the owner's terminal): 1, or 0 if it
    was already used, revoked or expired. Files only."""
    led = L.Ledger(os.path.join(state_dir, "pilot.db"))
    try:
        return led.revoke_authorization(run_id, why)
    finally:
        led.close()


def preview(*, state_dir: str, feed_state_dir: str, published_dir: str, artifacts_dir: str, connect_api, fees, ticker: str,
            enabled: bool, socket_path: str, clock=None) -> dict:
    """`kt pilot preview`, made by the sender's user: every gate first, without a network (the published evidence
    included); then the account, the market and its fee rule from the exchange; then the binding proven; then the
    single-use authorization, bound to these two keys, this subaccount, this environment and this market."""
    if not enabled:
        raise pilot.PilotBlocked(DISABLED)
    if not ticker.startswith(pilot.SERIES + "-"):
        raise pilot.PilotBlocked(f"the pilot only trades one owner-approved future {pilot.SERIES} market")
    guards.assert_ticker_allowed(ticker)
    pilot.refuse_excluded_name(ticker)
    clock = clock or SteadyClock()
    kw = {"clock": clock}
    ro = led = None
    try:
        if any(handoff.stop_set(p) for p in (os.path.join(state_dir, "STOP"), os.path.join(feed_state_dir, "STOP"))):
            raise pilot.PilotBlocked("a STOP switch is set, or cannot be examined: nothing is previewed while it is")
        ev, ro = evidence_and_control(state_dir, published_dir, clock(), kw)
        pilot_live._offline_gates(ro, artifacts_dir, ev)
        api = connect_api()
        api.share_balance_limit(owner_balance_spacing(os.path.join(state_dir, BALANCE_STAMP)))   # two a preview: the execution key's, the shard's
        local = pilot_live._two_keys(state_dir, api, kw)
        pilot_live._refuse([f"account: {why}" for why in pilot_live.account_blockers(api, state_dir, read_balance=False)])
        stage_b_checked(api, state_dir, "preview", clock)
        m = api.get_market(ticker)
        if m.close_ts is None:
            raise pilot.PilotBlocked("the market's close is not shown")
        if fivepm.market_excluded(m.close_ts // 1000):
            raise pilot.PilotBlocked(pilot.FIVE_PM_REFUSAL)
        pilot_live._refuse(pilot_live.excluded_since_the_eight(ev["shadow"], m.close_ts))
        pilot_live._refuse(pilot_live.intervening_since_the_eight(ev["shadow"], m.close_ts))
        pilot_live._refuse(evaluator_blockers(ev, m.close_ts))
        try:
            rule = fees.rule_for_market(m, env=api.env, now_ms=clock(), strict=True)
        except FeeScheduleMissing as e:
            raise pilot.PilotBlocked(f"fee rule: {e}") from e
        try:
            pilot_keys.lasts_until(local, m.close_ts)
        except pilot_keys.BindingRefused as e:
            raise pilot.PilotBlocked(f"key binding: {e}") from e
        pilot_live._prove(api, local, "preview")
        led = L.Ledger(os.path.join(state_dir, "pilot.db"), **kw)
        e = ev["evaluator"] or {}
        extra = dict(
            what_it_does="REAL MONEY. `sudo kt-pilot-start <run>`, with the phrase below, starts the isolated sender, which arms the pinned rule "
                         "on this one market: at most one contract per qualifying second, immediate-or-cancel at the rule's own limit, held to "
                         "settlement, until the first cap, fault, expiry or the market's close",
            what_it_never_does="roll to another market, resize, exit, reprice, retry, resend, or re-arm after it has stopped or restarted",
            the_process=("the decisions are the pilot's evaluator's, inside the running shadow run (read-only, no key); the isolated sender "
                         "(its own user, the only holder of the execution key) checks every instruction itself and sends the order itself; "
                         "the evaluator is told outcomes, never a signature or a request"),
            isolated_sender=dict(socket=socket_path, decides=False, signs_for_others=False,
                                 deadline=f"{handoff.HANDOFF_CEILING_MS} ms from the scheduled second to the order's last check (provisional), "
                                          "on CLOCK_MONOTONIC, anchored where the second was decided",
                                 heartbeat_stale_ms=link.HEARTBEAT_STALE_MS, clock_agreement_ms=link.CLOCK_AGREEMENT_MS),
            evaluator=dict(started_ms=e.get("started_ms"), model_pin=e.get("model_pin"), received_unbroken_from_ms=e.get("received_unbroken_from_ms")),
            feed_owner_evidence=dict(published_ms=ev["published_ms"], owner=ev["owner"]),
            inputs_it_reads=sorted(pilot_live.shadow.INPUTS),
            fee_rule=f"{rule.series} taker {rule.taker_rate} x{rule.multiplier} ({rule.source})",
            fee_schedule_version=fees.version, exchange_fee_model="{} x{} ({})".format(*exchange_terms(m)),
            key_binding=pilot_keys.shown(local),
            shadow_evidence=f"{ev['shadow'].get('markets_read')} markets of {ev['shadow'].get('run_id')}, to {ev['shadow'].get('last_market')}")
        p = pilot.preview(api, ro, led, artifacts_dir, ticker=ticker, account=api.account, end_ts=m.close_ts, account_reconciled=True,
                          extra=extra, fees=fees, **ev["gate_kw"])
        return p
    finally:
        for x in (led, ro):
            if x is not None:
                x.close()


# ----------------------------------------------------------------------------------- the armed process
def run(*, state_dir: str, feed_state_dir: str, published_dir: str, artifacts_dir: str, connect_api, fees, run_id: str,
        approval_file: str, enabled: bool, socket_path: str, peer_uid: int, peer_unit: str | None = None, clock=None,
        mono=time.monotonic_ns, say=None, notify=None, halt: threading.Event | None = None, signals: bool = True,
        handover_within_s: float = HANDOVER_WITHIN_S, proc: str = "/proc") -> dict:
    """`kt pilot run`: the isolated sender, from its one-time approval file to its report. Every refusal before the
    arm is raised (`pilot.PilotBlocked` and the guards' own); after the arm the process always ends with its report."""
    if not enabled:
        raise pilot.PilotBlocked(DISABLED)
    approval = read_approval(approval_file)                      # removed now, whatever follows
    try:
        guards.undumpable()                                      # before anything else is read: no core dump, no /proc way in
    except OSError as e:
        raise pilot.PilotBlocked(f"the sender could not make itself non-dumpable ({e}): it holds no key unless it is") from None
    if not guards.offline() and os.getuid() == peer_uid:
        raise pilot.PilotBlocked("the sender runs as its own user (kt-exec), never as the feed owner's: `sudo kt-pilot-start <run>` starts it")
    say = say or (lambda line: print(line, flush=True))
    notify = notify or (lambda msg: None)
    halt = halt or threading.Event()
    clock = clock or SteadyClock()
    offset_ns = getattr(clock, "offset_ns", None)
    if offset_ns is None:
        raise pilot.PilotBlocked("the sender needs the monotonic timeline (`SteadyClock`): its deadlines are on CLOCK_MONOTONIC")
    own_stop = os.path.join(state_dir, "STOP")
    stops = (own_stop, os.path.join(feed_state_dir, "STOP"))
    kw = {"clock": clock}
    os.makedirs(state_dir, exist_ok=True)
    lock = open(os.path.join(state_dir, "sender.lock"), "a+")
    ro = led = listener = ep = None
    st: dict = {"permit": None, "session": None, "result": None, "rep": None, "why": None, "guard": None, "local": None, "handoff": None}
    try:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise pilot.PilotBlocked("another sender holds this folder: one sender at a time") from None
        if any(handoff.stop_set(p) for p in stops):
            raise pilot.PilotBlocked("a STOP switch is set, or cannot be examined: nothing starts while it is")
        pilot_path = os.path.join(state_dir, "pilot.db")
        if not os.path.exists(pilot_path):
            raise pilot.PilotBlocked("unknown pilot run id: no preview is on record (`kt pilot preview`)")
        ev, ro = evidence_and_control(state_dir, published_dir, clock(), kw)
        pilot_live._offline_gates(ro, artifacts_dir, ev)
        led = L.Ledger(pilot_path, writer=True, **kw)            # the single writer: a second sender cannot open it
        if led.intents() or led.get_meta("pilot_stopped") or led.get_meta("pilot_armed"):
            raise pilot.PilotBlocked("this pilot ledger has already been used; budgets never reset and nothing re-arms")
        row = led.db.execute("SELECT * FROM authorizations WHERE run_id=? AND kind=?", (run_id, pilot.KIND)).fetchone()
        if row is None:
            raise pilot.PilotBlocked("unknown pilot run id")
        stored = json.loads(row["preview"])
        if stored.get("rehearsal") or "isolated_sender" not in stored or approval != pilot.phrase(run_id, row["preview_hash"]):
            raise pilot.PilotBlocked("approval does not match this exact preview")
        ticker, close_ms = stored["ticker"], int(stored["end_ts"])
        open_ms = close_ms - pilot.MARKET_LIFE_MS
        pilot_live._refuse_late_arm(stored, led.now())
        pilot_live._refuse(pilot_live.excluded_since_the_eight(ev["shadow"], close_ms))
        pilot_live._refuse(pilot_live.intervening_since_the_eight(ev["shadow"], close_ms))
        pilot_live._refuse(evaluator_blockers(ev, close_ms))
        api = connect_api()
        spacing = owner_balance_spacing(os.path.join(state_dir, BALANCE_STAMP))
        api.share_balance_limit(spacing)
        local = pilot_live._two_keys(state_dir, api, kw, until_ms=close_ms)
        pilot_live._same_as_previewed(stored, local)
        try:
            led.authorization_usable(run_id=run_id, kind=pilot.KIND, preview_hash=row["preview_hash"], account=api.account, env=api.env)
        except L.AuthorizationError as e:
            raise pilot.PilotBlocked(str(e)) from e
        pilot_live._refuse([f"account: {why}" for why in pilot_live.account_blockers(api, state_dir, read_balance=False)])
        # The exchange takes orders on the market's own shard, and the money there covers the whole cap: read now, and the
        # balance's second waited out here, so that nothing of the arm below waits for its limit. The approval stays good,
        # until it expires, if not.
        money = pilot.funded(api, stored.get("exchange_shard"), led.now())
        spacing.wait_out()

        # ---- the hand-over: one peer, the feed owner's, and its evaluator's own checks
        try:
            listener = link.Listener(socket_path, allowed_uid=peer_uid, unit=peer_unit, proc=proc)
            say(json.dumps(dict(pilot_sender=run_id, ticker=ticker, listening=True, armed=False), sort_keys=True))
            got = listener.accept(handover_within_s)
            if got is None:
                raise pilot.PilotBlocked(f"the pilot's evaluator did not connect within {handover_within_s:.0f} s (the shadow run must be up, "
                                         "with `[pilot] evaluator = true` shown in its preview)")
            ep = got[0]
            listener.refuse_more()
            listener.close()                                     # one connection: nothing else reaches this run
            listener = None
            token = link.token()
            hello = {"v": link.VERSION, "type": "hello", "run_id": run_id, "ticker": ticker, "open_ts": open_ms, "close_ts": close_ms,
                     "session": token, "armed_ms": int(led.now()), "ceiling_ms": handoff.HANDOFF_CEILING_MS, "env": api.env, "account": api.account}
            if not ep.send(hello):
                raise pilot.PilotBlocked(f"the link to the evaluator failed at the hello ({ep.closed})")
            first, pending = _answer(ep)
            if first is None:
                raise pilot.PilotBlocked(f"the evaluator did not answer the hand-over ({ep.closed or 'no answer'})")
            if first["type"] == "refuse":
                raise pilot.PilotBlocked(f"the evaluator refused the hand-over: {first['why']}"[:600])
            if first["type"] != "accept" or not link.same(first["session"], token):
                raise pilot.PilotBlocked("the evaluator's answer to the hand-over is not an acceptance of this session")
            why = pin_blocker(stored, first["evaluator"])
            if why:
                raise pilot.PilotBlocked(why)
        except pilot.PilotBlocked as e:
            led.revoke_authorizations()                          # nothing was armed; a new preview proves everything again
            with led.tx():
                led.journal("handover_refused", {"run_id": run_id, "why": str(e)[:300]})
            if ep is not None:
                ep.send({"v": link.VERSION, "type": "stopped", "why": str(e)[:300]})
            raise

        # ---- ARMED HERE, once
        try:
            stage_b_checked(api, state_dir, "arm", clock)        # its own read: the preview's is never relied on here
            pilot_live._refuse_late_arm(stored, led.now(), pilot_live.ENDED)
            ro.close()
            ev, ro = evidence_and_control(state_dir, published_dir, clock(), kw)   # fresh, at the arm
            pilot_live._refuse(evaluator_blockers(ev, close_ms, holding=ticker))
            again = pilot_keys.records(state_dir, api, until_ms=close_ms, **kw)
            pilot_live._same_as_previewed(stored, again)
            proof = pilot_keys.prove(api, again, moment="arm")
            # The permissions it stands on are looked at again at every turn of the loop below and once more just before an
            # order's first byte, as the STOP switches are (`permissions.Pass.ended`, this boot's record: no ledger is opened).
            stands = pilot.standing(ro, led.now(), close_ms)
            permit, _ = pilot.arm(api, _Control(ro, led), led, artifacts_dir, run_id=run_id, approval=approval, account=api.account,
                                  account_reconciled=True, fees=fees, money=money, **ev["gate_kw"])
        except (pilot.PilotBlocked, pilot_keys.BindingRefused, NotYet) as e:
            led.revoke_authorizations()
            with led.tx():
                led.journal("arm_refused", {"run_id": run_id, "why": str(e)[:300]})
            ep.send({"v": link.VERSION, "type": "stopped", "why": f"the arm was refused: {e}"[:300]})
            raise pilot.PilotBlocked(f"arm refused: {e}") from e
        st["permit"], st["local"] = permit, again
        api.bind_permit(permit)
        api.open_write_gate(again["execution"], led.now())       # the execution key's own passing Stage A, within 24 hours
        armed_ms = led.now()
        spacing.wait_s = 0.0                                     # from here every balance read is an order's proof: never waited for

        def journal(kind, payload):
            with led.tx():
                led.journal(kind, payload)
        guard = pilot_keys.Guard(api, state_dir, again, journal=journal, **kw)
        st["guard"] = guard
        journal("key_binding_proven", dict(proof, run_id=run_id))
        session = pilot.session(api, led, fees, permit, stored, stop_file=own_stop, model_pin=str(first["evaluator"].get("model_pin")),
                                required_margin=pilot.REQUIRED_MARGIN, expected_user_id=again["user_id"], pre_send=guard)
        view = FeedView(mono)
        view.last_ns = mono()                                    # the evaluator's first health line is due within the stale limit
        hand = handoff.Handoff(clock=clock, stop_file=own_stop, stop_files=stops, ended=stands.ended, ledger=led, permit=permit, env=api.env, account=api.account,
                               ticker=ticker, open_ms=open_ms, close_ms=close_ms, guard=guard, health=view.status, latch=view, mono=mono)
        session.engine.handoff = hand
        st["session"], st["handoff"] = session, hand
        journal("pilot_process_started", {"run_id": run_id, "ticker": ticker, "sender": True, "evaluator": first["evaluator"]})
        say(json.dumps(dict(pilot_sender=run_id, ticker=ticker, armed=True, env=api.env, until_ts=close_ms, can_send_orders=True), sort_keys=True))
        notify("READY=1")

        def on_signal(*_):
            # It interrupts the main thread wherever it is, with the locks it holds, and a lost terminal sends more than one signal:
            # nothing is waited for here. `halt` has a plain lock of its own, so another thread sets it.
            st["why"] = st["why"] or "stopped by a signal"
            _thread.start_new_thread(halt.set, ())
        if signals:
            for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
                try:
                    signal.signal(sig, on_signal)
                except ValueError:
                    pass
        loop = _Loop(led=led, ep=ep, session=session, hand=hand, view=view, guard=guard, token=token, run_id=run_id, ticker=ticker,
                     open_ms=open_ms, close_ms=close_ms, armed_ms=armed_ms, clock=clock, mono=mono, stops=stops, notify=notify,
                     ended=stands.ended)
        try:
            st["why"] = loop.run(pending, halt) or st["why"]
        except BaseException as e:  # noqa: BLE001 - armed: whatever happened, the pilot is stopped, reconciled and reported
            st["why"] = st["why"] or f"fault: {type(e).__name__}: {e}"[:300]
        st["sender"] = loop.summary()
        stats = getattr(api, "connection_stats", None)
        st["sender"]["connections"] = stats() if callable(stats) else None
        ep.send({"v": link.VERSION, "type": "stopped", "why": str(st["why"])[:300]})
        ep.close("the pilot is over")
        return pilot_live._close(state_dir, led, api, st, run_id, ticker, {})
    finally:
        if led is not None and st["permit"] is not None:         # armed, and now over, however it went
            st["permit"].tickers = frozenset()
            try:
                pilot_live._stop(led, "process_ended")
                led.revoke_authorizations()
            except Exception:  # noqa: BLE001 - STOP and `kt recover` are the other locks; the fault itself is what is raised
                pass
        if ep is not None and ep.closed is None:
            ep.close("the sender ended")
        if listener is not None:
            listener.close()
        for x in (led, ro):
            if x is not None:
                x.close()
        lock.close()


def _answer(ep, within_s: float = link.ACCEPT_WITHIN_S):
    """The evaluator's first message after the hello, and whatever came with it."""
    end = time.monotonic() + within_s
    while ep.closed is None and time.monotonic() < end:
        got = ep.wait(min(0.1, max(0.0, end - time.monotonic())))
        if got:
            return got[0], got[1:]
    return None, []


class _Loop:
    """The armed sender's one thread: read the link, latch what ends the pilot, act on each instruction in order."""

    def __init__(self, *, led, ep, session, hand, view, guard, token, run_id, ticker, open_ms, close_ms, armed_ms, clock, mono, stops, notify,
                 ended=None):
        self.led, self.ep, self.session, self.hand, self.view, self.guard = led, ep, session, hand, view, guard
        self.token, self.run_id, self.ticker = token, run_id, ticker
        self.open_ms, self.close_ms, self.armed_ms = open_ms, close_ms, armed_ms
        self.clock, self.mono, self.stops, self.notify, self.ended = clock, mono, stops, notify, ended
        self.offset_ns = clock.offset_ns
        self.last_ts: int | None = None
        self.counts = {"instructions": 0, "submitted_to_the_engine": 0, "late_at_the_sender": 0, "after_the_stop": 0, "health_lines": 0}
        self.timings: list = []

    def mono_of(self, ts_ms: int) -> int:
        """The scheduled second on CLOCK_MONOTONIC, by this process's own timeline."""
        return int(ts_ms) * MS - self.offset_ns

    def _record(self, m: dict, reason: str, detail: str = "") -> None:
        self.led.block(run_id=self.run_id, ticker=self.ticker, side=m.get("side"), decision_ts=m.get("decision_ts"), reason=reason, detail=detail[:400])
        self.ep.send({"v": link.VERSION, "type": "outcome", "decision_ts": int(m.get("decision_ts") or 0), "status": "BLOCKED",
                      "reason": reason, "intent_id": None, "filled": "0", "avg_price": None, "fee": None, "timing": None})

    def run(self, pending: list, halt: threading.Event) -> str:
        why: str | None = None
        next_watch = self.mono()
        while True:
            msgs, pending = pending + self.ep.wait(POLL_S), []
            orders = []
            for m in msgs:
                t = m["type"]
                if t == "health":
                    if not link.same(m["session"], self.token):
                        why = why or "violation: a health line with another session token"
                        continue
                    self.counts["health_lines"] += 1
                    self.view.on_health(m)
                elif t == "order":
                    orders.append((m, self.mono()))
                elif t == "fault":
                    why = why or f"the evaluator stopped the pilot: {m['why']}"[:300]
                elif t == "done":
                    why = why or "the market was reported"
                else:
                    why = why or f"violation: an unexpected {t!r} message"
            if self.ep.closed is not None:
                why = why or f"the link to the evaluator ended ({self.ep.closed})"
            if halt.is_set():
                why = why or "stopped by a signal"
            if why is None and self.view.void is not None:
                why = f"feed: {self.view.void}"
            stale = self.view.stale()
            if why is None and stale is not None:
                self.view.latch(stale)
                why = f"feed: {stale}"
            if why is None and any(handoff.stop_set(p) for p in self.stops):
                pilot_live._stop(self.led, "stop_switch")
                why = "the STOP switch was set"
            if why is None and self.ended is not None:
                why = self.ended(self.clock())
                if why is not None:
                    pilot_live._stop(self.led, "permission_ended")
            for m, got_ns in orders:
                self.counts["instructions"] += 1
                if why is not None:
                    self.counts["after_the_stop"] += 1
                    self._record(m, "pilot_stopped:sender", why)
                    continue
                v = order_violation(m, session=self.token, run_id=self.run_id, ticker=self.ticker, open_ms=self.open_ms, close_ms=self.close_ms,
                                    armed_ms=self.armed_ms, last_ts=self.last_ts, ceiling_ms=self.hand.ceiling_ms)
                own = None if v else self.mono_of(m["decision_ts"]) + self.hand.ceiling_ms * MS
                if v is None and abs(m["deadline_mono_ns"] - own) > link.CLOCK_AGREEMENT_MS * MS:
                    v = (f"the two processes' deadlines for one second differ by {abs(m['deadline_mono_ns'] - own) / 1e6:.1f} ms (more than "
                         f"{link.CLOCK_AGREEMENT_MS}): their clocks disagree")
                if v is not None:
                    why = f"violation: {v}"
                    self._record(m, "instruction_refused", v)
                    with self.led.tx():
                        self.led.journal("instruction_refused", {"run_id": self.run_id, "why": v, "decision_ts": m.get("decision_ts")})
                    continue
                why = self._act(m, got_ns, min(own, m["deadline_mono_ns"])) or why
            if why is None and self.clock() >= self.close_ms:
                why = "the market closed"
            if why is None and self.mono() >= next_watch:
                next_watch = self.mono() + WATCH_EVERY_S * 1_000_000_000
                self.notify("WATCHDOG=1")
                stopped = self.led.get_meta("pilot_stopped")
                if stopped in ("disarm", "restart"):
                    why = f"the pilot was stopped from outside ({stopped})"
                else:
                    try:
                        self.guard.check()
                    except pilot_keys.BindingRefused as e:
                        pilot_live._stop(self.led, pilot_keys.STOPPED)
                        why = f"key binding: {e}"[:300]
            if why is not None:
                self.view.latch(why)
                return why

    def _act(self, m: dict, got_ns: int, deadline: int) -> str | None:
        """One valid instruction: the deadline, then the capped session and the engine, then its outcome to the evaluator."""
        ts = m["decision_ts"]
        self.last_ts = ts
        timing = dict(received_after_ms=round((got_ns - self.mono_of(ts)) / 1e6, 3), margin_at_receipt_ms=round((deadline - got_ns) / 1e6, 3),
                      decided_after_ms=m["decided_ms"] - ts)
        if self.mono() > deadline:                               # never sent late, never waited for
            self.counts["late_at_the_sender"] += 1
            self._record(m, "late_at_the_sender", f"received {timing['received_after_ms']} ms after its second; the deadline had passed")
            self.timings.append(dict(timing, decision_ts=ts, status="late_at_the_sender"))
            return None
        self.hand.note_decided(ts, m["decided_ms"])
        self.hand.note_deadline(ts, deadline)
        d = Decision(ts=ts, ticker=m["ticker"], gates={}, skip=None, side=m["side"], count=Decimal(m["count"]), limit=Decimal(m["limit"]),
                     fair_value=Decimal(m["fair_value"]))
        self.counts["submitted_to_the_engine"] += 1
        marks: dict = {}                                         # each stage the order passed, on CLOCK_MONOTONIC (`Engine._stage`)
        engine = self.session.engine
        engine.on_stage = lambda name: marks.setdefault(name, self.mono())
        proofs = getattr(self.guard, "proofs", 0)
        first = not getattr(self.guard, "first_order_written", True)   # until an order may have left, each attempt is the first's
        try:
            out = self.session.on_decision(d, self.view.status(self.clock()))
        finally:
            engine.on_stage = None
        done_ns = self.mono()
        row = self.led.intent(out.intent_id) if out is not None and out.intent_id else None
        timing.update(answered_after_ms=round((done_ns - self.mono_of(ts)) / 1e6, 3), in_the_sender_ms=round((done_ns - got_ns) / 1e6, 3),
                      stages_after_ms={k: round((v - self.mono_of(ts)) / 1e6, 3) for k, v in marks.items()},
                      first_order_attempt=first, first_order_proof=getattr(self.guard, "proofs", 0) > proofs)
        self.timings.append(dict(timing, decision_ts=ts, status=None if out is None else out.status))
        with self.led.tx():
            self.led.journal("sender_timing", dict(timing, decision_ts=ts, status=None if out is None else out.status,
                                                   intent_id=None if out is None else out.intent_id))
        self.ep.send({"v": link.VERSION, "type": "outcome", "decision_ts": int(ts), "status": "BLOCKED" if out is None else str(out.status),
                      "reason": None if out is None else (out.reason or None), "intent_id": None if out is None else out.intent_id,
                      "filled": str(row["filled_count"]) if row is not None and row["filled_count"] is not None else "0",
                      "avg_price": avg_price(row), "fee": str(row["actual_fee"]) if row is not None and row["actual_fee"] is not None else None,
                      "timing": timing})
        if self.session.stopped:
            return f"the pilot stopped ({self.session.stopped})"
        return None

    def summary(self) -> dict:
        late = [t for t in self.timings if t.get("status") == "late_at_the_sender"]
        inside = [t["in_the_sender_ms"] for t in self.timings if t.get("in_the_sender_ms") is not None]
        return dict(self.counts, late=len(late), worst_in_the_sender_ms=max(inside) if inside else None, timings=self.timings[-50:],
                    note="times on this machine's CLOCK_MONOTONIC: received/answered after the scheduled second; in the sender from receipt to answer")
