#!/usr/bin/env bash
# The disarmed code-only update from an ALREADY MIGRATED b3e31b9 to the review candidate, and back, on a DISPOSABLE
# machine. CI ONLY (job review-update).
#
#   1. install b3e31b9 as docs/SERVER_SETUP.md step 5 does (cloned as kt-deploy, that commit, its own bootstrap.sh)
#   2. the owner's state: disposable keys where sudo kt-set-key and kt-exec-key put theirs, reads on, Stage B OFF, a
#      verified fee row; both keys' Stage A as kt (the old record); then b3e31b9's OWN migration (plan, apply, the
#      [pilot] lines, check) and both keys' Stage A through b3e31b9's kt-exec-run: the owner's server as reported
#   3. b3e31b9 refuses the disabled preview with the owner's text, and has no review command
#   4. the update to the CANDIDATE with the INSTALLED updater (b3e31b9's kt-update), never the armed override; the
#      migration is NOT run again: the candidate's bootstrap puts its own kt-exec-run in place because the record
#      pointer names the sender's ledger. Every check before and after; the review through the installed wrapper.
#   5. the code-only rollback to b3e31b9; the wrapper the candidate installed STAYS (b3e31b9's bootstrap does not
#      install it: the deployment gap), and so does each other sender file of the candidate's whose source differs
#      from b3e31b9's (kt-pilot-start, the sender's unit: listed from the commits, never by name); the commands that
#      put b3e31b9's back; then exactly as migrated.
#
# REAL: systemd (PID 1), apt, the users, both commits' own bootstrap.sh and kt-update, b3e31b9's kt-exec-migrate, the
# pinned uv and Python, the hash-locked environments, the units and their restarts, sudo with Ubuntu's own rules.
# STAND-INS: GitHub and the read-only deploy key (a bare copy of this repository in /srv holding every branch the job
# fetched, read as kt-deploy over file://); the exchange (tests/systemd/stage_b_venue.py on 127.0.0.1 over TLS, two
# disposable keys made here); /etc/kt/env's offline test-venue settings (the engine honours them only offline).
# NOT HERE: Lightsail, the real deploy key and credentials, the real exchange, a preview with Stage B on, an order.
# Never printed: an approval phrase, a run id, a key id, a key fingerprint or an account string.
set -uo pipefail
export LC_ALL=C              # one collation for every sort and comparison below

BASE=b3e31b99a6e40ec4dc4da69d13602c085275182a        # the installed commit, already migrated (owner's report)
CANDIDATE=${KT_UPDATE_TARGET:-${GITHUB_SHA:-}}       # the commit CI is testing, or a pinned full hash; never a branch
BRANCH=claude/loving-mccarthy-f251ue                  # the branch SERVER_SETUP.md step 5 clones
REPO=/opt/kalshi-trading
ORIGIN=/srv/kt-origin.git
OLD=/var/lib/kt/state
NEW=/var/lib/kt-exec/state
RECORD=$NEW/prodcheck.db
V=/run/kt-ci-venue
W=/var/tmp/kt-review-update-ci
T=KXHIGHNY-27JAN01-T50
DISABLED="REFUSED: the Stage B production order test is disabled (prodcheck.enabled is false in config)."
EXPECTED='{"book_side": "bid", "count": "1", "economic_limit": "0.05", "exchange_fee_model": "quadratic x1", "exchange_shard": 0, "expected_fee_at_limit": "0.003400", "fee_bound": "0.03", "max_payout": "1", "max_purchase_cost": "0.0500", "max_total_cost": "0.0800", "order": "IOC bid (YES-perspective) at 0.0500", "possible_loss": "0.0800", "side": "yes", "ticker": "KXHIGHNY-27JAN01-T50", "wire_price": "0.0500"}'

if [ "${GITHUB_ACTIONS:-}" != true ] || [ "$(id -u)" != 0 ]; then
    echo "review_update.sh: CI only, as root on a disposable machine (GITHUB_ACTIONS=true)" >&2; exit 2
fi
for p in /etc/kt /var/lib/kt /var/lib/kt-exec "$REPO" "$ORIGIN"; do
    [ ! -e "$p" ] || { echo "review_update.sh: $p exists: this may be a server; refusing" >&2; exit 2; }
