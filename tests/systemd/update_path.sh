#!/usr/bin/env bash
# The disarmed code-only update, as the server runs it, on a DISPOSABLE machine. CI ONLY (job update-path).
#
#   1. install the last reported installation, 4b567bd, as docs/SERVER_SETUP.md step 5 does: the repository cloned
#      as kt-deploy, that commit checked out, that commit's own bootstrap.sh with its defaults
#   2. the state the owner left: STOP set (a first install sets it), stand-in files where sudo kt-set-key and
#      sudo kt-exec-key put theirs (text, no key), a Stage B ledger holding a marker, a stand-in order history (one
#      reconciled order, its fill and its settlement, in a ledger of its own), nothing armed
#   3. the INSTALLED updater (4b567bd's /usr/local/sbin/kt-update) refusing: something armed, a changed file, an
#      unreadable file. The armed override is never used anywhere in this script.
#   4. the update to the TARGET with that installed updater; every check before and after. The target is the commit
#      this job is testing (GITHUB_SHA), or a full hash pinned as KT_UPDATE_TARGET; never a branch name. It is printed
#      in full, and the checkout and every installed file are checked against it.
#   5. the read-only migration plan, shown to change nothing
#   6. the candidate's emergency stop on this unmigrated layout; then the services started again (STOP stays set)
#   7. the code-only rollback to 4b567bd, with the candidate's updater
#   8. a partial failure: the target's bootstrap stopped in the middle, what it leaves, the re-run that finishes it
#   9. the rollback again: the machine as it was installed
#
# REAL: systemd (PID 1), apt, the users, both commits' own bootstrap.sh and kt-update, Python 3.13.14 from the pinned
# uv, the hash-locked environments, the units and their restarts, kt status, kt-server-check, kt-exec-migrate plan,
# kt-emergency-stop. STAND-INS: GitHub and the read-only deploy key (a bare copy of this repository in /srv, read as
# kt-deploy over file://); the credential files (text that is not a key); the marker in the Stage B ledger; the
# order history (written with the installed engine's own ledger code; no exchange made it).
# NOT HERE: Lightsail, the real deploy key and credentials, Stage A, any exchange, the migration itself (plan only).
set -uo pipefail
export LC_ALL=C              # one collation for every sort and comparison below

INSTALLED=4b567bd30ae58c6a923c7b85000ccc4d5c24a39f     # the last reported installation
# The target: the commit CI is testing, or a pinned full hash. Never a branch: a moving target tests something else.
CANDIDATE=${KT_UPDATE_TARGET:-${GITHUB_SHA:-}}
BRANCH=claude/loving-mccarthy-f251ue
REPO=/opt/kalshi-trading
ORIGIN=/srv/kt-origin.git
STATE=/var/lib/kt/state
W=/var/tmp/kt-update-ci
CHANGING=                 # step 4: the installed files whose sources differ between the two commits

if [ "${GITHUB_ACTIONS:-}" != true ] || [ "$(id -u)" != 0 ]; then
    echo "update_path.sh: CI only, as root on a disposable machine (GITHUB_ACTIONS=true)" >&2; exit 2
fi
for p in /etc/kt /var/lib/kt "$REPO" "$ORIGIN"; do
    [ ! -e "$p" ] || { echo "update_path.sh: $p exists: this may be a server; refusing" >&2; exit 2; }
done
! id -u kt >/dev/null 2>&1 || { echo "update_path.sh: the user kt exists: refusing" >&2; exit 2; }
WS=${GITHUB_WORKSPACE:?}
SELF=$(readlink -f "$0")
case "$CANDIDATE" in
    *[!0-9a-f]* | "") echo "update_path.sh: the target must be a full commit hash (got '$CANDIDATE')" >&2; exit 2 ;;
esac
[ "${#CANDIDATE}" = 40 ] || { echo "update_path.sh: the target must be a full 40-character commit hash" >&2; exit 2; }
[ "$CANDIDATE" != "$INSTALLED" ] || { echo "update_path.sh: the target is the installed commit itself" >&2; exit 2; }
WSHEAD=$(git -c safe.directory='*' -C "$WS" rev-parse HEAD)
echo "requested target: $CANDIDATE"
if [ -n "${KT_UPDATE_TARGET:-}" ]; then
    echo "  (pinned by KT_UPDATE_TARGET; this job's checkout is $WSHEAD)"
else
    echo "  (the commit under test, GITHUB_SHA; this job's checkout is $WSHEAD)"
    [ "$WSHEAD" = "$CANDIDATE" ] || { echo "update_path.sh: the checkout is not the commit under test" >&2; exit 2; }
fi
# Every file the bootstrap installs from the checkout, as "installed=source" (configuration(), services(), folders() and
# the journald drop-in, in both commits' bootstrap.sh). Step 1 fails the job if the target installs any other set.
MAP="/usr/local/bin/kt=deploy/bin/kt"
for n in kt-offline kt-emergency-stop kt-update kt-set-key kt-exec-key kt-server-check kt-scan-keys; do
    MAP="$MAP /usr/local/sbin/$n=deploy/bin/$n"
done
MAP="$MAP /usr/local/lib/kt-admin/kt_exec_key.py=deploy/admin/kt_exec_key.py"
for n in kt.service kt-strategy.socket kt-strategy@.service kt-shadow.service; do
    MAP="$MAP /etc/systemd/system/$n=deploy/systemd/$n"
