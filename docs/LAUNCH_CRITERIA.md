# Launch criteria: when a 15-minute market counts

Owner, 27 December 2026 (Prompt 26): "Apply the following conservative launch criteria to offline builds. Keep them
separate from the registered research method. They confer no permission to trade."

These rules are this engine's own. They decide one thing: whether a market the engine watched may **count** toward the
eight consecutive observed markets and the eight consecutive paper markets. They change no decision of the frozen
rule, no order, no ledger and nothing in the registered evaluation. A market that does not count is still watched,
decided and recorded as before. Counting opens no gate by itself: the release, the model's approval, the data rights,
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
| Paper phase readiness (`kt shadow check`, the paper authorization) | `pilot_live.observed_inputs` | observe |
| Pilot shadow gate (`kt status`, `kt pilot gates`, preview, arm) | `pilot_live.shadow_evidence` | paper |
| The isolated sender, at preview and at arm | `sender.evidence` (reads what the feed owner published) | paper |
| The rehearsals' own pass/fail | `series_rehearsal.rehearsal_problems`, `pilot_live.rehearse_standin`, `kt pilot rehearse` | paper |

The sender also refuses evidence that was judged under another rules tag, or none: a feed owner from an older build
cannot hand it a verdict.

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
   until it has left the history, up to 63 days. This is the literal reading of "contiguous usable coverage". Whether
   to accept minutes the venue's own history confirms as empty, outside the trailing windows, is an owner decision; it
   would be a small separate change. How often such a minute occurs on the live venue is not known from here.
2. **A strike taken from the listing.** When the index's sixty values before the open are not all there, the frozen
   rule takes the strike from the listing and has no value until the listing shows it. Such a market has scheduled
   seconds without a value and does not count.
3. **The realized-variance value.** Where no option fit exists the frozen rule takes its realized value "without
   notice". Such a second counts only when its value is finite and the options input was current; how many there were
   is reported (`took_the_realized_value`). It is never a substitute for an options input that is not current.

## What a restart, a gap or a failed market resets

- A market that does not count breaks the streak: the eight must be the newest eight, consecutive, each counting.
- A run that starts inside a market did not decide its first seconds: that market does not count.
- A restart of the strategy process inside a market: that market's frozen ledger is unavailable and it does not count.
- The observed eight and the paper eight are separate streaks from separate runs; neither carries into the other.
- The existing protections are unchanged: run identity, the one-quarter-hour hand-over limit, freshness of the
  evidence, input coverage for every look-back, the 5 pm exclusion.

## Stage B's proof and the archive

A known limit of a different gate, written here because it decides whether a pilot's preview and arm can pass. Nothing
below is a criterion for counting a market.

- What the pilot needs: at its preview and again at its arm, Stage B's proof is checked against the exchange with the
  data key (`prodcheck.recheck_before_pilot`). For a proof whose market has settled, the check reads the settlement
  from the live list (`GET /portfolio/settlements`) and compares it with what the record holds.
- What Kalshi's archive does: a settled position leaves the live endpoints some time after it settles (the lookback is
  being shortened from 60 to 35 days; `GET /historical/cutoff` gives the current instant). `GET /portfolio/settlements`
  "does not return archived settlement records", and the archive's own position rows carry no result, payout or
  settled time (`KALSHI_API_NOTES.md`, "Live and archived records").
- What the engine does then: the check answers `incomplete` ("not in the settlement list now"), the proof is neither
  invalidated nor halted, and the pilot's preview and arm are **refused**. Nothing passes on missing evidence. Test:
  `tests/test_stage_b_proof.py::test_once_the_settled_position_is_archived_the_check_is_incomplete_and_the_pilots_gate_refuses_never_passes`.
- When it matters: only if Stage B's market settled more than about 35 days before the pilot's preview. It does not
  arise while that position is still open, or within the lookback after it settles.
- The remedy is the owner's decision, and none was made: (a) time Stage B so that its market is open or recently
  settled at the pilot's preview; or (b) accept, for an archived settlement only, the record's own reconciled
  settlement together with the archive's order and fill records (which are still read and must still agree) as the
  evidence, with the archive's position row as corroboration. (b) would be a change to the proof's rule, for separate
  review; this build does not make it.
