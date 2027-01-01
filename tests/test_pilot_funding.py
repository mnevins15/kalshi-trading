"""31T: the BTC pilot looks at the money on its market's exchange shard, by Stage B's own rule (`kalshi_trading/shards.py`,
test_shard_funding.py), before anything is armed, reserved or sent.

Kalshi pays an order sent through the API from the market's own exchange shard and from no other. The pilot's market
need not be on the shard that paid Stage B (documented: 2 is "Crypto and Commodities", 0 "all other categories"; which
one KXBTC15M is on is not stated), and the whole account's balance, which the execution key's own read shows, says
nothing about one shard. So the data key reads the market's shard twice: at the preview, and in the arming process
before it hands over to the evaluator. It must cover the WHOLE cap of $5.00. Never at a decision: nothing of the 300 ms
is spent on it, and nothing of the two seconds of the arm.

Three layers: the rule through the two real clients on the strict stand-in; the sender's preview and run on the
in-process mock; one run through real processes and TLS (the positive path with its shards is test_sender_e2e.py's).
Everything here is made up: no key, no exchange, no money."""
import json
import os
import time
from dataclasses import replace
from decimal import Decimal as D

import pytest
import test_pilot_keys as tpk
import test_pilot_live as tpl
import test_sender as tsd
import test_sender_e2e as e2e
from test_pilot_live import gates_open  # noqa: F401 - the in-process pilot's own fixture
from test_sender import gates, undumpable_calls  # noqa: F401 - the sender's own fixtures

from kalshi_trading import ledger as L
from kalshi_trading.engine import NotYet
from kalshi_trading.exchange import MarketInfo, MockExchange, RateLimited
from kalshi_trading.kalshi_client import OWNER_BALANCE_SPACING_MS, BalanceSpacing, BalanceStampUnusable
from kalshi_trading.modes import link, pilot, pilot_run, sender
from kalshi_trading.strategy_a import lookback

BTC, BALANCE = tpl.BTC, "/portfolio/balance"
CAP = pilot.PILOT_TOTAL_CAP
WORDS = "does not cover the pilot's whole cap of $5"
SAFE = "Nothing was armed, reserved or sent"


# ------------------------------------------------------------------------------------------------- the rule, on the two real clients
def test_the_data_key_alone_reads_the_markets_own_shard_and_exactly_the_whole_cap_is_enough(tmp_path):
    w = tpk.World(tmp_path)
    w.k.shard_money = {0: D("1000"), 2: D("5.0000"), 3: D("1000")}
    n = len(w.k.log)
    assert pilot.funded(w.api, 2, 77) == (2, CAP, 77) and CAP == D("5.00")
    assert [(kid, m, p, q) for kid, m, p, q, _b, _s in w.k.log[n:]] == [(tpk.DATA, "GET", "/exchange/status", {}),
                                                                        (tpk.DATA, "GET", BALANCE, {"subaccount": "0", "exchange_index": "2"})]
    w.k.shard_money[2] = D("4.9999")                                 # a hundredth of a cent short: one order would pass, the pilot would not
    with pytest.raises(pilot.PilotBlocked) as e:
        pilot.funded(w.api, 2, 77)
    assert WORDS in str(e.value) and "exchange shard 2" in str(e.value) and SAFE in str(e.value)
    assert "4.99" not in str(e.value) and "1000" not in str(e.value)     # no balance is ever shown


