#!/usr/bin/env python3
"""A local, fixture-only hc CLI with detached children, parent nesting, and OSC 0/7501 parsing."""

import base64
import binascii
import fcntl
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import time

_OSC0_RE = re.compile(r"\x1b\]0;([^\x07\x1b]*)(?:\x07|\x1b\\)")
_OSC7501_RE = re.compile(r"\x1b\]7501;([^\x07\x1b]*)(?:\x07|\x1b\\)")
_VALID_STATES = frozenset({"idle", "working", "done", "blocked", "error", "clear"})
_VALID_KINDS = frozenset({"permission", "question", "auth"})
_VALID_KEYS = frozenset({"id", "state", "kind", "app", "progress", "title", "msg"})


def reply(data):
    print(json.dumps(data))


def _term_num(path):
    stem = path.stem
    return int(stem[1:]) if stem.startswith("t") and stem[1:].isdigit() else 0


def _sorted_terminals(root, *, reverse=False):
    return sorted(root.glob("t*.json"), key=_term_num, reverse=reverse)


def _terminals(root, *, target=None):
    for path in _sorted_terminals(root, reverse=target is not None):
        try:
            terminal = json.loads(path.read_text())
            if target is not None and target != path.stem and target != terminal["name"]:
                continue
            terminal = _with_status(path, terminal)
        except FileNotFoundError:
            continue
        yield terminal


def _decode_b64_utf8(value):
    try:
        raw = base64.b64decode(value.encode("ascii"), validate=True)
        return raw.decode("utf-8")
    except (UnicodeEncodeError, UnicodeDecodeError, binascii.Error, ValueError):
        return None


def _parse_osc(raw_text):
    title = None
    for match in _OSC0_RE.finditer(raw_text):
        title = match.group(1)

    records = {}
    last_id = None
    for match in _OSC7501_RE.finditer(raw_text):
        payload = match.group(1)
        if not payload or ";" in payload:
            continue
        pairs = payload.split(":")
        parsed = {}
        valid = True
        for item in pairs:
            if "=" not in item:
                valid = False
                break
            key, val = item.split("=", 1)
            if key not in _VALID_KEYS:
                valid = False
                break
            parsed[key] = val
        if not valid:
            continue
        state = parsed.get("state", "")
        if state not in _VALID_STATES:
            continue
        kind = parsed.get("kind")
        if kind is not None:
            if state != "blocked" or kind not in _VALID_KINDS:
                continue
        progress = None
        if "progress" in parsed:
            raw_prog = parsed["progress"]
            if not raw_prog.isdigit():
                continue
            progress = int(raw_prog)
            if progress < 0 or progress > 100:
                continue
        decoded_title = None
        if "title" in parsed:
            decoded_title = _decode_b64_utf8(parsed["title"])
            if decoded_title is None:
                continue
        decoded_msg = None
        if "msg" in parsed:
            decoded_msg = _decode_b64_utf8(parsed["msg"])
            if decoded_msg is None:
                continue

        rec_id = parsed.get("id") or "default"
        if state == "clear":
            records.pop(rec_id, None)
            if last_id == rec_id:
                last_id = next(reversed(records), None)
            continue

        rec = {"id": rec_id, "state": state, "reported": True}
        if kind is not None:
            rec["kind"] = kind
        if parsed.get("app"):
            rec["app"] = parsed["app"]
        if progress is not None:
            rec["progress"] = progress
        if decoded_title is not None:
            rec["title"] = decoded_title
        if decoded_msg is not None:
            rec["msg"] = decoded_msg
        records[rec_id] = rec
        last_id = rec_id

    status = dict(records[last_id]) if last_id and last_id in records else None
    return title, list(records.values()), status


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
        reply({"terminals": [item for item in _terminals(root) if "--all" in args or item["state"] == "live"]})
        return
    if args[0] == "rm":
        with (root / "rm.calls").open("a") as log:
            log.write(args[1] + "\n")
    terminal = next(_terminals(root, target=args[1]), None)
    if terminal is None:
        print('{"error":{"kind":"not_found"}}', file=sys.stderr)
        sys.exit(3)
    if args[0] == "get":
        reply(terminal)
    elif args[0] == "read":
        out_path = root / f"{terminal['address']}.out"
        try:
            if out_path.is_file():
                sys.stdout.write(out_path.read_text(encoding="utf-8", errors="replace"))
        except FileNotFoundError:
            pass
    elif args[0] == "kill" and terminal["state"] == "live":
        os.kill(terminal["pid"], signal.SIGHUP)
        reply({"stopped": True})
    elif args[0] == "send":
        if len(args) < 3:
            sys.exit(2)
        err_kind = os.environ.get("RUNWELD_TEST_HC_SEND_ERROR", "").strip()
        if err_kind:
            print(json.dumps({"error": {"kind": err_kind}}), file=sys.stderr)
            sys.exit(1)
        if terminal["state"] != "live":
            print('{"error":{"kind":"finished"}}', file=sys.stderr)
            sys.exit(1)
        force = "--force" in args[3:]
        status = terminal.get("status") or {}
        if not force:
            if status.get("state") == "blocked":
                print('{"error":{"kind":"blocked"}}', file=sys.stderr)
                sys.exit(1)
            if status.get("state") in ("working", "error"):
                print('{"error":{"kind":"status_mismatch"}}', file=sys.stderr)
                sys.exit(1)
        record = {
            "address": terminal["address"],
            "target": args[1],
            "message": args[2],
            "force": force,
            "json": "--json" in args[3:],
            "args": args,
        }
        with (root / "send.calls").open("a", encoding="utf-8") as log:
            log.write(json.dumps(record, ensure_ascii=False) + "\n")
        reply({"sent": True, "address": terminal["address"], "force": force})
    elif args[0] == "rm" and terminal["state"] == "finished":
        path = root / f"{terminal['address']}.json"
        path.unlink(missing_ok=True)
        path.with_suffix(".exit").unlink(missing_ok=True)
        path.with_suffix(".out").unlink(missing_ok=True)
        reply({"removed": True})
    else:
        sys.exit(2)


