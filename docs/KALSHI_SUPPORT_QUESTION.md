# Draft question to Kalshi support: automated use of the BRTI channel

**Status: a draft for the owner. Nothing was sent, nobody was contacted, and nothing in the engine depends on
it yet.** You send it, from the email address of your own Kalshi account, if and when you choose. Edit it
freely; it deliberately says nothing about the strategy, the research or the test window.

**22 December 2026: the owner will handle the request.** The questions of rights and fees stay open until there is
evidence. Nothing in this engine treats them as answered: the BTC modes stay blocked on the release, and the pilot
on a fee rule that is verified for its series.

**Later on 22 December 2026, owner-reported:** Kalshi approved the use of the BRTI channel that was asked about.
Recorded as the owner's report; no reply is held in this repository. Kept separate, and still open: the KXBTC15M fee
row (question 6), the channel's actual entitlement on the account, its field semantics and its timing (questions
2 to 5), which the shadow run must measure. Nothing in the engine changed on this report, and no request is
authorized by it.

## Why ask at all

The engine's BTC modes need the CF Benchmarks Bitcoin Real-Time Index (BRTI) once a second: it sets each
15-minute market's strike and its settlement average (`MAPPING.md`). Kalshi sends those values to members on
the authenticated WebSocket channel `cfbenchmarks_value`. Buying BRTI directly from CF Benchmarks is priced by
quote for institutions (`DATA_SOURCES.md`), so whether the copy Kalshi already sends may be used is worth one
written answer.

What the Developer Agreement says (v1.1, read in full on 2026-12-20 from Kalshi's public documents; the copy
is undated and the current one at kalshi.com/developer-agreement could not be opened from the build session):

* Section 3: "Use of Kalshi APIs is expressly limited to facilitating a members own trading on the Exchange;
  all other usages are disallowed and may result in account suspension."
* Section 3.1 prohibits "Collecting, caching, aggregating, or storing data or content accessed via the API
  except for purposes of facilitating your own trading on Kalshi. You may not share such data or content with
  third parties in any manner without prior written authorization from Kalshi."
* Section 3.5 prohibits "Accessing the API for purposes of monitoring the availability, performance, or
  functionality of any of Kalshi's services or for any other benchmarking or competitive purposes."
* Section 4.4: Kalshi may "inspect and audit any records or activity related to your access to or use of API".
* Section 6.1: "Kalshi, its affiliates, and its licensors retain all intellectual property rights".

Read plainly, using the index values inside your own program to decide your own Kalshi orders, and keeping them
for that program's records, is "facilitating your own trading on Kalshi". What the agreement does **not** say
is anything about CF Benchmarks: whether Kalshi's licence from them covers a member's automated, non-display
use of the values. That is the gap the question closes. Section 3.5 is why question 7 is there: the engine
times its own requests (`PRODUCTION_SETUP.md`, Stage A), which I read as part of operating your own trading
and not as benchmarking Kalshi, but it costs one sentence to confirm.

What the WebSocket documentation says about the channel (docs.kalshi.com, read 2026-12-20 through the helper
session; `KALSHI_API_NOTES.md`):

* It is subscribed with `index_ids` (for example `BRTI`), and "A successful `subscribe` response alone does not
  confirm that a requested index is available". One of the documented error codes covers a key without access
  to a restricted data feed. So access can differ between accounts: that is question 3.
* Each message carries two 60-second averages besides the value itself: one over the ticks before the
  message, `[t - 60 s, t)`, and, in the last minute before a quarter-hour, one over `(close - 60 s, close]`.
  The documentation does not say which of them, if either, settles KXBTC15M: that is question 5.
* It does not say that a value arrives every second, or that anything is sent again after a reconnection:
  that is question 4.

## Where to send it

Kalshi's help pages are reported (by search summaries; the pages themselves could not be opened from the build
session) to offer: the support chat in the app and on the site, email to support@kalshi.com, and a Discord
server with a `#dev` channel for API questions. For a permission you want to rely on, use **email or the
support chat from your logged-in account** so the answer is in writing and tied to your account. The Discord
channel is public: fine for question 4, not the place for the rest.

## The message

