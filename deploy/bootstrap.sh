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
step() { say; say "== $* =="; }
die()  { say "bootstrap: $*" >&2; exit 1; }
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
    step "users: kt (engine), kt-deploy (code), kt-strategy (strategy sandbox); none can log in or use sudo"
    local name home group
    for name in kt:/var/lib/kt kt-deploy:/var/lib/kt-deploy kt-strategy:/nonexistent; do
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
    # root's key tool runs from root's own copy (never from the code folder, which another user owns)
    put 0644 root:root "$SRC/deploy/admin/kt_exec_key.py" /usr/local/lib/kt-admin/kt_exec_key.py
    # The sender's command wrapper: kt-exec-migrate apply installed it, and an update never runs the migration again,
    # so on a migrated server (folders(): the record pointer names the sender's ledger) each update puts the wrapper
    # of the code it installs in its place. Before the migration nothing is installed here. kt-pilot-start and the
    # sender's unit are still the migration's alone (unchanged since it).
    if [ "${migrated:-no}" = yes ]; then
        put 0755 root:root "$SRC/deploy/bin/kt-exec-run" /usr/local/sbin/kt-exec-run
    fi
}

services() {
    step "services: engine (starts disarmed) and the strategy sandbox"
    local name
    # kt-shadow.service (the read-only shadow run) is installed here and never enabled or started here: the owner
    # starts it after arming a shadow run.
    for name in kt.service kt-strategy.socket kt-strategy@.service kt-shadow.service; do
        put 0644 root:root "$SRC/deploy/systemd/$name" "/etc/systemd/system/$name"
    done
    if changed /etc/systemd/system/; then sys systemctl daemon-reload; fi
    sys systemctl enable --now kt-strategy.socket
    sys systemctl enable kt.service
    # every start runs recovery first: nothing is left armed
    sys systemctl restart kt.service || say "WARNING: the engine service did not start. Look at: journalctl -u kt -n 50"
}

summary() {
    step "done"
    if [ -n "$ROOT" ]; then
        say "dry root $ROOT: files written there; system commands listed in $ROOT/.would-run"
        return
    fi
    say "code:     $(sudo -u kt-deploy -H git -C "$REPO" log -1 --format='%H  %cd' 2>/dev/null || echo unknown)"
    say "service:  $(systemctl is-active kt.service)  (disarmed; this build's service reads no feed and sends no order)"
    say "STOP:     $([ -e /var/lib/kt/state/STOP ] && echo set || echo 'not set')"
    if [ "${#CHANGED[@]}" -gt 0 ]; then say "written:  ${CHANGED[*]}"; else say "written:  nothing (already as it should be)"; fi
    [ "${FIRST_INSTALL:-no}" = yes ] && say "first install: the STOP switch was set. Production is off in /etc/kt/local.toml. No credentials are on this server."
    say
    /usr/local/sbin/kt-server-check || true
}

main() {
    preflight "$@"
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

main "$@"; exit
