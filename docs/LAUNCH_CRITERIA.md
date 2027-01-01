# Launch criteria: when a 15-minute market counts

Owner, 27 December 2026 (Prompt 26): "Apply the following conservative launch criteria to offline builds. Keep them
separate from the registered research method. They confer no permission to trade."

These rules are this engine's own. They decide one thing: whether a market the engine watched may **count** toward the
eight consecutive observed markets and the eight consecutive paper markets. They change no decision of the frozen
rule, no order, no ledger and nothing in the registered evaluation. A market that does not count is still watched,
decided and recorded as before. Counting opens no gate by itself: the owner's permissions, the model's approval, the data rights,
Stage B, the account checks and the owner's own preview and arm stay what they were.

Code: `src/kalshi_trading/qualify.py` (rules tag `launch-criteria-1`). Tests: `tests/test_qualification.py`; for the
book's text, `tests/test_book_text_trace.py` and (private) `tests/test_book_text_private.py`.

## What was wrong before (f509680)

Two records passed that should not have, both reproduced as tests on the unchanged base
(commit `20dff90`, the three `test_reproduction_...` tests, marked expected-to-fail there):

1. Eight paper markets in which the model had **no value in any second** opened the pilot's shadow gate. The gate
   asked only that some seconds were "eligible".
2. Eight paper reports in which **every frozen order met a book the frozen code could not read** opened the same
   gate. The gate read a status sentence, and the sentence said "776 orders through the frozen one-second code".

The same gap let eight observed markets without a value make the paper phase's inputs "ready".

## One judge, structured evidence

Each market's report now carries a `qualification` block that the run itself writes, second by second
(`qualify.Coverage`), and that one function judges (`qualify.faults`). No consumer reads a sentence any more.
These all ask that one function, so they cannot disagree:

| Consumer | Where | Phase asked |
|-|-|-|
| Paper phase readiness (`kt shadow check`, the paper authorization, the paper run's start, the end of its wait) | `pilot_live.observed_inputs` (its process is let in by `pilot_live.entry_inputs`, the same but for the last hour's spot minutes) | observe |
| Pilot shadow gate (`kt status`, `kt pilot gates`, preview, arm) | `pilot_live.shadow_evidence` | paper |
| The isolated sender, at preview and at arm | `sender.evidence` (reads what the feed owner published) | paper |
| The rehearsals' own pass/fail | `series_rehearsal.rehearsal_problems`, `pilot_live.rehearse_standin`, `kt pilot rehearse` | paper |

The sender also refuses evidence that was judged under another rules tag, or none: a feed owner from an older build
cannot hand it a verdict.

**The criteria are asked beside the earlier requirements, not in their place.** A gate still needs every look-back
unbroken from a market's first eligible decision, a healthy feed in every second, zero ladder differences, the
market's result, the run's identity and fresh evidence. In the continuous rehearsal 11 observed and 12 paper markets
meet the criteria alone; the gates count 8 and 8, because the first markets of each run still lack look-backs.

## The criteria

A market counts only if **all** of these hold. Each failure is reported with its own count and the first second it
happened.

| Part | Requirement | Unit |
|-|-|-|
| schedule | The seconds the frozen rule schedules are fixed from the market's own open and close and the frozen rule's last decision second (897) **before any output is looked at**. A 900-second market has 898: seconds 0 to 897. Only seconds 898 and 899 are left out, because the frozen rule decides nothing there. The count must be positive. | seconds of the market |
| model | In every scheduled second: the run decided it, the strategy process gave a row, the value is a finite number in [0, 1], and it was in hand no more than 300 ms after the second. | scheduled seconds |
| history | The value of every scheduled second was computed on a whole spot history: every minute of the 63 whole UTC days before the day, the one minute before them, and the day's minutes up to the one that closed last. Checked minute by minute by the strategy process itself (`chain._history_held`), at the open and at every later second. | minutes; scheduled seconds |
| options | The options input was judged current in every scheduled second. Observe phase and paper phase alike. | scheduled seconds |
| book | The frozen fill code can read the book at the arrival of an order decided at each scheduled second, whether or not the rule decided one there (`worker.book_states`, the frozen reader on the stream as received). The text it was handed must be shown to be the text received (see "What reaches the frozen book reader"). | scheduled seconds |
| orders (paper only) | Of the orders given to the frozen one-second code, none met a book it could not read. Tolerance: 0. | orders |

