"""KXBTC15M fees from the exchange's documented JSON to the pilot (Prompt 24, section 3).

Every answer below is built field by field from the schemas of Get Series, Get Event, Get Market, Get Event Fee
Changes and Get Series Fee Changes (OpenAPI 3.42.0, read 27 December 2026: docs/KALSHI_API_NOTES.md, "Fee fields and
scheduled fee changes"). Those pages give no example JSON, so every VALUE here is invented: no rate, multiplier, date,
override or waiver was read from the exchange or its schedule, and no rule is marked verified by anyone but a test.
The answers go through the real `KalshiClient` (its transport is the only fake), then `fees` and `pilot.fee_terms`,
which the pilot's preview and its arm call; the engine checks the terms it reads before each order itself."""
import json
import urllib.parse
from decimal import Decimal as D

import pytest

from kalshi_trading import fees as F
from kalshi_trading import kalshi_client as kc
from kalshi_trading import ledger as L
from kalshi_trading.exchange import ExchangeError, RateLimited
from kalshi_trading.fees import FeeBook, FeeScheduleMissing
from kalshi_trading.modes import pilot
from kalshi_trading.modes import request_budget as rb

SERIES = "KXBTC15M"
EVENT = "KXBTC15M-27JAN201515"                     # an invented event: 15:15 New York, 20:15 UTC, on 20 January 2027
TICKER = EVENT + "-15"
OPEN, CLOSE = "2027-01-20T20:00:00Z", "2027-01-20T20:15:00Z"
CLOSE_MS = F.iso_ms(CLOSE)
NOW = F.iso_ms("2027-01-20T19:58:00Z")              # the preview: two minutes before the open
ABSENT = object()


def series_doc(**over):
    """Get Series: every required field of `Series`."""
    s = {"ticker": SERIES, "frequency": "fifteen_min", "title": "An invented series", "category": "Crypto", "categories": [],
         "tags": None, "settlement_sources": None, "contract_url": "https://example.invalid/c", "contract_terms_url": "https://example.invalid/t",
         "fee_type": "quadratic", "fee_multiplier": 1, "additional_prohibitions": None}
    for k, v in over.items():
        if v is ABSENT:
            s.pop(k, None)
        else:
            s[k] = v
    return {"series": s}


def event_doc(**over):
    """Get Event: every required field of `EventData`; the two override fields only when a test shows them (they are
    optional, nullable and `x-omitempty`). The top-level `markets` is required (and deprecated)."""
    e = {"event_ticker": EVENT, "series_ticker": SERIES, "sub_title": "An invented event", "title": "An invented event",
         "collateral_return_type": "", "mutually_exclusive": False, "settlement_sources": None}
    e.update(over)
    return {"event": e, "markets": []}


def market_doc(**over):
    """Get Market: the required fields of `Market` (dollar strings, count strings). It carries no fee type or
    multiplier; `fee_waiver_expiration_time` is its only fee field, optional and omitted here unless a test shows it."""
    m = {"ticker": TICKER, "event_ticker": EVENT, "market_type": "binary", "yes_sub_title": "Above", "no_sub_title": "Above",
         "created_time": "2027-01-19T20:00:00Z", "updated_time": "2027-01-20T19:00:00Z", "open_time": OPEN, "close_time": CLOSE,
         "latest_expiration_time": "2027-01-20T20:20:00Z", "settlement_timer_seconds": 60, "status": "initialized",
         **{k: "0.0000" for k in ("yes_bid_dollars", "yes_ask_dollars", "no_bid_dollars", "no_ask_dollars", "last_price_dollars",
                                  "previous_yes_bid_dollars", "previous_yes_ask_dollars", "previous_price_dollars")},
         "notional_value_dollars": "1.0000", **{k: "0.00" for k in ("yes_bid_size_fp", "yes_ask_size_fp", "volume_fp", "volume_24h_fp", "open_interest_fp")},
         "result": "", "can_close_early": False, "expiration_value": "", "rules_primary": "An invented rule.", "rules_secondary": "",
         "price_level_structure": "linear_cent", "price_ranges": [{"start": "0.0000", "end": "1.0000", "step": "0.0100"}],
         "settlement_bounds_type": "default"}
    m.update(over)
    return {"market": m}


def series_change(id_, ts, fee_type="quadratic", mult=1, series=SERIES):
    """Get Series Fee Changes' `SeriesFeeChange`: every field required."""
    return {"id": id_, "series_ticker": series, "fee_type": fee_type, "fee_multiplier": mult, "scheduled_ts": ts}


