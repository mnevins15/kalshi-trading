# Options input: specification for a compliant adapter, and where the data could lawfully come from

Status 2026-12-22. **A specification, and one DISABLED adapter for Deribit (§5c) tested on fake transports only.
None is enabled, and nothing was connected, bought or asked of anyone.** The research side confirmed that Deribit was read as history only;
this engine has never met a Deribit host and refuses to (`live.open_source`, `sources.BLOCKED_HOSTS`). Statements
about vendors and terms below are from search summaries of public pages: the build session's network could not
open the pages themselves, so every one of them is to be confirmed with the vendor before it is relied on.

Owner's instruction of 21 December 2026, kept by this document: do not assume live access is permitted, do not
connect to Deribit, keep the frozen strategy blocked from live execution until this input is resolved, and never
let the realized-variance value stand in for it silently.

**22 December 2026, owner-reported:** Deribit permits building and trying the adapter, with its access
restrictions respected. No request to Deribit is authorized in this repository's work so far; the adapter is built
and tested on fake transports only, behind disabled controls (§5c).

## 1. What the frozen rule reads

One input, defined by the frozen file `e018/options.py` and `STRATEGY.md` section 4.5 (row 8 of `MAPPING.md`).
The adapter must deliver exactly these ten columns for **every BTC option trade of the venue**, and nothing
computed by anyone else:

| Column | Meaning as the frozen code uses it | Deribit's own field (public trade message) |
|---|---|---|
| `timestamp` | the venue's stamp of the trade, milliseconds | `timestamp` |
| `iv` | **the venue's own implied volatility of that trade, in percent** (the code divides by 100) | `iv` (options only) |
| `index_price` | **the venue's index at the moment of the trade**, USD | `index_price` |
| `amount` | size in bitcoin | `amount` (for options: units of the underlying) |
| `strike` | strike, USD | from `instrument_name` |
| `call` | true for a call | from `instrument_name` |
| `direction` | `"buy"` when the taker bought. Read into the table; **no column the rule uses depends on it** | `direction` |
| `expiry_ms` | the option's expiry, milliseconds | from `instrument_name`: 08:00 UTC of the named day, as research's reader derived it (O1, closed) |
| `block_trade_id` | empty for a screen trade | `block_trade_id` |
| `block_rfq_id` | empty for a screen trade | `block_rfq_id` |

What the frozen code does with them, so that a reviewer can see what a wrong field would change:

* A trade is **usable** when it is a screen trade (both block columns empty), with `iv > 0`, `index_price > 0`,
  `strike > 0`, `amount > 0`, stamped before its expiry. Block trades and Block RFQ trades are in no input.
* At each grid time `g` (every five minutes; the value serves `[g, g + 5 min)`): the two nearest expiries at
  least 60 minutes after `g` **that already had a usable screen trade stamped at or before `g − 60 s`**. Expiries
  are found from the trades; no list of instruments is an input.
* For each of the two: the usable screen trades stamped in `(g − 90 min, g − 60 s]`, widened to 6 and then to 24
  hours while fewer than 8 are usable; the venue's `iv` regressed on `log(strike / index_price)` standardized by
  the window's median volatility and the time to expiry, weights `sqrt(amount) × exp(−age / 30 min)`. The
  intercept is the at-the-money volatility; with the seasonal clock it becomes `u_iv1`, `u_iv2`.
* S3 takes the option model's value where a first-expiry fit exists and the realized-variance model's where none
  does. **That second branch is the frozen rule's own behaviour for a complete trade record with too few trades
  in it. It is not a licence to run without the record**: see section 4.

Three consequences for any carrier:

1. **A vendor's own implied volatility, surface or index is a different input.** Only the venue's per-trade `iv`
   and `index_price`, passed through unaltered, are the registered input. A recomputed figure could be accepted
   only by a parity run against the venue's own figure over a common period, which itself needs permitted
   access to the venue's figure.
2. **Both block columns are needed.** A feed that cannot tell block and Block RFQ trades from screen trades
   cannot reproduce the input.
3. **Every trade is needed, of every expiry.** Which expiries exist is read from the trades, and the fit's
   window is by time, not by count.

## 2. Timing: what research assumed and what a live adapter must measure

Research read the venue's public trade history after the fact. It had no receipt time for any trade and took
each as known 60 seconds after its stamp (`MARGIN_MS`): "a margin, not a measurement". The wrapper
(`LiveChain.add_option_trades`) keeps a receipt time with every trade and uses a trade only once received.

* If every screen trade is received within 60 seconds of its stamp, the live fit at `g` reads the same trades
  as research's and the two are equal. **Delivery within 60 seconds, always, is therefore the requirement**, and
  the adapter measures it instead of assuming it.
* A trade that arrives later than that is a **late trade**. Its effect is exact and recordable: the fit at any
  `g` with `stamp ≤ g − 60 s` and `g ≤ receipt` was computed without it for the seconds before its receipt,
  and with it afterwards (the wrapper recomputes the grid time's fit when new trades arrive). The adapter
  counts late trades, the grid times they touched, and the seconds in which a decision read the earlier fit.
* A Block RFQ trade can be published hours after its stamp. It is excluded by its id column, which is why that
  column must be present from the first message, not filled in later.
* **An empty answer is not an answer of "no trades".** Research's reader accepted an empty page without comment
  (`History.page`), so its record cannot tell an empty market from an empty answer. Bitcoin options normally trade
  many times an hour, so a window of an hour or more that comes back empty is treated by an adapter as
  **unavailable**, never as an empty market: the fit at that grid time has no trades it can trust, the input is
  unhealthy, and nothing is armed on it. The owner's REST test from the Ohio server
  (HTTP 200, no trades, for a sample day of 1 December 2026) is such an answer: it shows that the host answered,
  and nothing about coverage, about whether a US address is served the data, or about permission.

## 3. What makes a source compliant

All of these, in writing where it is a permission:

| # | Requirement | Why |
|---|---|---|
| C1 | The source may lawfully serve **a US-resident individual**, and says so | Deribit lists the United States as a restricted jurisdiction; the reach of that restriction over public market data is not established |
| C2 | The source holds the right to pass Deribit's trade data on (it is Deribit or its parent, or a vendor Deribit authorizes) | data rights do not come with technical reachability |
| C3 | The permitted use covers: automated, non-display, internal use by one person, to decide that person's own orders **on another venue (Kalshi)** | Deribit's terms as reported limit market data to personal use and send other uses to written approval |
| C4 | Keeping the trades on the owner's server is permitted, for at least 25 hours (the model's window) and, if allowed, for the engine's own records | the fit reads 24 hours; a restart must be able to rebuild them |
| C5 | Every field of section 1 is delivered as the venue published it; the vendor states that `iv` and `index_price` are the venue's | consequence 1 above |
| C6 | Every BTC option trade is delivered, with a way to prove none was missed: the venue's per-instrument trade sequence number passed through, or a history query that can be reconciled against the stream | consequence 3 |
| C7 | A history query for at least the last 24 hours, and for the older trades of expiries still listed | start-up (section 5) and repair after a disconnection |
| C8 | Delivery within 60 seconds of the trade's stamp in normal operation, with the trade's own stamp unchanged | section 2 |
| C9 | Stated limits (rate, connections, authentication) that one polling client can keep | the engine never works around a limit |
| C10 | A price the owner has approved, if there is one | nothing is bought without the owner |

