"""31T, a market's cached status: what it cannot say is asked elsewhere, before anything is used up.

Kalshi documents (docs/KALSHI_API_NOTES.md, "Market status") that a market's `status` comes from a copy which "can lag the
exchange by a few seconds", and that an order sent in a pause of trading, or after its market closed, is refused with a
409. This engine never takes a 409 for an answer: the order stays unknown, its reservation held, everything halted. For
Stage B that is the one attempt spent, for the pilot its one run. Two things can be looked at first without guessing and
without a request at a decision:

  the exchange's own status   `GET /exchange/status`, for the market's own exchange shard (`kalshi_trading/shards.py`): at a
                              review, a preview and an execute of Stage B, at the pilot's preview and again in its arming
                              process before the hand-over
  the close time              of the same market answer, held against this machine's clock (Stage B; the pilot always did)

What neither can see is a pause that begins after the look, or a pause of this one market within the last few seconds: the
halt and the unknown order stay exactly as they were (`tests/test_status_lag.py`).

The documented schema (`ExchangeStatus`) is played by the stand-ins; the real exchange's answer has not been seen."""
import json
from decimal import Decimal as D

import pytest
import test_sender as tsd
from test_account_reads import NOTHING, armed_host, record, writes
from test_client import Transport
from test_pilot_funding import SAFE, authorizations, on_shard, one_order, untouched
from test_prodcheck_review import DATA, EXEC, Host, shown, signed
from test_sender import gates, undumpable_calls  # noqa: F401 - the sender's own fixtures

from kalshi_trading import kalshi_client as kc
from kalshi_trading import ledger as L
from kalshi_trading import shards
from kalshi_trading.engine import PermitError
from kalshi_trading.exchange import ExchangeError, MockExchange, RateLimited
from kalshi_trading.fees import FeeBook, FeeSchedule
from kalshi_trading.modes import pilot, prodcheck

STATUS, UNUSED = "/exchange/status", "the one attempt is not used"
OPEN = {"exchange_active": True, "trading_active": True, "intra_exchange_transfers_active": True}
TRADING_PAUSED, EXCHANGE_PAUSED = dict(OPEN, trading_active=False), dict(OPEN, exchange_active=False, trading_active=False)
ABSENT = object()


def status(top=OPEN, **rows) -> dict:
    """An answer: the flags at the top, and a record for each shard named: status(OPEN, _0=OPEN, _2=TRADING_PAUSED)."""
    return {**top, "exchange_index_statuses": [{"exchange_index": int(k[1:]), "description": k, **v} for k, v in rows.items()]}


class Says:
    def __init__(self, answer):
        self.answer, self.asked = answer, 0

    def exchange_status(self):
        self.asked += 1
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer


# ------------------------------------------------------------------------------------------------- the rule
@pytest.mark.parametrize("shard,answer", [
    (0, OPEN),                                                                # the list is absent: the top is shard 0's
    (0, dict(OPEN, exchange_index_statuses=None)),
    (0, status(OPEN, _0=OPEN, _1=EXCHANGE_PAUSED, _2=TRADING_PAUSED)),         # another shard's pause is not this market's
    (2, status(OPEN, _0=OPEN, _2=OPEN)),
    (2, status(TRADING_PAUSED, _0=TRADING_PAUSED, _2=OPEN)),                   # nor is shard 0's, for a market of shard 2
])
def test_a_shard_that_the_exchange_says_is_active_and_trading_takes_orders(shard, answer):
    api = Says(answer)
    assert shards.takes_orders(api, shard) is None and api.asked == 1          # one request


@pytest.mark.parametrize("shard,answer,which", [
    (0, TRADING_PAUSED, "trading is paused"), (0, EXCHANGE_PAUSED, "the exchange is not active"),
    (0, dict(OPEN, exchange_active=False), "the exchange is not active"),
    (0, status(OPEN, _0=TRADING_PAUSED), "trading is paused"),                # the answer's two statements of shard 0 differ: the worse one counts
    (0, status(TRADING_PAUSED, _0=OPEN), "trading is paused"),
    (2, status(OPEN, _0=OPEN, _2=TRADING_PAUSED), "trading is paused"),
    (2, status(OPEN, _0=OPEN, _2=dict.fromkeys(OPEN, False)), "the exchange is not active"),     # or its status could not be read: both are said
])
def test_a_false_flag_refuses_and_is_not_called_a_pause_for_certain(shard, answer, which):
    with pytest.raises(shards.NotReady) as e:
        shards.takes_orders(Says(answer), shard)
    said = str(e.value)
    assert f"does not show that shard {shard}, where this market trades, takes orders now: {which}" in said
    assert "every Thursday from 3:00 to 5:00 AM New York time" in said and "could not read its status" in said and "run the same command again later" in said


