"""The release gate (Prompt 23, item 1): the owner's acknowledgment that the official read is complete, was eligible
and is archived, refused before the read's scheduled start (30 December 2026 00:40 UTC, 19:40 on 29 December in New
York) and read again, against every rule, by every path that could make a BTC request.

All times, records and statements here are made up. Nothing connects: conftest forbids every socket, the transports are
fakes that record what reached them, and the research archive is never read (the engine has no way to; the owner's
evidence is their own words)."""
import json
from datetime import datetime, timezone

import pytest
from conftest import Clock, grant_all

from kalshi_trading import guards
from kalshi_trading import ledger as L
from kalshi_trading.live_loop import LiveLoop
from kalshi_trading.modes import backfill, feed_check, series, shadow, warmup
from kalshi_trading.strategy_a import live


def ms(*a) -> int:
    return int(datetime(*a, tzinfo=timezone.utc).timestamp() * 1000)


READ = ms(2026, 12, 30, 0, 40)
DONE = ms(2026, 12, 30, 0, 47)                     # a made-up completion of the read
ACK = ms(2026, 12, 30, 0, 50)                      # a made-up acknowledgment
EVIDENCE = "made up: research's archive listing, read at 00:49 UTC"
OLD_STATEMENT = ("I confirm the official December 30 2026 read of the frozen test has occurred "
                 "and the protected window is closed")


def ack(led, **kw):
    kw.setdefault("read_completed_ms", DONE)
    kw.setdefault("evidence", EVIDENCE)
    return guards.ack_release(led, kw.pop("statement", guards.RELEASE_STATEMENT), kw.pop("by", "owner"), **kw)


def ledger(tmp_path, name="control.db", *, now=ACK):
    return L.Ledger(str(tmp_path / name), clock=Clock(now))


# What earlier builds wrote, and records no build writes: each opens nothing.
OLD_EARLY = dict(statement=OLD_STATEMENT, by="owner", ts=ms(2026, 12, 30, 0, 10))         # 3588cc0's form, 30 minutes before the read
OLD_AFTER = dict(statement=OLD_STATEMENT, by="owner", ts=ms(2026, 12, 30, 1, 0))          # 3588cc0's form, after the read
NEW_EARLY = dict(form=guards.RELEASE_FORM, statement=guards.RELEASE_STATEMENT, by="owner", ts=ms(2026, 12, 30, 0, 20),
                 read_completed_ms=ms(2026, 12, 30, 0, 15), evidence=EVIDENCE)               # this form, stamped before the read
NO_EVIDENCE = dict(form=guards.RELEASE_FORM, statement=guards.RELEASE_STATEMENT, by="owner", ts=ACK, read_completed_ms=DONE, evidence="")
DONE_AFTER_ACK = dict(form=guards.RELEASE_FORM, statement=guards.RELEASE_STATEMENT, by="owner", ts=ACK, read_completed_ms=ACK + 1,
                      evidence=EVIDENCE)
BAD = {"old form, 30 min before the read": OLD_EARLY, "old form, after the read": OLD_AFTER,
       "this form, stamped before the read": NEW_EARLY, "no evidence": NO_EVIDENCE, "completion after the acknowledgment": DONE_AFTER_ACK,
       "not JSON": "{", "nothing": None}


def forced(tmp_path, rec, *, now=ACK):
    """A control ledger with `rec` forced into its file, as a restored backup or an earlier build would leave it."""
    led = ledger(tmp_path, now=now)
    if rec is not None:
        led.set_meta("release_ack", rec if isinstance(rec, str) else json.dumps(rec))
    return led


# ------------------------------------------------------------------------------------------ the acknowledgment itself
def test_an_attempted_early_acknowledgment_is_refused_to_the_millisecond_and_records_nothing(tmp_path):
    for now in (ms(2026, 12, 30), READ - 1):                       # 00:00 (what 3588cc0 accepted) and 00:39:59.999
        led = ledger(tmp_path, f"c{now}.db", now=now)
        with pytest.raises(guards.NotReleased, match="00:40 UTC; acknowledgment refused before then"):
            ack(led, read_completed_ms=READ)
        assert led.get_meta("release_ack") is None
        assert led.db.execute("SELECT COUNT(*) FROM journal WHERE kind = 'release_ack'").fetchone()[0] == 0
        led.close()
    at_start = ledger(tmp_path, "start.db", now=READ)              # 00:40:00.000: the lower bound itself, with a completion then
    ack(at_start, read_completed_ms=READ)
    assert guards.require_release(at_start)["read_completed_ms"] == READ
    at_start.close()


def test_the_normal_sequence_records_the_completion_and_the_evidence_and_status_shows_it(tmp_path):
    led = ledger(tmp_path)
    assert guards.release_state(led) == dict(acknowledged=False, on_record=False,
                                             problem="no owner acknowledgment that the official read occurred (kt ack-release)")
    ack(led)
    rec = guards.require_release(led)
    assert rec == dict(form=2, statement=guards.RELEASE_STATEMENT, by="owner", ts=ACK, read_completed_ms=DONE, evidence=EVIDENCE)
    assert guards.release_state(led) == dict(acknowledged=True, on_record=True, problem=None)
    led.close()


