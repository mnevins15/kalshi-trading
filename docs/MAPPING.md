# Strategy A mapping: feed / feature / formula / threshold -> reference -> live adapter -> parity -> readiness

**Status: NOT STARTED. The handoff archive has not been imported** (the separately
supplied `EXPECTED_SHA256` was not available), so `STRATEGY.md` and
`RESEARCH_NOTES.md` have not been read. Nothing below is inferred from prose,
and no parameter has been guessed. The archive's entry names were listed
(metadata only) to build the importer's allowlist; no content was opened.

Fill this table in from `STRATEGY.md` after `kt import-model` succeeds. Every row
needs a reference symbol, a live adapter, a parity test and a status. A row
without all four keeps BTC modes blocked.

| # | Item | Kind | Reference symbol (file:function) | Live adapter | Parity test | Status |
|---|---|---|---|---|---|---|
| 1 | BRTI strike and settlement windows | feed | pending import | none | none | BLOCKED |
| 2 | Kalshi KXBTC15M order book | feed | pending import | none | none | BLOCKED |
| 3 | Kalshi hourly BTC book | feed | pending import | none | none | BLOCKED |
| 4 | Spot trades and trade signing | feed | pending import | none | none | BLOCKED |
| 5 | Live options feature | feature | pending import | none | none | BLOCKED |
| 6 | Rolling-window warm-up history | feed | pending import | none | none | BLOCKED |
| 7 | Value model (fitted artifact) | formula | pending import | none | none | BLOCKED |
| 8 | Gates, side, quantity, economic limit | thresholds | pending import | none | none | BLOCKED |
| 9 | One-second arrival and fill simulation | execution sim | pending import | `modes/replay.simulate_fill` is a synthetic stand-in | none | BLOCKED |
| 10 | Reference fee assumption | formula | pending import | kept apart from `fees.py` ceilings | none | BLOCKED |

## Integration rules

* The extracted reference code stays byte-identical and read-only under
  `artifacts/` (git-ignored). Integration goes in a wrapper module in this repo
  that imports it; the reference is never edited.
* Every replacement of a reference input by a live adapter is one row above
  with its own parity test. No silent fallback: if an input cannot be
  reproduced (the options feature is the likely one), the row stays BLOCKED
  and the model stays unarmed.
* Parity is judged per event: features within documented tolerances; gates,
  skips, side, quantity, economic limit and decision time exactly; the
  one-second arrival/fill logic separately. The earliest divergent event is
  reported. Aggregate profit is not evidence of parity.
* The plain-value control is not a substitute for the model.
