"""The two guarded reads of a long shadow run: Coinbase's candle history and a Kalshi listing as raw text. Every
transport here is a fake that records what it was asked; no test opens a connection, and the refusals are shown to
come before the transport is reached."""
import json
import queue
from datetime import datetime, timezone

import pytest
from conftest import Clock, grant_all
from kit import Hand, iso

from kalshi_trading import guards, permissions
from kalshi_trading import kalshi_client as kc
from kalshi_trading import ledger as L
from kalshi_trading.engine import PermitError
from kalshi_trading.exchange import ExchangeError, RateLimited
from kalshi_trading.modes import shadow
from kalshi_trading.strategy_a import live, pump, roll, store


def epoch(*a):
    return int(datetime(*a, tzinfo=timezone.utc).timestamp())


NOW = epoch(2027, 1, 5, 15, 0)                       # after the protected window
M = NOW - 3600


def control(tmp_path, *, released=True):
    path = str(tmp_path / "control.db")
    led = L.Ledger(path, clock=Clock(NOW * 1000))
    if released:
        guards.ack_release(led, guards.RELEASE_STATEMENT, "owner", read_completed_ms=guards.READ_SCHEDULED_MS, evidence="made up, in a test")
        grant_all(led)
    led.close()
    return path


class Get:
    def __init__(self, *answers):
        self.answers, self.calls = list(answers), []

    def __call__(self, host, path, timeout):
        self.calls.append((host, path))
        r = self.answers.pop(0)
        if isinstance(r, Exception):
            raise r
        return r


def candles(a, b):
    return json.dumps([[t, 89_995.0, 90_005.0, 89_999.0, 90_000.0, 1.5] for t in range(b, a - 60, -60)]).encode()   # newest first, the end included


# ------------------------------------------------------------------------------------------ the candle history
def test_the_candle_history_is_not_asked_offline_sealed_or_after_the_authorization_ended(tmp_path, monkeypatch):
    get = Get()
    want = lambda: (M, M + 600)                                                     # noqa: E731
    sealed, released = control(tmp_path / "a" if (tmp_path / "a").mkdir() is None else None, released=False), control(tmp_path)
    with pytest.raises(live.SourceBlocked, match="KT_OFFLINE"):                     # every test runs with KT_OFFLINE=1
        live.candle_fetch(released, want, earliest_s=M, get=get)()
    monkeypatch.delenv("KT_OFFLINE")
    with pytest.raises(guards.NotReleased, match="no owner acknowledgment"):
        live.candle_fetch(sealed, want, earliest_s=M, get=get)()
    with pytest.raises(guards.NotReleased, match="no control ledger"):
        live.candle_fetch(str(tmp_path / "missing.db"), want, earliest_s=M, get=get)()

    def over():
        raise shadow.ShadowBlocked("the shadow authorization's window is over")
    with pytest.raises(shadow.ShadowBlocked):
        live.candle_fetch(released, want, earliest_s=M, get=get, check=over)()
    with pytest.raises(guards.NotReleased):                                         # sealed, even when nothing is wanted
        live.candle_fetch(sealed, lambda: None, earliest_s=M, get=get)()
    assert get.calls == []                                                          # nothing ever reached the transport


def test_one_request_for_the_minutes_wanted_and_the_answer_fills_the_record(tmp_path, monkeypatch):
    monkeypatch.delenv("KT_OFFLINE")
    path = control(tmp_path)
    s = store.MinuteStore(str(tmp_path / "minutes.db"))

    class Hub:
        slow = []

        def on_slow(self, kind, recv_ms, **payload):
            self.slow.append((kind, recv_ms, payload))
    fill = store.Backfill(s, Hub(), earliest_s=M - 600)
    get = Get((200, candles(M - 600, M)))
    fetch = live.candle_fetch(path, fill.request, earliest_s=M - 600, get=get)
    assert fetch() == "{}" and get.calls == []                                      # nothing wanted: nothing asked
    fill.plan(M + 30)
    assert fill.request() == (M - 600, M)
    raw = fetch()
    # the request names the range's first second and its LAST second: the instant after the range is never named
    assert get.calls == [("api.exchange.coinbase.com", f"/products/BTC-USD/candles?granularity=60&start={iso(M - 600)}&end={iso(M - 1)}")]
    d = json.loads(raw)
    assert d["asked"] == [M - 600, M] and len(d["candles"]) == 11                   # this fake venue sent the candle after the range as well
    fill.on_answer(raw, (M + 31) * 10**9)
    assert [r[0] for r in s.load(0)] == list(range(M - 600, M, 60)) and fill.request() is None    # the candle at the end is not kept
    assert Hub.slow[-1][0] == "minutes" and len(Hub.slow[-1][2]["rows"]) == 10
    s.close()


