"""Prompt 30: Stage B looks at the money on the market's exchange shard before anything is stored.

Kalshi keeps an account's money per exchange shard, and "An order sent through the API is not funded from your other
balances: its subaccount must already hold enough on the market's shard, or the order is rejected" (Exchange Sharding
and Balances, read 1 January 2027; docs/KALSHI_API_NOTES.md, "Exchange shards"). The exchange's refusal
(`404 insufficient_shard_balance`, `400 insufficient_balance`) costs no money, but it comes after the order is on
record, and Stage B has one attempt. So a review, a preview and an execute read the market's shard and the account's
available balance there, with the data key, and refuse before anything is stored where the shard is not known, the
balance cannot be read, or it does not cover the order's maximum total cost. What the shard holds is taken from two
statements of the same answer, the balance asked for that shard and that shard's row in the answer's list of every shard,
and both must cover the order: were the parameter ever passed over, the first would be every shard's money together.

Three layers: the rule that tells a market's shard from the exchange's objects; the client's two reads on scripted
answers; Stage B as its owner runs it, on the migrated-server rig and the strict stand-in (`tests/strict_kalshi.py`).
Nothing here reaches an exchange: every key is a made-up id, every answer is the stand-in's. What the real exchange
serves in these fields has not been seen by this build."""
import json
from decimal import Decimal as D

import pytest

from kalshi_trading import kalshi_client as kc, ledger as L
from kalshi_trading.exchange import ExchangeError, MockExchange
from kalshi_trading.modes import prodcheck
from test_account_reads import NOTHING, armed_host, record, writes
from test_client import Transport
from test_prodcheck_review import DATA, EXEC, SECRET, Host, shown, signed

BALANCE = "/portfolio/balance"
NOT_TOLD = "exchange shard this market trades on could not be told"
NOT_READ = "could not be read"
NOT_COVERED = "does not cover this order's maximum total cost"
UNUSED = "the one attempt is not used"
ABSENT = object()


# ------------------------------------------------------------------------------------------------- the rule
def obj(v):
    return {} if v is ABSENT else {"exchange_index": v}


@pytest.mark.parametrize("market,event,series,shard,note", [
    (0, 0, 0, 0, "market 0, event 0, series 0"),
    (2, 2, 2, 2, "market 2, event 2, series 2"),
    (3, ABSENT, ABSENT, 3, "market 3, event absent, series absent"),          # the market's own value is the authority
    (ABSENT, 1, 1, 1, "market absent, event 1, series 1"),                    # its event's stands in: one shard per event
    (0, 0, 2, 0, "market 0, event 0, series 2"),                              # the series says where NEW events go: decides nothing
    (0, 0, "x", 0, "market 0, event 0, series not a whole number"),
    (ABSENT, ABSENT, 2, None, "market absent, event absent, series 2"),       # the series alone does not tell it
    (ABSENT, ABSENT, ABSENT, None, "market absent, event absent, series absent"),
    (0, 2, 0, None, "market 0, event 2, series 0"),                           # the market and its event differ
    ("0", 0, 0, None, "market not a whole number, event 0, series 0"),        # shown, and not a whole number: never the event's
    (None, 0, 0, None, "market not a whole number, event 0, series 0"),
    (0.0, 0, 0, None, "market not a whole number, event 0, series 0"),
    (True, 1, 1, None, "market not a whole number, event 1, series 1"),
    (False, 0, 0, None, "market not a whole number, event 0, series 0"),
    (-1, 0, 0, None, "market not a whole number, event 0, series 0"),         # -1 is an order's "route it for me", not a shard
    (0, "0", 0, None, "market 0, event not a whole number, series 0"),
    (0, None, 0, None, "market 0, event not a whole number, series 0"),
])
def test_a_markets_shard_is_its_own_value_its_events_must_agree_and_nothing_is_guessed(market, event, series, shard, note):
    assert kc._shard(obj(market), obj(event), obj(series)) == (shard, note)