done
MAP="$MAP /var/lib/kt-deploy/.ssh/known_hosts=deploy/etc/github_known_hosts /var/lib/kt-deploy/.ssh/config=deploy/etc/ssh_config"
MAP="$MAP /etc/systemd/journald.conf.d/kt.conf=deploy/systemd/journald-kt.conf"
GENERATED="/etc/chrony/sources.d/kt-aws.sources /etc/ssh/sshd_config.d/01-kt-hardening.conf /etc/apt/apt.conf.d/52kt-unattended-upgrades"
# Root's copy of the layout check (Prompt 21): the target installs it, 4b567bd neither installs nor removes it.
LAYOUT_PY=/usr/local/lib/kt-admin/kt_layout.py
LAYOUT_PUT='put 0644 root:root "$SRC/deploy/admin/kt_layout.py" /usr/local/lib/kt-admin/kt_layout.py'
PERMIT_PUT='put 0644 root:root "$SRC/deploy/systemd/tmpfiles-kt.conf" /etc/tmpfiles.d/kt.conf'
. "$(dirname "$SELF")/added.sh"       # what later commits add beside these
cd /          # as kt-update does: the deploy user may not enter the folder this was started from
mkdir -p "$W"
fail=0
ok()      { echo "  ok       $*"; }
bad()     { echo "  FAIL     $*"; fail=1; }
check()   { local what=$1; shift; if "$@"; then ok "$what"; else bad "$what"; fi; }
is()      { [ "$1" = "$2" ] || { echo "           (got: $1; expected: $2)"; return 1; }; }
not()     { ! "$@"; }
cannot_write() {    # cannot_write <user> <path>: the test ran as that user (it printed) and said no
    [ -e "$2" ] && [ "$(sudo -u "$1" /bin/sh -c 'test -w "$1"; echo "ran:$?"' sh "$2" 2>/dev/null)" = "ran:1" ]
}
not_active() { [ "$(systemctl is-active "$1" 2>/dev/null)" != active ]; }
not_user()   { ! id -u "$1" >/dev/null 2>&1; }
show()    { sed 's/^/           | /' "$1" | tail -n "${2:-25}"; }
head_()   { sudo -u kt-deploy -H git -C "$REPO" rev-parse HEAD; }
inv()     { systemctl show -p InvocationID --value kt.service; }
active()  { systemctl is-active "$1" 2>/dev/null; }
same()    { cmp -s "$1" "$2"; }
at()      { sudo -u kt-deploy -H git -C "$REPO" show "$1:$2"; }        # a file as it is in commit $1
sameas()  { local c=$1 f=$2 src=$3; cmp -s <(at "$c" "$src") "$f"; }
installed() { local pair; for pair in $MAP; do echo "${pair%%=*}"; done; }
kept() { grep -q " $1$" "$W/installed.snap" && is "$(grep " $1$" "$W/candidate.snap")" "$(grep " $1$" "$W/installed.snap")"; }
# What the update must rewrite: each installed file whose source differs between the two commits, and nothing else.
expected_changes() {
    local pair out=""
    for pair in $MAP; do
        sudo -u kt-deploy -H git -C "$REPO" diff --quiet "$INSTALLED" "$CANDIDATE" -- "${pair#*=}" || out="$out ${pair%%=*}"
    done
    echo "$out" | tr ' ' '\n' | grep . | sort -u | tr '\n' ' ' | sed 's/ $//'
}
all_from() {        # all_from COMMIT: every installed file is that commit's own source
    local pair rc=0
    for pair in $MAP; do
        sameas "$1" "${pair%%=*}" "${pair#*=}" || { echo "           (${pair%%=*} is not $1's ${pair#*=})"; rc=1; }
    done
    return "$rc"
}
loops() {           # the lines of a commit's bootstrap.sh that install files or name what they loop over, each on one line
    at "$1" deploy/bootstrap.sh | sed -E -e ':a' -e '/\\$/{N;s/ *\\\n */ /;ba' -e '}' | grep -E '^[[:space:]]*(put |for name in )' | sed -E 's/^[[:space:]]+//; s/[[:space:]]+#.*$//'
}
adds_names() { one_line $(loops "$1" | grep '^for name in ' | grep -o -E ' kt-watch[^ ;]*'); }
installs() {        # those lines, without what this job's server never gets
    # Left out: the sender's files, which a bootstrap puts in place on a MIGRATED server only (Prompts 20 and 21); this
    # job's server is never migrated, and no_migration checks that nothing of the sender is installed.
    # The names of the watcher (its user, its units) are taken out of the loops here; adds_names compares them.
    loops "$1" | sed -E 's/ kt-watch[^ ;]*//g' \
        | grep -Fvx -e 'put 0755 root:root "$SRC/deploy/bin/kt-exec-run" /usr/local/sbin/kt-exec-run' \
                    -e 'put 0755 root:root "$SRC/deploy/bin/kt-pilot-start" /usr/local/sbin/kt-pilot-start' \
                    -e 'put 0644 root:root "$SRC/deploy/systemd/kt-exec-sender@.service" /etc/systemd/system/kt-exec-sender@.service'
}
layout_ok() {       # kt-server-check --layout: exit 0, no FAIL line, the layout named
    /usr/local/sbin/kt-server-check --layout > "$W/layout.out" 2>&1; local rc=$?
    is "$rc $(grep -c '^FAIL  ' "$W/layout.out") $(tail -n 1 "$W/layout.out")" "0 0 kt-server-check: RESULT=pass FAILED=0 LAYOUT=$1" || { show "$W/layout.out" 40; return 1; }
}
layout_fails() {    # layout_fails LAYOUT TEXT: --layout exits 1 naming LAYOUT, and one FAIL line holds TEXT
    /usr/local/sbin/kt-server-check --layout > "$W/neg.out" 2>&1; local rc=$?
    grep '^FAIL  ' "$W/neg.out" | sed 's/^/           | /'
    is "$rc $(tail -n 1 "$W/neg.out" | sed 's/FAILED=[0-9]*/FAILED=n/')" "1 kt-server-check: RESULT=fail FAILED=n LAYOUT=$1" \
        && grep '^FAIL  ' "$W/neg.out" | grep -q -F -e "$2"
}
# ended_as_checked RC FILE LAYOUT: the set-up's exit status and last line agree with the FAIL lines of its own final check
# (this runner cannot pass every line of the full check: GitHub does not know the stand-in deploy key, and so on)
ended_as_checked() {
    local n; n=$(grep -c '^FAIL  ' "$2")
    grep -q "^kt-server-check: RESULT=$([ "$n" = 0 ] && echo pass || echo fail) FAILED=$n LAYOUT=$3$" "$2" \
        || { echo "           (the final check's own result line is not RESULT=... FAILED=$n LAYOUT=$3)"; return 1; }
    if [ "$n" = 0 ]; then
        is "$1 $(tail -n 1 "$2")" "0 kt-bootstrap: RESULT=healthy EXIT=0 FAILED_CHECKS=0 LAYOUT=$3"
    else
        is "$1 $(tail -n 1 "$2")" "4 kt-bootstrap: RESULT=unhealthy EXIT=4 FAILED_CHECKS=$n LAYOUT=$3"
    fi
}
history_ok() {      # the stand-in order history, read by the code installed now: one FILLED order, its fill, its settlement
    as_kt_py 'import sys
from kalshi_trading.ledger import Ledger
led = Ledger(sys.argv[1], readonly=True)
[i], [f], [s] = led.intents(), led.fills(), led.settlements()
got = (i["status"], i["order_id"], i["filled_count"], i["charged"], f["fill_id"], f["fee"], s["result"], s["payout"])
assert got == ("FILLED", "ci-order-1", "1", "0.1070", "ci-fill-1", "0.0070", "yes", "1"), got
led.close()
print("order history: one FILLED order, its fill and its settlement, as written")' "$STATE/ci-history.db"
}
no_migration() {    # nothing of the migration: no record pointer, no sender folder, no user kt-exec, no sender commands
    [ ! -e /etc/kt/stage-b-record ] && [ ! -e /var/lib/kt-exec ] && ! id -u kt-exec >/dev/null 2>&1 \
        && [ ! -e /usr/local/sbin/kt-exec-run ] && [ ! -e /usr/local/sbin/kt-pilot-start ] \
        && [ ! -e /etc/systemd/system/kt-exec-sender@.service ]
}
# The ledgers, read as kt (a root reader could leave a root-owned -shm behind for the service to trip on). RECORDS: every
# table but the journal. The journal is compared apart: each start of the service and each `kt disarm` adds one
# "disarm" line to every ledger (nothing revoked when nothing is armed), and nothing else may appear in it.
records() {
    sudo -u kt -H /usr/bin/python3 -I -c '
import glob, hashlib, sqlite3
for p in sorted(glob.glob("/var/lib/kt/state/*.db")):
    c = sqlite3.connect(f"file:{p}?mode=ro", uri=True)
    h = hashlib.sha256()
    for (t,) in c.execute("SELECT name FROM sqlite_master WHERE type = \"table\" AND name NOT IN (\"journal\", \"sqlite_sequence\") ORDER BY name"):
        for row in c.execute(f"SELECT * FROM \"{t}\" ORDER BY 1"):
            h.update(repr((t, row)).encode())
    c.close()
    print(p.rsplit("/", 1)[1], h.hexdigest()[:16])'
}
jmark() {           # each ledger's last journal line now
    sudo -u kt -H /usr/bin/python3 -I -c '
import glob, sqlite3
for p in sorted(glob.glob("/var/lib/kt/state/*.db")):
    c = sqlite3.connect(f"file:{p}?mode=ro", uri=True)
    print(p.rsplit("/", 1)[1], c.execute("SELECT COALESCE(MAX(id), 0) FROM journal").fetchone()[0])
    c.close()'
}
jnew() {            # jnew MARKS: the journal lines added since MARKS, "ledger kind body"
    sudo -u kt -H /usr/bin/python3 -I -c '
import glob, sqlite3, sys
marks = dict(line.split() for line in open(sys.argv[1]) if line.strip())
for p in sorted(glob.glob("/var/lib/kt/state/*.db")):
    name = p.rsplit("/", 1)[1]
    c = sqlite3.connect(f"file:{p}?mode=ro", uri=True)
    for kind, body in c.execute("SELECT kind, body FROM journal WHERE id > ? ORDER BY id", (int(marks.get(name, 0)),)):
        print(name, kind, body)
    c.close()' "$1"
}
records_and_disarms() { is "$(records)" "$(cat "$W/installed.records")" && only_disarms "$W/installed.jmark"; }
only_disarms() {    # only_disarms MARKS: the journals gained nothing but "disarm" lines that revoked nothing
    jnew "$1" > "$W/jnew.txt" || return 1
    sed 's/^/           | /' "$W/jnew.txt" | sort | uniq -c | sed 's/^ */           /'
    ! grep -v -E '^[^ ]+ disarm \{"revoked": 0\}$' "$W/jnew.txt" | grep -q .
}
# Owners and modes, file contents, users, the folder's files: a code-only update may change only the files in $CHANGING.
snap() {
    {
        for p in /etc/kt /etc/kt/exec /var/lib/kt "$STATE" /var/lib/kt/artifacts /var/lib/kt/incoming /var/lib/kt-deploy "$REPO" \
                 /etc/kt/local.toml /etc/kt/env /etc/kt/kalshi.key /etc/kt/exec/env /etc/kt/exec/kalshi-exec.key "$STATE/STOP" \
                 /var/lib/kt-deploy/.ssh $(installed) $GENERATED; do
            stat -c '%a %U:%G %n' "$p"
        done
        sha256sum /etc/kt/local.toml /etc/kt/env /etc/kt/kalshi.key /etc/kt/exec/env /etc/kt/exec/kalshi-exec.key \
                  $(installed) /usr/local/sbin/kt-* $GENERATED
        getent passwd kt kt-deploy kt-strategy kt-exec | cut -d: -f1,6,7
        ls "$STATE" | grep -v -e '-wal$' -e '-shm$' -e '\.lock$' | sed 's/^/state: /'
        [ -e /etc/kt/stage-b-record ] && echo "record pointer: present" || echo "record pointer: none"
        [ -e /var/lib/kt-exec ] && echo "sender folder: present" || echo "sender folder: none"
        ls /etc/systemd/system | grep -e '^kt' | sed 's|^|unit: /etc/systemd/system/|'
        added_snap
        if [ -e "$LAYOUT_PY" ]; then stat -c '%a %U:%G %n' "$LAYOUT_PY"; sha256sum "$LAYOUT_PY"; else echo "absent $LAYOUT_PY"; fi
    } 2>&1
}
changed_paths() { diff "$1" "$2" | grep '^[<>]' | awk '{print $NF}' | sort -u | tr '\n' ' ' | sed 's/ $//'; }
status_ok() {    # kt status through the installed wrapper: STOP set, nothing armed, nothing unresolved, nothing unreadable
    /usr/local/bin/kt status > "$W/status.json" 2>"$W/status.err" || return 1
    /usr/bin/python3 -I -c '
import json, sys
st = json.load(open(sys.argv[1]))
assert st["stop_switch"] is True, "STOP is not set"
assert not st["unreadable"], st["unreadable"]
for name, v in st["ledgers"].items():
    assert not v["armed_authorizations"] and not v["unresolved"] and not v["shadow_run"] and not v.get("backfill_run"), name
    assert not (v["pilot_armed"] and not v["pilot_stopped"]), name
print("STOP set; ledgers:", ", ".join(sorted(st["ledgers"])), "- nothing armed, nothing unresolved")' "$W/status.json"
}
verdicts() {        # each check's verdict and the start of its name (commit ids, dates in brackets and numbers blanked)
    grep -E '^(PASS|WARN|FAIL|SKIP) ' "$1" | grep -v -i -E 'clock|reboot|heartbeat' \
        | sed -E 's/[0-9a-f]{40}/C/g; s/ \([^)]*\)//g; s/[0-9]+/N/g; s/^(....)  (.{0,48}).*/\1 \2/' | sort
}
as_kt_py() { sudo -u kt -H "$REPO/.venv/bin/python" -I -c "$1" "${@:2}"; }   # the INSTALLED engine's own code