def test_a_range_that_is_not_allowed_is_refused_before_the_transport(tmp_path, monkeypatch):
    monkeypatch.delenv("KT_OFFLINE")
    path, get = control(tmp_path), Get()
    first, after = epoch(2026, 12, 7, 0, 0), epoch(2026, 12, 30, 0, 0)
    C = store.Backfill.CHUNK
    for a, b, why in ((after - 600, after + 600, "protected window"),                # reaches back into it
                      (first - 600, first + 60, "protected window"),                 # runs on into it
                      (epoch(2026, 12, 20, 12, 0), epoch(2026, 12, 20, 12, 5), "protected window"),
                      (M + 1, M + 61, "whole minutes"), (M, M, "whole minutes"), (M, M + (C + 1) * 60, "whole minutes"),
                      (M - 3600, M, "before the history is allowed to begin")):
        with pytest.raises(live.SourceBlocked, match=why):
            live.candle_fetch(path, lambda: (a, b), earliest_s=min(M, a) if "before" not in why else M, get=get)()
    assert get.calls == []
    # the last minute before the window and the first after it may be asked
    get = Get((200, b"[]"), (200, b"[]"))
    assert json.loads(live.candle_fetch(path, lambda: (first - 60, first), earliest_s=0, get=get)())["asked"] == [first - 60, first]
    assert json.loads(live.candle_fetch(path, lambda: (after, after + C * 60), earliest_s=0, get=get)())["candles"] == []
    assert len(get.calls) == 2


def test_a_rate_limit_ends_the_candle_poller_and_other_failures_back_off(tmp_path, monkeypatch):
    monkeypatch.delenv("KT_OFFLINE")
    path = control(tmp_path)
    want = lambda: (M, M + 60)                                                      # noqa: E731
    for answer, error in (((429, b""), RateLimited), ((500, b"oops"), ExchangeError), ((200, b"not json"), ExchangeError),
                          ((200, b'{"message": "NotFound"}'), ExchangeError), (OSError("reset"), OSError)):
        with pytest.raises(error):
            live.candle_fetch(path, want, earliest_s=M, get=Get(answer))()
    # through the poller's own thread code: answered, failed (backs off), rate limited (ends for good)
    get = Get((200, candles(M, M)), (502, b""), (429, b""), (200, b"[]"))
    inbox, waits = queue.Queue(), []
    p = pump.Poller("coinbase_candles", 0, inbox, Hand(), live.candle_fetch(path, want, earliest_s=M, get=get), 2_000, wait=lambda s: waits.append(s) or False)
    p._loop()
    said = []
    while not inbox.empty():
        item = inbox.get_nowait()
        said.append((item[3], item[6] if item[3] != "raw" else json.loads(item[6])["asked"]))
    assert said == [("connected", None), ("raw", [M, M + 60]), ("failed", "ExchangeError"), ("refused", "rate limited: candles: rate limited")]
    assert waits == [2.0, 2.0] and len(get.calls) == 3                              # the fourth answer was never asked for
    # sealed: the poller says so once and ends
    sealed = control(tmp_path / "s" if (tmp_path / "s").mkdir() is None else None, released=False)
    inbox = queue.Queue()
    pump.Poller("coinbase_candles", 0, inbox, Hand(), live.candle_fetch(sealed, want, earliest_s=M, get=get), 2_000, wait=lambda s: False)._loop()
    kinds = [inbox.get_nowait()[3] for _ in range(inbox.qsize())]
    assert kinds == ["connected", "refused"] and len(get.calls) == 3


# ------------------------------------------------------------------------------------------ a Kalshi listing
class Transport:
    def __init__(self, *answers):
        self.answers, self.calls = list(answers), []

    def __call__(self, method, host, path, headers, body):
        self.calls.append((method, host, path, body))
        r = self.answers.pop(0)
        if isinstance(r, Exception):
            raise r
        return r


def client(*answers):
    tr = Transport(*answers)
    return kc.KalshiClient("prod", "acct", "key-id", lambda m: "sig", transport=tr, clock=lambda: float(NOW)), tr


