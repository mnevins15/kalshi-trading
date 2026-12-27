"""The release, command by command, as the owner would type it, on a controllable clock (Prompt 23, section 2).

PRIVATE: it uses the approved model and its parity record (`artifacts/`), so it is skipped where the handoff is absent
(CI has none). The clock is this process's wall clock moved for the test alone (`Owner.at`: `time.time` replaced by the
real time plus a fixed offset). The engine reads `time.time` and nothing else for the time of day, so the commands' own
ledgers and every check of time read the made-up instant and run as written; no production code was changed for it.
Nothing is written in advance: the acknowledgment, the grants, the authorization and the arm are the commands' own
records. The exchange is a stand-in at its boundary (`cli._connect`) that is never asked anything (any use fails the
test); no test here opens a connection (conftest forbids it).

What a single run of the production code cannot show here, and where it is shown instead, is listed at the end of
docs/RELEASE_REHEARSAL.md: eight observed markets (a live run is paced by the wall clock, and the offline rehearsal
refuses BTC names by design), the paper phase (the options input is disabled in this build), the pilot (separate
tests on a local fake venue across real process boundaries) and Stage B (its own tests and CI jobs).
"""
from __future__ import annotations

import glob
import json
import os
import re
import time
from datetime import datetime, timezone

import pytest

from kalshi_trading import cli, guards
from kalshi_trading import ledger as L
from kalshi_trading.modes import feed_check

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ART = os.path.join(ROOT, "artifacts")
HAVE = (bool(glob.glob(os.path.join(ART, "IMPORT_RECORD-*.json"))) and os.path.exists(os.path.join(ART, "PARITY_VERIFIED.json")))
pytestmark = pytest.mark.skipif(not HAVE, reason="the private handoff or its parity record is not present")

GRANTED = ("kalshi", "brti", "coinbase", "coinbase_candles", "kraken", "bitstamp")      # never deribit: no permitted route
BASIS = "made up for an offline test: no agreement was read"


def ms(*a) -> int:
    return int(datetime(*a, tzinfo=timezone.utc).timestamp() * 1000)


class Api:
    """The exchange at its boundary: who the account is. Any other use is a failure of the test."""
    env, account = "prod", "acct-rehearsal"

    def __getattr__(self, name):
        raise AssertionError(f"the rehearsal's exchange was asked {name!r}")


REAL_TIME = time.time


class Owner:
    """The owner at the keyboard: `kt` with this configuration at a chosen instant (this process's wall clock, moved
    for the test alone; the engine reads `time.time` and nothing else for the time of day)."""

    def __init__(self, tmp_path, monkeypatch, capsys):
        self.state = tmp_path / "state"
        self.state.mkdir()
        self.cfg = tmp_path / "local.toml"
        self.cfg.write_text(f'state_dir = "{self.state}"\nartifacts_dir = "{ART}"\n[production]\nread_enabled = true\n'
                            '[backfill]\nenabled = true\n')
        self.mp, self.capsys = monkeypatch, capsys
        monkeypatch.setattr(cli, "_connect", lambda cfg, env: Api())

    def at(self, when_ms: int) -> None:
        off = when_ms / 1000 - REAL_TIME()
        self.mp.setattr(time, "time", lambda: REAL_TIME() + off)

    def kt(self, *args) -> tuple[int, str]:
        self.capsys.readouterr()
        code = cli.main(["--config", str(self.cfg), *args])
        out = self.capsys.readouterr()
        return code, out.out + out.err

    def control(self) -> L.Ledger:
        return L.Ledger(str(self.state / "control.db"), readonly=True)

    def online_for_this_call(self, *args) -> tuple[int, str]:
        """`kt` with the offline switch lifted for one call that asks nothing of any host (conftest still forbids every
        connection): the gates behind the offline refusal, as a host would meet them."""
        with self.mp.context() as m:
            m.delenv("KT_OFFLINE", raising=False)
            return self.kt(*args)

    def feed_check_refusal(self):
        """The feed check's own gates, as `kt feed-check` reads them, with the offline switch lifted for this call only
        (it asks nothing of any host; conftest still forbids every connection)."""
        with self.mp.context() as m:
            m.delenv("KT_OFFLINE", raising=False)
            (self.state / "STOP").touch()                # the feed check runs only with the STOP switch set; it changes none
            return feed_check.refusal(state_dir=str(self.state), artifacts_dir=ART, seconds=60, permission=BASIS,
                                      stop_files=[str(self.state / "STOP")])


def ack(o, completed: str):
    return o.kt("ack-release", "--statement", guards.RELEASE_STATEMENT, "--by", "owner", "--read-completed-at", completed,
                "--evidence", "made up for an offline test: no read was checked")


def test_a_wall_clock_alone_opens_nothing_even_weeks_after_the_read(tmp_path, monkeypatch, capsys):
    o = Owner(tmp_path, monkeypatch, capsys)
    o.at(ms(2027, 1, 15, 12))                                                    # the read postponed, failed or never confirmed
    code, out = o.kt("shadow", "check", "--phase", "observe")
    assert code == 1 and "release: BTC modes are sealed" in out
    assert o.feed_check_refusal().startswith("release:")
    code, out = o.online_for_this_call("backfill", "preview", "--permission", BASIS, "--days", "7")
    assert code == 2 and "sealed" in out
    code, out = o.kt("pilot", "gates")
    assert code != 0 and "release" in out.lower()


