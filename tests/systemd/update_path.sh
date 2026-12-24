#!/usr/bin/env bash
# The disarmed code-only update, as the server runs it, on a DISPOSABLE machine. CI ONLY (job update-path).
#
#   1. install the last reported installation, 4b567bd, as docs/SERVER_SETUP.md step 5 does: the repository cloned
#      as kt-deploy, that commit checked out, that commit's own bootstrap.sh with its defaults
#   2. the state the owner left: STOP set (a first install sets it), stand-in files where sudo kt-set-key and
#      sudo kt-exec-key put theirs (text, no key), a Stage B ledger holding a marker, nothing armed
#   3. the INSTALLED updater (4b567bd's /usr/local/sbin/kt-update) refusing: something armed, a changed file, an
#      unreadable file. The armed override is never used anywhere in this script.
#   4. the update to the 15R candidate with that installed updater; every check before and after
#   5. the read-only migration plan, shown to change nothing
#   6. the candidate's emergency stop on this unmigrated layout; then the services started again (STOP stays set)
#   7. the code-only rollback to 4b567bd, with the candidate's updater
#   8. a partial failure: the target's bootstrap stopped in the middle, what it leaves, the re-run that finishes it
#   9. the rollback again: the machine as it was installed
#
# REAL: systemd (PID 1), apt, the users, both commits' own bootstrap.sh and kt-update, Python 3.13.14 from the pinned
# uv, the hash-locked environments, the units and their restarts, kt status, kt-server-check, kt-exec-migrate plan,
# kt-emergency-stop. STAND-INS: GitHub and the read-only deploy key (a bare copy of this repository in /srv, read as
# kt-deploy over file://); the credential files (text that is not a key); the marker in the Stage B ledger.
# NOT HERE: Lightsail, the real deploy key and credentials, Stage A, any exchange, the migration itself (plan only).
set -uo pipefail

INSTALLED=4b567bd30ae58c6a923c7b85000ccc4d5c24a39f     # the last reported installation
CANDIDATE=5de978a48bc6582c9a30c99d680080d7d68adae5     # the 15R candidate
BRANCH=claude/loving-mccarthy-f251ue
REPO=/opt/kalshi-trading
ORIGIN=/srv/kt-origin.git
STATE=/var/lib/kt/state
W=/var/tmp/kt-update-ci
CHANGING="/usr/local/bin/kt /usr/local/lib/kt-admin/kt_exec_key.py /usr/local/sbin/kt-emergency-stop /usr/local/sbin/kt-update"

if [ "${GITHUB_ACTIONS:-}" != true ] || [ "$(id -u)" != 0 ]; then
    echo "update_path.sh: CI only, as root on a disposable machine (GITHUB_ACTIONS=true)" >&2; exit 2
fi
for p in /etc/kt /var/lib/kt "$REPO" "$ORIGIN"; do
    [ ! -e "$p" ] || { echo "update_path.sh: $p exists: this may be a server; refusing" >&2; exit 2; }