def event_change(id_, ts, fee_type="quadratic", mult=0.5, event=EVENT, series=SERIES):
    """Get Event Fee Changes' `EventFeeChange`: both override fields required and nullable (null and null clears)."""
    return {"id": id_, "event_ticker": event, "series_ticker": series, "fee_type_override": fee_type, "fee_multiplier_override": mult,
            "scheduled_ts": ts}


class Venue:
    """The client's transport: documented answers by route, every request recorded. A route not served is a 404."""

    def __init__(self, **docs):
        self.routes = {f"/markets/{TICKER}": market_doc(), f"/events/{EVENT}": event_doc(), f"/series/{SERIES}": series_doc(),
                       "/series/fee_changes": {"series_fee_change_arr": []}, "/events/fee_changes": {"event_fee_changes": [], "cursor": ""}}
        self.routes.update(docs)
        self.calls = []

    def __call__(self, method, host, path, headers, body):
        route, _, q = path.partition("?")
        r = route.removeprefix(kc.API_PREFIX)
        query = {k: v[0] for k, v in urllib.parse.parse_qs(q).items()}
        self.calls.append((method, r, query))
        ans = self.routes.get(r)
        if callable(ans):
            ans = ans(query)
        if ans is None:
            return 404, b'{"error": {"code": "not_found", "message": "not found"}}'
        status, doc = ans if isinstance(ans, tuple) else (200, ans)
        return status, (doc if isinstance(doc, bytes) else json.dumps(doc).encode())


def client(venue):
    return kc.KalshiClient("prod", "acct", "key-id", lambda m: "sig", transport=venue, clock=lambda: 1.0, key_role="data")


def book(**row):
    r = dict(series=SERIES, taker_rate="0.07", source="a fixture, not the schedule", as_of="2027-01-01", verified=True)
    r.update(row)
    return FeeBook.from_config([r], {"version": "fixture", "membership": "direct", "membership_confirmed": True})


def strict(b, m, now=NOW):
    return b.rule_for_market(m, env="prod", now_ms=now, strict=True)


# ------------------------------------------------------------------------------------------ what is read, and from where
def test_the_terms_come_from_get_series_and_get_event_and_none_from_get_market():
    # A market answer carrying fee fields the schema does not give it: they are not read.
    v = Venue(**{f"/markets/{TICKER}": market_doc(fee_type="flat", fee_multiplier=3)})
    m = client(v).get_market(TICKER)
    assert [(meth, r) for meth, r, _q in v.calls] == [("GET", f"/markets/{TICKER}"), ("GET", f"/events/{EVENT}"), ("GET", f"/series/{SERIES}")]
    assert (m.fee_type, m.fee_multiplier, m.series, m.event) == ("quadratic", "1", SERIES, EVENT)
    assert (m.fee_type_override, m.fee_multiplier_override, m.fee_waiver_expiration) == (None, None, None)
    assert F.exchange_terms(m) == ("quadratic", "1", "series")
    assert strict(book(), m).series == SERIES                          # valid evidence: the pilot's rule passes


def test_an_override_omitted_or_null_on_both_fields_is_none_and_the_series_terms_apply():
    for over in ({}, {"fee_type_override": None, "fee_multiplier_override": None}, {"fee_type_override": None}):
        m = client(Venue(**{f"/events/{EVENT}": event_doc(**over)})).get_market(TICKER)
        assert F.exchange_terms(m) == ("quadratic", "1", "series"), over
        assert strict(book(), m).multiplier == D("1")


def test_an_event_override_takes_precedence_and_the_owners_rule_must_match_it():
    def market(**over):
        return client(Venue(**{f"/events/{EVENT}": event_doc(**over)})).get_market(TICKER)
    m = market(fee_type_override="quadratic", fee_multiplier_override=0.5)
    assert (m.fee_type_override, m.fee_multiplier_override) == ("quadratic", "0.5")
    assert F.exchange_terms(m) == ("quadratic", "0.5", "event override")
    with pytest.raises(FeeScheduleMissing, match=r"multiplier 0\.5 \(its event's override\) but schedule"):
        strict(book(), m)                                              # the series' rule does not stand for the event's terms
    assert strict(book(event=EVENT, multiplier="0.5"), m).multiplier == D("0.5")    # the owner's rule for this event
    with pytest.raises(FeeScheduleMissing, match="names fee type 'quadratic', but the exchange shows 'quadratic_with_maker_fees' \\(its event's"):
        strict(book(event=EVENT, multiplier="0.5"), market(fee_type_override="quadratic_with_maker_fees", fee_multiplier_override=0.5))
    with pytest.raises(FeeScheduleMissing, match="'flat' \\(its event's override\\), which is not implemented"):
        strict(book(), market(fee_type_override="flat", fee_multiplier_override=1))