done
! id -u kt >/dev/null 2>&1 || { echo "review_update.sh: the user kt exists: refusing" >&2; exit 2; }
WS=${GITHUB_WORKSPACE:?}
PY=${KT_CI_PYTHON:?the CI\'s Python 3.13 with the locked cryptography, for the fake exchange}
SELF=$(readlink -f "$0")
case "$CANDIDATE" in *[!0-9a-f]* | "") echo "review_update.sh: the target must be a full commit hash" >&2; exit 2 ;; esac
[ "${#CANDIDATE}" = 40 ] || { echo "review_update.sh: the target must be a full 40-character commit hash" >&2; exit 2; }
[ "$CANDIDATE" != "$BASE" ] || { echo "review_update.sh: the target is the installed commit itself" >&2; exit 2; }
echo "installed: $BASE (migrated); requested target: $CANDIDATE"
[ -n "${KT_UPDATE_TARGET:-}" ] || [ "$(git -c safe.directory='*' -C "$WS" rev-parse HEAD)" = "$CANDIDATE" ] \
    || { echo "review_update.sh: the checkout is not the commit under test" >&2; exit 2; }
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
# Every file the bootstrap installs from the checkout (both commits' bootstrap.sh), as "installed=source"; and the
# sender's three, which the migration installed (the candidate's bootstrap rewrites the first on a migrated server).
MAP="/usr/local/bin/kt=deploy/bin/kt"
for n in kt-offline kt-emergency-stop kt-update kt-set-key kt-exec-key kt-server-check kt-scan-keys; do MAP="$MAP /usr/local/sbin/$n=deploy/bin/$n"; done
MAP="$MAP /usr/local/lib/kt-admin/kt_exec_key.py=deploy/admin/kt_exec_key.py"
for n in kt.service kt-strategy.socket kt-strategy@.service kt-shadow.service; do MAP="$MAP /etc/systemd/system/$n=deploy/systemd/$n"; done
MAP="$MAP /var/lib/kt-deploy/.ssh/known_hosts=deploy/etc/github_known_hosts /var/lib/kt-deploy/.ssh/config=deploy/etc/ssh_config"
MAP="$MAP /etc/systemd/journald.conf.d/kt.conf=deploy/systemd/journald-kt.conf"
GENERATED="/etc/chrony/sources.d/kt-aws.sources /etc/ssh/sshd_config.d/01-kt-hardening.conf /etc/apt/apt.conf.d/52kt-unattended-upgrades"   # as update_path.sh
SENDER_FILES="/usr/local/sbin/kt-exec-run=deploy/bin/kt-exec-run /usr/local/sbin/kt-pilot-start=deploy/bin/kt-pilot-start /etc/systemd/system/kt-exec-sender@.service=deploy/systemd/kt-exec-sender@.service"
LAYOUT_PY=/usr/local/lib/kt-admin/kt_layout.py      # root's copy of the layout check (Prompt 21): the candidate's alone
. "$(dirname "$SELF")/added.sh"                     # what later commits add beside these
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
# ended_as_checked RC FILE LAYOUT: the set-up's exit status and last line agree with the FAIL lines of its own final
# check (this runner cannot pass every line of the full check: GitHub does not know the stand-in deploy key, and so on)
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
layout_ok() {       # kt-server-check --layout: exit 0, no FAIL line, the layout named
    /usr/local/sbin/kt-server-check --layout > "$W/layout.out" 2>&1; local rc=$?
    is "$rc $(grep -c '^FAIL  ' "$W/layout.out") $(tail -n 1 "$W/layout.out")" "0 0 kt-server-check: RESULT=pass FAILED=0 LAYOUT=$1" || { show "$W/layout.out" 40; return 1; }
}
all_from() {        # all_from COMMIT PAIRS...: each installed file is that commit's own source
    local c=$1 pair rc=0; shift
    for pair in "$@"; do sameas "$c" "${pair%%=*}" "${pair#*=}" || { echo "           (${pair%%=*} is not ${c:0:7}'s ${pair#*=})"; rc=1; }; done
    return "$rc"
}
# Owners, modes and contents of what the owner's server holds, the migration's layout included; the folders' files.
snap() {
    {
        for p in /etc/kt /etc/kt/exec /etc/kt/local.toml /etc/kt/env /etc/kt/kalshi.key /etc/kt/exec/env /etc/kt/exec/kalshi-exec.key \
                 /etc/kt/stage-b-record /var/lib/kt "$OLD" "$OLD/STOP" "$OLD/published" /var/lib/kt-exec "$NEW" "$NEW/STOP" "$REPO"; do
            stat -c '%a %U:%G %n' "$p"
        done
        for pair in $MAP $SENDER_FILES; do stat -c '%a %U:%G %n' "${pair%%=*}"; done
        sha256sum /etc/kt/local.toml /etc/kt/env /etc/kt/kalshi.key /etc/kt/exec/env /etc/kt/exec/kalshi-exec.key /etc/kt/stage-b-record
        for pair in $MAP $SENDER_FILES; do sha256sum "${pair%%=*}"; done
        stat -c 'mtime %Y %n' /etc/kt/stage-b-record
        id kt-exec
        getent passwd kt kt-deploy kt-strategy kt-exec | cut -d: -f1,6,7
        ls -A "$OLD" | grep -v -e '-wal$' -e '-shm$' -e '\.lock$' | sed 's/^/kt state: /'
        ls -A "$NEW" | grep -v -e '-wal$' -e '-shm$' -e '\.lock$' -e '^balance\.stamp$' | sed 's/^/sender state: /'
        ls /etc/systemd/system | grep -e '^kt' | sed 's|^|unit: /etc/systemd/system/|'
        added_snap
        for g in $GENERATED "$LAYOUT_PY"; do # what the bootstrap writes from its own text (absent stays absent)
            if [ -e "$g" ]; then stat -c '%a %U:%G %n' "$g"; sha256sum "$g"; else echo "absent $g"; fi
        done
    } 2>&1
}
changed_paths() { diff "$1" "$2" | grep '^[<>]' | awk '{print $NF}' | sort -u | tr '\n' ' ' | sed 's/ $//'; }
# Every ledger's rows, each read as its own user (the journal apart: a service start adds a "disarm" line).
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
old_superseded() {       # the engine user's ledger: marked superseded, with the migration's halt
    sudo -u kt -H "$REPO/.venv/bin/python" -I -c '
import sys
from kalshi_trading import ledger as L
from kalshi_trading import stage_b_record as sbr
old = L.Ledger(sys.argv[1], readonly=True)
m = sbr.marker(old)
assert m and m["role"] == sbr.SUPERSEDED and old.halted(), "not superseded and halted"
print("           the engine ledger is superseded and halted")' "$OLD/prodcheck.db"
}
refused_with() { [ "$1" = 2 ] && grep -q -F -e "$2" "$3"; }     # refused_with RC TEXT FILE
kept_off() { grep -q ' /etc/kt/local.toml$' "$W/candidate.snap" && switch_off; }
as_migrated_but_wrapper() { is "$(records)" "$R1" && only_disarms_since "$W/migrated.journals"; }
stops_and_off() { both_stops && switch_off; }
at_rest() { both_stops && switch_off && is "$(armed)" 0; }
status_exec() {          # sudo kt-exec-run status: the sender's STOP set, nothing armed, unresolved or unreadable
    sudo kt-exec-run status > "$W/status-exec.json" 2> "$W/status-exec.err" || return 1
    "$PY" -I -c '
import json, sys
st = json.load(open(sys.argv[1]))
assert st["stop_switch"] is True, "STOP is not set"
assert not st["unreadable"], st["unreadable"]
for name, v in st["ledgers"].items():
    assert not v["armed_authorizations"] and not v["unresolved"], name
print("the sender: STOP set; ledgers:", ", ".join(sorted(st["ledgers"])), "- nothing armed, nothing unresolved")' "$W/status-exec.json"
}
review() { sudo kt-exec-run prodcheck review --ticker "$T" --side yes --count 1 --limit 0.05 > "$1" 2>&1; }
preview() { sudo kt-exec-run prodcheck preview --ticker "$T" --side yes --count 1 --limit 0.05 > "$1" 2>&1; }
armed() { sudo -u kt-exec -H "$REPO/.venv/bin/python" -I -c 'import sys
from kalshi_trading import ledger as L
print(len(L.Ledger(sys.argv[1], readonly=True).armed()))' "$RECORD"; }

echo "== 0. a local stand-in for GitHub: a bare copy holding every branch this job fetched, read as kt-deploy"
useradd --system --user-group --home-dir /var/lib/kt-deploy --no-create-home --shell /usr/sbin/nologin kt-deploy
install -d -o kt-deploy -g kt-deploy -m 700 /var/lib/kt-deploy /var/lib/kt-deploy/.ssh
git -c safe.directory='*' clone --quiet --bare "$WS" "$ORIGIN"
git -c safe.directory='*' -C "$WS" for-each-ref --format='%(refname:strip=3) %(objectname)' refs/remotes/origin | while read -r b h; do
    [ "$b" = HEAD ] || git -c safe.directory='*' -C "$ORIGIN" update-ref "refs/heads/$b" "$h"
done
chown -R kt-deploy:kt-deploy "$ORIGIN"
check "the branch the server clones is there" sudo -u kt-deploy -H git -C "$ORIGIN" rev-parse --verify --quiet "refs/heads/$BRANCH"
check "  it does not hold the candidate (the candidate is on a branch of its own, as on GitHub)" \
    not sudo -u kt-deploy -H git -C "$ORIGIN" merge-base --is-ancestor "$CANDIDATE" "refs/heads/$BRANCH"
for c in "$BASE" "$CANDIDATE"; do check "commit $c is in the stand-in" sudo -u kt-deploy -H git -C "$ORIGIN" cat-file -e "$c^{commit}"; done
check "the candidate's branch holds it" sh -c "sudo -u kt-deploy -H git -C '$ORIGIN' branch --contains '$CANDIDATE' | grep -q ."

echo "== 1. install $BASE as SERVER_SETUP.md step 5 does"
if command -v setfacl > /dev/null; then setfacl -b -k /opt; fi      # the runner's /opt ACL (see update_path.sh)
chmod 755 /opt
install -d -o kt-deploy -g kt-deploy -m 755 "$REPO"
sudo -u kt-deploy -H git clone --quiet --branch "$BRANCH" "file://$ORIGIN" "$REPO"
sudo -u kt-deploy -H git -C "$REPO" -c advice.detachedHead=false checkout --quiet --detach "$BASE"
bash "$REPO/deploy/bootstrap.sh" > "$W/install.out" 2>&1; rc=$?
check "b3e31b9's bootstrap.sh (exit $rc)" is "$rc" 0
[ "$rc" = 0 ] || { show "$W/install.out" 60; echo "FAILED: the installation itself"; exit 1; }
grep -i -e 'ssh server' -e 'hardening' "$W/install.out" | sed 's/^/           | /'
echo "  the SSH hardening file after the install: $([ -e /etc/ssh/sshd_config.d/01-kt-hardening.conf ] && echo present || echo absent)"
check "HEAD is $BASE" is "$(head_)" "$BASE"
check "every installed file is b3e31b9's own" all_from "$BASE" $MAP
check "the STOP switch is set by the first install" test -e "$OLD/STOP"

echo "== 2. the owner's state: disposable keys, reads on, Stage B OFF, a verified fee row; both Stage A; the migration"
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
trap 'kill "$VENUE_PID" 2>/dev/null; true' EXIT
for _ in $(seq 1 100); do [ -s "$V/port" ] && break; sleep 0.1; done
[ -s "$V/port" ] || { show "$W/venue.log"; echo "FAIL the fake exchange did not start"; exit 1; }
# The builds before the candidate send their reads to the TRADING host, which Kalshi still answers during its
# transition to the read host (changelog, 24 December 2026). The stand-in does the same only while this file exists;
# it is removed while the candidate is judged, and put back for the rolled-back build.
touch "$V/transition-reads"
install -m 0600 -o kt -g kt /root/kt-ci-keys/data.pem /etc/kt/kalshi.key              # as sudo kt-set-key leaves it
printf 'KALSHI_PROD_KEY_ID=ci-data-key\nKALSHI_PROD_PRIVATE_KEY_FILE=/etc/kt/kalshi.key\nKT_OFFLINE=1\nKT_TEST_VENUE=127.0.0.1:%s\nKT_TEST_VENUE_CA=%s\n' \
    "$(cat "$V/port")" "$V/ca.pem" > /etc/kt/env
chown root:kt /etc/kt/env && chmod 0640 /etc/kt/env
install -m 0600 -o kt -g kt /root/kt-ci-keys/exec.pem /etc/kt/exec/kalshi-exec.key    # as sudo kt-exec-key leaves it
printf 'KALSHI_PROD_EXEC_KEY_ID=ci-exec-key\nKALSHI_PROD_EXEC_PRIVATE_KEY_FILE=/etc/kt/exec/kalshi-exec.key\n' > /etc/kt/exec/env
chown root:kt /etc/kt/exec/env && chmod 0640 /etc/kt/exec/env
sed -i -e 's/^read_enabled = false /read_enabled = true  /' -e 's/^version = "unset"/version = "ci-stand-in"/' \
       -e 's/^membership_confirmed = false/membership_confirmed = true /' /etc/kt/local.toml
printf '\n# CI ONLY (tests/systemd/review_update.sh): a made-up fee row for the stand-in market: the 7%% quadratic rule.\n[[fees]]\nseries = "KXHIGHNY"\ntaker_rate = "0.07"\nsource = "CI stand-in, not the exchange'"'"'s schedule"\nas_of = "2026-12-01"\nverified = true\n' >> /etc/kt/local.toml
check "the configuration: reads on, Stage B off" "$PY" -I -c 'import sys, tomllib; c = tomllib.load(open("/etc/kt/local.toml", "rb")); sys.exit(0 if c["production"]["read_enabled"] is True and c["prodcheck"]["enabled"] is False else 1)'
kt prod read-check --key data --ticker "$T" > "$W/a-old-data.out" 2>&1
check "Stage A of the data key as kt, before the migration (the old record)" grep -q '^STAGE A: PASSED' "$W/a-old-data.out"
kt prod read-check --key execution --ticker "$T" > "$W/a-old-exec.out" 2>&1
check "Stage A of the execution key as kt, before the migration" grep -q '^STAGE A: PASSED' "$W/a-old-exec.out"
bash "$REPO/deploy/admin/kt-exec-migrate" plan > "$W/plan.out" 2>&1
check "b3e31b9's kt-exec-migrate apply" bash "$REPO/deploy/admin/kt-exec-migrate" apply
printf '\n[pilot]\nsender_state_dir = "/var/lib/kt-exec/state"\npeer_user = "kt"\npeer_unit = "kt-shadow.service"\nsocket = "/run/kt-pilot/pilot.sock"\npublish_dir = "/var/lib/kt/state/published"\n' >> /etc/kt/local.toml
check "b3e31b9's kt-exec-migrate check" bash "$REPO/deploy/admin/kt-exec-migrate" check
check "the wrapper the migration installed is b3e31b9's" sameas "$BASE" /usr/local/sbin/kt-exec-run deploy/bin/kt-exec-run
sudo kt-exec-run prod read-check --key data --ticker "$T" > "$W/a-data.out" 2>&1
check "Stage A, data key, through b3e31b9's kt-exec-run" grep -q '^STAGE A: PASSED' "$W/a-data.out"
sudo kt-exec-run prod read-check --key execution --ticker "$T" > "$W/a-exec.out" 2>&1
check "Stage A, execution key, through b3e31b9's kt-exec-run" grep -q '^STAGE A: PASSED' "$W/a-exec.out"
check "both STOP switches set" both_stops
check "the record: the sender's ledger" the_record
check "the engine user's ledger: superseded, halted" old_superseded
check "sudo kt-exec-run status" status_exec

echo "== 3. b3e31b9 as the owner reports it: the disabled preview refused; no review command"
n0=$(n_req)
preview "$W/p-base.out"; rc=$?
check "preview refused (exit $rc) with the owner's text" test "$rc" = 2 -a "$(tail -n 1 "$W/p-base.out")" = "$DISABLED"
review "$W/r-base.out"; rc=$?
check "prodcheck review: not a command of b3e31b9 (exit $rc)" refused_with "$rc" "invalid choice: 'review'" "$W/r-base.out"
check "  neither asked the exchange anything" is "$(n_req)" "$n0"

echo "== 4. the update to the candidate, $CANDIDATE, with the installed updater (b3e31b9's kt-update)"
snap > "$W/migrated.snap"; records > "$W/migrated.records"; journals > "$W/migrated.journals"
/usr/local/sbin/kt-update "$CANDIDATE" > "$W/update.out" 2>&1; rc=$?
tail -n 6 "$W/update.out" | sed 's/^/           | /'
check "sudo kt-update $CANDIDATE: exit $rc and its last line, as its own final check says" ended_as_checked "$rc" "$W/update.out" migrated
check "  it named the target" grep -q "^next: $CANDIDATE" "$W/update.out"
grep '^written:' "$W/update.out" | sed 's/^/           | /'
grep -i -e 'ssh server' -e 'hardening' "$W/update.out" | sed 's/^/           | /'
written=$(sed -n 's/^written:  *//p' "$W/update.out" | tr ' ' '\n' | grep . | sort | tr '\n' ' ' | sed 's/ $//')
WANT=$(expected_changes "$BASE" "$CANDIDATE"); WANT_FILES=$(one_line $(printf '%s\n' $WANT | grep '^/'))      # WANT may name a user too
echo "  the installed files whose sources differ between the two commits, and what is new: $WANT"
if grep -q 'the SSH server rejected the hardening file; it was removed' "$W/update.out"; then
    echo "  (this machine's SSH server refuses the hardening file, so every run of the bootstrap writes it and removes it"
    echo "   again, the install's too: it is absent before and after, and the snapshot below compares it)"
    check "  the bootstrap's own list of what it wrote: those files, and that file it removed again" \
        is "$written" "$(one_line $WANT_FILES /etc/ssh/sshd_config.d/01-kt-hardening.conf)"
else
    check "  the bootstrap's own list of what it wrote: those files alone" is "$written" "$WANT_FILES"
fi
check "  the sender's wrapper is among them" sh -c "printf '%s\n' \$1 | grep -Fxq /usr/local/sbin/kt-exec-run" _ "$WANT"
check "HEAD is the requested target" is "$(head_)" "$CANDIDATE"
check "  and the checkout has no change of its own" sudo -u kt-deploy -H git -C "$REPO" diff --quiet HEAD
snap > "$W/candidate.snap"; records > "$W/candidate.records"
echo "  what changed on the machine: $(changed_paths "$W/migrated.snap" "$W/candidate.snap")"
check "only those files changed (owners, modes and contents of everything else as migrated)" \
    is "$(changed_paths "$W/migrated.snap" "$W/candidate.snap")" "$WANT"
check "  root's copy of the layout check is the candidate's own, 0644 root:root" \
    test "$(stat -c '%a %U:%G' "$LAYOUT_PY")" = "644 root:root" -a -z "$(cmp "$LAYOUT_PY" <(at "$CANDIDATE" deploy/admin/kt_layout.py) 2>&1)"
check "kt-server-check --layout: passes, migrated (the layout the owner's server has)" layout_ok migrated
check "  the installed wrapper is the candidate's own, 0755 root:root" \
    test "$(stat -c '%a %U:%G' /usr/local/sbin/kt-exec-run)" = "755 root:root" -a -z "$(cmp /usr/local/sbin/kt-exec-run <(at "$CANDIDATE" deploy/bin/kt-exec-run) 2>&1)"
check "  every other installed file is the candidate's own" all_from "$CANDIDATE" $MAP $(added_of "$CANDIDATE")
check "  the watcher is off and no permission is in force: nobody has turned it on or given one" added_off
check "  kt-pilot-start and the sender's unit: as the migration installed them (the same in both commits)" \
    all_from "$CANDIDATE" /usr/local/sbin/kt-pilot-start=deploy/bin/kt-pilot-start /etc/systemd/system/kt-exec-sender@.service=deploy/systemd/kt-exec-sender@.service
check "  the migration was not run again: the pointer's bytes and time, the folders and the markers as they were" \
    test "$(grep -e stage-b-record -e '/var/lib/kt-exec' "$W/migrated.snap")" = "$(grep -e stage-b-record -e '/var/lib/kt-exec' "$W/candidate.snap")"
check "  the candidate's bootstrap saw the migrated layout and left the execution key's folder to it" \
    grep -q "belongs to the isolated sender (kt-exec-migrate): left as it is" "$W/update.out"
check "every ledger's records unchanged (kt's and the sender's)" is "$(cat "$W/candidate.records")" "$(cat "$W/migrated.records")"
check "  the journals gained only the restart's \"disarm\" lines (nothing revoked)" only_disarms_since "$W/migrated.journals"
check "/etc/kt/local.toml kept; Stage B still off" kept_off
check "both STOP switches set" both_stops
check "the record: still the sender's ledger" the_record
check "the engine user's ledger: still superseded and halted" old_superseded
check "the candidate's kt-exec-migrate check" bash "$REPO/deploy/admin/kt-exec-migrate" check
check "sudo kt-exec-run status" status_exec
check "kt.service active again" is "$(active kt.service)" active
R1=$(records)
check "b3e31b9's reads named the trading host, answered as Kalshi does during its transition" \
    test "$(venue 's["reads_at_the_trading_host"]')" -gt 0 -a "$(venue 'len(s["misrouted"])')" = 0
rm -f "$V/transition-reads"                  # the candidate is judged strictly: a read at the trading host is a 421
n0=$(n_req); t0=$(venue 's["reads_at_the_trading_host"]')
review "$W/r-cand.out"; rc=$?
check "sudo kt-exec-run prodcheck review through the installed wrapper (exit $rc)" is "$rc" 0
check "  the owner's figures: expected fee 0.0034, reservation 0.03, maximum reserved 0.08" is "$(terms "$W/r-cand.out")" "$EXPECTED"
check "  ten reads (the last two: the exchange's own status, the balance on the market's exchange shard), no order" is "$(venue "(len(s['requests']) - $n0, s['posts'])")" "(10, 0)"
check "  every read of it named the READ host; none went to the trading host; nothing misrouted" \
    is "$(venue "(sorted({r['host'] for r in s['routes'][$n0:]}), s['reads_at_the_trading_host'] - $t0, len(s['misrouted']))")" "(['external-api-read.kalshi.com'], 0, 0)"
check "  no approval, the records unchanged" test "$(armed)" = 0 -a "$(records)" = "$R1"
preview "$W/p-cand.out"; rc=$?
check "the preview is still refused while Stage B is off (exit $rc), with the same text" test "$rc" = 2 -a "$(tail -n 1 "$W/p-cand.out")" = "$DISABLED"

echo "== 5. the code-only rollback to $BASE, with the installed updater"
touch "$V/transition-reads"                  # b3e31b9 again: its reads name the trading host
/usr/local/sbin/kt-update "$BASE" > "$W/rollback.out" 2>&1; rc=$?
check "sudo kt-update $BASE (exit $rc)" is "$rc" 0
[ "$rc" = 0 ] || show "$W/rollback.out" 60
grep '^written:' "$W/rollback.out" | sed 's/^/           | /'
check "HEAD is b3e31b9 again" is "$(head_)" "$BASE"
check "every file b3e31b9's bootstrap installs is b3e31b9's own again" all_from "$BASE" $MAP
echo "  what differs from the migrated machine now: $(changed_paths "$W/migrated.snap" <(snap))"
check "GAP: the wrapper the candidate installed stays (b3e31b9's bootstrap does not install it)" \
    test -z "$(cmp /usr/local/sbin/kt-exec-run <(at "$CANDIDATE" deploy/bin/kt-exec-run) 2>&1)"
# b3e31b9's set-up installs none of the sender's files: each of the candidate's whose source differs from b3e31b9's stays
LEFT_PAIRS=""
for pair in $SENDER_FILES; do
    sudo -u kt-deploy -H git -C "$REPO" diff --quiet "$BASE" "$CANDIDATE" -- "${pair#*=}" || LEFT_PAIRS="$LEFT_PAIRS $pair"
done
NEW_LEFT=$(one_line "$LAYOUT_PY" $(added_left "$BASE" "$CANDIDATE"))       # new files and a user that nothing of b3e31b9 runs
LEFT=$(one_line $(for pair in $LEFT_PAIRS; do echo "${pair%%=*}"; done) $NEW_LEFT)
check "  everything else exactly as migrated, but what is new (b3e31b9 never runs it) and the candidate's sender files: LEFT BEHIND ($LEFT)" \
    is "$(changed_paths "$W/migrated.snap" <(snap))" "$LEFT"
check "  every ledger's records unchanged; the journals gained only \"disarm\" lines" as_migrated_but_wrapper
check "  both STOP switches set; Stage B off" stops_and_off
# b3e31b9's code under the candidate's (stricter, compatible) wrapper: the owner's commands still work
check "  sudo kt-exec-run status, b3e31b9's code under the candidate's wrapper" status_exec
preview "$W/p-gap.out"; rc=$?
check "  the preview: refused with the owner's text (exit $rc)" test "$rc" = 2 -a "$(tail -n 1 "$W/p-gap.out")" = "$DISABLED"
review "$W/r-gap.out"; rc=$?
check "  prodcheck review: b3e31b9's engine has no such command (exit $rc)" refused_with "$rc" "invalid choice: 'review'" "$W/r-gap.out"
sudo kt-exec-run prod read-check --key data --ticker "$T" > "$W/a-gap.out" 2>&1
check "  Stage A of the data key through it" grep -q '^STAGE A: PASSED' "$W/a-gap.out"
echo "  the commands that put b3e31b9's sender files back (root, from the code now checked out):"
reload=no
for pair in $LEFT_PAIRS; do
    mode=0755; case "${pair%%=*}" in *.service) mode=0644; reload=yes ;; esac
    echo "           sudo install -m $mode -o root -g root /opt/kalshi-trading/${pair#*=} ${pair%%=*}"
    install -m "$mode" -o root -g root "/opt/kalshi-trading/${pair#*=}" "${pair%%=*}"