Not acceptable, whatever the price: a vendor's surface or volatility index in place of trades; a feed without
the block columns; trades of some expiries only; data scraped from a page; any route that depends on presenting
the owner as somebody other than a US resident (a VPN, a non-US server, another person's account).

## 4. How the engine stays blocked until then, and what "resolved" will mean

Today (all tested):

* `sources.SOURCES["deribit"]["rights"]` begins `BLOCKED`; `live.open_source` refuses its host
  (`SourceBlocked`); the host is in no allowlist (`STAGE_C_HOSTS`, `PRODUCTION_SETUP.md`).
* `shadow.readiness` lists `input options: …` as a blocker of the paper phase, and `pilot.gates` carries the
  same blocker, so neither a paper run nor a pilot can be authorized. The observe phase never opens the source.
* While anything runs, `live.RawHub.status` is unhealthy with "options input not current: the model is not
  allowed to fall back silently to its realized-variance value" until a trade record has been handed over, and
  `live.safeguards` blocks every signal while that lasts. A paper pilot stops on it; nothing is bought.
* No setting unblocks any of this. There is no configuration key for an options source.
* The Deribit adapter of §5c exists and is disabled: `strategy_a.deribit.ENABLED` is False, its `attach` and
  `opener` refuse before anything is opened or asked, and its host stays blocked.
* **Its route into the live run (Prompt 22, `tests/test_options_wiring.py`).** `series.options_inputs` builds the
  adapter's transports: the stream (wss://www.deribit.com/ws/api/v2, no header, no message; the adapter sets its
  heartbeat and subscribes once connected) and the two public REST methods (one GET each request, one attempt, no
  redirect, at most 4 MB). It refuses while the adapter is disabled or its host blocked, before anything is built and
  again at every connection and request, each of which also passes the gates of every guarded read (not offline, the
  authorization's window open, the release on record at that moment); a history window touching 7-29 December 2026
  is refused before it is asked. `series.live_run` calls it for a **paper-phase** run, which therefore refuses to
  start in this build (`AdapterDisabled`, before a folder, a process or a connection), and for an **observe-phase**
  run only once the adapter is enabled (`series.options_enabled`: ENABLED and the host unblocked). The record starts
  at `series.options_record_start(now)`: 24 hours before the current grid time, never before 30 December 2026
  00:00 UTC.
* **The evidence the paper phase's gate reads.** Every market of every shadow run counts, second by second, the hub's
  own verdict on the options input (`RawHub.options_judged`, whatever the phase asks of it): judged, current, and why
  not (`series.Watch`: `seconds_the_options_input_was_judged`, `..._was_current`,
  `why_the_options_input_was_not_current`). `pilot_live.observed_inputs` gives the options input as ready only when
  the adapter is enabled and each of the last eight markets shows it current in every second of its life; in this
  build it never counts any evidence (`OPTIONS_NOT_OBSERVED`). The observe preview names Deribit among the sources it
  connects to only once enabled (and its hash then differs).
* **What an enabling change is now.** Two lines (`ENABLED = True`; the host out of `sources.BLOCKED_HOSTS`, with its
  `rights` entry replaced), reviewed and deployed like any code, after items 1 to 3 below. It changes no frozen code
  and no gate. Still unverified until observed on the server: whether it is served at all, the unit of `iv`, and
  that the venue answers as its documentation says (section 5c; the Ohio check, not run).

"Resolved" will mean all four of the following, and the last is a code change that is reviewed, tested and
deployed like any other, never a switch:

1. a route that meets C1 to C10, with the written permission in the owner's hands;
2. the owner's recorded statement naming that permission (the same mechanism `kt backfill` uses for the candle
   history: typed at the preview, kept in the ledger, part of what is approved);
3. the acceptance run of section 6 passed on that route's data, under the owner's permission for it;
4. an adapter for that route in `strategy_a/`, with its source entry replacing the blocked one.

Until then the realized-variance value is never used in place of a missing record. The one case in which the
frozen rule itself takes that value, a complete record in which the first expiry has fewer than 8 usable
trades in 24 hours, can only arise once a complete record exists; it is reported in every row
(`S3_took_the_realized_value`) and counted.

## 5. The adapter, part by part

Nothing here is built except where a file is named.

**Row normalizer.** Built for Deribit's own message shape: `sources.deribit_trade_row` (tested on made-up
rows). It reads strike, type and expiry from the instrument name and takes expiries at 08:00 UTC. For a
vendor, a second normalizer maps the vendor's row to the same ten columns and refuses a row without any of
them. The trade's identifiers (the venue's `trade_id`, and `trade_seq` with the instrument) travel beside the
ten columns for the checks below; the rule never sees them.