echo "== 0. a local stand-in for GitHub: a bare copy of this repository, read as kt-deploy over file://"
useradd --system --user-group --home-dir /var/lib/kt-deploy --no-create-home --shell /usr/sbin/nologin kt-deploy
install -d -o kt-deploy -g kt-deploy -m 700 /var/lib/kt-deploy /var/lib/kt-deploy/.ssh     # SERVER_SETUP.md step 3
git -c safe.directory='*' clone --quiet --bare "$WS" "$ORIGIN"
git -c safe.directory='*' -C "$ORIGIN" update-ref "refs/heads/$BRANCH" "$(git -c safe.directory='*' -C "$WS" rev-parse HEAD)"
chown -R kt-deploy:kt-deploy "$ORIGIN"
for c in "$INSTALLED" "$CANDIDATE"; do
    check "commit $c is in the stand-in" sudo -u kt-deploy -H git -C "$ORIGIN" cat-file -e "$c^{commit}"
done

echo "== 1. install $INSTALLED as SERVER_SETUP.md step 5 does"
# GitHub's runner image gives /opt a default ACL that makes every new file writable by everyone (other::rwx); an Ubuntu
# server has none. Without this the clone's code would be world-writable here and kt-server-check would rightly say so.
if command -v setfacl > /dev/null; then setfacl -b -k /opt; fi
chmod 755 /opt
install -d -o kt-deploy -g kt-deploy -m 755 "$REPO"
sudo -u kt-deploy -H git clone --quiet --branch "$BRANCH" "file://$ORIGIN" "$REPO"
sudo -u kt-deploy -H git -C "$REPO" -c advice.detachedHead=false checkout --quiet --detach "$INSTALLED"
bash "$REPO/deploy/bootstrap.sh" > "$W/install.out" 2>&1
rc=$?
check "the installed commit's bootstrap.sh (exit $rc)" is "$rc" 0
[ "$rc" = 0 ] || { show "$W/install.out" 60; echo "FAILED: the installation itself"; exit 1; }
check "HEAD is $INSTALLED" is "$(head_)" "$INSTALLED"
check "the target's bootstrap.sh installs the same set of files (this script's map), and what is new" \
    is "$(installs "$CANDIDATE" | grep -Fvx -e "$LAYOUT_PUT" -e "$PERMIT_PUT")" "$(installs "$INSTALLED")"
