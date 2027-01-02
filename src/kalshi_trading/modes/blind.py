"""BLIND OBSERVATION: an observe run whose answers nobody on this side can read before Research has finished its own read.

The run receives the sources, feeds the rule and judges its inputs exactly as any observe run does (`series.SeriesRun`).
What differs is where the answers go.

  SEALED    (`blind_log.py`: this machine can write it and cannot read it) every decided second of every market: the row as
            the strategy process returned it, with the health of the feed and of the options input, the ladder read, the
            look-backs and the lateness; the quotes each ladder read was made of; every market's whole report, with its result,
            settlement value, strike, counts and evidence; the frozen contract check; the run's whole last status; and what an
            error said.
  VISIBLE   `SHOWN`, wherever something is shown: the status file, the log, every command, the ledgers, the gates, the alerts.

WHAT THIS FILE KEEPS: nothing visible depends on anything the strategy process ANSWERS, only on whether it answers at all,
and nothing depends on how a market ended. So what is shown is built here, fact by fact (`facts`), and never filtered out
of a report that holds the rest; a reason given in words becomes the name of a source (`source_of`); an error is told by
its type (`closed`). There is no market log, no ladder record, no comparison with published candles, no pilot evaluator
and no credit toward any gate.

WHEN IT IS DONE tells nothing either. The more the rule answers, the longer its answers take to record. So what a second
leaves to be seen (the records on the disk, the status file, the line of the log, the sign of life) is done at the START of
the next one, before the rule is asked anything in it (`series.assemble`), and what a process leaves at its end, at the next
whole second (`Sealer.end`). One thing is left: a second whose work takes longer than a second delays all that follow it.
How many were late is shown. And the spot minutes of the interval, which the run needs at a restart, stand on the disk in
clear, as in any run: they are public prices, and how a market ended follows from them.

It does not say that an interval is blind, eligible or usable in any research: that is Research's to say. Nor does it know
who holds the key that opens the log: nothing here makes, asks for or stores one."""
from __future__ import annotations

import json
import os
import sqlite3
import time

from .. import blind_log, guards
from ..engine import PermitError
from . import shadow

SHOWN = ("run_id", "phase", "series", "blind", "what_this_is", "can_send_orders", "at_s", "stopped", "seconds", "seconds_decided_late",
         "seconds_the_feed_was_unhealthy", "feed", "options_input", "hourly_ladder_connected", "last_data_ms", "connections", "reconnections",
         "sources_ended", "markets_begun", "markets_the_second_process_failed_on", "records_sealed", "a_record_could_not_be_sealed",
         "sealed_to_key_sha256", "spot_record", "candle_history", "five_pm_exclusion")
IN_THE_LOG = ("run_id", "phase", "blind", "can_send_orders", "seconds", "seconds_decided_late", "seconds_the_feed_was_unhealthy", "feed",
              "options_input", "hourly_ladder_connected", "reconnections", "sources_ended", "markets_begun",
              "markets_the_second_process_failed_on", "records_sealed")          # of those, what the log's line has every ten minutes
NOTE = ("BLIND OBSERVATION: what the rule answers, and how each market ended, is sealed in a record this machine cannot open. What is "
        "shown is the health of the feeds and of this process, and nothing else.")
VISIBLE = ("whether the process runs; how many seconds it handled, how many of them late and how many with an unhealthy feed, and which source "
           "made it so; when each source last gave data, how often it connected, whether it ended; whether the options input is current and the "
           "hourly ladder connected; how many markets were begun, on how many the second strategy process failed, and how many records were "
           "sealed; the minutes in the spot record; the number of events the 5 pm policy left out. Also what ended the run or a process of it, an "
           "error by its type alone; the second each record was written in; the computing time and memory its processes use, which everyone with a "
           "login on this machine can read and which tell whether the rule had values for a market; and the spot minutes themselves: public prices, "
           "from which anyone can work out how a market ended")
