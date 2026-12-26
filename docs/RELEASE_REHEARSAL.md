# The release, rehearsed (Prompt 23)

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

**Where one passing run stops, and why.** The observe run itself needs the network. Past that point the paper phase
cannot be armed in this build: the options input is never observed, because the Deribit adapter is disabled and
there is no permitted route. A single passing run from the release to a pilot order would need readiness injected,
which this round forbids. The remaining steps are shown by separate tests:

| Step | Shown by | What kind of test |
|---|---|---|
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
| Release acknowledgment | `kt ack-release` (the `kt` wrapper) | `kt` | none | none | none | none | the control ledger | the record stands; it is read afresh at every use |
| Data grant or withdrawal | `kt data-grant` / `kt data-withdraw` | `kt` | none | none | none | none | the control ledger | read afresh at every connection and request |
| Feed check | `kt feed-check` | `kt` | observe (infrastructure development) and parity | neither; works with both set and Stage B off | data key | granted sources' market data only, bounded to 10–900 s | a report, and a copy of the spot record | one-shot; nothing resumes |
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
* **STOPs.** It reads neither STOP file nor Stage B's switch, and changes neither.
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
| The paper run is a new process, so its look-backs start again | implementation (a process boundary) | `shadow_run.start` | 1 h 15 min |
| Results taken 60 s, candle comparison 130 s after a close | implementation, following the exchange's publication; provisional | `series.RESULT_WAIT_S`, `pilot_live.ladder_evidence` | 2 min 10 s, inside the intervening quarter-hour |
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
  New York). The 63 days are first whole on 4 March, so the first pilot opening is **4 March 00:15 UTC** (3 March
  19:15 New York), if every other gate were met.

## 6. Avoiding the duplicate warm-up (a proposal, not built)

The paper run's look-backs start again because it is a new process. The pilot's evaluator already avoids this: it
is fed from the feed owner's bounded, ordered in-memory history, with a gap-free switch to streaming. The paper
consumer could be attached the same way.

**What it would save.** About 1 h 15 min. By arithmetic, not tested: the paper gate is met at 02:02:10 and the paper
consumer attaches at about 02:03. The first paper market seen from its open is then 02:15, the eighth closes at
04:15, and the pilot could open at **04:30 UTC** (23:30 New York) instead of 05:30.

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