check "  new: root's copy of the layout check" sh -c "printf '%s\n' \"\$1\" | grep -Fxq -e \"\$2\"" _ "$(installs "$CANDIDATE")" "$LAYOUT_PUT"
check "  new: what makes the folder of this boot's permissions" sh -c "printf '%s\n' \"\$1\" | grep -Fxq -e \"\$2\"" _ "$(installs "$CANDIDATE")" "$PERMIT_PUT"
check "  new: the watcher's user and its four units, and nothing else of that name" \
    is "$(adds_names "$CANDIDATE")" "kt-watch-facts@.service kt-watch-stop@.path kt-watch-stop@.service kt-watch.service kt-watch:/nonexistent"
check "every installed file is $INSTALLED's own" all_from "$INSTALLED"
check "kt.service active after the install" is "$(active kt.service)" active
check "the STOP switch is set by the first install" test -e "$STATE/STOP"
check "the engine's user cannot change the code" cannot_write kt "$REPO/src/kalshi_trading/engine.py"
check "the strategy user cannot change the code" cannot_write kt-strategy "$REPO/src/kalshi_trading/strategy_a/worker.py"
# For kt-server-check's lines below: what this runner gives the checkout (its umask, the code's modes, any ACL).
echo "  (runner: umask $(umask); engine.py $(stat -c '%a %U:%G' "$REPO/src/kalshi_trading/engine.py"); src $(stat -c '%a %U:%G' "$REPO/src"))"
command -v getfacl >/dev/null && getfacl -p /opt "$REPO" "$REPO/src/kalshi_trading/engine.py" 2>/dev/null | grep -v '^#' | grep -v '^$' | sed 's/^/           | acl /'