Nothing shrinks the denominator. A missing input, a stopped or slow process, a stale value or a gap leaves the second
in the 898 and simply not covered. A second on which the rule decides not to trade is covered like any other.

**Not required:** a signal, an order, a fill, or any profit. A quiet market with no order at all counts on complete
model, history, options and book evidence. No order is ever made up to qualify a market.

### How many minutes the history needs

`63 × 1440 + 1 + (minutes of the day before the second's minute)`.

| Market opens (UTC) | Minutes needed at the open |
|-|-|
| 00:00 | 90,721 |
| 12:00 | 91,441 |
| 23:45 | 92,146 |

At UTC midnight the window moves on by a day: the last second of a day needs 92,160 minutes and the first second of
the next day needs 90,721. A count of rows is not the test. As many rows as needed, with one needed minute replaced by
an older one, is reported as one minute short.

### What the counts in a report mean

- `schedule.expected`: the denominator, with `left_out` giving the reason for every excluded second.
- `model`: `decided_by_this_run`, `with_a_row`, `with_a_finite_value`, `on_time`, `on_a_whole_history`, `covered`
  (all five at once), `took_the_realized_value`, and `first_not_covered` with its reason.
- `history`: `minutes_needed_at_open`, what was held at the open and the first minute missing, if any.
- `options`: `current` of `expected`, and the first second it was not, with the adapter's own reason.
- `frozen_book`: scheduled seconds `readable`, `unavailable`, `closed`, the first that was not readable, the
  frozen tape's own counts of what it was given (snapshots, changes without the exchange's stamp, gaps,
  reconnections), and `text`: how many messages were handed over and whether they are shown to be the ones received.
- `frozen_orders` (paper): `attempted` = `readable` (`filled` + `partial` + `readable_no_fill`) + `unavailable` +
  `closed`.
- `decisions` (paper): seconds decided, on scheduled seconds, abstained, with a side, orders given to the frozen code.

### Evidence that never counts