def test_half_an_override_is_refused():
    for over in ({"fee_type_override": "quadratic"}, {"fee_multiplier_override": 0.5}, {"fee_type_override": "", "fee_multiplier_override": 0.5},
                 {"fee_type_override": "quadratic", "fee_multiplier_override": None}):
        m = client(Venue(**{f"/events/{EVENT}": event_doc(**over)})).get_market(TICKER)
        with pytest.raises(FeeScheduleMissing, match="half of an event fee override"):
            strict(book(), m)


def test_the_rule_must_name_the_fee_type_the_series_shows():
    m = client(Venue(**{f"/series/{SERIES}": series_doc(fee_type="quadratic_with_maker_fees")})).get_market(TICKER)
    with pytest.raises(FeeScheduleMissing, match="names fee type 'quadratic', but the exchange shows 'quadratic_with_maker_fees' for"):
        strict(book(), m)
    assert strict(book(fee_type="quadratic_with_maker_fees"), m).fee_type == "quadratic_with_maker_fees"


def test_a_fee_waiver_that_may_be_in_force_refuses_and_an_expired_one_does_not():
    def market(waiver):
        return client(Venue(**{f"/markets/{TICKER}": market_doc(fee_waiver_expiration_time=waiver)})).get_market(TICKER)
    for waiver in (CLOSE, "2027-01-20T19:58:00.001Z", "2027-02-01T00:00:00Z", "not a time", "2027-01-20T21:00:00"):   # the last: no zone
        with pytest.raises(FeeScheduleMissing, match="fee waiver"):
            strict(book(), market(waiver))
    assert strict(book(), market("2027-01-20T19:58:00Z")).series == SERIES       # expired at this instant
    assert strict(book(), market(None)).series == SERIES                         # null: none shown


def test_absent_or_unread_evidence_refuses():
    for docs in ({f"/series/{SERIES}": series_doc(fee_multiplier=ABSENT)}, {f"/series/{SERIES}": series_doc(fee_type=ABSENT)},
                 {f"/series/{SERIES}": None}, {f"/events/{EVENT}": None}):
        m = client(Venue(**docs)).get_market(TICKER)
        with pytest.raises(FeeScheduleMissing, match="does not report the fee type and multiplier"):
            strict(book(), m)


def test_stage_b_reads_and_judges_the_series_figures_as_before():
    """The unrelated-market check is unchanged by this round: the series' figures, compared when shown; an event
    override is not judged there (an open item for the owner's review: docs/KALSHI_API_NOTES.md)."""
    m = client(Venue(**{f"/events/{EVENT}": event_doc(fee_type_override="quadratic", fee_multiplier_override=0.5)})).get_market(TICKER)
    assert book().rule_for_market(m, env="prod", now_ms=NOW).multiplier == D("1")


# ------------------------------------------------------------------------------------------ the scheduled changes, read
def test_the_scheduled_changes_are_read_strictly_with_the_data_key():
    pages = {None: {"event_fee_changes": [event_change("e1", "2027-01-21T00:00:00Z")], "cursor": "p2"},
             "p2": {"event_fee_changes": [event_change("e2", "2027-01-22T00:00:00Z")], "cursor": ""}}
    v = Venue(**{"/series/fee_changes": {"series_fee_change_arr": [series_change("s1", "2027-02-01T00:00:00Z")]},
                 "/events/fee_changes": lambda q: pages[q.get("cursor")]})
    got = client(v).fee_changes(SERIES, EVENT)
    assert [c["id"] for c in got["series"]] == ["s1"] and [c["id"] for c in got["event"]] == ["e1", "e2"]
    assert [(m, r, q) for m, r, q in v.calls] == [("GET", "/series/fee_changes", {"series_ticker": SERIES}),
                                                  ("GET", "/events/fee_changes", {"event_ticker": EVENT, "limit": "200"}),
                                                  ("GET", "/events/fee_changes", {"event_ticker": EVENT, "limit": "200", "cursor": "p2"})]
    assert "show_historical" not in v.calls[0][2]                               # its default, false: changes not yet in effect