def _with_status(path, terminal):
    try:
        result = path.with_suffix(".exit").read_text()
    except FileNotFoundError:
        # Removal unlinks metadata before the exit marker.
        path.stat()
    else:
        terminal["state"] = "finished"
        terminal["exit_code"] = int(result)
    out_path = path.with_suffix(".out")
    if out_path.is_file():
        try:
            raw_out = out_path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            raw_out = ""
        title, records, status = _parse_osc(raw_out)
        if title is not None:
            terminal["title"] = title
        if records:
            terminal["records"] = records
        if status is not None:
            terminal["status"] = status
    return terminal


def run(args, root, lock):
    def option(name):
        return args[args.index(name) + 1]

    if "--" not in args:
        sys.exit(2)
    sep = args.index("--")
    flag_args = args[:sep]
    argv = args[sep + 1:]

    try:
        name = option("--name")
        cwd = option("--cwd")
    except (ValueError, IndexError):
        sys.exit(2)

    has_no_parent = "--no-parent" in flag_args
    has_parent = "--parent" in flag_args
    if (
        not re.fullmatch(r"[a-z0-9_-]{1,32}", name)
        or "--json" not in flag_args
        or "--bg" not in flag_args
        or has_no_parent == has_parent
    ):
        sys.exit(2)

    terminals = list(_terminals(root))
    parent_addr = None
    if has_parent:
        try:
            raw_parent = flag_args[flag_args.index("--parent") + 1]
        except IndexError:
            sys.exit(2)
        parent_term = next(
            (item for item in reversed(terminals) if raw_parent in (item["address"], item["name"])),
            None,
        )
        if parent_term is None:
            sys.exit(2)
        parent_addr = parent_term["address"]

    if any(item["name"] == name and item["state"] == "live" for item in terminals):
        sys.exit(1)
    if os.environ.get("RUNWELD_TEST_HC_DROP_START"):
        sys.exit(1)
    counter = root / "next-address"
    number = int(counter.read_text()) if counter.exists() else 1
    counter.write_text(str(number + 1))
    address = f"t{number}"
    path = root / f"{address}.json"
    out_path = root / f"{address}.out"
    labels = dict(flag_args[i + 1].split("=", 1) for i, arg in enumerate(flag_args) if arg == "--label")
    terminal = {
        "name": name, "address": address, "labels": labels, "state": "live",
        "created_ms": int(time.time() * 1000), "cwd": cwd, "argv": argv,
    }
    if parent_addr is not None:
        terminal["parent"] = parent_addr
    if os.fork() == 0:
        lock.close()
        os.setsid()
        devnull = os.open(os.devnull, os.O_RDWR)
        out_fd = os.open(out_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        os.dup2(devnull, 0)
        os.dup2(out_fd, 1)
        os.dup2(devnull, 2)
        os.close(devnull)
        os.close(out_fd)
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
