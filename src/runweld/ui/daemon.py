"""Global loopback UI daemon lifecycle (`start`, `stop`, `status`, `daemon.json`)."""

from __future__ import annotations

import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import time
from typing import Any
import urllib.error
import urllib.request

from runweld import __version__
from runweld.errors import RunweldError
from runweld.factory.models import DEFAULT_UI_PORT, daemon_log_path, daemon_meta_path
from runweld.state.schema import utc_now
from runweld.state.store import atomic_write_json


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def _health_ok(port: int, *, timeout: float = 0.5) -> bool:
    url = f"http://127.0.0.1:{port}/healthz"
    req = urllib.request.Request(url, headers={"Host": f"127.0.0.1:{port}"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            if resp.status != 200:
                return False
            data = json.loads(resp.read().decode("utf-8"))
            return bool(data.get("ok"))
    except (OSError, urllib.error.URLError, ValueError):
        return False


def read_daemon_meta() -> dict[str, Any] | None:
    path = daemon_meta_path()
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return data if isinstance(data, dict) else None


def write_daemon_meta(port: int, *, pid: int | None = None) -> dict[str, Any]:
    meta = {
        "pid": pid if pid is not None else os.getpid(),
        "host": "127.0.0.1",
        "port": int(port),
        "url": f"http://127.0.0.1:{int(port)}",
        "version": __version__,
        "started_at": utc_now(),
    }
    atomic_write_json(daemon_meta_path(), meta)
    return meta


def clear_daemon_meta(*, expected_pid: int | None = None) -> None:
    path = daemon_meta_path()
    if not path.exists():
        return
    if expected_pid is not None:
        cur = read_daemon_meta()
        if cur and cur.get("pid") != expected_pid:
            return
    try:
        path.unlink(missing_ok=True)
    except OSError:
        pass


def daemon_status() -> dict[str, Any]:
    meta = read_daemon_meta()
    log_path = str(daemon_log_path())
    if not meta:
        return {"running": False, "pid": None, "port": None, "url": None, "log_path": log_path}
    pid = int(meta.get("pid") or 0)
    port = int(meta.get("port") or 0)
    if pid > 0 and _pid_alive(pid) and port > 0:
        healthy = _health_ok(port)
        return {
            "running": True,
            "healthy": healthy,
            "pid": pid,
            "host": meta.get("host", "127.0.0.1"),
            "port": port,
            "url": f"http://127.0.0.1:{port}",
            "version": meta.get("version"),
            "started_at": meta.get("started_at"),
            "log_path": log_path,
        }
    clear_daemon_meta(expected_pid=pid or None)
    return {"running": False, "pid": None, "port": None, "url": None, "log_path": log_path}


def _daemon_pythonpath() -> str:
    pkg_parent = str(Path(__file__).resolve().parents[2])
    existing = os.environ.get("PYTHONPATH", "")
    parts = [p for p in [pkg_parent, *existing.split(os.pathsep)] if p]
    return os.pathsep.join(dict.fromkeys(parts))


def start_daemon(*, port: int | None = None, wait_seconds: float = 5.0) -> dict[str, Any]:
    status = daemon_status()
    if status["running"]:
        if port is not None and port != 0 and status["port"] != port:
            raise RunweldError(
                "daemon-running-other-port",
                f"Runweld UI daemon is already running on port {status['port']} (pid {status['pid']})",
                "run `runweld ui stop` first or omit `--port` to reuse the running daemon",
            )
        return {**status, "already_running": True}

    target_port = DEFAULT_UI_PORT if port is None else int(port)
    if not (0 <= target_port <= 65535):
        raise RunweldError(
            "bad-port",
            f"invalid port {target_port} (expected 0..65535)",
            "pass a port between 0 and 65535",
        )

    log_file = daemon_log_path()
    log_file.parent.mkdir(parents=True, exist_ok=True)
    env = {**os.environ, "PYTHONPATH": _daemon_pythonpath()}
    cmd = [sys.executable, "-B", "-m", "runweld.cli.main", "ui", "serve", "--port", str(target_port)]

    with log_file.open("ab") as log_handle:
        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=log_handle,
            stderr=log_handle,
            env=env,
            start_new_session=True,
        )

    deadline = time.monotonic() + wait_seconds
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            tail = ""
            try:
                tail = log_file.read_text(encoding="utf-8", errors="replace").strip().splitlines()[-1]
            except (OSError, IndexError):
                pass
            raise RunweldError(
                "daemon-start-failed",
                f"UI daemon exited early with code {proc.returncode}" + (f": {tail}" if tail else ""),
                f"inspect {log_file} or run `runweld ui serve --port {target_port}`",
            )
        meta = read_daemon_meta()
        if meta and int(meta.get("pid") or 0) == proc.pid:
            actual_port = int(meta.get("port") or 0)
            if actual_port > 0 and _health_ok(actual_port):
                return {
                    "running": True,
                    "healthy": True,
                    "already_running": False,
                    "pid": proc.pid,
                    "host": "127.0.0.1",
                    "port": actual_port,
                    "url": f"http://127.0.0.1:{actual_port}",
                    "version": meta.get("version"),
                    "started_at": meta.get("started_at"),
                    "log_path": str(log_file),
                }
        time.sleep(0.05)

    raise RunweldError(
        "daemon-timeout",
        f"UI daemon (pid {proc.pid}) did not become healthy within {wait_seconds:.1f}s",
        f"check {log_file} and stop stray processes with `runweld ui stop`",
    )


def stop_daemon(*, wait_seconds: float = 3.0) -> dict[str, Any]:
    meta = read_daemon_meta()
    if not meta:
        return {"stopped": False, "was_running": False, "pid": None}
    pid = int(meta.get("pid") or 0)
    if not _pid_alive(pid):
        clear_daemon_meta(expected_pid=pid or None)
        return {"stopped": False, "was_running": False, "pid": None}
    try:
        os.kill(pid, signal.SIGTERM)
    except ProcessLookupError:
        clear_daemon_meta(expected_pid=pid)
        return {"stopped": True, "was_running": True, "pid": pid}

    deadline = time.monotonic() + wait_seconds
    while time.monotonic() < deadline:
        if not _pid_alive(pid):
            clear_daemon_meta(expected_pid=pid)
            return {"stopped": True, "was_running": True, "pid": pid}
        time.sleep(0.05)

    try:
        os.kill(pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    clear_daemon_meta(expected_pid=pid)
    return {"stopped": True, "was_running": True, "pid": pid, "forced": True}