echo "== 2. the owner's state: stand-in credential files (no key), a Stage B ledger with a marker, nothing armed"
printf '# stand-in written by tests/systemd/update_path.sh: no credential\n' > /etc/kt/env
printf 'stand-in: not a key\n' > /etc/kt/kalshi.key
chown root:kt /etc/kt/env && chmod 0640 /etc/kt/env                # as sudo kt-set-key leaves them
chown kt:kt /etc/kt/kalshi.key && chmod 0600 /etc/kt/kalshi.key
printf '# stand-in: no credential\n' > /etc/kt/exec/env
printf 'stand-in: not a key\n' > /etc/kt/exec/kalshi-exec.key
chown root:kt /etc/kt/exec/env && chmod 0640 /etc/kt/exec/env
chown kt:kt /etc/kt/exec/kalshi-exec.key && chmod 0600 /etc/kt/exec/kalshi-exec.key        # before the migration
as_kt_py 'import sys; from kalshi_trading.ledger import Ledger
led = Ledger(sys.argv[1]); led.set_meta("ci_update_marker", "a stand-in for what the Stage A checks left"); led.close()' "$STATE/prodcheck.db"
as_kt_py 'import sys
from decimal import Decimal
from kalshi_trading.ledger import FILLED, Ledger
led = Ledger(sys.argv[1], writer=True)
led.ensure_budget("ci-history", Decimal("5"))
led.reserve(dict(intent_id="ci-h-1", client_order_id="kt-ci-history-1", run_id="ci-history", mode="stand-in", env="prod",
                 account="stand-in", ticker="CI-HISTORY-1", side="yes", count="1", economic_limit="0.15", book_side="bid",
                 wire_price="0.1500", max_cost="0.15", expected_fee="0.0070", fee_ceiling="0.0100", reserved="0.16"), ["ci-history"])
led.add_fill(dict(fill_id="ci-fill-1", order_id="ci-order-1", intent_id="ci-h-1", ticker="CI-HISTORY-1", side="yes",
                  count="1", price="0.10", fee="0.0070", ts=1, raw={"stand-in": True}))
led.update_intent("ci-h-1", status=FILLED, order_id="ci-order-1", filled_count="1", actual_cost="0.10", actual_fee="0.0070",
                  charged="0.1070", terminal_ts=2)
