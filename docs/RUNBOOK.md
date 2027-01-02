# Operator runbook

Conventions: `CFG=config/local.toml` (git-ignored copy of `config/example.toml`).
Sections are ordered from harmless to dangerous. **Only section 6 can move real money.**

On the server the same commands are typed as `kt ...`: the server's `kt` adds the configuration and runs as
the engine's user. Setting the server up, and its own commands (`sudo kt-emergency-stop`, `sudo kt-offline`,
`sudo kt-set-key`, `sudo kt-update`, `sudo kt-server-check`), are in `docs/SERVER_SETUP.md`.

A block that stands in round brackets, `( ... )`, is pasted whole. Every other block is a list of commands: take one line at
a time. `sudo` reads the terminal, and in some terminals it swallows the line pasted after its own.

## 0. Always available: stop, disarm, look

```
kt --config $CFG stop        # creates state/STOP; every engine refuses new orders while it exists
kt --config $CFG disarm      # stop + revoke every outstanding (unused) authorization in every ledger
kt --config $CFG status      # read-only: stop switch, halts, unresolved intents, gates
kt --config $CFG resume --confirm REMOVE-STOP   # removes STOP only; arms nothing
```

`stop`/`disarm` do not need the writer lock, so they work while another process is running.
`disarm` also stops an armed pilot for good and ends a shadow run; a running `kt shadow run` notices within
five seconds and stops (so does it when only the STOP switch is set).
A halt is durable: it survives restarts and is cleared only by
`kt clear-halt --db <ledger> --by <name>`, which refuses while any intent is unresolved.

These commands look at every `*.db` file of the state folder and know a ledger by its tables, not its name.
The shadow run's spot-minute record (`spot-minutes.db`) lies in the same folder: `status` lists it under
`not_ledgers`, `disarm` prints `not a ledger, left alone`, and nothing is ever written into it by looking.
Every ledger is handled on its own, so one that fails never keeps the next from being disarmed. A file that
cannot be read, or a ledger that could not be disarmed, is named (`unreadable` in `status`; `COULD NOT BE READ`
or `FAILED` from `disarm`), and `disarm` then ends with `DISARM INCOMPLETE` and exit 1: the STOP switch is
set by then, run it again and look at the file before anything is armed.

### Restarts and the service

```
kt --config $CFG recover     # what every start does first: leaves nothing armed (no network)
kt --config $CFG service     # recovery, a single-instance lock, then a heartbeat every 30 s
```

**A restart is a fault, by design.** Recovery revokes every unused authorization, stops an armed pilot for
good (`pilot_stopped = restart`; it is never re-armed and its budget never resets), ends a shadow run unless
its own authorization said it may resume, resends nothing, and leaves halts and the STOP switch exactly as
they were. (The shadow run has a process of its own, `kt shadow run`; section 4 says when a restarted one
goes on.) An order that was in flight when the process died is found by reading the exchange
(`ACKED`/`FILLED`) or stays `UNKNOWN` with its money reserved; it is never sent again. On the server the
service is restarted by systemd after a crash, a hang (no heartbeat for two minutes) or a reboot, and always
through this recovery. The service of this build reads no feed and sends no order.

If recovery cannot read or disarm a file of the state folder it prints `RECOVERY INCOMPLETE`, **sets the STOP
switch** and fails: the service does not report itself started on a state it could not disarm, and systemd
tries again every ten seconds. The switch stays until you remove it. A status that cannot be read for one
heartbeat is a different matter: the beat says `status_error` and the service goes on, because a restart
would end runs for nothing.

### The watcher (installed, off until you turn it on)

A separate program under its own user (`kt-watch`) that looks every five seconds at the other processes and tells. It can
SET both STOP switches. The operating system lets it do nothing else to the engine: it cannot remove a switch, open a
ledger or a key, arm, or send. Its alerts are fixed sentences: no count of orders or signals, no market, price, value or
result is ever in one, so they can be read during a blind observation.

```
sudo systemctl enable --now kt-watch      # on, and on again after every reboot
sudo systemctl disable --now kt-watch     # off, with everything that belongs to it
kt watch status                           # exit 0: nothing open. 1: something is open. 2: it is not watching
journalctl -u kt-watch -n 50              # every alert it raised
```

**This build tells nobody outside the machine.** No channel and no recipient exist yet, so a dead machine goes unnoticed
until you look. The far end is only simulated, in tests. It is there to show the rule a real one needs: the watcher sends a
sign of life every minute, and the recipient raises its own alarm after five minutes without a new one.

| Alert | What holds | Sets both STOPs |
|---|---|---|
| `ORDER_UNKNOWN` | an order's outcome is not known, or an order is still open 30 s after it was made | yes |
| `SENDER_SILENT` | a run is armed, and its sender is gone or has not answered for 30 s | yes |
| `SENDER_NOT_SEEN` | a run is armed, and systemd has not answered for 30 s: whether the sender runs cannot be told | yes |
| `RUN_PAST_END` | a run is still armed two minutes after its end | yes |
| `OVER_LIMIT` | a ledger charges more to a limit than the limit allows | yes |
| `ORDERS_NOT_SEEN` | the state of orders has been unreadable for 30 s while something could be sending | yes |
| `CANNOT_RECORD` | the disk is full or refuses writes while something could be sending | yes |
| `RECORD_HALTED` | a ledger is halted (nothing new is sent from it) | no |
| `CUTOFF_REACHED` | a run reached its spending cutoff (it has already stopped for good). Told once, never listed as open | no |
| `ENGINE_SILENT` | the engine service is gone or has not answered for 75 s | no |
| `FEED_OWNER_SILENT` | an observation is open and its feed process is gone or silent | no |
| `FEED_STALE` | one source has given no data for two minutes while another still does | no |
| `ALL_FEEDS_STALE` | no source has given data for two minutes | no |
| `FEED_AGES_UNKNOWN` | an observation is open and the age of its data cannot be told, or its record cannot be read | no |
| `FACTS_STALE` | the health facts of one side are missing or older than 30 s | no |
| `FACTS_BAD` | the health facts of one side, or a ledger behind them, cannot be read | no |
| `PART_NOT_RUNNING` | one of the watcher's own parts is down: its health facts, or a STOP, may not get through | no |
| `SYSTEMD_SILENT` | systemd does not answer, so no heartbeat can be judged (under an armed run: `SENDER_NOT_SEEN` as well) | no |
| `DISK_LOW` | less than 2 GB free | no |
| `DISK_FULL` | less than 200 MB free, or a write was refused | no |
| `CLOCK_NOT_SYNCHRONISED` | the clock has not been synchronised for 20 minutes | no |
| `STOP_NOT_CONFIRMED` | a STOP was asked for and is not seen set after 30 s: run `sudo kt-emergency-stop` | no |
| `STOP_SET` | a STOP switch was set, by anyone | no |
| `STOP_REMOVED` | a STOP switch was removed, by anyone | no |
| `CLOCK_STEPPED` | the clock was changed by more than two seconds | no |
| `WATCHER_STARTED` | the watcher started | no |
| `MACHINE_RESTARTED` | the machine restarted | no |
| `ALERTS_DROPPED` | too many alerts were waiting for a recipient, and the oldest were dropped | no |

- A STOP it sets stays until you remove it. It asks once for each cause: remove a switch while its cause still lasts, and it
  tells you so and leaves it. Setting a STOP also ends an open observation.
- It asks again for the same cause after the machine restarts, and after the watcher alone restarts if it had not yet seen both
  switches set. It must then first see the cause hold for itself: what its record says from before is not enough.
- "Leaves it" has two exceptions. A switch removed within seconds, before it was seen set, is set again, and the removal is not
  told. If one side's switch was never seen set, a restart of the watcher sets the other side's again too while the cause lasts.
- What to do: for an order whose outcome is not known, the next section. For a run whose sender is gone, or that is past its
  end, `sudo kt-exec-run disarm` ends it for good; the alert ends a minute later, and the switches stay set. For facts that
  are missing or a part that is down, `systemctl status 'kt-watch*'` shows which, and `sudo systemctl restart kt-watch`
  starts all of it again.
- "Something could be sending" means: a sender or a `sudo kt-exec-run` command is running, an approval or a run is on record,
  or that cannot be told. So it sets both switches when it is turned on and its facts fail, and at a boot so slow that they come
  more than about half a minute after its first look.
- It is a second look, not the first: every stop the engine makes by itself is faster. From a cause to the switch takes about
  ten seconds for an unknown order, up to 50 for a sender that stopped answering, and about 70 for facts that stop coming (30
  until they count as too old, and 30 more).
- An ordinary `kt-update` stops the engine for a while. If that takes more than about half a minute, the watcher raises
  `ENGINE_SILENT`, and the check at the update's end may say that something is open. It ends a minute after the engine is back.
- It does not see when the account was last compared with Kalshi: this build has no such comparison outside a run.
- Turn it off before `kt-exec-migrate`, and before `kt-update` to a build from before the watcher, which does not know it. Both
  refuse while it is on, and name the command.

### Going back to an earlier build

- `kt disarm` first. An earlier build cannot read the record of a blind run that is still open.
- It does not know the five permissions, a revocation or a closed interval. Its BTC commands ask for the old acknowledgment
  instead. This build never writes that one into the server's records, so nothing of BTC opens there either. Do not write one.

### An order whose outcome is not proven

An order that was sent and whose end is not proven stays open (`SENT`, `ACKED` or `UNKNOWN`): its whole reservation stays
charged, its ledger halted, its attempt spent, and its P&L is not stated. Nothing here ever sends it again, cancels it or
arms anything, and no program settles it by itself: a restart leaves it as it was.

One rule says when it is final, for Stage B, the pilot and the process that sends (`finality.py`; the evidence behind it:
`KALSHI_API_NOTES.md`, "What makes an order's outcome final"):

| What is on record | It is closed as |
|---|---|
| fills, with ids of their own, for the whole order | FILLED |
| fills for less than the whole order, or none, and the order's own answer reported the same count, with nothing left to fill. Where that answer was lost, or gave no count that can be used: Kalshi's written statement about the order (steps 4 and 5) | PARTIAL or ZERO_FILL |
| some fills, and the market's settlement counts and pays exactly what the listed fills make, with no larger fee than rounding explains | PARTIAL |
| the exchange's own answer refused it. A 409 counts only with one of three documented codes, and once the order is in no list | REJECTED |
| the order in no list, and Kalshi's written statement that nothing of it filled | RESOLVED_ABSENT |
| the order in no list, and it was never marked sent (the mark comes before the one write) | UNSENT |

A fill that shows no fee keeps its order open as well, until the fee shows: the market's settlement does not end that wait,
since it can be behind too. The one exception is a very small fill whose fee the rounding of the others' already covers
(`KALSHI_API_NOTES.md`).

**What the exchange answered to an order.** Every answer to an order this engine sends, and every order whose connection
ended without one, is kept as one line in `order-answers.jsonl` beside the ledger of the process that sent it (on a migrated
server: `/var/lib/kt-exec/state/order-answers.jsonl`, owner-only, mode 0600; `order_answers.py`). A command that is stopped
while it waits for the answer (the emergency stop, Ctrl-C, a kill) leaves no line: nothing was answered to it. A line holds the time, the
order's own client id and market (so that you can tell which order it is about), the HTTP status, the exchange's code,
message and details, and the answer's body (at most 4,096 characters, with its whole length and hash). The request's
headers, where the key's id and the signature are, never reach it; and should an answer repeat one, a key id, a field
named like a secret and any unbroken run of 80 characters or more is cut out of the line too. `prodcheck recover` shows
the lines of Stage B's attempt in plain words under its report ("What the exchange answered when the order was sent"),
without ids or the body; the file holds the rest (`sudo -u kt-exec cat` on the server; treat it as private). It is
evidence for your eye and for a question to Kalshi. No judgment above rests on it: what is final is decided from the
exchange's own records as before, a line that could not be written changes nothing of the order, and nothing is ever sent
again because of it. The line is written before the answer is judged: a command stopped in that moment (power, a kill)
leaves its order SENT and unresolved, as any stop there always did, and the line then shows what the exchange had answered.

**These do not end it, alone or together:** the time that has passed, an empty page, a 404, a canceled order that shows
nothing filled, a position of zero, the archive, and what Kalshi's website shows. Each of them can be a record that is behind.

What to do, with both STOP switches left set. Every command here reads the exchange with the data key only.

1. **Look.** It changes nothing. Exit 0: final, and the exchange agrees. Exit 3: something can be applied, the order is
   still open, or its market does not add up yet. Exit 1: records contradict each other. For Stage B that includes an
   attempt that was closed with nothing filled while the account holds contracts in its market that no listed order
   explains.

   ```
   sudo kt-exec-run prodcheck recover      # Stage B's one order
   sudo kt-exec-run pilot recover          # the BTC pilot's orders
   ```
2. **Apply, only if it shows a plan and you agree with it:** the same command with
   `--apply --plan <the code it showed> --by "<your name>"`. It reads everything again and refuses if anything differs.
3. **Otherwise hold.** Run step 1 again later, and once more **on the day the market settles**. A record that is behind
   normally catches up; Kalshi does not say how long that takes, so no number of tries makes an open order a zero. That day
   counts: Kalshi lists a settlement for a time it does not state, and has no archive of it. For Stage B's order run
   `sudo kt-exec-run prodcheck recheck` first: it keeps the settlement (its `settlement` line must say `kept`), and then says
   that there is no proof to check, which is right. Then run step 1, and if it shows a plan you agree with, apply it the same day.