**Receipt.** Each batch is stamped on the hub's clock when it arrives and handed to the strategy process as
`{"op": "option_trades", "rows": …, "received_s": …}` (`strategy_a/worker.py`, existing). The chain keeps 25
hours of trades and each expiry's first usable screen trade (`LiveChain._prune_options`, existing).

**Validation of every row.** Type and range of each column (`iv` between 1 and 1,000 percent, `index_price`
within 5% of the index the engine already receives for the same second, `amount` a positive multiple of the
venue's lot, expiry at 08:00 UTC and after the stamp, stamp not in the future by more than a second and not
inside the protected window). A row that fails is not dropped silently: it is counted, kept aside with the
reason, and the input is marked incomplete from its stamp until a history query has confirmed the trade.

**Duplicates and order.** One trade is one `(instrument, trade_id)`. A second copy with the same values is
dropped and counted; a second copy with different values is a fault. Rows may arrive out of order; the chain
sorts by stamp.

**Completeness.** Either the venue's per-instrument sequence numbers are checked for breaks, or, the baseline
that needs nothing from the stream, **the history query is the record and the stream is only an earlier
copy**: every five minutes, shortly before each grid time, the adapter asks the history for
`(last confirmed stamp, g − 60 s]`, pages to the end, and compares with what the stream brought. Trades the
history holds and the stream did not are added (and counted as missed by the stream, late if they are); trades
the stream brought and the history does not hold are a fault. The input is **current for grid time `g`** only
when that query has completed without a fault. This is the rule the hub already expresses as "a successful
poll"; its present limit of 10 minutes without one becomes: no confirmed grid time for more than one grid
interval.

**Start-up.** A new process has no trades. Before the input counts as complete it loads from the history:

* every BTC option trade of the last 24 hours (the widest window of a fit), and
* for each expiry at least 60 minutes ahead and within 12 days (the reach of the frozen clock to an expiry)
  that has no usable screen trade among those, its most recent earlier screen trade, or the source's answer
  that it has none. Which expiries to ask about comes from the source's list of instruments, used for this
  check alone and never as an input: without it, an expiry that last traded two days ago would be unknown to a
  new process and known to research's record, and the two would pick different expiries.

Until both are done the input is not current and every signal is blocked. A source without such a history
(C7) cannot support a restart and is not acceptable.

**Disconnection.** The stream reconnects through the existing runner (`pump.py`: backoff, numbered
connections). Nothing is assumed about the gap: the next history query covers it, and the input is not current
for any grid time whose query has not completed. There is no replay from memory and no interpolation.

**Health and faults**, each making the input not current, which blocks every signal and stops a pilot:
no completed history query for a grid time; a history query that failed, was rate limited or returned a page
it could not read; a conflicting duplicate; a trade in the stream that the history does not hold; a row that
failed validation and is not yet confirmed; the source's clock more than a second from the engine's; an
authentication failure. A late trade is not a fault: it is counted and reported (section 2), and the owner
sees the count before any arming.

**Credentials and network.** If the route needs a key, it is a read-only market-data key kept on the server
in the same way as the Kalshi key (`/etc/kt/`, root-owned, never in the repository, a report or a log). One
host is added to the server's allowlist and to `sources.STAGE_C_HOSTS`, in the same change that adds the
adapter.

**Protected window.** The adapter asks for no trade stamped from 7 to 29 December 2026 and refuses one if it
is offered (`guards.assert_ts_allowed`), exactly like the candle history. It starts only after the release
acknowledgment.