@pytest.mark.parametrize("shard,answer", [
    (2, OPEN), (2, dict(OPEN, exchange_index_statuses=None)),                 # no list: another shard's state is not known
    (2, status(OPEN, _0=OPEN, _1=OPEN)), (0, status(OPEN, _1=OPEN)),          # a list without this shard
    (2, dict(OPEN, exchange_index_statuses=status(_2=OPEN)["exchange_index_statuses"] * 2)),      # twice
    (2, dict(OPEN, exchange_index_statuses={"2": OPEN})), (2, dict(OPEN, exchange_index_statuses="all open")), (2, dict(OPEN, exchange_index_statuses=[])),
    (2, dict(OPEN, exchange_index_statuses=["x"])), (2, dict(OPEN, exchange_index_statuses=[None])),
    (2, dict(OPEN, exchange_index_statuses=[dict(OPEN, exchange_index="2")])), (1, dict(OPEN, exchange_index_statuses=[dict(OPEN, exchange_index=True)])),
    (2, status(OPEN, _2=OPEN)["exchange_index_statuses"][0]),                  # one shard's record in place of the answer
    (2, dict(OPEN, exchange_index_statuses=[dict(OPEN, exchange_index=2), {"exchange_active": True}])),        # another record of it cannot be read
    (0, {}), (0, {"exchange_active": True}), (0, {"trading_active": True}), (0, status({}, _0=OPEN)),
    (0, dict(OPEN, trading_active=None)), (0, dict(OPEN, trading_active=1)), (0, dict(OPEN, exchange_active="true")),
    (2, status(OPEN, _2={"exchange_active": True})), (2, status(OPEN, _2=dict(OPEN, trading_active="true"))), (2, status(OPEN, _2=dict(OPEN, exchange_active=1))),
    (0, []), (0, None),
])
def test_an_answer_that_does_not_tell_it_is_not_open(shard, answer):
    with pytest.raises(shards.NotReady, match="could not be told from the exchange's own status") as e:
        shards.takes_orders(Says(answer), shard)
    assert "not the same as open, so this is refused" in str(e.value)


@pytest.mark.parametrize("fault", [ExchangeError("read /exchange/status returned HTTP 503"), RateLimited("rate limited on read")])
def test_a_status_that_cannot_be_read_says_nothing_about_a_pause_and_refuses(fault):
    with pytest.raises(shards.NotReady) as e:
        shards.takes_orders(Says(fault), 0)
    assert "could not be read" in str(e.value) and "says nothing about a pause" in str(e.value) and "takes orders now" not in str(e.value)


def test_while_the_exchange_takes_no_orders_the_money_is_not_asked_for():
    """One balance request a second is all there is: none is spent on a market that could not be ordered in."""
    class Api(Says):
        def get_balance(self, exchange_index=None):
            raise AssertionError("asked")
    with pytest.raises(shards.NotReady, match="takes orders now"):
        shards.ready(Api(TRADING_PAUSED), 0, D("1"), "this")


# ------------------------------------------------------------------------------------------------- the client
def data_client(responses):
    tr = Transport(responses)
    return kc.KalshiClient("prod", "acct", "data-key-id", lambda m: "sig", transport=tr, clock=lambda: 1.0), tr


def test_the_status_is_read_at_the_read_host_with_no_parameter_and_handed_over_as_it_is():
    c, tr = data_client([(200, json.dumps(status(OPEN, _0=OPEN)).encode())])
    assert c.exchange_status() == status(OPEN, _0=OPEN)
    (method, host, path, _h, body), = tr.calls
    assert (method, host, path, body) == ("GET", kc.READ_HOSTS["prod"], "/trade-api/v2/exchange/status", None)


@pytest.mark.parametrize("code,body", [(500, TRADING_PAUSED), (503, EXCHANGE_PAUSED), (504, {}), (404, {"error": {"code": "not_found"}}), (429, {}), (401, {}),
                                       (200, []), (200, None), (203, OPEN)])
