# The operational handoff compared with this engine

Task A of the owner's message of 21 December 2026. `OPS_HANDOFF.md` says how the package is opened and `MAPPING.md`
what the rule reads. Section numbers such as §3.2 refer to research's `OPERATIONS_HANDOFF.md`.

**Status.** The package's digest equals the line the owner supplied separately. It was imported with every numeral
masked. Five files were opened through the importer, with the blocks that name the period kept masked. Nothing in
the package was executed, imported, installed or loaded. No research system, recording or network was used.

**The documents alone cannot establish implementation equivalence.** They show whether research's collector and
this engine make the same choices, and for what the rule reads they mostly do. They cannot show:

1. **Real messages.** That this engine's live adapters treat real messages as research's did. None of them has met
   a real message. Research's recordings would show it, but they are sealed and are not used here.
2. **Rebuilt inputs.** That the two inputs this engine builds differently give the same numbers:
   * the newest spot minute, built from trades (L1);
   * the hourly ladder, read from books at each minute's end rather than from candles fetched a day later (L2).

   That is a measurement on fresh data after the release.
3. **Unchecked conventions.** Conventions that neither side checked against the venues:
   * each venue's taker sign;
   * how a published candle shows an empty side or a strike's first minute;
   * the exchange's own rounding of a settlement value.
4. **The host.** Anything about this engine's host: clock offset, latency, how often connections drop, and what a
   US address is served.

These are marked **U** below. They change nothing before the release. The existing gates keep BTC use blocked
until each is measured.

## 1. What was read

| | |
|---|---|
| Archive | `strategy-a-ops-v1.zip`, which arrived as `6dc030ac-strategy-a-ops-v1.zip`, 307,168 bytes |
| SHA-256, computed here | `8e36bafb21613abfe7b78426057f42ef1481ad32a8bdb75509dccb7fb0bd27d0` |
| The owner's separate line | The same value, typed by the owner on 21 December 2026 outside the pasted request. It was taken neither from the archive nor from the model package |
| Import record | `artifacts/HANDOFF_RECORD-8e36bafb21613abf.json`. 61 entries; the manifest lists every other entry with its hash and lists nothing absent. 60 written masked; 1 left in the archive (`templates/env.template`, not a document by its name); none left for a credential. 33 files name the period |
| Opened | Five files, each with its reason (`artifacts/HANDOFF_OPENED-8e36bafb21613abf.jsonl`). The blocks that name the period stay masked (section 9) |
| Same bytes as the model package | 20 files equal files of `strategy-a-v1`. Where this engine uses them, they run as part of the frozen code. For this comparison, their `strategy-a-v1` copies were not used to read any block that the masking hides here |
| Not done | Nothing executed, imported, installed or loaded. The package's tools and the collector's 66 tests were not run, because running them executes its code. None of research's systems was touched, and no network was used |

## 2. The marks

| Mark | Meaning |
|---|---|
| **V**, verified | The two do the same thing. The evidence is either the frozen code itself (unchanged, digest-verified, parity-run), or research's opened text read beside this engine's code and a test |
| **D**, divergent | This engine does something else. Each case has an ID in section 5, with what was done about it |
| **M**, masked | Research's text exists but is masked here, and stays masked |
| **U**, unavailable | Not in the package, or not knowable from any text. It needs a measurement after the release, or a third party |

"Verified" never means a venue behaves as both codes assume.

## 3. The priority areas

### P1. Spot trade signs: **V** for the code, **U** for the venues

* **Research** (§3.2, and `VENUES` in `feeds.py`, both open). The taker bought when:
  * Coinbase: `side == "sell"` (the field names the resting order);
  * Kraken: `side == "buy"`;
  * Bitstamp: `type == 0`.
* **This engine.** The frozen `replay/table.py: VenuePass` decides the sign, unchanged (digest-verified,
  parity-run). The subscription texts are research's own, less Coinbase's `ticker`, which the frozen pass ignores
  (`sources.subscriptions`).
* **U: whether each sign matches the venue.** Research: "No check of the sign against recorded trades and books is
  on record". Its parsing of every research day "shows that the shapes fit, not that the sign is right".
* **U: repeated trades.** The package does not say whether a venue repeats trades after a reconnection.
* **Nothing is changed.** The rule was developed with these signs and will be evaluated with them, so a port
  reproduces them.

### P2. Book freshness: **V** for the rule's test; connection handling D5 to D8

* **The rule's freshness test: V.** It is the frozen one (§3.2, "What the rule uses"). A venue counts only if its
  book was received on this connection within the last 5 s (`FRESH_MS = 5000`). This engine runs the same code.
* **Books after a reconnection: V.** Kalshi's numbering starts again on every connection, and a book is unknown
  until its next snapshot (§3.8). This engine forgets every book on a new connection (`HourlyQuotes.reconnected`)
  and ignores a change to a book it does not know (`live.BookMirror`).
* **Snapshots: V.** Every snapshot received replaces the book, as §3.8 advises.
* **Connection handling: D5 to D8.** These cover what happens after a gap (D5), keep-alive messages (D6), silence
  limits (D7) and the reconnection schedule (D8). None changes what the rule reads; they change how soon a source
  is back. Whatever the transport does, the pilot halts after 5 s of silence on any source
  (`live.PILOT_SILENCE_MS`). All four were brought in line with the collector on 22 December 2026 (§5), with the
  differences named there.
