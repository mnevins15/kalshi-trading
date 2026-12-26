# Data sources for Stage C (BTC shadow and pilot): rights, access, blockers

Status 2026-12-20, with additions of 2026-12-21 (the options specification, the inquiry drafts, the history
mode). Compiled from the private handoff (which names every input exactly; see `MAPPING.md`),
vendor documentation and web search results. **No feed was connected, no vendor or exchange was contacted,
nothing was bought.** Statements about terms are from public pages and search summaries, not legal advice,
and several could not be read in full; each is marked. The adapters exist in
`src/kalshi_trading/strategy_a/` and are tested on synthetic input and the handoff's synthetic scenario only.

| # | Input (handoff name) | Source and host | Access for a US individual | Status |
|---|---|---|---|---|
| 1 | KXBTC15M book and trades | Kalshi WebSocket, `external-api-ws.kalshi.com`, authenticated | your Kalshi API key, read scope | adapter built; no rights issue found |
| 2 | Hourly BTC ladder quotes | Kalshi books for the hourly event, same socket | same | built. The handoff says a live system must read the hourly books itself at each minute end (research used candles); this is replacement L2 in `MAPPING.md` |
| 3 | BRTI index seconds (strike, settlement average) | Kalshi's authenticated `cfbenchmarks_value` channel | same key | built; **permission question below** |
| 4 | Signed spot trades | Coinbase `ws-feed.exchange.coinbase.com` (`matches`), Kraken `ws.kraken.com`, Bitstamp `ws.bitstamp.net` | public market data, no account | built; the subscription texts are the research collector's own (shipped in the handoff as reference), but this engine has never met the hosts. What each venue's terms are reported to say, and the question that would settle this use, are in `DATA_RIGHTS_INQUIRIES.md` (drafts 2 to 4; not sent) |
| 5 | One-minute spot candles (realized volatility, 7-day and seasonal means) | Coinbase REST candles `api.exchange.coinbase.com`, and minutes built from the trade feed | public | built, never sent to the host (L1 in `MAPPING.md` 4a: the record is the venue's candle history; only the minute just ended is built from trades, and only when the trade numbers show nothing was missed). The request is unverified against research's fetcher, which the handoff does not ship |
| 6 | Option trades with IV, index price and block flag | Deribit public trades | **blocked: rights unresolved** | adapter refuses to open; model cannot arm |

## BRTI (items 3 and owner questions 3 and 5)

**Buying it directly.** CF Benchmarks licenses BRTI; real-time API keys are issued under a licence and
historical values need a separate permission. There is **no public price list**: pricing is by quote, and
commercial index licences of this kind are normally priced for institutions. To request a quote (not done):
the "Contact" / licensing enquiry form on cfbenchmarks.com (BRTI page), stating use case "non-display,
internal, automated trading by one individual, real-time BRTI, no redistribution". CME Group also distributes
BRTI in its market-data feeds; that route means a CME data licence plus a distributor and is not cheaper for
one person.

**Using the copy Kalshi already sends.** Kalshi publishes CF Benchmarks values to authenticated members on its
`cfbenchmarks_value` WebSocket channel, and Kalshi settles these markets on BRTI. What I could establish:

* The channel is part of Kalshi's member API, so receiving it needs only your API key.
* Kalshi's Developer Agreement (v1.1, read in full on 2026-12-20 from Kalshi's public documents; undated, and
  the current copy on kalshi.com could not be opened from the build session) limits use of the API to
  "facilitating a members own trading on the Exchange" (section 3), forbids storing API data "except for
  purposes of facilitating your own trading on Kalshi" and forbids sharing it with third parties without
  Kalshi's written authorization (3.1). Using the index value inside your own process to decide your own
  Kalshi orders fits that wording; storing it for the engine's own records does too.
* The agreement says nothing about CF Benchmarks or any other licensor's data. I found **no explicit
  statement** from Kalshi or CF Benchmarks that receiving BRTI through Kalshi carries a CF Benchmarks licence
  for automated (non-display) use.
* Two other clauses matter to this engine. Section 3.5 forbids using the API to monitor the "availability,
  performance, or functionality" of Kalshi's services "or for any other benchmarking or competitive
  purposes": the engine times only its own requests, for its own limits (`PRODUCTION_SETUP.md`). Section 4.3
  requires bounded retries with backoff: the engine never retries a write at all and does not retry reads
  automatically. Sections 4.1.3 and 4.4 let Kalshi contact you about your API use and audit it.

