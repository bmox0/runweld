#!/usr/bin/env python3
"""Run one reserved provider attempt in a local hc terminal."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager, nullcontext, suppress
from dataclasses import asdict, fields
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import secrets
import signal
import sqlite3
import stat
import sys
import time
from typing import Any

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from runweld.core.io import atomic_write_text, read_direct_bytes
from runweld.core.models import TaskRef, db_path
from runweld.engine.herdr import HERDR_SPACE, _run_bin, hc_get_terminal, hc_status, herdr_labels, herdr_terminal_name
from runweld.engine.terminal_ui import format_worker_slug
from runweld.errors import RunweldError
from runweld.factory.config import env_value_is_secret, read_local_secrets
from runweld.git_ops.verify import head_sha
from runweld.runners import DEFAULT_REGISTRY, EventCallback, RunEvent, RunRequest, RunResult, RunUsage
from runweld.runners.base import clean_subprocess_env
from runweld.state.db import attempt_process_alive, list_attempts, pid_matches, process_start_token
from runweld.state.repos import resource_slots

_START_SECONDS = 8.0
_STALL_SECONDS = 15.0
_INACTIVITY_SECONDS = 600.0
_CLEANUP_SECONDS = 2.0
_POLL_SECONDS = 0.2
_CLOSED_TASKS = {"merged", "completed", "cancelled"}
_LABEL = "runweld.worker"
_TERMINAL_ADDRESS = re.compile(r"t[a-z0-9]+")
_LOCAL_REQUEST_FIELDS = {"cwd", "env", "cancel_event", "on_spawn"}
_HC_TERMINAL_ENV = ("HC_TERMINAL_ID", "HC_TERMINAL_SOCKET", "HC_STARTED_MS")
_JSON_STRING = re.compile(r'"(?:[^"\\]|\\.)*"')


def _worker_dir(task_ref: TaskRef, attempt_id: int) -> Path:
    return task_ref.task_dir.resolve() / "logs" / f"attempt-{int(attempt_id)}.worker"


def worker_result_path(task_ref: TaskRef, attempt_id: int) -> Path:
    return _worker_dir(task_ref, attempt_id) / "result.json"


def _legacy_worker_name(task_ref: TaskRef, attempt_id: int) -> str:
    digest = sha256(os.fsencode(_worker_dir(task_ref, attempt_id))).hexdigest()[:22]
    return f"rw-worker-{digest}"


def worker_name(task_ref: TaskRef, attempt_id: int, *, role: str = "", subkey: str = "") -> str:
    aid = int(attempt_id)
    digest = sha256(os.fsencode(_worker_dir(task_ref, aid))).hexdigest()
    suffix = f"-a{aid}-{digest[:6]}"
    max_slug_len = 32 - len(suffix)
    if max_slug_len <= 0:
        return f"w-{digest[:30]}"
    slug = format_worker_slug(role, subkey)[:max_slug_len].rstrip("-_")
    if not slug:
        return f"w-{digest[:30]}"
    return f"{slug}{suffix}"


def _valid_worker_names(
    task_ref: TaskRef,
    attempt_id: int,
    *,
    role: str = "",
    subkey: str = "",
) -> frozenset[str]:
    return frozenset(
        {
            worker_name(task_ref, attempt_id, role=role, subkey=subkey),
            worker_name(task_ref, attempt_id),
            _legacy_worker_name(task_ref, attempt_id),
        }
    )


def _write_json(path: Path, data: dict[str, Any]) -> None:
    atomic_write_text(path, json.dumps(data) + "\n", mode=0o600)


def _read_json(path: Path) -> dict[str, Any] | None:
    try:
        raw = read_direct_bytes(path)
    except FileNotFoundError:
        return None
    data = json.loads(raw)
    if not isinstance(data, dict):
        raise ValueError(f"invalid worker record {path.name}")
    return data


def _result_identity(reservation: dict[str, Any]) -> dict[str, Any]:
    return {key: reservation[key] for key in ("nonce", "task_uid", "attempt_id")}


def _read_result(path: Path, reservation: dict[str, Any]) -> dict[str, Any] | None:
    result = _read_json(path)
    if result is not None and result.get("identity") != _result_identity(reservation):
        raise _worker_error(path.parent, "saved result identity does not match the reservation")
    return result


def _worker_error(directory: Path, detail: str, *, code: str = "worker-uncertain") -> RunweldError:
    heartbeat = directory / "heartbeat"
    evidence = f"last heartbeat {time.ctime(heartbeat.stat().st_mtime)}" if heartbeat.is_file() else "no heartbeat"
    events = directory / "events.jsonl"
    if events.is_file() and events.stat().st_size:
        evidence += f", last provider event {time.ctime(events.stat().st_mtime)}"
    return RunweldError(
        code,
        f"{directory.stem}: {detail} ({evidence})",
        f"inspect {directory / 'events.jsonl'} and the reserved hc terminal before resuming",
    )


def _private_directory_stat(info: os.stat_result) -> bool:
    return stat.S_ISDIR(info.st_mode) and info.st_uid == os.getuid() and stat.S_IMODE(info.st_mode) == 0o700


def _private_directory(directory: Path) -> bool:
    return _private_directory_stat(directory.lstat())


@contextmanager
def _open_private_worker_directory(directory: Path) -> Iterator[int]:
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    logs = os.open(directory.parent, flags)
    try:
        worker = os.open(directory.name, flags, dir_fd=logs)
        try:
            if not _private_directory_stat(os.fstat(worker)):
                raise PermissionError("worker directory is not private")
            yield worker
        finally:
            os.close(worker)
    finally:
        os.close(logs)


def _private_request_stat(info: os.stat_result) -> bool:
    return stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid() and stat.S_IMODE(info.st_mode) == 0o600


def _reserve(
    directory: Path, name: str, task_ref: TaskRef, attempt: dict[str, Any], req: RunRequest, host: dict[str, Any],
    *, extra_payload: dict[str, Any] | None = None, parent: str | None = None,
) -> bool:
    if (
        attempt.get("recovered") or attempt.get("owner_pid") != os.getpid() or not attempt.get("owner_start_token")
        or not pid_matches(os.getpid(), attempt["owner_start_token"])
        or attempt.get("worker_pid") or attempt.get("status") != "running"
    ):
        raise _worker_error(directory, "the existing attempt has no worker reservation")

    directory.parent.mkdir(parents=True, exist_ok=True)
    if directory.parent.is_symlink():
        raise _worker_error(directory, "the task logs path is a symlink")
    try:
        directory.mkdir(mode=0o700)
    except FileExistsError:
        return False

    request = {f.name: getattr(req, f.name) for f in fields(req) if f.name not in _LOCAL_REQUEST_FIELDS}
    if req.no_tools:
        env = {str(k): str(v) for k, v in (req.env or {}).items() if not str(k).startswith("HERDR_")}
    else:
        env = clean_subprocess_env(req.env)
        for key in ("RUNWELD_PORT", "RUNWELD_DATA_DIR"):
            if key not in (req.env or {}):
                env.pop(key, None)
    for key in _HC_TERMINAL_ENV:
        env.pop(key, None)
    local_env = read_local_secrets(task_ref.project).get("env") or {}
    secret_values = {
        value for key, value in env.items()
        if env_value_is_secret(key, value, local=key in local_env)
    }
    reservation_record: dict[str, Any] = {
        "nonce": secrets.token_hex(16),
        "name": name,
        "cwd": str(req.cwd.resolve()),
        "argv": [sys.executable, "-I", "-B", str(Path(__file__).resolve()), str(directory)],
        "hc_bin": host["path"],
        "core_id": host["core_id"],
        "tab": f"tab-{herdr_terminal_name(task_ref)}",
        "provider": attempt["provider"],
        "role": str(attempt.get("role") or ""),
        "subkey": str(attempt.get("subkey") or ""),
        "model": str(attempt.get("model") or req.model or ""),
        "effort": str(attempt.get("effort") or req.effort or ""),
        "task_uid": task_ref.full_id,
        "attempt_id": attempt["id"],
    }
    if attempt.get("role") == "reviewer":
        review = json.loads(attempt.get("assignment_json") or "{}").get("review")
        if review is not None:
            reservation_record["review"] = review
    if parent:
        reservation_record["parent"] = parent
    _write_json(directory / "reservation.json", reservation_record)
    req_payload: dict[str, Any] = {
        "request": request,
        "env": env,
        "secrets": sorted(secret_values, key=len, reverse=True),
    }
    if extra_payload:
        req_payload["extra"] = extra_payload
    _write_json(directory / ".request.json", req_payload)
    return True


def _matching_terminal(
    hc_bin: str, address: str, reservation: dict[str, Any], directory: Path,
) -> dict[str, Any] | None:
    terminal = hc_get_terminal(hc_bin, address)
    if terminal is None:
        return None
    labels = terminal.get("labels")
    parent = reservation.get("parent")
    if parent:
        labels_ok = (
            isinstance(labels, dict)
            and terminal.get("parent") == parent
            and labels.get(_LABEL) == reservation["nonce"]
            and labels.get("runweld.tab") == reservation["tab"]
            and labels.get("runweld.task") == reservation["task_uid"]
            and not labels.get("herdr.space")
        )
    else:
        labels_ok = (
            isinstance(labels, dict)
            and labels.get(_LABEL) == reservation["nonce"]
            and labels.get("herdr.space") == HERDR_SPACE
            and labels.get("herdr.tab") == reservation["tab"]
        )
    if (
        terminal.get("name") != reservation["name"]
        or terminal.get("argv") != reservation["argv"]
        or terminal.get("cwd") != reservation["cwd"]
        or not labels_ok
        or not _TERMINAL_ADDRESS.fullmatch(terminal["address"])
    ):
        raise _worker_error(directory, f"terminal {address} does not match the reservation")
    return terminal


def _follow_events(path: Path, offset: int, on_event: EventCallback | None) -> int:
    if on_event is None:
        return offset
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return offset
    with os.fdopen(fd, "rb") as handle:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError("worker event log is not a regular file")
        handle.seek(offset)
        for line in handle:
            if not line.endswith(b"\n"):
                break
            on_event(RunEvent(**json.loads(line)))
            offset += len(line)
    return offset


def _launch_worker(task_ref: TaskRef, attempt_id: int, hc_bin: str, args: list[str]) -> None:
    from runweld.engine.supervisor import dispatch_permit, report_dispatch_permit

    permit = nullcontext()
    if os.environ.get("RUNWELD_REPORT_DRIVER") == "1":
        permit = report_dispatch_permit()
    elif os.environ.get("RUNWELD_SUPERVISOR_REQUEST"):
        permit = dispatch_permit(task_ref)

    # Daemon stop drains the bounded launch RPC before reporting stopped.
    with permit:
        resource_slots.mark_launch(attempt_id)
        _run_bin(hc_bin, args, timeout=_START_SECONDS)


async def run_worker(
    task_ref: TaskRef, attempt: dict[str, Any], req: RunRequest, on_event: EventCallback | None,
    *,
    on_confirmed: Callable[[], None] | None = None,
    extra_payload: dict[str, Any] | None = None,
) -> RunResult:
    """Launch or reattach to the worker reserved for this attempt ID."""
    attempt_id = int(attempt["id"])
    directory = _worker_dir(task_ref, attempt_id)
    name = worker_name(
        task_ref,
        attempt_id,
        role=str(attempt.get("role") or ""),
        subkey=str(attempt.get("subkey") or ""),
    )
    if attempt.get("task_pk") != task_ref.pk or attempt_id < 1:
        raise _worker_error(directory, "attempt does not belong to the task")

    launch = False
    hc_bin = None
    result_path = worker_result_path(task_ref, attempt_id)
    try:
        if not result_path.is_file():
            status = await asyncio.to_thread(hc_status)
            if not status["server_running"] and not result_path.is_file():
                raise _worker_error(directory, status["error"], code="hc-unavailable")
            hc_bin = status["path"]
            if not (directory.exists() or directory.is_symlink()):
                if await asyncio.to_thread(hc_get_terminal, hc_bin, name) is not None:
                    if not directory.is_dir():
                        raise _worker_error(directory, f"terminal {name} has no matching reservation")
                elif not (directory.exists() or directory.is_symlink()):
                    if req.cancel_event is not None and req.cancel_event.is_set():
                        return RunResult(ok=False, stopped=True, error="Stopped")
                    parent_addr: str | None = None
                    try:
                        from runweld.core.machine import attempt_round_number
                        from runweld.engine.task_terminal import ensure_task_terminal
                        from runweld.state.store import load_state

                        try:
                            task_st = load_state(task_ref)
                        except (RunweldError, OSError, KeyError, ValueError):
                            task_st = None
                        rn = attempt_round_number(attempt, state=task_st)
                        term_stage = f"Round {rn}" if rn is not None else str(attempt.get("stage") or "")
                        parent_addr = await asyncio.to_thread(
                            ensure_task_terminal,
                            task_ref,
                            hc_bin,
                            core_id=status["core_id"],
                            machine=status.get("core") or "",
                            cwd=req.cwd,
                            stage=term_stage,
                            msg=f"Starting {attempt.get('subkey') or attempt.get('role') or 'worker'}",
                            start_timeout=min(4.0, _START_SECONDS),
                        )
                    except (OSError, ValueError, TypeError, KeyError, RunweldError):
                        parent_addr = None
                    launch = _reserve(
                        directory, name, task_ref, attempt, req, status,
                        extra_payload=extra_payload, parent=parent_addr,
                    )
        reservation = await _load_reservation(directory, task_ref, attempt, req)
        if launch:
            if reservation.get("parent"):
                args = [
                    "run", "--json", "--bg",
                    "--parent", reservation["parent"],
                    "--no-notify", "--outlive-parent",
                    "--name", name, "--cwd", reservation["cwd"],
                    "--label", f"{_LABEL}={reservation['nonce']}",
                    "--label", f"runweld.task={reservation['task_uid']}",
                    "--label", f"runweld.tab={reservation['tab']}",
                    "--", *reservation["argv"],
                ]
            else:
                args = [
                    "run", "--json", "--bg", "--no-parent", "--name", name, "--cwd", reservation["cwd"],
                    *herdr_labels(task_ref, herdr_terminal_name(task_ref), machine=status["core"]),
                    "--label", f"{_LABEL}={reservation['nonce']}", "--", *reservation["argv"],
                ]
            # A lost launch reply leaves the same reservation discoverable by name.
            await asyncio.to_thread(_launch_worker, task_ref, attempt_id, hc_bin, args)
        return await _watch_worker(directory, reservation, result_path, hc_bin, attempt, req, on_event, on_confirmed=on_confirmed)
    except (OSError, ValueError, TypeError, KeyError) as exc:
        raise _worker_error(directory, f"could not read or write worker evidence ({type(exc).__name__})") from exc
    finally:
        if launch:
            try:
                (directory / ".request.json").unlink(missing_ok=True)
            except OSError as exc:
                raise _worker_error(directory, "could not remove the private launch request") from exc
        else:
            _expire_abandoned_request(directory, attempt)


def expire_abandoned_worker_requests(task_ref: TaskRef, attempts: list[dict[str, Any]]) -> None:
    """Expire abandoned launch requests for known attempts without consulting hc."""
    with suppress(OSError, RuntimeError):
        logs = task_ref.task_dir.resolve() / "logs"
        if logs.is_symlink():
            return
        pending = {path.parent.name: path.parent for path in logs.glob("attempt-*.worker/.request.json")}
        if not pending:
            return
        for attempt in attempts:
            directory = pending.get(f"attempt-{attempt['id']}.worker")
            if directory is not None and attempt["provider"] != "shell":
                _expire_abandoned_request(directory, attempt)


def _expire_abandoned_request(directory: Path, attempt: dict[str, Any], *, min_age: float | None = None) -> None:
    age_limit = 2 * _START_SECONDS if min_age is None else min_age
    with suppress(OSError), _open_private_worker_directory(directory) as worker:
        name = ".request.json"
        info = os.stat(name, dir_fd=worker, follow_symlinks=False)
        if (
            not _private_request_stat(info)
            or time.time() - info.st_mtime < age_limit
            or pid_matches(attempt.get("owner_pid"), attempt.get("owner_start_token"))
        ):
            return
        os.unlink(name, dir_fd=worker)


async def _load_reservation(directory: Path, task_ref: TaskRef, attempt: dict[str, Any], req: RunRequest) -> dict[str, Any]:
    if not _private_directory(directory):
        raise _worker_error(directory, "worker reservation directory is not private")

    deadline = time.monotonic() + _START_SECONDS
    reservation = _read_json(directory / "reservation.json")
    while reservation is None and time.monotonic() < deadline:
        await asyncio.sleep(_POLL_SECONDS)
        reservation = _read_json(directory / "reservation.json")
    return _check_reservation(directory, task_ref, attempt, req.cwd, reservation)


def _check_reservation(
    directory: Path, task_ref: TaskRef, attempt: dict[str, Any], cwd: Path, reservation: dict[str, Any] | None,
) -> dict[str, Any]:
    valid_names = _valid_worker_names(
        task_ref,
        attempt["id"],
        role=str(attempt.get("role") or ""),
        subkey=str(attempt.get("subkey") or ""),
    )
    if (
        reservation is None
        or not isinstance(reservation.get("name"), str)
        or reservation["name"] not in valid_names
        or any(
            reservation[key] != expected for key, expected in (
                ("task_uid", task_ref.full_id), ("attempt_id", attempt["id"]),
                ("provider", attempt["provider"]), ("cwd", str(cwd.resolve())),
            )
        )
    ):
        raise _worker_error(directory, "worker reservation does not match the attempt")
    if attempt.get("role") == "reviewer":
        review = json.loads(attempt.get("assignment_json") or "{}").get("review")
        if reservation.get("review") != review or (review is not None and any(
            reservation.get(key) != attempt.get(key) for key in ("model", "effort")
        )):
            raise _worker_error(directory, "worker reservation does not match the review range or executor")
    return reservation


def _decode_result(directory: Path, reservation: dict[str, Any], raw: dict[str, Any]) -> tuple[RunResult, str]:
    ready = _read_json(directory / "ready.json")
    if ready is None or ready.get("nonce") != reservation["nonce"] or not ready.get("address"):
        raise _worker_error(directory, "saved result has no matching worker identity")
    raw.pop("identity")
    head = raw.pop("output_head")
    raw.pop("self_check", None)
    raw["usage"] = RunUsage(**raw["usage"])
    return RunResult(**raw), head


def saved_worker_result(
    task_ref: TaskRef, attempt: dict[str, Any], tree: Path,
) -> tuple[RunResult, str] | None:
    path = worker_result_path(task_ref, attempt["id"])
    if not path.is_file():
        return None
    try:
        if not _private_directory(path.parent):
            raise _worker_error(path.parent, "worker reservation directory is not private")
        reservation = _check_reservation(path.parent, task_ref, attempt, tree, _read_json(path.with_name("reservation.json")))
        raw = _read_result(path, reservation)
        return _decode_result(path.parent, reservation, raw) if raw else None
    except (OSError, ValueError, TypeError, KeyError) as exc:
        raise _worker_error(path.parent, "could not read saved worker evidence") from exc


def worker_slot_finished(
    task_ref: TaskRef, attempt: dict[str, Any], host_cache: dict[str | None, dict[str, Any]],
) -> bool:
    """Confirm an admitted worker finished even if its driver cannot apply a result."""
    directory = _worker_dir(task_ref, attempt["id"])
    try:
        if not _private_directory(directory):
            return False
        saved = _read_json(directory / "reservation.json")
        if not saved:
            return False
        reservation = _check_reservation(directory, task_ref, attempt, Path(saved["cwd"]), saved)
        result = _read_result(directory / "result.json", reservation)
        if result is not None:
            _decode_result(directory, reservation, result)
            return True
        ready = _read_json(directory / "ready.json")
        provider = _read_json(directory / "provider.json")
        if ready is not None and (
            ready.get("nonce") != reservation["nonce"] or not ready.get("token")
            or type(ready.get("pid")) is not int or not _TERMINAL_ADDRESS.fullmatch(ready["address"])
            or pid_matches(ready["pid"], ready["token"])
        ):
            return False
        if provider and (
            not provider.get("token") or pid_matches(provider["pid"], provider["token"])
        ):
            return False
        hint = (os.environ.get("RUNWELD_HC_BIN") or reservation.get("hc_bin") or "").strip() or None
        if hint not in host_cache:
            host_cache[hint] = hc_status(hint)
        host = host_cache[hint]
        if not host.get("server_running") or host.get("core_id") != reservation["core_id"]:
            return False
        address = ready["address"] if ready else reservation["name"]
        terminal = _matching_terminal(host["path"], address, reservation, directory)
        return bool(
            terminal and terminal["state"] == "finished"
            and (ready is None or terminal["pid"] == ready["pid"] and terminal["address"] == address)
        )
    except (OSError, RunweldError, KeyError, ValueError, TypeError, RecursionError):
        return False


async def _watch_worker(
    directory: Path, reservation: dict[str, Any], result_path: Path, hc_bin: str | None,
    attempt: dict[str, Any], req: RunRequest, on_event: EventCallback | None,
    *, on_confirmed: Callable[[], None] | None = None,
) -> RunResult:
    address = reservation["name"]
    deadline = time.monotonic() + _START_SECONDS
    offset = 0
    launched = False
    confirmed_notified = False
    reported_spawn = False
    next_probe = 0.0
    heartbeat = directory / "heartbeat"
    log_path = directory / "events.jsonl"
    cancel_path = directory / "stop"
    while True:
        raw_result = _read_result(result_path, reservation)
        if raw_result is not None:
            result, _ = _decode_result(directory, reservation, raw_result)
            _follow_events(log_path, offset, on_event)
            return result
        if hc_bin is None:
            raise _worker_error(directory, "the saved worker result disappeared")

        if req.cancel_event is not None and req.cancel_event.is_set() and not cancel_path.exists():
            cancel_path.touch(mode=0o600)
        now = time.monotonic()
        if now >= next_probe:
            try:
                terminal = await asyncio.to_thread(_matching_terminal, hc_bin, address, reservation, directory)
            except RunweldError as exc:
                if exc.code != "hc-unavailable":
                    raise
                if result_path.is_file():
                    continue
                raise _worker_error(directory, str(exc), code=exc.code) from exc
            next_probe = now + (1.0 if launched else _POLL_SECONDS)
            ready = _read_json(directory / "ready.json")
            if terminal and terminal["state"] == "live" and ready is not None:
                if (
                    ready.get("nonce") != reservation["nonce"] or ready.get("address") != terminal["address"]
                    or ready.get("pid") != terminal.get("pid")
                    or not ready.get("token") or not pid_matches(ready["pid"], ready["token"])
                ):
                    if result_path.is_file():
                        continue
                    raise _worker_error(directory, "terminal process identity changed")
                address = terminal["address"]
                launched = True
                if on_confirmed is not None and not confirmed_notified:
                    confirmed_notified = True
                    on_confirmed()
            elif launched or (terminal and terminal["state"] == "finished"):
                if result_path.is_file():
                    continue
                _expire_abandoned_request(directory, attempt, min_age=0)
                raise _worker_error(directory, f"terminal {address} ended without a saved result")
            if not launched and now >= deadline:
                _expire_abandoned_request(directory, attempt, min_age=0)
                raise _worker_error(directory, f"start of terminal {address} could not be confirmed")

        if launched:
            offset = _follow_events(log_path, offset, on_event)
            wall_time = time.time()
            if wall_time - heartbeat.stat().st_mtime > _STALL_SECONDS:
                raise _worker_error(directory, f"stalled worker: terminal {address} is stalled", code="worker-stalled")
            if wall_time - log_path.stat().st_mtime > _INACTIVITY_SECONDS:
                from runweld.engine.recovery import inspect_worker_activity

                activity = inspect_worker_activity(
                    directory,
                    attempt=attempt,
                    stall_seconds=_STALL_SECONDS,
                    inactivity_seconds=_INACTIVITY_SECONDS,
                )
                if activity["process"]["state"] == "running_check":
                    check_cmd = activity["process"]["running_checks"][0]["command"]
                    raise _worker_error(
                        directory,
                        f"running test/check ({check_cmd}) in terminal {address} exceeded inactivity bound",
                        code="worker-check-running",
                    )
                raise _worker_error(directory, f"stalled worker: provider in terminal {address} is inactive", code="worker-inactive")
            if req.on_spawn is not None and not reported_spawn:
                provider = _read_json(directory / "provider.json")
                if provider and provider["token"] and pid_matches(provider["pid"], provider["token"]):
                    req.on_spawn(provider["pid"], provider["pgid"])
                    reported_spawn = True
        await asyncio.sleep(_POLL_SECONDS)


def request_worker_stop(task_ref: TaskRef, attempt_id: int) -> bool:
    """Leave a cooperative stop request for a reserved worker, even during startup."""
    directory = _worker_dir(task_ref, attempt_id)
    try:
        if not _private_directory(directory) or worker_result_path(task_ref, attempt_id).exists():
            return False
        reservation = _read_json(directory / "reservation.json")
        if reservation is None:
            return False
        valid_names = _valid_worker_names(
            task_ref,
            attempt_id,
            role=str(reservation.get("role") or ""),
            subkey=str(reservation.get("subkey") or ""),
        )
        if not isinstance(reservation.get("name"), str) or reservation["name"] not in valid_names:
            return False
        if reservation["task_uid"] != task_ref.full_id or reservation["attempt_id"] != attempt_id:
            return False
        (directory / "stop").touch(mode=0o600)
    except (OSError, ValueError, TypeError, KeyError):
        return False
    return True


def _rejected(attempt: sqlite3.Row) -> bool:
    if attempt["status"] != "failed":
        return False
    result = json.loads(attempt["result_json"] or "{}")
    errors = result.get("repair_errors") if isinstance(result, dict) else None
    return isinstance(errors, list) and bool(errors) and all(isinstance(error, str) and error for error in errors)


def _applied(attempt: sqlite3.Row) -> bool:
    return bool((attempt["applied_at"] or "").strip())


def _repair_applied(rejected: sqlite3.Row, attempts: list[sqlite3.Row]) -> bool:
    assignment = json.loads(rejected["assignment_json"] or "{}")
    if not isinstance(assignment, dict) or assignment.get("version") != 11 or any(
        not isinstance(assignment.get(key), str) or not assignment[key] for key in ("schema", "scope", "subkey", "before_head")
    ):
        return False
    assignment.pop("repair_of", None)
    subkey = re.compile(rf"{re.escape(assignment['subkey'])}(?:-repair-([1-9][0-9]*))?")
    lineage: dict[int, int] = {}
    legacy_turn, legacy_parent = 0, None
    for attempt in attempts:
        if (attempt["stage"], attempt["role"]) != (rejected["stage"], rejected["role"]):
            continue
        match = subkey.fullmatch(attempt["subkey"])
        if match is None:
            continue
        turn = int(match[1] or 0)
        meta = json.loads(attempt["assignment_json"] or "{}")
        explicit = isinstance(meta, dict) and "repair_of" in meta
        parent = meta.pop("repair_of", None) if explicit else None
        same = meta == assignment
        # A repair can add explicit range evidence to a compatible legacy review.
        if (
            explicit and assignment["schema"] == "reviewer" and "review" not in assignment
            and meta.get("review") and parent == rejected["id"]
        ):
            same = {k: v for k, v in meta.items() if k != "review"} == assignment and all(
                attempt[key] == rejected[key] for key in ("provider", "model", "effort")
            )
        # A legacy link is unambiguous only in a consecutive chain from the first reservation.
        if not explicit and same and turn == legacy_turn:
            parent = legacy_parent
            legacy_turn = turn + 1 if _rejected(attempt) else -1
            legacy_parent = attempt["id"]
        else:
            legacy_turn = -1
        if attempt["id"] == rejected["id"]:
            lineage[attempt["id"]] = turn
        elif same and turn and type(parent) is int and lineage.get(parent) == turn - 1:
            if attempt["status"] == "done" and _applied(attempt):
                return True
            if _rejected(attempt):
                lineage[attempt["id"]] = turn
    return False


def _pending_result(task_ref: TaskRef, attempt: sqlite3.Row) -> bool:
    if attempt["status"] == "running":
        return True
    if attempt["status"] == "done":
        return not _applied(attempt)
    path = worker_result_path(task_ref, attempt["id"])
    try:
        path.lstat()
    except FileNotFoundError:
        return False
    reservation = _read_json(path.with_name("reservation.json"))
    if not reservation or reservation.get("task_uid") != task_ref.full_id or reservation.get("attempt_id") != attempt["id"]:
        return True
    result = _read_result(path, reservation)
    if result is None:
        return True
    ok = result.get("ok")
    return ok is not False and (ok is not True or not _rejected(attempt))


def _eligible_cleanup(task_ref: TaskRef, attempt_id: int) -> sqlite3.Row | None:
    # The state helpers may join a writer. Cleanup needs its own committed snapshot.
    with closing(sqlite3.connect(db_path().as_uri() + "?mode=ro", uri=True, timeout=1)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute("BEGIN")
        attempt = conn.execute(
            "SELECT a.*, t.status AS task_status FROM task_attempts a JOIN tasks t ON t.pk = a.task_pk "
            "WHERE a.task_pk = ? AND a.id = ?", (task_ref.pk, attempt_id),
        ).fetchone()
        if attempt is None or attempt["provider"] == "shell":
            return None
        if attempt["status"] == "done":
            return attempt if _applied(attempt) else None
        if attempt["status"] not in ("failed", "stopped"):
            return None
        closed = attempt["task_status"] in _CLOSED_TASKS
        if not closed and (attempt["task_status"] != "active" or not _rejected(attempt)):
            return None
        attempts = conn.execute(
            "SELECT id, status, stage, role, subkey, provider, model, effort, applied_at, assignment_json, result_json "
            "FROM task_attempts WHERE task_pk = ? ORDER BY id",
            (task_ref.pk,),
        ).fetchall()
    if closed:
        return None if any(_pending_result(task_ref, row) for row in attempts) else attempt
    return attempt if _repair_applied(attempt, attempts) else None


def cleanup_applied_worker(task_ref: TaskRef, attempt_id: int) -> bool:
    """Remove a verified finished terminal once its committed evidence permits cleanup."""
    directory = _worker_dir(task_ref, attempt_id)
    try:
        if not _private_directory(directory):
            return False
        marker = directory / "cleaned"
        if marker.is_file():
            return True
        attempt = _eligible_cleanup(task_ref, attempt_id)
        if attempt is None:
            return False
        reservation = _read_json(directory / "reservation.json")
        ready = _read_json(directory / "ready.json")
        if not reservation or not ready:
            return False
        success = attempt["status"] == "done"
        if success:
            result = _read_result(worker_result_path(task_ref, attempt_id), reservation)
            if not result or result.get("ok") is not True:
                return False
        parent = reservation.get("parent")
        valid_names = _valid_worker_names(
            task_ref,
            attempt_id,
            role=str(attempt["role"] or ""),
            subkey=str(attempt["subkey"] or ""),
        )
        if (
            not isinstance(reservation.get("name"), str) or reservation["name"] not in valid_names
            or reservation["task_uid"] != task_ref.full_id
            or reservation["attempt_id"] != attempt_id or reservation["tab"] != f"tab-{herdr_terminal_name(task_ref)}"
            or reservation["provider"] != attempt["provider"]
            or (parent is not None and (not isinstance(parent, str) or not _TERMINAL_ADDRESS.fullmatch(parent)))
            or any(not isinstance(reservation[key], str) or not reservation[key] for key in ("core_id", "nonce", "cwd"))
            or not isinstance(reservation["argv"], list) or not reservation["argv"]
            or not all(isinstance(arg, str) for arg in reservation["argv"])
            or ready["nonce"] != reservation["nonce"] or not _TERMINAL_ADDRESS.fullmatch(ready["address"])
            or type(ready["pid"]) is not int or ready["pid"] <= 0
        ):
            return False
        host = hc_status()
        if not host["server_running"] or host["core_id"] != reservation["core_id"]:
            return False
        address = ready["address"]
        deadline = time.monotonic() + _CLEANUP_SECONDS
        while True:
            terminal = _matching_terminal(host["path"], address, reservation, directory)
            if terminal is None:
                break
            if terminal["address"] != address or type(terminal.get("pid")) is not int or terminal["pid"] != ready["pid"]:
                return False
            if terminal["state"] == "finished":
                if success and terminal.get("exit_code") != 0:
                    return False
                if hc_status(host["path"])["core_id"] != reservation["core_id"]:
                    return False
                current = _eligible_cleanup(task_ref, attempt_id)
                if current is None or current["status"] != attempt["status"]:
                    return False
                if _run_bin(host["path"], ["rm", address, "--json"], timeout=3).returncode == 0:
                    break
            elif terminal["state"] != "live":
                return False
            if not success or time.monotonic() >= deadline:
                return False
            time.sleep(_POLL_SECONDS)
        marker.touch(mode=0o600)
    except (OSError, ValueError, TypeError, KeyError, RecursionError, sqlite3.Error, RunweldError):
        return False
    return True


def _confirmed_hc_terminal(
    task_ref: TaskRef,
    attempt: dict[str, Any],
    host_cache: dict[str | None, dict[str, Any]],
) -> tuple[str | None, bool]:
    """Return `(confirmed_terminal_address, worker_pid_alive)` without leaking private records."""
    attempt_id = int(attempt["id"])
    directory = _worker_dir(task_ref, attempt_id)
    try:
        if not _private_directory(directory) or worker_result_path(task_ref, attempt_id).exists():
            return None, False
        reservation = _read_json(directory / "reservation.json")
        ready = _read_json(directory / "ready.json")
        if not reservation or not ready:
            return None, False
        parent = reservation.get("parent")
        valid_names = _valid_worker_names(
            task_ref,
            attempt_id,
            role=str(attempt.get("role") or ""),
            subkey=str(attempt.get("subkey") or ""),
        )
        if (
            not isinstance(reservation.get("name"), str)
            or reservation["name"] not in valid_names
            or reservation.get("task_uid") != task_ref.full_id
            or reservation.get("attempt_id") != attempt_id
            or reservation.get("tab") != f"tab-{herdr_terminal_name(task_ref)}"
            or reservation.get("provider") != attempt.get("provider")
            or (parent is not None and (not isinstance(parent, str) or not _TERMINAL_ADDRESS.fullmatch(parent)))
            or any(not isinstance(reservation.get(k), str) or not reservation.get(k) for k in ("core_id", "nonce", "cwd"))
            or not isinstance(reservation.get("argv"), list)
            or not reservation.get("argv")
            or not all(isinstance(arg, str) for arg in reservation["argv"])
            or ready.get("nonce") != reservation["nonce"]
            or not isinstance(ready.get("address"), str)
            or not _TERMINAL_ADDRESS.fullmatch(ready["address"])
            or type(ready.get("pid")) is not int
            or ready["pid"] <= 0
            or not isinstance(ready.get("token"), str)
            or not ready["token"]
            or not pid_matches(ready["pid"], ready["token"])
        ):
            return None, False
        hc_hint = (os.environ.get("RUNWELD_HC_BIN") or reservation.get("hc_bin") or "").strip() or None
        if hc_hint not in host_cache:
            host_cache[hc_hint] = hc_status(hc_hint)
        host = host_cache[hc_hint]
        if not host.get("server_running") or host.get("core_id") != reservation["core_id"] or not host.get("path"):
            return None, True
        terminal = _matching_terminal(host["path"], ready["address"], reservation, directory)
        if (
            terminal is not None
            and terminal.get("state") == "live"
            and terminal.get("address") == ready["address"]
            and terminal.get("pid") == ready["pid"]
        ):
            return str(terminal["address"]), True
        return None, True
    except (OSError, ValueError, TypeError, KeyError, RunweldError):
        return None, False


def confirmed_active_workers(
    task_ref: TaskRef,
    attempts: list[dict[str, Any]] | None = None,
    *,
    direct: bool = False,
) -> list[dict[str, Any]]:
    """Return sanitized active workers with verified live `hc` terminal addresses (when available)."""
    if direct:
        return []
    rows = list_attempts(task_ref.pk) if attempts is None else attempts
    host_cache: dict[str | None, dict[str, Any]] = {}
    workers: list[dict[str, Any]] = []
    for att in rows:
        if att.get("status") != "running":
            continue
        is_shell = att.get("provider") == "shell"
        if not is_shell and worker_result_path(task_ref, int(att["id"])).exists():
            continue
        terminal_addr: str | None = None
        worker_alive = False
        if not is_shell:
            terminal_addr, worker_alive = _confirmed_hc_terminal(task_ref, att, host_cache)
        if not worker_alive and not attempt_process_alive(att):
            continue
        item: dict[str, Any] = {
            "attempt_id": int(att["id"]),
            "stage": str(att.get("stage") or ""),
            "subkey": str(att.get("subkey") or ""),
            "role": str(att.get("role") or ""),
            "provider": str(att.get("provider") or ""),
            "model": str(att.get("model") or ""),
            "started_at": str(att.get("started_at") or ""),
            "terminal": terminal_addr,
        }
        if att.get("effort"):
            item["effort"] = str(att["effort"])
        workers.append(item)
    return workers


def _contains_secret(text: str, secret_values: list[str]) -> bool:
    if any(secret in text for secret in secret_values):
        return True
    if secret_values and "\\" in text:
        for match in _JSON_STRING.finditer(text):
            with suppress(json.JSONDecodeError):
                decoded = json.loads(match[0])
                if any(secret in decoded for secret in secret_values):
                    return True
    return False


def _redact(value: Any, secret_values: list[str]) -> Any:
    if isinstance(value, str):
        return "[redacted]" if _contains_secret(value, secret_values) else value
    elif isinstance(value, dict):
        return {_redact(k, secret_values): _redact(v, secret_values) for k, v in value.items()}
    elif isinstance(value, list):
        return [_redact(item, secret_values) for item in value]
    return value


async def _run_report_self_check(
    text: str,
    spec: dict[str, Any],
    *,
    cwd: Path,
) -> dict[str, Any]:
    """Mediate the reporter's read-only `finish report check <id> --stdin` self-check on the assembled draft."""
    from runweld.core.final_report import assemble_final_report
    from runweld.core.schema import utc_now
    from runweld.core.structured import extract_json_object
    from runweld.state import db as state_db

    narrative = extract_json_object(text)
    if narrative is None:
        return {"ok": False, "errors": ["reporter response did not contain a valid JSON object"]}

    task_pk = int(spec["task_pk"])
    task_id = str(spec["task_id"])
    project = str(spec["project"])
    revision = int(spec.get("revision") or 1)
    bin_runweld = str(spec["bin_runweld"])
    forbidden_roots = list(spec.get("forbidden_roots") or [])

    rec = state_db.get_final_report_record(task_pk)
    if rec is None or not isinstance(rec.get("recorded_facts"), dict):
        return {"ok": False, "errors": ["recorded facts are unavailable for self-check"]}
    candidates = state_db.list_final_report_candidates(task_pk, include_data=True)

    try:
        draft = assemble_final_report(
            task_id=task_id,
            project=project,
            recorded_facts=rec["recorded_facts"],
            candidates=candidates,
            narrative=narrative,
            status="ready",
            revision=revision,
            mode="agent",
            generated_at=utc_now(),
            error=None,
            forbidden_roots=forbidden_roots,
        )
    except RunweldError as exc:
        return {"ok": False, "errors": [str(exc.message)]}

    try:
        proc = await asyncio.create_subprocess_exec(
            sys.executable,
            "-B",
            bin_runweld,
            "finish",
            "report",
            "check",
            task_id,
            "--project",
            project,
            "--stdin",
            "--json",
            cwd=str(cwd),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=clean_subprocess_env(),
            start_new_session=True,
        )
        out_b, err_b = await asyncio.wait_for(
            proc.communicate(json.dumps(draft, ensure_ascii=False).encode("utf-8")),
            timeout=20.0,
        )
    except (OSError, asyncio.TimeoutError) as exc:
        return {"ok": False, "errors": [f"mediated self-check failed to execute ({type(exc).__name__})"]}

    stdout_text = out_b.decode("utf-8", "replace").strip()
    try:
        parsed = json.loads(stdout_text) if stdout_text else {}
    except json.JSONDecodeError:
        parsed = {}
    if isinstance(parsed, dict) and isinstance(parsed.get("errors"), list):
        return {
            "ok": bool(proc.returncode == 0 and parsed.get("ok") is True and not parsed["errors"]),
            "errors": [str(e) for e in parsed["errors"] if str(e).strip()],
        }
    if proc.returncode == 0:
        return {"ok": True, "errors": []}
    err_detail = err_b.decode("utf-8", "replace").strip() or stdout_text or f"exit code {proc.returncode}"
    return {"ok": False, "errors": [err_detail[:400]]}


