"""Herdr (`herdr` from herdr.dev & `hc` herdr-core) detached launcher + native process fallback.

Supports BOTH:
1. **Herdr (`herdr`, https://herdr.dev)** — creates a background tab (`herdr tab create --no-focus`)
   in the active/matching workspace and executes `<task>/logs/herdr-run.sh` inside the server-owned
   pane (`herdr pane run <pane_id> ...`), running completely outside any caller AI sandbox.
   Also supports native `herdr notification show` when a run pauses for human input.
2. **Herdr-core (`hc`)** — Hivemill-compatible `hc run --bg --no-parent` with `herdr.space` /
   `herdr.tab` labels when `RUNWELD_HC_BIN` is configured or `hc` is installed instead of `herdr`.
3. **Native detached process fallback (`--via process`)** — `start_new_session=True` when neither
   Herdr server is running (e.g. CI or headless machines).
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import shlex
import shutil
import socket
import subprocess
import time
from typing import Any

from runweld.errors import RunweldError
from runweld.factory.models import TaskRef
from runweld.guides.loader import package_repo_root
from runweld.state import db
from runweld.state.store import load_state, task_worktree_path

HERDR_SPACE = "runweld"
_SAFE_NAME_RE = re.compile(r"[^a-z0-9-]+")
_HERDR_PANE_RE = re.compile(r"^w\d+:p[A-Za-z0-9_-]+$")


def find_herdr(herdr_bin: str | None = None) -> str | None:
    """Locate the `herdr` (https://herdr.dev) CLI binary."""
    explicit = (herdr_bin or os.environ.get("RUNWELD_HERDR_BIN") or "").strip()
    if explicit:
        p = Path(explicit).expanduser()
        if p.is_file() and os.access(p, os.X_OK):
            return str(p)
        found = shutil.which(explicit)
        return found if found else None
    found = shutil.which("herdr")
    if found:
        return found
    for cand in (
        Path("/opt/homebrew/bin/herdr"),
        Path("/usr/local/bin/herdr"),
        Path.home() / ".local" / "bin" / "herdr",
        Path.home() / ".cargo" / "bin" / "herdr",
    ):
        if cand.is_file() and os.access(cand, os.X_OK):
            return str(cand)
    return None


def find_hc(hc_bin: str | None = None) -> str | None:
    """Locate the `hc` (`herdr-core`) CLI binary."""
    explicit = (hc_bin or os.environ.get("RUNWELD_HC_BIN") or "").strip()
    if explicit:
        p = Path(explicit).expanduser()
        if p.is_file() and os.access(p, os.X_OK):
            return str(p)
        found = shutil.which(explicit)
        if found:
            return found
        return None
    found = shutil.which("hc")
    if found:
        return found
    local_hc = Path.home() / ".local" / "bin" / "hc"
    if local_hc.is_file() and os.access(local_hc, os.X_OK):
        return str(local_hc)
    return None


def _run_bin(binary: str, args: list[str], *, timeout: float = 5.0) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(
            [binary, *args],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return subprocess.CompletedProcess([binary, *args], returncode=127, stdout="", stderr=str(exc))


def _probe_herdr_cli(path: str) -> dict[str, Any]:
    proc = _run_bin(path, ["status"], timeout=3.0)
    out = (proc.stdout or "").strip()
    err = (proc.stderr or "").strip()
    in_server = False
    server_running = False
    version = ""
    sock = ""
    for raw_line in out.splitlines():
        stripped = raw_line.strip()
        if not stripped:
            continue
        if not raw_line.startswith(" ") and stripped.endswith(":"):
            in_server = stripped.lower() == "server:"
            continue
        if in_server and ":" in stripped:
            k, v = stripped.split(":", 1)
            kl = k.strip().lower()
            val = v.strip()
            if kl == "status":
                server_running = val.lower() == "running"
            elif kl == "version":
                version = val
            elif kl == "socket":
                sock = val
    if proc.returncode != 0:
        server_running = False
    core = f"herdr {version}".strip() if version else "herdr"
    return {
        "available": True,
        "backend": "herdr",
        "path": path,
        "server_running": server_running,
        "version": version or None,
        "socket": sock or None,
        "core": core,
        "error": "" if server_running else (err or out or "herdr server is not running"),
    }


def _probe_hc_cli(path: str) -> dict[str, Any]:
    proc = _run_bin(path, ["server", "status"], timeout=3.0)
    out = (proc.stdout or "").strip()
    err = (proc.stderr or "").strip()
    running = proc.returncode == 0
    core = ""
    if running:
        for line in out.splitlines():
            low = line.lower()
            if "name:" in low or "machine:" in low or "core:" in low:
                core = line.split(":", 1)[1].strip().split()[0] if line.split(":", 1)[1].strip() else ""
                if core:
                    break
    return {
        "available": True,
        "backend": "hc",
        "path": path,
        "server_running": running,
        "version": None,
        "socket": None,
        "core": core,
        "error": "" if running else (err or out or "hc server is not running"),
    }


def hc_status(hc_bin: str | None = None, *, herdr_bin: str | None = None) -> dict[str, Any]:
    """Probe Herdr availability (`herdr` from herdr.dev or `hc` herdr-core)."""
    explicit_hc = (hc_bin or os.environ.get("RUNWELD_HC_BIN") or "").strip()
    if explicit_hc:
        path = find_hc(explicit_hc)
        if not path:
            return {
                "available": False,
                "backend": "hc",
                "path": None,
                "server_running": False,
                "core": "",
                "error": f"hc binary not found: {explicit_hc}",
            }
        return _probe_hc_cli(path)

    herdr_path = find_herdr(herdr_bin)
    if herdr_path:
        info = _probe_herdr_cli(herdr_path)
        if info["server_running"]:
            return info
        # Fall back to hc only if hc server is actually running
        hc_path = find_hc(None)
        if hc_path:
            hc_info = _probe_hc_cli(hc_path)
            if hc_info["server_running"]:
                return hc_info
        return info

    hc_path = find_hc(None)
    if hc_path:
        return _probe_hc_cli(hc_path)

    return {
        "available": False,
        "backend": None,
        "path": None,
        "server_running": False,
        "core": "",
        "error": "herdr (or hc) not found on PATH",
    }


def herdr_terminal_name(task_ref: TaskRef) -> str:
    raw = f"runweld-{task_ref.project.slug}-{task_ref.task_id}".lower()
    clean = _SAFE_NAME_RE.sub("-", raw).strip("-")
    return clean[:60] or "runweld-task"


def herdr_labels(
    task_ref: TaskRef,
    terminal_name: str,
    *,
    space: str = HERDR_SPACE,
    machine: str = "",
) -> list[str]:
    host = (machine or socket.gethostname().split(".")[0] or "local").strip()
    title = f"{task_ref.project.slug}/{task_ref.task_id}"
    return [
        "--label",
        f"herdr.space={space}",
        "--label",
        f"herdr.tab=tab-{terminal_name}",
        "--label",
        f"where={host} · {space} / {title}",
    ]


def is_herdr_pane_id(identifier: str | None) -> bool:
    return bool(identifier and _HERDR_PANE_RE.match(str(identifier).strip()))


def hc_terminal_alive(hc_bin: str, terminal_name: str) -> bool:
    if is_herdr_pane_id(terminal_name):
        hbin = find_herdr()
        if not hbin:
            return False
        proc = _run_bin(hbin, ["pane", "get", terminal_name], timeout=3.0)
        return proc.returncode == 0
    proc = _run_bin(hc_bin, ["get", terminal_name], timeout=3.0)
    if proc.returncode == 0:
        low = (proc.stdout or "").lower()
        if any(tok in low for tok in ("exited", "dead", "stopped", "finished")):
            return False
        return True
    ls_proc = _run_bin(hc_bin, ["ls"], timeout=3.0)
    if ls_proc.returncode == 0:
        for line in (ls_proc.stdout or "").splitlines():
            cols = line.split()
            if cols and terminal_name in cols:
                return True
    return False


def hc_stop_terminal(terminal_name: str, *, hc_bin: str | None = None, herdr_bin: str | None = None) -> bool:
    """Stop/close a live Herdr pane (`herdr pane close`) or `hc` terminal (`hc kill`)."""
    if not terminal_name:
        return False
    if is_herdr_pane_id(terminal_name):
        hpath = find_herdr(herdr_bin)
        if not hpath:
            return False
        get_proc = _run_bin(hpath, ["pane", "get", terminal_name], timeout=3.0)
        if get_proc.returncode != 0:
            return False
        close_proc = _run_bin(hpath, ["pane", "close", terminal_name], timeout=5.0)
        return close_proc.returncode == 0

    path = find_hc(hc_bin)
    if not path:
        return False
    if not hc_terminal_alive(path, terminal_name):
        return False
    proc = _run_bin(path, ["kill", terminal_name], timeout=5.0)
    return proc.returncode == 0


def notify_herdr(title: str, body: str, *, sound: str = "request") -> bool:
    """Best-effort native Herdr notification when a detached run pauses or completes inside Herdr."""
    if not (os.environ.get("RUNWELD_HERDR_TERMINAL") or os.environ.get("HERDR_PANE_ID")):
        return False
    hpath = find_herdr()
    if not hpath:
        return False
    snd = sound if sound in ("none", "done", "request") else "none"
    proc = _run_bin(
        hpath,
        ["notification", "show", title[:120], "--body", body[:240], "--sound", snd],
        timeout=3.0,
    )
    return proc.returncode == 0


def _pick_herdr_workspace(herdr_path: str, task_ref: TaskRef) -> str | None:
    caller_ws = (os.environ.get("HERDR_WORKSPACE_ID") or "").strip()
    if caller_ws:
        return caller_ws
    proc = _run_bin(herdr_path, ["workspace", "list"], timeout=3.0)
    if proc.returncode != 0:
        return None
    try:
        data = json.loads(proc.stdout)
    except (ValueError, TypeError):
        return None
    workspaces = ((data.get("result") or {}).get("workspaces") or []) if isinstance(data, dict) else []
    if not isinstance(workspaces, list) or not workspaces:
        return None
    slug_low = task_ref.project.slug.lower()
    for ws in workspaces:
        if isinstance(ws, dict) and str(ws.get("label") or "").strip().lower() == slug_low and ws.get("workspace_id"):
            return str(ws["workspace_id"])
    for ws in workspaces:
        if isinstance(ws, dict) and ws.get("focused") and ws.get("workspace_id"):
            return str(ws["workspace_id"])
    first = workspaces[0]
    return str(first["workspace_id"]) if isinstance(first, dict) and first.get("workspace_id") else None


def _build_run_cmd(
    task_ref: TaskRef,
    *,
    max_parallel: int = 3,
    runner_bins: dict[str, str] | None = None,
    grant_round: bool = False,
) -> list[str]:
    bin_runweld = str((package_repo_root() / "bin" / "runweld").resolve())
    cmd = [
        bin_runweld,
        "run",
        task_ref.task_id,
        "-p",
        task_ref.project.key,
        "--max-parallel",
        str(max(1, int(max_parallel))),
    ]
    for name, path in sorted((runner_bins or {}).items()):
        cmd.extend(["--runner-bin", f"{name}={path}"])
    if grant_round:
        cmd.append("--grant-round")
    return cmd


def _write_herdr_spawn_script(
    script_path: Path,
    cmd: list[str],
    *,
    terminal_name: str,
    log_path: Path,
    use_pane_env: bool = False,
) -> Path:
    script_path.parent.mkdir(parents=True, exist_ok=True)
    if use_pane_env:
        env_lines = [
            f'export RUNWELD_HERDR_TERMINAL="${{HERDR_PANE_ID:-{terminal_name}}}"',
        ]
    else:
        env_lines = [
            f"export RUNWELD_HERDR_TERMINAL={shlex.quote(terminal_name)}",
        ]
    for key in ("RUNWELD_STATE_DIR", "RUNWELD_FACTORIES_DIR", "GIT_CONFIG_GLOBAL", "GIT_CONFIG_SYSTEM"):
        val = os.environ.get(key)
        if val:
            env_lines.append(f"export {key}={shlex.quote(val)}")
    quoted_cmd = " ".join(shlex.quote(arg) for arg in cmd)
    body = (
        "#!/bin/sh\n"
        + "\n".join(env_lines)
        + "\n"
        + f"exec {quoted_cmd}\n"
    )
    script_path.write_text(body, encoding="utf-8")
    os.chmod(script_path, 0o700)
    return script_path


def launch_detached_run(
    task_ref: TaskRef,
    *,
    via: str = "auto",
    max_parallel: int = 3,
    runner_bins: dict[str, str] | None = None,
    grant_round: bool = False,
    wait_seconds: float = 3.0,
    hc_bin: str | None = None,
    herdr_bin: str | None = None,
) -> dict[str, Any]:
    """Launch `runweld run` detached via Herdr (`herdr` / `hc`) or native `start_new_session=True`."""
    st = load_state(task_ref)
    if st["status"] != "active":
        return {
            "ok": False,
            "detached": False,
            "outcome": st["status"],
            "task_uid": task_ref.full_id,
            "task_id": task_ref.task_id,
            "stage": st["stage"],
            "status": st["status"],
            "error": f"task `{task_ref.task_id}` is `{st['status']}`",
        }

    tree = task_worktree_path(task_ref, st)
    cwd = tree if tree.is_dir() else task_ref.project.checkout
    existing = db.has_live_task_process(task_ref.pk, worktree_path=str(tree))
    if existing is not None:
        return {
            "ok": False,
            "detached": False,
            "outcome": "already_running",
            "task_uid": task_ref.full_id,
            "task_id": task_ref.task_id,
            "stage": st["stage"],
            "status": st["status"],
            "holder": existing,
            "error": f"task `{task_ref.task_id}` is already running (pid {existing.get('owner_pid')})",
        }

    mode = (via or "auto").strip().lower()
    if mode not in ("auto", "herdr", "process"):
        raise RunweldError("bad-via", f"invalid --via mode {via!r} (expected auto|herdr|process)")

    h_info = hc_status(hc_bin, herdr_bin=herdr_bin) if mode in ("auto", "herdr") else {"available": False, "server_running": False, "backend": None}
    if mode == "herdr":
        if not h_info["available"] or not h_info["server_running"]:
            raise RunweldError(
                "herdr-unavailable",
                f"Herdr is not ready: {h_info.get('error') or 'unavailable'}",
                "install Herdr from https://herdr.dev and start `herdr`, or pass `--via process`",
            )
        chosen = "herdr"
    elif mode == "auto":
        chosen = "herdr" if (h_info["available"] and h_info["server_running"]) else "process"
    else:
        chosen = "process"

    logs_dir = task_ref.task_dir / "logs"
    logs_dir.mkdir(parents=True, exist_ok=True)
    log_path = logs_dir / "run.log"
    cmd = _build_run_cmd(
        task_ref,
        max_parallel=max_parallel,
        runner_bins=runner_bins,
        grant_round=grant_round,
    )

    before_attempts = len(db.list_attempts(task_ref.pk))
    terminal_name = ""
    herdr_tab: str | None = None
    backend = h_info.get("backend") if chosen == "herdr" else "process"
    child_proc: subprocess.Popen[bytes] | None = None

    if chosen == "herdr" and backend == "herdr":
        hpath = str(h_info["path"])
        label = f"rw:{task_ref.project.slug}/{task_ref.task_id}"[:48]
        ws_id = _pick_herdr_workspace(hpath, task_ref)
        create_args = ["tab", "create", "--cwd", str(cwd), "--label", label, "--no-focus"]
        if ws_id:
            create_args.extend(["--workspace", ws_id])
        create_proc = _run_bin(hpath, create_args, timeout=10.0)
        if create_proc.returncode != 0:
            detail = (create_proc.stderr or create_proc.stdout).strip() or f"herdr tab create exited {create_proc.returncode}"
            raise RunweldError("herdr-launch-failed", f"failed to create Herdr tab for `{task_ref.task_id}`: {detail}")
        try:
            created = json.loads(create_proc.stdout)
        except (ValueError, TypeError) as exc:
            raise RunweldError("herdr-launch-failed", f"invalid JSON from `herdr tab create`: {exc}") from None
        result = created.get("result") if isinstance(created, dict) else {}
        pane_id = str(((result or {}).get("root_pane") or {}).get("pane_id") or "").strip()
        herdr_tab = str(((result or {}).get("tab") or {}).get("tab_id") or "").strip() or None
        if not pane_id:
            raise RunweldError("herdr-launch-failed", f"`herdr tab create` did not return a pane_id: {create_proc.stdout[:200]}")
        terminal_name = pane_id
        script_path = _write_herdr_spawn_script(
            logs_dir / "herdr-run.sh",
            cmd,
            terminal_name=pane_id,
            log_path=log_path,
            use_pane_env=True,
        )
        run_proc = _run_bin(hpath, ["pane", "run", pane_id, f"exec {shlex.quote(str(script_path))}"], timeout=10.0)
        if run_proc.returncode != 0:
            detail = (run_proc.stderr or run_proc.stdout).strip() or f"herdr pane run exited {run_proc.returncode}"
            raise RunweldError("herdr-launch-failed", f"failed to run task in Herdr pane `{pane_id}`: {detail}")
    elif chosen == "herdr":
        hc_path = str(h_info["path"])
        terminal_name = herdr_terminal_name(task_ref)
        script_path = _write_herdr_spawn_script(
            logs_dir / "herdr-run.sh",
            cmd,
            terminal_name=terminal_name,
            log_path=log_path,
        )
        core = str(h_info.get("core") or "").strip()
        run_args = [
            "run",
            "--bg",
            "--no-parent",
            "--name",
            terminal_name,
            "--cwd",
            str(cwd),
            *herdr_labels(task_ref, terminal_name, machine=core),
        ]
        if core:
            run_args.extend(["--on", core])
        run_args.extend(["--", str(script_path)])
        proc = _run_bin(hc_path, run_args, timeout=10.0)
        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout).strip() or f"hc run exited {proc.returncode}"
            raise RunweldError("herdr-launch-failed", f"failed to launch Herdr terminal `{terminal_name}`: {detail}")
    else:
        with log_path.open("ab") as log_handle:
            child_proc = subprocess.Popen(
                cmd,
                cwd=str(cwd),
                stdin=subprocess.DEVNULL,
                stdout=log_handle,
                stderr=subprocess.STDOUT,
                start_new_session=True,
                close_fds=True,
            )

    # Short handshake: wait until the child acquires its SQLite lease, finishes cleanly, or fails fast.
    deadline = time.monotonic() + max(0.2, wait_seconds)
    while time.monotonic() < deadline:
        lease = db.get_task_lease(task_ref.pk)
        if lease is not None and db.attempt_process_alive(lease):
            return {
                "ok": True,
                "detached": True,
                "outcome": "started",
                "via": chosen,
                "backend": backend,
                "pid": lease["owner_pid"],
                "herdr_terminal": lease.get("herdr_terminal") or terminal_name or None,
                "herdr_tab": herdr_tab,
                "log_path": str(log_path),
                "task_uid": task_ref.full_id,
                "task_id": task_ref.task_id,
                "stage": load_state(task_ref)["stage"],
                "status": load_state(task_ref)["status"],
            }
        if child_proc is not None and child_proc.poll() is not None:
            rc = int(child_proc.returncode)
            st_after = load_state(task_ref)
            if rc == 0:
                return {
                    "ok": True,
                    "detached": True,
                    "outcome": "finished_immediately",
                    "via": chosen,
                    "backend": backend,
                    "pid": child_proc.pid,
                    "herdr_terminal": None,
                    "herdr_tab": None,
                    "log_path": str(log_path),
                    "task_uid": task_ref.full_id,
                    "task_id": task_ref.task_id,
                    "stage": st_after["stage"],
                    "status": st_after["status"],
                }
            tail = ""
            try:
                lines = log_path.read_text(encoding="utf-8", errors="replace").strip().splitlines()
                tail = lines[-1] if lines else ""
            except OSError:
                pass
            raise RunweldError(
                "detach-start-failed",
                f"detached run exited with code {rc}" + (f": {tail}" if tail else ""),
                f"inspect {log_path}",
            )
        if chosen == "herdr" and len(db.list_attempts(task_ref.pk)) > before_attempts:
            st_after = load_state(task_ref)
            return {
                "ok": True,
                "detached": True,
                "outcome": "started",
                "via": chosen,
                "backend": backend,
                "pid": None,
                "herdr_terminal": terminal_name,
                "herdr_tab": herdr_tab,
                "log_path": str(log_path),
                "task_uid": task_ref.full_id,
                "task_id": task_ref.task_id,
                "stage": st_after["stage"],
                "status": st_after["status"],
            }
        time.sleep(0.05)

    st_after = load_state(task_ref)
    return {
        "ok": True,
        "detached": True,
        "outcome": "started",
        "via": chosen,
        "backend": backend,
        "pid": child_proc.pid if child_proc is not None else None,
        "herdr_terminal": terminal_name or None,
        "herdr_tab": herdr_tab,
        "log_path": str(log_path),
        "task_uid": task_ref.full_id,
        "task_id": task_ref.task_id,
        "stage": st_after["stage"],
        "status": st_after["status"],
    }