SEALED = ("every second's answer of the rule (value, side, limit and what led to them), the quotes of the hourly strikes it read, every market's "
          "result, settlement value, strike, counts, look-backs and evidence, the check of the strike and the settlement value, the messages of "
          "errors, and the run's full status")
PERMISSION_OVER = "its permission ended, was revoked or came to a closed interval"
WINDOW_OVER = "the authorization's window is over"
SECOND = ("second", "row", "health", "options", "ladder_read", "look_backs_short", "late_ms")       # what one second of a sealed market is, in order
NAMES = ("kalshi", "kalshi_index", "kalshi_rest", "kalshi_hourly", "kalshi_hourly_rest", "coinbase", "coinbase_candles", "kraken", "bitstamp")


class BlindFault(RuntimeError):
    """A fault of a blind run, told by its type alone."""


def keep_in_memory() -> None:
    """No core dump of this process, and no look into its memory by another of the same user (`guards.undumpable`); refused where
    the system does not take it. The strategy process is the frozen one and is started as it is: its unit forbids it a core file."""
    try:
        guards.undumpable()
    except OSError as e:
        raise shadow.ShadowBlocked(f"this process could not be kept from leaving its memory on the disk ({type(e).__name__}): a blind "
                                   "observation does not start without that. Nothing was started, opened or asked") from None


def pause(clock) -> None:
    """To the next whole second, once: a process's end is seen then, however long what it had left took to record."""
    time.sleep((1000 - clock() % 1000) / 1000)


# ------------------------------------------------------------------------------------------- the key
def usable(key) -> str:
    """The sealing key from the configuration, when something can be sealed to it here; refused otherwise."""
    why = "there is none" if key is None else blind_log.key_problem(key)
    if why is not None:
        raise shadow.ShadowBlocked(f"a blind observation needs a public key to seal to, [blind] seal_public_key in the configuration: {why}. "
                                   "Nothing was started, opened or asked")
    return key


def key_of(permit) -> str | None:
    """The key a blind run's authorization names; None for any other run. Half a blind authorization is refused."""
    blind, key = getattr(permit, "blind", False), getattr(permit, "seal_key", None)
    if blind is False and key is None:
        return None
    if blind is not True or permit.phase != "observe" or getattr(permit, "evaluator", False):
        raise shadow.ShadowBlocked("only an observe run without the pilot's evaluator can be blind, with the key it seals to in its authorization")
    return usable(key)


def agreed(permit, configured) -> None:
    """At every start of a blind run: the configuration still names the key its owner approved."""
    key = key_of(permit)
    if key is not None and configured != key:
        raise shadow.ShadowBlocked("the configuration does not name the key this blind observation was approved with ([blind] seal_public_key): "
                                   "put that key back, or preview again")


def statement(key: str) -> dict:
    """What the preview shows of it, and so what the approval binds."""
    return dict(sealed_to=key, sealed_to_key_sha256=blind_log.key_sha256(key), visible=VISIBLE, visible_fields=list(SHOWN), sealed=SEALED,
                who_can_open_it="whoever holds the private key that belongs to this public key. This machine does not have it, and who does "
                                "is not known here: agree it with Research first, and compare the SHA-256",
                what_it_earns="nothing here: no gate can read it, so none of its markets counts toward the eight observed ones",
                what_it_does_not_say="that the interval is blind, eligible or usable in any research: that is Research's to say")