@pytest.mark.parametrize("route,answer,error", [
    ("/series/fee_changes", None, "returned HTTP 404"),                         # a 404 is never "no change"
    ("/series/fee_changes", (500, {}), "returned HTTP 500"),
    ("/series/fee_changes", (429, {}), "rate limited"),
    ("/series/fee_changes", {"changes": []}, "no series_fee_change_arr"),
    ("/series/fee_changes", (200, b"not json"), "not JSON"),
    ("/events/fee_changes", None, "returned HTTP 404"),
    ("/events/fee_changes", {"event_fee_changes": []}, "no cursor"),
    ("/events/fee_changes", {"event_fee_changes": [], "cursor": "again"}, "cursor repeated"),
])
def test_a_change_list_not_read_whole_is_an_error(route, answer, error):
    with pytest.raises((ExchangeError, RateLimited), match=error):
        client(Venue(**{route: answer})).fee_changes(SERIES, EVENT)


def test_no_change_list_is_asked_without_the_market_s_series_and_event():
    v = Venue()
    for s, e in (("", EVENT), (SERIES, "")):
        with pytest.raises(ExchangeError, match="series or event is not known"):
            client(v).fee_changes(s, e)
    assert v.calls == []


# ------------------------------------------------------------------------------------------ the scheduled changes, judged
def parsed(obj):
    """Raw JSON as the real client parses it (`parse_float=Decimal`): a documented `number (double)` arrives as an
    int or a Decimal, never a float."""
    return json.loads(json.dumps(obj), parse_float=D)


def judge(series=(), event=(), now=NOW, close=CLOSE_MS):
    rows = {"series": None if series is None else parsed(list(series)), "event": None if event is None else parsed(list(event))}
    return F.scheduled_changes(rows, series=SERIES, event=EVENT, now_ms=now, close_ms=close)


def test_a_change_at_or_before_the_close_refuses_and_one_after_it_is_shown():
    ms = lambda t: "2027-01-20T" + t                                            # noqa: E731
    for when in (ms("20:14:59.999Z"), ms("20:15:00Z"), ms("20:15:00.000+00:00"), ms("15:15:00-05:00"), ms("19:58:00.001Z")):
        refused, later = judge(series=[series_change("s1", when, mult=2)])
        assert refused and "scheduled before this market closes" in refused[0] and later == [], when
    refused, later = judge(series=[series_change("s1", ms("20:15:00.001Z"), mult=2)])
    assert refused == [] and [(g["id"], g["scheduled_ms"] - CLOSE_MS, g["fee_multiplier"]) for g in later] == [("s1", 1, "2")]
    for when in (ms("19:58:00Z"), ms("12:00:00Z")):                             # listed as not yet in effect, yet its time has come
        refused, _ = judge(event=[event_change("e1", when)])
        assert refused and "its time has come" in refused[0]
    refused, later = judge(event=[event_change("e1", ms("20:10:00Z"), fee_type=None, mult=None)])   # a clearing is a change too
    assert refused and later == []
    refused, later = judge(event=[event_change("e1", "2027-01-21T00:00:00Z", fee_type=None, mult=None)])
    assert refused == [] and later[0]["clears_override"] is True and later[0]["fee_type"] is None
    assert judge(close=None)[0] == ["the market's close is not known, so no scheduled fee change can be placed before or after it"]


def test_unreadable_foreign_or_conflicting_rows_refuse():
    later = "2027-02-01T00:00:00Z"
    bad = [
        (dict(series=[{"series_ticker": SERIES, "fee_type": "quadratic", "fee_multiplier": 1, "scheduled_ts": later}]), "no id"),
        (dict(series=[series_change("s1", "soon")]), "no readable scheduled_ts"),
        (dict(series=[series_change("s1", "2027-02-01T00:00:00")]), "no readable scheduled_ts"),      # no zone
        (dict(series=[series_change("s1", later, series="KXBTCD")]), "names another series"),
        (dict(event=[event_change("e1", later, event="KXBTC15M-27JAN201530")]), "names another event"),
        (dict(series=[series_change("s1", later, fee_type="cubic")]), "no documented fee type"),
        (dict(series=[series_change("s1", later, mult="1")]), "no documented fee type"),               # a string, not a number
        (dict(series=[series_change("s1", later, mult=True)]), "no documented fee type"),
        (dict(event=[event_change("e1", later, fee_type=None)]), "half of its pair"),
        (dict(event=[event_change("e1", later, mult=None)]), "half of its pair"),
        (dict(series=[series_change("s1", later), series_change("s1", later, mult=2)]), "listed twice with different terms"),
        (dict(series=[series_change("s1", later), series_change("s2", later, mult=2)]), "same time with different terms"),
    ]
    for kw, why in bad:
        refused, _ = judge(**kw)
        assert any(why in r for r in refused), (kw, refused)
    refused, shown = judge(series=[series_change("s1", later), series_change("s1", later)])          # one row twice: one change
    assert refused == [] and [g["id"] for g in shown] == ["s1"]
    refused, shown = judge(series=[series_change("s1", later, fee_type="flat")])                     # documented, after the close
    assert refused == [] and shown[0]["fee_type"] == "flat"
    assert judge(series=None)[0] == ["the series fee changes were not read"]


