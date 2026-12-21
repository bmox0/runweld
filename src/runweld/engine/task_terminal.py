#!/usr/bin/env python3
"""Per-task root orchestrator hc terminal and live timeline tailer (Layer 3)."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager, suppress
import fcntl
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import secrets
import signal
import stat
import sys
import time
from typing import Any

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from runweld.core.io import atomic_write_text, read_direct_bytes
from runweld.core.machine import display_stage_label
from runweld.core.models import TaskRef
from runweld.core.schema import utc_now
from runweld.engine.herdr import HERDR_SPACE, _run_bin, hc_get_terminal, hc_status, herdr_labels, herdr_terminal_name
from runweld.engine.terminal_ui import encode_osc0_title, encode_osc7501, sanitize_line
from runweld.errors import RunweldError
from runweld.factory.config import read_local_secrets
from runweld.state.db import attempt_process_alive, list_attempts, pid_matches, process_start_token

_POLL_INTERVAL = 0.25
_START_POLL = 0.1
_CLOSE_WAIT_SECONDS = 1.5
_CLOSE_KILL_AFTER = 1.0
_MAX_INITIAL_TAIL_BYTES = 32 * 1024
_TERMINAL_ADDRESS = re.compile(r"t[a-z0-9]+")
_ROLE_ORCHESTRATOR = "orchestrator"
_LABEL_TASK = "runweld.task"
_LABEL_ROLE = "runweld.role"
_LABEL_NONCE = "runweld.task_nonce"

_SECRET_KEY = re.compile(r"(?:SECRET|TOKEN|PASSWORD|PASS|PASSWD|PIN|CREDENTIALS?|API_KEY|PRIVATE_KEY|AUTHORIZATION)$", re.I)
_NUMERIC_SETTING = re.compile(r"(?:^|_)(?:COUNT|INDEX|PORT|LIMIT|SIZE|TIMEOUT|RETRIES|INTERVAL|PARALLELISM|WORKERS|THREADS)$", re.I)
_NUMBER = re.compile(r"-?[0-9]+(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?")
_ENV_SWITCH_VALUES = {"0", "1", "true", "false", "yes", "no", "on", "off"}
_JSON_STRING = re.compile(r'"(?:[^"\\]|\\.)*"')

_SAFE_HC_ENV_KEYS = (
    "RUNWELD_STATE_DIR",
    "RUNWELD_HC_BIN",
    "RUNWELD_TEST_HC_CORE_ID",
    "HC_SESSION",
    "HC_SOCKET",
    "HC_RUNTIME",
    "XDG_CONFIG_HOME",
    "XDG_STATE_HOME",
    "XDG_RUNTIME_DIR",
)


def task_terminal_name(task_ref: TaskRef) -> str:
    """Deterministic unique hc terminal name <= 32 chars matching `[a-z0-9_-]{1,32}`."""
    digest = sha256(os.fsencode(task_ref.task_dir.resolve())).hexdigest()[:20]
    return f"rw-task-{digest}"


def task_timeline_path(task_ref: TaskRef) -> Path:
    return task_ref.task_dir.resolve() / "logs" / "orchestrator.jsonl"


def task_terminal_meta_path(task_ref: TaskRef) -> Path:
    return task_ref.task_dir.resolve() / "logs" / ".task-terminal.json"


def _task_terminal_dir(task_ref: TaskRef) -> Path:
    return task_ref.task_dir.resolve() / "logs" / ".task-terminal"


def _task_terminal_lock_path(task_ref: TaskRef) -> Path:
    return task_ref.task_dir.resolve() / "logs" / ".task-terminal.lock"


def has_task_terminal_state(task_ref: TaskRef) -> bool:
    """Return True if root task terminal metadata or a launch spec exists on disk."""
    return task_terminal_meta_path(task_ref).is_file() or (_task_terminal_dir(task_ref) / "spec.json").is_file()


def _write_json(path: Path, data: dict[str, Any]) -> None:
    atomic_write_text(path, json.dumps(data) + "\n", mode=0o600)


def _read_json(path: Path) -> dict[str, Any] | None:
    try:
        raw = read_direct_bytes(path)
    except (FileNotFoundError, OSError):
        return None
    try:
        data = json.loads(raw)
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


def _private_dir(path: Path) -> bool:
    try:
        info = path.lstat()
    except OSError:
        return False
    return stat.S_ISDIR(info.st_mode) and info.st_uid == os.getuid() and stat.S_IMODE(info.st_mode) == 0o700


@contextmanager
def _task_terminal_lock(task_ref: TaskRef) -> Iterator[None]:
    """Acquire an exclusive per-task advisory lock on `.task-terminal.lock` safely (0600, O_NOFOLLOW)."""
    tdir = task_ref.task_dir
    if tdir.is_symlink():
        raise OSError("task directory is a symlink")
    logs_dir = tdir.resolve() / "logs"
    if logs_dir.is_symlink():
        raise OSError("task logs directory is a symlink")
    logs_dir.mkdir(parents=True, exist_ok=True)
    lock_path = _task_terminal_lock_path(task_ref)
    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError("task terminal lock is not a regular file")
        fcntl.flock(fd, fcntl.LOCK_EX)
        try:
            yield
        finally:
            with suppress(OSError):
                fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


def _unlink_if_nonce_matches(path: Path, expected_nonce: str) -> None:
    """Unlink a JSON metadata/sentinel file only when its stored nonce still matches."""
    if not path.is_file() or path.is_symlink():
        return
    data = _read_json(path)
    if data is not None and data.get("nonce") == expected_nonce:
        path.unlink(missing_ok=True)


def _project_secret_values(task_ref: TaskRef) -> list[str]:
    local_env: dict[str, Any] = {}
    with suppress(OSError, ValueError, TypeError, RunweldError):
        raw = read_local_secrets(task_ref.project).get("env")
        if isinstance(raw, dict):
            local_env = raw
    values = {
        str(val)
        for key, val in local_env.items()
        if val
        and not (key == "CI" and str(val).casefold() in _ENV_SWITCH_VALUES)
        and not (_NUMERIC_SETTING.search(str(key)) and _NUMBER.fullmatch(str(val)))
    }
    for key, val in os.environ.items():
        if val and _SECRET_KEY.search(key):
            values.add(val)
    return sorted(values, key=len, reverse=True)


def _contains_secret(text: str, secret_values: list[str]) -> bool:
    if not secret_values:
        return False
    if any(secret in text for secret in secret_values):
        return True
    if "\\" in text:
        for match in _JSON_STRING.finditer(text):
            with suppress(json.JSONDecodeError):
                decoded = json.loads(match[0])
                if isinstance(decoded, str) and any(secret in decoded for secret in secret_values):
                    return True
    return False


def _redact(value: Any, secret_values: list[str]) -> Any:
    if not secret_values:
        return value
    if isinstance(value, str):
        return "[redacted]" if _contains_secret(value, secret_values) else value
    if isinstance(value, dict):
        return {_redact(k, secret_values): _redact(v, secret_values) for k, v in value.items()}
    if isinstance(value, list):
        return [_redact(item, secret_values) for item in value]
    return value


def _redact_text(text: str, task_ref: TaskRef) -> str:
    if not text:
        return ""
    return str(_redact(text, _project_secret_values(task_ref)))


def append_task_timeline(task_ref: TaskRef, event: dict[str, Any]) -> bool:
    """Atomically append a redacted JSONL event line to `<task_dir>/logs/orchestrator.jsonl`."""
    try:
        tdir = task_ref.task_dir
        if not tdir.is_dir() or tdir.is_symlink():
            return False
        logs_dir = tdir.resolve() / "logs"
        if logs_dir.is_symlink():
            return False
        logs_dir.mkdir(parents=True, exist_ok=True)
        path = logs_dir / "orchestrator.jsonl"
        payload = {"at": utc_now(), **event}
        secret_values = _project_secret_values(task_ref)
        # Preserve top-level structural JSON keys (`at`, `kind`, `stage`, etc.); redact all values recursively.
        redacted = {str(k): _redact(v, secret_values) for k, v in payload.items()}
        line = (json.dumps(redacted, ensure_ascii=False) + "\n").encode("utf-8")
        flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW | os.O_NONBLOCK
        fd = os.open(path, flags, 0o600)
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                return False
            os.write(fd, line)
        finally:
            os.close(fd)
        return True
    except (OSError, ValueError, TypeError):
        return False


def _valid_meta(task_ref: TaskRef, meta: Any, *, core_id: str | None = None) -> bool:
    """Strictly validate per-task root terminal metadata fields."""
    if not isinstance(meta, dict):
        return False
    if core_id is not None and meta.get("core_id") != core_id:
        return False
    return (
        meta.get("name") == task_terminal_name(task_ref)
        and meta.get("task_uid") == task_ref.full_id
        and meta.get("tab") == f"tab-{herdr_terminal_name(task_ref)}"
        and isinstance(meta.get("address"), str)
        and bool(_TERMINAL_ADDRESS.fullmatch(meta["address"]))
        and isinstance(meta.get("core_id"), str)
        and bool(meta["core_id"])
        and isinstance(meta.get("nonce"), str)
        and bool(meta["nonce"])
        and isinstance(meta.get("cwd"), str)
        and bool(meta["cwd"])
        and isinstance(meta.get("argv"), list)
        and bool(meta["argv"])
        and all(isinstance(arg, str) for arg in meta["argv"])
        and type(meta.get("pid")) is int
        and meta["pid"] > 0
        and isinstance(meta.get("token"), str)
        and bool(meta["token"])
    )


def _terminal_matches_meta(terminal: dict[str, Any], meta: dict[str, Any]) -> bool:
    labels = terminal.get("labels")
    if not isinstance(labels, dict):
        return False
    address = terminal.get("address")
    if not isinstance(address, str) or not _TERMINAL_ADDRESS.fullmatch(address):
        return False
    if meta.get("address") and address != meta["address"]:
        return False
    if meta.get("pid") is not None and (type(terminal.get("pid")) is not int or terminal["pid"] != meta["pid"]):
        return False
    return (
        terminal.get("name") == meta.get("name")
        and terminal.get("argv") == meta.get("argv")
        and terminal.get("cwd") == meta.get("cwd")
        and labels.get("herdr.space") == HERDR_SPACE
        and labels.get("herdr.tab") == meta.get("tab")
        and labels.get(_LABEL_TASK) == meta.get("task_uid")
        and labels.get(_LABEL_ROLE) == _ROLE_ORCHESTRATOR
        and labels.get(_LABEL_NONCE) == meta.get("nonce")
    )


def _matching_live_meta(
    task_ref: TaskRef,
    hc_bin: str,
    core_id: str,
) -> str | None:
    meta = _read_json(task_terminal_meta_path(task_ref))
    if not _valid_meta(task_ref, meta, core_id=core_id):
        return None
    assert meta is not None
    if (_task_terminal_dir(task_ref) / "stop").exists():
        return None
    if not pid_matches(meta["pid"], meta["token"]):
        return None
    try:
        terminal = hc_get_terminal(hc_bin, meta["address"])
    except RunweldError:
        return None
    if terminal is None or terminal.get("state") != "live":
        return None
    if not _terminal_matches_meta(terminal, meta):
        return None
    return str(terminal["address"])


def _launch_hc_cmd(task_ref: TaskRef, hc_bin: str, args: list[str], *, timeout: float) -> Any:
    if os.environ.get("RUNWELD_REPORT_DRIVER") == "1":
        from runweld.engine.supervisor import report_dispatch_permit

        with report_dispatch_permit():
            return _run_bin(hc_bin, args, timeout=timeout)
    if not os.environ.get("RUNWELD_SUPERVISOR_REQUEST"):
        return _run_bin(hc_bin, args, timeout=timeout)
    from runweld.engine.supervisor import dispatch_permit

    with dispatch_permit(task_ref):
        return _run_bin(hc_bin, args, timeout=timeout)


def _resolve_cwd(task_ref: TaskRef, cwd: Path | str | None) -> Path:
    if cwd is not None:
        candidate = Path(cwd)
        if candidate.is_dir():
            return candidate.resolve()
    if task_ref.worktree.is_dir():
        return task_ref.worktree.resolve()
    if task_ref.project.checkout.is_dir():
        return task_ref.project.checkout.resolve()
    task_ref.task_dir.mkdir(parents=True, exist_ok=True)
    return task_ref.task_dir.resolve()


def _has_child_workers(
    task_ref: TaskRef,
    parent_address: str,
    hc_path: str | None = None,
    *,
    include_finished: bool = True,
) -> bool:
    """Check for active children and optionally retained finished children."""
    from runweld.engine.worker import _matching_terminal, confirmed_active_workers

    attempts = list_attempts(task_ref.pk)
    if confirmed_active_workers(task_ref, attempts):
        return True
    for att in attempts:
        if att.get("status") == "running" and att.get("provider") != "shell" and attempt_process_alive(att):
            return True

    logs_dir = task_ref.task_dir.resolve() / "logs"
    if not logs_dir.is_dir() or logs_dir.is_symlink():
        return False
    for wdir in logs_dir.glob("attempt-*.worker"):
        if (wdir / "cleaned").is_file() or not _private_dir(wdir):
            continue
        resv = _read_json(wdir / "reservation.json")
        if not resv or resv.get("parent") != parent_address:
            continue
        if not hc_path:
            return True
        ready = _read_json(wdir / "ready.json")
        lookup = (
            ready["address"]
            if (ready and isinstance(ready.get("address"), str) and _TERMINAL_ADDRESS.fullmatch(ready["address"]))
            else (resv.get("name") if isinstance(resv.get("name"), str) else "")
        )
        if not lookup:
            return True
        try:
            child_term = hc_get_terminal(hc_path, lookup)
        except RunweldError:
            return True
        if child_term is not None:
            if include_finished or child_term.get("state") != "finished":
                return True
            if not ready or type(ready.get("pid")) is not int or ready["pid"] != child_term.get("pid"):
                return True
            try:
                matched = _matching_terminal(hc_path, lookup, resv, wdir)
                if not matched or matched.get("state") != "finished" or matched.get("pid") != ready["pid"]:
                    return True
            except (KeyError, RunweldError):
                return True
        if ready is None and (wdir / ".request.json").exists():
            return True
    return False


def _cleanup_stale_finished_root(task_ref: TaskRef, hc_bin: str, core_id: str) -> None:
    meta_path = task_terminal_meta_path(task_ref)
    meta = _read_json(meta_path)
    if not _valid_meta(task_ref, meta, core_id=core_id):
        return
    assert meta is not None
    addr = meta["address"]
    if _has_child_workers(task_ref, addr, hc_bin):
        return
    with suppress(RunweldError, OSError):
        terminal = hc_get_terminal(hc_bin, addr)
        if terminal is not None and terminal.get("state") == "finished" and _terminal_matches_meta(terminal, meta):
            if _run_bin(hc_bin, ["rm", addr, "--json"], timeout=3.0).returncode == 0:
                _unlink_if_nonce_matches(meta_path, meta["nonce"])
        elif terminal is None:
            _unlink_if_nonce_matches(meta_path, meta["nonce"])


def ensure_task_terminal(
    task_ref: TaskRef,
    hc_bin: str,
    *,
    core_id: str,
    machine: str = "",
    cwd: Path | str | None = None,
    stage: str = "",
    msg: str = "",
    start_timeout: float = 4.0,
) -> str | None:
    """Ensure a live per-task root orchestrator terminal exists in `herdr.space=runweld` and return its address."""
    if os.environ.get("RUNWELD_DISABLE_TASK_TERMINAL") == "1":
        return None
    if not hc_bin or not core_id:
        return None

    logs_dir = task_ref.task_dir.resolve() / "logs"
    if task_ref.task_dir.is_symlink() or logs_dir.is_symlink():
        return None
    logs_dir.mkdir(parents=True, exist_ok=True)

    existing = _matching_live_meta(task_ref, hc_bin, core_id)
    if existing is not None:
        return existing

    with _task_terminal_lock(task_ref):
        existing = _matching_live_meta(task_ref, hc_bin, core_id)
        if existing is not None:
            return existing

        _cleanup_stale_finished_root(task_ref, hc_bin, core_id)

        name = task_terminal_name(task_ref)
        tab = f"tab-{herdr_terminal_name(task_ref)}"
        meta_dir = _task_terminal_dir(task_ref)
        if meta_dir.is_symlink():
            return None

        # Check if a live terminal with this exact name already exists (e.g., lost ack).
        try:
            prior_term = hc_get_terminal(hc_bin, name)
        except RunweldError:
            return None
        if prior_term is not None and prior_term.get("state") == "live":
            prior_spec = _read_json(meta_dir / "spec.json")
            prior_ready = _read_json(meta_dir / "ready.json")
            if prior_spec and prior_ready and not (meta_dir / "stop").exists():
                candidate = {
                    "name": name,
                    "address": prior_ready.get("address"),
                    "nonce": prior_spec.get("nonce"),
                    "core_id": prior_spec.get("core_id"),
                    "pid": prior_ready.get("pid"),
                    "token": prior_ready.get("token"),
                    "tab": prior_spec.get("tab"),
                    "cwd": prior_spec.get("cwd"),
                    "argv": prior_spec.get("argv"),
                    "task_uid": prior_spec.get("task_uid"),
                    "task_id": task_ref.task_id,
                    "hc_bin": hc_bin,
                }
                if (
                    prior_ready.get("nonce") == prior_spec.get("nonce")
                    and _valid_meta(task_ref, candidate, core_id=core_id)
                    and pid_matches(candidate["pid"], candidate["token"])
                    and _terminal_matches_meta(prior_term, candidate)
                ):
                    _write_json(task_terminal_meta_path(task_ref), candidate)
                    return str(candidate["address"])
            return None

        work_cwd = _resolve_cwd(task_ref, cwd)
        meta_dir.mkdir(mode=0o700, exist_ok=True)
        with suppress(OSError):
            meta_dir.chmod(0o700)
        if not _private_dir(meta_dir):
            return None
        (meta_dir / "stop").unlink(missing_ok=True)
        (meta_dir / "ready.json").unlink(missing_ok=True)

        nonce = secrets.token_hex(16)
        argv = [sys.executable, "-I", "-B", str(Path(__file__).resolve()), str(meta_dir)]
        hc_env = {key: os.environ[key] for key in _SAFE_HC_ENV_KEYS if key in os.environ}
        safe_stage = _redact_text(str(stage or ""), task_ref)
        raw_msg = str(msg) if msg else (f"Stage: {safe_stage}" if safe_stage else "Task active")
        safe_msg = _redact_text(raw_msg, task_ref)
        spec: dict[str, Any] = {
            "nonce": nonce,
            "name": name,
            "task_uid": task_ref.full_id,
            "task_id": task_ref.task_id,
            "core_id": core_id,
            "hc_bin": hc_bin,
            "tab": tab,
            "cwd": str(work_cwd),
            "argv": argv,
            "stage": sanitize_line(safe_stage, max_len=32),
            "msg": sanitize_line(safe_msg, max_len=120),
            "timeline_path": str(task_timeline_path(task_ref)),
            "hc_env": hc_env,
        }
        _write_json(meta_dir / "spec.json", spec)

        args = [
            "run",
            "--json",
            "--bg",
            "--no-parent",
            "--name",
            name,
            "--cwd",
            str(work_cwd),
            *herdr_labels(task_ref, herdr_terminal_name(task_ref), machine=machine),
            "--label",
            f"{_LABEL_TASK}={task_ref.full_id}",
            "--label",
            f"{_LABEL_ROLE}={_ROLE_ORCHESTRATOR}",
            "--label",
            f"{_LABEL_NONCE}={nonce}",
            "--",
            *argv,
        ]
        timeout_s = max(0.5, min(float(start_timeout), 8.0))
        proc = _launch_hc_cmd(task_ref, hc_bin, args, timeout=timeout_s)
        if proc.returncode != 0:
            try:
                if hc_get_terminal(hc_bin, name) is None:
                    _unlink_if_nonce_matches(meta_dir / "spec.json", nonce)
                    return None
            except RunweldError:
                _write_json(meta_dir / "stop", {"state": "idle", "msg": "Startup failed", "nonce": nonce})
                return None

        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            ready = _read_json(meta_dir / "ready.json")
            lookup = ready["address"] if (ready and isinstance(ready.get("address"), str)) else name
            try:
                terminal = hc_get_terminal(hc_bin, lookup)
            except RunweldError:
                _write_json(meta_dir / "stop", {"state": "idle", "msg": "Startup check failed", "nonce": nonce})
                return None
            if terminal is not None and terminal.get("state") == "finished":
                _unlink_if_nonce_matches(meta_dir / "spec.json", nonce)
                return None
            if (
                terminal is not None
                and terminal.get("state") == "live"
                and ready is not None
                and ready.get("nonce") == nonce
            ):
                meta = {
                    "name": name,
                    "address": ready.get("address"),
                    "nonce": nonce,
                    "core_id": core_id,
                    "pid": ready.get("pid"),
                    "token": ready.get("token"),
                    "tab": tab,
                    "cwd": str(work_cwd),
                    "argv": argv,
                    "task_uid": task_ref.full_id,
                    "task_id": task_ref.task_id,
                    "hc_bin": hc_bin,
                }
                if (
                    _valid_meta(task_ref, meta, core_id=core_id)
                    and pid_matches(meta["pid"], meta["token"])
                    and _terminal_matches_meta(terminal, meta)
                ):
                    _write_json(task_terminal_meta_path(task_ref), meta)
                    return str(meta["address"])
            time.sleep(_START_POLL)

        # Prevent a slow-starting root terminal from running indefinitely after timeout.
        _write_json(meta_dir / "stop", {"state": "idle", "msg": "Startup timed out", "nonce": nonce})
        return None


def _resolve_closable_meta(task_ref: TaskRef) -> tuple[dict[str, Any] | None, str | None]:
    """Return `(validated_meta, orphan_spec_nonce)` from `.task-terminal.json` or late-starting `spec.json`+`ready.json`."""
    meta_path = task_terminal_meta_path(task_ref)
    if meta_path.is_file():
        meta = _read_json(meta_path)
        return (meta if _valid_meta(task_ref, meta) else None), None

    meta_dir = _task_terminal_dir(task_ref)
    if not _private_dir(meta_dir):
        return None, None
    spec = _read_json(meta_dir / "spec.json")
    if not spec or not isinstance(spec.get("nonce"), str) or not spec["nonce"]:
        return None, None
    ready = _read_json(meta_dir / "ready.json")
    if ready and ready.get("nonce") == spec["nonce"]:
        candidate = {
            "name": spec.get("name"),
            "address": ready.get("address"),
            "nonce": spec["nonce"],
            "core_id": spec.get("core_id"),
            "pid": ready.get("pid"),
            "token": ready.get("token"),
            "tab": spec.get("tab"),
            "cwd": spec.get("cwd"),
            "argv": spec.get("argv"),
            "task_uid": spec.get("task_uid"),
            "task_id": spec.get("task_id"),
            "hc_bin": spec.get("hc_bin"),
        }
        if _valid_meta(task_ref, candidate):
            return candidate, spec["nonce"]
        return None, None
    # Spec exists without ready.json (e.g. startup failed/timed out before ready).
    if (meta_dir / "stop").exists():
        return None, spec["nonce"]
    return None, None


def close_task_terminal(
    task_ref: TaskRef,
    hc_bin: str | None = None,
    *,
    final_state: str = "idle",
    final_msg: str = "",
    final_kind: str = "",
    force_check_workers: bool = True,
) -> bool:
    """Stop and remove the verified per-task root terminal once no live or retained child workers remain."""
    if not has_task_terminal_state(task_ref):
        return True

    try:
        with _task_terminal_lock(task_ref):
            meta_path = task_terminal_meta_path(task_ref)
            meta_dir = _task_terminal_dir(task_ref)
            if not has_task_terminal_state(task_ref):
                return True

            meta, orphan_nonce = _resolve_closable_meta(task_ref)
            if meta is None:
                if orphan_nonce and _private_dir(meta_dir):
                    spec = _read_json(meta_dir / "spec.json") or {}
                    hc_hint = (hc_bin or os.environ.get("RUNWELD_HC_BIN") or spec.get("hc_bin") or "").strip() or None
                    host = hc_status(hc_hint)
                    if host.get("server_running") and host.get("path"):
                        term = hc_get_terminal(str(host["path"]), task_terminal_name(task_ref))
                        if term is None:
                            _unlink_if_nonce_matches(meta_dir / "spec.json", orphan_nonce)
                            _unlink_if_nonce_matches(meta_dir / "ready.json", orphan_nonce)
                            _unlink_if_nonce_matches(meta_dir / "stop", orphan_nonce)
                            return True
                return False

            nonce = meta["nonce"]
            address = meta["address"]

            hc_hint = (hc_bin or os.environ.get("RUNWELD_HC_BIN") or meta.get("hc_bin") or "").strip() or None
            host = hc_status(hc_hint)
            if not host.get("server_running") or host.get("core_id") != meta["core_id"] or not host.get("path"):
                return False
            hc_path = str(host["path"])

            if force_check_workers and _has_child_workers(task_ref, address, hc_path, include_finished=False):
                return False

            terminal = hc_get_terminal(hc_path, address)
            if terminal is None:
                _unlink_if_nonce_matches(meta_path, nonce)
                if _private_dir(meta_dir):
                    _unlink_if_nonce_matches(meta_dir / "ready.json", nonce)
                    _unlink_if_nonce_matches(meta_dir / "stop", nonce)
                    _unlink_if_nonce_matches(meta_dir / "spec.json", nonce)
                return True
            if not _terminal_matches_meta(terminal, meta):
                return False

            safe_final_msg = sanitize_line(_redact_text(str(final_msg or ""), task_ref), max_len=120)
            if terminal.get("state") == "live":
                if _private_dir(meta_dir):
                    stop_payload: dict[str, Any] = {
                        "state": final_state,
                        "msg": safe_final_msg,
                        "nonce": nonce,
                    }
                    if final_kind:
                        stop_payload["kind"] = final_kind
                    elif final_state == "blocked":
                        stop_payload["kind"] = "question"
                    _write_json(meta_dir / "stop", stop_payload)
                start_wait = time.monotonic()
                deadline = start_wait + _CLOSE_WAIT_SECONDS
                killed = False
                while time.monotonic() < deadline:
                    terminal = hc_get_terminal(hc_path, address)
                    if terminal is None:
                        _unlink_if_nonce_matches(meta_path, nonce)
                        if _private_dir(meta_dir):
                            _unlink_if_nonce_matches(meta_dir / "ready.json", nonce)
                            _unlink_if_nonce_matches(meta_dir / "stop", nonce)
                            _unlink_if_nonce_matches(meta_dir / "spec.json", nonce)
                        return True
                    if not _terminal_matches_meta(terminal, meta):
                        return False
                    if terminal.get("state") == "finished":
                        break
                    if (
                        not killed
                        and time.monotonic() - start_wait >= _CLOSE_KILL_AFTER
                        and pid_matches(meta["pid"], meta["token"])
                        and terminal.get("pid") == meta["pid"]
                    ):
                        _run_bin(hc_path, ["kill", address, "--json"], timeout=3.0)
                        killed = True
                    time.sleep(_START_POLL)

            if terminal is None:
                _unlink_if_nonce_matches(meta_path, nonce)
                return True
            if terminal.get("state") != "finished":
                return False
            if not _terminal_matches_meta(terminal, meta):
                return False
            if hc_status(hc_path).get("core_id") != meta["core_id"]:
                return False
            if force_check_workers and _has_child_workers(task_ref, address, hc_path):
                return False
            if _run_bin(hc_path, ["rm", address, "--json"], timeout=3.0).returncode != 0:
                return False

            _unlink_if_nonce_matches(meta_path, nonce)
            if _private_dir(meta_dir):
                _unlink_if_nonce_matches(meta_dir / "ready.json", nonce)
                _unlink_if_nonce_matches(meta_dir / "stop", nonce)
                _unlink_if_nonce_matches(meta_dir / "spec.json", nonce)
            return True
    except (OSError, ValueError, TypeError, KeyError, RunweldError):
        return False


def _short_time(raw_at: Any) -> str:
    text = str(raw_at or "")
    if "T" in text:
        part = text.split("T", 1)[1]
        if len(part) >= 8:
            return part[:8]
    return time.strftime("%H:%M:%S")


def format_timeline_event(event: dict[str, Any]) -> tuple[str, str | None, str | None, str]:
    """Return `(display_line, osc_state_or_None, osc_msg_or_None, osc_kind)` for one timeline event."""
    kind = str(event.get("kind") or "event")
    ts = _short_time(event.get("at"))
    msg = sanitize_line(str(event.get("msg") or ""), max_len=140)

    if kind == "run.started":
        raw_stage = str(event.get("display_stage") or event.get("stage") or "")
        stage = sanitize_line(display_stage_label(raw_stage), max_len=32)
        label = f"Run started ({stage})" if stage else "Run started"
        return f"[{ts}] ▶ {label}", "working", msg or label, ""

    if kind == "stage.changed":
        raw_step = event.get("step")
        if raw_step:
            step = sanitize_line(str(raw_step), max_len=64)
        else:
            raw_disp = str(event.get("display_stage") or event.get("stage") or "")
            step = sanitize_line(display_stage_label(raw_disp), max_len=64)
        label = f"Stage: {step}" if step else "Stage updated"
        return f"[{ts}] ◆ {label}", "working", msg or label, ""

    if kind == "worker.started":
        aid = event.get("attempt_id")
        title = sanitize_line(
            str(event.get("title") or event.get("subkey") or event.get("role") or "worker"),
            max_len=80,
        )
        prefix = f"Worker #{aid}: " if aid is not None else "Worker: "
        return f"[{ts}] ▸ {prefix}{title}", "working", msg or f"Running {title}", ""

    if kind == "worker.finished":
        aid = event.get("attempt_id")
        status = sanitize_line(str(event.get("status") or "done"), max_len=24)
        subkey = sanitize_line(str(event.get("subkey") or event.get("role") or "worker"), max_len=48)
        summary = sanitize_line(str(event.get("summary") or event.get("error") or ""), max_len=100)
        mark = "✓" if status == "done" else ("■" if status == "stopped" else "✕")
        prefix = f"Worker #{aid} ({subkey})" if aid is not None else f"Worker ({subkey})"
        detail = f" — {summary}" if summary else ""
        return f"[{ts}]   {mark} {prefix}: {status}{detail}", "working", msg or f"{subkey} {status}", ""

    if kind == "check.started":
        cmd = sanitize_line(str(event.get("cmd") or "check"), max_len=100)
        return f"[{ts}] ▸ Check: {cmd}", "working", msg or f"Check: {cmd}", ""

    if kind == "check.finished":
        cmd = sanitize_line(str(event.get("cmd") or "check"), max_len=100)
        code = event.get("exit_code")
        ok = bool(event.get("ok")) if "ok" in event else (code == 0)
        mark = "✓" if ok else "✕"
        state = "working" if ok else "error"
        code_txt = f"exit {code}" if code is not None else ("ok" if ok else "failed")
        return f"[{ts}]   {mark} Check ({code_txt}): {cmd}", state, msg or f"Check {code_txt}: {cmd}", ""

    if kind in ("task.blocked", "run.paused"):
        reason = sanitize_line(str(event.get("reason") or msg or "Waiting on human"), max_len=120)
        osc_kind = str(event.get("osc_kind") or "question")
        return f"[{ts}] ⏸ Paused: {reason}", "blocked", msg or reason, osc_kind

    if kind == "run.stopped":
        reason = msg or sanitize_line(str(event.get("reason") or "Stopped"), max_len=120)
        return f"[{ts}] ■ Stopped: {reason}", "idle", reason, ""

    if kind == "run.finished":
        outcome = sanitize_line(str(event.get("outcome") or "done"), max_len=32)
        state = str(event.get("state") or "")
        if not state:
            if outcome in ("merged", "completed"):
                state = "done"
            elif outcome == "waiting_human":
                state = "blocked"
            elif outcome == "failed":
                state = "error"
            else:
                state = "idle"
        osc_kind = "question" if state == "blocked" else ""
        detail = f": {msg}" if msg else ""
        return f"[{ts}] ● Run {outcome}{detail}", state, msg or outcome, osc_kind

    if kind == "scout.finished":
        label = sanitize_line(str(event.get("label") or "scout"), max_len=40)
        summary = sanitize_line(str(event.get("summary") or msg or "done"), max_len=100)
        return f"[{ts}]   ✓ Scout ({label}): {summary}", "working", msg or f"Scout {label} finished", ""

    if kind == "prototyper.finished":
        art = sanitize_line(str(event.get("artifact") or "artifact"), max_len=64)
        summary = sanitize_line(str(event.get("summary") or msg or "done"), max_len=100)
        return f"[{ts}]   ✓ Prototyper ({art}): {summary}", "working", msg or f"Prototyper saved {art}", ""

    fallback_state = str(event.get("state") or "") or None
    fallback_kind = str(event.get("osc_kind") or "")
    detail = f": {msg}" if msg else ""
    return f"[{ts}] · {kind}{detail}", fallback_state, msg or None, fallback_kind


def _read_new_timeline_lines(path: Path, offset: int) -> tuple[int, list[dict[str, Any]]]:
    events: list[dict[str, Any]] = []
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except (FileNotFoundError, OSError):
        return offset, events
    with os.fdopen(fd, "rb") as handle:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            return offset, events
        if offset == 0 and st.st_size > _MAX_INITIAL_TAIL_BYTES:
            offset = st.st_size - _MAX_INITIAL_TAIL_BYTES
            handle.seek(offset)
            skipped = handle.readline()
            offset += len(skipped)
        else:
            if st.st_size < offset:
                offset = 0
            handle.seek(offset)
        for raw in handle:
            if not raw.endswith(b"\n"):
                break
            offset += len(raw)
            try:
                parsed = json.loads(raw.decode("utf-8", "replace"))
            except ValueError:
                continue
            if isinstance(parsed, dict):
                events.append(parsed)
    return offset, events


def _task_terminal_main(meta_dir: Path) -> None:
    if not _private_dir(meta_dir):
        raise ValueError("task terminal directory is not private")
    spec = _read_json(meta_dir / "spec.json")
    if spec is None:
        raise ValueError("task terminal spec missing")

    address = os.environ.get("HC_TERMINAL_ID", "")
    if not address or not _TERMINAL_ADDRESS.fullmatch(address):
        raise ValueError("task terminal must run in an hc terminal")

    hc_env = spec.get("hc_env")
    if isinstance(hc_env, dict):
        for key in _SAFE_HC_ENV_KEYS:
            val = hc_env.get(key)
            if isinstance(val, str):
                os.environ[key] = val

    pid = os.getpid()
    deadline = time.monotonic() + 5.0
    terminal = None
    while terminal is None and time.monotonic() < deadline:
        with suppress(RunweldError):
            terminal = hc_get_terminal(spec["hc_bin"], address)
        if terminal is None:
            time.sleep(_START_POLL)
    if (
        terminal is None
        or terminal.get("state") != "live"
        or terminal.get("pid") != pid
        or not _terminal_matches_meta(terminal, {**spec, "address": address, "pid": pid})
    ):
        raise ValueError("task terminal process does not match hc metadata")

    stopping = False

    def _on_signal(_signum: int, _frame: Any) -> None:
        nonlocal stopping
        stopping = True

    for sig in (signal.SIGHUP, signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, _on_signal)

    task_id = sanitize_line(str(spec.get("task_id") or "task"), max_len=80)
    init_msg = sanitize_line(str(spec.get("msg") or "Orchestrator active"), max_len=120)
    stage = sanitize_line(str(spec.get("stage") or ""), max_len=32)

    last_osc: tuple[str, str, str] | None = None

    def emit_osc(state: str, msg: str, *, kind: str = "", force: bool = False) -> None:
        nonlocal last_osc
        clean_state = state if state in ("idle", "working", "done", "blocked", "error", "clear") else "working"
        clean_msg = sanitize_line(msg, max_len=120)
        clean_kind = kind if clean_state == "blocked" else ""
        key = (clean_state, clean_msg, clean_kind)
        if not force and key == last_osc:
            return
        last_osc = key
        sys.stdout.write(
            encode_osc7501(clean_state, app="runweld", title=task_id, msg=clean_msg, kind=clean_kind)
        )
        sys.stdout.flush()

    sys.stdout.write(encode_osc0_title(task_id))
    emit_osc("working", init_msg, force=True)
    header = f"── Runweld Task: {task_id}" + (f" ({stage})" if stage else "") + " ──\n"
    sys.stdout.write(header)
    sys.stdout.flush()

    timeline_path = Path(str(spec["timeline_path"]))
    offset = 0
    stop_path = meta_dir / "stop"
    final_state = "idle"
    final_msg = "Task terminal closed"
    final_kind = ""

    def drain_timeline(*, apply_osc: bool = True) -> None:
        nonlocal offset, final_state, final_msg, final_kind
        offset, events = _read_new_timeline_lines(timeline_path, offset)
        for ev in events:
            line, st, msg_txt, osc_kind = format_timeline_event(ev)
            sys.stdout.write(line + "\n")
            sys.stdout.flush()
            if apply_osc and (st is not None or msg_txt is not None):
                cur_state = st or (last_osc[0] if last_osc else "working")
                cur_msg = msg_txt if msg_txt is not None else (last_osc[1] if last_osc else "")
                emit_osc(cur_state, cur_msg, kind=osc_kind)
                if cur_state in ("done", "blocked", "error", "idle"):
                    final_state = cur_state
                    final_msg = cur_msg
                    final_kind = osc_kind if cur_state == "blocked" else ""

    # Replay pre-existing timeline lines display-only so prior-run terminal states never clobber fresh working OSC.
    drain_timeline(apply_osc=False)

    _write_json(
        meta_dir / "ready.json",
        {
            "nonce": spec["nonce"],
            "address": address,
            "pid": pid,
            "token": process_start_token(pid),
        },
    )

    while not stopping:
        if not meta_dir.is_dir() or not (meta_dir / "spec.json").is_file():
            break
        drain_timeline(apply_osc=True)
        if stop_path.exists():
            drain_timeline(apply_osc=True)
            stop_data = _read_json(stop_path) or {}
            if isinstance(stop_data.get("state"), str) and stop_data["state"]:
                final_state = stop_data["state"]
            if isinstance(stop_data.get("msg"), str) and stop_data["msg"]:
                final_msg = stop_data["msg"]
            if isinstance(stop_data.get("kind"), str):
                final_kind = stop_data["kind"]
            break
        time.sleep(_POLL_INTERVAL)

    emit_osc(final_state, final_msg, kind=final_kind, force=True)
    sys.stdout.write(f"── Task {task_id} {final_state}: {sanitize_line(final_msg, max_len=120)} ──\n")
    sys.stdout.flush()


if __name__ == "__main__":
    try:
        _task_terminal_main(Path(sys.argv[1]))
    except Exception as exc:
        sys.exit(f"Runweld task terminal failed ({type(exc).__name__}).")
