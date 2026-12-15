"""Read-only UI daemon metadata probe shared by Engine status and UI daemon."""

from __future__ import annotations

import json
import os
from typing import Any
import urllib.error
import urllib.request

from runweld.core.models import daemon_log_path, daemon_meta_path


def ui_pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def ui_health_ok(port: int, *, timeout: float = 0.5) -> bool:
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


def read_ui_daemon_meta() -> dict[str, Any] | None:
    path = daemon_meta_path()
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return data if isinstance(data, dict) else None


def clear_ui_daemon_meta(*, expected_pid: int | None = None) -> None:
    path = daemon_meta_path()
    if not path.exists():
        return
    if expected_pid is not None:
        cur = read_ui_daemon_meta()
        if cur and cur.get("pid") != expected_pid:
            return
    try:
        path.unlink(missing_ok=True)
    except OSError:
        pass


def read_ui_daemon_status(*, clean_stale: bool = True) -> dict[str, Any]:
    meta = read_ui_daemon_meta()
    log_path = str(daemon_log_path())
    if not meta:
        return {"running": False, "pid": None, "port": None, "url": None, "log_path": log_path}
    pid = int(meta.get("pid") or 0)
    port = int(meta.get("port") or 0)
    if pid > 0 and ui_pid_alive(pid) and port > 0:
        healthy = ui_health_ok(port)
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
    if clean_stale:
        clear_ui_daemon_meta(expected_pid=pid or None)
    return {"running": False, "pid": None, "port": None, "url": None, "log_path": log_path}
