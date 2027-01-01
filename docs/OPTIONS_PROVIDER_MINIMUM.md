# Options input: the minimum a provider must deliver (one page)

This page is derived from the code: the frozen rule's own loading lines (`chain._trades_frame`, copied from
`e018/options.py`), this engine's live checks (`option_record.py`) and the disabled adapter (`strategy_a/deribit.py`).
It names no provider and assumes no route. Nothing has been asked of anyone. For the reasons behind each line, see
`OPTIONS_ADAPTER_SPEC.md`, sections 1 to 6.

**1. Every BTC option trade of the venue.** That means every expiry, strike, call and put, screen and block trade.
Expiries are found from the trades, and the fit's windows are by time, so no subset is enough.

| field | what is required | what reads it |
|---|---|---|
| exchange time | the venue's own trade stamp, integer UTC milliseconds. Not a receipt or publication time | the fit's window (g − 24 h, g − 60 s], to the millisecond |
| identity | the venue's `trade_id` (one per currency) and `trade_seq` (per instrument), unaltered. No page found says whether `trade_seq` runs without a gap | `Record`: one execution is weighted once |
| instrument | expiry, strike in USD, call or put, spelled as the venue's instrument name or mapped to it exactly | `sources.deribit_trade_row`: the expiry is 08:00 UTC of the named day |
| iv | the venue's own per-trade iv, in percent; another scale only if the conversion is exact (from decimal text) | `/ 100`, then regressed on log-moneyness |
| index price | the venue's index at the trade, USD | standardizes the strikes |
| amount | in bitcoin | weight √amount |
| direction, price | as the venue sends them | compared, to tell copies apart |
| block marker | explicit on every trade: `block_trade_id` (text or none), `block_rfq_id` (integer or none), `block_delayed` (none, or the time in ms at which a delayed Block RFQ trade was published) | a screen trade has neither id. A missing marker would put block trades into the fits |

**2. Time and availability.**
* Every trade stamped by g − 60 s must be in a complete history answer received before g. The adapter asks for it at
  g − 30 s (`POLL_LEAD_MS` and `SETTLE_MS`, provisional). So the history must be complete within 30 s of a window's
  end, and answer within the next 30 s.
* A live stream must measure receipt and show losses. A reconnection alone never restores the input: the interval is
  read again from the history.
* A block trade published late keeps its stamp and sequence and changes no value. A screen trade that arrives late
  blocks the input until the record holds it, and is counted.
* An empty answer is not "no trades". An hour of confirmed history without a trade means the input is unavailable.

**3. History and metadata.**
* Start-up: the history from 24 h before the first grid time served. It needs complete pages, a "more" signal and
  inclusive bounds, within this engine's 600-request ceiling at 0.25 s between starts (provisional).
* The instrument list, with each expiry's earliest creation time. The expiry check (`deribit.expiry_gap`) and the
  read-back of an expiry in doubt need it.
* No trade stamped 7 to 29 December 2026 is ever asked for or kept (`guards`).

**4. Never accepted:**
* a vendor's implied volatility, surface, mark price or index;
* the realized-variance value in place of the options value;
* a default for a missing field;
* a subset of instruments;
* a feed whose trades arrive after g.

**5. The smallest change for a licensed distributor.** None is made in this build.
* New:
  * a transport for its documented stream, history and instrument list;
  * a pure mapping of its fields onto the venue's documented trade object. It must be exact (from decimal text), and
    it must refuse rather than default;
  * its own entry in `sources.SOURCES` (host) and in `guards.DATA_SUBJECTS` (grant), blocked until a reviewed change
    enables it.
* Unchanged: `option_record`'s rules, `deribit_trade_row` (when names are mapped to the venue's spelling), the ten
  columns, the chain and the frozen code.
* `tests/test_options_provider.py` shows this on an invented shape:
  * identical ten columns;
  * one execution handed over once;
  * late blocks keep their meaning;
  * each missing field blocks the input, and nothing stands in its place;
  * a trade without a block marker is not mapped;
  * a binary-float rescaling (0.57 × 100 = 56.99999999999999) or another spelling of an instrument is a conflict;
  * a recomputed iv or a receipt stamp passes every field check. **Only a comparison with the venue's own copies
    can catch it.**

**6. Evidence of parity before the model is armed on it.** None of this has been run.
1. The distributor's written statement that the iv, index price, stamps, ids and block markers are the venue's own,
   unaltered.
2. An overlapping capture, outside every protected window, compared field by field (`option_record.compared`) with
   the venue's own copies obtained by a permitted route. It must show no differences, no missing trades and no extra
   ones. If the owner has no permitted route to the venue's copies, research could compare on its own records and
   hand over only the verdict, one way.
3. The acceptance run of `OPTIONS_ADAPTER_SPEC.md`, section 6: the timing distribution, start-up equivalence, and the
   frozen fits identical at every common grid time.
4. A data grant on record for the source and each use (`kt data-grant`).