@pytest.mark.parametrize("name,change,words", [
    ("the shard was never funded", lambda k: setattr(k, "shard_money", {0: D("1000")}), WORDS),
    ("the exchange passes over the shard parameter", lambda k: (setattr(k, "shard_money", {0: D("1000"), 2: D("1")}), setattr(k, "shard_parameter_ignored", True)), WORDS),
    ("the answer is an error", lambda k: k.faults.update({(tpk.DATA, "GET", BALANCE): 503}), "could not be read"),
    ("the key may not read it", lambda k: k.faults.update({(tpk.DATA, "GET", BALANCE): 403}), "could not be read"),
    ("the answer is in cents only", lambda k: k.raw.update({("GET", BALANCE): lambda q: (200, b'{"balance": 50000}')}), "could not be read"),
    ("the answer's list is in cents", lambda k: k.raw.update({("GET", BALANCE): lambda q: (200, json.dumps(
        {"balance_dollars": "500.0000", "balance_breakdown": [{"exchange_index": 2, "balance": 50000}]}).encode())}), "could not be read"),
    ("the limit refused it", lambda k: k.faults.update({(tpk.DATA, "GET", BALANCE): 429}), "says nothing about the money"),
])
def test_a_shard_that_is_not_shown_to_hold_the_whole_cap_refuses(tmp_path, name, change, words):
    w = tpk.World(tmp_path)
    w.k.shard_money = {2: D("1000")}
    change(w.k)
    with pytest.raises(pilot.PilotBlocked) as e:
        pilot.funded(w.api, 2, 0)
    assert words in str(e.value) and SAFE in str(e.value) and "1000" not in str(e.value) and "500" not in str(e.value)


@pytest.mark.parametrize("shard", [None, "2", True, 2.0])
def test_a_preview_that_names_no_shard_asks_nothing_and_refuses(tmp_path, shard):
    w = tpk.World(tmp_path)
    n = len(w.k.log)
    with pytest.raises(pilot.PilotBlocked, match="names no exchange shard for its market: run a new preview"):
        pilot.funded(w.api, shard, 0)
    assert len(w.k.log) == n


@pytest.mark.parametrize("fault,words", [(NotYet("the balance was asked 300 ms ago"), "was not read: the balance limit of one request a second"),
                                         (RateLimited("429"), "was not read: the balance limit of one request a second"),
                                         (BalanceStampUnusable("the stamp file cannot be used"), "could not be read")])
def test_a_request_this_machine_did_not_make_is_no_reading_either(fault, words):
    class Api(MockExchange):
        def get_balance(self, exchange_index=None):
            raise fault
    with pytest.raises(pilot.PilotBlocked) as e:
        pilot.funded(Api(), 0, 0)
    assert words in str(e.value) and SAFE in str(e.value)


# ------------------------------------------------------------------------------------------------- what counts at the arm
def test_at_the_arm_only_a_fresh_reading_of_the_same_shard_for_the_whole_cap_counts():
    class Api(MockExchange):
        asked = 0

        def get_balance(self, exchange_index=None):
            self.asked += 1
            return D("100")
    now, api = 1_000_000, Api()
    good = pilot.Funded(2, CAP, now)
    pilot._still_funded(api, 2, {"exchange_shard": 2}, good, now + pilot.FUNDED_WITHIN_MS)          # 60 s old: still counts
    assert api.asked == 0
    pilot._still_funded(api, 2, {"exchange_shard": 2}, None, now)                                   # none was given: read here, once
    assert api.asked == 1
    for money, at in ((good, now + pilot.FUNDED_WITHIN_MS + 1), (good, now - 1), (pilot.Funded(3, CAP, now), now), (pilot.Funded(2, D("4.99"), now), now)):
        with pytest.raises(pilot.PilotBlocked, match="for another shard or amount, or too long ago") as e:
            pilot._still_funded(api, 2, {"exchange_shard": 2}, money, at)
        assert SAFE in str(e.value)
    for stored in ({}, {"exchange_shard": None}, {"exchange_shard": "2"}, {"exchange_shard": True}, {"exchange_shard": 0}):
        with pytest.raises(pilot.PilotBlocked, match="preview again") as e:
            pilot._still_funded(api, 2 if stored.get("exchange_shard") is not True else 1, stored, good, now)
        assert SAFE in str(e.value)
    assert api.asked == 1                                            # nothing of that asked the exchange


# ------------------------------------------------------------------------------------------------- the sender, on the in-process mock
def on_shard(w, *, market=2, money=None):
    """The world's exchange as one with several shards: its Bitcoin market shows `market`, `money` is what each holds."""
    w.shard, w.money = market, {0: D("1000"), 2: D("5.00")} if money is None else money
    real = type(w.ex).get_market

    def get_market(ticker) -> MarketInfo:
        m = real(w.ex, ticker)
        return replace(m, exchange_index=w.shard, shard_note="as this test says") if ticker == BTC else m
    w.ex.get_market = get_market
    w.ex.get_balance = lambda exchange_index=None: (sum(w.money.values(), D(0)) if exchange_index is None else w.money.get(exchange_index, D(0)))
    return w


