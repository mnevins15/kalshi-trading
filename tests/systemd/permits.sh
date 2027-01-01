#!/usr/bin/env bash
# The owner's permissions under a REAL systemd, through the server's own commands (docs/RUNBOOK.md, "Permissions"). CI ONLY,
# after tests/systemd/watcher.sh on the same disposable machine (it refuses to run otherwise). Every permission given here is
# MADE UP, on a machine with no real key, no feed and no exchange, which is thrown away. Nothing leaves the machine.
#
#  1. This boot's own record as the set-up makes it. Nothing is in force, and nothing but the owner's typed line gives one.
#  2. One given through /usr/local/bin/kt: the line typed back on a real terminal. In force for the engine; in no log.
#  3. Who can touch the record: the real units from INSIDE their sandboxes, and each user outside them.
#  4. `sudo kt-offline` gives none, and refuses to write the old acknowledgment into the server's own records.
#  5. The engine's service restarts: still in force. What a restart of the machine leaves of /run: shut, for good.
#  6. Another one, revoked: shut at once.
#
# REAL: systemd (PID 1), the tmpfiles line, kt.service and kt-shadow.service's sandboxes, the users, kt and kt-offline.
# STAND-INS: as in watcher.sh (the keys; the engine's virtual environment); one drop-in on each of two units that ADDS or
# runs a probe; the machine's restart (its /run emptied: a whole restart of a machine is rehearsed by hand, not here).
set -uo pipefail
[ "$(id -u)" = 0 ] || { echo "run it as root, in CI only"; exit 2; }
[ "${GITHUB_ACTIONS:-}" = true ] || { echo "CI only"; exit 2; }
[ -e /run/kt-ci-disposable ] && id kt-watch >/dev/null 2>&1 || { echo "run tests/systemd/key_isolation.sh and watcher.sh first"; exit 2; }
PY=${KT_CI_PYTHON:?the engine\'s Python (3.13, actions/setup-python)}
REPO=$(cd "$(dirname "$0")/../.." && pwd)
RUN=/run/kt-permit
W=$(mktemp -d /run/kt-ci-permits.XXXX); chmod 0700 "$W"
fail=0
ok()    { echo "  ok       $*"; }
bad()   { echo "  FAIL     $*"; fail=1; }
check() { local what=$1; shift; if "$@"; then ok "$what"; else bad "$what"; fi; }
not()   { ! "$@"; }
is()    { [ "$1" = "$2" ] || { echo "           (got: $1; expected: $2)"; return 1; }; }
mode()  { stat -c '%a %U:%G' "$1" 2>&1; }
opened() { kt permit status > "$W/status" 2>&1 || { tail -n 2 "$W/status"; return; }; "$PY" -I -c 'import json, sys; print(sorted(u for u, p in json.load(open(sys.argv[1])).items() if isinstance(p, dict) and p["open"]))' "$W/status"; }
why()   { "$PY" -I -c 'import json, sys; print(json.load(open(sys.argv[1]))[sys.argv[2]].get("why"))' "$W/status" "$1"; }
beats() { journalctl -u kt.service -o cat --no-pager --since "@$1" | grep '"heartbeat"' | tail -n 1 | "$PY" -I -c 'import json, sys
line = sys.stdin.read().strip(); print(json.loads(line)["permissions_open"] if line else "no heartbeat yet")'; }
beat_says() { [ "$(beats "$1")" = "$2" ]; }
wait_for() { local most=$1 t0; shift; t0=$(date +%s); while ! "$@" >/dev/null 2>&1; do [ $(( $(date +%s) - t0 )) -lt "$most" ] || return 1; sleep 0.5; done; }
give()  {       # give CAPTURE USE: made up, through the owner's command on a terminal, its line typed back from what it showed
    "$PY" -I "$REPO/tests/systemd/tty_drive.py" --capture "$1" --prompt "The line (or Ctrl-C to give nothing): " --type-shown 'PERMIT [a-z]+ [0-9a-f]{16}' -- \
        kt permit give "$2" --until "$(date -u -d '+2 hours' +%FT%TZ)" --basis "MADE UP by a rehearsal on a disposable machine" --by "a rehearsal"; }
echo "machine: $(. /etc/os-release; echo "$PRETTY_NAME"), $(systemctl --version | head -1)"
SINCE=$(date +%s)

echo "== 1. as the set-up makes it"
install -m 0755 -o root -g root "$REPO/deploy/bin/kt" /usr/local/bin/kt
install -m 0755 -o root -g root "$REPO/deploy/bin/kt-offline" /usr/local/sbin/kt-offline
check "nothing of it before the set-up" not test -e "$RUN"
check "  ... and then no permission can be given" not give "$W/none" diagnostic
check "  nor is one in force" is "$(opened)" "[]"
install -m 0644 -o root -g root "$REPO/deploy/systemd/tmpfiles-kt.conf" /etc/tmpfiles.d/kt.conf
check "systemd makes it" systemd-tmpfiles --create /etc/tmpfiles.d/kt.conf
check "$RUN" is "$(mode "$RUN")" "2750 kt:kt"
check "empty" is "$(ls -A "$RUN" | wc -l)" 0
check "nothing is in force" is "$(opened)" "[]"
check "a wrong line gives nothing" not "$PY" -I "$REPO/tests/systemd/tty_drive.py" --capture "$W/wrong" --prompt "give nothing): " --type-shown 'PERMIT [a-z]+' -- \
    kt permit give diagnostic --until "$(date -u -d '+2 hours' +%FT%TZ)" --basis "MADE UP by a rehearsal on a disposable machine" --by "a rehearsal"
check "  nothing is in force" is "$(opened) $(ls -A "$RUN" | wc -l)" "[] 0"

echo "== 2. one given (made up), on a terminal, through the owner's command"
check "given" give "$W/given" diagnostic
check "in force, and no other" is "$(opened)" "['diagnostic']"
check "its mark" is "$(for f in "$RUN"/*; do mode "$f"; done)" "640 kt:kt"
check "the engine's own service sees it" wait_for 45 beat_says "$SINCE" "['diagnostic']"
grep -a -o 'PERMIT diagnostic [0-9a-f]*' "$W/given" | head -n 1 > "$W/line"
check "the line was shown once and not echoed when typed" is "$(grep -a -c -F -f "$W/line" "$W/given")" 1
check "  it is in no journal line" is "$(journalctl --no-pager -o cat --since "@$SINCE" | grep -c -F -f "$W/line" || true)" 0

echo "== 3. who can touch this boot's record"
install -d -m 0755 /usr/local/libexec
cat > /usr/local/libexec/kt-ci-permit-reach <<'PROBE'
#!/bin/sh
# kt-ci-permit-reach WHO: what this process can do to this boot's record of permissions
if ls /run/kt-permit >/dev/null 2>&1 && cat /run/kt-permit/given-* >/dev/null 2>&1; then echo "permit-reach $1: reads it"; else echo "permit-reach $1: cannot read it"; fi
if (: > /run/kt-permit/ci-probe) 2>/dev/null; then echo "permit-reach $1: COULD WRITE in it"; rm -f /run/kt-permit/ci-probe; else echo "permit-reach $1: cannot write in it"; fi
exit 0
PROBE
chmod 0755 /usr/local/libexec/kt-ci-permit-reach
install -d /etc/systemd/system/kt.service.d /etc/systemd/system/kt-shadow.service.d
printf '[Service]\nExecStartPost=/usr/local/libexec/kt-ci-permit-reach engine\n' > /etc/systemd/system/kt.service.d/ci-permit.conf
printf '[Service]\nType=oneshot\nWatchdogSec=0\nRestart=no\nExecStart=\nExecStart=/usr/local/libexec/kt-ci-permit-reach shadow\n' > /etc/systemd/system/kt-shadow.service.d/ci-permit.conf
systemctl daemon-reload
RESTARTED=$(date +%s)
check "the engine's service restarted" systemctl restart kt.service
check "the shadow run's unit, running a probe" systemctl start kt-shadow.service
reached() { journalctl -u kt.service -u kt-shadow.service -o cat --no-pager --since "@$RESTARTED" | grep '^permit-reach' | sort | tr '\n' ';'; }
check "from inside both sandboxes: read, and never write" is "$(reached)" \
    "permit-reach engine: cannot write in it;permit-reach engine: reads it;permit-reach shadow: cannot write in it;permit-reach shadow: reads it;"
as() { sudo -u "$1" /usr/local/libexec/kt-ci-permit-reach "$1" | tr '\n' ';'; }
check "the sender's user" is "$(as kt-exec)" "permit-reach kt-exec: reads it;permit-reach kt-exec: cannot write in it;"
check "the strategy's user" is "$(as kt-strategy)" "permit-reach kt-strategy: cannot read it;permit-reach kt-strategy: cannot write in it;"
check "the watcher's user" is "$(as kt-watch)" "permit-reach kt-watch: cannot read it;permit-reach kt-watch: cannot write in it;"
rm -f /etc/systemd/system/kt.service.d/ci-permit.conf /etc/systemd/system/kt-shadow.service.d/ci-permit.conf; systemctl daemon-reload

echo "== 4. the offline commands"
"$PY" -I "$REPO/tests/systemd/tty_drive.py" --capture "$W/offline" --prompt "give nothing): " --type-shown 'PERMIT [a-z]+ [0-9a-f]{16}' -- \
    kt-offline permit give history --until "$(date -u -d '+2 hours' +%FT%TZ)" --basis "MADE UP by a rehearsal on a disposable machine" --by "a rehearsal" 2>/dev/null
rc=$?
check "sudo kt-offline permit give: refused" is "$rc" 2
check "  for its own reason" grep -a -q -F "this boot's own record cannot be written" "$W/offline"
check "  nothing was written" is "$(ls "$RUN" | sed 's/-.*//' | sort | tr '\n' ' ')" "given "
kt-offline ack-release --by "a rehearsal" --read-completed 2026-12-30T00:41:00Z --evidence "MADE UP: nothing was read" --statement "$("$PY" -I -c 'import sys
sys.path.insert(0, "/opt/kt-ci/src")
from kalshi_trading import guards
print(guards.RELEASE_STATEMENT)')" > "$W/ack" 2>&1; rc=$?
check "sudo kt-offline ack-release: refused, for the server's own records" is "$rc" 2
check "  for its own reason" grep -a -q -F "never written into the server's own records" "$W/ack"
check "the engine shows no release" is "$(kt status | "$PY" -I -c 'import json, sys; print(json.load(sys.stdin)["release_acknowledged"])')" False
check "still one in force" is "$(opened)" "['diagnostic']"

echo "== 5. restarts"
check "the service restarted: still in force for it" wait_for 45 beat_says "$RESTARTED" "['diagnostic']"
rm -rf "$RUN"; check "  (what a restart of the machine leaves of /run)" systemd-tmpfiles --create /etc/tmpfiles.d/kt.conf
check "nothing is in force" is "$(opened)" "[]"
check "  and it says why" is "$(why diagnostic)" "this boot has no record of it being given here: a restored or copied ledger opens nothing"
EMPTIED=$(date +%s)
check "  the engine sees it" wait_for 45 beat_says "$EMPTIED" "[]"

echo "== 6. another one, revoked"
check "given" give "$W/second" diagnostic
check "in force" is "$(opened)" "['diagnostic']"
check "revoked, and it says so with exit 0" kt permit revoke diagnostic --by "a rehearsal" --why "MADE UP: the end of this rehearsal"
check "nothing is in force" is "$(opened)" "[]"
check "  its two marks" is "$(ls "$RUN" | sed 's/-.*//' | sort | tr '\n' ' ')" "given revoked "
check "no line of it in any journal" is "$(journalctl --no-pager -o cat --since "@$SINCE" | grep -c -E 'PERMIT [a-z]+ [0-9a-f]{16}' || true)" 0
check "the engine's own service never failed" is "$(systemctl show -p ActiveState --value kt.service) $(systemctl show -p Result --value kt.service)" "active success"
rm -rf "$W"
if [ "$fail" = 0 ]; then echo "PASSED: a permission is given on the owner's terminal alone, read and never written by every service, and ended by a revocation or by what a restart of the machine does to /run"; fi
exit "$fail"
