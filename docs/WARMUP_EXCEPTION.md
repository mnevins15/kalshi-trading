# The Coinbase warm-up exception: proposed, NOT adopted, disabled by default

The owner proposed this on 22 December 2026. **This build does not adopt it.** The owner's date policy is in force,
and nothing in this file lifts it. Code: `src/kalshi_trading/modes/warmup.py`. Tests: `tests/test_warmup.py`, all on
made-up candles and a scripted venue.

## What the exception would be

It is the only proposed exception to the engine's trading date policy. It allows **fresh Coinbase Exchange BTC-USD
one-minute candles**, fetched by this engine from the venue's public candle history after the official read. They
are used for one purpose only: to initialize **one forward start** of Strategy A.

Without it, nothing stamped in `[2026-12-07T00:00Z, 2026-12-30T00:00Z)` ever enters the engine. The frozen variance
clock's 63-day history is therefore first complete on **2027-03-04** (`OPS_HANDOFF_COMPARISON.md` §6). That date,
and its arithmetic, are unchanged while the exception is not adopted. `tests/test_warmup.py::test_the_build_does_not_adopt_it…`
pins this.

## Why a disabled implementation is permitted, and what needs the owner's decision

No owner instruction or registration forbids building it disabled. In this build:

* no minute of the window can be fetched or held;
* the code reads `ADOPTED = False`;
* every test that exercises the exception sets `ADOPTED` for itself.

Two instructions bear on **adopting** it, and only the owner can weigh them:

* **"Keep all December 8–28 data out of this repo permanently"** (the first build request). Under the exception,
  candles of 7 to 29 December would sit in the server's state folder (`/var/lib/kt/state/warmup-exception.db`).
  They would never be in Git. `.gitignore` already excludes `state/` and `*.db`, and no command exports them. Whether
  "this repo" covers the running engine's state is the owner's call. The engine's guard has so far treated it as
  covering everything the engine holds (§6 of the comparison).
* **"Never feed trading results into either registered test"** and the frozen-test seal. The exception gives no access
  to research's recordings. It fetches only fresh public candles, it never reads a file, and nothing flows back.
  That has been checked here; it is not a release.

## What adopting it takes, in order (a date alone does nothing)

1. **A reviewed code change** of one line: `ADOPTED = True` in `modes/warmup.py`. Until then everything below is
   refused, whatever is on record.
2. **The release acknowledgment** on record (`kt ack-release`): the official read has occurred.
3. **The owner's two statements.** The engine records them but cannot verify them.
   * `--evaluation-archived`: that the official evaluation is complete and archived, and where.
   * `--permission-scope`: the scope of the venue's data permission, and that it covers these dates and this use.
4. **The owner's approval for one forward start F**:
   * `kt warmup preview` shows the exact interval and its count;
   * `kt warmup approve` takes that preview's exact phrase, within five minutes, once.
   * F must lie ahead, at most seven days ahead, and after the release acknowledgment. A preview is refused while
     another approval is in force.
5. **The existing, separate candle-backfill authorization**, with `--warmup-exception`. It has its own:
   * preview and phrase;
   * budget of requests;
   * `[backfill] enabled = true`;
   * STOP check;
   * gate check before every request. Every request also checks that the exception is still in force: revoked,
     not adopted or released, and the run ends.
6. **Read only at or after F.** The exception's minutes are handed to a strategy process started at or after F, and
   read by the pilot's history gate from then.

## The interval: computed, never named

For a forward start F:

| | |
|---|---|
| first minute | F's UTC day − 63 days − 1 minute (the minute before the 63 complete days gives the oldest its first return) |
| end | F rounded down to its minute: every minute completed by F, none after |
| expected count | 1 + 63 × 1,440 + the completed minutes of F's own day |
| held under the exception | the part inside `[2026-12-07T00:00Z, 2026-12-30T00:00Z)` only |
| fetched under the existing policy | the part before the window and the part after it, by `kt backfill` as today |

**Worked example (hypothetical), F = 2027-01-04T15:00:20Z:**

* **The whole interval:** 2026-11-01T23:59Z to 2027-01-04T14:59Z, **91,621 minutes**
  (1 + 90,720 + 900).