async def _run_provider(directory: Path) -> None:
    if not _private_directory(directory):
        raise ValueError("worker directory is not private")
    reservation = _read_json(directory / "reservation.json")
    if reservation is None or reservation["cwd"] != str(Path.cwd().resolve()):
        raise ValueError("worker does not match the reservation")
    with _open_private_worker_directory(directory) as worker:
        os.mkdir("claim", mode=0o700, dir_fd=worker)
        name = ".request.json"
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=worker)
        with os.fdopen(fd, "rb") as request:
            if not _private_request_stat(os.fstat(fd)):
                raise ValueError("worker request is not private")
            # Maintenance can expire the request before the worker reaches this unlink.
            os.unlink(name, dir_fd=worker)
            payload = json.load(request)
    if not isinstance(payload, dict):
        raise ValueError("invalid worker request")

    terminal_env = {key: os.environ[key] for key in _HC_TERMINAL_ENV if key in os.environ}
    address = terminal_env.get("HC_TERMINAL_ID")
    if not address:
        raise ValueError("worker must run in an hc terminal")
    os.environ.clear()
    os.environ.update(payload["env"])
    os.environ.update(terminal_env)
    runner = DEFAULT_REGISTRY.get(reservation["provider"])
    if runner is None:
        raise ValueError("provider runner unavailable")

    heartbeat = directory / "heartbeat"
    cancel_path = directory / "stop"
    cancel = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGHUP, signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, cancel.set)

    pid = os.getpid()
    deadline = time.monotonic() + _START_SECONDS
    terminal = None
    while terminal is None and time.monotonic() < deadline:
        terminal = await asyncio.to_thread(_matching_terminal, reservation["hc_bin"], address, reservation, directory)
        if terminal is None:
            await asyncio.sleep(_POLL_SECONDS)
    if terminal is None or terminal["state"] != "live" or terminal["pid"] != pid:
        raise ValueError("worker process does not match the terminal")

    from runweld.engine.terminal_ui import WorkerStreamRenderer, format_worker_title, provider_app_name

    role = str(reservation.get("role") or "")
    subkey = str(reservation.get("subkey") or "")
    model = str(reservation.get("model") or payload["request"].get("model") or "")
    effort = str(reservation.get("effort") or payload["request"].get("effort") or "")
    provider_name = str(reservation["provider"])
    renderer = WorkerStreamRenderer(
        title=format_worker_title(role, subkey, model, effort),
        app=provider_app_name(provider_name),
        role=role,
        subkey=subkey,
        provider=provider_name,
        model=model,
        effort=effort,
        task_uid=str(reservation.get("task_uid") or ""),
        cwd=str(reservation["cwd"]),
    )
    started_at = time.monotonic()
    renderer.start()

    async def watch() -> None:
        while True:
            heartbeat.touch(mode=0o600)
            if cancel_path.exists():
                cancel.set()
            await asyncio.sleep(1.0)

    def on_spawn(pid: int, pgid: int) -> None:
        _write_json(directory / "provider.json", {"pid": pid, "pgid": pgid, "token": process_start_token(pid)})
        renderer.provider_started()

    req = RunRequest(
        cwd=Path(reservation["cwd"]), cancel_event=cancel, on_spawn=on_spawn, **payload["request"],
    )
    secret_values = payload["secrets"]
    delta_hold = max(max((len(s) for s in secret_values), default=0) - 1, 6) if secret_values else 0
    delta_buf: dict[str, str] = {}
    watcher = asyncio.create_task(watch())
    try:
        with (directory / "events.jsonl").open("x", encoding="utf-8", buffering=1) as log:
            heartbeat.touch(mode=0o600)
            _write_json(directory / "ready.json", {
                "nonce": reservation["nonce"], "address": terminal["address"], "pid": pid, "token": process_start_token(pid),
            })

            def emit_redacted(data: dict[str, Any]) -> None:
                for key in ("text", "detail", "tool_id", "data"):
                    data[key] = _redact(data[key], secret_values)
                log.write(json.dumps(data) + "\n")
                renderer.handle_event(data)

            def flush_deltas(target_kind: str | None = None) -> None:
                kinds = [target_kind] if target_kind is not None else list(delta_buf)
                for kind in kinds:
                    rem = delta_buf.pop(kind, "")
                    if rem:
                        emit_redacted(asdict(RunEvent(kind=kind, text=rem, delta=True)))

            def on_event(ev: RunEvent) -> None:
                if ev.delta and ev.kind in ("text", "thinking") and delta_hold > 0:
                    for other_kind in list(delta_buf):
                        if other_kind != ev.kind:
                            flush_deltas(other_kind)
                    combined = delta_buf.get(ev.kind, "") + ev.text
                    if _contains_secret(combined, secret_values):
                        delta_buf.pop(ev.kind, None)
                        emit_redacted(asdict(RunEvent(kind=ev.kind, text="[redacted]", delta=True)))
                        return
                    if len(combined) <= delta_hold:
                        delta_buf[ev.kind] = combined
                        return
                    safe_prefix = combined[:-delta_hold]
                    delta_buf[ev.kind] = combined[-delta_hold:]
                    data = asdict(ev)
                    data["text"] = safe_prefix
                    emit_redacted(data)
                    return
                flush_deltas()
                emit_redacted(asdict(ev))

            try:
                result = (
                    RunResult(ok=False, stopped=True, error="Stopped") if cancel_path.exists() or cancel.is_set()
                    else await runner.run(req, on_event=on_event)
                )
            finally:
                flush_deltas()
        output_head = ""
        with suppress(RunweldError, OSError):
            output_head = head_sha(req.cwd)
        self_check: dict[str, Any] | None = None
        extra = payload.get("extra") if isinstance(payload.get("extra"), dict) else {}
        sc_spec = extra.get("report_self_check") if isinstance(extra.get("report_self_check"), dict) else None
        if result.ok and sc_spec is not None:
            self_check = await _run_report_self_check(result.text, sc_spec, cwd=directory)
            if self_check.get("ok"):
                renderer.handle_event({"kind": "status", "text": "Reporter self-check passed."})
            else:
                renderer.handle_event({"kind": "status", "text": "Reporter self-check found validation issues."})
        raw = asdict(result)
        if _contains_secret(result.error, secret_values):
            raw["error"] = "Provider error contained a configured credential"
        if _contains_secret(result.text, secret_values):
            raw.update(ok=False, text="", error="Provider result contained a configured credential")
        if _contains_secret(result.session_id, secret_values):
            raw["session_id"] = ""
        result_record: dict[str, Any] = {**raw, "output_head": output_head, "identity": _result_identity(reservation)}
        if self_check is not None:
            result_record["self_check"] = self_check
        _write_json(directory / "result.json", result_record)
        outcome = "completed" if raw["ok"] else ("stopped" if result.stopped else "failed")
        safe_detail = "" if outcome == "completed" else str(_redact(raw.get("error") or "", secret_values))
        renderer.finish(
            outcome,
            usage=raw.get("usage"),
            duration_s=time.monotonic() - started_at,
            detail=safe_detail,
        )
    finally:
        watcher.cancel()


if __name__ == "__main__":
    try:
        asyncio.run(_run_provider(Path(sys.argv[1])))
    except Exception as exc:
        sys.exit(f"Runweld worker failed ({type(exc).__name__}). Inspect the reserved attempt.")
