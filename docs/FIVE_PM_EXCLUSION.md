# The 5 pm exclusion (S1, option 4A)

The owner chose option 4A on 22 December 2026. Research supplied the rule in sanitized form. Research's own
decisions and results are outside this engine. This page says what the engine does, where it does it, and what that
costs Strategy A. Code: `src/kalshi_trading/fivepm.py`. Tests: `tests/test_fivepm.py`, all offline on made-up
messages.

## The rule

* **The registered block:** [2026-12-16T00:00:00Z, 2027-03-10T00:00:00Z).
* **The protected event, each day:** the KXBTCD event that closes at 17:00 America/New_York, on each New York close
  date from 2026-12-16 to 2027-03-09 inclusive. That is 84 events.
  * New York is on standard time (UTC−5) on every one of those dates, so each closes at 22:00 UTC. A test checks
    this date by date against the time-zone database. Daylight time begins on 14 March 2027, after the block.
* **What the study observes:** 20:00–22:00 UTC.
* **From when:** each event is protected from its discovery on, an advance request included.
* **No look-back:** the end of the block gives no right to look back. Whether an instant is protected never depends
  on today's date.
* **Research's own seal:** the research collector's separate seal is open-ended, and nothing here changes it.

## What the engine never does with a protected event

It never lists, subscribes to, quotes (even in memory), stores, logs, compares, asks for later candles of, or
replays a protected event. Each check below sits at the earliest point that can make it.

1. **Requests.** A listing of the hourly series is cut at each protected instant P into close-time ranges
   [.., P−1] and [P+1, ..]. No reading of the bounds, inclusive or exclusive, can reach P
   (`Policy.narrow`, `live.listing_fetch`). The client refuses any listing that still holds a protected instant,
   has no close-time bounds, or names a protected event. Before anything leaves the machine it also refuses:
   * a candle request for a protected strike;
   * a market read of one;
   * a subscription naming one (`kalshi_client.markets_text`, `candles_text` and `get_market`; `sources.market_subscribe`).
2. **Answers.** If the exchange returns a protected record anyway (early discovery, a bound read loosely), it is
   removed the moment the client returns the page, before anything else reads it, the pager included. Only the
   minimal metadata is read: the close time and the event and market names. An answer that cannot be told apart
   safely is discarded whole and counted as a failed read. That covers an answer that is not JSON, and a record of
   the hourly series with no readable close time.
3. **Streams.** Every Kalshi source has a screen that runs in that source's own thread, before the inbox
   (`Pump.screen`). A message naming a protected event, or one of Strategy A's excluded markets, is discarded
   there.
   * Recognition: by the date and hour in the event's name, or as an event already found protected by its close
     time (those names are held in memory only).
   * The gap a discarded message leaves in the numbering is treated like any other gap: that connection's books
     are forgotten and fresh snapshots are asked for on the same connection (D5). That request names only
     permitted markets: a protected strike, or a 15-minute market that reads a protected hour, is never in it
     (`roll.Subscriber.in_doubt`, and `sources.market_snapshot` refuses one outright). If the books do not come
     within 10 s, a new connection is asked for. Tests show both: the books mended on the same connection, and a
     new connection opening without the protected strike.
   * Every other recovery path is held to the same rule: the one-by-one retry of a refused addition (D13), the
     subscriptions of a new connection, and the listing polls.
4. **Holders.**
   * The hourly ladder never holds a protected record and never wants a protected hour.
   * The subscribers withhold protected names.
   * The ladder's record refuses to write a protected strike or a read of a protected hour.
   * The published-candle check never plans a request for one.
5. **Text.** No refusal, log line, status or report names a protected event or strike, or carries a value. What
   is recorded is counts only (`five_pm_exclusion` in each status, and in `kt shadow report`).

## What Strategy A loses

The rule reads the KXBTCD event that closes at the next whole hour at or after its 15-minute market's close. On an
affected date, that is the protected event for the markets closing at **21:15, 21:30, 21:45 and 22:00 UTC**. Those
four markets are excluded whole, before any quote is used:

* never subscribed;
* never handed to the strategy process;
* no decision, and no paper or pilot order.

Their ladder would normally be read from 20:59 UTC; with the markets excluded, nothing reads it. Nothing is put in
their place: no other hour, no zero quote, no stale state and no reduced ladder.

Over the whole block that is 4 × 84 = 336 markets. Unrelated permitted feeds carry on unchanged: the three venues,
the index, every other event and every other market.

The pilot refuses an excluded market twice:

* before anything is asked, if the time in its name may be an excluded close (read as New York time or as UTC);
* again from the exchange's own close time, once that has been read.

## Previews, authorizations and reports

* The shadow preview shows the policy and its scope in the window (`five_pm_exclusion`). Arming binds the policy
  to the authorization.
* A preview or a stored authorization that did not show the policy now in force cannot arm, resume or run.
  Preview again.
* The pilot's preview shows the policy too, and its arm refuses a preview without it.
* No shadow run has been armed on the server, so nothing already armed is affected.

## The eight-consecutive-market gate: impact and recovery

The pilot gate asks for the paper-phase shadow run's last eight reported markets to be clean. It now also asks for
them to be **eight consecutive quarter-hours** by close time. Before, a missing market simply did not appear, so an
excluded hour could have passed for continuity.

* **Impact:** a market that was not reported breaks the run, and that includes one the policy excludes. On each
  affected day the excluded hour is such a break. Excluded markets are never counted as healthy or as matched.
* **Recovery condition:** eight consecutive clean markets after the break, closing 22:15, 22:30, … 00:00 UTC.
  * The latest of them must also have closed within the last hour, as before.
  * The gate can therefore open from 00:00 UTC at the earliest, once the 00:00 market is reported.
* **Ladder comparisons:** zero accepted discrepancies, as before.
* **Not weakened:** the 300 ms and eight-market settings, the safety limits and every other gate are unchanged.

## What a run starting in the gap does

A process that starts inside the gap begins with the first permitted market, the one closing at 22:15. It sees that
market from its open and reads its 23:00 ladder whole from the first minute (tested). A process running across the
gap carries no state of the protected event into the next hour, because it never held any.