led.add_settlement("CI-HISTORY-1", "yes", Decimal("1"), 3, {"stand-in": True})
led.close()' "$STATE/ci-history.db"
check "the stand-in order history, written by the installed engine" history_ok
check "kt status: STOP set, nothing armed (installed engine)" status_ok
cat "$W/status.json" > "$W/status-installed.json"

echo "== 3. the installed updater refuses, and changes nothing, when it should (never with the override)"
inv0=$(inv); head0=$(head_)
as_kt_py 'import sys; from kalshi_trading.ledger import Ledger
led = Ledger(sys.argv[1])
led.create_authorization(run_id="ci-armed", kind="pilot", preview_hash="h", account="a", env="prod", expires_ts=4 * 10**12, preview={})
led.close()' "$STATE/ci-armed.db"
/usr/local/sbin/kt-update "$CANDIDATE" > "$W/refuse-armed.out" 2>&1; rc=$?
check "something armed: refused (exit $rc)" is "$rc" 3
check "  its reason" grep -q "REFUSED: something is armed" "$W/refuse-armed.out"
/usr/local/bin/kt disarm > "$W/disarm.out" 2>&1
rm -f "$STATE"/ci-armed.db "$STATE"/ci-armed.db-wal "$STATE"/ci-armed.db-shm "$STATE"/ci-armed.db.lock
printf 'not an SQLite file\n%.0s' 1 2 3 4 5 6 7 8 > "$STATE/junk.db"; chown kt:kt "$STATE/junk.db"
/usr/local/sbin/kt-update "$CANDIDATE" > "$W/refuse-unreadable.out" 2>&1; rc=$?
check "a file that cannot be read: refused (exit $rc)" is "$rc" 3
rm -f "$STATE/junk.db"
sudo -u kt-deploy -H sh -c "echo '# changed on the server' >> '$REPO/README.md'"
/usr/local/sbin/kt-update "$CANDIDATE" > "$W/refuse-changed.out" 2>&1; rc=$?
check "a changed file in the checkout: refused (exit $rc)" is "$rc" 3
check "  its reason" grep -q "were changed on this server" "$W/refuse-changed.out"
sudo -u kt-deploy -H git -C "$REPO" checkout --quiet -- README.md
check "after the refusals: HEAD unchanged" is "$(head_)" "$head0"
check "after the refusals: the engine service was never stopped (same invocation)" is "$(inv)" "$inv0"
check "kt status: STOP set, nothing armed" status_ok

echo "== 4. the update to the target, $CANDIDATE, with the installed updater"
snap > "$W/installed.snap"; records > "$W/installed.records"; jmark > "$W/installed.jmark"; inv1=$(inv)
/usr/local/sbin/kt-server-check > "$W/check-before.out" 2>&1; echo "  kt-server-check before: exit $?"
grep -E '^(PASS|WARN|FAIL|SKIP) ' "$W/check-before.out" | sed 's/^/           | /'
/usr/local/sbin/kt-update "$CANDIDATE" > "$W/update.out" 2>&1; rc=$?
tail -n 6 "$W/update.out" | sed 's/^/           | /'
check "sudo kt-update $CANDIDATE: exit $rc and its last line, as its own final check says" ended_as_checked "$rc" "$W/update.out" original
check "  it named both commits" grep -q "^next: $CANDIDATE" "$W/update.out"
check "HEAD is the requested target, $CANDIDATE" is "$(head_)" "$CANDIDATE"
check "  and the checkout has no change of its own" sudo -u kt-deploy -H git -C "$REPO" diff --quiet HEAD
snap > "$W/candidate.snap"; records > "$W/candidate.records"
CHANGING=$(expected_changes)
NEW_ONES=$(one_line "$LAYOUT_PY" $(added_by "$INSTALLED" "$CANDIDATE"))
echo "  the installed files whose sources differ between the two commits: ${CHANGING:-none}; and the new ones: $NEW_ONES"
check "only those files changed, and the new ones (no other unit, configuration, owner, mode or user)" \
    is "$(changed_paths "$W/installed.snap" "$W/candidate.snap")" "$(one_line $CHANGING $NEW_ONES)"
check "  the watcher is off and no permission is in force: nobody has turned it on or given one" added_off
check "  root's copy of the layout check is the target's own, 0644 root:root" \
    test "$(stat -c '%a %U:%G' "$LAYOUT_PY")" = "644 root:root" -a -z "$(cmp "$LAYOUT_PY" <(at "$CANDIDATE" deploy/admin/kt_layout.py) 2>&1)"