def test_the_release_sequence_from_before_the_read_to_an_armed_observe_run(tmp_path, monkeypatch, capsys):
    o = Owner(tmp_path, monkeypatch, capsys)
    (o.state / "STOP").write_text("set by the owner\n")                          # as on the host: the engine's STOP is set

    # ---- 29 December 23:59:59 UTC (18:59:59 New York): nothing BTC may begin
    o.at(ms(2026, 12, 29, 23, 59, 59))
    code, out = o.kt("model-check")
    assert code == 0 and "MODEL CHECK: PASS" in out, out                         # the approved model, its digest and parity
    code, out = ack(o, "2026-12-29T23:59:00Z")
    assert code == 2 and "scheduled for 2026-12-30 00:40 UTC" in out
    code, out = o.kt("shadow", "check", "--phase", "observe")
    assert code == 1 and "release: BTC modes are sealed" in out
    assert o.feed_check_refusal().startswith("release:")
    code, out = o.kt("shadow", "preview", "--phase", "observe", "--until", "2027-01-02T00:00")
    assert code == 2 and "sealed" in out
    code, out = o.online_for_this_call("backfill", "preview", "--permission", BASIS, "--days", "7")
    assert code == 2 and "sealed" in out
    assert guards.release_state(o.control())["acknowledged"] is False

    # ---- 30 December 00:45 UTC: the read has begun; an acknowledgment of a completion still ahead is refused
    o.at(ms(2026, 12, 30, 0, 45))
    code, out = ack(o, "2026-12-30T00:48:00Z")
    assert code == 2 and "later than now" in out
    code, out = ack(o, "2026-12-30T00:39:00Z")
    assert code == 2 and "before the read's scheduled start" in out
    assert guards.release_state(o.control())["acknowledged"] is False

    # ---- 30 December 00:50 UTC (19:50 New York): the owner acknowledges a completed, eligible, archived read
    o.at(ms(2026, 12, 30, 0, 50))
    code, out = ack(o, "2026-12-30T00:48:00Z")
    assert code == 0, out
    st = guards.release_state(o.control())
    assert st["acknowledged"] is True and st["problem"] is None
    rec = json.loads(o.control().get_meta("release_ack"))
    assert 0 <= rec["ts"] - ms(2026, 12, 30, 0, 50) < 5_000                     # the command's own clock: the made-up time
    assert rec["read_completed_ms"] == ms(2026, 12, 30, 0, 48)

    # without a grant every BTC source is refused before a connection, and the candles before a request
    assert o.feed_check_refusal().startswith("data rights:")
    code, out = o.online_for_this_call("backfill", "preview", "--permission", BASIS, "--days", "7")
    assert code == 2 and "coinbase_candles" in out and "history" in out
    for source in GRANTED:
        code, out = o.kt("data-grant", source, "--use", "diagnostic", "--use", "observe", "--basis", BASIS, "--by", "owner")
        assert code == 0, out
    st = guards.grants_state(o.control())
    assert st["deribit"] == "none" and all(st[s] == ["diagnostic", "observe"] for s in GRANTED)
    assert o.feed_check_refusal() is None                                        # it could run now: a diagnostic, nothing qualifies
    code, out = o.online_for_this_call("backfill", "preview", "--permission", BASIS, "--days", "7")
    assert code == 2 and "history" in out                                        # observe and diagnostic grants are not a history grant

    # the observe phase: ready, previewed and armed through the owner's own commands; it can never send an order
    code, out = o.kt("shadow", "check", "--phase", "observe")
    assert code == 0 and "SHADOW (observe phase): ready" in out
    code, out = o.kt("shadow", "preview", "--phase", "observe", "--until", "2027-01-02T00:00")
    assert code == 0, out
    run_id = re.search(r"--run-id (\S+)", out).group(1)
    phrase = re.search(r'--approve "([^"]+)"', out).group(1)
    code, out = o.kt("shadow", "arm", "--run-id", run_id, "--approve", phrase)
    assert code == 0, out
    armed = json.loads(out[out.index("{"):out.rindex("}") + 1])
    assert armed["armed"] == run_id and armed["phase"] == "observe" and armed["can_send_orders"] is False
    code, out = o.kt("shadow", "arm", "--run-id", run_id, "--approve", phrase)  # single use
    assert code == 2

    # the observe run itself does not start while the engine's STOP is set (the feed check above reads no STOP)
    code, out = o.kt("shadow", "run")
    assert code == 2 and "the STOP switch is set" in out

    # the paper phase and the pilot stay blocked, each for its own reasons, read from files
    code, out = o.kt("shadow", "check", "--phase", "paper")
    assert code == 1 and "input options" in out and "input warmup" in out, out
    code, out = o.kt("pilot", "gates")
    assert code != 0 and "BTC modes are sealed" not in out, out

    # a withdrawal is read at the next use (the observe run's own start-up check, `series.data_rights_for`, as
    # `series.live_run` calls it): the run is then refused, and the feed check diagnoses the granted subset only
    from kalshi_trading.modes import series
    uses, attach = series.data_rights_for(o.control(), phase="observe", data_use=None, pilot=False, options=series.options_enabled())
    assert uses == ("observe",) and "deribit" not in attach and sorted(attach) == sorted(series.RUN_SOURCES)
    code, out = o.kt("data-withdraw", "kraken", "--by", "owner", "--why", "made up for an offline test")
    assert code == 0, out
    with pytest.raises(guards.DataNotGranted, match="kraken"):
        series.data_rights_for(o.control(), phase="observe", data_use=None, pilot=False, options=series.options_enabled())
    assert o.feed_check_refusal() is None
    _, attach = series.data_rights_for(o.control(), phase="observe", data_use="diagnostic", pilot=False, options=series.options_enabled())
    assert "kraken" not in attach and "deribit" not in attach
