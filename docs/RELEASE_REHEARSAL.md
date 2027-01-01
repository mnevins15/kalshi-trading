# The release, rehearsed (Prompt 23)

**On the server the release acknowledgment opens nothing any more** (1 January 2027: the December read was not an eligible
one). Five separate permissions stand in its place (`RUNBOOK.md` section 4; `tests/test_permissions.py`). The rehearsals
in this file use the acknowledgment, which only processes started offline accept. Everything after that one step is the same
code and the same gates, but for what only a permission has: its end, its revocation, its closed intervals and the first
minute a run may ask for (`tests/test_permissions.py`, and the two continuous rehearsals).

Everything here runs offline on invented times and made-up data. Nothing is fetched or sent, and no key is used.
New York is UTC−5 on these dates. "Owner decision" marks a step only the owner can take; no instruction for lifting
a STOP is given here.

## 1. One sequence through the production commands (`tests/test_release_rehearsal.py`, private)

The commands are the owner's own `kt …` lines (`cli.main`), in one process. They run against the approved model's
real import and parity records and against real ledgers. Three things are simulated:

* **the wall clock:** `time.time` is moved for the test alone. The engine reads nothing else for the time of day.
* **the exchange:** a stand-in that is never asked anything; any use fails the test.
* **the owner's statements and grants:** made-up text.

Nothing is written in advance: every record is the commands' own. The engine STOP file is set throughout.

| Instant (UTC / New York) | Command | Result | What it shows |
|---|---|---|---|
| 29 Dec 23:59:59 / 18:59:59 | `model-check` | 0, `MODEL CHECK: PASS` | the pinned digest and its parity record |
| same | `ack-release` stating a completion at 23:59 | refused: `scheduled for 2026-12-30 00:40 UTC` | `guards.READ_SCHEDULED_MS` |
| same | `shadow check --phase observe`; feed check; `shadow preview`; `backfill preview` | 1 / `release:` / 2 / 2, all sealed | nothing BTC before an acknowledgment |
| 30 Dec 00:45 / 19:45 | `ack-release` stating 00:48, then 00:39 | refused: `later than now`, then `before the read's scheduled start` | the stated completion must lie between the scheduled start and now |
| 00:50 / 19:50 | `ack-release` stating 00:48, with the owner's statement and evidence | accepted, recorded at 00:50 with completion 00:48 | owner decision: only after research confirms the read is complete, eligible and archived |
| same | feed check; `backfill preview` | `data rights:`; refused (`coinbase_candles`, `history`) | the next gate is the per-source grant |
| same | `data-grant` for six sources (diagnostic and observe; Deribit none) | recorded | owner decision, each against an actual agreement |
| same | feed check; `backfill preview` | every offline gate passes; still refused (no `history` use) | the diagnostic would next need the network, which the test never gives |
| same | `shadow check / preview / arm --phase observe` | ready, armed, `can_send_orders: false`; a second arm with the same phrase refused | single use |
| same | `shadow run` | 2, `the STOP switch is set` | the observe run needs the engine STOP lifted: owner decision |
| same | `shadow check --phase paper` | 1: input `options`, input `warmup`, and seven feeds not shown by eight observed markets | the paper phase cannot be armed in this build |
| same | `pilot gates` | blocked for its own reasons, not sealed | model scope, shadow record, spot history, safety check, account, Stage B, `pilot.enabled` |
| same | `data-withdraw kraken` | the observe run refuses before opening anything; the feed check attaches the granted subset only | a withdrawal blocks that source before any request |

A second test sets the clock to 15 January 2027 12:00 with no acknowledgment: every path stays sealed. A date
alone opens nothing.

**Where this run stops.** It stops at observing. In the stock build the paper phase cannot be armed: the options
input is never observed, because the Deribit adapter is disabled and there is no permitted route. §11 describes one
continuous run that goes on to a capped pilot order. It uses a labelled, hypothetical options route and made-up venues
at the transport boundary, and injects nothing readiness-related. The separate tests below still cover each step on
its own:

| Step | Shown by | What kind of test |
|---|---|---|
| The five permissions: each gate, expiry, revocation, closed intervals, restarts, restores | `tests/test_permissions.py`; CI `watcher-and-permissions` | in-process, real processes; real systemd in CI |
| Release gate, every early or bad record, every path that could start a request | `tests/test_release_gate.py` | in-process |
| Per-source grants before any request, withdrawal mid-run | `tests/test_data_rights.py` | in-process |
| Feed check: gates, counts, nothing a gate reads | `tests/test_feed_check.py` | in-process, scripted connections |
| Synthetic venue messages through the series run to the frozen evaluator | `tests/test_evaluator.py`; `tests/test_ladder_rollover.py` (four markets across an hourly rollover) | private, isolated strategy process |
| Eight observed markets opening the paper gate; faults; restarts | `tests/test_paper_readiness.py` | records in files |
| The paper phase and the pilot's eight, the 5 pm gap, the calendar | `tests/test_december.py`, `tests/test_release_calendar.py`, `tests/test_january.py` | invented records |
| Stage B, its proof, its recheck | `tests/test_stage_b_*.py`; CI `stage-b-operator`, `stage-b-review` | in-process; real systemd in CI |
| The pilot through the isolated sender to a loopback venue | `tests/test_sender_e2e.py`; CI `systemd-sandbox` | real processes, TLS on loopback, made-up keys |

