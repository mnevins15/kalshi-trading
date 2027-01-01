# The Coinbase warm-up exception: proposed, NOT adopted, disabled by default

The owner proposed this on 22 December 2026. **This build does not adopt it.** The owner's date policy is in force,
and nothing in this file lifts it. Code: `src/kalshi_trading/modes/warmup.py`. Tests: `tests/test_warmup.py`, all on
made-up candles and a scripted venue.

**The owner's decision of 22 December 2026 (later the same day).** The owner accepts the design of a narrowly scoped
exception: fresh Coinbase Exchange BTC-USD one-minute candles, held in private server state, strictly for forward
initialization. The possible exception includes the necessary buffers of 7 and 29 December: the held range is the
whole window `[2026-12-07T00:00Z, 2026-12-30T00:00Z)` that the interval reaches, those two days included. All
research recordings, retrospective runs, other feeds and other date exclusions remain protected. Research reports no
registration conflict. `ADOPTED` stays False in that round: no approval, no backfill, no release. The seven-day
planning horizon (`LEAD_MOST_S`) and the five-minute approval window (`ARM_WITHIN_MS`) are kept, provisionally. The
checks asked for then, and the retention and removal plan, are in the last two sections.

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
2. **The owner's permission for `history`** in force (`kt permit`, `RUNBOOK.md` section 4). It stands where the release
   acknowledgment stood, which is closed in this build. Below, "released" means that it is in force.
3. **The owner's two statements.** The engine records them but cannot verify them.
   * `--evaluation-archived`: that the official evaluation is complete and archived, and where.
   * `--permission-scope`: the scope of the venue's data permission, and that it covers these dates and this use.
4. **The owner's approval for one forward start F**:
   * `kt warmup preview` shows the exact interval and its count;
   * `kt warmup approve` takes that preview's exact phrase, within five minutes, once.
   * F must lie ahead, at most seven days ahead, and after that permission began. A preview is refused while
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
  file alone ("not a ledger") and ends any backfill under it. In a build that does not adopt the exception, disarm
  and every restart also revoke an approval on record, for good.
* **Revocation.** `kt warmup revoke --why …` ends the approval. Its record stays on disk, read by nothing, until the
  owner removes it.

## Readiness: what the warm-up decides, and what it does not

**It decides** the pilot's history gate: the 63 whole days the frozen clock reads, and the minute before them, at F
and after. That gate keeps every rule it had:

* a minute neither held nor confirmed absent blocks, once its UTC day is over (`docs/LAUNCH_CRITERIA.md`: the running day);
* a single empty answer confirms nothing;
* a confirmed absence inside the seven-day window still blocks the pilot (the seven-day mean has no value there);
* download tolerances never make a missing minute valid or fill it.

`test_one_missing_required_minute_is_never_made_ready_by_the_downloads_tolerances` shows a single missing minute of
the window keeping the history incomplete.

**It does not decide** any of the following, each of which keeps its own gate:

* the permission for the run;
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

## Edges checked on 22 December 2026 (tests on made-up candles)

**The newest completed minute is never asked for before it has ended.** The interval ends with the last minute that
has completed by the start, never the one the start falls in: a start at 15:00:00, :02, :05, :30 or :59 ends with
14:59. Three paths ask for candles, and each waits for the minute's end:

* the live run's own warm-up (`store.Backfill`) asks for a minute 5 seconds after it ends at the earliest
  (`SETTLE_S`): 14:59 from 15:00:05 on;
* `kt backfill`, under the owner's policy, only for minutes that ended an hour ago or more (`SETTLED_S`);
* the exception's own backfill: its newest minute is 29 December 23:59, so it can be authorized only from
  30 December 01:00 on.

`test_the_newest_completed_minute_is_never_asked_for_before_it_has_ended`.

**UTC midnight.** A start at exactly 2027-01-05T00:00:00Z needs the minute before 3 November and the 63 days from
3 November to 4 January: 90,721 minutes, none of its own day. One second earlier, 4 January 23:59:59, needs the 63
days from 2 November and 1,439 minutes of 4 January: 92,160. At midnight the history gate reads 3 November to
4 January, complete, and the process is handed exactly the interval. At 23:59:59 an approval for midnight hands
nothing over. `test_a_forward_start_at_utc_midnight_and_the_second_before_it`.

**A delayed start works, within 15 minutes, and is handed only what its own start needs.** An approval names one
forward start F. A process started later than F, but before F + 15 minutes, gets the history ITS start needs:

* later the same day: the same minutes of the window, plus the minutes completed since F, which come from the
  ordinary record under the owner's policy;
