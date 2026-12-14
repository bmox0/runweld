#!/usr/bin/env python3
"""A local, fixture-only hc CLI with detached children and terminal metadata."""

import fcntl
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import time


def reply(data):
    print(json.dumps(data))


def main():
    args = sys.argv[1:]
    if args == ["--version"]:
        print("hc 0.1.23")
        return
    if os.environ.get("RUNWELD_TEST_HC_OFFLINE"):
        sys.exit(1)
    if args[:2] == ["server", "status"]:
        core_id = os.environ.get("RUNWELD_TEST_HC_CORE_ID", "fixture")
        reply({"core": {"id": core_id, "name": "test-local"}, "version": "0.1.23"})
        return
    root = Path(os.environ["RUNWELD_STATE_DIR"]) / "fake-hc"
    root.mkdir(parents=True, exist_ok=True)
    if args[0] == "run":
        with (root / "launch.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            run(args, root, lock)
        return
    if args[0] == "ls":
        items = [get(path) for path in sorted(root.glob("t*.json"))]
        reply({"terminals": [item for item in items if "--all" in args or item["state"] == "live"]})
        return
    if args[0] == "rm":
        with (root / "rm.calls").open("a") as log:
            log.write(args[1] + "\n")
    terminal = next((get(path) for path in sorted(root.glob("t*.json"), reverse=True)
                     if args[1] in (path.stem, json.loads(path.read_text())["name"])), None)
    if terminal is None:
        print('{"error":{"kind":"not_found"}}', file=sys.stderr)
        sys.exit(3)
    if args[0] == "get":
        reply(terminal)
    elif args[0] == "kill" and terminal["state"] == "live":
        os.kill(terminal["pid"], signal.SIGHUP)
        reply({"stopped": True})
    elif args[0] == "rm" and terminal["state"] == "finished":
        path = root / f"{terminal['address']}.json"
        path.unlink()
        path.with_suffix(".exit").unlink()
        reply({"removed": True})
    else:
        sys.exit(2)


def get(path):
    terminal = json.loads(path.read_text())
    result = path.with_suffix(".exit")
    if result.exists():
        terminal["state"] = "finished"
        terminal["exit_code"] = int(result.read_text())
    return terminal


def run(args, root, lock):
    def option(name):
        return args[args.index(name) + 1]

    name = option("--name")
    if not re.fullmatch(r"[a-z0-9_-]{1,32}", name) or any(
        flag not in args for flag in ("--json", "--bg", "--no-parent")
    ):
        sys.exit(2)
    terminals = [get(path) for path in root.glob("t*.json")]
    if any(item["name"] == name and item["state"] == "live" for item in terminals):
        sys.exit(1)
    if os.environ.get("RUNWELD_TEST_HC_DROP_START"):
        sys.exit(1)
    counter = root / "next-address"
    number = int(counter.read_text()) if counter.exists() else 1
    counter.write_text(str(number + 1))
    address = f"t{number}"
    path = root / f"{address}.json"
    labels = dict(args[i + 1].split("=", 1) for i, arg in enumerate(args) if arg == "--label")
    terminal = {
        "name": name, "address": address, "labels": labels, "state": "live",
        "cwd": option("--cwd"), "argv": args[args.index("--") + 1:],
    }
    if os.fork() == 0:
        lock.close()
        os.setsid()
        fd = os.open(os.devnull, os.O_RDWR)
        for dest in (0, 1, 2):
            os.dup2(fd, dest)
        os.close(fd)
        env = {"PATH": os.defpath, "HC_TERMINAL_ID": address}
        proc = subprocess.Popen(terminal["argv"], cwd=terminal["cwd"], env=env)
        terminal["pid"] = proc.pid
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(terminal))
        tmp.replace(path)
        code = proc.wait()
        time.sleep(float(os.environ.get("RUNWELD_TEST_HC_EXIT_DELAY", "0")))
        tmp.write_text(str(code))
        tmp.replace(path.with_suffix(".exit"))
        os._exit(0)
    for _ in range(100):
        if path.exists():
            if os.environ.get("RUNWELD_TEST_HC_DROP_ACK"):
                sys.exit(1)
            reply({"address": address, "name": name, "state": "live"})
            return
        time.sleep(0.02)
    sys.exit(1)


if __name__ == "__main__":
    main()