Conclusion: it is **plausible but unconfirmed** that the Kalshi channel is sufficient without a separate
subscription. It is not something engineering can settle. One written question to Kalshi support would close
it. The draft, with where to send it, is `KALSHI_SUPPORT_QUESTION.md`; **it has not been sent** (that is
contacting a third party, so it is yours to send). Do not publish or share the values in any case.

Technical caveats independent of rights: whether the channel delivers BRTI once per second without gaps is
unmeasured and not stated in Kalshi's documentation (the model needs every second of the strike and settlement
windows); the adapter treats a missing second as missing and the model's own rules then skip or void. This can
only be measured after release.

What Kalshi's documentation does say about the channel (read 2026-12-20, `KALSHI_API_NOTES.md`): it is
subscribed by index name; "A successful `subscribe` response alone does not confirm that a requested index is
available", and a key without access to a restricted feed gets an error. So whether your key receives BRTI is
only known once values arrive. The engine therefore watches the index on its own clock: no value for 5 seconds
is a fault even while books arrive, and an error message from the exchange is a fault.

## Deribit options input (item 6 and owner question 4)

The full treatment is `OPTIONS_ADAPTER_SPEC.md`: what the frozen rule reads from each trade, what a compliant
source must offer, how the engine stays blocked, the adapter part by part, the acceptance run, and the routes.
In short:

* The research side confirmed (owner, 21 December 2026) that Deribit was read as history only. Live access is
  not assumed, and this engine has never contacted a Deribit host.
* Deribit does not accept US residents; the United States is on its restricted list. Its terms as reported
  limit Market Data and Derived Data to personal use and send any other use to written approval. Whether
  public, unauthenticated market data may be read from the US, and whether deciding one's own orders on
  another venue is "personal use", is **not established**.
* Deribit has been a Coinbase company since August 2025, and its API documentation is now also published on
  Coinbase's developer site. Coinbase reports access for eligible US institutions since autumn 2026 and says
  US retail access is coming; none was found as of 21 December 2026. Whether that opens a lawful route to the
  trade data for a US individual is a question for Coinbase (draft 2 in `DATA_RIGHTS_INQUIRIES.md`).
* Vendors: none is confirmed to deliver the registered input (every option trade with the venue's own implied
  volatility, the index at the trade and the block-trade identifiers, within 60 seconds, with rights for this
  use). A correction to the earlier version of this file: **Tardis.dev offers no hosted real-time feed**; its
  real-time tool connects the user directly to the exchange, so it is a historical source only. Coin Metrics,
  Amberdata and Kaiko publish option trades; whether their volatility and index figures are Deribit's own is
  the first question for each (`OPTIONS_ADAPTER_SPEC.md` section 7). No price was requested.

Rules that apply whichever is chosen: the same rows from another carrier are a change of *adapter*, to be
shown equal by its own acceptance run; a vendor's own volatility surface or any other derived substitute is a
change of *model input* and is not permitted for the frozen strategy. Until one route is cleared in writing,
`sources.SOURCES["deribit"]` stays BLOCKED, the hub reports unhealthy, and the model stays unarmed. There is
no fallback to the realized-variance value, the two-source variant or the plain-value control.

## Historical warm-up

* The model's volatility inputs use 7 days of complete one-minute history, and the seasonal term uses up to
  56 days. A single missing minute makes the 7-day mean undefined for 7 days (measured on the wrapper).
* December 8–28 data may never enter this repository (the engine refuses 7 to 29 December). So the history
  holds only minutes dated outside the protected window, fetched after the release acknowledgment.
  **Owner decision, 21 December 2026: the full 63-day history, through a separately authorized backfill.**
  `kt backfill` (`MAPPING.md` 4a) asks Coinbase Exchange's public candle history afresh, after release, under
  its own single-use authorization, and records the owner's statement of the data permission it relies on.
  The question that would settle that permission is drafted in `DATA_RIGHTS_INQUIRIES.md` (not sent). Nothing
  is fetched before release, and nothing of research's collector or recordings is ever read. Coinbase's
  documentation is reported to allow 10 public requests a second per address; the mode sends one every two
  seconds and stops when the venue says it is too fast.
* Research used exchange candles. The engine uses the same history for every finished minute and builds only
  the minute just ended from trades (L1, `MAPPING.md` 4a); each such minute is later compared with the
  history's copy and the differences are counted.