* on a later UTC day: fewer minutes of the window. The hand-over used to start at the 64th day before the start
  (`store.LOAD_DAYS`, as the policy's own record is handed), so a start on a later day than F would also have been
  handed the 1,439 minutes of the window before its own first minute. **Changed in this round:**
  `warmup.hand_over_rows` now hands the exception's minutes only from the minute before the start's own 63 days
  (`warmup.needed_from`). The older minutes stay in the record and are read by nothing. Example: approved for
  23:50 on 20 February (the record holds from 18 December 23:59), started at 00:04 on 21 February. It is handed
  19 December 23:59 to 21 February 00:03, 90,725 minutes, exactly its interval;
* from 4 March 2027 on, no start needs a minute of the window, and none is handed, even while an approval is in force.

`test_a_delayed_start_is_handed_only_what_its_own_start_needs`.

**An unused approval lapses 15 minutes after its forward start** (the owner, 22 December 2026). Used means that a
strategy process started under it: the run puts its use on record (`warmup.record_use`) before a minute of the
window is handed, and if that cannot be written it raises and hands nothing. At F + 14:59 an unused approval is in
force; at F + 15:00 it has lapsed, and a process starting then gets only what the owner's policy gives. The next
`kt recover` or `kt disarm` revokes it for good, so that a clock set back later changes nothing. A used approval does
not lapse: a restart of the forward run a day later is handed what its own start needs, and the use stays as first
written. The earlier limits are unchanged: the preview's five minutes, the seven-day horizon, a forward start ahead.
`test_an_unused_approval_lapses_15_minutes_after_its_forward_start_and_a_used_one_does_not`,
`test_the_use_is_on_record_before_a_minute_is_handed_or_nothing_is_handed`.

**Restart, expiry and revocation never bring back a stale approval:**

* **A preview not yet approved** is revoked by the restart (`kt recover`, run at every service start). Its phrase is
  refused afterwards.
* **An expired preview** stays refused across a restart. The seven-day horizon holds to the second: a start exactly
  seven days ahead is accepted, one second more is refused.
* **An approval in force** is neither renewed nor widened by a restart: the same run id, forward start and interval.
  A backfill under it is ended by the restart and never resumed; it needs a new backfill authorization.
* **A revoked approval** stays revoked across restarts. Its preview's phrase is refused. Its record written back
  exactly as it was is still refused: the revocation is recorded under its run id, apart from the record.
* **Changed in this round: an approval never outlives a build that does not adopt the exception.** At every restart
  and every `kt disarm`, a build with `ADOPTED = False` revokes an approval still on record, for good
  (`warmup.revoke_unless_adopted`). A later build that adopts the exception again finds it revoked and needs a new
  preview and approval. Today there is no approval on record, so this changes nothing on the server.
* **Restoration never revives an approval** (the owner, 22 December 2026). An approval records the boot it was made
  on (`/proc/sys/kernel/random/boot_id`, which Linux draws anew at every boot) and is in force on that boot only. A
  server restored from a snapshot is a new instance booted afresh: its copy of the approval, revoked or not, is never
  in force there, and its first `kt recover` revokes it for good. A plain reboot ends an approval the same way. A
  machine whose boot cannot be read makes no approval. **The same-boot rollback** (an old `control.db` copied back
  onto the same running machine, without a reboot) no longer brings an approval back: see the next section.

`test_restart_expiry_and_revocation_never_bring_back_a_stale_approval`.

## Same-boot rollback: the limit, and its mitigation (built, inert while not adopted)

The owner, 23 December 2026: a reboot ends an approval, and a restored or manually copied ledger must never authorize
anything by itself; the same-boot limit and a mitigation are to be documented before adoption.

**The limit, until this change.** The boot binding sees a reboot and a restored snapshot (both have a new boot id). It
cannot see a ledger written back onto the same running machine: the copy holds the same boot id, so an approval
revoked after the copy was made was in force again (the earlier test showed it).

**The mitigation.** An approval is in force only while this boot's runtime record shows it approved and not revoked.
That record is a folder in `/run` (`warmup.RUN_DIR`, `/run/kt-warmup`): memory, emptied at every boot, outside every
ledger and in no snapshot or file backup, so copying ledgers back cannot touch it.

* `kt warmup approve` writes `approved-<run id>`, holding the approval record's digest, once, after the ledger has it.
  A crash between the two leaves the approval not in force. Without the folder, or with a link in its place, no
  approval is made.
* `kt warmup revoke`, `kt disarm` and `kt recover` write `revoked-<run id>` first, then the ledger.
* In force needs both the ledger and the runtime record: a revocation in either, an approval the runtime record never
  saw (a ledger copied from another folder or machine), a digest that differs, or a folder that cannot be read: not in
  force. The next `kt recover` or `kt disarm` revokes such an approval in the ledger too, for good.
* `kt warmup status` shows the runtime record: approved, REVOKED on this boot, NOT THERE, or cannot be read.

**What adoption must add (not done; nothing is installed by this change).** The folder at every boot, user kt, mode
0700: one systemd-tmpfiles line (`d /run/kt-warmup 0700 kt kt -`) and write access to it for the units that run
`kt recover` and `kt disarm` (`ReadWritePaths=/run/kt-warmup`). Until then no approval can be made, and none is in
force: the failure is closed. The whole plan is in the next section.

## The smallest activation plan, after the owner's decisions (a plan only, 27 December; nothing here is built or installed)

**The owner's decisions come first, and none is made.** A date decides none of them.

1. Adopt the exception, in writing, after the completed and archived read and your permission for `history`.
2. The scope of Coinbase's permission: these dates, this use.
3. Whether the 5 pm study's 1,680 Coinbase spot minutes are inside it. Research reports that Coinbase spot minutes
   alone do not violate that study (owner, 27 December). Every other exclusion stays as it is.
4. The forward start F, at most seven days ahead of its approval.

**Then four small changes, each reviewed apart, in this order.**

| # | Change | Where | Why |
|---|---|---|---|
| 1 | `ADOPTED = True`, one line, with the tests that pin it false changed in the same commit | `modes/warmup.py`; `tests/systemd/check_update.sh` step 8b and the warm-up tests | everything else is refused until then |
| 2 | The runtime folder at every boot: `d /run/kt-warmup 0700 kt kt -` as `/etc/tmpfiles.d/kt-warmup.conf`, written by the bootstrap and created once at install (`systemd-tmpfiles --create`) | `deploy/bootstrap.sh` | without the folder no approval can be made |
| 3 | `ReadWritePaths=/run/kt-warmup` for `kt.service` and `kt-shadow.service` | `deploy/systemd/` | both run under `ProtectSystem=strict`, where `/run` is read-only. `kt.service` runs the restart's recovery, which writes a revocation there first. The feed owner must find the folder writable to treat an approval as in force (`warmup._runtime_ok`). Without the line both fail closed: no approval is in force for them |
| 4 | A rehearsal of the three under real systemd on a disposable machine: approve, feed owner start, service restart, `kt disarm`, an emptied `/run` | a CI job beside `check_update.sh` | none of this has run under systemd |

The owner's own commands (`kt warmup …`, `kt backfill …`, `kt disarm`, `kt recover`) run outside a unit, as user kt:
they need the folder only. The isolated sender never reads it: it takes the history evidence the feed owner
published.

**The forward start is the observe run's start, not the pilot's opening.** Under the launch criteria an observed
market counts only on a whole history, so the exception's minutes must be on hand when observation starts.

* For observation starting 30 December 22:40 UTC: `warmup.interval(F)` runs from 27 October 23:59 to 30 December
  22:39, 92,081 minutes. Of them 33,120 are held under the exception (7 December 00:00 to 29 December 23:59), 57,601
  come before and 1,360 after, both under the existing policy. The first market that run covers by its look-backs
  opens at 23:45 on 30 December, and reads from 27 October 23:59: the lower bound holds.
* A forward start at the pilot's opening instead (31 December 05:30) would begin at 28 October 23:59, and an observe
  run of 30 December would be handed nothing: its markets could not count.
* A strategy process must start under the approval within 15 minutes of F (`LAPSE_UNUSED_S`), or it lapses. Once
  used, it stays in force for the paper run and the pilot's gate on the same boot.
* The study's minutes: 1,680 lie in the part held under the exception (14 dates, 16 to 29 December, 120 minutes
  each). The whole interval of this example holds 1,800: the other 120 are 30 December 20:00 to 22:00, outside the
  window and fetched under the existing policy.

