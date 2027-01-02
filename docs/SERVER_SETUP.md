# Server set-up from an iPad (owner steps)

This is the exact sequence for the machine described in `HOSTING.md`: one AWS Lightsail instance that **you**
create and pay for. Everything after the instance exists is copy-and-paste into the browser terminal. Nothing
here was done for you: no account, no instance, no key, no contact with Kalshi.

What the finished server is:

* four users that cannot log in and have no `sudo`: `kt` runs the engine, `kt-deploy` owns the code and the
  read-only GitHub key, `kt-strategy` runs the frozen strategy code with no network and no sight of the key, and
  `kt-watch` is for the independent watcher, which stays off until you turn it on (`RUNBOOK.md`, "The watcher");
* a service that **starts disarmed every time** (boot, crash, hang, update), with the STOP switch set on a new
  server and production switched off in the configuration;
* no credentials until you install them yourself, on the server, with one command.

What it costs: the instance, about $13–27 a month (`HOSTING.md`). Steps 1–2 are the only ones that cost money.

**How far this was tested.** The set-up script was run for real in the build session's own container (same
Ubuntu release), with the system services replaced by recorders: users, folders, permissions, the hash-locked
installs, the import, the complete parity run and the pilot rehearsal as the server's users all worked there.
It has **not** run on an AWS instance, under a running systemd, behind `ufw`, or against GitHub with a real
deploy key. The last command of step 5 (`kt-server-check`) is what verifies those on your machine. See the
table at the end.

**Pasting on an iPad.** Copy one grey block at a time, whole. In the terminal, touch and hold, then choose
**Paste** (if no Paste appears, look for a clipboard button at the edge of the terminal window; AWS's own help
page could not be opened from the build session, so that detail is unchecked). Then wait until the prompt, a
line ending in `$`, is back before pasting the next block. No step needs a Control key or a text editor.
Pasting a block a second time is harmless everywhere in steps 2 to 5. If the last lines of a block did not run (in some
terminals `sudo` swallows the line after its own), paste those lines again.

## Which commit the server runs

The server installs **one exact commit** and stays on it until you move it yourself:

```
e04a5ee5a217a1e0220d492ef924a13e8bcd6dc8
```