@pytest.mark.parametrize("statement", [OLD_STATEMENT,                            # 3588cc0's: says nothing of the archive
                                       guards.RELEASE_STATEMENT.replace(" and its result is archived", ""),
                                       guards.RELEASE_STATEMENT.replace("was an eligible read", "was not an eligible read"),
                                       "yes it happened"])
def test_a_statement_without_the_archive_or_eligibility_is_refused(tmp_path, statement):
    led = ledger(tmp_path)
    with pytest.raises(guards.NotReleased, match="does not match the required text exactly"):
        ack(led, statement=statement)
    assert led.get_meta("release_ack") is None
    led.close()


@pytest.mark.parametrize("evidence", ["", "   ", "archived", None])
def test_missing_archive_evidence_is_refused(tmp_path, evidence):
    led = ledger(tmp_path)
    with pytest.raises(guards.NotReleased, match="what you checked"):
        ack(led, evidence=evidence)
    assert led.get_meta("release_ack") is None
    led.close()


def test_a_postponed_read_is_acknowledged_only_after_it_completes(tmp_path):
    """The read moved to 31 December 03:00 (made up). Before it completes, no truthful completion time exists: one in
    the future is refused, as is one before the scheduled start, and a missing one. After it completes, the same
    acknowledgment is accepted. The code's lower bound stays the scheduled start: a later read only waits longer."""
    postponed = ms(2026, 12, 31, 3, 0)
    led = ledger(tmp_path, now=ms(2026, 12, 31, 1, 0))
    with pytest.raises(guards.NotReleased, match="later than now"):
        ack(led, read_completed_ms=postponed)
    with pytest.raises(guards.NotReleased, match="before the read's scheduled start"):
        ack(led, read_completed_ms=READ - 1)
    with pytest.raises(guards.NotReleased, match="state when the read completed"):
        ack(led, read_completed_ms=None)
    assert led.get_meta("release_ack") is None
    led.close()
    later = ledger(tmp_path, "later.db", now=postponed + 600_000)
    ack(later, read_completed_ms=postponed)
    assert guards.require_release(later)["read_completed_ms"] == postponed
    later.close()


def test_an_unsuccessful_or_ineligible_read_cannot_be_acknowledged(tmp_path):
    """There is no statement for a read that failed or was not eligible: the only accepted text says it is complete,
    was eligible and is archived. The window stays sealed, and nothing is recorded."""
    led = ledger(tmp_path)
    for said in ("I confirm the official December 30 2026 read of the frozen test failed",
                 guards.RELEASE_STATEMENT.replace("is complete", "is incomplete")):
        with pytest.raises(guards.NotReleased):
            ack(led, statement=said)
    assert led.get_meta("release_ack") is None and guards.release_state(led)["acknowledged"] is False
    led.close()


@pytest.mark.parametrize("text, want", [("2026-12-30T00:52:00Z", ms(2026, 12, 30, 0, 52)), ("2026-12-30T00:52:00+00:00", ms(2026, 12, 30, 0, 52)),
                                        ("2026-12-29T19:52:00-05:00", ms(2026, 12, 30, 0, 52))])
def test_the_completion_time_needs_an_explicit_offset(text, want):
    assert guards.parse_utc_ms(text) == want


@pytest.mark.parametrize("text", ["2026-12-30T00:52:00", "2026-12-29 19:52", "tonight", ""])
def test_a_completion_time_without_an_offset_is_refused(text):
    with pytest.raises(guards.NotReleased):
        guards.parse_utc_ms(text)


@pytest.mark.parametrize("which", sorted(BAD))
def test_a_stored_record_that_breaks_a_rule_opens_nothing_and_status_says_why(tmp_path, which):
    led = forced(tmp_path, BAD[which])
    with pytest.raises(guards.NotReleased, match="BTC modes are sealed"):
        guards.require_release(led)
    state = guards.release_state(led)
    assert state["acknowledged"] is False and state["problem"]
    led.close()


def test_a_new_acknowledgment_replaces_an_old_early_record(tmp_path):
    led = forced(tmp_path, OLD_EARLY)
    ack(led)
    assert guards.require_release(led)["form"] == guards.RELEASE_FORM
    led.close()


# ------------------------------------------------------------------------------------------ every path that could ask
def stops(tmp_path) -> list:
    """Both STOP switches, set (made-up places): the feed check's own gate, which comes before the release's."""
    out = [str(tmp_path / "STOP"), str(tmp_path / "sender-STOP")]
    for path in out:
        open(path, "a").close()
    return out


class Connect:
    def __init__(self):
        self.calls = []

    def __call__(self, host, path, headers=None):
        self.calls.append(host)
        raise ConnectionRefusedError("a fake: nothing is opened")