## 2. Each phase: who runs it, what it may touch, what survives a restart

| Phase | Started by | OS user | Model scope it needs | STOPs it obeys | Keys | Requests | Writes | After a restart |
|---|---|---|---|---|---|---|---|---|
| Import, parity, model check | `sudo kt-offline …` | `kt`, by `systemd-run` with no network and every key file inaccessible | none to import; approval to pin | none | none | none | the artifacts folder only | nothing runs on its own |
| Permission given or revoked | `kt permit give` / `kt permit revoke`, on the owner's terminal | `kt` | none | none | none | none | the control ledger, and this boot's record in `/run/kt-permit` | a service's restart keeps it, a restart of the machine ends it; read afresh at every use and every second of a run |
| Data grant or withdrawal | `kt data-grant` / `kt data-withdraw` | `kt` | none | none | none | none | the control ledger | read afresh at every connection and request |
| Feed check | `kt feed-check` | `kt` | observe (infrastructure development) and parity | runs ONLY while both are set (the sender's is counted as set where user `kt` cannot see it); changes neither; works with Stage B off | data key | granted sources' market data only, bounded to 10–900 s | a report, and a copy of the spot record | one-shot; nothing resumes |
| Observe phase | `kt-shadow.service` | `kt`; `/etc/kt/exec` inaccessible | infrastructure development | engine STOP | data key | market data of granted sources; candle history only under the separate backfill authorization | `shadow.db`, the per-market record, the spot record | goes on only if its authorization said it may resume (`shadow.resume`) |
| Paper phase | `kt-shadow.service` | `kt` | paper trading | engine STOP | data key | as observe | as observe, plus paper orders in memory and on record | as observe; its look-backs start again from its own start |
| Stage B | `sudo kt-exec-run prodcheck …` | `kt-exec`, by `systemd-run` (sandboxed) | none (no strategy) | both STOPs, its own switch | data key for reads; execution key for its one order | the unrelated market only | the sender's `prodcheck.db` | one attempt ever; a restart never re-arms |
| BTC pilot | `sudo kt-pilot-start` → `kt-exec-sender@<run>.service` | `kt-exec`, group `kt-sender` | real money (not granted) | both STOPs | both, by systemd credentials | one approved market | `pilot.db`, the pilot run record, the sender ledger | `Restart=no`; a reboot ends the approval; nothing re-arms |

**Hand-offs.** One continuous read-only feed owner gathers each input. The paper consumer and the pilot's
evaluator read from it, and no second set of venue subscriptions is opened. The observe and paper phases are one
shadow run each. Moving from observe to paper is a new preview and arm, and the paper run is a new process.

## 3. The feed check

* **No observation authorization.** It needs the release, a `diagnostic` grant for each source it attaches, the
  model approved for observation, and parity (`feed_check.refusal`). Its own `--permission` text must state the
  owner's basis.
* **STOPs.** It runs only while every STOP switch is set, reads them again every second, ends within a second if
  one is lifted, and changes none. The sender's switch is in a folder user `kt` cannot look into: it is counted
  as set and reported as not verified here (`sudo kt-server-check` shows both). Stage B's switch is not read.
* **Its result is not eligibility.** Exit 0 means the diagnostic succeeded: every attached stream sent enough
  whole data and the frozen reader read Kalshi's book text as received. It still qualifies nothing. A set granted in
  part is judged on what it attached (since Prompt 27; `7b656aa` and earlier always exit 3 for one).
* **No lock conflict.** It holds the shadow run's own lock (`<state>/shadow.lock`, exclusive, never waited for) for
  its whole life. While a shadow run holds that lock, the check is refused. A shadow run started during a check is
  refused at the same lock.
* **No circular prerequisite.** The paper gate reads the observe phase's records, never the feed check's
  (`pilot_live.observed_inputs`).
* **It cannot spend or qualify anything.** It has no execution key and no order path. It works on a copy of the
  spot record, and its report is read by no gate (`tests/test_feed_check.py::test_a_run_counts_every_source_and_leaves_nothing_a_gate_reads`).

## 4. The two sets of eight, and every delay: rule, policy or implementation

| Requirement | Kind | Code | Cost on the earliest path |
|---|---|---|---|
| The rule's look-backs: the index's hour and its 5.001 s boundary sample, the ladder's preceding minute, 30 s of each venue's flow, the options windows (g − w, g − 60 s] with w up to 24 h, the seven-day window, 63 whole days and the minute before them | frozen (the model's own inputs) | `strategy_a/lookback.py`, `strategy_a/deribit.py`, `modes/backfill.py` | 1 h 5.001 s for the index at each process start |
| No data from 8–28 December (all sources), 7–29 December (options and minute history), the 5 pm block | owner and research policy | `guards`, `fivepm` | options first whole on 31 December 00:00 UTC; four markets a day never run |
| Eight consecutive clean **paper** markets before the pilot, every look-back present from each market's first eligible decision to its last | owner policy | `pilot_live.shadow_evidence`, `HEALTHY_MARKETS` | 2 h |
| Zero accepted ladder differences | owner policy | `LADDER_DIFFERENCES_ACCEPTED` | none if clean |
| At most one quarter-hour between the eighth and the pilot's market | owner policy (22 December) | `INTERVENING_MAX` | 15 min |
| Arm at least 2 s before the opening | owner, provisional | `pilot.ARM_LEAD_MIN_MS` | none: the arm falls inside the intervening quarter-hour |
| 300 ms from the second to the transport hand-off | owner, provisional | `pilot_core`, the sender | refusals only |
| Eight consecutive whole **observed** markets before the paper phase can be armed | implementation, provisional ("the same eight as the pilot's gate") | `pilot_live.observed_inputs` | 2 h plus the checks |
| The paper run is a new process, so its look-backs start again | implementation (a process boundary) | `shadow_run.start` | 1 h on the earliest path (first paper market 03:15 instead of 02:15) |
| The published candles are asked for 120 s after a close (once more after 1 h; given up after 6 h) | implementation, provisional | `ladder.FIRST_ASK_S`, `SECOND_ASK_S`, `GIVE_UP_S`; read by `pilot_live.ladder_evidence` | 2 min, plus the exchange's time to answer, which is not known. The traces here INVENT 10 s for the answer (130 s in all) and 60 s for the result; `series.RESULT_WAIT_S` (900 s) is only how long the listing is asked for a closed market's result. All inside the intervening quarter-hour, if the exchange is that quick |
| The last of the eight closed within an hour | implementation | `HEALTHY_WITHIN_S` | none on the earliest path |

So the "two sets of eight" are real, and they are of different kinds. The eight paper markets are the owner's
pilot gate. The eight observed markets are this build's paper gate.

## 5. A dated trace

Two assumptions in this build: the options input observed and healthy (impossible today), and the Coinbase-only
exception adopted (it is not). Results below come from `tests/test_december.py` and
`tests/test_release_calendar.py` unless marked as arithmetic.

| UTC | New York | Event |
|---|---|---|
| 30 Dec 00:40 | 29 Dec 19:40 | the read's scheduled start: every acknowledgment before it is refused |
| 30 Dec 00:50 | 19:50 | earliest acknowledgment (made-up); grants; observe arm; feed owner from 00:50:20 |
| 30 Dec 00:45–01:45 opens | 19:45–20:45 | missed or uncovered: the index's hour is not yet whole |
| 30 Dec 02:00 | 21:00 | first market with every look-back covered (its eighth would close at 04:00); without options, none counts |
| 30 Dec 21:15–22:00 closes | 16:15–17:00 | excluded by the 5 pm policy, never run |
| 31 Dec 00:00 | 30 Dec 19:00 | the options record's first whole widest window |
| 31 Dec 00:00–02:00 | 19:00–21:00 | eight observed markets |
| 31 Dec 02:02:10 | 21:02:10 | paper gate met (close plus 130 s) |
| 31 Dec 03:15–05:15 | 22:15–00:15 | eight paper markets; the first is the first covered after the paper run's own start |
| 31 Dec 05:30 | 00:30 | **first pilot opening** (closes 05:45); arm by 05:29:58; first refusal before it: any earlier opening |

Variations:

* **A late acknowledgment.** At 31 December 14:00 the gate is met at 17:17 and the pilot opens at **20:45** UTC
  (15:45 New York), the last opening before the 5 pm gap. At 19:00 the 5 pm exclusion breaks the observe run; the
  gate is met on 1 January at 00:02 and the pilot opens at **03:30** UTC (31 December 22:30 New York).
* **An unready source.** One expiry in doubt until a trade at 00:52:30 moves the paper-straight reading from 02:15 to
  03:15. With no options route at all, the first refusal is `shadow check --phase paper` (input `options`),
  whatever the date. With a source's grant missing or withdrawn, the first refusal comes at the observe run's start,
  before any connection (`tests/test_data_rights.py`).
* **A gap or restart at a phase change.**
  * A paper run that restarts starts its look-backs again. The market the restart cut does not count, and eight
    new ones are needed (`tests/test_paper_readiness.py::test_a_paper_runs_own_markets_show_the_inputs_after_a_restart_and_the_market_a_restart_cut_does_not`).
  * A look-back one millisecond short refuses the pilot's preview, and a feed restart refuses its arm
    (`tests/test_sender_e2e.py`).
  * A break inside a market latches the pilot's stop; later healthy ticks do not erase it.
* **The current policy, no exception.** The seven-day window is first whole on 6 January 00:01 UTC (5 January 19:01
  New York). The 63 days are first whole on 4 March at 00:00 UTC. Under the launch criteria (27 December) a market
  counts only on a whole history at its own open, in the observe phase too, so the sequence starts there: eight
  observed markets 00:00 to 01:45, the paper gate at 02:02:10, eight paper markets 03:15 to 05:00, and the first pilot
  opening at **4 March 05:30 UTC** (00:30 New York), if every other gate were met. The earlier figure, 00:15 UTC,
  rested on paper markets of 3 March, none of which counts (`docs/LAUNCH_CRITERIA.md`, "The calendar under these
  criteria"; `tests/test_launch_calendar.py`).

## 6. Avoiding the duplicate warm-up (a proposal, not built)

The paper run's look-backs start again because it is a new process. The pilot's evaluator already avoids this: it
is fed from the feed owner's bounded, ordered in-memory history, with a gap-free switch to streaming. The paper
consumer could be attached the same way.

**What it would save.** One hour on this path. By arithmetic, not tested: the paper gate is met at 02:02:10 and the
paper consumer attaches at about 02:03. The first paper market seen from its open is then 02:15, the eighth closes at
04:15, and the pilot could open at **04:30 UTC** (23:30 New York) instead of 05:30. The owner deferred it (Prompt 24).

**Requirements before it could be built.**
* The same authorized input state: the same release record, grants, model pin and 5 pm policy.
* Provenance carried unchanged: source times, receipt times, connection ids and gap markers. No relabeled receipt,
  and no bridge across a reset.
* Parity: the paper consumer's per-second features and decisions identical to an uninterrupted run from the observe
  start. This is the same comparison `tests/test_evaluator.py` makes.
* Independent evidence: observe records count only for the paper gate, paper records only for the pilot gate. No
  credit moves between them.

Nothing is shortened or transferred now.

## 7. Decision cadence, repeat entries and skips (from the code; synthetic counts)

**Cadence.** The frozen rule decides once a second for each second its frame writes: 898 rows per market in this
synthetic data. Each market's first row reads the ladder minute that ended at its open.

**Repeat entries.** An order may follow an order in the next second. On the rollover record, all four markets
together give:
* 613 orders in 3,592 rows, every one for one contract;
* 25 runs of consecutive ordering seconds, the longest 91 s.

**Skips.** Each row's `reason` names the first gate that refused it. On the rollover record:

| Reason | Rows |
|---|---|
| the value is within the gap of the mid | 1,669 |
| the ladder's gap is not on the value's side | 587 |
| the flow toward the value is under the threshold | 459 |
| no ladder value | 120 |
| the ladder's gap is under the threshold | 93 |
| no outcome clears the margin | 30 |
| no value | 20 |

These counts are made-up data and say nothing about live trade frequency.

**What the pilot adds.** Only caps and safety refusals:
* one approved market;
* one contract per qualifying second;
* $5 per market and $5 in total, including fees, across both sides (`pilot.PER_MARKET_CAP`, `PILOT_TOTAL_CAP`);
* a stop at the first cap, expiry, fault or close;
* no re-arming and no resending after uncertainty.

Every signal it refuses is recorded.

## 8. The clean ladder-hour rollover (`holes.rollover_check`, part of `kt parity`)

Four markets run on two hourly events, with all strikes and no hole, through the frozen batch code and through the
chain:
* 215,520 values, 0 unexplained;
* the same orders through the frozen arrival and fill code;
* the negative control (one hourly event held at a time) fails as it must.

The same record also goes through the series run (`tests/test_ladder_rollover.py`): every second and every order of
all four markets is identical.

Two things it does not cover:
* the ladder's own subscriptions and minute-end reads across an hour. That path is `tests/test_ladder_hour.py`, with
  the scripted stand-in;
* the later comparison with published candles, which is `pilot_live.ladder_evidence` and its tests.

## 9. Real clock, deterministic clock, and what is unmeasured

**Deterministic tests.** These fix every deadline:
* the 300 ms hand-off, a stall just before the write, STOP during checks (`tests/test_sender_e2e.py`, `tests/test_pilot_live.py`);
* the minute and hour boundaries (`tests/test_ladder_rollover.py`, `tests/test_ladder_hour.py`, `tests/test_lookback.py`).

**Real-clock tests.** These measure this container only:
* `tests/test_step_timing_private.py`: the strategy step through the isolated process, reported by second of the
  minute and for the first step;
* `tests/test_sender_e2e.py::test_forty_synthetic_seconds_through_the_actual_sender_measured_on_loopback`, and the
  same test beside a busy feed side and another process's balance read.

**Unmeasured.** Live network, exchange processing and fills. They stay unmeasured until the owner runs the opt-in,
data-key-only timing diagnostic on the server.

## 10. Stage B and the pilot: separate authority, one proof

**Separate controls.**
* Stage B has one attempt in the sender's `prodcheck.db`, its own switch and its own approval.
* The pilot has its own arm, record and budget.
* Neither can spend the other's.

**Two key-holding units.** Both run as `kt-exec`, and their authorities sit in separate single-writer ledgers (a
second writer is refused: `tests/test_engine_safety.py`).
* The pilot reads Stage B's proof read-only and rechecks it with the data key at its preview and arm, never at a
  decision (`tests/test_stage_b_proof.py`).
* Its arm is single-use and bound to one run id. A forged or replayed instruction is refused (`tests/test_sender_e2e.py`).

**Residual trust.** Any process running as `kt-exec` could change the other's files. Three things limit that:
* only root can start a `kt-exec` process;
* every such start is sandboxed or root-only;
* no rule lets another user act as `kt-exec` (`tests/test_exec_starts.py`; CI `systemd-sandbox` runs
  `tests/systemd/sender_isolation.sh` and `key_isolation.sh` with made-up keys).

An administrator with root is trusted.

**A qualifying proof across the install, a restart and the model import.**
* **Install:** a proof made by 3588cc0's own code reads the same after the update, and its recheck still applies
  (`tests/test_stage_b_upgrade.py`).
* **Restart:** the proof is durable in its ledger, and nothing re-arms.
* **Model import:** importing and approving a model leaves the proof's file byte for byte as it was, and the
  pilot's gate still reads it as passed (`tests/test_stage_b_across_import.py`).

## 11. One continuous run, from the model check to a capped pilot order (Prompt 24; `tests/test_btc_continuous.py`, private)

Prompt 23's single run stopped before observing (§1). This one goes on: one test and one set of state folders, from
the model check to one reconciled pilot market. It runs about 17 minutes (17 min 13 s on 27 December). It is private:
it needs the approved model's records, so CI skips it.

Since 1 January 2027 (31T) it runs **under the owner's separate permissions**, as the server would: the test's own process
accepts the old release acknowledgment as little as the server does, and every gate from the feed check to the sender's
arm opens under `diagnostic`, `history`, `paper` and `pilot` alone, each given once with `kt permit give` on a terminal
of its own. A run now asks for no minute from before its own permission began, so the 63 days before it are downloaded
first, by `kt backfill`. The rows below show that order; the times from 18:58 on are those of the run of 27 December.

Since 27 December (Prompt 26) the test also asserts **what counted and why**: it reads the two shadow runs' own market
reports, judges each market with the gates' own functions and checks the evidence behind every counted market (the
table "What counted" below). Until then it asserted only that the gates opened.

**What is real.** The engine's own entry points and the files they leave behind:

* the owner's `kt …` commands: `cli.main` in-process, or a process of their own once the pilot's clock flows;
* the feed owner, through `shadow_run.start` (what `kt shadow run` calls), with the CLI's own arguments;
* the feed check, through `feed_check.run` (what `kt feed-check` calls);
* the real normalizers, series run, frozen strategy process, evaluator, safety tests and parity records;
* the isolated sender as a process of its own (`kt pilot run`), reached over its Unix socket;
* Stage A and Stage B through `prodread` and `prodcheck`, on the sender's own ledger.

Nothing readiness-related is written in advance. Every record is what the commands themselves wrote.

**What is substituted, at the boundaries only:**

* **the clock:** a virtual timeline (`tests/vtime.py`). It steps through the long quiet stretches, then flows at the
  machine's rate from two minutes before the pilot's market. Processes started by the test get the same clock
  through `KT_TEST_CLOCK_OFFSET_MS`, which is refused outside offline mode.
* **the venues:** scripted WebSocket and REST answers (`tests/btc_world.py`) in the documented message shapes. They
  are fed at the transport boundary: the adapters' `connect` and `get`.
* **the exchange for orders:** a strict fake Kalshi over TLS on loopback (`tests/local_venue.py`), with two made-up
  Ed25519 keys: a data key (read) and an execution key (read and write::trade, lock 0).

**What is hypothetical, and only for this test:**

* a June 2027 calendar, so that every look-back can be met without any protected date;
* made-up data grants for six sources;
* an options route. Deribit's adapter is enabled and its host unblocked in this process only, with a made-up grant
  for US-OH. The stock refusal is shown first: "its host is blocked in this build … a grant cannot lift it".
* the owner's real-money approval, written in a disposable copy of the artifacts (the real folder is checked
  unchanged at the end);
* lifting both STOP switches, which is the owner's decision each time;
* a pilot market priced so that the rule trades: a YES ask of 0.30;
* the fake's listing and candle timing: KXBTCD events listed 3 h ahead, and no candle for a strike before it opens.

The 5 pm New York block registers 16 Dec 2026 to 9 Mar 2027, so no hour is excluded in June; its own tests are
listed in §1.

### The trace (UTC; New York is EST in December and EDT, UTC−4, in June)

| UTC | New York | Step | Result, and why it passed |
|---|---|---|---|
| 14 Jun 17:10 | 13:10 | `kt model-check` | PASS, `outer=43df7dbed5b592de`: the pinned digest and its parity record |
| same | same | `kt ack-release`, with a completion, the statement and evidence | refused: `the release acknowledgment is closed in this build` |
| same | same | `kt shadow check --phase observe` | 1: `no permission is in force for it (kt permit status): visible paper: none is on record` |
| 14 Jun 17:20 | 13:20 | `kt permit give` for `diagnostic`, `history`, `paper` and `pilot`, each on its own terminal | in force until 20 June, each for its own activity; `blind` stays closed |
| 14 Jun 18:30 | 14:30 | `kt data-grant` for kalshi, brti, coinbase, coinbase_candles, kraken, bitstamp | recorded (made-up basis) |
| same | same | `kt data-grant deribit --use observe` | refused by the build: the host is blocked |
| same | same | feed check, 120 s, both STOPs set | every source `usable for diagnosis only` but two: options `disabled`, and the hourly markets' published candles `untested` (none was due, so none was asked; before Prompt 27 the check called them usable); `can_send_orders: false`, `qualifies_nothing: true` |
| same | same | `kt shadow check --phase paper` | 1: the diagnostic earned nothing, and no observe record exists |
| 18:32 | 14:32 | HYPOTHETICAL options route and its grant | recorded for observe, paper and pilot, region US-OH |
| 18:35 | 14:35 | `kt resume`, `kt backfill preview / arm`, the download, `kt disarm` | 312 requests for 63 days and the minute before them, 2 s apart (716 s of made-up time at 0.3 s an answer); then the STOP is set again |
| 18:58 | 14:58 | `kt shadow preview / arm --phase observe` | armed, `can_send_orders: false` |
| same | same | `kt shadow run` | 2: the STOP switch is set |
| same | same | `kt resume --confirm REMOVE-STOP` | the engine's STOP lifted. The sender's stays set: the feed owner's configuration names no sender folder |
| 18:58:01 | 14:58:01 | the feed owner starts | one process, one set of venue subscriptions |
| 18:58–20:00 | 14:58–16:00 | five markets observed (the first from 18:58, partly) | none counts: at their first decisions the index had been heard for less than its 1 h 5 s look-back. Three of them (19:15 to 19:45) meet the launch criteria alone; the gate asks for the look-backs beside them |
| 20:00–22:00 | 16:00–18:00 | eight observed markets (opens 20:00 to 21:45) | each has every look-back from its first eligible decision to its last, and meets the launch criteria on all 898 scheduled seconds; the hourly ladder rolls from the 21:00 event to the 22:00 event inside them |
| 22:01:00 | 18:01:00 | the eighth market's result | listed 60 s after its 22:00 close (the fake's delay) |
| 22:02:10 | 18:02:10 | the published-candle comparison | zero ladder discrepancies, 130 s after the close |
| 22:02:30 | 18:02:30 | the observe record's inputs all ready | the test's first 30 s check after the comparison |
| same | same | `kt shadow check --phase paper`; `kt safety-check`; real-money approval | ready; passed for this build; written in the copy |
| same | same | Stage A for both keys; Stage B, one IOC on the unrelated market | both checks passed; the fill confirmed and reconciled; the proof is in the sender's record |
| same | same | `kt shadow preview --phase paper` | refused: "a shadow run is already authorized on this ledger; end it with `kt disarm` first" |
| same | same | `kt disarm`; paper preview and arm; `kt resume` | both STOPs set, the observe run ended; the paper run armed; the engine's STOP lifted, the sender's still set |
| same | same | `kt pilot preview` | refused: the pilot is disabled in configuration |
| about 22:03 | 18:03 | the paper feed owner starts | a new process: the look-backs build up again (the warm-up reuse is deferred, as asked) |
| 22:15–23:15 | 18:15–19:15 | four paper markets (opens 22:15 to 23:00) | none counts: the paper run's own look-backs are not yet whole. All four meet the launch criteria alone |
| 23:15–01:15 | 19:15–21:15 | eight paper markets (opens 23:15 to 01:00, the 00:00 market across UTC midnight) | full look-backs throughout; zero ladder discrepancies; the launch criteria met on all 898 scheduled seconds of each; every frozen order met a readable book |
| 01:16:00 / 01:17:10 | 21:16:00 / 21:17:10 | the eighth's result; its candle comparison | the same 60 s and 130 s |
| 01:15–01:30 | 21:15–21:30 | one intervening quarter-hour | the most the initial pilot allows. This market itself does not count: one decision (second 840, at 01:29:00) came more than 300 ms after its second, while the sender was starting on the same machine. No gate needs it |
| 01:28:00 | 21:28:00 | `kt pilot preview` with the sender's STOP set | refused: "a STOP switch is set … nothing is previewed while it is" |
| same | same | `kt resume`; `kt pilot gates` | the sender's STOP lifted; every gate read from files is met, and the account is judged at the preview |
| 01:28 | 21:28 | `kt pilot preview` on its own terminal; `kt pilot run` with the phrase | the phrase is shown on the terminal only; the sender is armed before the 2 s lead |
| 01:30:00–01:30:33 | 21:30:00–21:30:33 | the pilot market, `KXBTC15M-27JUN142145-45` | 15 instructions in 15 distinct seconds, each 1 contract YES, IOC, filled at the 0.30 ask: $4.50 cost and $0.30 fees, $4.80 charged against both the market's and the pilot's budgets. The 16th was refused (`cap exceeded on pilot: charged 4.800000 + 0.5100 > cap 5.00`). The sender stopped (cap) and reconciled once: 15 intents FILLED, 15 fills, `STATUS: RECONCILED` once |
| after the cap | | a second `kt pilot run` with the same phrase | refused: "this pilot ledger has already been used" |
| 01:46:00 | 21:46:00 | the market's result | the evaluator's report is written (`state/shadow/evaluator/<run>.report.json`) and the feed owner goes on |
| 01:50:00 | 21:50:00 | the test halts the feed owner | ended `stopped`, phase paper, `can_send_orders: false` |