def test_objects_that_are_not_objects_tell_no_shard():
    assert kc._shard(None, [], "x") == (None, "market absent, event absent, series absent")
    assert kc._shard({"exchange_index": 0}, None, None) == (0, "market 0, event absent, series absent")


# ------------------------------------------------------------------------------------------------- the client
T = "KXHIGHNY-27JAN01-T50"


def data_client(responses):
    tr = Transport(responses)
    return kc.KalshiClient("prod", "acct", "data-key-id", lambda m: "sig", transport=tr, clock=lambda: 1.0), tr


def answer(status, doc):
    return status, json.dumps(doc).encode()


def market_answers(market=ABSENT, event=ABSENT, series=ABSENT):
    m = dict({"ticker": T, "event_ticker": "KXHIGHNY-27JAN01", "status": "active", "title": "t",
              "price_ranges": [{"start": "0.0000", "end": "1.0000", "step": "0.0100"}]}, **obj(market))
    e = dict({"event_ticker": "KXHIGHNY-27JAN01", "series_ticker": "KXHIGHNY", "title": "e"}, **obj(event))
    s = dict({"ticker": "KXHIGHNY", "category": "Climate and Weather", "fee_type": "quadratic", "fee_multiplier": 1}, **obj(series))
    return [answer(200, {"market": m}), answer(200, {"event": e}), answer(200, {"series": s})]


def test_get_market_keeps_the_shard_the_three_objects_show():
    c, tr = data_client(market_answers(2, 2, 2))
    m = c.get_market(T)
    assert (m.exchange_index, m.shard_note) == (2, "market 2, event 2, series 2")
    assert [(x[0], x[2]) for x in tr.calls] == [("GET", f"/trade-api/v2/markets/{T}"), ("GET", "/trade-api/v2/events/KXHIGHNY-27JAN01"),
                                                 ("GET", "/trade-api/v2/series/KXHIGHNY")]      # three reads, as before: no new request
    c, _ = data_client(market_answers())                    # none of the three shows it
    m = c.get_market(T)
    assert (m.exchange_index, m.shard_note) == (None, "market absent, event absent, series absent")
    c, _ = data_client(market_answers(0, 3, 0))
    assert c.get_market(T).exchange_index is None


def shards(**of):
    """A balance answer's own list of every shard: shards(_0="1.0000", _2="25.0000")."""
    return [{"exchange_index": int(k[1:]), "balance": v} for k, v in of.items()]


def test_the_balance_of_one_shard_names_the_subaccount_and_the_shard_and_goes_to_the_read_host():
    c, tr = data_client([answer(200, {"balance": 2500, "balance_dollars": "25.0000", "balance_breakdown": shards(_0="0.0000", _2="25.0000")}),
                         answer(200, {"balance": 2500, "balance_dollars": "25.0000"})])
    assert c.get_balance(exchange_index=2) == D("25.0000")
    assert c.get_balance() == D("25.0000")
    (m1, h1, p1, _, b1), (m2, h2, p2, _, b2) = tr.calls
    assert (m1, h1, p1, b1) == ("GET", kc.READ_HOSTS["prod"], kc.BALANCE_PATH + "?subaccount=0&exchange_index=2", None)
    assert (m2, h2, p2, b2) == ("GET", kc.READ_HOSTS["prod"], kc.BALANCE_PATH + "?subaccount=0", None)   # every shard together, as before


@pytest.mark.parametrize("bad", [-1, True, False, "0", 0.0, 1.5])
def test_a_shard_that_is_not_a_whole_number_is_refused_before_anything_is_sent(bad):
    c, tr = data_client([])
    with pytest.raises(ExchangeError, match="not a whole number"):
        c.get_balance(exchange_index=bad)
    assert tr.calls == []


