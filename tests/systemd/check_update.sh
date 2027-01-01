#!/usr/bin/env bash
# Prompt 21: the server check on a MIGRATED server, and the disarmed code-only update from the owner's installation,
# 8665c1d (already migrated), to the commit under test, on a DISPOSABLE machine. CI ONLY (job check-update).
#
#   1. the owner's path: b3e31b9 installed and migrated by its own scripts (disposable keys, a local fake exchange,
#      Stage B OFF), then b3e31b9's kt-update to 8665c1d, as on December 25
#   2. THE DISCREPANCY REPRODUCED: that update returns 0 while its own last lines say the four layout checks FAILED,
#      and 8665c1d's kt-server-check alone returns 1 with the same FAIL lines
#   3. 8665c1d's updater failing before the candidate: an unknown commit, and a checkout that cannot be made (a lock
#      left in the repository): what it reports (no result line of its own) and what it leaves
#   4. THE FIRST UPGRADE: 8665c1d's kt-update to the candidate, never with the armed override or any force flag. Its
#      last line and exit status are the candidate's set-up's; every FAIL line is accounted for: the four layout lines
#      are gone and nothing else changed. Files, owners, modes, key access, units, both STOPs, the configuration, the
#      ledgers' roles and every ledger's history compared; the review regression (one YES at 0.05, no approval)
#  4b. A MAINTENANCE RESTART on the candidate (the owner's own step, `systemctl restart kt.service`, nothing else): a new
#      run of the service, recovered into the disarmed state (one "disarm" line, nothing revoked), every record, both
#      STOPs, the switch, the record's roles and the full check as after the update
#   5. one broken fixture per affected path (and a stale wrapper, a malformed pointer, a missing unit): each FAILs,
#      each is restored by hand, and the check passes again; the check itself changes nothing
#   6. a FAILED FINAL CHECK: the set-up run with a broken key owner says unhealthy and counts it; the candidate's own
#      updater refusing (nothing changed) and stopping part-way (incomplete), and the recovery
#   7. the code-only rollback to 8665c1d: its set-up hides its failing check again (exit 0); what a checkout alone
#      leaves behind
#   8. an INTERRUPTED update (8665c1d's updater, the candidate's set-up stopped by SIGTERM while it waits for the
#      package system): incomplete, disarmed, nothing lost; the recovery by running the set-up again
#  8b. THE PILOT'S GATES on the candidate (Prompt 26), read by the installed engine as the owner reads them, from files
#      only: BLOCKED and disarmed, each unmet gate named, the pilot's switch absent from the configuration and read as
#      off, the Coinbase exception not adopted and the options adapter disabled in the installed build; no request
#      leaves the machine, no record changes
#
# With KT_UPDATE_VIA (a full hash: CI runs it with 3588cc0, with 7b656aa, which the owner's server runs since December 27,
# and with 6db626c, the Stage B candidate frozen on January 1, 2027), 8665c1d is updated to that commit first by its own
# kt-update (step 3b), and steps 4 to 8 start from THERE: the candidate is installed by VIA's updater, rolled back to
# VIA, and interrupted from VIA. Without it they start from 8665c1d, as before.
#
# REAL: systemd (PID 1), apt, the users, the commits' own bootstrap.sh, kt-update and kt-server-check, b3e31b9's
# kt-exec-migrate, the pinned uv and Python, the hash-locked environments, the units and their restarts, sudo.
# STAND-INS: GitHub and the read-only deploy key (a bare copy of this repository in /srv, read as kt-deploy over
# file://); the exchange (tests/systemd/stage_b_venue.py on 127.0.0.1, two disposable keys made here); /etc/kt/env's
# offline test-venue settings (honoured only offline). This runner cannot pass every line of the full check: GitHub
# does not know the stand-in deploy key, the stand-in can be written, and the runner's SSH server and clock are not a
# server's. Those lines FAIL on both commits alike; they are compared, never allowed by name.
# NOT HERE: Lightsail, the real deploy key and credentials, the real exchange, a preview with Stage B on, an order.
# Never printed: an approval phrase, a run id, a key id, a key fingerprint or an account string.
set -uo pipefail
export LC_ALL=C              # one collation for every sort and comparison below

OWNER_START=b3e31b99a6e40ec4dc4da69d13602c085275182a   # migrated there; updated from there to the installed commit
BASE=8665c1d4053392660f0112cbec91abb14de4d019           # the installed commit (the owner's report of December 25)
CANDIDATE=${KT_UPDATE_TARGET:-${GITHUB_SHA:-}}          # the commit CI is testing, or a pinned full hash; never a branch
VIA=${KT_UPDATE_VIA:-}                                  # optional: a migrated commit between 8665c1d and the candidate
FROM=${VIA:-$BASE}                                      # the commit the candidate is installed from, and rolled back to
BRANCH=claude/loving-mccarthy-f251ue
REPO=/opt/kalshi-trading
ORIGIN=/srv/kt-origin.git
OLD=/var/lib/kt/state
NEW=/var/lib/kt-exec/state
RECORD=$NEW/prodcheck.db
KEY=/etc/kt/exec/kalshi-exec.key
V=/run/kt-ci-venue
W=/var/tmp/kt-check-update-ci
T=KXHIGHNY-27JAN01-T50
LAYOUT_PY=/usr/local/lib/kt-admin/kt_layout.py
EXPECTED='{"book_side": "bid", "count": "1", "economic_limit": "0.05", "exchange_fee_model": "quadratic x1", "exchange_shard": 0, "expected_fee_at_limit": "0.003400", "fee_bound": "0.03", "max_payout": "1", "max_purchase_cost": "0.0500", "max_total_cost": "0.0800", "order": "IOC bid (YES-perspective) at 0.0500", "possible_loss": "0.0800", "side": "yes", "ticker": "KXHIGHNY-27JAN01-T50", "wire_price": "0.0500"}'
# The four lines 8665c1d's checker failed on the owner's migrated server (its lines 71, 91, 96 and 97).
LAYOUT4=$'FAIL  /etc/kt/exec is root\'s, readable by kt\nFAIL  /etc/kt/exec/env is root\'s, readable by kt\nFAIL  /var/lib/kt/state is private to kt\nFAIL  execution key file is the engine user\'s alone'

if [ "${GITHUB_ACTIONS:-}" != true ] || [ "$(id -u)" != 0 ]; then
    echo "check_update.sh: CI only, as root on a disposable machine (GITHUB_ACTIONS=true)" >&2; exit 2
fi
for p in /etc/kt /var/lib/kt /var/lib/kt-exec "$REPO" "$ORIGIN"; do
    [ ! -e "$p" ] || { echo "check_update.sh: $p exists: this may be a server; refusing" >&2; exit 2; }
done
! id -u kt >/dev/null 2>&1 || { echo "check_update.sh: the user kt exists: refusing" >&2; exit 2; }
WS=${GITHUB_WORKSPACE:?}
PY=${KT_CI_PYTHON:?the CI\'s Python 3.13 with the locked cryptography, for the fake exchange}
SELF=$(readlink -f "$0")
case "$CANDIDATE" in *[!0-9a-f]* | "") echo "check_update.sh: the target must be a full commit hash" >&2; exit 2 ;; esac
[ "${#CANDIDATE}" = 40 ] || { echo "check_update.sh: the target must be a full 40-character commit hash" >&2; exit 2; }
[ "$CANDIDATE" != "$BASE" ] || { echo "check_update.sh: the target is the installed commit itself" >&2; exit 2; }
if [ -n "$VIA" ]; then
    printf '%s' "$VIA" | grep -q -E '^[0-9a-f]{40}$' || { echo "check_update.sh: KT_UPDATE_VIA must be a full commit hash" >&2; exit 2; }
    [ "$VIA" != "$BASE" ] && [ "$VIA" != "$CANDIDATE" ] || { echo "check_update.sh: KT_UPDATE_VIA is the installed commit or the target" >&2; exit 2; }