done
! id -u kt >/dev/null 2>&1 || { echo "update_path.sh: the user kt exists: refusing" >&2; exit 2; }
WS=${GITHUB_WORKSPACE:?}
SELF=$(readlink -f "$0")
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
# What a code-only update may change only in $CHANGING: owners and modes, file contents, users, the folder's files.
snap() {
    {
        for p in /etc/kt /etc/kt/exec /var/lib/kt "$STATE" /var/lib/kt/artifacts /var/lib/kt/incoming /var/lib/kt-deploy "$REPO" \
                 /etc/kt/local.toml /etc/kt/env /etc/kt/kalshi.key /etc/kt/exec/env /etc/kt/exec/kalshi-exec.key "$STATE/STOP"; do
            stat -c '%a %U:%G %n' "$p"
        done
        sha256sum /etc/kt/local.toml /etc/kt/env /etc/kt/kalshi.key /etc/kt/exec/env /etc/kt/exec/kalshi-exec.key \
                  /etc/systemd/system/kt.service /etc/systemd/system/kt-shadow.service /etc/systemd/system/kt-strategy.socket \
                  /etc/systemd/system/kt-strategy@.service /usr/local/bin/kt /usr/local/sbin/kt-* /usr/local/lib/kt-admin/kt_exec_key.py
        getent passwd kt kt-deploy kt-strategy kt-exec | cut -d: -f1,6,7
        ls "$STATE" | grep -v -e '-wal$' -e '-shm$' -e '\.lock$' | sed 's/^/state: /'
        [ -e /etc/kt/stage-b-record ] && echo "record pointer: present" || echo "record pointer: none"
        [ -e /var/lib/kt-exec ] && echo "sender folder: present" || echo "sender folder: none"
        ls /etc/systemd/system | grep -e '^kt' | sed 's/^/unit: /'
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

echo "== 4. the update to the 15R candidate with the installed updater"
snap > "$W/installed.snap"; records > "$W/installed.records"; jmark > "$W/installed.jmark"; inv1=$(inv)
/usr/local/sbin/kt-server-check > "$W/check-before.out" 2>&1; echo "  kt-server-check before: exit $?"
grep -E '^(PASS|WARN|FAIL|SKIP) ' "$W/check-before.out" | sed 's/^/           | /'
/usr/local/sbin/kt-update "$CANDIDATE" > "$W/update.out" 2>&1; rc=$?
check "sudo kt-update $CANDIDATE (exit $rc)" is "$rc" 0
[ "$rc" = 0 ] || show "$W/update.out" 60
check "  it named both commits" grep -q "^next: $CANDIDATE" "$W/update.out"
check "HEAD is the candidate" is "$(head_)" "$CANDIDATE"
snap > "$W/candidate.snap"; records > "$W/candidate.records"
check "only these four files changed: $CHANGING" is "$(changed_paths "$W/installed.snap" "$W/candidate.snap")" "$CHANGING"
for pair in /usr/local/bin/kt:deploy/bin/kt /usr/local/sbin/kt-update:deploy/bin/kt-update \
            /usr/local/sbin/kt-emergency-stop:deploy/bin/kt-emergency-stop /usr/local/lib/kt-admin/kt_exec_key.py:deploy/admin/kt_exec_key.py; do
    check "  ${pair%%:*} is the candidate's ${pair#*:}" sameas "$CANDIDATE" "${pair%%:*}" "${pair#*:}"
done
check "every ledger's records unchanged" is "$(cat "$W/candidate.records")" "$(cat "$W/installed.records")"
check "  the journals gained only the restart's \"disarm\" lines (nothing revoked)" only_disarms "$W/installed.jmark"
check "kt.service active again, restarted (a new invocation)" test "$(active kt.service)" = active -a "$(inv)" != "$inv1"
check "kt-shadow.service not running" not_active kt-shadow.service
check "kt status (the candidate's): STOP set, nothing armed" status_ok
cat "$W/status.json" > "$W/status-candidate.json"
/usr/local/sbin/kt-server-check > "$W/check-after.out" 2>&1; echo "  kt-server-check after: exit $?"
grep -E '^(PASS|WARN|FAIL|SKIP) ' "$W/check-after.out" | sed 's/^/           | /'
check "  the same verdicts as before (the clock, reboot and heartbeat lines aside: they move with time)" \
    is "$(verdicts "$W/check-after.out")" "$(verdicts "$W/check-before.out")"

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
check "owners, modes, files, users and units exactly as installed" is "$(changed_paths "$W/installed.snap" <(snap))" ""
check "every ledger's records unchanged; the journals gained only \"disarm\" lines" records_and_disarms
check "kt.service active, restarted" test "$(active kt.service)" = active -a "$(inv)" != "$inv2"
check "kt status (the installed engine): STOP set, nothing armed" status_ok

echo "== 8. a partial failure: the target's bootstrap stopped in its 'configuration and commands' step"
if chattr +i /usr/local/sbin/kt-emergency-stop; then
    /usr/local/sbin/kt-update "$CANDIDATE" > "$W/partial.out" 2>&1; rc=$?
    chattr -i /usr/local/sbin/kt-emergency-stop
    check "the update failed (exit $rc), as injected" test "$rc" != 0
    check "  HEAD is the candidate (checked out before the bootstrap ran)" is "$(head_)" "$CANDIDATE"
    check "  /usr/local/bin/kt is already the candidate's (written before the failure)" sameas "$CANDIDATE" /usr/local/bin/kt deploy/bin/kt
    check "  /usr/local/sbin/kt-update is still the installed one (never reached)" sameas "$INSTALLED" /usr/local/sbin/kt-update deploy/bin/kt-update
    check "  kt-emergency-stop is still the installed one" sameas "$INSTALLED" /usr/local/sbin/kt-emergency-stop deploy/bin/kt-emergency-stop
    check "  the engine service is stopped (kt-update stopped it; the bootstrap never restarted it)" not_active kt.service
    check "  STOP set" test -e "$STATE/STOP"
    check "  every ledger's records unchanged; the journals gained only \"disarm\" lines" records_and_disarms
    check "  kt status still answers (the candidate's code): STOP set, nothing armed" status_ok
    bash "$REPO/deploy/bootstrap.sh" > "$W/rerun.out" 2>&1; rc=$?
    check "the bootstrap run again by hand (exit $rc)" is "$rc" 0
    check "  now exactly the candidate's layout" is "$(changed_paths "$W/candidate.snap" <(snap))" ""
    check "  kt.service active" is "$(active kt.service)" active
else
    bad "could not make a file immutable to inject the failure (chattr)"
fi

echo "== 9. the rollback again: the machine as it was installed"
/usr/local/sbin/kt-update "$INSTALLED" > "$W/rollback2.out" 2>&1; rc=$?
check "sudo kt-update $INSTALLED (exit $rc)" is "$rc" 0
check "exactly as installed" is "$(changed_paths "$W/installed.snap" <(snap))" ""
check "every ledger's records unchanged; the journals gained only \"disarm\" lines" records_and_disarms
check "STOP set; nothing armed" status_ok
not_override=$(grep -v '^\s*#' "$SELF" | grep -c -e '--even-if-''armed' || true)
check "this script never used the armed override" is "$not_override" 0

if [ "$fail" = 0 ]; then
    echo "PASSED: $INSTALLED installed by its own bootstrap; its kt-update refused armed, unreadable and changed states;"
    echo "        updated to $CANDIDATE (four files, nothing else); plan changed nothing; emergency stop; rolled back exactly;"
    echo "        a partial failure left STOP set and the service stopped, and the re-run finished it"
else
    echo "FAILED (see the lines marked FAIL)"
fi
exit "$fail"
