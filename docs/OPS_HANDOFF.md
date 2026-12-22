# The supplemental operational handoff: how it is taken in, and what it is compared against

Research sent a second package on 21 December 2026: `strategy-a-ops-v1.zip`, about its data collection
(subscriptions, reconnection, timestamps, the options and index inputs, the historical warm-up). It is not a
model and changes nothing that was approved. This file says where it stands, how it is opened, and what the
trading engine does today in each area the owner asked to have compared.

## 1. Where it stands

| | |
|---|---|
| File received | `strategy-a-ops-v1.zip`, 307,168 bytes |
| SHA-256 of the file as received (computed here) | `8e36bafb21613abfe7b78426057f42ef1481ad32a8bdb75509dccb7fb0bd27d0` |
| The separately supplied `EXPECTED_SHA256` line | received from the owner on 21 December 2026, outside the pasted request: **the same value** |
| State | **imported masked** (`artifacts/HANDOFF_RECORD-8e36bafb21613abf.json`: 61 entries, the manifest verified, 60 written masked, 1 left in the archive); **five files opened** with the blocks that name the period kept masked (`artifacts/HANDOFF_OPENED-8e36bafb21613abf.jsonl`); nothing executed, imported, installed or loaded |

A digest computed from the file that arrived proves nothing about that file; the owner's line, supplied
separately, does. The comparison with this engine, file by file and point by point, is in
**`OPS_HANDOFF_COMPARISON.md`**: what is verified, divergent, masked and unavailable; the discrepancies and what
was done about each; the warm-up dates after the release; and what only the owner can supply or decide. Its
first conclusion: the documents alone cannot establish that this engine's live adapters are equivalent to
research's collector.

## 2. How it is opened (two layers: everything masked, then one file at a time)

```
# Layer 1: verify, then write every document with every numeral masked
kt --config $CFG import-handoff --zip <path to strategy-a-ops-v1.zip> --expected "EXPECTED_SHA256=<the line from research>"

# Layer 2, only after reading the masked copies: open ONE file, saying what its masked copy showed
kt --config $CFG handoff-open --zip <path to strategy-a-ops-v1.zip> --expected "EXPECTED_SHA256=<the line from research>" \
   --path <the file's path, as the record lists it> --reason "<what the masked copy showed, 20 characters or more>"
```

**Layer 1, `kt import-handoff`** (`importer.import_handoff`), in this order:

1. Compares the file's SHA-256 with the line **before** the file is opened as an archive. A difference ends it.
2. Vets every entry before anything is written: unsafe paths, duplicates, links and special files, folders,
   encrypted entries, entry count, sizes and expansion. One bad entry rejects the whole archive and leaves
   nothing on disk.
3. Requires `MANIFEST.json` to list every other entry with its hash, and nothing that is absent. (If research
   confirms the package was made without one, `--outer-digest-only` accepts the outer digest alone and the
   record says so.) A refusal message never shows a path that names December 2026.
4. Writes documents, source text and configuration **with every numeral masked** (`#`, in every script of
   digits) into a new `artifacts/ops-handoff-<digest16>/masked/`, read-only and never executable. No date,
   time, price, count or result can be read there; words and layout can.
5. Writes nothing at all, not even masked, for: a file that is not a document by its name (recordings,
   databases, binaries), a file whose path names December 2026 (the record shows that path masked), and a file
   that looks as if it held a credential (the record gives line numbers, never text).
6. Writes `artifacts/HANDOFF_RECORD-<digest16>.json`, read-only: every file written or left, with its size,
   hash and reason; for each written file, which of its lines name December 2026, the protected period or the
   daily 5 pm study (`period_lines`), so that a reader of the masked copy knows which masked lines are dated
   in the period; and how the folder is to be read. A refusal or a record never shows a path, a module name
   or any other text that names December 2026 unmasked.
7. Reads the archive once: the bytes whose digest was checked are the bytes that are unpacked.

**Layer 2, `kt handoff-open`** (`importer.open_handoff_file`), one file at a time:

* only a file the import wrote masked, only once, and only with a reason of at least 20 characters;
* nothing is taken from the record on trust: the digest is checked again, and from the verified archive the
  file's hash, its name, its text and the absence of a credential are checked again; its masked copy must be
  on disk exactly as the import wrote it (a file is opened only after its masked copy has been read);
* the file is written again under `open/` with its numerals, **except around every line that names December
  2026, the protected period or the daily 5 pm study**, which stays masked:
  * in prose: from that line's paragraph to the next heading, the table or fenced block just before it (a
    caption below a table), and the whole section, subsections included, of a heading that names it;
  * in code and configuration: its paragraph; its indented block; the function or class it is in (Python),
    else its top-level statement or key; its `[section]` or `[[table]]`; and the next paragraph when its own
    introduces one (comments, a docstring, a line ending in `:`) or, outside Python, when it is not indented
    (a line of a log);
  * in JSON: **the whole document**. Its structure says nothing of which of its numbers belong to the period;