def authorizations(w) -> list:
    led = L.Ledger(os.path.join(w.state, "pilot.db"), readonly=True)
    try:
        return ["used" if r["consumed_ts"] else "revoked" if r["revoked_ts"] else "open" for r in led.db.execute("SELECT * FROM authorizations ORDER BY rowid")]
    finally:
        led.close()


def untouched(w) -> bool:
    """Nothing armed, reserved or sent: as the sender's own ledger has it, and as the exchange saw it."""
    led = L.Ledger(os.path.join(w.state, "pilot.db"), readonly=True)
    try:
        return not led.intents() and not led.get_meta("pilot_armed") and not led.get_meta("pilot_stopped") and w.ex.create_calls == 0
    finally:
        led.close()


def test_the_preview_names_the_shard_says_it_covers_the_cap_and_asks_for_it_last(tmp_path, gates):  # noqa: F811
    w = on_shard(tsd.World(tmp_path))
    n = len(w.calls)
    p = w.preview()
    assert p["exchange_shard"] == 2 and p["that_shard_now"] == "takes orders, and the money there covers the whole cap of $5.00; read again before the arm"
    assert w.calls[-1] == ("data", "get_balance") and w.calls[n:].count(("data", "get_balance")) == 1
    assert w.calls[n:].count(("execution", "get_balance")) == 1          # its own proof, as before: nothing else of the execution key's
    assert "1000" not in json.dumps(p) and authorizations(w) == ["open"]


@pytest.mark.parametrize("name,change,words", [
    ("the market shows no shard", lambda w: setattr(w, "shard", None), "could not be told from the exchange's answers"),
    ("the money is on other shards", lambda w: setattr(w, "money", {0: D("1000"), 1: D("1000"), 3: D("1000")}), WORDS),
    ("the shard is a cent short", lambda w: setattr(w, "money", {2: D("4.99")}), WORDS),
    ("the limit refuses the read", lambda w: w.status["data"].update(get_balance=429), "says nothing about the money"),
    ("the read fails", lambda w: w.status["data"].update(get_balance=500), "could not be read"),
])
def test_a_preview_refuses_and_stores_no_authorization(tmp_path, gates, name, change, words):  # noqa: F811
    w = on_shard(tsd.World(tmp_path))
    change(w)
    with pytest.raises(pilot.PilotBlocked) as e:
        w.preview()
    assert words in str(e.value) and SAFE in str(e.value) and "1000" not in str(e.value)
    assert authorizations(w) == [] and untouched(w)


def one_order(w, p):
    """The sender run to its end with one instruction at the market's second second."""
    peer = tsd.Peer(w, hold=True)
    t, box = tsd.start(w, p, peer)
    tsd.at_open(w, 1.0)
    peer.todo.put(dict(second_s=w.open_s + 1))
    end = time.monotonic() + 10
    while not peer.outcomes() and "error" not in box and time.monotonic() < end:
        time.sleep(0.01)
    peer.todo.put(lambda pr: {"v": link.VERSION, "type": "done", "session": pr.hello["session"], "result": None})
    return tsd.finish(w, t, box, peer)