**Reboot behaviour.**

* `/run` is emptied at every boot, and the approval is bound to the boot's id: a reboot ends the approval for good.
  The next `kt recover` or `kt disarm` writes that into the ledger.
* The minutes already fetched stay on disk, read by nothing. A new approval, with a new forward start, is needed
  before any process reads them again. If the new start falls on a later UTC day, the interval begins a day later
  and stays inside what is held.
* A reboot also restarts the feed owner, so the look-backs and the run of eight start again whatever the exception.
* The host's pending reboot (reported 27 December) should therefore come before any approval, not after it.

**Not part of this plan.** The options input: its production adapter stays blocked, and no market can count without
it. Removal of the held minutes follows the retention plan below.

**What it does not cover.**

* The candle backfill's own authorization (`modes/backfill.py`) is single-use and expires 5 minutes after its preview.
  A control ledger copied back inside those 5 minutes, from before its arm, shows it unused; a second arm still needs
  its phrase typed again, the exception in force, and the same interval and request budget. No other minute can be
  asked for.
* The trading ledgers: `docs/EXECUTION_KEY.md` §9 ("Its lifetime"). A restored or copied ledger arms nothing there
  either; its residual is named in that section.

Tests: `test_restart_expiry_and_revocation_never_bring_back_a_stale_approval` (the copy written back after a
revocation stays revoked), `test_a_ledger_copied_or_restored_onto_the_running_machine_never_brings_an_approval_back`
and `test_without_this_boot_s_runtime_record_no_approval_is_made_and_none_is_in_force`.

## Retention and removal plan, including snapshots (a plan only: nothing is removed now)

**Today** the exception is not adopted. No minute of the window has been fetched, and no file holds one. There is
nothing to remove.

**If it is adopted and used, the minutes of the window can exist in these places only:**

| where | what | how long |
|---|---|---|
| `/var/lib/kt/state/warmup-exception.db` (and its `-wal` and `-shm` files) | the candles held under the approval | until the owner removes it |
| the memory of a strategy process started at or after F | the minutes it was handed | until that process ends |
| Lightsail's automatic snapshots of the instance | the whole disk, so this file as it was that day | Lightsail keeps the seven most recent; each new one replaces the oldest |
| manual snapshots (made by the owner, or copied from an automatic one) | the same | until the owner deletes them |

They are never in Git (`state/` and `*.db` are ignored), never in the ordinary spot record (it refuses every minute of
the window), never in a report, the journal or `status.json` (counts and dates only), and no command exports them.

**When they are no longer needed.** From 2027-03-04T00:00Z no start needs any minute of the window: the owner's
policy alone gives the whole history. A running process does not read the file again. It is read only when a
process starts and by the pilot's history gate. After a revocation the file is read by nothing.

**Removal, by the owner, when the time comes (not now), in this order:**

1. `kt --config $CFG warmup revoke --why "<reason>"`, if not already revoked. `kt --config $CFG warmup status` must say
   `in force: no`.
2. `kt --config $CFG disarm`: ends any backfill under it.
3. Make sure no strategy process that would still need it is about to start.
4. Delete the file and its two companions:
   `sudo rm /var/lib/kt/state/warmup-exception.db /var/lib/kt/state/warmup-exception.db-wal /var/lib/kt/state/warmup-exception.db-shm`
   (a companion that does not exist is reported, and the others are still removed).
   `kt --config $CFG warmup status --json` then shows `"record_on_disk": false`.
5. **Snapshots.** Automatic snapshots that hold the file age out by themselves: seven days after the file is removed,
   none is left. A manual snapshot made while the file existed holds it until the owner deletes it in the
   Lightsail console (the instance's **Snapshots** tab), or keeps it knowingly. Deleting the instance deletes its
   automatic snapshots, not its manual ones.
6. Deleting a file frees its blocks; it does not overwrite them at once. **The owner decided on 22 December 2026 not
   to delete backups or rebuild the server.** Retained snapshots therefore keep the file as it was. A server restored
   from one holds the file but no approval in force (the boot binding above), so the file is read by nothing there.

**What stays on purpose:** the control ledger's records of the approval, its revocation, its exposure entry
(`[2026-12-07, 2026-12-30)`, "under the warm-up exception") and the backfill's counts. They hold dates, counts and
digests, no price. They are the record that the interval was exposed.

**After restoring any snapshot**: `kt --config $CFG warmup status` shows `in force: no` and `made on this boot: NO`,
and the service's first start has revoked the approval for good. If the file had been removed after the snapshot,
removing it again follows step 4, at the owner's decision. Then the reconciliation the server guide asks for after
any restore (`SERVER_SETUP.md` §6).

## 4 January 2027, on invented data (Prompt 16; `tests/test_january.py`)

What the pilot's gate would allow on 4 January 2027: under the build as shipped, and under this exception adopted in
a test only (`ADOPTED` stays False in the build). Rechecked in Prompt 17 under the stricter qualification (below). Every candle, option trade, listing, paper market and time is made
up; nothing is fetched or measured. The feed owner starts at F = 15:00:20 UTC. Every other input is taken as healthy
all day, paper markets as otherwise clean, results 60 s and candle comparisons 130 s after a close. The options
input runs on the disabled adapter's fake rig, its record starting 24 hours before the first decision (3 January
15:15:00.001). The eight markets, the one quarter-hour between, the arm while not yet open, the 5 pm exclusion and
the pilot's own coverage are read through the gate's own functions.