It is commit `3099bf0` (the engine, the strategy wrapper and the configuration that passed the offline
end-to-end runs) with two additions and nothing else: this guide, and two corrections to the set-up scripts
that were found by running them on a real `systemd` (the server check's clock line, and waiting for a busy
package system). No file of the engine, the strategy code or the configuration differs between the two. The
whole offline test suite passed on it: 420 tests in the build session, with the private handoff; 407 passed and 13 skipped on
GitHub (run #16), where the handoff is never present. Its set-up script, its units and its commands were then run on a
throwaway machine with a real `systemd` (the table at the end of this guide says exactly what was and was not
run there).

Development continues in later commits of the same branch. The server never follows the branch on its own: it
moves only when you run `sudo kt-update` with a commit id (step 6), and an id is named for deployment only
after it has passed the same checks.

**If you already installed an earlier id** (these steps were first given with `3099bf0...`): nothing is wrong
with that server. Paste the third block of step 6 once. It takes a minute or two, replaces one file
(`/usr/local/sbin/kt-server-check`) and leaves the service disarmed, exactly as it was.

Why a commit id and not a tag or a second branch: the build session is allowed to push to one branch only, and
GitHub refused its tag. A commit id is also the stricter pin: a tag can be moved, a commit id cannot. If you
would like a name for it, add a tag or a release for that commit on GitHub yourself; nothing here needs one.

---

## 1. Create the machine (costs money)

1. Safari → `aws.amazon.com` → create an account used for nothing else. Turn on MFA for the root user. In
   Billing, set an alert at $30.
2. Safari → `lightsail.aws.amazon.com` → **Create instance**. Region **Ohio (us-east-2)**; platform **Linux**;
   blueprint **OS only → Ubuntu 24.04 LTS**; the **2 GB memory / 2 vCPU / 60 GB** plan (note the price shown);
   name it `kt-prod`; enable **automatic snapshots**. Create.
3. On the instance's **Networking** tab: create a **static IP** and attach it. Under **IPv4 firewall** delete
   the HTTP (80) rule and keep SSH (22) with "Allow Lightsail browser SSH" ticked. If the IPv6 firewall lists
   rules, make them the same.

**If the instance already exists**, check point 3 and the snapshots before going on: a static IP attached, no
HTTP (80) rule, SSH (22) kept, automatic snapshots on (the instance's **Snapshots** tab).

## 2. Open the terminal

On the instance's **Connect** tab choose **Connect using SSH**. A terminal opens in Safari, logged in as
`ubuntu`. Everything below is pasted there.

A first paste, to see that pasting works and that this is the machine the guide expects. It changes nothing:

```sh
grep PRETTY_NAME /etc/os-release
uname -m
free -m
df -h /
```

Expect a line with `Ubuntu 24.04` (a third number and `LTS` follow); then `x86_64`; then a line beginning
`Mem:` whose first number is near 1900; then a line ending in `/` with more than 50G available. If the first
two differ, stop and say so: the set-up script refuses any other system.

## 3. Make the server's read-only key

This block makes sure `git` is installed, creates a user named `kt-deploy` that cannot log in, makes a key
pair for it and prints the public half:

```sh
sudo apt-get update -q && sudo env DEBIAN_FRONTEND=noninteractive apt-get install -y -q git openssh-client
sudo useradd --system --user-group --home-dir /var/lib/kt-deploy --no-create-home --shell /usr/sbin/nologin kt-deploy
sudo install -d -o kt-deploy -g kt-deploy -m 700 /var/lib/kt-deploy /var/lib/kt-deploy/.ssh
sudo test -e /var/lib/kt-deploy/.ssh/id_ed25519 || sudo -u kt-deploy -H ssh-keygen -q -t ed25519 -N "" -C "kalshi-trading server, read-only" -f /var/lib/kt-deploy/.ssh/id_ed25519
echo; echo "===== copy the next line (it starts with ssh-ed25519) ====="; sudo cat /var/lib/kt-deploy/.ssh/id_ed25519.pub
```

What you should see: some lines from `apt-get`, then the `=====` line, then **one long line** that begins
`ssh-ed25519 AAAA` and ends `kalshi-trading server, read-only`. Copy that whole line.

* The private half of this key never leaves the server. The line it prints is the public half; it is not a
  secret.
* `useradd: user 'kt-deploy' already exists` means only that the block ran before. The block prints the same
  key again.
* A line with `Could not get lock` means the server is busy installing its own updates. Wait two minutes and
  paste the block again.

## 4. Give that key read access to the repository

1. In Safari open `github.com/mnevins15/kalshi-trading` and sign in.
2. Open the repository's own **Settings** tab (not your account's settings) → **Deploy keys** → **Add deploy
   key**.
3. Title: `kt-prod server`. Key: paste the line. **Leave "Allow write access" unticked.** **Add key.** GitHub
   may ask for your password or passkey.

(If the Settings tab is missing, switch Safari to the desktop site. The menu names are from memory; GitHub's
own help page is "Managing deploy keys".)

## 5. Fetch the code and run the set-up

This block pins GitHub's server key, fetches the repository with the read-only key, switches to the
deployment commit and runs the set-up script. Paste it whole. Its last line takes several minutes and prints
a great deal; leave the tab open and in front until the prompt is back.

```sh
KT_COMMIT=e04a5ee5a217a1e0220d492ef924a13e8bcd6dc8
echo "github.com ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIOMqqnkVzrm0SdG6UOoqKLsabgH5C9okWi0dh2l9GKJl" | sudo -u kt-deploy -H tee /var/lib/kt-deploy/.ssh/known_hosts > /dev/null
sudo -u kt-deploy -H ssh-keygen -lf /var/lib/kt-deploy/.ssh/known_hosts
sudo install -d -o kt-deploy -g kt-deploy -m 755 /opt/kalshi-trading
sudo -u kt-deploy -H env GIT_SSH_COMMAND="ssh -o BatchMode=yes -o StrictHostKeyChecking=yes" git clone --branch claude/loving-mccarthy-f251ue git@github.com:mnevins15/kalshi-trading.git /opt/kalshi-trading
sudo -u kt-deploy -H git -C /opt/kalshi-trading -c advice.detachedHead=false checkout --quiet --detach "$KT_COMMIT"
sudo -u kt-deploy -H git -C /opt/kalshi-trading log -1 --format="installing commit %H"
sudo bash /opt/kalshi-trading/deploy/bootstrap.sh
```

The branch named in the fifth line is only where the commit is fetched from. What is installed is the commit
of the first line, and the line `installing commit ...` shows it before the script starts.

**Check one thing by eye.** The third line prints the fingerprint of GitHub's server key that this server will
insist on:

```
256 SHA256:+DiY3wvvV6TuJJhbpZisF/zLDA0zPMSvHdkr4UvCOqU github.com (ED25519)
```

Compare it with the Ed25519 line on GitHub's help page "GitHub's SSH key fingerprints". The build session
could not open that page itself; a web search on 2026-12-21 returned the same key and the same fingerprint
from GitHub's documentation and blog. If the value were wrong the clone would simply fail (the server refuses
any other key); it cannot make the server trust a wrong host.