# ------------------------------------------------------------------------------------------- what is sealed
class Sealer:
    """What one process of a blind run seals, as it goes (`series.SeriesRun` hands it over, in the pump's thread). A record is
    made when there is something to record (`_make`), and is on the disk only later (`write`)."""

    def __init__(self, folder: str, permit, clock):
        self.log = blind_log.SealedLog(os.path.join(folder, f"{permit.run_id}.sealed"), permit.run_id, key_of(permit), clock)
        self.permit, self.clock = permit, clock
        self.before = {"counted": _counted(os.path.join(folder, "status.json"), permit.run_id), "found": self.log.count}
        self.rows: dict = {}                                     # market -> its seconds so far, each as the text it is sealed as
        self.quotes: dict = {}                                   # market -> minute's end -> strike -> [bid, ask, state of its book], as read then
        self.made: list[bytes] = []                              # records not yet on the disk, in order
        self.second_process_failures = 0
        self.failed = self.ended = False                         # something it had to record is lost; its last record is on the disk

    def _make(self, kind: str, rest: dict, ticker: str | None = None) -> None:
        """One record. The last key is the seconds', already text: they are not parsed again to be written."""
        head = json.dumps(dict(rest, kind=kind, ticker=ticker, made_at_ms=int(self.clock()), columns=SECOND), default=str)
        self.made.append(blind_log.pack(f'{head[:-1]}, "seconds": [{", ".join(self.rows.get(ticker, ()))}]}}', dict(kind=kind, ticker=ticker)))

    def write(self, _second: int | None = None) -> None:
        """Everything made so far, on the disk. Raises `SealError` when it cannot be: the run ends, and never goes on unrecorded."""
        while self.made:
            there = self.log.count
            try:
                self.log.add(self.made[0])
            finally:
                if self.log.count > there:                       # it has its name, whatever failed after that: it is not sealed a second time
                    del self.made[0]

    def start(self, **about) -> None:
        """Before a source is opened: what runs, and the proof that this folder and this key can be written to."""
        self._make("start", dict(about, window_from_ms=self.permit.start_ts, window_until_ms=self.permit.end_ts, records_before=self.before))
        self.write()

    def second(self, ticker: str, s: int, row, health, options, ladder_read, quotes, short, late_ms) -> None:
        self.rows.setdefault(ticker, []).append(json.dumps(
            [s, row, [health.ok, health.reason], None if options is None else [options.ok, options.reason], ladder_read, short, late_ms], default=str))
        if ladder_read is not None:
            self.quotes.setdefault(ticker, {}).setdefault(ladder_read["minute"], {}).update(quotes)

    def market(self, ticker: str, report: dict, contract, *, cut_short: bool = False) -> None:
        """A market's whole report, as an open observe run writes it, the quotes its ladder reads were made of, and its seconds."""
        self._make("market", dict(report=report, contract_check=contract, cut_short=cut_short, ladder_quotes=self.quotes.get(ticker, {})), ticker)
        self.rows.pop(ticker, None)
        self.quotes.pop(ticker, None)

    def cut_short(self, markets: list[tuple]) -> None:
        """The process ends with these markets, as (ticker, what is known), unreported. What they have is sealed too. Never
        raises: an end is under way, perhaps for a reason that must not be lost (`failed` says it to whoever comes next)."""
        for ticker, known in markets:
            try:
                self.market(ticker, known, None, cut_short=True)
            except Exception:  # noqa: BLE001 - whatever it was, this market's record is not there
                self.failed = True

    def end(self, whole_status, failure: BaseException | None) -> None:
        """The process's last record: everything its status does not show, and what ended it in its own words. There is one only
        when nothing before it is lost: a log without it says so to whoever opens it. Never raises, as above."""
        try:
            if not self.failed:
                self._make("end", dict(status=whole_status(), failure=None if failure is None else [type(failure).__name__, str(failure)]))
            pause(self.clock)
            self.write()
            self.ended = not self.failed
        except Exception:  # noqa: BLE001 - as above
            self.failed = True


def _counted(path: str, run_id: str) -> int | None:
    """How many records of this run the last status written counts; None when there is none."""
    try:
        with open(path) as fh:
            last = json.load(fh)
        return int(last["records_sealed"]) if last["run_id"] == run_id else None
    except (OSError, ValueError, KeyError, TypeError):
        return None


# ------------------------------------------------------------------------------------------- what is shown
def source_of(reason) -> str:
    """The source a reason is about. The reason itself is never shown: it may quote a market, a strike or a message."""
    head = str(reason).split(":", 1)[0]
    if head in NAMES:
        return head
    if head.startswith(("options", "deribit")):
        return "options"
    return "clock" if head == "clock" or head.startswith("the machine's clock") else "other"