**The build as shipped (the owner's date policy).** No pilot on 4 January.
* The 63-day history is incomplete. The seven-day mean has no value: its window reaches 28 and 29 December.
* The seven days are whole from 6 January 00:01:00. The 63 days and their preceding minute are whole from a start on
  4 March 00:00:00.
* The first pilot opening the whole sequence then allows is **05:30 UTC on 4 March** (00:30 New York). The figure
  given here until 27 December, 00:15 on 4 March, rested on eight paper markets of 3 March 22:00 to 00:00: each is one
  minute of history short, and under the launch criteria none counts (`tests/test_launch_calendar.py`).
* This is a calendar limit, not missing data.

**How to read the tables below (27 December).** They show what the pilot's gate alone allows once a paper run is in
place at F. They were written before the paper phase needed its own eight observed markets (Prompt 23) and before
the launch criteria (Prompt 26). From one feed owner's start the whole sequence takes at least 6 h 30 min: an hour
of look-back, eight observed markets, the checks, an hour of look-back for the paper run, eight paper markets and
the quarter-hour between. None of the 4 January openings below is reachable from a 15:00:20 start. The tests behind
the tables still hold for the pilot's gate; the sequence as a whole is in `docs/LAUNCH_CRITERIA.md`.

**With the exception.** The spot history is whole at F. That is all the exception decides: every other gate is
unchanged.

| options input on 4 January (invented) | options ready from | earliest pilot opening, UTC (New York) |
|---|---|---|
| (ii) an older expiry with a usable trade on 31 December (read back 78 windows, 104 requests) | 15:15, the first grid served | **18:30** (13:30) |
| (iii) a delayed block stamped after, or before, the record's start | unchanged (counted, never a fault) | 18:30 (13:30) |
| (iii) a delayed block stamped inside the window (29 December), published 16:20 | its batch refused; the 16:20 grid lost | 18:45 (13:45) |
| (i) an expiry made 4 December, no usable trade since 30 December (read-back cut at 30 December 00:00, 112 windows, under 200 requests), first trading at 16:52:30 | 16:55 | 19:15 (14:15) |
| (i) the same, first trading at 18:29:00 | 18:30 | 20:45 (15:45), the last on 4 January |
| (i) the same, first trading at 18:29:01 or later | 18:35 | 00:15 on 5 January (19:15 on 4 January) |
| (i) the same, never trading | blocked while it can be one of the two expiries the rule reads (here through 8 January 07:00) | none |

**The stricter qualification, adopted (Prompt 17; `series.Watch.look_back_record`, `pilot_live._market_faults`).** A
paper market counts toward the eight only if every decision second from its first eligible one through its last had
every look-back the rule reads received unbroken: the index's hour with its 5.001 s boundary sample, the ladder's
preceding minute, 30 s of each venue's flow. The shadow run judges this beside the rule with the same
`lookback.InputCoverage` the evaluator uses, from its own start; it is never added to the hub's health, so the paper
decisions, orders and frozen ledgers are what they were. A market without that judgment, or with one second short,
does not count; earlier markets stay diagnostic. Prompt 16's "as coded" column (17:30 for (ii)) is gone: the gate
now gives what was the stricter reading.

The timeline through the shadow run's own parts (`tests/test_january.py`, `test_the_first_pilot_on_4_january_under_the_stricter_qualification`),
every other input healthy. In January New York is UTC−5; 4 January is a New York close date of the 5 pm block, so the
markets closing 21:15 to 22:00 UTC (16:15 to 17:00 New York) are never paper markets.

| case (invented) | paper markets before the pilot that do not count | first pilot, UTC (New York) |
|---|---|---|
| positive: the feed owner from 15:00:20 (10:00:20); the index covered from 16:00:26 | 15:15 to 16:00 (the 16:00 market short for its first 26 s) | **18:30** (13:30) |
| the boundary sample in time: from 15:14:54.999 | 15:15 to 16:00 | 18:30 (13:30) |
| one millisecond late: from 15:14:55.000 | 15:15 to 16:15 (the 16:15 market's first decision 1 ms short) | 18:45 (13:45) |
| a gap: Kalshi's numbering broken at 17:05:00 (12:05) | 15:15 to 16:00, and 17:00 to 18:00 (the index's hour until 18:05:06) | 20:30 (15:30) |
| a gap: Kraken's connection ends at 17:05:00 | 15:15 to 16:00, and 17:00 (30 s of flow) | 19:30 (14:30) |
| the 5 pm exclusion: the feed owner from 19:00:20 (14:00:20) | 19:15 to 20:00; then 20:15 to 20:45 count but the excluded hour breaks the run | 00:15 on 5 January (19:15 on 4 January) |

**Calendar constraints** (dates, whatever the data):
* The release: no acknowledgment before the read's scheduled start, 30 December 00:40 UTC, and none without the
  owner's stated completion time and evidence (`guards.release_problem`).
* The spot history under the policy: 4 March 2027.
* The exception's approval: its seven-day planning horizon and five-minute approval window (both provisional), its
  lapse 15 minutes after an unused forward start, and its end at a reboot.
* The 5 pm exclusion on each New York close date from 16 December to 9 March:
  * the markets closing 21:15, 21:30, 21:45 and 22:00 UTC are never run;
  * the last pilot before them opens 20:45 (closing 21:00);
  * the next opens 00:15 the following day.
* The options record: it starts 24 hours before its first decision. No request touches 7–29 December, and a
  read-back stops at 30 December 00:00.
* The read-back's cost grows by 24 windows a day since 30 December. One expiry in doubt with no trade since then
  would spend the 600-request ceiling (provisional) on its own once the record starts after 22 January 23:00.
* The index look-back: 1 h and 5.001 s after the feed owner's start (16:00:26 for 15:00:20).
* The gate's own sequence: eight markets, 130 s of checks, then one quarter-hour between, so the pilot opens no
  sooner than 2 h 15 min after the first of the eight opens.

**Missing data, not the calendar**, each of which blocks:
* a missing spot minute (download tolerances never fill it);
* an expiry in doubt that has not traded;
* a protected stamp on the stream;
* any feed break (it restarts the source and the run of eight);
* any ladder difference;
* a refused required ticker.

**Unknowable without live observation:**
* whether Deribit answers from Ohio, and its IV units;
* the venue's listings, instrument creation times, and which expiries trade when;
* how late block trades are published;
* the real request counts and splits;
* the candles' completeness for the 63 days;
* feed gaps, reconnections and latency;
* the ladder's agreement with the published candles;
* whether the paper markets have eligible seconds on real inputs;
* KXBTC15M's fees;
* the BRTI channel's entitlement and field semantics;
* the round trip to the exchange.

## 30 December 2026, on invented data (Prompt 22; `tests/test_december.py`)

When observation, a qualified shadow and a pilot opening could first happen after the official read. Nothing here is
a measurement or a forecast: every trade, listing, paper market and time is made up, nothing is fetched, and the
release acknowledgment is a made-up record in a test. The exception is adopted only in a test (`ADOPTED` stays
False). New York is UTC−5. Results are taken 60 s and candle comparisons 130 s after a close, as in January.

**The calendar the code enforces.**
* The read: 30 December 00:40 UTC (29 December 19:40 New York), as scheduled. An acknowledgment is refused before
  that start (`guards.READ_SCHEDULED_MS`; builds up to f5ec049 allowed 00:00 UTC) and without the owner's statement
  that the read is complete, was eligible and is archived, its completion time and their evidence; a date alone opens
  nothing. A made-up one at 00:50 is the earliest case below.
* Observation can start once the acknowledgment is on record and the owner has armed an observe-phase shadow run:
  00:50:20 at the earliest. Its index look-back is whole 1 h 5.001 s later (01:50:26).
* The options record's first whole widest window: **31 December 00:00:00 UTC (30 December 19:00 New York)**. The
  window (g − 24 h, g − 60 s], 23 h 59 min, open at its start and closed at its end, must lie wholly after 30 December 00:00 (`deribit.first_grid`); no request touches
  7–29 December, and an expiry whose only trades lie inside the window has no permitted read-back
  (`deribit.read_back_span` gives none at the record's start). Such an expiry stays in doubt until it trades again:
  with one first trading at 00:52:30, its grids 00:00 to 00:50 are refused and its first good grid is 00:55. This is a
  calendar lower bound; live availability from Ohio is unknown.
* The 5 pm exclusion on 30 and 31 December: the markets closing 21:15, 21:30, 21:45 and 22:00 UTC are never run.
* The spot history under the owner's policy: the seven-day window is first whole on **6 January 2027 00:01 UTC
  (5 January 19:01 New York)**; the 63 days on 4 March 2027 at 00:00 UTC. Under the launch criteria (27 December)
  the first pilot opening is then **05:30 UTC on 4 March (00:30 New York)**, not 00:15: see "The spot history under
  the policy" below.

**The first pilot opening if every other gate were met** (the exception adopted, the options input attached and
healthy, every paper market otherwise clean). Two readings:

| release (invented) | the paper phase straight from the release | with the observe phase first (the gate as built now) |
|---|---|---|
| acknowledged 00:50 on 30 December | **31 December 02:15** (30 December 21:15) | paper gate met 31 December 02:02:10; pilot **05:30** (00:30) |
| the same, an expiry in doubt until 00:52:30 | 31 December 03:15 (22:15) | not computed |
| delayed to 31 December 14:00 | 31 December 17:30 (12:30) | gate 17:17:10; pilot **20:45** (15:45), the last before the 5 pm gap |
| delayed to 31 December 19:00 | 1 January 00:15 (31 December 19:15) | gate 1 January 00:02:10; pilot **03:30** (22:30) |

**Both columns are for a history without a gap.** Research reported one for 19 December, 128 minutes, and the exception's
history would hold it. With it no market counts before 21 February 2027 00:00 UTC, and the third column's first row becomes
**21 February 05:30 UTC (00:30 New York)** instead of 31 December (`tests/test_coinbase_gap.py`).

The second column is the early answer's reading. The third is what the build now enforces:
* The paper phase is armed only once the observe phase's own record shows its inputs whole for eight consecutive
  markets (`pilot_live.observed_inputs`).
* The paper run is a new process, and its look-backs start again from its own start. The index's hour costs a
  further hour: the first paper market is 03:15 instead of 02:15.
* Since 27 December a market counts, in either phase, only on a whole spot history at its own open and in every
  scheduled second (`docs/LAUNCH_CRITERIA.md`). With the exception adopted and its forward start at the observe
  run's start, the third column is unchanged.
* It also assumes what this build cannot do: that the observe phase shows the options input. In this build the
  options input is never shown, so the paper phase cannot be armed at all.

Both columns are lower bounds by the calendar alone.

**What blocks each stage in this build, whatever the date.**
* Observation: the owner's acknowledgment after the read, production reads switched on, and an observe-phase
  authorization. The options input is not observed.
* A qualified shadow (paper phase): the options input (adapter disabled; no evidence path) and, under the policy,
  the seven-day window (6 January). Also the eight observed markets, the release and the paper-trading approval.
* The pilot: all of the above, plus:
  * the 63 days, or the exception adopted by the owner;
  * a real-money approval of the model;
  * KXBTC15M fee evidence;
  * the Stage B proof;
  * the pilot's own arm.

## A release at 00:50: the first covered market, the first 50 minutes, the exact request (Prompt 23; `tests/test_release_calendar.py`)

Invented times; nothing fetched; `ADOPTED` stays False; New York is UTC−5.

**The first fully covered market after a missed open.**
* The acknowledgment at 00:50 UTC on 30 December (19:50 on 29 December in New York). The feed owner's first receipt
  is at 00:50:20.
* The 00:45 market opened before that. It is never seen from its open and never counted.
* The first market seen from its open is 01:00. The 01:00, 01:15, 01:30 and 01:45 markets each read the index from
  before 00:50:20: their open − 1 h − 5.001 s (`lookback.needed_from_ms`). None of them counts. The index's hour is
  the only blocker; the ladder's preceding minute and the 30-second venue flows are whole by then.
* **The first market with every look-back held opens at 02:00 UTC on 30 December (21:00 on 29 December in New
  York).** Eight in a row from it close at 04:00 UTC (23:00 in New York) at the earliest.
* With the acknowledgment at the read's scheduled start (00:40), the first such market is 01:45.
* These eight are the observe phase's markets. In this build they do not open the paper phase
  (`pilot_live.observed_inputs`). That also needs:
  * the options input, shown by the same markets (the adapter is disabled);
  * the seven-day spot window: 6 January 00:01 UTC under the policy.

**The first 50 minutes of 30 December.** No protected date covers them: the window ends at 00:00. But only what a
venue serves afterwards can be had afterwards:

| input | how it arrives | before 00:50:20 |
|---|---|---|
| Kalshi's BTC books, the hourly ladder's books, the index (BRTI through Kalshi) | live WebSocket, stamped on receipt | never received. No receipt is relabelled, no gap is bridged and nothing falls back |
| Coinbase, Kraken and Bitstamp trades | live, stamped on receipt; the rule reads 30 s | not needed: whole 30 s after the start |
| Coinbase minutes | REST candles | fetchable after the release from 00:00. The 23:59 minute of 29 December is refused. Needs a grant of the candles, then either the observe authorization's `--history-from` or the backfill's own authorization |
| option trades | REST history from the record's start, 00:00 | blocked in this build (no permitted route). The first whole window is 31 December 00:00 either way |

Nothing fetched afterwards moves a market's coverage. Coverage counts from each source's own first receipt.

**The spot history under the policy.**
* The seven-day window is first whole at 6 January 2027 00:01 UTC (5 January 19:01 in New York).
* A start on 4 March 2027 reads from 30 December 23:59, which is held.
* A start on 3 March reads from 29 December 23:59, which is never held. It is a day short until 4 March. Its 63 days
  (30 December to 2 March) all lie outside the window: the preceding minute is what fails.
* The first pilot opening is at **05:30 UTC on 4 March (00:30 in New York)**. The 6 January and 4 March 00:00 figures
  are unchanged. The earlier figure, 00:15 UTC, is withdrawn: see "What the 63 days gate" below.
* **3 March 00:01 or 4 March?** 30 December 00:00 UTC + 63 days + 1 minute = 3 March 00:01 UTC is the arithmetic of a
  rolling window. The frozen clock does not read one. A second reads the 63 whole UTC days before its own day and the
  minute before them (`warmup.needed_from`). Every second of 3 March therefore reads 29 December 23:59, which the
  policy never holds. The history is first whole at 4 March 00:00:00 UTC (3 March 19:00 New York), 23 h 59 min after
  the rolling figure (tests/test_history_calendar.py).
* **What the 63 days gate (the owner's launch criteria, 27 December; applied by the build since).** Every counted
  market, observed or paper, needs the 63 days and the minute before them at its own open, and the whole rolling
  windows in each scheduled second after it. The pilot's preview and arm read the whole history as before.
  * The eight paper markets of 3 March 22:00 to 00:00 UTC, on which the 00:15 figure rested, are each one minute
    short in every second. None counts. Observed markets of 3 March do not count either.
  * So the sequence starts at 4 March 00:00 UTC: eight observed markets (opens 00:00 to 01:45), the paper phase's
    gate at 02:02:10, the paper run a new process (its first covered market 03:15), eight paper markets (opens 03:15
    to 05:00), the pilot's gate at 05:17:10, and the first pilot opening at **05:30 UTC on 4 March (00:30 New
    York)**. The arm must come at least 2 s before the opening.
  * An earlier note here gave 02:15 UTC for this reading. It counted paper markets only, and no new process for
    the paper run. Both are corrected by `tests/test_launch_calendar.py`, which drives the gates' own functions.
  * What moves it later (a later release, a late or absent candle, a failed market, a restart) is listed in
    `docs/LAUNCH_CRITERIA.md`, "The calendar under these criteria".
* **The hypothetical exception with the study's 1,680 minutes left out.** The 63 days are first whole on 3 March
  00:00 UTC, so by the same sequence the pilot opens at 05:30 UTC on 3 March (00:30 New York): one day earlier than
  the policy. The
  seven-day window is whole from 5 January 22:01 UTC (17:01 New York). The build's exception holds the window whole
  or not at all (`warmup.Lift`), so leaving minutes out would be a further reviewed change; the test shows the
  arithmetic with a test-only stand-in. Decisions for the owner: adopting the exception after the archived read,
  Coinbase's scope, whether the study's minutes are inside it (research's seal), and the forward start, through the
  existing backfill preview and authorization. To implement: the reviewed `ADOPTED` change, and holes in the held
  window if the study's minutes stay out.

**The hypothetical exception: exactly what it would ask.** This is not consent, and nothing here adopts it. The
figures come from `warmup.interval(F)`:

| forward start F | first minute | last minute | minutes | held under the exception | fetched under the policy |
|---|---|---|---|---|---|
| 30 Dec 00:50:20 | 27 Oct 23:59 | 30 Dec 00:49 | 90,771 | 33,120: 7 Dec 00:00 to 29 Dec 23:59, in 111 requests of at most 299 | 57,601 before, 50 after |
| 31 Dec 05:30 | 28 Oct 23:59 | 31 Dec 05:29 | 91,051 | 33,120, the same | 56,161 before, 1,770 after |

The held part crosses three protected areas:
* the frozen test's 21 days (8 to 28 December);
* both buffer days (7 and 29 December);
* the 5 pm study's observed hours (20:00 to 22:00 UTC) on its protected dates, 16 to 29 December: 1,680 minutes.
  These are Coinbase spot minutes only, with no KXBTCD quote. S1 protects the KXBTCD event and keeps unrelated feeds
  independent. Whether the study's own seal reaches spot minutes is for research to say.

The exception is refused for a start before the read's scheduled start. It is not used from 4 March. The day before,
it would hold one minute: 29 December 23:59.

**"Keep all December 8–28 data out of this repo permanently", and a minute history sourced independently.** These are
three separate questions.

* **Where the minutes would be.** Under the exception they would be fetched fresh from the venue after the release.
  They would come from no research recording. They would be held only in `warmup-exception.db`, in the server's
  private state directory, outside the Git checkout. They would be removed under the retention plan above. The Git
  repository holds none, now or later: every test uses invented candles.
* **Whether that keeps to the instruction.** If "this repo" means the Git repository, it does. If it means the trading
  system as a whole, the exception departs from it. Only the owner can approve that, in writing, after the archived
  read. The build follows the stricter reading: `ADOPTED = False`, and every minute of 7 to 29 December is refused
  wherever it would go.
* **License, research policy and availability**, each separate:
  * the license: Coinbase's terms for historical candles and this use. The owner reports permission; its scope
    against the date restriction is not confirmed.
  * research policy: research reported no registration conflict (owner, 22 December). Adoption still needs the
    completed, archived evaluation and the owner's release.
  * technical availability: the venue serves historical minutes. This is not verified from Ohio.

## 30 and 31 December, with the work that takes time (Prompt 27)

Tests: `tests/test_december_feasibility.py`, `tests/test_hand_over.py` and `tests/test_paper_waits.py` (CI),
`tests/test_december_continuous.py` (private: the whole production path with the frozen strategy process). Invented data
and times; nothing fetched. The stand-in candle venue's 0.3 s an answer and the two minutes given to each of the owner's
steps are assumptions. New York is UTC−5.

**The build as it is.** Observation is possible on 30 December. No market counts, and there is no pilot on
31 December.

* First refusal: a Deribit grant for `observe`. Its host is blocked in the build, and "a grant cannot lift it".
* First failed gate at the 22:45 market: the spot history. 58,966 of the 92,086 minutes its clock reads are held; the
  first missing one is 7 December 00:00. The model gives no value in any of the 898 scheduled seconds. The three figures
  by their endpoints (UTC, the end not included):

  | From | To | Minutes | |
  |-|-|-|-|
  | 27 October 23:59 | 7 December 00:00 | 57,601 | held: one minute and 40 days |
  | 7 December 00:00 | 30 December 00:00 | 33,120 | never held under the date policy: 23 days |
  | 30 December 00:00 | 30 December 22:45 | 1,365 | held |
  | 27 October 23:59 | 30 December 22:45 | 92,086 | needed: 63 days, the minute before them, and the day so far |

  57,601 + 1,365 = 58,966, and 92,086 − 33,120 = 58,966.
* The options input: not attached. The paper phase refuses for both reasons.
* Not one candle request touched 7 to 29 December.

Since 1 January 2027 (31T) both private runs below are made under the owner's separate permissions, given at 13:00 on
30 December, in place of the release. No opening in the tables changes. Two things do:

* **The permissions come an hour before the downloads**, not 45 minutes before the observe run. `kt backfill` asks for
  no minute that ended less than an hour ago, and a run asks for none from before its own permission began. Here that is
  21:04 at the latest. Given later, the minutes between are asked for by nobody, and the rule has no value until seven
  days after them.
* **A restart of the machine ends the permissions as well**: a run that may resume is refused before anything is asked,
  until the owner permits it again.

**The hypothetical.** Two things that nobody has granted are lifted in the test's process only: an options route
permitted for observing, paper and the pilot, and this exception adopted with its runtime folder. Then the chain runs
through the real gates to one capped pilot market at 05:30 UTC on 31 December (00:30 in New York):

| UTC | Step | What sets it |
|-|-|-|
| 22:02 | the exception approved (its preview at 22:00) | two minutes for each of the owner's steps |
| 22:11:44, 22:15:58 | the two candle downloads done (begun 22:04, the engine's STOP lifted first) | 203 and 111 requests, 2 s between them |
| 22:42 | observe run starts | F = 22:40; look-backs |
| 31 Dec 00:00:00 | the options input is good for the first time; the first observed market that can count opens | the record begins 30 December 00:00 and its widest window is 24 hours |
| 02:02:10 to 02:02:20 | the paper phase's gate is met | the eighth's close, its candles 120 s later, the next poll |
| 02:04 to 02:12 | `kt disarm`, paper preview, arm, STOP lifted, paper run started | two minutes for each. The process waits a few seconds for the ten spot minutes nobody received |
| 02:15 | the first paper market begun; it cannot count | the 02:00 market was open when the wait ended: left out |
| 03:15 to 05:00 | eight paper markets that count (opens) | a new process: its look-backs take an hour |
| 05:17:10 | the pilot's gate can be met (arithmetic; the chain asks at 05:28) | the eighth paper market's close, its candles, the next poll |
| 05:30:00 | the pilot's market opens | the arm at least 2 s before |

The chain gives no time to the safety check, both Stage A checks and Stage B: it makes them at the paper phase's gate
while its clock stands still. All three can be made earlier that day (next table).

**The latest start of each step for 05:30** (one step later moves the opening by a quarter-hour or more):

| Step | At the latest (UTC) | Set by |
|-|-|-|
| release acknowledged | 22:14 | 45 minutes assumed for grants, a feed check and its reading, the exception, the downloads and the observe run |
| exception approved | before F; F at the latest 22:59:54 | an approval lapses unused 15 minutes after F; a process started before F is refused the minutes |
| engine's STOP lifted (a separate decision) | before the first download | the download refuses while it is set, with no request sent |
| candle downloads begun | about 12 minutes before the observe run; 37 at 5 s an answer | a process is handed the record once, at its start |
| observe run receiving its feeds | 22:59:54.999 | the index's hour before midnight's market |
| options start-up load | 23:57:30 even at the 600-request ceiling (149.75 s) | 23 requests were needed. The observe run's own limit comes first |
| both keys' Stage A checks | made after 05:45:00 on 30 December (00:45 in New York) | younger than 24 hours at the pilot market's close |
| safety check (`kt safety-check`) | any time after the last code change | bound to the code on disk, not to a time |
| paper run receiving its feeds | 02:14:54.999 | the index's hour before 03:15 |
| pilot armed | 05:29:58.000 | the two-second lead |

**What stress does to it.**

| Case | First failed gate | Opening |
|-|-|-|
| release a minute later than 22:14 | midnight's market is not covered by the look-backs | 05:45 |
| release 31 December 06:00; 13:29; 13:30 | | 13:30; 20:45; 1 January 00:15 (the 5 pm markets are in the way) |
| the options venue silent around midnight's grid | options current in 457 of midnight's 898 seconds | 05:45 |
| one grid missing in the paper phase, at 04:00 | that market's options input | 06:30 |
| observe run restarted and up at 22:56; 23:05; 01:10 | the look-backs start again | 05:30 kept; 05:45; 07:45 |
| paper run restarted at 02:20, before its first report | none: let in, look-backs again | 05:45 |
| paper run restarted at 02:33; 04:10; 05:15 | the paper gate: refused, observation starts again (10 minutes assumed) | 09:15; 11:00; 12:00 |
| paper run restarted at 05:18, its own eight on record | none: let in, look-backs and the eight again | 08:45 |
| reboot at 22:50 | the owner's permissions, until they are given again; then the history: the approval is gone for good | 05:45 if by 23:05 the exception is approved again and its 33,120 minutes are downloaded again (111 requests, about 4 minutes); otherwise no market counts |
| a candle published late | none | one more request, up to a minute |
| a candle never published | the history of every market whose 63 days hold it | 64 days after that day |

*Corrected on 28 December.* This table gave 07:30 and 08:45 "at the best" for a paper run restarted at 04:10 and 05:15.
The paper gate refuses both: the last eight markets reported then include some without their look-backs.

**A minute without a trade cannot be proven.** Coinbase's documentation says that its candle data may be incomplete
and that no candle is published for an interval without ticks. A lost candle and a quiet minute give the same answer:
no row. The record notes the minute as absent, and the criteria do not count it. That policy is unchanged.

**What survives.**

| | a service restart | `kt disarm` | a reboot |
|---|---|---|---|
| the exception's approval | yes | yes | no, for good |
| its minutes, handed to a new process | yes (93,530 at 22:56) | yes | no: on disk, read by nothing |
| an observe run | only if its preview said so (`--resume-after-restart`) | no | as after a restart; without the window's minutes |
| look-backs and the run of eight | no | no | no |
| a candle download's authorization | no | no | no |

* **Provisioning `/run/kt-warmup`:** as in "The smallest activation plan" above.
* **Recovery after a reboot:** the folder is made again, empty. Approve a new forward start, move the old
  `warmup-exception.db` aside (it is refused, not reused) and download again. The ordinary record is kept.

The folder was rehearsed under systemd on 28 December: a disposable copy of a migrated `7b656aa`, the exception
patched to adopted in that copy only, a made-up clock and made-up statements, nothing downloaded. The copy was then
deleted.

| The folder | What happened |
|-|-|
| none, as in every installation today | `kt warmup approve` refused: the runtime record "cannot be written" |
| made by the tmpfiles line, the services' units as they are | approved; at the next restart of `kt.service` its recovery revoked the approval for good: under `ProtectSystem=strict` it could not write the folder |
| the same, with `ReadWritePaths=/run/kt-warmup` for `kt.service` and `kt-shadow.service` | in force after a restart of `kt.service` and after `kt disarm`, and read as in force inside `kt-shadow.service`'s sandbox |
| after a reboot | made again by the tmpfiles line; the approval of the earlier boot revoked for good; a new one could be made |

Its limit: the copy was a container. It cannot apply three lines of the units (`ProtectKernelTunables`,
`ProtectControlGroups`, `ProtectProc`), and with them systemd drops the whole file sandbox without a word, so they
were switched off there. The lines that decide the folder (`ProtectSystem`, `ReadWritePaths`) were in effect.

**From the observe run to the paper run.** The paper gate asks for the spot minute that has just ended, and nobody
records it between the two runs. At a human pace that was the first failed gate of this chain. The owner authorized a
waiting state on 28 December: the paper *process* may start with minutes of the last hour missing, and it begins no
market until the unchanged gate is met (`docs/RUNBOOK.md` §4). What the hand-over's length costs here, from 02:02:10:

| The paper run receives its feeds | First paper market that counts | Opening |
|-|-|-|
| 50 seconds later; ten minutes later; at 02:14:54.999 | 03:15 | 05:30 |
| at 02:14:55.000 | 03:30 | 05:45 |
| half an hour later | 03:45 | 06:00 |
| at 02:59:53, the last start in the tests whose wait still ended inside the hour | 04:00 | 06:15 |

The process is let in until 03:00:00, but a start in the hour's last seconds is ended for good while it waits: the wait
has to end before the eighth market has been closed for an hour. The tests' process and venue answer at once. A real
start takes longer, so the last useful one is earlier by that much: plan with minutes, not seconds.

*Compared with one confirmed hand-over under the old timing.* The preview is refused while the observe run is
authorized, so ending it, preview, phrase, arm, the STOP switch and the start would all have to fall inside one clock
minute. No person can do that in steps. One command for all of it would need a preview beside a running run, an arm that
replaces it and a script allowed to lift a STOP switch, and a crash 30 seconds later would still be refused half the
time. The waiting state needs none of that.

**A calendar bound is not a date to plan for.** 31 December 05:30 and 4 March 05:30 are the same sequence, exactly
63 days apart: the earliest the gates could open if every condition held and nothing went wrong. The first needs this
exception and an options route; the second needs the options route only. Neither exists, so neither is an executable
date. Buffers if they ever do:

* Finish the two downloads an hour before the observe run starts. They take about 12 minutes at 0.3 s an answer.
* Have the safety check, both Stage A checks and Stage B done before the observe run's eighth market closes.
* Allow for one failed market in each phase. In either, it costs between a quarter-hour (the first of the eight) and two
  hours (the last).
* Allow for one restart of the paper run. Between its first report and its eighth clean market it costs the observation,
  and so does one from 22:00 to 00:02 UTC on a day with the 5 pm exclusion (`docs/RUNBOOK.md` §4 has all three limits).
* Do the hand-over well before 22:00 UTC or after 00:02 UTC: in between the paper phase's gate is not met on those days.