> **Subject:** API question: using the cfbenchmarks_value channel in my own automated trading
>
> Hello,
>
> I am an individual Kalshi member and I trade my own account through the API. I have read the Developer
> Agreement (v1.1) and would like to confirm that one planned use is permitted before I start.
>
> My program would subscribe to the `cfbenchmarks_value` WebSocket channel to receive the CF Benchmarks
> Bitcoin Real-Time Index (BRTI) values and use them, inside my own program only, as one input when deciding
> my own orders in Kalshi's 15-minute Bitcoin markets (KXBTC15M). Nothing would be displayed, published or
> shared with anyone.
>
> 1. Is that use permitted, that is automated, non-display use of the index values delivered on
>    `cfbenchmarks_value`, solely to decide my own orders on Kalshi, under the Developer Agreement and under
>    Kalshi's arrangement with CF Benchmarks, without my holding a separate licence from CF Benchmarks?
> 2. May I store those values on my own server for my own records only (reconciling my orders, and rebuilding
>    the program's state after a restart)? If there is a limit on how much or for how long, what is it? The
>    same question for the market data of the Bitcoin markets my program reads (their order-book quotes and
>    the one-minute candlesticks you publish for them), which it would keep for about three weeks to check
>    its own readings.
> 3. Is the channel available to every member with an API key, or does it need a particular access tier or
>    entitlement? The documentation says a successful subscribe response does not confirm that an index is
>    available: how can I tell whether `BRTI` is enabled for my key, and if it is not, how do I request it?
> 4. What does the channel deliver for BRTI: one value per second, without gaps? Is the timestamp in each
>    message the index's own publication time? After a reconnect, are missed values re-sent, or is there
>    another way to fetch the most recent values through the API?
> 5. For KXBTC15M, are the values on this channel the ones Kalshi uses to set the market's strike and to
>    compute its settlement average? The messages carry two 60-second averages (`avg_60s_data` and, before a
>    quarter-hour, `last_60s_windowed_average_15min`) whose windows differ by one tick. Which seconds exactly
>    are averaged for settlement, is either of those two fields that official value, and where is the
>    calculation documented?
> 6. Which fee rate and fee multiplier apply to taker orders in KXBTC15M for a direct individual member, and
>    where is that published? Is the fee multiplier returned by the API for the series authoritative?
> 7. My program records how long its own requests take, to keep its own safety limits. I understand section
>    3.5 of the agreement to be about benchmarking Kalshi's services, not about a member timing their own
>    orders; please tell me if that reading is wrong.
> 8. Before it places any order, my program would run read-only for some weeks, receiving the market data of
>    KXBTC15M and of the hourly Bitcoin markets and the index channel, so that I can check its inputs first.
>    Is that preparation within the permitted use of the API?
>
> 9. In operation my program would keep two WebSocket connections open around the clock (one for the current
>    KXBTC15M market and the index channel, one for the order books of a few dozen strikes of the hourly
>    market KXBTCD near the current price), ask for the list of open 15-minute markets every 15 seconds and of
>    hourly strikes once a minute, and fetch the published one-minute candlesticks of the hourly strikes it
>    read after each 15-minute market closes. Is that within the limits of a standard API key, and is there a
>    limit on subscriptions that I should know of?
>
> A written reply that I can keep would be very helpful. Thank you.

Questions 1 to 3 are the permission. Questions 4 and 5 are technical and decide whether the channel can feed
the model at all (it needs every second of the strike and settlement windows). Question 6 is the fee term that
nobody has verified yet (`DATA_SOURCES.md`, `PRODUCTION_SETUP.md`); drop it if you would rather read the fee
schedule yourself. Question 7 is optional. Question 8 is about the observe phase of the read-only shadow run
(`RUNBOOK.md` section 4): it reads for a period before any order exists. I read that as preparing your own
trading, which section 3 allows, but section 3 is also the clause that disallows every other use, so it is
worth the one sentence. Question 9 (added 2026-12-21, with the second half of question 2) states the load the
hourly ladder adds (`MAPPING.md` section 4b): the engine keeps within the limits Kalshi documents, and section
4.3 of the agreement asks for exactly that, so this one is a courtesy and a check, not a permission.

## What to do with the answer

* **"Yes" to 1 and 2, in writing:** keep the message. Tell the engineering session the date and the gist (do
  not paste account details); it is recorded in `DATA_SOURCES.md` as the basis for using the channel. No
  setting changes by itself: the BTC modes still need your permission for each activity and every other gate.
* **"Ask CF Benchmarks" or "no":** the channel is not a permitted source. The choices are then a quote from CF
  Benchmarks (`DATA_SOURCES.md` says how to ask; nothing was requested) or leaving the BTC modes unarmed.
  The engine has no substitute for the index and will not invent one.
* **No clear answer:** treat it as "no" until there is one.
* Whatever the answer, never publish or pass on the values, and expect that Kalshi may ask about your API use
  (sections 4.1.3 and 4.4): keep the contact details on your account current.