* **A fresh, confirmed empty side is not an unknown or stale book** (the owner's point). This is shown by
  `tests/test_pump.py::test_a_confirmed_empty_side_is_a_quote_and_a_book_never_seen_or_gone_stale_is_not`:
  * A snapshot with no YES bids is a known book. It gives bid 0.0000 and an ask from the NO side (0.6500),
    labelled "no bid". With both sides empty it gives 0.0000 and 1.0000, labelled "empty". A side emptied by
    changes stays known.
  * A change for a book never snapshotted on this connection gives no quote and no row.
  * After a numbering break, every book is unknown and gives no row until its own fresh snapshot (asked for on the
    same connection, D5, or the next connection's).
  * For orders, `BookMirror.asks` gives None for an unknown book, and an empty list for an empty side (nothing to
    buy).
  * A silent connection is never read as an empty book. The source becomes unhealthy: 5 s of silence halts the
    pilot, and the venue's own limit without market data ends the connection (D7).
* **U: research's candles.** What research's candles held for an empty side is unknown (P5).

### P3. BRTI boundaries: **V**; rounding and history **U**

* **The settlement window: V.**
  * Kalshi settles a market on the sixty values stamped in `[close − 60 s, close)`. The stream's own field covers
    `(close − 60 s, close]`. "The rule computes the average itself from the sixty stamp seconds" (§2.1, open;
    `STRATEGY.md` §4.2).
  * This engine runs the same frozen code (`KalshiPass._index`, `_state`). That includes falling back to the
    listed `floor_strike` when not all sixty values arrived.
  * It never reads the stream's own average: nothing in `src/` reads `windowed`, the 5 Hz channel or its columns.
* **The channels: V.** Research subscribes to the one-second and 5 Hz channels; this engine only to
  `cfbenchmarks_value`. "The rule reads the one-second channel only" (§2.1; `SETTINGS_NOTES.md`).
* **U:**
  * the exchange's rounding of the settlement value;
  * how often the feed's mean equals the listed strike (this needs fresh data);
  * index history: the stream is real-time only, and the REST route needs an entitlement that research never
    tried.
* **Receipt delay.** On research's host, an index value arrived 63 ms after its own stamp at the median (§2.1).

### P4. UTC clocks: **V**; this host **U**

* **The decision clock: V.** Both decide on the receipt clock: "a message received exactly at second T is known
  at T" (§3.6). The stamp is the monotonic clock plus one offset per run:
  * research stores both clocks with each message (§3.1; the frozen `replay/tape.py` and `replay/table.py`);
  * this engine uses `pump.SteadyClock`.

  All instants are UTC epoch times, and days are UTC days.
* **This engine's own additions:**
  * a second is decided 10 ms after it ends (`GRACE_MS`);
  * a message that arrives later is counted and never moved back;
  * a wall-clock step of more than 250 ms from the run's timeline halts (`MAX_STEP_MS`).
* **U: this host.** Research measured its host at −8 / +5 ms from the exchange, and 5 ms from the exchange's
  event to its receipt at the median (§3.6). Those figures describe research's host. This engine's host is measured
  on the server after the release. Research never measured anything about orders.

### P5. Ten-strike ladder, timing and units: selection and units **V**; input D9; equivalence **U**

* **What the rule reads: V** (§3.4; the frozen `e021/ladder.py`).
  * The event: the KXBTCD event closing at the next whole hour at or after the 15-minute market's close.
  * The strikes: the five listed strikes at or below the market's strike, and the five above.
  * The quotes: each strike's YES bid and ask at the close of the last whole minute. The ladder code works in
    cents.

  This engine uses the frozen selection. It hands the frozen code rows shaped like the exchange's candles
  (`yes_bid.close_dollars`, `yes_ask.close_dollars`, as dollar strings), and the frozen code converts them itself
  (`live.HourlyQuotes`).
* **Timing.** The rule reads the minute ending exactly at T when T falls on a minute (§3.4). This engine notes each
  strike's book at each minute's end on the receipt clock. It keeps 150 s of changes, so that a later comparison
  can say when the book showed what a candle shows (`HourlyQuotes.TRAIL_KEEP_S`).
* **The input: D9.** Research's input was public one-minute candles fetched a day or more later, and the collector
  does not record what the rule needs (§3.4: six strikes for fifteen minutes an hour). This engine reads books at
  each minute's end instead, as a replacement.
* **U: equivalence.** "What is unverified either way: that a book read at a minute's last instant equals the
  candle's closing bid and ask" (§3.4). It is measured after the release by the comparison with published candles
  (`ladder.Backcheck`).
* **U: the two conventions of `MAPPING.md` 4b.** The package adds nothing on either:
  * an empty side is written as bid 0.0000 and ask 1.0000. That is research's word (`STRATEGY.md` 4.4 and the first
    handoff's fixture), not the exchange's;
  * the treatment of a strike's first minute.
* **A completed comparison alone cannot qualify a materially divergent ladder** (the owner's point).
  * Before this change it could: the pilot's ladder evidence reported how many strikes matched, but did not block
    on differences.
  * Now (D1), `pilot_live.ladder_evidence` blocks in two cases, with `LADDER_DIFFERENCES_ACCEPTED = 0`:
    * any compared strike's minute-end quote differs from the published candle;
    * any strike in its first minute was given no row where the exchange published a quote.
  * How much difference to accept is the owner's decision, and raising it is a reviewed change.
  * Tests in `tests/test_pilot_live.py`: 16 differing strikes block; one in each market blocks; all strikes
    differ; first-minute rows; the setting at 16 and at 15.

### P6. Historical minute alignment: **V**; D2 and D3 fixed; D4 documented

* **Rows are found by counting: V.** The frozen `e018/struct.py` line 74 reads
  `last_min = (t // 60) - 1 - t0 // 60`, "row of the last candle that had closed by t". The wrapper's `chain.py`
  line 602 is the same, and §4.3 says the same.
* **A missing minute stays missing: V.**
  * Research: a minute without a trade has no candle, and nothing is filled in (`coinbase.py`, opened; §3.5). A
    missing minute is an empty row, never dropped and never filled (§4.3).
  * This engine stores no row for it, and hands the frozen clock a full grid with an empty row there
    (`MinuteStore.load`).
  * The frozen clock gives a trailing mean no value while the mean holds such a minute
    (`e018.clock.trailing_means`; §4.3, "An empty row costs seven days").
* **The candle request: D4.**
  * Research (`coinbase.py`): 290 candles a request; `end` set to the start of the last minute wanted; rows kept
    only for `start ≤ t < end`.
  * This engine: 299 candles a request; `end` set to the last second of the range.
* **Download tolerances never make a missing minute valid or fill it** (the owner's point).
  * The tolerance has two parts. A minute counts as one the venue has no candle for after two requests
    (`ABSENT_CONFIRMED`). A day may hold at most 60 such minutes (`ABSENT_DAY_MOST`).
  * It only decides whether a DAY counts as on hand in the history gate's count of days. It writes no row and makes
    no minute valid.
  * This is shown by
    `tests/test_backfill.py::test_the_tolerance_accounts_for_a_minute_without_a_candle_and_never_makes_it_one`:
    * no row is written;
    * the loader leaves the minute empty;
    * `coverage` says the seven-day window is not whole.
  * The pilot's history evidence now also blocks while such a minute lies in the seven days that the longest mean
    reads, and names the minute when the mean has a value again (D2).
  * A day with 61 such minutes is not on hand. A candle that arrives later replaces the note.

### P7. Options: trade fields, exclusions, receipt time. O1 **closed**, O2 **answered as far as the code shows**, access **U**

* **Fields: V** against the frozen loader's columns.
  * Research's reader keeps every field of a trade (`FIELDS` in `deribit.py`, opened), block and combo ids
    included.
  * This engine's normalizer `sources.deribit_trade_row` gives the columns the frozen loader reads: timestamp, iv,
    index price, amount, strike, call or put, direction, expiry, block trade id and block RFQ id. The block ids
    are passed through.
* **O1, closed.**
  * An option's expiry is 08:00 UTC of the day in its name. The name matches
    `^BTC-(\d{1,2})([A-Z]{3})(\d{2})-(\d+)-([CP])$` (`deribit.py`, opened).
  * The normalizer now uses the same pattern and hour, and refuses any other name (D10; tests in
    `tests/test_strategy_a.py`).
* **O2, answered as far as the code shows.**
  * The request: `history.deribit.com` `/api/v2/public/get_last_trades_by_currency_and_time`, with currency BTC,
    kind option, inclusive millisecond bounds, 1,000 trades a page, ascending.
  * Reading: a window that answered `has_more` was halved. Repeats were removed by `trade_id`. Trades were sorted
    by time, sequence and id, and every trade returned was kept. An empty page was accepted silently.
  * Not read: the block-trade endpoints.
  * **M:** how a day is cut into windows sits in a masked block (`day()`), so whether consecutive windows meet
    exactly is not shown. *Answered on 22 December 2026 (S2, sanitized):* the next window begins at b + 1, so they
    meet exactly. The whole rule is in `OPTIONS_ADAPTER_SPEC.md` §5a, checked on a made-up history only. The masked
    block stays masked.
  * **U:** whether the venue's history is complete, and how recent it is.
  * Exclusions are the frozen code's own, applied after reading.
* **Receipt time.**
  * Research had none: it read the history after the fact.
  * At a five-minute grid point g, the frozen fit uses trades stamped at or before g − 60 s. This engine also
    requires each trade to have been received by g, and counts late trades (`OPTIONS_ADAPTER_SPEC.md` §2).
  * The two agree whenever trades arrive within 60 s. That distribution is measured after the release.
* **An empty answer is not "no trades".**
  * The specification treats an empty answer covering an hour or more as unavailable.
  * The owner's Ohio REST test (HTTP 200, no trades, a sample from 1 December 2026) shows only that a host
    answered. It says nothing about coverage, about service to a US address, or about permission.
  * Without sending another request, these are worth checking in the request that was sent, because each could
    also give an empty 200:
    * the host (`history.deribit.com` or the main API host);
    * seconds or milliseconds in the bounds;
    * `kind`.
  * Live access, coverage and permission remain unconfirmed. The frozen strategy stays blocked from live use until
    the options input is resolved.

## 4. The open points of `OPS_HANDOFF.md` §3, answered

| ID | What the package shows | Mark |
|---|---|---|
| H1 | Kalshi carries `orderbook_delta`, `trade`, `ticker` and both index channels on one connection. Markets are added by repeating `subscribe` with `market_tickers`, before they open (§3.3). The rule reads neither `ticker` nor the 5 Hz channel. No entitlement was asked for: "the index channel answered an ordinary read-only key" (§2.3) | V. Whether it answers this engine's key: U |
| H2 | Research's ladder came from candles fetched a day or more later. The collector's third connection is not what the rule needs (§3.4) | D9; the conventions U |
| H3 | The same texts as this engine, less Coinbase `ticker`. Kraken and Bitstamp keep-alive messages every 30 s; Bitstamp's `bts:request_reconnect` is honoured (§3.1, §3.2) | V for the texts; D6 |
| H4 | Two local clocks are stored with every message, and receipt decides. Offsets of −8 / +5 ms on research's host (§3.1, §3.6) | V; this host U |
| H5 | A connection that lived over 60 s is replaced at once; one that failed sooner is retried with a doubling wait to 30 s, with jitter. Silence limits are 15, 20 and 30 s, and 20 s for Kalshi (§3.1, §3.2, `live.toml`) | D7, D8 |
| H6 | Kalshi: whole books are asked for in place after a gap (`get_snapshot`, `snapshot_every_s = 0`). Kraken's checksum is recorded and not verified. Research's counters show no gap on any feed (§3.3, §3.8) | D5. Kraken's checksum: the same (verified by neither) |
| H7 | The listing every 15 s, with `limit=100`, `min_close_ts = now − 600` and `max_close_ts = now + 3600`: "Both bounds matter: the listing is sorted latest first and capped" (§3.3) | D11, fixed |
| H8 | The same signs; no check against the venues is on record (§3.2) | V; U |
| H9 | `[close − 60 s, close)`, computed by the rule itself (§2.1) | V; rounding U |
| H10 | The collector stores each message as received, with whitespace inside a message turned into spaces, and the frozen passes read that (§3.1, §3.7). Nothing reorders, removes repeats or filters before them | V: this engine hands the text as received |
| H11 | 290 candles a request, with `end` the start of the last minute wanted. Candles were revised by about a dollar between fetches. No minute was missing in 623,520 (§3.5, §4.3, `coinbase.py`) | D4. Revisions are counted (`MinuteStore.notes`) |
| H12 | O1 closed and O2 answered (P7). Deribit was read as history only, and nothing is collected live (§0, §1) | P7 |
| H13 | Kalshi's Developer Agreement v1.1 limits API use to "facilitating a members own trading". Nothing research read covers the relayed index. The Coinbase and Kraken terms were seen as excerpts, and Bitstamp's were not read. Deribit lists the US as restricted (§0, §2.4) | U. This repository's drafts agree with this summary; none was sent |

## 5. Discrepancies, and what was done

| ID | Area | Research | This engine (before) | Effect | Done |
|---|---|---|---|---|---|
| D1 | Ladder evidence | Had no live ladder | A completed comparison with published candles did not block on differing quotes | A divergent ladder could pass the pilot's gate | **Fixed.** Any difference blocks; `LADDER_DIFFERENCES_ACCEPTED = 0`, provisional, the owner's to set |
| D2 | History gate | "An empty row costs seven days" (§4.3) | Counted whole days, and could pass with a minute without a candle inside the last seven days | The pilot could arm while the seven-day mean has no value | **Fixed.** The gate blocks and names when the mean returns (`backfill.history_evidence`, `MinuteStore.absent_in_the_longest_window`) |
| D3 | Status label | | `seven_day_mean_whole_again_at` was one minute early | A label only | **Fixed** (`clock_study.py`) |
| D4 | Candle request | 290 a request; `end` is the start of the last minute wanted (`coinbase.py`) | 299 a request; `end` is the last second of the range | The same candles if the venue reads `end` the way research's code assumes. A refusal of a non-minute `end` would be loud, not silent | **Documented** (`live.candle_fetch`). Not demonstrated: no request may be sent |
| D5 | Gap in Kalshi's numbering | Asks for whole books on the same connection (`get_snapshot`), and advises keeping that (`SETTINGS_NOTES.md`) | Ends the connection; the new one subscribes afresh and gets snapshots | A few seconds more without that book. The pilot halts on any gap either way | **Fixed** (22 December 2026). Every book of the connection is forgotten at once (`live.BookMirror`, `pump.LadderFeed`), and `get_snapshot` names every open market of the book subscription that the 5 pm policy allows (`roll.Subscriber`). Bounded where research was not: the connection ends if the books have not all come within 10 s, on a refused request, or after 3 requests on one connection. Health returns only with every book in doubt. The pilot stays stopped |
| D6 | Keep-alive | Kraken `{"method":"ping"}` and Bitstamp `{"event":"bts:heartbeat"}` every 30 s; protocol pings every 20 s; Bitstamp's `bts:request_reconnect` drops the connection at once | Answers pings but sends none; does not act on `bts:request_reconnect` | A quiet connection might be closed by the venue. A requested reconnection waits until the venue closes the connection | **Fixed** (22 December 2026). The same texts, byte for byte, every 30 s (`sources.KEEPALIVE`); a protocol ping every 20 s, and the connection ends if its pong has not come within 20 s; `bts:request_reconnect` in a message's first 300 characters ends the connection at once (`pump.Reader`) |
| D7 | Silence limits | Closes after 15 s (Coinbase), 20 s (Kraken, Kalshi) or 30 s (Bitstamp) | 30 s without a byte, for every connection. The pilot halts at 5 s, and the frozen test needs a book in the last 5 s | A source can be unhealthy for up to 30 s before a reconnection starts | **Fixed** (22 December 2026), with the research thresholds: 15 s Coinbase, 20 s Kraken, 30 s Bitstamp, 20 s Kalshi. **Stricter than research, for the owner's review:** research's watch counted every message, so a heartbeat or a pong kept its connection open; here only market data counts (`sources.is_data`, the same message types the frozen per-second pass reads), in the connection runner and in the hub's own silence rule. The hourly ladder's connection has none (a quiet book is not staleness). The pilot's 5 s halt is unchanged |
| D8 | Reconnection | At once after a connection that lived over 60 s; otherwise doubling to 30 s, jittered ×0.7 to 1.3 | 0.5 s, doubling to 60 s, no jitter. A connection that lasted 30 s resets the count; gives up after 30 failures | Slower recovery, and no jitter | **Fixed** (22 December 2026): research's schedule. Kept from before: the bound of 30 attempts in a row (about 13 minutes), after which the source stops and a person decides; research retried forever |
| D9 | Ladder input | Candles fetched a day or more later | Books at each minute's end | A replacement; equivalence is U | Measured after the release (the D1 gate) |
| D10 | Option names | The `_OPTION` pattern, expiry at 08:00 UTC | A looser parser | A malformed name could have been accepted | **Fixed** (`sources.deribit_trade_row`) |
| D11 | 15-minute listing | `limit=100`, `min_close_ts = now − 600`, `max_close_ts = now + 3600`: "Both bounds matter" | `min_close_ts = now − 900`, `limit=200`, no upper bound, one page | Markets far ahead could fill the page and push out the open one | **Fixed.** `max_close_ts = now + 3600` was added (`roll.Series.query`). An upper bound inside the protected window is now refused, never moved: moving it to the window's end would widen the request across the window (`live.listing_fetch`) |
| D12 | Warm-up start | Backfill 63 days at once: "The first decision can follow within the hour" (§4.4) | Stores nothing of 7 to 29 December, ever | The seven-day mean waits until 6 January 2027, and the full history until 4 March 2027 (section 6) | The owner's restriction; **unchanged**. A warm-up exception for fresh Coinbase candles was proposed on 22 December 2026 and is built **disabled, not adopted** (`docs/WARMUP_EXCEPTION.md`) |
| D13 | Ladder subscriptions | One subscription per market, "so one refusal does not cost the rest" (§3.8) | One `subscribe` per channel naming every strike, with the names taken from the listing | One refused name could cost every strike of that command. The ladder then becomes unhealthy; nothing wrong is read | **Fixed** (22 December 2026), on both Kalshi connections, keeping one `orderbook_delta` subscription per connection: a refused command of several markets is asked again market by market, one command at a time, and only a market refused alone counts. It keeps the feed unhealthy while it is wanted; the books already held are kept (`roll.Subscriber`, `pump.LadderFeed`). An error that answers none of the subscriber's commands still marks the whole connection |

## 6. Warm-up after the release: exact UTC times

### The pads

* **The guarded interval.** The reserved days are 8 to 28 December 2026. This engine refuses every instant in
  `[2026-12-07T00:00Z, 2026-12-30T00:00Z)` (`guards.PROTECTED_START_MS`, `PROTECTED_END_MS`). One day is added on
  each side "so no timezone interpretation can leak the window".
* **Why a day on each side.** A reserved local day reaches from UTC−12 to UTC+14:
  * 8 December 00:00 at UTC+14 is 7 December 10:00Z;
  * 28 December 23:59 at UTC−12 is 29 December 11:59Z.

  Whole UTC days cover both.
* **The acknowledgment.** The owner's acknowledgment of the release cannot be recorded before
  `2026-12-30T00:00Z` (`EARLIEST_ACK_MS`), and a date alone enables nothing.

### The frozen clock's arithmetic

This follows `MAPPING.md` 4a and `store.py`.

* **The last closed minute.** At decision second t, the last closed minute is L = ⌊t / 60⌋ · 60 − 60.
* **The seven-day mean.** It reads the closes of the minutes L − 10,080 min … L: 10,080 returns, the first of which
  needs the close before it.
* **The seasonal factor.** Each day's factor comes from the 56 UTC days before it. It is 1 when fewer than seven
  of those days are held.
* **What a decision reads.** So a decision reads the 63 whole UTC days before its own day, plus the last minute of
  the day before those.

### The three times

| | Exact UTC | Arithmetic | Required preceding minute |
|---|---|---|---|
| Earliest valid seven-day input | Decision second **2027-01-06T00:01:00Z** | L − 10,080 min ≥ 2026-12-30T00:00Z ⇒ L ≥ 2027-01-06T00:00Z ⇒ t ≥ 2027-01-06T00:01:00Z. The returns are those of the minutes 2026-12-30T00:01 … 2027-01-06T00:00 | **2026-12-30T00:00Z**, the first minute this engine may hold. At 2027-01-06T00:00:59Z the mean would need 2026-12-29T23:59Z, which is never stored |
| Earliest full-history calculation | **2027-03-04T00:00:00Z**, the first second of that day | The 63 days before day D, and the minute before them, must lie at or after 2026-12-30T00:00Z. So D − 63 days − 1 min ≥ 2026-12-30T00:00Z ⇒ D ≥ 2027-03-03T00:01Z. Days are whole, so D = 4 March. (31 December + 63 days: +31 → 31 January, +28 → 28 February, +4 → 4 March.) At 2027-03-03T23:59:59Z the window's oldest day would be 24 February, whose 56 days begin on 30 December | **2026-12-30T23:59Z**. On 3 March the preceding minute would be 2026-12-29T23:59Z, which is in the pad |
| First full UTC day of that history | **2026-12-31** (00:00Z to 23:59Z). The history runs from 2026-12-31 to 2027-03-03 | The first day whose every minute and every return can be held. 2026-12-30 can be held whole as closes, but its first return needs 2026-12-29T23:59Z | 2026-12-30T23:59Z |

The engine computes these itself, and
`tests/test_backfill.py::test_the_three_warm_up_dates_reported_to_the_owner_are_the_store_s_own` pins them on
made-up candles:

* the seven-day window is not whole at 00:00:59 on 6 January, and is whole at 00:01:00;
* `complete_possible_from` is 2027-03-04 from 6 January to the last second of 3 March;
* on 4 March the history is complete, from 2026-12-31 to 2027-03-03, with the minute before it on hand.

Between the two dates, the frozen clock has a seven-day mean, and its seasonal profile rests on fewer days than
research's. Until seven held days precede a day, that day's factor is 1, which is the frozen code's rule for a short
record. The pilot's history gate waits for 4 March 2027. A shadow run may start earlier and reports how many days its
profile rests on.

### What may be fetched after the release (assumptions)

* **When, and how.** Only after the acknowledgment is recorded, which cannot happen before 2026-12-30T00:00Z.
  Only through `kt backfill`, which needs:
  * its own preview, phrase and single-use authorization;
  * the mode enabled in the configuration;
  * the owner's statement on the venue's data terms.

  It never runs offline.
* **What.** Only fresh public candles from Coinbase Exchange's history, asked for by this engine. Never a research
  recording, file or copy.
* **Which minutes.** Only minutes outside `[2026-12-07T00:00Z, 2026-12-30T00:00Z)`, within the 64 days before the
  run's day, and at least an hour old. A minute of the pads is never asked for, and one that arrives anyway is
  dropped.
* **Minutes before 7 December.** After the release the engine may also fetch these: on 30 December, back to
  27 October. They do not shorten the wait, because the hole stays inside every seven-day window until
  2027-01-06T00:01Z, and inside the 63-day history until 4 March 2027. Before then they can enter seasonal
  profiles, which the frozen code allows for a short record.
* **Revisions.** Candles change after the fact: research saw about a dollar between two fetches. Exact agreement
  with research's copy cannot be had, and the engine counts revisions.

### Two distinct restrictions, neither lifted

* **Research's seal** covers what research's collector recorded from a date on (masked here), "until the owner
  releases it" (§6). It binds research sessions and the collector's recordings: it is about who may read research's
  files.
* **This engine's restriction** is the owner's instruction for this repository: no data dated 8 to 28 December 2026
  may enter it, ever, whatever its source. The guard pads it to 7 to 29 December. It applies to a fresh public
  download as much as to anything of research's.
* **Neither lifts the other.**
  * The read on 30 December does not open the window for this engine.
  * Lifting the engine's date guard would give no access to research's recordings.
  * Research's handoff assumes the minute record can be backfilled for all 63 days at once (§4.2, §4.4). That route
    includes reserved days, so it is closed here (D12).
* **The proposed warm-up exception (22 December 2026).** The owner proposed one exception: fresh Coinbase Exchange
  BTC-USD one-minute candles, fetched after the official read, to initialize one forward start. It is built and
  tested **disabled**: `modes/warmup.py` reads `ADOPTED = False`, and the dates above stand. Adopting it is a
  reviewed one-line change plus the owner's release, two statements, a single-use approval for one forward start
  and the separate backfill authorization. It would not lift research's seal. See `docs/WARMUP_EXCEPTION.md`,
  including the instruction ("Keep all December 8–28 data out of this repo permanently") that adoption must weigh.

## 7. Task B: what the package shows about keys

* **The same signature and key-list shape.** `kalshi/signing.py` was read as its masked copy (words only):
  * Research signs `timestamp_ms + METHOD + path`, without the query, either with Ed25519 directly or with RSA-PSS,
    SHA-256 and a digest-length salt. That is what `kalshi_client` does.
  * Its read-only check reads `GET /api_keys` as `{"api_keys": [{"api_key_id", "scopes"}]}`, the shape `keyscope`
    reads. It says that a key made without scopes holds `read` and `write`.
  * That code has met the real API daily on research's host. This engine's scope check has not met it yet.
* **Two differences, both stricter here.** Research takes the key from the environment; this engine takes it from a
  file only. Research accepts any `read::` child; this engine accepts only the documented ones.
* **Separate keys.** §2.2: "A trading engine's order key will fail that check, by design… Give the market-data
  connections their own read-only key and leave the check in." This engine does exactly that. It has a data key
  (read only) and an execution key (exactly `read` and `write::trade`), each checked against the exchange's own
  report (`docs/EXECUTION_KEY.md`).
* **Not demonstrated, by research or here** (§2.3): "a second key in use beside the collector's on the same member
  account, and whether request allowances are counted by key or by member".

## 8. Provisional settings, unchanged by this comparison

| Setting | Value | Where |
|---|---|---|
| Largest decision lag | 300 ms | `live.safeguards`, `pilot_run`, `series` |
| Healthy shadow markets before the pilot | 8 (the last within the hour) | `pilot_live.HEALTHY_MARKETS`, `HEALTHY_WITHIN_S` |
| Ladder differences accepted | 0 | `pilot_live.LADDER_DIFFERENCES_ACCEPTED` (new) |
| Minutes without a candle accepted in a day | 60 | `store.ABSENT_DAY_MOST` |
| (a) What shows a connection is current | market data only: pings, pongs, heartbeats and command answers never do | `sources.is_data`, `sources.KEEPALIVE` |
| (b) Fresh books after a break | all within 10 s, at most 3 requests on one connection | `roll.RESNAP_WITHIN_MS`, `roll.MAX_RESNAPS` |
| (c) Failure cutoff | 30 attempts in a row (about 13 minutes), then a person decides | `pump.MAX_FAILURES` |
| (d) Refused ticker additions | asked again one market at a time; only a market refused alone counts | `roll.Subscriber` |

None of these is part of the rule, and none changes the registered evaluation. Each is the owner's to set, and
raising one is a reviewed change.

**(a) to (d), the owner's decision of 22 December 2026: kept provisionally.** Each is **unverified on real
feeds**: only scripted connections in tests have met them (`sources.PROVISIONAL_CONNECTION_LIMITS`). Two consequences
are tested (`tests/test_connections.py`):

* **A required ticker that is unavailable blocks the decisions that depend on it.** A 15-minute market or an hourly
  strike refused alone is not asked for again on that connection. While it is wanted, the feed is unhealthy and every
  decision that reads it is blocked. The hourly ladder has no row for a strike without a known book, never an empty
  one. A read of the rule's window that misses one has the reason "refused by the exchange on this connection", and
  the order decided on it is blocked by the ladder safeguard. The health check covers more than the dependent
  decisions: one refused wanted market on a Kalshi connection blocks every decision of the strategy process while it
  is wanted. That is stricter than required, and it is the owner's to narrow, if ever.
* **Recovery covers every affected permitted market, and never a protected event.** After a break, the request for
  fresh books names every open, confirmed market of the connection that the 5 pm policy allows. When that fails, the
  new connection names only markets the policy allows, and so does a second break on it. No command, on any path,
  names a protected or excluded market.

## 9. File by file

¹ names the period in at least one line (`period_lines` in the import record). "Same bytes as `strategy-a-v1`"
means the bytes equal a file of the approved model package.

| # | Path | What it is | Read here as | Bearing on this engine |
|---|---|---|---|---|
| 1 | `LIMITATIONS.md` ¹ | research's checks, what it did not run, its gaps | Masked copy, words read | Source of most **U** items: what research could not check either |
| 2 | `MANIFEST.json` ¹ | every other file's SHA-256, size and provenance | Checked by the importer, every hash; JSON stays wholly masked | Integrity only |
| 3 | `OPERATIONS_HANDOFF.md` ¹ | the answers: Deribit, BRTI, the venue streams and the ladder, warm-up | **Opened**: 179 of 519 lines kept masked | Compared section by section: §3 (P1 to P7), §4 (H1 to H13), §6 |
| 4 | `README.md` ¹ | the file table, provenance, the package's own commands | Masked copy, words read | Roles in this table. Its commands were not run |
| 5 | `env/requirements-ops.txt` | pinned environment for the collector's tests | Masked, not opened | N/A: nothing of the package is installed |
| 6 | `source/Dockerfile` | the collector image's recipe | Masked, not opened | N/A |
| 7 | `source/config/live.toml` ¹ | the collector's settings as deployed | **Opened**: 35 of 64 lines kept masked (the hourly-threshold and recorder blocks) | P2: silence timers (D7), gap snapshots (D5), listing cadence |
| 8 | `source/docs/COLLECTOR_EXTRA_PATCH.md` ¹ | history of the hourly-threshold connection | Masked, not opened | Not needed: §3.4 restates what matters; that stream's recordings are reserved |
| 9 | `source/docs/DATA_USE.md` ¹ | research's data-use decisions and the terms it read | Masked, not opened | H13: §0 and §2.4 (open) summarize it, and this repository's drafts agree with that summary |
| 10 | `source/docs/E017_LATENCY_AUDIT.md` ¹ | latency measured on research's host | Masked, not opened | P4: §3.6 (open) gives the figures; they describe research's host, not this one |
| 11 | `source/docs/E018_SOURCES.md` ¹ | research's notes on the history sources | Masked, not opened | P7: §1 (open) restates what matters |
| 12 | `source/docs/INQUIRIES.md` | research's drafted question to Kalshi | Masked, not opened | H13: can be opened if you want it compared with `KALSHI_SUPPORT_QUESTION.md` |
| 13 | `source/docs/SOURCES.md` ¹ | research's notes on every source | Masked, not opened | Not needed: the documentation it cites is history |
| 14 | `source/pyproject.toml` | the research package's dependencies | Same bytes as `strategy-a-v1` (reviewed at the model import) | N/A |
| 15 | `source/src/kalshi_research/__init__.py` | package file | Same bytes as `strategy-a-v1` (reviewed at the model import) | N/A |
| 16 | `source/src/kalshi_research/coinbase.py` | Coinbase's public REST: one-minute candles and trades | **Opened**: nothing kept masked | P6: the candle request (D4), no fill of a minute without a candle |
| 17 | `source/src/kalshi_research/config.py` | what the modules import | Masked, not opened | N/A |
| 18 | `source/src/kalshi_research/e014/__init__.py` ¹ | package file | Same bytes as `strategy-a-v1` (reviewed at the model import) | N/A |
| 19 | `source/src/kalshi_research/e014/dates.py` ¹ | research's date lock | Same bytes as `strategy-a-v1` (reviewed at the model import) | N/A: a research safeguard; this engine has its own guard |
| 20 | `source/src/kalshi_research/e016/__init__.py` ¹ | package file | Same bytes as `strategy-a-v1` (reviewed at the model import) | N/A |
| 21 | `source/src/kalshi_research/e016/pull.py` ¹ | Kalshi listing, trades and candles after the fact (research's ladder source) | Same bytes as `strategy-a-v1` (reviewed at the model import) | P5: research's ladder candles were fetched a day or more later |
| 22 | `source/src/kalshi_research/e017/__init__.py` ¹ | package file | Same bytes as `strategy-a-v1` (reviewed at the model import) | N/A |
| 23 | `source/src/kalshi_research/e017/pull_hourly.py` ¹ | the minute-candle backfill (date-locked) | Masked, not opened | P6: §4.3 (open) and the call it makes (`coinbase.py`, open) cover it |
| 24 | `source/src/kalshi_research/e018/__init__.py` ¹ | package file | Same bytes as `strategy-a-v1` (reviewed at the model import) | N/A |
| 25 | `source/src/kalshi_research/e018/dates.py` ¹ | research's date lock | Same bytes as `strategy-a-v1` (reviewed at the model import) | N/A |
| 26 | `source/src/kalshi_research/e018/deribit.py` ¹ | the Deribit history reader | **Opened**: 68 of 301 lines kept masked (module header, the request guard with its date lock, the whole-day reader `day()`) | P7: O1 closed (D10), O2 answered as far as the code shows |
| 27 | `source/src/kalshi_research/e018/tardis.py` ¹ | Tardis sample reader (never succeeded) | Masked, not opened | N/A |
| 28 | `source/src/kalshi_research/kalshi/__init__.py` | package file | Same bytes as `strategy-a-v1` (reviewed at the model import) | N/A |
| 29 | `source/src/kalshi_research/kalshi/allowlist.py` | research's allowlist of read operations | Same bytes as `strategy-a-v1` (reviewed at the model import) | N/A: this engine has its own |
| 30 | `source/src/kalshi_research/kalshi/client.py` | research's read-only REST client (`strategy-a-v1` had a stand-in) | Masked, not opened | D11: the listing request is stated in §3.3 (open) |
| 31 | `source/src/kalshi_research/kalshi/signing.py` | request signing and the read-only key check | Masked copy, words read (only numerals hidden) | Task B: same signature and same `GET /api_keys` shape as this engine (section 7) |
| 32 | `source/src/kalshi_research/live/__init__.py` | package file | Same bytes as `strategy-a-v1` (reviewed at the model import) | N/A |
| 33 | `source/src/kalshi_research/live/archive.py` ¹ | seals recorded files | Same bytes as `strategy-a-v1` (reviewed at the model import) | N/A: this engine records no market data files |
| 34 | `source/src/kalshi_research/live/backup.py` | the collector's off-host copy | Masked, not opened | N/A |
| 35 | `source/src/kalshi_research/live/dataset.py` | research's reader of recorded files | Masked, not opened | N/A |
| 36 | `source/src/kalshi_research/live/extra.py` ¹ | the hourly-threshold connection | Masked, not opened | P5: §3.4 (open): not a drop-in (D9); its per-market subscription, D13 |
| 37 | `source/src/kalshi_research/live/feeds.py` ¹ | the connection manager and the venue table | Same bytes as `strategy-a-v1` (reviewed at the model import); also **opened**: 8 of 600 lines kept masked (the reconnect pause, whose schedule §3.1 states) | P1 (`VENUES`), P2, D5 to D8 |
| 38 | `source/src/kalshi_research/live/httpd.py` ¹ | the collector's status page | Masked, not opened | N/A |
| 39 | `source/src/kalshi_research/live/keys.py` | the host-made Ed25519 key | Masked, not opened | Task B: §2.2 (open) describes it; this engine's helper also makes Ed25519 keys on the host |
| 40 | `source/src/kalshi_research/live/recorder.py` ¹ | append-only recording | Same bytes as `strategy-a-v1` (reviewed at the model import) | N/A |
| 41 | `source/src/kalshi_research/live/remote.py` | research's reader of recorded files | Masked, not opened | N/A |
| 42 | `source/src/kalshi_research/live/run.py` | the collector's wiring | Masked, not opened | Not needed: §3.3 (open) states the listing poll |
| 43 | `source/src/kalshi_research/replay/__init__.py` | package file | Same bytes as `strategy-a-v1` (reviewed at the model import) | N/A |
| 44 | `source/src/kalshi_research/replay/audit.py` | compares rebuilt books with whole ones | Masked, not opened | N/A: no recording is read here |
| 45 | `source/src/kalshi_research/replay/check.py` | reads a recorded day and counts gaps | Masked, not opened | N/A |
| 46 | `source/src/kalshi_research/replay/kalshi.py` ¹ | the book rebuild of the frozen passes | Same bytes as `strategy-a-v1` (reviewed at the model import) | P2, P3: through the frozen code |
| 47 | `source/src/kalshi_research/replay/tape.py` | the replay clock | Same bytes as `strategy-a-v1` (reviewed at the model import) | P4: through the frozen code |
| 48 | `source/src/kalshi_research/replay/venues.py` | venue readers of recorded days | Masked, not opened | P1: the rule runs the frozen `replay/table.py: VenuePass`; §3.2 (open) states the signs |
| 49 | `source/tests/test_e018_sources.py` ¹ | tests of the history readers | Masked, not run | N/A |
| 50 | `source/tests/test_live.py` ¹ | the collector's tests (one line changed by research) | Masked, not run | N/A |
| 51 | `source/tests/test_live_extra.py` ¹ | the hourly-threshold connection's tests | Masked, not run | N/A |
| 52 | `source/uv.lock` | the research lock file | Same bytes as `strategy-a-v1` (reviewed at the model import) | N/A |
| 53 | `templates/SETTINGS_NOTES.md` ¹ | what a trading engine would change in the settings | Masked copy, words read | D5: it advises keeping the snapshot request after a gap |
| 54 | `templates/env.template` | the names of the secret settings, no values | **Left in the archive** (not a document by its name) | N/A: this engine has its own configuration |
| 55 | `templates/render.template.yaml` ¹ | a host blueprint for research's hosting provider | Masked, not opened | N/A: this engine's host is Lightsail |
| 56 | `tools/leak_scan.py` ¹ | the package's leak scan | Masked, not run | N/A |
| 57 | `tools/research_side/build_ops.py` ¹ | rebuilds the package on the research side | Masked, not run | N/A |
| 58 | `tools/research_side/payload_allowlist.txt` | the package's allowlists | Masked, not opened | N/A |
| 59 | `tools/research_side/source_allowlist.txt` | the package's allowlists | Masked, not opened | N/A |
| 60 | `tools/run_tests.py` | runs the collector's tests | Masked, not run | N/A |
| 61 | `tools/verify_manifest.py` | the manifest check | Same bytes as `strategy-a-v1` (reviewed at the model import); not run (the importer checks the manifest itself) | N/A |

## 10. What only the owner can supply or decide

1. **S1: Strategy B's reserved days, and what this engine may watch on them** (a sanitized, development-only
   specification).
   * **What the package says.** It masks the days ("Strategy B's evaluation days are ####-##-## to ####-##-##").
     It says that a trading engine running after December "will see live Bitcoin markets, the hourly-threshold
     books among them, on days still reserved for Strategy B's evaluation". It says that no decision on record says
     what such an engine may watch, and that it should at least not compute Strategy B's orders or results
     (§6, item 4).
   * **Where this engine stands.** It never computes Strategy B. But its ladder follows hourly KXBTCD events, one of
     which closes at 5 pm New York, and its shadow and pilot records keep their quotes. Today it has no guard for
     those days: its only date guard is the protected window.
   * **What is needed, without the research record behind it:**
     * the first and last reserved UTC day, or "none after 30 December";
     * the owner's rule for those days. For example: (a) no BTC shadow or pilot on them; (b) run, but record nothing
       of the 5 pm event's books; (c) run normally.
   * **Until then,** a release acknowledgment should not be taken as enough for a BTC run on those days. Nothing BTC
     can run before 30 December in any case.
   * **Answered on 22 December 2026 (option 4A).** Research supplied a sanitized rule, and the guard is now in code:
     see `docs/FIVE_PM_EXCLUSION.md`. The block is [2026-12-16, 2027-03-10) UTC. The protected event is the KXBTCD
     event closing at 17:00 New York (22:00 UTC) on each close date from 16 December to 9 March. Strategy A's
     markets closing 21:15 to 22:00 UTC on those days are excluded whole.
2. **S2 (optional): how research's Deribit day reader steps from one window to the next.** These are two numerals
   in the masked `day()`. They are needed only to close O2 beyond "as far as the code shows". They do not affect
   this engine, which has no Deribit reader.
   * **Answered on 22 December 2026.** The sanitized rule is written into `docs/OPTIONS_ADAPTER_SPEC.md` and
     checked by synthetic tests only. No Deribit request is made, and no adapter is enabled.
3. **Decisions:**
   * **The ladder tolerance (D1).** Keep it at 0, or set a number after the first comparisons.
   * **Connection handling (D5 to D8, D13).** Align it with the collector before the first observe run, or keep it
     as it is. The recommendation is D6 (keep-alive messages and Bitstamp's reconnect request) and D5 (whole books
     after a gap). This is offline engineering that can be done once the owner says so.
   * **The warm-up (D12).** With the owner's restriction in force, the pilot's history gate cannot open before
     2027-03-04, while a shadow run can start after the release on a shorter profile. Confirm that this is
     acceptable. Nothing here changes without the owner's decision. *22 December 2026:* the owner proposed the
     Coinbase warm-up exception; it is built disabled and not adopted (`docs/WARMUP_EXCEPTION.md`).
   * **Options.** The frozen strategy stays blocked from live use until the options input is resolved. The Ohio
     result does not change that.

### The owner's decisions of 21 December 2026, recorded only

Recorded for the later BTC work. **Nothing in the code changed for them in this round**, and no release is authorized.

* **Settings kept.** Zero ladder discrepancies stays the initial pilot requirement (D1). The preliminary 300 ms and
  eight-market settings stay. So do the seven-day completeness check and the 63-day pilot requirement, and the date
  exclusions and their buffers (§6). Under those assumptions 4 March 2027 is the earliest full calculation.
* **S1 and S2** have been requested separately. Until S1 is resolved, the 5 pm overlap is **blocked before any
  affected subscription or data use**: advance listing, recording and later comparison included. No automatic
  realized-only substitution. No masked content is opened. *Superseded on 22 December 2026:* S1 was answered
  (option 4A) and its guard is now in code before any BTC observation (`docs/FIVE_PM_EXCLUSION.md`). S2 was
  answered and closed in the specification.
* **Before the first observe run, D5 to D8 and D13** must be addressed, in a separate change (*done on 22 December
  2026, in a commit of its own; see the D5 to D8 and D13 rows of §5*):
  * invalidation on sequence gaps;
  * explicit snapshot recovery, with a bounded reconnect fallback;
  * venue-specific keep-alives, and Bitstamp's reconnect request handled;
  * silence thresholds consistent with research;
  * bounded, jittered backoff;
  * for D13, Kalshi's single `orderbook_delta` subscription per connection kept, with a failure to add a ticker
    isolated.

  A missing strike is never treated as an empty book.
* **Coinbase.** The owner reports permission. The scope of that reply is kept apart from the project's own date
  restrictions, which it does not lift. No new data use follows from it in this round.