A report with no `qualification` block (every report written before this build), one written under another rules
tag, one of the wrong phase, one that is malformed, and one whose counts do not fit each other (more covered than
decided, parts that do not add up, a denominator that is not the market's own) is a fault of the evidence. It is
never a pass, whichever input a consumer is looking at. Old reports and ledgers are kept as they are; they just do
not count.

The product's own stand-in strategy (the scripted rehearsal that is not Strategy A) gives no history account and no
book states, so a stand-in market never counts. That is deliberate.

## What reaches the frozen book reader

The frozen fill code (the handoff's e014 tape, inside the strategy process) does not parse Kalshi's order-book
messages first. It reads their **text**, in one shape. So the text is evidence too. It was traced from the wire to the
strategy process, and every market's evidence now carries proof that the text handed over was the text received.

### What the frozen reader can read

Read from the approved code, which is unchanged, and then run through it on one invented market of 1,443 messages
(`tests/test_book_text_private.py`; private, because it needs the approved handoff).

| Text of the book messages | Readable seconds, of 898 | What the frozen tape reports |
|-|-|-|
| Compact JSON, each change with the exchange's stamp `msg.ts_ms` (**the positive fixture**) | 898 | 1 snapshot found; 480 of 480 changes applied |
| The same messages with a space after each colon and comma | 0 | 0 snapshots found; 0 changes applied |
| Compact, the envelope's keys in another order | 898 | read by its slower path, with the same result |
| Compact, changes without `msg.ts_ms` | 0 | 480 changes without a stamp |
| Spaced and without `msg.ts_ms` | 0 | both |
| `msg.ts_ms` present but not a number | none | the reader fails, and that market has no frozen ledger |

The first two rows and rows four and five are the four combinations (compact or spaced, stamped or not). Only one
of the four is readable. Until this build the test fixture wrote the fifth row's text. That is why every one of the
earlier rehearsal's 11,295 frozen orders met an unreadable book.

More controls on the positive text, in the same test file:

| What happens in the stream | What the frozen reader then has |
|-|-|
| A break in the numbering (messages were lost) | no book from the last change before the break until the next snapshot; none to the market's end if no snapshot comes |
| The same, with fresh books asked for and received (`get_snapshot`) | readable again from that snapshot on, with or without a `sending_ts_ms` on it |
| A reconnection | no book from the old connection's last change until the new connection's snapshot |
| A minute in which the connection sends nothing; numbering unbroken | **still readable.** The frozen reader has no "stale" state |
| A crossed book (a bid above the other side's implied offer) | **read as it stands**, and an order is filled at the crossed price. The frozen reader has no "crossed" state |

The last two rows are limits of the frozen reader. They are written down so that its "readable" is not taken for
more than it is.

- **Silence** is the engine's to flag. The hub calls the feed unhealthy once a stream has sent nothing for 5 s, and
  a market with even one second on an unhealthy feed does not count. Both gates already had that rule.
- **A crossed book** cannot stand at an exchange. In the stream it would mean lost or wrong messages, which the
  numbering check catches. The engine has a "crossed" state only for the hourly ladder's quotes, where the rule
  does not count such a strike (`tests/test_ladder.py`).
- A book that stops changing while its connection still speaks looks the same as a quiet market, to the frozen
  reader and to the engine alike. A loss shows only when the next message of that subscription arrives out of
  number.

### Does this engine change the text on the way? No

| Hop | What carries the message | Can it change the text? |
|-|-|-|
| 1. The wire to `WsClient.recv` | the bytes of one text message, its fragments joined, decoded as strict UTF-8 | No. Nothing is trimmed, normalised or joined across messages, and a byte-order mark stays. A message that is not UTF-8 raises. A binary message is not delivered |
| 2. The reader's thread to the pump's inbox | the same text object | No. The 5 pm screen hands on the same object or discards the whole message. An undecodable message ends that connection and never arrives |
| 3. The pump to the run's record (`SeriesRun.on_raw`) | the same text object, with its receipt stamp and connection number | No. The record is **memory only**: this engine writes no file of Kalshi's messages, so no stored copy exists that could differ |
| 4. The record to the strategy process | one JSON line, parsed back there | No. Every character arrives, and the digests below show it for each market |
| 5. The frozen tape | the handoff's own reader | It reads and does not rewrite |
| Replay in rehearsals | the scripted venue plays a scenario's stream as it is | Only the digits of a sequence number, after the venue's own answer to a request for fresh books |

Tests: `tests/test_book_text_trace.py` (CI; invented bytes on a real socket pair, through the real client, reader
thread, pump, run and line protocol). Six deliberate changes to this path were tried against those tests: trimming,
lenient decoding, re-serialising the record, a screen that copies, the earlier weaker digest, and comparing counts
only. Each made tests fail. Research's recordings are not read, rewritten or replayed by anything here.

A lost binary or undecodable message is not hidden either: if it carried a number, the next message shows the break.

### The proof on every market

After each market's frozen simulation the strategy process answers with a digest of the texts it was handed
(`worker.text_digest`: SHA-256 over each text's byte length and bytes, plus the count, so that no two different
sequences of texts share one). The engine computes the same over its own record (`client.text_digest`). The market's
`frozen_book.text` says how many messages there were and whether the two agree. If they differ, or the strategy
process gave no digest, the judge gives the frozen reader's reading of that market no credit, whatever it says it
read.

### No adapter, and never an invented stamp

- Capture, serialisation and replay do not change the text. No adapter is needed for them and none was built.
- Whether **Kalshi's own** text has the shape the frozen reader reads cannot be known from here. Its documentation
  does not promise compact JSON or a key order, and it calls `msg.ts_ms` optional. `kt feed-check` reports it after
  release, from the live stream, through the frozen reader itself (`kalshi_book.frozen_reader` in its report).
- If the live text turns out spaced, a lossless adapter is conceivable. It is not built. It would be a separate
  change for review, with equivalence shown message by message and the first failing decision named where
  equivalence cannot be shown.
- If changes arrive without `msg.ts_ms`, nothing can repair that. An exchange stamp is never made from
  `sending_ts_ms`, the receipt time or any other field. Such a market has no readable frozen book and does not count.

## Unknown is not a miss

When the frozen code could not read the book at an order's arrival, the outcome of that order is **unknown**.

- It is reported as `unavailable`, never as `missed`.
- It carries no profit figure. It is not scored as zero.
- A market with such an order states no frozen total, no frozen-minus-pilot difference and no cap effect.
- The difference between the frozen ledger and the pilot's is labelled **all causes**
  (`frozen_minus_pilot_all_causes`). The **cap effect** is stated apart, and only over the decisions the caps
  themselves blocked, on the same inputs, at the frozen ledger's fills and fees. A decision blocked by a safeguard,
  a fault stop or the 300 ms limit is not a cap effect.

## Where these criteria are stricter than the frozen rule itself

Reported here because the owner asked that conflicts be reported and nothing be loosened quietly. None of this
changes the frozen rule; these only decide what counts.

1. **A minute with no trade at the venue.** Coinbase's own history has no candle for a minute in which nothing
   traded. The frozen rule sees an empty row there and has no value while one of its trailing windows holds it (up to
   seven days). Outside those windows the frozen clock carries on. The engine's separate history gate follows the
   frozen clock: it accounts for up to 60 such minutes a day once the venue has twice returned nothing for them.
   **These criteria do not:** one such minute anywhere in the 63 days and one minute keeps every market from counting
   until its day has left the history: 00:00 UTC 64 days after that day, or 65 for a minute that begins at 23:59. This
   is the literal reading of "contiguous usable coverage". Whether to accept minutes the venue's own history confirms
   as empty, outside the trailing windows, is an owner decision; it would be a small separate change. It is not adopted.
   For up to 60 such minutes of a day, markets could then count again 7 days and 2 minutes after the last one began,
   when the pilot's own history gate passes too. For the 128 minutes that research reported it would change nothing:
   above 60 a day that gate also waits until 00:00 UTC 64 days after the day. How often such a minute occurs on the live
   venue is not known from here. Every check side by side: the next section.
2. **A strike taken from the listing.** When the index's sixty values before the open are not all there, the frozen
   rule takes the strike from the listing and has no value until the listing shows it. Such a market has scheduled
   seconds without a value and does not count.
3. **The realized-variance value.** Where no option fit exists the frozen rule takes its realized value "without
   notice". Such a second counts only when its value is finite and the options input was current; how many there were
   is reported (`took_the_realized_value`). It is never a substitute for an options input that is not current.

4. **One late second.** A value in hand more than 300 ms after its second is not on time, and one such second in 898
   keeps a market from counting. In each of three runs of the continuous rehearsal the same two markets lost one
   second this way, both while the sender's process was starting on the same four-CPU machine with the clock flowing:
   the paper market opening 01:15 (second 840) and the pilot's own market 01:30 (second 0). No gate needed either,
   and the test does not excuse them. How often a server under live feed load is late is not known from here.
5. **A minute left to the venue's history.** When Coinbase's stream breaks, the minute it broke in is taken from the
   venue's candle history once that candle is published. Until it arrives the seconds decided are not on a whole
   history, and that market does not count. In the calendar test a candle answered 100 s after its minute closed
   costs 100 scheduled seconds of one market, and the pilot's opening moves by 15 minutes.

## A gap in Coinbase's minutes, check by check

Research's rule (its handoff of 1 January 2027): a minute without a candle is a row with empty prices, never filled. The
frozen clock then has no value from 60 seconds after the first such minute began until 7 days and 2 minutes after the
last one began. The example is the shape research reported: 128 minutes, 16:05 to 18:12 UTC of a day D. All figures are
from invented prices: the frozen code's own in `tests/test_coinbase_gap_private.py`, the checks' in
`tests/test_coinbase_gap.py`.

| Check | Stops at | Passes again at | Against research's rule |
|-|-|-|-|
| the frozen rule as the engine runs it, and so the running pilot | D 16:06:00 | D + 7 days 18:14:00 | the same, to the second |
| these criteria, both phases | D 16:06:00, and the 16:00 market no longer counts | D + 64 days 00:00 | stricter; one missing minute costs as much |
| the pilot's history gate, up to 60 minutes of a day confirmed absent | the second answer without the minute, D 16:16:01 to 16:16:15: it asks every 15 s from its own start | 7 days and 2 minutes after the last one began | the same once confirmed; looser before |
| the same gate, 61 minutes or more confirmed absent | the same | D + 64 days 00:00 | stricter; looser before it is confirmed |
| the same gate, minutes nobody has confirmed | D + 1 day 00:00 | D + 64 days 00:00 | looser until midnight UTC, stricter after |
| the paper phase's start | D 16:06:00 | D + 7 days 18:14:00 | the same |
| its waiting entry (an entry, never a credit) | D 17:05:01 | D + 7 days 18:14:00 | decides nothing |

So these criteria decide first in every case but the first weak point below, and the limit of 60 minutes a day decides
nothing today. A minute that is served later clears every check at the second it arrives; only the markets decided
without it stay uncounted.

Three weak points, reported and not changed:

- **The running day.** Of today, the pilot's history gate reads only minutes confirmed absent. Until then a pilot can be
  armed for a market in which the frozen rule has no value, though only for one: the market after the first that no
  longer counts (for any later one the eight paper markets are too old). The rule answers "no value" there: no order,
  nothing charged, and the one pilot run is used up. Look before an arm: `kt backfill status` must say
  `seven-day window whole now: yes`. The gate's own line says "met" either way.
- **What "confirmed" rests on.** In a live run, two answers at least five minutes apart without the minute, which may
  both be empty. The separate history mode asks that the second one hold a candle.
- **A minute built from trades.** When the venue's history never has a minute that the engine built from an unbroken run
  of trades, the built one stays a candle for every check, and only a count says so
  (`from_the_stream_and_absent_from_the_history`). Research's record would have an empty row there, and no value for a
  week. Research has not validated minutes built from trades.

## What a restart, a gap or a failed market resets

- A market that does not count breaks the streak: the eight must be the newest eight, consecutive, each counting.
- A run that starts inside a market did not decide its first seconds: that market does not count.
- A restart of the strategy process inside a market: that market's frozen ledger is unavailable and it does not count.
- The observed eight and the paper eight are separate streaks from separate runs; neither carries into the other.
- The existing protections are unchanged: run identity, the one-quarter-hour hand-over limit, freshness of the
  evidence, input coverage for every look-back, the 5 pm exclusion.

## The continuous rehearsal under these criteria

`tests/test_btc_continuous.py` (private) now asserts what counted and why, from the runs' own reports, with the gates'
own functions. The figures, the reconciliation of 11,295 frozen attempts with 12,179 paper decisions, and the
difference between the frozen and the paper totals by cause are in `docs/RELEASE_REHEARSAL.md` §11. In short, on the
run of 27 December:

- 8 observed and 8 paper markets counted, each on 898 of 898 scheduled seconds, the paper eight across UTC midnight;
- the frozen code read the book in every one of those seconds; of the 11,295 orders it was given, 3,117 filled, 8,178
  met a readable book and did not fill, and none met a book it could not read;
- the 117 orders both simulations hold have the same fill, price and fee in both;
- everything else in the $1,384.50 all-cause difference is orders the capped paper pilot never sent.

The fill and order counts are whatever the made-up books give. None is a quota and none says anything about a market.

## A sent order whose outcome is not known

The same principle as "unknown is not a miss", for the actual ledger.

| What happens | What the engine and the sender now do | Test |
|-|-|-|
| The order's own answer reports a fill, and the first reads of orders and fills show less | Not final. The answer's count is stored before anything else; records that show less are behind it (`records_behind_the_acknowledgment`). The reservation stays, the ledger halts, nothing is resent | `tests/test_fill_reconciliation.py` |
| A later read shows it, in the same process or another | Nothing is settled by itself, not at the sender's end and not at a restart: the order stays open, the sender reports NOT RECONCILED, the reservation stays charged against both caps, and the run cannot start again | `tests/test_sender_e2e.py::test_a_fill_the_first_reads_do_not_show_is_never_a_zero_fill_and_the_sender_s_end_leaves_it_open`, `…::test_a_fill_no_read_shows_by_the_sender_s_end_stays_unresolved_until_a_new_process_settles_it_from_the_records` |
| It is settled | By the owner alone: `sudo kt-exec-run pilot recover` (Stage B: `prodcheck recover`) reads the exchange with the data key and shows what would change; a separate `--apply` with that plan's code reads again and writes it once. No order, no halt cleared, no second run | `tests/test_pilot_recovery.py`, `tests/test_stage_b_recovery.py`; `…::test_a_lost_acknowledgment_no_read_finds_by_the_end_is_settled_later_even_after_a_recovery_was_killed`; under systemd `tests/systemd/stage_b_operator.sh crash`, sections 7, 9b and 9c |
| The acknowledgment is lost | One submission, never resent. A whole fill can still be proven from the lists. Less than that, or nothing, cannot, whatever the time: the order stays open until Kalshi's own written statement about it is on record | `…::test_a_lost_acknowledgment_of_a_partly_filled_no_buy_waits_for_kalshi_s_own_statement_and_is_charged_once` |
| A NO buy; a partial IOC fill | One ask at the complemented YES price, charged at the NO price the venue's records show; a partial fill is charged for what filled and the rest is released once the order is terminal, whichever of `executed` and `canceled` the venue reports for it | `…::test_a_no_buy_is_one_ask_…`, `…::test_a_partial_ioc_fill_…` (both sides, both statuses) |
| Measurement | An unresolved actual order has no figure: not a zero, not a miss. The execution drag of its market and day is NOT STATED, and so is the total P&L of the actual ledger; the orders whose outcome is known are given apart | `tests/test_measure_unresolved.py` |

**Two limits, both fail-closed.**

1. **An order whose outcome is not proven stays open.** What proves one, and what does not, is one rule for every
   process (`finality.py`; docs/RUNBOOK.md, "An order whose outcome is not proven"). Contradicting records are never
   applied. The market's net P&L is NOT STATED while any of its orders is open, while the exchange disagrees about one
   the ledger closed, and while its records are not whole.
2. **With no count in the answer, a read that lags cannot be told from no fill, at any time.** How far the read host can
   lag behind the trading host is not documented, and no read says that it has caught up. So where the answer is lost, or
   carries no usable count, an order that shows less than a whole fill is never closed on the lists, on the time that has
   passed or on a flat position (until 28 December 2026 it was, after ten minutes). It ends only with the market's
   settlement, when that counts and pays exactly the listed fills, or with Kalshi's own written statement about that order.
   The price is paid by the harmless case too: an order that truly filled nothing, its answer lost, keeps its money counted
   as spent until Kalshi answers. Random pilots and Stage B attempts judged by the stand-in's own fills: never closed at
   anything but the truth (`tests/test_pilot_recovery_random.py`, `tests/test_stage_b_recovery_random.py`).

Stage B follows the same rule through its own command and its own record; the one-attempt rule is unchanged.

## The calendar under these criteria

Computed from the gates' own functions on an invented spot record (`tests/test_launch_calendar.py`, 16 tests, CI).
**"Released" in this section means the moment from which a run may ask for data.** The tests use the old acknowledgment,
which only offline processes accept. On the server it is the beginning of your permission for the run. Give that
permission an hour and two minutes earlier or more, so that the backfill made after it reaches it (`RUNBOOK.md`, "Permissions").
Every date after the release is invented. A calendar bound is not readiness: each line assumes every source permitted
and healthy, which is not so today (the options input is blocked, so in the stock build the paper phase's gate is
never met, whatever the date).

**Under the owner's date policy, no exception.**

| UTC | New York | Step |
|-|-|-|
| 3 March, any second | | not on a whole history: each reads 29 December 23:59, which the policy never holds |
| 4 March 00:00:00 | 3 March 19:00 | the first second on a whole history; the first observed market that can count opens |
| 00:00 to 01:45 | 19:00 to 20:45 | eight observed markets (opens) |
| 02:02:10 | 21:02:10 | the paper phase's gate: the eighth's close, the candle request 120 s later, 10 s invented for its answer |
| 03:15 | 22:15 | the first paper market that counts: the paper run is a new process, and its look-backs take an hour |
| 03:15 to 05:00 | 22:15 to 00:00 | eight paper markets (opens) |
| 05:17:10 | 00:17:10 | the pilot's gate |
| **4 March 05:30** | **00:30** | **the first pilot opening**; the arm at least 2,000 ms before it (refused at 1,999 ms) |

The earlier figure, 4 March 00:15 UTC, rested on eight paper markets of 3 March 22:00 to 00:00. Each is one minute of
history short in every second, and none counts.

**What moves it** (each asserted; openings in UTC, New York in brackets):

| Case (invented) | Paper gate | First pilot opening |
|-|-|-|
| the release acknowledged 10 March 14:07 | 10 March 17:17:10 | 10 March 20:45 (15:45) |
| the release acknowledged 15 March 13:00, after the clock change | 15 March 16:17:10 | 15 March 19:45 (15:45) |
| the release acknowledged 4 March 16:00: the 5 pm exclusion breaks the paper run | 4 March 19:17:10 | 5 March 00:15 (4 March 19:15) |
| an observed market fails: one decision 301 ms late in the 00:30 market | 02:47:10 | 4 March 06:15 (01:15) |
| a paper market fails: one order of the 04:15 market met an unreadable book | 02:02:10 | 4 March 06:45 (01:45) |
| the published candles of the observed 00:45 market never answered | 03:02:10 | 4 March 06:30 (01:30) |
| a spot candle arrives late: minute 00:07, left to the venue's history after a stream break, answered at 00:09:40 | 02:17:10 | 4 March 05:45 (00:45) |
| a spot minute the venue has no candle for (17 January 03:12) | 22 March 02:02:10 | 22 March 05:30 (01:30) |
| the same on a 23:59 minute | | one day later still |

The last two rows are the first conflict listed above: the pilot's own history gate passes on 4 March with that minute
noted absent, and the criteria do not until the minute has left the history, 64 days after its day. A gap of 128 minutes
costs the same as one: for a gap on any day D from 31 December to 3 March, the first pilot opens 64 days after D at 05:30
UTC (17 January: 22 March). Before a later gap the first pilot may already have run. A gap on 30 December costs nothing,
unless it holds 23:59.

**What a restart resets.**

| Reset by a restart of the feed owner | Not reset |
|-|-|
| every look-back (the index's hour: 3,606 s; the ladder's minute: 60 s; each venue's flow: 30 s) | the spot-minute record on disk |
| the run of eight: the market the restart cut does not count, and eight new ones are needed | the permission (a restart of a service; one of the machine ends it), the grants, the model's pin, Stage B's proof and the pilot's budget record |

A restart of the observe run at 00:40:00 on 4 March moves its first covered market to 01:45 and the paper phase's gate
from 02:02:10 to 03:47:10. By the same steps the pilot would open at 07:15 UTC (02:15 New York); that last figure is
arithmetic, not asserted. A reboot does the same and also ends any warm-up approval. A pilot run is never armed again.

A restart of the paper run is let in only while the last eight markets reported, by either run, are whole and the last of
them closed within the hour. So it is refused from the run's first report until it has eight clean markets of its own
(`tests/test_december_feasibility.py`); before that report, once the eighth observed market's hour is over
(`tests/test_paper_waits.py`); and from 22:00 to 00:02 UTC on every day with the 5 pm exclusion, whatever it has reported
(`tests/test_hand_over.py`). The observe phase then starts again.

**From the observe run to the paper run: the waiting state** (owner, 28 December 2026). The gate asks for the spot
minute that has just ended, and between the two runs nobody records it. No criterion was changed for this. The paper
process alone may start with its newest spot minutes missing, all of them from the last hour, and it then waits:

| | The process is let in (`pilot_live.entry_inputs`) | A market is begun (`pilot_live.observed_inputs`, unchanged) |
|-|-|-|
| spot minutes of the seven days | the missing ones all belong to the last hour | every one there |
| the eight observed markets, the ladder's comparison, the options input | as in the next column | whole; the eighth closed within the hour |
| decided, paper-traded, reported, counted, handed to a pilot | nothing | as before |

What counts is judged on each market's own report, as before: 63 whole UTC days and the minute before them at its open,
every look-back received by this process, a value in every scheduled second, a readable book. A wait earns none of it.
How it runs and what ends it: `docs/RUNBOOK.md` §4. What a slow hand-over costs: `docs/WARMUP_EXCEPTION.md`.

**UTC midnight.** At 00:00 the history window moves on a day: the last second of a day needs 92,160 minutes and the
first second of the next 90,721. The rehearsal's counted paper markets include the one that opens at 00:00.

**The hypothetical Coinbase-only exception** (`warmup.ADOPTED` is False; arithmetic and a test-only stand-in):

- The forward start must be the observe run's start. For observation from 30 December 22:40 UTC the interval is
  27 October 23:59 to 30 December 22:39: 92,081 minutes, of which 33,120 would be held under the exception. The
  first market that run covers opens at 23:45 and reads from 27 October 23:59.
- The 5 pm study's hours hold 1,680 of the exception's minutes (16 to 29 December, 120 a day). The whole interval of
  this example holds 1,800: the other 120 are 30 December 20:00 to 22:00, outside the exception.
- With the options record first whole at 31 December 00:00 (made up): observed from 00:00, the paper gate 02:02:10,
  paper from 03:15, the first pilot opening **31 December 05:30 UTC (00:30 New York)**.
- With the study's 1,680 minutes left out instead: **3 March 05:30 UTC (00:30 New York)**, one day before the policy.
- **The 31 December date is for a history without a gap. Research reported one for 19 December, 128 minutes, which this
  history would hold. With it the first pilot opens on 21 February 2027 at 05:30 UTC (00:30 New York), 64 days after
  that day** (`tests/test_coinbase_gap.py`). It moves neither the 3 March date nor the 4 March date of the policy.

The activation plan, with `/run/kt-warmup` and what a reboot does, is in `docs/WARMUP_EXCEPTION.md` ("The smallest
activation plan"). The production options adapter stays blocked, and nothing here adopts the exception.

## Stage B's proof and the archive

A known limit of a different gate, written here because it decides whether a pilot's preview and arm can pass. Nothing
below is a criterion for counting a market.

- What the pilot needs: at its preview and again at its arm, Stage B's proof is checked against the exchange with the
  data key (`prodcheck.recheck_before_pilot`). For a proof whose market has settled, the check reads the settlement
  from the live list (`GET /portfolio/settlements`) and compares it with what the record holds.
- What Kalshi's archive does: a settlement leaves the live list with its settled position, and no number of days is stated for
  it (35 to 60 days is what is stated for fills, settled positions and markets). `GET /portfolio/settlements` "does not return
  archived settlement records", and the archive's own position rows carry no result, payout or settled time
  (`KALSHI_API_NOTES.md`, "How long the records of a settled market stay readable").
- What the record keeps: the settlement whole, and the settled position and the market's record beside it, when `kt prodcheck
  recheck` is run while the settlement is listed. What nobody read then is gone for good: no later build can restore it.
- What the engine does once it is gone: the check answers `incomplete` ("not in the settlement list now"), says whether the
  archive agrees with what was kept, and the pilot's preview and arm are **refused**. Nothing passes on missing evidence. Tests:
  `tests/test_stage_b_proof.py::test_once_the_settled_position_is_archived_the_check_is_incomplete_and_the_pilots_gate_refuses_never_passes`,
  `tests/test_stage_b_evidence.py`.
- When it matters: only if Stage B's market settled before the pilot's preview and arm. It does not arise while that position is
  still open and untouched: the order and its fills are then read from the archive, which has their full records.
- What would let the archive stand in (`stage_b_evidence.ARCHIVE_ACCEPTED`, False; a reviewed commit, after the owner's separate
  decision): the record of a REAL settlement kept on the day, the settled position kept with it, and a later check, after the
  settlement has left the list, in which every line reads `agrees` and the archived position is the same field by field. Both
  checks only read. If a line differs, the archive does not mean what this build assumes, and the proof stays as it is:
  `incomplete`, the pilot refused, no second attempt.
- The remedy is the owner's decision, and none was made: (a) time Stage B so that its market is open or recently
  settled at the pilot's preview; or (b) accept, for an archived settlement only, the record's own reconciled
  settlement together with the archive's order and fill records (which are still read and must still agree) as the
  evidence, with the archive's position row as corroboration. (b) would be a change to the proof's rule, for separate
  review; this build does not make it.