@pytest.mark.parametrize("name,change,words", [
    ("the money left the shard", lambda w: w.money.update({2: D("4.9999")}), WORDS),
    ("the read fails", lambda w: w.status["data"].update(get_balance=500), "could not be read"),
    ("the limit refuses the read", lambda w: w.status["data"].update(get_balance=429), "says nothing about the money"),
])
def test_the_run_looks_again_before_its_hand_over_and_the_same_approval_arms_once_the_money_is_back(tmp_path, gates, name, change, words):  # noqa: F811
    w = on_shard(tsd.World(tmp_path))
    p = w.preview()
    change(w)
    n = len(w.calls)
    with pytest.raises(pilot.PilotBlocked) as e:
        w.run(p)
    assert words in str(e.value) and SAFE in str(e.value) and "1000" not in str(e.value)
    assert not os.path.exists(w.sock)                                # before the link: no evaluator was ever asked for
    assert w.calls[-1] == ("data", "get_balance") and ("execution", "get_balance") not in w.calls[n:]
    assert untouched(w) and authorizations(w) == ["open"]            # nothing of it is used up
    w.money[2] = D("5.00")                                           # put right, as the owner would on Kalshi's website
    w.status["data"].clear()
    n = len(w.calls)
    out = one_order(w, p)["out"]
    assert w.ex.create_calls == 1 and authorizations(w) == ["used"] and out
    asked = [c for c in w.calls[n:] if c[1] == "get_balance"]
    assert asked == [("data", "get_balance"), ("execution", "get_balance"), ("execution", "get_balance")]   # the shard, the arm's proof, the first order's


def test_a_market_that_reads_on_another_shard_at_the_arm_is_refused_though_both_shards_are_rich(tmp_path, gates):  # noqa: F811
    """What the owner approved names the shard. The sender reads that shard's money, and the arm's own reading of the
    market says it is on another one: nothing is armed, and a new preview is needed."""
    w = on_shard(tsd.World(tmp_path), money={0: D("1000"), 2: D("1000"), 3: D("1000")})
    p = w.preview()
    w.shard = 3
    peer = tsd.Peer(w)
    t, box = tsd.start(w, p, peer)
    tsd.finish(w, t, box, peer)
    assert isinstance(box.get("error"), pilot.PilotBlocked), box
    assert "arm refused: exchange shard: this preview shows shard 2 for its market, and the exchange now shows 3: preview again" in str(box["error"])
    assert untouched(w) and authorizations(w) == ["revoked"]


def test_a_preview_made_by_a_build_without_the_check_is_refused_before_the_hand_over(tmp_path, gates):  # noqa: F811
    w = on_shard(tsd.World(tmp_path))
    p = w.preview()
    led = L.Ledger(os.path.join(w.state, "pilot.db"), writer=True, clock=w.clock)
    row = led.db.execute("SELECT preview FROM authorizations WHERE run_id=?", (p["run_id"],)).fetchone()
    older = {k: v for k, v in json.loads(row["preview"]).items() if k not in ("exchange_shard", "that_shard_now")}
    with led.tx() as db:
        db.execute("UPDATE authorizations SET preview=? WHERE run_id=?", (json.dumps(older), p["run_id"]))
    led.close()
    n = len(w.calls)
    with pytest.raises(pilot.PilotBlocked, match="names no exchange shard for its market: run a new preview"):
        w.run(p)
    assert ("data", "get_balance") not in w.calls[n:] and not os.path.exists(w.sock) and untouched(w)


def test_the_senders_reading_waits_its_second_out_before_the_hand_over_not_inside_the_arm(tmp_path, gates, monkeypatch):  # noqa: F811
    """`BalanceSpacing.wait_out`: called after the shard's reading and before the socket exists, and the arm's own proof
    then finds the second free."""
    w = on_shard(tsd.World(tmp_path))
    p = w.preview()
    seen = []
    real = sender.owner_balance_spacing

    def spacing(path, **kw):
        sp = real(path, **kw)
        sp.wait_out = lambda: seen.append((os.path.exists(w.sock), [c for c in w.calls if c[1] == "get_balance"][-1]))
        return sp
    monkeypatch.setattr(sender, "owner_balance_spacing", spacing)
    one_order(w, p)
    assert seen == [(False, ("data", "get_balance"))] and w.ex.create_calls == 1