* each opening is appended, with its reason and the masked line ranges, to
  `artifacts/HANDOFF_OPENED-<digest16>.jsonl`. If that line cannot be written, the open copy is removed.

December 2026 is recognized broadly on purpose, because a false alarm costs only the numbers of one block:
dates in any order, separator and script of digits, ranges without a year (12/08-12/14), a day and month
followed by a time; the month by name in English, French, German, Spanish, Italian and Portuguese, and
abbreviated next to a number (market tickers, `10th Dec`, `feeds_dec10`); instants since 1970 at any scale,
in scientific or hexadecimal notation; ISO weeks 49 to 53 and ordinal days 335 to 365 of 2026; spreadsheet
serial days and days since 1970; date literals in code (`(2026, 12)`, `"month": 12`, `Date.UTC(2026, 11, ...)`);
separators escaped in a URL (`%2F`); research's own words for the period and its test ("the seal", "sealed
from", "protected window", "the block", "frozen test", "test window", "independent test"); and the daily 5 pm
study. Hexadecimal hashes of 32 or more characters are set aside first, so that their digits are not read as
dates. A second independent review found gaps in the first rules: date forms, paths such
as `recordings/2026/12/10/`, numbers in the paragraph after a dated one, nested JSON records, refusals that
showed a dated path, a record that could be edited to open a file the import had left out, and two scans
that took quadratic time on a long line. Each is fixed and has a regression test.

Measured on the first package (already approved and read): opening every one of its files would keep 11.4% of
the non-blank lines outside JSON masked (core code mostly readable; research-process files mostly masked), and
13 of its 20 JSON files whole.

Nothing from the archive is executed, imported or loaded. Source text in it is parsed for the review's list of
imports and never run. The folder cannot become a model: `kt approve-model` reads import records of the model
importer only.

**It is a filter, not a proof.** It reads shapes, not meaning; a sentence that reports the reserved period in
words alone, with no date beside it, is not caught. So the reading has rules of its own:

* the record is read first, then **every** masked copy, before anything is opened, with each file's
  `period_lines` beside it;
* a file whose masked copy reports prices, signals, results or diagnostics of 8 to 28 December 2026, or data
  of the daily 5 pm study, is not opened, not summarized, and is named to the owner;
* a file is opened only when its masked copy shows documentation, code or configuration, and the reason says so;
* if an opened copy turns out to report the protected period anyway, reading stops there and the owner is told;
* files are read as text, from outside the folder, with no tool that runs anything in it;
* what is reused from it is written again in this repository with a test of its own. Nothing is imported from
  it, and nothing of research's running systems (bucket, recorder, logs, services, secrets) is touched: the
  package's text is the only thing used.

## 3. What it will be compared against