def test_only_a_200_with_an_object_is_an_answer_whatever_flags_another_one_carries(code, body):
    """ "Read the flags only from a 200 response": a 500, 503 or 504 can carry the same object with both flags false, and "in
    neither case does it mean the exchange is paused"."""
    c, _ = data_client([(code, json.dumps(body).encode())])
    with pytest.raises(ExchangeError) as e:
        c.exchange_status()
    assert isinstance(e.value, RateLimited) is (code == 429)
    with pytest.raises(shards.NotReady, match="could not be read"):
        shards.takes_orders(data_client([(code, json.dumps(body).encode())])[0], 0)


def test_the_data_key_alone_asks_it_also_for_a_review():
    calls = []

    def transport(method, host, path, headers, body, handoff=None):
        calls.append((headers["KALSHI-ACCESS-KEY"], method, path))
        return 200, json.dumps(OPEN).encode()
    data = kc.KalshiClient("prod", "prod-key-a-sub0", DATA, lambda m: "sig", transport=transport)
    ex = kc.KalshiClient("prod", "prod-key-b-sub0", EXEC, lambda m: "sig", transport=transport, key_role="execution", data_key_id=DATA)
    for api in (kc.TwoKeyClient(data, ex), kc.ReviewClient(data, ex)):
        del calls[:]
        assert api.exchange_status() == OPEN and calls == [(DATA, "GET", "/trade-api/v2/exchange/status")]
    with pytest.raises(PermitError, match="data key's to sign"):
        kc.KalshiClient("prod", "prod-key-b-sub0", EXEC, lambda m: "sig", transport=transport, key_role="execution", data_key_id=DATA).exchange_status()
    data.reads = kc.RECOVERY_READS                                            # a recovery never asks it
    with pytest.raises(PermitError, match="only reads, and only what its command needs"):
        data.exchange_status()


# ------------------------------------------------------------------------------------------------- Stage B, as its owner runs it
@pytest.fixture
def host(tmp_path, monkeypatch):
    return Host(tmp_path, monkeypatch)