4. **If it stays open, ask Kalshi** (support, from your own account) about that exact order: its client order id, the
   exchange's order id if one is shown, the market and the time it was sent. Ask how many contracts of it were filled,
   and whether that is final. "We cannot find that order" does not answer it: their lists can be behind as well. Ask
   again for the count. Keep their written answer off this machine as well.
5. **Put their answer on record**, in their words. The first command shows what would be recorded and its code; the same
   command with `--apply --plan <code> --by "<your name>"` records it.

   ```
   sudo kt-exec-run resolve-unknown --db /var/lib/kt-exec/state/<prodcheck or pilot>.db --key execution --intent <INTENT_ID> \
        --filled <contracts Kalshi says were filled, 0 included> --answered-at 2027-01-05T14:30:00-05:00 \
        --statement "<Kalshi's reference and words; it names the order's id; at least 40 characters>"
   ```

   Give `--filled 0` only where Kalshi wrote that no contract of that order was filled. This settles nothing. The
   statement stands where the lost answer would have stood; step 1 then judges the order with it.
   It is refused for an order whose own answer is on record, and when it says less than the exchange's records show now.
6. **If Kalshi's answer and its records disagree, or no answer comes,** the order stays open for good: the money stays
   counted as spent, the result unknown, the halt in place. Stage B has then not passed, and no second attempt is
   authorized. Do not edit, move or delete the ledger.

Ending the halt is a separate decision of yours, possible only once nothing is unresolved (`kt clear-halt`). Before the
migration the commands are the same with `kt --config $CFG` instead of `sudo kt-exec-run`.

**On builds up to `dd6af04` this was weaker** (`7b656aa` is the build installed on 28 December 2026): `prodcheck recover`
wrote at once and could book a record that was behind as a final zero fill (`dd6af04` did so after ten minutes), and
`resolve-unknown` closed an order on what the lists did not show. Do not use either there on an order that may have
arrived: leave it open, with STOP set, until a newer build is installed.

### Rotated or replaced credentials

A ledger is bound to environment + API key fingerprint + subaccount. A new key is refused until:

```
kt --config $CFG rebind --db state/<ledger>.db --env <demo|prod> --by "<name>" --confirm REBIND
```

Rebinding is refused while anything is unresolved and across environments, revokes every outstanding
authorization, and keeps all spent budget. The exchange-confirmed user id seen on earlier orders stays
pinned: if the new key belongs to a different exchange account, the engine halts.
A shadow run is bound the same way and has no rebind: under another key `kt shadow run` refuses, and shadow
needs a new preview and phrase. On the server `sudo kt-set-key` stops the shadow unit for that reason.

### Fees: expected vs reserved (offline)

```
kt --config $CFG fees --ticker <TICKER> --count 1 --limit 0.40
```

Shows the applicable rule and three separate numbers: the expected fee, the worst-case bound and the
amount reserved. See `docs/RESERVATION_IMPACT.md`.

## 1. Offline verification (no network, no credentials)

```
make install
make verify
```

Or individually: `KT_OFFLINE=1 python -m pytest`, `kt replay --simulate-actual`, `kt demo scenarios`,
`kt pilot rehearse --stand-in`, `kt shadow rehearse --stand-in` (both phases).
The replay report must end `STATUS: RECONCILED`. It always prints `BTC PARITY: NOT VERIFIED`
because the synthetic adapter is not Strategy A.

## 2. Import the strategy handoff (one command, later)

1. Put the archive at `incoming/strategy-a-v1.zip` and the research session's line in
   `incoming/EXPECTED_SHA256` (both git-ignored). The digest must come from the research
   session, not be computed from the file you received.
2. `kt --config $CFG import-model`
   (or `kt import-model --zip <path> --expected "<EXPECTED_SHA256 line>"`).

The importer compares the outer SHA-256 before opening the file, vets every entry
(paths, duplicates, links, types, size, expansion), extracts read-only into a new
`artifacts/strategy-a-<digest16>/`, then requires `MANIFEST.json` to cover and match
every file. Nothing from the archive is executed. Re-running on a clean `artifacts/`
is the reproducible install. The manifest parser accepts the common shapes and fails
closed on anything else; if it rejects the real manifest, fix the parser, do not bypass it.