check "every installed file is the target's own (the changed ones and the rest)" all_from "$CANDIDATE"
for pair in $(added_of "$CANDIDATE"); do check "  and the new ${pair%%=*}" sameas "$CANDIDATE" "${pair%%=*}" "${pair#*=}"; done
check "every ledger's records unchanged" is "$(cat "$W/candidate.records")" "$(cat "$W/installed.records")"
check "  the order history, read by the target's code" history_ok
check "  /etc/kt/local.toml kept: its owner, mode and contents" kept /etc/kt/local.toml
check "no migration happened (no record pointer, sender folder, user kt-exec, sender commands or unit)" no_migration
check "  the journals gained only the restart's \"disarm\" lines (nothing revoked)" only_disarms "$W/installed.jmark"
check "kt.service active again, restarted (a new invocation)" test "$(active kt.service)" = active -a "$(inv)" != "$inv1"
check "kt-shadow.service not running" not_active kt-shadow.service
check "kt status (the candidate's): STOP set, nothing armed" status_ok
cat "$W/status.json" > "$W/status-candidate.json"
/usr/local/sbin/kt-server-check > "$W/check-after.out" 2>&1; echo "  kt-server-check after: exit $?"
grep -E '^(PASS|WARN|FAIL|SKIP) ' "$W/check-after.out" | sed 's/^/           | /'
# The target's check replaces six lines of the installed one by its layout section (Prompt 21); every other verdict is
# the same. GONE: exactly those six, each a PASS before. NEW: the layout section's own lines, none a FAIL or a WARN.
verdicts "$W/check-before.out" > "$W/v-before"; verdicts "$W/check-after.out" > "$W/v-after"
printf '%s\n' "PASS  /var/lib/kt/state is private to kt (700)" "PASS  /etc/kt/exec is root's, readable by kt (750)" \
    "PASS  execution key file is the engine user's alone (600)" "PASS  /etc/kt/exec/env is root's, readable by kt (640)" \
    "PASS  the strategy user cannot read the execution key" "PASS  the deploy user cannot read the execution key" > "$W/six"
check "  the verdicts no longer printed: exactly the six lines the layout section replaces, all PASS before" \
    is "$(comm -23 "$W/v-before" "$W/v-after")" "$(verdicts "$W/six")"
check "  the verdicts new in the target's check: PASS or SKIP only (its layout section)" \
    not grep -q -E '^(FAIL|WARN)' <(comm -13 "$W/v-before" "$W/v-after")
check "  the same FAIL lines as before (this runner's own: see ended_as_checked)" is "$(grep '^FAIL ' "$W/v-after")" "$(grep '^FAIL ' "$W/v-before")"
check "  and the update's own final check said the same" is "$(verdicts "$W/update.out" | grep '^FAIL ')" "$(grep '^FAIL ' "$W/v-after")"
check "kt-server-check --layout: passes, original (never migrated)" layout_ok original
echo "  one broken fixture per path of the original layout; each restored by hand, then the check passes again"
neg() {             # neg WHAT LAYOUT TEXT BREAK RESTORE
    eval "$4"
    check "$1: FAILS" layout_fails "$2" "$3"
    eval "$5"
    check "  restored: passes again" layout_ok original
}
neg "/var/lib/kt/state 0710 (the migrated mode)" original "$STATE is 710 kt:kt; the original layout wants 700 kt:kt" "chmod 0710 $STATE" "chmod 0700 $STATE"
neg "/etc/kt/exec group root" original "/etc/kt/exec is 750 root:root; the original layout wants 750 root:kt" "chgrp root /etc/kt/exec" "chgrp kt /etc/kt/exec"
neg "the execution key root:root (the migrated owner)" original "/etc/kt/exec/kalshi-exec.key is 600 root:root; the original layout wants 600 kt:kt" \
    "chown root:root /etc/kt/exec/kalshi-exec.key" "chown kt:kt /etc/kt/exec/kalshi-exec.key"
neg "/etc/kt/exec/env group root" original "/etc/kt/exec/env is 640 root:root; the original layout wants 640 root:kt" \
    "chgrp root /etc/kt/exec/env" "chgrp kt /etc/kt/exec/env"
check "  after the broken fixtures: the machine as after the update" is "$(changed_paths "$W/candidate.snap" <(snap))" ""

echo "== 5. the migration plan, read-only"
snap > "$W/plan-before.snap"; records > "$W/plan-before.records"; jmark > "$W/plan.jmark"
bash "$REPO/deploy/admin/kt-exec-migrate" plan > "$W/plan.out" 2>&1; rc=$?
show "$W/plan.out" 16
check "kt-exec-migrate plan (exit $rc)" is "$rc" 0
check "  the record could move: a new destination, nothing in the way" grep -q "nothing keeps it from moving" "$W/plan.out"
check "  it changed nothing (owners, modes, files, users, units)" is "$(changed_paths "$W/plan-before.snap" <(snap))" ""
check "  every ledger's records unchanged" is "$(records)" "$(cat "$W/plan-before.records")"
check "  and not one journal line written" is "$(jnew "$W/plan.jmark")" ""
check "  no user kt-exec was made" not_user kt-exec

echo "== 6. the candidate's emergency stop on this unmigrated layout"
/usr/local/sbin/kt-emergency-stop > "$W/estop.out" 2>&1; rc=$?
show "$W/estop.out" 30
check "sudo kt-emergency-stop (exit $rc)" is "$rc" 0
check "  every step done" not grep -q "FAILED" "$W/estop.out"
check "  its summary: the engine user's ledgers, nothing armed or unresolved" \
    sh -c "grep -A 2 \"the engine user's ledgers\" '$W/estop.out' | grep -q 'unresolved orders     0'"
check "  no sender section (there is no sender here)" not grep -q "the sender's ledgers" "$W/estop.out"
check "  STOP set" test -e "$STATE/STOP"
systemctl start kt-strategy.socket kt.service
check "the services started again by hand (STOP stays set)" test "$(active kt.service)" = active -a -e "$STATE/STOP"