@pytest.mark.parametrize("status,doc", [
    (404, {"error": {"code": "not_found"}}), (400, {"error": {"code": "invalid_parameters"}}), (500, {}), (200, {}),
    (200, {"balance": 2500}), (200, {"balance_dollars": "a lot"}), (200, []), (200, {"balance_dollars": None}),
])
def test_a_shard_balance_answer_that_is_not_a_balance_is_an_error_never_zero_and_never_enough(status, doc):
    if status == 200 and isinstance(doc, dict):
        doc = dict(doc, balance_breakdown=shards(_0="25.0000"))             # its list is whole: the balance asked for is what is missing
    c, _ = data_client([answer(status, doc)])
    with pytest.raises(ExchangeError):
        c.get_balance(exchange_index=0)


@pytest.mark.parametrize("asked,listed,counts", [("25.0000", "25.0000", "25.0000"), ("525.0000", "0.0000", "0.0000"), ("525.0000", "25.0000", "25.0000"),
                                                 ("5.0000", "25.0000", "5.0000"), ("0.1800", "0.1799", "0.1799")])
def test_what_a_shard_holds_is_the_smaller_of_the_answers_two_statements(asked, listed, counts):
    """The second row is an exchange that passes over the parameter: $525 on other shards, nothing on this one."""
    c, _ = data_client([answer(200, {"balance_dollars": asked, "balance_breakdown": shards(_0="500.0000", _1="0.0000", _2=listed)})])
    assert c.get_balance(exchange_index=2) == D(counts)


@pytest.mark.parametrize("listed,why", [
    (ABSENT, "there is no such list"), (None, "there is no such list"), ({"0": "25.0000"}, "there is no such list"), ("25.0000", "there is no such list"),
    ([], "it has no row for shard 2"), (shards(_0="25.0000", _3="25.0000"), "it has no row for shard 2"),
    (shards(_2="25.0000") * 2, "listed twice"), (shards(_2="25.0000", _3="1.0000", _4="1.0000") + shards(_3="1.0000"), "listed twice"),
    ([{"exchange_index": "2", "balance": "25.0000"}], "no whole number"), ([{"exchange_index": True, "balance": "25.0000"}], "no whole number"),
    ([{"exchange_index": 2.0, "balance": "25.0000"}], "no whole number"), ([{"exchange_index": None, "balance": "25.0000"}], "no whole number"),
    (["x"], "cannot be read"), ([None], "cannot be read"), ([{"balance": "25.0000"}], "cannot be read"), ([{"exchange_index": 2}], "cannot be read"),
    ([{"exchange_index": 2, "balance": None}], "cannot be read"), ([{"exchange_index": 2, "balance": "a lot"}], "cannot be read"),
    (shards(_2="25.0000") + [{"exchange_index": 0, "balance": "?"}], "cannot be read"),      # another shard's row: the list is not whole either
    ([{"exchange_index": 2, "balance": 2500}], "its unit is not known"), ([{"exchange_index": 2, "balance": 25.0}], "its unit is not known"),
    (shards(_2="25.0000") + [{"exchange_index": 0, "balance": 0}], "its unit is not known"), ([{"exchange_index": 2, "balance": True}], "its unit is not known"),
])
def test_an_answer_whose_list_of_shards_cannot_confirm_this_one_is_an_error_and_shows_no_amount(listed, why):
    doc = {"balance_dollars": "25.0000"} if listed is ABSENT else {"balance_dollars": "25.0000", "balance_breakdown": listed}
    c, _ = data_client([answer(200, doc)])
    with pytest.raises(ExchangeError, match=why) as e:
        c.get_balance(exchange_index=2)
    assert "balance_breakdown" in str(e.value) and "25" not in str(e.value)
    c, _ = data_client([answer(200, doc)])                                 # every shard together is asked as before: no list is needed
    assert c.get_balance() == D("25.0000")