The script ends with a list of checks. On a new server, expect:

* `SKIP no API key installed yet` and `SKIP no approved model on this server yet`;
* possibly `WARN no heartbeat in the journal yet` (run `sudo kt-server-check` again after a minute);
* `WARN shadow run (read-only) is not running`: correct, nothing has started one;
* `PASS the deploy key is READ-ONLY`. If this line says the key **can write**, delete the deploy key on GitHub
  and add it again with "Allow write access" unticked;
* every other line `PASS`, among them `STOP switch is set`, then `ALL CHECKS PASSED`, then the check's own
  result line `kt-server-check: RESULT=pass FAILED=0 LAYOUT=original` and, last of all, the set-up's
  `kt-bootstrap: RESULT=healthy EXIT=0 FAILED_CHECKS=0 LAYOUT=original` (commits from Prompt 21 on; older ones
  print neither). After the execution key's migration (`kt-exec-migrate`) the layout is `migrated`.

If something else happens:

* `Permission denied (publickey)` at the clone: the key of step 4 was not saved. Repeat steps 3 and 4 (step 3
  prints the same key again), then paste this block again.
* `Host key verification failed`: stop and say so. Do not work around it.
* `failed to open file `/home/ubuntu/uv.toml`: Permission denied (os error 13)`: the set-up was started from
  your home folder, which the deploy user may not read. Fixed in the set-up script since the commit after
  62f43d5 (it now moves to `/` first, and `uv` reads no configuration file). With an older commit, type `cd /`
  and paste the last line of the block again.
* `destination path '/opt/kalshi-trading' already exists`: only means the block ran before. Harmless.
* `the package system is busy or could not be reached; trying again in 20 s`: the server is installing its
  own updates. The script waits by itself, for up to four minutes. If it then gives up, nothing is half-done:
  wait a few minutes and paste only the last line of the block again.
* `FAIL clock is NOT following any time server yet`: the time service needs a minute after its first start.
  Wait two minutes and paste `sudo kt-server-check`. If it still fails, copy the list of checks into the
  conversation with the build session.
* The terminal closes or freezes while the script runs: open it again (step 2) and paste only the last line
  of the block. The script looks first and changes only what is still missing.
* Any `FAIL` line: copy the whole list of checks into the conversation with the build session. It contains no
  secret.

The server now runs the engine service, disarmed, doing nothing: this build's service reads no feed and sends
no order.

## 6. Everyday commands

**Look.** This block changes nothing and is safe to paste at any time:

```sh
kt status
sudo kt-server-check
journalctl -u kt -n 20 --no-pager
```

`kt status` shows the switches, halts, gates and what is armed (nothing). `sudo kt-server-check` is the
read-only check of the whole server. The last line prints the service's latest lines: one heartbeat every 30
seconds.

**Stop everything.** Not part of the set-up: it is here for the day you need it. It sets the STOP switch,
stops the service and a shadow run, and revokes every authorization (more below):

```sh
sudo kt-emergency-stop
```

**Move the server to another commit.** Only to a commit id named for deployment. The id below is the one this
guide installs: on a server installed from this guide the command changes nothing, and on a server installed
with an earlier id it moves it to this one. Either way the service comes back disarmed:

```sh
sudo kt-update e04a5ee5a217a1e0220d492ef924a13e8bcd6dc8
```

**How an update or a set-up ended** (commits from Prompt 21 on). The last line says it, for you and for a machine;
the exit status is the same number:

| last line | exit | what it means |
|---|---|---|
| `kt-bootstrap: RESULT=healthy EXIT=0 FAILED_CHECKS=0 LAYOUT=...` | 0 | set up, and the final `kt-server-check` passed |
| `kt-bootstrap: RESULT=unhealthy EXIT=4 FAILED_CHECKS=<n> LAYOUT=...` | 4 | set up, but the final check FAILED (or did not finish: `unknown`). Read every FAIL line; do not go on |
| `kt-bootstrap: RESULT=incomplete EXIT=5 STEP=<step>` | 5 | the set-up stopped part-way: the machine may be partly changed. Look (`sudo kt-server-check`), fix the cause, run the set-up again |
| `kt-bootstrap: RESULT=refused EXIT=1` | 1 | the set-up changed nothing (it may still follow an update that had stopped the services) |
| `kt-update: RESULT=refused EXIT=<1-3> (nothing was changed)` | 1-3 | the update refused before changing anything |
| `kt-update: RESULT=incomplete EXIT=5` | 5 | the update stopped the services and then failed: look, then run the set-up again |

Nothing is retried, rolled back or loosened because of a failure; the STOP switch and the disarmed state stay as
they were. An updater installed by an older commit prints no `kt-update:` line of its own, and before Prompt 21
the set-up ignored its own final check (it ended 0 even when the check said FAIL). So after any update, run the
check yourself and read its last line and its exit status (0 only when every check passed):

```sh
sudo kt-server-check
echo "exit: $?"
```

`kt` runs the engine's command line as the engine's user with the server's configuration. Commands that run
the frozen strategy code are refused there and go through `sudo kt-offline` (step 9), which has no network.

**Emergency stop.** `sudo kt-emergency-stop` sets the STOP switch first (every engine checks it before every
order), then stops the processes (a read-only shadow run among them, step 10), then revokes every
authorization in the ledgers and ends the shadow run on record. It sells nothing and
cancels nothing: every order the engine sends is immediate-or-cancel, so nothing rests on the exchange, and
positions already held stay until settlement. If the terminal itself is unreachable, **Stop** the instance in
the Lightsail console; after any start it is disarmed. Coming back is deliberate:
`sudo systemctl start kt-strategy.socket kt.service`, then `kt resume --confirm REMOVE-STOP`, and a new
authorization for whatever you want to run.

**Restarts.** A crash, a hang (no heartbeat for two minutes), a reboot or an update all end the same way:
the service starts again and its first act is recovery: every outstanding authorization revoked, an armed
pilot stopped for good, a shadow run ended unless its own authorization lets it resume (step 10), nothing
resent, STOP switch left as it was. Budgets never reset. If recovery cannot read or disarm a file of the
state folder, the service does not report itself started: it sets the STOP switch, says which file in the
journal, and tries again every ten seconds. `kt status` names such a file under `unreadable`.

**Snapshots.** Restoring an old snapshot gives the engine an old ledger: orders sent after the snapshot are
not in it, and money it shows as unspent may be spent. Never arm anything on a restored machine until the
ledger's own report (`kt reconcile --db /var/lib/kt/state/prodcheck.db`, and the same for any other ledger
that `kt status` lists) matches the orders, fills and positions the Kalshi app shows. The engine halts on
activity it has no record of, but do not rely on that alone. It has also forgotten what you revoked or ended
since, and every closed interval of the BTC permissions that you named since. So run `kt disarm` before you give
a permission again (a run that you had stopped could go on under it), and name those intervals again in the first
one that you give (`RUNBOOK.md`, "Permissions").

---

## 7. Stage A on the server: read-only connection (later; moves no money)

1. Safari → `kalshi.com` → account settings → **API Keys** → create a key with **read** access only. Kalshi
   shows the private key once. Copy the Key ID and the private key (one at a time).
2. Install it on the server. The private key is pasted into this command and nowhere else:

   ```sh
   sudo kt-set-key
   ```

   It asks for the Key ID, then for the private key block. Nothing you paste is shown. It prints only the
   key's public fingerprint. Afterwards copy any other word to clear the clipboard.