* The frozen clock reads the 63 whole days before today (7 days of means, each day's profile from the 56
  before it) and the one minute before them. The protected window can never be filled in, so that history
  first exists on **4 March 2027** (the 63 days from 3 March, the minute before them from 4 March). The
  pilot's history gate waits for it; a shadow run may run earlier, on a profile that rests on fewer days than
  research's, and says so.

## The observe phase: how the open points above get measured

After the release acknowledgment, and not before, the read-only shadow run can be armed in its **observe**
phase (`RUNBOOK.md` section 4, `SERVER_SETUP.md` step 10). It reads items 1 to 5 and never opens item 6. It
keeps counts only: no decision, no paper order, no profit and loss. What it settles is what this file could
not:

* whether your key receives the index values at all, and whether a value arrives for every second of the
  strike and settlement windows (the listed strike and settlement value are compared with the ones computed
  from the received seconds, market by market);
* whether each host accepts the subscription and history requests as written from its documentation;
* how the minutes built from the trade stream compare with the venue's candle history;
* how long the strategy process takes at each minute boundary on the server.

Three things about it are yours to decide, and the preview states each before anything is armed.

* The run reads the index channel of item 3 while the permission question is still open: the preview names
  the channel and says the question has not been sent.
* The run reads Kalshi's API for a period in which no order is placed. Kalshi's Developer Agreement limits API
  use to "facilitating a members own trading on the Exchange" (section 3). Checking your own program's inputs
  before it trades reads as that; question 8 of the drafted message asks Kalshi to confirm it.
* The candle history begins at the release acknowledgment unless you give `--history-from` an earlier time; it
  can never begin, or be filled in, inside the protected window.

## Data grants per source and use (Prompt 23): what each missing grant blocks

No permission is assumed. A public endpoint, a connection that opens or an answer of HTTP 200 is never evidence of a
right to use the data. The owner records each right they have checked, per source and per use, with the basis
(which agreement or written answer, its date, what it covers): `kt data-grant SOURCE --use USE [--use USE...]
--basis "..." --by "..."`. There is no wildcard and no blanket override; a later grant replaces the earlier one; `kt
data-withdraw SOURCE --by "..." --why "..."` withdraws it. `kt status` shows the uses on record per source, never the
basis. The engine does not verify a right: the grant is the owner's own record, and it opens nothing by itself (the
release, the model, parity and every authorization still apply). Deribit cannot be granted while its host is blocked
in this build: a grant never lifts a block.

Where it is checked (`guards.grant_problem`, `guards.grants_hold`, `series.source_check`, `series.data_rights_for`):
before a run starts (refused before any process, folder, connection, listing, signature or request), at every
connection and every request of each source (read afresh from the control ledger's file, after the release), and every
second by a running run (`SeriesRun.tick`). A withdrawal refuses the source's next connection or request and ends a
run within a second. Tests: `tests/test_data_rights.py`.

| Source (`guards.DATA_SUBJECTS`) | What it covers | Read by |
|---|---|---|
| `kalshi` | Kalshi listings, order books and candles of KXBTC15M and KXBTCD | the 15-minute stream, the listings, the hourly ladder's stream, its listing and its candle comparison |
| `brti` | the CF Benchmarks index as published on Kalshi's `cfbenchmarks_value` channel | the 15-minute stream (the index channel is on the same connection, so opening it needs both `kalshi` and `brti`) |
| `coinbase` | Coinbase Exchange BTC-USD trades and book, live | the Coinbase stream |
| `coinbase_candles` | Coinbase Exchange BTC-USD one-minute candles | the run's candle history and `kt backfill` (its own subject, so history can be granted apart from live use) |
| `kraken` | Kraken BTC/USD trades and book, live | the Kraken stream |
| `bitstamp` | Bitstamp BTC/USD trades and book, live | the Bitstamp stream |
| `deribit` | Deribit BTC option trades | the options input; **cannot be granted in this build** |

| Phase or command | Use it needs | Sources it needs | Without a grant |
|---|---|---|---|
| `kt feed-check` | `diagnostic` | any subset | a source without it is never attached, opened or asked, and is named in the report (`sources_left_out_without_a_grant`); with none granted it is refused. It qualifies nothing either way |
| `kt shadow run`, observe phase | `observe` | `kalshi`, `brti`, `coinbase`, `coinbase_candles`, `kraken`, `bitstamp` (and `deribit` once its adapter is enabled) | refused before anything starts, every missing grant listed |
| `kt shadow run`, paper phase | `paper` | the six above and `deribit` | refused (the disabled options adapter is refused first; `deribit` cannot be granted) |
| the paper run as the pilot's feed owner, and the pilot's own live run | `paper` and `pilot` | all seven | refused |
| `kt backfill` preview, arm and run (and the warm-up exception, which runs through it) | `history` | `coinbase_candles` | refused at preview, arm and run; a withdrawal stops the next request |
| Stage A and Stage B (KXFED, unrelated, not BTC data) | none | none | not gated by data grants; their own gates apply |

Owner checks before any grant (none is recorded by this engine, and none is assumed):

* `kalshi`: Kalshi's API and developer terms for automated use of KXBTC15M and KXBTCD market data in your own trading.
* `brti`: the scope of Kalshi's reported approval of the index channel's use (owner-reported, not seen by this engine):
  record its wording and date as the basis. Fees, channel entitlement, field semantics and timing remain separate checks.
* `coinbase`, `coinbase_candles`: the scope of Coinbase's reported permission (valuation, model validation, historical
  candles, live use). The project's date restrictions are separate from that scope and stay in force: no grant lifts
  the December 8-28 seal or the 5 pm exclusion, and no grant adopts the Coinbase-only warm-up exception.