def test_the_execution_key_never_asks_a_shards_balance_and_the_review_clients_keep_to_their_reads():
    """The execution key signs its own balance read (the proof that its private half is the listed key's) and the order.
    The shard's balance is the data key's read, in a review as in a preview."""
    calls = []

    def transport(method, host, path, headers, body, handoff=None):
        calls.append((headers["KALSHI-ACCESS-KEY"], method, path))
        locked = headers["KALSHI-ACCESS-KEY"] == EXEC                      # "Omitted when access is restricted to a subaccount"
        return answer(200, dict({"balance": 2500, "balance_dollars": "25.0000"}, **({} if locked else {"balance_breakdown": shards(_3="25.0000")})))
    data = kc.KalshiClient("prod", "prod-key-a-sub0", DATA, lambda m: "sig", transport=transport)
    ex = kc.KalshiClient("prod", "prod-key-b-sub0", EXEC, lambda m: "sig", transport=transport, key_role="execution", data_key_id=DATA)
    for api in (kc.TwoKeyClient(data, ex), kc.ReviewClient(data, ex)):
        del calls[:]
        assert api.get_balance(exchange_index=3) == D("25.0000") and api.execution_read() == D("25.0000")
        assert calls == [(DATA, "GET", kc.BALANCE_PATH + "?subaccount=0&exchange_index=3"), (EXEC, "GET", kc.BALANCE_PATH + "?subaccount=0")]


def test_the_mock_exchange_has_one_shard_and_its_markets_say_so():
    ex = MockExchange(cash=D("40"))
    ex.add_market("KXHIGHNY-TEST-1")
    m = ex.get_market("KXHIGHNY-TEST-1")
    assert m.exchange_index == 0 and m.shard_note
    assert ex.get_balance() == ex.get_balance(exchange_index=0) == D("40") and ex.get_balance(exchange_index=2) == D(0)


# ------------------------------------------------------------------------------------------------- Stage B, as its owner runs it
@pytest.fixture
def host(tmp_path, monkeypatch):
    return Host(tmp_path, monkeypatch)


def shard_reads(host, since=0):
    """The data key's reads of one shard's balance: (key, query)."""
    return [(kid, q) for kid, m, p, q, _b, _s in host.k.log[since:] if p == BALANCE and "exchange_index" in q]


def objects(host, market=ABSENT, event=ABSENT, series=ABSENT):
    """What the stand-in's market, event and series show as `exchange_index` (ABSENT: the field is not there)."""
    for o, v in ((host.k.market, market), (host.k.event, event), (host.k.series, series)):
        o.pop("exchange_index", None)
        if v is not ABSENT:
            o["exchange_index"] = v


def shard_balance_answers(host, fn):
    """The data key's read of a shard's balance answers as `fn(query)` says; the execution key's own read is untouched."""
    host.k.raw[("GET", BALANCE)] = lambda query: fn(query) if "exchange_index" in query else None


def passes_over(host, money):
    """Get Balance as it would be if it knew no `exchange_index`: every shard's money together, whichever is asked for."""
    host.k.shard_money, host.k.shard_parameter_ignored = money, True


