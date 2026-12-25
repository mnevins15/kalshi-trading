#!/usr/bin/env python3
"""Where a made-up phrase went, for the systemd scenarios (CI only; standard library only). The phrases ("needles")
are read from a file the caller wrote with mode 0600; this script prints COUNTS and paths only, never a needle.

    leak_scan.py files NEEDLES PATH...           how many of PATH (files, or folders walked) hold any needle
    leak_scan.py journal NEEDLES                 journal entries of this boot holding any needle (every field)
    leak_scan.py watch NEEDLES OUT UNTIL         until the file UNTIL exists: every process's arguments and
                                                 environment, read every 20 ms (NEEDLES read again each time: the
                                                 caller adds each new phrase); writes "HITS PASSES" to OUT

A needle is one line of NEEDLES; lines shorter than 12 characters are refused (they would match by chance), and
ignored by `watch` (a line being written).

`files` reads regular files only, in pieces (a needle across two pieces is still found), and never follows a link:
anything else (a named pipe, a socket, a device, a link) is skipped without being opened for reading, so the scan
cannot block on it. A file over 256 MiB is not read. What was read, skipped or could not be read is counted on
standard error; the last line of standard output is the number of files holding a needle."""
from __future__ import annotations

import os
import stat
import subprocess
import sys
import time

CHUNK = 1 << 20
MAX_FILE = 256 << 20


def needles(path: str, *, strict: bool = True) -> list[bytes]:
    with open(path, "rb") as fh:
        got = [line.strip() for line in fh.read().splitlines() if line.strip()]
    if not strict:
        return [n for n in got if len(n) >= 12]
    if not got or any(len(n) < 12 for n in got):
        sys.exit("leak_scan: each needle must be at least 12 characters")
    return got


def holds(data: bytes, ns: list[bytes]) -> bool:
    return any(n in data for n in ns)


def _holds_file(path: str, ns: list[bytes], longest: int):
    """True or False for a regular file read to its end; None when it is not one now, or is too big to read."""
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_NOCTTY | os.O_CLOEXEC)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_size > MAX_FILE:
            return None
        tail = b""
        while True:
            b = os.read(fd, CHUNK)
            if not b:
                return False
            buf = tail + b
            if holds(buf, ns):
                return True
            tail = buf[-(longest - 1):]
    finally:
        os.close(fd)


def files(ns, paths) -> int:
    hit, n = [], dict(read=0, not_regular=0, too_big=0, unreadable=0)
    longest = max(len(x) for x in ns)

    def one(f: str) -> None:
        try:
            st = os.lstat(f)
        except OSError:
            n["unreadable"] += 1
            return
        if not stat.S_ISREG(st.st_mode):
            n["not_regular"] += 1
            return
        try:
            got = _holds_file(f, ns, longest)
        except OSError:
            n["unreadable"] += 1
            return
        if got is None:
            n["too_big"] += 1
            return
        n["read"] += 1
        if got:
            hit.append(f)

    def walk_error(_e) -> None:
        n["unreadable"] += 1

    for p in paths:
        try:
            top = os.lstat(p)
        except OSError:
            n["unreadable"] += 1
            continue
        if stat.S_ISDIR(top.st_mode):
            for d, _, fs in os.walk(p, onerror=walk_error):
                for f in fs:
                    one(os.path.join(d, f))
        else:
            one(p)
    print(f"leak_scan: {n['read']} file(s) read; skipped, not regular files: {n['not_regular']}; over "
          f"{MAX_FILE >> 20} MiB, not read: {n['too_big']}; could not be read: {n['unreadable']}", file=sys.stderr)
    for f in hit:
        print(f"  holds a needle: {f}")
    return len(hit)


def journal(ns) -> int:
    out = subprocess.run(["journalctl", "-b", "-o", "json", "--no-pager"], capture_output=True, timeout=120).stdout
    return sum(1 for line in out.splitlines() if holds(line, ns))


def watch(path: str, out: str, until: str) -> None:
    hits, seen = 0, 0
    while not os.path.exists(until):
        ns = needles(path, strict=False)
        for pid in os.listdir("/proc"):
            if not pid.isdigit():
                continue
            for part in ("cmdline", "environ"):
                try:
                    with open(f"/proc/{pid}/{part}", "rb") as fh:
                        if holds(fh.read(), ns):
                            hits += 1
                except OSError:
                    pass
        seen += 1
        time.sleep(0.02)
    with open(out, "w") as fh:
        fh.write(f"{hits} {seen}\n")


def main() -> int:
    if len(sys.argv) < 3:
        sys.exit(__doc__)
    what = sys.argv[1]
    if what == "watch":
        watch(sys.argv[2], sys.argv[3], sys.argv[4])
        return 0
    ns = needles(sys.argv[2])
    if what == "files":
        print(files(ns, sys.argv[3:]))
    elif what == "journal":
        print(journal(ns))
    else:
        sys.exit(__doc__)
    return 0


if __name__ == "__main__":
    sys.exit(main())