3. Switch the read-only stage on and run it on one open, non-crypto market you would not mind holding:

   ```sh
   sudo sed -i 's/^read_enabled = false/read_enabled = true /' /etc/kt/local.toml
   kt prod read-check --ticker PUT-THE-TICKER-HERE
   ```

   Check that the balance and the market are yours. The output contains no key; you can paste it into a
   session for review. This is the first contact with Kalshi from anything in this repository.

## 8. Stage B on the server: one real order (later; `execute` moves money)

On a server migrated to the isolated sender (docs/EXECUTION_KEY.md section 9), Stage B's commands run through the
sender's wrapper, `kt-exec-run`, which the migration installs (not the set-up in this guide). There, with Stage B still
switched off and both STOP switches set, the terms can be seen without storing any approval: the review command in
docs/EXECUTION_KEY.md section 10 (REVIEW ONLY). After the migration each Stage B command below runs through that
wrapper with sudo, with the same words after it in place of `kt`.

1. Read that market's series on `kalshi.com/fee-schedule`. Edit the four values below in Notes first, then
   paste the block. Nothing is assumed for any series.

   ```sh
   sudo tee -a /etc/kt/local.toml > /dev/null <<'EOF'

   [[fees]]
   series = "PUT-THE-SERIES-HERE"
   taker_rate = "0.07"
   multiplier = "1"
   source = "kalshi.com/fee-schedule"
   as_of = "YYYY-MM-DD"
   verified = true
   EOF
   sudo sed -i 's/^membership_confirmed = false/membership_confirmed = true /; s/^version = "unset"/version = "owner-checked"/' /etc/kt/local.toml
   sudo sed -i '/^\[prodcheck\]/,/^enabled/ s/^enabled = false/enabled = true /' /etc/kt/local.toml
   ```

2. Make the execution key: a second key with exactly `read` and `write::trade`, locked to subaccount 0, kept apart
   from the read-only key, which stays installed (docs/EXECUTION_KEY.md explains this). If the command ends with
   `BLOCKED until you do this on the website`, do those steps first. Then check the key, read-only, with the same
   ticker:

   ```sh
   sudo kt-exec-key register
   kt prod read-check --key execution --ticker PUT-THE-TICKER-HERE
   ```
3. Record Stage B's switch on, with the STOP switch still set, then preview, read-only. Switching on sends
   nothing. Any later edit of `/etc/kt/local.toml` switches Stage B off again and voids every approval (docs/
   EXECUTION_KEY.md, "Stage B's switch, recorded"). The preview shows the terms, the wire price, the maximum cost,
   the fee bound and the possible loss, all under $5:

   ```sh
   kt prodcheck on
   kt prodcheck preview --ticker PUT-THE-TICKER-HERE --side yes --count 1 --limit 0.50
   ```

4. Remove the STOP switch deliberately, then, within five minutes of the preview and only if you agree with
   it, send the one order. **This is the only command in this document that moves money.** It takes no argument:
   it shows the approval's terms and asks for the phrase the preview showed, which is not shown as you type. Type
   it and press Enter, or press Ctrl-C to stop without using anything.

   ```sh
   kt resume --confirm REMOVE-STOP
   kt prodcheck execute
   ```