# What can be wrong, each with the words its refusal must carry. (name, change, words)
WRONG = [
    ("no object shows the shard", lambda h: objects(h), NOT_TOLD),
    ("only the series shows one", lambda h: objects(h, series=0), NOT_TOLD),
    ("the market and its event differ", lambda h: objects(h, 0, 2, 0), NOT_TOLD),
    ("the market's shard is text", lambda h: objects(h, "0", 0, 0), NOT_TOLD),
    ("the market's shard is null", lambda h: objects(h, None, 0, 0), NOT_TOLD),
    ("the shard's balance is not found", lambda h: shard_balance_answers(h, lambda q: answer(404, {"error": {"code": "not_found"}})), NOT_READ),
    ("the exchange does not know the shard parameter", lambda h: shard_balance_answers(h, lambda q: answer(400, {"error": {"code": "invalid_parameters"}})), NOT_READ),
    ("the shard's balance read fails", lambda h: shard_balance_answers(h, lambda q: answer(503, {})), NOT_READ),
    ("the shard's balance answer has no balance", lambda h: shard_balance_answers(h, lambda q: answer(200, {})), NOT_READ),
    ("the shard's balance answer is not a number", lambda h: shard_balance_answers(h, lambda q: answer(200, {"balance_dollars": "n/a"})), NOT_READ),
    ("the data key may not read the balance", lambda h: h.k.faults.update({(DATA, "GET", BALANCE): 403}), NOT_READ),
    ("the answer lists no shards", lambda h: shard_balance_answers(h, lambda q: answer(200, {"balance_dollars": "25.0000"})), NOT_READ),
    ("the answer's list has no row for the shard",
     lambda h: shard_balance_answers(h, lambda q: answer(200, {"balance_dollars": "25.0000", "balance_breakdown": shards(_2="25.0000")})), NOT_READ),
    ("the answer's list is a number of cents, five of them here, and the shard parameter is passed over",
     lambda h: shard_balance_answers(h, lambda q: answer(200, {"balance": 2500, "balance_dollars": "25.0000", "balance_breakdown": [
         {"exchange_index": 0, "balance": 5}, {"exchange_index": 2, "balance": 2495}]})), NOT_READ),
    ("the exchange passes over the shard parameter and the money is on other shards", lambda h: passes_over(h, {2: D("25"), 3: D("500")}), NOT_COVERED),
    ("the same, and the shard has a hundredth of a cent too little", lambda h: passes_over(h, {0: D("0.1799"), 3: D("500")}), NOT_COVERED),
    ("the market's shard was never funded", lambda h: setattr(h.k, "shard_money", {2: D("25")}), NOT_COVERED),
    ("the market's shard holds nothing now", lambda h: setattr(h.k, "shard_money", {0: D("0"), 2: D("25")}), NOT_COVERED),
    ("the market's shard is a hundredth of a cent short", lambda h: setattr(h.k, "shard_money", {0: D("0.1799"), 3: D("500")}), NOT_COVERED),
]
NAMES = [w[0] for w in WRONG]


@pytest.mark.parametrize("name,change,words", WRONG, ids=NAMES)
def test_a_review_refuses_and_stores_nothing(host, name, change, words):
    change(host)
    before, n = host.state(), len(host.k.log)
    rc, out, err = host.review(limit="0.15")                          # YES x1 at 0.15: cost 0.15, fee reserve 0.03, in all 0.18
    assert rc == 2 and out.startswith("REVIEW ONLY: REFUSED"), out + err
    assert words in out and UNUSED in out and not SECRET.search(out + err)
    assert "25" not in out + err and "500" not in out + err           # no balance is ever printed
    assert host.state() == before and not writes(host, n)


@pytest.mark.parametrize("name,change,words", WRONG, ids=NAMES)
def test_a_preview_refuses_and_stores_no_approval(host, name, change, words):
    armed_host(host)
    change(host)
    n = len(host.k.log)
    rc, text = host.preview_now("0.15")
    assert rc == 2 and words in text and UNUSED in text, text
    assert record(host) == NOTHING and not writes(host, n) and not host.term.shown


@pytest.mark.parametrize("name,change,words", WRONG, ids=NAMES)
def test_an_execute_refuses_before_its_approval_is_used_and_the_attempt_is_still_there(host, name, change, words):
    """The money was there at the preview and is not at the execute (or the shard cannot be told or read by then): the
    execute looks again, refuses before the approval is used, and nothing is on record. Put right, the same approval
    sends the one order."""
    armed_host(host)
    rc, p = host.preview_now("0.15")
    assert rc == 0 and p["exchange_shard"] == 0, p
    market, event, series = dict(host.k.market), dict(host.k.event), dict(host.k.series)
    change(host)
    n = len(host.k.log)
    rc, out, err = host.execute("kt-exec", p["approval_phrase"])
    assert rc == 2 and words in err and UNUSED in err, out + err      # 2: nothing was put on record, nothing was sent
    assert "CheckRefused" in err and not SECRET.search(out + err)
    assert record(host) == dict(NOTHING, armed=1, approvals=1) and not writes(host, n)
    host.k.raw.clear()                                                # put right, as the owner would on Kalshi's website
    host.k.faults.clear()
    host.k.shard_money, host.k.shard_parameter_ignored = None, False
    host.k.market, host.k.event, host.k.series = market, event, series
    rc, out, err = host.execute("kt-exec", p["approval_phrase"])
    assert rc == 0, out + err
    assert record(host)["intents"] == [L.FILLED] and [x[2] for x in writes(host, n)] == ["/portfolio/events/orders"]