**What it records** (for the three ledgers and the owner's reports): per grid time, the trades in each fit,
the window used, whether the value came from the option model; per day, trades received, duplicates, rows set
aside, stream trades confirmed by the history, trades the stream missed, late trades and the seconds they
affected, the distribution of `receipt − stamp`, history queries and their failures.

## 5a. Research's day reader (S2): the rule, closed in specification only

Research supplied the rule, sanitized, on 22 December 2026, and then its exact reference semantics the same day. It
is written as an executable specification, `src/kalshi_trading/option_days.py`, and checked on a made-up history in
`tests/test_option_days.py`. It is used for offline parity tests only.

**Not an adapter.** Nothing calls it except those tests. It names no host and opens nothing. No Deribit request was
made, and no adapter is enabled.

| Part | Research's rule |
|---|---|
| Units and windows | integer UTC milliseconds; inclusive windows [a, b]; a day is [start, start + 86,399,999] |
| Overflow | a page with `has_more` true is discarded; its window is split at m = (a + b) // 2 into [a, m], then [m + 1, b]; only final pages are kept |
| A millisecond that overflows | the day is aborted and nothing of it is written |
| Stepping | the next window begins at b + 1, so windows meet exactly and cover the day |
| Rows | a row stamped outside its window, a missing, null or non-numeric timestamp, or a row without a `trade_id` field fails the day, and nothing of it is written |
| Copies | de-duplicated by the text of `trade_id` over the original window and its split halves, the later copy winning; none across disjoint original windows or days |
| Order | by timestamp, `trade_seq`, `trade_id`; distinct trades of one millisecond are all kept |
| Empty answers | accepted, so an empty response alone establishes no coverage (section 2 still applies) |
| Width | 1,200,000 ms first; b = min(a + span − 1, the day's last ms); with n = max(trades kept, 1), the next span is int(min(21,600,000, max(60,000, span × min(4.0, max(0.25, 500 / n))))), floating point then truncated. Research's checks hold: 1,200,000 with 2,000 or 600 trades gives 300,000 or 1,000,000; 100,000 with 900 gives 60,000; 1,234,567 with 501 gives 1,232,102 |
| Requests | 1,000 trades a page, ascending; currency BTC, kind option (P7 of `OPS_HANDOFF_COMPARISON.md`) |
| Retries | network errors, HTTP 429 and 5xx: up to 7 attempts a page; after failed attempt k the wait is min(30, 0.5 × 2^(k−1)) × (0.7 + 0.6 U), U a fresh `random.random()`; request starts at least 0.25 s apart. Any other non-200 answer, or a body that cannot be read, fails the day |

**Two quirks of the reference** (`option_days.QUIRKS`), reproduced so that research's record can be compared, counted
on every day that meets them, and **never inherited by the live record**, which refuses both (section 5b; a test shows
the two side by side):

* **null trade_id**: a `trade_id` present but null becomes the text "None"; two such rows of one window are one trade.
* **missing trade_seq**: a row without `trade_seq` sorts as zero.

**Still this file's readings**, where the supplied text says nothing, and **provisional** until research says
otherwise (`option_days.PROVISIONAL`; a test checks that every name appears in this section):

* **Unreadable body**: not JSON, no result object, `trades` not a list, or `has_more` not true or false.
* **Numeric timestamp**: a JSON number, integer or float; a boolean is not.
* **Null trade_seq**: present but null, it sorts as zero, like a missing one.
* **Out of range**: outside the window of the page that returned the row (the split half asked).

None of this changes which trades a day holds when the venue answers consistently. The windows only cut the day into
requests. The rules matter when the venue answers inconsistently, and that is where the live checks of section 5b
take over: no reading of the reference loosens a live check.

**Added by this engine:** a day inside the protected window is refused before anything is asked.

**What this closes and what it does not.** It closes how research cut a day into requests (the masked `day()` of P7),
so a future adapter can be compared with research's record request by request. It does not establish that the
venue's history is complete, that a US address is served, or that use is permitted.

## 5b. Live integrity checks, kept apart from the reference

Section 5a is the **historical reference**: how research's reader built the record that the rule was fitted on.
Whether a live record of trades can be relied on is a different question. This engine answers it in
`src/kalshi_trading/option_record.py`, also an executable specification checked on made-up trades
(`tests/test_option_record.py`). Its one caller outside the tests is the disabled adapter of §5c: it names no host
and opens nothing itself. No Deribit request was made. Neither file imports the other.

**Where a copy could be weighted twice.** `LiveChain.add_option_trades` weights every row it is handed. So the record
hands each execution over at most once, ever, and only once a clean history answer holds it: the history is the
record and the stream is an earlier copy (the baseline of section 5). A test reads the chain's method to show it
keeps every row.

| Check | The live record's rule |
|---|---|
| Identity | one trade is one (currency, `trade_id`), unique per currency as Deribit documents; one (instrument, `trade_seq`) is one `trade_id`, the sequence being per instrument |
| Identical copies | equal in every compared field (`COMPARED`: the fields the rule reads, `trade_seq` and the price) after `normal()`, which treats as equal only an absent field and a null one, and an integer and the float of its value: one execution, whether repeated by a reconnect, an overlapping request, another window, or the stream and the history. Counted, handed over once. Any other difference, another precision included, is a conflict until real data shows it harmless |
| Conflicting duplicates | two copies of one trade that differ, or two `trade_id`s with one (instrument, `trade_seq`): a fault |
| Out-of-window rows | a row stamped outside the window of its answer: a fault, and nothing of that answer joins the record |
| Invalid essential fields | timestamp, `trade_id`, instrument (research's pattern), `iv`, `index_price`, `amount` (finite numbers), `iv` in percent (a positive `iv` below 1 is a fraction in the wrong units: the frozen code divides by 100), direction, `trade_seq`, `block_trade_id` absent, null or non-empty text, and `block_rfq_id` absent, null or an integer (research's reader stored the first as text and coerced the second to an integer; a text `block_rfq_id` would have become missing there, making the trade a screen trade). Empty text would count as a block id in the frozen screen, which tests for a missing value. On either route: a fault. A stream row more than a second in the future is invalid too |
| Missing from the record | a screen trade that the stream brought and that a clean answer covering its stamp does not hold: a fault |
| Failed query | a fault at once, not at the next grid time |
| Change to the record | an answer that drops or alters a trade the record holds: a fault that only a fresh start clears, since the strategy has already weighted the trade |
| Empty answers | never coverage of an empty market. An hour or more of confirmed history that a fit can read and that holds no trade makes the input unavailable, however the hour was cut into requests |
| Current | only while clean answers cover every millisecond from the record's start to g − 60 s |
| Protected window | a row stamped in it is refused before anything of its batch is kept, and so are a window that touches it and a record that would start in it |

**A fault stops reliance on the whole input**, from the moment it is seen until it is resolved. The record's
`health` is one of the hub's checks, so a fault blocks every signal at once, without waiting for the hub's ten-minute
allowance. S3 then has no value. **The realized-variance value is never put in its place**: the frozen rule's second
branch is for a complete record with too few trades, not for a record in doubt (section 1).

**Resolution comes from the record only**, never from the stream and never from the passage of time. A fault is
resolved by clean history answers that arrived after it and cover the stamps it put in doubt. A fault about one
trade also needs such an answer to hold that trade. `to_reread()` lists the windows to read again. A stream row
without a usable `trade_id` is bounded by its own stamp: a clean answer received after it and covering that stamp
resolves it. A change to a trade already handed over cannot be resolved this way, and neither can a stream row with
neither a usable `trade_id` nor a usable stamp: only a fresh start (a new record loaded from the history) clears
those. A reconnection alone resolves nothing.

**Delayed block publication.** A Block RFQ trade can be published hours after its stamp (section 2). A block trade
that arrives after its window was confirmed, by the stream or by a later answer, changes no value of the rule: the
frozen screen leaves every block trade out of every fit and out of the choice of expiries. It is counted once, is not
a fault, and is not counted as a late screen trade. A block trade that the stream brought and the history does not
yet hold is counted, not a fault. A **screen** trade that arrives the same way is a late trade: it blocks until a
clean answer holds it, and is then added and counted as late. A screen trade that a later answer adds to a confirmed
window is added and counted as late, as section 5 already said. **A block id that appears on a trade first seen
without one, or that changes, is a conflicting duplicate**: the block id decides whether the trade is in a fit.

**Where the reference and the live record differ, by design.** Two different copies of one trade: the reference
keeps the later, the live record refuses to choose. A null `trade_id` or a missing `trade_seq`: the reference keeps
the row (its quirks), the live record refuses it. A row outside its window: the reference fails the whole day, the
live record blocks until the window is read cleanly again. A test shows each pair on the same copies.

**Provisional (this engine's choices, unverified on any real feed):** which fields are compared, and which
differences `normal()` treats as harmless; the iv threshold of 1 percent; the hour without a trade (and the hour of
BTC chain silence it implies); the one-second limit on future stamps; that only a row with neither a usable
`trade_id` nor a usable stamp needs a fresh start; that an (instrument, `trade_seq`) names one trade, which is
Deribit's documented meaning but has not been seen on its data. Breaks in an instrument's `trade_seq` are not
treated as missing trades here: no page found documents that the numbers run without a gap. The health check
(`kt feed-check --options-health`) counts them, and while any is missing it calls the history undetermined. Not checked
here, and left to the adapter of section 5: an
`index_price` within 5 % of the engine's own index, and an amount that is a multiple of the venue's lot.

## 5c. The Deribit adapter, built and disabled

`src/kalshi_trading/strategy_a/deribit.py`, tested in `tests/test_deribit.py` with fake connections and a fake
history only (and, where the private handoff is present, `tests/test_deribit_private.py`). **Disabled**:
`ENABLED = False` is a constant changed only by a reviewed change, and nothing reads it from a setting; `attach` and
`opener` refuse first, for every observe, paper and pilot run; `www.deribit.com` stays blocked. Two read-only
diagnostics may attach it, each behind a switch and a grant of its own, both off by default (`docs/DATA_SOURCES.md`).

* **Routes.** The stream: one connection subscribed to `trades.option.BTC.100ms` (the owner's proposal) with a
  heartbeat, read by the existing runner; its messages go to the adapter alone. The history:
  `public/get_last_trades_by_currency_and_time`, cut into windows of at most an hour, each halved while it has more,
  at most 600 requests a read, starts 0.25 s apart, one attempt each, the release read afresh before every request,
  and no window that touches the protected window. A 429 ends the history poller, as every rate limit does here.
* **Lookback, from the frozen code.** A value at grid time g reads usable screen trades stamped in (g − w, g − 60 s],
  w = 90 minutes, widened to 6 and 24 hours (`WINDOWS_MIN`, `MARGIN_MS`); a decision at second t reads the last
  grid time at or before t, so its newest trade is 60 to 360 s old. The record starts 24 hours before the first
  grid time it serves (`lookback`, `first_grid`), and no value is served earlier.
* **Start-up.** The stream is subscribed first; what it brings during the load waits in the record. The history is
  then read from the record's start to now, resumed from the record's edge after a failure. The record reconciles
  the overlap: each execution is handed over once.
* **Each grid time.** 30 s before g (PROVISIONAL), the history is asked for every trade to g − 60 s. A trade reaches
  the rule only when a clean answer holds it, stamped with that answer's receipt; exchange time and local receipt are
  kept apart. A trade stamped at g − 60 s is in the value at g; one stamped a millisecond later is not. If the answer
  comes after g, the seconds before it are blocked, never decided again.
* **Reconnection and doubt.** A reconnection alone is never enough: what the stream may have missed (from the
  stream-lag check, or the longest lag of a screen trade seen so far if longer, before it ended, to its new
  subscription) is read again, and the input is blocked until a clean answer received after the new subscription
  covers it. An unreadable stream message is treated the same way.
* **Two 60-second settings, kept apart.** `MARGIN_MS` is the frozen code's cutoff: a fit at g holds the trades
  stamped to g − 60 s (`options.py`), and it is never changed. `STREAM_LAG_MS` is this engine's own stream-lag check
  (PROVISIONAL): a screen trade the stream brings later than it after its stamp is counted, and every later recovery
  reaches back at least that far. A test moves the check and shows that no input of the rule moves with it. A block
  trade published late (`block_delayed`, with its original stamp and trade_seq) is counted and widens nothing.
* **Expiries, read back.** The instrument list is read once at start-up, for this check alone. An expiry with an
  instrument created before the record's start, not yet seen in the record and nearer than the second expiry the
  record would pick, is in doubt: research's record may list it from older trades (`Book.listed`: the first usable
  screen trade at or before g − 60 s). The adapter reads back for it, newest hour first, from the record's start to
  the creation of its first instrument, and stops at the first window holding a usable screen trade of that expiry
  (the frozen screen: no block id, iv, index, strike and amount above zero, stamped before the expiry). That one
  trade is handed over: it is older than every fit and flow window (g − 24 h is at or after the record's start), so
  it changes what is listed and nothing else. A read-back that reaches the creation with no usable trade settles
  the expiry as never listed before the record. A read-back never asks into or across the protected December 2026
  window: if the creation is before the window's end, the read stops at that end, and an expiry with no usable trade
  after it stays blocked, with the reason shown ("cannot be known"), because what it had inside the window is never
  read. A read-back that reaches the request ceiling stays blocked too.
* **One ceiling for the warm-up, and readiness shown.** Every request before the input is first ready counts against
  one ceiling of 600 (PROVISIONAL): the instrument list, the start-up load and its every split, each read asked
  again after a failure, the recovery reads of a reconnection that overlaps it, and the read-backs. At research's
  250 ms between request starts, 600 requests take at least 149.75 s from the first start to the last. When the
  ceiling is spent nothing more is asked and the input stays blocked until a person restarts it. Readiness is the
  first moment the adapter's whole health is good (`ready_ms`), set from that health alone, never from time: the
  warm-up is started early, and a test shows the input still blocked 30 s, 150 s and 10 minutes after subscribing
  when nothing was answered. The pilot's evaluator refuses a hand-over unless the options input is shown ready now
  (current, and the adapter's own health good at that moment).
* **Heartbeat.** On each connection the adapter asks `public/set_heartbeat` with an interval of 30 s (PROVISIONAL)
  and answers each `test_request` with `public/test`. An answered heartbeat shows the connection, never the data:
  the stream-silence and record checks stand apart.
* **Block fields (the owner's reading of the two public trade schemas, 23 December 2026; not read from this build
  session).** `block_rfq_id` an optional integer, `block_trade_id` an optional string, `block_delayed` on a late
  publication, which keeps the original timestamp and trade_seq. The record checks their types (text in
  `block_rfq_id`, or an empty or non-text `block_trade_id`, blocks; `block_delayed` set with no block id is
  refused, PROVISIONAL), validates the sequence before the frozen screen leaves a block trade out, and never
  compares `block_delayed` (publication metadata, like receipt). An absent id is read as an on-screen trade, as
  research's code reads it: the venue documents each id as there "when the trade was part of one". A block trade that
  lost its ids would change the values; one that kept them changes none, however late it is published (shown on
  research's own code, `tests/test_options_interval_private.py`). **`block_delayed`'s type, corrected on 1 January 2027:** the
  venue documents a time in milliseconds, when a Block RFQ trade with delayed publication is published (read in
  search excerpts). The record took only true or false until then, so one such trade in the day before would have
  made the start-up load's answer not clean at every attempt, and the input could never have been ready. Now a
  time not before the trade's own stamp is accepted too; text, a fraction or an earlier time still blocks.
* **What it never does.** It never decides a second again, never uses a quote, a mark or the venue's own volatility
  for a trade's `iv`, and never lets the realized-variance value stand in for a missing or doubtful record.
* **Parity.** On identical eligible inputs (the handoff's scenario), the option trades go through the adapter and
  the run's decisions equal research's reference exactly (private test).
* **The two Ohio checks** (`ohio_verdict(obs, kind)`), separate and read-only, each with the owner's written
  permission; **neither is run**. The live one has its command since 1 January 2027, `kt feed-check --options-health`,
  with its own switch, its own `health` grant and finer outcomes (`docs/DATA_SOURCES.md`): "restricted" below is any
  refusal, and that command says whether it recognised in it that the asker's place is the reason. Nothing makes the
  history one's requests. Each returns exactly one of unreachable, reachable
  (the host answered, nothing else established), restricted (401, 403, 451, an error naming a restriction, or, for
  the live check, a refused subscription), empty (readable 200 pages with no trade: shows the host answered, nothing
  about coverage or permission), incomplete and usable.
  * *The development-only history check* (`kind="history"`): the public history alone, from the server, for one past
    UTC day outside every protected window (the owner's earlier sample day, 1 December 2026, qualifies; no day of
    7–29 December 2026 is ever given a verdict), read by the day reader's rule. Incomplete: a record fault, or a
    window of the day that did not end with has_more false. Usable means only that the day's rows validated and
    every window ended: for development, never an input of the strategy or of any evaluation, and nothing about the
    stream, completeness against research's record, or permission. It may come before the release; whether it is
    run is the owner's decision.
  * *The live check* (`kind="live"`), after the release: the stream and the history together. Incomplete: a record
    fault, an interval the history did not cover, a stream that delivered nothing, or a stream trade later than the
    60 s the rule assumes. Usable is a technical fact about one run, not a permission or an acceptance (section 6).
  The owner's earlier REST test (HTTP 200, no trades, 1 December 2026) would be "empty" under the history check.
* **Against the venue's documentation (1 January 2027), read only in search excerpts of its public pages:** this
  build session cannot open them, so open each before relying on it. Nothing below has been observed.

  | | The adapter | The excerpts |
  |---|---|---|
  | WebSocket | `wss://www.deribit.com/ws/api/v2` | the same |
  | HTTP | GET `https://www.deribit.com/api/v2/<method>?...` | the same; GET or POST, JSON-RPC in the answer |
  | Channel | `trades.option.BTC.100ms`, no login | `trades.{kind}.{currency}.{interval}`; raw, 100ms, agg2; raw needs a login (error 13778) |
  | Subscription | one channel; the answer must list it | the answer lists what was subscribed; a channel can be missing with no error |
  | Heartbeat | `public/set_heartbeat`, 30 s; `public/test` in answer to `test_request` | 10 to 300 s; no answer closes the connection |
  | History | `currency`, `kind`, `start_timestamp`, `end_timestamp`, `count` 1,000, `sorting` asc | the same; both bounds inclusive, at most 1,000, ordered by **trade id**, not by time (the adapter relies on no order) |
  | Where the history is | `www.deribit.com`; research read the same method on `history.deribit.com` | no excerpt of Deribit's own pages names the second host, or says how far back the public method reaches: **not stated** |
  | `has_more` | true: the window is halved and asked again | a required true or false; its meaning is not stated |
  | `iv` | percent; above 0 and below 1 is refused | "implied volatility"; the unit is **not stated** for a trade; samples such as 45.91. Another channel's samples are fractions |
  | `trade_id`, `trade_seq` | one id, one trade; numbers counted for each instrument | unique per currency; the trade's number within its instrument |
  | `block_trade_id`, `block_rfq_id` | a text, an integer; absent: an on-screen trade | the same, each "when the trade was part of one" |
  | `block_delayed` | took true or false | **differed**: a time in milliseconds. Corrected |
  | Instruments | `public/get_instruments`, once; `creation_timestamp` in ms | the same; 1 request a second |
  | Requests | 4 a second at most, 600 in all | 20 a second by default; without a login counted by address and stricter, by how much **not stated** |
  | Rate limit | ended the history on HTTP 429 alone | **differed**: also error 10028 or 10066, under a status not stated. Corrected |
  | A place not served | no finding without the venue's own words | the United States is on the list of restricted jurisdictions; what the API answers there is **not stated** |

  PROVISIONAL settings: the heartbeat, the 30 s lead, the 30 s settling of every window's end, the 60 s stream lag, the
  re-read waits, the request limit and the window length. The pages are under Sources.

## 5d. The window at the end of the exclusion, to the millisecond

Asked: at the 31 December 2026 00:00 UTC grid time, does the value need 24 hours ending 60 s earlier (from
29 December 23:59, inside the exclusion), or 23 h 59 min? The frozen code answers it; no research clarification is
needed for the window.

* **The fit window** (`Book.fit`, e018/options.py): the usable screen trades stamped in **(g − w, g − 60 s]**,
  w = 90 minutes, then 6 hours, then 24 hours while fewer than eight are kept. Both ends are
  `searchsorted(..., side="right")`: open at g − w, closed at g − 60 s. The widest window is **23 h 59 min**.
  "24 hours ending 60 s before g" is not the frozen rule; under it the first grid time from a 30 December record
  would be 00:05, not 00:00.
* **The choice of expiries reads further** (`Book.listed`): any usable screen trade at or before g − 60 s, however
  old. That is why an expiry created before the record and not traded since is in doubt (below).
* **Publication lag.** The frozen code has none: it read the history after the fact and took each trade as known
  60 s after its stamp, "a margin, not a measurement" (section 2). The live adapter asks the history at g − 30 s for
  every trade to g − 60 s. A screen trade published after that window was confirmed blocks the input until a clean
  answer holds it; it is counted as late and reaches only the seconds after its receipt. No decision is made again.
  Whether the measured count of late trades is acceptable is the owner's decision at Ohio (section 6, item 3);
  zero is the registered convention.

| Grid time (UTC / New York) | Stamps the widest window reads | Served from a record begun 30 December 00:00:00.000 |
|---|---|---|
| 30 Dec 23:55 / 18:55 | 29 Dec 23:55:00.001 to 30 Dec 23:54:00.000 | **never**: 4 min 59.999 s of it lie in the exclusion |
| 31 Dec 00:00 / 19:00 | 30 Dec 00:00:00.001 to 30 Dec 23:59:00.000 | yes: the first grid time served (`first_grid`) |
| 31 Dec 00:05 / 19:05 | 30 Dec 00:05:00.001 to 31 Dec 00:04:00.000 | yes |

* **Requests.** The first request starts at 30 December 00:00:00.000, the first millisecond after the exclusion,
  and is made only after the release (the stamp is permitted; nothing is fetched before the release). Every window
  is checked against the exclusion three times before it is asked (`History.read`, `History._one`,
  `series.options_inputs`). Splits, overlap with the stream and recovery reads stay inside the record. A stream
  batch carrying a stamp inside the exclusion (a delayed block trade keeps its original stamp) is refused whole,
  and what it may have held is read again from the history, never from inside the exclusion.
* **Expiries in doubt.** An expiry created before the record and not traded since would need a read-back from
  before 30 December 00:00. None is asked; the input stays blocked until that expiry trades again. An unknown
  expiry is never assumed to have no trades.
* **Not done: a data-dependent earlier start.** When the 90-minute window already holds eight kept trades, the
  frozen fit never reads older ones, so a value could in principle be exact before 31 December 00:00. That would
  make readiness depend on live trade density and expiry listings. It needs research's agreement and a parity test,
  and the adapter does not do it. The required window is never shortened.
* **Tests.** `tests/test_options_interval.py` covers the three grid times to the millisecond, pagination, overlap,
  a millisecond with more than a page, a trade stamped exactly at 23:59:00.000 and published late, a recovery with
  a protected-stamp block, and an expiry in doubt. `tests/test_options_interval_private.py` runs research's own
  `Book.fit` and `Book.listed` with no network on trades a millisecond either side of each end.

## 6. Acceptance of a route, before the model may be armed on it

Run read-only, under the owner's permission and grant, on the route's real data, and reported with every count:

1. **Fields**: every row of at least three days validates; `iv`, `index_price` and both block columns are
   present on every row; the vendor's written statement that the two figures are the venue's.
2. **Completeness**: stream and history agree over those days after repair; no unexplained trade on either
   side; where sequence numbers exist, no break.
3. **Timing**: the distribution of `receipt − stamp`; the count of late trades and of decision seconds that
   read a fit later changed. The owner decides whether the measured count is acceptable; zero is the
   registered convention.
4. **Arithmetic**: the handoff's `value_core / option_fits` fixtures through the adapter's normalizer and the
   chain (the chain's part passes today: `kt parity`).
5. **Expiry**: open point O1 closed (21 December 2026, operational handoff): research's reader takes 08:00 UTC of
   the named day, and `sources.deribit_trade_row` now reads names with research's own pattern.
6. **Start-up**: a process started cold reaches the same fits as one that has run for two days, at every
   common grid time.
7. **A second look at the same trades**, if a permitted second source exists for the period (for example a
   licensed historical file of the venue's raw trades): row-for-row equality of the ten columns.

The existing checks on made-up trades already cover the arithmetic and the blocking; they say nothing about
any real feed.

## 7. Where the data could come from

None is confirmed to meet section 3. "Unknown" means not found in public pages, not "no". No price was
requested; nothing below is a quotation. The inquiries that would settle the first two rows are drafted in
`DATA_RIGHTS_INQUIRIES.md` (not sent).

| Route | What public pages say | Against section 3 | First question to ask |
|---|---|---|---|
| **Deribit itself, with written permission** | The trade stream (`trades.option.BTC.<interval>`) and the history by currency and time carry `iv`, `index_price`, `amount`, `direction`, `trade_seq`, `trade_id` and the block ids: exactly the registered input. Its terms (Deribit FZE membership terms of 26 January 2026; the Panama entity's terms, clause 4.6 or 32.3 depending on the copy) are reported to limit Market Data and Derived Data to personal use and to send any other use to written approval (info@deribit.com). The United States is on its list of restricted jurisdictions | C5 to C8 met by construction. **C1 and C3 open**: whether a US resident may receive public market data at all, and whether deciding one's own orders elsewhere is "personal use" | Draft 5 |
| **Coinbase, Deribit's owner since August 2025** | Deribit's API documentation is now also published on Coinbase's developer site. Coinbase reports that eligible US institutions reach Deribit's options through its CFTC-regulated unit since autumn 2026, that options opened to non-US retail users on 19 November 2026, and that US retail access is "coming"; no US retail launch was found as of 21 December 2026 | If Coinbase offers US customers a market-data route to the same trades, C1 and C2 would be met by the owner of the data. **Unknown** whether any such API exists for an individual, and with which fields | Draft 2, second part |
| Coin Metrics (listed by Deribit as a data provider) | Its market-data feed documents option trades with the exchange's mark price, an index price and `iv_trade`, described as an implied volatility calculated from the trade price, by HTTP and WebSocket | **C5 unknown**: whether `iv_trade` and the index are Deribit's own figures or Coin Metrics'; block columns unknown; institutional, by quote | Are `iv_trade` and the index price the venue's own per-trade fields, unaltered? Are block and Block RFQ trades flagged? |
| Amberdata | A WebSocket channel of option trades per instrument and exchange whose messages include an implied volatility and the underlying's price; an HTTP history of option trades | **C5 unknown** (whose volatility), block columns not seen, per-instrument subscription against "every trade of every expiry" (C6); relation to Deribit not stated in what was found; by quote | The same two questions, and: one subscription for all BTC options? |
| Kaiko (listed by Deribit as a data provider) | Live and historical Deribit data by WebSocket, REST and file. Its published volatility is its own calculation | Its own volatility is not acceptable (consequence 1). **Unknown** whether its trade rows pass Deribit's `iv`, `index_price` and block ids through; institutional, by quote | Do tick trades carry the venue's `iv`, `index_price`, `block_trade_id`, `block_rfq_id`? |
| CoinDesk Data (formerly CryptoCompare), CoinAPI | Aggregated market data including Deribit | fields **unknown**; normalized trade rows commonly drop venue-specific columns | the same |
| Tardis.dev | The venue's raw messages with a local receipt stamp: every field of section 1. **Historical only**: its real-time offering is a library that connects the user directly to the exchange, which is the Deribit connection this document excludes | Not a live source. Possible use, if its licence allows: the second look of section 6, item 7 | Licence for one individual's internal use; delay before a day's file is available |
| Block Scholes, Laevitas, CoinGlass | Analytics: surfaces, indices, aggregates | Derived data: **not the registered input** | none |

Two routes that are not offered: reading Deribit's public endpoints without permission because they answer,
and the realized-variance variant. The first is the access question the owner has said not to assume; the
second is a different rule that research never replayed after its correction (`RESEARCH_NOTES.md`).

## 8. Open points

| # | Point | Who can close it |
|---|---|---|
| O1 | **Closed.** Research's reader (`e018/deribit.py`, `parse_instrument`) matches `^BTC-(\d{1,2})([A-Z]{3})(\d{2})-(\d+)-([CP])$` and takes **08:00 UTC** of the named day (`EXPIRY_HOUR_UTC = 8`). This engine reads names with the same pattern and hour (`sources.deribit_trade_row`; tested) | operational handoff, digest verified 21 December 2026 |
| O2 | **Closed (S2, 22 December 2026) for how research read a day; section 5a.** Every trade the method returned was kept: windows read inclusively, halved while `has_more`, de-duplicated by `trade_id`, ordered by stamp, `trade_seq`, id; every field of section 1 kept, block, Block RFQ and combo trades included (the frozen screen leaves out the first two; combo legs count as screen trades, as in research). The block-trade endpoints were not read: the method's own rows carry the block ids. Still open: whether the venue's history holds every trade it executed, and how recent its newest trade is. An empty page was accepted silently, hence the rule of section 2 | research's sanitized rule; completeness of the venue's history only by the acceptance run of section 6 |
| O3 | C1 to C4 for any route | the owner, with the vendor's written answer |
| O4 | The measured delay of the chosen route, and the count of late trades | the acceptance run |
| O5 | Cost | the owner; no quote was requested |

## Sources

Search summaries of public pages, read 2026-12-21. The pages themselves could not be opened from the build
session, so read them before relying on any line above. The links are for a browser; nothing in the engine
uses them.

* Deribit, Exchange Membership Terms (Deribit FZE):
  https://support.deribit.com/hc/en-us/articles/25944532191645-Deribit-Exchange-Membership-Terms-Deribit-FZE
* Deribit, Terms of Service (DRB Panama): https://statics.deribit.com/files/TermsofServiceDeribit.pdf
* Deribit, Restricted Jurisdictions:
  https://support.deribit.com/hc/en-us/articles/25944487427741-Restricted-Jurisdictions
* Deribit, partners and data providers: https://insights.deribit.com/partners/
* Deribit API reference as published by Coinbase, trades channel:
  https://docs.cdp.coinbase.com/api-reference/coinbase-deribit-app-api/websocket/trades/tradeskindcurrencyinterval
  and trade history by currency and time:
  https://docs.cdp.coinbase.com/api-reference/market-data/public-get_last_trades_by_currency_and_time.md
* Deribit's own API documentation (excerpts of 1 January 2027): https://docs.deribit.com/articles/json-rpc-overview ,
  https://docs.deribit.com/articles/connection-management-best-practices , https://docs.deribit.com/articles/rate-limits ,
  https://docs.deribit.com/articles/errors , https://docs.deribit.com/articles/notifications ,
  https://docs.deribit.com/subscriptions/trades/tradeskindcurrencyinterval ,
  https://docs.deribit.com/api-reference/market-data/public-get_last_trades_by_currency_and_time ,
  https://docs.deribit.com/api-reference/market-data/public-get_instruments ,
  https://docs.deribit.com/api-reference/session-management/public-set_heartbeat ; late Block RFQ prints:
  https://insights.deribit.com/exchange-updates/large-block-rfq-trades-delayed-data-publication/
* Coinbase and Deribit: https://www.theblock.co/post/366957/coinbase-completes-2-9-billion-cash-and-stock-acquisition-of-deribit ,
  https://cointelegraph.com/news/coinbase-deribit-us-crypto-options-perpetual-futures ,
  https://cryptobriefing.com/coinbase-launches-crypto-options-non-us-users/
* Coin Metrics, "Market Trades": https://docs.coinmetrics.io/market-data/market-data-overview/market-trades
* Amberdata, options WebSocket: https://docs.amberdata.io/real-time/market/websocket-market-options
* Kaiko, implied volatility methodology: https://www.kaiko.com/resources/methodologies-kaiko-implied-volatility
* Tardis.dev, Deribit data and FAQ: https://docs.tardis.dev/historical-data-details/deribit ,
  https://docs.tardis.dev/faq/general.md
