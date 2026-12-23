#!/usr/bin/env bash
# Can the engine, shadow and strategy processes read the execution key? Asked of a REAL systemd.
#
# CI ONLY (.github/workflows/ci.yml, job systemd-sandbox): it runs as root on a disposable GitHub ubuntu-24.04 machine,
# where systemd is PID 1. It creates the users kt and kt-strategy and the server's folders, puts a STAND-IN file (no key
# at all) where `sudo kt-exec-key` puts the execution key, installs the repository's own unit files unchanged, and adds
# one drop-in per unit that replaces only WHAT runs (a probe instead of the engine) and how systemd waits for it
# (Type=oneshot, no watchdog, no restart). Every sandbox setting is the real unit's: User, Group, InaccessiblePaths,
# ProtectSystem, ReadWritePaths, PrivateTmp, PrivateNetwork, the system-call filter and the rest.
#
# It refuses to run anywhere that could be the server: outside GitHub Actions, or where /etc/kt, /var/lib/kt,
# /opt/kalshi-trading or the user kt already exist.
set -euo pipefail
[ "$(id -u)" = 0 ] || { echo "run it as root, in CI only"; exit 2; }
[ "${GITHUB_ACTIONS:-}" = true ] || { echo "CI only: it creates users, folders and system units"; exit 2; }
for p in /etc/kt /var/lib/kt /opt/kalshi-trading; do
    [ ! -e "$p" ] || { echo "$p exists: this is not a disposable CI machine"; exit 2; }
done
if id kt >/dev/null 2>&1; then echo "the user kt exists: this is not a disposable CI machine"; exit 2; fi
[ "$(cat /proc/1/comm)" = systemd ] || { echo "PID 1 is not systemd"; exit 2; }
: > /run/kt-ci-disposable          # tests/systemd/sender_isolation.sh runs only after these checks passed here

REPO=$(cd "$(dirname "$0")/../.." && pwd)
. /etc/os-release
echo "machine: $PRETTY_NAME, kernel $(uname -r), $(systemctl --version | head -1)"

# The users and folders, with the owners and modes deploy/bootstrap.sh and kt-exec-key give them.
useradd --system --user-group --home-dir /var/lib/kt --no-create-home --shell /usr/sbin/nologin kt
useradd --system --user-group --home-dir /nonexistent --no-create-home --shell /usr/sbin/nologin kt-strategy
install -d -m 0755 -o root -g root /var/lib/kt
install -d -m 0700 -o kt -g kt /var/lib/kt/state
install -m 0600 -o kt -g kt /dev/null /var/lib/kt/state/.kt-state
install -d -m 0750 -o root -g kt /etc/kt /etc/kt/exec
printf '[account]\nsubaccount = 0\n' > /etc/kt/local.toml && chown root:kt /etc/kt/local.toml && chmod 0640 /etc/kt/local.toml
printf 'STAND-IN, not a key\n' > /etc/kt/exec/kalshi-exec.key
chown kt:kt /etc/kt/exec/kalshi-exec.key && chmod 0600 /etc/kt/exec/kalshi-exec.key
printf 'KALSHI_PROD_EXEC_KEY_ID=stand-in\n' > /etc/kt/exec/env && chown root:kt /etc/kt/exec/env && chmod 0640 /etc/kt/exec/env

# The probe: reads what the process needs (it must succeed) and what it must never see (it must fail).
install -d -m 0755 /usr/local/libexec
cat > /usr/local/libexec/kt-ci-probe <<'PROBE'
#!/bin/sh
# kt-ci-probe NEEDED,... FORBIDDEN,...
bad=0
echo "probe: user $(id -un) (uid $(id -u)), groups $(id -Gn)"
for f in $(echo "$1" | tr , ' '); do
    if cat "$f" >/dev/null 2>&1; then echo "  reads $f (it needs it)"; else echo "  FAIL cannot read $f, which it needs"; bad=1; fi
done
for f in $(echo "$2" | tr , ' '); do
    if cat "$f" >/dev/null 2>&1; then echo "  FAIL CAN READ $f"; bad=1; else echo "  cannot read $f: $(cat "$f" 2>&1 >/dev/null | sed 's/^cat: //')"; fi
    d=$(dirname "$f")
    if ls -a "$d" >/dev/null 2>&1; then echo "  FAIL can list $d"; bad=1; else echo "  cannot list $d"; fi
done
exit $bad
PROBE
chmod 0755 /usr/local/libexec/kt-ci-probe

for u in kt.service kt-shadow.service kt-strategy@.service kt-strategy.socket; do
    install -m 0644 "$REPO/deploy/systemd/$u" "/etc/systemd/system/$u"
done
dropin() {   # dropin UNIT NEEDED FORBIDDEN [extra lines]
    install -d -m 0755 "/etc/systemd/system/$1.d"
    {
        printf '[Service]\nType=oneshot\nNotifyAccess=none\nWatchdogSec=0\nRestart=no\nExecStartPre=\nExecStart=\n'
        printf 'ExecStart=/usr/local/libexec/kt-ci-probe %s %s\n' "$2" "$3"
        if [ $# -ge 4 ]; then printf '%s\n' "$4"; fi
    } > "/etc/systemd/system/$1.d/ci-probe.conf"
}
dropin kt.service /etc/kt/local.toml,/var/lib/kt/state/.kt-state /etc/kt/exec/kalshi-exec.key,/etc/kt/exec/env
dropin kt-shadow.service /etc/kt/local.toml,/var/lib/kt/state/.kt-state /etc/kt/exec/kalshi-exec.key,/etc/kt/exec/env
dropin kt-strategy@.service /etc/os-release \
    /etc/kt/exec/kalshi-exec.key,/etc/kt/local.toml,/var/lib/kt/state/.kt-state $'StandardInput=null\nStandardOutput=journal'
systemctl daemon-reload

fail=0
# The control: as the same user, WITHOUT the units' sandbox, the stand-in is readable. So what keeps the services
# from it below is the unit files, not its file mode.
if [ "$(systemd-run --quiet --wait --pipe --collect -p User=kt /bin/cat /etc/kt/exec/kalshi-exec.key)" = "STAND-IN, not a key" ]; then
    echo "control: user kt, outside the units' sandbox, CAN read /etc/kt/exec/kalshi-exec.key (as expected: it owns it)"
else
    echo "FAIL control: user kt could not read the stand-in outside the sandbox, so the test below would prove nothing"
    fail=1
fi
for unit in kt.service kt-shadow.service kt-strategy@probe.service; do
    echo "== $unit (the repository's unit file, start command replaced by the probe)"
    if systemctl start "$unit"; then result=passed; else result=FAILED; fail=1; fi
    journalctl --no-pager -o cat -u "$unit" | grep -E '^(probe:|  )' || true
    echo "   $unit: $result ($(systemctl show -p Result --value "$unit"))"
done
systemctl show -p InaccessiblePaths kt.service kt-shadow.service | sed 's/^/   /'
systemctl stop kt-strategy.socket 2>/dev/null || true
if [ "$fail" = 0 ]; then echo "PASSED: none of the three can read the execution key; each can read what it needs"; fi
exit "$fail"