def test_the_shards_balance_is_the_last_read_asked_of_the_data_key_for_the_markets_own_shard(host):
    """Shard 3 in all three objects, money on shard 3 alone: the read names shard 3, and the terms name it."""
    objects(host, 3, 3, 3)
    host.k.shard_money = {3: D("7.77")}
    n = len(host.k.log)
    rc, out, err = host.review()
    assert rc == 0, out + err
    r = shown(out)
    assert r["terms"]["exchange_shard"] == 3 and D(r["terms"]["max_total_cost"]) == D("0.08")
    assert shard_reads(host, n) == [(DATA, {"subaccount": "0", "exchange_index": "3"})]
    assert signed(host.k.log[n:])[-1] == ("data", "GET", BALANCE, {"subaccount": "0", "exchange_index": "3"})
    assert "7.77" not in out + err and not any("balance" in k for k in r["terms"])                 # the amount is not shown


def test_exactly_enough_on_the_shard_is_enough_and_a_hundredth_of_a_cent_less_is_not(host):
    host.k.shard_money = {0: D("0.0800")}                             # the owner's example: 0.05 and the 0.03 fee reserve
    rc, out, err = host.review()
    assert rc == 0 and shown(out)["terms"]["max_total_cost"] == "0.0800", out + err
    host.k.shard_money = {0: D("0.0799")}
    rc, out, err = host.review()
    assert rc == 2 and NOT_COVERED in out and "$0.0800" in out and UNUSED in out


def test_money_on_every_other_shard_does_not_count(host):
    """The account is rich, and the market's shard is not: the whole-account balance (what the execution key's own read
    shows) covers the order many times over, and the order would still be refused by the exchange."""
    host.k.shard_money = {1: D("1000"), 2: D("1000"), 3: D("1000")}
    rc, out, err = host.review()
    assert rc == 2 and NOT_COVERED in out and "exchange shard 0" in out, out + err
    assert "never moves money" in out and "website" in out


def test_the_approved_terms_name_the_shard_and_a_market_that_reads_on_another_shard_at_the_execute_is_refused(host):
    armed_host(host)
    host.k.shard_money = {0: D("25"), 1: D("25")}
    rc, p = host.preview_now("0.15")
    assert rc == 0 and p["exchange_shard"] == 0, p
    objects(host, 1, 1, 1)                                            # funded there as well: only the terms differ
    n = len(host.k.log)
    rc, out, err = host.execute("kt-exec", p["approval_phrase"])
    assert rc == 2 and "market terms changed since the preview" in err, out + err
    assert record(host) == dict(NOTHING, armed=1, approvals=1) and not writes(host, n)


def test_an_approval_stored_without_a_shard_is_void(host, monkeypatch):
    """An approval of an earlier version's shape (its terms name no shard) is refused locally, before any request."""
    armed_host(host)
    terms = prodcheck._terms
    with monkeypatch.context() as m:
        m.setattr(prodcheck, "_terms", lambda *a, **k: {x: y for x, y in terms(*a, **k).items() if x != "exchange_shard"})
        rc, p = host.preview_now("0.15")
        assert rc == 0 and "exchange_shard" not in p, p
    n = len(host.k.log)
    rc, out, err = host.execute("kt-exec", p["approval_phrase"])
    assert rc == 2 and "stored by an earlier version" in err and "exchange shard" in err, out + err
    assert len(host.k.log) == n                                       # local: not one request
    assert record(host) == dict(NOTHING, armed=1, approvals=1)


