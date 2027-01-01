# Strategy A mapping: input → reference symbol → live adapter → parity → readiness

Source: the private handoff `strategy-a-v1.zip` (outer SHA-256 `43df7dbe…1d60`, registration E-021 reg. 2,
policy "E-021 policy 1", config digest `90beda90…b4c5`, model digest `c5b11b38…fb29`, fitted through
2026-11-28). The handoff itself stays under `artifacts/` (git-ignored, read-only). This file describes it
without reproducing its fitted numbers.

**Status in one line:** the wrapper reproduces the reference on the handoff's synthetic scenario at every
second, across holes in the record and across a UTC midnight (section 5). The owner approved this digest on 2026-12-20 for
**infrastructure development, offline replay and paper trading only**; it is not approved for real money
and nothing is armed. Every live input is untested against its real host, and the options input is blocked
on access rights (`docs/DATA_SOURCES.md`).

## 1. The rule, as registered

At every whole second T of a KXBTC15M market (seconds 0 to 897 of its life), using only what was received by T:

| # | Term | Formula | Threshold | Reference symbol |
|---|---|---|---|---|
| 1 | Eligible | 15-minute mid defined **and** index heard within 5000 ms | | `e014/features.py: day_frame` |
| 2 | Value gap | `d = S3 − clip(mid, 0.005, 0.995)`, mid read in single precision | `abs(d) ≥ 0.01` | `e021/policy.py: state_mask` |
| 3 | Ladder agrees | hourly-ladder value at the market's strike, as a logit gap to the mid, same sign as `d` | `abs(gap) ≥ 0.05` | `e021/policy.py: state_mask`, `e021/ladder.py: features` |
| 4 | Flow agrees | mean of the three venues' 30-second signed taker-flow ratios × sign(d) | `≥ 0.20`, at least two fresh venue books | `e014/features.py: world_new` |
| 5 | Entry | `edge = side value − ask − 0.07·ask·(1 − ask)` on either outcome | `≥ 0.02 − 1e-6` | `e021/policy.py: choose`, `edge_of` |
| 6 | Order | buy **1 contract**, immediate-or-cancel, limit = highest grid price p with `value − 0.02 ≥ p + 0.07·p·(1 − p)`; YES preferred unless NO's edge is larger by more than 1e-6 | grid: steps of $0.001 below $0.10 and from $0.90, $0.01 between | `e021/policy.py: decide`, `limit_dollars`, `on_grid_at_or_below` |
| 7 | Exit | none. Held to settlement. No cap, filter, sizing or take-profit | | registration |

The 2-cent margin, the 0.07 fee rate and the one-contract size are the strategy's own registered parameters.
The engine's pilot caps and safeguards sit on top and can only block (section 6).

## 2. Inputs

| # | Input | What the rule reads | Reference symbol | Live adapter in this repo | Parity test | Readiness |
|---|---|---|---|---|---|---|
| 1 | Kalshi 15-minute book | best YES bid, best NO bid, book known on this connection | `replay/table.py: KalshiPass` (`on_ws`, `_delta`, `_snapshot`, `_state`) | raw WebSocket text → `strategy_a/live.RawHub` → frozen `KalshiPass` driven by `chain.LiveChain.on_kalshi` / `tick` (R0) | scenario columns `mid`, `yes_bid_px`, `no_bid_px`, `eligible` | wrapper **verified on fixtures**; socket untested against the host |
| 2 | Kalshi listing | open and close time, listed strike | `KalshiPass.on_rest` | raw REST text → same | `to_close`, `second`, `strike_from_the_frame` | same |
| 3 | Index (BRTI) on Kalshi's stream | last value and its age; the sixty values stamped in `[close − 60 s, close)` | `KalshiPass._index` | same stream, channel `cfbenchmarks_value` | `need_bp`, `money_bp`, `settlement_values_received`, later-change 3 | wrapper verified; **entitlement and terms to confirm** (`DATA_SOURCES.md`) |
| 4 | Strike | the index feed's settlement average of the previous market if all sixty arrived, else the listed `floor_strike` | `KalshiPass._state` (`k_feed`, `k_listed`) | same | `strike_from_the_frame` | wrapper verified |
| 5 | Coinbase, Kraken, Bitstamp trades and books | running traded volume, the part where the taker bought, book freshness | `replay/table.py: VenuePass` (`_coinbase`, `_kraken`, `_bitstamp`, `_state`) | raw WebSocket text → frozen `VenuePass` driven by `LiveChain.on_venue` (R0) | `*_fresh`, `*_flow_30`, `flow_30`, later-change 1 | wrapper verified; sockets untested |
| 6 | Spot one-minute closes | 7-day, 24-hour and 4-hour trailing means; seasonal factor from up to 56 earlier days | `e018/clock.py: load_minutes`, `build`, `seasonal`, `trailing_means` | the venue's own candle history for every finished minute (`store.Backfill`, kept in `store.MinuteStore`), and `live.MinuteBuilder` from Coinbase trades for the minute just ended (**replacement**, R1 + L1) | `trailing_means[2..4]`, `seasonal_factor` | arithmetic verified; **the newest minutes differ from research's by construction** (handoff §12); 7 unbroken days before S3 exists, 63 whole days before the history is what research had (section 4a); the candle request is unverified against research's fetcher and has never been sent |
| 7 | Index on a 60-second grid | 15-minute and 1-hour trailing means | `e018/struct.py: index_seconds`, `level_features` | from the index rows of this process (R4) | `trailing_means[0..1]`, `short_windows_from_the_index` | wrapper verified; needs 1 hour of index before it replaces the candle value |
| 8 | Deribit option trades | implied variance to the two nearest expiries, on a 5-minute grid, trades at least 60 s old, block and RFQ excluded | `e018/options.py: load_trades`, `Book.listed`, `Book.fit`, `implied_u` | `sources.deribit_trade_row` → `LiveChain.add_option_trades` (R2, R3) | `u_iv1`, `u_iv2`, `sigma1`, `option_trades_in_fit`, `f_rviv`, `p_rviv` | arithmetic verified; **BLOCKED on access rights**; the adapter `strategy_a/deribit.py` is built and DISABLED (fake connections only; through it the scenario's per-second values and decisions equal the reference's: `test_deribit_private.py`). What a compliant source and adapter must be: `OPTIONS_ADAPTER_SPEC.md` |
| 9 | Hourly ladder (KXBTCD) | bid and ask of the ten strikes around the market's strike at the end of the last whole minute | `e021/ladder.py: listing_table`, `by_close`, `window`, `frame_keys`, `features`; `e018/ladder.py: minute_curve`, `prob_at` | `live.HourlyQuotes` reads the hourly books at each minute end (**replacement**, R6 + L2) | `has_ladder`, `ladder_value`, `ladder_gap`, `hourly_close_s`, `minute_read_end_s`, later-change 2, late-hourly tests; section 4b | arithmetic verified, and played as order books the handoff's scenario gives the handoff's own decisions and ledger (section 4b); **equivalence of a live book read to the exchange's candle is unverified** (handoff §12) and is measured after release |
| 10 | Fitted model | coefficients and empirical shape per horizon | `frozen/reports/e021/model.json` via `strategy_a_reference/value.py: load_model`, `s3` | loaded unchanged in the isolated process; digest recomputed at load | `horizon`, `span`, `f_rv`, `p_rv`, `S3`, `S3_took_the_realized_value` | verified |

Not read by the rule and not built: Kraken futures (`kraken_futures` stream), Kalshi's 5 Hz index channel,
the order-flow families of the wider research frame.

## 2a. Each input by commit: built, reachable, enabled, tested, seen (Prompt 22)

Commits: **8665c1d** (installed, as the owner reported) and **3588cc0** (Prompt 21) have the same feed code:
`git diff --name-only 8665c1d 3588cc0 -- src` lists only Stage B and checker files. The **BTC branch** is
a886c2f (`claude/loving-mccarthy-f251ue`): b3e31b9 plus three commits (shadow qualification, the pilot's own
record, tests). The **candidate** is the integration branch `claude/btc-integration-3588cc0`.