def iso(ms: int) -> str:
    from datetime import datetime, timezone
    return datetime.fromtimestamp(ms / 1000, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def closes(host, in_s):
    """The stand-in's market closes `in_s` seconds from now, by the rig's clock (ABSENT: it shows no close time)."""
    if in_s is ABSENT:
        host.k.market.pop("close_time")
    else:
        host.k.market["close_time"] = iso(host.k.clock() // 1000 * 1000 + in_s * 1000)


WRONG = [
    ("trading is paused on the market's shard", lambda h: h.k.paused.update({0: "trading"}), "takes orders now: trading is paused"),
    ("the whole exchange is paused", lambda h: h.k.paused.update({i: "exchange" for i in range(4)}), "takes orders now: the exchange is not active"),
    ("the status cannot be read", lambda h: h.k.faults.update({(DATA, "GET", STATUS): 503}), "could not be read"),
    ("the status is not one that is documented", lambda h: h.k.raw.update({("GET", STATUS): lambda q: (200, b'{"status": "ok"}')}), "could not be told from the exchange's own status"),
    ("the market closes within the minute", lambda h: closes(h, 59), "has passed, or comes within a minute"),
    ("the market closed, and its copy still says active", lambda h: closes(h, -5), "has passed, or comes within a minute"),
    ("the market shows no close time", lambda h: closes(h, ABSENT), "close time could not be read from the exchange's answer"),
    ("its close time is not one", lambda h: h.k.market.update(close_time="soon"), "close time could not be read from the exchange's answer"),
]
NAMES = [w[0] for w in WRONG]


@pytest.mark.parametrize("name,change,words", WRONG, ids=NAMES)
def test_a_review_refuses_and_stores_nothing(host, name, change, words):
    change(host)
    before, n = host.state(), len(host.k.log)
    rc, out, err = host.review()
    assert rc == 2 and out.startswith("REVIEW ONLY: REFUSED") and words in out and UNUSED in out, out + err
    assert host.state() == before and not writes(host, n)
    assert not [1 for kid, _m, p, *_ in host.k.log[n:] if p == "/portfolio/balance" and kid == DATA]     # refused before the one balance request a second is used


@pytest.mark.parametrize("name,change,words", WRONG, ids=NAMES)
def test_a_preview_refuses_and_stores_no_approval(host, name, change, words):
    armed_host(host)
    change(host)
    n = len(host.k.log)
    rc, text = host.preview_now()
    assert rc == 2 and words in text and UNUSED in text, text
    assert record(host) == NOTHING and not writes(host, n) and not host.term.shown


@pytest.mark.parametrize("name,change,words", WRONG, ids=NAMES)
def test_an_execute_refuses_before_its_approval_is_used_and_once_it_is_over_the_same_approval_sends(host, name, change, words):
    """The exchange was open at the preview and is not at the execute. Nothing is used up, nothing halts, and the owner may
    try again while the approval is still good."""
    armed_host(host)
    rc, p = host.preview_now("0.15")
    assert rc == 0, p
    market = dict(host.k.market)
    change(host)
    n = len(host.k.log)
    rc, out, err = host.execute("kt-exec", p["approval_phrase"])
    assert rc == 2 and words in err and UNUSED in err, out + err
    assert record(host) == dict(NOTHING, armed=1, approvals=1) and not writes(host, n)
    host.k.paused.clear(), host.k.faults.clear(), host.k.raw.clear()
    host.k.market = market
    rc, out, err = host.execute("kt-exec", p["approval_phrase"])
    assert rc == 0 and record(host)["intents"] == [L.FILLED], out + err
    assert [x[2] for x in writes(host, n)] == ["/portfolio/events/orders"]


def closes_beside_the_look(monkeypatch, host, more: bool):
    """The market closes at the first whole second that is `more` than a minute after the very reading of the clock that the look is
    given, or at the second before that one: how fast this machine is decides nothing."""
    real = prodcheck._terms

    def look(api, fees, ticker, side, count, limit, now_ms):
        host.k.market["close_time"] = iso((now_ms + prodcheck.CLOSING_WITHIN_MS) // 1000 * 1000 + 1000 * more)
        return real(api, fees, ticker, side, count, limit, now_ms)
    monkeypatch.setattr(prodcheck, "_terms", look)


def test_a_review_refuses_a_close_one_second_nearer_than_one_it_accepts(host, monkeypatch):
    closes_beside_the_look(monkeypatch, host, False)
    rc, out, err = host.review()
    assert rc == 2 and "has passed, or comes within a minute" in out, out + err


def test_the_exchange_is_asked_right_before_the_money_and_the_review_says_what_was_checked(host, monkeypatch):
    closes_beside_the_look(monkeypatch, host, True)
    n = len(host.k.log)
    rc, out, err = host.review()
    assert rc == 0, out + err
    assert [x[:3] for x in signed(host.k.log[n:])[-2:]] == [("data", "GET", STATUS), ("data", "GET", "/portfolio/balance")]
    said = " ".join(shown(out)["checks"]) if "checks" in shown(out) else out
    assert "it takes orders on the market's own exchange shard now" in said and "a pause after this reading is not seen" in said
    assert "its close time more than a minute away by this machine's clock" in said


def test_a_pause_of_another_shard_is_not_this_markets(host):
    host.k.paused.update({1: "trading", 2: "trading", 3: "exchange"})
    rc, out, err = host.review()
    assert rc == 0, out + err


@pytest.mark.parametrize("pause,code", [("trading", "trading_is_paused"), ("exchange", "exchange_is_paused")])
def test_why_it_is_asked_without_it_the_exchanges_refusal_spends_the_one_attempt(host, monkeypatch, pause, code):
    """As every build before this one: the market reads `active`, the order is put on record and sent, the exchange refuses
    it in its pause, and this engine, which takes no 409 for an answer, holds the order as unknown and halts."""
    monkeypatch.setattr(shards, "takes_orders", lambda api, shard: None)
    armed_host(host)
    rc, p = host.preview_now("0.15")
    assert rc == 0, p
    host.k.paused[0] = pause
    n = len(host.k.log)
    rc, out, err = host.execute("kt-exec", p["approval_phrase"])
    assert [(x[2], x[5]) for x in writes(host, n)] == [("/portfolio/events/orders", 409)], out + err
    was = record(host)
    assert was["intents"] == [L.UNKNOWN] and was["halted"] and was["charged"] > 0 and was["witness"] == 1 and host.k.fills == []
    host.k.paused.clear()
    rc, text = host.preview_now("0.15")
    assert rc == 2 and "one attempt" in text, text


# ------------------------------------------------------------------------------------------------- the BTC pilot
def paused(w):
    w.ex.paused = True


PILOT_WRONG = [
    ("trading is paused", paused, "takes orders now: trading is paused"),
    ("the status cannot be read", lambda w: w.status["data"].update(exchange_status=503), "could not be read"),
    ("the limit refuses the read", lambda w: w.status["data"].update(exchange_status=429), "says nothing about a pause"),
]


@pytest.mark.parametrize("name,change,words", PILOT_WRONG, ids=[x[0] for x in PILOT_WRONG])
def test_the_pilots_preview_refuses_and_stores_no_authorization(tmp_path, gates, name, change, words):  # noqa: F811
    w = on_shard(tsd.World(tmp_path))
    change(w)
    with pytest.raises(pilot.PilotBlocked) as e:
        w.preview()
    assert words in str(e.value) and "exchange shard: " in str(e.value) and SAFE in str(e.value)
    assert ("data", "get_balance") not in w.calls and authorizations(w) == [] and untouched(w)


@pytest.mark.parametrize("name,change,words", PILOT_WRONG, ids=[x[0] for x in PILOT_WRONG])
def test_the_arming_process_asks_again_before_its_hand_over_and_the_same_approval_arms_once_it_is_over(tmp_path, gates, name, change, words):  # noqa: F811
    w = on_shard(tsd.World(tmp_path))
    p = w.preview()
    change(w)
    n = len(w.calls)
    with pytest.raises(pilot.PilotBlocked) as e:
        w.run(p)
    assert words in str(e.value) and SAFE in str(e.value)
    assert w.calls[-1] == ("data", "exchange_status") and not [c for c in w.calls[n:] if c[1] == "get_balance"]
    assert untouched(w) and authorizations(w) == ["open"]
    w.ex.paused = False
    w.status["data"].clear()
    n = len(w.calls)
    one_order(w, p)
    assert w.ex.create_calls == 1 and authorizations(w) == ["used"]
    assert [c[1] for c in w.calls[n:]].count("exchange_status") == 1           # before the hand-over; never at the arm or at a decision


def test_a_pause_that_begins_after_the_look_is_met_as_before_one_order_unknown_and_a_halt(tmp_path, gates):  # noqa: F811
    """What no look can see. The order leaves, the exchange refuses it, and the engine keeps it as unknown with its whole
    reservation, halts and sends nothing more: nothing about that is loosened by having asked first."""
    w = on_shard(tsd.World(tmp_path))
    p = w.preview()
    real = w.ex.create_order
    w.ex.create_order = lambda req, handoff=None: (setattr(w.ex, "paused", True), real(req, handoff))[1]
    one_order(w, p)
    led = w.ledger()
    try:
        assert [i["status"] for i in led.intents()] == [L.UNKNOWN] and led.halted() and w.ex.create_calls == 1
    finally:
        led.close()


def test_the_mock_says_it_as_documented_and_refuses_an_order_in_its_pause():
    ex = MockExchange()
    assert shards.takes_orders(ex, 0) is None and shards.takes_orders(ex, 3) is None
    ex.paused = True
    with pytest.raises(shards.NotReady, match="trading is paused"):
        shards.takes_orders(ex, 0)


def test_a_close_exactly_a_minute_away_is_too_near_and_a_millisecond_more_is_not():
    """The rule on its own, at its edge, on the mock: the clock is the one the ledger keeps."""
    ex = MockExchange(cash=D("10"))
    close = 1_800_000_000_000
    ex.add_market("KXHIGHNY-TEST-1", category="Climate and Weather", close_ts=close, fee_type="quadratic", fee_multiplier="1")
    fees = FeeBook([FeeSchedule("KXHIGHNY", D("0.07"), "made up for this test", "n/a", verified=True)], membership_confirmed=True)
    assert prodcheck.CLOSING_WITHIN_MS == 60_000
    assert prodcheck._terms(ex, fees, "KXHIGHNY-TEST-1", "yes", "1", "0.05", close - 60_001)["ticker"] == "KXHIGHNY-TEST-1"
    for now in (close - 60_000, close - 1, close, close + 86_400_000):
        with pytest.raises(prodcheck.CheckRefused, match="has passed, or comes within a minute"):
            prodcheck._terms(ex, fees, "KXHIGHNY-TEST-1", "yes", "1", "0.05", now)
