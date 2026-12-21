"""Reads a pytest JUnit XML report and fails when a test that must run did not run. Standard library only: it also
runs under the server's own /usr/bin/python3.

    python tests/required/check.py REPORT.xml [--require LIST [--within PATH]] [--no-skips]
                                              [--skips-listed-in LIST --reason TEXT]
    python tests/required/check.py --files LIST

--require LIST        every test named in LIST (one pytest node id a line; `#` starts a comment) must be in the report
                      and must have passed: absent, skipped, failed or errored each fail the check. With --within PATH,
                      only the tests of LIST whose node id starts with PATH.
--no-skips            no test in the report may be skipped, whatever the reason.
--skips-listed-in LIST --reason TEXT
                      every test the report shows skipped with TEXT in its reason must be named in LIST. The minimal job
                      runs this, so that a new test that skips there for want of `cryptography` cannot be left out of
                      the list the signing job requires.
--files LIST          print the test files LIST names, one per line (what the signing job runs).

It prints the counts and every skip reason, and exits 0 only when every rule holds."""
from __future__ import annotations

import argparse
import collections
import os
import sys
import xml.etree.ElementTree as ET


def read_list(path: str) -> list[str]:
    out = []
    with open(path, encoding="utf-8") as fh:
        for line in fh:
            line = line.split("#", 1)[0].strip()
            if line:
                out.append(line)
    if len(out) != len(set(out)):
        raise SystemExit(f"{path}: a test is named twice")
    return out


def node_id(classname: str, name: str) -> str:
    """`tests.test_x` + `test_y[a]` -> `tests/test_x.py::test_y[a]` (a class in the file adds `::Class`)."""
    parts = classname.split(".")
    for i in range(len(parts), 0, -1):
        path = "/".join(parts[:i]) + ".py"
        if os.path.exists(path):
            return "::".join([path, *parts[i:], name])
    return "::".join(["/".join(parts) + ".py", name])


def read_report(path: str) -> dict[str, tuple[str, str]]:
    """node id -> (outcome, reason): passed, skipped, failed or error."""
    out = {}
    for case in ET.parse(path).getroot().iter("testcase"):
        nid = node_id(case.get("classname", ""), case.get("name", ""))
        outcome, reason = "passed", ""
        for tag in ("error", "failure", "skipped"):
            el = case.find(tag)
            if el is not None:
                outcome = {"error": "error", "failure": "failed", "skipped": "skipped"}[tag]
                reason = (el.get("message") or "").strip()
                break
        if nid in out and out[nid][0] != "passed":     # a teardown error is a second entry: keep the worse one
            continue
        out[nid] = (outcome, reason)
    return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    ap.add_argument("report", nargs="?")
    ap.add_argument("--require")
    ap.add_argument("--within", default="")
    ap.add_argument("--no-skips", action="store_true")
    ap.add_argument("--skips-listed-in")
    ap.add_argument("--reason")
    ap.add_argument("--files")
    a = ap.parse_args(argv)
    if a.files:
        for f in sorted({n.split("::", 1)[0] for n in read_list(a.files)}):
            print(f)
        return 0
    if not a.report or bool(a.skips_listed_in) != bool(a.reason):
        ap.error("a report is needed, and --skips-listed-in goes with --reason")
    if not os.path.isfile(a.report):
        print(f"FAIL the report {a.report} does not exist (did pytest run?)")
        return 1
    results = read_report(a.report)
    counts = collections.Counter(o for o, _ in results.values())
    print(f"{a.report}: {len(results)} tests: " + ", ".join(f"{counts[k]} {k}" for k in ("passed", "skipped", "failed", "error")))
    reasons = collections.Counter(r for o, r in results.values() if o == "skipped")
    for reason, n in sorted(reasons.items()):
        print(f"  skipped {n}: {reason}")
    problems = []
    if not results:
        problems.append("the report holds no test at all")
    if a.require:
        wanted = [n for n in read_list(a.require) if n.startswith(a.within)]
        if not wanted:
            problems.append(f"{a.require} names no test{' within ' + a.within if a.within else ''}")
        for n in wanted:
            outcome, reason = results.get(n, ("absent", ""))
            if outcome != "passed":
                problems.append(f"required, {outcome}{': ' + reason if reason else ''}: {n}")
        print(f"required: {len(wanted)} from {a.require}{' within ' + a.within if a.within else ''}, "
              f"{sum(results.get(n, ('absent',))[0] == 'passed' for n in wanted)} passed")
    if a.no_skips:
        problems += [f"skipped ({r}): {n}" for n, (o, r) in sorted(results.items()) if o == "skipped"]
    if a.skips_listed_in:
        listed = set(read_list(a.skips_listed_in))
        unlisted = [n for n, (o, r) in sorted(results.items()) if o == "skipped" and a.reason in r and n not in listed]
        problems += [f"skipped for want of {a.reason!r} but not in {a.skips_listed_in}: {n}" for n in unlisted]
        print(f"skipped for want of {a.reason!r}: "
              f"{sum(o == 'skipped' and a.reason in r for o, r in results.values())}, all listed: {not unlisted}")
    for p in problems:
        print("FAIL " + p)
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