def test_a_btc_listing_needs_the_acknowledgment_shown_with_the_call_and_a_scan_is_never_made(tmp_path):
    text = '{"markets":[{"ticker":"KXBTC15M-27JAN051515-15","floor_strike":90000.5}],"cursor":""}'
    c, tr = client((200, text.encode()), (200, b'{"markets":[],"cursor":""}'), (429, b""), (503, b""))
    sealed = L.Ledger(control(tmp_path / "a" if (tmp_path / "a").mkdir() is None else None, released=False), readonly=True)
    released = L.Ledger(control(tmp_path), readonly=True)
    q = {"series_ticker": "KXBTC15M", "min_close_ts": NOW - 900, "limit": 200}
    for ledger in (None, sealed):
        with pytest.raises(guards.NotReleased):
            c.markets_text(q, control_ledger=ledger)
    for bad, error in (({"limit": 200}, PermitError),                                # no series, event or ticker: a scan
                       ({"status": "open"}, PermitError),
                       ({"series_ticker": "KXBTC15M", "order_by": "volume"}, PermitError),     # not a documented filter this engine uses
                       ({"tickers": "KXHIGHNY-27JAN05-T40,KXBTC15M-26DEC201515-15"}, guards.IsolationError),   # dated inside the window
                       ({"event_ticker": "KXBTCD-26DEC2017"}, guards.IsolationError),
                       ({"series_ticker": "KXBTC15M", "min_close_ts": epoch(2026, 12, 29, 23, 50)}, guards.IsolationError),
                       ({"series_ticker": "KXHIGHNY", "max_close_ts": epoch(2026, 12, 10)}, guards.IsolationError)):
        with pytest.raises(error):
            c.markets_text(bad, control_ledger=released)
    assert tr.calls == []                                                           # none of the above left the machine
    assert c.markets_text(q, control_ledger=released) == text                       # the exchange's own text, untouched
    method, host, path, body = tr.calls[0]
    assert (method, host, body) == ("GET", "external-api-read.kalshi.com", None)             # a read: the read host
    assert path == f"/trade-api/v2/markets?series_ticker=KXBTC15M&min_close_ts={NOW - 900}&limit=200"
    assert json.loads(c.markets_text({"series_ticker": "KXHIGHNY"}))["markets"] == []     # an unrelated series needs no acknowledgment
    with pytest.raises(RateLimited):
        c.markets_text(q, control_ledger=released)
    with pytest.raises(ExchangeError):
        c.markets_text(q, control_ledger=released)
    # a shadow run's read-only view passes the listing on and still has no way to write
    ro = shadow.ReadOnlyApi(c)
    assert ro.markets_text.__self__ is c
    for name in ("create_order", "bind_permit", "open_write_gate", "_call"):
        with pytest.raises(PermitError):
            getattr(ro, name)
    sealed.close(), released.close()


def test_the_listing_poll_checks_the_release_at_every_call_and_shows_it_to_the_client(tmp_path, monkeypatch):
    class Api:
        def __init__(self):
            self.calls = []

        def markets_text(self, query, *, control_ledger=None):
            self.calls.append((dict(query), isinstance(control_ledger, permissions.Pass) and control_ledger.released))
            cursor = query.get("cursor")
            return json.dumps({"markets": [{"ticker": f"KXBTCD-27JAN0516-T{90000 + 250 * len(self.calls)}"}], "cursor": "" if cursor else "next"})
    api, series = Api(), roll.Series("KXBTC15M")
    path = control(tmp_path)
    fetch = live.listing_fetch(path, api, lambda: series.query(NOW))
    with pytest.raises(live.SourceBlocked, match="KT_OFFLINE"):
        fetch()
    monkeypatch.delenv("KT_OFFLINE")
    assert json.loads(fetch())["cursor"] == "next"                                  # one page, as the exchange sent it
    assert api.calls == [({"series_ticker": "KXBTC15M", "min_close_ts": (NOW - 900) // 60 * 60, "max_close_ts": NOW + 3600, "limit": 200}, True)]
    # the hourly ladder: every page, joined, or nothing
    ladder = roll.Ladder("KXBTCD")
    whole = json.loads(live.listing_fetch(path, api, lambda: ladder.query(NOW), pages=True)())
    assert [m["ticker"] for m in whole["markets"]] == ["KXBTCD-27JAN0516-T90500", "KXBTCD-27JAN0516-T90750"] and len(api.calls) == 3
    assert api.calls[2][0]["cursor"] == "next" and api.calls[1][0]["min_close_ts"] == NOW // 3600 * 3600
    # a filter that reaches back into the protected window is moved to its end
    early = epoch(2026, 12, 30, 0, 5)
    live.listing_fetch(path, api, lambda: series.query(early))()
    assert api.calls[-1][0]["min_close_ts"] == epoch(2026, 12, 30, 0, 0)
    # but an upper bound inside it is never moved (that would widen the request across the window): refused, unsent
    n = len(api.calls)
    for wrong_clock in (epoch(2026, 12, 6, 23, 30), epoch(2026, 12, 15, 12, 0)):
        with pytest.raises(guards.IsolationError, match="max_close_ts falls inside the protected window"):
            live.listing_fetch(path, api, lambda: series.query(wrong_clock))()
        with pytest.raises(guards.IsolationError, match="max_close_ts"):
            live.listing_fetch(path, api, lambda: ladder.query(wrong_clock), pages=True)()
    assert len(api.calls) == n
    # sealed, or the authorization over: the client is never reached
    n = len(api.calls)
    sealed = control(tmp_path / "s" if (tmp_path / "s").mkdir() is None else None, released=False)
    with pytest.raises(guards.NotReleased):
        live.listing_fetch(sealed, api, lambda: series.query(NOW))()

    def over():
        raise shadow.ShadowBlocked("the shadow authorization's window is over")
    with pytest.raises(shadow.ShadowBlocked):
        live.listing_fetch(path, api, lambda: series.query(NOW), check=over)()
    assert len(api.calls) == n
