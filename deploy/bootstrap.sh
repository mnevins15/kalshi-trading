#!/usr/bin/env bash
# deploy/bootstrap.sh: idempotent set-up of the kalshi-trading server.
#
# Run it on a machine YOU provisioned (Ubuntu 24.04, x86-64), from the checkout, with sudo:
#
#     sudo bash /opt/kalshi-trading/deploy/bootstrap.sh
#
# Run it again whenever you like: every step looks first and changes only what differs. It never touches
# /etc/kt/kalshi.key, /etc/kt/env or what is inside /etc/kt/exec (the execution key, `sudo kt-exec-key`), never
# overwrites an existing /etc/kt/local.toml, never deletes a ledger and arms nothing. The engine service it installs starts DISARMED, and on a first install the STOP switch is set as well.
#
# What it does NOT do: create or pay for anything at AWS, install credentials, contact Kalshi or any market-data
# source, enable production, or acknowledge the release of the protected window.
#
# Options
#   --restrict-outbound   also filter OUTGOING traffic by port (DNS, DHCP, time, 80, 443, 22). Not exercised on a real
#                         instance from the build session: read docs/SERVER_SETUP.md before using it.
#   --no-firewall         leave ufw alone
#   --no-ssh-hardening    leave the SSH server's configuration alone
#
# Test hook: with KT_BOOTSTRAP_DRYROOT=<an empty folder> every file is written under that folder and the commands that
# would change the system are only listed in <folder>/.would-run (tests/test_deploy.py).
#
# How it ended: the last line, for you and for a machine (kt-update passes it on unchanged):
#   kt-bootstrap: RESULT=healthy EXIT=0 FAILED_CHECKS=0 LAYOUT=<layout>   set up, and the final kt-server-check passed
#   kt-bootstrap: RESULT=unhealthy EXIT=4 FAILED_CHECKS=<n> LAYOUT=<l>    set up, but the final check failed or did not finish
#   kt-bootstrap: RESULT=incomplete EXIT=5 STEP=<step>                    stopped part-way: this machine may be PARTLY changed
#   kt-bootstrap: RESULT=refused EXIT=1                                   stopped before the set-up changed anything
#   kt-bootstrap: RESULT=dry-run EXIT=0                                   the test hook above
# Nothing is ever retried, rolled back or loosened because of a failure: you decide what happens next.
set -Eeuo pipefail