def identity(run) -> dict:
    return dict(run_id=run.run_id, phase=run.phase, series=run.series.series, blind=True, what_this_is=NOTE, can_send_orders=False)


def facts(a, *, spot: bool = True) -> dict:
    """THE CLOSED LIST: all that a blind run's `series.Assembly` ever says of itself (`SHOWN`; the writer adds the time and
    whether it stopped). Each fact is of the feeds, the machine, this process or the clock."""
    run, p, options = a.run, a.pump.report(), a.run.hub.options_judged(a.run.clock())
    h, hourly = run.last_health, a.subs.get("kalshi_hourly")
    return dict(identity(run), seconds=p["seconds"], seconds_decided_late=p["late_seconds"],
                seconds_the_feed_was_unhealthy=run.counts["seconds_the_feed_was_unhealthy"],
                feed=None if h is None else dict(ok=bool(h.ok), source=None if h.ok else source_of(h.reason)),
                options_input="current" if options.ok else "not attached" if "not attached" in options.reason else "not current",
                hourly_ladder_connected=hourly is not None and hourly.gen is not None,
                last_data_ms=a.last_data_ms(), connections=p["connections"], reconnections=p["reconnections"],
                sources_ended=sorted({source_of(name) for name in p["ended"]}), markets_begun=run.counts["markets_begun"],
                markets_the_second_process_failed_on=run.sealer.second_process_failures,
                records_sealed=run.sealer.log.count, a_record_could_not_be_sealed=run.sealer.failed, sealed_to_key_sha256=run.sealer.log.key_sha256,
                spot_record=None if a.store is None or not spot else a.minutes or a.store.coverage(a.pump.clock.now_ns() // 1_000_000_000),
                candle_history=None if a.backfill is None else a.backfill.report(),
                five_pm_exclusion=None if a.five_pm is None else a.five_pm.report())


def line(a, second: int) -> str:
    """The log's line of a blind run."""
    f = facts(a, spot=False)                                     # (not in it, and slow to count: `series.Assembly.count_minutes`)
    return json.dumps(dict({k: f[k] for k in IN_THE_LOG}, at_s=second), sort_keys=True)


def shown(last: dict) -> dict:
    """A blind run's status file, read back: the closed list and nothing else, whatever the file holds."""
    return {k: last[k] for k in SHOWN if k in last}


def closed(e: BaseException, sealer: Sealer) -> Exception:
    """What leaves a blind run in place of `e`, once it has begun: the same class of refusal or fault, so that the process ends
    as any run's would, and its type's name. What it said may hold the rule's own numbers: it is in the process's last record,
    or, when that one could not be written, nowhere."""
    kind = next((k for k in (shadow.ShadowBlocked, guards.NotReleased, guards.IsolationError, PermitError) if isinstance(e, k)), BlindFault)
    look = "Look at the disk (df -h) and at who owns the state folder"
    if isinstance(e, shadow.GateUnread):
        why = (": whether its permission still stands could not be read at that moment (`kt permit status`). Nobody ended the run: one whose "
               "preview lets it resume may be started again") + ("" if sealer.ended else f". The end of this process's sealed log is missing. {look}")
    elif isinstance(e, (blind_log.SealError, OSError, sqlite3.Error)):
        why = f": a file of its own could not be written. {look}" + ("" if sealer.ended else ". The end of its sealed log is missing")
    else:
        why = "; what it said is in the sealed record only" if sealer.ended else f"; what it said is lost, and so is the end of its sealed log. {look}"
    return kind(f"the blind observation ended on {type(e).__name__}{why}")


def report(run_id: str, folder: str) -> dict:
    """`kt shadow report` of a blind run: that it is blind, and how many records there are."""
    there = os.listdir(folder) if os.path.isdir(folder) else []
    return dict(run_id=run_id, blind=True, what_this_is=NOTE, sealed_records_on_disk=sum(blind_log.NAME.fullmatch(n) is not None for n in there),
                folder=folder, can_send_orders=False)