### What survived each handoff

Only files. Nothing passes in memory from one phase to the next, except inside the one feed-owner process.

| File | Written by | Read later by |
|---|---|---|
| `state/control.db` | the permissions, the grants, the safety record, the approvals | every gate after them |
| `/run/kt-permit` (a folder of the test's own) | `kt permit give` | every gate after it: the ledger's record alone opens nothing |
| `state/shadow.db` and `shadow-<run>.markets.jsonl` | the observe run, then the paper run (each with its own run id) | `shadow check --phase paper`, the pilot's gates |
| `state/spot-minutes.db`, `state/ladder.db` | `kt backfill` and the feed owner (the history), the feed owner (the published candles) | the paper run, the pilot's gates |
| the published folder | the feed owner (evaluator coverage, shadow evidence, history, control snapshot) | the sender's preview and arm |
| `sender/prodcheck.db`, `sender/stage-b.witness` | Stage A for both keys; Stage B | the pilot's preview, arm and first order |
| `sender/pilot.db`, `sender/pilot-run.record` | the sender | the report; any later start (refused) |

**Two defects found by this run, both fixed and reproduced first:**

1. **a8428c3.** A shadow ledger kept `shadow_ended` and `shadow_started` across runs. After a `kt disarm`, or after a
   restart that the run could not survive, no new shadow run could ever start on that ledger: the observe-to-paper
   handoff would have been blocked on the server. Now the next arm drops the previous run's markers in the same
   transaction.
2. **64bb858.** The sender reported each order's outcome without a price. Once the pilot market's result was listed,
   the evaluator's account of that market failed on the first filled order, ending the feed owner. This happened
   after the pilot had stopped at its cap and been reconciled, so no order or budget was affected. Now the outcome
   carries the average fill price from the sender's own ledger.

A third discrepancy was misleading but failed closed (**bba266c**). `kt pilot gates` read Stage B from the engine
user's superseded record, so it listed a qualifying Stage B as missing while the sender's preview passed. It now
reads the sender's record, or says "not judged here".

**How the sender stays stopped during observe and paper:**

* its own STOP stays set: the feed owner's `kt resume` cannot see the sender's folder;
* `[pilot] enabled = false` until the pilot step, so `kt pilot preview` refuses;
* no sender process exists until `kt pilot run`, which needs a fresh preview's phrase;
* the evaluator only observes until an armed sender listens on the socket;
* the feed owner never loads the execution key: `ReadOnlyApi` and the data key.

This single-user test cannot show OS-level isolation. CI's `systemd-sandbox` job does: `key_isolation.sh` and
`sender_isolation.sh`.

**Negative controls, reused rather than repeated here:**

| Case | Test |
|---|---|
| shadow-only authority; a plausible paper signal | `test_sender_e2e.py::test_shadow_only_authority_…`, `test_sender.py::test_a_shadow_only_authority_or_a_rehearsal_preview_can_never_arm_the_sender` |
| forged, replayed or earlier instruction | `test_sender_e2e.py::test_a_forged_session_token_…`, `::test_a_replayed_instruction_…`; `test_sender.py::test_a_forged_replayed_or_malformed_instruction_…` |
| stale data; a feed break; no health line | `test_sender.py::test_a_brief_break_reported_after_the_hand_over_latches_…`, `::test_no_health_line_…`; `test_sender_e2e.py::test_a_brief_feed_break_…` |
| a look-back 1 ms short; a feed restart before the arm | `test_sender_e2e.py::test_a_look_back_one_millisecond_short_…` |
| a revoked or withdrawn right | `test_data_rights.py::test_a_grant_withdrawn_while_a_run_is_up_…`; `test_options_route.py::test_a_grant_withdrawn_while_it_runs_…`, `::test_a_reconnect_after_withdrawal_…` |
| a revoked key or changed permission | `test_pilot_keys.py::test_the_proof_refuses_a_revoked_or_unmatched_key_…`, `::test_a_permission_change_after_the_arm_…` |
| competing authority: a second sender; either STOP | `test_sender.py::test_one_sender_at_a_time_and_a_stop_switch_of_either_process_refuses_the_start` |
| STOP during an order's checks | `test_sender_e2e.py::test_stop_set_while_the_first_order_s_checks_run_…`; `test_sender.py::test_stop_set_while_an_order_s_checks_run_…` |
| restart: no re-arm, no budget reset | `test_sender_e2e.py::test_a_sender_killed_after_the_arm_never_re_arms_…`; `test_shadow_auth.py::test_resuming_after_a_restart_…` |
| lost acknowledgment: one submission, never resent | `test_sender_e2e.py::test_a_lost_acknowledgment_…`; `test_sender.py::test_a_lost_acknowledgment_…`; `test_pilot_keys.py::test_a_lost_acknowledgement_…` |
| late handoff | `test_sender_e2e.py::test_a_first_order_whose_checks_end_past_its_deadline_…`; `test_sender.py::test_an_instruction_past_its_deadline_…` |

**Timings: measured, not modelled.** In the pilot window the clock flows at this machine's rate. The sender's own
journal (`sender_timing`) records each instruction from its scheduled second:

* the run of 27 December: 16 instructions (15 sent, 1 refused at the cap), answered 39.8–51.1 ms after their scheduled second (median 43.0 ms), all inside the 300 ms ceiling;
* an earlier scratch run of the same sender code, by stage: market read at a median 35.1 ms, account checked 37.7 ms, proof checked 39.1 ms, reserved 41.1 ms, signed 41.3 ms and handed to the transport at 42.1 ms (max 49.7 ms).

They are measured on this container against a loopback venue: no real network, no real exchange. The registered
one-second arrival assumption is used only by the replay. Live latency stays unmeasured until Ohio.

**Synthetic, and not evidence of anything about the market:**

* the fills and P&L above;
* how many orders the rule decided and how many filled, in either simulation. They are whatever the made-up books
  give, and no count is a quota.

**Corrected on 27 December.** This list used to end with a note: in a scratch run the frozen one-second simulation
had filled none of its 776 orders in a normal market while the capped paper pilot filled nine, "as built". That was
not a difference between two simulators. The frozen fill code could not read the test's book messages at all (they
were written with spaces and without the exchange's stamp), so the outcome of every frozen order was unknown, and
the reports scored it as zero. Both are fixed (`docs/LAUNCH_CRITERIA.md`): the fixture now writes the text the
frozen reader reads, an unreadable book is reported as unknown and never as a miss, and such a market does not count.

### What counted, and the evidence behind it (the run of 27 December)

Judged by the gates' own functions, market by market (`pilot_live._observed_faults` and `_options_faults` for an
observed market, `pilot_live._market_faults` for a paper market). Units are in the column heads.