3. `make install-strategy` builds `.venv-strategy` (hash-locked numpy/pandas/pyarrow from the
   handoff's own lock). The frozen code only ever runs there, in a separate process with an empty
   environment and **no network**. That is a rule, not a preference: the engine starts it under
   `unshare -n` where it may, or runs it directly when the engine's own process has no network
   (loopback only), or reaches it through the server's sandboxed socket unit. Where none of these
   is possible the command refuses; on the server, use `sudo kt-offline <command>`.
4. `kt --config $CFG model-summary` prints what to review: digests, registration, the handoff's
   stated scope, static-review findings, wrapper replacements. Read `STRATEGY.md` and
   `RESEARCH_NOTES.md` in the extracted directory as well.
5. `kt --config $CFG parity` (about 5 minutes) reruns the reference comparison, including the
   behaviour across holes in the record, and writes `artifacts/PARITY_REPORT-<digest16>.json`.
   `--quick` is a smoke run and verifies nothing.
6. Owner only: `kt --config $CFG approve-model --digest <outer_sha256> --reviewed-by <name>
   --statement "<your own words>"`, then `kt parity` again; only then is `PARITY_VERIFIED.json`
   written. A changed wrapper file or artifact invalidates it. BTC stays blocked without it.
7. `kt --config $CFG model-check` (seconds; on the server `sudo kt-offline model-check`) verifies the frozen
   model version from files alone. It checks the approval, the import record, every file against the manifest,
   and that parity was verified for this artifact, this manifest and the wrapper as it is now. It prints the
   model pin each run records, and exits 1 with the reason on any mismatch. It starts no process, needs no
   network and writes nothing. Each strategy start repeats the digest comparison itself (`start_verified`).

**A later version, validated separately.** Import it beside the approved one with
`kt import-model --zip <new archive> --expected "<its EXPECTED_SHA256 line>"`; it gets its own folder. Then
read `kt model-summary --digest <new>` and run `kt parity --digest <new>`. Its report is offline evaluation
only: the new version is not approved, so it unlocks nothing. Its run leaves the approved artifact's
`PARITY_VERIFIED.json` as it was (before Prompt 22 it deleted it; that is fixed and tested). `kt model-check`
still passes for the release under test and lists the new one as "imported, NOT approved". With two imports,
`kt parity` and `kt model-summary` must name `--digest`. Adopting the new version is a separate owner decision.
`approve-model` never overwrites `APPROVED_MODEL.json`, and this build has no command that replaces an approval.

**What the approval covers.** `approve-model` records a limited approval: infrastructure
development, offline replay and paper trading. It does not release the protected window and it
does not permit real-money trading of the strategy. Real money needs a second, separate record
(`approve-model --real-money` with one exact statement, refused in any other wording), and that
record arms nothing either: your permissions for the pilot and for visible paper (section 4), parity,
healthy shadow operation, a reconciled Stage B and the single-use pilot authorization are all still required. The record on
file was made on 2026-12-20 from the owner's written instruction, for the limited scope only.

### An operational handoff from research (documents; read, never run)

A package about research's data collection is not a model and goes through its own two commands. Both need
the `EXPECTED_SHA256` line from the research session, by a route other than the package itself:

```
kt --config $CFG import-handoff --zip <path> --expected "EXPECTED_SHA256=<line>"
kt --config $CFG handoff-open --zip <path> --expected "EXPECTED_SHA256=<line>" --path <file> --reason "<what its masked copy showed>"
```

`import-handoff` compares the digest before the file is opened, vets every entry before anything is written,
requires the manifest to cover the archive exactly, and writes documents, source text and configuration with
**every numeral masked** into `artifacts/ops-handoff-<digest16>/masked/`, read-only. Recordings, databases and
binaries, any file whose path names December 2026 and any file that looks as if it held a credential are not
written at all. `artifacts/HANDOFF_RECORD-<digest16>.json` says what was written, what was left and why.

Read the record, then every masked copy. A file whose masked copy reports the reserved period, or the daily
5 pm study's data, is not opened and is named to the owner. Only a file whose masked copy shows documentation,
code or configuration is opened, one at a time, with `handoff-open`: everything is checked again from the
verified archive, and the file is written again under `open/` with its numbers, except around each line that
names December 2026, the protected period or the daily 5 pm study (in prose to the next heading; in code its
paragraph, block and function; a JSON document whole), which stays masked. The record's `period_lines` says
which masked lines name the period. Every opening is logged in `artifacts/HANDOFF_OPENED-<digest16>.jsonl`.
Nothing in the folder is executed, imported or approved, and it can never become a model. `docs/OPS_HANDOFF.md` has the full rules and the list of what
the package is compared against.

## 3. Simulated exchange scenarios (no network)

`kt demo scenarios` runs seven lifecycle cases on the in-process mock (acceptance, rejection, zero
fill, partial fill, disconnect, restart, settlement). They are labelled SIMULATED.

The Kalshi demo host is not part of the readiness path (owner decision 2026-12-20). `kt demo order`
is refused by the client's write gate. Exchange integration is tested on production in stages; see
`docs/PRODUCTION_SETUP.md`.

## 4. BTC: your permissions, then the shadow run (read-only)

### Permissions

Nothing about Bitcoin starts on this server until you give a permission for it. There are five. Each is closed until you
give it, and none opens another.

| Permission | What it opens | Longest |
|---|---|---|
| `diagnostic` | `kt feed-check` and `kt feed-check --options-health`: counts of messages, never a value of the rule | 7 days |
| `history` | `kt backfill`: Coinbase's one-minute candles of earlier days | 7 days |
| `blind` | an observe run previewed with `--blind`, whose results are sealed | 31 days |
| `paper` | an observe run whose results you can read, and the paper run | 31 days |
| `pilot` | the pilot's evaluator, preview, arming and sender, beside `paper` | 7 days |

```
kt permit status                                      # which are in force, and why the others are not
kt permit give history --until <UTC, e.g. 2027-01-20T00:00:00Z> --basis "<why: what you read or were told, by whom, when>" --by "<owner>"
kt permit revoke history --by "<owner>" --why "<reason>"
```

`give` shows the exact terms and one line. You type or paste that line back within five minutes; it is not shown as you
type. Giving one starts nothing, arms nothing and asks no venue anything. `revoke` closes one at once. It says so and ends
with exit 0; if it says anything else, use `sudo kt-emergency-stop`.

* **What it is.** Your decision for that one use, on the facts as research reported them: the December read (E-021) was
  inconclusive, with documented departures from its registration. The permission declares no research result and no
  eligibility. It is no right to anyone's data either: your data grants are asked beside it, with every other check.
* **What ends it:** its end, `revoke`, or a restart of the machine. After a restart you give it again. A service that
  restarts keeps it. So does an update of the engine, unless it changes a word of what you confirmed: then you read it and
  give it again. A ledger from a backup, or a machine started from a disk snapshot, opens nothing. But it has forgotten what
  you revoked since: run `kt disarm` before you give anything again, or a run that you had stopped could go on.
* **A run under it ends with it,** for good. From that moment every new connection and every request is refused, and the run
  ends at its next second. Only if its strategy process is slow to answer just then does it end later: when it has answered,
  two minutes at most. An armed pilot ends too, and sends nothing more. A run whose process is down just then cannot go on
  either: its next start is refused. A permission given again is another one, and the run needs a new preview. (One that
  ended only because the machine was started again is different: see below.)
* **When the engine cannot read whether a permission stands** (a fault of the disk, a clock that runs behind), it opens
  nothing new, and a run's process stops with exit 3. That is no end: the run stays on record, and one that may resume is
  started again by the service after 30 seconds. If the fault lasts, that start is refused and the service stays stopped.
  `kt permit status` says what cannot be read. Put it right, then `sudo systemctl start kt-shadow`. An armed pilot ends. (A
  clock does end a run for good when it jumps into a closed interval, ahead or back, or ahead over a whole one, or past the
  permission's end.)
* **Nothing starts again by itself.** After a restart of the machine, first the steps of "After a restart of the machine"
  below.
* **Closed intervals:** `--closed <from> <to>`, as often as you need. They belong to this machine, not to the one permission:
  nothing of BTC runs here in one, and no candle and no market of one is asked for, then or later, under this permission or
  any other. No command takes one back. `kt permit status` lists them. **What one costs:** the rule has no value until seven
  days after it, and no market counts for the launch until about 64 days after it. A run that is going when one begins is
  over. One whose process is down all through it goes on afterwards.
* **Name a closed interval before its data comes in.** Minutes and markets already on record stay there, and the rule and
  the gates go on reading them. And **keep your own list:** a ledger put back from a backup knows only those named before it
  was made. Name the others again before anything else, in a permission that lasts beyond them: one that ends before a closed
  interval does is refused.
* **`blind`, `paper` and `pilot`** also want research's written statement named: `--research-file <its file's name>
  --research-sha256 <the 64 characters research sent>`. The engine records both and does not read the file.
* **`blind` never stands beside `paper` or `pilot`.** Seeing the rule's results is what a blind observation excludes.
* **It begins now, or up to 7 days ahead** (`--from <UTC>`). A run asks for no minute from before its permission began;
  only `kt backfill` asks for earlier ones. The options venue's history is the other exception, in both checks that may
  open it: it starts 24 hours back, whenever the permission began (and never inside 7 to 29 December).
* **Nor does a run ask for Kalshi's hourly strike candles from before that.** A 15-minute market read earlier, or in the
  permission's first two minutes, is never compared with them, and so never counts. In the order below this loses nothing:
  such a market has less than an hour of the index before it, or a restart of the machine after it, and would not count
  anyway.
* **For an observation, give its permission first,** with one for `history` that lasts two days or more (the backfill's own
  authorization lasts 24 hours and is refused when the permission ends sooner). Wait an hour and two minutes, then preview
  and run the backfill, then preview the run. The backfill's newest minute is an hour old, so the other order leaves minutes
  between the two that nobody asks for, and one missing minute leaves the rule without a value for a week. If the run's
  preview shows `spot_minutes_nobody_asks_for`, run the backfill once more before you arm it. (Minutes of 7 to 29 December
  and of a closed interval are counted apart there. Nothing ever asks for those.)

**After a restart of the machine** every permission is closed, and nobody recorded the minutes in between. A run that may
resume (`--resume-after-restart`) is refused until its permission is given again. One whose permission you had revoked before
the restart stays over and needs a new preview. In this order:

1. `kt permit give` for `history` (two days or more) and for the run (`blind` or `paper`, and `pilot` if its preview showed
   the evaluator).
2. Wait an hour and two minutes.
3. `kt backfill preview`, `arm`, `run` ("The spot history" below).
4. `sudo systemctl start kt-shadow`.

Started sooner, the run never asks for the minutes before its new permission, and the rule has no value for a week. Its first
line in the journal then names them (`spot_minutes_nobody_asks_for`).

Whatever you give, these stay closed: 7 to 29 December 2026, the 5 pm events with the four markets that depend on each,
the options input of the rule, and the Coinbase warm-up exception.

The old acknowledgment (`kt ack-release`) is closed in this build. Its one sentence says the December read was an eligible
read, and it was not. One that is on record opens nothing (`guards.release_problem`, tests/test_release_gate.py).

All five were tested on made-up cases in real processes (`tests/test_permissions.py`, `tests/test_blind.py`). Under a real
systemd one of them was given, used by the services and revoked (`tests/systemd/permits.sh`). A calendar date still opens
nothing. December 8-28 data never enters this repo: no listing
dated inside the protected window is used, no candle of it is asked for or stored, and no clock inside it is decided on.

### The shadow run

```
kt --config $CFG shadow check                    # the paper phase: every blocker, each input as the shadow runs' records show it
kt --config $CFG shadow check --phase observe    # the observe phase: every blocker
kt --config $CFG data-grant coinbase --use diagnostic --use observe --basis "<agreement or written answer, its date, what it covers>" --by "<owner>"
kt --config $CFG data-withdraw coinbase --by "<owner>" --why "<reason>"
```

**Data grants (Prompt 23):** every BTC source needs the owner's grant for the use of the run, recorded per source
(`kalshi`, `brti`, `coinbase`, `coinbase_candles`, `kraken`, `bitstamp`; `deribit` for `diagnostic` and `health` alone,
each with a region and an end at most 7 days on) and per use (`diagnostic`, `observe`, `paper`, `pilot`, `history`,
`health`), with the basis the owner checked. A missing or
withdrawn grant refuses that source before anything is opened or asked; a running run ends within a second of a
withdrawal. The feed check attaches only the sources granted for diagnostic use. Which grant blocks which phase:
`docs/DATA_SOURCES.md`, "Data grants per source and use".

The paper phase's input gate reads files only (`pilot_live.observed_inputs`): every input but the options and the
warm-up is ready only when the last eight markets the shadow runs reported (the observe run's, or after a restart
the paper run's own) are consecutive quarter-hours, the latest closed within the hour, each seen from its open,
priced, healthy every second, its ladder read whole, its look-backs received unbroken and its ladder comparison
clean; the warm-up is ready once the frozen clock's seven-day window is whole; the options input is never ready in
this build (the Deribit adapter is disabled, and the observe phase does not open it), so the paper phase cannot
be armed. No market of a paper run begins before this gate is met. `check`, `preview`, `arm` and the run's own start
and restart ask the same of every input, with the one allowance below. The eight are PROVISIONAL, the same number as
the pilot's gate. The paper run is a new process: its look-backs start again from its own start.

**From the observe run to the paper run: the waiting state** (owner, 28 December 2026; `tests/test_hand_over.py`,
`tests/test_paper_waits.py`). There are five steps: end the observe run (`kt disarm`), paper preview, arm, lift the STOP
switch that `disarm` set, start. From the first of them on nobody records the newest spot minutes, and the paper gate
asks for the one that has just ended. The gate is unchanged. What changed is only when the paper *process* is let in:

* **Let in** when every spot minute missing from the seven-day window belongs to the last hour: the last minute before
  the first missing one ended at most 3,600 seconds ago. An older hole is refused, and so is any other input that is not
  ready. The preview says how many minutes are missing now (`spot_minutes_missing_now`).
* **Waiting.** The process receives every source and asks Coinbase for the missing minutes, as every shadow run does. It
  begins no market: nothing is decided, paper-traded, reported or counted, and nothing can be handed to a pilot. The
  strategy process prices the open market anyway; what it answers is dropped, and no record keeps it.
  `kt shadow status` shows it (`last_status_written.waiting`), and the service's log has it at the start and at the end.
* **The wait ends** when the whole paper gate answers yes, with every minute there. It is asked every five seconds, and
  with the venue answering this takes a few seconds. The first market begun is the first that opens after that. One that
  is already open is left out.
* **It ends the run for good** if any other gate fails meanwhile, or when the eighth observed market closed an hour ago.
  A minute the venue never gives is never filled in: the run then ends the same way. A STOP switch and `kt disarm` act on
  it as on any shadow run.
* **What it does not give back:** the look-backs. They start at the paper process's own start, so the first market that
  can count opens more than an hour after it.

How long you have, from the eighth observed market's close: a little over two minutes for its checks, then the rest of
the hour for the five steps **and for the wait**, which has to end inside the same hour. A start in the hour's last
seconds is let in and then ended for good, so have at least five minutes left when you start. If the paper run receives
its feeds within 14 minutes 54 seconds of that close, nothing is lost. Each quarter-hour after that moves everything by a
quarter-hour. **If you cannot do all five steps, do not end the observe run:** while it goes on cleanly the gate stays
met, and the hour begins again with each market it reports. There is one exception, every day:

**Not between 22:00 and 00:02 UTC (17:00 and 19:02 in New York) while the 5 pm exclusion applies**, on New York dates
from 16 December to 9 March. The markets that close from 21:15 to 22:00 UTC are left out on those days. The last one
before them closed at 21:00, so its hour is over at 22:00, and the gate is met again when eight in a row after them have
been reported, at 00:02:10 at the earliest. An observe run ended in between cannot be followed by a paper run: its
preview is refused, and observation starts again. Of a hand-over begun shortly before 22:00 only the rest of that hour
is left.

**A restart of the paper run** (the service starts it again 30 seconds after a crash, if its preview allowed it) is asked
the same question, so it is let in at any second of a minute. Three limits are older and have not changed. A refused
restart is not tried again, and observation starts again from the beginning.

* The gate reads the last eight markets *reported*, the paper run's own included. Its first ones never have their
  look-backs, and neither run reports the quarter-hour of the hand-over. So from the paper run's first report until it
  has eight clean markets of its own, every restart is refused.
* Before its first report the last eight are the observed ones, and the eighth's hour goes on running: a paper run that
  started late in it and stops after it is refused too.
* From 22:00 to 00:02 UTC on a day with the 5 pm exclusion every restart is refused, eight clean markets or not.

**The 5 pm exclusion (S1, option 4A), always in force** (`docs/FIVE_PM_EXCLUSION.md`):

* **What is protected:** on each New York close date from 2026-12-16 to 2027-03-09, the KXBTCD event closing at
  17:00 New York (22:00 UTC), from its discovery on. Nothing of it is listed, subscribed, quoted, stored, logged,
  compared or replayed. A listing is asked around it, and an answer that holds it anyway is filtered before
  anything reads it.
* **What Strategy A loses:** its markets closing at 21:15, 21:30, 21:45 and 22:00 UTC on those days are excluded
  whole. Nothing stands in their place.
* **Where it is shown:** every shadow and pilot preview shows the policy, and how many markets it removes from the
  window. An authorization made without it cannot arm, resume or run.
* **What is recorded:** counts only (`five_pm_exclusion` in `shadow status` and `shadow report`), never an event,
  a strike or a value.
* **The pilot gate:** the excluded hour breaks the eight-consecutive-market run. Eight consecutive clean markets
  after it (22:15 to 00:00 UTC) meet the gate again. A pilot market with an excluded quarter-hour between it and the
  last of the eight is refused, so the first pilot market after the gap opens at 00:15 UTC at the earliest (the
  timeline is in `docs/FIVE_PM_EXCLUSION.md`).

Shadow is one long read-only run over the KXBTC15M series, market after market, in one of two
phases. Each phase has its own authorization, and neither can send an order.

| | observe | paper |
|---|---|---|
| What it is for | proving the inputs against their hosts and filling the spot-minute record | the three-ledger measurement on paper |
| Needs | your permission: `paper`, or `blind` for a run previewed with `--blind`; model approved for infrastructure development; verified parity | your permission `paper`; approval for paper trading too; every input reported ready |
| Connects to | Kalshi (the 15-minute books and trades, the index channel, the hourly ladder, the two listings); Coinbase, Kraken and Bitstamp trades; Coinbase one-minute candle history | the same, and an options source once one is permitted |
| Never opens | the options source (rights unresolved) | |
| Keeps for each market | counts about its inputs: seconds with a book, an index, a value, a ladder value, flow; seconds the feed was unhealthy; the listed strike and settlement value against the ones computed from the index | those counts, the rule's decisions, the frozen one-second simulation of them, and a capped paper pilot on an in-process exchange |
| Never keeps | a side, a limit, an order count, a fill or a profit and loss: the model is unarmed. (A blind run seals what the rule answered; nobody here can read it) | |
| Today | can be armed once its permission is given | cannot be armed: the options input has no permitted source, and there is no fallback |

```
kt --config $CFG shadow preview --until 2027-01-15T00:00 --phase observe [--history-from 2026-12-30T00:00] [--resume-after-restart]
kt --config $CFG shadow arm --run-id <RUN_ID> --approve "<PHRASE FROM PREVIEW>"      # single use, within 5 minutes
kt --config $CFG shadow run                      # the process that holds the run (on the server: sudo systemctl start kt-shadow)
kt --config $CFG shadow status                   # files only: the run, the last status it wrote, the spot record's coverage
kt --config $CFG shadow report [--markets]       # files only: the markets the run reported, summed by UTC day
```

The preview shows exactly what would be authorized: the phase, the sources it connects to, the one
it never opens, the window (at most 31 days, in the future, outside the protected days), whether
the run may resume after a restart, and where the candle history may begin. It needs
`[production] read_enabled = true` and the production key, because the authorization is bound to
that key, subaccount and environment. What it grants is a `ShadowPermit`: the order engine and
the Kalshi client accept only a `WritePermit`, "shadow" is not a mode the engine knows, and the
run holds the exchange client through a facade that passes reads on and refuses everything else.

`shadow run` begins only an armed run, and begins it once.

- It refuses, before anything connects, when nothing is armed, the STOP switch is set, a gate is
  no longer met (the wrapper changed, the approval was withdrawn), another shadow process holds
  the lock, or the key is not the one the authorization is bound to. After a credential change
  shadow needs a new preview and phrase.
- A later start of the same run is a restart. It goes on only if that authorization was previewed
  with `--resume-after-restart`; otherwise the run is ended and a new preview is needed. The run has
  begun once its sources are about to be attached: a start that failed before that (the strategy
  process did not come up, the spot record could not be opened) connected to nothing, is journaled
  as `shadow_process_failed_before_it_began`, and leaves the same authorization to be started.
- It ends by itself when the window is over, when the STOP switch appears, or when `kt disarm`
  ends the run (it looks every five seconds). `SIGTERM` stops it cleanly; the last status is
  written on the way out.
- Exit 0 is a clean end, 2 a refusal, 3 a fault of the run. The server's unit never retries a
  refusal and restarts after a fault, where the rule above decides.
- It prints one line when the run begins and one every ten minutes (counts, the markets running,
  whether the feed is healthy, sources that ended), and a summary when it ends. On the server these
  are the journal (`journalctl -u kt-shadow`); the detail is always in `shadow/status.json`.
- A source under `sources_ended` in that line was refused, told that it asks too often, or gave up after
  many failures. This process does not ask it again, and no market counts without it. Find out why before
  anything else. A new process asks again: `sudo systemctl restart kt-shadow`, for a run that may resume.

On disk, under the state folder: `shadow/status.json` (rewritten each minute),
`shadow/<run id>.markets.jsonl` (one line per market, written when the market's result is known or
fifteen minutes after its close without one), `spot-minutes.db` (the one-minute spot record, kept
across processes), `shadow/ladder.db` (the hourly ladder's reads and, later, the candles the exchange
published for them; a measurement record, about 30 MB a day, 21 days kept) and, in the paper phase, one
paper ledger per market under `shadow/paper/`.

**The spot record and warm-up.** A new start is never assumed to be warm. The record is filled from
the Coinbase trade stream (only minutes this process received whole) and from the venue's public
candle history (299 minutes a request, the newest gap first; every stream-built minute is later
checked against it). The history a run asks for begins when its permission began, never earlier, and the
preview shows that second; `--history-from` can only make it later. Earlier minutes come from
`kt backfill`. The frozen clock needs 10,081 consecutive minutes (seven days)
before the rule has its first value, and its seasonal profile reads 63 whole days and the minute
before them: with a history that begins on 30 December 2026 the rule's inputs are as research had
them from 4 March 2027. `shadow status` shows how much of that is on hand, and `kt backfill status`
whether all of it is. The micro-pilot waits for all of it (the owner's instruction of 21 December
2026; `kt pilot gates` lists it as `spot history`). The history can be fetched ahead of a run:
see "The spot history" below.

**Each paper market is its own micro-pilot replica**: the live caps ($5 a market), one contract a
second, nothing carried to the next market. A paper pilot stops for good at its market's first
fault; the frozen ledger of the same market is still computed, so the cap effect (the decisions
the caps blocked) stays separate from faults and from the all-cause difference. An order the frozen
code met with a book it could not read has an UNKNOWN outcome: it is counted, it carries no dollars
and the market does not count toward the eight (`LAUNCH_CRITERIA.md`). A market without a verified
fee rule or a listed price grid gets no paper pilot and the report says why.

**Limits of this build, stated plainly.** No part of this has met a host: the sockets, the
subscription commands, the listing and candle requests are written from public documentation and
exercised on fakes. The first observe run is where they are proven, and `shadow status` is where a
wrong assumption shows (a stream that never speaks, an error reply, a numbering break). A market
that was running when a process stopped is not reported by the next process. With a full spot
record the strategy process takes about a quarter of a second at the first second of each minute,
close to the 300 ms decision-lag safeguard; the observe run measures it on the server.

### A bounded look at the feeds: `kt feed-check` (read-only)

```
kt feed-check --seconds 120 --permission "<your own statement of the basis for this use of the sources' data>"
echo "exit: $?"
```

Run it as the engine user (`kt`, the data key alone). `kt-exec-run` refuses it. It runs the observe phase's own
machinery for 10 to 900 seconds (`series.live_run`, the actual adapters): Kalshi's stream and listings, the hourly
ladder with the 5 pm exclusion applied before any request, the three venues, and Coinbase's candle history for the
last hour at most. The frozen strategy prices each second as a shadow run does. Deribit is opened only once its
adapter is enabled; in this build it is not, and the report says so (`modes/feed_check.py`,
`tests/test_feed_check.py`, `tests/test_feed_reading.py`).

* **It refuses before anything is opened** in these cases:
  * offline;
  * production reads off;
  * no permission for `diagnostic` in force (a date alone opens nothing);
  * no approved model, no `infrastructure-development` scope, or no verified parity;
  * no statement of permission;
  * a STOP switch that is not set (see below);
  * a shadow run holding the feeds: it takes the same lock, so neither starts under the other.
* **It runs only while every STOP switch is set, and changes none.** The engine's own switch must be shown set,
  or it refuses with nothing opened. The sender's switch sits in a folder that user `kt` cannot look into, so the
  check counts it as set and says so in the report (`stop_switches`: "cannot be examined by this user: counted as
  set, not verified here"). `sudo kt-server-check` is the independent check that shows both. The switches are read
  again every second, and the check ends within a second if one is lifted.
* **Ctrl-C ends it at any time**, and so do `kill` and a page that goes away. While it listens: within a second, and the
  report of what it had counted follows. During the frozen reader's reading at the end, which may take minutes: at once, and
  the report says `not checked` there. While it prints: what is left has five seconds, and then it ends, with exit 2 where
  the report was not given whole.
* **It changes nothing a gate reads.** It sends no order, creates no approval, phrase or run, and writes no ledger.
  It works with Stage B off. Its run lives in a temporary folder that is removed at the end, beside a COPY of the
  spot record. `<state>/shadow/`, the spot record and every ledger are unchanged; SQLite leaves only its empty side
  files beside the control ledger. It qualifies no market: the paper phase's gate never reads it.
* **What it reports:** counts and durations only, with every market or strike name shown as `<market>`. No price,
  strike, message, connection id, key or account is shown. For each source:
  * messages, data messages and connection events (connected, closed, failed, refused, gave up);
  * reconnections, and the time to the first message;
  * the longest silence, and the time beyond the 5-second silence limit;
  * the fields the frozen reference reads that a message lacked;
  * the venues' taker sides and size types, and trades counted per venue;
  * receipt lag against the stamp the reference reads (it includes this machine's clock offset).

  For Kalshi's 15-minute books it also reports (`kalshi_book`):
  * messages by type (snapshots, changes, index ticks);
  * each change's exchange stamp `msg.ts_ms` as valid, absent or invalid. Nothing is ever put in a stamp's place;
  * numbering breaks, recoveries and reconnections;
  * `frozen_reader`: what the frozen fill reader itself makes of the text exactly as it was received. After the
    feeds are closed, a verified strategy process of the check's own is handed the first messages of the stream
    (memory only, at most 200,000 messages or 32 MB) with no order. The verdict is `readable`, `interrupted`,
    `not readable`, `too little to judge` or `not checked`, with the frozen tape's own counts.

  It also reports the ladder (strikes listed, minute ends whole or not), the spot history before and after, the
  seconds the feed was unhealthy after a 30-second start, the paper phase's own blockers, and
  `first_blocking_reason`.
* **Enough to judge.** Each input must send a minimum before it is called usable. The minimums are provisional:

  | Input | Minimum counted in the run |
  |-|-|
  | Kalshi 15-minute books | 1 snapshot and 20 changes, and 30 seconds the frozen reader should be able to read |
  | BRTI index | 30 ticks |
  | Hourly ladder | 1 snapshot |
  | Coinbase | 20 trades |
  | Kraken, Bitstamp | 10 trades each |
  | Options (only when its route is on) | 5 trades |

  An input that sent whole data but too little is `untested`, not failed. The remedy is a longer run, never a
  lower bar: `--seconds 300` or more is a sensible first run in Ohio. A stream that came up and sent nothing is
  never healthy. A candle input nothing was due of is `untested` too: it was never asked (`7b656aa` and earlier
  call it usable). Coinbase's minutes are asked for only from the moment the permission began, so start the check at
  least five minutes after it.
* **Exit codes:**
  * 0: the diagnostic succeeded (`diagnostic_result.success`). Every stream that was attached sent enough whole
    data, the frozen reader read Kalshi's book as received, no fault was seen, no grant was lost and no STOP was
    lifted. **This is not eligibility.** It qualifies nothing and opens no gate;
  * 3: it did not, and `diagnostic_result.why_not` lists each reason;
  * 2: refused, with nothing opened; or the run failed, with its message shown and every market or strike name
    replaced.

  `diagnostic_result.not_attached` names any input that was not looked at (the options venue while its route is
  off, a source without a grant), and `covers_every_input_of_the_rule` is then false. A set granted in part is judged
  on the sources it attached and can exit 0. **In `7b656aa` and earlier it always exits 3**, because the sources left
  out counted as a fault; and with every source granted it can exit 0 although a listing or candle request failed after
  a good answer. In those builds read `source_states`, not the exit code alone. The paper phase still needs eight
  markets reported by a shadow run, and the options input.
* **Memory.** The kept sample can reach about 32 MB of text, and the engine and the strategy process each hold a
  copy while it is read: allow roughly 100 MB each at the 900-second maximum.
* **`--permission` is your statement, not the engine's judgment:** it is shown in the report and never stored. The
  data rights for each source are yours to settle first (`docs/DATA_SOURCES.md`, `docs/DATA_RIGHTS_INQUIRIES.md`).

### The options venue alone: `kt feed-check --options-health` (read-only; built offline, NEVER RUN)

For a later decision of yours, not for now. It asks Deribit's own public API, once: does it answer this server, and
with what the adapter needs? It shows counts and one outcome for each of the two routes, the stream and the history
(what each outcome rests on: `docs/DATA_SOURCES.md`).

**First, a written basis.** Deribit lists the United States among its restricted jurisdictions, and an answer from its
server is not a permission. Without a document that you can name in step 3, stop here.

Without all of these it refuses, and opens nothing:

| It needs | Where it comes from |
|---|---|
| `read_enabled = true` under `[production]` in `/etc/kt/local.toml` | on since your read checks |
| a switch of its own in that file, with this server's region: `[options_health]` | step 1. The plain feed check's `[options_diagnostic]` does not open it |
| your permission for `diagnostic` | step 2 |
| your `deribit` grant for `health` and that region, for at most 7 days | step 3. A grant for `diagnostic` does not open it |
| the STOP switches set, and no shadow run | step 4. It changes no switch |

Paste one block at a time.

**1. Its switch.** Any edit of this file also switches Stage B off and voids every approval of it (docs/EXECUTION_KEY.md,
"Stage B's switch, recorded").

```sh
(
  if sudo grep -q '^\[options_health\]' /etc/kt/local.toml; then
    sudo sed -i '/^\[options_health\]/,/^server_region/ { s/^enabled = false/enabled = true /; s/^server_region = ""/server_region = "US-OH"/ }' /etc/kt/local.toml
  else
    printf '\n[options_health]\nenabled = true\nserver_region = "US-OH"\n' | sudo tee -a /etc/kt/local.toml > /dev/null
  fi
  sudo grep -A2 '^\[options_health\]' /etc/kt/local.toml
)
```

It shows three lines that begin with `[options_health]`, `enabled = true` and `server_region = "US-OH"`. If not, stop.

**2. Your permission, for 24 hours.** A restart of the server ends it too. It shows the terms and one line, and you paste
that line back.

```sh
(
  read -r -p "Why you give it, in your own words: " why
  read -r -p "Your name: " name
  kt permit give diagnostic --until "$(date -u -d '+24 hours' +%Y-%m-%dT%H:%MZ)" --basis "$why" --by "$name"
)
```

**3. Your grant, for 24 hours.** It takes the place of any earlier `deribit` grant. (If you also want the plain feed
check's route, add `--use diagnostic` to its line.)

```sh
(
  read -r -p "The document: which one, its date, what it covers: " basis
  read -r -p "Your name: " name
  kt data-grant deribit --use health --region US-OH --expires "$(date -u -d '+24 hours' +%Y-%m-%dT%H:%MZ)" --basis "$basis" --by "$name"
)
```

**4. Both STOP switches.** The check looks at the engine's own. The sender's lies in a folder that its user cannot look
into, so it counts that one as set, and its report says so. This shows both:

```sh
sudo kt-server-check | grep 'STOP switch is'
```

It shows two lines, each with `PASS` and `set: no order can be sent`. If not, stop.

**5. The check, 15 minutes.** Leave the page open. The report goes into a file that only you can read. It holds counts,
times and what you state here: no price, no trade, no text of the venue.

```sh
(
  umask 077
  read -r -p "The basis for this use of Deribit's data: " basis
  f=~/options-health-$(date -u +%Y%m%dT%H%M%SZ).txt
  kt feed-check --options-health --seconds 900 --permission "$basis" > "$f" < /dev/null
  code=$?
  [ "$code" = 2 ] && cat "$f"
  echo "report: $f"
  echo "exit: $code"
)
```

It ends with five lines: the stream's outcome, the history's outcome, why it ended, the report's file and the exit code.
Exit 0: both routes usable, for diagnosis only. 3: not both. 2: it refused or failed, and one line says why in place of
the outcomes. Ctrl-C ends it early, with the same five lines (it has five seconds for its report then).

If the page goes away, the check ends as soon as the server notices, and the file holds what it had counted until then
(or nothing, if it had not begun to count). If the server does not notice, the check runs to its end. After a new
connection, this only looks; it starts nothing:

```sh
(
  if pgrep -u kt -f 'feed-check --options-health' > /dev/null; then echo "a check is still running"; else echo "no check is running"; fi
  grep -HE '^  "(ended|started_utc|history|stream)"|^    "(outcome|why)"' ~/options-health-*.txt
)
```

If a check is still running, wait: none runs longer than 15 minutes. Below that it shows the outcomes of every report you
have. Each line begins with its file's name, which holds the time (UTC) at which that check began. A file that shows no
line holds no result.

| It says | Then |
|---|---|
| both `usable for diagnosis only` | the two routes worked from this server for these 15 minutes, up to the time the stream's line names. Nothing is permitted, enabled or qualified by it |
| `refused for the place it was asked from` | stop. Do not ask again, from here or by another way round. What is missing is a written answer from Deribit |
| `refused, no word for a place recognised`, `rate limited`, or `undetermined` with "a refusal that mentions a place" | stop, and keep the report. The reason is not known, and the place is not ruled out |
| `incompatible data` | stop. The adapter needs a reviewed change first; the line names what it cannot use |
| `outage or no answer`, `incomplete subscription`, `incomplete history`, any other `undetermined` | nothing is shown either way; the line says what was missing. A second run is a new decision of yours, never an automatic one |

**6. Afterwards, whatever it said:** the switch off, the grant and the permission taken back.

```sh
(
  read -r -p "Your name: " name
  sudo sed -i '/^\[options_health\]/,/^server_region/ s/^enabled = true/enabled = false/' /etc/kt/local.toml
  sudo grep -A2 '^\[options_health\]' /etc/kt/local.toml
  kt data-withdraw deribit --by "$name" --why "the options health check is over"
  kt permit revoke diagnostic --by "$name" --why "the options health check is over"
)
```

The check does not show a right to use the data, that the history is complete or equal to research's, what the next hour
brings, or anything about the strategy.

### The hourly ladder: what was read, and what the exchange published afterwards

The rule reads ten strikes of the hourly series around each 15-minute market's own strike, at the end of every
minute. Research had the exchange's published candles; a live run has only the books it holds, read from what it
had received by the minute's last instant (`MAPPING.md`, section 4b). Three commands show how well that works.
None of them connects to anything; the candles themselves are fetched by the shadow run, two minutes after each
market's close and once more an hour later, and are never handed to the rule.

```
kt --config $CFG ladder report [--since 2027-01-15T00:00] [--until ...] [--json]   # files only
sudo kt-offline ladder revalue                    # the frozen code, no network: what the differences do to the rule
sudo kt-offline ladder sensitivity                # DEVELOPMENT ONLY: the handoff's synthetic scenario, made-up delays
```

(Away from the server, where `unshare -n` works: `kt --config $CFG ladder revalue` and `... ladder sensitivity`.)

How to read `ladder report`:

| Line | Meaning | Worth a look when |
|---|---|---|
| market-minutes read / read whole | one per market and minute; whole = every strike the rule was about to read had a known book | not whole more than rarely: the reasons are in `shadow report --markets` (`why_the_ladder_read_was_not_whole`) |
| strikes compared: equal, bid differs, ask differs, both differ | the live quote at the minute's end against the published candle's close | this is the disagreement rate; by position from K says whether it is the two strikes next to the strike (which matter most) |
| no live quote, candle published | the exchange had a quote and this engine had no book | subscriptions or reconnection: the state line beside it says which |
| no candle published / candle published without a quote | the rule was handed a row research would not have had | **either one blocks the pilot's preview**; it would mean one of the two unverified conventions is wrong |
| when the live book showed the candle's quote | "after the minute's end": this engine heard of the change late; "before": the candle closes on an older quote; "never": something else | which way the timing error runs, and how large |
| equal when read by the exchange's own stamps | how many differences a read made a few seconds later, as of the exchange's clock, would remove, and how long those changes took to arrive | the case for (or against) that alternative, which is not built |
| strikes in their first minute | what the exchange published for the minute in which a strike opened | settles the first-minute convention |
| candles changed between fetches | a published candle was revised within the hour | research's candles, fetched a day later, may then differ from both |

`ladder revalue` then says what those differences did: seconds whose ladder value differs, gates and decisions
that changed, the modelled edge of those decisions, and their settlement P&L if filled in full at the limit (a
bound, not a fill simulation). Its first line must say that the record reproduced the run's own numbers; if it
says FAIL, do not rely on the rest and tell the engineer. None of these numbers is evidence about profitability,
none may be used to tune the rule, and none goes to the research repository.

An order decided on a read that was not whole, or on a read whose window held a strike in its first minute, is
blocked in the paper pilot (and would be in the real one) and recorded with its kind. `shadow report` sums these
blocks by kind and shows what they cost against the frozen ledger (`frozen_minus_pilot_by_cause`).

### Blind observation (`--blind`)

An observe run whose answers nobody on this side can read. What the rule answers, every second, and how each market ended is
sealed to a public key as it is recorded. This server can write those files and cannot open them. You see the health of the
feeds and of the process, and the spot minutes it received (public prices). It sends no order.

**First, in writing with Research:** who keeps the private key, when the log may be opened, and how a copy of the first file
reaches them as soon as it exists. That one holds what was started and no answer of the rule, and opening it is the only proof
that the key is the right one. They make the key pair on a machine of theirs and give you the PUBLIC half (64 characters) and
its SHA-256. The private half never comes to this server, to this repository or into a chat.

1. Once, add the public key at the end of the configuration. (Any edit of that file switches Stage B off and voids its
   approvals.) If `sudo grep -A1 '^\[blind\]' /etc/kt/local.toml` shows a `[blind]` already, do not paste this: change the key in
   it. With two of them every `kt` command refuses, `kt stop` and `kt disarm` too, until one is gone. `sudo
   kt-emergency-stop` still sets every STOP switch and stops everything then; only its "revoked" steps say FAILED.

   ```
   sudo tee -a /etc/kt/local.toml > /dev/null <<'EOF'

   [blind]
   seal_public_key = "<THE 64 CHARACTERS>"
   EOF
   ```

2. Look, then preview. Neither starts anything. The `blind` permission must be in force already ("Permissions" above), and
   both commands need `--blind`: without it they speak of a run whose results you could read, and refuse it. Do not give the
   `paper` permission to get past that.

   ```
   kt permit status
   kt shadow check --phase observe --blind
   kt shadow preview --phase observe --blind --resume-after-restart --until <UTC END, e.g. 2027-01-31T00:00>
   ```

   In the preview, `sealed_to_key_sha256` must be the SHA-256 Research gave you. If it is not, stop: what is sealed to a
   wrong key can never be read. The preview lists everything that will be visible and everything that is sealed. Without
   `--resume-after-restart` the first fault, and any restart, ends the observation for good.

3. Arm within five minutes, then start. Like every shadow run it refuses while the engine's STOP switch is set.

   ```
   kt shadow arm --run-id <RUN_ID> --approve "<PHRASE FROM THE PREVIEW>"
   sudo systemctl start kt-shadow
   ```

4. Look at it whenever you like. Nothing these show depends on what the rule answered. Look first at
   `spot_record.seven_day_window_whole` in the status: while it is `false` the rule has no value in any second, and a run that
   records nothing of use looks as healthy as any other.

   ```
   kt shadow status                  # the feeds, the seconds handled, the records sealed
   kt shadow report                  # that it is blind, and how many sealed files there are
   journalctl -u kt-shadow -n 20     # one line every ten minutes
   ```

5. End it with `kt disarm`. That also sets the engine's STOP switch, as always, and the next run is refused until you have
   removed it. A permission and a run last at most 31 days each. A longer observation takes a new permission, preview and
   approval.

| You see | It means |
|---|---|
| "visible paper: none is on record", or "the rule's results would be seen" | `--blind` is missing. Type the command again with it. |
| "a file of its own could not be written", or `a_record_could_not_be_sealed: true` | The disk is full, or the folder is not the service's. The run ended: it never goes on unrecorded, and what it had not sealed yet is lost. Look at `df -h` and at who owns `/var/lib/kt/state/shadow`. Then type `kt disarm`, and preview again when there is room: a full disk may also have kept the run's own end from being recorded. |
| "what it said is in the sealed record only" | A fault of another kind, named by its type. The service starts the run again if its preview said `--resume-after-restart`. |
| "what it said is lost" | The same, and the end of the sealed log could not be written either. Look at the disk. |
| "whether its permission still stands could not be read" | Nobody ended the run. See "When the engine cannot read whether a permission stands", above. |
| `"source": "clock"` for longer than a minute | The machine's clock was stepped. Every second counts as unhealthy until the service is restarted: `sudo systemctl restart kt-shadow`. |
| The run does not begin, or ends on `SeriesFault` | The reason is in `journalctl -u kt-shadow`. If it is the strategy process: `sudo kt-offline model-check` (files only), then tell the engineer. What the frozen code printed is kept nowhere, for any run. Do not run `parity` to find out: one that fails withdraws the verified parity, and then no BTC run starts. |
| "does not name the key this blind observation was approved with" | `[blind]` was changed. Put the approved key back, or preview again. |

**On the disk:** `/var/lib/kt/state/shadow/<run id>.sealed/`, one file for each start, each market and each end of the
process. Every file is exactly 1 MiB whatever it holds, so neither a name nor a size says anything: about 100 MB a day, 3 GB
in 31 days. Never delete, rename or edit one. It is the only copy. Each names the one before it. Whoever opens the log is told
what is missing or altered, and where a process was stopped without its last record.

**Write one number down when the observation is over,** and hand it over with the files: `records_sealed`, from
`kt shadow status`. If the last files of a log are gone, nothing in the others shows it. Only this number does.

**What a hard stop costs** (power, a kill, a full disk): every market not sealed yet, whole. A market is sealed when its result
is known, a few minutes after its close, at most fifteen.

**What it earns here:** nothing. None of its markets counts toward the eight observed ones, and no gate can read it. Whether
the interval was blind, and what it may be used for, is Research's to say.

**What it does not hide:**

* from anyone with a login on this server: how much computing time and memory its processes use, which tells whether the rule
  had values for a market;
* from someone who is root here: also what is in that memory, and in the strategy process's temporary files (the received
  messages of finished markets). A crash leaves no copy of it: both processes are started without core files. A crash
  collector that pays no heed to that could still keep the strategy process's;
* from whoever reads the spot minutes in `spot-minutes.db`: how a market ended. They are public prices and stand there in
  clear;
* from someone who runs the same rule on the same data elsewhere: anything.

**Before an older build is put back:** `kt disarm` first. A build from before this one cannot read the record of a blind run
that is still open: its `kt status` lists `shadow.db` as unreadable and its `kt disarm` says INCOMPLETE. Once the run is
ended, it can.

### The spot history: `kt backfill` (its own authorization)

The 63 days of one-minute history the frozen clock reads can be fetched once, ahead of a shadow run, instead
of being waited for. This is a mode of its own. It asks ONE public host (Coinbase Exchange's candle history)
for the minutes it names and writes them to `spot-minutes.db`. It holds no key, reads nothing of Kalshi, runs
no strategy code and cannot send an order. It needs your permission for `history`, `[backfill] enabled = true`
in the configuration, the host `api.exchange.coinbase.com` reachable, and your own statement of why this use
of the venue's data is permitted (`DATA_RIGHTS_INQUIRIES.md` has the question to ask the venue first).

```
kt --config $CFG backfill plan                    # files only, at any time: what would be asked, what is on hand
kt --config $CFG backfill status                  # files only: the authorization, the last run, the 63 days, the pilot's history gate
kt --config $CFG backfill demo                    # offline, DEVELOPMENT ONLY: made-up minutes and venue; the frozen clock on the record
kt --config $CFG backfill preview --permission "which terms or written answer you rely on, and when you read it" [--check-days 3]
kt --config $CFG backfill arm --run-id <id> --approve "BACKFILL <id> <hash16>"    # within five minutes of the preview
kt --config $CFG backfill run                     # THE ONLY COMMAND HERE THAT ASKS A HOST FOR ANYTHING
```

(On the server the demonstration runs the frozen code and so goes through `sudo kt-offline backfill demo`.)

- The preview asks nothing. It shows the first and last minute, the ranges (the protected window and every
  closed interval on record are stepped around, whatever you name), the number of requests expected and the
  most the authorization allows, the pace (one request every two seconds by default; about ten minutes for
  64 days), and your statement as it will be recorded. Arming asks nothing either. Only `run` makes requests,
  and before each one it checks again: your permission in force, enabled, not offline, the authorization it
  was started under still open, STOP switch not set, requests not used up. While it waits it makes the same
  checks every five seconds, so `kt stop`, `kt disarm` or `enabled = false` ends a run within seconds, not at
  its next request.
- `enabled` must be the word `true` without quotes. `"true"`, `1` or `yes` is an error and no command runs
  until the file is corrected (the same holds for every on/off setting in the file). A run reads the file again
  before every request: setting `enabled = false` ends it.
- Order of operations: fetch the history first, then start (or restart) the shadow run. A running strategy
  process keeps the minutes it was started with; a new one is started from the record.
- A run ends in one of six ways, and says which:

  | It says | Meaning | What to do |
  |---|---|---|
  | `complete` | nothing is left to ask and nothing was given up. The authorization is ended | nothing |
  | `incomplete` | it asked all it could and had to give minutes up; the report lists them and why. The authorization is ended | read the reason; a later run needs a new preview |
  | `stopped` | the authorization closes before a minute can be asked for once more, OR three answers in a row held no candle at all | the second case means the request may not be what the venue expects: tell the engineer before another run |
  | `refused` | a gate closed: your permission, `enabled`, STOP, the authorization, the protected window | `kt backfill status` says which |
  | `rate limited` | the venue said so | wait, then run again by hand. Never in a loop |
  | `failed` | five requests in a row failed, or the record or the ledger failed under the run | read `why` in the report |

  `stopped`, `refused`, `rate limited` and `failed` do not end the authorization by themselves: while it is
  open, `kt backfill run` again asks only for what is still missing. Exit 0 means complete, 3 anything else,
  2 a refusal before it began.
- A minute the venue does not return is asked for once more, a minute or more later, together with its
  neighbours. Only if that second answer holds candles does the minute count as one the venue has no candle
  for; an answer with nothing in it confirms nothing. A day counts as on hand with up to 60 such minutes (a
  preliminary engineering setting, yours to change); `status` names any day with more.
- A backfill may run beside a shadow run: both write the same record, one write at a time.
- `--check-days N` asks for the newest N days a second time and reports candles the venue changed in between.
- `kt disarm` ends an authorized backfill; so does a restart of the service. It is never resumed by itself.
- `--warmup-exception` (on `backfill plan` and `backfill preview`) is the proposed Coinbase warm-up exception. It is
  **not adopted in this build** and is refused; `kt warmup plan --forward-start <UTC>` shows its arithmetic, and
  `kt warmup status` its state. See `docs/WARMUP_EXCEPTION.md`.
- What `status` says about the 63 days is what the pilot's history gate reads. Before 4 March 2027 it cannot
  say COMPLETE, whatever is fetched: the protected window lies inside the 63 days and is never read.

### Rehearsal (offline, made-up input)

```
kt --config $CFG shadow rehearse                         # the approved Strategy A on its handoff's synthetic scenario
kt --config $CFG shadow rehearse --phase observe
kt --config $CFG shadow rehearse --stand-in              # no private handoff needed; NOT Strategy A
```

The whole run over a series, through the connection runner, with one strategy process for every
market. With the approved model the outcome is compared with the handoff's own expected output,
decision for decision and order for order (both markets: 900 of 900 seconds, 192 and 134 orders).
The exchange's subscription answers in a rehearsal are made up from its documentation.

## 5. Stage A: read-only production check, then the Stage B preview (both read-only)

Needs `[production] read_enabled = true` (Stage A) and `[prodcheck] enabled = true` (Stage B) in
`config/local.toml`, a production key (`KALSHI_PROD_KEY_ID` plus `KALSHI_PROD_PRIVATE_KEY_FILE`, or
`KALSHI_PROD_PRIVATE_KEY_PEM` on a host with no private filesystem), a verified `[[fees]]` row for
the market's series and `membership_confirmed = true`.

```
make install-live
kt --config $CFG prod read-check --key data --ticker <UNRELATED-NON-CRYPTO-TICKER>       # the read-only key
kt --config $CFG prod read-check --key execution --ticker <UNRELATED-NON-CRYPTO-TICKER>  # Stage A of the order key, valid 24 h
kt --config $CFG prodcheck on          # Stage B's switch recorded on: after enabled = true, with STOP set; sends nothing
kt --config $CFG prodcheck preview --ticker <T> --side <yes|no> --count <N> --limit <0.xx>
```

`prodcheck on` records the switch for the configuration file exactly as it is then. Any later edit of that file,
`prodcheck off`, `kt disarm`, the emergency stop or a restart switches Stage B off again, and every approval made
before is void, even if the file is put back to the same text (docs/EXECUTION_KEY.md, "Stage B's switch, recorded").

Two keys (docs/EXECUTION_KEY.md): the data key must hold read scopes only and no subaccount lock; the
execution key exactly `read` and `write::trade` and a lock that Kalshi reports as the integer 0 (absent or
null is no lock, and refuses). The account-wide data key reads Kalshi's own key list for both keys; the
execution key never lists keys: it signs only its own balance read and the one order. Its Stage A, the
preview and the last look before the order each repeat both steps, and only a Stage A of that very key,
with the same data key, opens a write. Anything that cannot be proven refuses; nothing broader is tried.

The preview prints the market, payout side, wire price, maximum purchase cost, expected fee, fee
bound, possible loss and a run id, then shows its approval phrase on your terminal only: it refuses, storing
nothing, when its output is piped or redirected or it has no terminal. It expires in 5 minutes. No order is sent.

To see the same terms WITHOUT storing an approval, on a migrated server with Stage B switched off and both STOP
switches set: `sudo kt-exec-run prodcheck review --ticker <T> --side <yes|no> --count <N> --limit <0.xx>`. It runs
the preview's own checks, prints REVIEW ONLY, stores nothing and refuses whenever Stage B is on, a switch is not set,
an approval is armed or an attempt exists (docs/EXECUTION_KEY.md section 10).

## 6. REAL MONEY: one-shot manual confirmation

```
kt --config $CFG prodcheck execute            # no argument: it asks for the phrase, echo off
```

It shows the armed approval's terms, then asks for the phrase the preview showed: type it (it is not shown) and
press Enter. Ctrl-C, Ctrl-D or a dropped session at the prompt uses nothing and restores the terminal. A phrase given
as an argument is refused before anything is read (and it is then in your shell's history and sudo's log: `disarm`
voids it). Then it sends at most one immediate-or-cancel order with exactly the previewed terms, and disarms.
It re-checks the market first and refuses if anything changed, the approval expired, the
account differs, or the phrase was already used. No repricing, no retry, no second order:
Stage B's record accepts one attempt ever, and no second attempt is authorized. Do not move,
archive or replace `prodcheck.db`: the witness beside it (`stage-b.witness`) names every order
attempted (its line is written before the reservation), and a ledger missing one is refused; after the migration the record pointer refuses any
other ledger too. What no local file can catch (both files removed, an earlier copy of the whole
folder or machine restored) is never a second allowance: docs/EXECUTION_KEY.md section 10. A
STOP seen before the reservation spends no attempt, but the approval is used up: preview again.

The result separates three things: `submitted`, `fill_confirmed`, `settlement_reconciled`.
A zero fill tested only submission and cancellation; the result says `ZERO_FILL` only when the exchange's own answer
reported nothing filled and its records agree. How the command ends:

| Exit | What it means |
|---|---|
| 0, with its result printed above | the order ended and its position agrees with the record. That alone is no fill: read `fill_confirmed` and `stage_b_proof` |
| 1 | `STAGE B'S RECORD IS HALTED`, with the reason, whatever the order's own status says: the position does not match the fills, for example, or the exchange refused the order for its rate limit, or the connection failed before the order left. A position that only shows less than the fills is read four times, a second apart, before it counts as a mismatch (Kalshi's lists can be behind a fill for a moment); the reason then says `read 4 times ... still behind the fills`, and the follow-up below makes the proof once the list agrees |
| 2 | nothing was sent, with the reason (Ctrl-C or the emergency stop before the order was put on record is one). With the status `UNSENT` it was stopped after it was put on record: the one attempt is spent all the same. So it is where the command says that the attempt's line in the witness file stays |
| 3 | not proven. With the status `UNKNOWN` or `ACKED`, how the order ended: the receipt is printed, every figure that is not known is `null` and the record is halted. With `STAGE B IS NOT PROVEN`, the order ended and its position could not be compared. With `THIS COMMAND STOPPED AFTER ITS ORDER WAS PUT ON RECORD`, an error, Ctrl-C, the emergency stop or a lost terminal ended it before it could say |

After the first Ctrl-C, or the emergency stop, the command has five seconds to say how it ends. If your terminal takes no
text (Ctrl-S holds it, Ctrl-Q lets it go on), it then ends with its code and without its words. With no result on your
screen no code says anything, 0 included: a command that is killed outright, or in its first instant, leaves none of its
own, and `kt-exec-run` can then show 0. You never re-run execute; after 1 or 3, or without a result, use the follow-up below.

## 7. After the order: read-only follow-up and reconciliation

```
kt --config $CFG prodcheck recover                         # read-only, data key: what became of the order, and its settlement; it changes
                                                           # nothing until you run it again with --apply and the code it showed
                                                           # (NOT on a build up to 7b656aa: that one writes at once, and can
                                                           # book a record that is behind as a final zero fill)
kt --config $CFG prodcheck status --order-id <ORDER_ID>    # read-only; shows the settlement when it happens. With Stage B switched off, or
                                                           # while it is not proven, it keeps nothing of it, and says so: on that day
                                                           # run `recheck`, below
kt --config $CFG prodcheck recheck                         # read-only, data key: the stored proof against the exchange's records now; keeps
                                                           # those records, and shows which are kept. Run it on the day the market settles:
                                                           # Kalshi has no archive of settlements and states no number of days for them.
                                                           # Whatever else it finds, look at its `settlement` line: it must say `kept`. If not,
                                                           # do what it says under `NOT READ NOW`, and run it again the same day
kt --config $CFG prodcheck review-proof                    # read-only: after an invalidation, what a reinstatement would write. Run it the
                                                           # day `recheck` says `INVALID`: once the market has settled, a proof can be
                                                           # reinstated only while Kalshi lists the settlement. No phrase that day: run
                                                           # both again the next
kt --config $CFG reconcile --db state/prodcheck.db         # ledger-only report
kt --config $CFG disarm
```

If the local ledger is gone (ephemeral machine), or Stage B is switched off, `prodcheck status` reads the exchange only.
It then states what was filled only where the exchange's lists prove it; `listed_now` is what they show at that moment, and
is no outcome. The P&L is stated only where the settlement counts and pays exactly the order's fills. A contradiction found by
`recheck` (or by the pilot's own check at its preview and arm) invalidates Stage B's proof and halts its record;
clearing the halt does not restore it (docs/EXECUTION_KEY.md section 10). After the migration each of these runs as
`sudo kt-exec-run prodcheck ...`.
Connectivity-check results live in their own ledger and are excluded from strategy metrics.

## 8. Schema verification before a write

There is no flag to flip. Every order body is validated against `kalshi_client.ORDER_BODY_SCHEMA`,
and the write gate opens only on a passing Stage A record less than 24 hours old for the same key
and subaccount. The client follows the docs as read on 2026-12-20 and compared again, field by field,
on 2027-01-01 (`docs/KALSHI_API_NOTES.md`, "Exchange shards, and the re-read of 1 January 2027"); its
order path has never talked to a Kalshi host. The fee schedule page could not be read on either date.
Before Stage B, if that re-read is more than a few days old, re-read and compare once more:

* https://docs.kalshi.com/api-reference/orders/create-order-v2
* https://docs.kalshi.com/getting_started/fixed_point_migration
* https://docs.kalshi.com/getting_started/fee_rounding
* https://docs.kalshi.com/api-reference/portfolio/get-fills
* https://kalshi.com/fee-schedule

Record the date in `SCHEMA_CHECKED_ON`.

## 9. BTC micro-pilot (built and rehearsed; DISABLED, and its gates cannot be met today)

`kt pilot gates` lists what is missing, from files only. Requirements: your permissions for `paper` and `pilot`, both
covering the market to its close, imported model approved for real money, parity verified for the pinned digest, every input ready, a record
of healthy shadow operation, a passing safety-test run, a reconciled account, a reconciled Stage B fill on record,
`pilot.enabled = true` in the configuration, and a
separate owner arm bound to one future KXBTC15M market. Fixed limits: one contract per
qualifying second, $5 cumulative gross purchases including fees across both sides for the
market and $5 for the whole pilot, stop at the first cap, expiry, fault or close, no
auto-roll, no budget reset on restart. Multi-market runs are refused.

Today the pilot is blocked by, at least: no permission of yours for it; no permitted options source (so no paper-phase
shadow run, and so no record of healthy shadow operation); the spot history (63 unbroken days and the minute
before them, which cannot exist before 4 March 2027); no real-money approval of the model; no verified
KXBTC15M fee rule; no Stage B. Nothing in this build can meet those for you.

### KXBTC15M fees: the read-only verification plan (Prompt 23; fixtures in `tests/test_fees_kxbtc15m.py`)

Nothing here moves money, and steps 1 to 5 ask the exchange nothing. The KXFED rule is never evidence for
KXBTC15M: rules are chosen by series, and one series' rule never applies to another. This build sets `verified`
for no series.

**Ahead of time (no market request).**
1. Read the official schedule (kalshi.com/fee-schedule, and the document it links) for series KXBTC15M. Note:
   * the fee type, in the exchange's own words (`quadratic`, `quadratic_with_maker_fees`,
     `quadratic_with_combo_maker_fees` or `flat`), the taker rate and the multiplier;
   * any series or event exception;
   * any scheduled change, with its date, and the time zone if the schedule states one;
   * any waiver or promotion for crypto series;
   * the date you read it.

   Stop if the schedule does not name the series, or if two statements disagree: that is missing evidence, and
   nothing should be marked verified.
2. Confirm the membership: "direct" means an account opened with Kalshi itself, with a balance precision of $0.0001.
   Set `membership_confirmed = true` only once you have confirmed it. No order is placed for a `non_direct` one: its fees
   are rounded to whole cents, in which a missing fee could hide.
3. Write one `[[fees]]` row for series KXBTC15M, with `fee_type` as the schedule names it, and `source` and `as_of`
   set to the day you read the schedule. Add an event row for each event exception. For a scheduled change, write one row up to the change (`effective_to`)
   and one from it (`effective_from`). Leave `verified = false` until step 1 is complete.
4. Check the arithmetic offline. This asks nothing of anyone:

   ```
   kt --config $CFG fees --ticker KXBTC15M-27JAN011215-15 --count 1 --limit 0.40 --date 2027-01-01
   ```

   Expect the expected fee, the worst case and the reservation as three separate numbers. The ticker only needs the
   series' shape; it names no market.
5. Compare with the frozen assumption: 7 % × p × (1 − p), rounded up to $0.000001 per slice, then cost plus fee
   rounded up to the balance grid (`strategy_a.client.reference_order_fee`).
   * If the verified rule is 7 % × 1, the two agree on a single fill.
   * If it differs, the reference replay keeps 7 %. Execution uses the verified rule: a signal whose edge after the
     expected fee falls below the frozen 2 cents is blocked and recorded (`margin_erased_by_costs`), and never
     resized or repriced.

**At the pilot's preview (read-only).** The exchange's own figures are first read by the pilot's preview
(`GET /markets`, `/events`, `/series`, then `/series/fee_changes` and `/events/fee_changes`, all with the data key;
`docs/KALSHI_API_NOTES.md`, "Fee fields and scheduled fee changes"). Get Market carries no fee type or multiplier:
the terms are the event's override when Get Event shows one, else the series'. The preview shows them
(`exchange_fee_model`, `fee_evidence`) and any change scheduled after the close, and before any approval is stored it
refuses:
* a missing fee type or multiplier, or half of an event override;
* a multiplier or a fee type that differs from the rule (`fee_type` in the row must be the exchange's);
* a fee waiver shown for the market and not yet expired (how one applies to a fill is not documented);
* any scheduled fee change for the series or the event at or before the market's close, one whose time has come
  although it is listed as pending, a list that could not be read whole, and rows that disagree;
* a fee model this engine does not implement;
* a series rule naming another series than the exchange's;
* two equally specific rules that disagree;
* an instant whose New York and UTC days fall on two sides of a scheduled change;
* an unverified rule, or a membership that is unconfirmed or not direct.

The arm reads the scheduled changes again (a change listed after the preview refuses it, and nothing is armed). Every
order checks the same rule again, against the terms read for it, at its own instant. No separate read-only fee
look-up exists for KXBTC15M:
Stage A refuses crypto tickers. So a mismatch is first seen at the pilot's preview, which delays the pilot but
never lets an order through.

**After the first fill (read-only).** Every fill's `fee_cost` from the exchange is recorded. A fill record without
it is refused ("cannot reconcile fees"). An order's fills must add up to its reported fees, to within the rounding of
each fill (less than $0.0001; the budget is charged with the larger figure), and `kt reconcile`
fails when an order's actual fee exceeds its reservation. The reservation is the worst case over every fragmentation
into 0.01-contract fills, plus slack. It only reserves budget and never enters the edge.

**Not built:** recomputing each order's fee from its actual fills, under the verified rule and the per-order rounding
and rebate mechanics, and comparing it with `fee_cost` to $0.0001. A charge within the reservation but different from
the schedule would today be reported only as a number. Proposed for the pilot only, as a halt for review, so that no
Stage B qualification changes.

### The live run (`modes/pilot_live.py`, `modes/sender.py`): never run against a host

Since the isolated sender (`docs/EXECUTION_KEY.md` §9, installed only by the migration) the shadow run keeps the
feeds and its pilot evaluator decides; the sender, a separate unit of user kt-exec, checks each instruction and sends
it. The older in-process `kt pilot run --approve` path is retired: it refuses unless a test hands it stand-in feeds.

```
kt --config $CFG safety-check                 # offline: the failure-injection tests for the code on disk, recorded for the gate
kt --config $CFG pilot gates                  # every unmet precondition (files only)
sudo kt-exec-run prod read-check --ticker <an unrelated, non-crypto market> --key data        # read-only: Stage A of the data key
sudo kt-exec-run prod read-check --ticker <an unrelated, non-crypto market> --key execution   # read-only: Stage A of the execution key
sudo kt-exec-run pilot preview --ticker <one listed, NOT YET OPEN KXBTC15M market>     # read-only; both keys; its phrase on your terminal only
sudo kt-pilot-start <run id>                  # MOVES MONEY: asks for that phrase with echo off, starts the sender, once
sudo kt-exec-run pilot report                 # files only
sudo kt-exec-run pilot recover                # after a run that ended unresolved: reads the exchange, writes nothing
```

* **One process holds the feeds: the shadow run.** It is not stopped for the pilot: its evaluator observes from
  before the market's open, and only `kt-shadow.service` can reach the sender's socket. The three ledgers of the
  market come from one set of received inputs.
* **The phrase (Prompt 22).** `pilot preview` passes its gates, then needs your terminal: its output holds no phrase,
  which is shown on the terminal alone; if it cannot be shown, the preview is revoked at once. `kt-pilot-start` takes
  the run id alone, refuses a phrase given any other way (an argument, a pipe, a script) and reads it with echo off.
  A phrase that reached a command line or a file: `sudo kt-exec-run disarm` voids it; run a new preview.
* **The pilot's money must be on the market's own exchange shard.** Kalshi pays an API order from that shard and from no
  other, and a Bitcoin market need not be on the one that paid Stage B. The preview says which shard it is
  (`exchange_shard`) and refuses unless the exchange takes orders there now and it holds the whole $5.00; the sender looks
  at both once more before it arms. Moving money between shards is yours alone, on Kalshi's website (the account's
  exchange indexes page), and can take a while to show.
* **The market must be listed and not yet open.** The rule acts only on a market it saw from its open. Preview and
  run within five minutes, before the open. Whether Kalshi lists a market ahead of its open, and by how much, is
  what the observe run measures (`first_listed_s` in `kt shadow report --markets`); if it does not, this flow
  cannot work as it is and nothing will be sent.
* **Armed at the last moment, single use.** The write permit is made when the strategy process and the spot record
  are in place and the sources are about to be attached. It lives in the process. However the process ends
  (market reported, cap, fault, STOP switch, `kt disarm`, a signal, a closed SSH session, a crash) the pilot is
  stopped for good; `kt recover` at every service start stops a pilot whose process died. `state/pilot.db` is
  never used for a second pilot, and its own record beside it (`pilot-run.record`: the run, written at the arm, and
  each order, written before its reservation) refuses every later preview and arm even if the ledger is deleted or
  restored alone from an earlier copy. Never delete or edit that record; a restore of the whole folder defeats it,
  and Kalshi's order history and your off-machine record then decide (docs/EXECUTION_KEY.md section 10).
* **The process keeps reading after the pilot stops**, until the market's result is listed (or fifteen minutes
  after its close), so that it can reconcile and write the three-ledger report. The STOP switch, `kt disarm` and
  a signal end it at once; settlement is then read later, read-only.
* **Orders are sent one at a time from the thread that decides seconds** (each: six reads by the data key, the
  order, and at least two reads after it; the market's first order two more, the key list and the execution key's
  own read). A second decided while an order is in flight is late, the rule's 300 ms safeguard blocks its signal,
  and the block is recorded. That is an execution effect of this pilot; the report shows it against the frozen and
  paper ledgers.
* The sender is a systemd unit: a dropped SSH session does not end it once started (`sudo kt-emergency-stop` or a
  STOP switch does). A session dropped at the phrase prompt arms nothing; the preview's five minutes still run out.
* **Two keys** (`docs/EXECUTION_KEY.md` §9). `pilot preview` and `pilot run` load both. The data key reads
  everything: the market data, the account, the key list, the reconciliation and the settlement. The execution key
  signs its own balance read at the preview, at the arm and before the market's first order, and the orders, and
  nothing else. Both Stage A records must be passing, of these keys, within 24 hours, and still within 24 hours at
  the market's close: run them shortly before the preview. A Stage A record of other keys after the preview means
  a new preview. Any 401 or 403 to either key during the run, a newer record of other keys, or one that has grown
  stale ends the pilot for good. Never run `prod read-check` while the pilot runs: it is not needed, and it spends
  requests.
* **A pilot that ended unresolved** (its report says `NOT RECONCILED`, or its process died). The order's reservation
  stays charged against both caps, the ledger stays halted and the run can never be started again. That is the safe
  state. "Recovering a pilot that ended unresolved" below settles the record from the exchange's own.

### Recovering a pilot that ended unresolved

Two steps, both read-only at the exchange, both with the data key alone. Neither can send, change or cancel an order,
clear a halt, lift a STOP switch, arm anything or touch Stage B's record. Both work with both STOP switches set; leave
them set.

```
sudo kt-exec-run pilot recover                # 1. inspect: shows what the exchange holds and exactly what would change
sudo kt-exec-run pilot recover --apply --plan <the code step 1 showed> --by "<your name>"      # 2. only if you agree
```

* **Step 1 writes nothing.** For each order it shows the ledger's entry, the exchange's, and each value that would
  change, then the market's totals. Exit 0: every order is final and agrees. Exit 3: something can be applied, or an
  order is still open. Exit 1: records contradict each other; nothing is applied, and the output is worth keeping. Exit 2:
  refused, with the reason. (SQLite may leave `pilot.db-wal` and `pilot.db-shm` beside the ledger. This step changed nothing
  in them, but never delete them: they can hold the ledger's last writes.)
* **Step 2 reads everything again** and applies the plan only if it is still the one shown. It changes the sender's own
  ledger in one transaction and writes one journal line with your name and every value it replaced. A second apply of
  the same plan is refused. If it is interrupted, either all of it was written or none: run step 1 again.
* **When an order becomes final.** Exactly one order at the exchange carries this order's own id, and its account,
  market, side, price and size agree; its record is `executed` or `canceled`; its fills, listed one by one, add up to
  that record's own count; cost and fees fit the reservation. Then the rule of "An order whose outcome is not proven"
  above decides: a whole fill is final; less than that only with the same count from the order's own answer or Kalshi's
  written statement, or with a settlement that leaves no room for more. The time that has passed decides nothing. Until
  then the reservation stays, and the net P&L of its market reads NOT STATED.
* **The market must add up too.** While it is open, its position must be what all its fills make. Once it settled, the
  settlement's payout and the contracts it counts must agree with the fills, and its fees must be no more than theirs
  (rounding aside; smaller ones are noted, and each fill's own fee is what is booked). A contract that lost pays
  nothing, exactly as an order that never filled, so the payout alone would hide it. A settlement with no fill beside it
  means that the lists are behind. In each of these cases the answer is "run it again later", not a zero.
* **"known so far"** before a figure means that an order is still open, or that a record is missing or contradicts
  another. The net P&L then reads NOT STATED, with the reason.
* **An order the exchange does not show** stays `UNKNOWN` with its reservation. What to do then, step by step: "An order
  whose outcome is not proven" above. The one thing that can still close it at nothing filled is the exchange's own word:
  a documented refusal that was its answer, or Kalshi's written statement about that order; or, beside other fills in the
  same market, a settlement that counts and pays exactly those.
* **Ending the halt is a separate decision** and only possible once nothing is unresolved:
  `sudo kt-exec-run clear-halt --db /var/lib/kt-exec/state/pilot.db --by "<your name>"`. It tidies the record. It never
  permits a second run: the initial pilot is over, whatever the recovery shows.
* **What cannot be recovered.** If the exchange's records keep contradicting each other or the ledger, if an order that
  is known to have arrived never appears in the lists, if the ledger is lost, or if you cannot establish what happened to
  an order, nothing here settles it: the reservation stays charged, the outcome stays unknown and never becomes zero,
  and the exchange's own order history and your off-machine record stand. Do not edit or delete the ledger.

What the gates read. These are defaults chosen in the code, kept as PRELIMINARY ENGINEERING SETTINGS on the owner's
instruction of 21 December 2026 (`MAPPING.md`, section 6a): they hold back a preview, they never change the rule or
the registered evaluation, and they are yours to change (`modes/pilot_live.py`):

| Gate | What it reads | Default |
|---|---|---|
| inputs ready, healthy shadow | the paper-phase shadow run's own market reports | its last 8 markets (two hours), eight consecutive quarter-hours by close time (a market not reported, one the 5 pm policy excludes included, breaks the run), no excluded quarter-hour and at most one scheduled quarter-hour between the last of them and the pilot's own market, every look-back of the market's decisions received unbroken by the pilot's own process (BLOCKED today: `FIVE_PM_EXCLUSION.md`, the hand-over), the latest closed within the last hour, each with a result, seen from its open, every second on a healthy feed, eligible seconds, a frozen ledger, no fault, and the hourly ladder read whole in every second that was judged |
| hourly ladder compared | `shadow/ladder.db`: the same 8 markets' ladder reads against the candles the exchange published afterwards | the comparison exists for each of them, no strike handed to the rule lacks a published candle or a published quote, and no quote differs from the published candle (`LADDER_DIFFERENCES_ACCEPTED` = 0, provisional; the counts are in the preview, and the tolerance is yours to set) |
| safety tests | the record `kt safety-check` leaves | passing, for the engine source and test files exactly as they are on disk |
| account reconciled | every ledger of the state folder, then the exchange | none unresolved or halted; the balance readable; the market flat with no resting order |
| the exchange takes orders | the exchange's own status for the market's shard (`GET /exchange/status`; `docs/KALSHI_API_NOTES.md`, "Market status"): a market's `active` can be a copy made before a pause; at the preview, and again when the sender starts | both of its flags are `true` for that shard; a status that cannot be read counts as not open |
| money on the market's exchange shard | the market's own `exchange_index`, then the account's available balance on that shard (`docs/KALSHI_API_NOTES.md`, "Exchange shards"); at the preview, and again when the sender starts | it covers the pilot's whole cap of $5.00; the shard at the arm is the one the preview named |
| Stage A | `kt prod read-check --key data`, then `--key execution` | both passing, of these two keys, for this environment; the data key read-only and unlocked, the execution key exactly read and write::trade with the integer lock 0, proven with this data key; the identity pinned; within 24 hours, and still within 24 hours at the market's close. Then the exchange's key list and the execution key's own read must agree with both records, at the preview, the arm and the first order |
| Stage B | the check ledger | a reconciled real fill on record |
| fee rule | the configured schedule and the exchange's own fee model for the market | a `verified` KXBTC15M row whose multiplier equals what the exchange reports; membership confirmed |

### Rehearsal (offline, mock exchange, synthetic input)

```
kt --config $CFG pilot rehearse               # Strategy A itself (needs the imported, approved handoff)
kt --config $CFG pilot rehearse --stand-in    # a scripted stand-in: no handoff needed; NOT Strategy A
kt --config $CFG pilot rehearse --stand-in --through-runner   # the LIVE run's own path, stand-in and mock exchange
```

`--through-runner` plays the pilot as its process makes it: the listing, the subscriptions, one strategy process
for the series, the armed session for one market only, the report when the listing gives the result. It uses the
scripted stand-in and made-up messages, so it shows that the parts are connected and that nothing rolls to the
next market; it is not Strategy A. Expected: 6 orders sent to the MOCK exchange, the second market given no
pilot, `STATUS: RECONCILED`.

The rehearsal runs the whole path on one market of the handoff's synthetic scenario: raw messages,
the strategy in its isolated process, the execution safeguards, the order engine with the pilot's
caps, the in-process MOCK exchange, settlement, reconciliation and the three-ledger report. It
cannot be pointed at a real exchange or at a crypto ticker, and its results say nothing about any
market. Expected with the real strategy: 192 orders decided by the rule, 8 sent before the $5 cap
ends the pilot, `STATUS: RECONCILED`, and the paper pilot identical to the mock on the same orders.

### What stops a pilot (each one recorded; none of them alters a signal)

| Event | What happens |
|---|---|
| a cap would be exceeded, expiry, market close | the pilot ends; expected |
| restart of the process | the pilot ends for good; budgets do not reset; the frozen ledger of that market is reported as unavailable, not rebuilt from part of a stream |
| a lost Kalshi message (a break in its numbering) | every book of that connection is forgotten at once, and fresh snapshots of every open, permitted market are asked for on the same connection; the feed is unhealthy until they have all come. If they have not come within 10 s, if the request is refused, or after 3 requests on one connection, the connection is replaced and the next one's snapshots are awaited. The pilot ends on the break, and a recovery never restarts it |
| any stream silent for 5 s (Kalshi, Coinbase, Kraken, Bitstamp) | a fault even when no signal is due; the pilot ends. This is **stricter than the frozen rule**, which would go on with two fresh venues: an execution safeguard, owner-adjustable (`live.PILOT_SILENCE_MS`) |
| the index channel silent for 5 s while Kalshi's books still arrive | the same fault, on its own clock (`kalshi_index`). A key without access to the index gets an error message or simply no values: both end the run. Research would only skip those seconds |
| an error message from the exchange on a market-data connection | an error answering no command of the engine: feed unhealthy for as long as that connection is the current one; the pilot ends. A refused addition of several markets is asked again market by market; a market refused on its own keeps the feed unhealthy while it is wanted (`isolated_refusals` and `faults` in the run's report). The message's code and text are in the run's report (`errors`) |
| options input older than 10 minutes | every signal blocked; the pilot ends. There is no fallback to the realized-variance value |
| clock drift beyond the monitor's limit | the pilot ends |
| a decision made more than 300 ms after its second | that signal is blocked and recorded; **not** a fault |
| the hourly ladder was not read whole at the minute's end (a strike of the rule's ten had no known book: no connection, no snapshot yet, not among the strikes held) | the signals decided on that minute's read are blocked and recorded; **not** a fault. The rule's own numbers are not touched |
| the rule's ten held a strike that had opened within the minute read | the same: blocked and recorded, **not** a fault (the first-minute convention, `MAPPING.md` 4b) |
| rate limit, exchange pause, outage, unreadable account, foreign activity in the market, lost storage | the engine halts durably and the pilot ends |
| the market does not read `active` just before an order: `initialized` in the first seconds after the open included | the engine halts and the pilot ends; nothing was sent. Kalshi's answer can be some seconds old, and a late open looks the same (`KALSHI_API_NOTES.md`, "Market status") |
| the market reads `active` but was just paused or closed early | one order may leave. By Kalshi's documentation it is refused (409); it stays `UNKNOWN` with its money reserved, the engine halts and nothing is sent again |
| ambiguous send | the order stays `UNKNOWN` with its money reserved; never resent; only what proves its outcome ends it, by your own step ("An order whose outcome is not proven") |
| partial fill | booked at its actual cost; the rest is never chased |
| the strategy process dies, hangs or answers nonsense | a fault; no decision follows |
| a source gives up reconnecting, or is refused | feed unhealthy until the process is restarted by you; the pilot ends. A source gives up after 30 attempts in a row without a connection that lasted 60 seconds (waits of 2 s doubling to 30 s, each ×0.7 to 1.3: about 13 minutes). A refusal is never asked again: a sealed window, a blocked host, an ended authorization, a bad key, a rate limit |
| the server's clock is stepped more than 250 ms | feed unhealthy; the pilot ends. Decisions live on a timeline fixed when the run began, and a restart takes a new one |
| the engine itself falls behind | every missed second is still decided, in order, and anything decided more than 300 ms late is blocked and recorded |

**The first seconds of an outage.** The frozen rule drops seconds inside a long hole in the record only
with hindsight, when the stream resumes. Live, the rule can still decide in the first seconds after a
stream goes quiet, until the 5-second silence fault ends the pilot: on the synthetic hole records that was
up to six one-contract orders (`MAPPING.md`, section 5). They are inside the caps like any other order.

**Connections.** Each source has its own thread that connects, reads and reconnects; one other thread hands
every message to the strategy in the order of its receipt stamp and decides each second 10 ms after it
ends. The run's report counts the reconnections, the messages handed over too late for their second
(`late_handoffs`, with the worst delay) and the seconds decided late. A connection that ends after more than
60 seconds is replaced at once, and that alone is not a fault: the strategy is told of the new connection and
waits for its snapshot, as research's record did. (The research collector's code notes that the venues dropped
settled connections about ten times a day each in early December.) It becomes a fault only if the stream is
not back within the 5 seconds above.

A connection is closed and replaced when it carries no market data for the research collector's limit: 15 s
for Coinbase, 20 s for Kraken, 30 s for Bitstamp, 20 s for Kalshi's 15-minute connection (the hourly ladder's
has none: a quiet book sends nothing, and its freshness is measured at each minute's end). Only market data
counts: a ping, a pong, a heartbeat or an answer to a command never keeps a connection open, so the run's
`keepalive` report can show many pings on a connection that is closed for silence. The engine sends a protocol
ping every 20 s and closes a connection whose pong has not come within 20 s; it sends Kraken's and Bitstamp's own
keep-alive messages every 30 s; and it replaces a Bitstamp connection at once when Bitstamp asks for that
(`bts:request_reconnect`). A connection is also given up after 30 seconds without a byte. The 5-second silence
faults above act long before any of these. This part is tested on scripted connections only; it has never been
connected to a host.

## Fault reference

| Symptom | Meaning | What to do |
|---|---|---|
| intent `UNKNOWN` | outcome of a send is ambiguous | never resend; budget stays reserved. Look with `prodcheck recover` (Stage B) or `sudo kt-exec-run pilot recover` (the pilot); both change nothing by themselves. The whole path: "An order whose outcome is not proven" |
| intent `ACKED`, halted | accepted, and the exchange's records do not yet show a final state that agrees with the order's own answer | the same |
| `external_activity_or_drift` | exchange position differs from ledger, or a foreign resting order; or, with the detail `cannot read account state`, the account's position or its resting orders in that market could not be read at the engine's last look (an error status, a 404, a page that is not the documented one). Nothing was put on record, reserved or sent | investigate manually; this engine never cancels anything. The record is halted: once you have looked, `kt clear-halt` is yours alone. For Stage B the one attempt is not spent by it, and a new preview is needed |
| `REFUSED ... could not be read from the exchange` (Stage B's review, preview or execute) | what the account already holds or has resting in the market could not be read: an error status, a 404, a page without its list or its cursor, a record that cannot be read. That is never taken for "nothing" | nothing was stored, put on record, reserved or sent, and the one attempt is not used. Run the command again later; if it repeats, stop and keep the message (it names the read and the status). After an execute refused like this the command says "The approval you typed was not used": it expires five minutes after its preview, or `prodcheck off` revokes it. The order engine makes the same reads once more at its own last look, after the approval is used, and one that fails only there ends with other words: "No order was sent (`external_activity_or_drift`: cannot read account state …)" and a halted record (the row above), or, for whose account it is, `REFUSED/ERROR` with the exchange's own error and "The approval you typed is used up". The one attempt is unused then too, and a new preview is needed |
| `REFUSED ... the exchange shard this market trades on could not be told` (Stage B's review, preview or execute) | Kalshi keeps money per exchange shard, and an order sent through the API is paid only from its market's shard. The market's shard is its `exchange_index`; the refusal shows what the market, its event and its series each showed (absent, a number, or not a whole number). Nothing is guessed | nothing was stored, put on record, reserved or sent, and the one attempt is not used. This is the first thing to send back for a code change if it ever shows on the real exchange: the documentation says the field is there (`docs/KALSHI_API_NOTES.md`, "Exchange shards") |
| `REFUSED ... available balance on exchange shard N ... could not be read` | the data key's read of that shard's balance did not answer with a balance (an error status, a 404, an answer without `balance_dollars`), or the answer's own list of every shard (`balance_breakdown`), which has to confirm it, is missing, cannot be read or has no row for the shard | the same: nothing stored, the attempt not used. Run the review again; if it repeats, keep the message (it names the status or what was missing) and send it back: the exchange answers otherwise than documented |
| `REFUSED ... the balance limit of one request a second was in the way`, or `execution key refused: the exchange answered the execution key's own read with its rate limit (HTTP 429)` (Stage A, Stage B's review, preview or execute) | the exchange refused a balance request because another one of this account came inside the same second. The commands of this machine space their own balance requests (1.25 seconds from the answer to the one before), so this points to something else asking with this account's keys at that moment, or to two commands started at once | nothing was put on record, reserved or sent, and the one attempt is not used; an approval already shown stays as it was until it expires. It says nothing about the key or the money. Wait a few seconds and run the same command again. A read check (Stage A) has to be run again in any case: one that met the limit is stored as failed in place of the one that had passed, and until it has passed again Stage B's preview and execute refuse where it was the execution key's ("Stage A … of the execution key has not passed"), a review where it was either key's. If it repeats, find what else is asking this account's balance before going on |
| `REFUSED ... the file that keeps this machine's limit of one balance request a second (…/balance.stamp) cannot be used` (Stage A, Stage B's review, preview or execute) | a file of this machine, beside the ledger, could not be opened, read or written: it is not a file any more, its folder takes no more, or it does not hold text. The balance was not asked | nothing was sent, and the one attempt is not used. It says nothing against a key: do not replace one. Look at the disk first (`df -h`) and at the file (`sudo ls -l` on the path shown); it holds no record of anything, only when the balance was last asked. Then run the same command again; a read check (Stage A) in any case, for the reason in the row above |
| `execution key refused: the execution key's own read got no answer`, or `… was answered, but not with a balance` (Stage A, Stage B's review, preview or execute) | the connection ended without an answer, or the exchange answered with an error of its own (HTTP 500, 503 during a pause) or with something that is no balance. None of it speaks against the key. An answer that does (HTTP 401, 403 or 404) has other words: `own read failed … it may have been deleted, its private half may not match, or the exchange refuses it` | nothing was sent, and the one attempt is not used. Do not replace a key. Run the same command again later; a read check (Stage A) in any case, for the reason two rows above |
| `REFUSED ... available balance on exchange shard N ... does not cover this order's maximum total cost of $X` | the account's money on the market's shard, by the balance asked for that shard or by the shard's row in the exchange's list of every shard, is less than the order's cost at its limit plus the fee reserve, whatever the account holds on other shards. The exchange would refuse the order, and that refusal would spend Stage B's one attempt | the same: nothing stored, the attempt not used. On Kalshi's website, open the account's exchange indexes page, see what shard N holds and move money there; then run the review again. Money that was moved or paid in a moment ago can take a while to show in both. This engine never moves money, and no amount is printed |
| `REFUSED ... the exchange's own status does not show that shard N ... takes orders now` (Stage B's review, preview or execute) | Kalshi's own status (`GET /exchange/status`) shows trading paused on the market's exchange shard, or the exchange not active. The market's own answer can still say `active`: it is a copy that lags. Trading is paused every Thursday from 3:00 to 5:00 AM New York time, and at other times without notice. For a shard other than 0 it can also mean that Kalshi could not read that shard's status just then | nothing was stored, put on record, reserved or sent, and the one attempt is not used. Look at Kalshi's website, and run the same command again when trading is open. Before 31T nothing asked this, and an order sent in a pause was refused by the exchange with the one attempt spent |
| `REFUSED ... whether the exchange takes orders on shard N ... could not be read`, or `… could not be told from the exchange's own status` | the same read was not answered with a readable status: an error (HTTP 500, 503, 504, 429), or an answer without the two flags for this shard. It says nothing about a pause, and it is not taken for "open" | the same: nothing stored, the attempt not used. Run the command again; if it repeats while Kalshi's website shows trading open, keep the message and send it back: the exchange answers otherwise than documented |
| `REFUSED ... close time` (Stage B's review, preview or execute: it could not be read, has passed, or comes within a minute) | the market's `close_time`, held against this machine's clock. A market that closed can still read `active` for a few seconds | the same. Choose a market that closes later; check the machine's clock (`timedatectl`) if the market is plainly open |
| `PilotBlocked: exchange shard: …` (the pilot's preview, or the sender's start) | the same checks for the BTC pilot, with the same causes as the rows above: the market's shard not told, the exchange taking no orders there or not saying so, its balance not read, or less there than the pilot's whole cap of $5. Or this preview names another shard than the market now shows, or none (it was made by an older build) | nothing was armed, reserved or sent. At the sender's start the approval is not used: with the money on the shard and the exchange open the same one can be used until it expires. After the hand-over, and for a changed shard, a new preview is needed |
| `THE EXCHANGE REFUSED THIS ORDER: HTTP 400 (code: message)` (Stage B's execute), or an intent `REJECTED` whose detail holds a code | the exchange answered the order with a refusal. Its status, its own code and its words are shown, kept in the order's detail, and the answer as it came is kept in `order-answers.jsonl` ("What the exchange answered to an order" above) | nothing was bought. For Stage B the order was on record by then, so the one attempt is spent and no second attempt is authorized. The code says why: `insufficient_balance` or `insufficient_shard_balance` (the market's exchange shard does not hold the money; `KALSHI_API_NOTES.md`, "Exchange shards"), `market_inactive`, `trading_is_paused`, `exchange_is_paused`, `TRADING_BLOCKED` ("Contact support."), a scope or location code. Read it again later, read-only: `prodcheck recover` |
| `cap` | reservation would exceed an immutable cap | expected end of a pilot; budgets never reset |
| `fee_schedule_missing` | no `[[fees]]` row for that series | add one after re-checking the schedule |
| `StorageLost` | ledger unavailable | process refuses all orders; restore storage, restart, reconcile |
| `SingleWriterError` | another process holds the ledger | only one writer per ledger |
| `ModelNotAvailable: ... network` | the frozen code would have started with a network | on the server use `sudo kt-offline <command>`; elsewhere run where `unshare -n` works |
| `WorkerFault` / `fault: ...` on a decision | the strategy process died, hung or was refused | no decision is made; restart is recovery; check `sudo kt-server-check` (strategy sandbox) |
| `the state folder ... is missing` | the server's storage is not there | nothing is created in its place; restore the disk or snapshot, then reconcile before arming |
| service restarts every 10 s | it fails at start (journal: `journalctl -u kt -n 50`) | each start is a recovery; fix the cause shown, usually the configuration file |