def test_wait_out_waits_the_rest_of_the_spacing_once_and_never_more_than_it_may(tmp_path):
    now, slept = [5_000_000_000], []

    def sleep(s):
        slept.append(round(s, 3))
        now[0] += int(s * 1e9)
    sp = BalanceSpacing(str(tmp_path / "stamp"), spacing_ms=OWNER_BALANCE_SPACING_MS, wait_s=1.5, from_answer=True, mono=lambda: now[0], sleep=sleep, boot_id="b")
    sp.wait_out()                                                    # nothing was asked this boot: nothing to wait for
    assert slept == [] and not os.path.exists(tmp_path / "stamp") or os.path.getsize(tmp_path / "stamp") == 0
    sp.take()
    now[0] += 400_000_000                                            # its answer took 0.4 s
    sp.answered()
    now[0] += 50_000_000
    sp.wait_out()
    assert slept == [1.2] and sp.waited_s == pytest.approx(1.2)
    sp.wait_s = 0.0                                                  # as after the arm: the proof's own request may not wait
    sp.take()
    with pytest.raises(NotYet):
        sp.take()
    sp.wait_out()                                                    # may not wait at all now: it does not
    assert slept == [1.2]


# ------------------------------------------------------------------------------------------------- the in-process pilot and the rehearsals
def test_the_in_process_pilot_of_the_tests_looks_before_it_arms_as_well(tmp_path, monkeypatch, gates_open):  # noqa: F811
    """`pilot_live.start` is the path without the isolated sender (refused outside a test's stand-in feeds)."""
    monkeypatch.setattr(lookback, "REQUIRED", {})                    # as test_pilot_live.py does for its made-up worlds
    w = on_shard(tpl.PilotWorld(tmp_path))
    p = w.preview()
    assert p["exchange_shard"] == 2
    w.money[2] = D("4.99")
    n = len(w.calls)
    with pytest.raises(pilot.PilotBlocked, match="does not cover the pilot's whole cap"):
        w.start(p, lambda a: True)
    assert w.calls[-1] == ("data", "get_balance") and ("execution", "get_balance") not in w.calls[n:]
    assert untouched(w) and authorizations(w) == ["open"]


def test_a_rehearsal_on_the_mock_exchange_makes_the_same_check_at_its_preview_and_at_its_arm(tmp_path):
    from kalshi_trading.modes import standin
    r = pilot_run.Rehearsal(standin.scenario(), str(tmp_path / "a"), standin.ScriptedStrategy, ticker=standin.TICKER, label="test")
    try:
        r.ex.cash = D("4.99")
        with pytest.raises(pilot.PilotBlocked, match="does not cover the pilot's whole cap"):
            r.start()
        assert not r.ledger.intents() and r.ex.create_calls == 0
    finally:
        r.close()


# ------------------------------------------------------------------------------------------------- real processes, TLS, the strict stand-in
def test_money_that_left_the_markets_shard_refuses_the_real_sender_and_the_same_approval_sends_once_it_is_back(tmp_path, monkeypatch):
    """The preview saw $5.00 on the market's shard. Before the run the money is moved to another one: the sender process
    refuses before it opens its socket, sends nothing and uses nothing up. Moved back, the same approval arms, and its
    one order is paid from that shard."""
    pytest.importorskip("cryptography")                              # the stand-in checks real signatures (tests/required/signing.txt)
    r = e2e.Rig(tmp_path, monkeypatch, lead_s=30.0)
    try:
        feed = r.feed_owner({"orders": [{"at": 1, "until_sent": 5}]})
        p = r.preview()
        assert p["exchange_shard"] == 2 and r.posts() == []
        r.venue.shard_money = {0: D("65"), 2: D("0")}
        log = e2e.ended(s := r.sender(p["run_id"], p["approval_phrase"], name="poor"))
        assert s.returncode not in (0, None) and "exchange shard 2" in log and WORDS in log and SAFE in log, log
        assert '"listening"' not in log and r.posts() == [] and "65" not in log.replace(p["run_id"], "")
        led = r.ledger()
        try:
            assert not led.intents() and not led.get_meta("pilot_armed") and not led.get_meta("pilot_stopped")
        finally:
            led.close()
        r.venue.shard_money = {0: D("60"), 2: D("5.00")}
        log = e2e.ended(s := r.sender(p["run_id"], p["approval_phrase"], name="funded"))
        got = e2e.result(feed)
        assert s.returncode == 0 and got["accepted"] and len(r.posts()) == 1 and r.posts()[0][2] == 201, log
        assert r.venue.shard_money[0] == D("60") and D("4") < r.venue.shard_money[2] < D("5")       # paid from the market's own shard
    finally:
        r.close()