# ------------------------------------------------------------------------------------------ the pilot's own check
class Led:
    """The pilot ledger's clock, as `pilot._check_market` reads it."""

    def __init__(self, now=NOW):
        self.t = now

    def now(self):
        return self.t


def test_the_pilot_s_check_passes_on_valid_evidence_and_fails_closed_otherwise():
    v = Venue(**{"/series/fee_changes": {"series_fee_change_arr": [series_change("s1", "2027-02-01T00:00:00Z", mult=2)]}})
    api = client(v)
    m = api.get_market(TICKER)
    got = pilot.fee_terms(book(), api, m, NOW)
    assert got["terms"] == {"fee_type": "quadratic", "fee_multiplier": "1", "source": "series"} and got["fee_waiver"] == "none shown"
    assert got["scheduled_changes"]["before_close"] == "none" and [g["id"] for g in got["scheduled_changes"]["after_close"]] == ["s1"]
    assert [r for _m, r, _q in v.calls][-2:] == ["/series/fee_changes", "/events/fee_changes"]
    refusals = [
        (dict(), dict(multiplier="2"), "fee rule: exchange reports fee multiplier 1"),
        (dict(), dict(verified=False), "fee rule: fee rule for KXBTC15M is not marked verified"),
        ({f"/events/{EVENT}": event_doc(fee_type_override="quadratic", fee_multiplier_override=0.5)}, {}, "its event's override"),
        ({f"/markets/{TICKER}": market_doc(fee_waiver_expiration_time=CLOSE)}, {}, "fee waiver"),
        ({"/events/fee_changes": {"event_fee_changes": [event_change("e1", "2027-01-20T20:05:00Z")], "cursor": ""}}, {}, "scheduled before this market closes"),
        ({"/series/fee_changes": None}, {}, "could not be read (read /series/fee_changes returned HTTP 404)"),
        ({"/events/fee_changes": (429, {})}, {}, "could not be read (rate limited"),
    ]
    for docs, row, why in refusals:
        api = client(Venue(**docs))
        with pytest.raises(pilot.PilotBlocked, match=why.replace("(", "\\(").replace(")", "\\)")):
            pilot.fee_terms(book(**row), api, api.get_market(TICKER), NOW)


def test_the_pilot_s_preview_and_arm_read_the_changes_and_never_a_decision():
    """Where the reads are: `pilot._check_market` (the preview's and the arm's market check) asks for the changes with
    the fee book given, as both production paths give it; the engine, before each order, reads the market's terms only
    (`BEFORE_EVERY_ORDER`), so no decision waits on these lists."""
    import inspect

    from kalshi_trading import engine
    from kalshi_trading.modes import pilot_live, sender
    assert "fee_terms(fees, api, m, pilot_ledger.now())" in inspect.getsource(pilot._check_market)
    for fn in (sender.preview, sender.run, pilot_live.preview, pilot_live.start):
        src = inspect.getsource(fn)
        assert "fees=fees" in src, fn.__name__
    assert "fee_changes" not in inspect.getsource(engine) and rb.FEE_CHANGES[0][0] == "data"
    assert rb.FEE_CHANGES not in (rb.BEFORE_EVERY_ORDER, rb.FIRST_ORDER_PROOF)
    # (the preview's last request, after the flat check's three, is the money on the market's shard)
    assert rb.PREVIEW[-7:-5] == rb.FEE_CHANGES and rb.PREVIEW[-2:] == rb.SHARD_READY and rb.ARM[-5:-3] == rb.FEE_CHANGES


# The same check on the production path, where a change listed between the preview and the arm refuses the arm and
# nothing is armed: tests/test_sender.py, test_a_fee_change_listed_after_the_preview_refuses_the_arm.
