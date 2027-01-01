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
only be measured by an observe run.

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
  holds only minutes dated outside the protected window, fetched under the owner's permission for `history`.
  **Owner decision, 21 December 2026: the full 63-day history, through a separately authorized backfill.**
  `kt backfill` (`MAPPING.md` 4a) asks Coinbase Exchange's public candle history afresh, under that permission and
  its own single-use authorization, and records the owner's statement of the data permission it relies on.
  The question that would settle that permission is drafted in `DATA_RIGHTS_INQUIRIES.md` (not sent). Nothing
  is fetched without them, and nothing of research's collector or recordings is ever read. Coinbase's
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

Once its permission is given, and not before, the read-only shadow run can be armed in its **observe**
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
* A run asks for the candle history from the moment its permission began, never for earlier minutes; `kt backfill`
  asks for those, under the permission for `history`. Neither can begin, or be filled in, inside the protected window.

## Data grants per source and use (Prompt 23): what each missing grant blocks

No permission is assumed. A public endpoint, a connection that opens or an answer of HTTP 200 is never evidence of a
right to use the data. The owner records each right they have checked, per source and per use, with the basis
(which agreement or written answer, its date, what it covers): `kt data-grant SOURCE --use USE [--use USE...]
--basis "..." --by "..."`. There is no wildcard and no blanket override; a later grant replaces the earlier one; `kt
data-withdraw SOURCE --by "..." --why "..."` withdraws it. `kt status` shows the uses on record per source, never the
basis. The engine does not verify a right: the grant is the owner's own record, and it opens nothing by itself (the
release, the model, parity and every authorization still apply). Any grant may end at a time the owner names
(`--expires 2027-01-05T00:00Z`): from then on it covers nothing, as if withdrawn. While Deribit's host is blocked in
this build its data can be granted for one use only, the feed check's `diagnostic`, and only with the regions the basis
covers and an expiry at most seven days away (the options route, below): a grant never lifts the block for observe,
paper or pilot use.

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
| `deribit` | Deribit BTC option trades | the options input. In this build **only for `diagnostic` use (the plain feed check's options route) and for `health` use (`--options-health`)**, each behind a switch of its own that is off by default, with `--region` and `--expires` (both below) |

| Phase or command | Use it needs | Sources it needs | Without a grant |
|---|---|---|---|
| `kt feed-check` | `diagnostic` | any subset (the options venue only on its route) | a source without it is never attached, opened or asked, and is named in the report (`sources_left_out_without_a_grant`, and `source_states` with the reason); with none granted it is refused. It qualifies nothing either way |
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
* `deribit`: no documented permitted route for a US user; the adapter stays disabled and its host blocked. Before
  any route is used, even the feed check's: written permission that names diagnostic use, from a server in Ohio
  (US-OH), by a US person. A permitted route for observe, paper or pilot use needs a reviewed change
  (`docs/OPTIONS_ADAPTER_SPEC.md`).

The owner's feedback (Prompt 24): test the existing feeds where permitted before considering replacements. A
successful response proves connectivity only. Nothing here infers a grant, overrides a restriction or replaces a
provider.

### The options route (Prompt 24): a diagnostic of a permitted options source, default off

One of the two ways in which this build can open the options venue. This one is for the plain `kt feed-check` alone. The
health check below has a switch and a grant of its own, and neither way opens the other. It opens nothing until all of
these hold:
1. `[options_diagnostic] enabled = true` in `/etc/kt/local.toml`. The default is false, and a value that is not
   exactly `true` is refused.
2. The server's region, declared there as an ISO 3166 code: `server_region = "US-OH"`.
3. The owner's permission for `diagnostic` (`kt permit give diagnostic ...`).
4. The owner's grant: `kt data-grant deribit --use diagnostic --region US-OH --expires <at most 7 days on>
   --basis "..." --by "..."`. Its region must cover the server's, so `US` or `US-OH` covers `US-OH` and `US-NY`
   does not.

The check (`series.options_route_check`, then `guards.route_holds` and `guards.require_route`) runs before anything is
built, again at every connection and request, and every second while the feed check runs (`SeriesRun.route_rights`).
A withdrawal, an expiry or a region that no longer covers the server ends the check within a second, and nothing more
is asked.

What it does not do:
* `deribit.ENABLED` stays False and the host stays in `sources.BLOCKED_HOSTS`.
* An observe, paper or pilot run handed the route is refused (`the options route is the feed check's alone`), and
  without it they refuse the options input as before.
* Nothing moves a diagnostic on to observing or trading.
* The feed check never holds the execution key and earns no qualification.

Tests: `tests/test_options_route.py`, all on fake transports.

### The options health check: `kt feed-check --options-health` (built offline, never run)

Does Deribit's own public API answer this server, and with what the adapter needs? It looks at the adapter's two
routes alone, for at most 900 seconds: the WebSocket stream, and the history over HTTP (a 24-hour start, then the
five-minute updates). It shows counts and one outcome for each (`modes/options_diagnostic.py`,
`tests/test_options_diagnostic.py`).

* **Its gate is its own.** All of these, or it opens nothing:
  1. `[options_health] enabled = true` in `/etc/kt/local.toml`, with its own `server_region = "US-OH"`. The default is
     false, and a value that is not exactly `true` is refused.
  2. Your grant: `kt data-grant deribit --use health --region US-OH --expires <at most 7 days on> --basis "..." --by "..."`.
     `health` means: the venue's two public routes looked at alone, counts and times, no key, no model, nothing kept. It is
     accepted for `deribit` and for no other source. A new grant of a source replaces its earlier one, so an owner who wants
     this check and the options route names both uses in one grant.
  3. Your permission for `diagnostic` (`kt permit give diagnostic ...`).
  4. `[production] read_enabled = true`, a stated basis, no shadow run, and the STOP switches set (which ones are looked
     at: `docs/RUNBOOK.md`).

  The options route's switch and its `diagnostic` grant do not open this check, and these do not open that route. Another
  source's grant opens nothing here, and this one opens no other source.
* **It is less than a plain feed check.** It loads no key, model, parity, strategy process or other source, and drops what the
  adapter would hand to the rule. A plain `kt feed-check` with the route on does hand the option trades to the
  strategy process. Where the venue's written answer leaves out strategy outputs, it covers this check and not that one:
  grant `health` alone.
* **It keeps nothing it received.** It prints its counts and writes no file of its own. No gate reads them.
* **It asks at most 600 times in all**, at least 0.25 s apart, and stops asking at a refusal, a rate limit or a history
  it cannot read. 900 seconds on a quiet day take 30 requests: the instrument list, 25 windows of at most an hour, 3
  updates, and one last read 30 seconds before the end, so that the stream can be compared up to 60 seconds before the end.
  An hour that holds more than 1,000 trades is read in halves, and halved again until each part fits. Spread evenly, more
  than 1,000 trades take 3 requests, more than 2,000 take 7 and more than 4,000 take 15. Trades close together take more:
  1,001 within one minute can take 13.

| Outcome | What it rests on |
|---|---|
| `usable for diagnosis only` | it ran its whole time. The stream: confirmed, at least 5 trades, and every on-screen trade that the history holds for its time came on it, none more than 60 s late; the line says how many were compared and up to when. The history: its start and every update judged in hand by their grid time, no trade number missing, most on-screen trades with the values the frozen screen keeps, and the adapter ready and healthy at the end |
| `refused for the place it was asked from` | the server SAID so: one sentence with a word of refusal, one place, and a word to or of the asker ("you", "your", "from ..."). The venue's own error, a closing message and a text on the stream are said to this asker alone and need no such word. Or Cloudflare's country-ban number, 1009 |
| `refused, no word for a place recognised` | any other refusal. A bare 401, 403 or 451 is one. Whether the place is the reason is unknown: no page found says how this venue words a refusal, so a wording can go unrecognised |
| `rate limited` | HTTP 429, the venue's error 10028 or 10066, or the words for it ("too many requests") in an answer, a closing message or a text on the stream |
| `outage or no answer` | no connection, a timeout, TLS, an answer that breaks off on its way, HTTP 5xx, a "try again" code, a dropped connection |
| `incomplete subscription` | never confirmed, confirmed without the channel, or on-screen trades missed or more than 60 s late |
| `incompatible data` | a field, a page or the instrument list not in the form or the unit the adapter reads, or most on-screen trades without the values the frozen screen keeps; it names which |
| `incomplete history` | the start, an hour, an update or an on-screen trade missing or too late, or an expiry that cannot be settled from what may be read |
| `undetermined` | too little was seen: silence, only empty answers, nothing to compare the stream with, trade numbers still missing at the end, an early end, no venue time in the answers, clocks more than a second apart, or a refusal that mentions a place without saying that it is the asker's (the check ends there as at any refusal) |

Silence, an empty page and a failed connection are never a refusal for a place. An answer is never a right. The check
does not show that the history is complete. Trade numbers (`trade_seq`, per instrument) that came on neither route are
counted in its line. No page found documents that these numbers run without a gap, so a missing one can be a trade the
history lost or a block trade not published yet, and the check cannot tell which. The units of the index price and of
the size are not checked. After any refusal or rate limit nothing more is opened or asked.

From a diagnostic to the pilot, each step separate, none automatic:
1. The owner's written permission (geography and use).
2. `kt feed-check --options-health`, under its own switch and the `health` grant.
3. `kt feed-check` with the options route on, under that route's switch and the `diagnostic` grant.
4. Owner review of both reports (the plain check's `source_states`).
5. A reviewed code change that enables the adapter (`deribit.ENABLED`, the host's block) for the permitted route.
6. Grants with regions for `observe`, `paper` and `pilot`.
7. The observe phase with all seven sources, until eight consecutive clean observed markets show the options input
   current every second.
8. The paper phase and its own eight.
9. The pilot's separate arm.

THE MISSING FACT, which only the owner can supply: a documented permission from the options provider, covering
diagnostic use (and later observe, paper and pilot use) from a server in Ohio by a US person. Everything else up to
step 5 is built and tested offline.

## Ohio: what each source must show, and which check shows it (Prompt 23)

Three separate kinds of evidence. None stands in for another:
* **Connectivity, diagnostic only** (`kt feed-check`): one bounded, read-only look, under your permission for it and a diagnostic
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
| Options | **no permitted route**: Deribit's host is blocked and the adapter disabled. The feed check's options route and the health check can open it for diagnosis only, each with its own switch and the owner's region-bound, expiring grant | with the route on and its grant: the stream's trades and their fields, the start-up load, open faults; `--options-health`, under its own: one outcome for each of its two routes | never shown, so the paper phase cannot be armed | **BLOCKED** for observe, paper and pilot; diagnostic route built, default off |

A source counts only once the evaluator has read it. Its receipt, freshness and valid fields alone are not enough:
the feed check names a source that was received but never reached a decision. A connection that opens is never
evidence of a right, and a right is never evidence that the data is whole.

**The feed check's verdict per input** (`source_states` in its report, `feed_check.source_states`). Each of the twelve
inputs it names is in one state:

| state | meaning |
|---|---|
| `disabled` | not attachable in this build or configuration (the options venue while its route is off) |
| `ungranted` | no grant for diagnostic use holds: none, withdrawn, expired, or naming no region that covers the server. Never opened or asked. Also a grant lost while running |
| `untested` | attached, but no evidence either way: a poll with nothing due (never asked), a stream that never came up, whole data but too little of it to judge (the provisional minimums below), or (Kalshi's book) the frozen reader's reading was not established |
| `denied` | the venue refused it: HTTP 401, 403 or 451, or a refused subscription with nothing received |
| `transient fault` | it failed to connect or answer, was rate limited or gave up |
| `incomplete or stale` | data came, but a required field was missing, a silence ran past its limit, Kalshi's numbering broke, the frozen fill reader could not read Kalshi's book text as it was received, or the options record has an open fault or never finished its start-up load. Also a stream that came up and sent nothing |
| `usable for diagnosis only` | whole and on time for the whole check, enough of it to judge, and (Kalshi's book) read by the frozen fill reader as received. It qualifies nothing, and a later run judges its inputs afresh |

`reachability` (was it reached) and `data_quality` (what came) are reported separately, and neither is a right.

Four readings changed after `7b656aa` (Prompt 27). A report of `7b656aa` or an earlier build is read with these limits:
* **Never asked.** The two candle inputs and the options history are asked only when something is due. When nothing
  was, that build still said `usable`; now it says `untested`, "never asked" (`polls_with_nothing_due`).
* **A set granted in part.** The check's own result counted the sources left out as a fault, so it could never succeed
  (exit 3). Now it is judged on the sources it attached. The run's own health is unchanged: it needs them all.
* **A refused subscription.** Only the options venue's was called `denied`; every other showed as a stream that came
  up and sent nothing. Now recognised: Kalshi's error answer, with its number (a refusal of the index channel is the
  index's alone, so a missing BRTI entitlement is told from a fault of the books); Kraken's documented
  `success: false`; Coinbase's `type: error` and Bitstamp's `bts:error`, whose exact form is **unverified**. With
  nothing received the input is `denied`; with data, `incomplete or stale`. A refusal in a form the check does not know
  still shows as a stream that came up and sent nothing.
* **A polled input that failed later.** A listing or a candle request that was refused or failed after one good answer
  showed so in its state, but did not stop the check from succeeding (exit 0). Now it does.

**Enough to judge (provisional minimums, `feed_check.ENOUGH`).** Counted in the run, each input by itself: Kalshi's
15-minute books 1 snapshot and 20 changes; the index 30 ticks; the hourly ladder 1 snapshot; Coinbase 20 trades;
Kraken and Bitstamp 10 trades each; the options stream 5 trades. An input below its minimum is `untested`, never
passed and never failed. The remedy is a longer run (`--seconds`), not a lower bar. Zero messages never make a
healthy stream.

**Kalshi's book text and the frozen reader (`kalshi_book` in the report).** The check counts each book change's
exchange stamp `msg.ts_ms` as valid, absent or invalid, and each snapshot's `sending_ts_ms`. After the feeds are
closed it hands the first messages of the stream, exactly as received, to the frozen fill reader with no order,
and reports whether the seconds that sample should make readable were readable. `docs/LAUNCH_CRITERIA.md`,
"What reaches the frozen book reader", says which text shapes the frozen reader can read.

**The check's own result (`diagnostic_result`).** `success` means every attached stream was `usable for diagnosis
only`, no polled input was refused or failed, and, with Kalshi's books attached, the frozen reader's verdict was
`readable`. With Kalshi left out nothing measures this machine's clock against an exchange's, and the report says so
(`health.clock_offset`). It is not eligibility.
`not_attached` names the inputs it never looked at, for want of a grant or because this build cannot open them.

The inputs: `kalshi` (KXBTC15M books), `kalshi_index` (BRTI on the same connection), `kalshi_rest` (the 15-minute
listing), `kalshi_hourly`, `kalshi_hourly_rest` and `kalshi_hourly_candles` (the KXBTCD ladder, its listing and its
published candles), `coinbase`, `coinbase_candles`, `kraken`, `bitstamp`, `deribit` and `deribit_history`. **Kraken
futures is not an input**: the rule's flow is the three spot venues' (frozen `e014/features.py`: `SPOT = ("cb", "kr",
"bs")` makes `c_F_30`, the flow the gate reads), so nothing here attaches it.

**Ohio checklist for the feed check** (under the permission for `diagnostic`, per source, with a grant for diagnostic use):

| input | fields the reference reads (a message without one is counted: `feed_check.REQUIRED`) | stamp compared with receipt | gaps and silence | threshold |
|---|---|---|---|---|
| `kalshi` | `orderbook_delta`: market_ticker, side, price_dollars, delta_fp; `orderbook_snapshot`: market_ticker; `trade`: market_ticker, count_fp, yes_price_dollars | `sending_ts_ms`; and each change's own `msg.ts_ms`, counted valid, absent or invalid | numbering breaks, snapshots, recoveries; the frozen reader's reading of the text | silence 5 s (`live.PILOT_SILENCE_MS`); the frozen reader's verdict `readable` |
| `kalshi_index` | `cfbenchmarks_value`: data | `sending_ts_ms` | silence | 5 s |
| `kalshi_hourly`, its listing and candles | as `kalshi` (books only); strikes listed; candles per minute | `sending_ts_ms` | refused tickers, numbering breaks | the ladder comparison: zero differences accepted |
| `coinbase` | `match`: price, size, side, time; `l2update`: changes; `snapshot`: bids, asks | `time` | silence | 5 s |
| `kraken` | `trade`: price, qty, side | the book's `timestamp` | silence | 5 s |
| `bitstamp` | `trade`: price, amount, type; `order_book`: bids, asks, microtimestamp | the book's `microtimestamp` | silence, the venue's reconnect requests | 5 s |
| `coinbase_candles` | minutes on hand and missing | none | every required minute present | the trailing seven days (10,080 minutes, a rolling window) and the 63 whole UTC days before the day, with the minute before them |
| `deribit`, `deribit_history` | `trade`: timestamp, iv, index_price, amount, instrument_name, direction, trade_id, trade_seq | `timestamp` | the record's open faults; gaps after a reconnect | the start-up load complete. The units of `iv` are unverified |

The feed check never shows a decision. Evidence that an input reached the evaluator's decisions comes only from the
observe phase's records (`seconds_the_options_input_was_current`, the per-market health, the ladder comparison).

## What blocks arming, in order

1. Release acknowledgment (owner, after the 30 December read). Nothing below can even be measured before it.
2. Options input rights (owner decision on route; possibly paid).
3. BRTI permission through Kalshi (one written confirmation).
4. Warm-up history (time).
5. Model approval and the handoff's own scope: its manifest grants "research and paper trading only" and
   states it gives no authority to place orders or release a model for production. Real-money use of this
   model is a decision the research side has not yet made; see the approval summary.