@pytest.fixture
def online(monkeypatch):
    """The gates as on the server (KT_OFFLINE unset) for the gate functions only; conftest still forbids sockets and
    every transport here is a fake."""
    monkeypatch.setattr(guards, "offline", lambda: False)
    monkeypatch.delenv("KT_OFFLINE", raising=False)


@pytest.mark.parametrize("which", sorted(BAD))
def test_every_start_up_reconnect_request_diagnostic_and_backfill_path_refuses_a_bad_record(tmp_path, online, which, monkeypatch):
    led = forced(tmp_path, BAD[which])
    path = str(tmp_path / "control.db")
    connect = Connect()
    with pytest.raises(guards.NotReleased):                                   # a source opened at start-up
        live.open_source("coinbase", led, connect=connect)
    with pytest.raises(guards.NotReleased):                                   # every reconnection reads the file again
        live.opener("kraken", path, connect=connect)()
    with pytest.raises(guards.NotReleased):                                   # every REST request (listings, candles, options)
        live.gates_open(path)
    assert connect.calls == []
    assert any(b.startswith("release") for b in shadow.readiness(led, str(tmp_path / "art"))["blockers"])   # the shadow run's start
    assert feed_check.refusal(state_dir=str(tmp_path), artifacts_dir=str(tmp_path / "art"), seconds=feed_check.MIN_SECONDS,
                              permission="made up, in a test", stop_files=stops(tmp_path)).startswith("release: BTC modes are sealed")   # the diagnostic
    with pytest.raises(guards.NotReleased):                                   # the candle backfill
        backfill._require(led, True, ACK)
    monkeypatch.setattr(warmup, "ADOPTED", True)
    assert warmup.why_not(led) == "no release acknowledgment is on record"   # the (unadopted) warm-up exception
    with pytest.raises(guards.NotReleased):                                   # a BTC market's loop
        LiveLoop(strategy=None, sync=None, ticker="KXBTC15M-27JAN051500-00", sink=None, control_ledger=led)

    class Permit:
        phase = "observe"

        def require_live(self, now):
            raise AssertionError("the release is read before the authorization")
    with pytest.raises(guards.NotReleased):                                   # the series run itself
        series.live_run(permit=Permit(), control_path=path, shadow_ledger=None, artifacts_dir=str(tmp_path / "art"),
                        state_dir=str(tmp_path), api=None, fees=None, halt=None)
    led.close()


def test_with_a_good_record_every_path_passes_the_release_and_reaches_its_next_gate(tmp_path, online):
    led = ledger(tmp_path)
    ack(led)
    path = str(tmp_path / "control.db")
    connect = Connect()
    with pytest.raises(ConnectionRefusedError):                               # the release passed: the fake transport was reached
        live.open_source("coinbase", led, connect=connect)
    with pytest.raises(ConnectionRefusedError):
        live.opener("kraken", path, connect=connect)()
    assert connect.calls == ["ws-feed.exchange.coinbase.com", "ws.kraken.com"]
    assert live.gates_open(path)["form"] == guards.RELEASE_FORM
    assert not any(b.startswith("release") for b in shadow.readiness(led, str(tmp_path / "art"))["blockers"])
    # Since the data grants (Prompt 23 section 3), the next gate of the feed check and the backfill is the owner's grant
    # of the data for that use: none is on record here, so each refuses there, after the release has passed.
    assert feed_check.refusal(state_dir=str(tmp_path), artifacts_dir=str(tmp_path / "art"), seconds=feed_check.MIN_SECONDS,
                              permission="made up, in a test", stop_files=stops(tmp_path)).startswith("data rights:")
    with pytest.raises(guards.DataNotGranted, match="coinbase_candles for history use: no grant on record"):
        backfill._require(led, True, ACK)
    grant_all(led)
    assert feed_check.refusal(state_dir=str(tmp_path), artifacts_dir=str(tmp_path / "art"), seconds=feed_check.MIN_SECONDS,
                              permission="made up, in a test", stop_files=stops(tmp_path)).startswith("model:")
    assert backfill._require(led, True, ACK)["form"] == guards.RELEASE_FORM
    led.close()


def test_a_record_replaced_while_a_run_is_up_refuses_its_next_connection(tmp_path, online):
    """A running process holds no copy of the release: an old-form record put back (a restored backup) refuses the
    very next connection attempt and request, without a restart."""
    led = ledger(tmp_path)
    ack(led)
    path = str(tmp_path / "control.db")
    connect = Connect()
    with pytest.raises(ConnectionRefusedError):
        live.opener("bitstamp", path, connect=connect)()
    led.set_meta("release_ack", json.dumps(OLD_AFTER))
    with pytest.raises(guards.NotReleased, match="earlier form"):
        live.opener("bitstamp", path, connect=connect)()
    with pytest.raises(guards.NotReleased, match="earlier form"):
        live.gates_open(path)
    assert connect.calls == ["ws.bitstamp.net"]
    led.close()