done
if [ "$reload" = yes ]; then echo "           sudo systemctl daemon-reload"; systemctl daemon-reload; fi
check "the wrapper is b3e31b9's again" sameas "$BASE" /usr/local/sbin/kt-exec-run deploy/bin/kt-exec-run
check "  and every other sender file" all_from "$BASE" $SENDER_FILES
check "the machine exactly as migrated (owners, modes, contents, users, units, the pointer, both folders), but for what is new" \
    is "$(changed_paths "$W/migrated.snap" <(snap))" "$NEW_LEFT"
check "  which nothing of b3e31b9 runs or names" not grep -r -q -F -e kt_layout -e kt-watch -e kt-permit "$REPO/deploy"
check "b3e31b9's kt-exec-migrate check" bash "$REPO/deploy/admin/kt-exec-migrate" check
check "sudo kt-exec-run status" status_exec
check "both STOP switches set; Stage B off; no approval" at_rest
check "no order was ever sent" is "$(venue 's["posts"]')" 0
not_override=$(grep -v '^\s*#' "$SELF" | grep -c -e '--even-if-''armed' || true)
check "this script never used the armed override" is "$not_override" 0
check "this script ran the migration's apply once, before the update" is "$(grep -v '^\s*#' "$SELF" | grep -c 'kt-exec-migrate" ''apply')" 1

if [ "$fail" = 0 ]; then
    echo "PASSED: b3e31b9 installed and migrated by its own scripts; updated to $CANDIDATE by b3e31b9's kt-update (only"
    echo "        the files whose sources differ rewritten, the migration not run again, the review through it); rolled"
    echo "        back to b3e31b9 (the candidate's wrapper stays: the gap) and the one install command put b3e31b9's back"
else
    echo "FAILED (see the lines marked FAIL)"
fi
exit "$fail"
