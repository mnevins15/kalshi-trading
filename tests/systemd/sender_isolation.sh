#!/usr/bin/env bash
# The isolated sender's layout under a REAL systemd: the migration applied for real, then who can read the execution
# key and who can reach the sender's socket. CI ONLY, after tests/systemd/key_isolation.sh on the same disposable
# GitHub machine (it refuses to run otherwise). Every file named a key here is a STAND-IN (no key at all).
#
#  1. deploy/admin/kt-exec-migrate plan, apply and check, as the owner would run them (STOP set).
#  2. sudo kt-pilot-start <run id>, the phrase typed on its terminal (tests/systemd/tty_drive.py), starts the REAL sender unit
#     (kt-exec-sender@.service, unchanged) with a drop-in that replaces only what runs: a probe that uses the engine's
#     own code (sender.read_approval, cli.execution_settings, Credentials, handoff.stop_set, link.Listener).
#  3. A process of user kt in kt.service connects to the sender's socket: refused (not the shadow run's unit). The
#     shadow run's unit (kt-shadow.service, a probe using link.connect) connects: accepted, one message each way.
#  4. While the sender runs: user kt, user kt-strategy and user kt-exec OUTSIDE the sender's unit try to read the
#     execution key's file and the sender's credential copy. Prompt 22: the sender's process runs in the group
#     kt-sender and is non-dumpable; units with kt-exec-run's OWN properties (its block, evaluated from the installed
#     wrapper), for a command that signs and for one that does not, try the copy by its path, through the sender's
#     /proc/<pid>/root, its open files and its environment, each with a control that the unit ran and the path is right.
#  5. deploy/admin/kt-exec-migrate rollback, then check (which must now say it is NOT the migrated layout).
set -uo pipefail
[ "$(id -u)" = 0 ] || { echo "run it as root, in CI only"; exit 2; }
[ "${GITHUB_ACTIONS:-}" = true ] || { echo "CI only"; exit 2; }
[ -e /run/kt-ci-disposable ] || { echo "run tests/systemd/key_isolation.sh first (it checks the machine is disposable)"; exit 2; }
PY=${KT_CI_PYTHON:?the engine\'s Python (3.13, actions/setup-python)}
REPO=$(cd "$(dirname "$0")/../.." && pwd)
RUN=pilot-00000000000000c1
UNIT="kt-exec-sender@$RUN.service"
fail=0
check() { if "$@"; then :; else fail=1; fi; }
must_fail() {        # must_fail "what" command...: the command must NOT succeed
    local what=$1; shift
    if "$@" >/dev/null 2>&1; then echo "  FAIL $what: it succeeded"; fail=1; else echo "  refused  $what"; fi
}
echo "machine: $(. /etc/os-release; echo "$PRETTY_NAME"), $(systemctl --version | head -1), python $("$PY" -V 2>&1)"

echo "== 0. the server's files as the bootstrap and kt-exec-key leave them (stand-ins)"
printf 'STAND-IN data key\n' > /etc/kt/kalshi.key && chown kt:kt /etc/kt/kalshi.key && chmod 0600 /etc/kt/kalshi.key
printf 'KALSHI_PROD_KEY_ID=ci-data-key\nKALSHI_PROD_PRIVATE_KEY_FILE=/etc/kt/kalshi.key\n' > /etc/kt/env
chown root:kt /etc/kt/env && chmod 0640 /etc/kt/env
printf 'STAND-IN execution key\n' > /etc/kt/exec/kalshi-exec.key
printf 'KALSHI_PROD_EXEC_KEY_ID=ci-exec-key\nKALSHI_PROD_EXEC_PRIVATE_KEY_FILE=/etc/kt/exec/kalshi-exec.key\n' > /etc/kt/exec/env
install -m 0600 -o kt -g kt /dev/null /var/lib/kt/state/control.db
: > /var/lib/kt/state/STOP && chown kt:kt /var/lib/kt/state/STOP
if [ "$(systemd-run --quiet --wait --pipe --collect -p User=kt /bin/cat /etc/kt/exec/kalshi-exec.key)" = "STAND-IN execution key" ]; then
    echo "  before the migration user kt CAN read the execution key's file outside its units (it owns it)"
else
    echo "  FAIL before the migration user kt could not read the key file: the comparison below would prove nothing"; fail=1
fi

echo "== 1. the migration (plan, apply, check)"
# Its Stage B record steps run /opt/kalshi-trading/.venv/bin/kt as kt and as kt-exec: here a launcher of this
# checkout's engine code (a copy outside /home, which those users can read), as the server's virtual environment is.
install -d -m 0755 /opt/kt-ci /opt/kalshi-trading/.venv/bin
cp -r "$REPO/src" /opt/kt-ci/src && chmod -R a+rX /opt/kt-ci
printf '#!%s -I\nimport sys\nsys.path.insert(0, "/opt/kt-ci/src")\nfrom kalshi_trading.cli import main\nsys.exit(main())\n' "$PY" \
    > /opt/kalshi-trading/.venv/bin/kt
chmod 0755 /opt/kalshi-trading/.venv/bin/kt
bash "$REPO/deploy/admin/kt-exec-migrate" plan
check bash "$REPO/deploy/admin/kt-exec-migrate" apply
printf '\n[pilot]\nsender_state_dir = "/var/lib/kt-exec/state"\npeer_user = "kt"\npeer_unit = "kt-shadow.service"\nsocket = "/run/kt-pilot/pilot.sock"\npublish_dir = "/var/lib/kt/state/published"\n' >> /etc/kt/local.toml
check bash "$REPO/deploy/admin/kt-exec-migrate" check
id kt-exec
printf 'stand-in evidence\n' > /var/lib/kt/state/published/evidence.json
chown kt:kt /var/lib/kt/state/published/evidence.json && chmod 0640 /var/lib/kt/state/published/evidence.json

echo "== 2. the probes (the engine's own code, from a copy outside /home)"
install -d -m 0755 /run/kt-ci
install -d -m 0755 /usr/local/libexec
cat > /usr/local/libexec/kt-ci-sender <<PROBE
#!$PY -I
import os, pwd, socket, sys, time
sys.path.insert(0, "/opt/kt-ci/src")
import grp
from kalshi_trading import cli, guards, kalshi_client as kc
from kalshi_trading.modes import handoff, link, sender
run, bad = sys.argv[1], 0
def ok(cond, what):
    global bad
    print(("  ok    " if cond else "  FAIL  ") + what, flush=True)
    bad |= not cond
print(f"sender probe: user {pwd.getpwuid(os.getuid()).pw_name}, groups {sorted(os.getgroups())}", flush=True)
phrase = sender.read_approval(f"/run/kt-exec/arm/{run}")
ok(phrase.startswith(f"ARM {run} ") and not os.path.exists(f"/run/kt-exec/arm/{run}"), "the approval kt-pilot-start wrote was read once and removed")
guards.undumpable()                       # the sender's own next step (modes/sender.py run)
ks = grp.getgrnam("kt-sender").gr_gid
ok(os.getgid() == ks and os.getegid() == ks, "it runs in the group kt-sender (the unit's Group=)")
ok({grp.getgrnam(g).gr_gid for g in ("kt-exec", "kt", "kt-strategy")} <= set(os.getgroups()),
   "with kt-exec, kt and kt-strategy beside it (SupplementaryGroups=)")
a = cli.parser().parse_args(["pilot", "run", "--run-id", run, "--approval-file", "unused"])
cli.execution_settings(a, os.environ)
creds = os.environ.get("CREDENTIALS_DIRECTORY", "")
for name in ("kalshi-data.key", "kalshi-exec.key"):
    st = os.lstat(os.path.join(creds, name))
    print(f"  systemd's credential {name}: mode {oct(st.st_mode & 0o7777)}, owner uid {st.st_uid}, in {creds}", flush=True)
d = kc.Credentials.from_environment("prod")
e = kc.Credentials.from_environment("prod", role="execution")
ok(d.key_file.startswith(creds + "/") and e.key_file.startswith(creds + "/"), "the engine took both keys from this unit's credentials (Credentials)")
ok(open(e.key_file).read() == "STAND-IN execution key\n", "it reads its copy of the execution key")
for path in ("/etc/kt/exec/kalshi-exec.key", "/etc/kt/kalshi.key", "/var/lib/kt/state/control.db"):
    try:
        open(path).close()
        ok(False, f"cannot open {path}")
    except OSError as err:
        ok(True, f"cannot open {path} ({type(err).__name__})")
try:
    os.listdir("/var/lib/kt/state")
    ok(False, "cannot list the feed owner's folder")
except OSError:
    ok(True, "cannot list the feed owner's folder")
ok(handoff.stop_set("/var/lib/kt/state/STOP") is False, "can see that the feed owner's STOP switch is not set")
ok(open("/var/lib/kt/state/published/evidence.json").read() == "stand-in evidence\n", "reads the feed owner's published evidence")
lst = link.Listener("/run/kt-pilot/pilot.sock", allowed_uid=pwd.getpwnam("kt").pw_uid, unit="kt-shadow.service")
st = os.stat("/run/kt-pilot/pilot.sock")
print(f"  its socket: mode {oct(st.st_mode & 0o777)}, group gid {st.st_gid}", flush=True)
ns = os.environ.get("NOTIFY_SOCKET", "")
with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as s:
    s.sendto(b"READY=1", "\0" + ns[1:] if ns.startswith("@") else ns)
got = lst.accept(timeout_s=90)
ok(got is not None, "the shadow run's unit connected and was accepted")
ok(lst.refused == ["a peer outside kt-shadow.service"], f"the kt.service peer was refused first ({lst.refused})")
if got is not None:
    ep, peer = got
    ep.send({"v": 1, "type": "stopped", "why": "ci: from the sender"})
    answer = ep.wait(10)
    ok(answer == [{"v": 1, "type": "refuse", "why": "ci: from the evaluator"}], f"one message each way ({answer})")
    ep.close("done")
end = time.monotonic() + 120
while not os.path.exists("/run/kt-ci/done") and time.monotonic() < end:
    time.sleep(0.2)                       # step 4 runs while this unit is active (and its credentials exist)
lst.close()
print("sender probe: " + ("PASSED" if not bad else "FAILED"), flush=True)
sys.exit(1 if bad else 0)
PROBE
cat > /usr/local/libexec/kt-ci-peer <<PROBE
#!$PY -I
import os, sys, time
sys.path.insert(0, "/opt/kt-ci/src")
from kalshi_trading.modes import link
role = sys.argv[1]
if role == "evaluator":
    end = time.monotonic() + 120
    while not os.path.exists("/run/kt-ci/go") and time.monotonic() < end:
        time.sleep(0.2)
ep = link.connect("/run/kt-pilot/pilot.sock", timeout_s=2.0)
got = ep.wait(10)
if role == "evaluator":
    good = got == [{"v": 1, "type": "stopped", "why": "ci: from the sender"}] and ep.send({"v": 1, "type": "refuse", "why": "ci: from the evaluator"})
    time.sleep(1)
else:
    good = got == [] and ep.closed is not None            # closed by the sender, nothing said
print(f"peer probe {role}: got {got}, closed {ep.closed!r}: " + ("as expected" if good else "NOT as expected"), flush=True)
sys.exit(0 if good else 1)
PROBE
chmod 0755 /usr/local/libexec/kt-ci-sender /usr/local/libexec/kt-ci-peer
install -d -m 0755 "/etc/systemd/system/kt-exec-sender@.service.d"
printf '[Service]\nExecStart=\nExecStart=/usr/local/libexec/kt-ci-sender %%i\nWatchdogSec=0\n' > "/etc/systemd/system/kt-exec-sender@.service.d/ci-probe.conf"
printf '[Service]\nType=simple\nNotifyAccess=none\nWatchdogSec=0\nRestart=no\nExecStartPre=\nExecStart=\nExecStart=/usr/local/libexec/kt-ci-peer evaluator\n' > /etc/systemd/system/kt-shadow.service.d/ci-probe.conf
printf '[Service]\nType=oneshot\nNotifyAccess=none\nWatchdogSec=0\nRestart=no\nExecStartPre=\nExecStart=\nExecStart=/usr/local/libexec/kt-ci-peer other\n' > /etc/systemd/system/kt.service.d/ci-probe.conf
systemctl daemon-reload

echo "== 3. kt-pilot-start, then a refused peer and the accepted one"
rm -f /var/lib/kt/state/STOP /var/lib/kt-exec/state/STOP      # this machine's switches: kt-pilot-start refuses while either is set
check systemctl start kt-shadow.service
install -m 0755 "$REPO/deploy/bin/kt-pilot-start" /usr/local/sbin/kt-pilot-start
( umask 077; printf 'ARM %s 0123456789abcdef\n' "$RUN" > /root/kt-ci-pilot-phrase )
if printf 'ARM %s 0123456789abcdef\n' "$RUN" | /usr/local/sbin/kt-pilot-start "$RUN" >/dev/null 2>&1; then
    echo "  FAIL kt-pilot-start armed from a piped phrase"; fail=1
else
    echo "  refused  a phrase piped to kt-pilot-start (its input is not a terminal)"
fi
must_fail "kt-pilot-start given the phrase as an argument" /usr/local/sbin/kt-pilot-start "$RUN" "ARM $RUN 0123456789abcdef"
if systemctl is-active --quiet "$UNIT"; then echo "  FAIL a refused kt-pilot-start started $UNIT"; fail=1; fi
if "$PY" -I "$REPO/tests/systemd/tty_drive.py" --capture /root/kt-ci-pilot-start.cap --prompt "Arm phrase: " --type-from /root/kt-ci-pilot-phrase \
        -- /usr/local/sbin/kt-pilot-start "$RUN"; then
    echo "  kt-pilot-start started $UNIT (the phrase typed on its terminal)"
else
    echo "  FAIL kt-pilot-start"; fail=1
fi
if grep -q 0123456789abcdef /root/kt-ci-pilot-start.cap; then echo "  FAIL what was typed was shown on the terminal"; fail=1; else echo "  what was typed was not shown on the terminal"; fi
if systemctl start kt.service; then echo "  the kt.service peer was refused, as expected"; else echo "  FAIL the kt.service peer"; fail=1; fi
: > /run/kt-ci/go

echo "== 4. while the sender runs: who can read the execution key"
sleep 3
cred="/run/credentials/$UNIT"
for user in kt kt-strategy; do
    must_fail "user $user reads /etc/kt/exec/kalshi-exec.key" systemd-run --quiet --wait --pipe --collect -p User=$user /bin/cat /etc/kt/exec/kalshi-exec.key
    must_fail "user $user reads $cred/kalshi-exec.key" systemd-run --quiet --wait --pipe --collect -p User=$user /bin/cat "$cred/kalshi-exec.key"
    must_fail "user $user lists $cred" systemd-run --quiet --wait --pipe --collect -p User=$user /bin/ls "$cred"
done
must_fail "user kt-exec, outside the sender's unit, reads /etc/kt/exec/kalshi-exec.key" systemd-run --quiet --wait --pipe --collect -p User=kt-exec /bin/cat /etc/kt/exec/kalshi-exec.key
if systemd-run --quiet --wait --pipe --collect -p User=kt-exec /bin/cat "$cred/kalshi-exec.key" >/dev/null 2>&1; then
    echo "  NOTE     an UNSANDBOXED process of kt-exec (no mount namespace: only root starts one, as here; neither kt-exec-run"
    echo "           nor the sender's unit is one) CAN read the copy by its path while the sender runs"
else
    echo "  refused  user kt-exec outside the sender's unit reads its credential copy"
fi
pid=$(systemctl show -p MainPID --value "$UNIT")
ks=$(getent group kt-sender | cut -d: -f3)
echo "  the sender's process: $(grep -E '^(Uid|Gid|Groups):' "/proc/$pid/status" | tr -s '\t ' ' ' | tr '\n' ';')"
if [ -n "$ks" ] && [ "$(awk '/^Gid:/ {print $2, $3, $4, $5}' "/proc/$pid/status")" = "$ks $ks $ks $ks" ]; then
    echo "  ok       the sender runs in the group kt-sender (real, effective, saved and file-system group)"
else
    echo "  FAIL     the sender's group is not kt-sender"; fail=1
fi
if [ "$(stat -c %u:%g "/proc/$pid/status")" = 0:0 ]; then
    echo "  ok       the sender is non-dumpable (the kernel shows its /proc entries as root's)"
else
    echo "  FAIL     the sender is dumpable"; fail=1
fi
if [ "$(cat "/proc/$pid/root$cred/kalshi-exec.key" 2>/dev/null)" = "STAND-IN execution key" ]; then
    echo "  control  root reads the copy through /proc/<pid>/root: the path the probes below try is the right one"
else
    echo "  FAIL     root could not read the copy through /proc/<pid>/root: the refusals below would prove nothing"; fail=1
fi
must_fail "an unsandboxed process of kt-exec reads the copy through the sender's /proc/<pid>/root" \
    systemd-run --quiet --wait --pipe --collect -p User=kt-exec /bin/cat "/proc/$pid/root$cred/kalshi-exec.key"
wrapper_props() {     # wrapper_props yes|no: PROPS = the installed wrapper's own unit properties, for a command that signs or not
    local exec_key=$1 gid groups props
    eval "$(sed -n "/^# ---- the unit's properties/,/^# ---- end of the unit's properties/p" /usr/local/sbin/kt-exec-run)"
    PROPS=("${props[@]}")
}
for signs in no yes; do
    wrapper_props "$signs"
    probe="kt-ci-probe-$signs"
    as="kt-exec-run's unit for a command that $([ "$signs" = yes ] && echo signs || echo 'does not sign') ($(printf '%s\n' "${PROPS[@]}" | grep -- '^--gid='))"
    want_gid=$([ "$signs" = yes ] && echo kt-sender || echo kt-exec)
    got=$(systemd-run --quiet --wait --pipe --collect --unit="$probe" "${PROPS[@]}" /bin/sh -c "id -gn; cat /run/credentials/$probe.service/kalshi-data.key" 2>&1)
    if [ "$got" = "$want_gid"$'\n'"STAND-IN data key" ]; then
        echo "  control  $as ran, in the group $want_gid, and read its own copy of the data key"
    else
        echo "  FAIL     $as did not run as kt-exec-run's units do (got: $got): the refusals below would prove nothing"; fail=1
    fi
    must_fail "$as reads the sender's copy by its path" systemd-run --quiet --wait --pipe --collect "${PROPS[@]}" /bin/cat "$cred/kalshi-exec.key"
    must_fail "$as lists the sender's credential folder" systemd-run --quiet --wait --pipe --collect "${PROPS[@]}" /bin/ls "$cred"
    must_fail "$as reads the copy through the sender's /proc/<pid>/root" systemd-run --quiet --wait --pipe --collect "${PROPS[@]}" /bin/cat "/proc/$pid/root$cred/kalshi-exec.key"
    must_fail "$as lists the sender's open files (/proc/<pid>/fd)" systemd-run --quiet --wait --pipe --collect "${PROPS[@]}" /bin/ls "/proc/$pid/fd"
    must_fail "$as reads the sender's environment (/proc/<pid>/environ)" systemd-run --quiet --wait --pipe --collect "${PROPS[@]}" /bin/cat "/proc/$pid/environ"
done
: > /run/kt-ci/done
for _ in $(seq 1 60); do systemctl is-active --quiet "$UNIT" || break; sleep 1; done
journalctl --no-pager -o cat -u "$UNIT" | grep -E '^(sender probe|  |Traceback|[A-Za-z]+(Error|Exception|Blocked): )' || true
result=$(systemctl show -p Result --value "$UNIT")
echo "  $UNIT: $result"
[ "$result" = success ] || fail=1
journalctl --no-pager -o cat -u kt-shadow.service -u kt.service | grep -E '^(peer probe|  |Traceback|[A-Za-z]+(Error|Exception): )' || true
[ "$(systemctl show -p Result --value kt-shadow.service)" = success ] || { echo "  FAIL the evaluator probe"; fail=1; }
[ ! -e "$cred" ] && echo "  the credential folder is gone once the sender ended" || { echo "  FAIL $cred is still there"; fail=1; }

echo "== 5. rollback"
: > /var/lib/kt/state/STOP
check bash "$REPO/deploy/admin/kt-exec-migrate" rollback
if bash "$REPO/deploy/admin/kt-exec-migrate" check; then echo "  FAIL check passed after the rollback"; fail=1; else echo "  check says: not the migrated layout (as expected)"; fi
echo "  after the rollback: $(stat -c '%a %U:%G %n' /etc/kt/exec /etc/kt/exec/kalshi-exec.key /etc/kt/exec/env /var/lib/kt/state | tr '\n' ';')"
[ "$(stat -c '%a %U:%G' /etc/kt/exec/kalshi-exec.key)" = "600 kt:kt" ] || fail=1
[ ! -e /etc/systemd/system/kt-exec-sender@.service ] || fail=1
[ -e /var/lib/kt-exec/state/.kt-exec-state ] && echo "  the sender's folder is left in place (its ledgers are records)" || fail=1
if [ "$fail" = 0 ]; then echo "PASSED: migrated, the sender alone reads the execution key, only the shadow run's unit reaches its socket; rolled back"; fi
exit "$fail"
