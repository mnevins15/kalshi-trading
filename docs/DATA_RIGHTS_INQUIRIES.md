# Draft inquiries on data permissions: Kalshi, Coinbase, Kraken, Bitstamp, Deribit

Status 2026-12-21. **Drafts for the owner. Nothing was sent and nobody was contacted.** Each message is yours to
send, from your own address, if and when you choose; edit freely. None of them mentions the strategy, the
research, the test window or any result, and none should.

**Not yet reviewed: the supplemental data-use documents.** They are inside the supplemental operational
handoff, which has not been opened because its independently supplied checksum has not arrived. Once it is
verified, those documents are read and this file is corrected where they say more than the public pages do.
Until then the drafts rest on the first handoff and on public terms.

What the public terms say is taken from search summaries read on 2026-12-21: the build session's network could
not open the venues' pages, so **read each linked page yourself before sending**, and prefer its wording to
mine. Nothing here is legal advice.

## The use, stated once

This is the use every draft describes, and it is all the engine does with third-party data:

* one private individual, resident in the United States, trading only their own Kalshi account;
* one program on one rented server in the United States (AWS, Ohio), running around the clock;
* the data is read by the program only (**non-display**), used only to decide that person's own orders on
  Kalshi, and **never displayed, published, sold or passed to anyone**;
* what is kept on the server: from Coinbase, one-minute candles of BTC-USD (open, high, low, close; the model
  reads the last 64 days, and the record as built today deletes nothing older); from Kalshi, the quotes of
  the Bitcoin markets it reads (21 days) and the inputs of each decision; from Kraken and Bitstamp, no
  message at all, only the summary numbers of each decision (for example the share of buying in the last 30
  seconds of trades); from an options source, 25 hours of trades in memory;
* no account is held at Kraken, Bitstamp or Deribit for this. No trading is done on any venue but Kalshi.

| # | To | What is open | Why it is open | Needed before |
|---|---|---|---|---|
| 1 | Kalshi | Automated use and storage of the index values (BRTI) Kalshi sends; the read-only preparation period; connection and polling load | The Developer Agreement limits API use to a member's own trading and says nothing about CF Benchmarks' rights in the index | the observe phase of the shadow run |
| 2 | Coinbase | (a) Automated, non-display use of the public Exchange feed and candle history, and keeping the candles, to trade on another venue. (b) Whether a US resident can lawfully obtain Deribit's option trades through Coinbase | (a) The Market Data Terms grant a limited licence "solely for you"; whether that covers this use is not stated in what could be read. (b) Deribit is a Coinbase company and does not serve US residents | (a) the shadow run and `kt backfill`; (b) arming the model at all |
| 3 | Kraken | Whether this is "personal" use that needs no permission | Kraken's API notice requires prior permission for "non-personal commercial use" of public market data | the shadow run |
| 4 | Bitstamp | Whether this use of the public WebSocket needs a licence | Bitstamp's API page sends commercial users to a Data License Agreement; its user terms are reported to allow market data only for using Bitstamp's own services | the shadow run |
| 5 | Deribit | Whether a US resident may receive public option trades at all, for this use, directly or through a named vendor | The United States is a restricted jurisdiction; market data is for personal use, other uses by written approval | arming the model at all (`OPTIONS_ADAPTER_SPEC.md`) |

Asking can bring a "no" or a price; not asking leaves the use resting on your own reading of public terms.
Which of the five to send is your decision. My suggestion on order: 1 and 5 first (each can block the whole
plan and costs nothing to ask), then 2, then 3 and 4.

What an answer changes in the engine: nothing by itself. A written "yes" is recorded by date and gist in
`DATA_SOURCES.md` as the basis for that source (do not paste account details into the session), and for the
candle history it is what you cite in `kt backfill preview --permission "…"`. A "no" or an unclear answer
leaves the source out: the engine has no substitute for any of these inputs and will not invent one.

---

## 1. Kalshi

The full message is `KALSHI_SUPPORT_QUESTION.md` (index channel, storage, entitlement, delivery, settlement
average, fees, timing of one's own requests, the read-only preparation period, and the load of the planned
connections). It was extended on 2026-12-21 with the storage of market data and the connection load, so one
message covers everything open with Kalshi. Send by email or the support chat of your logged-in account, so
that the answer is in writing and tied to the account.

## 2. Coinbase

