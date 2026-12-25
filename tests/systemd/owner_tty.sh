# shellcheck shell=bash
# The owner's terminal, for the systemd scenarios (sourced; CI only). Prompt 21, item 3: a Stage B preview shows its
# approval phrase on its terminal only, and `prodcheck execute` takes no argument and asks for the phrase there with
# echo off. tty_drive.py is the person at that terminal: all the terminal shows is kept in a capture file (0600) and
# never printed; a phrase goes from a 0600 file to the prompt, never as an argument or an environment variable.
# TYPED holds each phrase shown or typed and each made-up line typed at a prompt; NEEDLES holds those and any made-up
# phrase a script gives as an argument (0600 both). leak_scan.py prints counts and paths, never a needle.
# Needs PY, REPO, W and bad() from the script that sources it.
DRIVE=$REPO/tests/systemd/tty_drive.py
SCAN=$REPO/tests/systemd/leak_scan.py
NEEDLES=$W/needles-all
TYPED=$W/needles-typed
needles_init() { install -m 0600 /dev/null "$NEEDLES"; install -m 0600 /dev/null "$TYPED"; }
on_tty() {   # on_tty CAPTURE [tty_drive options] -- COMMAND...: on a terminal of its own, all it shows kept in CAPTURE
    local cap=$1; shift
    "$PY" -I "$DRIVE" --capture "$cap" "$@"
}
needle() {   # needle FILE: FILE's one line, shown or typed, must appear nowhere else (TYPED and NEEDLES)
    cat "$1" >> "$TYPED"; cat "$1" >> "$NEEDLES"
}
made_up() {  # made_up FILE TEXT...: a made-up line into FILE (0600), TEXT with each X a random hex digit
    "$PY" -I -c 'import os, secrets, sys
t = "".join(secrets.token_hex(1)[0] if c == "X" else c for c in " ".join(sys.argv[2:]))
fd = os.open(sys.argv[1], os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
os.write(fd, t.encode() + b"\n")
os.close(fd)' "$@"
}
holding() {  # holding NEEDLE_FILE PATH...: how many files of PATH hold a needle (a count; never the needle)
    "$PY" -I "$SCAN" files "$@" | tail -n 1
}
phrase_of() {  # phrase_of CAPTURE FILE: the one approval phrase that terminal showed, into FILE (0600); never printed
    "$PY" -I - "$1" "$2" <<'PY'
import os, re, sys
t = open(sys.argv[1], "rb").read().decode("ascii", "replace")
m = re.findall(r"APPROVE pc-[0-9a-f]{16} [0-9a-f]{16}", t)
if len(m) != 1:
    sys.exit(1)
fd = os.open(sys.argv[2], os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
os.write(fd, m[0].encode() + b"\n")
os.close(fd)
PY
}
typed_execute() {  # typed_execute PREVIEW_CAPTURE CAPTURE: that preview's phrase typed at execute's prompt (kt-exec-run)
    phrase_of "$1" "$W/typed" || { bad "no single approval phrase on the terminal of $1"; return 3; }
    needle "$W/typed"
    on_tty "$2" --type-from "$W/typed" -- sudo kt-exec-run prodcheck execute
}
units_running() { systemctl list-units --no-legend --plain --state=active,activating 'kt-exec-run-*.service' | wc -l; }
no_units() {  # no kt-exec-run unit left (waits up to 10 s for one that is ending)
    for _ in $(seq 1 200); do [ "$(units_running)" = 0 ] && return 0; sleep 0.05; done; return 1
}
