#!/usr/bin/env bash
# Stage B's operator path under a REAL systemd, through the commands the owner types, on a local fake exchange.
# CI ONLY, after tests/systemd/key_isolation.sh on the same disposable GitHub machine (it refuses to run otherwise):
#
#   bash tests/systemd/stage_b_operator.sh complete   the one order, uninterrupted
#   bash tests/systemd/stage_b_operator.sh crash      the one order, its answer held back at the exchange while
#                                                     sudo kt-emergency-stop runs; then the read-only recovery, while
#                                                     the exchange's lists still show nothing filled and once they
#                                                     show the fill, and its separate apply; then the same for the BTC
#                                                     pilot's own recovery (sudo kt-exec-run pilot recover) of an order
#                                                     whose process was killed the same way, and Kalshi's written
#                                                     statement (sudo kt-exec-run resolve-unknown) on made-up orders
#
# REAL: systemd (PID 1); the distinct users kt, kt-strategy (key_isolation.sh), kt-deploy (made here, as bootstrap.sh
# makes it) and kt-exec (the migration); sudo with Ubuntu's own rules (none added: only root may act as kt-exec);
# deploy/admin/kt-exec-migrate plan, apply and check; /usr/local/bin/kt, /usr/local/sbin/kt-exec-run (installed by the
# migration) and /usr/local/sbin/kt-emergency-stop, from this checkout; in each unit the engine's own command line with
# its credential loader (systemd's LoadCredential= copies), Ed25519 signer and HTTPS transport (one new connection a
# request, the certificate checked for the exchange's own host name), its ledgers, STOP switches and record pointer.
# STAND-INS: the exchange (tests/systemd/stage_b_venue.py: the strict stand-in over TLS on 127.0.0.1 with a throw-away
# authority; two disposable Ed25519 keys made here; an account with no orders, no fills, no position); the files sudo
# kt-set-key and sudo kt-exec-key write (written here with their owners and modes); the server's virtual environment (a
# launcher of this checkout's code under the CI's Python 3.13 and the locked cryptography); /etc/kt/local.toml (the
# server's template with Stage A and Stage B switched on and one made-up verified fee row, never so on the server);
# and in /etc/kt/env the offline test-venue settings (KT_OFFLINE=1, KT_TEST_VENUE, KT_TEST_VENUE_CA), which the engine
# honours only offline and refuses otherwise.
# NOT HERE: the real exchange or a real key; a settlement (the stand-in settles nothing; the in-process tests do);
# the BTC pilot's sender itself and its peer refusal (tests/systemd/sender_isolation.sh, tests/test_sender_e2e.py; here
# tests/systemd/pilot_order.py makes the one pilot order, in kt-exec-run's own unit); a whole-machine restore.
set -uo pipefail
[ "$(id -u)" = 0 ] || { echo "run it as root, in CI only"; exit 2; }
[ "${GITHUB_ACTIONS:-}" = true ] || { echo "CI only"; exit 2; }
[ -e /run/kt-ci-disposable ] || { echo "run tests/systemd/key_isolation.sh first (it checks the machine is disposable)"; exit 2; }
SCENARIO=${1:-}
case "$SCENARIO" in complete | crash) ;; *) echo "usage: $0 complete|crash"; exit 2 ;; esac
PY=${KT_CI_PYTHON:?the CI\'s Python 3.13, with the locked cryptography}
"$PY" -I -c 'import cryptography' || { echo "no cryptography in $PY"; exit 2; }
REPO=$(cd "$(dirname "$0")/../.." && pwd)
echo "code under test: $(git -c safe.directory='*' -C "$REPO" rev-parse HEAD) (this checkout, run in place of the server's)"
T=KXHIGHNY-27JAN01-T50                      # the stand-in's one market: unrelated, not crypto
V=/run/kt-ci-venue
W=/run/kt-ci-work
OLD=/var/lib/kt/state
NEW=/var/lib/kt-exec/state
RECORD=$NEW/prodcheck.db
fail=0
ok()      { echo "  ok       $*"; }
bad()     { echo "  FAIL     $*"; fail=1; }
check()   { local what=$1; shift; if "$@"; then ok "$what"; else bad "$what"; fi; }
refused() { local what=$1; shift; if "$@" >/dev/null 2>&1; then bad "$what: it was NOT refused"; else ok "refused: $what"; fi; }
not()     { ! "$@"; }
is()      { [ "$1" = "$2" ] || { echo "           (got: $1; expected: $2)"; return 1; }; }
venue()   { "$PY" -I -c 'import json, sys; s = json.load(open(sys.argv[1])); print(eval(sys.argv[2], {"s": s}))' "$V/state.json" "$1"; }
routed()  { is "$(venue "(all(r['host'] == ('external-api-read.kalshi.com' if r['method'] == 'GET' else 'external-api.kalshi.com') for r in s['routes']), len(s['misrouted']), s['reads_at_the_trading_host'])")" "(True, 0, 0)"; }
jf()      { "$PY" -I -c 'import json, sys
t = open(sys.argv[1]).read()
d = json.loads(t[t.index("{"):t.rindex("}") + 1])
print(eval(sys.argv[2], {"d": d}))' "$1" "$2"; }
ledger() {   # an expression on the record, read as kt-exec through the engine's own read-only Ledger
    (cd / && sudo -u kt-exec "$PY" -I -c 'import json, sys
sys.path.insert(0, "/opt/kt-ci/src")
from kalshi_trading import ledger as L
from kalshi_trading.modes import prodcheck
led = L.Ledger(sys.argv[1], readonly=True)
print(eval(sys.argv[2]))' "$RECORD" "$1")
}
nothing_sent() { is "$(ledger 'len(led.intents())')" 0 && is "$(venue 's["posts"]')" 0; }
ANSWERS=$NEW/order-answers.jsonl            # what the exchange answered to each order, as it came (order_answers.py)
answers() {  # an expression on that file's lines; "no file" where there is none
    [ -e "$ANSWERS" ] || { echo "no file"; return; }
    "$PY" -I -c 'import json, sys
rows = [json.loads(x) for x in open(sys.argv[1]).read().splitlines()]
print(eval(sys.argv[2], {"rows": rows}))' "$ANSWERS" "$1"
}
. "$REPO/tests/systemd/owner_tty.sh"     # the owner's terminal: on_tty, phrase_of, typed_execute, the leak scans
preview() {  # preview CAPTURE: Stage B's preview, through kt-exec-run on a terminal (its phrase is shown there only)
    on_tty "$1" -- sudo kt-exec-run prodcheck preview --ticker "$T" --side yes --count 1 --limit 0.15
}
execute() { typed_execute "$@"; }   # execute PREVIEW_CAPTURE CAPTURE
started_units() { journalctl _PID=1 -o cat 2>/dev/null | grep -c 'kt-exec-run: one engine command as kt-exec' || true; }
show() { sed 's/^/           | /' "$1" | head -n "${2:-40}"; }
recorded() {  # recorded on|off: Stage B's switch in the record, by the candidate's own command
    sudo kt-exec-run prodcheck "$1" > "$W/switch-$1.out" 2>&1 || { show "$W/switch-$1.out"; return 1; }
    grep -q -F "Stage B switched $(echo "$1" | tr a-z A-Z) in its record" "$W/switch-$1.out"
}
switch_is() { is "$(ledger "json.loads(led.get_meta('stage_b_switch') or '{}').get('state')")" "$1"; }   # switch_is on|off|None
passed_a() { grep -q '^STAGE A: PASSED' "$1"; }   # Stage A prints its checks, then this verdict line
sender_summary() { grep -A 2 "the sender's ledgers" "$1" | grep -q "$2"; }   # the emergency stop's lines on kt-exec's ledgers
since() {   # since N: what was signed after the first N requests, by key (role, method, path)
    "$PY" -I -c 'import json, sys
s = json.load(open(sys.argv[1]))
for k in sorted({(r["key"], r["method"], r["path"]) for r in s["requests"][int(sys.argv[2]):]}):
    print("           %-10s %-4s %s" % k)' "$V/state.json" "$1"
}

echo "machine: $(. /etc/os-release; echo "$PRETTY_NAME"), $(systemctl --version | head -1), $("$PY" -V 2>&1), cryptography $("$PY" -I -c 'import cryptography; print(cryptography.__version__)')"
echo "scenario: $SCENARIO"

echo "== 0. the server as the bootstrap, kt-set-key and kt-exec-key leave it (the stand-ins are labelled above)"
install -d -m 0700 "$W"
needles_init
# the code's user (bootstrap.sh makes it; key_isolation.sh does not need it): one more ordinary user to refuse below
id -u kt-deploy > /dev/null 2>&1 || useradd --system --user-group --home-dir /nonexistent --no-create-home --shell /usr/sbin/nologin kt-deploy
install -d -m 0755 /opt/kt-ci /opt/kalshi-trading/.venv/bin /usr/local/sbin
cp -r "$REPO/src" /opt/kt-ci/src && chmod -R a+rX /opt/kt-ci
printf '#!%s -I\nimport sys\nsys.path.insert(0, "/opt/kt-ci/src")\nfrom kalshi_trading.cli import main\nsys.exit(main())\n' "$PY" \
    > /opt/kalshi-trading/.venv/bin/kt
chmod 0755 /opt/kalshi-trading/.venv/bin/kt
ln -sf "$PY" /opt/kalshi-trading/.venv/bin/python
install -m 0755 "$REPO/deploy/bin/kt" /usr/local/bin/kt
install -m 0755 "$REPO/deploy/bin/kt-emergency-stop" /usr/local/sbin/kt-emergency-stop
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
sed -e 's/^read_enabled = false /read_enabled = true  /' \
    -e '/^\[prodcheck\]/,/^\[/ s/^enabled = false /enabled = true  /' \
    -e 's/^version = "unset"/version = "ci-stand-in"/' \
    -e 's/^membership_confirmed = false/membership_confirmed = true /' "$REPO/deploy/etc/local.toml" > /etc/kt/local.toml
cat >> /etc/kt/local.toml <<'EOF'

# CI ONLY (tests/systemd/stage_b_operator.sh): a made-up fee row for the stand-in's one market.
[[fees]]
series = "KXHIGHNY"
taker_rate = "0.07"
source = "CI stand-in, not the exchange's schedule"
as_of = "2026-12-01"
verified = true
EOF
printf '\n# CI ONLY: the read-only timing diagnostic switched on, to show it blocked before the migration and data-key-only after\n[timing_diagnostic]\nenabled = true\n' >> /etc/kt/local.toml
chown root:kt /etc/kt/local.toml && chmod 0640 /etc/kt/local.toml
"$PY" -I -c 'import tomllib; c = tomllib.load(open("/etc/kt/local.toml", "rb")); print("  configuration:", c["production"], c["prodcheck"], {k: c["fee_schedule"][k] for k in ("version", "membership_confirmed")}, [f["series"] for f in c["fees"]])'
: > "$OLD/STOP" && chown kt:kt "$OLD/STOP"

echo "== 1. the fake exchange (TLS on 127.0.0.1; it holds the two public keys; the account has no order)"
nohup "$PY" -I "$REPO/tests/systemd/stage_b_venue.py" "$V" /root/kt-ci-keys/data.pem /root/kt-ci-keys/exec.pem > "$W/venue.log" 2>&1 &
VENUE_PID=$!
trap 'kill "$VENUE_PID" 2>/dev/null; true' EXIT
for _ in $(seq 1 100); do [ -s "$V/port" ] && break; sleep 0.1; done
[ -s "$V/port" ] || { show "$W/venue.log"; echo "FAIL the fake exchange did not start"; exit 1; }
show "$W/venue.log" 2
printf 'KALSHI_PROD_KEY_ID=ci-data-key\nKALSHI_PROD_PRIVATE_KEY_FILE=/etc/kt/kalshi.key\nKT_OFFLINE=1\nKT_TEST_VENUE=127.0.0.1:%s\nKT_TEST_VENUE_CA=%s\n' \
    "$(cat "$V/port")" "$V/ca.pem" > /etc/kt/env
chown root:kt /etc/kt/env && chmod 0640 /etc/kt/env
check "the account holds no order and no fill" is "$(venue '(len(s["orders"]), len(s["fills"]))')" "(0, 0)"

cd /
echo "== 2. before the migration, as kt (the installed layout): the execution key's Stage A, into the old ledger"
kt prod read-check --key execution --ticker "$T" > "$W/a-old.out" 2>&1
check "Stage A of the execution key passed as kt (an old record, which the sender will not count)" passed_a "$W/a-old.out"
n0=$(venue 'len(s["requests"])')
kt timing-diagnostic --ticker "$T" --samples 2 --interval 1 > "$W/td-before.out" 2>&1
check "the timing diagnostic, as kt before the migration: BLOCKED (exit 2), the engine's user can read the execution key" is "$?" 2
grep -q "not kept from the execution key" "$W/td-before.out" || bad "  it does not say why"
show "$W/td-before.out" 3
check "  ... and it asked the exchange nothing" is "$(venue 'len(s["requests"])')" "$n0"

echo "== 3. the migration (plan, apply, check), with the STOP switch set"
bash "$REPO/deploy/admin/kt-exec-migrate" plan > "$W/plan.out" 2>&1; show "$W/plan.out" 60
check "kt-exec-migrate apply" bash "$REPO/deploy/admin/kt-exec-migrate" apply
printf '\n[pilot]\nsender_state_dir = "/var/lib/kt-exec/state"\npeer_user = "kt"\npeer_unit = "kt-shadow.service"\nsocket = "/run/kt-pilot/pilot.sock"\npublish_dir = "/var/lib/kt/state/published"\n' >> /etc/kt/local.toml
check "kt-exec-migrate check" bash "$REPO/deploy/admin/kt-exec-migrate" check
echo "  the record pointer: $(cat /etc/kt/stage-b-record)"
check "the sender's STOP switch is set by the migration" test -e "$NEW/STOP"
check "Stage B's switch: never recorded on the sender's record" switch_is None
n0=$(venue 'len(s["requests"])')
check "Stage B's switch recorded on (sudo kt-exec-run prodcheck on: enabled = true, both STOP switches set, files only)" recorded on
check "  ... and it signed nothing" is "$(venue 'len(s["requests"])')" "$n0"

echo "== 4. both keys' Stage A through kt-exec-run, on the sender's record"
preview "$W/p0.out"
check "a preview before a fresh Stage A on the record is refused" is "$?" 2
show "$W/p0.out" 4
check "  ... and it reserved nothing" nothing_sent
n0=$(venue 'len(s["requests"])')
sudo kt-exec-run prod read-check --key data --ticker "$T" > "$W/a-data.out" 2>&1
check "Stage A, data key, through kt-exec-run" passed_a "$W/a-data.out"
sudo kt-exec-run prod read-check --key execution --ticker "$T" > "$W/a-exec.out" 2>&1
check "Stage A, execution key, through kt-exec-run" passed_a "$W/a-exec.out"
show "$W/a-exec.out" 60
echo "  what the two Stage A signed, by key:"
since "$n0"
check "the account still holds no order: who it is came from the data key's key list and the execution key's own balance read, not a trade" \
    is "$(venue 'len(s["orders"])')" 0

echo "== 4b. the timing diagnostic after the migration, as kt: data-key GETs only, no ledger or STOP change"
n0=$(venue 'len(s["requests"])')
ledger_bytes() { sha256sum "$OLD"/prodcheck.db* "$NEW"/prodcheck.db* 2>/dev/null | grep -v -e '-shm$' -e '\.lock$' | sort; }   # read as bytes; no ledger is opened
before=$(ledger_bytes)
kt timing-diagnostic --ticker "$T" --samples 2 --interval 1 > "$W/td-after.out" 2>&1
check "the timing diagnostic ran as kt after the migration (exit 0)" is "$?" 0
grep '"connections"\|TIMING DIAGNOSTIC' -A 6 "$W/td-after.out" | head -8 | sed 's/^/           | /'
since "$n0"
check "  ... two samples of six reads and the key list: 13 requests, every one a GET signed by the data key" \
    is "$(venue "(len(s['requests']) - $n0, all(r['key'] == 'data' and r['method'] == 'GET' for r in s['requests'][$n0:]))")" "(13, True)"
check "  ... no order was sent and no ledger changed" is "$(venue 's["posts"]'):$(ledger_bytes)" "0:$before"
check "  ... both STOP switches are still set" test -e "$OLD/STOP" -a -e "$NEW/STOP"

echo "== 5a. the approval phrase: shown on the owner's terminal only, typed back with echo off (Prompt 21, item 3)"
# Each step through the installed wrapper and sudo, both STOP switches set: no step here can send anything.
# Every process's arguments and environment are read every 20 ms from here to the end of the scenario, for each
# phrase shown or typed so far (section 10 reports it); first the watch's own control.
made_up "$W/legacy" "APPROVE pc-XXXXXXXXXXXXXXXX XXXXXXXXXXXXXXXX"
cat "$W/legacy" >> "$NEEDLES"                 # given as an argument below: sudo logs it, so it is not in TYPED
rm -f "$W/until-control" "$W/until"
"$PY" -I "$SCAN" watch "$W/legacy" "$W/watch-control" "$W/until-control" &
WATCH=$!
sleep 0.3
"$PY" -I -c 'import time; time.sleep(0.6)' "$(cat "$W/legacy")"
touch "$W/until-control"; wait "$WATCH"
check "the process watch's own control: it sees a made-up marker held as a process's argument" test "$(cut -d' ' -f1 "$W/watch-control")" -ge 1
"$PY" -I "$SCAN" watch "$TYPED" "$W/watch" "$W/until" &
WATCHER=$!
n0=$(venue 'len(s["requests"])'); a0=$(ledger 'len(led.armed())')
sudo kt-exec-run prodcheck preview --ticker "$T" --side yes --count 1 --limit 0.15 > "$W/p-file.out" 2>&1; rc=$?
check "a preview whose output goes to a file (no terminal): refused (exit $rc), nothing stored, nothing signed" \
    test "$rc" = 2 -a "$(ledger 'len(led.armed())')" = "$a0" -a "$(venue 'len(s["requests"])')" = "$n0"
check "  it says why: it needs the owner's terminal" grep -q "needs your terminal" "$W/p-file.out"
preview "$W/pt.out"; rc=$?
check "a preview on a terminal (exit $rc): one approval stored" test "$rc" = 0 -a "$(ledger 'len(led.armed())')" = "$(( a0 + 1 ))"
check "  its JSON holds neither the phrase nor the preview's hash" is "$(jf "$W/pt.out" '("approval_phrase" in d, "preview_hash" in d)')" "(False, False)"
check "  the terminal showed its phrase exactly once (kept in the capture, not printed here)" phrase_of "$W/pt.out" "$W/phrase-pt"
needle "$W/phrase-pt"
n1=$(venue 'len(s["requests"])')              # after the preview's own reads: nothing below may sign another one
u0=$(started_units)
"$PY" -I -c 'import os, subprocess, sys
p = open(sys.argv[1]).read().strip()
r = subprocess.run(["sudo", "kt-exec-run", "prodcheck", "execute", "--approve", p], stdin=subprocess.DEVNULL, capture_output=True)
open(sys.argv[2], "wb").write(r.stdout + r.stderr)
sys.exit(r.returncode)' "$W/legacy" "$W/e-legacy.out"; rc=$?
check "execute given a (made-up) phrase as an argument: refused by kt-exec-run (exit $rc), no unit started" \
    test "$rc" = 2 -a "$(started_units)" = "$u0"
check "  it says why, and does not repeat what was given" test "$(grep -c "takes no arguments" "$W/e-legacy.out")" -ge 1 -a "$(holding "$W/legacy" "$W/e-legacy.out")" = 0
sleep 1
"$PY" -I "$SCAN" journal "$W/legacy" > "$W/j-legacy" 2>&1
echo "  journal entries holding that argument: $(cat "$W/j-legacy") (sudo logs every command line it runs, as configured: the reason no phrase is given as one any more)"
for how in ctrl-c ctrl-d hang-up; do
    on_tty "$W/e-$how.out" --$how -- sudo kt-exec-run prodcheck execute; rc=$?
    check "$how at execute's hidden prompt: refused (exit $rc)" test "$rc" != 0
    check "  nothing used: the approval still armed, no intent, nothing signed (armed, intents, requests)" \
        is "$(ledger 'len(led.armed())') $(ledger 'len(led.intents())') $(venue 'len(s["requests"])')" "$(( a0 + 1 )) 0 $n1"
    check "  ... and no kt-exec-run unit is left running" no_units
done
grep -q "interrupted (Ctrl-C) at the prompt: nothing was used" "$W/e-ctrl-c.out" || bad "  Ctrl-C: the refusal does not say so"
grep -q "nothing was typed (the input ended)" "$W/e-ctrl-d.out" || bad "  Ctrl-D: the refusal does not say so"
made_up "$W/long" "$(printf 'X%.0s' $(seq 1 300))"
needle "$W/long"
on_tty "$W/e-long.out" --type-from "$W/long" -- sudo kt-exec-run prodcheck execute; rc=$?
check "a 300-character line at the prompt: refused whole (exit $rc)" \
    test "$rc" = 2 -a "$(grep -c "longer than any approval phrase" "$W/e-long.out")" -ge 1
check "  nothing used or signed (armed, intents, requests)" \
    is "$(ledger 'len(led.armed())') $(ledger 'len(led.intents())') $(venue 'len(s["requests"])')" "$(( a0 + 1 )) 0 $n1"
"$PY" -I -c 'import os, secrets, sys
run = open(sys.argv[1], "rb").read().split()[1].decode()
fd = os.open(sys.argv[2], os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
os.write(fd, f"APPROVE {run} {secrets.token_hex(8)}\n".encode())
os.close(fd)' "$W/phrase-pt" "$W/wrong"
needle "$W/wrong"
on_tty "$W/e-wrong.out" --type-from "$W/wrong" -- sudo kt-exec-run prodcheck execute; rc=$?
check "the right run id with a made-up code at the prompt: refused (exit $rc)" test "$rc" = 2
check "  nothing used or signed (armed, intents, requests)" \
    is "$(ledger 'len(led.armed())') $(ledger 'len(led.intents())') $(venue 'len(s["requests"])')" "$(( a0 + 1 )) 0 $n1"
check "  its reason: not this preview's phrase" grep -q "approval does not match this exact preview" "$W/e-wrong.out"
# The owner's way: an interactive shell, the command typed at its prompt, the phrase at execute's prompt.
cat > "$W/steps.json" <<STEPS
[{"wait": "CI-PS1> ", "type": "sudo kt-exec-run prodcheck execute\r"},
 {"wait": "Approval phrase: ", "type_from": "$W/phrase-pt"},
 {"wait": "CI-PS1> ", "type": "history -a; exit\r"}]
STEPS
env -i HOME="$W" PATH=/usr/sbin:/usr/bin:/sbin:/bin TERM=dumb HISTFILE="$W/history" PS1='CI-PS1> ' \
    "$PY" -I "$DRIVE" --capture "$W/e-shell.out" --steps "$W/steps.json" -- bash --norc --noprofile -i; rc=$?
check "the phrase typed at the prompt of execute, run from an interactive shell (exit $rc): the approval used" \
    test "$rc" = 0 -a "$(ledger 'len(led.armed())')" = "$a0"
check "  blocked before any reservation by the STOP switches: nothing reserved, nothing sent" \
    test "$(grep -c stop_switch "$W/e-shell.out")" -ge 1 -a "$(ledger 'len(led.intents())')" = 0 -a "$(venue 's["posts"]')" = 0
check "  the shell's history holds the command and not the phrase" \
    test "$(grep -c -x "sudo kt-exec-run prodcheck execute" "$W/history")" = 1 -a "$(holding "$NEEDLES" "$W/history")" = 0
check "  no execute's terminal shows what was typed (echo off), nor any refusal" \
    is "$(holding "$TYPED" "$W"/e-*.out)" 0
sleep 1                                       # journald and rsyslog: what was logged is written by now
j_typed=$("$PY" -I "$SCAN" journal "$TYPED")
check "this boot's journal, every field of every entry (systemd's, sudo's, every unit's): no phrase shown or typed ($j_typed)" is "$j_typed" 0
check "  the same scan's control: it finds the made-up phrase that was given as an argument (sudo logged that)" \
    test "$(cat "$W/j-legacy")" -ge 1
for d in /var/log /var/lib/kt /var/lib/kt-exec /etc/kt /etc/sudoers.d /tmp /var/tmp /root /home; do
    n=$(holding "$TYPED" "$d")
    check "  no file under $d holds a phrase shown or typed (the ledgers, their journals and the witness included)" is "$n" 0
done
echo "  files under /var/log holding the made-up argument (sudo's log, as configured): $(holding "$W/legacy" /var/log)"

echo "== 5. both STOP switches and the emergency stop, before the one order: each refusal spends no attempt"
preview "$W/p1.out"
check "a preview works with both STOP switches set (it is read-only)" is "$(jf "$W/p1.out" 'bool(d["run_id"])')" True
execute "$W/p1.out" "$W/e1.out"
check "execute with both switches set: blocked before any reservation (stop_switch), nothing sent" nothing_sent
grep -q stop_switch "$W/e1.out" || bad "  stop_switch is not in its output"
refused "the same approval again (single use: a fresh preview is needed)" execute "$W/p1.out" "$W/e1b.out"
kt resume --confirm REMOVE-STOP > /dev/null
check "  the feed owner's switch removed by kt resume, the sender's still set" test ! -e "$OLD/STOP" -a -e "$NEW/STOP"
preview "$W/p2.out" && execute "$W/p2.out" "$W/e2.out"
check "execute with the sender's switch alone set: blocked, nothing sent" nothing_sent
sudo kt-exec-run resume --confirm REMOVE-STOP > /dev/null; kt stop > /dev/null
check "  the sender's switch removed by kt-exec-run resume, the feed owner's set by kt stop" test -e "$OLD/STOP" -a ! -e "$NEW/STOP"
preview "$W/p3.out" && execute "$W/p3.out" "$W/e3.out"
check "execute with the feed owner's switch alone set: blocked, nothing sent" nothing_sent
kt resume --confirm REMOVE-STOP > /dev/null
check "  both switches clear" test ! -e "$OLD/STOP" -a ! -e "$NEW/STOP"
kt-emergency-stop > "$W/estop1.out" 2>&1
check "sudo kt-emergency-stop (nothing running)" is "$?" 0
check "  it set both switches" test -e "$OLD/STOP" -a -e "$NEW/STOP"
check "  its summary covers the sender's ledgers: nothing armed, nothing unresolved" sender_summary "$W/estop1.out" "unresolved orders     0"
check "  it recorded Stage B's switch off (its disarm, as kt-exec)" grep -q -F "Stage B's switch recorded off" "$W/estop1.out"
check "  ... in the record" switch_is off
n0=$(venue 'len(s["requests"])')
preview "$W/p4x.out"
check "a preview after the emergency stop: refused before any request, Stage B's switch is off in its record" \
    test "$?" = 2 -a "$(venue 'len(s["requests"])')" = "$n0"
grep -q "switched off in its record" "$W/p4x.out" || bad "  it does not say why"
check "Stage B's switch recorded on again (both STOP switches still set)" recorded on
preview "$W/p4.out" && execute "$W/p4.out" "$W/e4.out"
check "execute after the emergency stop: blocked, nothing sent" nothing_sent
for f in e1 e2 e3 e4; do echo "  $f: $(jf "$W/$f.out" '(d["engine_status"], d["reason"], d["submitted"])')"; done

echo "== 6. the one order ($SCENARIO)"
check "no order was sent so far, and no answer to one is on file" is "$(answers 'len(rows)')" "no file"
kt resume --confirm REMOVE-STOP > /dev/null; sudo kt-exec-run resume --confirm REMOVE-STOP > /dev/null
preview "$W/p5.out"
if [ "$SCENARIO" = complete ]; then
    execute "$W/p5.out" "$W/e5.out"
    check "execute exited 0" is "$?" 0
    show "$W/e5.out" 30
    check "FILLED, the fill confirmed, the position reconciled, the proof stored" \
        is "$(jf "$W/e5.out" '(d["status"], d["fill_confirmed"], d["position_reconciled"], d["stage_b_proof"]["proven"])')" "('FILLED', True, True, True)"
    check "one order reached the exchange" is "$(venue 's["posts"]')" 1
    check "Stage B passed on the record" is "$(ledger 'prodcheck.stage_b_passed(led)')" True
    check "what the exchange answered is kept from inside the command's sandbox: one line, HTTP 201, nothing cut out, this order's own id" \
        is "$(answers '(len(rows), rows[0]["mode"], rows[0]["http_status"], rows[0]["body_scrubbed"], "order_id" in rows[0]["body"], rows[0]["client_order_id"])')" \
        "(1, 'prodcheck', 201, False, True, '$(ledger 'led.intents()[0]["client_order_id"]')')"
    check "  the file is the sender's user's alone (its group is the key holders' own, and may not read it)" \
        is "$(stat -c '%U:%G %a' "$ANSWERS")" "kt-exec:kt-sender 600"
    for user in kt kt-strategy kt-deploy; do
        refused "user $user reads it" systemd-run --quiet --wait --pipe --collect -p User=$user /bin/cat "$ANSWERS"
    done
    check "  it holds no approval phrase, no key id and nothing of the request's headers" \
        test "$(holding "$NEEDLES" "$ANSWERS")" = 0 -a "$(grep -c -i -e ci-exec-key -e ci-data-key -e kalshi-access "$ANSWERS")" = 0
else
    : > "$V/hold"
    execute "$W/p5.out" "$W/e5.out" &
    EX=$!
    for _ in $(seq 1 200); do [ "$(venue 's["posts"]')" = 1 ] && break; sleep 0.05; done
    t0=$(date +%s%N)
    check "the order reached the exchange (one POST), its answer held back there" is "$(venue 's["posts"]')" 1
    unit=$(systemctl list-units --no-legend --plain --state=active 'kt-exec-run-*.service' | awk '{print $1}' | head -1)
    cred=/run/credentials/$unit
    echo "  the command's unit: ${unit:-NONE}; its credentials: $(ls "$cred" 2>/dev/null | tr '\n' ' ')"
    for user in kt kt-strategy; do
        refused "user $user reads $cred/kalshi-exec.key" systemd-run --quiet --wait --pipe --collect -p User=$user /bin/cat "$cred/kalshi-exec.key"
    done
    refused "a kt-exec process in a unit with kt-exec-run's own sandbox reads it" \
        systemd-run --quiet --wait --pipe --collect --uid=kt-exec --gid=kt-exec -p "SupplementaryGroups=kt kt-strategy" -p UMask=0077 \
        -p ProtectSystem=strict -p ReadWritePaths=/var/lib/kt-exec/state -p ProtectHome=yes -p PrivateTmp=yes -p NoNewPrivileges=yes \
        /bin/cat "$cred/kalshi-exec.key"
    if systemd-run --quiet --wait --pipe --collect -p User=kt-exec /bin/cat "$cred/kalshi-exec.key" > /dev/null 2>&1; then
        echo "  NOTE     a kt-exec process WITHOUT a sandbox (only root can start one) CAN read it while the command runs"
    else
        ok "refused: a kt-exec process without a sandbox reads it"
    fi
    refused "user kt runs a command as kt-exec through sudo" systemd-run --quiet --wait --pipe --collect -p User=kt /usr/bin/sudo -n -u kt-exec /bin/true
    refused "user kt starts a kt-exec unit through systemd" systemd-run --quiet --wait --pipe --collect -p User=kt /usr/bin/systemd-run --quiet --wait --uid=kt-exec /bin/true
    t1=$(date +%s%N)
    kt-emergency-stop > "$W/estop2.out" 2>&1
    rc_stop=$?
    wait "$EX"
    rm -f "$V/hold"
    echo "  the checks above took $(( (t1 - t0) / 1000000 )) ms; the engine's own wait for an answer is 5 s"
    show "$W/estop2.out" 30
    check "sudo kt-emergency-stop, while the order waited" is "$rc_stop" 0
    check "  it stopped the command before its answer came (no result printed)" not grep -q engine_status "$W/e5.out"
    check "  the command's unit is gone, its credential copy with it" test ! -e "$cred"
    check "  both STOP switches set" test -e "$OLD/STOP" -a -e "$NEW/STOP"
    check "  its summary shows the sender's unresolved order (Stage B's record is the sender's)" \
        sender_summary "$W/estop2.out" "unresolved orders     1"
    st=$(ledger 'led.intents()[0]["status"]')
    check "the intent is $st: written before the order, its answer never recorded" test "$st" = SENT -o "$st" = UNKNOWN
    check "one order at the exchange, filled there" is "$(venue '(s["posts"], len(s["orders"]), s["orders"][0]["status"], len(s["fills"]))')" "(1, 1, 'executed', 1)"
    check "the command was stopped before an answer came, so none is on file (docs/RUNBOOK.md says so)" is "$(answers 'len(rows)')" "no file"

    echo "== 7. the read-only recovery, shown first and then applied: STOP set, Stage B switched off, the data key only"
    sed -i '/^\[prodcheck\]/,/^\[/ s/^enabled = true /enabled = false/' /etc/kt/local.toml
    n1=$(venue 'len(s["requests"])')
    record_rows() { ledger '[sorted(map(tuple, led.db.execute("SELECT * FROM " + t))) for t in ("intents", "fills", "settlements", "meta", "journal")]' | sha256sum; }
    kept=$(record_rows)
    : > "$V/behind"
    sudo kt-exec-run prodcheck recover > "$W/r0.out" 2>&1
    check "recover while every list still shows the order ended with nothing filled: exit 3, still open" is "$?" 3
    show "$W/r0.out" 40
    check "  it calls that no zero fill, offers nothing to apply and changed nothing" \
        test "$(jf "$W/r0.out" '(d["intents"][0]["now"], d["to_apply"], d["plan"], len(d["unresolved"]))')" = "('$st', [], None, 1)" -a "$(record_rows)" = "$kept"
    rm -f "$V/behind"
    sudo kt-exec-run prodcheck recover > "$W/r1.out" 2>&1
    check "recover once the lists show the fill: an inspection, exit 3 (it can be applied)" is "$?" 3
    show "$W/r1.out" 50
    check "  it changed nothing" is "$(record_rows)" "$kept"
    code=$(jf "$W/r1.out" 'd["plan"]')
    sudo kt-exec-run prodcheck recover --apply --plan 000000000000 --by "CI: the owner" > "$W/r1a.out" 2>&1
    check "an apply that names another plan: refused, nothing changed" test "$?" = 2 -a "$(record_rows)" = "$kept"
    sudo kt-exec-run prodcheck recover --apply --plan "$code" --by "CI: the owner" > "$W/r1b.out" 2>&1
    check "the separate apply of the plan shown: exit 0" is "$?" 0
    show "$W/r1b.out" 50
    check "the order settled from the exchange's records: FILLED" is "$(jf "$W/r1b.out" 'd["intents"][0]["now"]')" FILLED
    check "the proof stored: a confirmed fill, the position matching its fills" is "$(jf "$W/r1b.out" 'd["proof"]["proven"]')" True
    check "halted for the owner's review: Stage B not passed yet" is "$(jf "$W/r1b.out" '(bool(d["halted"]), d["stage_b_passed"])')" "(True, False)"
    refused "the same apply again" sudo kt-exec-run prodcheck recover --apply --plan "$code" --by "CI: the owner"
    check "every request it made: the data key's, a read" is "$(venue "sorted({(r['key'], r['method']) for r in s['requests'][$n1:]})")" "[('data', 'GET')]"
    echo "  what it read:"
    since "$n1"
    check "still one order at the exchange" is "$(venue 's["posts"]')" 1
    sudo kt-exec-run prodcheck recover > "$W/r2.out" 2>&1
    check "recover again: exit 0, nothing to apply" is "$?" 0
    check "  its note" is "$(jf "$W/r2.out" 'd["intents"][0]["note"]')" "settled in the record, and the exchange agrees"
    sudo kt-exec-run clear-halt --db "$RECORD" --by "CI: the owner, after reviewing the recovery" > /dev/null
    check "after the owner clears the halt: Stage B passed on the record" is "$(ledger 'prodcheck.stage_b_passed(led)')" True
    sed -i '/^\[prodcheck\]/,/^\[/ s/^enabled = false/enabled = true /' /etc/kt/local.toml
    kt resume --confirm REMOVE-STOP > /dev/null; sudo kt-exec-run resume --confirm REMOVE-STOP > /dev/null
fi

echo "== 8. the one-shot rule"
refused "a second preview" preview "$W/p6.out"
check "  its reason: no second attempt is authorized" grep -q "no second attempt is authorized" "$W/p6.out"
refused "the used approval again" execute "$W/p5.out" "$W/e6.out"
n2=$(venue 'len(s["requests"])')
sudo kt-exec-run prodcheck recover > "$W/r3.out" 2>&1
check "recover now changes nothing" is "$(jf "$W/r3.out" '(d["intents"][0]["note"], d["stage_b_passed"])')" "('settled in the record, and the exchange agrees', True)"
check "  and signed reads only, with the data key" is "$(venue "sorted({(r['key'], r['method']) for r in s['requests'][$n2:]})")" "[('data', 'GET')]"
check "one order in all at the exchange" is "$(venue 's["posts"]')" 1
# Every ordinary user of the server (the engine's, the strategy's, the code's): none can act as kt-exec, start one of
# its units, or run the administrator's commands. Only root (the owner's sudo login) can.
for user in kt kt-strategy kt-deploy; do
    refused "user $user runs a command as kt-exec through sudo" systemd-run --quiet --wait --pipe --collect -p User=$user /usr/bin/sudo -n -u kt-exec /bin/true
    refused "user $user starts a kt-exec unit through systemd" systemd-run --quiet --wait --pipe --collect -p User=$user /usr/bin/systemd-run --quiet --wait --uid=kt-exec /bin/true
    refused "user $user runs sudo kt-exec-run" systemd-run --quiet --wait --pipe --collect -p User=$user /usr/bin/sudo -n /usr/local/sbin/kt-exec-run status
    refused "user $user runs kt-exec-run without sudo" systemd-run --quiet --wait --pipe --collect -p User=$user /usr/local/sbin/kt-exec-run status
    refused "user $user starts the pilot's sender" systemd-run --quiet --wait --pipe --collect -p User=$user /usr/bin/systemctl start kt-exec-sender@ci-probe.service
done
kt stop > /dev/null; sudo kt-exec-run stop > /dev/null
check "both STOP switches set again at the end" test -e "$OLD/STOP" -a -e "$NEW/STOP"

echo "== 9. Stage B's proof checked again (P1): both STOP switches set, Stage B switched off, the data key only"
check "Stage B's switch recorded off (sudo kt-exec-run prodcheck off), then enabled = false" recorded off
sed -i '/^\[prodcheck\]/,/^\[/ s/^enabled = true /enabled = false/' /etc/kt/local.toml
n3=$(venue 'len(s["requests"])')
sudo kt-exec-run prodcheck recheck > "$W/k1.out" 2>&1
check "sudo kt-exec-run prodcheck recheck exited 0" is "$?" 0
show "$W/k1.out" 30
check "  its verdict: valid, and Stage B still passed" is "$(jf "$W/k1.out" '(d["verdict"], d["stage_b_passed"])')" "('valid', True)"
check "  signed reads only, with the data key" is "$(venue "sorted({(r['key'], r['method']) for r in s['requests'][$n3:]})")" "[('data', 'GET')]"
echo "  what it read:"
since "$n3"
refused "a review with no invalidated proof to review" sudo kt-exec-run prodcheck review-proof
check "  both STOP switches still set" test -e "$OLD/STOP" -a -e "$NEW/STOP"
check "  still one order in all at the exchange" is "$(venue 's["posts"]')" 1

if [ "$SCENARIO" = crash ]; then
echo "== 9b. the BTC pilot's recovery: its process killed after the exchange took the order; then sudo kt-exec-run pilot recover"
PILOT=$NEW/pilot.db
pledger() { RECORD=$PILOT ledger "$1"; }
intents() { pledger 'sorted(map(tuple, led.db.execute("SELECT * FROM intents")))' | sha256sum; }
others()  { (cd "$NEW" && sha256sum prodcheck.db prodcheck.db-wal pilot-run.record STOP "$OLD/STOP" 2>/dev/null); }   # Stage B's record, the pilot's own, both switches
install -m 0644 "$REPO/tests/systemd/pilot_order.py" /opt/kt-ci/pilot_order.py
exec_key=yes
eval "$(sed -n "/^# ---- the unit's properties/,/^# ---- end of the unit's properties/p" /usr/local/sbin/kt-exec-run)"    # props: the wrapper's own, for a command that signs
kt resume --confirm REMOVE-STOP > /dev/null; sudo kt-exec-run resume --confirm REMOVE-STOP > /dev/null
: > "$V/hold"
systemd-run --quiet --collect --unit=kt-ci-pilot-order "${props[@]}" "$PY" -I /opt/kt-ci/pilot_order.py "$NEW"
for _ in $(seq 1 200); do [ "$(venue 's["posts"]')" = 2 ] && break; sleep 0.05; done
systemctl kill --signal=KILL kt-ci-pilot-order.service
rm -f "$V/hold"
kt stop > /dev/null; sudo kt-exec-run stop > /dev/null
check "the pilot's order reached the exchange and filled; its process was killed before the answer" \
    is "$(venue '(s["posts"], s["orders"][-1]["ticker"], s["orders"][-1]["status"])')" "(2, 'KXBTC15M-31JAN051515-15', 'executed')"
[ "$fail" = 0 ] || journalctl --no-pager -o cat -u kt-ci-pilot-order.service | tail -20
check "  its ledger holds one SENT intent with its whole reservation, and no fill" \
    is "$(pledger '(len(led.intents()), led.intents()[0]["status"], led.intents()[0]["charged"] == led.intents()[0]["reserved"], len(led.fills()))')" "(1, 'SENT', True, 0)"
check "  the ledger is the sender's own file" is "$(stat -c '%U %a' "$PILOT")" "kt-exec 600"
check "both STOP switches set again; Stage B switched off" test -e "$OLD/STOP" -a -e "$NEW/STOP"
kept=$(intents); before=$(others); n4=$(venue 'len(s["requests"])')
: > "$V/behind"
sudo kt-exec-run pilot recover > "$W/pr0.out" 2>&1
check "sudo kt-exec-run pilot recover while every list still shows the order ended with nothing filled: exit 3, still open" is "$?" 3
show "$W/pr0.out" 40
check "  it offers nothing to apply and changed nothing" test "$(grep -c 'recover --apply' "$W/pr0.out")" = 0 -a "$(intents) $(others)" = "$kept $before"
rm -f "$V/behind"
sudo kt-exec-run pilot recover > "$W/pr1.out" 2>&1
check "  once the lists show the fill: an inspection, exit 3 (one order can be settled)" is "$?" 3
show "$W/pr1.out" 40
check "  it changed nothing" is "$(intents) $(others)" "$kept $before"
code=$(sed -n 's/^  sudo kt-exec-run pilot recover --apply --plan \([0-9a-f]\{12\}\) --by .*/\1/p' "$W/pr1.out")
sudo kt-exec-run pilot recover --apply --plan 000000000000 --by "CI: the owner" > "$W/pr2.out" 2>&1
check "an apply that names another plan: refused, nothing changed" test "$?" = 2 -a "$(intents)" = "$kept"
sudo kt-exec-run pilot recover --apply --plan "$code" --by "CI: the owner" > "$W/pr3.out" 2>&1
check "the separate apply of the plan shown: exit 0" is "$?" 0
show "$W/pr3.out" 20
check "  the order is final at the exchange's own figures, once" \
    is "$(pledger '(led.intents()[0]["status"], str(L.dec(led.intents()[0]["charged"]).normalize()), len(led.fills()), len(led.unresolved()))')" "('FILLED', '0.52', 1, 0)"
sudo kt-exec-run pilot recover > "$W/pr4.out" 2>&1
check "again: exit 0, nothing to apply" is "$?" 0
refused "the same apply again" sudo kt-exec-run pilot recover --apply --plan "$code" --by "CI: the owner"
check "  Stage B's record, the pilot's own record and both STOP switches are as they were" is "$(others)" "$before"
echo "  what these commands read:"
since "$n4"
check "  every request a read, signed by the data key" is "$(venue "sorted({(r['key'], r['method']) for r in s['requests'][$n4:]})")" "[('data', 'GET')]"
check "  two orders in all at the exchange: Stage B's and the pilot's" is "$(venue 's["posts"]')" 2
kt pilot recover > "$W/pr5.out" 2>&1
check "the engine's own user is refused, and told the command" test "$?" = 2 -a "$(grep -c 'sudo kt-exec-run pilot recover' "$W/pr5.out")" = 1

echo "== 9c. an order whose answer was lost and which no list shows: only Kalshi's own statement about it, put on record by the owner (sudo"
echo "       kt-exec-run resolve-unknown, docs/RUNBOOK.md), lets the recovery close it. Two orders made up in the pilot's ledger, sent 11 minutes"
echo "       ago with no answer: one that shows nowhere, and one whose exchange id the ledger already holds"
(cd / && exec sudo -u kt-exec "$PY" -I - "$PILOT") <<'PYTHON'
import sys, time
sys.path.insert(0, "/opt/kt-ci/src")
from kalshi_trading import ledger as L, pilot_record
from kalshi_trading.modes import pilot
led = L.Ledger(sys.argv[1], writer=True)
first, then = led.intents()[0], int(time.time() * 1000) - 11 * 60_000
scopes = {f"pilot:{first['run_id']}": pilot.PILOT_TOTAL_CAP, f"market:{first['ticker']}": pilot.PER_MARKET_CAP}
for name, order in (("no-answer", None), ("shown-once", "made-up-exchange-id")):
    made = dict({k: first[k] for k in ("mode", "env", "account", "model_pin", "ticker", "side", "count", "economic_limit", "book_side", "wire_price",
                                       "max_cost", "expected_fee", "fee_ceiling", "reserved", "run_id")},
                intent_id=name, client_order_id="kt-" + name, decision_ts=then)
    pilot_record.reserve(led, made, scopes, run_id=first["run_id"], ticker=first["ticker"])        # the pilot's own record first, as its engine does
    led.reserve(made, list(scopes))
    led.update_intent(name, status=L.UNKNOWN, send_ts=then, order_id=order, detail="made up: no answer came")
led.halt("made up: an order whose outcome is unknown")           # as the engine does then
PYTHON
row() { pledger "[(r['status'], r['charged']) for r in led.intents() if r['intent_id'] == '$1']"; }
whole="[('UNKNOWN', '$(pledger 'led.intents()[0]["reserved"]')')]"
kept=$(intents); n5=$(venue 'len(s["requests"])')
sudo kt-exec-run pilot recover > "$W/ps1.out" 2>&1
check "pilot recover: neither is in any list, which proves nothing: exit 3, nothing to apply, nothing changed" \
    test "$?" = 3 -a "$(grep -c 'recover --apply' "$W/ps1.out")" = 0 -a "$(intents)" = "$kept"
state_it() { local intent=$1 words=$2 out=$3; shift 3
    sudo kt-exec-run resolve-unknown --db "$PILOT" --key execution --intent "$intent" --filled 0 --answered-at "$at" --statement "$words" "$@" > "$out" 2>&1; }
at=$(date -u +%Y-%m-%dT%H:%M:%S+00:00)
words="CI, made up: Kalshi support, case 0000: order kt-no-answer was canceled with 0 contracts filled."
state_it no-answer "too short" "$W/ru1.out"
check "a statement that is not Kalshi's answer about this exact order: refused (exit 2), nothing recorded" test "$?" = 2 -a "$(intents)" = "$kept"
show "$W/ru1.out" 4
state_it shown-once "$words" "$W/ru2.out"
check "a statement that names another order: refused (exit 2)" is "$?" 2
state_it no-answer "$words" "$W/ru3.out"
check "the statement shown first: exit 0, nothing recorded" test "$?" = 0 -a "$(pledger 'led.statement("no-answer")')" = None
show "$W/ru3.out" 24
state_it no-answer "$words" "$W/ru4.out" --apply --plan "$(jf "$W/ru3.out" 'd["plan"]')" --by "CI: the owner"
check "the separate apply: exit 0, the statement is on record and the order as it was, its whole reservation held" \
    test "$?" = 0 -a "$(pledger 'led.statement("no-answer")["filled"]')" = 0 -a "$(row no-answer)" = "$whole"
sudo kt-exec-run pilot recover > "$W/ps2.out" 2>&1
check "pilot recover now shows what the statement lets it write: exit 3" is "$?" 3
show "$W/ps2.out" 40
code=$(sed -n 's/^  sudo kt-exec-run pilot recover --apply --plan \([0-9a-f]\{12\}\) --by .*/\1/p' "$W/ps2.out")
sudo kt-exec-run pilot recover --apply --plan "$code" --by "CI: the owner" > "$W/ps3.out" 2>&1
check "its apply: exit 3, because the other order is still open" is "$?" 3
check "  the first closed at nothing filled; the other keeps its whole reservation" is "$(row no-answer) $(row shown-once)" "[('RESOLVED_ABSENT', '0')] $whole"
check "  the ledger's halt is still in place, and both STOP switches are set" test "$(pledger 'bool(led.halted())')" = True -a -e "$OLD/STOP" -a -e "$NEW/STOP"
echo "  what these commands read:"
since "$n5"
check "  every request a read, signed by the data key; no order sent" is "$(venue "(sorted({(r['key'], r['method']) for r in s['requests'][$n5:]}), s['posts'])")" "([('data', 'GET')], 2)"
fi

check "every request of this scenario named its host: each read the READ host, an order the TRADING host; nothing misrouted" routed

echo "== 10. the phrases of this scenario: never a process's argument or environment variable"
touch "$W/until"; wait "$WATCHER"
check "every process's arguments and environment, read $(cut -d' ' -f2 "$W/watch") times from section 5a on: no phrase shown or typed" \
    is "$(cut -d' ' -f1 "$W/watch")" 0
echo "  phrases and made-up lines this scenario showed or typed: $(wc -l < "$TYPED") (none printed here)"

if [ "$fail" = 0 ]; then echo "PASSED ($SCENARIO): migrated; both keys' Stage A and Stage B through kt-exec-run; both STOP switches and the emergency stop refused before any reservation; one order in all; never resent; its proof checked again, valid"; fi
exit "$fail"
