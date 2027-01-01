#!/usr/bin/env python3
"""A person at a terminal, for the systemd scenarios (CI only; standard library only).

Runs one command on a new pseudo-terminal, as its controlling terminal, and keeps ALL that the terminal shows in a
file (mode 0600). It prints none of it. Exits with the command's own status (128 + the signal if one ended it), or
124 if what it waited for never came.

    tty_drive.py --capture FILE [--prompt TEXT] [ACTION] -- COMMAND...
    tty_drive.py --capture FILE --steps STEPS.json -- COMMAND...

ACTION, done once the terminal shows the prompt (default "Approval phrase: "), as a person would:
  --type-from FILE   types the first line of FILE (written by the caller, mode 0600), then Enter
  --type-shown REGEX types back the text the terminal has just shown that matches REGEX (the last one), then Enter
  --ctrl-c / --ctrl-d / --hang-up
With no action it only watches: the command runs on its terminal to the end. A preview's phrase is shown there,
and the capture is the only place this script keeps it.

STEPS.json, for a longer session (an interactive shell, say): a list of steps, each {"wait": TEXT} plus one of
{"type": TEXT} (sent as is; "\\r" is Enter), {"type_from": FILE} (its first line, then Enter) or
{"key": "ctrl-c" | "ctrl-d" | "hang-up"}. What is typed is never an argument of this script, an environment
variable or a line of its output; a phrase comes only from a file."""
from __future__ import annotations

import argparse
import json
import os
import pty
import re
import select
import signal
import sys
import time

KEYS = {"ctrl-c": b"\x03", "ctrl-d": b"\x04"}


def first_line(path: str) -> bytes:
    with open(path, "rb") as fh:
        lines = fh.read().splitlines()
    return lines[0] if lines else b""


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--capture", required=True)
    ap.add_argument("--prompt", default="Approval phrase: ")
    act = ap.add_mutually_exclusive_group()
    act.add_argument("--type-from")
    act.add_argument("--type-shown")
    act.add_argument("--ctrl-c", action="store_true")
    act.add_argument("--ctrl-d", action="store_true")
    act.add_argument("--hang-up", action="store_true")
    act.add_argument("--steps")
    ap.add_argument("--timeout", type=float, default=120.0)
    ap.add_argument("command", nargs=argparse.REMAINDER)
    a = ap.parse_args()
    cmd = a.command[1:] if a.command[:1] == ["--"] else a.command
    if not cmd:
        ap.error("no command")
    if a.steps:
        with open(a.steps) as fh:
            steps = json.load(fh)
    elif a.type_from:
        steps = [{"wait": a.prompt, "type_from": a.type_from}]
    elif a.type_shown:
        steps = [{"wait": a.prompt, "type_shown": a.type_shown}]
    elif a.ctrl_c or a.ctrl_d or a.hang_up:
        steps = [{"wait": a.prompt, "key": "ctrl-c" if a.ctrl_c else "ctrl-d" if a.ctrl_d else "hang-up"}]
    else:
        steps = []
    cap = os.fdopen(os.open(a.capture, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "wb")
    pid, master = pty.fork()
    if pid == 0:                                          # the command, on the terminal's other end
        try:
            os.execvp(cmd[0], cmd)
        finally:
            os._exit(127)
    shown, seen_upto, deadline, status = bytearray(), 0, time.monotonic() + a.timeout, None
    while True:
        if time.monotonic() >= deadline:
            print("tty_drive: timed out (what it waited for never came, or the command never ended)", file=sys.stderr)
            os.kill(pid, signal.SIGTERM)
            status = 124
            break
        r, _, _ = select.select([master], [], [], 0.2)
        if r:
            try:
                b = os.read(master, 4096)
            except OSError:
                b = b""
            if not b:                                    # the terminal's last holder closed it: the command ended
                break
            cap.write(b)
            cap.flush()
            shown.extend(b)
        while steps and steps[0]["wait"].encode() in shown[seen_upto:]:
            step = steps.pop(0)
            seen_upto = shown.index(step["wait"].encode(), seen_upto) + len(step["wait"])
            time.sleep(0.2)                               # as a person would: the prompt is up (and echo off by now)
            if "type" in step:
                os.write(master, step["type"].encode())
            elif "type_from" in step:
                os.write(master, first_line(step["type_from"]) + b"\r")
            elif "type_shown" in step:
                found = re.findall(step["type_shown"].encode(), bytes(shown))
                os.write(master, (found[-1] if found else b"") + b"\r")
            elif step.get("key") == "hang-up":
                os.close(master)
                master = None
                break
            else:
                os.write(master, KEYS[step["key"]])
        if master is None:
            break
        if not r:
            done, st = os.waitpid(pid, os.WNOHANG)
            if done:
                status = st
                break
    if master is not None:
        try:
            while select.select([master], [], [], 0.3)[0]:   # what is left on the terminal
                b = os.read(master, 4096)
                if not b:
                    break
                cap.write(b)
        except OSError:
            pass
        os.close(master)
    cap.close()
    if status == 124:
        try:
            os.waitpid(pid, 0)
        except ChildProcessError:
            pass
        return 124
    if status is None:
        status = os.waitpid(pid, 0)[1]
    if steps:
        print(f"tty_drive: {len(steps)} step(s) never came", file=sys.stderr)
    if os.WIFEXITED(status):
        return os.WEXITSTATUS(status)
    return 128 + os.WTERMSIG(status)


if __name__ == "__main__":
    sys.exit(main())