How to read each cell:
- *built*: the code exists.
- *reachable*: an installed unit's command leads to it. `kt-shadow.service` runs `kt shadow run`
  (`series.live_run`); `deploy/bootstrap.sh` installs that unit and never enables or starts it.
- *enabled*: it could run on the server today.

No BTC input is enabled in any of the four commits. Every BTC source refuses until the owner's permission for the
activity is in force (`permissions.require`, asked by `live.open_source`, `live.listing_fetch`, `live.candle_fetch`).

No BTC input has been seen on the Ohio host. Stage A and the review there read KXFED-27JUN-T6.00, an unrelated
market, and that is not evidence for any row below.

| Input | Path: request → parse and stamp → features → decision | 8665c1d = 3588cc0 | BTC branch | Candidate | Fake-data tests |
|---|---|---|---|---|---|
| KXBTC15M listing, terms, result | `live.listing_fetch` (REST `/markets`, every 15 s, the 5 pm screen applied) → `roll.Series.on_listing` (`parse_markets`) → frozen `KalshiPass.on_rest` (open, close, `floor_strike`) → `to_close`, strike → the decision's market and side | built, reachable | same | same | test_roll, test_series, test_shadow_run, test_strategy_a (parity) |
| KXBTC15M book: snapshot, deltas, gaps, rollover | `sources.market_subscribe` (`orderbook_delta`, `trade`) → `live.RawHub.on_raw` (receipt stamp, connection number, gap check) → `roll.Subscriber` (one subscription per connection; `get_snapshot` for every affected market within 10 s, else reconnect) → frozen `KalshiPass` → `mid`, `yes_bid_px`, `no_bid_px`, `eligible` | built, reachable | same | same | test_roll, test_connections, test_pipeline, test_evaluator, test_strategy_a |
| KXBTCD hourly ladder, ten strikes, preceding minute | `roll.Ladder.wanted` → `sources.market_subscribe(..., policy=fivepm)` (a protected event is refused before the request) → `RawHub` → `live.HourlyQuotes` (books read at each minute's end) → frozen `e021/ladder.features` → `has_ladder`, `ladder_value` | built, reachable | same | same | test_ladder, test_ladder_hour, test_fivepm, test_ladder_private |
| Ladder candle comparison | `ladder.Backcheck.plan` → `live.ladder_candle_fetch` (2 min after close, again 1 h later) → `QuoteStore.put_candles` → `Coverage.judge`; zero differences accepted; never given to the rule | built, reachable | same | same; the paper gate reads the result (eceac4f) | test_ladder, test_paper_readiness |
| BRTI on Kalshi's stream | `KALSHI_INDEX_COMMAND` (`cfbenchmarks_value`, BRTI only) → `RawHub` → frozen `KalshiPass._index` (last value and age; the sixty values stamped in `[close − 60 s, close)`; listed `floor_strike` when not all sixty arrived) → `need_bp`, `money_bp`, strike | built, reachable | same | same | test_strategy_a (parity columns), test_roll (`index_value`), test_pipeline, test_connections |
| Coinbase, Kraken, Bitstamp trades and books | `sources.subscriptions(name)` (the collector's own texts) → `RawHub` (raw text kept as received) → frozen `VenuePass._coinbase`, `_kraken`, `_bitstamp` (taker bought: Coinbase `side == "sell"`, Kraken `side == "buy"`, Bitstamp `type == 0`) → `*_flow_30`, `flow_30` (30 rows, fresh books only) | built, reachable | same | same | test_strategy_a (parity, later-change 1), test_connections, test_pipeline |
| Coinbase one-minute history | `store.Backfill.plan` → `live.candle_fetch` (never a protected minute: `guards`, `store.protected_minute`) → `store.read_answer` → `MinuteStore.put` (revisions counted) plus `live.MinuteBuilder` for the minute just ended → frozen `e018/clock` → trailing means, seasonal factor | built, reachable | same | same | test_minutes, test_warmup, test_backfill, test_lookback, test_december, test_january |
| Deribit option trades (implied volatility) | `series.options_inputs` → `strategy_a/deribit.py` (stream, bounded history, start-up, recovery) → `sources.deribit_trade_row` (block and RFQ excluded after the raw sequence is checked) → `LiveChain.add_option_trades` → frozen `e018/options` fit → `u_iv1`, `u_iv2`, `S3` | built, **not reachable**: no caller attached it to the live run | same, not reachable | reachable (3b5c6bb), **disabled** (`deribit.ENABLED = False`): the paper phase refuses with `AdapterDisabled` before anything starts | test_deribit, test_deribit_private, test_option_days, test_option_record, test_options_wiring |
| Paper-phase input gate | `kt shadow check / preview / arm` | passes no input status: the paper phase could never be armed in production | same | reads the shadow runs' own records (`pilot_live.observed_inputs`, eceac4f) | test_paper_readiness, test_pilot_live |
| Bounded look at the feeds | `kt feed-check` (data key only, release required) | absent | absent | built (97d26f3) | test_feed_check |

The rule reads nothing else. These are not read and not built: Kraken futures, Kalshi's 5 Hz index channel and
the wider research frame's order-flow families. The stream's own `windowed` average is not read either.

Owner evidence still needed (none of it can come from this repository):
- **Data rights.**
  - Kalshi's index channel: the owner reported Kalshi's approval of the use asked about. The channel's
    entitlement, field meaning and timing stay unverified until observed.
  - Coinbase: the owner reported permission. Its scope is separate from the project's date restrictions.
  - Kraken and Bitstamp: their terms are not read in full, and nothing is confirmed.
  - **Deribit: live use needs the owner's decision on rights, or an approved provider with the same fields.**
    The adapter stays disabled until then. One owner-reported REST request from Ohio answered HTTP 200 with zero
    trades for a 1 December sample. That proves neither access nor coverage.
- **KXBTC15M fees.**
  - A `[[fees]]` rule for series KXBTC15M, read from the official schedule and marked `verified = true`.
  - `membership_confirmed = true`.
  - `fees.FeeBook.rule_for_market` refuses a production order without both. It also refuses when the
    exchange's reported `fee_type` or `fee_multiplier` for the market differs from the rule.
  - The KXFED rule cannot stand in: rules are chosen by series. Stage A refuses crypto tickers, so the
    exchange's figures for KXBTC15M are first read by the pilot's preview.
- **Live-only questions.** The index channel's entitlement and rounding; whether a book read at a minute's last
  instant equals the published candle; venue message shapes and keep-alives against real hosts; Deribit's IV
  units and US reachability. Each is measured by the observe phase or `kt feed-check`, under their permissions
  (`DATA_SOURCES.md`, `OPS_HANDOFF_COMPARISON.md`).

## 3. Transformations and timing

* **Three clocks.** Decisions use the receipt timeline: a message counts at second T if its receipt stamp is at
  or before T. Fills live on the exchange's stamps. The wall clock joins them. `RawHub` gives every message a
  strictly increasing receipt stamp; a message stamped inside a second already decided is a fault
  (`chain.CausalityError`) and ends decisions.
* **Mid.** `q = (yes_bid or 0 + (1 − no_bid) or 1) / 2` when the book is known and at least one side has a bid.
  Stored in single precision; the rule reads it widened again.
* **need_bp.** `((60·strike − sum of settlement values received) / (60 − count) / index − 1) × 1e4`.
* **Flow.** Per venue `ratio = (buys − sells) / (buys + sells)` over the 30 rows ending at T (0 when nothing
  traded, missing when the row 30 back does not exist), kept only if the venue's book is fresh (received on this
  connection, heard within 5000 ms). `flow_30` is the plain mean of the ratios that exist, kept only if at least
  two venues have a fresh two-sided book. Taker side: Coinbase `side == "sell"`, Kraken `side == "buy"`,
  Bitstamp `type == 0` (frozen handlers).
* **S3.** Variance clock (seasonal factor × trailing means) and, where an option fit exists, implied variance;
  horizon from minutes to close; probability from the stored empirical shape. S3 is never clipped. Where no
  option fit exists the model's own realized-variance value is used. That is the model's behaviour **only when
  the options input is current**: `RawHub.status` reports the options input as not current after 10 minutes
  without a successful poll and `live.safeguards` then blocks every signal. There is no silent fallback.
* **Ladder.** Event closing at the next whole hour at or after the market's close; five strikes at or below and
  five above the strike among those already open; a strike counts when its ask is above its bid; mids made
  monotone; value interpolated in probits; clipped to 0.005–0.995.
* **Limit to wire price.** `money.to_wire`: a YES buy capped at p is a bid at p; a NO buy capped at p is an ask
  at 1 − p. A conversion that would pay more than the limit raises.

## 4. Replacements (explicit, each checked)

The frozen loaders are date-locked to the nine development days, so they cannot read a live day. Each item below
restates the lines after the guard, or supplies the same data from memory. Code: `strategy_a/chain.py`.

| ID | Stands in for | What changed | Checked by |
|---|---|---|---|
| R0 | `KalshiPass.run`, `VenuePass.run` | messages fed one at a time; a second is priced when the clock passes it | every per-second column |
| R1 | `e018.clock.load_minutes` | no seal check; candles from memory; an empty row for each minute not yet closed or not received | `trailing_means`, `seasonal_factor` |
| R2 | `e018.options.load_trades` | no day guard; trades from memory | option columns |
| R3 | `e018.options.surface` / `build` | one grid time at a time, computed when first needed from trades received by then | option columns |
| R4 | `e018.struct.index_seconds` | from this process's index rows | `trailing_means[0..1]` |
| R5 | `e014.features.day_frame` and the lines of `panel` / `world_new` / `market_new` behind the rule's columns | restated per second | `mid`, `eligible`, `need_bp`, `money_bp`, `to_close`, flow columns, `S0` |
| R6 | the ladder's candle files | written from memory; `frame_keys` and `features` run frozen. `features` reads one minute of an event's file, the minute that ended last, so a candle leaves memory 300 s after the minute that could last read it (research kept whole files; no value read differs) | ladder columns: the frozen batch code keeps whole files, the chain drops, and every value matches; across two hourly events, the ladder-hour rollover record of section 5 (`holes.rollover_check`), with a negative control |
| R7 | the research universe (markets a daily check saw whole) | not applied; `seen_from_open` is reported and `live.safeguards` blocks a market not observed from its open | unit test |
| R8 | no rows across a hole longer than one hour | rows already produced inside the hole are withdrawn when the stream resumes; the hole is measured as the frozen passes measure it (Kalshi: from the second being priced; venues: from the second after the stream's last message) | the feed-hole records and the hole clock of section 5 (`strategy_a/holes.py`), with a negative control |
| R9 | the day boundary: research ran one pass a day and carried state to the next with the frozen `KalshiPass.save` / `resume` | a process that runs through midnight applies the same lines to its state in memory at the first second of each UTC day (markets, books and settlement averages older than two days are left behind; the delay samples begin again). It also drops its own notes about markets no longer held and spot minutes older than 70 days | the day-boundary record of section 5 (`holes.day_check`), with a negative control |

Two more replacements sit on the engine's side of the process boundary. They are not wrapper code and do not
change what the frozen functions compute; they change where two inputs come from, because research read both
a day later from files a live system cannot have. Named L (live) so that they are not mistaken for wrapper
changes. (Earlier versions of this file called them R9 and R10.)

| ID | Stands in for | What the engine does | Checked by |
|---|---|---|---|
| L1 | spot minutes from the venue's candle history, fetched afterwards | section 4a | `tests/test_minutes.py`; **the newest minutes cannot match research exactly** (handoff §12) |
| L2 | ladder quotes from candles fetched later | section 4b: read from the hourly books at the minute's end, from what had been received by then; first copy of a (strike, minute) wins, later copies are counted and ignored | `tests/test_ladder.py`, `test_ladder_hour.py`, `test_ladder_private.py`, late-hourly tests; **equivalence to candles unverified**, measured by the observe phase (`kt ladder report`, `kt ladder revalue`) |

### 4a. Spot minutes (L1) and how much history the rule needs

What the frozen clock reads (`e018/clock.py`, read as text): one close for every minute; trailing means over
15, 60, 240, 1,440 and 10,080 one-minute returns, each undefined until its window is whole and while it holds
a missing minute; a seasonal factor for each quarter hour from the 56 days before the day in hand (at least 7,
else the factor is 1), where a quarter hour with fewer than 15 returns is left out. The 7-day mean therefore
needs 10,081 consecutive minutes, and the seasonal profile of the oldest of those days reaches 56 days further
back: **the 63 whole UTC days before today, and the one minute before them** (the oldest day's first return
needs that minute; without it the day's first quarter hour is incomplete and the 7-day mean differs in the
fifth digit: measured, see "The history, measured" below). Research had every minute of those days from the
venue's candle history.

What the engine does:

* **The record is the venue's candle history.** `store.Backfill` asks Coinbase's public candle history for
  every minute not held, newest gap first, one request at a time, 299 minutes a request, and writes the
  answers to `store.MinuteStore` (sqlite). A minute the history does not have is asked again after 5, 10,
  20 … minutes (at most 6 hours apart) for 8 days, because one missing minute costs the 7-day mean a week.
* **The minute just ended comes from trades.** The history lags, so `live.MinuteBuilder` builds the last
  minute from the trade stream, and only when it can vouch for it: at least one trade in the minute, an
  unbroken run of the venue's trade numbers that began before the minute, and the stream heard within 5 s of
  the judging second. A minute it cannot vouch for is not handed out at all (no repeated close): the frozen
  code then treats it as missing until the history supplies it. Earlier builds repeated the last close; that
  invented data and is gone.
* **Stream minutes are audited.** Each one is later asked from the history; the history's copy replaces it in
  the store for later processes, and the differences are counted (`MinuteStore.notes`). The running process
  keeps what it decided on. This measures, on fresh data, the difference the handoff reports between two
  candle copies of the same day (§12).
* **A new process reloads** the last 64 whole days from the store (`MinuteStore.load_from`: the 63 days and
  the day whose last minute comes before them), so a restart need not cost a week.
* **The protected window never enters.** `MinuteStore.put` refuses any minute in it, `Backfill` never asks for
  one and drops any it is sent. The window therefore stays a permanent hole in the record. The 63 days first
  lie wholly after it on 3 March 2027, and the minute before them on **4 March 2027**: from that day the rule's
  inputs can be exactly what the frozen code computes on an unbroken history. Until then the seasonal profile
  is built from fewer days than research's (the frozen code's own behaviour for a short record, not a change
  to it), and S3 exists 7 days after unbroken minutes begin.
* **The pilot waits for all of it** (the owner's instruction of 21 December 2026: the full 63-day history).
  `pilot.gates` reads `backfill.history_evidence`: every one of the 63 days whole (or whole but for minutes the
  venue itself has no candle for: noted after two requests of which the second held candles, and at most 60 of
  them in a day, `store.ABSENT_DAY_MOST`) and the minute before them on hand; with no record the gate is not
  met. A preliminary engineering setting like those of section 6a: not part of Strategy A, and
  nothing in the registered evaluation changes with it. `kt backfill status` shows it at any time, from files.
  A shadow run is not held back by it and says how much history it has.

Unverified: the handoff ships the candle files of the development days, not the code that fetched them, so
the request used here (`GET /products/BTC-USD/candles`, one-minute granularity) is this engine's reading of
the venue's public documentation. In particular it is not known whether the venue reads `end` as the last
candle wanted or as the instant to stop before. A request therefore names the first second of its range and
its LAST second (`end` is one second before the range's end): either reading covers the range, the reader keeps
only the minutes asked, and the first instant of the protected window is never named, even by a range that
ends there (`live.candle_fetch`; `tests/test_backfill.py` runs the mode against all three readings of `end`).
The request has never been sent to the host. The supplemental handoff from research should confirm it.

#### The history mode (`kt backfill`, `modes/backfill.py`): separately permitted and authorized

A shadow or pilot process fills its record as it runs. The history itself (the 63 days before a start) has a
mode and an authorization of its own, because it is a different act: asking one public host for weeks of
candles. It is independent of research in every part: the candles are asked afresh of Coinbase Exchange's
public candle history by this engine and written to this engine's record (`<state>/spot-minutes.db`); the
frozen loaders are not touched, and nothing of research's collector, recordings or files is read.

| Gate | Where |
|---|---|
| the owner's permission for `history` in force (a date enables nothing) | `backfill._require`; again before every request (`live.candle_fetch`) |
| `[backfill] enabled = true` in configuration: the TOML boolean and nothing else (`"true"`, `1` or `yes` is an error and no command runs), read from the file again at every look, so that switching it off ends a run; and `KT_OFFLINE` not set | the same two places; `cli._read_cfg`, `cli._switch` |
| a single-use authorization: the exact phrase of a preview made within five minutes; open 24 hours (72 at most); ended by a run that asked all it could, by `kt disarm` or by a restart; closed while the STOP switch is set | `preview`, `arm`, `active`, `end` |
| arming is one step: every refusing check first; then the record of what may be held; then ONE ledger transaction that uses the authorization, records the run and sets its request count to zero. A `kt disarm` at any moment finds either an unused authorization (and revokes it) or an armed run (and ends it) | `arm`, `ledger.consume_authorization(then=...)` |
| a run goes on only under the authorization it was started under: its run id is compared before every request, and a run never ends or counts against another authorization | `run` (`mine`, `check`), `end(run_id=...)` |
| while a run waits (between requests, or for a minute to be asked once more) it looks at all of these every 5 seconds | `drive`, `_wait`, `live.gates_open` |
| the owner's own statement of why this use of the venue's data is permitted, recorded with the authorization; the engine cannot verify it and says so | `preview(permission=...)` |
| a count of requests for each authorization (twice the expected number plus 20), written before each request leaves, kept across processes, never given back | `run` |
| one host; whole minutes; at most 299 a request; nothing before the authorized start; nothing of the protected window, whatever was authorized | `live.candle_fetch`, `store.outside_window`, `store.read_answer`, `store.put` |
| only minutes that ended an hour or more before the preview: the present belongs to the live record | `plan` |
| one process at a time | the writer lock on `backfill.db` |

It holds no key, reads nothing of Kalshi, runs no strategy code and cannot send an order
(`BackfillPermit.CAN_SEND_ORDERS = False`; nothing accepts the permit for one). What it is authorized to fetch
is recorded in the control ledger as held by the trading engine BEFORE it is armed (`record_exposure`: one row
for each range asked, so that no row spans the protected window; the note names the run).

What it does with what comes back (`store.read_answer`, `backfill.Fill`; tests in `tests/test_backfill.py`):

| Case | Handling |
|---|---|
| a minute the venue does not return | noted and asked for once more, 60 s or more later, together with the two minutes on each side of it. Not returned twice, it is a minute the venue has no candle for (an empty row to the rule, as the handoff requires), but only when that second answer held at least one usable candle. A request that failed makes no minute absent, and a second look seconds after the first is not a second request |
| an answer with no usable candle in it | confirms nothing, whatever it was asked: no minute becomes absent on its strength. After such a second request the minutes stay "not returned, asked once" and are given up for this run. Three such answers in a row end the run (`stopped`): a history does not look like that, a request the venue reads differently does |
| a day with many minutes the venue has no candle for | counts as on hand with up to 60 of them (`store.ABSENT_DAY_MOST`, a preliminary engineering setting; the venue's maintenance minutes are the case it allows for). With more, the day is not on hand for the history gate, whatever the notes say, and `status` names it |
| a candle the venue revised | `--check-days N` asks for the newest N days a second time. A copy that differs from the one kept is a revision: both copies are kept (`revisions`), the later one is handed to later processes, and the count is reported. A running strategy process keeps the copy it was first given |
| time alignment | a candle is stamped with the first second of its minute, in UTC, as the frozen loader reads it. A stamp that is not a whole minute is left out and counted, never rounded; a row outside the range asked (the venue may send some) is left out and counted |
| duplicates | one row a minute. An equal second copy is counted and dropped; two different copies of a minute in one answer are both left out and the minute is asked for again; twice in a row, it stays missing for that run and is listed |
| prices no candle can have | not positive, not a number (JSON `true`, infinity, text), or an open or close outside low..high: left out, counted, asked for again |
| an answer that is not a list of rows, is cut short, or nests without end | a failed request like any other: nothing is stored, five in a row end the run (`failed`). Nothing an answer holds can end the process without a report |
| how a run ends | `complete` (nothing left to ask, nothing given up), `incomplete` (it asked all it could and gave minutes up: the report lists them and why), `stopped`, `refused`, `rate limited`, `failed`. `complete` and `incomplete` end the authorization; only `complete` exits 0 |
| two processes on one record (a backfill beside a shadow run) | every write to the record is one `BEGIN IMMEDIATE` transaction that reads what it decides on inside it (`MinuteStore._writing`), so neither acts on a copy the other has since changed |
| the rolling seasonal calculation | not computed by the engine: the frozen code computes it on the days handed to it. The mode's part is that the days are whole, begin on UTC midnights, hold one row a minute and are the venue's own |

**The history, measured (`kt backfill demo`: DEVELOPMENT ONLY, made-up minutes and a made-up venue).** The
demonstration fills a record from a scripted venue that has every fault above at once, and then runs the
FROZEN clock, without a network, on what the record hands a strategy process, against the frozen clock on the
venue's complete history: at six instants across three midnights, 4,541 decision minutes, with a relative
tolerance of 1e-9 and no absolute tolerance (the means are of the order of 1e-7). Judged, and all passing:

* a new process at every instant agrees with the complete history (largest relative difference 3e-11);
* one process running through the midnights, given only the minutes that closed since, agrees with a new start;
* pruning at a midnight (R9) and rows handed twice change nothing;
* candles stamped with the END of their minute do not agree, in 1,440 of 1,440 minutes: the comparison sees a
  one-minute shift (the negative control);
* the 63 days and the minute before them are enough, and the 63 days without that minute are not: the 7-day
  mean then differs by up to 1.7e-5 of its size (the value by less than 0.00001 probability points).

Reported and not judged, to show the mechanism only. These come from made-up minutes; they are not estimates
for BTC and no decision may rest on their size:

| The clock started from | Seasonal factor | Variance forecast | Realized-variance value |
|---|---|---|---|
| 7 whole days | 0.7% off | up to 5.6% off | up to 0.55 probability points off |
| 14, 28, 42 whole days | 0.8% to 2.0% off | up to 1.6% off | up to 0.08, 0.09, 0.12 points off |
| 56 whole days | 0.03% off | up to 0.02% off | up to 0.005 points off |
| 63 days with a 23-day hole that ended a week ago, as the live chain reads it (R1: an empty day counts as a day) | 0.1% off | up to 0.5% off | up to 0.04 points off |
| the same hole as the frozen loader would read it (the days are not in its files, so "the 56 days before" reach 23 days further back, where that older history is held) | 2.1% off | up to 1.7% off | up to 0.06 points off |
| one minute missing three days back | no value | no value | none until seven days after the minute |
| one minute missing twenty days back | 0.02% off | up to 0.02% off | up to 0.001 points off |
| four candles as they were before the venue revised them | 0.01% off | up to 0.02% off | up to 0.002 points off |

Two things follow for the weeks after the protected window. First, the hole: the live chain and the frozen loader would
read the same holed record differently, neither reading is what research had, and the wrapper is not changed
for it. The pilot waits until the window has left the history (4 March 2027); a shadow run before that says
how many days its profile rests on. Second, one missing minute inside the last seven days costs the value for
a week, which is why a minute is never given up after a single request.

### 4b. The hourly ladder (L2): ten strikes read from books at each minute's end

What the frozen code reads (`e021/ladder.py`, STRATEGY.md 4.4): for a 15-minute market with strike K, the event of
the hourly series that closes at the next whole hour at or after the market's close (of two closing together, the
one whose strikes were listed last; a tie is refused); among that event's strikes already open at the minute read,
the five at or below K and the five above it; each strike's YES bid and ask at the close of the last whole minute
that had ended by the decision. A strike counts when both quotes exist and the ask is above the bid; fewer than
two such strikes give no ladder value, and without a ladder value the rule gives no order. Research had the
exchange's public one-minute candles for every strike, fetched a day or more later. A live engine has only the
books it subscribed to. Everything below is the engine's side of that difference; the value, the gap and the
decision are always computed by the frozen code from the rows it is handed.

| Step | What the engine does | Where |
|---|---|---|
| Which strikes are held | eight strikes each side of every level that matters (the strike of each coming 15-minute market as its listing gives it, the strike the strategy process itself used in the last second, and the index, near which the next market's strike will fall), in every event closing at the hours in question, from 120 s before a strike opens. Never the whole ladder. Which of two events closing together is the hour's ladder stays the frozen code's decision, made from the listing handed to it unfiltered | `roll.Ladder`, `series.assemble: follow` |
| The read | once a second the books are advanced to that second's boundary by RECEIPT stamp (a message stamped at the boundary is in, one stamped a nanosecond later is not). At a minute's end every listed, open strike whose book is known gives one row in the exchange's candle shape: bid = best YES bid, ask = one dollar less the best NO bid. The rows go to the frozen code grouped by event. Nothing received later is ever handed over for that minute | `live.HourlyQuotes`, `ladder.Reader` |
| Whole or not | a read is WHOLE only when the listing defines the hour's ladder and every strike of the rule's window that had been open for the whole minute had a book known at the minute's end on a connection still trusted. An empty or one-sided book IS known (a fact about the market). A read that is not whole is never repaired, padded or guessed: the rule gets exactly the books that were known, its numbers are left as they are, and **an order decided on such a read is blocked and recorded** (safeguard "hourly ladder not read whole"). A read is judged again when the listing changes inside a minute | `ladder.Coverage`, `series.SeriesRun.ladder_block` |
| A connection that ends | leaves no book behind: what it had sent up to its end is applied, then every book is unknown until the next connection's snapshot, and nothing that turns up from the ended connection afterwards is believed. So an outage across a minute's end gives the rule no row (as a missing candle gave research none), never a stale one | `pump.LadderFeed` |
| The 5 pm exclusion | on each New York close date from 2026-12-16 to 2027-03-09 the event closing at 17:00 New York (22:00 UTC) is protected: listings are asked around it and filtered before anything reads them, no strike of it is subscribed, held, stored, compared or asked for later, and the four 15-minute markets that read it (closing 21:15 to 22:00 UTC) are excluded whole. Nothing stands in their place (`FIVE_PM_EXCLUSION.md`) | `fivepm.Policy`, `roll.Ladder`, `live.listing_fetch`, `pump.Pump.screen`, `ladder.QuoteStore` |
| The record | `<state>/shadow/ladder.db` (a measurement record, not a ledger): every quote read at each minute's end, the changes of each read strike's best bid and ask 30 s either side of it with this engine's receipt stamp and the exchange's own, the rule's window per market and minute with the listing as it stood, each second's inputs, and later the published candles. Nothing stamped inside the protected window is stored or asked for. About 30 MB a day; 21 days kept | `ladder.QuoteStore` |
| Published candles | under the run's permission only, behind the same guard as every Kalshi read: 120 s after a market's close, and once more an hour later (is a candle ever revised?), the batch candle endpoint is asked for the strikes the rule read and the strikes the listing as last seen says it should have read. **For comparison only: a published candle is never handed to the rule** | `ladder.Backcheck`, `live.ladder_candle_fetch` |
| The comparison | `kt ladder report` (files only): how often the live quote equals the published candle, by state of the live book and by the strike's position from K; by how much they differ; when, by this engine's stamps, the live book showed what the candle shows (late by 400 ms? stale by 3 s? never?); whether a read made "as of the minute's end by the exchange's own stamps" would have agreed and how long that change took to arrive; candles that changed between the two fetches | `ladder.reconcile` |
| What the difference does to the rule | `kt ladder revalue` (strategy environment, no network): the frozen `features` and the frozen policy run twice on the seconds on record, once on the rows the rule was handed and once on the published candles with the listing as last seen. The first run must reproduce the numbers on record (else the report says FAIL and is not to be relied on). Reported: seconds whose ladder value differs and by how much, gates that changed, decisions lost, gained and changed, their modelled edge, and their settlement P&L IF filled in full at the limit (a bound: the 15-minute book is not in this record, so it is not a fill simulation) | `ladder.export`, `ladder_study.py revalue` |

Two conventions of this engine are **not verified against the exchange** (its documentation, read 2026-12-21, says
nothing on either). The comparison with published candles is what settles them, and both are yours to change:

* **An empty side.** A book side with no order is written as the handoff's candle fixtures write it: no bid is
  0.0000, no ask is 1.0000, and such a strike counts in the rule's curve (STRATEGY.md 4.4: "a bid of 0 and an ask
  of one dollar counts, with a mid of 50 cents").
* **A strike's first minute.** A strike's row is handed to the rule for a minute end only when the strike had been
  open for that whole minute. Whether the exchange publishes a candle for the minute in which a strike opened is
  not known. Where every strike of the window is that young (an event that has just opened at the top of the
  hour) the rule has no ladder value and gives no order. Where only some are, the value would be interpolated over
  other strikes than research may have had, so **an order decided on such a read is blocked and recorded**
  (safeguard "hourly ladder held a strike in its first minute"). The quote is kept on record either way, and the
  comparison counts what the exchange published for it.

Known limits, measured and not removed. A change the exchange made just before a minute's end and this engine
received just after it is not in the read (research's candle has it); the report counts these and says how long
each took to arrive. A read made a few seconds later "as of the minute's end by the exchange's stamps" would
remove most of them and would cost the rule those seconds of every minute; it is measured, deliberately not
built, and is a later owner decision. A connection that dies without a word is noticed only when the
transport gives it up (30 s without a byte); until then its books are still believed. The report counts how long
before each minute's end the ladder's connection was last heard, so that this can be seen.

Delay study, DEVELOPMENT ONLY (`kt ladder sensitivity`; the handoff's SYNTHETIC scenario with made-up delays; it
shows the mechanism and says nothing about any market). LATE: every minute row reaches the rule d seconds after
its minute's end (a deliberate wait, or a published candle used in place of a book). STALE: the row is on time
but shows the quote of d seconds earlier, on a made-up straight path between two minute closes. Without a delay:
1,726 of 1,796 seconds have a ladder value, 326 orders, the handoff's own ledger (94.7382).

| Delay | LATE: seconds with a value | orders | net − base | STALE: seconds whose value changed | orders | net − base |
|---|---|---|---|---|---|---|
| 1 s | 1,698 | 321 | −1.0649 | 0 | 326 | 0 |
| 2 s | 1,670 | 316 | −2.1298 | 168 | 326 | 0 |
| 5 s | 1,586 | 298 | −7.1959 | 706 | 326 | 0 |
| 10 s | 1,446 | 271 | −14.0221 | 886 | 326 | 0 |
| 20 s | 1,156 | 203 | −32.4640 | 1,306 | 254 | +7.1936 |
| 30 s | 866 | 138 | −48.7345 | 1,426 | 186 | −14.9709 |

The study checks itself: the run without a delay must equal the handoff's ledger, a waiting second may have no
ladder value and no order, a second that was not waiting may not differ, and `revalue` must agree second by second
with complete reruns of the chain (all PASS). A late row costs exactly the seconds it is late in every minute;
a stale row changes the value everywhere and the decisions only once the quotes have moved far enough. Neither
number is evidence about a real market: real delays are for shadow to measure.

| Test (all on made-up messages; no host) | What it shows |
|---|---|
| `tests/test_ladder.py` (CI) | the window, the tie rule, whole and not whole, the reasons, empty sides, the boundary nanosecond, the first minute, reconnection, the record's refusal of the protected window, the candle requests and their guard, every count of the comparison, `kt ladder report` and `export` |
| `tests/test_ladder_hour.py` (CI) | a whole hour through the connection runner with the stand-in: five markets, each with its own strike, across the hour's rollover; an outage across a minute's end, a lost message, a strike listed late, a strike opening inside the hour, an event opening at the minute it is first read, a change stamped before the minute's end and received after it. 75 reads, each equal to the ten worked out independently; never more than part of the 82 listed strikes held; the blocked orders by kind; the published candles and every count of the comparison |
| `tests/test_ladder_private.py` (needs the handoff) | the engine's restatement of the window against the frozen functions on 400 made-up listings; **the handoff's scenario with its ladder played as order books: 900 of 900 seconds and 192 + 134 orders identical to the handoff's expected output, ledger 94.7382**; the handoff's own changed-candle fixture "published" afterwards: 3 strikes differ in the comparison, the re-pricing finds 60 seconds with another ladder value and no decision changed, which is what the handoff says of that fixture; the delay study's checks at one delay |

## 5. Parity result (`kt parity`, run 2026-12-20, no network)

**Rerun on 2026-12-26 (Prompt 23):** the four wrapper files now hash to `5cf83661…889c`, because the parity
code (`holes.py`, `parity.py`) gained the ladder-hour rollover record below. The live files `chain.py` and
`worker.py` are byte for byte those of `7273a210…8147`. Complete run, 414 s, the same container: every
comparison below gave the same result again, and the new record passes. A server that imports the model
runs `kt-offline parity` on its own installed wrapper, so its record carries the new hash.

Wrapper `strategy-a-wrapper-3` (SHA-256 of the four wrapper files `7273a210…8147`), complete run, 267 s, in
the development container (Python 3.13.18, the strategy process in an empty network namespace, libraries from
the handoff's own lock). The run before it, of `strategy-a-wrapper-2` (`6e27ac2c…2132`), gave the same result
in two places: this container, and as the server's engine user in the container rehearsal of the server
(Python 3.13.14, the whole command without a network). Wrapper 3 has not been run in that rehearsal. What
wrapper 3 adds: R6's bounded memory, R9, the refusal of a second ladder listing for one event, and the frozen
contract check reported on request.

Synthetic scenario of the handoff: two adjacent made-up markets, 1,796 seconds, fed one second at a time.

| Comparison | Result |
|---|---|
| Per-second records | 1,796 of 1,796; 60 columns; **no divergence** |
| Values that must be identical (gates, reasons, sides, limits, quantities, seconds, counts) | all identical |
| Floating-point values | 8 of 60 columns not bit-identical (`f_rv`, `f_rviv`, `p_rv`, `p_rviv`, `S3`, `difference`, `edge_yes`, `edge_no`); largest difference 5.6e-16 against a tolerance of 1e-12 absolute / 1e-9 relative. Cause: one-row matrix products instead of the batch's many-row ones |
| Decisions | 326 of 326 orders; decision second, side, limit and quantity identical |
| Fills, one second (registered primary) | 326 orders, 287 with fills, 285 contracts; status, fill, cost, fee and arrival identical order by order |
| Fills, a quarter second / three seconds | identical (291 / 285 orders with fills) |
| Later change: Coinbase trade, ladder candle, index tick, late book delta | every earlier second identical; rows that differ match the reference's counts |
| Late hourly: a revised copy received 25 s later | ignored; no second changes |
| Late hourly: every candle 20 s late | no ladder value before arrival, nothing earlier changes; **203 orders instead of 326** on this synthetic scenario (section 4b has the whole table, 1 to 30 s) |
| Ladder read from order books through the connection runner (`tests/test_ladder_private.py`) | both markets: every second's decision and every order of the primary ledger identical to the handoff's expected output |
| Engine arithmetic | 67 limits as wire prices and 12 research fee cases identical |
| Engine loop end to end (`tests/test_strategy_a.py`) | hub → `LiveLoop` → isolated process: side, limit, quantity and reason identical at every second of both markets |

Unexplained discrepancies: **none**. Parity is not claimed from totals; the totals are not compared at all.

### Feed holes (R8)

The frozen passes begin again after a silence longer than one hour and write nothing for the seconds in
between. The handoff's scenario has no such silence, so synthetic records with holes were built from it and
run through the frozen batch code and through the live chain. These records are made-up numbers: they say
nothing about any market.

| Check | Result |
|---|---|
| Hole clock alone: 300 random message sequences (12,000 messages, 1,304 holes longer than the frozen hour, 1,973 gaps within two seconds of it) through the frozen passes and the chain | the same seconds written in every sequence; 0 differ |
| Every stream lost in the middle of a market for 95 minutes | 196,320 values compared, 0 unexplained; after the hole 329 of 329 orders identical |
| Kraken and Bitstamp lost in the middle of a market, the rest going on to the end of the hour | 144,900 values, 0 unexplained; after the hole 133 of 133 orders identical |
| A Kalshi hole 0.3 s longer than the frozen hour | 144,900 values, 0 unexplained: the chain begins again exactly where the frozen pass does |
| A Kalshi hole 0.7 s shorter than the frozen hour | 190,560 values, 0 unexplained: neither begins again; both write every second of the silence |
| Simulated fills on the markets with the same orders, at one second, a quarter second and three seconds | identical order by order in all four records |
| Negative control: the earlier, wrong hole rule (Kalshi's hole measured like a venue's) on the 0.3 s record | **fails as it must**: 161 values differ and 761 rows appear that research does not have |

**Differences that are explained, not hidden.** Two kinds of rows differ between the batch code and a live
process, and both come from the same fact: the batch code decides with hindsight which seconds a hole
swallows, and a live process cannot know a stream has gone quiet until it has been quiet.

* *Rows inside a hole.* The chain had already produced 1,218 rows that the batch code never writes (it
  withdraws them when the stream resumes). Six of them were eligible, all within 5 seconds of the first
  dropped second, and the rule decided an order at each: research has 64 orders for that market, the chain
  70. No other row inside a hole was eligible.
* *A venue still counted as fresh.* When Kraken and Bitstamp stop, the batch code drops their last five
  seconds at once; the chain still counts them as fresh for those seconds, as the rule's own 5,000 ms test
  says. 53 values over five seconds differ, and four decisions: research skips (no flow), the chain orders;
  65 against 69 orders for that market.

What this means live: in the first seconds of an outage the rule can decide up to about six one-contract
orders that the research ledger, with hindsight, does not contain. Nothing can remove that without
changing the rule or knowing the future. The pilot's own safeguard (any stream silent for 5 s is a fault,
section 6) ends the run at that point, and the orders are inside the caps like any other. The simulated
fill ledgers of those two markets are reported as not comparable rather than compared loosely.

### The ladder-hour rollover (R6 across two hourly events; Prompt 23)

The handoff's scenario has one hourly event, so the moment the ladder's event changes was not compared with the
frozen code. `holes.rollover` builds a record from the scenario and the same messages 30 minutes later under new
names, on the same connections: one Kalshi connection whose every subscription's sequence runs on, the venues'
connections going on, no hole, one listing poller. Markets A and B (closing 10:45 and 11:00) read the event
closing at 11:00; C and D (closing 11:15 and 11:30) read the one closing at 12:00, whose candles arrive from 10:56
while B still reads the 11:00 event to its close. Each market's first row reads the minute that ended at its open.
All made up.

| Check | Result |
|---|---|
| Per-second rows of the frozen batch code against the chain (`holes.rollover_check`, part of `kt parity`) | 3,592 of 3,592, 60 columns, 215,520 values, **0 unexplained**, no hole explanation used |
| Hourly event read by each market | A, B: 11:00; C, D: 12:00 (the frozen `frame_keys`) |
| Orders through the frozen arrival and fill code, three ledgers | the same orders in all four markets (192, 78, 208, 135); no divergence |
| Negative control: the chain holding one hourly event's candles at a time (the newest received) | **fails as it must**: 1,381 values differ, the first at 10:56 in B (`gate_has_ladder`) |
| The same record through the series run (listing, roll, subscriptions, runner, one strategy process, paper path; `tests/test_ladder_rollover.py`, private) | every second of all four markets and every order of the primary ledger identical to the frozen batch code's |

Not covered here: the ladder's own subscriptions and minute-end reads across an hour. The record hands the ladder
in whole, as research had its files. That path is `tests/test_ladder_hour.py`, with the scripted stand-in, not
Strategy A. Nothing here says anything about real feeds.

### The day boundary (R9)

The handoff's scenario lies inside one day. A synthetic record across the midnight of 2026-11-30 was built
from it (10,837 messages, 5,230 after midnight; made-up numbers) with four markets, one of them old enough
to be left behind. The frozen passes were run as research ran them, a day at a time with the frozen `save`
and `resume` between (the one place the parity process calls the frozen pickle: on a scratch file it wrote
itself a moment before, with no network). The chain was run straight through.

| Check | Result |
|---|---|
| Kalshi rows | 1,832 of 1,832 (932 after midnight), 166 columns each, **0 values differ** |
| Venue seconds (Coinbase / Kraken / Bitstamp) | 1,967 / 1,967 / 1,965, 0 differ |
| State after midnight: markets held, books, settlement averages, last-minute index values, contract check, market rows, connection counters | identical in all seven; `SYN15M-OLD-LEFT` left behind by both |
| Negative control: the chain without its day boundary | **fails as it must** (still holds the old market; five state items differ) |

What this does not show: a real day. The frozen loaders admit only the handoff's day label, so the chain
cannot be compared with the frozen batch code on real days; the fixture runs the frozen passes directly.

What parity does **not** show: that live inputs arrive as research assumed. The delay table in section 4b shows
how much the ladder's delivery time can matter on made-up input. Shadow mode has to measure the real delays, and
`kt ladder report` and `kt ladder revalue` are how it does.

## 6. Execution assumptions and engine safeguards

| Topic | Research | Engine |
|---|---|---|
| Order latency | 1 second, never measured | measured per order; the registered delay is used only for the replay ledger |
| Fee | 0.07·p·(1 − p), rounded up per order at $0.0001 (direct member) | reference ledger: `client.reference_order_fee`; actual: `fees.py` from the exchange's records. Kept apart |
| Margin | 2 cents after the modelled fee | preserved; the engine's reservation slack never enters the edge |
| Size | 1 contract, uncapped count | pilot caps of $5 per market and $5 total; the cap effect (the decisions the caps blocked) is reported apart from the all-cause difference |
| Blocks added by the engine (recorded, never altering a signal) | | section 6a: unhealthy feed (which includes an options input that is not current), decision more than 300 ms after its second, market not seen from its open, a hole in Kalshi's stream, hourly ladder not read whole, hourly ladder holding a strike in its first minute; plus every existing engine gate |
| Silence | a venue silent for 5,000 ms leaves the flow; the rule goes on with two fresh venues | pilot: **any** stream silent for 5 s is a fault and ends the run (`live.PILOT_SILENCE_MS`). Stricter than the rule; an execution safeguard the owner can change, not part of the strategy. The index channel inside Kalshi's stream has its own 5 s clock, because books can go on arriving while the index has stopped or was never granted (research: such a second is only ineligible) |
| An error message from the exchange | not a concept in research (the collector logs it) | a command was refused, so the connection is not what was asked for: feed unhealthy for as long as that connection is the current one (`RawHub.errors`); on the hourly ladder's connection its quotes are discarded (`pump.LadderFeed`) |
| Subscriptions | the collector's fixed texts (handoff, `live/feeds.py`, shipped as reference, never run here) | `sources.subscriptions`. The three venues: the collector's own texts less Coinbase's `ticker`, which the frozen pass ignores (compared by a private test that parses the collector's file as text). Kalshi: as its documentation gives them, one command per channel, only the channels the rule reads, with `use_yes_price` stated as `false` (today's default, announced to change). None has been sent to a host by this engine |
| Lost messages | a break in Kalshi's numbering is only counted | every book of the connection is forgotten; fresh snapshots of every open, permitted market are asked for on the same connection, bounded (10 s, 3 requests), then the connection is replaced; feed unhealthy until every book in doubt is back (D5, `roll.Subscriber`) |
| Restart | not a concept in research | a fault: the pilot ends for good, budgets never reset, the frozen ledger of an interrupted market is reported as unavailable |
| Where the frozen code runs | the research machine | a separate process with no network and no credentials; on the server a sandboxed unit under another user. The engine checks what the process reports before using it. One process prices every market (`client.Core`): a second is priced once, in order, and each market reads its own row (`client.StrategyA(market, core=…)`). A second asked for out of order, or a process that stops, ends decisions for every market for good |
| A run through midnight | one pass a day, state carried by the frozen `save` / `resume` | R9 (section 4). What the wrapper keeps is bounded: ladder candles 300 s, index 3,700 s, option trades 25 h, spot minutes 70 days, markets two days |
| Receipt stamp | "the receipt time of a message on the recording machine (its monotonic clock plus a per-run offset)" (STRATEGY.md 3) | `pump.SteadyClock`, built the same way; each message is stamped by the thread that read it from its socket, and the wall clock is carried beside it. A wall clock that moves more than 250 ms away from the timeline makes the feed unhealthy |
| What a second sees | "a message stamped exactly T is included; one stamped a nanosecond later is not" | `pump.Pump` decides T only after the timeline has passed T by 10 ms and every message stamped at or before T has been handed over, in stamp order across all sources. A message handed over later than that is moved to just after T, counted, and its delay kept (`late_handoffs`): research, reading the record afterwards, would have used it a second earlier. This cannot be removed, only measured |
| A second the process missed | every second has a row | every second is still decided, in order, so the rolling windows are whole; the 300 ms safeguard blocks what was decided late |
| Reconnection | the collector's own (its module is shipped as reference; not part of the rule): a connection that had lived 60 s is replaced at once, one that failed sooner after a doubling wait of up to 30 s, without a bound; after a break in Kalshi's numbering it asks for a snapshot on the same connection the collector's schedule (D8): a connection that had lived more than 60 s is replaced at once; otherwise a doubling wait from 2 s to 30 s, jittered ×0.7 to 1.3. Bounded here: given up for good after 30 attempts in a row without such a connection (about 13 minutes), after which the feed stays unhealthy until an operator restarts the process. Never asked again: a sealed window, a blocked host, an ended authorization, `KT_OFFLINE`, an HTTP 4xx answer (bad key, forbidden, rate limit). Keep-alives and silence limits as the collector's (D6, D7), counting only market data. A break in Kalshi's numbering is mended on the same connection when the fresh books come in time (D5); otherwise the connection is replaced. The hourly ladder's connection is checked the same way by `pump.LadderFeed` |

### 6a. Preliminary engineering settings (owner's instruction of 21 December 2026)

These are settings of this engine, kept as PRELIMINARY ENGINEERING SAFEGUARDS. They are not part of Strategy A,
they are not registered anywhere, and they cannot change the registered evaluation: the frozen ledger is computed
on the rule's own orders before any of them is applied, no trading result reaches either registered test, and the
research repository is never written to. Each can only block an order of the capped pilot and of its paper twin,
or hold back the pilot's preview. All of them are yours to change.

| Setting | Value | Where | What it blocks |
|---|---|---|---|
| Late decision | more than 300 ms after its second | `live.safeguards(max_decision_lag_ms=300)` | that second's order |
| Unhealthy feed | any stream silent for 5 s, a break in numbering, an exchange error, a clock step over 250 ms, an options input not current for 10 minutes | `live.RawHub`, `live.PILOT_SILENCE_MS` | every order while it lasts; in the pilot a fault ends the run |
| Market not seen from its open | | `live.safeguards` | every order of that market |
| Hole in Kalshi's stream | silent for more than an hour inside the market's life | `live.safeguards` | every order of that market |
| Hourly ladder not read whole | section 4b | `ladder.Coverage.block` | the orders decided on that minute's read |
| Hourly ladder holding a strike in its first minute | section 4b | `ladder.Coverage.block` | the orders decided on that minute's read |
| Healthy shadow before a pilot | the last 8 markets of the paper-phase shadow run, eight consecutive quarter-hours by close time (a market missing from the reports, one the 5 pm policy excludes included, breaks the run: `FIVE_PM_EXCLUSION.md`), the latest closed within an hour, each clean (a result, seen from its open, every second on a healthy feed, a frozen ledger, the ladder read whole in every second judged); at most one scheduled quarter-hour between the last of them and the pilot's market; every look-back of its decisions received unbroken by the pilot's own process (BLOCKED: no hand-over from the shadow run) | `pilot_live.HEALTHY_MARKETS`, `HEALTHY_WITHIN_S`, `INTERVENING_MAX`, `strategy_a/lookback.py` | the pilot's preview, run and arm; every decision |
| Spot minutes missing when the paper process starts | every one of them inside the last hour (the owner, 28 December 2026: "solely for entering a non-qualifying catch-up state") | `pilot_live.ENTER_WITHIN_S`, `entry_inputs`; the wait itself: `series.SeriesRun.hold_back`, `begin` | the paper process's start; let in, it begins no market until `observed_inputs` finds every minute |
| Ladder compared before a pilot | the comparison with published candles exists for each of those 8 markets, no strike handed to the rule lacks a published candle or a published quote, and no quote differs from the published candle (`LADDER_DIFFERENCES_ACCEPTED`, 0, provisional: a completed comparison alone never qualifies a ladder whose quotes differ; the tolerance is yours to set from the measured comparison) | `pilot_live.ladder_evidence` | the pilot's preview |

Every block is recorded with its kind (`live.SAFEGUARD_KINDS`), and its effect is measured apart from the caps':
each market's report, the shadow report's sums and the pilot's report carry `safeguard_blocks_by_kind` and
`frozen_minus_pilot_by_cause`, which splits the difference between the uncapped frozen ledger and the capped pilot
into "safeguard: <kind>", "blocked: <engine gate>", "sent by the pilot" and "not in the pilot's ledger", each with
the number of decisions, how many of them the frozen ledger filled, how many have an UNKNOWN frozen outcome (the
frozen code could not read the book: no figure, in no sum), and the frozen and pilot P&L. The causes add up exactly
to the difference between the two ledgers from ALL causes (`frozen_minus_pilot_all_causes`; `measure.by_cause`,
tested in `tests/test_ladder.py` and `tests/test_ladder_hour.py`). The CAP EFFECT is only the part of it on the
decisions the caps blocked (`measure.cap_effect`: "blocked: cap" and "blocked: pilot_stopped:cap"), stated apart;
the earlier wording here called the whole difference the cap effect, which it is not (`LAUNCH_CRITERIA.md`).
Seconds are counted too, whether or not an order was decided in them: seconds the ladder read was judged, was
whole, held a strike in its first minute, and seconds with a ladder value from a read that was not whole.

The whole path (raw messages, strategy process, safeguards, order engine, mock exchange, settlement,
three-ledger report) is exercised by `kt pilot rehearse` and `tests/test_pipeline.py` on the handoff's
synthetic scenario: the rule decides 192 orders in the first market, the capped pilot sends 8 before the
$5 cap ends it, the paper pilot and the mock agree on every one, and the account reconciles.

The pilot's LIVE run (`modes/pilot_live.py`) attaches the same sources as the shadow run and gives one owner-approved,
not-yet-open market the armed session beside its paper pilot; every other market of the series gets nothing. It changes
nothing in the rule: the strategy process, the wrapper and the safeguards are the shadow run's. It is exercised on fake
transports and the mock exchange only (`tests/test_pilot_live.py`, `kt pilot rehearse --stand-in --through-runner`), is
disabled in configuration, and has never met a host. One execution effect is its own: orders are sent from the thread
that decides seconds, so a second decided while an order is in flight is late and its signal is blocked by the 300 ms
safeguard and recorded.

The connection runner (`strategy_a/pump.py`) is tested in `tests/test_pump.py` on scripted connections and on
socket pairs inside the test process, never against a host. Driven through it message by message, the
approved Strategy A gives the same 192 orders and the handoff's own expected ledger for that market, row for
row, and the stand-in gives the same decisions, orders and fills as direct delivery. What that does not show:
how real connections behave (keep-alives, bursts, the venues' own disconnect habits), and how often a real
hand-over is late. Both are for shadow to measure.

The run over the whole series (`modes/series.py`: one hub, one strategy process, a market begun when the
listing first shows it and reported when the listing gives its result) is tested in `tests/test_series.py` and
by `kt shadow rehearse`. Through it the approved Strategy A decides both markets of the handoff's scenario as
the handoff's own expected output has them: 900 of 900 seconds in each, 192 and 134 orders, every order's
fill, cost, fee, arrival and flag as in the handoff's primary ledger, 94.7382 in total (synthetic numbers, not
a market result). The same run on the real sources (`series.live_run`, started by `kt shadow run`) attaches
each source behind its guard; tests drive it on fake transports, and it has never met a host.

Kalshi's WebSocket documentation was read on 2026-12-20 (`KALSHI_API_NOTES.md`). It changed five things in this
build: a read now waits 30 seconds, not 10 (the exchange pings only after 10 quiet seconds); a subscription with
no market is refused before connecting; the price format is stated in every book subscription; an error message
from the exchange and a silent index channel are faults. The field names the frozen parser reads in book,
trade and index messages are the documented ones.

## 7. Readiness by mode

| Mode | Blockers |
|---|---|
| Replay / parity | none (offline) |
| Pilot rehearsal (mock exchange) | none (offline) |
| BTC shadow, observe phase | the owner's permission (`paper`, or `blind` for a run whose results are sealed); a persistent host; the 5 pm exclusion is in force and shown in its preview (`FIVE_PM_EXCLUSION.md`: on each affected day the protected event and the four 15-minute markets that read it are never observed); the Kalshi read key with `production.read_enabled`; then the single-use observe authorization. It runs with these still open, and shows each in its status instead of assuming it: the socket adapters, the subscription commands, the listing and candle requests against their hosts; permission to use the index channel (`KALSHI_SUPPORT_QUESTION.md`; the preview names the channel). (Done, on scripted or fake connections: limited owner approval, verified parity, the connection runner, the market roll, the hourly ladder's subscriptions, the spot-minute record, the run from market to market and `kt shadow run`) |
| BTC shadow, paper phase | the observe phase's findings; the options input (rights; no poller is built, and there is no fallback); spot history (section 4a: 7 unbroken days before S3 exists); a verified KXBTC15M fee row (a market without one gets no paper pilot); then the single-use paper authorization |
| BTC pilot | all of the above, the pilot's live assembly (the series run with one owner-approved market and the real order engine: not built yet; its path is rehearsed on the mock exchange), a separate real-money approval of the model, healthy shadow, Stage A and a reconciled Stage B, verified KXBTC15M fee terms, separate owner arm |
