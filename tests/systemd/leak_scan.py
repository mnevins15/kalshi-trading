#!/usr/bin/env python3
"""Where a made-up phrase went, for the systemd scenarios (CI only; standard library only). The phrases ("needles")
are read from a file the caller wrote with mode 0600; this script prints COUNTS and paths only, never a needle.

    leak_scan.py files NEEDLES PATH...           how many of PATH (files, or folders walked) hold any needle
    leak_scan.py journal NEEDLES                 journal entries of this boot holding any needle (every field)
    leak_scan.py watch NEEDLES OUT UNTIL         until the file UNTIL exists: every process's arguments and
                                                 environment, read every 20 ms (NEEDLES read again each time: the
                                                 caller adds each new phrase); writes "HITS PASSES" to OUT

A needle is one line of NEEDLES; lines shorter than 12 characters are refused (they would match by chance), and
ignored by `watch` (a line being written)."""
from __future__ import annotations

import os
import subprocess
import sys
import time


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


def files(ns, paths) -> int:
    hit = []
    for p in paths:
        walk = [p] if os.path.isfile(p) else [os.path.join(d, f) for d, _, fs in os.walk(p) for f in fs]
        for f in walk:
            try:
                with open(f, "rb") as fh:
                    if holds(fh.read(), ns):
                        hit.append(f)
            except OSError:
                pass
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