| | Observe run | Paper run |
|---|---|---|
| markets reported | 13 | 15 |
| markets meeting the launch criteria alone | 11 | 12 |
| markets the gate counts (criteria and look-backs and the earlier requirements) | 8, consecutive: opens 20:00 to 21:45 | 8, consecutive: opens 23:15 to 01:00 |
| scheduled seconds per counted market, each with a finite on-time value on a whole history, the options input current and the book readable by the frozen code | 898 of 898 | 898 of 898 |
| spot minutes held at each counted market's open | all needed: 91,921 at 20:00, rising by 15 a market | all needed: 92,116 at 23:15, then 90,721 at 00:00 (the window moves on a day at UTC midnight) |

The paper run's decisions and orders, over its 15 reported markets (orders, not dollars):

| Count | Orders |
|---|---|
| decisions with a side (the rule wanted an order) | 12,006 |
| of those, not given to the frozen code: the first market was not seen from its open, and research would have had no row for it | 711 |
| given to the frozen one-second code | 11,295 |
| of those: filled / readable book and no fill / partial / book unavailable / market closed | 3,117 / 8,178 / 0 / 0 / 0 |
| sent by the capped paper pilot (nine a market for 13 markets, then its $5 a market is spent) | 117 |
| of those, with the same fill and price in the frozen ledger | 117 of 117 |
| of those, with the same fee in the frozen ledger | 117 of 117 |