**Where to send.** The Market Data Terms of Use (https://www.coinbase.com/legal/market_data) and the
institutional market-data page (https://www.coinbase.com/institutional/market-data) name Coinbase's own
contact routes; I could not open either page, so I give no address. Use the route those pages name for
market-data licensing. Coinbase's general customer support is the wrong desk for part (a) and a possible first
stop for part (b).

**What is reported.** The terms (last updated 6 February 2023) grant "a nonexclusive, nontransferable,
non-sublicensable, revocable, limited license, solely for you and/or the officers and employees of your
entity"; Coinbase's Exchange documentation says that using the Exchange market-data API is acceptance of
those terms; redistribution runs through named partners. The documented public limits (10 requests a second
per address for REST, bursts to 15) are far above what the engine sends: one request every two seconds while
filling the history, then one WebSocket connection.

> **Subject:** Market Data Terms of Use: is this individual, automated, non-display use permitted?
>
> Hello,
>
> I am a private individual in the United States. I would like to confirm that a planned use of Coinbase
> Exchange's public market data is permitted under the Market Data Terms of Use before I start.
>
> One program on my own server would read, without displaying anything:
>
> * the public WebSocket feed (`matches` and `level2_batch` for BTC-USD), continuously, on one connection;
> * the public one-minute candle history for BTC-USD (`/products/BTC-USD/candles`): once, about 64 days
>   (roughly 310 requests, paced at one every two seconds), and after that only the latest minutes.
>
> It would use them only as inputs when deciding my own orders on another regulated US venue (not on
> Coinbase), and it would keep those one-minute candles on that server. Nothing would be displayed,
> published, shared or sold, and no product or service is built on it.
>
> 1. Is that use (automated, non-display, by an individual, for my own trading elsewhere) within the licence
>    the Market Data Terms grant, or does it need a separate agreement? If it does, which one, and what does it
>    cost?
> 2. May I keep the one-minute candles on my own server for that purpose? My program reads the last 64 days
>    of them. Is there a limit on how long older ones may be kept?
> 3. My program computes statistics from those prices (for example realized volatility) and uses them
>    internally only. Is that permitted?
> 4. Are the request pace and the single continuous connection described above acceptable for the public,
>    unauthenticated endpoints?
>
> A second, separate question. Deribit is now part of Coinbase. As a US resident I cannot be a Deribit
> customer.
>
> 5. Is there any way for a US-resident individual to lawfully receive Deribit's public BTC option trade data
>    (each trade with its implied volatility, the index price and the block-trade identifiers, in real time
>    and for the last 24 hours), for the same private, automated, non-display use: through a Coinbase API, a
>    Coinbase account, or a vendor you authorize? If so, which, and under which terms?
>
> A written reply that I can keep would be very helpful. Thank you.

*If Coinbase names a limit* on how long candles may be kept, tell the engineering session: the record deletes
nothing today, and a limit is a small change (the model itself never reads past 64 days; older candles only
let an earlier decision be re-examined).

*Left out on purpose:* whether a model whose numbers were fitted on historical candles may be used. The first
handoff records that the research side has no answer to that (`LIMITATIONS.md`, gap 12) and keeps its own
notes on each provider's terms; those notes are in the package still to be verified. Decide after reading
them whether to add: "6. If I fit a statistical model on your historical candles and keep only its
coefficients, privately, do the terms restrict my use of those coefficients?"

## 3. Kraken

**Where to send.** marketdata@kraken.com, the address Kraken's API guide names for permission requests.

**What is reported.** The guide's notice: "You must seek our prior permission for certain uses of the Kraken
API's. This includes, but is not limited to, any non-personal commercial use of data from publicly accessible
endpoints, such as market data". Public endpoints need no account. Read plainly, an individual's own trading
is personal use; the phrase "but is not limited to" is why it is worth one question.

> **Subject:** Public market data: is this personal, automated use permitted without prior permission?
>
> Hello,
>
> I am a private individual in the United States. Your API guide asks for prior permission for non-personal
> commercial use of data from public endpoints, and I would like to confirm that my planned use does not need
> it, or to request it if it does.
>
> One program on my own server would hold one connection to the public WebSocket (v2) and subscribe to
> `trade` and `book` for BTC/USD, continuously. It would use the trades only as one input when deciding my own
> orders on another regulated US venue (not on Kraken). It keeps no copy of your messages: only its own
> summary numbers, such as the share of buying in the last 30 seconds. Nothing is displayed, published, shared
> or sold, and I have no customers.
>
> 1. Is that personal use, permitted without prior permission? If permission is needed, please treat this
>    message as my request and tell me what else you need.
> 2. Is one continuous connection with those two subscriptions within your limits for public data?
>
> A written reply that I can keep would be very helpful. Thank you.

## 4. Bitstamp

**Where to send.** partners@bitstamp.net is the address Bitstamp's API page names for its Data License
Agreement. It is the commercial desk; if it answers that an individual needs no licence, that is the answer
wanted.

**What is reported.** The API page (https://www.bitstamp.net/api/): companies wanting Bitstamp's exchange data
"for their own commercial purposes" sign a commercial-use Data License Agreement. A Bitstamp user agreement
for its EU entity is reported to allow market data only as needed to use Bitstamp's own services, and to say
that data being publicly reachable grants no right to other uses; whether the US entity's terms say the same,
and whether they bind somebody without an account, I could not establish.

> **Subject:** Public WebSocket market data: does this individual, automated use need a licence?
>
> Hello,
>
> I am a private individual in the United States and I do not hold a Bitstamp account for this purpose. I
> would like to confirm whether a planned use of your public WebSocket data needs a licence.
>
> One program on my own server would hold one connection to `ws.bitstamp.net` and subscribe to
> `live_trades_btcusd` and `order_book_btcusd`, continuously. It would use the trades only as one input when
> deciding my own orders on another regulated US venue (not on Bitstamp). It keeps no copy of your messages:
> only its own summary numbers, such as the share of buying in the last 30 seconds. Nothing is displayed,
> published, shared or sold, and I have no customers.
>
> 1. Is that use permitted without a Data License Agreement? If an agreement is needed for an individual,
>    which one, and what does it cost?
> 2. Is one continuous connection with those two subscriptions within your limits for public data?
>
> A written reply that I can keep would be very helpful. Thank you.

## 5. Deribit

**Where to send.** info@deribit.com is the address Deribit's terms are reported to name for any use of market
data beyond personal use. Draft 2, question 5, asks Coinbase the same thing from the owner's side; sending
both is reasonable.

**What is reported.** The United States is on Deribit's list of restricted jurisdictions. Its terms (Deribit
FZE membership terms of 26 January 2026; the Panama entity's terms, clause 4.6 or 32.3 depending on the copy)
limit Market Data and Derived Data to personal use and require approval for anything else. Whether public,
unauthenticated market data may be read from the United States at all is not something I found stated.

**What this message tells Deribit:** that a US resident wants its data. It says nothing of any past use. The
research side read Deribit's public trade history under your decision of 12 December 2026, and its own notes
on the terms are in the package still to be verified; whether and how to mention that is your decision, and
one on which legal advice would be reasonable. The engine itself has never contacted a Deribit host.

> **Subject:** Request for permission: public BTC option trade data for a US resident's private use
>
> Hello,
>
> I am a private individual resident in the United States. I understand that I cannot be a Deribit customer,
> and I am not asking to trade. I would like to know whether I may receive your public market data, and I ask
> for your written permission if it is needed.
>
> The data: public BTC option trades (the `trades` subscription for BTC options and the public trade history
> of the last 24 hours), with the fields you publish for each trade: timestamp, instrument, amount, direction,
> implied volatility, index price, and the block-trade and Block RFQ identifiers.
>
> The use: one program on my own server reads them without displaying anything and uses them only as one
> input when deciding my own orders on a regulated US venue (not on Deribit). It keeps about 25 hours of
> trades in memory. Nothing is displayed, published, shared or sold, and I have no customers.
>
> 1. May a US resident receive that data from your public API for this use? If your terms do not allow it as
>    they stand, would you grant written permission, and on what conditions?
> 2. If not directly, is there a data vendor you authorize from whom a US-resident individual may obtain the
>    same trades with the same fields (in particular your own per-trade implied volatility and index price),
>    in real time?
> 3. If the answer to both is no, please say so plainly, so that I do not use the data.
>
> A written reply that I can keep would be very helpful. Thank you.

---

## What stays out of every message

The strategy and its inputs beyond what is written above; the research, its dates and its results; the test
window; your Kalshi account identifiers; anything about performance. If a venue asks a follow-up question that
touches any of these, the answer is yours to give, not the engine's.

## Sources

Search summaries of public pages, read 2026-12-21; the pages could not be opened from the build session.

* Coinbase, Market Data Terms of Use: https://www.coinbase.com/legal/market_data ; institutional market data:
  https://www.coinbase.com/institutional/market-data ; Exchange rate limits:
  https://docs.cdp.coinbase.com/exchange/rest-api/rate-limits
* Kraken, API guide notices: https://docs-legacy.kraken.com/api/docs/guides/global-intro/ and
  https://docs.kraken.com/api/docs/guides/global-intro/
* Bitstamp, API page: https://www.bitstamp.net/api/ ; EU client agreement (hosted by Robinhood):
  https://cdn.robinhood.com/assets/robinhood/legal/eu-crypto-user-agreement.pdf
* Deribit: see the list in `OPTIONS_ADAPTER_SPEC.md`.
* Kalshi: see `KALSHI_SUPPORT_QUESTION.md` and `KALSHI_API_NOTES.md`.