@pytest.mark.parametrize("money,status,code", [({2: D("25")}, 404, "insufficient_shard_balance"),
                                               ({0: D("0.10"), 2: D("25")}, 400, "insufficient_balance")])
def test_why_the_check_exists_without_it_the_exchanges_refusal_spends_the_one_attempt(host, monkeypatch, money, status, code):
    """The stand-in refuses an order its market's shard cannot pay, as the documentation has it. With this check taken
    out (as every build before it), the order is put on record and sent, the exchange refuses it, and Stage B's one
    attempt is spent on an order that could never have been paid. No money moves either way."""
    monkeypatch.setattr(prodcheck, "_funded_shard", lambda api, m, need: m.exchange_index)
    armed_host(host)
    host.k.shard_money = money
    rc, p = host.preview_now("0.15")
    assert rc == 0, p
    n = len(host.k.log)
    rc, out, err = host.execute("kt-exec", p["approval_phrase"])
    assert rc == 0 and "THE EXCHANGE REFUSED THIS ORDER" in out and code in out, out + err
    assert [(x[2], x[5]) for x in writes(host, n)] == [("/portfolio/events/orders", status)]
    assert record(host)["intents"] == [L.REJECTED] and host.k.fills == []
    assert [o for o in host.k.orders if o["ticker"] == host.T] == []  # nothing was bought
    rc, text = host.preview_now("0.15")                               # the attempt is spent
    assert rc == 2 and "one attempt" in text, text


@pytest.mark.parametrize("money", [{2: D("25")}, {0: D("0.10"), 2: D("25")}])
def test_why_the_second_statement_is_asked_for_without_it_a_passed_over_parameter_spends_the_one_attempt(host, monkeypatch, money):
    """NOT SEEN ON THE EXCHANGE whether Get Balance honours `exchange_index`. If it did not, the balance alone would say that
    the shard holds what other shards hold; the order would go out and be refused, and the one attempt would be spent."""
    with monkeypatch.context() as m:
        m.setattr(kc.KalshiClient, "_on_shard", staticmethod(lambda d, shard: D("999")))     # taken out: the balance alone counts
        armed_host(host)
        passes_over(host, money)
        rc, p = host.preview_now("0.15")
        assert rc == 0, p
        rc, out, err = host.execute("kt-exec", p["approval_phrase"])
        assert rc == 0 and "THE EXCHANGE REFUSED THIS ORDER" in out and record(host)["intents"] == [L.REJECTED], out + err


def test_an_exchange_that_passes_over_the_parameter_is_no_obstacle_where_the_shard_does_hold_the_money(host):
    armed_host(host)
    passes_over(host, {0: D("25"), 2: D("500")})
    rc, p = host.preview_now("0.15")
    assert rc == 0, p
    rc, out, err = host.execute("kt-exec", p["approval_phrase"])
    assert rc == 0 and record(host)["intents"] == [L.FILLED], out + err


def test_the_same_account_with_the_check_in_place_spends_nothing(host):
    armed_host(host)
    host.k.shard_money = {2: D("25")}
    n = len(host.k.log)
    rc, text = host.preview_now("0.15")
    assert rc == 2 and NOT_COVERED in text and UNUSED in text, text
    assert record(host) == NOTHING and not writes(host, n)
    host.k.shard_money = {0: D("25"), 2: D("25")}                     # the owner funds the market's shard on the website
    rc, p = host.preview_now("0.15")
    assert rc == 0, p
    rc, out, err = host.execute("kt-exec", p["approval_phrase"])
    assert rc == 0 and record(host)["intents"] == [L.FILLED], out + err