The trading engine's side, as built. "Rests on" says where each choice came from: **v1** is the first handoff
(the frozen code and research's own subscription texts, both verified by digest and unchanged), **docs** the
venue's public documentation as read on the date given in `KALSHI_API_NOTES.md`, **engine** a choice made here.
The last column is what the operational package was expected to show; what it does show, row by row, is in
`OPS_HANDOFF_COMPARISON.md` section 4. No live host has been contacted for any row.

| ID | Area | What the trading engine does today | Where | Rests on | To be confirmed from the package |
|---|---|---|---|---|---|
| H1 | Data subscription: Kalshi | One connection for the 15-minute series: `cfbenchmarks_value` for `BRTI` first, then `orderbook_delta` and `trade` for the listed markets, `use_yes_price` stated as false. A market listed later is added by sending the same `subscribe` again | `sources.subscriptions`, `sources.market_subscribe`, `roll.py` | docs; the repeated `subscribe` is v1 | the exact commands the collector sends; whether the index channel needed an entitlement; whether it still answers as recorded |
| H2 | Data subscription: hourly ladder | A second connection with books only, for the ten strikes around each 15-minute market's own strike, held through the hour | `roll.py`, `live.HourlyQuotes`, `ladder.py` | engine (a **replacement**: research read published candles a day later) | how and when research fetched the hourly candles; what it wrote for an empty side and for a strike's first minute (the two unverified conventions of `MAPPING.md` 4b) |
| H3 | Data subscription: spot venues | Coinbase `level2_batch`, `matches`, `heartbeat`; Kraken v2 `book` (depth 100, snapshot) and `trade` (no snapshot); Bitstamp `live_trades_btcusd`, `order_book_btcusd` | `sources.subscriptions` | v1 (research's texts, less Coinbase `ticker`, which the frozen pass ignores) | whether these are still what runs; keep-alive handling for each venue |
| H4 | Timestamps | Decisions use the receipt time: the monotonic clock plus one offset read when the run begins, stamped by the thread that read the socket, strictly increasing. A second is decided 10 ms after it ends, once everything stamped in it was handed over; a message that arrives after its second was decided is counted, never moved back. The wall clock is carried beside it | `pump.SteadyClock`, `pump.py`, `live.RawHub` | v1 (STRATEGY.md §3) and engine (the 10 ms) | where exactly the collector takes its stamp; how its offset is set and what happens to it across restarts; its time service and measured drift |
| H5 | Reconnection | Wait 0.5 s, doubling to 60 s; give up after 30 attempts in a row without a connection that lasted 30 s; a refusal or a rate limit is never retried. Every new connection subscribes afresh and is sent snapshots | `pump.Reader`, `feeds.Backoff` | docs and engine | the collector's schedule; idle time-outs and ping handling per venue; how a connection is numbered in the record the frozen passes read |
| H6 | Sequence recovery | Kalshi: a break in a subscription's numbering ends the connection (no in-place snapshot request). Coinbase: a spot minute is built from trades only over an unbroken run of trade numbers. Venues without numbering: freshness only. A hole longer than an hour withdraws rows as the frozen passes do | `pump.py`, `live.MinuteBuilder`, `strategy_a/holes.py` | docs, engine, v1 (holes) | what the collector did on a gap; whether it checked Kraken's book checksum; how gaps were marked in its record |
| H7 | Market discovery | The 15-minute listing is asked every 15 s (open and close time, `floor_strike`, result). The hourly event is the one closing at the next whole hour at or after the market's close; five strikes at or below and five above the market's strike among those already open | `roll.py`, frozen `e021/ladder.py` | docs and v1 | the listing request's parameters; how early a market is listed; when `floor_strike` becomes final; how research derived the hourly event and its strikes |
| H8 | Trade signing | Taker bought: Coinbase `side == "sell"`, Kraken `side == "buy"`, Bitstamp `type == 0`. Decided by the frozen handlers, unchanged | frozen `replay/table.py: VenuePass` | v1 | nothing to change; confirmation of how research checked each venue's convention, and of trades repeated after a reconnection |
| H9 | Settlement averaging | The index arrives once a second on Kalshi's stream. A market's settlement value is the mean of the sixty values stamped in `[close - 60 s, close)`; the next market's strike is that mean if all sixty arrived, else the listed `floor_strike` | frozen `KalshiPass._index`, `_state` | v1 | which stamp and which ends of the minute the exchange itself uses; rounding; how often the feed's mean matched the listed strike on development days |
| H10 | Feature calculation | Every feature is computed by the frozen code in its own process (`strategy-a-wrapper-3`, parity verified on the first handoff's scenario). Two inputs come from elsewhere than in research: the newest spot minutes (L1) and the hourly quotes (L2) | `MAPPING.md` sections 2 to 5 | v1 and engine | anything the collector does to data before the frozen passes read it (ordering, de-duplication, filtering) |
| H11 | Spot history | One-minute candles from Coinbase Exchange's public history, 299 a request, asked by first and last second of a range; 63 whole days and one minute are needed | `live.candle_fetch`, `store.py`, `modes/backfill.py` | docs (never sent) | the request research's fetcher sends, how it reads `end`, when it fetches, whether candles change afterwards |
| H12 | Options input | Blocked. A normalizer for Deribit's public trade rows, the live record and a DISABLED adapter (`strategy_a/deribit.py`) exist, tested on made-up rows and fake connections only | `sources.deribit_trade_row`, `OPTIONS_ADAPTER_SPEC.md` | v1 | open points O1 and O2 of the specification (how `expiry_ms` was derived; whether the record held every trade the venue's history returns); that Deribit was read historically only |
| H13 | Data rights | Five draft inquiries, none sent | `DATA_RIGHTS_INQUIRIES.md`, `KALSHI_SUPPORT_QUESTION.md` | search summaries of the venues' terms | the package's data-use documents: each draft is corrected against them before the owner decides what to send |

## 4. What the comparison may change, and what it may not

* A difference that would change what the rule reads is a **discrepancy**: reported with its ID, with the
  measured effect on the first handoff's fixtures where one can be measured offline, and not "fixed" silently.
* The frozen code under `artifacts/` is never edited. The four wrapper files (`chain.py`, `holes.py`,
  `parity.py`, `worker.py`) change only together with a complete `kt parity` run.
* The preliminary engineering settings (the 300 ms decision-lag limit, eight healthy shadow markets, the
  history gate and its bounds) are the engine's own. Nothing in the package changes the registered evaluation,
  and nothing learned here goes back to it.
* No connection is opened for the comparison. What cannot be settled from text stays "unverified" and is
  measured by the first observe run after release.