**11,295 and 12,179 reconciled.** Prompt 25 compared 11,295 frozen attempts with 12,179 paper decisions. They are two
populations, and they should not match:

* 12,179 is every decision with a side in all 18 paper ledger files: the 15 reported markets (12,006), the market
  after the pilot's, which the run ended inside and never reported (173), and two later markets (0);
* 11,295 is 12,006 less the 711 decisions of the first paper market, which the frozen code is not given by design
  (the run started inside it).

In every reported market that was seen from its open the two counts are equal, market by market (776, 814, 818, 806,
786, 770, 822, 813, 796, 777, 812, 819, 806 and 880). There is no first divergence. The test asserts the identity
for every reported market, and for each market's paper ledger file.

**Why the frozen and the paper totals still differ** (frozen $1,438.61, capped paper pilot $54.11, on made-up books;
neither is evidence of anything about the market):

| Cause | Decisions | Frozen P&L of those decisions | What it is |
|---|---|---|---|
| the caps: an order refused at the cap, or after the pilot had stopped at it | 10,297 | $1,288.94 | the cap effect, on identical inputs, at the frozen ledger's own fills and fees |
| the paper pilot stopped for the live pilot's hand-over (the pilot's own market) | 880 | $95.12 | not a cap effect |
| the 300 ms safeguard (one late decision) | 1 | $0.44 | not a cap effect |
| the market not seen from its open | 711 | none: not given to the frozen code | no frozen figure exists |
| sent by the paper pilot | 117 | $54.11, and the paper pilot's own $54.11 | identical order by order |