echo "== 7. the code-only rollback to $INSTALLED, with the candidate's updater"
inv2=$(inv)
/usr/local/sbin/kt-update "$INSTALLED" > "$W/rollback.out" 2>&1; rc=$?
check "sudo kt-update $INSTALLED (exit $rc)" is "$rc" 0
[ "$rc" = 0 ] || show "$W/rollback.out" 60
check "HEAD is the installed commit again" is "$(head_)" "$INSTALLED"
LEFT=$(one_line "$LAYOUT_PY" $(added_left "$INSTALLED" "$CANDIDATE"))
check "owners, modes, files, users and units exactly as installed, but the new ones: LEFT BEHIND (4b567bd never runs them): $LEFT" \
    is "$(changed_paths "$W/installed.snap" <(snap))" "$LEFT"
check "every installed file is $INSTALLED's own again" all_from "$INSTALLED"
check "every ledger's records unchanged; the journals gained only \"disarm\" lines" records_and_disarms
check "  the order history, read by the installed code again" history_ok
check "no migration happened" no_migration
check "kt.service active, restarted" test "$(active kt.service)" = active -a "$(inv)" != "$inv2"
check "kt status (the installed engine): STOP set, nothing armed" status_ok

echo "== 8. a partial failure: the target's bootstrap stopped in its 'configuration and commands' step"
case " $CHANGING " in
    *" /usr/local/sbin/kt-emergency-stop "*) ;;
    *) bad "the failure is injected at kt-emergency-stop, which this target does not rewrite: choose another file here" ;;
esac
if chattr +i /usr/local/sbin/kt-emergency-stop; then
    /usr/local/sbin/kt-update "$CANDIDATE" > "$W/partial.out" 2>&1; rc=$?
    chattr -i /usr/local/sbin/kt-emergency-stop
    tail -n 7 "$W/partial.out" | sed 's/^/           | /'
    check "the update failed as injected: incomplete, at the configuration step" \
        is "$rc $(tail -n 1 "$W/partial.out")" "5 kt-bootstrap: RESULT=incomplete EXIT=5 STEP=configuration"
    check "  unmistakable: it says it stopped part-way" grep -q '^THE SET-UP STOPPED PART-WAY (step configuration, exit ' "$W/partial.out"
    check "  HEAD is the candidate (checked out before the bootstrap ran)" is "$(head_)" "$CANDIDATE"
    check "  /usr/local/bin/kt is already the candidate's (written before the failure)" sameas "$CANDIDATE" /usr/local/bin/kt deploy/bin/kt
    check "  /usr/local/sbin/kt-update is still the installed one (never reached)" sameas "$INSTALLED" /usr/local/sbin/kt-update deploy/bin/kt-update
    check "  kt-emergency-stop is still the installed one" sameas "$INSTALLED" /usr/local/sbin/kt-emergency-stop deploy/bin/kt-emergency-stop
    check "  the engine service is stopped (kt-update stopped it; the bootstrap never restarted it)" not_active kt.service
    check "  STOP set" test -e "$STATE/STOP"
    check "  every ledger's records unchanged; the journals gained only \"disarm\" lines" records_and_disarms
    check "  kt status still answers (the candidate's code): STOP set, nothing armed" status_ok
    bash "$REPO/deploy/bootstrap.sh" > "$W/rerun.out" 2>&1; rc=$?
    check "the bootstrap run again by hand: exit $rc, as its own final check says" ended_as_checked "$rc" "$W/rerun.out" original
    check "  now exactly the target's layout" is "$(changed_paths "$W/candidate.snap" <(snap))" ""
    check "  every installed file is the target's own" all_from "$CANDIDATE"
    check "  kt.service active" is "$(active kt.service)" active
    check "  every ledger's records unchanged; the journals gained only \"disarm\" lines" records_and_disarms
    check "  the order history" history_ok
    check "  kt status: STOP set, nothing armed" status_ok
else
    bad "could not make a file immutable to inject the failure (chattr)"
fi

echo "== 9. the rollback again: the machine as it was installed"
/usr/local/sbin/kt-update "$INSTALLED" > "$W/rollback2.out" 2>&1; rc=$?
check "sudo kt-update $INSTALLED (exit $rc)" is "$rc" 0
check "exactly as installed, but the new ones (left behind)" is "$(changed_paths "$W/installed.snap" <(snap))" "$LEFT"
check "every installed file is $INSTALLED's own" all_from "$INSTALLED"
check "every ledger's records unchanged; the journals gained only \"disarm\" lines" records_and_disarms
check "the order history" history_ok
check "STOP set; nothing armed" status_ok
check "no migration happened" no_migration
not_override=$(grep -v '^\s*#' "$SELF" | grep -c -e '--even-if-''armed' || true)
check "this script never used the armed override" is "$not_override" 0

if [ "$fail" = 0 ]; then
    echo "PASSED: $INSTALLED installed by its own bootstrap; its kt-update refused armed, unreadable and changed states;"
    echo "        updated to $CANDIDATE (rewrote: $CHANGING; nothing else);"
    echo "        plan changed nothing; emergency stop; rolled back exactly; a partial failure left STOP set and the service"
    echo "        stopped, and the re-run finished it; the order history and local.toml kept throughout; no migration"
else
    echo "FAILED (see the lines marked FAIL)"
fi
exit "$fail"