REPO=/opt/kalshi-trading
TOOLS=/opt/kt-tools                      # a small environment holding the pinned `uv`
PYTHONS=/opt/kt-python                   # the Python build the engine and the strategy run on
PYTHON_VERSION=3.13.14                   # the build the pinned uv installs (checksum built into that uv)
PY="$PYTHONS/cpython-$PYTHON_VERSION-linux-x86_64-gnu/bin/python3.13"
SRC="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"      # the checkout this script was started from
ROOT="${KT_BOOTSTRAP_DRYROOT:-}"                             # empty on a real server
case "$ROOT" in "" | /*) ;; *) ROOT="$PWD/$ROOT" ;; esac      # made absolute before the next line
cd /                    # Everything below runs from a folder every user may read. Started from a home folder (0750 on
                        # Ubuntu), `uv` running as kt-deploy could not open ./uv.toml there and stopped: "failed to
                        # open file `/home/ubuntu/uv.toml`: Permission denied (os error 13)"
CHANGED=()
FIREWALL=yes
SSH_HARDENING=yes
RESTRICT_OUT=no

say()  { printf '%s\n' "$*"; }
step() { STEP=${FUNCNAME[1]:-main}; say; say "== $* =="; }
die()  { say "bootstrap: $*" >&2; exit 1; }

# How the run ended, said once at the very end (see the top of this file). PHASE: preflight (nothing changed yet),
# changing (the set-up has begun changing this machine), checking (all set up; the final check is running), done.
PHASE=preflight
STEP=preflight
SAID=no
SIGNAL=""
LOG=""
banner() { say; say "=================================================================================================="; for l in "$@"; do say "$l"; done; say "=================================================================================================="; }
result() {          # result <healthy|unhealthy|incomplete|refused|dry-run> <exit status> [key=value...]: the last line
    local word=$1 rc=$2; shift 2
    SAID=yes
    say "kt-bootstrap: RESULT=$word EXIT=$rc${*:+ $*}"
    exit "$rc"
}
ended() {           # the EXIT trap: a run that did not reach its own result line says how it ended
    local rc=$1
    trap - EXIT INT TERM HUP
    [ -z "$LOG" ] || rm -f "$LOG"
    [ "$SAID" = no ] || exit "$rc"
    local why="exit $rc"
    [ -z "$SIGNAL" ] || why="interrupted by $SIGNAL"
    case "$PHASE" in
        preflight)
            if [ "${KT_UPDATE_STARTED:-}" = 1 ]; then
                banner "THE UPDATE STOPPED PART-WAY ($why, before the set-up began): kt-update had already checked out the new code" \
                       "and stopped the services. Nothing was retried or rolled back; the STOP switch is as it was." \
                       "Look first: sudo kt-server-check. Then run the set-up again: sudo bash $REPO/deploy/bootstrap.sh"
                result incomplete 5 "STEP=preflight"
            fi
            # An updater older than this commit starts the set-up without saying so (no KT_UPDATE_STARTED), after it
            # has stopped the services and checked out the new code: this refusal changed nothing, that update did.
            banner "THE SET-UP REFUSED TO START ($why): it changed nothing on this machine." \
                   "If sudo kt-update started it, that command had already stopped the services and checked out the new" \
                   "code (an updater older than this commit says nothing of its own). Look first: sudo kt-server-check"
            result refused 1 ;;
        checking)
            banner "THE SET-UP FINISHED, BUT THE FINAL CHECK DID NOT ($why): nothing is known about this server's health." \
                   "Do not continue to any later step. Run it yourself and read every FAIL line: sudo kt-server-check"
            result unhealthy 4 "FAILED_CHECKS=unknown" "LAYOUT=unknown" ;;
        *)
            banner "THE SET-UP STOPPED PART-WAY (step $STEP, $why): this machine may be PARTLY changed." \
                   "Nothing was retried or rolled back, and the STOP switch is as it was. The engine service may be stopped;" \
                   "it always starts disarmed. Look first: sudo kt-server-check. When the cause is fixed, run the same" \
                   "set-up again (it changes only what differs): sudo bash $REPO/deploy/bootstrap.sh" \
                   "An update that stopped here is not finished either: the new code may be checked out without its set-up."
            result incomplete 5 "STEP=$STEP" ;;
    esac
}
trap 'ended $?' EXIT
trap 'SIGNAL=SIGINT; exit 130' INT
trap 'SIGNAL=SIGTERM; exit 143' TERM
trap 'SIGNAL=SIGHUP; exit 129' HUP
sys()  {            # a command that changes the system
    if [ -n "$ROOT" ]; then printf '%s\n' "$*" >> "$ROOT/.would-run"; else "$@"; fi
}
as()   {            # as <user> command...   (with that user's own HOME)
    local user=$1; shift
    if [ -n "$ROOT" ]; then printf 'as %s: %s\n' "$user" "$*" >> "$ROOT/.would-run"; else sudo -u "$user" -H "$@"; fi
}
own()  {            # own <owner:group> <path>
    if [ -n "$ROOT" ]; then printf 'chown %s %s\n' "$1" "${2#"$ROOT"}" >> "$ROOT/.would-run"; else chown "$1" "$2"; fi
}
mkd()  {            # mkd <mode> <owner:group> <folder>
    mkdir -p "$ROOT$3"
    chmod "$1" "$ROOT$3"
    own "$2" "$ROOT$3"
}
put()  {            # put <mode> <owner:group> <source file> <destination>: written only when the content differs
    local dst="$ROOT$4"
    mkdir -p "$(dirname "$dst")"                         # never `install -d`: it would reset an existing folder's mode
    if ! { [ -f "$dst" ] && cmp -s "$3" "$dst"; }; then
        install -m "$1" "$3" "$dst"
        CHANGED+=("$4")
    fi
    chmod "$1" "$dst"
    own "$2" "$dst"
}
changed() {         # changed <path prefix>: was a file under it written in this run?
    local c
    for c in "${CHANGED[@]:-}"; do case "$c" in "$1"*) return 0 ;; esac; done
    return 1
}
stamp() { cat "$@" | sha256sum | cut -d' ' -f1; }
stale() { [ -n "$ROOT" ] || [ ! -f "$1" ] || [ "$(cat "$1")" != "$2" ]; }      # stale <stamp file> <wanted value>

preflight() {
    while [ "$#" -gt 0 ]; do
        case "$1" in
            --restrict-outbound) RESTRICT_OUT=yes ;;
            --no-firewall) FIREWALL=no ;;
            --no-ssh-hardening) SSH_HARDENING=no ;;
            *) die "unknown option $1" ;;
        esac
        shift
    done
    if [ -n "$ROOT" ]; then
        install -d "$ROOT"
        : > "$ROOT/.would-run"
        return
    fi
    [ "$(id -u)" = 0 ] || die "run it with sudo"
    # shellcheck disable=SC1091
    . /etc/os-release
    [ "${ID:-} ${VERSION_ID:-}" = "ubuntu 24.04" ] || die "this script is written for Ubuntu 24.04 (found ${ID:-?} ${VERSION_ID:-?})"
    [ "$(uname -m)" = x86_64 ] || die "x86-64 only: the locked numeric libraries were checked on that architecture"
    [ -d /run/systemd/system ] || die "systemd is not running here"
    [ "$SRC" = "$REPO" ] || die "run the copy inside $REPO (this one is in $SRC): see docs/SERVER_SETUP.md"
}

patiently() {      # patiently <command...>: a package command, tried again while the package system is busy
    # A new server spends its first minutes on its own package update, and Ubuntu's nightly upgrade holds the same
    # lock: apt then fails at once ("Could not get lock"). Nothing is half-done by such a failure, so it is tried
    # again for up to four minutes before this script gives up.
    local n
    for n in 1 2 3 4 5 6 7 8 9 10 11 12; do
        if sys "$@"; then return 0; fi
        [ "$n" -lt 12 ] || break
        say "   the package system is busy or could not be reached; trying again in 20 s (attempt $n of 12)"
        sleep 20
    done
    die "the package system did not answer for four minutes. Nothing is half-done: wait a few minutes and run this script again"
}

packages() {
    step "system packages"
    export DEBIAN_FRONTEND=noninteractive
    patiently apt-get update -q
    # python3-cryptography: the distribution's own, for root's key tool (kt-exec-key), which never runs the engine's code
    patiently apt-get install -y -q --no-install-recommends git make ca-certificates openssh-client python3-venv python3-cryptography chrony ufw unattended-upgrades sudo
}

users() {
    step "users: kt (engine), kt-deploy (code), kt-strategy (strategy sandbox), kt-watch (the watcher); none can log in or use sudo"
    local name home group
    for name in kt:/var/lib/kt kt-deploy:/var/lib/kt-deploy kt-strategy:/nonexistent kt-watch:/nonexistent; do
        home=${name#*:}
        name=${name%%:*}
        if [ -n "$ROOT" ] || ! id -u "$name" >/dev/null 2>&1; then
            sys useradd --system --user-group --home-dir "$home" --no-create-home --shell /usr/sbin/nologin "$name"
        fi
        [ -z "$ROOT" ] || continue                       # a dry root says nothing about this machine's users
        for group in sudo admin; do
            if id -nG "$name" | tr ' ' '\n' | grep -qx "$group"; then gpasswd -d "$name" "$group"; fi
        done
    done
}

folders() {
    step "folders"
    mkd 0755 root:root /var/lib/kt
    # Migrated: Stage B's record pointer (kt-exec-migrate) names the sender's ledger. Its rollback points it back.
    migrated=no
    if [ -f "$ROOT/etc/kt/stage-b-record" ] \
        && grep -Fq "\"authoritative\": \"$ROOT/var/lib/kt-exec/state/prodcheck.db\"" "$ROOT/etc/kt/stage-b-record"; then
        migrated=yes
    fi
    if [ "$migrated" = yes ]; then
        mkd 0710 kt:kt /var/lib/kt/state                 # as kt-exec-migrate left it: the sender passes through to published/
    else
        mkd 0700 kt:kt /var/lib/kt/state                 # ledgers and the STOP switch: persistent, private
    fi
    mkd 2750 kt:kt-strategy /var/lib/kt/artifacts        # the verified handoff: the strategy user may read it
    mkd 0700 kt:kt /var/lib/kt/incoming                  # where you place the private archive for import
    mkd 0700 kt-deploy:kt-deploy /var/lib/kt-deploy      # home of the read-only deploy key
    mkd 0700 kt-deploy:kt-deploy /var/lib/kt-deploy/.ssh
    put 0600 kt-deploy:kt-deploy "$SRC/deploy/etc/github_known_hosts" /var/lib/kt-deploy/.ssh/known_hosts
    put 0600 kt-deploy:kt-deploy "$SRC/deploy/etc/ssh_config" /var/lib/kt-deploy/.ssh/config
    mkd 0750 root:kt /etc/kt                             # configuration, and later the API key
    # The execution key's folder exists before the services start, so their InaccessiblePaths= hides it from them.
    # Once kt-exec-migrate gave it to the sender (root:kt-exec), it is left as it is: kt-exec-migrate owns it then.
    if [ "$migrated" = yes ] && [ -d "$ROOT/etc/kt/exec" ]; then
        say "/etc/kt/exec belongs to the isolated sender (kt-exec-migrate): left as it is"
    else
        mkd 0750 root:kt /etc/kt/exec
    fi
    mkd 0755 kt-deploy:kt-deploy "$REPO"
    mkd 0755 kt-deploy:kt-deploy "$TOOLS"
    mkd 0755 kt-deploy:kt-deploy "$PYTHONS"
    sys chgrp -R kt-strategy /var/lib/kt/artifacts
    sys chmod -R g+rX /var/lib/kt/artifacts
    if [ ! -e "$ROOT/var/lib/kt/state/.kt-state" ]; then
        FIRST_INSTALL=yes
        printf 'state folder of the kalshi-trading engine; the service refuses to start without this file\n' > "$ROOT/var/lib/kt/state/.kt-state"
        : >> "$ROOT/var/lib/kt/state/STOP"               # a new server starts with the STOP switch set
        own kt:kt "$ROOT/var/lib/kt/state/STOP"
    fi
    chmod 0600 "$ROOT/var/lib/kt/state/.kt-state"
    own kt:kt "$ROOT/var/lib/kt/state/.kt-state"
    # This boot's own record of the owner's permissions: made at every boot by systemd, and now. It starts empty: no
    # permission is ever given here.
    put 0644 root:root "$SRC/deploy/systemd/tmpfiles-kt.conf" /etc/tmpfiles.d/kt.conf
    sys systemd-tmpfiles --create /etc/tmpfiles.d/kt.conf || say "WARNING: /run/kt-permit was not made: no permission can be given until it is (sudo systemd-tmpfiles --create /etc/tmpfiles.d/kt.conf)"
}

clock() {
    step "clock: chrony, preferring the Amazon time service"
    local tmp
    tmp=$(mktemp)
    printf '# installed by kalshi-trading deploy/bootstrap.sh\nserver 169.254.169.123 prefer iburst minpoll 4 maxpoll 4\n' > "$tmp"
    put 0644 root:root "$tmp" /etc/chrony/sources.d/kt-aws.sources
    rm -f "$tmp"
    sys systemctl enable --now chrony
    if changed /etc/chrony/; then sys systemctl restart chrony; fi
}

firewall() {
    [ "$FIREWALL" = yes ] || { step "firewall: left alone (--no-firewall)"; return; }
    step "firewall: nothing comes in except SSH"
    sys ufw default deny incoming
    sys ufw allow 22/tcp
    if [ "$RESTRICT_OUT" = yes ]; then
        local rule
        sys ufw default deny outgoing
        for rule in 53 67:68/udp 123/udp 80/tcp 443/tcp 22/tcp; do sys ufw allow out "$rule"; done
    else
        sys ufw default allow outgoing
    fi
    sys ufw --force enable
}

ssh_hardening() {
    [ "$SSH_HARDENING" = yes ] || { step "SSH server: left alone (--no-ssh-hardening)"; return; }
    step "SSH server: keys only, no root login"
    local tmp login=${SUDO_USER:-}
    tmp=$(mktemp)
    {
        say "# installed by kalshi-trading deploy/bootstrap.sh (read before the distribution's own files)"
        say "PasswordAuthentication no"
        say "KbdInteractiveAuthentication no"
        say "PermitRootLogin no"
        say "X11Forwarding no"
        say "AllowAgentForwarding no"
        say "AllowTcpForwarding no"
        say "MaxAuthTries 3"
        if [ -n "$login" ] && [ "$login" != root ]; then say "AllowUsers $login"; fi
    } > "$tmp"
    put 0644 root:root "$tmp" /etc/ssh/sshd_config.d/01-kt-hardening.conf
    rm -f "$tmp"
    if [ -n "$ROOT" ]; then
        sys sshd -t
        if changed /etc/ssh/; then sys systemctl reload ssh; fi
    elif sshd -t; then
        if changed /etc/ssh/; then systemctl reload ssh 2>/dev/null || systemctl reload sshd 2>/dev/null || true; fi
    else                                                 # never leave a configuration the SSH server rejects
        rm -f /etc/ssh/sshd_config.d/01-kt-hardening.conf
        say "WARNING: the SSH server rejected the hardening file; it was removed and nothing changed"
    fi
}

upkeep() {
    step "security updates and logs"
    local tmp
    tmp=$(mktemp)
    printf '// installed by kalshi-trading deploy/bootstrap.sh\nAPT::Periodic::Update-Package-Lists "1";\nAPT::Periodic::Unattended-Upgrade "1";\nUnattended-Upgrade::Automatic-Reboot "false";\n' > "$tmp"
    put 0644 root:root "$tmp" /etc/apt/apt.conf.d/52kt-unattended-upgrades
    rm -f "$tmp"
    put 0644 root:root "$SRC/deploy/systemd/journald-kt.conf" /etc/systemd/journald.conf.d/kt.conf
    if changed /etc/systemd/journald.conf.d/; then sys systemctl restart systemd-journald; fi
}

environments() {
    step "Python $PYTHON_VERSION and the hash-locked environments (as kt-deploy)"
    local want
    want=$(stamp "$SRC/requirements/tools.lock")
    if stale "$TOOLS/.kt-stamp" "$want"; then
        as kt-deploy python3 -m venv --clear "$TOOLS"
        as kt-deploy "$TOOLS/bin/pip" install --quiet --disable-pip-version-check --require-hashes --only-binary :all: -r "$REPO/requirements/tools.lock"
        as kt-deploy sh -c "printf '%s\n' '$want' > '$TOOLS/.kt-stamp'"
    fi
    if [ -n "$ROOT" ] || [ ! -x "$PY" ]; then
        as kt-deploy env UV_NO_CONFIG=1 UV_PYTHON_INSTALL_DIR="$PYTHONS" "$TOOLS/bin/uv" python install --no-bin "$PYTHON_VERSION"
    fi
    want=$(stamp "$SRC/requirements/dev.lock" "$SRC/requirements/live.lock" "$SRC/pyproject.toml" "$SRC/Makefile")-$PYTHON_VERSION
    if stale "$REPO/.venv/.kt-stamp" "$want"; then
        sys systemctl stop kt.service || true             # not installed yet on a first run
        as kt-deploy make -C "$REPO" install install-live PY="$PY"
        as kt-deploy sh -c "printf '%s\n' '$want' > '$REPO/.venv/.kt-stamp'"
    fi
    want=$(stamp "$SRC/requirements/strategy.lock" "$SRC/Makefile")-$PYTHON_VERSION
    if stale "$REPO/.venv-strategy/.kt-stamp" "$want"; then
        as kt-deploy env UV_NO_CONFIG=1 PATH="$TOOLS/bin:/usr/bin:/bin" UV_PYTHON_INSTALL_DIR="$PYTHONS" UV_PYTHON_PREFERENCE=only-managed make -C "$REPO" install-strategy
        as kt-deploy sh -c "printf '%s\n' '$want' > '$REPO/.venv-strategy/.kt-stamp'"
    fi
    as kt-deploy "$REPO/.venv/bin/python" -m compileall -q "$REPO/src"
}

configuration() {
    step "configuration and commands"
    if [ -e "$ROOT/etc/kt/local.toml" ]; then
        say "/etc/kt/local.toml exists: kept as it is (compare with $REPO/deploy/etc/local.toml after an update)"
        chmod 0640 "$ROOT/etc/kt/local.toml"
        own root:kt "$ROOT/etc/kt/local.toml"
    else
        put 0640 root:kt "$SRC/deploy/etc/local.toml" /etc/kt/local.toml
    fi
    put 0755 root:root "$SRC/deploy/bin/kt" /usr/local/bin/kt
    local name
    for name in kt-offline kt-emergency-stop kt-update kt-set-key kt-exec-key kt-server-check kt-scan-keys; do
        put 0755 root:root "$SRC/deploy/bin/$name" "/usr/local/sbin/$name"
    done
    # root's key tool and kt-server-check's layout check run from root's own copies (never from the code folder,
    # which another user owns)
    put 0644 root:root "$SRC/deploy/admin/kt_exec_key.py" /usr/local/lib/kt-admin/kt_exec_key.py
    put 0644 root:root "$SRC/deploy/admin/kt_layout.py" /usr/local/lib/kt-admin/kt_layout.py
    # The sender's files: kt-exec-migrate apply installed them, and an update never runs the migration again, so on a
    # migrated server (folders(): the record pointer names the sender's ledger) each update puts the copies of the
    # code it installs in their place, with the migration's own owners and modes (kt-server-check compares them with
    # the checkout). Before the migration, and after its rollback, none of them is installed here.
    if [ "${migrated:-no}" = yes ]; then
        # The group of the processes that hold the execution key (the sender's unit and kt-exec-run's signing
        # commands), with no member: a server migrated before it existed gets it here (kt-exec-migrate apply makes it
        # on a new migration). kt-server-check requires it on a migrated server.
        if [ -n "$ROOT" ] || ! getent group kt-sender >/dev/null 2>&1; then
            sys groupadd --system kt-sender
        fi
        put 0755 root:root "$SRC/deploy/bin/kt-exec-run" /usr/local/sbin/kt-exec-run
        put 0755 root:root "$SRC/deploy/bin/kt-pilot-start" /usr/local/sbin/kt-pilot-start
        put 0644 root:root "$SRC/deploy/systemd/kt-exec-sender@.service" /etc/systemd/system/kt-exec-sender@.service
    fi
}

services() {
    step "services: engine (starts disarmed) and the strategy sandbox"
    local name
    # kt-shadow.service (the read-only shadow run) is installed here and never enabled or started here: the owner
    # starts it after arming a shadow run. The same holds for the watcher, kt-watch.service and its three helpers
    # (docs/RUNBOOK.md, "The watcher").
    for name in kt.service kt-strategy.socket kt-strategy@.service kt-shadow.service \
                kt-watch.service kt-watch-facts@.service kt-watch-stop@.path kt-watch-stop@.service; do
        put 0644 root:root "$SRC/deploy/systemd/$name" "/etc/systemd/system/$name"
    done
    if changed /etc/systemd/system/; then sys systemctl daemon-reload; fi
    sys systemctl enable --now kt-strategy.socket
    sys systemctl enable kt.service
    # every start runs recovery first: nothing is left armed
    sys systemctl restart kt.service || say "WARNING: the engine service did not start. Look at: journalctl -u kt -n 50"
    # a watcher that the owner has turned on goes on with the new code; one that is off stays off
    sys systemctl try-restart kt-watch.service || say "WARNING: the watcher did not start again. Look at: journalctl -u kt-watch -n 50"
}

summary() {
    step "done"
    if [ -n "$ROOT" ]; then
        say "dry root $ROOT: files written there; system commands listed in $ROOT/.would-run"
        result dry-run 0
    fi
    say "code:     $(sudo -u kt-deploy -H git -C "$REPO" log -1 --format='%H  %cd' 2>/dev/null || echo unknown)"
    say "service:  $(systemctl is-active kt.service)  (disarmed; this build's service reads no feed and sends no order)"
    say "STOP:     $([ -e /var/lib/kt/state/STOP ] && echo set || echo 'not set')"
    if [ "${#CHANGED[@]}" -gt 0 ]; then say "written:  ${CHANGED[*]}"; else say "written:  nothing (already as it should be)"; fi
    [ "${FIRST_INSTALL:-no}" = yes ] && say "first install: the STOP switch was set. Production is off in /etc/kt/local.toml. No credentials are on this server."
    say
    # The final check decides how this run ended: its result is never ignored (it once was: `|| true`).
    PHASE=checking
    local rc line failed layout
    LOG=$(mktemp)
    set +e
    /usr/local/sbin/kt-server-check 2>&1 | tee "$LOG"
    rc=${PIPESTATUS[0]}
    set -e
    line=$(grep -E '^kt-server-check: RESULT=(pass|fail) FAILED=[0-9]+ LAYOUT=[a-z-]+$' "$LOG" | tail -1 || true)
    rm -f "$LOG"
    LOG=""
    failed=$(printf '%s' "$line" | sed -n 's/.* FAILED=\([0-9]*\) .*/\1/p')
    layout=$(printf '%s' "$line" | sed -n 's/.* LAYOUT=//p')
    PHASE=done
    if [ "$rc" = 0 ] && [ "$line" = "kt-server-check: RESULT=pass FAILED=0 LAYOUT=$layout" ]; then
        result healthy 0 "FAILED_CHECKS=0" "LAYOUT=$layout"
    fi
    if [ "$rc" = 1 ] && [ -n "$failed" ] && [ "$failed" -gt 0 ] && [ "$line" = "kt-server-check: RESULT=fail FAILED=$failed LAYOUT=$layout" ]; then
        banner "THE SET-UP FINISHED, BUT THIS SERVER IS NOT HEALTHY: $failed check(s) FAILED (the FAIL lines above)." \
               "Nothing was retried, rolled back or loosened; the STOP switch and the disarmed state are as they were." \
               "Do not continue to any later step. Read every FAIL line, then run the check again: sudo kt-server-check"
        result unhealthy 4 "FAILED_CHECKS=$failed" "LAYOUT=$layout"
    fi
    banner "THE SET-UP FINISHED, BUT THE FINAL CHECK DID NOT RUN TO ITS END (exit $rc${line:+; it said: $line})." \
           "Nothing is known about this server's health. Do not continue to any later step: sudo kt-server-check"
    result unhealthy 4 "FAILED_CHECKS=unknown" "LAYOUT=unknown"
}

main() {
    preflight "$@"
    PHASE=changing
    packages
    users
    folders
    clock
    firewall
    ssh_hardening
    upkeep
    environments
    configuration
    services
    summary
}

main "$@"
exit 5      # never reached: summary() always ends the run with its result line