The first three rows sum to the all-cause difference, $1,384.50. On the 117 orders both simulations hold, nothing
differs: the same fill, price and fee.

* **Exchange time against receipt time.** The frozen code reads the book by the exchange's stamp, the paper exchange
  by receipt time. On this fixture the two clocks never separate an order's outcome. A live feed can, and the
  comparison names the first order where it does (`paper_vs_frozen_on_the_same_orders.first_difference`).
* **Depth reuse.** Both simulations take their own earlier fills off the depth the next order is shown. They differ
  in when that depth comes back. The frozen code counts a level as new again once the recorded book shows it fell
  below what was taken and was filled again (`Taken` in the handoff's e021 replay, unchanged). The paper exchange
  never gives it back within a market (`pilot_run.MarketRun.taken`, `live.BookMirror.asks`). On the 117 common orders
  the two do not differ. Past the cap there is nothing to compare: the paper pilot sends no more, while the uncapped
  frozen ledger goes on to fill 140 to 310 orders a market on these made-up books. An uncapped paper run was not
  made, so how far the two conventions would drift over a whole market is not measured.
* **Fees.** Two conventions (the frozen assumption and the engine's schedule), compared only on orders filled alike
  and reported apart (`paper_vs_frozen_fees_on_the_same_orders`). They agree on all 117 here.

**The live pilot's market.** Fifteen orders, $4.80 spent, the 16th refused at the cap. The evaluator's paper account
of the same market nets $10.2795 and the sender's actual ledger $10.2000: the difference of $0.0795 is all fees,
because the stand-in venue rounds each fill's fee up to the cent. That is the stand-in's convention, not evidence of
the exchange's.
