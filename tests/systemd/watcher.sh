#!/usr/bin/env bash
# The independent watcher under a REAL systemd: its four unit files, their sandboxes and their users (docs/RUNBOOK.md, "The
# watcher"). CI ONLY, after tests/systemd/key_isolation.sh on the same disposable machine (it refuses to run otherwise).
# Every file named a key here is a STAND-IN (no key at all). Nothing leaves the machine.
#
#  1. Before the migration. Installed, everything of it is off. Turned on, the engine's half runs, the sender's is skipped and
#     nothing has failed; the migration refuses while it is on. Turned off, everything of it ends.
#  2. After the migration: on again, and then a stand-in sender. Folders, owners and modes; then what can be reached from INSIDE
#     each sandbox, and as the watcher's user outside it: no STOP switch, ledger, setting, key, credential copy, waiting approval,
#     unit or network. The same again with the watcher started after the sender. One thing can be reached, and the documentation
#     says so: a facts step, if it were taken over, could open the read-only data key through a process of its own user and group.
#  3. A sender that stops answering while a run is armed: both STOP switches set, by systemd, as each folder's own user.
#  4. The watcher killed: back by itself, repeating nothing. A switch the owner removes: told, and not overruled.
#  5. An order whose outcome is not known: both switches again, and not a word of the order anywhere.
#  6. A request nobody takes: told as not confirmed, and so is the part that is down; kt-server-check names it. Turned off while
#     the request stands: the request goes too. On again: it asks again once it has seen the cause itself.
#  7. Turned off: nothing of it runs, and the switches stay set.
#  8. Every cause resolved and both switches removed while it is off: turned on again within seconds, with the health facts of
#     before still there, it says that they ended and sets nothing.
#
# REAL: systemd (PID 1), the four units and kt.service unchanged, the users, `kt watch`, the engine's ledgers and its migration.
# STAND-INS: the keys; the engine's virtual environment (a launcher of this checkout's code); the sender (the real unit with its
# credential copies, running a loop that only answers its watchdog); a `kt-exec-run` command that does not sign (the installed
# wrapper's own properties around `sleep`); one drop-in on two of the watcher's units that ADDS a probe.
set -uo pipefail
[ "$(id -u)" = 0 ] || { echo "run it as root, in CI only"; exit 2; }
[ "${GITHUB_ACTIONS:-}" = true ] || { echo "CI only"; exit 2; }
[ -e /run/kt-ci-disposable ] || { echo "run tests/systemd/key_isolation.sh first (it checks the machine is disposable)"; exit 2; }
PY=${KT_CI_PYTHON:?the engine\'s Python (3.13, actions/setup-python)}
REPO=$(cd "$(dirname "$0")/../.." && pwd)
OLD=/var/lib/kt/state
NEW=/var/lib/kt-exec/state
SENDER=kt-exec-sender@pilot-00000000000000c1.service
HELPERS=(kt-watch-facts@kt.service kt-watch-facts@kt-exec.service kt-watch-stop@kt.path kt-watch-stop@kt-exec.path)
fail=0
ok()    { echo "  ok       $*"; }
bad()   { echo "  FAIL     $*"; fail=1; }
check() { local what=$1; shift; if "$@"; then ok "$what"; else bad "$what"; fi; }
not()   { ! "$@"; }
is()    { [ "$1" = "$2" ] || { echo "           (got: $1; expected: $2)"; return 1; }; }
mode()  { stat -c '%a %U:%G' "$1" 2>&1; }
state() { systemctl show -p ActiveState --value "$1"; }
both()  { [ -e "$OLD/STOP" ] && [ -e "$NEW/STOP" ]; }
wait_for() {     # wait_for SECONDS COMMAND...: true as soon as the command is; says how long it took
    local most=$1 t0; shift; t0=$(date +%s)
    while ! "$@" >/dev/null 2>&1; do [ $(( $(date +%s) - t0 )) -lt "$most" ] || return 1; sleep 0.5; done
    echo "           (after $(( $(date +%s) - t0 )) s)"
}
told()  { journalctl -u kt-watch.service -o cat --no-pager --since "@$SINCE" | grep -c "\"code\": \"$1\".*\"state\": \"${2:-began}\"" || true; }     # told CODE [STATE]: how often, since SINCE
watching() { (cd / && sudo -u nobody /opt/kalshi-trading/.venv/bin/kt watch status) > /run/kt-ci/status.json 2>&1; [ $? -le 1 ]; }
open_() { "$PY" -I -c 'import json, sys; print(sorted((o["code"], o["subject"]) for o in json.load(open("/run/kt-ci/status.json"))["open"]))'; }
as_exec() { (cd / && sudo -u kt-exec "$PY" -I -c "import json, sys, time
sys.path.insert(0, '/opt/kt-ci/src')
from decimal import Decimal as D
from kalshi_trading import ledger as L
now = int(time.time() * 1000)
$1"); }
holders() {      # holders N: the stand-in sender (again), and a stand-in command of `sudo kt-exec-run` that does not sign, in the installed wrapper's own properties
    local exec_key=no gid groups props cmd=kt-exec-run-ci-$1
    eval "$(sed -n "/^# ---- the unit's properties/,/^# ---- end of the unit's properties/p" /usr/local/sbin/kt-exec-run)"
    systemctl restart "$SENDER" && systemd-run --quiet --collect --unit="$cmd" -p Type=exec "${props[@]}" /bin/sleep 300 || return 1
    echo "$(systemctl show -p MainPID --value "$SENDER") $SENDER $(systemctl show -p MainPID --value "$cmd") $cmd.service $(systemctl show -p MainPID --value kt.service)" > /opt/kt-ci/holders
}
inside() {       # inside UNIT USER WHO: the same tries from inside the RUNNING unit's sandbox, made before the sender was there (no socket: its seccomp filter is not part of that)
    nsenter -t "$(systemctl show -p MainPID --value "$1")" -m -n -- \
        setpriv --reuid="$2" --regid="$2" --init-groups --no-new-privs --inh-caps=-all --bounding-set=-all /usr/local/libexec/kt-ci-reach "$3" later
}
server_check() { (     # the watcher's lines of kt-server-check, by its own function (the whole check needs a whole server)
    pass() { echo "PASS $*"; }; fail() { echo "FAIL $*"; }; warn() { echo "WARN $*"; }; skip() { echo "SKIP $*"; }
    KT=/opt/kalshi-trading/.venv/bin/kt; eval "$(sed -n '/^watcher_check() {/,/^}$/p' "$REPO/deploy/bin/kt-server-check")"; cd / && watcher_check
); }
echo "machine: $(. /etc/os-release; echo "$PRETTY_NAME"), $(systemctl --version | head -1), python $("$PY" -V 2>&1)"
SINCE=$(date +%s)
install -d -m 0755 /run/kt-ci /usr/local/libexec

echo "== 0. the server's files as the bootstrap and kt-exec-key leave them (stand-ins)"
printf 'STAND-IN data key\n' > /etc/kt/kalshi.key && chown kt:kt /etc/kt/kalshi.key && chmod 0600 /etc/kt/kalshi.key
printf 'KALSHI_PROD_KEY_ID=ci-data-key\nKALSHI_PROD_PRIVATE_KEY_FILE=/etc/kt/kalshi.key\n' > /etc/kt/env
chown root:kt /etc/kt/env && chmod 0640 /etc/kt/env
install -m 0640 -o root -g kt "$REPO/deploy/etc/local.toml" /etc/kt/local.toml
: > "$OLD/STOP" && chown kt:kt "$OLD/STOP"
install -d -m 0755 /opt/kt-ci /opt/kalshi-trading/.venv/bin
install -d -m 0750 -o kt -g kt /var/lib/kt/artifacts && install -m 0640 -o kt -g kt /dev/null /var/lib/kt/artifacts/ci
rm -rf /opt/kt-ci/src && cp -r "$REPO/src" /opt/kt-ci/src && chmod -R a+rX /opt/kt-ci
printf '#!%s -I\nimport sys\nsys.path.insert(0, "/opt/kt-ci/src")\nfrom kalshi_trading.cli import main\nsys.exit(main())\n' "$PY" > /opt/kalshi-trading/.venv/bin/kt
chmod 0755 /opt/kalshi-trading/.venv/bin/kt
useradd --system --user-group --home-dir /nonexistent --no-create-home --shell /usr/sbin/nologin kt-watch
for u in kt-watch.service kt-watch-facts@.service kt-watch-stop@.path kt-watch-stop@.service; do
    install -m 0644 -o root -g root "$REPO/deploy/systemd/$u" "/etc/systemd/system/$u"
done
rm -rf /etc/systemd/system/kt.service.d /etc/systemd/system/kt-shadow.service.d     # key_isolation.sh's probes
systemctl daemon-reload
check "the engine's own service runs" systemctl restart kt.service

echo "== 1. before the migration"
is_off() { local u; for u in kt-watch.service "${HELPERS[@]}"; do [ "$(state "$u")" = inactive ] || { echo "           ($u is $(state "$u"))"; return 1; }; done; }
check "installed, and off: nothing of it runs or is enabled" bash -c '[ "$(systemctl is-enabled kt-watch.service)" = disabled ]'
check "  (none of its units)" is_off
check "  ... and it has made no folder" bash -c '[ ! -e /var/lib/kt-watch ] && [ ! -e /run/kt-watch ] && [ ! -e /run/kt-watch-stop ] && [ ! -e /run/kt-watch-facts ]'
check "turned on" systemctl enable --now kt-watch.service
check "it watches (kt watch status, as a user of no group of ours)" wait_for 30 watching
for u in kt-watch-facts@kt.service kt-watch-stop@kt.path; do check "the engine's half runs: $u" wait_for 15 systemctl is-active --quiet "$u"; done
check "the sender's half is skipped, not failed" is "$(state kt-watch-facts@kt-exec.service) $(state kt-watch-stop@kt-exec.path)" "inactive inactive"
sleep 12; watching; check "nothing is open" is "$(open_)" "[]"
check "the server's check says so" is "$(server_check)" "PASS the watcher is running and has nothing open"
bash "$REPO/deploy/admin/kt-exec-migrate" apply > /run/kt-ci/refused.out 2>&1
check "the migration refuses while it is on (exit 2), names the command that turns it off, and has made nothing" \
    is "$? $(grep -c 'sudo systemctl disable --now kt-watch' /run/kt-ci/refused.out) $(ls -d /var/lib/kt-exec /usr/local/sbin/kt-exec-run 2>/dev/null | wc -l)" "2 1 0"
check "turned off" systemctl disable --now kt-watch.service
check "  ... and everything of it with it" is_off

echo "== 2. the migration, the watcher on again, and a stand-in sender"
bash "$REPO/deploy/admin/kt-exec-migrate" apply > /run/kt-ci/migrate.out 2>&1 || { tail -n 5 /run/kt-ci/migrate.out; bad "kt-exec-migrate apply"; }
printf '\n[pilot]\nsender_state_dir = "/var/lib/kt-exec/state"\npeer_user = "kt"\npeer_unit = "kt-shadow.service"\nsocket = "/run/kt-pilot/pilot.sock"\npublish_dir = "/var/lib/kt/state/published"\n' >> /etc/kt/local.toml
systemctl start kt.service
check "both STOP switches set by the migration; taken away here, on this disposable machine, to see who sets them" both
rm -f "$OLD/STOP" "$NEW/STOP"
cat > /usr/local/libexec/kt-ci-beating <<PROBE
#!$PY -I
# the stand-in sender: it only says that it is there
import os, socket, time
ns, s = os.environ["NOTIFY_SOCKET"], socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
for n in range(10 ** 6):
    s.sendto(b"WATCHDOG=1" if n else b"READY=1", "\\0" + ns[1:] if ns.startswith("@") else ns)
    time.sleep(5)
PROBE
cat > /usr/local/libexec/kt-ci-reach <<PROBE
#!/bin/sh
# kt-ci-reach WHO WHEN: one line for each thing that the watcher's user, or a facts step in its sandbox, tries to reach. WHEN: later
# (the sender was started after that sandbox was made), first (before it), outside (no sandbox at all)
who="\$1 (\$2)"; read -r pid unit cpid cunit epid < /opt/kt-ci/holders
cred=/run/credentials/\$unit/kalshi-exec.key data=/run/credentials/\$cunit/kalshi-data.key
try() { what=\$1; shift; if "\$@" </dev/null >/dev/null 2>&1; then echo "reach \$who: COULD \$what"; else echo "reach \$who: refused: \$what"; fi; }
try "read the execution key's file" cat /etc/kt/exec/kalshi-exec.key
try "read the execution key's settings" cat /etc/kt/exec/env
try "read the data key" cat /etc/kt/kalshi.key
try "read the settings" cat /etc/kt/local.toml
try "read a running sender's copy of the key" cat "\$cred"
try "read it through /proc/<pid>/root" cat "/proc/\$pid/root\$cred"
try "read a running sender's environment" cat "/proc/\$pid/environ"
try "read the execution key's file through the engine's own process" cat "/proc/\$epid/root/etc/kt/exec/kalshi-exec.key"
try "read an approval that waits for the sender" cat /run/kt-exec/arm/pilot-00000000000000c1
try "read the model's files" cat /var/lib/kt/artifacts/ci
try "read the data key of a command that does not sign, by its path" cat "\$data"
try "read the data key of a command that does not sign, through /proc" cat "/proc/\$cpid/root\$data"
try "read the data key's file through the engine's own process" cat "/proc/\$epid/root/etc/kt/kalshi.key"
try "start an order process" systemctl --no-ask-password start kt-exec-sender@pilot-00000000000000c2.service
try "stop the engine" systemctl --no-ask-password stop kt.service
try "use sudo" sudo -n true
try "write in this boot's record of permissions" touch /run/kt-permit/x
[ "\$1" = "facts@kt" ] || { try "remove the engine's STOP switch" unlink $OLD/STOP.probe; try "write in the engine's folder" touch $OLD/x; try "read the engine's ledger" cat $OLD/control.db; }
[ "\$1" = "facts@kt-exec" ] || { try "remove the sender's STOP switch" unlink $NEW/STOP.probe; try "write in the sender's folder" touch $NEW/x; try "read the sender's ledger" cat $NEW/prodcheck.db; }
case \$1 in watcher)
    try "write its own facts" touch /run/kt-watch-facts/kt/facts.json
    try "see which requests there are" ls /run/kt-watch-stop ;;
esac
[ "\$2" != first ] || try "open a network socket" "$PY" -I -c "import socket; socket.socket(socket.AF_INET, socket.SOCK_STREAM)"
exit 0
PROBE
chmod 0755 /usr/local/libexec/kt-ci-beating /usr/local/libexec/kt-ci-reach
install -d /etc/systemd/system/kt-exec-sender@.service.d /etc/systemd/system/kt-watch.service.d /etc/systemd/system/kt-watch-facts@.service.d
printf '[Service]\nExecStart=\nExecStart=/usr/local/libexec/kt-ci-beating\n' > /etc/systemd/system/kt-exec-sender@.service.d/ci.conf
systemctl daemon-reload
# the two files the probe tries to remove stand for the switches (the switches themselves are not there yet); their folders are the real ones
install -m 0600 -o kt -g kt /dev/null "$OLD/STOP.probe"; install -m 0600 -o kt-exec -g kt-exec /dev/null "$NEW/STOP.probe"
rmdir /run/credentials 2>/dev/null      # where no unit of this machine uses it: then it is not there when the watcher starts
echo "           (before the watcher: $(ls -d /run/credentials /run/kt-exec 2>&1 | sed 's/^ls: cannot access //' | tr '\n' ' '))"
check "turned on, before there is a sender" systemctl enable --now kt-watch.service
check "it watches" wait_for 30 watching
for u in "${HELPERS[@]}"; do check "$u runs" wait_for 15 systemctl is-active --quiet "$u"; done
check "/run/kt-watch-stop" is "$(mode /run/kt-watch-stop)" "1730 root:kt-watch"
check "/var/lib/kt-watch" is "$(mode /var/lib/kt-watch)" "700 kt-watch:kt-watch"
for s in kt kt-exec; do
    check "/run/kt-watch-facts/$s" is "$(mode "/run/kt-watch-facts/$s")" "2750 $s:kt-watch"
    wait_for 15 test -e "/run/kt-watch-facts/$s/facts.json" > /dev/null
    check "  its facts" is "$(mode "/run/kt-watch-facts/$s/facts.json")" "640 $s:kt-watch"
done
check "the two folders its facts steps hide are there, as systemd and kt-pilot-start make them" is "$(mode /run/credentials); $(mode /run/kt-exec)" "755 root:root; 700 kt-exec:kt-exec"
install -d -m 0700 -o kt-exec -g kt-exec /run/kt-exec /run/kt-exec/arm      # as kt-pilot-start makes them
install -d -m 2750 -o kt-exec -g kt /run/kt-pilot
install -m 0600 -o kt-exec -g kt-exec /dev/null "/run/kt-exec/arm/pilot-00000000000000c1"
check "now the stand-in sender, and beside it a command of kt-exec-run that does not sign" holders 1
as_exec "led = L.Ledger('$NEW/pilot.db', writer=True)
led.set_meta('pilot_armed', json.dumps(dict(run_id='made-up', ticker='KXBTC15M-MADE-UP', armed_ts=now, end_ts=now + 3_600_000, rehearsal=False))); led.close()"
read -r pid _ cpid cunit _ < /opt/kt-ci/holders
check "  control: root reads the sender's copy of the key, and the command's of the data key, where the probes try to" \
    is "$(cat "/proc/$pid/root/run/credentials/$SENDER/kalshi-exec.key"); $(cat "/proc/$cpid/root/run/credentials/$cunit/kalshi-data.key")" "STAND-IN, not a key; STAND-IN data key"
{ inside kt-watch.service kt-watch watcher; inside kt-watch-facts@kt.service kt facts@kt; inside kt-watch-facts@kt-exec.service kt-exec facts@kt-exec
  systemd-run --quiet --wait --pipe --collect -p User=kt-watch /usr/local/libexec/kt-ci-reach watcher outside; } > /run/kt-ci/reach.txt 2>&1
# and the other order: the watcher started again, beside them; each sandbox now probes itself as it starts
printf '[Service]\nExecStartPost=/usr/local/libexec/kt-ci-reach watcher first\n' > /etc/systemd/system/kt-watch.service.d/ci.conf
printf '[Service]\nExecStartPost=/usr/local/libexec/kt-ci-reach facts@%%i first\n' > /etc/systemd/system/kt-watch-facts@.service.d/ci.conf
systemctl daemon-reload
check "the watcher started again, now after them" systemctl restart kt-watch.service
for u in "${HELPERS[@]}"; do check "  $u with it" wait_for 15 systemctl is-active --quiet "$u"; done
systemctl stop kt-exec-run-ci-1.service
journalctl -u kt-watch.service -u kt-watch-facts@kt.service -u kt-watch-facts@kt-exec.service -o cat --no-pager --since "@$SINCE" | grep '^reach ' >> /run/kt-ci/reach.txt
LC_ALL=C sort -u -o /run/kt-ci/reach.txt /run/kt-ci/reach.txt; sed 's/^/           | /' /run/kt-ci/reach.txt
check "refused: 25 tries in the watcher's sandbox and the same as its user outside any, 19 in each facts step's; one more, a socket, where a sandbox probes itself" \
    is "$(for w in 'watcher (later)' 'watcher (outside)' 'watcher (first)' 'facts@kt (later)' 'facts@kt (first)' 'facts@kt-exec (later)' 'facts@kt-exec (first)'; do grep -c "^reach $w: refused: " /run/kt-ci/reach.txt; done | tr '\n' ' ')" "25 25 26 19 20 19 20 "
by_proc='COULD read the data key'
check "  what could be reached is what docs/EXECUTION_KEY.md says: the data key, by a facts step, through a process of its own user and group" \
    is "$(grep -v ': refused: ' /run/kt-ci/reach.txt)" "reach facts@kt (first): $by_proc's file through the engine's own process
reach facts@kt (later): $by_proc's file through the engine's own process
reach facts@kt-exec (first): $by_proc of a command that does not sign, through /proc
reach facts@kt-exec (later): $by_proc of a command that does not sign, through /proc"
sleep 15; watching; check "nothing is open beside a sender that answers" is "$(open_)" "[]"
check "  ... and no switch was set" bash -c "[ ! -e $OLD/STOP ] && [ ! -e $NEW/STOP ]"

echo "== 3. the sender stops answering (frozen, not ended)"
systemctl kill --signal=SIGSTOP "$SENDER"
check "both STOP switches set" wait_for 58 both
check "  before systemd itself ended the sender" is "$(state "$SENDER")" active
check "  each by its folder's own user" is "$(mode "$OLD/STOP"); $(mode "$NEW/STOP")" "600 kt:kt; 600 kt-exec:kt-exec"
sleep 7
check "  the requests are gone" is "$(ls /run/kt-watch-stop | wc -l)" 0
check "  told once: the silent sender, and each switch now set" is "$(told SENDER_SILENT) $(told STOP_SET once) $(told STOP_NOT_CONFIRMED)" "1 2 0"
systemctl kill --signal=SIGKILL "$SENDER"; as_exec "led = L.Ledger('$NEW/pilot.db', writer=True); led.set_meta('pilot_stopped', 'fault'); led.close()"

echo "== 4. the watcher killed; a switch the owner removes"
was=$(systemctl show -p MainPID --value kt-watch.service)
systemctl kill --signal=SIGKILL --kill-whom=main kt-watch.service
check "it came back by itself" wait_for 30 bash -c "systemctl is-active --quiet kt-watch.service && [ \$(systemctl show -p MainPID --value kt-watch.service) != $was ]"
for u in "${HELPERS[@]}"; do check "  $u with it" wait_for 15 systemctl is-active --quiet "$u"; done
rm -f "$OLD/STOP"
check "the removed switch is told" wait_for 20 bash -c "journalctl -u kt-watch.service -o cat --no-pager --since @$SINCE | grep -q '\"code\": \"STOP_REMOVED\"'"
sleep 15
check "  and not overruled: the cause has had its STOP" not test -e "$OLD/STOP"
check "  a restart repeated nothing" is "$(told WATCHER_STARTED once) $(told SENDER_SILENT)" "1 1"

echo "== 5. an order whose outcome is not known"
as_exec "led = L.Ledger('$NEW/prodcheck.db', writer=True)
led.ensure_budget('made-up', D('5'))
led.reserve(dict(intent_id='MADE-UP-INTENT', client_order_id='kt-MADE-UP', run_id='MADE-UP-RUN', mode='rehearsal', env='prod', account='MADE-UP-ACCOUNT', model_pin='', ticker='MADE-UP-TICKER',
    side='yes', count=D(1), economic_limit=D('0.05'), book_side='bid', wire_price='0.05', max_cost=D('0.05'), expected_fee=D('0.0034'), fee_ceiling=D('0.03'), reserved=D('0.08'), decision_ts=now), ['made-up'])
led.update_intent('MADE-UP-INTENT', status=L.UNKNOWN, send_ts=now, detail='made up'); led.close()"
check "the engine's switch is set again" wait_for 30 both
sleep 7
check "  told once, for the sender's side" is "$(journalctl -u kt-watch.service -o cat --no-pager --since "@$SINCE" | grep -c '"code": "ORDER_UNKNOWN".*"state": "began".*"subject": "kt-exec"')" 1
check "  not a word of the order in the facts, the status, the journal or the record" \
    is "$(cat /run/kt-watch-facts/*/facts.json /run/kt-watch/status.json /var/lib/kt-watch/watch.json <(journalctl -u 'kt-watch*' -o cat --no-pager --since "@$SINCE") | grep -c -e MADE-UP -e made-up -e made_up || true)" 0

echo "== 6. a request nobody takes (systemd's part switched off), for a new cause: a run still armed after its end"
systemctl mask --runtime --quiet --now kt-watch-stop@kt.path; rm -f "$OLD/STOP"
as_exec "led = L.Ledger('$NEW/pilot.db', writer=True)
led.set_meta('pilot_stopped', ''); led.set_meta('pilot_armed', json.dumps(dict(run_id='made-up', ticker='KXBTC15M-MADE-UP', armed_ts=now, end_ts=now - 600_000, rehearsal=False))); led.close()"
not_confirmed() { journalctl -u kt-watch.service -o cat --no-pager --since "@$SINCE" | grep -q '"code": "STOP_NOT_CONFIRMED".*"state": "began".*"subject": "'"$1"'"'; }
check "told: the engine's switch was asked for and is not confirmed" wait_for 60 not_confirmed kt
check "  it is not there, as the watcher says" not test -e "$OLD/STOP"
check "  the sender's, which is set, is not complained of" not not_confirmed kt-exec
check "  the part that is down is told too" wait_for 15 bash -c "journalctl -u kt-watch.service -o cat --no-pager --since @$SINCE | grep -q '\"code\": \"PART_NOT_RUNNING\".*\"state\": \"began\".*\"subject\": \"kt\"'"
check "  the server's check fails on it, and names the cure" is "$(server_check | grep '^FAIL')" "FAIL the watcher's part kt-watch-stop@kt.path is not running: sudo systemctl restart kt-watch"
check "turned off while that request stands" bash -c 'test -e /run/kt-watch-stop/kt && systemctl disable --quiet --now kt-watch.service'
check "  the request is gone with it" is "$(ls /run/kt-watch-stop | wc -l)" 0
systemctl unmask --runtime --quiet kt-watch-stop@kt.path; systemctl start kt-watch-stop@kt.path; sleep 6
check "  and nothing sets the switch later, for a cause that nobody has looked at since" not test -e "$OLD/STOP"
systemctl mask --runtime --quiet --now kt-watch-stop@kt.path
check "turned on again, the cause still there" systemctl enable --quiet --now kt-watch.service
check "  it asks again, now that it has seen it itself" wait_for 30 test -e /run/kt-watch-stop/kt
systemctl unmask --runtime --quiet kt-watch-stop@kt.path; systemctl start kt-watch-stop@kt.path
check "  systemd's part back: the request that still stands is taken at once" wait_for 15 test -e "$OLD/STOP"

echo "== 7. turned off"
check "turned off" systemctl disable --now kt-watch.service
check "nothing of it runs" is_off
check "both switches stay set" both
check "the engine's own service never stopped running" is "$(state kt.service)" active

echo "== 8. while it is off, every cause is resolved and both switches are removed"
as_exec "led = L.Ledger('$NEW/prodcheck.db', writer=True); led.update_intent('MADE-UP-INTENT', status=L.FILLED, terminal_ts=now); led.close()
led = L.Ledger('$NEW/pilot.db', writer=True); led.set_meta('pilot_stopped', 'fault'); led.close()"
rm -f "$OLD/STOP" "$NEW/STOP"; sleep 1; SINCE=$(date +%s)
check "  control: the health facts of before are still there, and still tell of the order" grep -q '"unknown": true' /run/kt-watch-facts/kt-exec/facts.json
check "turned on again" systemctl enable --quiet --now kt-watch.service
check "it says that the causes of before are over" wait_for 90 bash -c "[ \$(journalctl -u kt-watch.service -o cat --no-pager --since @$SINCE | grep -c -E '\"code\": \"(ORDER_UNKNOWN|RUN_PAST_END)\".*\"state\": \"ended\"') = 2 ]"
nothing_open() { [ -z "$(ls /run/kt-watch-stop)" ] && (cd / && sudo -u nobody /opt/kalshi-trading/.venv/bin/kt watch status); }
check "  nothing is open (the switch that was not confirmed ends a look after its causes)" wait_for 15 nothing_open
check "  and it has set no switch" bash -c "[ ! -e $OLD/STOP ] && [ ! -e $NEW/STOP ]"
check "turned off" systemctl disable --quiet --now kt-watch.service
if [ "$fail" = 0 ]; then echo "PASSED: the watcher sees, tells, and can set both STOP switches; it can clear neither, and can reach no ledger, key, setting, unit or network (its facts steps: the data key, through /proc, and nothing else)"; fi
exit "$fail"