5. Save the order id. Compare fill, fee and position with the Kalshi app. Then put everything back:

   ```sh
   kt stop
   kt prodcheck off
   sudo sed -i '/^\[prodcheck\]/,/^enabled/ s/^enabled = true /enabled = false/' /etc/kt/local.toml
   ```

   Then delete the execution key at Kalshi and on this server. **Keep this same read-only key until the BTC pilot is over.**
   Kalshi lists the deleted key no more, and then Stage B's proof can be checked with this read-only key and with no other, not
   even with one that you made before (a new one could check it only while the execution key is still on Kalshi's list):

   ```sh
   sudo kt-exec-key revoke
   ```
6. **On the day the market settles**: `kt prodcheck recheck` (after the migration: `sudo kt-exec-run prodcheck recheck`).
   It only reads Kalshi, with the read-only key, and works with both STOP switches set and Stage B off. Its `settlement` line
   must say `kept`, and its last line `VALID`; if not, run it again the same day and save the screen. Kalshi lists a settlement
   for a time it does not state and has no archive of it: without it Stage B's proof cannot be checked later, and the pilot
   stays refused. `kt prodcheck status --order-id PUT-THE-ORDER-ID-HERE` shows the settlement too, and keeps nothing of it.
   **If it says `INVALID`**, run `kt prodcheck review-proof` the same day (after the migration:
   `sudo kt-exec-run prodcheck review-proof`), and send your engineer that day what it prints above the line `REINSTATEMENT
   PHRASE`. That line, if it is there, and the phrase below it are for you alone: never send them. An invalidated proof can be
   reinstated only while Kalshi lists the settlement. If the review shows no phrase that day, run both again the next.

`PRODUCTION_SETUP.md` explains what each stage checks and refuses.

## 9. The private handoff on the server (optional now; needed before shadow)

The strategy is not needed for stages A and B. When you want it on the server:

1. Copy `strategy-a-v1.zip` from the iPad to the server's `ubuntu` user with an SFTP-capable app. This needs
   the app's own SSH key added to the server and port 22 opened to your iPad's address in the Lightsail
   firewall for that moment; no app was tested from the build session. Then:

   ```sh
   sudo install -o kt -g kt -m 600 /home/ubuntu/strategy-a-v1.zip /var/lib/kt/incoming/strategy-a-v1.zip
   sha256sum /home/ubuntu/strategy-a-v1.zip; sudo sha256sum /var/lib/kt/incoming/strategy-a-v1.zip
   ```

   Keep the original: nothing here deletes either copy, and the import only reads the archive. Both lines must
   show the research session's 64-character digest; stop if either differs.

2. Import, read, approve, compare and rehearse, each with **no network** and with the API key hidden. The
   digest is the research session's `EXPECTED_SHA256` line; the archive is not opened unless it matches.

   ```sh
   sudo kt-offline import-model --zip /var/lib/kt/incoming/strategy-a-v1.zip --expected PUT-THE-64-CHARACTER-DIGEST-HERE
   sudo kt-offline model-summary
   ```

   Read the summary. If it is the artifact you approved (same digests), record that approval on this machine,
   in your own words, then run the complete comparison (about five minutes) and the rehearsal:

   ```sh
   sudo kt-offline approve-model --digest PUT-THE-64-CHARACTER-DIGEST-HERE --reviewed-by "YOUR NAME" --statement "YOUR OWN WORDS"
   sudo kt-offline parity
   sudo kt-offline model-check
   kt pilot rehearse
   sudo kt-server-check
   ```

   `parity` must end `RESULT: PASS   BTC PARITY VERIFIED: True`. `model-check` must start `MODEL CHECK: PASS`
   and show the digest you approved on its `approved:` and `model pin:` lines; it reads files only. The rehearsal uses synthetic input and the
   in-process mock exchange only. The server check's "strategy sandbox" line then shows the strategy process
   running as another user with only the loopback interface.

The approval covers infrastructure development, offline replay and paper trading. It does not release the
protected window and does not permit real-money trading of the strategy; those are separate, later records.

## 10. The read-only shadow run on the server (later; under your permission; sends no order)

This is the long-running process that reads the BTC inputs. It cannot send an order: its authorization is not
one the order engine accepts, and it holds the exchange client through a wrapper that only reads. **Nothing in
this step is possible until you give a permission for it on this machine**; a date alone enables nothing.
`RUNBOOK.md` section 4 explains the permissions and the two phases. Only the
**observe** phase can be armed today: it keeps counts about the inputs and fills the spot-minute record, and
keeps no decision, no paper order and no profit and loss.

What must already be true on the server: step 7 (the read-only key is installed and
`read_enabled = true`, because the authorization is bound to that key), and step 9 (the handoff imported,
your approval recorded here, and `parity` ending in `PASS`).

1. Give the run its permission: `blind` if nobody may see its results, `paper` if you may (`RUNBOOK.md` section 4). Both
   want research's written statement named, by its file name and its SHA-256 as research sent them. The end time is UTC and
   ends in a `Z`, for example `2027-01-31T00:00:00Z`. The command shows the exact terms and one line, and you type or
   paste that line back. It starts nothing.

   ```sh
   kt permit give blind --until PUT-THE-END-TIME-HERE --basis "WHY, IN YOUR OWN WORDS" --by "YOUR NAME" --research-file "THE STATEMENT'S FILE NAME" --research-sha256 PUT-THE-64-CHARACTERS-HERE
   kt permit status
   ```

   It ends at that time, when you revoke it, or when the server restarts. If you will fetch the spot history first, do it an
   hour and two minutes after this step (`RUNBOOK.md` section 4, "Permissions").

2. Remove the STOP switch (nothing starts while it exists; removing it arms nothing), and see what the observe
   phase still needs. The last line must begin `SHADOW (observe phase): ready`; if it says `BLOCKED`, the
   lines above it name every blocker.

   ```sh
   kt resume --confirm REMOVE-STOP
   kt shadow check --phase observe --blind
   ```

   Do the key of a blind run first (`RUNBOOK.md`, "Blind observation"). For a run whose results you may see, leave out
   `--blind`, here and in step 3: that run needs the `paper` permission.

3. Preview. Put a UTC end time at most 31 days ahead in place of the placeholder, in the form
   `2027-01-15T00:00`. The preview contacts no host. It reads the key installed on this server, to bind the
   run to that key, and prints exactly what would be authorized: the sources it will read, the one it never
   opens (the options source), the window, where the spot history may begin, and an approval phrase.

   ```sh
   kt shadow preview --phase observe --blind --until PUT-THE-END-TIME-HERE
   ```

   Two optional additions, both shown in the preview before anything is armed: `--resume-after-restart` lets
   this one run go on after its process or the server restarts (without it, any restart ends the run and you
   make a new preview; after a restart of the server you first give the permission again); `--history-from`
   followed by a UTC time makes the run ask for the spot minutes from that time on. By default it asks from the
   moment its permission began, and never for earlier ones.

4. Arm it within five minutes with the run id and the phrase the preview printed, then start the process.

   ```sh
   kt shadow arm --run-id PUT-THE-RUN-ID-HERE --approve "PUT THE PHRASE FROM THE PREVIEW HERE"
   sudo systemctl start kt-shadow.service
   ```

5. Look. All three read files or the journal only.

   ```sh
   kt shadow status
   kt shadow report
   journalctl -u kt-shadow -n 20 --no-pager
   ```

   `kt shadow status` shows the run, the last status the process wrote (rewritten every minute: which
   connections are up, which stream is silent, error replies, numbering breaks) and how much of the
   spot-minute record is on hand. The journal has one line from the moment the run begins and one every
   ten minutes after that. `sudo kt-server-check` shows whether the process is running.

**Stopping it.** `sudo systemctl stop kt-shadow.service` stops the process and leaves the run on record: a
later `sudo systemctl start kt-shadow.service` is a restart, which goes on only if the preview said
`--resume-after-restart`. `kt disarm` ends the run for good and sets the STOP switch. `sudo kt-emergency-stop`
does both and stops everything else. The run also ends by itself when its window is over.

**What is never done for you.** The set-up script installs the unit and neither enables nor starts it.
`sudo kt-update` refuses while a run is on record unless you add `--even-if-armed`; it and `sudo kt-set-key`
stop the unit and do not start it again (a run does not go on across a change of code without a restart,
and never under another key: a changed key needs a new preview). After a reboot
nothing goes on by itself: a restart of the server ends the permission, so a start at boot is refused (it is tried
at all only if you ran `sudo systemctl enable kt-shadow.service`). Before you start the unit again, do the four steps of
"After a restart of the machine" in `RUNBOOK.md` section 4: a run started straight away leaves minutes nobody asks for, and
the rule without a value for a week. A start that is refused (nothing armed, a gate no longer met, a changed key) is not retried;
a fault is retried up to five times in fifteen minutes.

**If a start is refused.** `systemctl` then prints `Job for kt-shadow.service failed`, and `sudo
kt-server-check` shows the shadow run as "not running: its last start was refused or ended with an error".
That is the refusal working, not damage, and nothing was read from any host. The reason is the line beginning
`REFUSED:` in `journalctl -u kt-shadow -n 20 --no-pager`. `sudo systemctl reset-failed kt-shadow.service`
clears the mark; so does the next successful start.

**Unproven until this first run.** No part of the shadow run has met a real host from the build session: the
connections, the subscription commands and the two history requests were written from the venues' public
documentation and exercised on stand-ins. The first observe run is where a wrong assumption shows, in
`kt shadow status`. The hosts it needs are listed in `PRODUCTION_SETUP.md`.

## 11. Stop paying

Lightsail console: delete the instance, then the static IP (an unattached static IP is billed) and the
snapshots. Delete the deploy key on GitHub and any API key at Kalshi.

---

## What was verified, and where

Three places, and they are not the same thing. **Container**: the build session's own Linux container, where
no `systemd` runs. **Rig**: a throwaway machine inside that container with a real `systemd` 255 as its first
process and Ubuntu 24.04.5's own programs (21 December 2026), installed by pasting this guide's blocks against
a local stand-in for GitHub; it was discarded afterwards. **Your server**: nothing has been run there by the
build session, and nothing can be.

| Piece | Container | Rig (real `systemd` 255) | Your server |
|---|---|---|---|
| Guide blocks of steps 2, 3 and 5, pasted as written, installing the pinned commit | parsed and compared with the scripts | **run for real**; exit 0 | not run |
| `bootstrap.sh`: packages, users, folders, permissions, time-service file, SSH settings (accepted by `sshd -t`), nightly updates, hash-locked Python 3.13.14 and libraries, configuration, units enabled and started | **run for real** except the system steps (recorded only) | **run for real**, every section | not run |
| `bootstrap.sh` again; `kt-update` to the same commit, to a later one and back | **run for real**: second run writes nothing | **run for real**: service back, disarmed, STOP switch as it was | not run |
| Waiting for a busy package system | stand-in commands | **run for real** with the package locks held: it waited, tried again and went through | not run |
| Firewall (`ufw`): deny incoming, allow SSH | recorded only | **run for real once** (`ufw status`: active, incoming denied, port 22 allowed), then switched off again because the rig shares the build container's network; left out of the other runs | not run |
| Engine service under `systemd`: starts disarmed, reports ready, heartbeat, watchdog, sandbox | command run as user `kt`; units accepted by `systemd-analyze verify` | **run for real**: active as user `kt`, heartbeats in the journal, alive after the two-minute watchdog, sandbox score 1.5 | not run |
| A crash of the engine service (`kill -9`) | restart rule read from the unit | **run for real**: back after 10 s, recovery first, STOP switch still set | not run |
| Strategy process: its own user, no network, started by the socket unit; pilot rehearsal through it | **run for real** with stand-ins for the units | **run for real** through the units: one loopback interface only, rehearsal reconciled | not run |
| Step 9: import with no network, summary, approval record, complete parity (4 min 12 s), rehearsal | **run for real** | **run for real** with a rehearsal approval record that existed only there (not yours) | not run |
| Shadow unit started with nothing armed | process run on stand-in connections | **run for real**: refused in one line, not restarted, unit marked failed (step 10) | not run |
| `kt-emergency-stop`, and coming back as step 6 says | **run for real** (`systemctl` recorded) | **run for real** | not run |
| `kt-server-check`, every line | parts taken out and run with stand-ins | **run for real**; this is where the clock line was found wrong (it passed with no time source) and corrected | not run |
| The clock following the Amazon time service | not possible | **not possible** there (no time source can be reached): the corrected check failed, as it must | not run: `kt-server-check` checks it |
| Deploy key against GitHub: accepted, and refused for writing | not possible | **not possible** there (a local stand-in was used) | not run: `kt-server-check` checks both |
| A reboot | restart rule read from the units | **run for real** as a power-off of the rig and a new start on the same disk: the service stopped cleanly, came back by itself with recovery first, disarmed, STOP switch as it was; the strategy socket listening; the shadow unit not started | not run |
| Memory and task limits of the units | read from the units | not run | not run |
| Lightsail console steps, browser terminal, snapshots | from AWS's public pages | not possible | not run |
| `--restrict-outbound` (filter outgoing traffic by port) | command list only | not run | not run: leave it off until the server has run for a while |
