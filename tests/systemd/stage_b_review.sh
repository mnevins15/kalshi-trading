#!/usr/bin/env bash
# `sudo kt-exec-run prodcheck review` under a REAL systemd, through the migrated wrapper, on a local fake exchange.
# CI ONLY, after tests/systemd/key_isolation.sh on the same disposable GitHub machine (it refuses to run otherwise):
#
#   bash tests/systemd/stage_b_review.sh base      the installed commit, b3e31b9 (its code, its migration, its
#                                                  wrapper), as the owner reports the server: the disabled preview's
#                                                  refusal reproduced; there is no review command
#   bash tests/systemd/stage_b_review.sh review    the candidate (this checkout): the review alone, never a preview
#   bash tests/systemd/stage_b_review.sh preview   the candidate: the preview alone, on a machine of its own, and the
#                                                  approval it stores; Stage B switched off and on again by direct
#                                                  edits to the same bytes voids it (refused before any request, with
#                                                  both STOPs removed); disarm revokes it and records the switch off;
#                                                  `prodcheck on` again does not bring it back; a review shows the terms
#
# Every leg: Stage B switched OFF in /etc/kt/local.toml (as on the server), both STOP switches set, the migration
# applied, both keys' Stage A through the wrapper. The terms of the one synthetic order (YES, 1 contract, limit 0.05,
# the 7% quadratic rule, multiplier 1, direct membership) are checked against the owner's figures in every leg that
# shows them: expected fee 0.0034, fee reservation 0.03, maximum reserved 0.08.
#
# REAL: systemd (PID 1); the users kt, kt-strategy (key_isolation.sh), kt-exec (the migration); sudo with Ubuntu's own
# rules; deploy/admin/kt-exec-migrate apply and check of the commit under test; /usr/local/bin/kt and the wrapper the
# migration installed; in each unit the engine's own command line, credential loader (LoadCredential= copies), Ed25519
# signer and HTTPS transport; its ledgers, STOP switches and record pointer.
# STAND-INS: the exchange (tests/systemd/stage_b_venue.py, over TLS on 127.0.0.1; two disposable keys made here); the
# files sudo kt-set-key and kt-exec-key write; the server's virtual environment (a launcher of the code under the CI's
# Python 3.13 and the locked cryptography); /etc/kt/local.toml (the server's template with reads on, Stage B OFF and a
# made-up verified fee row); /etc/kt/env's offline test-venue settings, which the engine honours only offline.
# NOT HERE: the real exchange or a real key; the code-only update from b3e31b9 (tests/systemd/review_update.sh).
# Never printed: an approval phrase, a run id, a key id, a key fingerprint or an account string.
set -uo pipefail
[ "$(id -u)" = 0 ] || { echo "run it as root, in CI only"; exit 2; }
[ "${GITHUB_ACTIONS:-}" = true ] || { echo "CI only"; exit 2; }
[ -e /run/kt-ci-disposable ] || { echo "run tests/systemd/key_isolation.sh first (it checks the machine is disposable)"; exit 2; }
LEG=${1:-}
case "$LEG" in base | review | preview) ;; *) echo "usage: $0 base|review|preview"; exit 2 ;; esac
PY=${KT_CI_PYTHON:?the CI\'s Python 3.13, with the locked cryptography}
"$PY" -I -c 'import cryptography' || { echo "no cryptography in $PY"; exit 2; }
REPO=$(cd "$(dirname "$0")/../.." && pwd)
BASE=b3e31b99a6e40ec4dc4da69d13602c085275182a      # the installed commit, as the owner reports it
HEAD_=$(git -c safe.directory='*' -C "$REPO" rev-parse HEAD)
T=KXHIGHNY-27JAN01-T50                             # the stand-in's one market: unrelated, not crypto
V=/run/kt-ci-venue
W=/run/kt-ci-work
OLD=/var/lib/kt/state
NEW=/var/lib/kt-exec/state
RECORD=$NEW/prodcheck.db
DISABLED="REFUSED: the Stage B production order test is disabled (prodcheck.enabled is false in config)."
# The terms every review and preview of the one synthetic order must show (the stand-in's market and fee row).
EXPECTED='{"book_side": "bid", "count": "1", "economic_limit": "0.05", "exchange_fee_model": "quadratic x1", "exchange_shard": 0, "expected_fee_at_limit": "0.003400", "fee_bound": "0.03", "max_payout": "1", "max_purchase_cost": "0.0500", "max_total_cost": "0.0800", "order": "IOC bid (YES-perspective) at 0.0500", "possible_loss": "0.0800", "side": "yes", "ticker": "KXHIGHNY-27JAN01-T50", "wire_price": "0.0500"}'
# What a review and a preview sign, in order: the data key's key list, the execution key's balance read, then the data
# key's market, event, series, position and two order lists, and last the balance on the market's exchange shard.
SEQUENCE="[('data', 'GET', '/api_keys'), ('execution', 'GET', '/portfolio/balance'), ('data', 'GET', '/markets/$T'), ('data', 'GET', '/events/KXHIGHNY-27JAN01'), ('data', 'GET', '/series/KXHIGHNY'), ('data', 'GET', '/portfolio/positions'), ('data', 'GET', '/portfolio/orders'), ('data', 'GET', '/portfolio/orders'), ('data', 'GET', '/exchange/status'), ('data', 'GET', '/portfolio/balance')]"   # as the fake exchange logs them (paths after /trade-api/v2): the preview's order, tests/test_execution_binding.py PREVIEW
fail=0
ok()      { echo "  ok       $*"; }
bad()     { echo "  FAIL     $*"; fail=1; }
check()   { local what=$1; shift; if "$@"; then ok "$what"; else bad "$what"; fi; }
not()     { ! "$@"; }
is()      { [ "$1" = "$2" ] || { echo "           (got: $1; expected: $2)"; return 1; }; }
venue()   { "$PY" -I -c 'import json, sys; s = json.load(open(sys.argv[1])); print(eval(sys.argv[2], {"s": s}))' "$V/state.json" "$1"; }
routed()  { is "$(venue "(all(r['host'] == ('external-api-read.kalshi.com' if r['method'] == 'GET' else 'external-api.kalshi.com') for r in s['routes']), len(s['misrouted']), s['reads_at_the_trading_host'])")" "(True, 0, 0)"; }
n_req()   { venue 'len(s["requests"])'; }
since()   { venue "[(r['key'], r['method'], r['path']) for r in s['requests'][$1:]]"; }   # since N: what was signed after the first N
jf()      { "$PY" -I -c 'import json, sys
t = open(sys.argv[1]).read()
d = json.loads(t[t.index("{"):t.rindex("}") + 1])
print(eval(sys.argv[2], {"d": d, "json": json}))' "$1" "$2"; }
jtrue()   { "$PY" -I -c 'import json, sys
t = open(sys.argv[1]).read()
d = json.loads(t[t.index("{"):t.rindex("}") + 1])
sys.exit(0 if eval(sys.argv[2], {"d": d}) else 1)' "$1" "$2"; }
terms()   { jf "$1" 'json.dumps({k: d.get("terms", d).get(k) for k in ("book_side", "count", "economic_limit", "exchange_fee_model", "exchange_shard", "expected_fee_at_limit", "fee_bound", "max_payout", "max_purchase_cost", "max_total_cost", "order", "possible_loss", "side", "ticker", "wire_price")}, sort_keys=True)'; }   # a review nests its terms, a preview does not; only these keys, never its run id or phrase
ledger() {   # an expression on the record, read as kt-exec through the engine's own read-only Ledger
    (cd / && sudo -u kt-exec "$PY" -I -c 'import json, sys
sys.path.insert(0, "/opt/kt-ci/src")
from kalshi_trading import ledger as L
led = L.Ledger(sys.argv[1], readonly=True)
print(eval(sys.argv[2]))' "$RECORD" "$1")
}
rows() {     # every row of every table of every ledger in the sender's folder (the journal too), as a digest
    (cd / && sudo -u kt-exec "$PY" -I -c 'import glob, hashlib, sqlite3
for p in sorted(glob.glob("/var/lib/kt-exec/state/*.db")):
    c = sqlite3.connect(f"file:{p}?mode=ro", uri=True)
    h = hashlib.sha256()
    for (t,) in c.execute("SELECT name FROM sqlite_master WHERE type = \"table\" ORDER BY name"):
        for row in c.execute(f"SELECT * FROM \"{t}\" ORDER BY 1"):
            h.update(repr((t, row)).encode())
    c.close()
    print(p.rsplit("/", 1)[1], h.hexdigest()[:16])')
}
files() {    # the sender's folder: names, owners, modes, sizes (the side files and the balance stamp are listed apart)
    (cd "$NEW" && for f in $(ls -A | sort); do stat -c '%n %U:%G %a %s' "$f"; done)
}
settled() { files | grep -v -e '-shm ' -e '-wal ' -e '^balance\.stamp '; }
unchanged() { is "$(rows)" "$1" && is "$(settled | sed 's/ [0-9]*$//')" "$2" && is "$(sha256sum /etc/kt/local.toml)" "$3"; }
both_stops() { test -e "$OLD/STOP" -a -e "$NEW/STOP"; }
armed() { ledger 'len(led.armed())'; }
nothing_stored() { unchanged "$R0" "$F0" "$C0" && is "$(armed)" 0 && is "$(venue 's["posts"]')" 0; }
creds_gone() { [ -z "$(ls /run/credentials 2>/dev/null | grep kt-exec-run || true)" ]; }
refused_with() { [ "$1" = 2 ] && grep -q -F -e "$2" "$3"; }     # refused_with RC TEXT FILE
started() { journalctl _PID=1 -o cat 2>/dev/null | grep -c '^Started kt-exec-run-' || true; }     # units kt-exec-run has started
show() { sed 's/^/           | /' "$1" | head -n "${2:-40}"; }
review() {   # review OUT [LIMIT]: the review, through kt-exec-run
    sudo kt-exec-run prodcheck review --ticker "$T" --side yes --count 1 --limit "${2:-0.05}" > "$1" 2>&1
}
. "$REPO/tests/systemd/owner_tty.sh"     # the owner's terminal: on_tty, phrase_of, typed_execute, the leak scans
preview() {  # preview CAPTURE: Stage B's preview. The candidate's shows its phrase on its terminal only (kept in the
             # capture, never shown here); BASE's has no terminal of its own and prints it in its output
    if [ "$LEG" = base ]; then
        sudo kt-exec-run prodcheck preview --ticker "$T" --side yes --count 1 --limit 0.05 > "$1" 2>&1
    else
        on_tty "$1" -- sudo kt-exec-run prodcheck preview --ticker "$T" --side yes --count 1 --limit 0.05
    fi
}
recorded() {  # recorded on|off: Stage B's switch in the record, by the candidate's own command (both STOPs set)
    sudo kt-exec-run prodcheck "$1" > "$W/switch-$1.out" 2>&1 || { show "$W/switch-$1.out"; return 1; }
    grep -q -F "Stage B switched $(echo "$1" | tr a-z A-Z) in its record" "$W/switch-$1.out"
}
switch() { if [ "$1" = on ]; then sed -i '/^\[prodcheck\]/,/^\[/ s/^enabled = false/enabled = true /' /etc/kt/local.toml
           else sed -i '/^\[prodcheck\]/,/^\[/ s/^enabled = true /enabled = false/' /etc/kt/local.toml; fi
           "$PY" -I -c 'import sys, tomllib; sys.exit(0 if tomllib.load(open("/etc/kt/local.toml", "rb"))["prodcheck"]["enabled"] is (sys.argv[1] == "on") else 1)' "$1"; }
HOLDS=0
hold() {     # hold PART: the venue holds the next read of PART (stage_b_venue.py's hold-get) until release
    HOLDS=$(grep -c "a read of $1 is held" "$W/venue.log"); echo "$1" > "$V/hold-get"
}
held() {     # held PART: wait until the venue holds that read
    for _ in $(seq 1 300); do [ "$(grep -c "a read of $1 is held" "$W/venue.log")" -gt "$HOLDS" ] && return 0; sleep 0.05; done; return 1
}
release() { rm -f "$V/hold-get"; }
gone() {     # gone UNIT: wait until the unit is no longer loaded
    for _ in $(seq 1 300); do systemctl is-active --quiet "$1" || { [ ! -e "/run/credentials/$1" ] && return 0; }; sleep 0.05; done; return 1
}
review_unit() { systemctl list-units --no-legend --plain --state=active,activating 'kt-exec-run-*.service' | awk '{print $1}' | head -1; }
exited() {   # exited PID: wait up to 5 s for that process to end (never blocks longer)
    for _ in $(seq 1 100); do kill -0 "$1" 2>/dev/null || return 0; sleep 0.05; done; return 1
}

echo "machine: $(. /etc/os-release; echo "$PRETTY_NAME"), $(systemctl --version | head -1), $("$PY" -V 2>&1), cryptography $("$PY" -I -c 'import cryptography; print(cryptography.__version__)')"
if [ "$LEG" = base ]; then
    git -c safe.directory='*' -C "$REPO" cat-file -e "$BASE^{commit}" || { echo "FAIL $BASE is not in this checkout (fetch-depth 0)"; exit 1; }
    CODE=/opt/kt-ci-base-tree
    install -d -m 0755 "$CODE"
    git -c safe.directory='*' -C "$REPO" archive "$BASE" | tar -x -C "$CODE"
    echo "leg: base; code under test: $BASE (its own src, deploy/bin and kt-exec-migrate, from git history)"
else
    CODE=$REPO
    echo "leg: $LEG; code under test: $HEAD_ (this checkout)"
fi

echo "== 0. the server as the bootstrap, kt-set-key and kt-exec-key leave it (the stand-ins are labelled above)"
install -d -m 0700 "$W"
install -d -m 0755 /opt/kt-ci /opt/kalshi-trading/.venv/bin /usr/local/sbin
cp -r "$CODE/src" /opt/kt-ci/src && chmod -R a+rX /opt/kt-ci
printf '#!%s -I\nimport sys\nsys.path.insert(0, "/opt/kt-ci/src")\nfrom kalshi_trading.cli import main\nsys.exit(main())\n' "$PY" \
    > /opt/kalshi-trading/.venv/bin/kt
chmod 0755 /opt/kalshi-trading/.venv/bin/kt
ln -sf "$PY" /opt/kalshi-trading/.venv/bin/python
install -m 0755 "$CODE/deploy/bin/kt" /usr/local/bin/kt
install -m 0755 "$CODE/deploy/bin/kt-emergency-stop" /usr/local/sbin/kt-emergency-stop
install -d -m 0750 -o kt -g kt /var/lib/kt/artifacts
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
install -m 0600 -o kt -g kt /root/kt-ci-keys/data.pem /etc/kt/kalshi.key              # as sudo kt-set-key leaves it
install -m 0600 -o kt -g kt /root/kt-ci-keys/exec.pem /etc/kt/exec/kalshi-exec.key    # as sudo kt-exec-key leaves it
printf 'KALSHI_PROD_EXEC_KEY_ID=ci-exec-key\nKALSHI_PROD_EXEC_PRIVATE_KEY_FILE=/etc/kt/exec/kalshi-exec.key\n' > /etc/kt/exec/env
chown root:kt /etc/kt/exec/env && chmod 0640 /etc/kt/exec/env
# The server's template: reads on, Stage B OFF (as the owner reports the server), a made-up verified fee row.
sed -e 's/^read_enabled = false /read_enabled = true  /' \
    -e 's/^version = "unset"/version = "ci-stand-in"/' \
    -e 's/^membership_confirmed = false/membership_confirmed = true /' "$CODE/deploy/etc/local.toml" > /etc/kt/local.toml
cat >> /etc/kt/local.toml <<'EOF'

# CI ONLY (tests/systemd/stage_b_review.sh): a made-up fee row for the stand-in's one market: the 7% quadratic rule.
[[fees]]
series = "KXHIGHNY"
taker_rate = "0.07"
source = "CI stand-in, not the exchange's schedule"
as_of = "2026-12-01"
verified = true
EOF
chown root:kt /etc/kt/local.toml && chmod 0640 /etc/kt/local.toml
"$PY" -I -c 'import tomllib; c = tomllib.load(open("/etc/kt/local.toml", "rb")); print("  configuration:", c["production"], c["prodcheck"], {k: c["fee_schedule"][k] for k in ("version", "membership_confirmed")}, [(f["series"], f["taker_rate"]) for f in c["fees"]])'
: > "$OLD/STOP" && chown kt:kt "$OLD/STOP"

echo "== 1. the fake exchange (TLS on 127.0.0.1; it holds the two public keys; the account has no order)"
nohup "$PY" -I "$REPO/tests/systemd/stage_b_venue.py" "$V" /root/kt-ci-keys/data.pem /root/kt-ci-keys/exec.pem > "$W/venue.log" 2>&1 &
VENUE_PID=$!
trap 'rm -f "$V/hold-get"; kill "$VENUE_PID" 2>/dev/null; true' EXIT
for _ in $(seq 1 100); do [ -s "$V/port" ] && break; sleep 0.1; done
[ -s "$V/port" ] || { show "$W/venue.log"; echo "FAIL the fake exchange did not start"; exit 1; }
# b3e31b9 sends its reads to the TRADING host, which Kalshi still answers during its transition to the read host. The
# stand-in does the same for the base leg alone; in the candidate's legs a read at the trading host is answered 421.
if [ "$LEG" = base ]; then touch "$V/transition-reads"; fi
printf 'KALSHI_PROD_KEY_ID=ci-data-key\nKALSHI_PROD_PRIVATE_KEY_FILE=/etc/kt/kalshi.key\nKT_OFFLINE=1\nKT_TEST_VENUE=127.0.0.1:%s\nKT_TEST_VENUE_CA=%s\n' \
    "$(cat "$V/port")" "$V/ca.pem" > /etc/kt/env
chown root:kt /etc/kt/env && chmod 0640 /etc/kt/env

cd /
echo "== 2. the migration of the code under test (apply, the [pilot] lines it prints, check), STOP set"
check "kt-exec-migrate apply" bash "$CODE/deploy/admin/kt-exec-migrate" apply
printf '\n[pilot]\nsender_state_dir = "/var/lib/kt-exec/state"\npeer_user = "kt"\npeer_unit = "kt-shadow.service"\nsocket = "/run/kt-pilot/pilot.sock"\npublish_dir = "/var/lib/kt/state/published"\n' >> /etc/kt/local.toml
check "kt-exec-migrate check" bash "$CODE/deploy/admin/kt-exec-migrate" check
check "the wrapper it installed is the code under test's own (0755 root:root)" \
    test "$(stat -c '%a %U:%G' /usr/local/sbin/kt-exec-run)" = "755 root:root" -a -z "$(cmp /usr/local/sbin/kt-exec-run "$CODE/deploy/bin/kt-exec-run" 2>&1)"
check "both STOP switches set" both_stops
check "Stage B switched off" switch off

if [ "$LEG" = review ]; then
    n0=$(n_req)
    review "$W/r0.out"; rc=$?
    check "a review before either key's Stage A on the record: refused (exit $rc)" is "$rc" 2
    show "$W/r0.out" 4
    check "  ... before any request" is "$(n_req)" "$n0"
fi

echo "== 3. both keys' Stage A through kt-exec-run, on the sender's record"
sudo kt-exec-run prod read-check --key data --ticker "$T" > "$W/a-data.out" 2>&1
check "Stage A, data key" grep -q '^STAGE A: PASSED' "$W/a-data.out"
sudo kt-exec-run prod read-check --key execution --ticker "$T" > "$W/a-exec.out" 2>&1
check "Stage A, execution key" grep -q '^STAGE A: PASSED' "$W/a-exec.out"
check "the account holds no order" is "$(venue 'len(s["orders"])')" 0
R0=$(rows); F0=$(settled | sed 's/ [0-9]*$//'); C0=$(sha256sum /etc/kt/local.toml)
echo "  the sender's folder now:"; files | sed 's/^/           | /'

echo "== 4. the preview with Stage B switched off: the refusal the owner saw"
n0=$(n_req); u0=$(started)
preview "$W/p-off.out"; rc=$?
check "preview refused (exit $rc)" is "$rc" 2
check "  with exactly the owner's text" is "$(tail -n 1 "$W/p-off.out" | tr -d "\r")" "$DISABLED"
check "  nothing was asked of the exchange" is "$(n_req)" "$n0"
check "  the record, the folder and the configuration unchanged; no approval, no order" nothing_stored

if [ "$LEG" = base ]; then
    echo "== 5. base: there is no review command; what the wrapper does with options"
    n0=$(n_req)
    review "$W/r-base.out"; rc=$?
    check "prodcheck review: not a command of $BASE (exit $rc)" is "$rc" 2
    grep -o "invalid choice: 'review'" "$W/r-base.out" | head -1 | sed 's/^/           | /'
    check "  nothing asked" is "$(n_req)" "$n0"
    check "  nothing changed" nothing_stored
    u0=$(started)
    sudo kt-exec-run --config /etc/kt/ci-missing.toml status > "$W/leading.out" 2>&1; rc=$?
    echo "  a leading --config (a file that does not exist): exit $rc, a unit started: $(( $(started) - u0 ))"
    check "  the engine was given that other path (it tried to read it)" grep -q "ci-missing.toml" "$W/leading.out"
    # The journal: systemd's "Started" line for a kt-exec-run unit (the wrapper gives no description: it is the
    # command line), and sudo's own line. A made-up phrase stands for an approval; only counts are shown.
    CANARY="CI-CANARY-$(od -An -N6 -tx1 /dev/urandom | tr -d ' \n')"
    sudo kt-exec-run prodcheck execute --run-id pc-0000000000000000 --approve "APPROVE-STANDIN $CANARY" > "$W/e-canary.out" 2>&1
    check "an execute with Stage B switched off: refused" is "$(tail -n 1 "$W/e-canary.out")" "$DISABLED"
    sleep 1
    echo "  journal lines holding the made-up phrase: systemd $(journalctl _PID=1 -o cat | grep -c "$CANARY"), sudo $(journalctl _COMM=sudo -o cat | grep -c "$CANARY")"
    check "  on $BASE systemd's own unit line repeats the command line, the phrase with it" test "$(journalctl _PID=1 -o cat | grep -c "$CANARY")" -ge 1
    check "both STOP switches still set" both_stops
    check "nothing armed, no order, the record unchanged" nothing_stored
    if [ "$fail" = 0 ]; then echo "PASSED (base, $BASE): the disabled preview refused with the owner's text, nothing asked or stored; no review command"; fi
    exit "$fail"
fi

if [ "$LEG" = review ]; then
    echo "== 5. the review: Stage B off, both STOP switches set, the migrated record"
    n0=$(n_req); u0=$(started)
    review "$W/r1.out"; rc=$?
    check "sudo kt-exec-run prodcheck review (exit $rc)" is "$rc" 0
    grep -v '^ *"' "$W/r1.out" | grep -v '^[][{}, ]*$' | sed 's/^/           | /'
    check "REVIEW ONLY, nothing stored" is "$(jf "$W/r1.out" '(d["review"], d["stored"])')" "('REVIEW ONLY', 'nothing')"
    check "the terms: YES 1 at 0.05; expected fee 0.0034, reservation 0.03, maximum reserved 0.08 (quadratic x1)" is "$(terms "$W/r1.out")" "$EXPECTED"
    check "what it signed: the data key's key list, the execution key's balance read, then the data key's eight reads of the market, the account and the exchange (the last two: the exchange's own status, the balance on the market's exchange shard)" is "$(since "$n0")" "$SEQUENCE"
    check "  ... as it reports them" is "$(jf "$W/r1.out" 'd["requests_signed"]')" "{'data': 9, 'execution': 1}"
    check "no order sent" is "$(venue 's["posts"]')" 0
    check "the record's rows (every table, its journal too), the folder's files and the configuration unchanged" unchanged "$R0" "$F0" "$C0"
    check "no approval on the record" is "$(armed)" 0
    check "both STOP switches still set" both_stops
    check "one unit started" is "$(( $(started) - u0 ))" 1
    check "  its credential copy gone with it" creds_gone
    echo "  the side files and the balance stamp the review leaves (a read-only SQLite reader creates the -shm, an empty -wal):"
    files | grep -e '-shm ' -e '-wal ' -e '^balance\.stamp ' | sed 's/^/           | /'
    review "$W/r1b.out"; check "a second review: the same terms" is "$(terms "$W/r1b.out")" "$EXPECTED"
    sudo kt-exec-run prodcheck review --ticker "$T" --side yes --count 9 --limit 0.95 > "$W/r-cap.out" 2>&1; rc=$?
    check "a review over the \$5 ceiling (9 at 0.95): refused (exit $rc), after its reads" refused_with "$rc" 'exceeds the hard $5.00 ceiling' "$W/r-cap.out"
    check "  nothing stored" nothing_stored

    echo "== 6. each STOP switch alone, and STOP removed during the reads"
    kt resume --confirm REMOVE-STOP > /dev/null
    n0=$(n_req); review "$W/r-s1.out"; rc=$?
    check "the feed owner's switch removed: refused (exit $rc)" refused_with "$rc" "the feed owner's STOP switch" "$W/r-s1.out"
    check "  before any request" is "$(n_req)" "$n0"
    kt stop > /dev/null
    sudo kt-exec-run resume --confirm REMOVE-STOP > /dev/null
    n0=$(n_req); review "$W/r-s2.out"; rc=$?
    check "the sender's switch removed: refused (exit $rc)" refused_with "$rc" "the sender's STOP switch" "$W/r-s2.out"
    check "  before any request" is "$(n_req)" "$n0"
    sudo kt-exec-run stop > /dev/null
    check "both set again" both_stops
    echo "  the sender's switch made again by sudo kt-exec-run stop: $(stat -c '%U:%G %a' "$NEW/STOP") (the migration made it 644; its folder is 700)"
    F0=$(settled | sed 's/ [0-9]*$//')   # the switches were made again: compare from here on with the folder as it now is
    hold /portfolio/orders
    review "$W/r-s3.out" & RV=$!
    check "a review held at its seventh read of ten (the first resting-order list)" held /portfolio/orders
    kt resume --confirm REMOVE-STOP > /dev/null
    release; wait "$RV"; rc=$?
    check "the feed owner's switch removed while it read: refused after the reads (exit $rc)" refused_with "$rc" "after the reads" "$W/r-s3.out"
    kt stop > /dev/null
    check "  nothing stored" nothing_stored

    echo "== 7. a stale Stage A (a test-only edit of the record, as kt-exec), then Stage A again"
    (cd / && sudo -u kt-exec "$PY" -I -c 'import json, sys
sys.path.insert(0, "/opt/kt-ci/src")
from kalshi_trading import ledger as L
led = L.Ledger(sys.argv[1], writer=True)
rec = json.loads(led.get_meta("stage_a:execution")); rec["ts"] -= 25 * 3600 * 1000
led.set_meta("stage_a:execution", json.dumps(rec)); led.close()' "$RECORD")
    n0=$(n_req); review "$W/r-stale.out"; rc=$?
    check "the execution key's Stage A 25 hours old: refused (exit $rc)" refused_with "$rc" "older than 24 hours" "$W/r-stale.out"
    check "  before any request" is "$(n_req)" "$n0"
    sudo kt-exec-run prod read-check --key execution --ticker "$T" > "$W/a-exec2.out" 2>&1
    check "Stage A of the execution key again" grep -q '^STAGE A: PASSED' "$W/a-exec2.out"
    R0=$(rows); F0=$(settled | sed 's/ [0-9]*$//')

    echo "== 8. two reviews at once; a Stage A while a review reads"
    n0=$(n_req)
    review "$W/c1.out" & C1=$!; review "$W/c2.out" & C2=$!
    wait "$C1"; r1=$?; wait "$C2"; r2=$?
    check "both reviews passed (exit $r1, $r2): the record's lock is shared" test "$r1" = 0 -a "$r2" = 0
    check "  the same terms" test "$(terms "$W/c1.out")" = "$EXPECTED" -a "$(terms "$W/c2.out")" = "$EXPECTED"
    check "  twenty reads between them (ten each)" is "$(( $(n_req) - n0 ))" 20
    check "  nothing stored" nothing_stored
    hold /portfolio/balance
    review "$W/c3.out" & RV=$!
    check "a review held at its execution-key read (the balance, its second request)" held /portfolio/balance
    timeout 30 sudo kt-exec-run prod read-check --key data --ticker "$T" > "$W/a-during.out" 2>&1; rc=$?
    echo "  a Stage A meanwhile: exit $rc; $(grep -m1 -o 'another kt command holds[^:]*\|another writer holds[^;]*' "$W/a-during.out" || echo 'no lock message')"
    check "  it was refused (the record's writer lock is held shared by the review)" not grep -q '^STAGE A: PASSED' "$W/a-during.out"
    release; wait "$RV"; rc=$?
    check "  the review then passed (exit $rc)" is "$rc" 0
    check "  nothing stored" nothing_stored

    echo "== 9. an interrupted review: the client disconnected, and the unit stopped"
    hold /portfolio/balance
    sudo kt-exec-run prodcheck review --ticker "$T" --side yes --count 1 --limit 0.05 > "$W/i1.out" 2>&1 & SU=$!
    check "a review held at its execution-key read (the balance, its second request)" held /portfolio/balance
    unit=$(review_unit)
    echo "  its unit: ${unit:-NONE}; its credentials meanwhile: $(ls "/run/credentials/$unit" 2>/dev/null | tr '\n' ' ')"
    kill -HUP "$SU"
    if exited "$SU"; then echo "  the client (sudo) was sent SIGHUP: it exited while the read was held"; else echo "  NOTE     the client (sudo) was sent SIGHUP and was still waiting 5 s later"; fi
    release; wait "$SU" 2>/dev/null
    check "  the unit then ended and its credential copy was removed" gone "$unit"
    echo "  the unit's own result: $(grep -c '^REVIEW ONLY:' "$W/i1.out") REVIEW ONLY line(s) written (the output file outlives the client here; a closed terminal would not)"
    check "  nothing stored, no order" nothing_stored
    check "  both switches set" both_stops
    hold /portfolio/balance
    review "$W/i2.out" & RV=$!
    check "a review held again" held /portfolio/balance
    unit=$(review_unit)
    timeout 30 systemctl stop "$unit"
    release; wait "$RV"; rc=$?
    check "  systemctl stop on its unit (exit $rc): the unit ended and its credential copy was removed" gone "$unit"
    check "  nothing stored, no order, no approval" nothing_stored
    # In a terminal (an SSH session from the iPad) the wrapper gives the unit a pseudo-terminal (--pty), not --pipe:
    # script(1) stands in for the terminal, and its hang-up for the dropped session.
    hold /portfolio/balance
    script -q -e -c "sudo kt-exec-run prodcheck review --ticker $T --side yes --count 1 --limit 0.05" /dev/null < <(sleep 120) > /dev/null 2>&1 & SC=$!
    check "a review in a terminal held at its execution-key read (the balance, its second request)" held /portfolio/balance
    unit=$(review_unit)
    echo "  its unit's standard input: $(systemctl show -p StandardInput --value "$unit" 2>/dev/null) (tty: the wrapper chose --pty)"
    kill -HUP "$SC"
    exited "$SC" || echo "  (script(1) itself had not exited 5 s after its hang-up; what is checked is the unit)"
    for _ in $(seq 1 100); do systemctl is-active --quiet "$unit" || break; sleep 0.05; done
    if systemctl is-active --quiet "$unit"; then
        echo "  NOTE     the unit outlived the terminal's hang-up until its read was answered"
    else
        ok "the terminal's hang-up ended the unit while its read was still unanswered"
    fi
    release; wait "$SC" 2>/dev/null
    check "  the unit ended, its credential copy removed" gone "$unit"
    check "  nothing stored, no order, no approval" nothing_stored
    review "$W/i3.out"; check "a review afterwards passes" is "$?" 0

    echo "== 10. the wrapper: refused before anything runs, and the commands that still work"
    u0=$(started)
    for argv in "--config /etc/kt/local.toml status" "status --config /etc/kt/local.toml" "prodcheck review --config=/etc/kt/local.toml" \
                "prod read-check --key data --key execution --ticker $T" "prod read-check --ke execution --ticker $T" "-h"; do
        # shellcheck disable=SC2086
        sudo kt-exec-run $argv > "$W/w.out" 2>&1; rc=$?
        check "refused: kt-exec-run $argv (exit $rc)" refused_with "$rc" "nothing was run" "$W/w.out"
    done
    check "  no unit was started for any of them" is "$(started)" "$u0"
    sudo kt-exec-run status > "$W/st.out" 2>&1; rc=$?
    check "sudo kt-exec-run status (exit $rc): STOP set, nothing armed or unresolved" \
        jtrue "$W/st.out" 'd["stop_switch"] is True and all(not v["armed_authorizations"] and not v["unresolved"] for v in d["ledgers"].values())'
    sudo kt-exec-run exposure > /dev/null 2>&1; check "sudo kt-exec-run exposure" is "$?" 0
    sudo kt-exec-run disarm > /dev/null 2>&1; check "sudo kt-exec-run disarm" is "$?" 0

    echo "== 11. the journal and the outputs: nothing that identifies a key or the account"
    CANARY="CI-CANARY-$(od -An -N6 -tx1 /dev/urandom | tr -d ' \n')"
    needles_init
    echo "APPROVE-STANDIN $CANARY" >> "$NEEDLES"   # given as an argument below: sudo logs it, so it is not in TYPED
    u0=$(started)
    sudo kt-exec-run prodcheck execute --run-id pc-0000000000000000 --approve "APPROVE-STANDIN $CANARY" > "$W/e-canary.out" 2>&1; rc=$?
    check "an execute given a (made-up) phrase as arguments: refused by kt-exec-run (exit $rc), no unit started" \
        test "$rc" = 2 -a "$(started)" = "$u0"
    check "  it says why, and does not repeat what was given" \
        test "$(grep -c "takes no arguments" "$W/e-canary.out")" -ge 1 -a "$(grep -c "$CANARY" "$W/e-canary.out")" = 0
    sleep 1
    j_sys=$(journalctl _PID=1 -o cat | grep -c "$CANARY"); j_sudo=$(journalctl _COMM=sudo -o cat | grep -c "$CANARY")
    echo "  journal lines holding the made-up phrase: systemd $j_sys, sudo $j_sudo"
    check "  (systemd's own lines for these units are in this journal: the fixed description appears)" \
        test "$(journalctl _PID=1 -o cat | grep -c 'kt-exec-run: one engine command as kt-exec')" -ge 1
    check "  systemd's unit lines do not repeat a command line (a fixed description)" is "$j_sys" 0
    check "  sudo logs each command line it runs, arguments and all (as configured; not changed here): this one too" test "$j_sudo" -ge 1
    echo "           (the reason execute takes no phrase as an argument any more: it is asked for on the terminal)"
    secrets=$("$PY" -I -c 'import hashlib
for k in ("ci-data-key", "ci-exec-key"):
    f = hashlib.sha256(k.encode()).hexdigest()[:12]
    print(k); print(f); print(f"prod-key-{f}-sub0")
print("user-A")')
    leaks=0
    for s in $secrets; do
        n=$( (journalctl -o cat; cat "$W"/r*.out "$W"/c*.out "$W"/i*.out) 2>/dev/null | grep -c -F -e "$s" || true)
        [ "$n" = 0 ] || { echo "           (a key id, fingerprint, account string or user id appears $n time(s))"; leaks=1; }
    done
    check "no key id, key fingerprint, account string or exchange user id in the journal or any review's output" is "$leaks" 0
    check "no run id or approval phrase in any review's output" not grep -q -E 'pc-[0-9a-f]{16}|APPROVE' "$W"/r1.out "$W"/c1.out "$W"/i3.out

    echo "== 12. Stage B switched on afterwards (disposable): a review is refused, and nothing it printed executes"
    check "Stage B switched on" switch on
    check "  and recorded on (sudo kt-exec-run prodcheck on, both STOP switches set)" recorded on
    n0=$(n_req); review "$W/r-on.out"; rc=$?
    check "a review with Stage B on: refused (exit $rc)" refused_with "$rc" "Stage B is switched on" "$W/r-on.out"
    check "  before any request" is "$(n_req)" "$n0"
    made_up "$W/made-up" "APPROVE pc-XXXXXXXXXXXXXXXX XXXXXXXXXXXXXXXX"; needle "$W/made-up"
    on_tty "$W/e-made-up.out" --type-from "$W/made-up" -- sudo kt-exec-run prodcheck execute; rc=$?
    check "an execute on a terminal, a made-up phrase ready to type (both STOP switches set): refused (exit $rc)" \
        refused_with "$rc" "no Stage B approval is armed" "$W/e-made-up.out"
    check "  before its prompt: nothing was asked for, nothing typed" test "$(grep -c "Approval phrase:" "$W/e-made-up.out")" = 0
    check "  no order, no intent, no witness line" test "$(venue 's["posts"]')" = 0 -a "$(ledger 'len(led.intents())')" = 0 -a ! -e "$NEW/stage-b.witness"
    check "Stage B recorded off (sudo kt-exec-run prodcheck off)" recorded off
    check "Stage B switched off again" switch off
    check "every read of this leg named the READ host; none went to the trading host; nothing misrouted" routed
    check "both STOP switches set at the end" both_stops
    if [ "$fail" = 0 ]; then echo "PASSED (review, $HEAD_): the review showed the owner's figures, signed ten reads, stored nothing, refused each STOP, a stale or missing Stage A, Stage B on, and every ambiguous wrapper call"; fi
    exit "$fail"
fi

# LEG=preview: the preview alone first, on this machine of its own
echo "== 5. the preview, Stage B switched on (disposable): the approval it stores"
check "Stage B switched on" switch on
check "  and recorded on (sudo kt-exec-run prodcheck on, both STOP switches set)" recorded on
n0=$(n_req)
needles_init
preview "$W/p1.out"; rc=$?
check "the preview, on a terminal (exit $rc)" is "$rc" 0
check "its terms: the same as the review's (the constant both legs check)" is "$(terms "$W/p1.out")" "$EXPECTED"
check "what it signed: the same ten reads, in the same order" is "$(since "$n0")" "$SEQUENCE"
check "an approval stored on the record (one), no intent, no order" test "$(armed)" = 1 -a "$(ledger 'len(led.intents())')" = 0 -a "$(venue 's["posts"]')" = 0
check "  its JSON holds neither the phrase nor the preview's hash" is "$(jf "$W/p1.out" '("approval_phrase" in d, "preview_hash" in d)')" "(False, False)"
check "  its terminal showed the phrase once (kept in the capture, never shown here)" phrase_of "$W/p1.out" "$W/phrase-p1"
needle "$W/phrase-p1"
echo "  (its terminal shows a run id and an approval phrase: neither is shown here)"

echo "== 6. the switch off and on again by direct edits, to the same bytes, no command between: the approval is void"
cp /etc/kt/local.toml "$W/cfg-at-preview"
check "Stage B switched off (a direct edit)" switch off
n0=$(n_req); review "$W/r-armed.out"; rc=$?
check "a review while an approval is armed: refused (exit $rc)" refused_with "$rc" "approval(s) armed on the record" "$W/r-armed.out"
check "  before any request" is "$(n_req)" "$n0"
check "Stage B switched on again (a direct edit)" switch on
check "  the configuration's bytes: the very same as at the preview" cmp -s /etc/kt/local.toml "$W/cfg-at-preview"
unstop() { kt resume --confirm REMOVE-STOP > /dev/null; sudo kt-exec-run resume --confirm REMOVE-STOP > /dev/null; }
restop() { kt stop > /dev/null; sudo kt-exec-run stop > /dev/null; }
unstop                                        # this disposable machine only: nothing but the switch can stop it now
check "  both STOP switches removed (disposable)" test ! -e "$OLD/STOP" -a ! -e "$NEW/STOP"
n0=$(n_req)
on_tty "$W/e-void.out" --type-from "$W/phrase-p1" -- sudo kt-exec-run prodcheck execute; rc=$?
restop
check "its execute on a terminal, the phrase ready to type, both STOP switches removed: refused (exit $rc), the file changed since Stage B was recorded on" \
    refused_with "$rc" "changed after Stage B was switched on" "$W/e-void.out"
check "  before its prompt: nothing was asked for" test "$(grep -c "Approval phrase:" "$W/e-void.out")" = 0
check "  before any request: nothing signed, no order, no intent, no witness line" \
    test "$(n_req)" = "$n0" -a "$(venue 's["posts"]')" = 0 -a "$(ledger 'len(led.intents())')" = 0 -a ! -e "$NEW/stage-b.witness"
check "  the approval: not used (in the record, void, until disarm or prodcheck on/off revokes it)" is "$(armed)" 1
sudo kt-exec-run disarm > "$W/disarm.out" 2>&1
check "sudo kt-exec-run disarm" is "$?" 0
check "  zero approvals armed on the record" is "$(armed)" 0
check "  the record's journal: its last disarm line revoked one" \
    is "$(ledger "json.loads(led.db.execute(\"SELECT body FROM journal WHERE kind = 'disarm' ORDER BY id DESC LIMIT 1\").fetchone()[0])['revoked']")" 1
check "  Stage B's switch recorded off by it" is "$(ledger "json.loads(led.get_meta('stage_b_switch'))['state']")" off
sudo kt-exec-run status > "$W/st.out" 2>&1
check "  sudo kt-exec-run status: no armed authorization in any ledger of the sender" jtrue "$W/st.out" 'all(not v["armed_authorizations"] for v in d["ledgers"].values())'
check "  and the switch: off, not holding" jtrue "$W/st.out" 'd["stage_b_switch"]["state"] == "off" and d["stage_b_switch"]["holds_now"] is False'
check "recorded on again (both STOP switches set): a new generation" recorded on
unstop
n0=$(n_req)
on_tty "$W/e-old.out" --type-from "$W/phrase-p1" -- sudo kt-exec-run prodcheck execute; rc=$?
restop
check "  both STOP switches set again" both_stops
check "the old phrase under the new generation, STOP switches removed: refused (exit $rc), nothing armed to type it for" \
    refused_with "$rc" "no Stage B approval is armed" "$W/e-old.out"
check "  before its prompt and any request, nothing sent" \
    test "$(grep -c "Approval phrase:" "$W/e-old.out")" = 0 -a "$(n_req)" = "$n0" -a "$(venue 's["posts"]')" = 0 -a "$(ledger 'len(led.intents())')" = 0
sleep 1
check "this boot's journal, every field of every entry: no phrase this leg showed or typed" is "$("$PY" -I "$SCAN" journal "$TYPED")" 0
check "recorded off (sudo kt-exec-run prodcheck off)" recorded off

echo "== 7. Stage B off again: a review now passes, with the preview's terms"
check "Stage B switched off" switch off
n0=$(n_req); review "$W/r-after.out"; rc=$?
check "the review (exit $rc): zero approvals armed, so the guard lets it read" is "$rc" 0
check "  its terms equal the preview's" is "$(terms "$W/r-after.out")" "$(terms "$W/p1.out")"
check "  the same ten reads" is "$(since "$n0")" "$SEQUENCE"
check "  no new approval, no order" test "$(armed)" = 0 -a "$(venue 's["posts"]')" = 0
check "every read of this leg named the READ host; none went to the trading host; nothing misrouted" routed
check "both STOP switches set at the end" both_stops
if [ "$fail" = 0 ]; then echo "PASSED (preview, $HEAD_): the preview showed the owner's figures and stored one approval; an off/on cycle by direct edits to the same bytes voided it (its execute refused before any request, STOPs removed), disarm revoked it and recorded the switch off, and prodcheck on again did not bring it back; then a review showed the same terms"; fi
exit "$fail"