* **Held under the exception:** 2026-12-07T00:00Z to 2026-12-29T23:59Z, **33,120 minutes** in 111 requests of at
  most 299 minutes each.
* **Fetched under the existing policy:**
  * 2026-11-01T23:59Z to 2026-12-06T23:59Z: 50,401 minutes;
  * 2026-12-30T00:00Z to 2027-01-04T14:59Z: 8,100 minutes.

`kt warmup plan --forward-start …` prints this for any F; it is arithmetic only and works while the exception is not
adopted. Other cases:

* **A start on or after 2027-03-04** is refused as not needed: the policy alone gives the whole history.
* **A start before the read** is refused.
* **Starts from 2027-02-09 on** hold less of the window. For example, F = 2027-02-20 holds 18 December 23:59 to
  29 December 23:59 (15,841 minutes).

## What it is limited to, and how that is enforced

* **One record of its own**, `warmup-exception.db`, bound to the approval it was made under. A record made under
  another approval, or holding a minute outside the approved range, is not reused or read. It accepts:
  * only minutes inside the approved range;
  * only the venue's history (`origin = "rest"`): no stream, no file, no import.
* **The engine's ordinary record** (`spot-minutes.db`) still refuses every minute of the window, exception or not.
* **The request.** `live.candle_fetch(held=…)` asks for nothing beyond what the exception holds. Every other candle
  request is refused inside the window as before.
* **The reader.** `store.read_answer(…, held)` drops and counts every row outside the held range, before anything
  is stored. A venue that sends the candle of 30 December 00:00, or candles from before 7 December, adds nothing to
  this record.
* **Read only at or after F.** `warmup.for_process` returns nothing before F. `warmup.hand_over_rows` refuses before
  F. Nothing reads the record while the exception is not in force.
* **Not by a replay.** Replay reads no spot record at all.
* **No export.** No command lists its minutes. `kt warmup status` shows counts and dates only. Disarm leaves the
  file alone ("not a ledger") and ends any backfill under it.
* **Revocation.** `kt warmup revoke --why …` ends the approval. Its record stays on disk, read by nothing, until the
  owner removes it.

## Readiness: what the warm-up decides, and what it does not

**It decides** the pilot's history gate: the 63 whole days the frozen clock reads, and the minute before them, at F
and after. That gate keeps every rule it had:

* a minute neither held nor confirmed absent blocks;
* a single empty answer confirms nothing;
* a confirmed absence inside the seven-day window still blocks the pilot (the seven-day mean has no value there);
* download tolerances never make a missing minute valid or fill it.

`test_one_missing_required_minute_is_never_made_ready_by_the_downloads_tolerances` shows a single missing minute of
the window keeping the history incomplete.

**It does not decide** any of the following, each of which keeps its own gate:

* the release;
* the options input;
* the hourly ladder;
* parity;
* the shadow record and its eight healthy markets;
* Stage B;
* the pilot's own approval and arm.

`test_a_valid_warm_up_is_not_readiness_of_…` runs the pilot gates with a complete warm-up and finds them still
blocked.

## What it can never be used for

* **Other dates.** The interval is computed from F and never named; `kt backfill … --warmup-exception` refuses
  `--days`, `--since` and `--until`.
* **Other products, venues or sources**, research's recordings and files included.
* **General-purpose export.**
* **Retrospective strategy evaluation.** F lies ahead at preview and at approval, and the minutes go only forward.
* **Changing the frozen loaders**, research's evaluation or the registered result.

## Commands (all refused in this build except `plan` and `status`)

```
kt --config $CFG warmup plan --forward-start 2027-01-04T15:00        # arithmetic only, at any time
kt --config $CFG warmup status [--json]                              # files only
kt --config $CFG warmup preview --forward-start <UTC> --evaluation-archived "<your statement>" --permission-scope "<your statement>"
kt --config $CFG warmup approve --run-id <id> --approve "WARMUP EXCEPTION <id> <hash16>"     # within five minutes, once
kt --config $CFG warmup revoke --why "<reason>"
kt --config $CFG backfill plan --warmup-exception                    # files only
kt --config $CFG backfill preview --permission "<terms>" --warmup-exception [--check-days N]
# then the usual `kt backfill arm` and `kt backfill run` (the only command that asks a host for anything)
```

None of these can send an order.