fi
echo "installed: $BASE (migrated); requested target: $CANDIDATE${VIA:+; by way of $VIA}"
[ -n "${KT_UPDATE_TARGET:-}" ] || [ "$(git -c safe.directory='*' -C "$WS" rev-parse HEAD)" = "$CANDIDATE" ] \
    || { echo "check_update.sh: the checkout is not the commit under test" >&2; exit 2; }
cd /
mkdir -p "$W"
fail=0
ok()      { echo "  ok       $*"; }
bad()     { echo "  FAIL     $*"; fail=1; }
check()   { local what=$1; shift; if "$@"; then ok "$what"; else bad "$what"; fi; }
is()      { [ "$1" = "$2" ] || { echo "           (got: $1; expected: $2)"; return 1; }; }
not()     { ! "$@"; }
show()    { sed 's/^/           | /' "$1" | tail -n "${2:-25}"; }
head_()   { sudo -u kt-deploy -H git -C "$REPO" rev-parse HEAD; }
active()  { systemctl is-active "$1" 2>/dev/null; }
inv()     { systemctl show -p InvocationID --value kt.service; }
at()      { sudo -u kt-deploy -H git -C "$REPO" show "$1:$2"; }
sameas()  { cmp -s <(at "$1" "$3") "$2"; }                 # sameas COMMIT FILE SOURCE
venue()   { "$PY" -I -c 'import json, sys; s = json.load(open(sys.argv[1])); print(eval(sys.argv[2], {"s": s}))' "$V/state.json" "$1"; }
n_req()   { venue 'len(s["requests"])'; }
jf()      { "$PY" -I -c 'import json, sys
t = open(sys.argv[1]).read()
d = json.loads(t[t.index("{"):t.rindex("}") + 1])
print(eval(sys.argv[2], {"d": d, "json": json}))' "$1" "$2"; }
terms()   { jf "$1" 'json.dumps({k: v for k, v in d["terms"].items() if k not in ("category", "market_title", "payout", "fee_schedule_version")}, sort_keys=True)'; }
both_stops() { test -e "$OLD/STOP" -a -e "$NEW/STOP"; }
switch_off() { "$PY" -I -c 'import sys, tomllib; sys.exit(0 if tomllib.load(open("/etc/kt/local.toml", "rb"))["prodcheck"]["enabled"] is False else 1)'; }
MAP="/usr/local/bin/kt=deploy/bin/kt"
for n in kt-offline kt-emergency-stop kt-update kt-set-key kt-exec-key kt-server-check kt-scan-keys; do MAP="$MAP /usr/local/sbin/$n=deploy/bin/$n"; done
MAP="$MAP /usr/local/lib/kt-admin/kt_exec_key.py=deploy/admin/kt_exec_key.py"
for n in kt.service kt-strategy.socket kt-strategy@.service kt-shadow.service; do MAP="$MAP /etc/systemd/system/$n=deploy/systemd/$n"; done
MAP="$MAP /var/lib/kt-deploy/.ssh/known_hosts=deploy/etc/github_known_hosts /var/lib/kt-deploy/.ssh/config=deploy/etc/ssh_config"
MAP="$MAP /etc/systemd/journald.conf.d/kt.conf=deploy/systemd/journald-kt.conf"
SENDER_FILES="/usr/local/sbin/kt-exec-run=deploy/bin/kt-exec-run /usr/local/sbin/kt-pilot-start=deploy/bin/kt-pilot-start /etc/systemd/system/kt-exec-sender@.service=deploy/systemd/kt-exec-sender@.service"
NEWFILE="$LAYOUT_PY=deploy/admin/kt_layout.py"      # the candidate's alone: root's copy of the layout check
. "$(dirname "$SELF")/added.sh"                     # what later commits add beside these
GENERATED="/etc/chrony/sources.d/kt-aws.sources /etc/ssh/sshd_config.d/01-kt-hardening.conf /etc/apt/apt.conf.d/52kt-unattended-upgrades"
all_from() {        # all_from COMMIT PAIRS...: each installed file is that commit's own source
    local c=$1 pair rc=0; shift
    for pair in "$@"; do sameas "$c" "${pair%%=*}" "${pair#*=}" || { echo "           (${pair%%=*} is not ${c:0:7}'s ${pair#*=})"; rc=1; }; done
    return "$rc"
}
expected_changes() {  # expected_changes FROM TO: the installed files whose sources differ, and the new file if TO has it
    local pair out=""
    for pair in $MAP $SENDER_FILES; do
        sudo -u kt-deploy -H git -C "$REPO" diff --quiet "$1" "$2" -- "${pair#*=}" || out="$out ${pair%%=*}"
    done
    if at "$2" deploy/admin/kt_layout.py >/dev/null 2>&1; then     # root's copy of the layout check: new, or changed since FROM
        sudo -u kt-deploy -H git -C "$REPO" diff --quiet "$1" "$2" -- deploy/admin/kt_layout.py || out="$out $LAYOUT_PY"
    fi
    one_line $out $(added_by "$1" "$2")
}
snap() {            # owners, modes and contents of what the owner's server holds; users, units, folders' files
    {
        for p in /etc/kt /etc/kt/exec /etc/kt/local.toml /etc/kt/env /etc/kt/kalshi.key /etc/kt/exec/env "$KEY" \
                 /etc/kt/stage-b-record /var/lib/kt "$OLD" "$OLD/STOP" "$OLD/published" /var/lib/kt-exec "$NEW" "$NEW/STOP" "$REPO"; do
            stat -c '%a %U:%G %n' "$p"
        done
        for pair in $MAP $SENDER_FILES; do stat -c '%a %U:%G %n' "${pair%%=*}"; done
        sha256sum /etc/kt/local.toml /etc/kt/env /etc/kt/kalshi.key /etc/kt/exec/env "$KEY" /etc/kt/stage-b-record
        for pair in $MAP $SENDER_FILES; do sha256sum "${pair%%=*}"; done
        if [ -e "$LAYOUT_PY" ]; then stat -c '%a %U:%G %n' "$LAYOUT_PY"; sha256sum "$LAYOUT_PY"; else echo "absent $LAYOUT_PY"; fi
        stat -c 'mtime %Y %n' /etc/kt/stage-b-record
        id kt-exec
        getent passwd kt kt-deploy kt-strategy kt-exec | cut -d: -f1,6,7
        ls -A "$OLD" | grep -v -e '-wal$' -e '-shm$' -e '\.lock$' | sed 's/^/kt state: /'
        ls -A "$NEW" | grep -v -e '-wal$' -e '-shm$' -e '\.lock$' -e '^balance\.stamp$' | sed 's/^/sender state: /'
        ls /etc/systemd/system | grep -e '^kt' | sed 's|^|unit: /etc/systemd/system/|'
        added_snap
        for u in kt.service kt-strategy.socket kt-shadow.service; do echo "enabled $u $(systemctl is-enabled "$u" 2>/dev/null)"; done
        echo "enabled kt-exec-sender@ $(systemctl is-enabled kt-exec-sender@x.service 2>/dev/null)"
        for g in $GENERATED; do
            if [ -e "$g" ]; then stat -c '%a %U:%G %n' "$g"; sha256sum "$g"; else echo "absent $g"; fi
        done
    } 2>&1
}
changed_paths() { diff "$1" "$2" | grep '^[<>]' | awk '{print $NF}' | sort -u | tr '\n' ' ' | sed 's/ $//'; }
rows_as() {         # rows_as USER FOLDER: "ledger digest" for every table but the journal
    sudo -u "$1" -H /usr/bin/python3 -I -c '
import glob, hashlib, sqlite3, sys
for p in sorted(glob.glob(sys.argv[1] + "/*.db")):
    c = sqlite3.connect(f"file:{p}?mode=ro", uri=True)
    h = hashlib.sha256()
    for (t,) in c.execute("SELECT name FROM sqlite_master WHERE type = \"table\" AND name NOT IN (\"journal\", \"sqlite_sequence\") ORDER BY name"):
        for row in c.execute(f"SELECT * FROM \"{t}\" ORDER BY 1"):
            h.update(repr((t, row)).encode())
    c.close()
    print(p.rsplit("/", 1)[1], h.hexdigest()[:16])' "$2"
}
journal_as() {      # journal_as USER FOLDER: "ledger kind body" of every journal line
    sudo -u "$1" -H /usr/bin/python3 -I -c '
import glob, sqlite3, sys
for p in sorted(glob.glob(sys.argv[1] + "/*.db")):
    c = sqlite3.connect(f"file:{p}?mode=ro", uri=True)
    for kind, body in c.execute("SELECT kind, body FROM journal ORDER BY id"):
        print(p.rsplit("/", 1)[1], kind, body)
    c.close()' "$2"
}
records() { echo "kt:"; rows_as kt "$OLD"; echo "kt-exec:"; rows_as kt-exec "$NEW"; }
journals() { journal_as kt "$OLD"; journal_as kt-exec "$NEW"; }
only_disarms_since() {   # only_disarms_since FILE: the journals gained nothing but "disarm" lines that revoked nothing
    journals > "$W/journals.now"
    diff "$1" "$W/journals.now" | grep '^>' | sed 's/^> //' > "$W/journals.new"
    sed 's/^/           | /' "$W/journals.new" | sort | uniq -c | sed 's/^ */           /'
    ! grep -v -E '^[^ ]+ disarm \{"revoked": 0\}$' "$W/journals.new" | grep -q .
}
the_record() {           # the pointer names the sender's ledger, whose own marker says it is the record; not halted
    sudo -u kt-exec -H "$REPO/.venv/bin/python" -I -c '
import json, sys
from kalshi_trading import ledger as L
from kalshi_trading import stage_b_record as sbr
p = json.load(open("/etc/kt/stage-b-record"))
new = L.Ledger(sys.argv[1], readonly=True)
m = sbr.marker(new)
assert p["authoritative"] == sys.argv[1] and m and m["role"] == sbr.AUTHORITATIVE and m["id"] == p["id"], "not the record"
assert not new.halted(), "halted"
print("           the sender ledger is the record (pointer and marker agree); not halted")' "$RECORD"
}
old_superseded() {       # the engine user's ledger: marked superseded toward the sender's, with the migration's halt
    sudo -u kt -H "$REPO/.venv/bin/python" -I -c '
import sys
from kalshi_trading import ledger as L
from kalshi_trading import stage_b_record as sbr
old = L.Ledger(sys.argv[1], readonly=True)
m = sbr.marker(old)
assert m and m["role"] == sbr.SUPERSEDED and m["authoritative"] == "/var/lib/kt-exec/state/prodcheck.db", "not superseded"
assert old.halted() and old.halted().startswith("superseded by kt-exec-migrate "), "not halted by its migration"
print("           the engine ledger is superseded toward the sender ledger and halted by its migration")' "$OLD/prodcheck.db"
}
status_exec() {          # sudo kt-exec-run status: the sender's STOP set, nothing armed, unresolved or unreadable
    sudo kt-exec-run status > "$W/status-exec.json" 2> "$W/status-exec.err" || return 1
    "$PY" -I -c '
import json, sys
st = json.load(open(sys.argv[1]))
assert st["stop_switch"] is True, "STOP is not set"
assert not st["unreadable"], st["unreadable"]
for name, v in st["ledgers"].items():
    assert not v["armed_authorizations"] and not v["unresolved"], name
print("           the sender: STOP set; ledgers:", ", ".join(sorted(st["ledgers"])), "- nothing armed, nothing unresolved")' "$W/status-exec.json"
}
review() { sudo kt-exec-run prodcheck review --ticker "$T" --side yes --count 1 --limit 0.05 > "$1" 2>&1; }
armed() { sudo -u kt-exec -H "$REPO/.venv/bin/python" -I -c 'import sys
from kalshi_trading import ledger as L
print(len(L.Ledger(sys.argv[1], readonly=True).armed()))' "$RECORD"; }
no_witness() { [ ! -e "$NEW/stage-b.witness" ] && [ ! -e "$OLD/stage-b.witness" ]; }
at_rest() { both_stops && switch_off && is "$(armed)" 0 && no_witness; }
# A check's FAIL lines, each named by the start of its text (details in brackets and numbers left out). The clock line
# is left out: it moves with time on this runner. FAILED= and FAILED_CHECKS= count every FAIL line, the clock's too.
fails_of() { grep -E '^FAIL  ' "$1" | grep -v -i 'clock' | sed -E 's/ \(.*$//; s/[0-9]+/N/g' | sort; }
nfail() { grep -c '^FAIL  ' "$1"; }
# ended_as_checked RC FILE LAYOUT: the set-up's exit status and last line agree with the FAIL lines of its own final check
ended_as_checked() {
    local n; n=$(nfail "$2")
    grep -q "^kt-server-check: RESULT=$([ "$n" = 0 ] && echo pass || echo fail) FAILED=$n LAYOUT=$3$" "$2" \
        || { echo "           (the final check's own result line is not RESULT=... FAILED=$n LAYOUT=$3)"; return 1; }
    if [ "$n" = 0 ]; then
        is "$1 $(tail -n 1 "$2")" "0 kt-bootstrap: RESULT=healthy EXIT=0 FAILED_CHECKS=0 LAYOUT=$3"
    else
        is "$1 $(tail -n 1 "$2")" "4 kt-bootstrap: RESULT=unhealthy EXIT=4 FAILED_CHECKS=$n LAYOUT=$3"
    fi
}
layout_ok() {       # kt-server-check --layout: exit 0, no FAIL line, the layout named
    /usr/local/sbin/kt-server-check --layout > "$W/layout.out" 2>&1; local rc=$?
    is "$rc $(nfail "$W/layout.out") $(tail -n 1 "$W/layout.out")" "0 0 kt-server-check: RESULT=pass FAILED=0 LAYOUT=$1" || { show "$W/layout.out" 40; return 1; }
}
layout_fails() {    # layout_fails LAYOUT TEXT: --layout exits 1 naming LAYOUT, and one FAIL line holds TEXT
    /usr/local/sbin/kt-server-check --layout > "$W/neg.out" 2>&1; local rc=$?
    grep '^FAIL  ' "$W/neg.out" | sed 's/^/           | /'
    is "$rc $(tail -n 1 "$W/neg.out" | sed 's/FAILED=[0-9]*/FAILED=n/')" "1 kt-server-check: RESULT=fail FAILED=n LAYOUT=$1" \
        && grep '^FAIL  ' "$W/neg.out" | grep -q -F -e "$2"
}

echo "== 0. a local stand-in for GitHub: a bare copy holding every branch this job fetched, read as kt-deploy"
useradd --system --user-group --home-dir /var/lib/kt-deploy --no-create-home --shell /usr/sbin/nologin kt-deploy
install -d -o kt-deploy -g kt-deploy -m 700 /var/lib/kt-deploy /var/lib/kt-deploy/.ssh
git -c safe.directory='*' clone --quiet --bare "$WS" "$ORIGIN"
git -c safe.directory='*' -C "$WS" for-each-ref --format='%(refname:strip=3) %(objectname)' refs/remotes/origin | while read -r b h; do
    [ "$b" = HEAD ] || git -c safe.directory='*' -C "$ORIGIN" update-ref "refs/heads/$b" "$h"
done
chown -R kt-deploy:kt-deploy "$ORIGIN"
for c in "$OWNER_START" "$BASE" $VIA "$CANDIDATE"; do check "commit $c is in the stand-in" sudo -u kt-deploy -H git -C "$ORIGIN" cat-file -e "$c^{commit}"; done
check "the branch the server clones is there" sudo -u kt-deploy -H git -C "$ORIGIN" rev-parse --verify --quiet "refs/heads/$BRANCH"

echo "== 1. the owner's path: $OWNER_START installed and migrated by its own scripts"
if command -v setfacl > /dev/null; then setfacl -b -k /opt; fi      # the runner's /opt ACL (see update_path.sh)
chmod 755 /opt
install -d -o kt-deploy -g kt-deploy -m 755 "$REPO"
sudo -u kt-deploy -H git clone --quiet --branch "$BRANCH" "file://$ORIGIN" "$REPO"
sudo -u kt-deploy -H git -C "$REPO" -c advice.detachedHead=false checkout --quiet --detach "$OWNER_START"
bash "$REPO/deploy/bootstrap.sh" > "$W/install.out" 2>&1; rc=$?
check "b3e31b9's bootstrap.sh (exit $rc)" is "$rc" 0
[ "$rc" = 0 ] || { show "$W/install.out" 60; echo "FAILED: the installation itself"; exit 1; }
install -d -m 0700 /root/kt-ci-keys
"$PY" -I - /root/kt-ci-keys <<'PY'
import os, sys
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ed25519
for name in ("data", "exec"):
    fd = os.open(os.path.join(sys.argv[1], name + ".pem"), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as fh:
        fh.write(ed25519.Ed25519PrivateKey.generate().private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
print("  two disposable Ed25519 keys made here; only their public halves are given to the fake exchange")
PY
nohup "$PY" -I "$WS/tests/systemd/stage_b_venue.py" "$V" /root/kt-ci-keys/data.pem /root/kt-ci-keys/exec.pem > "$W/venue.log" 2>&1 &
VENUE_PID=$!
LOCK_PID=""
trap 'kill "$VENUE_PID" $LOCK_PID 2>/dev/null; true' EXIT
for _ in $(seq 1 100); do [ -s "$V/port" ] && break; sleep 0.1; done
[ -s "$V/port" ] || { show "$W/venue.log"; echo "FAIL the fake exchange did not start"; exit 1; }
# The builds before the candidate send their reads to the TRADING host, which Kalshi still answers during its
# transition to the read host (changelog, 24 December 2026). The stand-in does the same only while this file exists;
# it is removed before the candidate is judged, and from then on a read at the trading host is answered 421.
touch "$V/transition-reads"
install -m 0600 -o kt -g kt /root/kt-ci-keys/data.pem /etc/kt/kalshi.key              # as sudo kt-set-key leaves it
printf 'KALSHI_PROD_KEY_ID=ci-data-key\nKALSHI_PROD_PRIVATE_KEY_FILE=/etc/kt/kalshi.key\nKT_OFFLINE=1\nKT_TEST_VENUE=127.0.0.1:%s\nKT_TEST_VENUE_CA=%s\n' \
    "$(cat "$V/port")" "$V/ca.pem" > /etc/kt/env
chown root:kt /etc/kt/env && chmod 0640 /etc/kt/env
install -m 0600 -o kt -g kt /root/kt-ci-keys/exec.pem "$KEY"                       # as sudo kt-exec-key leaves it
printf 'KALSHI_PROD_EXEC_KEY_ID=ci-exec-key\nKALSHI_PROD_EXEC_PRIVATE_KEY_FILE=/etc/kt/exec/kalshi-exec.key\n' > /etc/kt/exec/env
chown root:kt /etc/kt/exec/env && chmod 0640 /etc/kt/exec/env
sed -i -e 's/^read_enabled = false /read_enabled = true  /' -e 's/^version = "unset"/version = "ci-stand-in"/' \
       -e 's/^membership_confirmed = false/membership_confirmed = true /' /etc/kt/local.toml
printf '\n# CI ONLY (tests/systemd/check_update.sh): a made-up fee row for the stand-in market: the 7%% quadratic rule.\n[[fees]]\nseries = "KXHIGHNY"\ntaker_rate = "0.07"\nsource = "CI stand-in, not the exchange'"'"'s schedule"\nas_of = "2026-12-01"\nverified = true\n' >> /etc/kt/local.toml
kt prod read-check --key data --ticker "$T" > "$W/a-old-data.out" 2>&1
check "Stage A of the data key as kt, before the migration" grep -q '^STAGE A: PASSED' "$W/a-old-data.out"
check "b3e31b9's kt-exec-migrate apply" bash "$REPO/deploy/admin/kt-exec-migrate" apply
printf '\n[pilot]\nsender_state_dir = "/var/lib/kt-exec/state"\npeer_user = "kt"\npeer_unit = "kt-shadow.service"\nsocket = "/run/kt-pilot/pilot.sock"\npublish_dir = "/var/lib/kt/state/published"\n' >> /etc/kt/local.toml
check "b3e31b9's kt-exec-migrate check" bash "$REPO/deploy/admin/kt-exec-migrate" check
check "the four paths as the owner observed them after the migration" is \
    "$(stat -c '%a %U:%G %n' "$OLD" /etc/kt/exec "$KEY" /etc/kt/exec/env | tr '\n' ';')" \
    "710 kt:kt $OLD;750 root:kt-exec /etc/kt/exec;600 root:root $KEY;640 root:kt-exec /etc/kt/exec/env;"
sudo kt-exec-run prod read-check --key data --ticker "$T" > "$W/a-data.out" 2>&1
check "Stage A, data key, through the sender's wrapper" grep -q '^STAGE A: PASSED' "$W/a-data.out"
sudo kt-exec-run prod read-check --key execution --ticker "$T" > "$W/a-exec.out" 2>&1
check "Stage A, execution key, through the sender's wrapper" grep -q '^STAGE A: PASSED' "$W/a-exec.out"

echo "== 2. December 25 reproduced: b3e31b9's kt-update to $BASE"
/usr/local/sbin/kt-update "$BASE" > "$W/base-update.out" 2>&1; rc=$?
grep -E '^FAIL  ' "$W/base-update.out" | sed 's/^/           | /'
check "sudo kt-update $BASE returned $rc" is "$rc" 0
check "  while its own last lines say checks FAILED" grep -q -E '^[0-9]+ CHECK\(S\) FAILED$' "$W/base-update.out"
check "  the four layout lines among them" is "$(fails_of "$W/base-update.out" | grep -F -x -f <(printf '%s\n' "$LAYOUT4"))" "$LAYOUT4"
check "  and no result line of any kind (8665c1d prints none)" not grep -q 'RESULT=' "$W/base-update.out"
check "HEAD is $BASE" is "$(head_)" "$BASE"
/usr/local/sbin/kt-server-check > "$W/check-base.out" 2>&1; rc=$?
check "8665c1d's kt-server-check alone: exit $rc" is "$rc" 1
check "  the same FAIL lines as the update showed" is "$(fails_of "$W/check-base.out")" "$(fails_of "$W/base-update.out")"
check "  its count line is the number of FAIL lines" grep -q -x "$(nfail "$W/check-base.out") CHECK(S) FAILED" "$W/check-base.out"
echo "  the FAIL lines this runner gives both commits, besides the four (the environment's: see the top of this file):"
comm -23 <(fails_of "$W/check-base.out") <(printf '%s\n' "$LAYOUT4") | sed 's/^/           | /'
check "8665c1d's kt-exec-migrate check passes on the same server" bash "$REPO/deploy/admin/kt-exec-migrate" check
check "both STOP switches set; Stage B off; no approval; no witness" at_rest
check "the record: the sender's ledger" the_record
check "the engine user's ledger: superseded and halted" old_superseded
n0=$(n_req)
review "$W/r-base.out"; rc=$?
check "8665c1d's review (exit $rc), as the owner ran it" is "$rc" 0
check "  reads only" is "$(venue "(len(s['requests']) - $n0 > 0, s['posts'])")" "(True, 0)"
snap > "$W/base.snap"; records > "$W/base.records"; journals > "$W/base.journals"

echo "== 3. 8665c1d's updater failing before the candidate (what it reports, what it leaves)"
inv0=$(inv)
/usr/local/sbin/kt-update 0000000000000000000000000000000000000000 > "$W/u-unknown.out" 2>&1; rc=$?
check "an unknown commit: exit $rc (git's), no result line" test "$rc" != 0 -a -z "$(grep 'RESULT=' "$W/u-unknown.out")"
check "  nothing changed: HEAD, the engine service (same invocation), the machine" \
    test "$(head_)" = "$BASE" -a "$(inv)" = "$inv0" -a -z "$(changed_paths "$W/base.snap" <(snap))"
sudo -u kt-deploy -H touch "$REPO/.git/index.lock"                 # a git command that never finished
/usr/local/sbin/kt-update "$CANDIDATE" > "$W/u-lock.out" 2>&1; rc=$?
show "$W/u-lock.out" 6
check "a checkout that cannot be made: exit $rc, no result line" test "$rc" != 0 -a -z "$(grep 'RESULT=' "$W/u-lock.out")"
check "  it left: HEAD unchanged, the engine service STOPPED, both STOP switches set" \
    test "$(head_)" = "$BASE" -a "$(active kt.service)" != active -a -e "$OLD/STOP" -a -e "$NEW/STOP"
check "  every ledger's records unchanged" is "$(records)" "$(cat "$W/base.records")"
rm -f "$REPO/.git/index.lock"
systemctl start kt-strategy.socket kt.service
check "recovered by hand: the lock removed, the services started again (STOP stays set)" test "$(active kt.service)" = active -a -e "$OLD/STOP"
cp "$W/base.snap" "$W/from.snap"
makes_key_holders() { at "$1" deploy/admin/kt_layout.py 2>/dev/null | grep '^KEY_HOLDERS = "kt-sender"' > /dev/null; }   # does that commit's set-up make the group?
no_key_holders_group() { ! getent group kt-sender > /dev/null; }
key_holders_alone() {   # the group kt-sender exists and has no member; kt-exec is not in it
    local g; g=$(getent group kt-sender) || { echo "           (there is no group kt-sender)"; return 1; }
    is "$(echo "$g" | cut -d: -f4)" "" && ! id -nG kt-exec | tr ' ' '\n' | grep -q -x kt-sender
}
check "  no group kt-sender on 8665c1d" no_key_holders_group

if [ -n "$VIA" ]; then
    echo "== 3b. THE HOP: 8665c1d's kt-update to $VIA (no force flag, no armed override)"
    /usr/local/sbin/kt-update "$VIA" > "$W/via-update.out" 2>&1; rc=$?
    tail -n 6 "$W/via-update.out" | sed 's/^/           | /'
    check "sudo kt-update $VIA: exit $rc and its last line, as its own final check says" ended_as_checked "$rc" "$W/via-update.out" migrated
    check "  the four layout lines are gone, and every other FAIL line is as it was on 8665c1d" \
        is "$(fails_of "$W/via-update.out")" "$(comm -23 <(fails_of "$W/check-base.out") <(printf '%s\n' "$LAYOUT4"))"
    check "HEAD is $VIA" is "$(head_)" "$VIA"
    check "kt-server-check --layout: passes, migrated" layout_ok migrated
    check "  every installed file is ${VIA:0:7}'s own" all_from "$VIA" $MAP $SENDER_FILES "$NEWFILE"
    check "every ledger's records unchanged" is "$(records)" "$(cat "$W/base.records")"
    check "  the journals gained only the restarts' \"disarm\" lines (nothing revoked)" only_disarms_since "$W/base.journals"
    check "both STOP switches set; Stage B off; no approval; no witness" at_rest
    check "the record: the sender's ledger, not halted" the_record
    check "the engine user's ledger: superseded and halted" old_superseded
    if makes_key_holders "$VIA"; then
        check "  the group kt-sender: made by ${VIA:0:7}'s set-up, with no member" key_holders_alone
    else
        check "  still no group kt-sender (${VIA:0:7} knows none)" no_key_holders_group
    fi
    snap > "$W/from.snap"
fi

echo "== 4. THE FIRST UPGRADE: ${FROM:0:7}'s kt-update to $CANDIDATE (no force flag, no armed override)"
journals > "$W/before-update.journals"
/usr/local/sbin/kt-update "$CANDIDATE" > "$W/update.out" 2>&1; rc=$?
tail -n 8 "$W/update.out" | sed 's/^/           | /'
check "sudo kt-update $CANDIDATE: exit $rc and its last line, as its own final check says" ended_as_checked "$rc" "$W/update.out" migrated
check "  the four layout lines are gone, and every other FAIL line is as it was on 8665c1d" \
    is "$(fails_of "$W/update.out")" "$(comm -23 <(fails_of "$W/check-base.out") <(printf '%s\n' "$LAYOUT4"))"
check "  the last line is the candidate's set-up's, passed on by the installed updater" grep -q '^kt-bootstrap: RESULT=' <(tail -n 1 "$W/update.out")
check "HEAD is the requested target" is "$(head_)" "$CANDIDATE"
check "  and the checkout has no change of its own" sudo -u kt-deploy -H git -C "$REPO" diff --quiet HEAD
/usr/local/sbin/kt-server-check > "$W/check-cand.out" 2>&1; rc=$?
check "kt-server-check alone (the independent check): exit $rc, its result line" \
    is "$rc $(tail -n 1 "$W/check-cand.out")" "$([ "$(nfail "$W/check-cand.out")" = 0 ] && echo "0 kt-server-check: RESULT=pass FAILED=0 LAYOUT=migrated" || echo "1 kt-server-check: RESULT=fail FAILED=$(nfail "$W/check-cand.out") LAYOUT=migrated")"
check "  the same FAIL lines as the update's own final check" is "$(fails_of "$W/check-cand.out")" "$(fails_of "$W/update.out")"
check "kt-server-check --layout: passes, migrated" layout_ok migrated
for line in "PASS  /var/lib/kt/state 710 kt:kt (migrated:" "PASS  /etc/kt/exec 750 root:kt-exec (migrated:" \
            "PASS  /etc/kt/exec/kalshi-exec.key 600 root:root (migrated:" "PASS  /etc/kt/exec/env 640 root:kt-exec (migrated:" \
            "PASS  the engine's user kt cannot read the execution key" "PASS  the engine's user kt cannot read the execution key's settings" \
            "PASS  the sender's user cannot read the key file itself" "PASS  the sender's user reads the execution key's settings" \
            "PASS  the user kt-strategy cannot read the execution key" "PASS  the user kt-deploy cannot read the execution key" \
            "PASS  /usr/local/sbin/kt-exec-run is the checkout's own" "PASS  the isolated sender (kt-exec): unresolved orders: 0"; do
    check "  $line" grep -q -F -e "$line" "$W/layout.out"
done
snap > "$W/cand.snap"; records > "$W/cand.records"
WANT=$(expected_changes "$FROM" "$CANDIDATE")
echo "  the installed files whose sources differ, and the new file: $WANT"
check "only those changed (owners, modes and contents of everything else, users, units: as on ${FROM:0:7})" \
    is "$(changed_paths "$W/from.snap" "$W/cand.snap")" "$WANT"
if makes_key_holders "$CANDIDATE"; then
    check "  the group kt-sender: there after the update, with no member (kt-exec's own groups as they were)" key_holders_alone
fi
check "  every installed file is the candidate's own" all_from "$CANDIDATE" $MAP $SENDER_FILES "$NEWFILE" $(added_of "$CANDIDATE")
check "  the watcher is off and no permission is in force: nobody has turned it on or given one" added_off
check "  root's copy of the layout check: 0644 root:root" is "$(stat -c '%a %U:%G' "$LAYOUT_PY")" "644 root:root"
check "  the migration was not run again: the pointer's bytes and time, the folders and the markers as they were" \
    test "$(grep -e stage-b-record -e '/var/lib/kt-exec' "$W/base.snap")" = "$(grep -e stage-b-record -e '/var/lib/kt-exec' "$W/cand.snap")"
check "every ledger's records unchanged (kt's and the sender's)" is "$(cat "$W/cand.records")" "$(cat "$W/base.records")"
check "  the journals gained only the restarts' \"disarm\" lines (nothing revoked)" only_disarms_since "$W/base.journals"
check "/etc/kt/local.toml kept (contents, owner, mode); Stage B off" sh -c "grep ' /etc/kt/local.toml\$' '$W/base.snap' | sort > '$W/a'; grep ' /etc/kt/local.toml\$' '$W/cand.snap' | sort > '$W/b'; cmp -s '$W/a' '$W/b'"
check "  Stage B switched off" switch_off
check "both STOP switches set; no approval; no witness" at_rest
check "the record: still the sender's ledger, not halted" the_record
check "the engine user's ledger: still superseded and halted" old_superseded
check "the candidate's kt-exec-migrate check" bash "$REPO/deploy/admin/kt-exec-migrate" check
check "sudo kt-exec-run status" status_exec
check "kt.service active again; the sender's unit not running, never enabled" \
    test "$(active kt.service)" = active -a -z "$(systemctl list-units --no-legend 'kt-exec-sender@*' 2>/dev/null)"
check "the older builds' reads named the trading host, answered as Kalshi does during its transition" \
    test "$(venue 's["reads_at_the_trading_host"]')" -gt 0 -a "$(venue 'len(s["misrouted"])')" = 0
rm -f "$V/transition-reads"                  # the candidate is judged strictly: a read at the trading host is a 421
R1=$(records); n0=$(n_req); t0=$(venue 's["reads_at_the_trading_host"]')
review "$W/r-cand.out"; rc=$?
check "the review through the installed wrapper (exit $rc)" is "$rc" 0
check "  every read of it named the READ host; none went to the trading host; nothing misrouted" \
    is "$(venue "(sorted({r['host'] for r in s['routes'][$n0:]}), s['reads_at_the_trading_host'] - $t0, len(s['misrouted']))")" "(['external-api-read.kalshi.com'], 0, 0)"
check "  the owner's figures: expected fee 0.003400, reservation 0.03, ceiling 0.0800" is "$(terms "$W/r-cand.out")" "$EXPECTED"
check "  REVIEW ONLY, nothing stored" grep -q '^REVIEW ONLY: IOC bid (YES-perspective) at 0.0500' "$W/r-cand.out"
check "  ten reads (the last two: the exchange's own status, the balance on the market's exchange shard), no order" is "$(venue "(len(s['requests']) - $n0, s['posts'])")" "(10, 0)"
check "  no approval, intent, reservation or witness: every record unchanged" test "$(armed)" = 0 -a "$(records)" = "$R1"
check "  no witness line" no_witness

echo "== 4b. A MAINTENANCE RESTART of the engine service on the candidate (the owner's step; no other command)"
journals > "$W/before-restart.journals"; I0=$(inv); R2=$(records)
systemctl restart kt.service; rc=$?
check "systemctl restart kt.service: exit $rc" is "$rc" 0
check "  a new run of the service, and active" test "$(inv)" != "$I0" -a "$(active kt.service)" = active
check "  the journals gained only \"disarm\" lines (nothing revoked)" only_disarms_since "$W/before-restart.journals"
check "  and it did disarm: at least one such line" grep -q -E '^[^ ]+ disarm \{"revoked": 0\}$' "$W/journals.new"
check "  every ledger's records unchanged (kt's and the sender's)" is "$(records)" "$R2"
check "  Stage B switched off" switch_off
check "  both STOP switches set; no approval; no witness" at_rest
check "  the record: still the sender's ledger, not halted" the_record
check "  the engine user's ledger: still superseded and halted" old_superseded
check "  the sender's unit not running, never enabled" \
    test -z "$(systemctl list-units --no-legend 'kt-exec-sender@*' 2>/dev/null)" -a "$(systemctl is-enabled kt-exec-sender@x.service 2>/dev/null)" != enabled
/usr/local/sbin/kt-server-check > "$W/check-restart.out" 2>&1; rc=$?
check "  kt-server-check after it: exit $rc, its result line" \
    is "$rc $(tail -n 1 "$W/check-restart.out")" "$([ "$(nfail "$W/check-restart.out")" = 0 ] && echo "0 kt-server-check: RESULT=pass FAILED=0 LAYOUT=migrated" || echo "1 kt-server-check: RESULT=fail FAILED=$(nfail "$W/check-restart.out") LAYOUT=migrated")"
check "  the same result line as the independent check after the update" is "$(tail -n 1 "$W/check-restart.out")" "$(tail -n 1 "$W/check-cand.out")"
check "  the same FAIL lines as after the update" is "$(fails_of "$W/check-restart.out")" "$(fails_of "$W/update.out")"
check "  sudo kt-exec-run status" status_exec

echo "== 4c. THE OFFLINE MODEL SANDBOX on the candidate: sudo kt-offline, under systemd (user kt, no network, keys hidden)"
# No model is imported on this machine (the private handoff never reaches CI): what runs is the launcher, the
# one-off unit it asks systemd for, and the engine's model check inside it, which must refuse and write nothing.
R3=$(records)
/usr/local/sbin/kt-offline model-check > "$W/offline.out" 2>&1; rc=$?
check "sudo kt-offline model-check: exit $rc, refused: no approved model" \
    is "$rc $(grep -c '^MODEL CHECK: FAIL' "$W/offline.out") $(grep -c '^FAIL: no approved model' "$W/offline.out")" "1 1 1" || show "$W/offline.out"
check "  it ran as a unit of its own, now gone (--collect)" test -z "$(systemctl list-units --all --no-legend 'kt-offline-*' 2>/dev/null)"
check "  every ledger's records unchanged" is "$(records)" "$R3"
check "  both STOP switches set; no approval; no witness" at_rest

echo "== 5. one broken fixture per affected path; each restored by hand, then the check passes again"
check "the layout check itself changed nothing" is "$(changed_paths "$W/cand.snap" <(snap))" ""
neg() {             # neg WHAT LAYOUT TEXT BREAK RESTORE
    eval "$4"
    check "$1: FAILS" layout_fails "$2" "$3"
    eval "$5"
    check "  restored: passes again" layout_ok migrated
}
neg "/var/lib/kt/state 0700 (the original mode)" migrated "/var/lib/kt/state is 700 kt:kt; the migrated layout wants 710 kt:kt" \
    "chmod 0700 $OLD" "chmod 0710 $OLD"
neg "/etc/kt/exec group kt (the original group)" migrated "/etc/kt/exec is 750 root:kt; the migrated layout wants 750 root:kt-exec" \
    "chgrp kt /etc/kt/exec" "chgrp kt-exec /etc/kt/exec"
neg "the execution key kt:kt (the original owner)" migrated "$KEY is 600 kt:kt; the migrated layout wants 600 root:root" \
    "chown kt:kt $KEY" "chown root:root $KEY"
neg "/etc/kt/exec/env group kt (the original group)" migrated "/etc/kt/exec/env is 640 root:kt; the migrated layout wants 640 root:kt-exec" \
    "chgrp kt /etc/kt/exec/env" "chgrp kt-exec /etc/kt/exec/env"
neg "the execution key readable by all" migrated "$KEY is 644 root:root" "chmod 0644 $KEY" "chmod 0600 $KEY"
cp -a /usr/local/sbin/kt-exec-run "$W/kt-exec-run.bak"
neg "a stale installed wrapper" migrated "/usr/local/sbin/kt-exec-run differs from the checkout's deploy/bin/kt-exec-run: a stale copy" \
    "printf '# an older copy\n' >> /usr/local/sbin/kt-exec-run" "cp -a $W/kt-exec-run.bak /usr/local/sbin/kt-exec-run"
cp -a /etc/kt/stage-b-record "$W/pointer.bak"
neg "a malformed record pointer" unknown "is not what the migration writes" \
    "printf 'not json' > /etc/kt/stage-b-record" "cp -a $W/pointer.bak /etc/kt/stage-b-record"
neg "the sender's unit missing" mixed "kt-exec-sender@.service is missing" \
    "mv /etc/systemd/system/kt-exec-sender@.service $W/unit.bak" "mv $W/unit.bak /etc/systemd/system/kt-exec-sender@.service"
check "after the broken fixtures: the machine as it was" is "$(changed_paths "$W/cand.snap" <(snap))" ""
check "  every record unchanged" is "$(records)" "$R1"

echo "== 6. a FAILED FINAL CHECK, and the candidate's own updater refusing and stopping part-way"
chown kt:kt "$KEY"
bash "$REPO/deploy/bootstrap.sh" > "$W/rerun-bad.out" 2>&1; rc=$?
tail -n 8 "$W/rerun-bad.out" | sed 's/^/           | /'
check "the set-up with a broken key owner: exit $rc, unhealthy, every FAIL counted" ended_as_checked "$rc" "$W/rerun-bad.out" migrated
check "  one FAIL line more than after the update, and it is the key's" \
    is "$(comm -13 <(fails_of "$W/update.out") <(fails_of "$W/rerun-bad.out"))" "FAIL  $KEY is N kt:kt; the migrated layout wants N root:root"
check "  unmistakable: the banner says not healthy" grep -q '^THE SET-UP FINISHED, BUT THIS SERVER IS NOT HEALTHY' "$W/rerun-bad.out"
check "  nothing repaired, retried or rolled back: the key is still kt's" is "$(stat -c '%U:%G' "$KEY")" "kt:kt"
check "  both STOP switches set; no approval" at_rest
chown root:root "$KEY"
bash "$REPO/deploy/bootstrap.sh" > "$W/rerun.out" 2>&1; rc=$?
check "restored by hand, the set-up again: exit $rc, as its check says" ended_as_checked "$rc" "$W/rerun.out" migrated
check "  the same FAIL lines as after the update" is "$(fails_of "$W/rerun.out")" "$(fails_of "$W/update.out")"
check "  the machine as after the update" is "$(changed_paths "$W/cand.snap" <(snap))" ""
inv1=$(inv)
/usr/local/sbin/kt-update 0000000000000000000000000000000000000000 > "$W/c-unknown.out" 2>&1; rc=$?
check "the candidate's updater, an unknown commit: refused, nothing changed" \
    is "$rc $(tail -n 1 "$W/c-unknown.out")" "3 kt-update: RESULT=refused EXIT=3 (nothing was changed)"
check "  HEAD and the engine service (same invocation) as they were" test "$(head_)" = "$CANDIDATE" -a "$(inv)" = "$inv1"
sudo -u kt-deploy -H touch "$REPO/.git/index.lock"
/usr/local/sbin/kt-update "$FROM" > "$W/c-lock.out" 2>&1; rc=$?
tail -n 6 "$W/c-lock.out" | sed 's/^/           | /'
check "the candidate's updater, a checkout that cannot be made: incomplete" is "$rc $(tail -n 1 "$W/c-lock.out")" "5 kt-update: RESULT=incomplete EXIT=5"
check "  it left: HEAD unchanged, the engine service stopped, both STOP switches set" \
    test "$(head_)" = "$CANDIDATE" -a "$(active kt.service)" != active -a -e "$OLD/STOP" -a -e "$NEW/STOP"
rm -f "$REPO/.git/index.lock"
bash "$REPO/deploy/bootstrap.sh" > "$W/rerun2.out" 2>&1; rc=$?
check "recovery: the set-up of the checked-out code run again (exit $rc, as its check says)" ended_as_checked "$rc" "$W/rerun2.out" migrated
check "  the machine as after the update; the services back" test -z "$(changed_paths "$W/cand.snap" <(snap))" -a "$(active kt.service)" = active

echo "== 7. the code-only rollback to $FROM, with the candidate's updater"
/usr/local/sbin/kt-update "$FROM" > "$W/rollback.out" 2>&1; rc=$?
if [ "$FROM" = "$BASE" ]; then
    check "sudo kt-update $BASE: exit $rc: 8665c1d's set-up hides its failing check again" is "$rc" 0
    check "  its own lines show the four layout FAILs again" is "$(fails_of "$W/rollback.out" | grep -F -x -f <(printf '%s\n' "$LAYOUT4"))" "$LAYOUT4"
else
    check "sudo kt-update $FROM: exit $rc and its last line, as its own final check says" ended_as_checked "$rc" "$W/rollback.out" migrated
    check "  the same FAIL lines as before the update (this runner's own)" is "$(fails_of "$W/rollback.out")" "$(fails_of "$W/via-update.out")"
fi
check "HEAD is ${FROM:0:7} again" is "$(head_)" "$FROM"
# What FROM's set-up does not put back: 8665c1d's refreshes only kt-exec-run of the sender's files (kt-pilot-start and
# the sender's unit are its migration's alone), and never installs root's copy of the layout check. Listed from the
# commits themselves, never by name: each file of the candidate's whose source differs from FROM's.
LEFT=""
if ! at "$FROM" deploy/admin/kt_layout.py > /dev/null 2>&1; then LEFT="$LAYOUT_PY"; fi
if [ "$FROM" = "$BASE" ]; then
    for pair in /usr/local/sbin/kt-pilot-start=deploy/bin/kt-pilot-start /etc/systemd/system/kt-exec-sender@.service=deploy/systemd/kt-exec-sender@.service; do
        sudo -u kt-deploy -H git -C "$REPO" diff --quiet "$FROM" "$CANDIDATE" -- "${pair#*=}" || LEFT="$LEFT ${pair%%=*}"
    done
fi
LEFT=$(one_line $LEFT $(added_left "$FROM" "$CANDIDATE"))
echo "  what differs from the machine before the update: $(changed_paths "$W/from.snap" <(snap))"
check "LEFT BEHIND by a checkout alone: ${LEFT:-nothing} (what ${FROM:0:7}'s set-up does not install)" \
    is "$(changed_paths "$W/from.snap" <(snap))" "$LEFT"
if [ "$FROM" = "$BASE" ]; then
    # The owner's rollback steps put them back from the rolled-back checkout, as root, then reload systemd.
    for pair in /usr/local/sbin/kt-pilot-start=deploy/bin/kt-pilot-start; do
        install -m 0755 -o root -g root "$REPO/${pair#*=}" "${pair%%=*}"
    done
    install -m 0644 -o root -g root "$REPO/deploy/systemd/kt-exec-sender@.service" /etc/systemd/system/kt-exec-sender@.service
    systemctl daemon-reload
    check "  put back by hand from the rolled-back checkout: then only root's copy of the layout check and the candidate's additions differ" \
        is "$(changed_paths "$W/from.snap" <(snap))" "$(one_line "$LAYOUT_PY" $(added_left "$FROM" "$CANDIDATE"))"
fi
check "  every installed file is ${FROM:0:7}'s" all_from "$FROM" $MAP $SENDER_FILES
if makes_key_holders "$CANDIDATE"; then
    check "  the group kt-sender still in place, with no member" key_holders_alone
fi
check "  every ledger's records unchanged" is "$(records)" "$(cat "$W/base.records")"
check "  the journals gained only \"disarm\" lines since 8665c1d (nothing revoked)" only_disarms_since "$W/base.journals"
check "  both STOP switches set; Stage B off; no approval" at_rest
check "  ${FROM:0:7}'s kt-exec-migrate check" bash "$REPO/deploy/admin/kt-exec-migrate" check
check "  sudo kt-exec-run status" status_exec

echo "== 8. an INTERRUPTED update: ${FROM:0:7}'s updater, the candidate's set-up stopped while it waits for apt"
"$PY" -I -c 'import fcntl, os, sys, time
f = open("/var/lib/apt/lists/lock", "a")
fcntl.lockf(f, fcntl.LOCK_EX)
open(sys.argv[1], "w").write("held\n")
time.sleep(900)' "$W/apt-lock" &
LOCK_PID=$!
for _ in $(seq 1 50); do [ -s "$W/apt-lock" ] && break; sleep 0.2; done
setsid /usr/local/sbin/kt-update "$CANDIDATE" > "$W/interrupted.out" 2>&1 &
UPD=$!
for _ in $(seq 1 600); do grep -q 'trying again in 20 s' "$W/interrupted.out" && break; sleep 0.5; done
check "the set-up is waiting for the package system (the lock is held)" grep -q 'trying again in 20 s' "$W/interrupted.out"
kill -TERM -- "-$UPD"
wait "$UPD"; rc=$?
kill "$LOCK_PID" 2>/dev/null; wait "$LOCK_PID" 2>/dev/null; LOCK_PID=""
tail -n 9 "$W/interrupted.out" | sed 's/^/           | /'
check "SIGTERM: exit $rc, incomplete, at the packages step" is "$rc $(tail -n 1 "$W/interrupted.out")" "5 kt-bootstrap: RESULT=incomplete EXIT=5 STEP=packages"
check "  unmistakable: it says it stopped part-way, interrupted" grep -q '^THE SET-UP STOPPED PART-WAY (step packages, interrupted by SIGTERM)' "$W/interrupted.out"
check "  it left: the candidate checked out, the engine service stopped, both STOP switches set" \
    test "$(head_)" = "$CANDIDATE" -a "$(active kt.service)" != active -a -e "$OLD/STOP" -a -e "$NEW/STOP"
check "  every ledger's records unchanged; no approval" test "$(records)" = "$(cat "$W/base.records")" -a "$(armed)" = 0
check "  the migration's record untouched" bash "$REPO/deploy/admin/kt-exec-migrate" check
bash "$REPO/deploy/bootstrap.sh" > "$W/recover.out" 2>&1; rc=$?
check "recovery: the set-up run again by hand (exit $rc, as its check says)" ended_as_checked "$rc" "$W/recover.out" migrated
check "  the same FAIL lines as after the first upgrade" is "$(fails_of "$W/recover.out")" "$(fails_of "$W/update.out")"
check "  the machine exactly as after the first upgrade" is "$(changed_paths "$W/cand.snap" <(snap))" ""
check "  kt-server-check --layout passes" layout_ok migrated
check "  the services back" is "$(active kt.service)" active

echo "== 8b. THE PILOT'S GATES on the candidate, read by the installed engine as the owner reads them (files only)"
# `kt pilot gates` opens the engine's control ledger, and makes an empty one where there is none: it is named apart.
HAD_CONTROL=$([ -e "$OLD/control.db" ] && echo "was there" || echo "is new")
R8=$(records | grep -v '^control\.db '); n8=$(n_req)
/usr/local/bin/kt pilot gates > "$W/gates.out" 2>&1; rc=$?
cut -c1-150 "$W/gates.out" | sed 's/^/           | /'
check "kt pilot gates: exit $rc, and its first line" is "$rc $(head -n 1 "$W/gates.out")" "1 PILOT: BLOCKED, disarmed"
# This machine's processes start offline (KT_OFFLINE=1 in /etc/kt/env, for the stand-in venue), where the old acknowledgment
# could still open: the line names it first. On the owner's server, where it opens nothing, it does not (tests/test_permissions.py).
for line in "  - release: BTC modes are sealed: no owner acknowledgment that the official read occurred; and no permission is in force for it (kt permit status): visible paper: none is on record; the pilot: none is on record" \
            "  - model: Strategy A artifact not imported and approved" \
            "  - parity: replay equivalence with the reference is not verified" "  - input options: BLOCKED" "  - input warmup: BLOCKED" \
            "  - shadow: no record of healthy shadow operation" "  - spot history: no spot-minute record exists" \
            "  - safety: no record of a passing safety-test run for this build" "  - account: not reconciled" \
            "  - stage B: not judged here" "  - config: pilot.enabled is false"; do
    check "  $line" grep -q -F -e "$line" "$W/gates.out"
done
check "  [pilot] enabled is ABSENT from /etc/kt/local.toml, as on the owner's server: that is what reads as off" \
    "$PY" -I -c 'import sys, tomllib; sys.exit(0 if "enabled" not in tomllib.load(open("/etc/kt/local.toml", "rb")).get("pilot", {}) else 1)'
check "  the installed build: the Coinbase exception not adopted, the options adapter disabled, its host blocked" \
    sudo -u kt -H "$REPO/.venv/bin/python" -I -c 'from kalshi_trading.modes import series, warmup
from kalshi_trading.strategy_a import deribit
assert warmup.ADOPTED is False and deribit.ENABLED is False and series.options_enabled() is False
assert deribit.HOST in series.sources.BLOCKED_HOSTS'
check "  no request left the machine for it" is "$(n_req)" "$n8"
check "  every other ledger's records unchanged (the engine's control ledger $HAD_CONTROL)" is "$(records | grep -v '^control\.db ')" "$R8"
check "  both STOP switches set; Stage B off; no approval; no witness" at_rest
check "  kt.service still active; the sender's unit not running" \
    test "$(active kt.service)" = active -a -z "$(systemctl list-units --no-legend 'kt-exec-sender@*' 2>/dev/null)"

echo "== 9. at the end"
check "both STOP switches set; Stage B off; no approval; no witness" at_rest
check "the record: the sender's ledger, not halted" the_record
check "the engine user's ledger: superseded and halted" old_superseded
check "no order was ever sent" is "$(venue 's["posts"]')" 0
not_override=$(grep -v '^\s*#' "$SELF" | grep -c -e '--even-if-''armed' -e '--fo''rce' || true)
check "this script never used the armed override or a force flag" is "$not_override" 0
check "the migration's apply ran once, before 8665c1d" is "$(grep -v '^\s*#' "$SELF" | grep -c 'kt-exec-migrate" ''apply')" 1

if [ "$fail" = 0 ]; then
    echo "PASSED: the owner's path reproduced (8665c1d's update returned 0 with the four layout FAILs; its check 1);"
    echo "        ${FROM:0:7}'s kt-update to $CANDIDATE reported the candidate's result (unhealthy only for"
    echo "        this runner's own lines, which 8665c1d fails alike), the four layout lines gone; broken fixtures FAIL;"
    echo "        a failed final check, a refusal, a part-way stop and an interruption each said so; recovered; rolled back"
else
    echo "FAILED (see the lines marked FAIL)"
fi
exit "$fail"