* `kraken`: Kraken's terms for public market data used by a New York resident.
* `bitstamp`: Bitstamp's terms for an individual's use of its public data.
* `deribit`: no documented permitted route for a US user; the adapter stays disabled and its host blocked. A
  permitted route needs a reviewed change (`docs/OPTIONS_ADAPTER_SPEC.md`).

## Ohio: what each source must show, and which check shows it (Prompt 23)

Three separate kinds of evidence. None stands in for another:
* **Connectivity, diagnostic only** (`kt feed-check`): one bounded, read-only look, after release and a diagnostic
  grant. It reports per-source counts, receipt lag, gaps, disconnections, recoveries, stale time, missing fields and
  the first blocking reason. It qualifies nothing, stores no approval and never holds the execution key. Raw data
  never leaves the run.
* **Observed qualification**: the observe-phase shadow run's own records. That is eight consecutive clean markets,
  each seen from its open with every look-back received unbroken, and the ladder's comparison with the published
  candles clean. The paper phase then needs its own eight. Only those runs produce it.
* **Execution**: only the pilot's orders, through the isolated sender. Stage B on an unrelated market is the only
  evidence of execution before then.

| source | before any request | the feed check must show | the observe record must show | state in this build |
|---|---|---|---|---|
| Kalshi KXBTC15M books, and the roll from market to market | release; grants for kalshi and brti | messages received, sequence unbroken (a gap leads to a snapshot), each quarter-hour's market listed and subscribed | each market seen from its open, priced, healthy every second | built; untested against the host |
| KXBTCD hourly ladder: ten strikes, the preceding minute, the later candles | the same; the protected 5 pm event never asked for | strikes listed and subscribed, books whole at each minute's end, refused tickers counted | the ladder read whole; the comparison with the published candles has no difference (none accepted) | built; untested |
| BRTI through Kalshi's index channel | grants for kalshi and brti | index messages, gaps, stale time | the strike's and the settlement's 60-second windows whole | built. Owner-reported approval from Kalshi; units, rounding and the scope of the entitlement unverified |
| Coinbase trades and book | coinbase grant | counts, receipt lag, sequence | 30 s of flow unbroken before each decision | built; untested |
| Kraken trades and book | kraken grant | the same | the same | built; untested. Terms for a New York resident not read |
| Bitstamp trades and book | bitstamp grant | the same, and the venue's reconnect requests | the same | built; untested |
| Coinbase minutes | coinbase_candles grant; the backfill's own authorization for history | minutes on hand, minutes missing | the seven-day window (6 January) and the 63 days (4 March) | built; untested |
| Options | **no permitted route**: Deribit's host is blocked and the adapter disabled | never opened | never shown, so the paper phase cannot be armed | **BLOCKED** |

A source counts only once the evaluator has read it. Its receipt, freshness and valid fields alone are not enough:
the feed check names a source that was received but never reached a decision. A connection that opens is never
evidence of a right, and a right is never evidence that the data is whole.

## What blocks arming, in order

1. Release acknowledgment (owner, after the 30 December read). Nothing below can even be measured before it.
2. Options input rights (owner decision on route; possibly paid).
3. BRTI permission through Kalshi (one written confirmation).
4. Warm-up history (time).
5. Model approval and the handoff's own scope: its manifest grants "research and paper trading only" and
   states it gives no authority to place orders or release a model for production. Real-money use of this
   model is a decision the research side has not yet made; see the approval summary.
